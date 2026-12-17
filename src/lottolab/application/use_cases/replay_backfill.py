"""Bounded, resumable replay orchestration over an immutable draw snapshot.

Persistence is a port. No HTTP request launches this worker. Each cell is
committed before the next prediction, so losing the worker loses no completed
cell. The existing replay controller owns ticket completeness and prize rules.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, replace
from datetime import date
from itertools import pairwise
from pathlib import Path
from typing import Any, Protocol, cast

from lottolab.application.use_cases.historical_replay_controller import (
    HistoricalReplayAdapter,
    HistoricalReplayController,
)
from lottolab.domain import era_scorer, prize_evaluation
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import (
    HistoricalReplayMode,
    HistoricalReplayRequest,
    ReplayBehavior,
    ReplayDraw,
    ReplayEvaluation,
    ReplaySourceSnapshot,
    ReplayStrategy,
    ReplayTargetRecord,
    ReplayTicket,
    SourceHistoryProvenanceStatus,
    parse_source_history_provenance_status,
)
from lottolab.domain.prize_evaluation import (
    HISTORICAL_BIG_LOTTO_CURRENT_RULE_ID,
    HISTORICAL_BIG_LOTTO_RULE_O_ID,
    HISTORICAL_BIG_LOTTO_SCORER_VERSION,
)

ENGINE_VERSION = "replay-backfill-v1"
JsonObject = dict[str, Any]


def canonical_json(value: object) -> str:
    """Hash the same JSON representation that is persisted (including key coercion)."""
    normalized = json.loads(json.dumps(value, default=_json_default, allow_nan=False))
    return json.dumps(normalized, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _json_default(value: object) -> str:
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError(f"not JSON serializable: {type(value).__name__}")


def _evaluation_payload(evaluation: ReplayEvaluation) -> JsonObject:
    """Keep legacy payload shape unless an evaluation has explicit rule identity."""
    payload = asdict(evaluation)
    if evaluation.historical_rule_id is None:
        payload.pop("historical_rule_id", None)
    if evaluation.scorer_version is None:
        payload.pop("scorer_version", None)
    if evaluation.prize_rule_version is None:
        payload.pop("prize_rule_version", None)
    return payload


def ranking_scoring_metadata(
    lottery_type: LotteryType,
    draws: tuple[ReplayDraw, ...],
    prize_rule_version: str | None,
) -> JsonObject:
    """Build run identity from the scorer in use and an observed ticket evaluation."""
    if prize_rule_version is not None and not prize_rule_version.strip():
        raise ValueError("an observed prize_rule_version must be non-empty")
    if not draws:
        raise ValueError("a source draw history is required")
    if lottery_type is LotteryType.BIG_LOTTO:
        rule = "RULE_O"
        boundary = era_scorer.BOUNDARY
        scorer_path = Path(era_scorer.__file__)
    else:
        rule = f"{lottery_type.value}_RULE_CURRENT_ALL_DRAWS"
        boundary = min(int(draw.draw_number) for draw in draws)
        scorer_path = Path(prize_evaluation.__file__)
    metadata: JsonObject = {
        "rule": rule,
        "rule_boundary_exclusive": boundary,
        "scorer_sha256": hashlib.sha256(scorer_path.read_bytes()).hexdigest(),
        "prize_rule_version": prize_rule_version,
    }
    if lottery_type is LotteryType.BIG_LOTTO:
        metadata["scorer_version"] = HISTORICAL_BIG_LOTTO_SCORER_VERSION
    return metadata


def _complete_payload_prize_version(payload: JsonObject) -> str | None:
    """An entirely unversioned legacy cell is reusable but cannot qualify for ranking."""
    if payload.get("execution_status") != "COMPLETE":
        raise ValueError("expected a COMPLETE replay cell")
    details = payload.get("hit_details")
    if not isinstance(details, list) or not details:
        raise ValueError("COMPLETE replay cell has no scored ticket evidence")
    versions: set[str | None] = set()
    for detail in cast(list[object], details):
        if not isinstance(detail, dict):
            raise ValueError("invalid scored ticket evidence")
        fields = cast(dict[str, object], detail)
        if "prize_rule_version" not in fields:
            versions.add(None)
            continue
        version = fields["prize_rule_version"]
        if not isinstance(version, str) or not version.strip():
            raise ValueError("invalid scored ticket prize_rule_version")
        versions.add(version)
    if len(versions) != 1:
        raise ValueError("run contains multiple prize_rule_version values")
    return next(iter(versions))


def _replay_cell_semantics_match(
    previous: JsonObject,
    strategy: ReplayStrategy,
    *,
    expected_native_ticket_count: int,
) -> bool:
    """Check stored identity against this target's resolved native ticket count.

    ``strategy.native_ticket_count`` is the fixed count for legacy adapters and
    the declared maximum for bounded variable-budget adapters. The adapter's
    per-target resolver is therefore authoritative when present; comparing a
    stored variable count to the strategy maximum would reject valid reuse.
    """

    if previous.get("strategy_fingerprint") != strategy.fingerprint:
        return False
    if (
        type(expected_native_ticket_count) is not int
        or not 1 <= expected_native_ticket_count <= strategy.native_ticket_count
    ):
        return False
    previous_count = previous.get("expected_native_ticket_count")
    # Legacy rows without the count remain compatible. Present values must be
    # exact integers and match the current target contract; bool is not a count.
    return previous_count is None or (
        type(previous_count) is int and previous_count == expected_native_ticket_count
    )


def _require_compatible_historical_scoring_identity(
    lottery_type: LotteryType,
    target_draw_id: str,
    previous: JsonObject,
) -> None:
    """Reject a COMPLETE Big Lotto result that lacks this scorer's identity."""
    if lottery_type is not LotteryType.BIG_LOTTO:
        return
    expected_rule_id = (
        HISTORICAL_BIG_LOTTO_RULE_O_ID
        if int(target_draw_id) < era_scorer.BOUNDARY
        else HISTORICAL_BIG_LOTTO_CURRENT_RULE_ID
    )
    details: object = previous.get("hit_details")
    detail_list = cast(list[object], details) if isinstance(details, list) else None
    compatible = (
        detail_list is not None
        and bool(detail_list)
        and all(
            _has_compatible_historical_scoring_identity(detail, expected_rule_id)
            for detail in detail_list
        )
    )
    if not compatible:
        observed: list[tuple[object, object] | None] | None = None
        if detail_list is not None:
            observed = []
            for detail in detail_list:
                if isinstance(detail, dict):
                    detail_values = cast(dict[str, object], detail)
                    observed.append(
                        (
                            detail_values.get("historical_rule_id"),
                            detail_values.get("scorer_version"),
                        )
                    )
                else:
                    observed.append(None)
        raise ValueError(
            "CONFLICT: COMPLETE BIG_LOTTO result has missing or incompatible historical "
            f"scoring identity for target_draw_id={target_draw_id!r}; "
            f"expected rule_id={expected_rule_id!r}, "
            f"scorer_version={HISTORICAL_BIG_LOTTO_SCORER_VERSION!r}; "
            f"observed={observed!r}; refusing unsafe reuse"
        )


def _has_compatible_historical_scoring_identity(
    detail: object,
    expected_rule_id: str,
) -> bool:
    if not isinstance(detail, dict):
        return False
    detail_values = cast(dict[str, object], detail)
    return (
        detail_values.get("historical_rule_id") == expected_rule_id
        and detail_values.get("scorer_version") == HISTORICAL_BIG_LOTTO_SCORER_VERSION
    )


def identity(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


@dataclass(frozen=True)
class BackfillSelection:
    start_date: date | None = None
    end_date: date | None = None
    latest: int | None = None
    all_draws: bool = False

    def __post_init__(self) -> None:
        if self.latest is not None and (type(self.latest) is not int or self.latest < 1):
            raise ValueError("latest must be a positive integer")
        if self.start_date and self.end_date and self.start_date > self.end_date:
            raise ValueError("start_date must not exceed end_date")
        modes = sum(
            (
                self.latest is not None,
                self.all_draws,
                self.start_date is not None or self.end_date is not None,
            )
        )
        if modes != 1:
            raise ValueError("select exactly one of latest, date range, or all draws")

    def select(self, draws: tuple[ReplayDraw, ...]) -> tuple[ReplayDraw, ...]:
        selected = tuple(
            d
            for d in draws
            if (self.start_date is None or d.draw_date >= self.start_date)
            and (self.end_date is None or d.draw_date <= self.end_date)
        )
        if self.latest is not None:
            if len(selected) < self.latest:
                raise ValueError(f"requested {self.latest} targets; only {len(selected)} available")
            selected = selected[-self.latest :]
        if not selected:
            raise ValueError("selection contains no target draws")
        return selected


class BackfillStore(Protocol):
    def prepare(self, manifest: JsonObject) -> None: ...
    def lookup(self, cell_identity: str) -> JsonObject | None: ...
    def lookup_many(self, cell_identities: tuple[str, ...]) -> dict[str, JsonObject]: ...
    def lookup_many_by_unique_keys(
        self,
        keys: tuple[tuple[str, str, str, str, str, str], ...],
    ) -> dict[tuple[str, str, str, str, str, str], JsonObject]: ...
    def lookup_complete_by_logical_keys(
        self,
        keys: tuple[tuple[str, str, str, str], ...],
    ) -> dict[tuple[str, str, str, str], tuple[JsonObject, ...]]: ...
    def save(self, run_id: str, result: JsonObject, *, attempted: bool = True) -> None: ...
    def save_many(self, run_id: str, results: tuple[JsonObject, ...]) -> None: ...
    def summary(self, run_id: str) -> JsonObject: ...


class _OutcomeBlindAdapter:
    """Only the evaluator receives the real target's winning numbers.

    ReplayDraw requires a nonempty number tuple. Zero is an impossible lottery
    number and is an explicit redaction sentinel, never a fabricated outcome.
    Current native adapters consume history only; target-native count resolvers
    still receive the target's public ID/date.
    """

    def __init__(self, adapter: HistoricalReplayAdapter) -> None:
        self._adapter = adapter
        self.lottery_type = adapter.lottery_type

    def generate(
        self, strategy: ReplayStrategy, history: tuple[ReplayDraw, ...], target: ReplayDraw
    ) -> tuple[ReplayTicket, ...]:
        return self._adapter.generate(strategy, history, self._redact(target))

    def expected_native_ticket_count(
        self, strategy: ReplayStrategy, history: tuple[ReplayDraw, ...], target: ReplayDraw
    ) -> int:
        resolver = getattr(self._adapter, "expected_native_ticket_count", None)
        if callable(resolver):
            count = resolver(strategy, history, self._redact(target))
            if type(count) is not int or not 1 <= count <= strategy.native_ticket_count:
                raise ValueError("invalid native ticket count")
            return count
        return strategy.native_ticket_count

    def evaluate(
        self, strategy: ReplayStrategy, ticket: ReplayTicket, target: ReplayDraw
    ) -> ReplayEvaluation:
        return self._adapter.evaluate(strategy, ticket, target)

    @staticmethod
    def _redact(target: ReplayDraw) -> ReplayDraw:
        return replace(target, main_numbers=(0,), special_number=None)


def requires_weighted_subset_cohort(strategy_id: str) -> bool:
    """A structural variant inherits the exact same pinned cohort as its parent."""
    from lottolab.application.biglotto_structural_variants import STRUCTURAL_SUFFIX
    from lottolab.strategies.adapters.biglotto_causal_weighted_subset_odds import (
        WEIGHTED_SUBSET_IDS,
    )

    return strategy_id.removesuffix(STRUCTURAL_SUFFIX) in WEIGHTED_SUBSET_IDS


class ReplayBackfill:
    def __init__(
        self,
        *,
        adapter: HistoricalReplayAdapter,
        strategies: tuple[ReplayStrategy, ...],
        draws: tuple[ReplayDraw, ...],
        source_identity: str,
        store: BackfillStore,
        execution_version: str,
        source_hash: str | None = None,
        strategy_sources: JsonObject | None = None,
        source_history_provenance_status: str | None = None,
    ) -> None:
        if not draws or not strategies or not source_identity or not execution_version:
            raise ValueError("draws, strategies, source and execution identity are required")
        self.draws = tuple(sorted(draws, key=lambda d: d.sort_key))
        if len({int(d.draw_number) for d in draws}) != len(draws):
            raise ValueError("duplicate numeric draw identity")
        if any(d.lottery_type is not adapter.lottery_type for d in draws):
            raise ValueError("mixed lottery source")
        if len({s.strategy_id for s in strategies}) != len(strategies):
            raise ValueError("duplicate strategy identity")
        if any(s.behavior is ReplayBehavior.LEGACY_NONDETERMINISTIC for s in strategies):
            raise ValueError("unreconstructable stochastic strategies require a pinned seed")
        self.strategies = tuple(sorted(strategies, key=lambda s: s.strategy_id))
        # These research identities are defined over one exact historical cohort.
        # Validate at the Runner boundary, including callers other than the CLI.
        from lottolab.strategies.adapters.biglotto_causal_weighted_subset_odds import (
            COHORT_COUNT,
            COHORT_DRAW_IDS_SHA256,
        )

        self._weighted_cohort = any(
            requires_weighted_subset_cohort(s.strategy_id) for s in strategies
        )
        if self._weighted_cohort:
            ordered_ids = "".join(f"{d.draw_number}\n" for d in self.draws)
            if (
                adapter.lottery_type is not LotteryType.BIG_LOTTO
                or len(self.draws) != COHORT_COUNT
                or hashlib.sha256(ordered_ids.encode("utf-8")).hexdigest() != COHORT_DRAW_IDS_SHA256
            ):
                raise ValueError("weighted-subset replay requires its exact 1317-draw cohort")
        self.lottery_type = adapter.lottery_type
        self.source_identity = source_identity
        self.dataset_identity = identity(
            {"source": source_identity, "draws": [asdict(d) for d in self.draws]}
        )
        self.execution_version = execution_version
        self.source_hash = source_hash or identity({"source_locator": source_identity})
        self.sources = strategy_sources or {}
        self.source_history_provenance_status = (
            SourceHistoryProvenanceStatus.UNKNOWN
            if source_history_provenance_status is None
            else parse_source_history_provenance_status(source_history_provenance_status)
        )
        self.store = store
        self._blind_adapter = _OutcomeBlindAdapter(adapter)
        self.controller = HistoricalReplayController(self._blind_adapter)

    def manifest(self, selection: BackfillSelection) -> JsonObject:
        targets = selection.select(self.draws)
        if self._weighted_cohort:
            evaluation_ids = {draw.draw_number for draw in self.draws[878:]}
            if any(draw.draw_number not in evaluation_ids for draw in targets):
                raise ValueError("weighted-subset targets must follow the 878-draw warmup")
        manifest: JsonObject = {
            "engine_version": ENGINE_VERSION,
            "execution_version": self.execution_version,
            "lottery_type": self.lottery_type.value,
            "dataset_identity": self.dataset_identity,
            "source_locator": self.source_identity,
            "source_hash": self.source_hash,
            "strategies": [asdict(s) for s in self.strategies],
            "strategy_sources": self.sources,
            "target_draw_ids": [d.draw_number for d in targets],
            "targets": [
                {
                    "draw_number": draw.draw_number,
                    "draw_date": draw.draw_date.isoformat(),
                    "main_numbers": list(draw.main_numbers),
                    "special_numbers": (
                        [] if draw.special_number is None else [draw.special_number]
                    ),
                    "source_identity": self.dataset_identity,
                }
                for draw in targets
            ],
            "source_targets": [
                {
                    "draw_number": draw.draw_number,
                    "draw_date": draw.draw_date.isoformat(),
                    "main_numbers": list(draw.main_numbers),
                    "special_numbers": (
                        [] if draw.special_number is None else [draw.special_number]
                    ),
                    "source_identity": self.dataset_identity,
                }
                for draw in self.draws
            ],
            "target_draw_count": len(targets),
            "expected_cells": len(targets) * len(self.strategies),
            "selection": asdict(selection),
            "missing_draw_ids": _missing_ids(targets),
        }
        manifest["run_id"] = identity(manifest)
        return json.loads(canonical_json(manifest))

    def execute(
        self,
        selection: BackfillSelection,
        *,
        batch_size: int = 25,
        max_cells: int | None = None,
        retry_failed: bool = False,
        progress: Callable[[JsonObject], None] | None = None,
    ) -> JsonObject:
        if type(batch_size) is not int or batch_size < 1 or batch_size > 250:
            raise ValueError("batch_size must be between 1 and 250")
        if max_cells is not None and (type(max_cells) is not int or max_cells < 1):
            raise ValueError("max_cells must be positive")
        manifest = self.manifest(selection)
        run_id = manifest["run_id"]
        selected = selection.select(self.draws)
        logical_keys = tuple(
            (
                self.lottery_type.value,
                strategy.strategy_id,
                strategy.strategy_version,
                target.draw_number,
            )
            for target in selected
            for strategy in self.strategies
        )
        complete_by_logical_key = self.store.lookup_complete_by_logical_keys(logical_keys)
        # No COMPLETE cells yet and an observed legacy cell are distinct states.
        # Never let a later version qualify an earlier unversioned ticket.
        observed_versions: set[str | None] = set()

        def observe_complete(payload: JsonObject) -> None:
            observed_versions.add(_complete_payload_prize_version(payload))
            if len(observed_versions) > 1:
                raise ValueError("run contains multiple prize_rule_version values")

        strategies_by_id = {s.strategy_id: s for s in self.strategies}
        targets_by_id = {d.draw_number: d for d in selected}
        draw_positions = {draw.draw_number: index for index, draw in enumerate(self.draws)}
        for logical_key, previous_results in complete_by_logical_key.items():
            for previous in previous_results:
                previous_execution = previous["execution_version"]
                previous_dataset = previous["dataset_identity"]
                if (
                    previous_execution != self.execution_version
                    or previous_dataset != self.dataset_identity
                ):
                    lottery_type, strategy_id, strategy_version, target_draw_id = logical_key
                    raise ValueError(
                        "COMPLETE replay identity conflict for "
                        f"lottery_type={lottery_type!r}, strategy_id={strategy_id!r}, "
                        f"strategy_version={strategy_version!r}, "
                        f"target_draw_id={target_draw_id!r}: "
                        f"existing execution_version={previous_execution!r}, "
                        f"dataset_identity={previous_dataset!r}; "
                        f"requested execution_version={self.execution_version!r}, "
                        f"dataset_identity={self.dataset_identity!r}; "
                        "refusing unapproved recomputation"
                    )
                lottery_type, strategy_id, strategy_version, target_draw_id = logical_key
                strategy = strategies_by_id[strategy_id]
                target_draw = targets_by_id.get(target_draw_id)
                if target_draw is not None:
                    history = self.draws[: draw_positions[target_draw.draw_number]]
                    expected_k = self._blind_adapter.expected_native_ticket_count(
                        strategy, history, target_draw
                    )
                else:
                    expected_k = strategy.native_ticket_count
                previous_fingerprint = previous.get("strategy_fingerprint")
                previous_k = previous.get("expected_native_ticket_count")
                if not _replay_cell_semantics_match(
                    previous,
                    strategy,
                    expected_native_ticket_count=expected_k,
                ):
                    raise ValueError(
                        f"CONFLICT: replay identity semantic mismatch for "
                        f"lottery_type={lottery_type!r}, strategy_id={strategy_id!r}, "
                        f"strategy_version={strategy_version!r}, "
                        f"target_draw_id={target_draw_id!r}: "
                        f"existing fingerprint={previous_fingerprint!r}, "
                        f"expected_native_ticket_count={previous_k!r}; "
                        f"requested fingerprint={strategy.fingerprint!r}, "
                        f"expected_native_ticket_count={expected_k!r}; "
                        "refusing unsafe reuse of existing cell"
                    )
                _require_compatible_historical_scoring_identity(
                    self.lottery_type, target_draw_id, previous
                )
                observe_complete(previous)

        # Defer prepare until a real ticket has been evaluated. The manifest's
        # prize-rule version must come from the run, not a guessed contract.
        # The cross-version guard above still runs before any persistence.
        prepared = False
        buffered: list[JsonObject] = []
        executed = 0
        existing_skipped = 0
        for batch_start in range(0, len(selected), batch_size):
            batch = selected[batch_start : batch_start + batch_size]
            committed: list[JsonObject] = []
            batch_keys = tuple(
                (
                    self.lottery_type.value,
                    strategy.strategy_id,
                    strategy.strategy_version,
                    self.execution_version,
                    self.dataset_identity,
                    target.draw_number,
                )
                for target in batch
                for strategy in self.strategies
            )
            prior_results = self.store.lookup_many_by_unique_keys(batch_keys)
            for target in batch:
                history = self.draws[: draw_positions[target.draw_number]]
                pending: list[ReplayStrategy] = []
                identities: dict[str, str] = {}
                for strategy in self.strategies:
                    unique_key = (
                        self.lottery_type.value,
                        strategy.strategy_id,
                        strategy.strategy_version,
                        self.execution_version,
                        self.dataset_identity,
                        target.draw_number,
                    )
                    cell_identity = identity(
                        {
                            "dataset_identity": self.dataset_identity,
                            "execution_version": self.execution_version,
                            "lottery_type": self.lottery_type.value,
                            "strategy_id": strategy.strategy_id,
                            "strategy_version": strategy.strategy_version,
                            "target_draw_id": target.draw_number,
                        }
                    )
                    previous = prior_results.get(unique_key)
                    if previous is not None:
                        previous_fingerprint = previous.get("strategy_fingerprint")
                        previous_k = previous.get("expected_native_ticket_count")
                        expected_k = self._blind_adapter.expected_native_ticket_count(
                            strategy, history, target
                        )
                        if not _replay_cell_semantics_match(
                            previous,
                            strategy,
                            expected_native_ticket_count=expected_k,
                        ):
                            raise ValueError(
                                f"CONFLICT: replay identity semantic mismatch for "
                                f"lottery_type={self.lottery_type.value!r}, "
                                f"strategy_id={strategy.strategy_id!r}, "
                                f"strategy_version={strategy.strategy_version!r}, "
                                f"target_draw_id={target.draw_number!r}: "
                                f"existing fingerprint={previous_fingerprint!r}, "
                                f"expected_native_ticket_count={previous_k!r}; "
                                f"requested fingerprint={strategy.fingerprint!r}, "
                                f"expected_native_ticket_count={expected_k!r}; "
                                "refusing unsafe reuse of existing cell"
                            )
                        if not (retry_failed and previous["execution_status"] == "FAILED"):
                            committed.append(previous)
                            existing_skipped += 1
                            continue
                    if max_cells is not None and executed + len(pending) >= max_cells:
                        break
                    identities[strategy.strategy_id] = (
                        previous["cell_identity"] if previous is not None else cell_identity
                    )
                    pending.append(strategy)
                if pending:
                    result = self.controller.execute(
                        HistoricalReplayRequest(
                            lottery_type=self.lottery_type,
                            mode=HistoricalReplayMode.INCREMENTAL_REFRESH,
                            source=ReplaySourceSnapshot(self.lottery_type, history, (target,)),
                            strategies=tuple(pending),
                        )
                    )
                    if len(result.records) != len(pending):
                        raise RuntimeError("controller returned an incomplete target batch")
                    committed.extend(
                        self._payload(record, identities[record.strategy.strategy_id])
                        for record in result.records
                    )
                    executed += len(pending)
                if max_cells is not None and executed >= max_cells:
                    break
            for payload in committed:
                if payload["execution_status"] == "COMPLETE":
                    observe_complete(payload)
            buffered.extend(committed)
            if not prepared and observed_versions:
                manifest.update(
                    ranking_scoring_metadata(
                        self.lottery_type, self.draws, next(iter(observed_versions))
                    )
                )
                manifest["run_id"] = identity({k: v for k, v in manifest.items() if k != "run_id"})
                run_id = manifest["run_id"]
                self.store.prepare(manifest)
                prepared = True
            if prepared and buffered:
                self.store.save_many(run_id, tuple(buffered))
                buffered.clear()
            if progress is not None and executed and prepared:
                progress(self.store.summary(run_id))
            if max_cells is not None and executed >= max_cells:
                break
        if not prepared:
            # Preserve failed and ineligible cells without claiming an unseen
            # scoring version. Ranking correctly treats this manifest as unknown.
            manifest.update(ranking_scoring_metadata(self.lottery_type, self.draws, None))
            manifest["run_id"] = identity({k: v for k, v in manifest.items() if k != "run_id"})
            run_id = manifest["run_id"]
            self.store.prepare(manifest)
            if buffered:
                self.store.save_many(run_id, tuple(buffered))
        summary = self.store.summary(run_id)
        summary["existing_skipped_count"] = existing_skipped
        summary["newly_calculated_count"] = executed
        failed_cells = summary.get("failed_cells", summary.get("failed_count", 0))
        summary["failed_count"] = failed_cells if type(failed_cells) is int else 0
        if progress is not None:
            progress(summary)
        return summary

    def _cells(
        self, selection: BackfillSelection
    ) -> Iterator[tuple[ReplayDraw, tuple[ReplayDraw, ...], ReplayStrategy]]:
        targets = {d.draw_number for d in selection.select(self.draws)}
        for index, target in enumerate(self.draws):
            if target.draw_number in targets:
                history = self.draws[:index]
                for strategy in self.strategies:
                    yield target, history, strategy

    def _payload(self, record: ReplayTargetRecord, cell_identity: str) -> JsonObject:
        cutoff = record.causal_history[-1] if record.causal_history else None
        source = self.sources.get(record.strategy.strategy_id, {})
        if record.status.value == "COMPLETE":
            hit_details = [
                {"ticket_position": ticket.ticket_position, **_evaluation_payload(evaluation)}
                for ticket, evaluation in zip(record.tickets, record.evaluations, strict=True)
            ]
        else:
            hit_details = [_evaluation_payload(evaluation) for evaluation in record.evaluations]
        payload: JsonObject = {
            "cell_identity": cell_identity,
            "engine_version": ENGINE_VERSION,
            "execution_version": self.execution_version,
            "source_history_provenance_status": self.source_history_provenance_status.value,
            "lottery_type": self.lottery_type.value,
            "strategy_id": record.strategy.strategy_id,
            "strategy_version": record.strategy.strategy_version,
            "strategy_fingerprint": record.strategy.fingerprint,
            "strategy_source": source,
            "model_version_or_null": source.get("model_version_or_null"),
            "target_draw_id": record.target.draw_number,
            "target_draw_date": record.target.draw_date.isoformat(),
            "cutoff_draw_id": cutoff.draw_number if cutoff else None,
            "cutoff_draw_date": cutoff.draw_date.isoformat() if cutoff else None,
            "training": {
                "training_status": source.get("training_status", "UNKNOWN"),
                "model_version": source.get("verified_model_version"),
                "training_cutoff": source.get("verified_training_cutoff"),
                "training_artifact_id": source.get("training_artifact_id"),
            },
            "dataset_identity": self.dataset_identity,
            "history_fingerprint": record.history_fingerprint,
            "history_count": len(record.causal_history),
            "expected_native_ticket_count": record.expected_native_ticket_count,
            "predicted_tickets": [asdict(t) for t in record.tickets],
            "winning_numbers": {
                "main_numbers": record.target.main_numbers,
                "special_number": record.target.special_number,
            },
            "hit_details": hit_details,
            "prize_results": [e.prize_tier for e in record.evaluations],
            "combination_success": any(e.is_winner for e in record.evaluations)
            if record.status.value == "COMPLETE"
            else None,
            "execution_status": record.status.value,
            "error_reason": record.reason,
        }
        if cutoff is not None and record.history_fingerprint is not None:
            # Persist the exact causal history snapshot supplied to the
            # replay adapter. This is emitted only for newly executed cells;
            # legacy cells reused from storage remain without this evidence.
            payload["prediction_input"] = {
                "cutoff_draw_id": cutoff.draw_number,
                "cutoff_draw_date": cutoff.draw_date.isoformat(),
                "dataset_identity": self.dataset_identity,
                "history_fingerprint": record.history_fingerprint,
                "history_draw_count": len(record.causal_history),
                "source_identity": f"causal-history:{cell_identity}",
            }
        holdout_size = source.get("training_holdout_size")
        if (
            holdout_size == 50
            and source.get("training_status") == "CAUSAL_FIT_PER_TARGET"
            and record.status.value == "COMPLETE"
        ):
            if len(record.causal_history) <= holdout_size:
                raise ValueError("causal training requires a pre-holdout development prefix")
            training_end = record.causal_history[-holdout_size - 1]
            validation_start = record.causal_history[-holdout_size]
            validation_end = record.causal_history[-1]
            payload["training"].update(
                {
                    "training_cutoff": training_end.draw_date.isoformat(),
                    "training_cutoff_draw_id": training_end.draw_number,
                    "validation_first_draw_id": validation_start.draw_number,
                    "validation_last_draw_id": validation_end.draw_number,
                    "validation_draw_count": holdout_size,
                }
            )
        payload["result_identity"] = identity(payload)
        return json.loads(canonical_json(payload))


def _missing_ids(targets: tuple[ReplayDraw, ...]) -> list[str]:
    """Report interior numeric gaps within a ROC issue year, never invent year-end IDs."""
    missing: list[str] = []
    for left, right in pairwise(targets):
        a, b = int(left.draw_number), int(right.draw_number)
        if a // 1_000_000 == b // 1_000_000 and b > a + 1:
            if b - a > 10_000:
                raise ValueError("implausible draw identity gap")
            missing.extend(str(n).zfill(len(left.draw_number)) for n in range(a + 1, b))
    return missing
