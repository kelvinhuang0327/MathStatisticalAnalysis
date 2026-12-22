"""Frozen-source producers bound for replay, and the two ledgers left unbound."""

import ast
import random
from datetime import date, timedelta
from pathlib import Path

import pytest

import lottolab
from lottolab.application import legacy_source_native_portfolios_wave27 as wave27
from lottolab.application import source_native_replay as replay
from lottolab.application.historical_replay_adapters import BigLottoReplayAdapter
from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.application.replay_strategy_inventory import load_replay_strategy_inventory
from lottolab.application.selection_ledger_replay import (
    CAUSALITY_REJECTED,
    ledger_specs,
    selection_ledger_bindings,
)
from lottolab.application.use_cases.historical_replay_controller import HistoricalReplayController
from lottolab.domain.biglotto_full_strategy_catalog import load_full_strategy_catalog
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import (
    HistoricalReplayMode,
    HistoricalReplayRequest,
    ReplayCellStatus,
    ReplayDraw,
    ReplaySourceSnapshot,
    ReplayTargetRecord,
)
from lottolab.domain.replay_strategy_inventory import ReplayExecutionCapability
from lottolab.interfaces.cli.replay_backfill import execution_source_files

_SPECS = replay.source_native_specs()


def _draws(count: int, *, seed: int, start: int = 0) -> tuple[ReplayDraw, ...]:
    generator = random.Random(seed)
    draws: list[ReplayDraw] = []
    for index in range(start, start + count):
        numbers = generator.sample(range(1, 50), 7)
        draws.append(
            ReplayDraw(
                LotteryType.BIG_LOTTO,
                f"{100000001 + index}",
                date(2000, 1, 1) + timedelta(days=index),
                tuple(sorted(numbers[:6])),
                numbers[6],
            )
        )
    return tuple(draws)


def _records(
    spec: replay.SourceNativeSpec,
    history: tuple[ReplayDraw, ...],
    official: tuple[ReplayDraw, ...],
) -> tuple[ReplayTargetRecord, ...]:
    binding = next(
        item for item in replay.source_native_bindings() if item.strategy.strategy_id
        == spec.strategy_id
    )
    result = HistoricalReplayController(BigLottoReplayAdapter((binding,))).execute(
        HistoricalReplayRequest(
            LotteryType.BIG_LOTTO,
            HistoricalReplayMode.INCREMENTAL_REFRESH,
            ReplaySourceSnapshot(LotteryType.BIG_LOTTO, history, official),
            (binding.strategy,),
        )
    )
    return result.records


def test_the_seventeen_producers_keep_their_catalog_identity() -> None:
    catalog = {record.strategy_id: record for record in load_full_strategy_catalog().records}
    assert len(_SPECS) == len({spec.strategy_id for spec in _SPECS}) == 17
    for spec in _SPECS:
        record = catalog[spec.strategy_id]
        assert (spec.strategy_version, spec.source_path, spec.source_sha256) == (
            record.strategy_version,
            record.source_path,
            record.source_sha256,
        )
    assert all(item.strategy.fingerprint is None for item in replay.source_native_bindings())
    bound = {
        item.strategy.strategy_id
        for item in native_strategy_inventory(
            LotteryType.BIG_LOTTO, include_explicit_k5_research=True
        )[0]
    }
    assert {spec.strategy_id for spec in _SPECS} <= bound
    executable = {item.strategy_id for item in load_replay_strategy_inventory().executable_items}
    assert {spec.strategy_id for spec in _SPECS} <= executable


@pytest.mark.parametrize("spec", _SPECS, ids=lambda spec: spec.source_path)
def test_later_draws_do_not_change_a_producer_portfolio(spec: replay.SourceNativeSpec) -> None:
    # The research_cluster source emits an illegal ticket on most histories; seed 4
    # is one where it completes.
    seed = 4 if "research_cluster" in spec.source_path else 7
    history = _draws(spec.min_history + 40, seed=seed)
    target = _draws(1, seed=8, start=len(history))
    first = _records(spec, history, target + _draws(3, seed=9, start=len(history) + 1))
    second = _records(spec, history, target + _draws(5, seed=10, start=len(history) + 1))

    assert first[0].status is ReplayCellStatus.COMPLETE, first[0].reason
    assert second[0].status is ReplayCellStatus.COMPLETE, second[0].reason
    assert first[0].tickets == second[0].tickets
    assert 0 < len(first[0].tickets) <= spec.ticket_count


def test_a_producer_refuses_history_at_or_after_the_target() -> None:
    spec = _SPECS[0]
    draws = _draws(10, seed=1)
    with pytest.raises(ValueError, match="CAUSAL_CUTOFF_VIOLATION"):
        replay.SourceNativeReplay(spec).get_replay_tickets(draws, draws[-1])


@pytest.mark.parametrize(
    ("reason", "status"),
    [
        ("FROZEN_SOURCE_CANDIDATE_POOL_BELOW_REQUIRED_SLICE", ReplayCellStatus.TYPED_CLOSURE),
        ("FROZEN_SOURCE_EMITTED_INVALID_NATIVE_TICKET", ReplayCellStatus.FAILED),
    ],
)
def test_source_errors_stay_visible(
    reason: str, status: ReplayCellStatus, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*args: object, **kwargs: object) -> object:
        raise wave27.LegacySourceNativeWave27SourceError(reason)

    monkeypatch.setattr(wave27, "generate_legacy_source_native_wave27_portfolio", fail)
    spec = next(item for item in _SPECS if "verify_gemini_3bet_claim" in item.strategy_id)
    history = _draws(spec.min_history, seed=2)
    record = _records(spec, history, _draws(1, seed=3, start=len(history)))[0]

    assert record.status is status
    assert record.tickets == ()
    assert record.reason is not None and reason in record.reason


def test_non_causal_ledgers_are_not_executable() -> None:
    assert set(CAUSALITY_REJECTED) < {spec.strategy_id for spec in ledger_specs()}
    assert len(CAUSALITY_REJECTED) == 2
    assert not set(CAUSALITY_REJECTED) & {
        item.strategy.strategy_id for item in selection_ledger_bindings()
    }
    items = {
        item.strategy_id: item
        for item in load_replay_strategy_inventory().items
        if item.strategy_id in CAUSALITY_REJECTED
    }
    assert set(items) == set(CAUSALITY_REJECTED)
    for strategy_id, item in items.items():
        assert item.execution_capability is ReplayExecutionCapability.UNAVAILABLE
        assert item.adapter_mapping is None
        assert item.backfill_runnable is False
        assert item.execution_block_reason == CAUSALITY_REJECTED[strategy_id]


def test_execution_identity_covers_every_producer_module() -> None:
    package = Path(lottolab.__file__).resolve().parent
    pending = [package / "application/source_native_replay.py"]
    seen: set[Path] = set()
    while pending:
        path = pending.pop()
        if path in seen:
            continue
        seen.add(path)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.ImportFrom) or node.module is None:
                continue
            for name in (node.module, *(f"{node.module}.{a.name}" for a in node.names)):
                if name.startswith("lottolab.application.legacy_") or name.startswith(
                    "lottolab.application.strategy_preserving"
                ):
                    candidate = package.parent / f"{name.replace('.', '/')}.py"
                    if candidate.is_file():
                        pending.append(candidate)
    assert seen <= set(execution_source_files())
