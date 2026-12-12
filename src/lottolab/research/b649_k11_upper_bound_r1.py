# pyright: reportMissingTypeStubs=false

"""A certified upper bound on the K=11 OFFICIAL_ANY_PRIZE optimum for Big Lotto.

K=1..10 are proven optima. K=11 has only a best-known layout. This module
proves an upper bound for every 11-ticket portfolio and records how far the
best-known layout is from it. The bound is not claimed to be the optimum.

Setting. An OFFICIAL_ANY_PRIZE outcome is a main draw plus a special. It
depends only on the seven-number set ``D`` they form, and a ticket wins when
it holds at least three members of ``D``. For a portfolio ``P`` of ``K``
tickets let ``c_k`` be the number of outcomes won by exactly ``k`` tickets,
``U = sum c_k`` the union coverage and ``M2 = sum_{k>=2} c_k`` the outcomes
won more than once.

Lemma 1 (removal averaging). Removing ticket ``i`` loses exactly the outcomes
only ``i`` wins. Summed over the ``K`` tickets the losses are ``c_1 = U - M2``,
and each remaining portfolio is at most the proven ``opt(K-1)``, so
``(K-1) U + M2 <= K opt(K-1)``.

Lemma 2 (full support, already proved in ``b649_k1_k8_global_optimality``).
Replacing a repeated number with an unused one never lowers coverage. Repeat
until the portfolio is pairwise disjoint or uses every number; an upper bound
for those portfolios is an upper bound for all. With ``6K > 49`` every
number is used, so the multiplicities sum to ``6K`` with ``6K - 49`` extra
copies and any seven-set holds at most ``7 + 6K - 49`` copies. An outcome won
by ``k`` tickets needs ``3k`` of them, so ``k <= k_max = (7 + 6K - 49) // 3``.

Lemma 3. Each ticket wins the same ``S1`` outcomes, so
``K S1 = sum k c_k <= c_1 + k_max M2 = U + (k_max - 1) M2``.

Combining 1 and 3: ``((K-1)(k_max-1) - 1) U <= K (k_max-1) opt(K-1) - K S1``.
For K=11, ``k_max = 8`` and ``69 U <= 77 opt(10) - 11 S1``.

The same three lemmas hold for any pool, ticket size, outcome size and
threshold, so the small-instance tests check the bound against brute force,
and check the exact CP-SAT maximiser against brute force too. CP-SAT on the
full 49-number problem is out of reach here: it would need one variable per
6-subset (about 14 million) and one per seven-set (about 86 million).
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from math import comb
from pathlib import Path
from typing import Any

from lottolab.research.b649_k1_k8_global_optimality import (
    OFFICIAL_ANY_PRIZE_DENOMINATOR,
    OFFICIAL_ANY_PRIZE_SINGLE_OUTCOMES,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
RESULTS = "docs/research/matrix-native-results"
CERTIFICATE_PATH = REPO_ROOT / RESULTS / "b649-k11-upper-bound-r1.json"
K10_CERTIFICATE = f"{RESULTS}/b649-k10-global-optimum-proof-certificate-r1.json"

TICKET_COUNT = 11
K10_OPTIMUM_OUTCOMES = 176_345_645
# biglotto_best_layout K11, pinned in tests/unit/test_biglotto_layout_catalog.py.
K11_BEST_KNOWN_PROBABILITY = Fraction(13663175, 42950292)

CHECK_COMMAND = "PYTHONPATH=src python -m lottolab.research.b649_k11_upper_bound_r1 --check"


@dataclass(frozen=True, slots=True)
class Instance:
    """Pick tickets of ``ticket_size`` from ``1..pool``; an outcome is a uniform
    ``outcome_size``-subset; a ticket wins when it holds ``threshold`` of it."""

    pool: int
    ticket_size: int
    outcome_size: int
    threshold: int


BIG_LOTTO_ANY_PRIZE = Instance(pool=49, ticket_size=6, outcome_size=7, threshold=3)


def max_cover_multiplicity(instance: Instance, ticket_count: int) -> int:
    """Lemma 2: how many tickets can win one outcome after the full-support step."""
    extra = max(0, ticket_count * instance.ticket_size - instance.pool)
    return min(ticket_count, (instance.outcome_size + extra) // instance.threshold)


def removal_upper_bound(
    ticket_count: int, previous_optimum: int, single: int, k_max: int
) -> Fraction:
    """Best of the bounds that Lemmas 1 and 3 give for ``ticket_count`` tickets.

    ``previous_optimum`` must be a proven optimum for ``ticket_count - 1``.
    """
    if ticket_count < 2:
        raise ValueError("ticket_count must be at least 2")
    k = ticket_count
    bounds = [
        Fraction(previous_optimum + single),
        Fraction(k * previous_optimum, k - 1),
    ]
    if k_max <= 1:
        bounds.append(Fraction(k * single))
    else:
        coefficient = (k - 1) * (k_max - 1) - 1
        if coefficient > 0:
            bounds.append(Fraction(k * (k_max - 1) * previous_optimum - k * single, coefficient))
    return min(bounds)


def k11_bound_outcomes() -> int:
    """The K=11 bound in outcomes (``69 U <= 77 opt(10) - 11 S1``)."""
    k_max = max_cover_multiplicity(BIG_LOTTO_ANY_PRIZE, TICKET_COUNT)
    bound = removal_upper_bound(
        TICKET_COUNT, K10_OPTIMUM_OUTCOMES, OFFICIAL_ANY_PRIZE_SINGLE_OUTCOMES, k_max
    )
    return bound.numerator // bound.denominator


def _file_sha256(relative: str) -> str:
    return hashlib.sha256((REPO_ROOT / relative).read_bytes()).hexdigest()


def _canonical_sha256(payload: dict[str, Any]) -> str:
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


def certificate_payload() -> dict[str, Any]:
    """Every number the proof uses, and how to recheck it."""
    k_max = max_cover_multiplicity(BIG_LOTTO_ANY_PRIZE, TICKET_COUNT)
    bound = k11_bound_outcomes()
    best_known = K11_BEST_KNOWN_PROBABILITY * OFFICIAL_ANY_PRIZE_DENOMINATOR
    if best_known.denominator != 1:
        raise AssertionError("best-known probability is not a whole number of outcomes")
    best = int(best_known)
    total = OFFICIAL_ANY_PRIZE_DENOMINATOR
    naive = (TICKET_COUNT * K10_OPTIMUM_OUTCOMES) // (TICKET_COUNT - 1)
    return {
        "task_id": "B649_K11_OFFICIAL_ANY_PRIZE_UPPER_BOUND_R1",
        "event": "OFFICIAL_ANY_PRIZE",
        "outcome_count": total,
        "ticket_count": TICKET_COUNT,
        "status": "UPPER_BOUND_PROVEN_OPTIMUM_OPEN",
        "inputs": {
            "single_ticket_outcomes": OFFICIAL_ANY_PRIZE_SINGLE_OUTCOMES,
            "k10_optimum_outcomes": K10_OPTIMUM_OUTCOMES,
            "k10_certificate": {"path": K10_CERTIFICATE, "sha256": _file_sha256(K10_CERTIFICATE)},
            "full_support_lemma": "src/lottolab/research/b649_k1_k8_global_optimality.py",
            "k_max": k_max,
        },
        "derivation": [
            "(K-1) U + M2 <= K opt(K-1)  [removal averaging]",
            "K S1 <= U + (k_max - 1) M2  [each outcome won by at most k_max tickets]",
            "((K-1)(k_max-1) - 1) U <= K (k_max-1) opt(K-1) - K S1",
            "K=11, k_max=8: 69 U <= 77 opt(10) - 11 S1",
        ],
        "upper_bound_outcomes": bound,
        "upper_bound_probability": str(Fraction(bound, total)),
        "best_known_outcomes": best,
        "best_known_probability": str(K11_BEST_KNOWN_PROBABILITY),
        "best_known_source": "src/lottolab/application/biglotto_searched_layouts.py",
        "gap_outcomes": bound - best,
        "previous_simple_bounds_outcomes": {
            "opt10_plus_single": K10_OPTIMUM_OUTCOMES + OFFICIAL_ANY_PRIZE_SINGLE_OUTCOMES,
            "eleven_tenths_opt10": naive,
            "union_bound": TICKET_COUNT * OFFICIAL_ANY_PRIZE_SINGLE_OUTCOMES,
        },
        "check_command": CHECK_COMMAND,
    }


def build_certificate() -> dict[str, Any]:
    payload = certificate_payload()
    return {"payload": payload, "payload_sha256": _canonical_sha256(payload)}


def check_certificate(path: Path = CERTIFICATE_PATH) -> list[str]:
    """Recompute the certificate and list every difference (empty means it checks)."""
    stored = json.loads(path.read_text(encoding="utf-8"))
    problems: list[str] = []
    payload = stored.get("payload")
    if not isinstance(payload, dict):
        return ["certificate has no payload"]
    if stored.get("payload_sha256") != _canonical_sha256(payload):  # pyright: ignore[reportUnknownArgumentType]
        problems.append("payload_sha256 does not match the payload")
    fresh = certificate_payload()
    for key, value in fresh.items():
        if payload.get(key) != value:  # pyright: ignore[reportUnknownMemberType]
            problems.append(f"{key} differs from a fresh recomputation")
    bound = fresh["upper_bound_outcomes"]
    lhs = 69 * bound
    rhs = 77 * K10_OPTIMUM_OUTCOMES - 11 * OFFICIAL_ANY_PRIZE_SINGLE_OUTCOMES
    if not lhs <= rhs < lhs + 69:
        problems.append("upper bound is not the floor of the closed form")
    return problems


# --- small instances: brute force and CP-SAT ---------------------------------


def _subsets(pool: int, size: int) -> list[frozenset[int]]:
    return [frozenset(c) for c in itertools.combinations(range(1, pool + 1), size)]


def _win_table(instance: Instance) -> tuple[list[frozenset[int]], list[int]]:
    """Tickets and, for each, a bitmask over outcomes that it wins."""
    tickets = _subsets(instance.pool, instance.ticket_size)
    outcomes = _subsets(instance.pool, instance.outcome_size)
    masks: list[int] = []
    for ticket in tickets:
        mask = 0
        for index, outcome in enumerate(outcomes):
            if len(ticket & outcome) >= instance.threshold:
                mask |= 1 << index
        masks.append(mask)
    return tickets, masks


def coverage(instance: Instance, portfolio: Sequence[Sequence[int]]) -> int:
    """Outcomes (``outcome_size``-subsets) that at least one ticket wins."""
    sets = [frozenset(ticket) for ticket in portfolio]
    return sum(
        any(len(ticket & outcome) >= instance.threshold for ticket in sets)
        for outcome in _subsets(instance.pool, instance.outcome_size)
    )


def brute_force_optimum(instance: Instance, ticket_count: int) -> int:
    """Maximum coverage over every multiset of ``ticket_count`` tickets."""
    _, masks = _win_table(instance)
    best = 0
    for combo in itertools.combinations_with_replacement(range(len(masks)), ticket_count):
        union = 0
        for index in combo:
            union |= masks[index]
        best = max(best, union.bit_count())
    return best


def cp_sat_optimum(instance: Instance, ticket_count: int, *, time_limit: float = 60.0) -> int:
    """Exact maximum coverage by CP-SAT, single worker and fixed seed.

    Raises ``RuntimeError`` unless the solver proves optimality.
    """
    from ortools.sat.python import cp_model

    tickets, masks = _win_table(instance)
    outcome_count = comb(instance.pool, instance.outcome_size)
    model = cp_model.CpModel()
    pick = [model.new_bool_var(f"t{index}") for index in range(len(tickets))]
    won = [model.new_bool_var(f"o{index}") for index in range(outcome_count)]
    model.add(sum(pick) <= ticket_count)
    for index in range(outcome_count):
        bit = 1 << index
        winners = [pick[t] for t, mask in enumerate(masks) if mask & bit]
        model.add(won[index] <= sum(winners))
    model.maximize(sum(won))
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 1
    solver.parameters.random_seed = 0
    solver.parameters.max_time_in_seconds = time_limit
    status = solver.solve(model)
    if status != cp_model.OPTIMAL:
        raise RuntimeError(f"CP-SAT did not prove optimality: {solver.status_name(status)}")
    return round(solver.objective_value)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true", help="recompute and compare")
    group.add_argument("--write", action="store_true", help="write the certificate file")
    args = parser.parse_args(argv)
    if args.write:
        text = json.dumps(build_certificate(), indent=2, ensure_ascii=False) + "\n"
        CERTIFICATE_PATH.write_text(text, encoding="utf-8")
        print(f"wrote {CERTIFICATE_PATH.relative_to(REPO_ROOT)}")
        return 0
    problems = check_certificate()
    payload = certificate_payload()
    total = payload["outcome_count"]
    print(
        f"K=11 upper bound {payload['upper_bound_outcomes']}/{total} "
        f"({payload['upper_bound_outcomes'] / total:.4%}); best known "
        f"{payload['best_known_outcomes']}/{total} ({payload['best_known_outcomes'] / total:.4%})"
    )
    for problem in problems:
        print(f"FAIL: {problem}", file=sys.stderr)
    print("OK" if not problems else "FAILED")
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())
