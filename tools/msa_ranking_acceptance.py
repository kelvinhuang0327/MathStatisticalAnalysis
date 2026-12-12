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
import json
import math
import sys
from collections import Counter
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any, Protocol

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


class RankingStore(Protocol):
    def official_ranking_snapshot(self, lottery_type: str, window: str = "FULL") -> Any: ...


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


def _refuse_official_database(database: Path) -> None:
    from lottolab.infrastructure.persistence.project_database_paths import (
        project_database_environment,
    )

    try:
        registered = project_database_environment({}).get("LOTTOLAB_REPLAY_BACKFILL_DB")
    except (OSError, ValueError):
        registered = None
    if registered and Path(registered).resolve() == database.resolve():
        raise SystemExit(
            "refusing the registered official database; copy it first "
            "(cp -c <official> .task-data/_scratch/<name>/) and pass the copy"
        )


def take_snapshot(
    store: RankingStore, lotteries: Iterable[str], windows: Iterable[str]
) -> Snapshot:
    rankings: dict[str, list[dict[str, Any]]] = {}
    for lottery in lotteries:
        for window in windows:
            rankings[f"{lottery}/{window}"] = ranking_items(store, lottery, window)
    return {"rankings": rankings}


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


def compare_snapshots(
    base: Snapshot, new: Snapshot, *, require_rate: bool = False
) -> tuple[int, list[str]]:
    """Compare each window independently. Incomparability takes precedence over rank changes."""
    if not all(isinstance(s.get("rankings"), dict) for s in (base, new)):
        return 2, ["missing or invalid rankings"]
    base_rankings: dict[str, Any] = base["rankings"]
    new_rankings: dict[str, Any] = new["rankings"]
    lines: list[str] = []
    code = 0
    missing = sorted(base_rankings.keys() ^ new_rankings.keys())
    if missing:
        lines.append(f"snapshots cover different rankings: {', '.join(missing)}")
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
            window_code, details = _compare_window(name, before, after)
            lines.extend(details)
        if require_rate:
            valid, summary = _rate_summary(after)
            if valid == 0:
                window_code = 2
            lines.append(f"{name}: {summary} exit={window_code}")
        code = max(code, window_code)
    return code, lines


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    commands = parser.add_subparsers(dest="command", required=True)
    snapshot = commands.add_parser("snapshot", help="read the ranking from a database copy")
    snapshot.add_argument("--db", type=Path, required=True)
    snapshot.add_argument("--out", type=Path, required=True)
    snapshot.add_argument("--lottery", choices=LOTTERIES, action="append")
    snapshot.add_argument("--window", choices=WINDOWS, action="append")
    compare = commands.add_parser("compare", help="compare two snapshots")
    compare.add_argument(
        "--require-rate",
        action="store_true",
        help="require at least one finite numeric rate in [0, 1] per new lottery/window",
    )
    compare.add_argument("base", type=Path)
    compare.add_argument("new", type=Path)
    args = parser.parse_args(argv)
    if args.command == "snapshot":
        from lottolab.infrastructure.persistence.replay_backfill_store import (
            SQLiteBackfillStore,
        )

        database = args.db.expanduser().resolve()
        if not database.is_file():
            raise SystemExit(f"database not found: {database}")
        _refuse_official_database(database)
        store = SQLiteBackfillStore(database, read_only=True)
        result = take_snapshot(store, args.lottery or LOTTERIES, args.window or ("FULL",))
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
    code, lines = compare_snapshots(base, new, require_rate=args.require_rate)
    print("\n".join(lines))
    failure = "NOT COMPARABLE"
    if args.require_rate:
        failure += " OR REQUIRED RATE UNAVAILABLE"
    print({0: "OK: rank order identical", 1: "RANK ORDER CHANGED", 2: failure}[code])
    return code


if __name__ == "__main__":
    sys.exit(main())
