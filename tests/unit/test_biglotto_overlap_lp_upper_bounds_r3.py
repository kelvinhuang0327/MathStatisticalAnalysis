from __future__ import annotations

import itertools
import json
import random
from collections import Counter
from collections.abc import Sequence
from fractions import Fraction
from pathlib import Path

from tools import msa_verify_biglotto_overlap_bounds as verifier

from lottolab.application.biglotto_layout_catalog import OFFICIAL_ANY_PRIZE, best_known_layout
from lottolab.application.layout_win_probability import layout_ceiling
from lottolab.research import biglotto_overlap_lp_upper_bounds_r1 as r1
from lottolab.research import biglotto_overlap_lp_upper_bounds_r3 as r3
from lottolab.research.b649_k11_upper_bound_r1 import BIG_LOTTO_ANY_PRIZE

TOTAL = 601_304_088
COUNTS = range(r3.FIRST_TICKET_COUNT, r3.LAST_TICKET_COUNT + 1)


def stored() -> dict[str, object]:
    return json.loads(r3.CERTIFICATE_PATH.read_text(encoding="utf-8"))


def test_certificate_checks() -> None:
    assert r3.check_certificate() == []


def test_independent_recheck_gets_the_same_bounds() -> None:
    bounds, problems = verifier.recheck(stored()["payload"])  # type: ignore[arg-type]
    assert problems == []
    assert dict(bounds) == r3.CERTIFIED_BOUND_OUTCOMES


def test_tampered_multiplier_is_caught_by_both_checks(tmp_path: Path) -> None:
    certificate = stored()
    payload = certificate["payload"]
    assert isinstance(payload, dict)
    rows: list[dict[str, object]] = payload["rows"]  # type: ignore[assignment]
    leaves: list[dict[str, dict[str, int]]] = rows[0]["leaves"]  # type: ignore[assignment]
    worst = max(
        leaves,
        key=lambda leaf: r1.certified_value(
            r3.build_model(BIG_LOTTO_ANY_PRIZE, 16, tuple(map(tuple, leaf["box"])), 4),  # type: ignore[arg-type]
            leaf["duals"],
        ),
    )
    worst["duals"]["tickets"] = worst["duals"].get("tickets", 0) + r1.DUAL_SCALE
    path = tmp_path / "certificate.json"
    path.write_text(json.dumps(certificate), encoding="utf-8")
    problems = r3.check_certificate(path)
    assert "payload_sha256 does not match the payload" in problems
    assert "K=16 bound differs from the recomputation" in problems
    assert verifier.recheck(payload)[1][0].startswith("K=16: recomputed ")  # type: ignore[arg-type]


def test_every_bound_is_tighter_than_r1_and_above_the_best_layout() -> None:
    for k in COUNTS:
        bound = r3.CERTIFIED_BOUND_OUTCOMES[k]
        assert bound < r1.CERTIFIED_BOUND_OUTCOMES[k]
        choice = best_known_layout(k, OFFICIAL_ANY_PRIZE)
        assert choice is not None
        assert choice.probability <= Fraction(bound, TOTAL)
        assert layout_ceiling("BIG_LOTTO", k) == (Fraction(bound, TOTAL), "UPPER_BOUND")


# -- the new per-ticket rows against actual portfolios -------------------------------


def broken_ticket_rows(tickets: Sequence[frozenset[int]]) -> list[str]:
    """New R3 rows the portfolio violates (R1 rows are tested in the R1 suite)."""
    degrees = [sum(number in ticket for ticket in tickets) for number in range(1, 50)]
    point: Counter[str] = Counter(f"n{degree}" for degree in degrees)
    point.update(f"P{len(a & b)}" for a, b in itertools.combinations(tickets, 2))
    for a, b, c in itertools.combinations(tickets, 3):
        overlaps = sorted((len(a & b), len(a & c), len(b & c)))
        point["y" + "".join(map(str, [*overlaps, len(a & b & c)]))] += 1
    for a in tickets:
        point[f"q{sum(len(a & b) for b in tickets if b is not a)}"] += 1
    ordered = sorted(degrees, reverse=True)
    box = tuple((degree, degree) for degree in ordered[: r1.DEGREE_DEPTH])
    model = r3.build_model(BIG_LOTTO_ANY_PRIZE, len(tickets), box, 5)
    known = set(model.upper)
    broken = [name for name in point if name.startswith("q") and name not in known]
    for row in model.rows[len(r1.build_model(BIG_LOTTO_ANY_PRIZE, len(tickets), box, 5).rows) :]:
        value = sum(c * point.get(x, 0) for x, c in row.coefficients.items())
        if value > row.rhs or (row.equality and value != row.rhs):
            broken.append(row.name)
    return broken


def test_catalog_layouts_satisfy_the_ticket_rows() -> None:
    for k in COUNTS:
        choice = best_known_layout(k, OFFICIAL_ANY_PRIZE)
        assert choice is not None
        assert broken_ticket_rows([frozenset(ticket) for ticket in choice.tickets]) == []


def test_random_layouts_satisfy_the_ticket_rows() -> None:
    rng = random.Random(20261225)
    for _ in range(40):
        k = rng.randint(16, 20)
        core = rng.sample(range(1, 50), rng.randint(0, 5))
        tickets: list[set[int]] = []
        while len(tickets) < k:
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
        frozen = [frozenset(ticket) for ticket in tickets]
        if len(set(frozen)) == k:
            assert broken_ticket_rows(frozen) == []
