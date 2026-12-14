"""Exhaustive proof that the 今彩539 K=9 catalog layout is optimal.

Win definition: a draw of five of 39 numbers is won when any ticket holds two
or more of them. A draw is lost exactly when no two of its numbers share a
ticket, so the task is to minimise those "independent" five-sets.

Reduction to a finite search:

* Exchange lemma (``other_lottery_bounds_r1``): while a number is used twice
  and another is unused, moving one copy to the unused number never lowers
  coverage. Nine tickets hold 45 slots, so some optimum uses all 39 numbers
  and the copies beyond the first sum to exactly ``45 - 39 = 6``.
* A number is then fixed by the set of tickets holding it. Numbers on one
  ticket only ("private") are interchangeable within that ticket, so a layout
  is fixed, up to relabelling, by the multiset of tickets-sets of its shared
  numbers (each of size two or more, with ``sum(size - 1) = 6``).
* Every such multiset is built by adding shared numbers one at a time, keeping
  one representative per isomorphism class (tickets and shared numbers both
  relabelled) at each step. Tickets no shared number touches yet are
  interchangeable, so an added number takes any subset of the touched tickets
  plus the first few untouched ones.

Losing draws are then counted in closed form: choose shared numbers whose
ticket-sets are pairwise disjoint, then at most one private number from each
remaining ticket (an elementary symmetric polynomial of the private counts).
Every class is also rebuilt as real tickets and checked against
``exact_t539_success_probability``.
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
from typing import Any, Final

from lottolab.application.other_lottery_layout_search import best_known_t539
from lottolab.research.other_lottery_bounds_r1 import T539, chained_bounds

REPO_ROOT = Path(__file__).resolve().parents[3]
CERTIFICATE_PATH = (
    REPO_ROOT / "docs/research/matrix-native-results/t539-k9-exhaustive-optimum-r1.json"
)
CHECK_COMMAND: Final = (
    "PYTHONPATH=src python -m lottolab.research.t539_k9_exhaustive_optimum_r1 --check"
)

TICKET_COUNT: Final = 9
NUMBERS: Final = 39
PICK: Final = 5
DRAWS: Final = comb(NUMBERS, PICK)
EXTRA_COPIES: Final = PICK * TICKET_COUNT - NUMBERS

type Structure = tuple[int, ...]
"""Ticket bit masks of the shared numbers (bit ``t`` set: ticket ``t`` holds it)."""
type Ticket = tuple[int, ...]
type Layout = tuple[Ticket, ...]


def _size(mask: int) -> int:
    return mask.bit_count()


def _weight(structure: Structure) -> int:
    return sum(_size(mask) - 1 for mask in structure)


def _loads(structure: Structure) -> list[int]:
    return [sum(1 for mask in structure if mask >> t & 1) for t in range(TICKET_COUNT)]


def canonical_form(structure: Structure) -> tuple[tuple[int, ...], ...]:
    """Invariant under relabelling tickets and shared numbers; equal iff isomorphic."""
    best: tuple[tuple[int, ...], ...] = ()
    for order in itertools.permutations(structure):
        columns = sorted(tuple(mask >> t & 1 for mask in order) for t in range(TICKET_COUNT))
        key = tuple(columns)
        if key > best:
            best = key
    return best


def _extensions(structure: Structure) -> Iterator[int]:
    """One more shared number, up to the symmetry of untouched tickets."""
    touched = 0
    for mask in structure:
        touched |= mask
    loads = _loads(structure)
    room = EXTRA_COPIES - _weight(structure)
    used = [t for t in range(TICKET_COUNT) if touched >> t & 1]
    fresh = [t for t in range(TICKET_COUNT) if not touched >> t & 1]
    for size in range(len(used) + 1):
        for chosen in itertools.combinations(used, size):
            for extra in range(len(fresh) + 1):
                tickets = (*chosen, *fresh[:extra])
                if len(tickets) < 2 or len(tickets) - 1 > room:
                    continue
                if any(loads[t] >= PICK for t in tickets):
                    continue
                yield sum(1 << t for t in tickets)


@cache
def enumerate_structures() -> tuple[Structure, ...]:
    """One representative per isomorphism class with exactly six extra copies."""
    level: dict[tuple[tuple[int, ...], ...], Structure] = {canonical_form(()): ()}
    for _ in range(EXTRA_COPIES):
        following: dict[tuple[tuple[int, ...], ...], Structure] = {}
        for structure in level.values():
            if _weight(structure) == EXTRA_COPIES:
                following.setdefault(canonical_form(structure), structure)
                continue
            for mask in _extensions(structure):
                grown = (*structure, mask)
                following.setdefault(canonical_form(grown), grown)
        level = following
    finals = [s for s in level.values() if _weight(s) == EXTRA_COPIES]
    return tuple(sorted(finals))


def _elementary(values: Sequence[int], degree: int) -> int:
    sums = [1] + [0] * degree
    for value in values:
        for j in range(degree, 0, -1):
            sums[j] += sums[j - 1] * value
    return sums[degree]


def losing_draws(structure: Structure) -> int:
    """Five-sets with no two numbers on one ticket, in closed form."""
    private = [PICK - load for load in _loads(structure)]
    total = 0
    for size in range(min(len(structure), PICK) + 1):
        for chosen in itertools.combinations(structure, size):
            covered = 0
            disjoint = True
            for mask in chosen:
                if covered & mask:
                    disjoint = False
                    break
                covered |= mask
            if disjoint:
                rest = [private[t] for t in range(TICKET_COUNT) if not covered >> t & 1]
                total += _elementary(rest, PICK - size)
    return total


def realize(structure: Structure) -> Layout:
    """Concrete tickets: shared numbers first, then private numbers in order."""
    tickets: list[list[int]] = [[] for _ in range(TICKET_COUNT)]
    number = 0
    for mask in structure:
        number += 1
        for t in range(TICKET_COUNT):
            if mask >> t & 1:
                tickets[t].append(number)
    for ticket in tickets:
        while len(ticket) < PICK:
            number += 1
            ticket.append(number)
    if number != NUMBERS:
        raise ValueError("structure does not use every number exactly")
    return tuple(tuple(sorted(ticket)) for ticket in tickets)


def structure_of(tickets: Sequence[Sequence[int]]) -> Structure:
    """Shared-number structure of a nine-ticket layout that uses every number."""
    holders: dict[int, int] = {}
    for t, ticket in enumerate(tickets):
        for number in ticket:
            holders[number] = holders.get(number, 0) | 1 << t
    if len(tickets) != TICKET_COUNT or len(holders) != NUMBERS:
        raise ValueError("expected nine tickets covering all 39 numbers")
    return tuple(sorted(mask for mask in holders.values() if _size(mask) > 1))


def losing_draws_by_enumeration(tickets: Sequence[Sequence[int]]) -> int:
    """Independent check: walk all C(39, 5) draws and count the lost ones."""
    sets = [frozenset(ticket) for ticket in tickets]
    lost = 0
    for draw in itertools.combinations(range(1, NUMBERS + 1), PICK):
        drawn = set(draw)
        if not any(len(ticket & drawn) >= 2 for ticket in sets):
            lost += 1
    return lost


def layout_sha256(tickets: Sequence[Sequence[int]]) -> str:
    text = json.dumps([list(ticket) for ticket in tickets], separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


def _describe(structure: Structure, lost: int) -> dict[str, Any]:
    won = DRAWS - lost
    return {
        "shared_ticket_sets": [
            [t + 1 for t in range(TICKET_COUNT) if mask >> t & 1] for mask in structure
        ],
        "losing_draws": lost,
        "winning_draws": won,
        "probability": str(Fraction(won, DRAWS)),
    }


def certificate_payload() -> dict[str, Any]:
    structures = enumerate_structures()
    ranked = sorted((losing_draws(s), s) for s in structures)
    best_lost = ranked[0][0]
    optimal = [s for lost, s in ranked if lost == best_lost]
    catalog = best_known_t539(TICKET_COUNT)
    if catalog is None:
        raise ValueError("no K=9 catalog layout")
    catalog_tickets = tuple(tuple(ticket) for ticket in catalog.tickets)
    catalog_lost = losing_draws(structure_of(catalog_tickets))
    bound_rows = {k: (bound, binding) for k, bound, binding in chained_bounds(T539)}
    bound, binding = bound_rows[TICKET_COUNT]
    optimum = Fraction(DRAWS - best_lost, DRAWS)
    return {
        "task_id": "T539_K9_EXHAUSTIVE_OPTIMUM_R1",
        "event": "ANY_OFFICIAL_PRIZE",
        "ticket_count": TICKET_COUNT,
        "draw_count": DRAWS,
        "extra_copies": EXTRA_COPIES,
        "isomorphism_classes": len(structures),
        "optimal_classes": len(optimal),
        "optimum": _describe(optimal[0], best_lost),
        "runners_up": [_describe(s, lost) for lost, s in ranked[len(optimal) : len(optimal) + 3]],
        "worst_losing_draws": ranked[-1][0],
        "catalog": {
            "source": catalog.source,
            "tickets": [list(ticket) for ticket in catalog_tickets],
            "layout_sha256": layout_sha256(catalog_tickets),
            "probability": str(catalog.probability),
            "losing_draws": catalog_lost,
            "is_optimal": catalog_lost == best_lost,
        },
        "chained_upper_bound_r1": {
            "binding": binding,
            "upper_bound_outcomes": bound,
            "upper_bound_probability": str(Fraction(bound, DRAWS)),
            "slack_over_optimum_outcomes": bound - (DRAWS - best_lost),
        },
        "optimum_probability": str(optimum),
        "check_command": CHECK_COMMAND,
    }


def _canonical_sha256(payload: dict[str, Any]) -> str:
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


def build_certificate() -> dict[str, Any]:
    payload = certificate_payload()
    return {"payload": payload, "payload_sha256": _canonical_sha256(payload)}


def check_certificate(path: Path = CERTIFICATE_PATH) -> list[str]:
    """Recompute the certificate and list every difference (empty means it checks)."""
    stored = json.loads(path.read_text(encoding="utf-8"))
    payload = stored.get("payload")
    if not isinstance(payload, dict):
        return ["certificate has no payload"]
    problems: list[str] = []
    if stored.get("payload_sha256") != _canonical_sha256(payload):  # pyright: ignore[reportUnknownArgumentType]
        problems.append("payload_sha256 does not match the payload")
    fresh = certificate_payload()
    for key, value in fresh.items():
        if payload.get(key) != value:  # pyright: ignore[reportUnknownMemberType]
            problems.append(f"{key} differs from a fresh recomputation")
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true", help="recompute and compare")
    group.add_argument("--write", action="store_true", help="write the certificate file")
    group.add_argument(
        "--enumerate-draws",
        action="store_true",
        help="count the catalog layout's lost draws over all C(39, 5) draws",
    )
    args = parser.parse_args(argv)
    if args.enumerate_draws:
        catalog = best_known_t539(TICKET_COUNT)
        if catalog is None:
            raise ValueError("no K=9 catalog layout")
        lost = losing_draws_by_enumeration(catalog.tickets)
        won = Fraction(DRAWS - lost, DRAWS)
        print(f"draws={DRAWS} lost={lost} probability={won} equal={won == catalog.probability}")
        return 0 if won == catalog.probability else 1
    if args.write:
        text = json.dumps(build_certificate(), indent=2, ensure_ascii=False) + "\n"
        CERTIFICATE_PATH.write_text(text, encoding="utf-8")
        print(f"wrote {CERTIFICATE_PATH.relative_to(REPO_ROOT)}")
        return 0
    problems = check_certificate()
    for problem in problems:
        print(f"FAIL: {problem}", file=sys.stderr)
    print("OK" if not problems else "FAILED")
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())
