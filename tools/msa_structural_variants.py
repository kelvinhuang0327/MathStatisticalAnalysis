#!/usr/bin/env python3
"""Read-only structural ("_layout") variants of every Big Lotto strategy's latest tickets.

Reads a replay backfill database (pass a copy of the formal database), takes each
Big Lotto strategy's most recent COMPLETE cell in one run, and prints, next to the
original tickets, a structural variant named ``<strategy_id>_layout``: the same
preferred numbers on the best-known layout for that ticket count, with both exact
win probabilities. The ranking and the database are not touched.

Usage:
    msa_structural_variants.py --database COPY.db [--run-id RUN]
        [--strategy-id ID ...] [--definition OFFICIAL_ANY_PRIZE] [--table]
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import cast

from lottolab.application.biglotto_layout_catalog import OFFICIAL_ANY_PRIZE, WIN_DEFINITIONS
from lottolab.application.biglotto_structural_variants import (
    StructuralVariant,
    UnsupportedPortfolio,
    structural_variants,
)

LATEST_CELLS_SQL = """
SELECT c.strategy_id, c.cell_identity, c.target_draw_id
FROM replay_backfill_cells AS c
JOIN replay_backfill_run_cells AS rc ON rc.cell_identity = c.cell_identity
WHERE rc.run_id = ? AND c.lottery_type = 'BIG_LOTTO' AND c.execution_status = 'COMPLETE'
ORDER BY c.strategy_id, c.target_draw_date DESC, c.target_draw_id DESC
"""
TICKETS_SQL = (
    "SELECT main_numbers_json FROM replay_backfill_tickets "
    "WHERE cell_identity = ? ORDER BY ticket_position"
)


class InputError(ValueError):
    pass


def open_read_only(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True)
    connection.execute("PRAGMA query_only = ON")
    return connection


def latest_run_id(connection: sqlite3.Connection) -> str:
    row = connection.execute(
        "SELECT run_id FROM replay_backfill_runs ORDER BY created_at DESC, run_id DESC LIMIT 1"
    ).fetchone()
    if row is None:
        raise InputError("the database has no replay backfill runs")
    return str(row[0])


def _ticket(raw: object) -> tuple[int, ...]:
    parsed: object = json.loads(str(raw))
    if not isinstance(parsed, list) or any(
        type(number) is not int for number in cast(list[object], parsed)
    ):
        raise InputError("ticket main_numbers_json must be a JSON array of integers")
    return tuple(cast(list[int], parsed))


def latest_portfolios(
    connection: sqlite3.Connection, *, run_id: str, strategy_ids: frozenset[str] | None
) -> tuple[dict[str, tuple[tuple[int, ...], ...]], dict[str, str]]:
    """Return each strategy's latest tickets and the draw they were made for."""
    portfolios: dict[str, tuple[tuple[int, ...], ...]] = {}
    draws: dict[str, str] = {}
    for strategy_id, cell_identity, draw_id in connection.execute(LATEST_CELLS_SQL, (run_id,)):
        sid = str(strategy_id)
        if sid in portfolios or (strategy_ids is not None and sid not in strategy_ids):
            continue
        tickets = tuple(
            _ticket(raw) for (raw,) in connection.execute(TICKETS_SQL, (cell_identity,))
        )
        if tickets:
            portfolios[sid] = tickets
            draws[sid] = str(draw_id)
    return portfolios, draws


def _percent(value: object) -> float:
    return round(float(cast(float, value)) * 100, 4)


def variant_json(variant: StructuralVariant, draw_id: str) -> dict[str, object]:
    return {
        "source_strategy_id": variant.source_strategy_id,
        "strategy_id": variant.strategy_id,
        "target_draw_id": draw_id,
        "ticket_count": variant.ticket_count,
        "original_win_probability_percent": _percent(variant.original_probability),
        "structural_win_probability_percent": _percent(variant.structural_probability),
        "random_win_probability_percent": _percent(variant.random_probability),
        "gain_percentage_points": _percent(variant.gain),
        "original_tickets": [list(ticket) for ticket in variant.original_tickets],
        "tickets": [list(ticket) for ticket in variant.tickets],
    }


def payload_json(
    *,
    run_id: str,
    definition: str,
    variants: Sequence[StructuralVariant],
    unsupported: Sequence[UnsupportedPortfolio],
    draws: dict[str, str],
) -> dict[str, object]:
    ordered = sorted(variants, key=lambda variant: (-variant.gain, variant.source_strategy_id))
    return {
        "run_id": run_id,
        "definition": definition,
        "variants": [
            variant_json(variant, draws[variant.source_strategy_id]) for variant in ordered
        ],
        "unsupported": [
            {
                "source_strategy_id": item.source_strategy_id,
                "ticket_count": item.ticket_count,
                "reason": item.reason,
            }
            for item in unsupported
        ],
    }


def format_table(payload: dict[str, object]) -> str:
    variants = cast(list[dict[str, object]], payload["variants"])
    unsupported = cast(list[dict[str, object]], payload["unsupported"])
    lines = [
        f"定義: {payload['definition']}, 回放: {payload['run_id']}, "
        f"策略數: {len(variants)} (無已知版面 {len(unsupported)})",
        "策略 | 注數 | 原版中獎機率 | 結構版中獎機率 | 隨機 | 增益(百分點)",
    ]
    lines.extend(
        f"{item['strategy_id']} | {item['ticket_count']} | "
        f"{item['original_win_probability_percent']}% | "
        f"{item['structural_win_probability_percent']}% | "
        f"{item['random_win_probability_percent']}% | {item['gain_percentage_points']}"
        for item in variants
    )
    lines.extend(
        f"{item['source_strategy_id']} | {item['ticket_count']} | 無已知版面"
        for item in unsupported
    )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Structural strategy variants (read-only)")
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--run-id")
    parser.add_argument("--strategy-id", action="append")
    parser.add_argument("--definition", default=OFFICIAL_ANY_PRIZE, choices=WIN_DEFINITIONS)
    parser.add_argument("--table", action="store_true")
    args = parser.parse_args(argv)
    requested = cast(list[str] | None, args.strategy_id)
    definition = cast(str, args.definition)

    try:
        with open_read_only(cast(Path, args.database)) as connection:
            run_id = cast(str | None, args.run_id) or latest_run_id(connection)
            portfolios, draws = latest_portfolios(
                connection,
                run_id=run_id,
                strategy_ids=frozenset(requested) if requested else None,
            )
        if not portfolios:
            raise InputError("no COMPLETE Big Lotto cells for the requested strategies")
        variants, unsupported = structural_variants(portfolios, definition)
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    payload = payload_json(
        run_id=run_id,
        definition=definition,
        variants=variants,
        unsupported=unsupported,
        draws=draws,
    )
    print(format_table(payload) if args.table else json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
