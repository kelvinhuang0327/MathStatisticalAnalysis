from __future__ import annotations

import json
import random
from fractions import Fraction
from itertools import combinations
from typing import Any

import numpy as np
import pytest
from tools import msa_check_p638_zone_ceilings as independent

from lottolab.application.layout_win_probability import layout_win_probability
from lottolab.application.power_lotto_searched_layouts_r2 import current_best_power
from lottolab.research.p638_k10_k15_zone_ceilings_r1 import (
    CERTIFICATE_PATH,
    COUNTS,
    POWER,
    Game,
    cross_hits_needed,
    result_row,
    upper_bound,
    zone_floor,
)
from lottolab.research.p638_k10_k20_layout_search_r2 import quota_bound

type Layout = list[tuple[tuple[int, ...], int]]


def _rows() -> dict[int, dict[str, Any]]:
    stored: Any = json.loads(CERTIFICATE_PATH.read_text(encoding="utf-8"))
    assert stored["outcomes"] == POWER.outcomes
    return {row["ticket_count"]: row for row in stored["results"]}


def test_reported_ceilings_are_the_certificate_values_and_tighten_the_old_ones() -> None:
    rows = _rows()
    assert list(rows) == list(COUNTS)
    for ticket_count, row in rows.items():
        bound = Fraction(row["upper_bound_probability"])
        result = layout_win_probability("POWER_LOTTO", ticket_count)
        assert (result.ceiling, result.ceiling_kind) == (bound, "UPPER_BOUND")
        previous = quota_bound(ticket_count)
        assert Fraction(row["previous_upper_bound_probability"]) == previous
        assert result.best_known is not None
        assert result.best_known == Fraction(row["best_known_probability"])
        assert result.best_known <= bound < previous - Fraction(1, 1000)


@pytest.mark.parametrize("ticket_count", [10, 11])
def test_certificate_rows_recompute(ticket_count: int) -> None:
    assert json.loads(json.dumps(result_row(ticket_count))) == _rows()[ticket_count]


def test_independent_program_agrees() -> None:
    row = _rows()[10]
    assert independent.lost_floor(10) == row["lost_outcomes_floor"]


def _optimum(game: Game, ticket_count: int) -> Fraction:
    draws = [frozenset(draw) for draw in combinations(range(game.numbers), game.pick)]
    masks: list[int] = []
    for numbers in draws:
        for zone in range(game.zones):
            mask = 0
            for index, draw in enumerate(draws):
                hits = len(numbers & draw)
                for drawn_zone in range(game.zones):
                    if hits >= game.need or (hits and drawn_zone == zone):
                        mask |= 1 << (index * game.zones + drawn_zone)
            masks.append(mask)
    best = 0

    def visit(start: int, left: int, covered: int) -> None:
        nonlocal best
        if left == 1:
            best = max(best, max((covered | mask).bit_count() for mask in masks[start:]))
            return
        for index in range(start, len(masks)):
            visit(index, left - 1, covered | masks[index])

    # Some best portfolio holds the first ticket: relabel numbers and zones.
    visit(0, ticket_count - 1, masks[0])
    return Fraction(best, game.outcomes)


@pytest.mark.parametrize(
    ("numbers", "pick", "need", "zones", "ticket_count"),
    [
        (10, 3, 3, 2, 4),
        (11, 3, 3, 2, 4),
        (11, 4, 3, 2, 3),
        (10, 4, 3, 2, 3),
        (7, 3, 3, 3, 3),
        (8, 3, 3, 3, 4),
        (11, 4, 4, 3, 3),
    ],
)
def test_exhaustive_small_games_never_beat_the_method(
    numbers: int, pick: int, need: int, zones: int, ticket_count: int
) -> None:
    game = Game(numbers, pick, need, zones)
    assert _optimum(game, ticket_count) <= upper_bound(ticket_count, game) < 1


def _catalog(ticket_count: int) -> Layout:
    known = current_best_power(ticket_count)
    assert known is not None
    return [(tuple(numbers), zone) for numbers, zone in known.tickets]


def _random_layout(ticket_count: int, seed: int) -> Layout:
    rng = random.Random(seed)
    return [
        (tuple(rng.sample(range(1, 39), 6)), rng.randint(1, 8)) for _ in range(ticket_count)
    ]


@pytest.mark.parametrize(
    "layout",
    [_catalog(10), _catalog(15), _random_layout(12, 638)],
    ids=["catalog-10", "catalog-15", "random-12"],
)
def test_zone_floor_is_below_the_exact_count_on_real_layouts(layout: Layout) -> None:
    for drawn_zone in range(1, 9):
        covered = {n for numbers, zone in layout if zone == drawn_zone for n in numbers}
        free = [n for n in range(1, 39) if n not in covered]
        others = [set(numbers) for numbers, zone in layout if zone != drawn_zone]
        draws = np.array(list(combinations(free, 6)), dtype=np.int8)
        lost = np.ones(len(draws), dtype=bool)
        for ticket in others:
            member = np.zeros(39, dtype=np.int8)
            member[list(ticket)] = 1
            lost &= member[draws].sum(axis=1) <= 2
        sizes = [len(ticket.difference(covered)) for ticket in others]
        assert zone_floor(POWER, len(free), sizes) <= int(lost.sum())


@pytest.mark.parametrize("ticket_count", COUNTS)
def test_cross_zone_hits_meet_the_counting_floor(ticket_count: int) -> None:
    layout = _catalog(ticket_count)
    assert {n for numbers, _ in layout for n in numbers} == set(range(1, 39))
    unions = {
        drawn: {n for numbers, zone in layout if zone == drawn for n in numbers}
        for drawn in range(1, 9)
    }
    hits = sum(
        len(unions[drawn].intersection(numbers))
        for drawn in unions
        for numbers, zone in layout
        if zone != drawn
    )
    repeated = sum(6 * sum(z == d for _, z in layout) - len(u) for d, u in unions.items())
    assert hits >= cross_hits_needed(POWER, ticket_count, repeated)
