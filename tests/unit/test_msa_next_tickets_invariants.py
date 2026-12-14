"""Pin the next-tickets output against an independent exact checker."""

from __future__ import annotations

import random
from collections.abc import Sequence
from fractions import Fraction
from itertools import combinations

import pytest
from tools import msa_next_tickets as tool
from tools import msa_next_tickets_verify as checker


def _brute_force(
    lottery: str, numbers: int, zones: int, tickets: Sequence[checker.Ticket]
) -> Fraction:
    """Enumerate every draw on a small universe with the official prize rules."""
    wins = total = 0
    pick = 5 if lottery == "DAILY_539" else 6
    extras: Sequence[int | None] = (
        range(1, numbers + 1)
        if lottery == "BIG_LOTTO"
        else range(1, zones + 1)
        if lottery == "POWER_LOTTO"
        else [None]
    )
    for main in combinations(range(1, numbers + 1), pick):
        drawn = set(main)
        for extra in extras:
            if lottery == "BIG_LOTTO" and extra in drawn:
                continue
            total += 1
            for ticket, zone in tickets:
                hits = len(drawn & set(ticket))
                if lottery == "BIG_LOTTO":
                    won = hits >= 3 or (hits == 2 and extra in ticket)
                elif lottery == "DAILY_539":
                    won = hits >= 2
                else:
                    won = hits >= 3 or (hits >= 1 and zone == extra)
                if won:
                    wins += 1
                    break
    return Fraction(wins, total)


@pytest.mark.parametrize("lottery", tool.LOTTERIES)
def test_the_checker_matches_brute_force_on_small_universes(lottery: str) -> None:
    rng = random.Random(11)
    size = 5 if lottery == "DAILY_539" else 6
    for _ in range(6):
        numbers = rng.choice([10, 11])
        zones = 3
        tickets: list[checker.Ticket] = [
            (
                tuple(sorted(rng.sample(range(1, numbers + 1), size))),
                rng.randint(1, zones) if lottery == "POWER_LOTTO" else None,
            )
            for _ in range(rng.randint(1, 3))
        ]
        expected = _brute_force(lottery, numbers, zones, tickets)
        second = zones if lottery == "POWER_LOTTO" else 0
        rules = checker.Rules(numbers=numbers, ticket_size=size, second_zone=second)
        assert checker.independent_win_probability(lottery, tickets, rules) == expected


@pytest.mark.parametrize("lottery", tool.LOTTERIES)
def test_the_checker_matches_the_tool_for_one_ticket(lottery: str) -> None:
    for ticket_count in (1, 3):
        assert checker.independent_random_probability(
            lottery, ticket_count
        ) == tool.random_probability(lottery, ticket_count)


def _counts(lottery: str) -> tuple[int, ...]:
    # Big Lotto K>8 takes about a second per run; the full sweep covers it.
    return (1, 2, 5, 8) if lottery == "BIG_LOTTO" else tuple(range(1, 11))


@pytest.mark.parametrize("lottery", tool.LOTTERIES)
def test_printed_tickets_are_valid_and_keep_the_catalog_probability(lottery: str) -> None:
    for ticket_count in _counts(lottery):
        catalog = checker.catalog_probability(lottery, ticket_count)
        for seed in (0, 1, 20261213):
            result = tool.next_tickets(lottery, ticket_count, random.Random(seed))
            assert checker.structure_violations(lottery, ticket_count, result.tickets) == []
            assert checker.independent_win_probability(lottery, result.tickets) == catalog
            assert result.probability == catalog
            payload = tool.as_json(result)
            assert payload["win_probability"] == f"{catalog.numerator}/{catalog.denominator}"
            assert f"機率：{checker.percent_text(catalog)}" in tool.render_text(result)  # noqa: RUF001


def test_structure_check_flags_broken_tickets() -> None:
    assert checker.structure_violations("BIG_LOTTO", 1, [((1, 1, 2, 3, 4, 5), None)]) == [
        "ticket 1: duplicate number"
    ]
    assert checker.structure_violations("DAILY_539", 1, [((1, 2, 3, 4, 40), None)]) == [
        "ticket 1: number out of range"
    ]
    assert checker.structure_violations("POWER_LOTTO", 1, [((1, 2, 3, 4, 5, 6), 9)]) == [
        "ticket 1: second zone 9 invalid"
    ]
    assert checker.structure_violations("POWER_LOTTO", 2, [((1, 2, 3, 4, 5, 6), None)]) == [
        "ticket count 1 != 2",
        "ticket 1: second zone None invalid",
    ]
