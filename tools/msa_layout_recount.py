"""Independently recount one Big Lotto K10 sweep run against the R1 draws."""

from __future__ import annotations

import argparse
import json
import sqlite3
from collections import Counter
from contextlib import closing
from fractions import Fraction
from pathlib import Path

from lottolab.application.biglotto_best_layout import validate_big_lotto_tickets
from lottolab.application.biglotto_layout_catalog import (
    OFFICIAL_ANY_PRIZE,
    best_known_layout,
    exact_win_probability,
    remap_to_best_known_layout,
)
from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound
from lottolab.domain.draws import LotteryType
from lottolab.domain.prize_evaluation import evaluate_lottery_prize
from lottolab.research.b649_full_history_layout_backtest_r1 import load_selection
from lottolab.research.exact_statistics import binomial_two_sided_exact_p_value
from lottolab.research.other_lottery_layout_historical_backtest_r1 import (
    DrawRecord,
    open_readonly_database,
)

type Tickets = tuple[tuple[int, ...], ...]


def _remap(original: Tickets, template: Tickets) -> Tickets:
    """Reconstruct the permutation independently, using stable first-appearance ties."""
    source = [n for ticket in original for n in ticket]
    counts = Counter(source)
    order = sorted(dict.fromkeys(source + list(range(1, 50))), key=lambda n: -counts[n])
    slots = Counter(n for ticket in template for n in ticket)
    positions = sorted(range(1, 50), key=lambda n: -slots[n])
    permutation = dict(zip(positions, order, strict=True))
    return tuple(tuple(sorted(permutation[n] for n in ticket)) for ticket in template)


def _won(tickets: Tickets, draw: DrawRecord) -> bool:
    if draw.special_number is None:
        raise ValueError(f"missing special at {draw.draw_number}")
    drawn = {*draw.main_numbers, draw.special_number}
    won = False
    for ticket in tickets:
        # Three mains or two mains plus the special. Count each draw only once.
        hit = len(drawn.intersection(ticket)) >= 3
        official = evaluate_lottery_prize(
            lottery_type=LotteryType.BIG_LOTTO,
            predicted_main_numbers=tuple(sorted(ticket)),
            predicted_special_number=None,
            winning_main_numbers=draw.main_numbers,
            winning_special_number=draw.special_number,
        )
        if hit != official.is_winner:
            raise ValueError(f"scoring mismatch at {draw.draw_number}")
        won |= hit
    return won


def recount(
    db: sqlite3.Connection,
    selection: tuple[DrawRecord, ...],
    run: str,
    strategy: str,
    version: str,
) -> dict[str, object]:
    end = draw_upper_bound("BIG_LOTTO", DrawReadMode.EXPERIMENT)
    choice = best_known_layout(10, OFFICIAL_ANY_PRIZE)
    if end is None or choice is None:
        raise ValueError("missing experiment boundary or K10 layout")
    draws = {draw.draw_number: draw for draw in selection}
    seen: set[str] = set()
    original_hits = layout_hits = fixed_hits = 0
    expected = Fraction()
    rows = db.execute(
        """
        SELECT c.cell_identity, c.target_draw_id, c.target_draw_date,
               t.actual_main_numbers_json, t.actual_special_numbers_json
        FROM replay_backfill_run_cells rc
        JOIN replay_backfill_cells c USING (cell_identity)
        LEFT JOIN replay_backfill_targets t
          ON t.run_id=rc.run_id AND t.target_draw_id=c.target_draw_id
          AND t.lottery_type=c.lottery_type
        WHERE rc.run_id=? AND c.strategy_id=? AND c.strategy_version=?
          AND c.lottery_type='BIG_LOTTO' AND c.execution_status='COMPLETE'
          AND typeof(c.target_draw_id)='text' AND length(c.target_draw_id) IN (8,9)
          AND instr(c.target_draw_id,char(0))=0 AND c.target_draw_id NOT GLOB '*[^0-9]*'
          AND CAST(c.target_draw_id AS INTEGER) BETWEEN 1 AND ?
        ORDER BY CAST(c.target_draw_id AS INTEGER)
        """,
        (run, strategy, version, end),
    )
    for cell, issue, day, main, special in rows:
        if issue in seen or issue not in draws:
            raise ValueError(f"duplicate or unmatched draw {issue}")
        seen.add(issue)
        draw = draws[issue]
        if (
            day != draw.draw_date
            or main is None
            or special is None
            or tuple(sorted(json.loads(main))) != draw.main_numbers
            or json.loads(special) != [draw.special_number]
        ):
            raise ValueError(f"replay and draw database disagree at {issue}")
        original = validate_big_lotto_tickets(
            tuple(
                json.loads(raw)
                for (raw,) in db.execute(
                    "SELECT main_numbers_json FROM replay_backfill_tickets "
                    "WHERE cell_identity=? ORDER BY ticket_position",
                    (cell,),
                )
            )
        )
        if len(original) != 10:
            raise ValueError(f"expected 10 tickets at {issue}, found {len(original)}")
        layout = _remap(original, choice.tickets)
        if layout != remap_to_best_known_layout(original, OFFICIAL_ANY_PRIZE):
            raise ValueError(f"remapping mismatch at {issue}")
        probability = exact_win_probability(layout, OFFICIAL_ANY_PRIZE)
        if probability != choice.probability:
            raise ValueError(f"unequal probabilities at {issue}, binomial test invalid")
        expected += probability
        original_hits += _won(original, draw)
        layout_hits += _won(layout, draw)
        fixed_hits += _won(choice.tickets, draw)
    n = len(seen)
    if not n:
        raise ValueError("no complete selection periods")
    first, last = min(map(int, seen)), max(map(int, seen))
    return {
        "run": run,
        "strategy": strategy,
        "version": version,
        "first": first,
        "last": last,
        "periods": n,
        "tickets": 10,
        "missing_in_span": [d for d in draws if first <= int(d) <= last and d not in seen],
        "original_hits": original_hits,
        "layout_hits": layout_hits,
        "fixed_hits": fixed_hits,
        "p_layout": str(choice.probability),
        "p_iid": float(choice.random_probability),
        "expected_hits": str(expected),
        "predictive_gain_pp": float(100 * (layout_hits - expected) / n),
        "two_sided_p": binomial_two_sided_exact_p_value(n, layout_hits, float(expected / n)),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--draws", type=Path, required=True)
    parser.add_argument("--run", required=True)
    parser.add_argument("--strategy", required=True)
    parser.add_argument("--version", required=True)
    args = parser.parse_args()
    selection, summary = load_selection(args.draws)
    with closing(open_readonly_database(args.database)) as db:
        result = recount(db, selection, args.run, args.strategy, args.version)
    result["selection"] = summary
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
