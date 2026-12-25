"""Independent recheck of Big Lotto overlap LP upper-bound certificates.

Reads the r1, r2 and r3 certificates and recomputes every bound from the stored
multipliers. The r3 certificate adds per-ticket overlap rows: ``q_o`` counts
tickets whose overlaps with all other tickets add up to ``o``. It deliberately
imports nothing from ``lottolab``: outcome counts come from a number-by-number
dynamic program, and the linear program is evaluated column by column from the
corresponding overlap lemmas.

Exit code 0 means every recomputed bound equals the stored one.
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import sys
from collections.abc import Iterator, Sequence
from fractions import Fraction
from functools import cache
from math import comb
from pathlib import Path
from typing import Any, cast

POOL = 49
SIZE = 6
DRAWN = 7  # six main numbers and the special
NEEDED = 3
K10_OPTIMUM_OUTCOMES = 176_345_645
R1_K15_BOUND_OUTCOMES = 250_123_531
CERTIFICATE = Path(__file__).resolve().parents[1] / (
    "docs/research/matrix-native-results/biglotto-overlap-lp-upper-bounds-r1.json"
)


@cache
def sets_winning_all(memberships: tuple[int, ...], tickets: int) -> int:
    """7-sets holding >= 3 numbers of every ticket; ``memberships`` has one mask per number."""
    states: dict[tuple[int, ...], int] = {(0,) * (tickets + 1): 1}
    for mask in memberships:
        grown = dict(states)
        for state, ways in states.items():
            if state[0] == DRAWN:
                continue
            after = (
                state[0] + 1,
                *(min(NEEDED, hit + (mask >> i & 1)) for i, hit in enumerate(state[1:])),
            )
            grown[after] = grown.get(after, 0) + ways
        states = grown
    return states.get((DRAWN, *(NEEDED,) * tickets), 0)


def numbers_of(blocks: Sequence[tuple[int, int]]) -> tuple[int, ...]:
    masks = [mask for size, mask in blocks for _ in range(size)]
    return tuple(masks + [0] * (POOL - len(masks)))


SINGLE = sets_winning_all(numbers_of([(SIZE, 1)]), 1)


def pair(t: int) -> int:
    return sets_winning_all(numbers_of([(SIZE - t, 1), (SIZE - t, 2), (t, 3)]), 2)


def three_ticket_types(cap: int) -> Iterator[tuple[tuple[int, int, int], int, int]]:
    """``(sorted pairwise overlaps, common overlap, sets all three win)``."""
    for overlaps in itertools.combinations_with_replacement(range(cap + 1), 3):
        for common in range(overlaps[0] + 1):
            ab, ac, bc = (t - common for t in overlaps)
            a = SIZE - common - ab - ac
            b = SIZE - common - ab - bc
            c = SIZE - common - ac - bc
            blocks = [(common, 7), (ab, 3), (ac, 5), (bc, 6), (a, 1), (b, 2), (c, 4)]
            if min(a, b, c) < 0 or sum(size for size, _ in blocks) > POOL:
                continue
            yield overlaps, common, sets_winning_all(numbers_of(blocks), 3)


def overlap_limit(previous_sets: int) -> int:
    total = comb(POOL, DRAWN)
    return max(
        (
            t
            for t in range(SIZE)
            if Fraction(SINGLE - pair(t)) >= Fraction(SINGLE * (total - previous_sets), total)
        ),
        default=0,
    )


def vectors_in(box: Sequence[tuple[int, int]], ceiling: int) -> Iterator[tuple[int, ...]]:
    """Non-increasing vectors with the i-th entry inside the i-th interval."""
    if not box:
        yield ()
        return
    low, high = box[0]
    for first in range(low, min(high, ceiling) + 1):
        for rest in vectors_in(box[1:], first):
            yield (first, *rest)


def missing_vectors(k: int, boxes: Sequence[Sequence[tuple[int, int]]]) -> int:
    depth = len(boxes[0])
    slots = SIZE * k
    spare = POOL - depth
    needed = {
        vector
        for vector in vectors_in([(1, k)] * depth, k)
        if sum(vector) + spare <= slots <= sum(vector) + spare * vector[-1]
    }
    for box in boxes:
        needed.difference_update(vectors_in(box, k))
    return len(needed)


class Problem:
    """Everything about one ticket count that does not depend on the box."""

    def __init__(self, k: int, previous_sets: int, ticket_rows: bool = False) -> None:
        self.k = k
        self.ticket_rows = ticket_rows
        self.cap = overlap_limit(previous_sets)
        self.types = list(three_ticket_types(self.cap))
        self.pairs = {t: pair(t) for t in range(self.cap + 1)}

    def bound(self, box: Sequence[tuple[int, int]], raw: dict[str, int], scale: int) -> Fraction:
        """``y.rhs + sum upper * positive reduced cost``, column by column."""
        k, depth, top = self.k, len(box), box[0][1]
        overlaps = range(self.cap + 1)
        used: set[str] = set()

        def y(name: str, inequality: bool = True) -> int:
            value = raw.get(name, 0)
            if inequality and value < 0:
                raise ValueError(f"negative multiplier on {name}")
            used.add(name)
            return value

        ranks = range(1, depth + 1)
        taus = range(1, top)
        highs = [box[min(i, depth - 1)][1] for i in range(SIZE)]
        # r3: o = sum over the other tickets of the overlap with this ticket.
        spreads = range(top + 1) if self.ticket_rows else range(0)
        if self.ticket_rows:
            # at most this many numbers can have degree 1 (degrees 1..top add to 6k)
            singles = max(0, (POOL * top - SIZE * k) // (top - 1)) if top > 1 else SIZE
            ticket_overlaps = range(SIZE - min(SIZE, singles), sum(d - 1 for d in highs) + 1)
        else:
            ticket_overlaps = range(0)
        total = (
            y("numbers", False) * POOL
            + y("slots", False) * SIZE * k
            + y("triples", False) * comb(k, 3)
            + y("moment1", False) * k * SINGLE
        )
        if self.ticket_rows:
            total += y("tickets", False) * k
        for i in ranks:
            total += y(f"at_least_{i}") * -i + y(f"at_most_{i}") * (i - 1)
        for r in ranks:
            total += y(f"excess_triple_{r}") * -sum(comb(low, 3) for low, _ in box[:r])
            total += y(f"excess_pair_{r}") * -sum(comb(low, 2) for low, _ in box[:r])

        def column(cost: int, upper: int) -> int:
            return max(0, cost) * upper

        # c_j: how many 7-sets exactly j tickets win.
        for j in range(1, k + 1):
            price = (
                y("moment1", False) * j
                + y("moment2", False) * comb(j, 2)
                + y("moment3", False) * comb(j, 3)
            )
            total += column(scale - price, k * SINGLE // j)
        # n_d: how many numbers are on exactly d tickets.
        for d in range(1, top + 1):
            price = (
                y("numbers", False)
                + y("slots", False) * d
                - y("pair_overlaps", False) * comb(d, 2)
                - y("triple_overlaps", False) * comb(d, 3)
            )
            for i, (low, high) in enumerate(box, start=1):
                price += y(f"at_least_{i}") * (-1 if d >= low else 0)
                price += y(f"at_most_{i}") * (1 if d > high else 0)
            for r in ranks:
                price -= y(f"excess_triple_{r}") * comb(d, 3)
                price -= y(f"excess_pair_{r}") * comb(d, 2)
            for tau in taus:
                price -= y(f"ticket_tau_{tau}_sum") * (k - 1) * d * max(0, d - 1 - tau)
                price -= y(f"common_tau_{tau}_sum") * comb(d, 2) * max(0, d - 2 - tau)
            if self.ticket_rows:
                price -= y("ticket_overlap_sum", False) * d * (d - 1)
            for s in spreads:
                price -= y(f"ticket_low_{s}") * d * max(0, s + 1 - d)
                price -= y(f"ticket_high_{s}") * d * max(0, d - 1 - s)
            total += column(-price, POOL)
        # q_o (r3): how many tickets have overlap sum o with the other tickets.
        for o in ticket_overlaps:
            price = (
                y("tickets", False)
                + y("ticket_overlap_sum", False) * o
                - y("ticket_square", False) * o * o
            )
            for s in spreads:
                price += y(f"ticket_low_{s}") * max(0, SIZE * s - o)
                price += y(f"ticket_high_{s}") * max(0, o - SIZE * s)
            total += column(-price, k)
        # y_type: how many ticket triples overlap in this way.
        for triple, common, wins in self.types:
            price = (
                y("triples", False)
                + y("triple_overlaps", False) * common
                - y("moment3", False) * wins
            )
            for r in ranks:
                price += y(f"excess_triple_{r}") * max(0, common - r)
            if self.ticket_rows:
                a, b, c = triple
                price += y("ticket_square", False) * 2 * (a * b + a * c + b * c)
            for t in overlaps:
                times = triple.count(t)
                in_common = times * common
                on_tickets = times * (sum(triple) - t)
                price += y(f"pairs_in_triples_{t}", False) * times
                price += y(f"common_cap_{t}") * in_common + y(f"ticket_cap_{t}") * on_tickets
                for tau in taus:
                    price += y(f"common_tau_{tau}_{t}") * in_common
                    price += y(f"ticket_tau_{tau}_{t}") * on_tickets
            name = "y" + "".join(map(str, (*triple, common)))
            used.add(name)
            total += column(-price, comb(k, 3))
        # P_t: how many ticket pairs share t numbers.
        for t in overlaps:
            price = (
                y(f"pairs_in_triples_{t}", False) * -(k - 2)
                + y("pair_overlaps", False) * t
                - y("moment2", False) * self.pairs[t]
                - y(f"common_cap_{t}") * sum(max(0, d - 2) for d in highs[:t])
                - y(f"ticket_cap_{t}") * 2 * max(0, sum(d - 1 for d in highs) - t)
            )
            for r in ranks:
                price += y(f"excess_pair_{r}") * max(0, t - r)
            if self.ticket_rows:
                price += y("ticket_square", False) * 2 * t * t
            for tau in taus:
                price -= y(f"ticket_tau_{tau}_{t}") * 2 * (SIZE * tau - t)
                price -= y(f"common_tau_{tau}_{t}") * t * tau
            total += column(-price, comb(k, 2))
        # Excess variables are unbounded above, so their columns must be closed.
        for tau in taus:
            for t in overlaps:
                if y(f"ticket_tau_{tau}_{t}") > y(f"ticket_tau_{tau}_sum"):
                    raise ValueError(f"open ticket excess column at tau={tau} t={t}")
                if y(f"common_tau_{tau}_{t}") > y(f"common_tau_{tau}_sum"):
                    raise ValueError(f"open common excess column at tau={tau} t={t}")
        unknown = set(raw) - used
        if unknown:
            raise ValueError(f"unknown rows in certificate: {sorted(unknown)}")
        return Fraction(total, scale)


def recheck(payload: dict[str, Any]) -> tuple[list[tuple[int, int]], list[str]]:
    """``(ticket count, bound in outcomes)`` for every row, plus any problems."""
    is_r2 = payload.get("task_id") == "BIGLOTTO_OVERLAP_LP_UPPER_BOUNDS_R2"
    is_r3 = payload.get("task_id") == "BIGLOTTO_OVERLAP_LP_UPPER_BOUNDS_R3"
    first, last = (21, 38) if is_r2 else (16, 20) if is_r3 else (11, 20)
    previous = (
        315_186_781 // DRAWN
        if is_r2
        else R1_K15_BOUND_OUTCOMES // DRAWN
        if is_r3
        else K10_OPTIMUM_OUTCOMES // DRAWN
    )
    bounds: list[tuple[int, int]] = []
    problems: list[str] = []
    expected_counts = last - first + 1
    if len(payload["rows"]) != expected_counts:
        return bounds, ["rows do not list every ticket count"]
    for expected, row in zip(range(first, last + 1), payload["rows"], strict=True):
        k = row["ticket_count"]
        if k != expected:
            return bounds, [f"expected K={expected}, found K={k}"]
        problem = Problem(k, previous, ticket_rows=is_r3)
        boxes = [[(low, high) for low, high in leaf["box"]] for leaf in row["leaves"]]
        if missed := missing_vectors(k, boxes):
            problems.append(f"K={k}: {missed} degree vectors are in no box")
        worst = max(
            problem.bound(box, leaf["duals"], payload["dual_scale"])
            for box, leaf in zip(boxes, row["leaves"], strict=True)
        )
        previous = worst.numerator // worst.denominator
        if is_r2:
            prior_bound = bounds[-1][1] // DRAWN if bounds else 315_186_781 // DRAWN
            previous = min(previous, prior_bound + SINGLE, comb(POOL, DRAWN))
        bounds.append((k, previous * DRAWN))
        if row["upper_bound_outcomes"] != previous * DRAWN:
            problems.append(f"K={k}: recomputed {previous * DRAWN} differs from the stored bound")
    return bounds, problems


def verify_certificate(stored: dict[str, Any]) -> tuple[list[tuple[int, int]], list[str]]:
    """Check the payload digest and independently recompute every stored bound."""
    payload = stored.get("payload")
    if not isinstance(payload, dict):
        return [], ["certificate has no payload"]
    payload_dict = cast(dict[str, Any], payload)
    normalized = cast(dict[str, Any], json.loads(json.dumps(payload_dict)))
    digest = hashlib.sha256(
        json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()
    if stored.get("payload_sha256") != digest:
        return [], ["payload_sha256 does not match the payload"]
    bounds, found = recheck(payload_dict)
    return bounds, found


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("certificate", nargs="?", type=Path, default=CERTIFICATE)
    args = parser.parse_args(argv)
    stored = json.loads(args.certificate.read_text(encoding="utf-8"))
    bounds, problems = verify_certificate(stored)
    total = comb(POOL, DRAWN) * DRAWN
    for k, outcomes in bounds:
        print(f"K={k} bound {Fraction(outcomes, total)} = {outcomes / total:.4%}")
    for problem in problems:
        print(f"FAIL: {problem}", file=sys.stderr)
    print("OK" if not problems else "FAILED")
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())
