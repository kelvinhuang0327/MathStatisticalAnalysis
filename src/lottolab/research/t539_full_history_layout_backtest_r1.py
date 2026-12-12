"""Replay the fixed DAILY_539 catalog over the R1 experiment selection only.

Run with --database PATH and redirect stdout to the research JSON. The primary
family is the ten full-selection two-sided tests. Shorter overlapping windows
are descriptive, each with its own ten-way correction.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from contextlib import closing
from datetime import date
from fractions import Fraction
from itertools import pairwise
from math import comb
from pathlib import Path
from typing import NamedTuple, cast

from lottolab.application.holdout.promotion import (
    DrawReadMode,
    canonical_sha256,
    draw_upper_bound,
    visible_history,
)
from lottolab.application.other_lottery_searched_layouts_r1 import (
    SEARCHED_T539_LAYOUTS,
    T539Layout,
)
from lottolab.application.t539_best_layout import exact_t539_success_probability
from lottolab.domain.draws import Draw, LotteryType
from lottolab.domain.prize_evaluation import evaluate_lottery_prize
from lottolab.research.other_lottery_layout_historical_backtest_r1 import (
    DrawRecord,
    open_readonly_database,
    summarize_dataset,
)

_GAME = LotteryType.DAILY_539
_COUNTS = (8, 9, 13, 14, 15, 16, 17, 18, 19, 20)
_R1_END = 115000102
_SINGLE = Fraction(sum(comb(5, m) * comb(34, 5 - m) for m in range(2, 6)), comb(39, 5))


def _sort_key(record: DrawRecord) -> int:
    return Draw(_GAME, record.draw_number, record.main_numbers).sort_key


def validate_selection(records: Sequence[DrawRecord]) -> tuple[DrawRecord, ...]:
    """Reject out-of-scope input before any scoring, including caller-supplied rows."""
    visible_history(_GAME.value, [r.draw_number for r in records], DrawReadMode.EXPERIMENT)
    if not records:
        raise ValueError("empty DAILY_539 selection")
    for record in records:
        issue = record.draw_number
        if not (len(issue) in (8, 9) and issue.isascii() and issue.isdigit()):
            raise ValueError("invalid draw number")
        if issue.startswith("0") or issue.endswith("000000") or _sort_key(record) > _R1_END:
            raise ValueError("invalid R1 selection issue")
        day = date.fromisoformat(record.draw_date)
        if day.isoformat() != record.draw_date or day.year != int(issue[:-6]) + 1911:
            raise ValueError("draw date and issue year disagree")
        numbers = record.main_numbers
        if (
            record.special_number is not None
            or len(numbers) != 5
            or any(type(x) is not int or not 1 <= x <= 39 for x in numbers)
            or tuple(sorted(set(numbers))) != numbers
        ):
            raise ValueError("invalid DAILY_539 numbers")
    ordered = tuple(sorted(records, key=_sort_key))
    for left, right in pairwise(ordered):
        if left.draw_number == right.draw_number or left.draw_date >= right.draw_date:
            raise ValueError("duplicate issue or nonchronological dates")
    return ordered


def load_selection(database: Path) -> tuple[tuple[DrawRecord, ...], dict[str, object]]:
    # Never let a future boundary renewal expand this frozen R1 experiment.
    end = draw_upper_bound(_GAME.value, DrawReadMode.EXPERIMENT)
    if end is None or end > _R1_END:
        raise ValueError("missing or expanded R1 selection end")
    with closing(open_readonly_database(database)) as db:
        before = db.total_changes
        # CAST alone accepts numeric prefixes and GLOB stops at an embedded NUL.
        rows = db.execute(
            """
            SELECT draw_number, draw_date, main_numbers_json, special_numbers_json
            FROM draws
            WHERE lottery_type = ? AND CAST(draw_number AS INTEGER) <= ?
              AND typeof(draw_number) = 'text' AND length(draw_number) IN (8, 9)
              AND instr(draw_number, char(0)) = 0 AND draw_number NOT GLOB '*[^0-9]*'
              AND substr(draw_number, 1, 1) <> '0' AND substr(draw_number, -6) <> '000000'
            """,
            (_GAME.value, end),
        ).fetchall()
        changes = db.total_changes - before
    records: list[DrawRecord] = []
    for issue, day, main, special in rows:
        numbers: object = json.loads(main)
        if not isinstance(numbers, list) or json.loads(special) != []:
            raise ValueError("invalid DAILY_539 draw shape")
        records.append(DrawRecord(issue, day, tuple(cast(list[int], numbers)), None))
    draws = validate_selection(records)
    return draws, {
        **summarize_dataset(_GAME, draws),
        "selection_end": str(end),
        "sql_rows_returned": len(rows),
        "holdout_or_later_rows_read": sum(int(row[0]) > end for row in rows),
        "formal_db_writes": changes,
    }


class Tails(NamedTuple):
    two_sided: Fraction
    upper: Fraction
    lower: Fraction


def exact_binomial(k: int, n: int, p: Fraction) -> Tails:
    """Inclusive tails and sum of masses no larger than the observed mass.

    All terms have the same denominator. Recur on integer weights to keep ties
    exact without storing thousands of large reduced fractions.
    """
    if not 0 <= k <= n or not 0 <= p <= 1:
        raise ValueError("invalid binomial parameters")
    if p == 1:
        return Tails(Fraction(k == n), Fraction(1), Fraction(k == n))
    a, b = p.numerator, p.denominator - p.numerator
    total = p.denominator**n
    observed = comb(n, k) * a**k * b ** (n - k)
    weight = b**n
    two_sided = lower = mass = 0
    for i in range(n + 1):
        mass += weight
        if weight <= observed:
            two_sided += weight
        if i <= k:
            lower += weight
        if i < n:
            weight = weight * (n - i) * a // ((i + 1) * b)
    if mass != total:
        raise ArithmeticError("binomial masses do not sum to one")
    return Tails(
        Fraction(two_sided, total),
        Fraction(total - lower + observed, total),
        Fraction(lower, total),
    )


def holm(raw: Sequence[Fraction]) -> list[Fraction]:
    """Holm step-down adjusted probabilities in original catalog order."""
    result = [Fraction(0)] * len(raw)
    running = Fraction(0)
    for rank, index in enumerate(sorted(range(len(raw)), key=raw.__getitem__)):
        running = max(running, min(Fraction(1), (len(raw) - rank) * raw[index]))
        result[index] = running
    return result


def _wins(tickets: T539Layout, draw: DrawRecord) -> bool:
    return any(
        evaluate_lottery_prize(
            lottery_type=_GAME,
            predicted_main_numbers=ticket,
            predicted_special_number=None,
            winning_main_numbers=draw.main_numbers,
            winning_special_number=None,
        ).is_winner
        for ticket in tickets
    )


def _check_catalog() -> None:
    if tuple(sorted(SEARCHED_T539_LAYOUTS)) != _COUNTS:
        raise ValueError("R1 requires the ten fixed ticket counts")
    for count, (tickets, expected) in SEARCHED_T539_LAYOUTS.items():
        if len(tickets) != count or exact_t539_success_probability(tickets) != expected:
            raise ValueError(f"catalog mismatch at K={count}")


def _results(n: int, wins: dict[int, tuple[bool, ...]]) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    raw: list[Fraction] = []
    for count in _COUNTS:
        layout = SEARCHED_T539_LAYOUTS[count][1]
        iid = 1 - (1 - _SINGLE) ** count
        successes = sum(wins[count][-n:])
        rate = Fraction(successes, n)
        tails = exact_binomial(successes, n, layout)
        raw.append(tails.two_sided)
        rows.append(
            {
                "K": count,
                "p_iid": float(iid),
                "p_layout": float(layout),
                "structure_gain": float(layout - iid),
                "success_periods": successes,
                "evaluation_periods": n,
                "actual_success_rate": float(rate),
                "actual_minus_iid": float(rate - iid),
                "prediction_gain": float(rate - layout),
                "p_two_sided": float(tails.two_sided),
                "p_upper": float(tails.upper),
                "p_lower": float(tails.lower),
            }
        )
    for row, adjusted in zip(rows, holm(raw), strict=True):
        row["p_holm"] = float(adjusted)
    return rows


def build_report(database: Path) -> dict[str, object]:
    _check_catalog()
    draws, summary = load_selection(database)
    # The annual serial restarts at one. Within-year gaps are counted by
    # summarize_dataset. Reject a partial first/last year or a skipped year.
    years = [int(d.draw_number[:-6]) for d in draws if d.draw_number.endswith("000001")]
    if (
        draws[0].draw_number != "96000001"
        or years != list(range(96, 116))
        or draws[-1].draw_number != summary["selection_end"]
        or len(draws) < 1500
    ):
        raise ValueError("incomplete DAILY_539 history for the R1 windows")
    catalog = {k: SEARCHED_T539_LAYOUTS[k][0] for k in _COUNTS}
    wins = {k: tuple(_wins(tickets, draw) for draw in draws) for k, tickets in catalog.items()}
    return {
        "schema_version": 1,
        "dataset_summary": summary,
        "catalog_sha256": canonical_sha256(json.loads(json.dumps(catalog))),
        "p_single_exact": str(_SINGLE),
        "p_layout_exact": {str(k): str(SEARCHED_T539_LAYOUTS[k][1]) for k in _COUNTS},
        "success": "At least one of K fixed tickets wins any DAILY_539 prize.",
        "baseline": "1 - (1 - p_single)^K, independent uniform tickets with replacement",
        "inference": "Exact binomial under p_layout, inclusive tails, probability ordering. "
        "Holm adjusts ten two-sided tests per window. Only full selection is primary.",
        "results_table": _results(len(draws), wins),
        "descriptive_windows": {
            f"last_{n}": {
                "dataset_summary": summarize_dataset(_GAME, draws[-n:]),
                "results_table": _results(n, wins),
            }
            for n in (500, 1500)
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    report = build_report(parser.parse_args().database)
    output = json.dumps(report, indent=2, allow_nan=False) + "\n"
    if len(output.encode("utf-8")) >= 200_000:
        raise ValueError("report must be smaller than 200 KB")
    print(output, end="")


if __name__ == "__main__":
    main()
