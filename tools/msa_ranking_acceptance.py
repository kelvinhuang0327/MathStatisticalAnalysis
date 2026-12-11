#!/usr/bin/env python3
"""Read-only real-data acceptance for PRs that change the official ranking.

AGENTS.md asks for one read-only run on an APFS copy of the official database
before a ranking-changing PR leaves Draft. This tool makes that two commands:

    # in a main checkout, then again in the PR checkout, same database copy
    msa_ranking_acceptance.py snapshot --db <copy.db> --out main.json
    msa_ranking_acceptance.py snapshot --db <copy.db> --out pr.json
    msa_ranking_acceptance.py compare main.json pr.json

``snapshot`` opens the database read-only (``mode=ro``) and computes the same
ranking items as ``GET /api/v1/replay-backfill/official-ranking`` for each
lottery and window asked for. It refuses the registered official database
itself, so it only ever reads a copy. ``compare`` lists rank-order changes,
fields that appeared or disappeared, and value changes per strategy; exit
code 0 means the rank order is identical, 1 means it changed, 2 means the two
snapshots cover different lotteries or windows.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any, Protocol

LOTTERIES = ("BIG_LOTTO", "POWER_LOTTO", "DAILY_539")
WINDOWS = ("FULL", "RECENT_750", "RECENT_300", "RECENT_50")
_IDENTITY_FIELDS = ("strategy_id", "strategy_version")

type Snapshot = dict[str, Any]


class RankingStore(Protocol):
    def official_ranking_snapshot(self, lottery_type: str, window: str = "FULL") -> Any: ...


def _strategy_key(item: dict[str, Any]) -> str:
    return "@".join(str(item.get(field) or "") for field in _IDENTITY_FIELDS)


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


def _fields(items: list[dict[str, Any]]) -> set[str]:
    fields: set[str] = set()
    for item in items:
        fields.update(item)
    return fields


def compare_snapshots(base: Snapshot, new: Snapshot) -> tuple[int, list[str]]:
    """Exit code and report lines (see the module docstring for the codes)."""
    lines: list[str] = []
    base_rankings: dict[str, list[dict[str, Any]]] = base["rankings"]
    new_rankings: dict[str, list[dict[str, Any]]] = new["rankings"]
    if set(base_rankings) != set(new_rankings):
        missing = sorted(set(base_rankings) ^ set(new_rankings))
        return 2, [f"snapshots cover different rankings: {', '.join(missing)}"]
    order_changed = False
    for name in sorted(base_rankings):
        old_items, new_items = base_rankings[name], new_rankings[name]
        old_order = [_strategy_key(item) for item in old_items]
        new_order = [_strategy_key(item) for item in new_items]
        if old_order == new_order:
            lines.append(f"{name}: rank order identical ({len(old_order)} strategies)")
        else:
            order_changed = True
            lines.append(f"{name}: RANK ORDER CHANGED")
            for key in sorted(set(old_order) | set(new_order)):
                old_rank = old_order.index(key) + 1 if key in old_order else None
                new_rank = new_order.index(key) + 1 if key in new_order else None
                if old_rank != new_rank:
                    lines.append(f"  {key}: {old_rank} -> {new_rank}")
        old_fields = _fields(old_items)
        new_fields = _fields(new_items)
        for field in sorted(new_fields - old_fields):
            lines.append(f"  field added: {field}")
        for field in sorted(old_fields - new_fields):
            lines.append(f"  field removed: {field}")
        old_by_key = {_strategy_key(item): item for item in old_items}
        for item in new_items:
            before = old_by_key.get(_strategy_key(item))
            if before is None:
                continue
            changed = sorted(
                field for field in old_fields & new_fields if before.get(field) != item.get(field)
            )
            if changed:
                lines.append(f"  {_strategy_key(item)} changed: {', '.join(changed)}")
    return (1 if order_changed else 0), lines


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    commands = parser.add_subparsers(dest="command", required=True)
    snapshot = commands.add_parser("snapshot", help="read the ranking from a database copy")
    snapshot.add_argument("--db", type=Path, required=True)
    snapshot.add_argument("--out", type=Path, required=True)
    snapshot.add_argument("--lottery", choices=LOTTERIES, action="append")
    snapshot.add_argument("--window", choices=WINDOWS, action="append")
    compare = commands.add_parser("compare", help="compare two snapshots")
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
    base = json.loads(args.base.read_text(encoding="utf-8"))
    new = json.loads(args.new.read_text(encoding="utf-8"))
    code, lines = compare_snapshots(base, new)
    print("\n".join(lines))
    print({0: "OK: rank order identical", 1: "RANK ORDER CHANGED", 2: "NOT COMPARABLE"}[code])
    return code


if __name__ == "__main__":
    sys.exit(main())
