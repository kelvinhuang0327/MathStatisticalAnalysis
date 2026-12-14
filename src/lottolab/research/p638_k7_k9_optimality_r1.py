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

K=7 and K=8 are settled by exhaustive enumeration (22 and 14,301 classes).
K=9 was not enumerated in full: even the pairs-only family with seven tickets
touched by shared numbers did not finish in ten minutes. It gets a rigorous
upper bound (``k9_overlap_union_bound``), the exhaustive pairs-only family
with at most six touched tickets, and a seeded local search instead.
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import random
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
    ticket_count: int,
    target: int | None = None,
    max_touched: int | None = None,
    max_shared: int | None = None,
) -> tuple[Structure, ...]:
    """One representative per isomorphism class of compressed structures.

    ``target`` defaults to ``6K - 38`` (all 38 numbers used). ``max_touched``
    limits how many tickets hold a shared number and ``max_shared`` how many
    tickets share one number (restricted families for the K=9 search; ``None``
    means no limit, as the proofs need).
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
                if (touched | mask).bit_count() > touched_cap or (
                    max_shared is not None and mask.bit_count() > max_shared
                ):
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


def _three_plus(universe: int, block: int) -> int:
    """Six-sets of a ``universe`` holding three or more of a fixed ``block``."""
    return sum(
        comb(block, j) * comb(universe - block, PICK - j) for j in range(3, min(block, PICK) + 1)
    )


def k9_overlap_union_bound() -> tuple[int, int]:
    """Fewest lost outcomes any K=9 layout can have, and the pair overlap that attains it.

    After the lemmas, all 38 numbers are used, seven zones hold one ticket and
    one zone holds a pair ``(a, b)``. Write ``o_ik = |S_i & S_k|``; then
    ``sum_{i<k} o_ik = sum_x C(|E_x|, 2) >= sum_x (|E_x| - 1) = 16``.

    * A single zone ``i`` loses every six-set of the 32 numbers outside
      ``S_i`` with at most two hits on each other ticket. Inside those 32
      numbers ticket ``k`` keeps ``6 - o_ik`` numbers, so by the union bound
      ``N_i >= C(32, 6) - sum_k g32(6 - o_ik)``.
    * The pair zone loses the six-sets of the ``26 + o_ab`` numbers outside
      ``S_a | S_b`` with at most two hits everywhere; ticket ``k`` keeps at most
      ``6 - (o_ak + o_bk - min(o_ak, o_bk, o_ab))`` of them, and
      ``o_ak + o_bk <= 6 + o_ab``.

    The sum of these floors is separable over ticket pairs, so its minimum over
    every overlap pattern with total 16 is an exact knapsack (dynamic
    programming over the 21 single-single pairs and the 7 single tickets, for
    each ``o_ab``). Dropping the ``max(0, .)`` on each zone only lowers it.
    """
    total = extra_copies(ZONES + 1)
    full32 = _three_plus(32, PICK)
    best: tuple[int, int] | None = None
    for pair_overlap in range(PICK + 1):
        universe = 26 + pair_overlap
        room = total - pair_overlap
        infinity = OUTCOMES * 10
        reduction = [0] + [infinity] * room
        single_pair = [2 * (full32 - _three_plus(32, PICK - o)) for o in range(PICK + 1)]
        for _ in range(comb(ZONES - 1, 2)):
            following = [infinity] * (room + 1)
            for used, value in enumerate(reduction):
                for o in range(min(PICK, room - used) + 1):
                    following[used + o] = min(following[used + o], value + single_pair[o])
            reduction = following
        for _ in range(ZONES - 1):
            following = [infinity] * (room + 1)
            for used, value in enumerate(reduction):
                for p in range(PICK + 1):
                    for q in range(PICK + 1):
                        if used + p + q > room or p + q > PICK + pair_overlap:
                            continue
                        kept = PICK - (p + q - min(p, q, pair_overlap))
                        cost = (
                            (full32 - _three_plus(32, PICK - p))
                            + (full32 - _three_plus(32, PICK - q))
                            + (_three_plus(universe, PICK) - _three_plus(universe, kept))
                        )
                        following[used + p + q] = min(following[used + p + q], value + cost)
            reduction = following
        floor = (
            (ZONES - 1) * (comb(32, PICK) - (ZONES) * full32)
            + comb(universe, PICK)
            - (ZONES - 1) * _three_plus(universe, PICK)
            + reduction[room]
        )
        if best is None or floor < best[0]:
            best = floor, pair_overlap
    if best is None:
        raise AssertionError("no overlap pattern")
    return best


REPO_ROOT = Path(__file__).resolve().parents[3]
CERTIFICATE_PATH = REPO_ROOT / "docs/research/matrix-native-results/p638-k7-k9-optimality-r1.json"
CHECK_COMMAND: Final = "PYTHONPATH=src python -m lottolab.research.p638_k7_k9_optimality_r1 --check"
PREVIOUS_K9_BOUND: Final = Fraction(2698009, 3155064)
K9_FAMILY: Final = {"max_touched": 6, "max_shared": 2}
K9_SEARCH_SEEDS: Final = (1,)
K9_SEARCH_ROUNDS: Final = 8
WORKERS: Final = 2


def _percent(value: Fraction) -> str:
    return f"{float(value) * 100:.4f}"


def _gap_pp(upper: Fraction, value: Fraction) -> str:
    return f"{float(upper - value) * 100:.4f}"


def _ticket_lists(ticket_count: int, structure: Structure) -> list[list[int]]:
    return [[t for t in range(ticket_count) if mask >> t & 1] for mask in structure]


def _layout_json(layout: Iterable[PowerTicket]) -> list[list[Any]]:
    return [[list(numbers), zone] for numbers, zone in sorted(layout)]


def _evaluate_all(
    ticket_count: int, structures: Sequence[Structure]
) -> list[tuple[int, tuple[int, int] | None]]:
    from concurrent.futures import ProcessPoolExecutor

    with ProcessPoolExecutor(max_workers=WORKERS) as pool:
        return list(
            pool.map(best_zone_split, [ticket_count] * len(structures), structures, chunksize=64)
        )


def _catalog(ticket_count: int) -> tuple[PowerLayout, Fraction, str]:
    from lottolab.application.other_lottery_layout_search import best_known_power

    known = best_known_power(ticket_count)
    if known is None:
        raise ValueError(f"no catalog layout at K={ticket_count}")
    layout = tuple(sorted((tuple(sorted(n)), z) for n, z in known.tickets))
    return layout, known.probability, known.source


def _exhaustive_section(ticket_count: int) -> dict[str, Any]:
    from lottolab.application.power_lotto_exact import exact_power_success

    structures = enumerate_structures(ticket_count)
    scored = _evaluate_all(ticket_count, structures)
    lost = min(score for score, _ in scored)
    optimal = [s for (score, _), s in zip(scored, structures, strict=True) if score == lost]
    best = optimal[0]
    layout = realize(ticket_count, best)
    probability = Fraction(OUTCOMES - lost, OUTCOMES)
    if exact_power_success(layout) != probability:
        raise AssertionError("structure count and exact evaluator differ")
    catalog, catalog_probability, source = _catalog(ticket_count)
    _, catalog_structure = structure_of(catalog)
    catalog_lost = best_zone_split(ticket_count, catalog_structure)[0]
    if Fraction(OUTCOMES - catalog_lost, OUTCOMES) != catalog_probability:
        raise AssertionError("catalog structure count differs from its probability")
    return {
        "ticket_count": ticket_count,
        "method": "exhaustive over compressed structures (zone and compression lemmas)",
        "classes": len(structures),
        "classes_with_a_3plus_shared_number": sum(
            1 for s in structures if max(m.bit_count() for m in s) >= 3
        ),
        "optimum_lost_outcomes": lost,
        "optimum_probability": str(probability),
        "optimum_percent": _percent(probability),
        "optimal_classes": len(optimal),
        "optimum_structure_tickets": _ticket_lists(ticket_count, best),
        "optimum_layout": _layout_json(layout),
        "optimum_layout_sha256": layout_sha256(layout),
        "optimum_factorized_wins": factorized_wins(layout),
        "catalog_source": source,
        "catalog_probability": str(catalog_probability),
        "catalog_percent": _percent(catalog_probability),
        "catalog_layout_sha256": layout_sha256(catalog),
        "catalog_lost_outcomes": catalog_lost,
        "catalog_factorized_wins": factorized_wins(catalog),
        "catalog_is_optimal": catalog_probability == probability,
        "gap_pp": _gap_pp(probability, catalog_probability),
    }


def _k9_section(run_search: bool) -> dict[str, Any]:
    ticket_count = ZONES + 1
    catalog, catalog_probability, source = _catalog(ticket_count)
    _, catalog_structure = structure_of(catalog)
    catalog_lost, _ = best_zone_split(ticket_count, catalog_structure)
    if Fraction(OUTCOMES - catalog_lost, OUTCOMES) != catalog_probability:
        raise AssertionError("catalog structure count differs from its probability")
    bound_lost, bound_pair_overlap = k9_overlap_union_bound()
    bound = Fraction(OUTCOMES - bound_lost, OUTCOMES)
    family = enumerate_structures(
        ticket_count, None, K9_FAMILY["max_touched"], K9_FAMILY["max_shared"]
    )
    family_scores = _evaluate_all(ticket_count, family)
    family_lost = min(score for score, _ in family_scores)
    section: dict[str, Any] = {
        "ticket_count": ticket_count,
        "method": "rigorous upper bound + exhaustive restricted family + seeded local search",
        "catalog_source": source,
        "catalog_probability": str(catalog_probability),
        "catalog_percent": _percent(catalog_probability),
        "catalog_layout_sha256": layout_sha256(catalog),
        "catalog_lost_outcomes": catalog_lost,
        "catalog_factorized_wins": factorized_wins(catalog),
        "upper_bound_lost_outcomes_floor": bound_lost,
        "upper_bound_probability": str(bound),
        "upper_bound_percent": _percent(bound),
        "upper_bound_argmin_pair_overlap": bound_pair_overlap,
        "previous_upper_bound_probability": str(PREVIOUS_K9_BOUND),
        "previous_upper_bound_percent": _percent(PREVIOUS_K9_BOUND),
        "gap_pp": _gap_pp(bound, catalog_probability),
        "previous_gap_pp": _gap_pp(PREVIOUS_K9_BOUND, catalog_probability),
        "restricted_family": {
            **K9_FAMILY,
            "classes": len(family),
            "best_lost_outcomes": family_lost,
            "classes_at_best": sum(1 for score, _ in family_scores if score == family_lost),
            "best_equals_catalog": family_lost == catalog_lost,
        },
    }
    if run_search:
        runs: list[dict[str, Any]] = []
        for seed in K9_SEARCH_SEEDS:
            lost, structure, _ = local_search(
                ticket_count, catalog_structure, seed, K9_SEARCH_ROUNDS
            )
            runs.append({"seed": seed, "rounds": K9_SEARCH_ROUNDS, "best_lost_outcomes": lost})
            if lost < catalog_lost:
                raise AssertionError(f"search improved K=9: {structure}")
        section["local_search_from_catalog"] = runs
    return section


def certificate_payload(run_search: bool = True) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema": "p638-k7-k9-optimality-r1",
        "check_command": CHECK_COMMAND,
        "draws": DRAWS,
        "outcomes": OUTCOMES,
        "win_rule_cases": prize_rule_cases(),
        "k7": _exhaustive_section(7),
        "k8": _exhaustive_section(8),
        "k9": _k9_section(run_search),
    }
    return json.loads(json.dumps(payload))


def check_certificate(run_search: bool = True) -> list[str]:
    stored: Any = json.loads(CERTIFICATE_PATH.read_text(encoding="utf-8"))
    fresh = certificate_payload(run_search)
    if not run_search:
        stored["k9"].pop("local_search_from_catalog", None)
    return [key for key in sorted(set(stored) | set(fresh)) if stored.get(key) != fresh.get(key)]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true")
    mode.add_argument("--check", action="store_true")
    parser.add_argument("--skip-search", action="store_true", help="skip the K=9 local search")
    args = parser.parse_args(argv)
    if args.write:
        payload = certificate_payload(not args.skip_search)
        CERTIFICATE_PATH.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        print(f"wrote {CERTIFICATE_PATH.relative_to(REPO_ROOT)}")
        return 0
    mismatches = check_certificate(not args.skip_search)
    for key in mismatches:
        print(f"mismatch: {key}")
    return 1 if mismatches else 0


if __name__ == "__main__":
    sys.exit(main())
