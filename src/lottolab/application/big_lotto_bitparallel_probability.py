"""Exact Big Lotto portfolio probabilities using bit-parallel ticket lanes.

Each uint64 stores one bit for each of up to 64 distinct tickets. Three
bit planes hold per-ticket match counts for a main draw, so the full
``C(49, 6)`` space is visited with NumPy operations rather than a Python loop
over every draw and ticket. Duplicate tickets are removed because these are
union events.
"""

from __future__ import annotations

import itertools
from collections.abc import Sequence
from math import comb
from threading import Lock

import numpy as np
import numpy.typing as npt

from lottolab.research.b649_official_any_prize_engine import (
    ExactPortfolioProbability,
    ticket_mask,
)

type _UInt64Array = npt.NDArray[np.uint64]
type _UInt8Array = npt.NDArray[np.uint8]

_POOL_SIZE = 49
_DRAW_SIZE = 6
_SPECIAL_COUNT = 43
_TOTAL_MAIN_DRAWS = comb(_POOL_SIZE, _DRAW_SIZE)
_TABLE_LOCK = Lock()
_quartets: _UInt8Array | None = None
_quartet_starts: npt.NDArray[np.int64] | None = None
_quartet_masks: _UInt64Array | None = None


def _quartet_tables() -> tuple[_UInt8Array, npt.NDArray[np.int64], _UInt64Array]:
    """Build immutable shared 4-number tables once, including under threads."""
    global _quartets, _quartet_starts, _quartet_masks
    if _quartets is None:
        with _TABLE_LOCK:
            if _quartets is None:
                quartets = np.asarray(
                    tuple(itertools.combinations(range(_POOL_SIZE), 4)), dtype=np.uint8
                )
                starts = np.searchsorted(
                    quartets[:, 0], np.arange(_POOL_SIZE + 1), side="left"
                ).astype(np.int64, copy=False)
                masks = np.bitwise_or.reduce(
                    np.left_shift(np.uint64(1), quartets.astype(np.uint64)), axis=1
                )
                quartets.flags.writeable = False
                starts.flags.writeable = False
                masks.flags.writeable = False
                _quartets, _quartet_starts, _quartet_masks = quartets, starts, masks
    assert _quartets is not None and _quartet_starts is not None and _quartet_masks is not None
    return _quartets, _quartet_starts, _quartet_masks


def evaluate_big_lotto_bitparallel(
    portfolio: Sequence[Sequence[int]],
) -> ExactPortfolioProbability:
    """Return exact M3+ and any-prize probabilities for a Big Lotto portfolio.

    The arithmetic is entirely integer based. ``m3_plus`` counts main draws
    with any ticket matching at least three numbers. The any-prize numerator
    adds, for each remaining main draw, the union of legal special numbers
    completing a two-match ticket.
    """
    if not portfolio:
        raise ValueError("portfolio must contain at least one ticket")
    unique: list[tuple[int, ...]] = []
    seen: set[tuple[int, ...]] = set()
    for raw_ticket in portfolio:
        ticket = tuple(raw_ticket)
        if (
            len(ticket) != _DRAW_SIZE
            or len(set(ticket)) != _DRAW_SIZE
            or any(type(number) is not int or not 1 <= number <= _POOL_SIZE for number in ticket)
        ):
            raise ValueError(f"illegal ticket: {ticket}")
        canonical = tuple(sorted(ticket))
        if canonical not in seen:
            seen.add(canonical)
            unique.append(canonical)

    quartets, quartet_starts, quartet_masks = _quartet_tables()
    ticket_count = len(unique)
    word_count = (ticket_count + 63) // 64
    membership = np.zeros((word_count, _POOL_SIZE), dtype=np.uint64)
    # Each byte selects the union of ticket number masks for one group of eight
    # lanes whose main hit count is exactly two.
    byte_unions = np.zeros(((ticket_count + 7) // 8, 256), dtype=np.uint64)
    byte_patterns = np.arange(256, dtype=np.uint16)
    for index, ticket in enumerate(unique):
        lane_bit = np.uint64(1 << (index % 64))
        word_index = index // 64
        mask = ticket_mask(ticket)
        for number in ticket:
            membership[word_index, number - 1] |= lane_bit
        byte_index = index // 8
        byte_bit = 1 << (index % 8)
        byte_unions[byte_index, (byte_patterns & byte_bit) != 0] |= np.uint64(mask)

    # For each four-number suffix, encode counts from those four numbers into
    # three bit planes, one bit per ticket lane.
    suffix_planes: list[tuple[_UInt64Array, _UInt64Array, _UInt64Array]] = []
    for word_index in range(word_count):
        a, b, c, d = (membership[word_index, quartets[:, column]] for column in range(4))
        first_two = a ^ b
        first_pair = a & b
        last_two = c ^ d
        last_pair = c & d
        carry = first_two & last_two
        plane0 = first_two ^ last_two
        plane1 = first_pair ^ last_pair ^ carry
        plane2 = (first_pair & last_pair) | (carry & (first_pair ^ last_pair))
        suffix_planes.append((plane0, plane1, plane2))

    three_or_more_draws = 0
    rescued_special_outcomes = 0
    for low in range(_POOL_SIZE):
        low_mask = np.uint64(1 << low)
        for high in range(low + 1, _POOL_SIZE - 4):
            high_mask = np.uint64(1 << high)
            start = int(quartet_starts[high + 1])
            if start >= quartets.shape[0]:
                break
            first_two_zero = membership[:, low] ^ membership[:, high]
            first_two_one = membership[:, low] & membership[:, high]
            draw_union: _UInt64Array | None = None
            exactly_two: list[_UInt64Array] = []
            for word_index, (suffix0, suffix1, suffix2) in enumerate(suffix_planes):
                base0 = first_two_zero[word_index]
                base1 = first_two_one[word_index]
                add0 = suffix0[start:]
                carry0 = suffix0[start:] & base0
                add1 = suffix1[start:] ^ base1
                plane0 = add0 ^ base0
                carry1 = suffix1[start:] & base1
                plane1 = add1 ^ carry0
                plane2 = suffix2[start:] | carry1 | (carry0 & add1)
                at_least_three = plane2 | (plane1 & plane0)
                if draw_union is None:
                    draw_union = at_least_three.copy()
                else:
                    draw_union |= at_least_three
                exactly_two.append(plane1 & ~plane0 & ~plane2)
            assert draw_union is not None
            has_three = draw_union != 0
            three_or_more_draws += int(np.count_nonzero(has_three))
            no_three_indices = np.flatnonzero(~has_three)
            if no_three_indices.size == 0:
                continue

            special_union = np.zeros(no_three_indices.size, dtype=np.uint64)
            for word_index, two_lanes in enumerate(exactly_two):
                selected = two_lanes[no_three_indices].view(np.uint8).reshape(-1, 8)
                first_byte = word_index * 8
                byte_limit = min(8, byte_unions.shape[0] - first_byte)
                for offset in range(byte_limit):
                    special_union |= byte_unions[first_byte + offset, selected[:, offset]]
            drawn_numbers = quartet_masks[start:][no_three_indices] | low_mask | high_mask
            special_union &= ~drawn_numbers
            rescued_special_outcomes += int(
                np.bitwise_count(special_union).sum(dtype=np.int64)
            )

    return ExactPortfolioProbability(
        main_draw_count=_TOTAL_MAIN_DRAWS,
        special_count=_SPECIAL_COUNT,
        m3_plus_draw_count=three_or_more_draws,
        official_any_prize_outcome_count=(three_or_more_draws * _SPECIAL_COUNT)
        + rescued_special_outcomes,
    )


__all__ = ["evaluate_big_lotto_bitparallel"]
