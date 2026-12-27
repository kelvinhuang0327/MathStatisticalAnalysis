"""Recheck the UBX1 certificate (539 K21-K24, Power Lotto K16-K24) without lottolab.

Reads only the certificate. Every best-known rate is recounted by full
enumeration of the draws (bit masks, no shortcut), every ticket hash and every
ceiling, gap and status field is recomputed, and ``best known <= ceiling`` is
required. With ``--floors`` the Power Lotto floors are also recomputed by the
independent PWC1 checker ``tools/msa_check_p638_zone_ceilings.py`` (slow, about
a minute per K).

    python tools/msa_check_ubx1_high_k_ceilings.py [--floors]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from fractions import Fraction
from itertools import combinations
from math import comb
from pathlib import Path
from typing import Any, Final

import numpy as np
import numpy.typing as npt

ROOT: Final = Path(__file__).resolve().parents[1]
CERTIFICATE: Final = ROOT / "docs/certificates/ubx1-539-power-high-k-ceilings-r1.json"
OUTCOMES: Final = {"DAILY_539": comb(39, 5), "POWER_LOTTO": 8 * comb(38, 6)}
EXPECTED: Final = {"DAILY_539": list(range(21, 25)), "POWER_LOTTO": list(range(16, 25))}

type Masks = npt.NDArray[np.uint64]


def all_draws(numbers: int, pick: int) -> Masks:
    """Every ``pick``-subset of 1..numbers as a bit mask (bit v-1 for number v)."""
    rows = np.fromiter(
        combinations(range(numbers), pick),
        dtype=np.dtype((np.int64, pick)),
        count=comb(numbers, pick),
    )
    return np.bitwise_or.reduce(np.left_shift(np.uint64(1), rows.astype(np.uint64)), axis=1)


def mask(numbers: list[int]) -> np.uint64:
    return np.uint64(sum(1 << (n - 1) for n in numbers))


def hits(draws: Masks, numbers: list[int]) -> npt.NDArray[np.uint8]:
    return np.bitwise_count(draws & mask(numbers))


def losing_539(draws: Masks, tickets: list[list[int]]) -> int:
    """Draws where no ticket has two or more of the five numbers."""
    win = np.zeros(len(draws), dtype=bool)
    for ticket in tickets:
        win |= hits(draws, ticket) >= 2
    return int((~win).sum())


def losing_power(draws: Masks, tickets: list[list[Any]]) -> int:
    """(D, w) with no ticket on three or more, and no zone-w ticket on one or more."""
    three = np.zeros(len(draws), dtype=bool)
    touched = {zone: np.zeros(len(draws), dtype=bool) for zone in range(1, 9)}
    for numbers, zone in tickets:
        count = hits(draws, numbers)
        three |= count >= 3
        touched[zone] |= count >= 1
    return sum(int((~three & ~touched[zone]).sum()) for zone in range(1, 9))


def check_row(row: dict[str, Any], draws: dict[str, Masks]) -> list[str]:
    lottery, k = row["lottery"], row["ticket_count"]
    outcomes = OUTCOMES[lottery]
    tickets = row["tickets"]
    problems: list[str] = []
    digest = hashlib.sha256(json.dumps(tickets, separators=(",", ":")).encode()).hexdigest()
    if len(tickets) != k or digest != row["tickets_sha256"]:
        problems.append("tickets")
    if lottery == "DAILY_539":
        valid = all(len(set(t)) == 5 and all(1 <= n <= 39 for n in t) for t in tickets)
        lost = losing_539(draws[lottery], tickets)
    else:
        valid = all(
            len(set(n)) == 6 and all(1 <= x <= 38 for x in n) and 1 <= z <= 8 for n, z in tickets
        )
        lost = losing_power(draws[lottery], tickets)
    best = Fraction(outcomes - lost, outcomes)
    floor = row["losing_outcomes_floor"]
    ceiling = Fraction(outcomes - floor, outcomes)
    if floor:
        status = "proven"
    elif lost == 0:
        status = "optimum_attained"
    elif row["method"].endswith("(stopped at the time limit)"):
        status = "not_finished_time_limit"
    else:
        status = "not_finished_method_floor_zero"
    expected = {
        "best_known_probability": str(best),
        "best_known_percent": f"{float(best) * 100:.6f}",
        "best_known_losing_outcomes": lost,
        "ceiling_probability": str(ceiling),
        "ceiling_percent": f"{float(ceiling) * 100:.6f}",
        "gap_pp": f"{float(ceiling - best) * 100:.6f}",
        "ceiling_status": status,
    }
    problems += [key for key, value in expected.items() if row[key] != value]
    if not valid:
        problems.append("ticket shape")
    if not 0 <= floor <= lost:
        problems.append("best known above ceiling")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--floors", action="store_true", help="also recompute Power floors")
    args = parser.parse_args(argv)
    stored: Any = json.loads(CERTIFICATE.read_text(encoding="utf-8"))
    failed = stored["outcomes"] != OUTCOMES or stored["draw_data_used"] is not False
    seen: dict[str, list[int]] = {lottery: [] for lottery in OUTCOMES}
    draws = {"DAILY_539": all_draws(39, 5), "POWER_LOTTO": all_draws(38, 6)}
    sys.path.insert(0, str(ROOT))
    from tools.msa_check_p638_zone_ceilings import lost_floor

    for row in stored["results"]:
        seen[row["lottery"]].append(row["ticket_count"])
        problems = check_row(row, draws)
        power = row["lottery"] == "POWER_LOTTO"
        if (
            args.floors
            and power
            and lost_floor(row["ticket_count"]) != row["losing_outcomes_floor"]
        ):
            problems.append("independent floor")
        failed |= bool(problems)
        print(
            f"{row['lottery']} K={row['ticket_count']}: best {row['best_known_percent']}% "
            f"ceiling {row['ceiling_percent']}% {', '.join(problems) or 'OK'}",
            flush=True,
        )
    failed |= seen != EXPECTED
    print("FAILED" if failed else "OK")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
