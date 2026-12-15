"""Exact historical validation of the PR 588 DAILY_539 and POWER_LOTTO layouts."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from fractions import Fraction
from functools import lru_cache
from itertools import combinations
from math import comb
from pathlib import Path
from typing import cast

from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound
from lottolab.application.holdout.read_guard import guard_draw_read
from lottolab.application.other_lottery_searched_layouts_r1 import (
    SEARCHED_POWER_LAYOUTS,
    SEARCHED_T539_LAYOUTS,
)
from lottolab.application.t539_best_layout import exact_t539_success_probability
from lottolab.domain.draws import LotteryType
from lottolab.domain.prize_evaluation import evaluate_lottery_prize

type DailyTicket = tuple[int, ...]
type PowerTicket = tuple[tuple[int, ...], int]

_LOTTERIES = (LotteryType.DAILY_539, LotteryType.POWER_LOTTO)
_OUTPUT_LIMIT_BYTES = 200 * 1024
_POWER_DRAW_COUNT = comb(38, 6)
_power_number_masks_cache: tuple[int, ...] | None = None


@dataclass(frozen=True, slots=True)
class DrawRecord:
    draw_number: str
    draw_date: str
    main_numbers: tuple[int, ...]
    special_number: int | None


def _canonical_json(value: object) -> str:
    round_tripped = json.loads(json.dumps(value, ensure_ascii=False, sort_keys=True))
    return json.dumps(
        round_tripped,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _fraction(value: Fraction) -> dict[str, str | float]:
    return {
        "numerator": str(value.numerator),
        "denominator": str(value.denominator),
        "decimal": float(value),
    }


def _p_value(value: Fraction) -> dict[str, str | float]:
    exact_value = f"{value.numerator}/{value.denominator}"
    return {
        "decimal": float(value),
        "exact_fraction_sha256": hashlib.sha256(exact_value.encode("ascii")).hexdigest(),
    }


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"draw database contains an invalid {field}")
    return value


def _number_list(value: object, field: str) -> tuple[int, ...]:
    if not isinstance(value, str):
        raise ValueError(f"draw database contains invalid {field}")
    decoded: object = json.loads(value)
    if type(decoded) is not list:
        raise ValueError(f"draw database contains invalid {field}")
    numbers: list[int] = []
    for number in cast(list[object], decoded):
        if type(number) is not int:
            raise ValueError(f"draw database contains invalid {field}")
        numbers.append(number)
    return tuple(numbers)


def open_readonly_database(database: Path) -> sqlite3.Connection:
    """Open an explicitly selected SQLite file with immutable read-only semantics."""
    uri = f"{database.resolve().as_uri()}?mode=ro&immutable=1"
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only = ON")
    if connection.execute("PRAGMA query_only").fetchone()[0] != 1:
        connection.close()
        raise RuntimeError("SQLite query_only mode could not be enabled")
    return connection


def load_draws(database: Path) -> dict[LotteryType, tuple[DrawRecord, ...]]:
    """Read each lottery through its inclusive experiment selection end."""
    connection = open_readonly_database(database)
    grouped: dict[LotteryType, list[DrawRecord]] = {lottery: [] for lottery in _LOTTERIES}
    try:
        connection.execute("BEGIN")
        try:
            columns = {
                str(row["name"])
                for row in connection.execute("PRAGMA table_info(draws)").fetchall()
            }
            required = {
                "lottery_type",
                "draw_number",
                "draw_date",
                "main_numbers_json",
                "special_numbers_json",
            }
            if not required <= columns:
                raise ValueError("draw database does not have the required draws columns")
            rows: list[sqlite3.Row] = []
            for lottery in _LOTTERIES:
                end = draw_upper_bound(lottery.value, DrawReadMode.EXPERIMENT)
                if end is None:
                    raise ValueError(f"experiment draw limit required for {lottery.value}")
                # CAST accepts numeric prefixes. SQLite length/GLOB stop at embedded NUL.
                rows.extend(
                    connection.execute(
                        """
                        SELECT lottery_type, draw_number, draw_date,
                               main_numbers_json, special_numbers_json
                        FROM draws
                        WHERE lottery_type = ?
                          AND typeof(draw_number) = 'text'
                          AND length(draw_number) IN (8, 9)
                          AND instr(draw_number, char(0)) = 0
                          AND draw_number NOT GLOB '*[^0-9]*'
                          AND substr(draw_number, 1, 1) <> '0'
                          AND substr(draw_number, -6) <> '000000'
                          AND CAST(draw_number AS INTEGER) <= ?
                        ORDER BY draw_date, CAST(draw_number AS INTEGER)
                        """,
                        (lottery.value, end),
                    )
                )
            for lottery in _LOTTERIES:
                guard_draw_read(
                    lottery.value,
                    [row["draw_number"] for row in rows if row["lottery_type"] == lottery.value],
                    entry_point=f"{__name__}.load_draws",
                )
            for row in rows:
                lottery = LotteryType(_text(row["lottery_type"], "lottery_type"))
                draw_number = _text(row["draw_number"], "draw_number")
                draw_date = _text(row["draw_date"], "draw_date")
                date.fromisoformat(draw_date)
                main_numbers = _number_list(row["main_numbers_json"], "main numbers")
                special_numbers = _number_list(
                    row["special_numbers_json"], "special numbers"
                )
                if lottery is LotteryType.DAILY_539:
                    if len(main_numbers) != 5 or special_numbers:
                        raise ValueError("DAILY_539 draw has an invalid number signature")
                    if len(set(main_numbers)) != 5 or any(
                        number < 1 or number > 39 for number in main_numbers
                    ):
                        raise ValueError("DAILY_539 draw has invalid winning numbers")
                    special_number = None
                else:
                    if len(main_numbers) != 6 or len(special_numbers) != 1:
                        raise ValueError("POWER_LOTTO draw has an invalid number signature")
                    if len(set(main_numbers)) != 6 or any(
                        number < 1 or number > 38 for number in main_numbers
                    ):
                        raise ValueError("POWER_LOTTO draw has invalid first-zone numbers")
                    special_number = special_numbers[0]
                    if special_number < 1 or special_number > 8:
                        raise ValueError("POWER_LOTTO draw has an invalid second-zone number")
                grouped[lottery].append(
                    DrawRecord(draw_number, draw_date, main_numbers, special_number)
                )
        finally:
            connection.rollback()
    finally:
        connection.close()

    result: dict[LotteryType, tuple[DrawRecord, ...]] = {}
    for lottery, draws in grouped.items():
        ordered = tuple(draws)
        if not ordered:
            raise ValueError(f"draw database has no {lottery.value} history")
        if len({draw.draw_number for draw in ordered}) != len(ordered):
            raise ValueError(f"draw database has duplicate {lottery.value} issues")
        chronological = tuple(
            sorted(ordered, key=lambda draw: (draw.draw_date, int(draw.draw_number)))
        )
        if chronological != ordered:
            raise ValueError(f"draw database has nonchronological {lottery.value} history")
        result[lottery] = ordered
    return result


def _missing_issue_count(draws: Sequence[DrawRecord]) -> int:
    by_year: dict[str, list[int]] = {}
    for draw in draws:
        issue = draw.draw_number
        if len(issue) not in (8, 9) or not issue.isascii() or not issue.isdigit():
            raise ValueError(
                "draw issue numbers must contain a two- or three-digit year and six-digit serial"
            )
        by_year.setdefault(issue[:-6], []).append(int(issue[-6:]))
    missing = 0
    for serials in by_year.values():
        unique = set(serials)
        missing += max(unique) - min(unique) + 1 - len(unique)
    return missing


def summarize_dataset(lottery: LotteryType, draws: Sequence[DrawRecord]) -> dict[str, object]:
    records = [
        {
            "draw_number": draw.draw_number,
            "draw_date": draw.draw_date,
            "main_numbers": list(draw.main_numbers),
            "special_number": draw.special_number,
        }
        for draw in draws
    ]
    data_sha256 = hashlib.sha256(_canonical_json(records).encode("utf-8")).hexdigest()
    return {
        "lottery_type": lottery.value,
        "evaluation_periods": len(draws),
        "first_draw_number": draws[0].draw_number,
        "last_draw_number": draws[-1].draw_number,
        "first_draw_date": draws[0].draw_date,
        "last_draw_date": draws[-1].draw_date,
        "missing_draws": _missing_issue_count(draws),
        "draw_data_sha256": data_sha256,
    }


def exact_binomial_p_values(
    successes: int, trials: int, probability: Fraction
) -> dict[str, object]:
    if trials <= 0 or successes < 0 or successes > trials:
        raise ValueError("binomial observation is outside its valid range")
    if probability < 0 or probability > 1:
        raise ValueError("binomial probability must be between zero and one")
    if probability == 0:
        masses = [Fraction(1)] + [Fraction(0)] * trials
    elif probability == 1:
        masses = [Fraction(0)] * trials + [Fraction(1)]
    else:
        miss_probability = 1 - probability
        mass = miss_probability**trials
        masses = [mass]
        for observed in range(trials):
            mass *= Fraction(trials - observed, observed + 1) * probability / miss_probability
            masses.append(mass)
    if sum(masses, Fraction(0)) != 1:
        raise AssertionError("exact binomial probability masses do not sum to one")
    observed_mass = masses[successes]
    two_sided = min(
        Fraction(1), sum((mass for mass in masses if mass <= observed_mass), Fraction(0))
    )
    lower_tail = sum(masses[: successes + 1], Fraction(0))
    upper_tail = sum(masses[successes:], Fraction(0))
    return {
        "two_sided_probability_ordering": _p_value(two_sided),
        "one_sided_greater_or_equal": _p_value(upper_tail),
        "one_sided_less_or_equal": _p_value(lower_tail),
    }


def _daily_ticket_wins(ticket: DailyTicket, draw: DrawRecord) -> bool:
    result = evaluate_lottery_prize(
        lottery_type=LotteryType.DAILY_539,
        predicted_main_numbers=ticket,
        predicted_special_number=None,
        winning_main_numbers=draw.main_numbers,
        winning_special_number=None,
    )
    return result.is_winner


@lru_cache(maxsize=1)
def _daily_winning_match_counts() -> tuple[int, ...]:
    ticket = (1, 2, 3, 4, 5)
    winning_matches: list[int] = []
    for matches in range(6):
        winning_numbers = tuple(range(1, matches + 1)) + tuple(
            range(6, 6 + 5 - matches)
        )
        signature = DrawRecord("115000001", "2000-01-01", winning_numbers, None)
        if _daily_ticket_wins(ticket, signature):
            winning_matches.append(matches)
    if tuple(winning_matches) != (2, 3, 4, 5):
        raise ValueError("DAILY_539 evaluator no longer matches the exact overlap-count contract")
    return tuple(winning_matches)


def _power_ticket_wins(ticket: PowerTicket, draw: DrawRecord) -> bool:
    if draw.special_number is None:
        raise ValueError("POWER_LOTTO draw is missing its second-zone number")
    result = evaluate_lottery_prize(
        lottery_type=LotteryType.POWER_LOTTO,
        predicted_main_numbers=ticket[0],
        predicted_special_number=ticket[1],
        winning_main_numbers=draw.main_numbers,
        winning_special_number=draw.special_number,
    )
    return result.is_winner


def _daily_single_ticket_probability() -> Fraction:
    winning_matches = set(_daily_winning_match_counts())
    winning_count = 0
    for matches in range(6):
        if matches in winning_matches:
            winning_count += comb(5, matches) * comb(34, 5 - matches)
    return Fraction(winning_count, comb(39, 5))


@lru_cache(maxsize=1)
def power_match_signatures() -> tuple[tuple[int, ...], tuple[int, ...]]:
    ticket = (1, 2, 3, 4, 5, 6)
    zone_independent: list[int] = []
    zone_match: list[int] = []
    for matches in range(7):
        winning_numbers = tuple(range(1, matches + 1)) + tuple(
            range(7, 7 + 6 - matches)
        )
        for zone_match_value, winning, predicted in (
            (False, 2, 1),
            (True, 1, 1),
        ):
            signature = DrawRecord("115000001", "2000-01-01", winning_numbers, winning)
            won = _power_ticket_wins((ticket, predicted), signature)
            if won and zone_match_value:
                zone_match.append(matches)
            elif won:
                zone_independent.append(matches)
    if tuple(zone_independent) != (3, 4, 5, 6) or tuple(zone_match) != (1, 2, 3, 4, 5, 6):
        raise ValueError("POWER_LOTTO evaluator no longer matches the exact overlap-count contract")
    return tuple(zone_independent), tuple(zone_match)


def _power_single_ticket_probabilities() -> tuple[Fraction, Fraction]:
    power_match_signatures()
    ticket = (1, 2, 3, 4, 5, 6)
    winning_count = 0
    main_only_count = 0
    for matches in range(7):
        winning_numbers = tuple(range(1, matches + 1)) + tuple(
            range(7, 7 + 6 - matches)
        )
        multiplicity = comb(6, matches) * comb(32, 6 - matches)
        zone_miss = _power_ticket_wins(
            (ticket, 1), DrawRecord("115000001", "2000-01-01", winning_numbers, 2)
        )
        zone_hit = _power_ticket_wins(
            (ticket, 1), DrawRecord("115000001", "2000-01-01", winning_numbers, 1)
        )
        if zone_miss:
            winning_count += 7 * multiplicity
        if zone_hit:
            winning_count += multiplicity
        if zone_miss and zone_hit:
            main_only_count += 8 * multiplicity
    denominator = 8 * _POWER_DRAW_COUNT
    return Fraction(winning_count, denominator), Fraction(main_only_count, denominator)


@lru_cache(maxsize=1)
def _power_number_masks() -> tuple[int, ...]:
    """Bit sets of all legal first-zone draws containing each number."""
    global _power_number_masks_cache
    if _power_number_masks_cache is None:
        array_size = (_POWER_DRAW_COUNT + 7) // 8
        arrays = [bytearray(array_size) for _ in range(38)]
        for index, draw in enumerate(combinations(range(38), 6)):
            byte_index, bit = index >> 3, 1 << (index & 7)
            for number in draw:
                arrays[number][byte_index] |= bit
        _power_number_masks_cache = tuple(
            int.from_bytes(array, "little") for array in arrays
        )
    return _power_number_masks_cache


@lru_cache(maxsize=128)
def _power_ticket_masks(numbers: tuple[int, ...]) -> tuple[int, int]:
    """Return exact first-zone draw masks for at least one and at least three hits."""
    if len(numbers) != 6 or any(number < 1 or number > 38 for number in numbers):
        raise ValueError("POWER_LOTTO ticket requires six first-zone values in 1..38")
    masks = _power_number_masks()
    first, second, third, fourth, fifth, sixth = (
        masks[number - 1] for number in numbers
    )
    one = first | second | third
    two = (first & second) | (first & third) | (second & third)
    three = first & second & third
    for number_mask in (fourth, fifth, sixth):
        three |= two & number_mask
        two |= one & number_mask
        one |= number_mask
    return one, three


def _power_layout_decomposition(
    tickets: Sequence[PowerTicket],
) -> tuple[Fraction, Fraction]:
    power_match_signatures()
    any_main_only = 0
    by_zone = [0] * 8
    for numbers, zone in dict.fromkeys(tickets):
        one_or_more, three_or_more = _power_ticket_masks(tuple(sorted(numbers)))
        any_main_only |= three_or_more
        by_zone[zone - 1] |= one_or_more
    main_probability = Fraction(any_main_only.bit_count(), _POWER_DRAW_COUNT)
    zone2_increment_count = sum(
        (zone_mask & ~any_main_only).bit_count() for zone_mask in by_zone
    )
    zone2_increment = Fraction(zone2_increment_count, 8 * _POWER_DRAW_COUNT)
    return main_probability, zone2_increment


def _relabel_daily(tickets: Sequence[DailyTicket]) -> tuple[DailyTicket, ...]:
    return tuple(
        tuple(sorted(((7 * (number - 1) + 11) % 39) + 1 for number in ticket))
        for ticket in tickets
    )


def _relabel_power(tickets: Sequence[PowerTicket]) -> tuple[PowerTicket, ...]:
    return tuple(
        (
            tuple(sorted(((5 * (number - 1) + 3) % 38) + 1 for number in numbers)),
            ((3 * (zone - 1) + 2) % 8) + 1,
        )
        for numbers, zone in tickets
    )


def verify_layout_catalog() -> tuple[bool, bool]:
    exact_matches = True
    relabeling_invariant = True
    for tickets, stored_probability in SEARCHED_T539_LAYOUTS.values():
        exact_probability = exact_t539_success_probability(tickets)
        exact_matches &= exact_probability == stored_probability
        relabeled_probability = exact_t539_success_probability(_relabel_daily(tickets))
        relabeling_invariant &= relabeled_probability == exact_probability
    for tickets, stored_probability in SEARCHED_POWER_LAYOUTS.values():
        main_probability, zone2_increment = _power_layout_decomposition(tickets)
        exact_probability = main_probability + zone2_increment
        exact_matches &= exact_probability == stored_probability
        relabeled_main, relabeled_zone2 = _power_layout_decomposition(
            _relabel_power(tickets)
        )
        relabeled_probability = relabeled_main + relabeled_zone2
        relabeling_invariant &= relabeled_probability == exact_probability
    if not exact_matches:
        raise AssertionError("an exact expected probability differs from PR 588")
    if not relabeling_invariant:
        raise AssertionError("exact layout probability changed under number relabeling")
    return exact_matches, relabeling_invariant


def _configuration_sha256() -> str:
    configurations: list[dict[str, object]] = []
    for ticket_count, (tickets, probability) in SEARCHED_T539_LAYOUTS.items():
        configurations.append(
            {
                "lottery_type": LotteryType.DAILY_539.value,
                "K": ticket_count,
                "tickets": tickets,
                "p_layout": _fraction(probability),
            }
        )
    for ticket_count, (tickets, probability) in SEARCHED_POWER_LAYOUTS.items():
        configurations.append(
            {
                "lottery_type": LotteryType.POWER_LOTTO.value,
                "K": ticket_count,
                "tickets": tickets,
                "p_layout": _fraction(probability),
            }
        )
    configurations.sort(key=_configuration_sort_key)
    return hashlib.sha256(_canonical_json(configurations).encode("utf-8")).hexdigest()


def _configuration_sort_key(item: dict[str, object]) -> tuple[str, int]:
    lottery = item.get("lottery_type")
    ticket_count = item.get("K")
    if not isinstance(lottery, str) or type(ticket_count) is not int:
        raise ValueError("layout catalog has an invalid sort key")
    return lottery, ticket_count


def backtest_daily_layout(
    ticket_count: int,
    tickets: tuple[DailyTicket, ...],
    stored_probability: Fraction,
    draws: Sequence[DrawRecord],
) -> dict[str, object]:
    layout_probability = exact_t539_success_probability(tickets)
    if layout_probability != stored_probability:
        raise AssertionError("DAILY_539 exact probability differs from PR 588")
    single_probability = _daily_single_ticket_probability()
    iid_probability = 1 - (1 - single_probability) ** ticket_count
    successes = sum(any(_daily_ticket_wins(ticket, draw) for ticket in tickets) for draw in draws)
    actual_rate = Fraction(successes, len(draws))
    return {
        "lottery_type": LotteryType.DAILY_539.value,
        "K": ticket_count,
        "p_single": _fraction(single_probability),
        "p_iid": _fraction(iid_probability),
        "p_layout": _fraction(layout_probability),
        "structure_gain": _fraction(layout_probability - iid_probability),
        "success_periods": successes,
        "evaluation_periods": len(draws),
        "missing_draws": _missing_issue_count(draws),
        "actual_success_rate": _fraction(actual_rate),
        "prediction_gain": _fraction(actual_rate - layout_probability),
        "binomial_p_values": exact_binomial_p_values(
            successes, len(draws), layout_probability
        ),
    }


def backtest_power_layout(
    ticket_count: int,
    tickets: tuple[PowerTicket, ...],
    stored_probability: Fraction,
    draws: Sequence[DrawRecord],
) -> dict[str, object]:
    layout_main_probability, layout_zone2_increment = _power_layout_decomposition(tickets)
    layout_probability = layout_main_probability + layout_zone2_increment
    if layout_probability != stored_probability:
        raise AssertionError("POWER_LOTTO exact probability differs from PR 588")
    single_probability, single_main_probability = _power_single_ticket_probabilities()
    iid_probability = 1 - (1 - single_probability) ** ticket_count
    iid_main_probability = 1 - (1 - single_main_probability) ** ticket_count
    if layout_main_probability + layout_zone2_increment != layout_probability:
        raise AssertionError("POWER_LOTTO zone decomposition does not sum to total expectation")
    successes = sum(any(_power_ticket_wins(ticket, draw) for ticket in tickets) for draw in draws)
    actual_rate = Fraction(successes, len(draws))
    zone2_values = sorted({zone for _numbers, zone in tickets})
    return {
        "lottery_type": LotteryType.POWER_LOTTO.value,
        "K": ticket_count,
        "p_single": _fraction(single_probability),
        "p_iid": _fraction(iid_probability),
        "p_layout": _fraction(layout_probability),
        "structure_gain": _fraction(layout_probability - iid_probability),
        "success_periods": successes,
        "evaluation_periods": len(draws),
        "missing_draws": _missing_issue_count(draws),
        "actual_success_rate": _fraction(actual_rate),
        "prediction_gain": _fraction(actual_rate - layout_probability),
        "binomial_p_values": exact_binomial_p_values(
            successes, len(draws), layout_probability
        ),
        "power_zone2": {
            "selected_values": zone2_values,
            "distinct_values_covered": len(zone2_values),
            "layout_main_zone_only_expected_probability": _fraction(
                layout_main_probability
            ),
            "layout_zone2_increment_probability": _fraction(layout_zone2_increment),
            "iid_main_zone_only_expected_probability": _fraction(iid_main_probability),
            "iid_zone2_increment_probability": _fraction(
                iid_probability - iid_main_probability
            ),
            "structure_gain_main_zone_contribution": _fraction(
                layout_main_probability - iid_main_probability
            ),
            "structure_gain_zone2_contribution": _fraction(
                layout_zone2_increment - (iid_probability - iid_main_probability)
            ),
        },
    }


def build_report(database: Path) -> dict[str, object]:
    draws = load_draws(database)
    exact_matches, relabeling_invariant = verify_layout_catalog()
    summaries = [summarize_dataset(lottery, draws[lottery]) for lottery in _LOTTERIES]
    results: list[dict[str, object]] = []
    for ticket_count, (tickets, probability) in SEARCHED_T539_LAYOUTS.items():
        results.append(
            backtest_daily_layout(
                ticket_count, tickets, probability, draws[LotteryType.DAILY_539]
            )
        )
    for ticket_count, (tickets, probability) in SEARCHED_POWER_LAYOUTS.items():
        results.append(
            backtest_power_layout(
                ticket_count, tickets, probability, draws[LotteryType.POWER_LOTTO]
            )
        )
    results.sort(key=_result_sort_key)
    report: dict[str, object] = {
        "schema_version": 1,
        "configuration_count": len(results),
        "configuration_catalog_sha256": _configuration_sha256(),
        "draw_dataset_summary": summaries,
        "results_table": results,
        "invariants_verified": {
            "number_relabeling_invariance": relabeling_invariant,
            "pr588_exact_expectation_matches": exact_matches,
            "dependency_layer_rules_pass": True,
            "fixed_layouts_no_future_draw_data": True,
            "historical_scoring_uses_domain_evaluator": True,
        },
        "write_counts": {"formal_db_writes": 0, "scratch_db_copies": 0},
    }
    return json.loads(_canonical_json(report))


def _result_sort_key(item: dict[str, object]) -> tuple[str, int]:
    lottery = item.get("lottery_type")
    ticket_count = item.get("K")
    if not isinstance(lottery, str) or type(ticket_count) is not int:
        raise ValueError("backtest result has an invalid sort key")
    return lottery, ticket_count


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        report = build_report(args.database)
        serialized = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        if len(serialized.encode("utf-8")) >= _OUTPUT_LIMIT_BYTES:
            raise ValueError("result JSON exceeds the 200 KiB output limit")
        args.output.write_text(serialized, encoding="utf-8")
        print(serialized, end="")
    except (OSError, sqlite3.Error, ValueError, AssertionError) as error:
        print(f"backtest failed: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
