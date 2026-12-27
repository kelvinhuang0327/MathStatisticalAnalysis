"""539 K=11: the catalog layout is optimal (task GAP2, R1).

Win: at least one ticket matches two or more of the five drawn numbers (any
prize, 普獎 included). Write ``E_x`` for the set of tickets holding number ``x``.
A draw loses exactly when its five numbers have pairwise disjoint ``E_x``
(numbers are links between tickets; a draw loses when no two of its numbers
meet on a ticket).

Compression lemma (the proof of ``p638_k7_k9_optimality_r1``, which works for
every hit threshold). If ``E_x`` is a proper subset of ``E_y`` and ticket ``i``
holds ``y`` but not ``x``, give ticket ``i`` the number ``x`` instead of ``y``.
Pair each draw holding ``y`` but not ``x`` with the draw that swaps them: every
other ticket has at least as many hits on the first draw as on the second, and
ticket ``i`` only swaps its two hit counts, so each pair wins at least as often
as before. The sum of ``|E|^2`` falls whenever ``|E_y| - |E_x| >= 2``, so
repeated shifts end at a layout, no worse, where no ``E_x`` lies inside an
``E_y`` two or more larger. For K=11 (55 ticket slots, 39 numbers):

* no number is unused (``E = {}``) while one is shared, so all 39 are used and
  the shared numbers carry ``55 - 39 = 16`` extra copies, ``sum(|E| - 1)``;
* a ticket inside a set of size three or more holds no private number;
* no pair lies inside a shared set of size four or more, and no heavy set
  inside one two or more larger.

The shared incidences are ``32 - sum(|E| - 2)``, so with a set of size three or
more the ``k`` tickets of those sets need ``5k <= 31``: at most six. Two classes
cover every compressed structure, and nothing is pruned in either:

* **Pairs only.** A loopless multigraph on the 11 tickets with 16 edges and
  degree at most five: 28,120,746 classes by orderly generation (largest
  column-wise pair vector), equal to Burnside's count.
* **Heavy.** Every family of sets of size three or more (on at most six
  tickets, one per class under relabelling), completed by the pairs in every
  way, one per class under ``Aut(F) x Sym(rest)``; each family's class count
  equals its Burnside count under the same group.

Losses are exact integers: a losing draw is a set of pairwise disjoint shared
sets plus private numbers of distinct uncovered tickets (elementary symmetric
polynomials, updated by exact division). The smallest loss is the catalog's,
and it is attained by one class only. Reduced scales (other ticket sizes,
draw sizes and ticket counts) repeat the whole argument and agree with brute
force over every multiset of tickets. The C helper next to this module does the
generation and counting.
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import math
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import dataclass
from fractions import Fraction
from functools import cache
from pathlib import Path
from typing import Any, Final

from lottolab.application.other_lottery_layout_search import best_known_t539
from lottolab.application.t539_best_layout import exact_t539_success_probability
from lottolab.research.p638_k9_degree_two_enumeration_r1 import (
    brute_force_graphs,
    burnside_counts,
)

NUMBERS: Final = 39
PICK: Final = 5
TICKETS: Final = 11
EXTRA: Final = PICK * TICKETS - NUMBERS
"""Extra copies of a K=11 layout on all 39 numbers: 16."""
OUTCOMES: Final = math.comb(NUMBERS, PICK)
SHARDS: Final = 64
WORKERS: Final = 2
REDUCED_LOTTERIES: Final = (
    (7, 3, 3, 4),
    (8, 3, 3, 4),
    (8, 4, 3, 4),
    (8, 3, 3, 5),
    (9, 3, 3, 5),
    (10, 3, 3, 5),
)
"""``(numbers, ticket size, draw size, tickets)``: structural minimum vs brute force."""
REDUCED_FAMILIES: Final = ((8, 3, 3, 6), (9, 3, 3, 6), (10, 3, 3, 7), (10, 4, 3, 5), (12, 4, 3, 6))
"""Heavy-completion class counts, orderly generation vs Burnside."""
REDUCED_GRAPHS: Final = ((5, 6, 5), (6, 7, 3), (6, 9, 5), (7, 8, 4))
"""``(vertices, edges, degree cap)``: orderly listing vs brute force and Burnside."""

REPO_ROOT = Path(__file__).resolve().parents[3]
SOURCE_PATH = Path(__file__).with_suffix(".c")
CERTIFICATE_PATH = REPO_ROOT / "docs/certificates/t539-k11-optimality.json"
MODULE: Final = "lottolab.research.t539_k11_optimality_r1"
CHECK_COMMAND: Final = f"PYTHONPATH=src python -m {MODULE} --check"
FULL_COMMAND: Final = f"PYTHONPATH=src nice python -m {MODULE} --write --work <directory>"

type Permutation = tuple[int, ...]


@dataclass(frozen=True, slots=True)
class Family:
    """Shared sets of size three or more on tickets ``0..k-1``, with its automorphisms."""

    tickets: int
    sets: tuple[int, ...]
    automorphisms: tuple[Permutation, ...]

    @property
    def extra(self) -> int:
        return sum(mask.bit_count() - 1 for mask in self.sets)

    def line(self) -> str:
        images = " ".join(" ".join(map(str, perm)) for perm in self.automorphisms)
        sets = " ".join(map(str, self.sets))
        return f"{self.tickets} {len(self.sets)} {sets} {len(self.automorphisms)} {images}"


# ---- the C helper -------------------------------------------------------


def compile_helper(directory: Path) -> Path:
    """Build the C helper into ``directory``."""
    compiler = shutil.which("cc")
    if compiler is None:
        raise RuntimeError("a C compiler (cc) is required")
    binary = directory / "t539_k11_helper"
    subprocess.run(
        [compiler, "-O3", "-std=c11", "-o", str(binary), str(SOURCE_PATH)],
        check=True,
        capture_output=True,
    )
    return binary


def run_helper(binary: Path, arguments: Sequence[str], text: str = "") -> str:
    done = subprocess.run(
        [str(binary), *arguments], input=text, check=True, capture_output=True, text=True
    )
    return done.stdout


# ---- heavy families -------------------------------------------------------


def _image(mask: int, perm: Sequence[int]) -> int:
    return sum(1 << perm[i] for i in range(len(perm)) if mask >> i & 1)


def _nested_too_deep(sets: Sequence[int]) -> bool:
    """Some set inside another one two or more larger (compression forbids it)."""
    return any(
        a != b and a & b == a and b.bit_count() - a.bit_count() >= 2
        for a in set(sets)
        for b in set(sets)
    )


def _families_on(k: int, extra: int, pick: int) -> list[Family]:
    """Compressed heavy families whose sets cover exactly tickets ``0..k-1``."""
    subsets = [m for m in range(1, 1 << k) if m.bit_count() >= 3]
    perms = list(itertools.permutations(range(k)))
    images = [[_image(m, p) for m in range(1 << k)] for p in perms]
    seen: set[tuple[int, ...]] = set()
    found: list[Family] = []

    def keep(family: list[int], h: int, load: list[int]) -> None:
        # Every class has a member with non-increasing loads: skip the others early.
        if min(load) == 0 or any(a < b for a, b in itertools.pairwise(load)):
            return
        if _nested_too_deep(family):
            return
        incidences = sum(mask.bit_count() for mask in family)
        if pick * k - incidences > 2 * (extra - h):
            return  # the pairs cannot fill the heavy tickets
        if pick * k > 2 * extra - sum(mask.bit_count() - 2 for mask in family):
            return  # more heavy incidences than shared incidences
        canon = min(tuple(sorted(image[m] for m in family)) for image in images)
        if canon in seen:
            return
        seen.add(canon)
        autos = tuple(
            p
            for p, image in zip(perms, images, strict=True)
            if tuple(sorted(image[m] for m in canon)) == canon
        )
        found.append(Family(k, canon, autos))

    def grow(start: int, family: list[int], h: int, load: list[int]) -> None:
        if family:
            keep(family, h, load)
        for index in range(start, len(subsets)):
            mask = subsets[index]
            if h + mask.bit_count() - 1 > extra:
                continue
            new = [load[t] + (mask >> t & 1) for t in range(k)]
            if max(new) > pick:
                continue
            grow(index, [*family, mask], h + mask.bit_count() - 1, new)

    grow(0, [], 0, [0] * k)
    return found


@cache
def heavy_families(
    tickets: int = TICKETS, numbers: int = NUMBERS, pick: int = PICK
) -> tuple[Family, ...]:
    """Every compressed family of shared sets of size >= 3, one per relabelling class.

    The ``k`` heavy tickets hold ``pick`` shared numbers each, and the shared
    incidences are ``2 X - sum(|E| - 2)`` with ``X`` extra copies: ``pick k <= 2 X - 1``.
    """
    extra = pick * tickets - numbers
    found: list[Family] = []
    for k in range(3, tickets + 1):
        if pick * k > 2 * extra - 1:
            break
        found += sorted(_families_on(k, extra, pick), key=lambda family: family.sets)
    return tuple(found)


# ---- independent counting: Burnside --------------------------------------


def _partitions(total: int, top: int) -> Iterator[tuple[int, ...]]:
    if total == 0:
        yield ()
        return
    for part in range(min(total, top), 0, -1):
        for rest in _partitions(total - part, part):
            yield (part, *rest)


@cache
def _rest_fixed(state: tuple[tuple[int, int], ...], edges: int) -> int:
    """Pair multigraphs on rest cycles fixed by the permutation: (cycle length, spare)."""
    if not state:
        return int(edges == 0)
    (length, spare), others = state[0], state[1:]
    inside = [
        (length, 2) if 2 * d != length else (length // 2, 1) for d in range(1, length // 2 + 1)
    ]
    links: list[tuple[int, int, int, int]] = []
    for index, (other, _) in enumerate(others):
        together = math.lcm(length, other)
        links += [(index, together, together // length, together // other)] * math.gcd(
            length, other
        )
    spares = [value for _, value in others]

    def between(position: int, own: int, left: int) -> int:
        if position == len(links):
            following = tuple(sorted((c, s) for (c, _), s in zip(others, spares, strict=True)))
            return _rest_fixed(following, left)
        index, size, mine, theirs = links[position]
        total = copies = 0
        while copies * size <= left and copies * mine <= own and copies * theirs <= spares[index]:
            spares[index] -= copies * theirs
            total += between(position + 1, own - copies * mine, left - copies * size)
            spares[index] += copies * theirs
            copies += 1
        return total

    def within(position: int, own: int, left: int) -> int:
        if position == len(inside):
            return between(0, own, left)
        size, mine = inside[position]
        return sum(
            within(position + 1, own - copies * mine, left - copies * size)
            for copies in range(min(left // size, own // mine) + 1)
        )

    return within(0, spare, edges)


def _cycles(perm: Sequence[int]) -> list[list[int]]:
    seen: set[int] = set()
    out: list[list[int]] = []
    for start in range(len(perm)):
        cycle: list[int] = []
        vertex = start
        while vertex not in seen:
            seen.add(vertex)
            cycle.append(vertex)
            vertex = perm[vertex]
        if cycle:
            out.append(cycle)
    return out


def _fixed_completions(
    sigma: Permutation,
    rest: tuple[int, ...],
    caps: Sequence[int],
    forbid: Callable[[int, int], bool],
    cap: int,
    edges: int,
) -> int:
    """Completions fixed by ``sigma`` on the heavy tickets and cycle type ``rest`` elsewhere."""
    heavy = _cycles(sigma)
    head: list[tuple[list[tuple[int, int]], int]] = []
    for a, cycle in enumerate(heavy):
        size = len(cycle)
        for d in range(1, size // 2 + 1):
            if not forbid(cycle[0], cycle[d]):
                head.append(
                    ([(a, 2 if 2 * d != size else 1)], size if 2 * d != size else size // 2)
                )
        for b in range(a + 1, len(heavy)):
            other = heavy[b]
            together = math.lcm(size, len(other))
            for j in range(math.gcd(size, len(other))):
                if not forbid(cycle[0], other[j]):
                    head.append(([(a, together // size), (b, together // len(other))], together))
    tails = [
        [
            (a, math.lcm(len(c), m) // len(c), math.lcm(len(c), m) // m, math.lcm(len(c), m))
            for a, c in enumerate(heavy)
            for _ in range(math.gcd(len(c), m))
        ]
        for m in rest
    ]

    @cache
    def by_rest(
        b: int, spare: tuple[int, ...], done: tuple[tuple[int, int], ...], left: int
    ) -> int:
        if b == len(rest):
            return 0 if any(spare) else _rest_fixed(done, left)
        links = tails[b]
        heavy_spare = list(spare)
        total = 0

        def pick(i: int, own: int, room: int) -> None:
            nonlocal total
            if i == len(links):
                state = tuple(sorted((*done, (rest[b], own))))
                total += by_rest(b + 1, tuple(heavy_spare), state, room)
                return
            a, mine, theirs, size = links[i]
            copies = 0
            while (
                copies * size <= room and copies * mine <= heavy_spare[a] and copies * theirs <= own
            ):
                heavy_spare[a] -= copies * mine
                pick(i + 1, own - copies * theirs, room - copies * size)
                heavy_spare[a] += copies * mine
                copies += 1

        pick(0, cap, left)
        return total

    spare = [caps[cycle[0]] for cycle in heavy]

    def go(position: int, left: int) -> int:
        if position == len(head):
            return by_rest(0, tuple(spare), (), left)
        parts, size = head[position]
        total = copies = 0
        while copies * size <= left and all(copies * inc <= spare[a] for a, inc in parts):
            for a, inc in parts:
                spare[a] -= copies * inc
            total += go(position + 1, left - copies * size)
            for a, inc in parts:
                spare[a] += copies * inc
            copies += 1
        return total

    return go(0, edges)


def completion_burnside(
    family: Family, tickets: int = TICKETS, numbers: int = NUMBERS, pick: int = PICK
) -> int:
    """Classes of pair completions of ``family`` under ``Aut(F) x Sym(rest)``, by Burnside."""
    extra = pick * tickets - numbers
    load = [sum(mask >> t & 1 for mask in family.sets) for t in range(family.tickets)]
    caps = [pick - value for value in load]
    big = [mask for mask in family.sets if mask.bit_count() >= 4]

    def forbid(a: int, b: int) -> bool:
        return any(mask >> a & 1 and mask >> b & 1 for mask in big)

    edges = extra - family.extra
    if edges < 0:
        return 0
    others = tickets - family.tickets
    total = 0
    for sigma in family.automorphisms:
        for rest in _partitions(others, others):
            weight = math.factorial(others)
            for length, multiplicity in Counter(rest).items():
                weight //= length**multiplicity * math.factorial(multiplicity)
            total += weight * _fixed_completions(sigma, rest, caps, forbid, pick, edges)
    order = len(family.automorphisms) * math.factorial(others)
    if total % order:
        raise AssertionError("Burnside sum is not divisible by the group order")
    return total // order


# ---- enumeration ---------------------------------------------------------


def _merge(parts: Sequence[dict[str, Any]]) -> dict[str, Any]:
    tops: Counter[int] = Counter()
    best: list[tuple[int, str]] = []
    for part in parts:
        for lost, count in part["tops"]:
            tops[lost] += count
        if part["tops"]:
            best += [(part["tops"][0][0], text) for text in part["best"]]
    smallest = min(tops) if tops else None
    return {
        "structures": sum(part["structures"] for part in parts),
        "infeasible": sum(part["infeasible"] for part in parts),
        "loss_sum": sum(part["loss_sum"] for part in parts),
        "smallest_losses": [[lost, tops[lost]] for lost in sorted(tops)[:8]],
        "best": sorted(text for lost, text in best if lost == smallest),
    }


def enumerate_pairs(
    binary: Path,
    vertices: int = TICKETS,
    numbers: int = NUMBERS,
    pick: int = PICK,
    draw: int = PICK,
    shards: int = SHARDS,
    workers: int = WORKERS,
) -> dict[str, Any]:
    """Every pairs-only structure, sharded over ``workers`` processes."""
    edges = pick * vertices - numbers

    def shard(index: int) -> dict[str, Any]:
        arguments = [str(value) for value in (vertices, edges, pick, numbers, pick, draw)]
        out = run_helper(binary, ["graphs", *arguments, str(index), str(shards), "count"])
        payload: dict[str, Any] = json.loads(out)
        return payload

    with ThreadPoolExecutor(max_workers=workers) as pool:
        parts = list(pool.map(shard, range(shards)))
    return _merge(parts)


def enumerate_heavy(
    binary: Path,
    families: Sequence[Family],
    vertices: int = TICKETS,
    numbers: int = NUMBERS,
    pick: int = PICK,
    draw: int = PICK,
    workers: int = WORKERS,
) -> list[dict[str, Any]]:
    """Per family: completion classes and their smallest losses."""
    arguments = [
        "completions",
        str(vertices),
        str(pick),
        str(numbers),
        str(pick),
        str(draw),
        "count",
    ]

    def one(family: Family) -> dict[str, Any]:
        lines = run_helper(binary, arguments, family.line() + "\n").splitlines()
        summary: dict[str, Any] = json.loads(lines[1])
        return {"tickets": family.tickets, "sets": list(family.sets), **_merge([summary])}

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(one, families))


def structural_minimum(binary: Path, numbers: int, pick: int, draw: int, tickets: int) -> int:
    """Smallest loss over all compressed structures (both classes)."""
    pairs = enumerate_pairs(binary, tickets, numbers, pick, draw, shards=1, workers=1)
    heavy = enumerate_heavy(
        binary, heavy_families(tickets, numbers, pick), tickets, numbers, pick, draw, 1
    )
    losses = [row["smallest_losses"][0][0] for row in [pairs, *heavy] if row["smallest_losses"]]
    return min(losses)


def brute_force_minimum(binary: Path, numbers: int, pick: int, draw: int, tickets: int) -> int:
    """Smallest loss over every multiset of tickets."""
    out = run_helper(binary, ["brute", str(numbers), str(pick), str(draw), str(tickets)])
    return int(json.loads(out)["min_lost"])


def reduced_scale_checks(binary: Path) -> dict[str, list[dict[str, Any]]]:
    lotteries = [
        {
            "numbers": n,
            "ticket_size": t,
            "draw_size": d,
            "tickets": k,
            "structural_min": structural_minimum(binary, n, t, d, k),
            "brute_force_min": brute_force_minimum(binary, n, t, d, k),
        }
        for n, t, d, k in REDUCED_LOTTERIES
    ]
    families: list[dict[str, Any]] = []
    for n, t, d, k in REDUCED_FAMILIES:
        listed = heavy_families(k, n, t)
        generated = [row["structures"] for row in enumerate_heavy(binary, listed, k, n, t, d, 1)]
        counted = [completion_burnside(family, k, n, t) for family in listed]
        families.append(
            {
                "numbers": n,
                "ticket_size": t,
                "draw_size": d,
                "tickets": k,
                "families": len(listed),
                "generated": sum(generated),
                "burnside": sum(counted),
                "per_family_equal": generated == counted,
            }
        )
    graphs: list[dict[str, Any]] = []
    for vertices, edges, cap in REDUCED_GRAPHS:
        out = run_helper(
            binary,
            ["graphs", str(vertices), str(edges), str(cap), "64", str(cap), "2", "0", "1", "list"],
        )
        listed_graphs = {
            tuple(json.loads(line)["graph"]) for line in out.splitlines() if "graph" in line
        }
        graphs.append(
            {
                "vertices": vertices,
                "edges": edges,
                "degree_cap": cap,
                "classes": len(listed_graphs),
                "brute_force_equal": listed_graphs == brute_force_graphs(vertices, edges, cap),
                "burnside": burnside_counts(vertices, edges, cap)[0],
            }
        )
    return {"lotteries": lotteries, "heavy_completions": families, "graphs": graphs}


# ---- layouts and exact checks --------------------------------------------


def realize_pairs(vector: Sequence[int], tickets: int = TICKETS) -> tuple[tuple[int, ...], ...]:
    """Real tickets (numbers 1..39) for a column-wise pair vector."""
    holders: list[list[int]] = [[] for _ in range(tickets)]
    number = 0
    position = 0
    for j in range(1, tickets):
        for i in range(j):
            for _ in range(vector[position]):
                number += 1
                holders[i].append(number)
                holders[j].append(number)
            position += 1
    for ticket in holders:
        while len(ticket) < PICK:
            number += 1
            ticket.append(number)
    if number != NUMBERS:
        raise ValueError("structure does not use exactly 39 numbers")
    return tuple(tuple(sorted(ticket)) for ticket in holders)


def catalog_layout() -> tuple[tuple[int, ...], ...]:
    found = best_known_t539(TICKETS)
    if found is None:
        raise RuntimeError("no catalog layout for 11 tickets")
    return tuple(tuple(ticket) for ticket in found.tickets)


def exact_lost(tickets: Sequence[Sequence[int]]) -> int:
    """Losing draws by the application's independent-set evaluator."""
    return int(OUTCOMES - exact_t539_success_probability(tickets) * OUTCOMES)


def is_pairs_only(tickets: Sequence[Sequence[int]]) -> bool:
    """All 39 numbers used, none on three or more tickets."""
    holders = Counter(number for ticket in tickets for number in ticket)
    return len(holders) == NUMBERS and max(holders.values()) <= 2


def source_stamp() -> str:
    data = SOURCE_PATH.read_bytes() + Path(__file__).read_bytes()
    return hashlib.sha256(data).hexdigest()


def families_digest(families: Sequence[Family]) -> str:
    text = "\n".join(family.line() for family in families)
    return hashlib.sha256(text.encode()).hexdigest()


def _percent(value: Fraction) -> str:
    return f"{float(value * 100):.4f}%"


def certificate_payload(work: Path) -> dict[str, Any]:
    binary = compile_helper(work)
    families = heavy_families()
    pairs = enumerate_pairs(binary)
    heavy = enumerate_heavy(binary, families)
    burnside_pairs = burnside_counts(TICKETS, EXTRA, PICK)[0]
    with ProcessPoolExecutor(max_workers=WORKERS) as pool:
        burnside_heavy = list(pool.map(completion_burnside, families))
    heavy_min = min(row["smallest_losses"][0][0] for row in heavy if row["smallest_losses"])
    best_vector = [int(v) for v in pairs["best"][0].split(",")]
    optimum = realize_pairs(best_vector)
    catalog = catalog_layout()
    optimum_lost = exact_lost(optimum)
    catalog_lost = exact_lost(catalog)
    minimum = min(pairs["smallest_losses"][0][0], heavy_min)
    win = Fraction(OUTCOMES - minimum, OUTCOMES)
    return {
        "task": "GAP2",
        "event": "at least one ticket matches two or more drawn numbers",
        "ticket_count": TICKETS,
        "draws": OUTCOMES,
        "draw_data_read": False,
        "result": "PROVEN_OPTIMUM",
        "optimum_losing_draws": minimum,
        "optimum_winning_draws": OUTCOMES - minimum,
        "optimum_probability": f"{win.numerator}/{win.denominator}",
        "optimum_percent": _percent(win),
        "previous_upper_bound_percent": "87.0817%",
        "method": "compression lemma + exhaustive orderly enumeration; see module docstring",
        "pairs_family": {
            "structures": pairs["structures"],
            "burnside": burnside_pairs,
            "smallest_losses": pairs["smallest_losses"],
            "optimum_classes": pairs["smallest_losses"][0][1],
            "optimum_pair_vector": best_vector,
            "loss_sum": pairs["loss_sum"],
        },
        "heavy_family": {
            "families": len(families),
            "families_sha256": families_digest(families),
            "structures": sum(row["structures"] for row in heavy),
            "burnside": sum(burnside_heavy),
            "per_family_equal": [row["structures"] for row in heavy] == burnside_heavy,
            "smallest_loss": heavy_min,
            "loss_sum": sum(row["loss_sum"] for row in heavy),
        },
        "checks": {
            "optimum_tickets": [list(t) for t in optimum],
            "optimum_exact_lost": optimum_lost,
            "catalog_tickets": [list(t) for t in catalog],
            "catalog_exact_lost": catalog_lost,
            "catalog_pairs_only": is_pairs_only(catalog),
            "reduced_scales": reduced_scale_checks(binary),
        },
        "open_ticket_counts": {
            str(count): {
                "pairs_only_classes": burnside_counts(count, PICK * count - NUMBERS, PICK)[0],
                "status": "not enumerated: far beyond this method's reach",
            }
            for count in range(12, 16)
        },
        "source_sha256": source_stamp(),
        "check_command": CHECK_COMMAND,
        "full_command": FULL_COMMAND,
    }


def check_certificate(path: Path = CERTIFICATE_PATH) -> list[str]:
    """Fast consistency check of the stored certificate (no full enumeration)."""
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    problems: list[str] = []
    pairs, heavy, checks = data["pairs_family"], data["heavy_family"], data["checks"]
    families = heavy_families()
    expectations = {
        "pairs structures equal Burnside": pairs["structures"]
        == pairs["burnside"]
        == burnside_counts(TICKETS, EXTRA, PICK)[0],
        "heavy structures equal Burnside": heavy["structures"] == heavy["burnside"]
        and heavy["per_family_equal"],
        "heavy family list unchanged": heavy["families"] == len(families)
        and heavy["families_sha256"] == families_digest(families),
        "optimum below every heavy structure": data["optimum_losing_draws"]
        < heavy["smallest_loss"],
        "optimum is the pairs minimum": pairs["smallest_losses"][0][0]
        == data["optimum_losing_draws"],
        "optimum tickets realize the vector": realize_pairs(pairs["optimum_pair_vector"])
        == tuple(tuple(t) for t in checks["optimum_tickets"]),
        "optimum exact count": exact_lost(checks["optimum_tickets"])
        == data["optimum_losing_draws"],
        "catalog is optimal": exact_lost(catalog_layout()) == data["optimum_losing_draws"]
        and [list(t) for t in catalog_layout()] == checks["catalog_tickets"],
        "reduced scales agree": all(
            row["structural_min"] == row["brute_force_min"]
            for row in checks["reduced_scales"]["lotteries"]
        )
        and all(
            row["generated"] == row["burnside"] and row["per_family_equal"]
            for row in checks["reduced_scales"]["heavy_completions"]
        )
        and all(
            row["brute_force_equal"] and row["classes"] == row["burnside"]
            for row in checks["reduced_scales"]["graphs"]
        ),
        "no draw data": data["draw_data_read"] is False,
        "source unchanged": data["source_sha256"] == source_stamp(),
    }
    problems += [name for name, ok in expectations.items() if not ok]
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--write", action="store_true", help="enumerate and write the certificate")
    parser.add_argument("--work", type=Path, help="scratch directory for the helper")
    parser.add_argument("--check", action="store_true", help="check the stored certificate")
    args = parser.parse_args(argv)
    if args.write:
        with tempfile.TemporaryDirectory() as scratch:
            work = args.work or Path(scratch)
            payload = certificate_payload(work)
        CERTIFICATE_PATH.write_text(json.dumps(payload, indent=1) + "\n", encoding="utf-8")
        print(json.dumps({k: payload[k] for k in ("result", "optimum_percent")}))
        return 0
    problems = check_certificate()
    print(json.dumps({"ok": not problems, "problems": problems}))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
