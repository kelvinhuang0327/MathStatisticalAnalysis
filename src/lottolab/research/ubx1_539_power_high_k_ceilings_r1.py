"""539 K21-K24 and Power Lotto K16-K24: best known versus proven ceilings (UBX1, R1).

Win: some ticket wins any prize, 普獎 included, for one uniformly random draw.
Pure combinatorics; no draw data or database is read.

Best known: the highest exact rate among the stored layout files below,
recomputed here from the tickets with the repository's exact evaluators.

Ceilings: the existing methods extended to these ticket counts, by calling the
shared code unchanged:

* 539: ``t539_k11_k20_density_ceilings_r1.losing_floor`` (clique density,
  ticket-deletion recursion and the block argument, CDB2).
* Power Lotto: ``p638_k10_k15_zone_ceilings_r1.lost_floor`` (zone ticket
  degrees with a second-order union bound, PWC1).

A floor of ``f`` losing outcomes gives the ceiling ``1 - f / outcomes``. A floor
of 0 is the trivial ceiling 1. Where the best known layout already wins every
draw (539 K23, K24), the ceiling 1 is attained, so the optimum is exact.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from collections.abc import Callable, Sequence
from fractions import Fraction
from math import comb
from pathlib import Path
from typing import Any, Final, cast

from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.application.t539_best_layout import exact_t539_success_probability
from lottolab.research import p638_k10_k15_zone_ceilings_r1 as pwc1
from lottolab.research import t539_k11_k20_density_ceilings_r1 as cdb2

REPO_ROOT: Final = Path(__file__).resolve().parents[3]
DESTINATION: Final = REPO_ROOT / "docs/certificates/ubx1-539-power-high-k-ceilings-r1.json"
T539: Final = "DAILY_539"
POWER: Final = "POWER_LOTTO"
COUNTS: Final = {T539: tuple(range(21, 25)), POWER: tuple(range(16, 25))}
OUTCOMES: Final = {T539: comb(39, 5), POWER: 8 * comb(38, 6)}
CPU_BUDGET_SECONDS: Final = 1200
UNFINISHED: Final = "(stopped at the time limit)"
K21_K24: Final = "docs/certificates/t539-power-k21-k24-layouts.json"
SOURCES: Final = {
    T539: (K21_K24, "docs/research/t539-k21-k30-layout-search-r2.json"),
    POWER: (
        K21_K24,
        "docs/research/p638-k10-k20-layout-search-r2.json",
        "docs/research/p638-k11-k20-layout-search-r3.json",
    ),
}
CHECK_COMMAND: Final = (
    "uv run python -m lottolab.research.ubx1_539_power_high_k_ceilings_r1 --check"
)
INDEPENDENT_CHECK_COMMAND: Final = "uv run python tools/msa_check_ubx1_high_k_ceilings.py"

type Ticket = list[Any]  # 539: five numbers; Power: [six numbers, zone]


def _ticket(lottery: str, raw: Any) -> Ticket:
    if lottery == T539:
        numbers: list[int] = cast(list[int], raw if isinstance(raw, list) else raw["main"])
        return sorted(numbers)
    first = raw.get("main", raw.get("zone1"))
    return [sorted(first), raw.get("second_zone", raw.get("zone2"))]


def _layouts(path: str, lottery: str) -> dict[int, list[Ticket]]:
    """Tickets by ticket count from one stored layout file."""
    payload: Any = json.loads((REPO_ROOT / path).read_text(encoding="utf-8"))
    found: dict[int, list[Ticket]] = {}
    if "layouts" in payload:
        for row in payload["layouts"]:
            if row["lottery"] == lottery:
                found[row["ticket_count"]] = [_ticket(lottery, t) for t in row["tickets"]]
        return found
    for row in payload["results"]:
        if row.get("tickets"):
            found[row.get("K", row.get("k"))] = [_ticket(lottery, t) for t in row["tickets"]]
    return found


def exact_success(lottery: str, tickets: Sequence[Ticket]) -> Fraction:
    if lottery == T539:
        return exact_t539_success_probability(tickets)
    return exact_power_success((tuple(numbers), zone) for numbers, zone in tickets)


def tickets_sha256(tickets: Sequence[Ticket]) -> str:
    return hashlib.sha256(json.dumps(tickets, separators=(",", ":")).encode()).hexdigest()


def best_known(lottery: str, ticket_count: int) -> tuple[Fraction, str, list[Ticket]]:
    """Highest exact rate among the stored files; ties keep the earlier file."""
    best: tuple[Fraction, str, list[Ticket]] | None = None
    for path in SOURCES[lottery]:
        tickets = _layouts(path, lottery).get(ticket_count)
        if tickets is None or len(tickets) != ticket_count:
            continue
        rate = exact_success(lottery, tickets)
        if best is None or rate > best[0]:
            best = rate, path, tickets
    if best is None:
        raise ValueError(f"no stored layout for {lottery} K={ticket_count}")
    return best


def method_floor(lottery: str, ticket_count: int) -> tuple[int, str]:
    """Losing outcomes the extended existing method proves, and its name."""
    if lottery == T539:
        floor, method = cdb2.losing_floor(ticket_count)
        return floor, f"CDB2 {method if floor else 'density+recursion+blocks'}"
    return pwc1.lost_floor(pwc1.POWER, ticket_count)[0], "PWC1 zone"


def _whole(value: Fraction) -> int:
    if value.denominator != 1:
        raise ValueError(f"not a whole number of outcomes: {value}")
    return value.numerator


def _percent(value: Fraction) -> str:
    return f"{float(value) * 100:.6f}"


def best_known_row(lottery: str, ticket_count: int) -> dict[str, Any]:
    rate, source, tickets = best_known(lottery, ticket_count)
    outcomes = OUTCOMES[lottery]
    return {
        "lottery": lottery,
        "ticket_count": ticket_count,
        "best_known_probability": str(rate),
        "best_known_percent": _percent(rate),
        "best_known_losing_outcomes": _whole((1 - rate) * outcomes),
        "best_known_source": source,
        "tickets_sha256": tickets_sha256(tickets),
        "tickets": tickets,
    }


def ceiling_status(floor: int, best: Fraction, method: str) -> str:
    """``proven`` (floor above 0), ``optimum_attained`` or why no ceiling below 1 came out."""
    if floor:
        return "proven"
    if best == 1:
        return "optimum_attained"
    if method.endswith(UNFINISHED):
        return "not_finished_time_limit"
    return "not_finished_method_floor_zero"


def ceiling_fields(row: dict[str, Any], floor: int, method: str, cpu: float) -> dict[str, Any]:
    outcomes = OUTCOMES[row["lottery"]]
    ceiling = Fraction(outcomes - floor, outcomes)
    best = Fraction(row["best_known_probability"])
    if best > ceiling:
        raise AssertionError(f"{row['lottery']} K={row['ticket_count']}: best known > ceiling")
    status = ceiling_status(floor, best, method)
    return {
        "method": method,
        "method_cpu_seconds": cpu,
        "losing_outcomes_floor": floor,
        "ceiling_probability": str(ceiling),
        "ceiling_percent": _percent(ceiling),
        "gap_pp": _percent(ceiling - best),
        "ceiling_status": status,
    }


def build_certificate(
    floor: Callable[[str, int], tuple[int, str]] = method_floor,
) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for lottery, counts in COUNTS.items():
        for ticket_count in counts:
            row = best_known_row(lottery, ticket_count)
            start = time.process_time()
            lost, method = floor(lottery, ticket_count)
            cpu = round(time.process_time() - start, 1)
            rows.append(row | ceiling_fields(row, lost, method, cpu))
    return {
        "schema": "ubx1-539-power-high-k-ceilings-r1",
        "event": "at least one ticket wins any prize, 普獎 included",
        "draw_data_used": False,
        "outcomes": OUTCOMES,
        "cpu_budget_seconds_per_k": CPU_BUDGET_SECONDS,
        "check_command": CHECK_COMMAND,
        "independent_check_command": INDEPENDENT_CHECK_COMMAND,
        "results": rows,
    }


def _stored_floor(stored: dict[str, Any]) -> Callable[[str, int], tuple[int, str]]:
    by_key = {(r["lottery"], r["ticket_count"]): r for r in stored["results"]}

    def floor(lottery: str, ticket_count: int) -> tuple[int, str]:
        row = by_key[lottery, ticket_count]
        return row["losing_outcomes_floor"], row["method"]

    return floor


def _render(payload: dict[str, Any]) -> str:
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


def check_certificate(path: Path = DESTINATION) -> list[str]:
    """Recompute the best-known rows; keep the stored method floors and timings."""
    stored: Any = json.loads(path.read_text(encoding="utf-8"))
    fresh: Any = json.loads(_render(build_certificate(_stored_floor(stored))))
    for old, new in zip(stored["results"], fresh["results"], strict=True):
        new["method_cpu_seconds"] = old["method_cpu_seconds"]
    return [key for key in sorted(set(stored) | set(fresh)) if stored.get(key) != fresh.get(key)]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true", help="rerun every method (slow)")
    mode.add_argument("--check", action="store_true", help="recompute best known, no write")
    args = parser.parse_args(argv)
    if cast(bool, args.write):
        DESTINATION.write_text(_render(build_certificate()), encoding="utf-8")
        print(f"wrote {DESTINATION.relative_to(REPO_ROOT)}")
        return 0
    mismatches = check_certificate()
    for key in mismatches:
        print(f"mismatch: {key}")
    print("OK" if not mismatches else "FAILED")
    return 1 if mismatches else 0


if __name__ == "__main__":
    sys.exit(main())
