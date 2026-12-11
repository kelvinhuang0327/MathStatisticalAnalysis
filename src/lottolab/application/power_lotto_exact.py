"""Exact Power Lotto success probabilities for complete ticket portfolios."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from fractions import Fraction
from functools import lru_cache
from itertools import combinations
from math import comb

DRAW_COUNT = comb(38, 6)
_number_masks_cache: tuple[int, ...] | None = None


def _number_masks() -> tuple[int, ...]:
    global _number_masks_cache
    if _number_masks_cache is None:
        array_size = (DRAW_COUNT + 7) // 8
        arrays = [bytearray(array_size) for _ in range(38)]
        for index, draw in enumerate(combinations(range(38), 6)):
            byte_index, bit = index >> 3, 1 << (index & 7)
            for number in draw:
                arrays[number][byte_index] |= bit
        _number_masks_cache = tuple(int.from_bytes(array, "little") for array in arrays)
    return _number_masks_cache


@lru_cache(maxsize=96)
def _ticket_masks(numbers: tuple[int, ...]) -> tuple[int, int]:
    masks = _number_masks()
    first, second, third, fourth, fifth, sixth = (masks[number - 1] for number in numbers)
    one = first | second | third
    two = (first & second) | (first & third) | (second & third)
    three = first & second & third
    for number_mask in (fourth, fifth, sixth):
        three |= two & number_mask
        two |= one & number_mask
        one |= number_mask
    return one, three


def exact_power_success(tickets: Iterable[tuple[Sequence[int], int]]) -> Fraction:
    """Return the exact chance any ticket wins any Power Lotto prize.

    A draw succeeds when at least one ticket matches three or more first-zone
    numbers, or matches one or two first-zone numbers and its second-zone
    number. All 8 * C(38, 6) legal draws are counted exactly.
    """
    normalized: list[tuple[tuple[int, ...], int]] = []
    for numbers, zone in tickets:
        sorted_numbers = tuple(sorted(numbers))
        if (
            len(sorted_numbers) != 6
            or len(set(sorted_numbers)) != 6
            or any(type(number) is not int or not 1 <= number <= 38 for number in sorted_numbers)
        ):
            raise ValueError("zone 1 must contain six distinct integers in 1..38")
        if type(zone) is not int or not 1 <= zone <= 8:
            raise ValueError("zone 2 must be an integer in 1..8")
        normalized.append((sorted_numbers, zone))

    any_three = 0
    any_one_by_zone = [0] * 8
    for numbers, zone in dict.fromkeys(normalized):
        one, three = _ticket_masks(numbers)
        any_three |= three
        any_one_by_zone[zone - 1] |= one

    count = 8 * any_three.bit_count()
    for one in any_one_by_zone:
        count += (one & ~any_three).bit_count()
    return Fraction(count, 8 * DRAW_COUNT)
