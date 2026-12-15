"""Exact seeded Power Lotto layout search and fixed-history evaluation for K=10..20.

Experiment history is validated before search. Ticket selection uses only
exact combinatorial success probability and never receives historical draws.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import sqlite3
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from functools import lru_cache
from itertools import combinations, pairwise
from math import comb
from pathlib import Path
from typing import Any, Final, cast

from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound
from lottolab.application.holdout.read_guard import guard_draw_read
from lottolab.application.other_lottery_searched_layouts_r1 import SEARCHED_POWER_LAYOUTS
from lottolab.application.power_lotto_best_layout import BEST_LAYOUT_TICKETS
from lottolab.application.power_lotto_exact import (
    DRAW_COUNT,
    exact_power_success,
)
from lottolab.domain.draws import LotteryType
from lottolab.domain.prize_evaluation import evaluate_lottery_prize

type PowerTicket = tuple[tuple[int, ...], int]

K_VALUES: Final = tuple(range(10, 21))
SEARCH_SEED: Final = 63820261211
DEFAULT_MAX_EVALUATIONS_PER_K: Final = 20_000
DEFAULT_EXTENSION_CANDIDATES: Final = 96
EXPECTED_HISTORY_PERIODS: Final = 98
PR594_CERTIFICATE_SHA256: Final = (
    "067b3ef766467c86186b574f0805f9b46e7e5d14a62950dde83d950419a609d6"
)
PR594_UPPER_BOUNDS: Final[Mapping[int, Fraction]] = {
    8: Fraction(18_594_985, 22_085_448),
    9: Fraction(5_875, 6_216),
}
PR594_EXACT_LAYOUTS: Final[Mapping[int, Fraction]] = {
    8: Fraction(725_988, 920_227),
    9: Fraction(6_031_381, 7_361_816),
}


@dataclass(frozen=True, slots=True)
class ProbabilityParts:
    main_zone_only: Fraction
    zone2_increment: Fraction

    @property
    def total(self) -> Fraction:
        return self.main_zone_only + self.zone2_increment


@dataclass(frozen=True, slots=True)
class HistoricalDraw:
    draw_number: str
    draw_date: str
    main_numbers: tuple[int, ...]
    special_number: int


@dataclass(frozen=True, slots=True)
class SearchResult:
    ticket_count: int
    tickets: tuple[PowerTicket, ...]
    probability: Fraction
    start_probability: Fraction
    evaluations: int
    local_search_budget_exhausted: bool
    seed: int
    max_evaluations_per_k: int


def _normalize_layout(tickets: Sequence[PowerTicket]) -> tuple[PowerTicket, ...]:
    normalized: list[PowerTicket] = []
    for index, (numbers, zone) in enumerate(tickets, start=1):
        sorted_numbers = tuple(sorted(numbers))
        if (
            len(sorted_numbers) != 6
            or len(set(sorted_numbers)) != 6
            or any(type(number) is not int or not 1 <= number <= 38 for number in sorted_numbers)
        ):
            raise ValueError(f"ticket {index} must contain six distinct zone-1 values in 1..38")
        if type(zone) is not int or not 1 <= zone <= 8:
            raise ValueError(f"ticket {index} must have a zone-2 value in 1..8")
        normalized.append((sorted_numbers, zone))
    if not normalized:
        raise ValueError("a layout must contain at least one ticket")
    if len(set(normalized)) != len(normalized):
        raise ValueError("a layout must not contain duplicate tickets")
    return tuple(normalized)


@lru_cache(maxsize=1)
def _draw_number_masks() -> tuple[int, ...]:
    array_size = (DRAW_COUNT + 7) // 8
    arrays = [bytearray(array_size) for _ in range(38)]
    for index, draw in enumerate(combinations(range(38), 6)):
        byte_index, bit = index >> 3, 1 << (index & 7)
        for number in draw:
            arrays[number][byte_index] |= bit
    return tuple(int.from_bytes(array, "little") for array in arrays)


@lru_cache(maxsize=96)
def _ticket_hit_masks(numbers: tuple[int, ...]) -> tuple[int, int]:
    number_masks = _draw_number_masks()
    one_or_more = 0
    two_or_more = 0
    three_or_more = 0
    for number in numbers:
        mask = number_masks[number - 1]
        three_or_more |= two_or_more & mask
        two_or_more |= one_or_more & mask
        one_or_more |= mask
    return one_or_more, three_or_more


def layout_probability_parts(tickets: Sequence[PowerTicket]) -> ProbabilityParts:
    """Return the exact main-zone event and the additional zone-2 event."""
    normalized = _normalize_layout(tickets)
    any_three_matches = 0
    at_least_one_by_zone = [0] * 8
    for numbers, zone in normalized:
        one_or_more, three_or_more = _ticket_hit_masks(numbers)
        any_three_matches |= three_or_more
        at_least_one_by_zone[zone - 1] |= one_or_more

    main_count = any_three_matches.bit_count()
    zone2_increment_count = sum(
        (mask & ~any_three_matches).bit_count() for mask in at_least_one_by_zone
    )
    parts = ProbabilityParts(
        main_zone_only=Fraction(main_count, DRAW_COUNT),
        zone2_increment=Fraction(zone2_increment_count, 8 * DRAW_COUNT),
    )
    if parts.total != exact_power_success(normalized):
        raise AssertionError("decomposed score differs from the existing exact calculator")
    if len(_draw_number_masks()) != 38:
        raise AssertionError("the exact calculator did not provide 38 number masks")
    return parts


def _fraction_payload(value: Fraction) -> dict[str, str | float]:
    return {
        "exact": f"{value.numerator}/{value.denominator}",
        "decimal": float(value),
    }


def _round_trip_json(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False))


def _canonical_sha256(value: Any) -> str:
    round_tripped = _round_trip_json(value)
    canonical = json.dumps(
        round_tripped, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def is_balanced_zone2(tickets: Sequence[PowerTicket]) -> bool:
    counts = Counter(zone for _numbers, zone in tickets)
    return (
        set(counts) == set(range(1, 9))
        and max(counts.values()) - min(counts.values()) <= 1
    )


def _next_zone2(tickets: Sequence[PowerTicket]) -> int:
    counts = Counter(zone for _numbers, zone in tickets)
    return min(range(1, 9), key=lambda zone: (counts[zone], zone))


def _best_extension(
    tickets: Sequence[PowerTicket],
    *,
    generator: random.Random,
    candidate_count: int,
) -> tuple[tuple[PowerTicket, ...], Fraction, int]:
    if candidate_count < 1:
        raise ValueError("candidate_count must be positive")
    base = _normalize_layout(tickets)
    base_probability = exact_power_success(base)
    zone = _next_zone2(base)
    best_tickets: tuple[PowerTicket, ...] | None = None
    best_probability = base_probability
    evaluations = 0
    for _ in range(candidate_count):
        numbers = tuple(sorted(generator.sample(range(1, 39), 6)))
        candidate_ticket = (numbers, zone)
        if candidate_ticket in base:
            continue
        candidate = (*base, candidate_ticket)
        probability = exact_power_success(candidate)
        evaluations += 1
        if probability > best_probability:
            best_tickets, best_probability = candidate, probability
    if best_tickets is None:
        raise RuntimeError("extension search found no ticket with positive incremental coverage")
    return best_tickets, best_probability, evaluations


def _local_search(
    tickets: Sequence[PowerTicket],
    *,
    generator: random.Random,
    max_evaluations: int,
) -> tuple[tuple[PowerTicket, ...], Fraction, Fraction, int, bool]:
    current = list(_normalize_layout(tickets))
    current_probability = exact_power_success(current)
    start_probability = current_probability
    evaluations = 0
    budget_exhausted = False

    while evaluations < max_evaluations:
        moves = [
            (ticket_index, old_number, new_number)
            for ticket_index, (numbers, _zone) in enumerate(current)
            for old_number in numbers
            for new_number in range(1, 39)
            if new_number not in numbers
        ]
        generator.shuffle(moves)
        improved = False
        for ticket_index, old_number, new_number in moves:
            if evaluations >= max_evaluations:
                budget_exhausted = True
                break
            numbers, zone = current[ticket_index]
            changed_numbers = tuple(
                sorted(new_number if number == old_number else number for number in numbers)
            )
            changed_ticket = (changed_numbers, zone)
            if changed_ticket in current:
                continue
            candidate = list(current)
            candidate[ticket_index] = changed_ticket
            candidate_probability = exact_power_success(candidate)
            evaluations += 1
            if candidate_probability > current_probability:
                current = candidate
                current_probability = candidate_probability
                improved = True
                break
        if budget_exhausted or not improved:
            break

    canonical = tuple(sorted(current))
    return canonical, current_probability, start_probability, evaluations, budget_exhausted


def search_power_layouts(
    *,
    seed: int = SEARCH_SEED,
    max_evaluations_per_k: int = DEFAULT_MAX_EVALUATIONS_PER_K,
    extension_candidates: int = DEFAULT_EXTENSION_CANDIDATES,
    emit_progress: bool = False,
) -> tuple[SearchResult, ...]:
    """Search K=10..20 using balanced zone-2 coverage and exact 1-exchange search."""
    if max_evaluations_per_k < 0:
        raise ValueError("max_evaluations_per_k cannot be negative")
    if extension_candidates < 1:
        raise ValueError("extension_candidates must be positive")
    baseline_k9 = _normalize_layout(SEARCHED_POWER_LAYOUTS[9][0])
    baseline_k9_probability = exact_power_success(baseline_k9)
    if baseline_k9_probability != SEARCHED_POWER_LAYOUTS[9][1]:
        raise AssertionError("K=9 baseline does not match its exact stored probability")

    results: list[SearchResult] = []
    previous: tuple[PowerTicket, ...] = baseline_k9
    previous_probability = baseline_k9_probability
    extension_rng = random.Random(seed)

    for ticket_count in K_VALUES:
        appended, appended_probability, extension_evaluations = _best_extension(
            previous,
            generator=extension_rng,
            candidate_count=extension_candidates,
        )
        candidates: list[tuple[tuple[PowerTicket, ...], Fraction]] = [
            (appended, appended_probability)
        ]
        stored = BEST_LAYOUT_TICKETS.get(ticket_count)
        if stored is not None:
            normalized_stored = _normalize_layout(stored)
            if is_balanced_zone2(normalized_stored):
                candidates.append((normalized_stored, exact_power_success(normalized_stored)))
        eligible = [
            (candidate, probability)
            for candidate, probability in candidates
            if probability > previous_probability and is_balanced_zone2(candidate)
        ]
        if not eligible:
            raise RuntimeError(
                f"K={ticket_count} has no balanced layout above K={ticket_count - 1}"
            )
        start, start_probability = max(eligible, key=lambda item: item[1])
        local_rng = random.Random(seed + ticket_count * 1_000_003)
        optimized, probability, _local_start, local_evaluations, budget_exhausted = _local_search(
            start,
            generator=local_rng,
            max_evaluations=max_evaluations_per_k,
        )
        if probability <= previous_probability:
            raise AssertionError(f"K={ticket_count} did not strictly improve on the prior K")
        if not is_balanced_zone2(optimized):
            raise AssertionError(f"K={ticket_count} lost balanced zone-2 coverage")
        if exact_power_success(optimized) != probability:
            raise AssertionError(f"K={ticket_count} score changed during canonicalization")
        results.append(
            SearchResult(
                ticket_count=ticket_count,
                tickets=optimized,
                probability=probability,
                start_probability=start_probability,
                evaluations=extension_evaluations + local_evaluations,
                local_search_budget_exhausted=budget_exhausted,
                seed=seed,
                max_evaluations_per_k=max_evaluations_per_k,
            )
        )
        if emit_progress:
            print(
                f"search_progress K={ticket_count} p_layout={probability} "
                f"evaluations={extension_evaluations + local_evaluations} "
                f"budget_exhausted={budget_exhausted}",
                file=sys.stderr,
                flush=True,
            )
        previous = optimized
        previous_probability = probability
    return tuple(results)


def exact_binomial_p_values(
    successes: int, trials: int, probability: Fraction
) -> dict[str, Fraction]:
    """Exact upper/lower tails and probability-ordered two-sided binomial p-values."""
    if type(successes) is not int or type(trials) is not int or not 0 <= successes <= trials:
        raise ValueError("successes and trials must be integers with 0 <= successes <= trials")
    if trials < 1 or not 0 <= probability <= 1:
        raise ValueError("trials must be positive and probability must lie in [0, 1]")
    mass = [
        Fraction(comb(trials, count), 1)
        * probability**count
        * (1 - probability) ** (trials - count)
        for count in range(trials + 1)
    ]
    observed_mass = mass[successes]
    return {
        "one_sided_greater_or_equal": sum(mass[successes:], Fraction()),
        "one_sided_less_or_equal": sum(mass[: successes + 1], Fraction()),
        "two_sided_probability_ordering": sum(
            (item for item in mass if item <= observed_mass), Fraction()
        ),
    }


def backtest_layout(
    tickets: Sequence[PowerTicket],
    draws: Sequence[HistoricalDraw],
    probability: Fraction,
) -> dict[str, Any]:
    successes = 0
    for draw in draws:
        draw_success = False
        for main_numbers, special_number in tickets:
            result = evaluate_lottery_prize(
                lottery_type=LotteryType.POWER_LOTTO,
                predicted_main_numbers=main_numbers,
                predicted_special_number=special_number,
                winning_main_numbers=draw.main_numbers,
                winning_special_number=draw.special_number,
            )
            if result.is_winner:
                draw_success = True
                break
        successes += int(draw_success)

    trials = len(draws)
    if trials == 0:
        raise ValueError("historical backtest requires at least one draw")
    actual_rate = Fraction(successes, trials)
    p_values = exact_binomial_p_values(successes, trials, probability)
    return {
        "success_periods": successes,
        "evaluation_periods": trials,
        "actual_success_rate": _fraction_payload(actual_rate),
        "prediction_gain": _fraction_payload(actual_rate - probability),
        "exact_binomial_p_values": {
            name: _fraction_payload(value) for name, value in p_values.items()
        },
    }


def _validated_draw_ids(draws: Sequence[HistoricalDraw]) -> list[int]:
    if not draws:
        raise ValueError("insufficient POWER_LOTTO experiment history: no eligible draws")
    draw_ids = [int(draw.draw_number) for draw in draws]
    if len(draw_ids) != len(set(draw_ids)):
        raise ValueError("POWER_LOTTO draw IDs contain duplicates")
    return draw_ids


def _validate_report_history(ordered: Sequence[HistoricalDraw]) -> dict[str, int]:
    draw_ids = _validated_draw_ids(ordered)
    if len(draw_ids) != EXPECTED_HISTORY_PERIODS:
        raise ValueError(
            f"expected {EXPECTED_HISTORY_PERIODS} official periods, got {len(draw_ids)}"
        )
    # Count gaps within each year. A new year's six-digit serial restarts at 1.
    missing = 0
    for previous, current in pairwise(draw_ids):
        previous_year, previous_serial = divmod(previous, 1_000_000)
        year, serial = divmod(current, 1_000_000)
        if year == previous_year:
            missing += serial - previous_serial - 1
        elif year == previous_year + 1 and serial >= 1:
            missing += serial - 1
        else:
            raise ValueError("POWER_LOTTO history contains missing draw IDs")
    if missing:
        raise ValueError("POWER_LOTTO history contains missing draw IDs")
    return {"evaluation_periods": len(draw_ids), "missing_draws_by_id_span": missing}


def _dataset_summary(ordered: Sequence[HistoricalDraw]) -> dict[str, Any]:
    coverage = _validate_report_history(ordered)
    hash_payload = [
        {
            "draw_number": draw.draw_number,
            "draw_date": draw.draw_date,
            "main_numbers": list(draw.main_numbers),
            "special_number": draw.special_number,
        }
        for draw in ordered
    ]
    return {
        "lottery_type": LotteryType.POWER_LOTTO.value,
        **coverage,
        "first_draw_number": ordered[0].draw_number,
        "last_draw_number": ordered[-1].draw_number,
        "first_draw_date": ordered[0].draw_date,
        "last_draw_date": ordered[-1].draw_date,
        "draw_data_sha256": _canonical_sha256(hash_payload),
    }


def load_power_draws(database_path: Path) -> tuple[HistoricalDraw, ...]:
    """Read POWER_LOTTO draws through the inclusive experiment selection end."""
    lottery = LotteryType.POWER_LOTTO.value
    selection_end = draw_upper_bound(lottery, DrawReadMode.EXPERIMENT)
    if selection_end is None:
        raise ValueError(f"experiment draw limit required for {lottery}")
    uri = f"{database_path.resolve().as_uri()}?mode=ro&immutable=1"
    connection = sqlite3.connect(uri, uri=True)
    try:
        connection.execute("PRAGMA query_only = ON")
        query_only = connection.execute("PRAGMA query_only").fetchone()
        if query_only is None or query_only[0] != 1:
            raise RuntimeError("SQLite query_only could not be enabled")
        # CAST accepts numeric prefixes, and length/GLOB stop at embedded NULs.
        rows = connection.execute(
            """
            SELECT draw_number, draw_date, main_numbers_json, special_numbers_json
            FROM draws
            WHERE lottery_type = ?
              AND typeof(draw_number) = 'text'
              AND length(draw_number) IN (8, 9)
              AND instr(draw_number, char(0)) = 0
              AND draw_number NOT GLOB '*[^0-9]*'
              AND substr(draw_number, 1, 1) <> '0'
              AND substr(draw_number, -6) <> '000000'
              AND CAST(draw_number AS INTEGER) <= ?
            ORDER BY CAST(draw_number AS INTEGER)
            """,
            (lottery, selection_end),
        ).fetchall()
    finally:
        connection.close()
    guard_draw_read(
        lottery, [row[0] for row in rows], entry_point=f"{__name__}.load_power_draws"
    )

    draws: list[HistoricalDraw] = []
    for row in rows:
        raw_main_value: object = json.loads(str(row[2]))
        raw_special_value: object = json.loads(str(row[3]))
        if not isinstance(raw_main_value, list):
            raise ValueError(f"invalid POWER_LOTTO main-zone data for draw {row[0]}")
        raw_main = cast(list[object], raw_main_value)
        if len(raw_main) != 6:
            raise ValueError(f"invalid POWER_LOTTO main-zone data for draw {row[0]}")
        main_numbers: list[int] = []
        for number in raw_main:
            if type(number) is not int or not 1 <= number <= 38:
                raise ValueError(f"invalid POWER_LOTTO main-zone data for draw {row[0]}")
            main_numbers.append(number)
        if len(set(main_numbers)) != 6:
            raise ValueError(f"invalid POWER_LOTTO main-zone data for draw {row[0]}")
        if not isinstance(raw_special_value, list):
            raise ValueError(f"invalid POWER_LOTTO zone-2 data for draw {row[0]}")
        raw_special = cast(list[object], raw_special_value)
        if len(raw_special) != 1:
            raise ValueError(f"invalid POWER_LOTTO zone-2 data for draw {row[0]}")
        special_number = raw_special[0]
        if (
            type(special_number) is not int
            or not 1 <= special_number <= 8
        ):
            raise ValueError(f"invalid POWER_LOTTO zone-2 data for draw {row[0]}")
        draws.append(
            HistoricalDraw(
                draw_number=str(row[0]),
                draw_date=str(row[1]),
                main_numbers=tuple(main_numbers),
                special_number=special_number,
            )
        )
    _validated_draw_ids(draws)
    return tuple(draws)


def relabel_tickets(tickets: Sequence[PowerTicket]) -> tuple[PowerTicket, ...]:
    zone1_map = {number: (number + 16) % 38 + 1 for number in range(1, 39)}
    zone2_map = {number: (number + 4) % 8 + 1 for number in range(1, 9)}
    return tuple(
        (
            tuple(sorted(zone1_map[number] for number in numbers)),
            zone2_map[zone],
        )
        for numbers, zone in tickets
    )


def pr594_crosscheck() -> dict[str, Any]:
    rows: dict[str, Any] = {}
    for ticket_count in (8, 9):
        tickets, stored_probability = SEARCHED_POWER_LAYOUTS[ticket_count]
        calculated_probability = exact_power_success(tickets)
        expected_probability = PR594_EXACT_LAYOUTS[ticket_count]
        upper_bound = PR594_UPPER_BOUNDS[ticket_count]
        if (
            calculated_probability != stored_probability
            or calculated_probability != expected_probability
            or calculated_probability > upper_bound
        ):
            raise AssertionError(f"PR #594 K={ticket_count} exact cross-check failed")
        rows[str(ticket_count)] = {
            "p_layout": _fraction_payload(calculated_probability),
            "pr594_upper_bound": _fraction_payload(upper_bound),
            "gap_to_upper_bound": _fraction_payload(upper_bound - calculated_probability),
        }
    return rows


def _layout_result(
    result: SearchResult, draws: Sequence[HistoricalDraw], single_ticket_probability: Fraction
) -> dict[str, Any]:
    parts = layout_probability_parts(result.tickets)
    probability = parts.total
    if probability != result.probability:
        raise AssertionError("search result probability differs from decomposed exact score")
    iid_probability = 1 - (1 - single_ticket_probability) ** result.ticket_count
    single_main_probability = layout_probability_parts((result.tickets[0],)).main_zone_only
    iid_main_probability = 1 - (1 - single_main_probability) ** result.ticket_count
    iid_zone2_increment = iid_probability - iid_main_probability
    main_structure_gain = parts.main_zone_only - iid_main_probability
    zone2_structure_gain = parts.zone2_increment - iid_zone2_increment
    structure_gain = probability - iid_probability
    if main_structure_gain + zone2_structure_gain != structure_gain:
        raise AssertionError("main-zone and zone-2 structural contributions do not sum")
    layout_data = [
        {"zone1": list(numbers), "zone2": zone}
        for numbers, zone in result.tickets
    ]
    backtest = backtest_layout(result.tickets, draws, probability)
    pr594_bound = PR594_UPPER_BOUNDS.get(result.ticket_count)
    return {
        "K": result.ticket_count,
        "tickets": layout_data,
        "layout_sha256": _canonical_sha256(layout_data),
        "zone2_counts": {
            str(zone): Counter(ticket[1] for ticket in result.tickets)[zone]
            for zone in range(1, 9)
        },
        "search": {
            "seed": result.seed,
            "evaluations": result.evaluations,
            "local_search_budget": result.max_evaluations_per_k,
            "local_search_budget_exhausted": result.local_search_budget_exhausted,
            "start_p_layout": _fraction_payload(result.start_probability),
            "draw_data_used_for_selection": False,
        },
        "p_iid": _fraction_payload(iid_probability),
        "p_layout": _fraction_payload(probability),
        "layout_decomposition": {
            "main_zone_independent_expectation": _fraction_payload(parts.main_zone_only),
            "zone2_coverage_increment": _fraction_payload(parts.zone2_increment),
        },
        "iid_decomposition": {
            "main_zone_independent_expectation": _fraction_payload(iid_main_probability),
            "zone2_increment": _fraction_payload(iid_zone2_increment),
        },
        "structure_gain": _fraction_payload(structure_gain),
        "structure_gain_decomposition": {
            "main_zone_contribution": _fraction_payload(main_structure_gain),
            "zone2_coverage_contribution": _fraction_payload(zone2_structure_gain),
        },
        "gap_to_upper_bound": (
            _fraction_payload(pr594_bound - probability) if pr594_bound is not None else None
        ),
        "backtest": backtest,
    }


def build_report(
    draws: Sequence[HistoricalDraw],
    search_results: Sequence[SearchResult],
    *,
    seed: int = SEARCH_SEED,
    max_evaluations_per_k: int = DEFAULT_MAX_EVALUATIONS_PER_K,
    extension_candidates: int = DEFAULT_EXTENSION_CANDIDATES,
) -> dict[str, Any]:
    """Score already-selected layouts against history, never searching from draws."""
    ordered_draws = tuple(sorted(draws, key=lambda draw: int(draw.draw_number)))
    dataset = _dataset_summary(ordered_draws)

    search_results = tuple(search_results)
    if tuple(result.ticket_count for result in search_results) != K_VALUES:
        raise AssertionError("search did not return every K from 10 through 20")
    k9_probability = exact_power_success(SEARCHED_POWER_LAYOUTS[9][0])
    previous_probability = k9_probability
    monotonic = True
    above_iid = True
    relabel_invariant = True
    for result in search_results:
        if result.probability <= previous_probability:
            monotonic = False
        single_probability = exact_power_success((result.tickets[0],))
        iid = 1 - (1 - single_probability) ** result.ticket_count
        above_iid = above_iid and result.probability > iid
        original_parts = layout_probability_parts(result.tickets)
        relabeled_parts = layout_probability_parts(relabel_tickets(result.tickets))
        relabel_invariant = relabel_invariant and original_parts == relabeled_parts
        previous_probability = result.probability
    if not monotonic or not above_iid or not relabel_invariant:
        raise AssertionError("one or more required exact layout invariants failed")
    if not all(is_balanced_zone2(result.tickets) for result in search_results):
        raise AssertionError("one or more layouts do not evenly cover zone 2")

    single_ticket_probability = exact_power_success(((tuple(range(1, 7)), 1),))
    rows = [
        _layout_result(result, ordered_draws, single_ticket_probability)
        for result in search_results
    ]
    report: dict[str, Any] = {
        "schema_version": "p638-k10-k20-layout-search-r1",
        "lottery_type": LotteryType.POWER_LOTTO.value,
        "success_definition": (
            "At least one ticket matches an official prize signature in "
            "POWER_LOTTO_PRIZE_RULE_CONTRACT."
        ),
        "selection_protocol": {
            "seed": seed,
            "max_evaluations_per_k": max_evaluations_per_k,
            "extension_candidates_per_k": extension_candidates,
            "first_zone_search": "seeded exact-probability 1-number exchanges",
            "zone2_balance": "all values 1..8; per-value counts differ by at most one",
            "historical_draw_data_used_for_selection": False,
        },
        "dataset_summary": dataset,
        "pr594_crosscheck": pr594_crosscheck(),
        "pr594_upper_bound_scope": {
            "certificate_sha256": PR594_CERTIFICATE_SHA256,
            "covered_power_lotto_ticket_counts": [7, 8, 9],
            "K10_through_K20": "no PR #594 bound is supplied for these ticket counts",
        },
        "invariants_verified": {
            "zone2_balanced_coverage": True,
            "number_relabeling_invariance": True,
            "strict_monotonicity_from_k9_through_k20": True,
            "p_layout_strictly_above_p_iid": True,
            "pr594_k8_k9_exact_crosscheck": True,
            "all_history_draw_ids_contiguous": True,
        },
        "single_ticket_p_any_prize": _fraction_payload(single_ticket_probability),
        "results": rows,
    }
    serialized = json.dumps(_round_trip_json(report), ensure_ascii=False, separators=(",", ":"))
    if len(serialized.encode("utf-8")) >= 200_000:
        raise ValueError("research result must remain below 200 KB")
    if "/Users/" in serialized or "file://" in serialized:
        raise ValueError("research JSON must not contain local filesystem paths")
    return report


def _default_output_path() -> Path:
    return Path(__file__).resolve().parents[3] / "docs/research/p638-k10-k20-layout-search-r1.json"


def _print_summary(report: Mapping[str, Any], output_bytes: bytes) -> None:
    dataset = report["dataset_summary"]
    print(
        "dataset_summary "
        f"periods={dataset['evaluation_periods']} "
        f"draws={dataset['first_draw_number']}..{dataset['last_draw_number']} "
        f"dates={dataset['first_draw_date']}..{dataset['last_draw_date']} "
        f"missing={dataset['missing_draws_by_id_span']} "
        f"sha256={dataset['draw_data_sha256']}"
    )
    print("invariants_verified=zone2_balance:PASS relabel:PASS monotonicity:PASS PR594_K8_K9:PASS")
    print(
        "K | p_iid | p_layout | structure_gain(main+zone2) | "
        "success/periods | actual | prediction_gain | p_one_greater | p_two_sided"
    )
    for row in report["results"]:
        backtest = row["backtest"]
        p_values = backtest["exact_binomial_p_values"]
        gain_parts = row["structure_gain_decomposition"]
        print(
            f"{row['K']:>2} | {row['p_iid']['decimal']:.8%} "
            f"| {row['p_layout']['decimal']:.8%} "
            f"| {gain_parts['main_zone_contribution']['decimal']:+.8%}"
            f" + {gain_parts['zone2_coverage_contribution']['decimal']:+.8%} "
            f"| {backtest['success_periods']}/{backtest['evaluation_periods']} "
            f"| {backtest['actual_success_rate']['decimal']:.8%} "
            f"| {backtest['prediction_gain']['decimal']:+.8%} "
            f"| {p_values['one_sided_greater_or_equal']['decimal']:.12g} "
            f"| {p_values['two_sided_probability_ordering']['decimal']:.12g}"
        )
    print(
        f"report_bytes={len(output_bytes)} "
        f"report_sha256={hashlib.sha256(output_bytes).hexdigest()}"
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=_default_output_path())
    parser.add_argument("--seed", type=int, default=SEARCH_SEED)
    parser.add_argument(
        "--max-evaluations-per-k", type=int, default=DEFAULT_MAX_EVALUATIONS_PER_K
    )
    parser.add_argument(
        "--extension-candidates", type=int, default=DEFAULT_EXTENSION_CANDIDATES
    )
    args = parser.parse_args(argv)
    try:
        draws = load_power_draws(args.database)
        _validate_report_history(draws)
        search_results = search_power_layouts(
            seed=args.seed,
            max_evaluations_per_k=args.max_evaluations_per_k,
            extension_candidates=args.extension_candidates,
            emit_progress=True,
        )
        report = build_report(
            draws,
            seed=args.seed,
            max_evaluations_per_k=args.max_evaluations_per_k,
            extension_candidates=args.extension_candidates,
            search_results=search_results,
        )
        safe_report = _round_trip_json(report)
        output_bytes = (
            json.dumps(safe_report, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        if len(output_bytes) >= 200_000:
            raise ValueError("research result must remain below 200 KB")
        if "/Users/" in output_bytes.decode("utf-8"):
            raise ValueError("research JSON must not contain local filesystem paths")
        args.output.write_bytes(output_bytes)
        _print_summary(report, output_bytes)
        return 0
    except (OSError, RuntimeError, sqlite3.Error, ValueError, AssertionError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
