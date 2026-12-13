"""Power Lotto K=7..9: is the catalog layout optimal? (task Q2, R1)

Win definition: any official prize. A draw is a six-set ``D`` of 1..38 and a
zone number ``w`` of 1..8. A ticket ``(S, z)`` wins with ``|S & D| >= 3``, or
with ``|S & D|`` in {1, 2} and ``z == w`` (``evaluate_lottery_prize`` agrees,
see ``prize_rule_cases``). So a draw is lost exactly when every ticket has at
most two hits and every ticket carrying zone ``w`` has none.

Two exchange lemmas reduce the search to a finite list of "structures".

* Zone lemma. If a zone number is unused and another carries two or more
  tickets, moving one of them to the unused zone never lowers coverage. With
  ``C`` the draws that give every ticket at most two hits, ``X`` those of
  ``C`` avoiding the rest of the shared zone and ``Y`` those avoiding the
  moved ticket, the loss changes by ``|X| + |Y| - |X & Y| - |C| <= 0``.
  So K <= 8 uses distinct zones, and K = 9 uses every zone with one zone
  shared by a pair.
* Compression lemma. Write ``E_x`` for the set of tickets holding number
  ``x``. If ``E_x`` is a proper subset of ``E_y`` and ticket ``i`` holds ``y``
  but not ``x``, give ticket ``i`` the number ``x`` instead of ``y``. Pair each
  draw holding ``y`` but not ``x`` with the draw that swaps them. Every other
  ticket has at least as many hits on the first draw of the pair as on the
  second, and ticket ``i`` only swaps its hit counts between them, so each
  pair wins at least as often as before (all zones, all thresholds). The sum
  of ``|E|^2`` falls whenever ``|E_y| - |E_x| >= 2``, so repeated shifts stop
  at a layout where no ``E_x`` is contained in an ``E_y`` that is two or more
  larger. Consequences: an unused number (``E = {}``) cannot coexist with a
  shared one, so K >= 7 uses all 38 numbers, and the shared numbers carry
  exactly ``6K - 38`` extra copies; a ticket inside a number held by three or
  more tickets holds no private number.

A structure is the multiset of ticket sets ``E_x`` of the shared numbers
(``|E_x| >= 2``). Private numbers fill each ticket to six. Structures are built
one shared number at a time and kept once per isomorphism class (tickets
relabelled; the canonical form is an individualisation-refinement search, so
equal forms imply isomorphic structures and a class is never lost).

Losing draws are counted per structure: choose the shared numbers of the draw
by a depth-first walk (every ticket keeps at most two hits), then the private
numbers by a product of per-ticket polynomials; a ticket that must be avoided
is removed by multiplying with the inverse power series of its polynomial.
Every optimum is rebuilt as real tickets and checked with
``exact_power_success``.

K=7 and K=8 are settled by exhaustive enumeration. K=9 has too many classes
(the K=8 tree already holds hundreds of thousands); it gets an upper bound
and a seeded search instead.
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Sequence
from fractions import Fraction
from functools import cache
from math import comb
from pathlib import Path
from typing import Any, Final

NUMBERS: Final = 38
PICK: Final = 6
ZONES: Final = 8
DRAWS: Final = comb(NUMBERS, PICK)
OUTCOMES: Final = ZONES * DRAWS
MAX_HITS_LOSING: Final = 2

type Structure = tuple[int, ...]
"""Sorted ticket bit masks of the shared numbers (bit ``t``: ticket ``t`` holds it)."""
type PowerTicket = tuple[tuple[int, ...], int]
type PowerLayout = tuple[PowerTicket, ...]


def extra_copies(ticket_count: int) -> int:
    return PICK * ticket_count - NUMBERS


def degrees(ticket_count: int, structure: Structure) -> list[int]:
    return [sum(1 for mask in structure if mask >> t & 1) for t in range(ticket_count)]


def is_partial_compressed(ticket_count: int, structure: Structure) -> bool:
    """Hereditary part: loads at most six, no shared set inside one two or more larger."""
    if max(degrees(ticket_count, structure), default=0) > PICK:
        return False
    sizes = sorted(set(structure), key=int.bit_count)
    for index, small in enumerate(sizes):
        for large in sizes[index + 1 :]:
            if small & large == small and large.bit_count() - small.bit_count() >= 2:
                return False
    return True


def is_compressed(ticket_count: int, structure: Structure) -> bool:
    """Full compression: also no private number on a ticket inside a 3+ shared set."""
    if not is_partial_compressed(ticket_count, structure):
        return False
    loads = degrees(ticket_count, structure)
    return all(
        loads[t] == PICK
        for mask in structure
        if mask.bit_count() >= 3
        for t in range(ticket_count)
        if mask >> t & 1
    )


def can_still_compress(ticket_count: int, structure: Structure, room: int) -> bool:
    """A ticket inside a 3+ shared set must reach six shared numbers within ``room``.

    One more shared number of size ``s`` costs ``s - 1`` extra copies and adds
    at most one number to each ticket, so it serves at most ``2 (s - 1)`` of
    the missing numbers: ``room`` copies serve at most ``2 room``.
    """
    loads = degrees(ticket_count, structure)
    needy = 0
    for mask in structure:
        if mask.bit_count() >= 3:
            needy |= mask
    missing = sum(PICK - loads[t] for t in range(ticket_count) if needy >> t & 1)
    return missing <= 2 * room


def _refine(ticket_count: int, structure: Structure, colors: list[int]) -> list[int]:
    while True:
        signatures: list[tuple[int, tuple[tuple[int, ...], ...]]] = []
        for vertex in range(ticket_count):
            incident = sorted(
                tuple(
                    sorted(colors[u] for u in range(ticket_count) if mask >> u & 1 and u != vertex)
                )
                for mask in structure
                if mask >> vertex & 1
            )
            signatures.append((colors[vertex], tuple(incident)))
        ranks = {signature: rank for rank, signature in enumerate(sorted(set(signatures)))}
        refined = [ranks[signature] for signature in signatures]
        if len(set(refined)) == len(set(colors)):
            return refined
        colors = refined


def canonical_form(ticket_count: int, structure: Structure) -> Structure:
    """Largest relabelled structure over an individualisation-refinement tree.

    Every candidate is the structure under some ticket permutation, so equal
    forms mean isomorphic structures; the search is label-independent, so
    isomorphic structures get equal forms.
    """
    best: Structure | None = None

    def visit(colors: list[int]) -> None:
        nonlocal best
        colors = _refine(ticket_count, structure, colors)
        if len(set(colors)) == ticket_count:
            form = tuple(
                sorted(
                    sum(1 << colors[u] for u in range(ticket_count) if mask >> u & 1)
                    for mask in structure
                )
            )
            if best is None or form > best:
                best = form
            return
        cells: defaultdict[int, list[int]] = defaultdict(list)
        for vertex, color in enumerate(colors):
            cells[color].append(vertex)
        cell = min(color for color, members in cells.items() if len(members) > 1)
        branches = cells[cell]
        if not any(mask >> branches[0] & 1 for mask in structure):
            # Tickets with no shared number are interchangeable: one branch is enough.
            branches = branches[:1]
        for vertex in branches:
            split = [2 * color for color in colors]
            split[vertex] = 2 * cell + 1
            visit(split)

    visit([0] * ticket_count)
    if best is None:
        raise AssertionError("refinement produced no leaf")
    return best


def _extensions(ticket_count: int, structure: Structure, room: int) -> Iterator[int]:
    """One more shared number, up to the symmetry of tickets no shared number touches."""
    touched = 0
    for mask in structure:
        touched |= mask
    used = [t for t in range(ticket_count) if touched >> t & 1]
    fresh = [t for t in range(ticket_count) if not touched >> t & 1]
    for size in range(len(used) + 1):
        for chosen in itertools.combinations(used, size):
            for extra in range(len(fresh) + 1):
                tickets = (*chosen, *fresh[:extra])
                if 2 <= len(tickets) <= room + 1:
                    yield sum(1 << t for t in tickets)


@cache
def enumerate_structures(
    ticket_count: int, target: int | None = None, max_touched: int | None = None
) -> tuple[Structure, ...]:
    """One representative per isomorphism class of compressed structures.

    ``target`` defaults to ``6K - 38`` (all 38 numbers used). ``max_touched``
    limits how many tickets hold a shared number (a restricted family for the
    K=9 search; ``None`` means no limit, as the proofs need).
    """
    target = extra_copies(ticket_count) if target is None else target
    touched_cap = ticket_count if max_touched is None else max_touched
    if target <= 0:
        raise ValueError("structures need at least one extra copy")
    levels: list[dict[Structure, Structure]] = [{} for _ in range(target + 1)]
    levels[0][()] = ()
    for weight in range(target):
        for structure in levels[weight].values():
            touched = 0
            for mask in structure:
                touched |= mask
            for mask in _extensions(ticket_count, structure, target - weight):
                if (touched | mask).bit_count() > touched_cap:
                    continue
                grown = tuple(sorted((*structure, mask)))
                grown_weight = weight + mask.bit_count() - 1
                if not is_partial_compressed(ticket_count, grown) or not can_still_compress(
                    ticket_count, grown, target - grown_weight
                ):
                    continue
                form = canonical_form(ticket_count, grown)
                levels[grown_weight].setdefault(form, form)
        levels[weight] = {}
    return tuple(sorted(s for s in levels[target].values() if is_compressed(ticket_count, s)))


@cache
def _inverse_series(private: int) -> tuple[int, ...]:
    """Power series of ``1 / (1 + p t + C(p, 2) t^2)`` up to ``t^6``."""
    poly = [comb(private, k) for k in range(3)]
    inverse = [1] + [0] * PICK
    for degree in range(1, PICK + 1):
        inverse[degree] = -sum(poly[k] * inverse[degree - k] for k in (1, 2) if degree >= k)
    return tuple(inverse)


def _shared_choices(
    ticket_count: int, structure: Structure
) -> dict[tuple[tuple[int, ...], int], int]:
    """(hits per ticket from shared numbers, shared numbers drawn) -> ways."""
    types = sorted(Counter(structure).items())
    states: dict[tuple[tuple[int, ...], int], int] = {((0,) * ticket_count, 0): 1}
    for mask, multiplicity in types:
        members = [t for t in range(ticket_count) if mask >> t & 1]
        following: defaultdict[tuple[tuple[int, ...], int], int] = defaultdict(int)
        for (hits, drawn), ways in states.items():
            following[(hits, drawn)] += ways
            for count in range(1, min(multiplicity, PICK - drawn) + 1):
                if any(hits[t] + count > MAX_HITS_LOSING for t in members):
                    break
                raised = list(hits)
                for t in members:
                    raised[t] += count
                following[(tuple(raised), drawn + count)] += ways * comb(multiplicity, count)
        states = dict(following)
    return states


def avoid_counts(ticket_count: int, structure: Structure, avoid: Sequence[int]) -> dict[int, int]:
    """For each ticket mask ``A``: six-sets with at most two hits on every ticket, none on ``A``."""
    loads = degrees(ticket_count, structure)
    private = [PICK - load for load in loads]
    result = dict.fromkeys(avoid, 0)
    for (hits, drawn), ways in _shared_choices(ticket_count, structure).items():
        need = PICK - drawn
        product = [1] + [0] * need
        for t in range(ticket_count):
            top = min(MAX_HITS_LOSING - hits[t], private[t])
            poly = [comb(private[t], k) for k in range(top + 1)]
            product = [
                sum(poly[k] * product[d - k] for k in range(len(poly)) if d >= k)
                for d in range(need + 1)
            ]
        hit_mask = sum(1 << t for t in range(ticket_count) if hits[t])
        for mask in avoid:
            if mask & hit_mask:
                continue
            series = product
            for t in range(ticket_count):
                if mask >> t & 1:
                    inverse = _inverse_series(private[t])
                    series = [
                        sum(series[k] * inverse[d - k] for k in range(d + 1))
                        for d in range(need + 1)
                    ]
            result[mask] += ways * series[need]
    return result


def best_zone_split(ticket_count: int, structure: Structure) -> tuple[int, tuple[int, int] | None]:
    """Fewest lost outcomes over zone assignments allowed by the zone lemma.

    K <= 8: distinct zones, ``8 - K`` empty zones lose every draw in ``C``.
    K = 9: every zone used, the pair ``(a, b)`` shares one zone.
    """
    singles = [1 << t for t in range(ticket_count)]
    if ticket_count <= ZONES:
        counts = avoid_counts(ticket_count, structure, [0, *singles])
        lost = (ZONES - ticket_count) * counts[0] + sum(counts[s] for s in singles)
        return lost, None
    if ticket_count != ZONES + 1:
        raise ValueError("zone split is implemented for K <= 9")
    pairs = [(a, b) for a, b in itertools.combinations(range(ticket_count), 2)]
    masks = [*singles, *((1 << a) | (1 << b) for a, b in pairs)]
    counts = avoid_counts(ticket_count, structure, masks)
    base = sum(counts[s] for s in singles)
    return min(
        (base - counts[1 << a] - counts[1 << b] + counts[(1 << a) | (1 << b)], (a, b))
        for a, b in pairs
    )


def realize(
    ticket_count: int, structure: Structure, pair: tuple[int, int] | None = None
) -> PowerLayout:
    """Real tickets: shared numbers first (1, 2, ...), then private ones; zones 1..8."""
    numbers: list[list[int]] = [[] for _ in range(ticket_count)]
    label = 1
    for mask in structure:
        for t in range(ticket_count):
            if mask >> t & 1:
                numbers[t].append(label)
        label += 1
    for ticket in numbers:
        while len(ticket) < PICK:
            ticket.append(label)
            label += 1
    if label - 1 > NUMBERS:
        raise ValueError("structure needs more than 38 numbers")
    if pair is None:
        zones = list(range(1, ticket_count + 1))
    else:
        others = iter(range(2, ZONES + 1))
        zones = [1 if t in pair else next(others) for t in range(ticket_count)]
    return tuple(sorted((tuple(ticket), zone) for ticket, zone in zip(numbers, zones, strict=True)))


def structure_of(layout: Iterable[PowerTicket]) -> tuple[int, Structure]:
    """Ticket count and the (uncanonical) shared-number structure of a layout."""
    tickets = [frozenset(numbers) for numbers, _ in layout]
    masks = [
        sum(1 << t for t, ticket in enumerate(tickets) if number in ticket)
        for number in range(1, NUMBERS + 1)
    ]
    return len(tickets), tuple(sorted(mask for mask in masks if mask.bit_count() >= 2))


def layout_sha256(layout: Iterable[PowerTicket]) -> str:
    canonical = sorted([sorted(numbers), zone] for numbers, zone in layout)
    text = json.dumps(canonical, separators=(",", ":"))
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def _number_masks(ticket_count: int, structure: Structure) -> list[int]:
    """All 38 ticket sets: the shared ones, then each ticket's private numbers."""
    masks = list(structure)
    for t, load in enumerate(degrees(ticket_count, structure)):
        masks.extend([1 << t] * (PICK - load))
    if len(masks) != NUMBERS:
        raise ValueError("structure must use exactly 38 numbers")
    return masks


def _neighbours(ticket_count: int, structure: Structure) -> set[Structure]:
    """Move one ticket off a shared number onto a number it does not hold."""
    masks = _number_masks(ticket_count, structure)
    found: set[Structure] = set()
    for y, source in enumerate(masks):
        if source.bit_count() < 2:
            continue
        for t in range(ticket_count):
            if not source >> t & 1:
                continue
            for x, target in enumerate(masks):
                if x == y or target >> t & 1:
                    continue
                moved = list(masks)
                moved[y] = source & ~(1 << t)
                moved[x] = target | (1 << t)
                found.add(tuple(sorted(m for m in moved if m.bit_count() >= 2)))
    return found


def local_search(
    ticket_count: int, start: Structure, seed: int, rounds: int, kick: int = 3
) -> tuple[int, Structure, tuple[int, int] | None]:
    """Iterated best-improvement descent over single moves, from ``start``.

    Deterministic for a given seed. Returns the fewest lost outcomes seen, its
    structure and zone pair. A heuristic: it never proves optimality.
    """
    import random

    rng = random.Random(seed)
    memo: dict[Structure, tuple[int, tuple[int, int] | None]] = {}

    def score(structure: Structure) -> tuple[int, tuple[int, int] | None]:
        if structure not in memo:
            memo[structure] = best_zone_split(ticket_count, structure)
        return memo[structure]

    def descend(structure: Structure) -> Structure:
        while True:
            current = score(structure)[0]
            best = min(_neighbours(ticket_count, structure), key=lambda s: (score(s)[0], s))
            if score(best)[0] >= current:
                return structure
            structure = best

    current = descend(tuple(sorted(start)))
    best = current
    for _ in range(rounds):
        trial = current
        for _ in range(kick):
            trial = rng.choice(sorted(_neighbours(ticket_count, trial)))
        trial = descend(trial)
        if score(trial)[0] <= score(current)[0]:
            current = trial
        if score(current)[0] < score(best)[0]:
            best = current
    lost, pair = score(best)
    return lost, best, pair


def prize_rule_cases() -> list[dict[str, Any]]:
    """Every (first-zone hits, zone hit) case through ``evaluate_lottery_prize``.

    Raises if the official evaluator disagrees with the win rule used here.
    """
    from lottolab.domain.draws import LotteryType
    from lottolab.domain.prize_evaluation import evaluate_lottery_prize

    winning = (1, 2, 3, 4, 5, 6)
    rows: list[dict[str, Any]] = []
    for hits in range(PICK + 1):
        ticket = (*winning[:hits], *range(31, 31 + PICK - hits))
        for zone_hit in (False, True):
            result = evaluate_lottery_prize(
                lottery_type=LotteryType.POWER_LOTTO,
                predicted_main_numbers=ticket,
                predicted_special_number=1 if zone_hit else 2,
                winning_main_numbers=winning,
                winning_special_number=1,
            )
            expected = hits >= 3 or (hits >= 1 and zone_hit)
            if result.is_winner != expected:
                raise AssertionError(f"rule mismatch at hits={hits} zone_hit={zone_hit}")
            rows.append(
                {
                    "zone1_hits": hits,
                    "zone2_hit": zone_hit,
                    "is_winner": result.is_winner,
                    "prize_tier": result.prize_tier,
                }
            )
    return rows


def factorized_wins(layout: Sequence[PowerTicket]) -> int:
    """Won outcomes by a separate route: every six-set once, its eight zones in closed form.

    For each of the 2,760,681 six-sets the hits of every ticket are counted
    (numpy); the set wins all eight zones when some ticket has three or more
    hits, otherwise exactly the zones of tickets with one or two hits.
    """
    import numpy as np

    draws = np.array(list(itertools.combinations(range(1, NUMBERS + 1), PICK)), dtype=np.int8)
    any_three = np.zeros(len(draws), dtype=bool)
    zone_hit = np.zeros((ZONES, len(draws)), dtype=bool)
    for numbers, zone in layout:
        member = np.zeros(NUMBERS + 1, dtype=np.int8)
        member[list(numbers)] = 1
        hits = member[draws].sum(axis=1)
        any_three |= hits >= 3
        zone_hit[zone - 1] |= hits >= 1
    covered = int(any_three.sum()) * ZONES
    covered += int((zone_hit & ~any_three).sum())
    return covered
