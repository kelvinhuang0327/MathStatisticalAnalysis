from __future__ import annotations

import itertools
import json
import random
from collections import Counter
from collections.abc import Sequence
from fractions import Fraction
from math import comb
from pathlib import Path

import pytest
from tools import msa_verify_biglotto_overlap_bounds as verifier

from lottolab.application.biglotto_layout_catalog import OFFICIAL_ANY_PRIZE, best_known_layout
from lottolab.application.layout_win_probability import layout_ceiling
from lottolab.research import biglotto_overlap_lp_upper_bounds_r1 as overlap
from lottolab.research import biglotto_overlap_lp_upper_bounds_r2 as overlap_r2
from lottolab.research import biglotto_overlap_lp_upper_bounds_r3 as overlap_r3
from lottolab.research.b649_chained_upper_bounds_r1 import chained_bounds
from lottolab.research.b649_k11_upper_bound_r1 import BIG_LOTTO_ANY_PRIZE, Instance

TOTAL = 601_304_088
TIGHTENED = range(11, 21)


def stored_payload() -> dict[str, object]:
    return json.loads(overlap.CERTIFICATE_PATH.read_text(encoding="utf-8"))["payload"]


def test_certificate_checks() -> None:
    assert overlap.check_certificate() == []


def test_independent_recheck_gets_the_same_bounds() -> None:
    bounds, problems = verifier.recheck(stored_payload())
    assert problems == []
    assert dict(bounds) == overlap.CERTIFIED_BOUND_OUTCOMES


def test_tampered_multiplier_is_caught_by_both_checks(tmp_path: Path) -> None:
    stored = json.loads(overlap.CERTIFICATE_PATH.read_text(encoding="utf-8"))
    duals = stored["payload"]["rows"][0]["leaves"][0]["duals"]
    duals["moment1"] += overlap.DUAL_SCALE
    path = tmp_path / "certificate.json"
    path.write_text(json.dumps(stored), encoding="utf-8")
    problems = overlap.check_certificate(path)
    assert "payload_sha256 does not match the payload" in problems
    assert "K=11 bound differs from the recomputation" in problems
    first = verifier.recheck(stored["payload"])[1][0]
    assert first.startswith("K=11: recomputed ")


def test_a_missing_box_is_caught_by_both_checks() -> None:
    payload = json.loads(overlap.CERTIFICATE_PATH.read_text(encoding="utf-8"))["payload"]
    del payload["rows"][0]["leaves"][0]
    assert "K=11 boxes miss some degree vector" in overlap.recompute_bounds(payload)[1]
    assert any("are in no box" in problem for problem in verifier.recheck(payload)[1])


@pytest.mark.parametrize("ticket_count", TIGHTENED)
def test_ceiling_sits_between_best_known_and_the_chained_bound(ticket_count: int) -> None:
    choice = best_known_layout(ticket_count, OFFICIAL_ANY_PRIZE)
    assert choice is not None
    ceiling, kind = layout_ceiling("BIG_LOTTO", ticket_count)
    assert ceiling is not None
    assert kind == "UPPER_BOUND"
    tightest = min(
        overlap.CERTIFIED_BOUND_OUTCOMES[ticket_count],
        overlap_r3.CERTIFIED_BOUND_OUTCOMES.get(ticket_count, TOTAL),
    )
    assert ceiling == Fraction(tightest, TOTAL)
    previous = Fraction(chained_bounds(ticket_count)[-1].bound_outcomes, TOTAL)
    assert choice.probability <= ceiling < previous - Fraction(1, 1000)


def test_other_ticket_counts_keep_the_chained_bound() -> None:
    for step in chained_bounds(34):
        if step.ticket_count not in TIGHTENED and not 21 <= step.ticket_count <= 34:
            expected = Fraction(step.bound_outcomes, TOTAL)
            assert layout_ceiling("BIG_LOTTO", step.ticket_count)[0] == expected
        elif 21 <= step.ticket_count <= 34:
            expected = Fraction(overlap_r2.CERTIFIED_BOUND_OUTCOMES[step.ticket_count], TOTAL)
            assert layout_ceiling("BIG_LOTTO", step.ticket_count)[0] == expected


# -- the same method against exhaustive search on small lotteries --------------------


def winning_masks(instance: Instance) -> list[int]:
    numbers = range(instance.pool)
    outcomes = [set(c) for c in itertools.combinations(numbers, instance.outcome_size)]
    return [
        sum(
            1 << index
            for index, outcome in enumerate(outcomes)
            if len(outcome & set(ticket)) >= instance.threshold
        )
        for ticket in itertools.combinations(numbers, instance.ticket_size)
    ]


def exhaustive_optimum(masks: Sequence[int], ticket_count: int) -> int:
    """By symmetry the first ticket can be fixed to the first one."""
    return max(
        _union(masks[0], rest).bit_count()
        for rest in itertools.combinations(masks[1:], ticket_count - 1)
    )


def _union(first: int, rest: Sequence[int]) -> int:
    for mask in rest:
        first |= mask
    return first


@pytest.mark.parametrize(
    ("instance", "last"),
    [
        (Instance(pool=9, ticket_size=3, outcome_size=5, threshold=3), 4),
        (Instance(pool=8, ticket_size=3, outcome_size=5, threshold=3), 5),
        (Instance(pool=8, ticket_size=4, outcome_size=4, threshold=3), 5),
        (Instance(pool=9, ticket_size=3, outcome_size=3, threshold=2), 4),
        (Instance(pool=9, ticket_size=4, outcome_size=4, threshold=3), 4),
    ],
)
def test_no_small_lottery_optimum_exceeds_the_bound(instance: Instance, last: int) -> None:
    pytest.importorskip("ortools")
    total = comb(instance.pool, instance.outcome_size)
    single = overlap.single_sets(instance)
    masks = winning_masks(instance)
    bound = single
    below_union_bound = 0
    for ticket_count in range(2, last + 1):
        previous, bound = bound, min(total, bound + single)
        if ticket_count * instance.ticket_size > instance.pool:
            leaves = overlap.search_leaves(instance, ticket_count, previous)
            bound = min(bound, overlap.bound_sets(leaves))
            assert exhaustive_optimum(masks, ticket_count) <= bound
            below_union_bound += bound < min(total, ticket_count * single)
    assert below_union_bound


# -- every row against actual portfolios ----------------------------------------------


def portfolio_point(tickets: Sequence[frozenset[int]]) -> tuple[dict[str, int], list[int]]:
    degrees = [sum(number in ticket for ticket in tickets) for number in range(1, 50)]
    point: Counter[str] = Counter(f"n{degree}" for degree in degrees)
    point.update(f"P{len(a & b)}" for a, b in itertools.combinations(tickets, 2))
    for a, b, c in itertools.combinations(tickets, 3):
        overlaps = sorted((len(a & b), len(a & c), len(b & c)))
        point["y" + "".join(map(str, [*overlaps, len(a & b & c)]))] += 1
    return dict(point), sorted(degrees, reverse=True)


def broken_rows(tickets: Sequence[frozenset[int]]) -> list[str]:
    """Rows other than the outcome moments that the portfolio violates."""
    point, degrees = portfolio_point(tickets)
    box = tuple((degree, degree) for degree in degrees[: overlap.DEGREE_DEPTH])
    model = overlap.build_model(BIG_LOTTO_ANY_PRIZE, len(tickets), box, 5)
    for row in model.rows:
        family, _, rest = row.name.partition("_tau_")
        if rest and not rest.endswith("_sum"):
            excess = ("eo" if family == "ticket" else "ec") + rest
            point[excess] = max(
                0,
                sum(value * point.get(x, 0) for x, value in row.coefficients.items() if x != excess)
                - row.rhs,
            )
    broken: list[str] = []
    for row in model.rows:
        if row.name.startswith("moment"):
            continue
        value = sum(c * point.get(x, 0) for x, c in row.coefficients.items())
        if value > row.rhs or (row.equality and value != row.rhs):
            broken.append(row.name)
    return broken


def full_support_portfolio(rng: random.Random, ticket_count: int) -> list[frozenset[int]]:
    """Distinct tickets using every number, some crowded around a few numbers."""
    core = rng.sample(range(1, 50), rng.randint(0, 4))
    tickets: list[set[int]] = []
    while len(tickets) < ticket_count:
        kept = set(rng.sample(core, rng.randint(0, len(core))))
        others = [number for number in range(1, 50) if number not in core]
        ticket = kept | set(rng.sample(others, 6 - len(kept)))
        if ticket not in tickets:
            tickets.append(ticket)
    for unused in sorted(set(range(1, 50)).difference(*tickets)):
        uses = Counter(number for ticket in tickets for number in ticket)
        ticket, number = rng.choice([(t, x) for t in tickets for x in t if uses[x] > 1])
        ticket.remove(number)
        ticket.add(unused)
    return [frozenset(ticket) for ticket in tickets]


def test_catalog_layouts_satisfy_every_row() -> None:
    for ticket_count in TIGHTENED:
        choice = best_known_layout(ticket_count, OFFICIAL_ANY_PRIZE)
        assert choice is not None
        assert broken_rows([frozenset(ticket) for ticket in choice.tickets]) == []


def test_random_layouts_satisfy_every_row() -> None:
    rng = random.Random(20261223)
    checked = 0
    while checked < 60:
        tickets = full_support_portfolio(rng, rng.randint(11, 20))
        if len(set(tickets)) == len(tickets):
            assert broken_rows(tickets) == []
            checked += 1
