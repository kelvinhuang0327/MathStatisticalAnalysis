#!/usr/bin/env python3
"""Read-only real-data acceptance for PRs that change the official ranking.

AGENTS.md asks for one read-only run on an APFS copy of the official database
before a ranking-changing PR leaves Draft. This tool makes that two commands:

    # in a main checkout, then again in the PR checkout, same database copy
    msa_ranking_acceptance.py snapshot --db <copy.db> --out main.json
    msa_ranking_acceptance.py snapshot --db <copy.db> --out pr.json
    msa_ranking_acceptance.py compare [--require-rate] main.json pr.json

``snapshot`` opens the database read-only (``mode=ro``) and computes the same
ranking items as ``GET /api/v1/replay-backfill/official-ranking`` for each
lottery and window asked for. It refuses the registered official database
itself, so it only ever reads a copy. ``compare`` lists rank-order changes,
fields that appeared or disappeared, and value changes per strategy; exit
code 0 means the rank order is identical, 1 means it changed, 2 means the
snapshots are incomparable or a required rate is unavailable. --require-rate
checks only numeric availability in each new ranking. Legacy success_rate
is compared as an ordinary field and never qualifies as a current rate.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast

if TYPE_CHECKING:
    from tools.msa_scratch_clone_guard import TemporaryApfsReadonlyScratchDbClone

LOTTERIES = ("BIG_LOTTO", "POWER_LOTTO", "DAILY_539")
WINDOWS = ("FULL", "RECENT_750", "RECENT_300", "RECENT_50")
_IDENTITY_FIELDS = (
    "strategy_id",
    "strategy_version",
    "execution_version",
    "dataset_identity",
    "run_id",
    "ticket_count",
    "scope_status",
)

type Snapshot = dict[str, Any]
type Items = list[dict[str, Any]]
# Keys are local to one lottery/window. An absent field differs from an explicit null.
type StrategyKey = tuple[tuple[str, str | int | None], ...]


@dataclasses.dataclass
class ExactExpectationCacheUsage:
    hits: int = 0
    misses: int = 0


def _clear_exact_expectation_result_cache(module: Any) -> None:
    module._geometry_probability.cache_clear()


@contextmanager
def track_exact_expectation_cache_usage() -> Generator[ExactExpectationCacheUsage]:
    """Count the persistent cache lookups made during one ranking calculation."""
    from lottolab.application import replay_official_ranking

    module: Any = replay_official_ranking
    original: Callable[..., Any] = module._persistent_exact_expectation
    usage = ExactExpectationCacheUsage()

    def counted(key: Any, ticket_count: int) -> Any:
        result = original(key, ticket_count)
        if result is None:
            usage.misses += 1
        else:
            usage.hits += 1
        return result

    _clear_exact_expectation_result_cache(module)
    module._persistent_exact_expectation = counted
    try:
        yield usage
    finally:
        module._persistent_exact_expectation = original
        _clear_exact_expectation_result_cache(module)


def exact_expectation_cache_result(
    status: dict[str, Any], usage: ExactExpectationCacheUsage
) -> dict[str, Any]:
    result = dict(status)
    result["hits"] = usage.hits
    result["misses"] = usage.misses
    if status.get("state") == "ACTIVE":
        if usage.misses:
            result["state"] = "PARTIAL" if usage.hits else "MISS"
        elif usage.hits == 0:
            result["state"] = "NOT_USED"
    return result


def print_exact_expectation_cache_usage(status: dict[str, Any]) -> None:
    print(
        "精確期望快取實際使用: "
        f"state={status['state']} hits={status['hits']} misses={status['misses']}",
        file=sys.stderr,
    )
    if status["misses"] > 0:
        print(
            "提醒: 可用 tools/msa_build_exact_expectation_cache.py 補齊未命中的快取群組。",
            file=sys.stderr,
        )


class RankingStore(Protocol):
    def official_ranking_snapshot(
        self,
        lottery_type: str,
        window: str = "FULL",
        *,
        selection_projection: Any | None = None,
    ) -> Any: ...


def _strategy_key(item: dict[str, Any]) -> StrategyKey:
    if "strategy_id" not in item or "strategy_version" not in item:
        raise ValueError("missing strategy_id or strategy_version")
    key = tuple((field, item[field]) for field in _IDENTITY_FIELDS if field in item)
    for field, value in key:
        if value is not None and type(value) not in (str, int):
            raise ValueError(f"invalid identity value for {field}")
    return key


def _label(key: StrategyKey) -> str:
    # Keep the original display for simple legacy keys only.
    if len(key) == 2 and all(isinstance(v, str) and "@" not in v for _, v in key):
        return f"{key[0][1]}@{key[1][1]}"
    return ", ".join(f"{field}={value!r}" for field, value in key)


def _positions(
    items: Items, name: str, schemas: dict[StrategyKey, tuple[str, ...]]
) -> dict[StrategyKey, int]:
    lottery, _, window = name.partition("/")
    if not lottery or not window or "/" in window:
        raise ValueError("expected lottery/window")
    positions: dict[StrategyKey, int] = {}
    for rank, item in enumerate(items, 1):
        if item.get("lottery_type", lottery) != lottery or item.get("window", window) != window:
            raise ValueError(f"lottery/window mismatch at row {rank}")
        key = _strategy_key(item)
        if key in positions:
            raise ValueError(
                f"duplicate identity at rows {positions[key]} and {rank}: {_label(key)}"
            )
        # A shared strategy/version must supply the same discriminators on both sides.
        fields = tuple(field for field, _ in key)
        if schemas.setdefault(key[:2], fields) != fields:
            raise ValueError(f"incompatible identity fields for {_label(key[:2])}")
        positions[key] = rank
    return positions


def ranking_items(store: RankingStore, lottery: str, window: str) -> list[dict[str, Any]]:
    """The official-ranking API's ``items`` for one lottery and window."""
    from lottolab.application.replay_official_ranking import aggregate_ranking
    from lottolab.application.replay_strategy_inventory import load_replay_strategy_inventory

    names = {
        (item.strategy_id, item.strategy_version or ""): item.display_name
        for item in load_replay_strategy_inventory().items
        if item.lottery_type.value == lottery
    }
    with store.official_ranking_snapshot(lottery, window) as (targets, cells, lineage):
        diagnostics: list[Any] = []
        return aggregate_ranking(
            lottery,
            window,
            targets,
            cells,
            names,
            run_diagnostics=diagnostics,
            lineage_resolutions=lineage,
        )


def _refuse_official_database(
    database: Path, *, pre_import_clone: TemporaryApfsReadonlyScratchDbClone | None = None
) -> None:
    from lottolab.infrastructure.persistence.project_database_paths import (
        canonical_project_root,
        project_database_environment,
    )

    try:
        bindings = project_database_environment({})
        registered = bindings.get("LOTTOLAB_REPLAY_BACKFILL_DB")
    except (OSError, ValueError) as exc:
        raise SystemExit(f"cannot identify registered official database: {exc}") from exc
    if not registered:
        raise SystemExit("cannot identify registered official database")
    try:
        same = database.samefile(Path(registered))
    except OSError as exc:
        raise SystemExit(f"cannot identify registered official database: {exc}") from exc
    if same:
        raise SystemExit(
            "refusing the registered official database; copy it first "
            "with tools/msa_scratch_clone_guard.py and pass the copy"
        )
    try:
        scratch = (canonical_project_root() / ".task-data" / "_scratch").resolve()
        resolved = database.resolve(strict=True)
        if not resolved.is_relative_to(scratch) or resolved == scratch:
            raise ValueError("database copy must be inside the project scratch directory")
        if "b649" in str(resolved).casefold() or any(
            part.casefold() == "lotterynew" for part in resolved.parts
        ):
            raise ValueError("database copy uses a forbidden scratch path")
        for selected in bindings.values():
            if database.samefile(Path(selected)):
                raise ValueError("database is a registered database")
        if database.stat().st_mode & 0o222:
            raise ValueError("scratch copy must be read-only")
        holder = Path(f"{database}.holder.json")
        if holder.is_symlink() or not holder.is_file():
            raise ValueError("clone holder record is unavailable")
        record: Any = json.loads(holder.read_text(encoding="utf-8"))
        if not isinstance(record, dict):
            raise ValueError("invalid clone holder record")
        record = cast(dict[str, Any], record)
        if not isinstance(record.get("source_path"), str):
            raise ValueError("invalid clone holder record")
        if pre_import_clone is not None:
            if not pre_import_clone.matches_pre_import_copy(database, Path(registered), record):
                raise ValueError("clone does not match the verified pre-import copy")
            return
        if not Path(record["source_path"]).samefile(Path(registered)):
            raise ValueError("clone source does not match registered database")
        source_size_bytes = record.get("source_size_bytes")
        if not isinstance(source_size_bytes, int) or isinstance(source_size_bytes, bool):
            raise ValueError("invalid clone holder source size")
        if Path(record["source_path"]).stat().st_size != source_size_bytes:
            raise ValueError("registered source size changed since clone creation")
    except (OSError, ValueError, TypeError) as exc:
        raise SystemExit(f"cannot verify database copy: {exc}") from exc


def take_snapshot(
    store: RankingStore,
    lotteries: Iterable[str],
    windows: Iterable[str],
    *,
    cache_status: dict[str, Any] | None = None,
) -> Snapshot:
    rankings: dict[str, list[dict[str, Any]]] = {}
    selected_status = exact_expectation_cache_status() if cache_status is None else cache_status
    with track_exact_expectation_cache_usage() as usage:
        for lottery in lotteries:
            for window in windows:
                rankings[f"{lottery}/{window}"] = ranking_items(store, lottery, window)
    final_status = exact_expectation_cache_result(selected_status, usage)
    print_exact_expectation_cache_usage(final_status)
    return {"rankings": rankings, "exact_expectation_cache": final_status}


def exact_expectation_cache_status() -> dict[str, Any]:
    """Resolve, validate, and configure the cache selected for this calculation."""
    from lottolab.application.replay_official_ranking import (
        EXACT_EXPECTATION_CACHE_DB_ENV,
        EXACT_EXPECTATION_CACHE_TABLE,
        configure_exact_expectation_cache,
        open_exact_expectation_cache_read_only,
    )
    from lottolab.infrastructure.persistence.project_database_paths import (
        project_database_environment,
    )

    # A request with no cache or a rejected override must not inherit a prior
    # cache connection when a process handles more than one request.
    configure_exact_expectation_cache(None)
    try:
        path = project_database_environment(os.environ).get(EXACT_EXPECTATION_CACHE_DB_ENV)
    except (OSError, TypeError, ValueError) as exc:
        return {"state": "REJECTED", "reason": str(exc)}
    if not path:
        return {"state": "ABSENT"}

    try:
        resolved = Path(path).expanduser().resolve(strict=True)
        connection = open_exact_expectation_cache_read_only(resolved)
        try:
            row = connection.execute(
                f"SELECT COUNT(*) FROM {EXACT_EXPECTATION_CACHE_TABLE}"
            ).fetchone()
            if row is None or type(row[0]) is not int:
                raise ValueError("could not count exact expectation cache rows")
            entries = row[0]
        finally:
            connection.close()
    except (OSError, sqlite3.Error, TypeError, ValueError, ZeroDivisionError) as exc:
        return {"state": "REJECTED", "path": str(path), "reason": str(exc)}
    configure_exact_expectation_cache(resolved)
    return {"state": "ACTIVE", "path": str(resolved), "entries": entries}


def _registered_exact_expectation_cache_path() -> Path | None:
    """Return the configured cache path without an explicit environment override."""
    from lottolab.application.replay_official_ranking import EXACT_EXPECTATION_CACHE_DB_ENV
    from lottolab.infrastructure.persistence.project_database_paths import (
        project_database_environment,
    )

    environment = dict(os.environ)
    environment.pop(EXACT_EXPECTATION_CACHE_DB_ENV, None)
    path = project_database_environment(environment).get(EXACT_EXPECTATION_CACHE_DB_ENV)
    return None if not path else Path(path).expanduser().resolve()


def _print_exact_expectation_cache_status(
    status: dict[str, Any], *, warn_for_big_lotto: bool
) -> None:
    state = status["state"]
    if state == "ACTIVE":
        print(
            f"精確期望快取: ACTIVE path={status['path']} entries={status['entries']}",
            file=sys.stderr,
        )
    elif state == "ABSENT":
        print("精確期望快取: ABSENT", file=sys.stderr)
    else:
        path = status.get("path")
        path_note = f" path={path}" if isinstance(path, str) else ""
        print(
            f"精確期望快取: REJECTED{path_note} reason={status['reason']}",
            file=sys.stderr,
        )
    if state != "ACTIVE" and warn_for_big_lotto:
        print(
            "提醒: 大樂透將退回即時計算, FULL 可能超過一小時; "
            "可用 tools/msa_build_exact_expectation_cache.py 重建快取。",
            file=sys.stderr,
        )


_POSITIVE_DRAW_ID_RE = re.compile(r"[0-9]+")


def _max_observed_target_draw_id(
    targets: Sequence[Any], lottery: str, window: str, bound: int
) -> str | None:
    max_draw_num: int | None = None
    max_draw_id: str | None = None
    for index, target in enumerate(targets):
        if not isinstance(target, Mapping):
            raise ValueError(f"{lottery}/{window}: target at index {index} must be a mapping")
        target_map = cast(Mapping[str, Any], target)
        raw_id = target_map.get("target_draw_id")
        if not isinstance(raw_id, str) or not _POSITIVE_DRAW_ID_RE.fullmatch(raw_id):
            raise ValueError(
                f"{lottery}/{window}: invalid target_draw_id at index {index}: {raw_id!r}"
            )
        draw_num = int(raw_id)
        if draw_num <= 0:
            raise ValueError(
                f"{lottery}/{window}: target_draw_id must be positive at index {index}: {raw_id!r}"
            )
        if draw_num > bound:
            raise ValueError(
                f"{lottery}/{window}: target_draw_id {raw_id!r} exceeds selection upper bound "
                f"{bound}"
            )
        if max_draw_num is None or draw_num > max_draw_num:
            max_draw_num = draw_num
            max_draw_id = raw_id
    return max_draw_id


def take_strict_snapshot(
    store: RankingStore,
    lotteries: Iterable[str],
    windows: Iterable[str],
    selection_bounds_path: Path | None = None,
    *,
    cache_status: dict[str, Any] | None = None,
) -> Snapshot:
    selected_status = exact_expectation_cache_status() if cache_status is None else cache_status
    with track_exact_expectation_cache_usage() as usage:
        snapshot = _take_strict_snapshot_data(
            store, lotteries, windows, selection_bounds_path
        )
    final_status = exact_expectation_cache_result(selected_status, usage)
    print_exact_expectation_cache_usage(final_status)
    snapshot["exact_expectation_cache"] = final_status
    return snapshot


def _take_strict_snapshot_data(
    store: RankingStore,
    lotteries: Iterable[str],
    windows: Iterable[str],
    selection_bounds_path: Path | None = None,
) -> Snapshot:
    """Hash the exact bounded ranking inputs in the same transaction as aggregation."""
    from lottolab.application.holdout.promotion import (
        BOUNDARIES,
        DrawReadMode,
        build_selection_bound_projection,
        load_selection_ends,
        selection_upper_bound,
    )
    from lottolab.application.replay_official_ranking import aggregate_ranking
    from lottolab.application.replay_strategy_inventory import load_replay_strategy_inventory

    if getattr(store, "ranking_read_mode", None) != DrawReadMode.EXPERIMENT:
        raise ValueError("strict snapshots require experiment read mode")
    revision = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    bounds_path = BOUNDARIES if selection_bounds_path is None else selection_bounds_path
    selection_ends = load_selection_ends(bounds_path) if selection_bounds_path is not None else None
    rankings: dict[str, Items] = {}
    fingerprints: dict[str, str] = {}
    bounds: dict[str, int] = {}
    max_observed_draw_ids: dict[str, str | None] = {}
    selection_projections: dict[str, dict[str, str]] = {}
    for lottery in lotteries:
        projection = None
        if selection_ends is None:
            bound = selection_upper_bound(lottery, path=bounds_path)
        else:
            selection_end = selection_ends.get(lottery)
            if selection_end is None:
                raise ValueError(f"selection end is not configured for lottery: {lottery}")
            projection = build_selection_bound_projection(
                lottery_type=lottery,
                selection_end_draw_id=selection_end,
            )
            bound = projection.verified_upper_bound(lottery)
            selection_projections[lottery] = {
                "selection_end_draw_id": projection.selection_end_draw_id,
                "upper_bound": str(bound),
            }
        bounds[lottery] = bound
        names = {
            (item.strategy_id, item.strategy_version or ""): item.display_name
            for item in load_replay_strategy_inventory().items
            if item.lottery_type.value == lottery
        }
        for window in windows:
            name = f"{lottery}/{window}"
            snapshot_context = (
                store.official_ranking_snapshot(lottery, window)
                if projection is None
                else store.official_ranking_snapshot(
                    lottery,
                    window,
                    selection_projection=projection,
                )
            )
            with snapshot_context as (targets, cells, lineage):
                max_observed_draw_ids[name] = _max_observed_target_draw_id(
                    targets, lottery, window, bound
                )
                cell_rows = list(cells)
                payload = json.loads(
                    json.dumps(
                        {
                            "targets": targets,
                            "cells": cell_rows,
                            "lineage": [dataclasses.asdict(row) for row in lineage],
                        },
                        default=str,
                    )
                )
                encoded = json.dumps(
                    payload, sort_keys=True, separators=(",", ":"), allow_nan=False
                ).encode()
                fingerprints[name] = hashlib.sha256(encoded).hexdigest()
                rankings[name] = aggregate_ranking(
                    lottery,
                    window,
                    targets,
                    iter(cell_rows),
                    names,
                    run_diagnostics=[],
                    lineage_resolutions=lineage,
                )
    return {
        "rankings": rankings,
        "provenance": {
            "version": 1,
            "revision": revision,
            "mode": "experiment",
            "boundary_isolation": "selection_end_only",
            "bounds": bounds,
            "selection_projections": selection_projections,
            "max_observed_draw_ids": max_observed_draw_ids,
            "fingerprints": fingerprints,
        },
    }


def _fields(items: Items) -> set[str]:
    fields: set[str] = set()
    for item in items:
        fields.update(item)
    return fields


def _field_changed(before: object, after: object) -> bool:
    # JSON booleans must remain distinct from 0 and 1, even where Python equates them.
    if isinstance(before, bool) != isinstance(after, bool):
        return True
    if isinstance(before, float) and isinstance(after, float) and math.isnan(before):
        return not math.isnan(after)
    return before != after


def _compare_window(name: str, old_items: Items, new_items: Items) -> tuple[int, list[str]]:
    schemas: dict[StrategyKey, tuple[str, ...]] = {}
    try:
        old = _positions(old_items, name, schemas)
        new = _positions(new_items, name, schemas)
    except ValueError as exc:
        return 2, [f"{name}: NOT COMPARABLE: {exc}"]

    order_changed = old != new
    if not order_changed:
        lines = [f"{name}: rank order identical ({len(old)} strategies)"]
    else:
        lines = [f"{name}: RANK ORDER CHANGED"]
        for key in old | new:
            if old.get(key) != new.get(key):
                lines.append(f"  {_label(key)}: {old.get(key)} -> {new.get(key)}")

    old_fields, new_fields = _fields(old_items), _fields(new_items)
    for field in sorted(new_fields - old_fields):
        lines.append(f"  field added: {field}")
    for field in sorted(old_fields - new_fields):
        lines.append(f"  field removed: {field}")
    shared = sorted(old_fields & new_fields)
    missing = object()
    for key, rank in new.items():
        if key not in old:
            continue
        before, after = old_items[old[key] - 1], new_items[rank - 1]
        changed = [
            field
            for field in shared
            if _field_changed(before.get(field, missing), after.get(field, missing))
        ]
        if changed:
            lines.append(f"  {_label(key)} changed: {', '.join(changed)}")
    return int(order_changed), lines


def _invalid_rate(item: dict[str, Any]) -> str | None:
    if "rate" not in item:
        return "missing (legacy success_rate)" if "success_rate" in item else "missing"
    rate = item["rate"]
    if rate is None:
        return "null"
    if isinstance(rate, bool):
        return "boolean"
    if not isinstance(rate, (int, float)):
        return "non-numeric"
    if isinstance(rate, float) and not math.isfinite(rate):
        return "non-finite"
    if not 0 <= rate <= 1:
        return "out-of-range"
    return None


def _rate_summary(items: Items | None) -> tuple[int, str]:
    if items is None:
        return 0, "rate valid=0/0 invalid=missing window"
    if not items:
        return 0, "rate valid=0/0 invalid=empty items"
    invalid = Counter(reason for row in items if (reason := _invalid_rate(row)) is not None)
    valid = len(items) - invalid.total()
    reasons = ", ".join(f"{reason}={count}" for reason, count in sorted(invalid.items()))
    return valid, f"rate valid={valid}/{len(items)} invalid={reasons or 'none'}"


def _window_items(rankings: dict[str, Any], name: str) -> Items | None:
    if name not in rankings:
        return None
    if not isinstance(rankings[name], list) or not all(
        isinstance(row, dict) for row in rankings[name]
    ):
        raise ValueError("invalid items")
    return rankings[name]


def _strict_identity(item: dict[str, Any]) -> tuple[StrategyKey, str]:
    key = _strategy_key(item)
    if not all(field in item for field in _IDENTITY_FIELDS):
        raise ValueError("incomplete identity")
    if not isinstance(item["strategy_id"], str) or not item["strategy_id"]:
        raise ValueError("invalid strategy_id")
    if not isinstance(item["strategy_version"], str):
        raise ValueError("invalid strategy_version")
    scope = {
        field: item[field] for field in ("target_ids", "start_date", "end_date") if field in item
    }
    if "target_ids" in scope and (
        not isinstance(scope["target_ids"], list)
        or not all(isinstance(value, str) for value in cast(list[object], scope["target_ids"]))
    ):
        raise ValueError("invalid target_ids")
    for field in ("start_date", "end_date"):
        if field in scope and scope[field] is not None and not isinstance(scope[field], str):
            raise ValueError(f"invalid {field}")
    return key, json.dumps(scope, sort_keys=True, separators=(",", ":"))


def _strict_rows(items: Items, name: str) -> dict[tuple[StrategyKey, str], dict[str, Any]]:
    lottery, separator, window = name.partition("/")
    if not lottery or not separator or not window or "/" in window:
        raise ValueError("expected lottery/window")
    result: dict[tuple[StrategyKey, str], dict[str, Any]] = {}
    for item in items:
        if item.get("lottery_type", lottery) != lottery or item.get("window", window) != window:
            raise ValueError("lottery/window mismatch")
        key = _strict_identity(item)
        if key in result:
            raise ValueError("duplicate identity")
        for field in ("successes", "evaluated", "missing"):
            value = item.get(field)
            if type(value) is not int or value < 0:
                raise ValueError(f"invalid {field} for {_label(key[0])}")
        for field in (
            "rate",
            "baseline",
            "delta",
            "exact_expectation",
            "structural_gain",
            "predictive_gain",
        ):
            value = item.get(field)
            if value is not None and (type(value) not in (int, float) or not math.isfinite(value)):
                raise ValueError(f"invalid {field} for {_label(key[0])}")
        rank = item.get("rank")
        if "rank" not in item or (rank is not None and (type(rank) is not int or rank < 1)):
            raise ValueError(f"invalid rank for {_label(key[0])}")
        if "rate" not in item:
            raise ValueError(f"missing rate for {_label(key[0])}")
        result[key] = item
    return result


def _arithmetic_errors(item: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    successes, evaluated, rate = item["successes"], item["evaluated"], item["rate"]
    if successes > evaluated:
        errors.append("successes > evaluated")
    for field in ("baseline", "exact_expectation"):
        value = item.get(field)
        if value is not None and not 0 <= value <= 1:
            errors.append(f"{field} out of range")
    if rate is not None and (
        not 0 <= rate <= 1
        or evaluated == 0
        or not math.isclose(rate, successes / evaluated, rel_tol=1e-9, abs_tol=1e-9)
    ):
        errors.append("rate != successes / evaluated")
    for field, left, right in (
        ("delta", "rate", "baseline"),
        ("structural_gain", "exact_expectation", "baseline"),
        ("predictive_gain", "rate", "exact_expectation"),
    ):
        value, a, b = item.get(field), item.get(left), item.get(right)
        if (
            value is not None
            and a is not None
            and b is not None
            and not math.isclose(value, a - b, rel_tol=1e-9, abs_tol=1e-9)
        ):
            errors.append(f"{field} != {left} - {right}")
    return errors


def _strict_window(name: str, before: Items, after: Items) -> tuple[int, list[str]]:
    try:
        old, new = _strict_rows(before, name), _strict_rows(after, name)
    except (TypeError, ValueError) as exc:
        return 2, [f"{name}: NOT COMPARABLE: {exc}"]
    lines = [
        f"{name}: valid ranks {sum(x['rank'] is not None for x in old.values())} -> "
        f"{sum(x['rank'] is not None for x in new.values())}"
    ]
    lines.append(f"{name}: base {_rate_summary(before)[1]}; new {_rate_summary(after)[1]}")
    if not old or not any(x["rank"] is not None for x in old.values()):
        return 2, [*lines, f"{name}: NOT COMPARABLE: no valid baseline comparison"]
    code = 0
    if list(old) != list(new):
        lines.append(f"{name}: rank order changed")
        code = 1
    old_fields, new_fields = _fields(before), _fields(after)
    for field in sorted(new_fields - old_fields):
        lines.append(f"  field added: {field}")
    for field in sorted(old_fields - new_fields):
        lines.append(f"  field removed: {field}")
    for key in old.keys() - new.keys():
        lines.append(f"  lost identity: {_label(key[0])} range={key[1]}")
        code = 1
    for key in new.keys() - old.keys():
        lines.append(f"  added identity: {_label(key[0])} range={key[1]}")
        code = 1
    if not any(old[key]["rank"] is not None for key in old.keys() & new.keys()):
        lines.append(f"{name}: NOT COMPARABLE: no shared valid baseline identity")
        code = 2
    for key in old.keys() & new.keys():
        a, b = old[key], new[key]
        absent = object()
        changed = [
            field
            for field in sorted(old_fields | new_fields)
            if _field_changed(a.get(field, absent), b.get(field, absent))
        ]
        if changed:
            lines.append(f"  {_label(key[0])} range={key[1]} changed: {', '.join(changed)}")
        errors = _arithmetic_errors(b)
        if _arithmetic_errors(a):
            lines.append(
                f"  NOT COMPARABLE: {_label(key[0])} range={key[1]} invalid baseline arithmetic"
            )
            code = 2
        for field in (
            "rank",
            "rate",
            "baseline",
            "delta",
            "exact_expectation",
            "structural_gain",
            "predictive_gain",
        ):
            if a.get(field) is not None and b.get(field) is None:
                errors.append(f"{field} became null")
        if a["rank"] is not None and b["rank"] is not None and a["rank"] != b["rank"]:
            errors.append("rank changed")
        if b["evaluated"] < a["evaluated"]:
            errors.append("evaluated decreased")
        if b["missing"] > a["missing"]:
            errors.append("missing increased")
        if a["rate"] is not None and b["rate"] is not None and b["rate"] < a["rate"]:
            errors.append("rate decreased")
        if errors:
            lines.append(
                f"  FAIL: {_label(key[0])} range={key[1]}: {', '.join(errors)}; "
                f"reason={b.get('unknown_reason')!r}"
            )
            code = max(code, 1)
    return code, lines


def _strict_provenance(base: Snapshot, new: Snapshot) -> str | None:
    a, b = base.get("provenance"), new.get("provenance")
    if not isinstance(a, dict) or not isinstance(b, dict):
        return "missing provenance"
    names = set(base["rankings"])
    for p in (cast(dict[str, Any], a), cast(dict[str, Any], b)):
        if p.get("version") != 1 or p.get("mode") != "experiment":
            return "invalid provenance or read mode"
        if not isinstance(p.get("revision"), str) or not re.fullmatch(
            r"[0-9a-f]{40}", p["revision"]
        ):
            return "missing revision"
        hashes = p.get("fingerprints")
        if (
            not isinstance(hashes, dict)
            or set(cast(dict[str, Any], hashes)) != names
            or not all(
                isinstance(x, str) and re.fullmatch(r"[0-9a-f]{64}", x)
                for x in cast(dict[str, Any], hashes).values()
            )
        ):
            return "invalid data fingerprints"
        bounds = p.get("bounds")
        if (
            not isinstance(bounds, dict)
            or set(cast(dict[str, Any], bounds)) != {n.partition("/")[0] for n in names}
            or not all(type(x) is int and x > 0 for x in cast(dict[str, Any], bounds).values())
        ):
            return "invalid read boundaries"
    if a["bounds"] != b["bounds"] or a["fingerprints"] != b["fingerprints"]:
        return "data or read boundaries differ"
    return None


def compare_snapshots(
    base: Snapshot, new: Snapshot, *, require_rate: bool = False, strict: bool = False
) -> tuple[int, list[str]]:
    """Compare each window independently. Incomparability takes precedence over rank changes."""
    if not all(
        isinstance(cast(object, s), dict) and isinstance(s.get("rankings"), dict)
        for s in (base, new)
    ):
        return 2, ["missing or invalid rankings"]
    base_rankings: dict[str, Any] = base["rankings"]
    new_rankings: dict[str, Any] = new["rankings"]
    if not all(isinstance(cast(object, name), str) for name in (*base_rankings, *new_rankings)):
        return 2, ["invalid ranking window names"]
    lines: list[str] = []
    code = 0
    missing = sorted(base_rankings.keys() ^ new_rankings.keys())
    if missing:
        lines.append(f"snapshots cover different rankings: {', '.join(missing)}")
    if strict and not missing:
        reason = _strict_provenance(base, new)
        if reason:
            return 2, [f"NOT COMPARABLE: {reason}"]
        if not base_rankings:
            return 2, ["NOT COMPARABLE: no ranking windows"]
    if require_rate and not new_rankings:
        lines.append("new snapshot has no ranking windows: exit=2")
        code = 2
    for name in sorted(base_rankings.keys() | new_rankings.keys()):
        try:
            before = _window_items(base_rankings, name)
            after = _window_items(new_rankings, name)
        except ValueError as exc:
            lines.append(f"{name}: NOT COMPARABLE: {exc} exit=2")
            code = 2
            continue
        if before is None or after is None:
            window_code = 2
            lines.append(f"{name}: missing window in {'base' if before is None else 'new'}")
        else:
            window_code, details = (
                _strict_window(name, before, after)
                if strict
                else _compare_window(name, before, after)
            )
            lines.extend(details)
        if require_rate:
            valid, summary = _rate_summary(after)
            if valid == 0:
                window_code = 2
            lines.append(f"{name}: {summary} exit={window_code}")
        code = max(code, window_code)
    return code, lines


_STANDARD_FULL_RANKINGS = (
    "BIG_LOTTO/FULL",
    "DAILY_539/FULL",
    "POWER_LOTTO/FULL",
)


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key!r}")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"non-finite JSON number: {value}")


def _reject_non_finite_values(value: Any) -> None:
    if type(value) is float and not math.isfinite(value):
        raise ValueError("non-finite JSON number")
    if isinstance(value, dict):
        for child in cast(dict[str, Any], value).values():
            _reject_non_finite_values(child)
    elif isinstance(value, list):
        for child in cast(list[Any], value):
            _reject_non_finite_values(child)


def _decode_standard_full_snapshot(raw: bytes) -> Snapshot:
    try:
        document = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_json_object,
            parse_constant=_reject_json_constant,
        )
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise ValueError(f"invalid JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise ValueError("expected a standard snapshot object containing only rankings")
    document = cast(dict[str, Any], document)
    if set(document) - {"rankings", "exact_expectation_cache"} or "rankings" not in document:
        raise ValueError("expected a standard snapshot object containing only rankings")
    rankings = document["rankings"]
    if not isinstance(rankings, dict):
        raise ValueError("rankings must be an object")
    rankings = cast(dict[str, Any], rankings)
    names: set[str] = set(rankings)
    required = set(_STANDARD_FULL_RANKINGS)
    if names != required:
        missing = sorted(required - names)
        unexpected = sorted(names - required)
        details: list[str] = []
        if missing:
            details.append(f"missing windows: {', '.join(missing)}")
        if unexpected:
            details.append(f"unexpected windows: {', '.join(unexpected)}")
        raise ValueError("; ".join(details))
    for name in _STANDARD_FULL_RANKINGS:
        rows: Any = rankings[name]
        if not isinstance(rows, list):
            raise ValueError(f"{name} must be a non-empty array")
        rows = cast(list[Any], rows)
        if not rows:
            raise ValueError(f"{name} must be a non-empty array")
        if not all(isinstance(row, dict) for row in rows):
            raise ValueError(f"{name} rows must be objects")
        try:
            _strict_rows(cast(Items, rows), name)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{name}: invalid row structure: {exc}") from exc
    _reject_non_finite_values(document)
    try:
        # Keep all subsequent comparisons within JSON's value model.
        return cast(Snapshot, json.loads(json.dumps(document, allow_nan=False)))
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError(f"invalid JSON values: {exc}") from exc


def _without_exact_expectation_cache_status(raw: bytes) -> bytes:
    """Remove only the top-level cache status while preserving other source bytes."""
    text = raw.decode("utf-8")
    decoder = json.JSONDecoder()
    cursor = 0

    def skip_space(position: int) -> int:
        while position < len(text) and text[position] in " \t\r\n":
            position += 1
        return position

    cursor = skip_space(cursor)
    if cursor >= len(text) or text[cursor] != "{":
        return raw
    cursor = skip_space(cursor + 1)
    fields: list[tuple[str, int, int]] = []
    while cursor < len(text) and text[cursor] != "}":
        field_start = cursor
        key_value, key_end = decoder.raw_decode(text, cursor)
        if not isinstance(key_value, str):
            return raw
        cursor = skip_space(key_end)
        if cursor >= len(text) or text[cursor] != ":":
            return raw
        value_start = skip_space(cursor + 1)
        _, value_end = decoder.raw_decode(text, value_start)
        fields.append((key_value, field_start, value_end))
        cursor = skip_space(value_end)
        if cursor < len(text) and text[cursor] == ",":
            cursor = skip_space(cursor + 1)
            continue
        break

    index = next(
        (i for i, (key, _, _) in enumerate(fields) if key == "exact_expectation_cache"),
        None,
    )
    if index is None or len(fields) < 2:
        return raw
    if index == 0:
        start = fields[index][1]
        end = fields[index + 1][1]
    else:
        start = fields[index - 1][2]
        end = fields[index][2]
    return (text[:start] + text[end:]).encode("utf-8")


def _first_byte_difference(base: bytes, new: bytes) -> int | None:
    for offset, (base_byte, new_byte) in enumerate(zip(base, new, strict=False)):
        if base_byte != new_byte:
            return offset
    return None if len(base) == len(new) else min(len(base), len(new))


def _byte_line_column(raw: bytes, offset: int) -> tuple[int, int]:
    prefix = raw[:offset]
    line = prefix.count(b"\n") + 1
    last_newline = prefix.rfind(b"\n")
    return line, offset - last_newline


def _canonical_full_row(row: dict[str, Any]) -> str:
    return json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _compare_full_bytes_files(base_path: Path, new_path: Path) -> int:
    raw_files: dict[str, bytes | None] = {}
    snapshots: dict[str, Snapshot] = {}
    errors: list[str] = []
    for label, path in (("BASE", base_path), ("NEW", new_path)):
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raw_files[label] = None
            print(f"{label} SHA-256: unavailable")
            errors.append(f"{label}: cannot read {path}: {exc}")
            continue
        raw_files[label] = raw
        print(f"{label} SHA-256: {hashlib.sha256(raw).hexdigest()}")
        try:
            snapshots[label] = _decode_standard_full_snapshot(raw)
        except (TypeError, ValueError, RecursionError) as exc:
            errors.append(f"{label}: invalid standard FULL snapshot: {exc}")
    if errors:
        for error in errors:
            print(error)
        print("NOT COMPARABLE: input validation failed; exit=2")
        return 2

    base_raw = raw_files["BASE"]
    new_raw = raw_files["NEW"]
    if base_raw is None or new_raw is None:
        print("NOT COMPARABLE: input bytes unavailable; exit=2")
        return 2
    base_comparison_raw = _without_exact_expectation_cache_status(base_raw)
    new_comparison_raw = _without_exact_expectation_cache_status(new_raw)
    base_rankings = cast(dict[str, Items], snapshots["BASE"]["rankings"])
    new_rankings = cast(dict[str, Items], snapshots["NEW"]["rankings"])
    all_positions_identical = True
    all_multisets_identical = True
    for name in _STANDARD_FULL_RANKINGS:
        before = base_rankings[name]
        after = new_rankings[name]
        before_rows = [_canonical_full_row(row) for row in before]
        after_rows = [_canonical_full_row(row) for row in after]
        different_positions = 0
        for index in range(max(len(before_rows), len(after_rows))):
            before_row = before_rows[index] if index < len(before_rows) else None
            after_row = after_rows[index] if index < len(after_rows) else None
            if before_row != after_row:
                different_positions += 1
        removed = Counter(before_rows) - Counter(after_rows)
        added = Counter(after_rows) - Counter(before_rows)
        removed_count, added_count = removed.total(), added.total()
        all_positions_identical = all_positions_identical and different_positions == 0
        all_multisets_identical = all_multisets_identical and not removed_count and not added_count
        print(
            f"{name}: rows base={len(before)} new={len(after)}; "
            f"position-different rows={different_positions}; "
            f"complete-row multiset removed={removed_count} added={added_count}"
        )

    first_difference = _first_byte_difference(base_comparison_raw, new_comparison_raw)
    if first_difference is None:
        print("first byte difference: none")
    else:
        base_line, base_column = _byte_line_column(base_raw, first_difference)
        new_line, new_column = _byte_line_column(new_raw, first_difference)
        print(
            f"first byte difference: offset={first_difference} (zero-based); "
            f"base line:byte-column={base_line}:{base_column} "
            f"new line:byte-column={new_line}:{new_column} (one-based)"
        )

    if base_comparison_raw == new_comparison_raw:
        classification = "byte-identical"
    elif all_multisets_identical and all_positions_identical:
        classification = "pure formatting/serialization difference"
    elif all_multisets_identical:
        classification = "position shift/reordering; complete-row multisets identical"
    else:
        classification = "complete-row content/membership difference"
    print(f"classification: {classification}")
    code = 0 if base_comparison_raw == new_comparison_raw else 1
    print(f"byte comparison exit={code}")
    return code


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    commands = parser.add_subparsers(dest="command", required=True)
    snapshot = commands.add_parser("snapshot", help="read the ranking from a database copy")
    snapshot.add_argument("--db", type=Path, required=True)
    snapshot.add_argument("--out", type=Path, required=True)
    snapshot.add_argument("--lottery", choices=LOTTERIES, action="append")
    snapshot.add_argument("--window", choices=WINDOWS, action="append")
    snapshot.add_argument("--strict", action="store_true", help="record bounded input provenance")
    snapshot.add_argument(
        "--require-expectation-cache",
        action="store_true",
        help="refuse to read the database unless the exact expectation cache is active",
    )
    snapshot.add_argument(
        "--selection-bounds",
        type=Path,
        help="optional selection_end-only JSON path for --strict snapshots",
    )
    compare = commands.add_parser("compare", help="compare two snapshots")
    compare.add_argument(
        "--require-rate",
        action="store_true",
        help="require at least one finite numeric rate in [0, 1] per new lottery/window",
    )
    compare.add_argument("base", type=Path)
    compare.add_argument("new", type=Path)
    compare.add_argument(
        "--strict", action="store_true", help="require same bounded data and check regressions"
    )
    compare_full_bytes = commands.add_parser(
        "compare-full-bytes",
        help="compare the exact bytes of valid three-lottery STANDARD FULL snapshots",
    )
    compare_full_bytes.add_argument("base", type=Path)
    compare_full_bytes.add_argument("new", type=Path)
    args = parser.parse_args(argv)
    if args.command == "compare-full-bytes":
        return _compare_full_bytes_files(args.base, args.new)
    if args.command == "snapshot":
        if args.selection_bounds is not None and not args.strict:
            print("NOT COMPARABLE: --selection-bounds requires --strict", file=sys.stderr)
            return 2
        lotteries = args.lottery or LOTTERIES
        cache_status = exact_expectation_cache_status()
        _print_exact_expectation_cache_status(
            cache_status, warn_for_big_lotto="BIG_LOTTO" in lotteries
        )
        if args.require_expectation_cache and cache_status["state"] != "ACTIVE":
            print(
                "--require-expectation-cache: cache is not ACTIVE; refusing before database read",
                file=sys.stderr,
            )
            return 2
        if args.require_expectation_cache:
            selected_path = Path(str(cache_status.get("path", ""))).expanduser().resolve()
            try:
                registered_path = _registered_exact_expectation_cache_path()
            except (OSError, TypeError, ValueError) as exc:
                print(
                    "--require-expectation-cache: cannot verify registered cache path "
                    f"({exc}); refusing before database read",
                    file=sys.stderr,
                )
                return 2
            if registered_path is None or selected_path != registered_path:
                print(
                    "--require-expectation-cache: selected cache is not the registered cache; "
                    "refusing before database read",
                    file=sys.stderr,
                )
                return 2
        from lottolab.infrastructure.persistence.replay_backfill_store import (
            SQLiteBackfillStore,
        )

        database = args.db.expanduser().resolve()
        if not database.is_file():
            raise SystemExit(f"database not found: {database}")
        try:
            _refuse_official_database(database)
        except SystemExit as exc:
            if not args.strict:
                raise
            print(f"NOT COMPARABLE: {exc}", file=sys.stderr)
            return 2
        if args.strict:
            if not args.window:
                print("NOT COMPARABLE: --strict requires an explicit --window", file=sys.stderr)
                return 2
            from lottolab.application.holdout.promotion import DrawReadMode

            store = SQLiteBackfillStore(
                database, read_only=True, ranking_read_mode=DrawReadMode.EXPERIMENT
            )
            try:
                result = take_strict_snapshot(
                    store,
                    lotteries,
                    args.window,
                    selection_bounds_path=args.selection_bounds,
                    cache_status=cache_status,
                )
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                print(f"NOT COMPARABLE: {exc}", file=sys.stderr)
                return 2
        else:
            store = SQLiteBackfillStore(database, read_only=True)
            result = take_snapshot(
                store,
                lotteries,
                args.window or ("FULL",),
                cache_status=cache_status,
            )
        final_cache_status = cast(dict[str, Any], result["exact_expectation_cache"])
        if args.require_expectation_cache and (
            final_cache_status["state"] not in {"ACTIVE", "NOT_USED"}
            or final_cache_status["misses"] > 0
        ):
            print(
                "--require-expectation-cache: at least one exact expectation was not served "
                "by the cache; refusing to write snapshot",
                file=sys.stderr,
            )
            return 2
        args.out.write_text(json.dumps(result, indent=2, sort_keys=True, default=str) + "\n")
        print(f"wrote {args.out} ({len(result['rankings'])} rankings)")
        return 0
    try:
        base = json.loads(args.base.read_text(encoding="utf-8"))
        new = json.loads(args.new.read_text(encoding="utf-8"))
        if not all(isinstance(snapshot, dict) for snapshot in (base, new)):
            raise ValueError("expected a JSON object for each snapshot")
    except (OSError, ValueError) as exc:
        print(f"NOT COMPARABLE: cannot read snapshot: {exc}", file=sys.stderr)
        return 2
    code, lines = compare_snapshots(base, new, require_rate=args.require_rate, strict=args.strict)
    print("\n".join(lines))
    failure = "NOT COMPARABLE"
    if args.require_rate:
        failure += " OR REQUIRED RATE UNAVAILABLE"
    if args.strict:
        print({0: "OK: strict comparison passed", 1: "STRICT COMPARISON FAILED", 2: failure}[code])
    else:
        print({0: "OK: rank order identical", 1: "RANK ORDER CHANGED", 2: failure}[code])
    return code


if __name__ == "__main__":
    sys.exit(main())
