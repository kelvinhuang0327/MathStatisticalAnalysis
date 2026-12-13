"""Exhaustive optimum of 今彩539 K=8 and K=10 layouts (any prize: two hits on a ticket).

Generalises the K=9 proof of ``t539_k9_exhaustive_optimum_r1`` (PR #686, not
merged; its method is copied here so this module stands alone) to any ticket
count ``K`` with ``5K >= 39``.

* A draw of five of 39 numbers is lost exactly when no two of its numbers share
  a ticket, so the task is to minimise those "independent" five-sets.
* Exchange lemma (``other_lottery_bounds_r1``): while a number is used twice and
  another is unused, moving one copy to the unused number never lowers
  coverage. ``K`` tickets hold ``5K`` slots, so some optimum uses all 39
  numbers and the copies beyond the first sum to ``E = 5K - 39``
  (K=8: 1, K=9: 6, K=10: 11).
* A number is then fixed by the set of tickets holding it. Numbers on one
  ticket only ("private") are interchangeable within that ticket, so a layout
  is fixed, up to relabelling, by the multiset of ticket-sets of its shared
  numbers (each of size two or more, ``sum(size - 1) = E``, at most five
  numbers on a ticket). This is a multi-hypergraph on the ``K`` tickets.
* Every such multiset is built by adding shared numbers one at a time, in
  order of total weight, keeping one representative per isomorphism class
  (tickets relabelled) at each weight. Tickets no shared number touches yet
  are interchangeable, so an added number takes any subset of the touched
  tickets plus the first few untouched ones. Classes are told apart by an
  exact canonical form (individualisation and refinement; leaves compared by
  the sorted relabelled ticket masks; twin tickets branch once).

Losing draws are counted in closed form: choose shared numbers whose
ticket-sets are pairwise disjoint, then at most one private number from each
remaining ticket (an elementary symmetric polynomial of the private counts).
Optimum layouts are rebuilt as real tickets and checked against
``exact_t539_success_probability`` and against a walk over all C(39, 5) draws.
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import sys
import time
from collections.abc import Iterator, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from fractions import Fraction
from math import comb
from pathlib import Path
from typing import Any, Final, cast

from lottolab.application.other_lottery_layout_search import best_known_t539
from lottolab.application.t539_best_layout import exact_t539_success_probability
from lottolab.research.other_lottery_bounds_r1 import T539, chained_bounds

REPO_ROOT = Path(__file__).resolve().parents[3]
CERTIFICATE_PATH = (
    REPO_ROOT / "docs/research/matrix-native-results/t539-k8-k10-exhaustive-optimum-r1.json"
)
CHECK_COMMAND: Final = (
    "PYTHONPATH=src python -m lottolab.research.t539_k8_k10_exhaustive_optimum_r1 --check"
)

NUMBERS: Final = 39
PICK: Final = 5
DRAWS: Final = comb(NUMBERS, PICK)

type Structure = tuple[int, ...]
"""Sorted ticket bit masks of the shared numbers (bit ``t``: ticket ``t`` holds it)."""
type CanonKey = tuple[int, ...]
type Ticket = tuple[int, ...]
type Layout = tuple[Ticket, ...]


def extra_copies(ticket_count: int) -> int:
    extra = PICK * ticket_count - NUMBERS
    if extra < 0:
        raise ValueError("fewer than 39 slots: the disjoint layout is optimal")
    return extra


def weight(structure: Structure) -> int:
    return sum(mask.bit_count() - 1 for mask in structure)


def loads(structure: Structure, ticket_count: int) -> list[int]:
    return [sum(1 for mask in structure if mask >> t & 1) for t in range(ticket_count)]


def _refine(colors: list[int], members: list[list[int]], incident: list[list[int]]) -> list[int]:
    """Equitable colouring of tickets; colours are ranks of label-free signatures."""
    distinct = len(set(colors))
    while True:
        edge_sig = [tuple(sorted([colors[u] for u in mem])) for mem in members]
        sigs = [
            (colors[v], tuple(sorted([edge_sig[i] for i in incident[v]])))
            for v in range(len(colors))
        ]
        order = sorted(set(sigs))
        ranks = {sig: rank for rank, sig in enumerate(order)}
        refined = [ranks[sig] for sig in sigs]
        if len(order) == distinct:
            return refined
        colors, distinct = refined, len(order)


def canonical_form(structure: Structure, ticket_count: int) -> CanonKey:
    """Equal for two structures exactly when they differ by relabelling tickets."""
    members = [[u for u in range(ticket_count) if mask >> u & 1] for mask in structure]
    incident = [
        [i for i, mask in enumerate(structure) if mask >> v & 1] for v in range(ticket_count)
    ]
    best: CanonKey | None = None
    stack: list[list[int]] = [[0] * ticket_count]
    while stack:
        colors = _refine(stack.pop(), members, incident)
        sizes = [0] * ticket_count
        for c in colors:
            sizes[c] += 1
        cell = next((c for c in range(ticket_count) if sizes[c] > 1), -1)
        if cell < 0:
            key = tuple(sorted([sum([1 << colors[u] for u in mem]) for mem in members]))
            if best is None or key < best:
                best = key
            continue
        twins: set[tuple[int, ...]] = set()
        for v in range(ticket_count):
            signature = tuple(incident[v])
            if colors[v] == cell and signature not in twins:
                twins.add(signature)
                child = [2 * c for c in colors]
                child[v] -= 1
                stack.append(child)
    if best is None:
        raise AssertionError("search tree has no leaf")
    return best


def brute_canonical_form(structure: Structure, ticket_count: int) -> CanonKey:
    """Minimum over every ticket permutation (slow; for tests on few tickets)."""
    return min(
        tuple(
            sorted(
                sum(1 << perm[u] for u in range(ticket_count) if mask >> u & 1)
                for mask in structure
            )
        )
        for perm in itertools.permutations(range(ticket_count))
    )


def extensions(structure: Structure, ticket_count: int, room: int) -> Iterator[int]:
    """One more shared number of weight at most ``room``, up to untouched-ticket symmetry."""
    touched = 0
    for mask in structure:
        touched |= mask
    load = loads(structure, ticket_count)
    used = [t for t in range(ticket_count) if touched >> t & 1 and load[t] < PICK]
    fresh = [t for t in range(ticket_count) if not touched >> t & 1]
    for size in range(len(used) + 1):
        for chosen in itertools.combinations(used, size):
            for extra in range(len(fresh) + 1):
                tickets = (*chosen, *fresh[:extra])
                if len(tickets) < 2 or len(tickets) - 1 > room:
                    continue
                yield sum(1 << t for t in tickets)


def _elementary(values: Sequence[int], degree: int) -> int:
    sums = [1] + [0] * degree
    for value in values:
        for j in range(degree, 0, -1):
            sums[j] += sums[j - 1] * value
    return sums[degree]


def losing_draws(structure: Structure, ticket_count: int) -> int:
    """Five-sets with no two numbers on one ticket, in closed form."""
    private = [PICK - load for load in loads(structure, ticket_count)]
    full = (1 << ticket_count) - 1
    total = 0

    def walk(start: int, covered: int, size: int) -> None:
        nonlocal total
        free = full & ~covered
        rest = [private[t] for t in range(ticket_count) if free >> t & 1]
        total += _elementary(rest, PICK - size)
        if size == PICK:
            return
        for i in range(start, len(structure)):
            mask = structure[i]
            if not covered & mask:
                walk(i + 1, covered | mask, size + 1)

    walk(0, 0, 0)
    return total


@dataclass(frozen=True)
class FinalClass:
    structure: Structure
    lost: int


type Level = dict[CanonKey, Structure]


def _grow_chunk(
    args: tuple[Sequence[Structure], int, int, int],
) -> tuple[dict[int, Level], dict[CanonKey, FinalClass]]:
    """Children of some parents of one weight: intermediate levels and final classes."""
    parents, parent_weight, ticket_count, extra = args
    levels: dict[int, Level] = {}
    finals: dict[CanonKey, FinalClass] = {}
    for parent in parents:
        for mask in extensions(parent, ticket_count, extra - parent_weight):
            child = tuple(sorted((*parent, mask)))
            child_weight = parent_weight + mask.bit_count() - 1
            key = canonical_form(child, ticket_count)
            if child_weight == extra:
                if key not in finals:
                    finals[key] = FinalClass(child, losing_draws(child, ticket_count))
            else:
                levels.setdefault(child_weight, {}).setdefault(key, child)
    return levels, finals


def _chunks(items: Sequence[Structure], parts: int) -> list[Sequence[Structure]]:
    step = max(1, -(-len(items) // parts))
    return [items[i : i + step] for i in range(0, len(items), step)]


def enumerate_classes(
    ticket_count: int, *, workers: int = 1, log: bool = False, extra: int | None = None
) -> dict[CanonKey, FinalClass]:
    """One representative (with its loss) per isomorphism class of full structures.

    ``extra`` overrides the total weight ``5K - 39`` (tests on small cases only).
    """
    if extra is None:
        extra = extra_copies(ticket_count)
    if extra == 0:
        empty: Structure = ()
        return {(): FinalClass(empty, losing_draws(empty, ticket_count))}
    levels: dict[int, Level] = {0: {(): ()}}
    finals: dict[CanonKey, FinalClass] = {}
    started = time.monotonic()
    pool = ProcessPoolExecutor(max_workers=workers) if workers > 1 else None
    try:
        for level_weight in range(extra):
            parents = list(levels.pop(level_weight, {}).values())
            if log:
                elapsed = time.monotonic() - started
                print(
                    f"K={ticket_count} weight={level_weight} parents={len(parents)} "
                    f"finals={len(finals)} elapsed={elapsed:.0f}s",
                    file=sys.stderr,
                    flush=True,
                )
            tasks = [
                (chunk, level_weight, ticket_count, extra)
                for chunk in _chunks(parents, max(1, workers) * 8)
            ]
            outputs = pool.map(_grow_chunk, tasks) if pool is not None else map(_grow_chunk, tasks)
            for child_levels, child_finals in outputs:
                for child_weight, level in child_levels.items():
                    target = levels.setdefault(child_weight, {})
                    for key, structure in level.items():
                        target.setdefault(key, structure)
                for key, final in child_finals.items():
                    finals.setdefault(key, final)
    finally:
        if pool is not None:
            pool.shutdown()
    if log:
        print(
            f"K={ticket_count} classes={len(finals)} elapsed={time.monotonic() - started:.0f}s",
            file=sys.stderr,
            flush=True,
        )
    return finals


def realize(structure: Structure, ticket_count: int) -> Layout:
    """Concrete tickets: shared numbers first, then private numbers in order."""
    tickets: list[list[int]] = [[] for _ in range(ticket_count)]
    number = 0
    for mask in structure:
        number += 1
        for t in range(ticket_count):
            if mask >> t & 1:
                tickets[t].append(number)
    for ticket in tickets:
        while len(ticket) < PICK:
            number += 1
            ticket.append(number)
    if number != NUMBERS or any(len(ticket) != PICK for ticket in tickets):
        raise ValueError("structure does not use every number exactly")
    return tuple(tuple(sorted(ticket)) for ticket in tickets)


def structure_of(tickets: Sequence[Sequence[int]]) -> Structure:
    """Shared-number structure of a layout that uses every number."""
    holders: dict[int, int] = {}
    for t, ticket in enumerate(tickets):
        for number in ticket:
            holders[number] = holders.get(number, 0) | 1 << t
    if len(holders) != NUMBERS:
        raise ValueError("expected a layout covering all 39 numbers")
    return tuple(sorted(mask for mask in holders.values() if mask.bit_count() > 1))


def losing_draws_by_enumeration(tickets: Sequence[Sequence[int]]) -> int:
    """Independent check: walk all C(39, 5) draws and count the lost ones."""
    masks = [sum(1 << n for n in ticket) for ticket in tickets]
    lost = 0
    for draw in itertools.combinations(range(1, NUMBERS + 1), PICK):
        drawn = sum(1 << n for n in draw)
        if all((mask & drawn).bit_count() < 2 for mask in masks):
            lost += 1
    return lost


def layout_sha256(tickets: Sequence[Sequence[int]]) -> str:
    text = json.dumps([list(ticket) for ticket in tickets], separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


def _percent(value: Fraction) -> str:
    return f"{float(value) * 100:.4f}"


def _describe(structure: Structure, lost: int, ticket_count: int) -> dict[str, Any]:
    won = DRAWS - lost
    tickets = realize(structure, ticket_count)
    return {
        "shared_ticket_sets": [
            [t + 1 for t in range(ticket_count) if mask >> t & 1] for mask in structure
        ],
        "ticket_loads": loads(structure, ticket_count),
        "losing_draws": lost,
        "winning_draws": won,
        "probability": str(Fraction(won, DRAWS)),
        "probability_percent": _percent(Fraction(won, DRAWS)),
        "tickets": [list(ticket) for ticket in tickets],
        "layout_sha256": layout_sha256(tickets),
    }


def count_payload(ticket_count: int, classes: dict[CanonKey, FinalClass]) -> dict[str, Any]:
    """Certificate entry for one ticket count from its full class list."""
    ranked = sorted(classes.values(), key=lambda item: (item.lost, item.structure))
    best_lost = ranked[0].lost
    optimal = [item for item in ranked if item.lost == best_lost]
    catalog = best_known_t539(ticket_count)
    if catalog is None:
        raise ValueError(f"no K={ticket_count} catalog layout")
    catalog_tickets = tuple(tuple(ticket) for ticket in catalog.tickets)
    if exact_t539_success_probability(catalog_tickets) != catalog.probability:
        raise ValueError("catalog probability does not match the exact evaluator")
    catalog_structure = structure_of(catalog_tickets)
    catalog_lost = losing_draws(catalog_structure, ticket_count)
    catalog_key = canonical_form(catalog_structure, ticket_count)
    bound_rows = {k: (bound, binding) for k, bound, binding in chained_bounds(T539)}
    bound, binding = bound_rows[ticket_count]
    optimum = Fraction(DRAWS - best_lost, DRAWS)
    best_tickets = realize(optimal[0].structure, ticket_count)
    if Fraction(DRAWS - best_lost, DRAWS) != exact_t539_success_probability(best_tickets):
        raise ValueError("closed form disagrees with the exact evaluator")
    return {
        "ticket_count": ticket_count,
        "extra_copies": extra_copies(ticket_count),
        "isomorphism_classes": len(classes),
        "optimal_classes": len(optimal),
        "optimum": _describe(optimal[0].structure, best_lost, ticket_count),
        "other_optima": [
            _describe(item.structure, item.lost, ticket_count) for item in optimal[1:4]
        ],
        "runners_up": [
            _describe(item.structure, item.lost, ticket_count)
            for item in ranked[len(optimal) : len(optimal) + 3]
        ],
        "worst_losing_draws": ranked[-1].lost,
        "optimum_probability": str(optimum),
        "optimum_probability_percent": _percent(optimum),
        "catalog": {
            "source": catalog.source,
            "tickets": [list(ticket) for ticket in catalog_tickets],
            "layout_sha256": layout_sha256(catalog_tickets),
            "probability": str(catalog.probability),
            "probability_percent": _percent(catalog.probability),
            "losing_draws": catalog_lost,
            "is_optimal": catalog_lost == best_lost,
            "is_in_class_list": catalog_key in classes,
            "gap_to_optimum_pp": f"{float(optimum - catalog.probability) * 100:.4f}",
        },
        "chained_upper_bound_r1": {
            "binding": binding,
            "upper_bound_outcomes": bound,
            "upper_bound_probability_percent": _percent(Fraction(bound, DRAWS)),
            "slack_over_optimum_pp": f"{float(Fraction(bound, DRAWS) - optimum) * 100:.4f}",
        },
    }


def _canonical_sha256(payload: dict[str, Any]) -> str:
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


def build_certificate(counts: Sequence[int], *, workers: int, log: bool) -> dict[str, Any]:
    entries: dict[str, Any] = {}
    seconds: dict[str, float] = {}
    for count in counts:
        started = time.monotonic()
        entries[str(count)] = count_payload(
            count, enumerate_classes(count, workers=workers, log=log)
        )
        seconds[str(count)] = round(time.monotonic() - started, 1)
    payload: dict[str, Any] = {
        "task_id": "T539_K8_K10_EXHAUSTIVE_OPTIMUM_R1",
        "event": "ANY_OFFICIAL_PRIZE",
        "draw_count": DRAWS,
        "reduction": "exchange lemma: some optimum uses all 39 numbers; classes are "
        "multi-hypergraphs of shared numbers on the K tickets, sum(size - 1) = 5K - 39, "
        "at most five numbers per ticket, up to ticket relabelling",
        "method_credit": "K=9 method of t539_k9_exhaustive_optimum_r1 (PR #686), generalised",
        "counts": entries,
        "check_command": CHECK_COMMAND,
    }
    return {
        "payload": payload,
        "payload_sha256": _canonical_sha256(payload),
        "run_seconds": seconds,
        "workers": workers,
    }


def check_certificate(
    path: Path = CERTIFICATE_PATH, *, counts: Sequence[int] = (8, 9), workers: int = 1
) -> list[str]:
    """Recompute the listed counts and compare (empty list means it checks)."""
    stored: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    payload: Any = stored.get("payload")
    if not isinstance(payload, dict):
        return ["certificate has no payload"]
    body = cast(dict[str, Any], payload)
    problems: list[str] = []
    if stored.get("payload_sha256") != _canonical_sha256(body):
        problems.append("payload_sha256 does not match the payload")
    stored_counts = cast(dict[str, Any], body.get("counts", {}))
    for count in counts:
        fresh = count_payload(count, enumerate_classes(count, workers=workers))
        if stored_counts.get(str(count)) != fresh:
            problems.append(f"K={count} differs from a fresh recomputation")
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true", help="recompute and compare")
    group.add_argument("--write", action="store_true", help="write the certificate file")
    group.add_argument(
        "--enumerate-draws",
        action="store_true",
        help="count lost draws of the pinned optimum and catalog layouts over all C(39, 5)",
    )
    parser.add_argument("--counts", default="8,9,10", help="ticket counts, comma separated")
    parser.add_argument("--workers", type=int, default=2)
    args = parser.parse_args(argv)
    counts = [int(part) for part in str(args.counts).split(",")]
    if args.enumerate_draws:
        stored = json.loads(CERTIFICATE_PATH.read_text(encoding="utf-8"))["payload"]["counts"]
        ok = True
        for count in counts:
            entry = stored[str(count)]
            for label, block in (("optimum", entry["optimum"]), ("catalog", entry["catalog"])):
                lost = losing_draws_by_enumeration(block["tickets"])
                same = lost == block["losing_draws"]
                ok = ok and same
                print(f"K={count} {label} lost={lost} pinned={block['losing_draws']} equal={same}")
        return 0 if ok else 1
    if args.write:
        certificate = build_certificate(counts, workers=args.workers, log=True)
        text = json.dumps(certificate, indent=2, ensure_ascii=False) + "\n"
        CERTIFICATE_PATH.write_text(text, encoding="utf-8")
        print(f"wrote {CERTIFICATE_PATH.relative_to(REPO_ROOT)}")
        return 0
    problems = check_certificate(counts=counts, workers=args.workers)
    for problem in problems:
        print(f"FAIL: {problem}", file=sys.stderr)
    print("OK" if not problems else "FAILED")
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())
