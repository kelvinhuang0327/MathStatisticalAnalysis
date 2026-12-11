"""Chained upper bounds on the Big Lotto OFFICIAL_ANY_PRIZE optimum for K >= 11.

``b649_k11_upper_bound_r1`` proves an upper bound for 11 tickets from the
proven K=10 optimum. Its Lemma 1 only needs an upper bound on every
``(K-1)``-ticket portfolio, and the combined bound grows with that input, so
the same lemmas chain: the bound for ``K - 1`` tickets feeds the bound for
``K`` tickets. Each step takes the floor, because coverage is a whole number
of outcomes.

At each step the smallest of three bounds wins:

* ``removal_kmax``: ``((K-1)(k_max-1) - 1) U <= K (k_max-1) B(K-1) - K S1``;
* ``previous_plus_single``: ``U <= B(K-1) + S1`` (adding one ticket);
* ``removal_ratio``: ``U <= K B(K-1) / (K-1)`` (removal averaging alone).

``removal_kmax`` wins at every step. From 14 tickets on, ``k_max`` equals
``K`` (the full-support cap no longer limits how many tickets can win one
outcome), and each extra ticket adds a constant 17,518,587 outcomes, only a
little below ``S1``. So the chain is tight-ish for K=11..13 and loosens fast
after that. The bounds are proven; the optimum stays open for every K >= 11.
Best-known values are copied from the pins in
``tests/unit/test_biglotto_layout_catalog.py``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any, Final

from lottolab.research.b649_k1_k8_global_optimality import (
    OFFICIAL_ANY_PRIZE_DENOMINATOR,
    OFFICIAL_ANY_PRIZE_SINGLE_OUTCOMES,
)
from lottolab.research.b649_k11_upper_bound_r1 import (
    BIG_LOTTO_ANY_PRIZE,
    K10_OPTIMUM_OUTCOMES,
    max_cover_multiplicity,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
RESULTS = "docs/research/matrix-native-results"
CERTIFICATE_PATH = REPO_ROOT / RESULTS / "b649-chained-upper-bounds-r1.json"
K11_CERTIFICATE = f"{RESULTS}/b649-k11-upper-bound-r1.json"

FIRST_TICKET_COUNT: Final = 11
CHECK_COMMAND: Final = (
    "PYTHONPATH=src python -m lottolab.research.b649_chained_upper_bounds_r1 --check"
)

# Best-known OFFICIAL_ANY_PRIZE probabilities, pinned in
# tests/unit/test_biglotto_layout_catalog.py (not proven optimal).
BEST_KNOWN_PROBABILITY: Final[dict[int, Fraction]] = {
    11: Fraction(13663175, 42950292),
    12: Fraction(29448607, 85900584),
    13: Fraction(15764711, 42950292),
    14: Fraction(11196617, 28633528),
    15: Fraction(35657185, 85900584),
    16: Fraction(1795517, 4090504),
    17: Fraction(449033, 976143),
    18: Fraction(1248643, 2603048),
    19: Fraction(43000345, 85900584),
    20: Fraction(1864666, 3579191),
    21: Fraction(15447805, 28633528),
    22: Fraction(260423, 466851),
    23: Fraction(2062286, 3579191),
    24: Fraction(12779785, 21475146),
    25: Fraction(52568843, 85900584),
    30: Fraction(1795113, 2603048),
}


@dataclass(frozen=True, slots=True)
class BoundStep:
    """The proven upper bound for one ticket count and which inequality set it."""

    ticket_count: int
    k_max: int
    bound_outcomes: int
    binding: str


def step_bounds(ticket_count: int, previous_bound: int, k_max: int) -> dict[str, Fraction]:
    """The three candidate bounds for ``ticket_count`` from ``previous_bound``."""
    if ticket_count < 2:
        raise ValueError("ticket_count must be at least 2")
    k = ticket_count
    single = OFFICIAL_ANY_PRIZE_SINGLE_OUTCOMES
    bounds = {
        "previous_plus_single": Fraction(previous_bound + single),
        "removal_ratio": Fraction(k * previous_bound, k - 1),
    }
    coefficient = (k - 1) * (k_max - 1) - 1
    if k_max > 1 and coefficient > 0:
        bounds["removal_kmax"] = Fraction(
            k * (k_max - 1) * previous_bound - k * single, coefficient
        )
    return bounds


def chained_bounds(last_ticket_count: int) -> tuple[BoundStep, ...]:
    """Bounds for 11..``last_ticket_count`` tickets, chained from the K=10 optimum.

    Stops early once the bound reaches every outcome.
    """
    total = OFFICIAL_ANY_PRIZE_DENOMINATOR
    previous = K10_OPTIMUM_OUTCOMES
    steps: list[BoundStep] = []
    for ticket_count in range(FIRST_TICKET_COUNT, last_ticket_count + 1):
        k_max = max_cover_multiplicity(BIG_LOTTO_ANY_PRIZE, ticket_count)
        candidates = step_bounds(ticket_count, previous, k_max)
        binding = min(candidates, key=lambda name: (candidates[name], name))
        value = candidates[binding]
        bound = value.numerator // value.denominator
        if bound >= total:
            break
        steps.append(BoundStep(ticket_count, k_max, bound, binding))
        previous = bound
    return tuple(steps)


def last_useful_ticket_count() -> int:
    """Largest K whose chained bound is still below every outcome."""
    return chained_bounds(10_000)[-1].ticket_count


def _file_sha256(relative: str) -> str:
    return hashlib.sha256((REPO_ROOT / relative).read_bytes()).hexdigest()


def _canonical_sha256(payload: dict[str, Any]) -> str:
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


def _row(step: BoundStep) -> dict[str, Any]:
    total = OFFICIAL_ANY_PRIZE_DENOMINATOR
    row: dict[str, Any] = {
        "ticket_count": step.ticket_count,
        "k_max": step.k_max,
        "binding": step.binding,
        "upper_bound_outcomes": step.bound_outcomes,
        "upper_bound_probability": str(Fraction(step.bound_outcomes, total)),
    }
    best = BEST_KNOWN_PROBABILITY.get(step.ticket_count)
    if best is not None:
        outcomes = best * total
        if outcomes.denominator != 1:
            raise AssertionError(f"K={step.ticket_count} best known is not whole outcomes")
        row["best_known_outcomes"] = int(outcomes)
        row["best_known_probability"] = str(best)
        row["gap_outcomes"] = step.bound_outcomes - int(outcomes)
    return row


def certificate_payload() -> dict[str, Any]:
    """Every number of the chain, and how to recheck it."""
    steps = chained_bounds(10_000)
    return {
        "task_id": "B649_CHAINED_OFFICIAL_ANY_PRIZE_UPPER_BOUNDS_R1",
        "event": "OFFICIAL_ANY_PRIZE",
        "outcome_count": OFFICIAL_ANY_PRIZE_DENOMINATOR,
        "status": "UPPER_BOUNDS_PROVEN_OPTIMA_OPEN",
        "inputs": {
            "single_ticket_outcomes": OFFICIAL_ANY_PRIZE_SINGLE_OUTCOMES,
            "k10_optimum_outcomes": K10_OPTIMUM_OUTCOMES,
            "k11_certificate": {"path": K11_CERTIFICATE, "sha256": _file_sha256(K11_CERTIFICATE)},
            "full_support_lemma": "src/lottolab/research/b649_k1_k8_global_optimality.py",
        },
        "derivation": [
            "B(10) = proven K=10 optimum",
            "removal_kmax: ((K-1)(k_max-1) - 1) U <= K (k_max-1) B(K-1) - K S1",
            "previous_plus_single: U <= B(K-1) + S1",
            "removal_ratio: U <= K B(K-1) / (K-1)",
            "B(K) = floor(min of the three); each grows with B(K-1), so the chain is valid",
        ],
        "first_uncapped_ticket_count": next(
            step.ticket_count for step in steps if step.k_max == step.ticket_count
        ),
        "rows": [_row(step) for step in steps],
        "check_command": CHECK_COMMAND,
    }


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
    for row in fresh["rows"]:
        if row.get("gap_outcomes", 0) < 0:
            problems.append(f"K={row['ticket_count']} best known exceeds the proven bound")
    return problems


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
    total = OFFICIAL_ANY_PRIZE_DENOMINATOR
    for row in certificate_payload()["rows"]:
        line = f"K={row['ticket_count']:>2} bound {row['upper_bound_outcomes'] / total:.4%}"
        if "best_known_outcomes" in row:
            line += f"  best known {row['best_known_outcomes'] / total:.4%}"
        print(f"{line}  [{row['binding']}]")
    problems = check_certificate()
    for problem in problems:
        print(f"FAIL: {problem}", file=sys.stderr)
    print("OK" if not problems else "FAILED")
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())
