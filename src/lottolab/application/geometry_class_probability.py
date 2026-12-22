"""Exact Big Lotto probability from a portfolio's number membership classes.

A geometry key groups the 49 possible main numbers by the set of tickets that
contain each number. Enumerating how many numbers a six-number draw takes from
each class avoids visiting every individual draw when the resulting number of
class allocations is small.
"""

from __future__ import annotations

from fractions import Fraction
from math import comb

import numpy as np
from numpy.typing import NDArray

type GeometryKey = tuple[tuple[int, int], ...]
type _UInt64Array = NDArray[np.uint64]
type _Int64Array = NDArray[np.int64]
type _Int8Array = NDArray[np.int8]
type _BoolArray = NDArray[np.bool_]

_POOL_SIZE = 49
_DRAW_SIZE = 6
_SPECIAL_COUNT = 43
_TOTAL_MAIN_DRAWS = comb(_POOL_SIZE, _DRAW_SIZE)


def _validated_classes(key: GeometryKey, ticket_count: int) -> tuple[tuple[int, int], ...]:
    if type(ticket_count) is not int or ticket_count < 1:
        raise ValueError("ticket count must be a positive integer")
    if not key:
        raise ValueError("geometry key must contain membership classes")

    upper_mask = (1 << ticket_count) - 1
    classes: list[tuple[int, int]] = []
    seen_masks: set[int] = set()
    per_ticket = [0] * ticket_count
    for membership, count in key:
        if (
            type(membership) is not int
            or membership < 0
            or membership > upper_mask
            or type(count) is not int
            or count < 1
        ):
            raise ValueError("invalid geometry membership class")
        if membership in seen_masks:
            raise ValueError("duplicate geometry membership class")
        seen_masks.add(membership)
        classes.append((membership, count))
        for ticket_index in range(ticket_count):
            if membership & (1 << ticket_index):
                per_ticket[ticket_index] += count

    if tuple(sorted(classes)) != key:
        raise ValueError("geometry classes must be sorted")
    if sum(count for _, count in classes) != _POOL_SIZE:
        raise ValueError("geometry classes must cover the 49-number pool")
    if any(size != _DRAW_SIZE for size in per_ticket):
        raise ValueError("each ticket geometry must contain six numbers")
    return tuple(classes)


def geometry_class_composition_count(key: GeometryKey, ticket_count: int) -> int:
    """Count feasible ways to take six numbers across membership classes.

    This is the number of allocation vectors the class enumerator visits. The
    inexpensive bounded dynamic program is used to route large structures back
    to the established complete draw-space evaluator.
    """
    classes = _validated_classes(key, ticket_count)
    ways = [0] * (_DRAW_SIZE + 1)
    ways[0] = 1
    for _, class_size in classes:
        next_ways = [0] * (_DRAW_SIZE + 1)
        for selected in range(_DRAW_SIZE + 1):
            if ways[selected] == 0:
                continue
            maximum_take = min(class_size, _DRAW_SIZE - selected)
            for taken in range(maximum_take + 1):
                next_ways[selected + taken] += ways[selected]
        ways = next_ways
    return ways[_DRAW_SIZE]


def geometry_class_expectations(key: GeometryKey, ticket_count: int) -> tuple[Fraction, Fraction]:
    """Return exact M3+ and current any-prize probabilities using integer weights.

    Each allocation vector is weighted by the product of binomial choices from
    its classes. Only the final M3+ and official any-prize outcome counts are
    converted to ``Fraction``.
    """
    classes = _validated_classes(key, ticket_count)
    word_count = (ticket_count + 15) // 16

    packed_classes: list[_UInt64Array] = []
    for membership, _ in classes:
        packed = np.zeros(word_count, dtype=np.uint64)
        for ticket_index in range(ticket_count):
            if membership & (1 << ticket_index):
                word_index, nibble_index = divmod(ticket_index, 16)
                packed[word_index] |= np.uint64(1 << (4 * nibble_index))
        packed_classes.append(packed)

    # Every ticket's hit count occupies one four-bit lane. Six picked numbers
    # keep every lane at or below six, so additions cannot carry between lanes.
    hits: _UInt64Array = np.zeros((1, word_count), dtype=np.uint64)
    remaining: _Int8Array = np.array([_DRAW_SIZE], dtype=np.int8)
    weights: _Int64Array = np.array([1], dtype=np.int64)
    selected_by_class: _Int8Array = np.zeros((1, 0), dtype=np.int8)

    for (_, class_size), packed in zip(classes, packed_classes, strict=True):
        hit_parts: list[_UInt64Array] = []
        remaining_parts: list[_Int8Array] = []
        weight_parts: list[_Int64Array] = []
        selection_parts: list[_Int8Array] = []
        for taken in range(min(_DRAW_SIZE, class_size) + 1):
            active = remaining >= taken
            if not bool(np.any(active)):
                continue
            kept_hits = hits[active]
            kept_remaining = remaining[active]
            kept_weights = weights[active]
            kept_selections = selected_by_class[active]
            hit_parts.append(kept_hits + packed * np.uint64(taken))
            remaining_parts.append(kept_remaining - taken)
            weight_parts.append(kept_weights * comb(class_size, taken))
            new_selection = np.full((int(np.count_nonzero(active)), 1), taken, dtype=np.int8)
            selection_parts.append(np.hstack((kept_selections, new_selection)))
        hits = np.vstack(hit_parts)
        remaining = np.concatenate(remaining_parts)
        weights = np.concatenate(weight_parts)
        selected_by_class = np.vstack(selection_parts)

    complete = remaining == 0
    hits = hits[complete]
    weights = weights[complete]
    selected_by_class = selected_by_class[complete]
    if int(weights.sum(dtype=np.int64)) != _TOTAL_MAIN_DRAWS:
        raise ArithmeticError("class enumeration did not cover every six-number draw")

    bit_zero = np.uint64(0x1111111111111111)
    bit_one = np.uint64(0x2222222222222222)
    bit_two = np.uint64(0x4444444444444444)
    has_three_or_more: _BoolArray = np.zeros(weights.size, dtype=np.bool_)
    for word_index in range(word_count):
        lane = hits[:, word_index]
        has_three_or_more |= (lane & bit_two) != 0
        has_three_or_more |= (((lane & bit_one) >> np.uint64(1)) & (lane & bit_zero)) != 0

    m3_plus_draw_count = int(weights[has_three_or_more].sum(dtype=np.int64))
    no_m3_hits = ~has_three_or_more
    remaining_hits = hits[no_m3_hits]
    remaining_weights = weights[no_m3_hits]
    remaining_selection = selected_by_class[no_m3_hits]
    rescued_special_count = 0

    # After M3+ draws are removed, a set second hit bit identifies exactly two
    # main hits. For each such ticket, every class it owns contributes its
    # not-main-drawn numbers to the union of legal special-number winners.
    for class_index, ((membership, class_size), packed) in enumerate(
        zip(classes, packed_classes, strict=True)
    ):
        if membership == 0:
            continue
        ticket_bits = packed * np.uint64(2)
        has_two_hits: _BoolArray = np.zeros(remaining_weights.size, dtype=np.bool_)
        for word_index in range(word_count):
            has_two_hits |= (remaining_hits[:, word_index] & ticket_bits[word_index]) != 0
        if bool(np.any(has_two_hits)):
            eligible_weights = remaining_weights[has_two_hits]
            selected_count = remaining_selection[has_two_hits, class_index].astype(np.int64)
            rescued_special_count += int(
                np.sum(eligible_weights * (class_size - selected_count), dtype=np.int64)
            )

    return (
        Fraction(m3_plus_draw_count, _TOTAL_MAIN_DRAWS),
        Fraction(
            m3_plus_draw_count * _SPECIAL_COUNT + rescued_special_count,
            _TOTAL_MAIN_DRAWS * _SPECIAL_COUNT,
        ),
    )
