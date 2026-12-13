"""Fixed BIG_LOTTO catalog replay on the R1 experiment selection.

Run with --database PATH and redirect stdout to the research JSON. The event is
the catalog's current OFFICIAL_ANY_PRIZE on every draw, including those before
the introduction of tier seven. This does not reconstruct historical payouts.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from contextlib import closing
from datetime import date
from fractions import Fraction
from itertools import pairwise
from pathlib import Path

from lottolab.application.biglotto_layout_catalog import (
    OFFICIAL_ANY_PRIZE,
    LayoutChoice,
    exact_win_probability,
)
from lottolab.application.holdout.promotion import (
    DrawReadMode,
    canonical_sha256,
    draw_upper_bound,
    visible_history,
)
from lottolab.domain.draws import Draw, LotteryType
from lottolab.domain.era_scorer import BOUNDARY
from lottolab.domain.prize_evaluation import evaluate_lottery_prize
from lottolab.research.b649_official_any_prize_exact import evaluate_single_ticket_closed_form
from lottolab.research.biglotto_layout_catalog_r1 import (
    best_known_layout,
    layout_candidates,
    supported_ticket_counts,
)
from lottolab.research.other_lottery_layout_historical_backtest_r1 import (
    DrawRecord,
    open_readonly_database,
    summarize_dataset,
)
from lottolab.research.t539_full_history_layout_backtest_r1 import exact_binomial, holm

_GAME = LotteryType.BIG_LOTTO
_END = 115000011
_PERIODS = 2093
_SINGLE = evaluate_single_ticket_closed_form()
# SHA-256 of [K, source, str(Fraction)] rows for the ANY column of
# tests/unit/test_biglotto_layout_catalog.py::EXPECTED_BEST_KNOWN at R1.
_PIN_SHA256 = "b2d8917f09c03c3d9487f0d0e637998ffbe4f5a29861f36425680c4a73e26ad2"


def _digest(value: object) -> str:
    return canonical_sha256(json.loads(json.dumps(value)))


def _sort_key(record: DrawRecord) -> int:
    return Draw(_GAME, record.draw_number, record.main_numbers, record.special_number).sort_key


def validate_selection(records: Sequence[DrawRecord]) -> tuple[DrawRecord, ...]:
    """Guard caller-supplied rows as well as the SQL result, before scoring."""
    visible_history(_GAME.value, [r.draw_number for r in records], DrawReadMode.EXPERIMENT)
    if not records:
        raise ValueError("empty BIG_LOTTO selection")
    for record in records:
        issue = record.draw_number
        if (
            len(issue) not in (8, 9)
            or not issue.isascii()
            or not issue.isdigit()
            or issue.startswith("0")
            or issue.endswith("000000")
            or _sort_key(record) > _END
        ):
            raise ValueError("invalid R1 selection issue")
        day = date.fromisoformat(record.draw_date)
        if day.isoformat() != record.draw_date or day.year != int(issue[:-6]) + 1911:
            raise ValueError("draw date and issue year disagree")
        main, special = record.main_numbers, record.special_number
        if (
            len(main) != 6
            or any(type(x) is not int or not 1 <= x <= 49 for x in main)
            or tuple(sorted(set(main))) != main
            or type(special) is not int
            or not 1 <= special <= 49
            or special in main
        ):
            raise ValueError("invalid BIG_LOTTO numbers")
    ordered = tuple(sorted(records, key=_sort_key))
    for left, right in pairwise(ordered):
        if left.draw_number == right.draw_number or left.draw_date >= right.draw_date:
            raise ValueError("duplicate issue or nonchronological dates")
    return ordered


def load_selection(database: Path) -> tuple[tuple[DrawRecord, ...], dict[str, object]]:
    end = draw_upper_bound("BIG_LOTTO", DrawReadMode.EXPERIMENT)
    if end != _END:
        raise ValueError("R1 requires the original BIG_LOTTO selection end")
    # The shared opener sets mode=ro&immutable=1 and checks PRAGMA query_only = ON.
    with closing(open_readonly_database(database)) as db:
        before = db.total_changes
        rows = db.execute(
            """
            SELECT draw_number, draw_date, main_numbers_json, special_numbers_json,
                   normalized_record_hash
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
    for issue, day, main_json, special_json, digest in rows:
        main: list[int] = json.loads(main_json)
        special: list[int] = json.loads(special_json)
        if type(main) is not list or type(special) is not list or len(special) != 1:
            raise ValueError(f"invalid number arrays at {issue}")
        normalized = {
            "lottery_type": _GAME.value,
            "draw_number": issue,
            "draw_date": day,
            "main_numbers": main,
            "special_numbers": special,
        }
        if _digest(normalized) != digest:
            raise ValueError(f"normalized record hash mismatch at {issue}")
        records.append(DrawRecord(issue, day, tuple(main), special[0]))

    draws = validate_selection(records)
    return draws, {
        **summarize_dataset(_GAME, draws),
        "read_mode": DrawReadMode.EXPERIMENT.value,
        "selection_end": str(end),
        "sql_rows_returned": len(rows),
        "holdout_or_later_rows_read": sum(int(row[0]) > end for row in rows),
        "normalized_hashes_verified": len(draws),
        "pre_tier_seven_periods": sum(_sort_key(r) < BOUNDARY for r in draws),
        "formal_db_writes": changes,
    }


def fixed_layouts() -> tuple[tuple[LayoutChoice, ...], tuple[LayoutChoice, ...]]:
    """Freeze one primary per K by geometry alone, retaining every other entry."""
    primary: list[LayoutChoice] = []
    others: list[LayoutChoice] = []
    for k in supported_ticket_counts():
        best = best_known_layout(k, OFFICIAL_ANY_PRIZE)
        iid = 1 - (1 - _SINGLE) ** k
        if best is None or best.random_probability != iid:
            raise ValueError(f"missing or inconsistent catalog entry at K={k}")
        primary.append(best)
        for candidate in layout_candidates(k):
            tickets = candidate.tickets
            p = exact_win_probability(tickets, OFFICIAL_ANY_PRIZE)
            if len(tickets) != k or p > best.probability:
                raise ValueError(f"invalid catalog candidate at K={k}")
            if candidate.source == best.source:
                if p != best.probability or tickets != best.tickets:
                    raise ValueError(f"catalog mismatch at K={k}")
            else:
                others.append(
                    LayoutChoice(k, OFFICIAL_ANY_PRIZE, candidate.source, tickets, p, iid)
                )
    pins = [(c.ticket_count, c.source, str(c.probability)) for c in primary]
    if _digest(pins) != _PIN_SHA256:
        raise ValueError("R1 catalog differs from the pinned exact expectations")
    return tuple(primary), tuple(others)


def _score(draws: Sequence[DrawRecord], layouts: Sequence[LayoutChoice]) -> list[list[bool]]:
    # Score each distinct ticket once per draw, sharing that result across layouts.
    tickets = {ticket for layout in layouts for ticket in layout.tickets}
    wins: list[list[bool]] = [[] for _ in layouts]
    for draw in draws:
        winners = {
            t
            for t in tickets
            if evaluate_lottery_prize(
                lottery_type=_GAME,
                predicted_main_numbers=t,
                predicted_special_number=None,
                winning_main_numbers=draw.main_numbers,
                winning_special_number=draw.special_number,
            ).is_winner
        }
        for outcomes, layout in zip(wins, layouts, strict=True):
            outcomes.append(not winners.isdisjoint(layout.tickets))
    return wins


def _window(
    layouts: Sequence[LayoutChoice], primary_count: int, wins: Sequence[Sequence[bool]], n: int
) -> dict[str, list[dict[str, object]]]:
    rows: list[dict[str, object]] = []
    raw: list[Fraction] = []
    for layout, outcomes in zip(layouts, wins, strict=True):
        successes = sum(outcomes[-n:])
        actual = Fraction(successes, n)
        p, iid = layout.probability, layout.random_probability
        tails = exact_binomial(successes, n, p)
        raw.append(tails.two_sided)
        rows.append(
            {
                "K": layout.ticket_count,
                "source": layout.source,
                "p_iid": float(iid),
                "p_layout": float(p),
                "p_layout_exact": str(p),
                "structure_gain": float(p - iid),
                "success_periods": successes,
                "evaluation_periods": n,
                "actual_success_rate": float(actual),
                "actual_minus_iid": float(actual - iid),
                "prediction_gain": float(actual - p),
                "p_two_sided": float(tails.two_sided),
                "p_upper": float(tails.upper),
                "p_lower": float(tails.lower),
            }
        )
    for row, adjusted in zip(rows, holm(raw), strict=True):
        row["p_holm_all_candidates"] = float(adjusted)
    primary = rows[:primary_count]
    for row, adjusted in zip(primary, holm(raw[:primary_count]), strict=True):
        row["p_holm"] = float(adjusted)
    return {"results_table": primary, "additional_candidates": rows[primary_count:]}


def build_report(database: Path) -> dict[str, object]:
    primary, others = fixed_layouts()
    layouts = primary + others
    draws, summary = load_selection(database)
    # Serial numbers reset annually. Check every year start, both endpoints,
    # all within-year gaps, and the R1 total (including December tails).
    years = [int(r.draw_number[:-6]) for r in draws if r.draw_number.endswith("000001")]
    if (
        years != list(range(96, 116))
        or draws[-1].draw_number != str(_END)
        or len(draws) != _PERIODS
        or summary["missing_draws"] != 0
    ):
        raise ValueError("incomplete BIG_LOTTO R1 history")
    wins = _score(draws, layouts)
    return {
        "schema_version": 1,
        "dataset_summary": summary,
        "catalog_sha256": _digest([(c.ticket_count, c.source, c.tickets) for c in layouts]),
        "pinned_expectations_sha256": _PIN_SHA256,
        "p_single_exact": str(_SINGLE),
        "success": "At least one fixed ticket wins OFFICIAL_ANY_PRIZE under current rules "
        "on every draw, including tier seven before its historical introduction.",
        "baseline": "1 - (1 - p_single)^K, independent uniform tickets with replacement",
        "inference": "Exact binomial under p_layout, inclusive tails, probability ordering. "
        "Holm per window on two-sided p across the best exact layout per K. "
        "Separate all-candidate Holm includes alternates. Only full selection is primary.",
        **_window(layouts, len(primary), wins, len(draws)),
        "descriptive_windows": {
            f"last_{n}": {
                "dataset_summary": summarize_dataset(_GAME, draws[-n:]),
                **_window(layouts, len(primary), wins, n),
            }
            for n in (300, 1000)
        },
    }


def render(report: dict[str, object]) -> str:
    output = json.dumps(report, sort_keys=True, indent=2, allow_nan=False) + "\n"
    if len(output.encode()) >= 250_000:
        raise ValueError("report must be smaller than 250 KB")
    return output


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    print(render(build_report(parser.parse_args().database)), end="")


if __name__ == "__main__":
    main()
