"""Proven optima and upper bounds for 今彩539 and Power Lotto layouts.

Win definition: any official prize. 539 draws five of 39 numbers and a ticket
wins with two or more. Power Lotto draws six of 38 first-zone numbers and one
of eight zone numbers; a ticket wins with three or more first-zone numbers, or
with one or two plus its zone number.

Small counts (proven optimal):

* Exchange lemma (as in ``b649_k1_k8_global_optimality``). If some ticket
  holds a first-zone number ``x`` twice over the portfolio and ``y`` is unused,
  moving that copy of ``x`` to ``y`` never lowers coverage: outcomes pair up as
  ``E_x``/``E_y``, other tickets that win ``E_y`` also win ``E_x``, and the
  edited ticket's success only swaps sides. The argument holds for any
  per-ticket threshold, so it also holds inside Power Lotto for each drawn zone.
* Zone exchange (Power Lotto). Moving one ticket from a repeated zone number
  ``z`` to an unused ``w`` pairs outcomes ``(D, z)``/``(D, w)``; others win
  ``(D, w)`` only with three first-zone numbers, so they also win ``(D, z)``,
  and the edited ticket's success swaps sides.
* While a repeat exists there is an unused number: 539 up to 7 tickets
  (``5K - 1 < 39``); Power Lotto up to 6 tickets (``6K - 1 < 38``, and fewer
  than 8 zones). So pairwise-disjoint layouts (with distinct zones) are
  optimal, and no three of their tickets can win together (539 would need six
  of five numbers; Power Lotto would need ``3 + 3 + 1`` of six), so
  inclusion-exclusion stops at pairs: ``opt(K) = K S1 - C(K, 2) P2``.

Larger counts (upper bounds only), as in ``b649_k11_upper_bound_r1``:
``(K-1) U + M2 <= K B(K-1)`` and ``K S1 <= U + (k_max - 1) M2``, chained from the
last proven optimum, where ``k_max`` caps how many tickets can win one outcome
after the exchanges. 539: every number is used, each outcome holds at most
``5 + (5K - 39)`` copies and a winner needs two, so ``k_max = (5K - 34) // 2``.
Power Lotto: at most ``j`` winners share the drawn zone (``j = 1`` while
``K <= 8``, else ``K - 7``), each needs one copy and every other winner three,
within ``6 + (6K - 38)`` copies. Best-known values come from
``other_lottery_layout_search``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from fractions import Fraction
from math import comb
from pathlib import Path
from typing import Any, Final

REPO_ROOT = Path(__file__).resolve().parents[3]
CERTIFICATE_PATH = REPO_ROOT / "docs/research/matrix-native-results/other-lottery-bounds-r1.json"
CHECK_COMMAND: Final = "PYTHONPATH=src python -m lottolab.research.other_lottery_bounds_r1 --check"

T539_OUTCOMES: Final = comb(39, 5)
POWER_OUTCOMES: Final = comb(38, 6) * 8


def _t539_single() -> int:
    """Five-sets meeting one ticket in two or more numbers."""
    return sum(comb(5, a) * comb(34, 5 - a) for a in range(2, 6))


def _t539_disjoint_pair() -> int:
    """Five-sets meeting each of two disjoint tickets in two or more numbers."""
    return sum(
        comb(5, a) * comb(5, b) * comb(29, 5 - a - b)
        for a in range(2, 6)
        for b in range(2, 6)
        if a + b <= 5
    )


def _power_wins(first: int, zone_match: bool) -> bool:
    return first >= 3 or (zone_match and first >= 1)


def _power_single() -> int:
    """(first-zone six-set, zone) outcomes one ticket wins."""
    total = 0
    for a in range(7):
        sets = comb(6, a) * comb(32, 6 - a)
        total += sets * (int(_power_wins(a, True)) + 7 * int(_power_wins(a, False)))
    return total


def _power_disjoint_pair() -> int:
    """Outcomes two disjoint tickets with different zones both win."""
    total = 0
    for a in range(7):
        for b in range(7 - a):
            sets = comb(6, a) * comb(6, b) * comb(26, 6 - a - b)
            zones = (
                int(_power_wins(a, True) and _power_wins(b, False))
                + int(_power_wins(a, False) and _power_wins(b, True))
                + 6 * int(_power_wins(a, False) and _power_wins(b, False))
            )
            total += sets * zones
    return total


def t539_k_max(ticket_count: int) -> int:
    extra = max(0, 5 * ticket_count - 39)
    return min(ticket_count, (5 + extra) // 2)


def power_k_max(ticket_count: int) -> int:
    copies = 6 + max(0, 6 * ticket_count - 38)
    shared_zone = 1 if ticket_count <= 8 else ticket_count - 7
    best = 0
    for j in range(min(shared_zone, copies) + 1):
        best = max(best, j + (copies - j) // 3)
    return min(ticket_count, best)


@dataclass(frozen=True, slots=True)
class Game:
    name: str
    outcomes: int
    single: int
    disjoint_pair: int
    max_disjoint: int
    k_max: Callable[[int], int]


T539: Final = Game("DAILY_539", T539_OUTCOMES, _t539_single(), _t539_disjoint_pair(), 7, t539_k_max)
POWER: Final = Game(
    "POWER_LOTTO", POWER_OUTCOMES, _power_single(), _power_disjoint_pair(), 6, power_k_max
)
GAMES: Final = (T539, POWER)


def disjoint_optimum(game: Game, ticket_count: int) -> int:
    """Proven optimum (outcomes) for 1..``max_disjoint`` tickets."""
    if not 1 <= ticket_count <= game.max_disjoint:
        raise ValueError(f"{game.name} optimum is proven for 1..{game.max_disjoint} tickets")
    return ticket_count * game.single - comb(ticket_count, 2) * game.disjoint_pair


def step_bound(game: Game, ticket_count: int, previous: int) -> tuple[int, str]:
    """Floor of the best of the three removal bounds, and which one won."""
    k = ticket_count
    k_max = game.k_max(k)
    candidates = {
        "previous_plus_single": Fraction(previous + game.single),
        "removal_ratio": Fraction(k * previous, k - 1),
    }
    coefficient = (k - 1) * (k_max - 1) - 1
    if k_max > 1 and coefficient > 0:
        candidates["removal_kmax"] = Fraction(
            k * (k_max - 1) * previous - k * game.single, coefficient
        )
    binding = min(candidates, key=lambda name: (candidates[name], name))
    value = candidates[binding]
    return value.numerator // value.denominator, binding


def chained_bounds(game: Game) -> list[tuple[int, int, str]]:
    """``(ticket_count, bound, binding)`` from ``max_disjoint + 1`` until all outcomes."""
    previous = disjoint_optimum(game, game.max_disjoint)
    rows: list[tuple[int, int, str]] = []
    ticket_count = game.max_disjoint + 1
    while True:
        bound, binding = step_bound(game, ticket_count, previous)
        if bound >= game.outcomes:
            return rows
        rows.append((ticket_count, bound, binding))
        previous = bound
        ticket_count += 1


def _best_known(game: Game, ticket_count: int) -> Fraction | None:
    from lottolab.application.other_lottery_layout_search import (
        best_known_power,
        best_known_t539,
    )

    finder = best_known_t539 if game is T539 else best_known_power
    found = finder(ticket_count)
    return None if found is None else found.probability


def _game_payload(game: Game) -> dict[str, Any]:
    optima: list[dict[str, Any]] = []
    for ticket_count in range(1, game.max_disjoint + 1):
        value = disjoint_optimum(game, ticket_count)
        optima.append(
            {
                "ticket_count": ticket_count,
                "optimum_outcomes": value,
                "optimum_probability": str(Fraction(value, game.outcomes)),
            }
        )
    bounds: list[dict[str, Any]] = []
    for ticket_count, bound, binding in chained_bounds(game):
        row: dict[str, Any] = {
            "ticket_count": ticket_count,
            "k_max": game.k_max(ticket_count),
            "binding": binding,
            "upper_bound_outcomes": bound,
            "upper_bound_probability": str(Fraction(bound, game.outcomes)),
        }
        best = _best_known(game, ticket_count)
        if best is not None:
            row["best_known_outcomes"] = int(best * game.outcomes)
            row["best_known_probability"] = str(best)
            row["gap_outcomes"] = bound - int(best * game.outcomes)
        bounds.append(row)
    return {
        "outcome_count": game.outcomes,
        "single_ticket_outcomes": game.single,
        "disjoint_pair_outcomes": game.disjoint_pair,
        "proven_optima": optima,
        "upper_bounds": bounds,
    }


def certificate_payload() -> dict[str, Any]:
    return {
        "task_id": "OTHER_LOTTERY_OPTIMA_AND_UPPER_BOUNDS_R1",
        "event": "ANY_OFFICIAL_PRIZE",
        "status": "SMALL_K_OPTIMA_PROVEN_LARGER_K_UPPER_BOUNDS",
        "games": {game.name: _game_payload(game) for game in GAMES},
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
    for name, game in fresh["games"].items():
        for row in game["upper_bounds"]:
            if row.get("gap_outcomes", 0) < 0:
                problems.append(f"{name} K={row['ticket_count']} best known exceeds the bound")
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
    payload = certificate_payload()
    for name, game in payload["games"].items():
        total = game["outcome_count"]
        last = game["proven_optima"][-1]
        print(
            f"{name}: optimum proven for K<={last['ticket_count']} "
            f"(K={last['ticket_count']}: {last['optimum_outcomes'] / total:.4%})"
        )
        for row in game["upper_bounds"]:
            line = f"  K={row['ticket_count']:>2} bound {row['upper_bound_outcomes'] / total:.4%}"
            if "best_known_outcomes" in row:
                line += f"  best known {row['best_known_outcomes'] / total:.4%}"
            print(line)
    problems = check_certificate()
    for problem in problems:
        print(f"FAIL: {problem}", file=sys.stderr)
    print("OK" if not problems else "FAILED")
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())
