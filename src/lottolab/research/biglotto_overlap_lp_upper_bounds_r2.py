"""Overlap LP upper bounds on the Big Lotto OFFICIAL_ANY_PRIZE optimum, K=21..38.

A portfolio with the most winning outcomes satisfies a list of exact counting
identities and inequalities about how often each number is used and how often
two or three tickets overlap. This module writes them as a linear program in
the counts, so the program's maximum is an upper bound on every portfolio.
The lemmas and their proofs are in
``docs/research/biglotto-overlap-lp-upper-bounds-r1.md``.

The stored certificate holds, for each ticket count, a cover of all possible
"largest number degrees" by boxes and one set of dual multipliers per box.
``certified_value`` turns any multipliers into a valid bound with integer
arithmetic only, so checking needs no solver. ``--write`` uses OR-Tools (the
``research`` extra) to find the multipliers.

Everything counts outcome *sets*: the seven numbers ``D`` of a main draw plus
special. Every set is ``outcome_size`` outcomes, one per choice of the special.
"""

from __future__ import annotations

import argparse
import hashlib
import heapq
import importlib
import itertools
import json
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from fractions import Fraction
from functools import cache
from math import comb
from pathlib import Path
from typing import Any, Final

from lottolab.research.b649_k11_upper_bound_r1 import (
    BIG_LOTTO_ANY_PRIZE,
    K10_OPTIMUM_OUTCOMES,
    Instance,
)
from lottolab.research.biglotto_overlap_lp_upper_bounds_r1 import (
    CERTIFIED_BOUND_OUTCOMES as R1_BOUND_OUTCOMES,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
CERTIFICATE_PATH = REPO_ROOT / "docs/certificates/biglotto-overlap-lp-upper-bounds-k21-k38.json"
CHECK_COMMAND = (
    "PYTHONPATH=src python -m lottolab.research.biglotto_overlap_lp_upper_bounds_r2 --check"
)

FIRST_TICKET_COUNT: Final = 21
LAST_TICKET_COUNT: Final = 38
DEGREE_DEPTH: Final = 6  # how many of the largest number degrees are tracked
DUAL_SCALE: Final = 10**9
NODE_LIMITS: Final[dict[int, int]] = {
    **dict.fromkeys(range(21, 25), 2_000),
    **dict.fromkeys(range(25, 29), 90),
    29: 700,
    **dict.fromkeys(range(30, 34), 700),
    **dict.fromkeys(range(34, 39), 90),
}

# The checked certificate is loaded by the application; these are its recomputed values.
CERTIFIED_BOUND_OUTCOMES: Final[dict[int, int]] = {
    21: 328_151_334, 22: 341_253_738, 23: 354_713_814, 24: 369_011_643,
    25: 387_623_075, 26: 406_234_507, 27: 424_845_939, 28: 441_209_706,
    29: 444_648_421, 30: 458_440_451, 31: 473_229_323, 32: 487_454_212,
    33: 503_312_257, 34: 521_923_689, 35: 540_535_121, 36: 559_146_553,
    37: 577_757_985, 38: 594_065_003,
}


# -- exact counts ----------------------------------------------------------------


def winning_sets(instance: Instance, regions: Sequence[tuple[int, int]], tickets: int) -> int:
    """Outcome sets that win every one of ``tickets`` tickets.

    ``regions`` lists disjoint number blocks as ``(size, membership mask)``.
    """
    outside = instance.pool - sum(size for size, _ in regions)

    def walk(index: int, left: int, hits: tuple[int, ...]) -> int:
        if index == len(regions):
            if any(hit < instance.threshold for hit in hits):
                return 0
            return comb(outside, left)
        size, mask = regions[index]
        total = 0
        for taken in range(min(size, left) + 1):
            after = tuple(hit + (taken if mask >> i & 1 else 0) for i, hit in enumerate(hits))
            total += comb(size, taken) * walk(index + 1, left - taken, after)
        return total

    return walk(0, instance.outcome_size, (0,) * tickets)


def single_sets(instance: Instance) -> int:
    return winning_sets(instance, [(instance.ticket_size, 1)], 1)


def pair_sets(instance: Instance, overlap: int) -> int:
    own = instance.ticket_size - overlap
    return winning_sets(instance, [(own, 1), (own, 2), (overlap, 3)], 2)


type TripleType = tuple[int, int, int, int]
"""Pairwise overlaps ``t1 <= t2 <= t3`` and the common overlap of three tickets."""


@cache
def triple_types(instance: Instance) -> tuple[tuple[TripleType, int], ...]:
    """Every way three tickets can overlap, with the outcome sets all three win."""
    size = instance.ticket_size
    found: list[tuple[TripleType, int]] = []
    for common in range(size + 1):
        for t12, t13, t23 in itertools.combinations_with_replacement(range(common, size + 1), 3):
            only12, only13, only23 = t12 - common, t13 - common, t23 - common
            own = (
                size - common - only12 - only13,
                size - common - only12 - only23,
                size - common - only13 - only23,
            )
            regions = [(common, 7), (only12, 3), (only13, 5), (only23, 6)]
            regions += [(own[0], 1), (own[1], 2), (own[2], 4)]
            if min(own) < 0 or sum(block for block, _ in regions) > instance.pool:
                continue
            found.append(((t12, t13, t23, common), winning_sets(instance, regions, 3)))
    return tuple(found)


def max_overlap(instance: Instance, previous_bound: int) -> int:
    """Largest overlap two tickets of an optimal portfolio can have (Lemma R).

    ``previous_bound`` bounds the outcome sets of every portfolio one ticket
    smaller.
    """
    total = comb(instance.pool, instance.outcome_size)
    single = single_sets(instance)
    allowed = [
        overlap
        for overlap in range(instance.ticket_size)
        if (single - pair_sets(instance, overlap)) * total >= single * (total - previous_bound)
    ]
    return max(allowed, default=0)


# -- the linear program -------------------------------------------------------------

type Box = tuple[tuple[int, int], ...]
"""``(low, high)`` for the largest, second largest, ... number degree."""


@dataclass(frozen=True, slots=True)
class Row:
    """``sum coefficient * variable`` compared with ``rhs``."""

    name: str
    equality: bool
    coefficients: dict[str, int]
    rhs: int


@dataclass(frozen=True, slots=True)
class Model:
    """Maximise the sum of the ``c`` variables subject to ``rows``, all variables >= 0.

    ``upper`` holds a bound each variable satisfies anyway. Variables without
    one are the auxiliary excess variables.
    """

    rows: tuple[Row, ...]
    upper: dict[str, int]
    objective: tuple[str, ...]


def empty_box(instance: Instance, ticket_count: int, box: Box) -> bool:
    """No full-support portfolio has its largest degrees inside ``box``."""
    if any(low > high for low, high in box):
        return True
    slots = ticket_count * instance.ticket_size
    rest = instance.pool - len(box)
    most = sum(high for _, high in box) + rest * box[-1][1]
    least = sum(low for low, _ in box) + rest
    return not least <= slots <= most


def build_model(instance: Instance, ticket_count: int, box: Box, overlap_cap: int) -> Model:
    """The program for portfolios whose largest degrees lie inside ``box``."""
    k, size, pool = ticket_count, instance.ticket_size, instance.pool
    top = box[0][1]
    degrees = range(1, top + 1)
    overlaps = range(overlap_cap + 1)
    types = [(key, wins) for key, wins in triple_types(instance) if key[2] <= overlap_cap]
    single = single_sets(instance)

    def name(key: TripleType) -> str:
        return "y" + "".join(map(str, key))

    upper: dict[str, int] = {f"n{d}": pool for d in degrees}
    upper.update({name(key): comb(k, 3) for key, _ in types})
    upper.update({f"P{t}": comb(k, 2) for t in overlaps})
    upper.update({f"c{j}": k * single // j for j in range(1, k + 1)})

    rows: list[Row] = []

    def add(label: str, equality: bool, coefficients: dict[str, int], rhs: int = 0) -> None:
        kept = {variable: value for variable, value in coefficients.items() if value}
        rows.append(Row(label, equality, kept, rhs))

    def per_degree(weight: Callable[[int], int]) -> dict[str, int]:
        return {f"n{d}": weight(d) for d in degrees}

    def per_type(weight: Callable[[TripleType], int]) -> dict[str, int]:
        return {name(key): weight(key) for key, _ in types}

    def per_overlap(weight: Callable[[int], int]) -> dict[str, int]:
        return {f"P{t}": weight(t) for t in overlaps}

    def per_count(weight: Callable[[int], int]) -> dict[str, int]:
        return {f"c{j}": weight(j) for j in range(1, k + 1)}

    def negate(values: dict[str, int]) -> dict[str, int]:
        return {variable: -value for variable, value in values.items()}

    # Counting identities.
    # K=8 has only 48 ticket slots, so portfolios cannot use all 49 numbers.
    # Keep that small-count LP feasible with the valid support upper bound.
    add("numbers", k * size >= pool, per_degree(lambda d: 1), pool)
    add("slots", True, per_degree(lambda d: d), k * size)
    add("triples", True, per_type(lambda key: 1), comb(k, 3))
    for t in overlaps:
        add(
            f"pairs_in_triples_{t}",
            True,
            {**per_type(lambda key, t=t: key[:3].count(t)), f"P{t}": -(k - 2)},
        )
    add("pair_overlaps", True, {**per_overlap(lambda t: t), **per_degree(lambda d: -comb(d, 2))})
    add(
        "triple_overlaps",
        True,
        {**per_type(lambda key: key[3]), **per_degree(lambda d: -comb(d, 3))},
    )
    # Outcome moments: c_j sets are won by exactly j tickets.
    add("moment1", True, per_count(lambda j: j), k * single)
    add(
        "moment2",
        True,
        {**per_count(lambda j: comb(j, 2)), **per_overlap(lambda t: -pair_sets(instance, t))},
    )
    wins_of = dict(types)
    add(
        "moment3",
        True,
        {**per_count(lambda j: comb(j, 3)), **per_type(lambda key: -wins_of[key])},
    )

    # Largest degrees.
    for i, (low, high) in enumerate(box, start=1):
        add(f"at_least_{i}", False, per_degree(lambda d, low=low: -1 if d >= low else 0), -i)
        add(f"at_most_{i}", False, per_degree(lambda d, high=high: 1 if d > high else 0), i - 1)
    # Overlap beyond r must use numbers other than the r largest ones.
    for r in range(1, len(box) + 1):
        lows = [low for low, _ in box[:r]]
        add(
            f"excess_triple_{r}",
            False,
            {
                **per_type(lambda key, r=r: max(0, key[3] - r)),
                **per_degree(lambda d: -comb(d, 3)),
            },
            -sum(comb(low, 3) for low in lows),
        )
        add(
            f"excess_pair_{r}",
            False,
            {
                **per_overlap(lambda t, r=r: max(0, t - r)),
                **per_degree(lambda d: -comb(d, 2)),
            },
            -sum(comb(low, 2) for low in lows),
        )

    # Third tickets of a pair with overlap t.
    def in_common(key: TripleType, t: int) -> int:
        """Numbers of the third ticket inside the pair's common part, over the type's pairs."""
        return key[:3].count(t) * key[3]

    def on_tickets(key: TripleType, t: int) -> int:
        """Third ticket's overlaps with both pair tickets, over the type's pairs."""
        return sum(sum(key[:3]) - key[i] for i in range(3) if key[i] == t)

    high_degrees = [box[min(i, len(box) - 1)][1] for i in range(size)]
    for t in overlaps:
        common_cap = sum(max(0, d - 2) for d in high_degrees[:t])
        add(
            f"common_cap_{t}",
            False,
            {**per_type(lambda key, t=t: in_common(key, t)), f"P{t}": -common_cap},
        )
        ticket_cap = sum(d - 1 for d in high_degrees) - t
        add(
            f"ticket_cap_{t}",
            False,
            {**per_type(lambda key, t=t: on_tickets(key, t)), f"P{t}": -2 * max(0, ticket_cap)},
        )
    # The same two counts with any threshold tau instead of the box's caps.
    for tau in range(1, top):
        ticket_excess = per_degree(lambda d, tau=tau: (k - 1) * d * max(0, d - 1 - tau))
        common_excess = per_degree(lambda d, tau=tau: comb(d, 2) * max(0, d - 2 - tau))
        for t in overlaps:
            add(
                f"ticket_tau_{tau}_{t}",
                False,
                {
                    **per_type(lambda key, t=t: on_tickets(key, t)),
                    f"P{t}": -2 * (size * tau - t),
                    f"eo{tau}_{t}": -1,
                },
            )
            add(
                f"common_tau_{tau}_{t}",
                False,
                {
                    **per_type(lambda key, t=t: in_common(key, t)),
                    f"P{t}": -t * tau,
                    f"ec{tau}_{t}": -1,
                },
            )
        add(
            f"ticket_tau_{tau}_sum",
            False,
            {**{f"eo{tau}_{t}": 1 for t in overlaps}, **negate(ticket_excess)},
        )
        add(
            f"common_tau_{tau}_sum",
            False,
            {**{f"ec{tau}_{t}": 1 for t in overlaps}, **negate(common_excess)},
        )

    return Model(tuple(rows), upper, tuple(f"c{j}" for j in range(1, k + 1)))


def certified_value(model: Model, duals: dict[str, int]) -> Fraction:
    """A valid upper bound on the program from any multipliers (times ``DUAL_SCALE``).

    For ``y >= 0`` on inequalities and free ``y`` on equalities, weak duality
    gives ``max <= y.rhs + sum_x upper_x * max(0, obj_x - (A^T y)_x)``.
    """
    rows = {row.name: row for row in model.rows}
    total = 0
    reduced = dict.fromkeys(model.objective, DUAL_SCALE)
    for label, multiplier in duals.items():
        row = rows.get(label)
        if row is None:
            raise ValueError(f"certificate names an unknown row: {label}")
        if not row.equality and multiplier < 0:
            raise ValueError(f"negative multiplier on inequality {label}")
        total += multiplier * row.rhs
        for variable, coefficient in row.coefficients.items():
            reduced[variable] = reduced.get(variable, 0) - multiplier * coefficient
    for variable, value in reduced.items():
        if value > 0:
            if variable not in model.upper:
                raise ValueError(f"multipliers leave the unbounded variable {variable} open")
            total += value * model.upper[variable]
    return Fraction(total, DUAL_SCALE)


# -- finding the multipliers (needs OR-Tools) ----------------------------------------


def solve_duals(model: Model) -> dict[str, int]:
    """Dual multipliers of the program from GLOP, rounded to ``DUAL_SCALE``."""
    # Imported by name: OR-Tools is optional and ships no type information.
    pywraplp: Any = importlib.import_module("ortools.linear_solver.pywraplp")
    solver: Any = pywraplp.Solver.CreateSolver("GLOP")
    if solver is None:
        raise RuntimeError("GLOP is not available")
    infinity = solver.infinity()
    variables: dict[str, Any] = {}
    for row in model.rows:
        for variable in row.coefficients:
            if variable not in variables:
                variables[variable] = solver.NumVar(0, infinity, variable)
    # Each variable is rescaled by its bound and each row by its largest entry.
    unit = {variable: max(1, model.upper.get(variable, 1)) for variable in variables}
    objective_unit = max(unit[variable] for variable in model.objective)
    penalty = 1e3
    objective = solver.Objective()
    constraints: list[tuple[Any, str, float]] = []
    for row in model.rows:
        scale = float(
            max(1, *(abs(v) * unit[x] for x, v in row.coefficients.items()), abs(row.rhs))
        )
        low = row.rhs / scale if row.equality else -infinity
        constraint = solver.Constraint(low, row.rhs / scale)
        for variable, value in row.coefficients.items():
            constraint.SetCoefficient(variables[variable], value * unit[variable] / scale)
        # Elastic columns keep the program feasible so duals always exist.
        for sign in (1.0, -1.0) if row.equality else (-1.0,):
            slack = solver.NumVar(0, infinity, "")
            constraint.SetCoefficient(slack, sign)
            objective.SetCoefficient(slack, -penalty)
        constraints.append((constraint, row.name, scale))
    for variable in model.objective:
        if variable in variables:
            objective.SetCoefficient(variables[variable], unit[variable] / objective_unit)
    objective.SetMaximization()
    if solver.Solve() != pywraplp.Solver.OPTIMAL:
        raise RuntimeError("GLOP did not reach an optimum")
    duals: dict[str, int] = {}
    equality = {row.name: row.equality for row in model.rows}
    for constraint, label, scale in constraints:
        value = round(constraint.dual_value() * objective_unit / scale * DUAL_SCALE)
        if value and (equality[label] or value > 0):
            duals[label] = value
    # An excess variable has no upper bound, so rounding must not leave it open:
    # no weight on a ``*_tau_{tau}_{t}`` row may exceed that tau's ``_sum`` row.
    for label in list(duals):
        family, _, rest = label.partition("_tau_")
        if rest and not rest.endswith("_sum"):
            capped = min(duals[label], duals.get(f"{family}_tau_{rest.split('_')[0]}_sum", 0))
            if capped:
                duals[label] = capped
            else:
                del duals[label]
    return duals


@dataclass(frozen=True, slots=True)
class Leaf:
    box: Box
    duals: dict[str, int]
    value: Fraction


def _solve_box(instance: Instance, ticket_count: int, box: Box, overlap_cap: int) -> Leaf:
    model = build_model(instance, ticket_count, box, overlap_cap)
    duals = solve_duals(model)
    return Leaf(box, duals, certified_value(model, duals))


def _split(box: Box) -> tuple[Box, Box]:
    widest = max(range(len(box)), key=lambda i: (box[i][1] - box[i][0], -i))
    low, high = box[widest]
    middle = (low + high) // 2

    def narrowed(new_low: int, new_high: int) -> Box:
        bounds = [list(pair) for pair in box]
        bounds[widest] = [new_low, new_high]
        for i in range(1, len(bounds)):
            bounds[i][1] = min(bounds[i][1], bounds[i - 1][1])
        for i in range(len(bounds) - 2, -1, -1):
            bounds[i][0] = max(bounds[i][0], bounds[i + 1][0])
        return tuple((a, b) for a, b in bounds)

    return narrowed(low, middle), narrowed(middle + 1, high)


def search_leaves(
    instance: Instance,
    ticket_count: int,
    previous_bound: int,
    *,
    depth: int = DEGREE_DEPTH,
    max_nodes: int = 100_000,
    stats: dict[str, int] | None = None,
    time_limit_seconds: float | None = None,
) -> tuple[Leaf, ...]:
    """Branch and bound over the largest degrees until the worst box is a point.

    Stopping early (``max_nodes``) is still valid: the bound is the largest
    value over the returned boxes, which always cover every degree vector.
    """
    overlap_cap = max_overlap(instance, previous_bound)
    root: Box = ((1, ticket_count),) * min(depth, instance.pool)
    first = _solve_box(instance, ticket_count, root, overlap_cap)
    heap = [(-first.value, 0, first)]
    done: list[Leaf] = []
    pushed = 1
    solver_failures = 0
    started = time.perf_counter()
    while heap:
        if time_limit_seconds is not None and time.perf_counter() - started >= time_limit_seconds:
            done.extend(leaf for _, _, leaf in heap)
            break
        _, _, leaf = heapq.heappop(heap)
        if all(low == high for low, high in leaf.box) or pushed >= max_nodes:
            done.append(leaf)
            break
        children: list[Leaf] = []
        failed = False
        for child in _split(leaf.box):
            if not empty_box(instance, ticket_count, child):
                try:
                    children.append(_solve_box(instance, ticket_count, child, overlap_cap))
                except RuntimeError:
                    solver_failures += 1
                    failed = True
                    break
        if failed:
            # The parent's certificate still covers both children and remains valid.
            done.append(leaf)
            continue
        if not children:
            # Empty children contribute no feasible degree vectors; keep the
            # parent certificate so the returned leaves still cover its box.
            done.append(leaf)
            continue
        for solved in children:
            heapq.heappush(heap, (-solved.value, pushed, solved))
            pushed += 1
    if stats is not None:
        stats["nodes"] = pushed
        stats["solver_failures"] = solver_failures
    return tuple(done + [leaf for _, _, leaf in heap])


def covers_every_degree_vector(instance: Instance, ticket_count: int, boxes: Sequence[Box]) -> bool:
    """Every possible non-increasing vector of largest degrees lies in some box."""
    depth = len(boxes[0])
    slots = ticket_count * instance.ticket_size

    def walk(prefix: tuple[int, ...], candidates: list[Box]) -> bool:
        i = len(prefix)
        if i == depth:
            return bool(candidates)
        ceiling = prefix[-1] if prefix else ticket_count
        for degree in range(1, ceiling + 1):
            vector = (*prefix, degree)
            # Skip vectors no portfolio can have.
            used = sum(vector)
            if used + (instance.pool - len(vector)) > slots:
                continue
            if used + (instance.pool - len(vector)) * degree < slots:
                continue
            inside = [box for box in candidates if box[i][0] <= degree <= box[i][1]]
            if not walk(vector, inside):
                return False
        return True

    return walk((), list(boxes))


def bound_sets(leaves: Sequence[Leaf]) -> int:
    value = max(leaf.value for leaf in leaves)
    return value.numerator // value.denominator


# -- certificate ----------------------------------------------------------------


def _canonical_sha256(payload: dict[str, Any]) -> str:
    normalized = json.loads(json.dumps(payload))
    text = json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


def _previous_bounds_sets(ticket_count: int, computed: dict[int, int]) -> int:
    if ticket_count == FIRST_TICKET_COUNT:
        return R1_BOUND_OUTCOMES[20] // BIG_LOTTO_ANY_PRIZE.outcome_size
    return computed[ticket_count - 1]


def build_certificate(*, max_nodes: int = 20_000, progress: Path | None = None) -> dict[str, Any]:
    instance = BIG_LOTTO_ANY_PRIZE
    computed: dict[int, int] = {}
    rows: list[dict[str, Any]] = []
    if CERTIFICATE_PATH.exists():
        try:
            existing = json.loads(CERTIFICATE_PATH.read_text(encoding="utf-8"))["payload"]
            if existing.get("task_id") == "BIGLOTTO_OVERLAP_LP_UPPER_BOUNDS_R2":
                rows = existing["rows"]
                for index, row in enumerate(rows):
                    ticket_count = row["ticket_count"]
                    expected_limit = min(max_nodes, NODE_LIMITS.get(ticket_count, max_nodes))
                    if row.get("search_node_limit", 0) != expected_limit:
                        rows = rows[:index]
                        break
                computed = {
                    row["ticket_count"]: row["upper_bound_outcomes"] // instance.outcome_size
                    for row in rows
                }
        except (KeyError, TypeError, json.JSONDecodeError):
            rows = []
            computed = {}
    for k in range(FIRST_TICKET_COUNT, LAST_TICKET_COUNT + 1):
        if k in computed:
            continue
        node_limit = min(max_nodes, NODE_LIMITS.get(k, max_nodes))
        previous = _previous_bounds_sets(k, computed)
        stats: dict[str, int] = {}
        started = time.perf_counter()
        leaves = search_leaves(
            instance, k, previous, max_nodes=node_limit, stats=stats, time_limit_seconds=900
        )
        elapsed = time.perf_counter() - started
        total_sets = comb(instance.pool, instance.outcome_size)
        computed[k] = min(
            bound_sets(leaves),
            previous + single_sets(instance),
            total_sets,
        )
        rows.append(
            {
                "ticket_count": k,
                "max_overlap": max_overlap(instance, previous),
                "upper_bound_outcomes": computed[k] * instance.outcome_size,
                "search_nodes": stats["nodes"],
                "solver_failures": stats["solver_failures"],
                "search_node_limit": node_limit,
                "search_time_limit_seconds": 900,
                "search_seconds": round(elapsed, 3),
                "leaves": [
                    {"box": [list(pair) for pair in leaf.box], "duals": leaf.duals}
                    for leaf in sorted(leaves, key=lambda leaf: leaf.box)
                ],
            }
        )
        line = (
            f"K={k} bound {computed[k] * instance.outcome_size} "
            f"({computed[k] / comb(49, 7):.4%}) leaves {len(leaves)}"
        )
        print(line, flush=True)
        if progress is not None:
            with progress.open("a", encoding="utf-8") as handle:
                handle.write(f"- {line}\n")
        partial: dict[str, Any] = {
            "task_id": "BIGLOTTO_OVERLAP_LP_UPPER_BOUNDS_R2",
            "event": "OFFICIAL_ANY_PRIZE",
            "status": "UPPER_BOUNDS_PROVEN_OPTIMA_OPEN",
            "dual_scale": DUAL_SCALE,
            "degree_depth": DEGREE_DEPTH,
            "k10_optimum_outcomes": K10_OPTIMUM_OUTCOMES,
            "rows": rows,
            "check_command": CHECK_COMMAND,
        }
        CERTIFICATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        CERTIFICATE_PATH.write_text(
            json.dumps(
                {"payload": partial, "payload_sha256": _canonical_sha256(partial)},
                separators=(",", ":"),
            )
            + "\n",
            encoding="utf-8",
        )
    payload: dict[str, Any] = {
        "task_id": "BIGLOTTO_OVERLAP_LP_UPPER_BOUNDS_R2",
        "event": "OFFICIAL_ANY_PRIZE",
        "status": "UPPER_BOUNDS_PROVEN_OPTIMA_OPEN",
        "dual_scale": DUAL_SCALE,
        "degree_depth": DEGREE_DEPTH,
        "k10_optimum_outcomes": K10_OPTIMUM_OUTCOMES,
        "rows": rows,
        "check_command": CHECK_COMMAND,
    }
    return {"payload": payload, "payload_sha256": _canonical_sha256(payload)}


def recompute_bounds(payload: dict[str, Any]) -> tuple[dict[int, int], list[str]]:
    """Bounds in outcomes recomputed from the stored multipliers, plus any problems."""
    instance = BIG_LOTTO_ANY_PRIZE
    computed: dict[int, int] = {}
    problems: list[str] = []
    rows = payload["rows"]
    expected = list(range(FIRST_TICKET_COUNT, LAST_TICKET_COUNT + 1))
    if [row["ticket_count"] for row in rows] != expected:
        return {}, ["rows do not list every ticket count in order"]
    for row in rows:
        k = row["ticket_count"]
        overlap_cap = max_overlap(instance, _previous_bounds_sets(k, computed))
        boxes: list[Box] = [tuple((a, b) for a, b in leaf["box"]) for leaf in row["leaves"]]
        if not covers_every_degree_vector(instance, k, boxes):
            problems.append(f"K={k} boxes miss some degree vector")
        worst = max(
            certified_value(build_model(instance, k, box, overlap_cap), leaf["duals"])
            for box, leaf in zip(boxes, row["leaves"], strict=True)
        )
        previous = _previous_bounds_sets(k, computed)
        computed[k] = min(
            worst.numerator // worst.denominator,
            previous + single_sets(instance),
            comb(instance.pool, instance.outcome_size),
        )
        if row["upper_bound_outcomes"] != computed[k] * instance.outcome_size:
            problems.append(f"K={k} bound differs from the recomputation")
    return {k: v * instance.outcome_size for k, v in computed.items()}, problems


def check_certificate(path: Path = CERTIFICATE_PATH) -> list[str]:
    """Check the payload digest, then recompute the certificate when it matches."""
    stored = json.loads(path.read_text(encoding="utf-8"))
    payload = stored.get("payload")
    if not isinstance(payload, dict):
        return ["certificate has no payload"]
    if stored.get("payload_sha256") != _canonical_sha256(payload):  # pyright: ignore[reportUnknownArgumentType]
        return ["payload_sha256 does not match the payload"]
    bounds, found = recompute_bounds(payload)  # pyright: ignore[reportUnknownArgumentType]
    complete = len(bounds) == LAST_TICKET_COUNT - FIRST_TICKET_COUNT + 1
    if complete and bounds != CERTIFIED_BOUND_OUTCOMES:
        found.append("CERTIFIED_BOUND_OUTCOMES differs from the certificate")
    return found


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true", help="recompute and compare")
    group.add_argument("--write", action="store_true", help="write the certificate (OR-Tools)")
    parser.add_argument("--max-nodes", type=int, default=20_000)
    parser.add_argument("--progress", type=Path)
    args = parser.parse_args(argv)
    if args.write:
        certificate = build_certificate(max_nodes=args.max_nodes, progress=args.progress)
        text = json.dumps(certificate, separators=(",", ":"), ensure_ascii=False) + "\n"
        CERTIFICATE_PATH.write_text(text, encoding="utf-8")
        print(f"wrote {CERTIFICATE_PATH.relative_to(REPO_ROOT)}")
        return 0
    problems = check_certificate()
    total = comb(49, 7) * BIG_LOTTO_ANY_PRIZE.outcome_size
    for k, bound in CERTIFIED_BOUND_OUTCOMES.items():
        print(f"K={k:>2} bound {Fraction(bound, total)} = {bound / total:.4%}")
    for problem in problems:
        print(f"FAIL: {problem}", file=sys.stderr)
    print("OK" if not problems else "FAILED")
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())
