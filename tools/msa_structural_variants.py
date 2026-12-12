#!/usr/bin/env python3
"""Read-only structural ("_layout") variants of strategies' latest tickets.

Reads a replay backfill database (pass a copy of the formal database), takes each
strategy's most recent COMPLETE cell at or before its configured
selection boundary, and prints, next to the original tickets, a structural
variant named ``<strategy_id>_layout``: the same preferred numbers on the
best-known layout for that ticket count, with both exact win probabilities.
For Power Lotto the first and second zones are mapped independently by number
frequency and first appearance, using ``power_lotto_best_layout``. If no stored
layout exists or it cannot improve the original, the original tickets are kept.
By default it includes cells across all runs; ``--run-id`` limits the scope.
The ranking and the database are not touched.

Usage:
    msa_structural_variants.py --database COPY.db [--run-id RUN]
        [--strategy-id ID ...] [--lottery BIG_LOTTO|POWER_LOTTO]
        [--definition OFFICIAL_RANKED_PRIZE] [--table]
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import cast

from lottolab.application.biglotto_layout_catalog import (
    OFFICIAL_RANKED_PRIZE,
    WIN_DEFINITIONS,
)
from lottolab.application.biglotto_structural_variants import (
    StructuralVariant,
    UnsupportedPortfolio,
    structural_strategy_id,
    structural_variants,
)
from lottolab.application.other_lottery_win_probability_audit import (
    random_win_probability as other_random_win_probability,
)
from lottolab.application.power_lotto_best_layout import remap_to_best_layout
from lottolab.application.power_lotto_exact import exact_power_success

type PowerTicket = tuple[tuple[int, ...], int]

ALL_CELLS_SQL = """
SELECT c.strategy_id, c.cell_identity, c.target_draw_id
FROM replay_backfill_cells AS c
WHERE c.lottery_type = 'BIG_LOTTO' AND c.execution_status = 'COMPLETE'
  AND c.target_draw_id NOT GLOB '*[^0-9]*'
  AND CAST(c.target_draw_id AS INTEGER) <= CAST(? AS INTEGER)
ORDER BY c.strategy_id, c.target_draw_date DESC, c.target_draw_id DESC
"""
RUN_CELLS_SQL = """
SELECT c.strategy_id, c.cell_identity, c.target_draw_id
FROM replay_backfill_run_cells AS rc
CROSS JOIN replay_backfill_cells AS c ON c.cell_identity = rc.cell_identity
WHERE rc.run_id = ? AND c.lottery_type = 'BIG_LOTTO' AND c.execution_status = 'COMPLETE'
  AND c.target_draw_id NOT GLOB '*[^0-9]*'
  AND CAST(c.target_draw_id AS INTEGER) <= CAST(? AS INTEGER)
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


def biglotto_selection_end() -> str:
    return selection_end_for("BIG_LOTTO")


def selection_end_for(lottery: str) -> str:
    config_path = Path(__file__).resolve().parents[1] / "config" / "holdout_boundaries.json"
    parsed: object = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(parsed, dict):
        raise InputError("holdout boundary configuration must be a JSON object")
    payload = cast(dict[str, object], parsed)
    boundary: object = payload.get(lottery)
    if not isinstance(boundary, dict):
        raise InputError(f"{lottery} holdout boundary is missing")
    biglotto = cast(dict[str, object], boundary)
    selection_end: object = biglotto.get("selection_end")
    if not isinstance(selection_end, str) or not selection_end.isdigit():
        raise InputError(f"{lottery} selection_end must be a numeric draw id")
    return selection_end


def _ticket(raw: object) -> tuple[int, ...]:
    parsed: object = json.loads(str(raw))
    if not isinstance(parsed, list) or any(
        type(number) is not int for number in cast(list[object], parsed)
    ):
        raise InputError("ticket main_numbers_json must be a JSON array of integers")
    return tuple(cast(list[int], parsed))


def latest_portfolios(
    connection: sqlite3.Connection,
    *,
    run_id: str | None,
    strategy_ids: frozenset[str] | None,
    selection_end: str,
) -> tuple[dict[str, tuple[tuple[int, ...], ...]], dict[str, str]]:
    """Return each strategy's latest tickets and the draw they were made for."""
    portfolios: dict[str, tuple[tuple[int, ...], ...]] = {}
    draws: dict[str, str] = {}
    query = RUN_CELLS_SQL if run_id is not None else ALL_CELLS_SQL
    parameters: tuple[str, ...] = (
        (run_id, selection_end) if run_id is not None else (selection_end,)
    )
    for strategy_id, cell_identity, draw_id in connection.execute(query, parameters):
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


def latest_power_portfolios(
    connection: sqlite3.Connection,
    *,
    run_id: str | None,
    strategy_ids: frozenset[str] | None,
    selection_end: str,
) -> tuple[dict[str, tuple[PowerTicket, ...]], dict[str, str]]:
    portfolios: dict[str, tuple[PowerTicket, ...]] = {}
    draws: dict[str, str] = {}
    query = (RUN_CELLS_SQL if run_id is not None else ALL_CELLS_SQL).replace(
        "'BIG_LOTTO'", "'POWER_LOTTO'"
    )
    if run_id is None:
        query = query.replace(
            "replay_backfill_cells AS c",
            "replay_backfill_cells AS c INDEXED BY replay_backfill_filter",
        )
    parameters = (run_id, selection_end) if run_id is not None else (selection_end,)
    for strategy_id, cell_identity, draw_id in connection.execute(query, parameters):
        sid = str(strategy_id)
        if sid in portfolios or (strategy_ids is not None and sid not in strategy_ids):
            continue
        tickets: list[PowerTicket] = []
        for main, special in connection.execute(
            "SELECT main_numbers_json, special_numbers_json FROM replay_backfill_tickets "
            "WHERE cell_identity = ? ORDER BY ticket_position", (cell_identity,)
        ):
            zones = _ticket(special)
            if len(zones) != 1:
                raise InputError(f"{sid}: expected one second-zone number")
            tickets.append((_ticket(main), zones[0]))
        if tickets:
            portfolios[sid] = tuple(tickets)
            draws[sid] = str(draw_id)
    return portfolios, draws


@dataclass(frozen=True, slots=True)
class PowerVariant:
    source_strategy_id: str
    strategy_id: str
    original_tickets: tuple[PowerTicket, ...]
    tickets: tuple[PowerTicket, ...]
    original_probability: Fraction
    structural_probability: Fraction
    random_probability: Fraction

    @property
    def ticket_count(self) -> int:
        return len(self.tickets)

    @property
    def gain(self) -> Fraction:
        return self.structural_probability - self.original_probability


def power_variant(strategy_id: str, tickets: tuple[PowerTicket, ...]) -> PowerVariant:
    variant_id = structural_strategy_id(strategy_id)
    original_probability = exact_power_success(tickets)
    remapped = remap_to_best_layout(tickets)
    probability = exact_power_success(remapped) if remapped != tickets else original_probability
    if probability <= original_probability:
        remapped, probability = tickets, original_probability
    return PowerVariant(
        strategy_id, variant_id, tickets, remapped, original_probability, probability,
        other_random_win_probability("POWER_LOTTO", len(tickets)),
    )


def _percent(value: object) -> float:
    return round(float(cast(float, value)) * 100, 4)


def variant_json(variant: StructuralVariant | PowerVariant, draw_id: str) -> dict[str, object]:
    return {
        "source_strategy_id": variant.source_strategy_id,
        "strategy_id": variant.strategy_id,
        "target_draw_id": draw_id,
        "ticket_count": variant.ticket_count,
        "original_win_probability_percent": _percent(variant.original_probability),
        "structural_win_probability_percent": _percent(variant.structural_probability),
        "random_win_probability_percent": _percent(variant.random_probability),
        "gain_percentage_points": _percent(variant.gain),
        "original_win_probability_exact": [
            variant.original_probability.numerator,
            variant.original_probability.denominator,
        ],
        "structural_win_probability_exact": [
            variant.structural_probability.numerator,
            variant.structural_probability.denominator,
        ],
        "random_win_probability_exact": [
            variant.random_probability.numerator,
            variant.random_probability.denominator,
        ],
        "original_tickets": [list(ticket) for ticket in variant.original_tickets],
        "tickets": [list(ticket) for ticket in variant.tickets],
    }


def payload_json(
    *,
    run_id: str,
    definition: str,
    variants: Sequence[StructuralVariant | PowerVariant],
    unsupported: Sequence[UnsupportedPortfolio],
    draws: dict[str, str],
    selection_end: str,
) -> dict[str, object]:
    ordered = sorted(variants, key=lambda variant: (-variant.gain, variant.source_strategy_id))
    return {
        "run_id": run_id,
        "definition": definition,
        "selection_end": selection_end,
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
        f"定義: {payload['definition']}, 回放範圍: {payload['run_id']}, "
        f"挑選期終點: {payload['selection_end']}, "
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
    parser.add_argument("--lottery", choices=("BIG_LOTTO", "POWER_LOTTO"), default="BIG_LOTTO")
    parser.add_argument(
        "--definition", choices=WIN_DEFINITIONS
    )
    parser.add_argument("--table", action="store_true")
    args = parser.parse_args(argv)
    requested = cast(list[str] | None, args.strategy_id)
    definition = cast(str | None, args.definition)
    power_portfolios: dict[str, tuple[PowerTicket, ...]] = {}
    portfolios: dict[str, tuple[tuple[int, ...], ...]] = {}

    try:
        with open_read_only(cast(Path, args.database)) as connection:
            run_id = cast(str | None, args.run_id)
            lottery = cast(str, args.lottery)
            if lottery == "POWER_LOTTO" and definition not in (None, "OFFICIAL_ANY_PRIZE"):
                raise InputError("POWER_LOTTO requires OFFICIAL_ANY_PRIZE")
            definition = definition or (
                "OFFICIAL_ANY_PRIZE" if lottery == "POWER_LOTTO" else OFFICIAL_RANKED_PRIZE
            )
            selection_end = selection_end_for(lottery)
            strategy_ids = frozenset(requested) if requested else None
            if lottery == "POWER_LOTTO":
                power_portfolios, draws = latest_power_portfolios(
                    connection, run_id=run_id, strategy_ids=strategy_ids,
                    selection_end=selection_end,
                )
            else:
                portfolios, draws = latest_portfolios(
                    connection, run_id=run_id, strategy_ids=strategy_ids,
                    selection_end=selection_end,
                )
        variants: Sequence[StructuralVariant | PowerVariant]
        unsupported: Sequence[UnsupportedPortfolio]
        if lottery == "POWER_LOTTO":
            if not power_portfolios:
                raise InputError("no COMPLETE Power Lotto cells for the requested strategies")
            variants = tuple(
                power_variant(sid, tickets) for sid, tickets in power_portfolios.items()
            )
            unsupported = ()
            definition = "OFFICIAL_ANY_PRIZE"
        else:
            if not portfolios:
                raise InputError("no COMPLETE Big Lotto cells for the requested strategies")
            variants, unsupported = structural_variants(portfolios, definition)
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    payload = payload_json(
        run_id=run_id or "ALL_RUNS",
        definition=definition,
        variants=variants,
        unsupported=unsupported,
        draws=draws,
        selection_end=selection_end,
    )
    print(format_table(payload) if args.table else json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
