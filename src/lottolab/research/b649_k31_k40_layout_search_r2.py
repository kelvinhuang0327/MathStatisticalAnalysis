"""Seeded structural search for Big Lotto K=31..40, with no historical data.

From the repository root, with PYTHONPATH=src and Python 3.13, run
    python -B -m lottolab.research.b649_k31_k40_layout_search_r2
Stdout is the reproducible report. Progress and the results table go to stderr.
"""

from __future__ import annotations

import hashlib
import json
import random
import sys
from concurrent.futures import ProcessPoolExecutor
from fractions import Fraction
from itertools import pairwise
from pathlib import Path
from typing import Final

from lottolab.application.biglotto_layout_catalog import (
    OFFICIAL_ANY_PRIZE,
    OFFICIAL_RANKED_PRIZE,
    LayoutChoice,
    Tickets,
    best_known_layout,
    layout_candidates,
)
from lottolab.research import b649_k20_k30_layout_search_r2 as exact

KS: Final = tuple(range(31, 41))
SEED: Final = 64920261213
PIN: Final = "c4c62d3d338e2c4ad173782953025d84b2bcd6ef"
CATALOG_SHA: Final = "1237e18b1fa0649c3e052a95d01d542d4624f199f6ea087b6700551bd0c23d55"
type Trial = tuple[LayoutChoice, exact.Search]


def bounds() -> dict[int, Fraction]:
    raw = (Path(__file__).resolve().parents[3] / exact.CERT).read_bytes()
    if hashlib.sha256(raw).hexdigest() != exact.CERT_SHA:
        raise ValueError("chained certificate changed")
    limits = {
        r["ticket_count"]: Fraction(r["upper_bound_probability"])
        for r in json.loads(raw)["payload"]["rows"]
        if r["ticket_count"] in KS
    }
    if set(limits) != {31, 32, 33, 34}:
        raise ValueError("unexpected certificate range")
    return limits


def cyclic_start(k: int) -> Tickets:
    """Evenly spaced translates of a Golomb ruler on Z/49Z.

    The 15 positive differences are distinct and at most 17, so the signed
    differences stay distinct modulo 49. Two tickets meet at most once.
    """
    return exact.normalize(
        ([1 + (49 * i // k + x) % 49 for x in (0, 1, 4, 10, 12, 17)] for i in range(k)), k
    )


def affine_start(k: int) -> Tickets:
    """Take lines y=mx+b over F7 in rounds of six slopes, omitting x=m."""
    return exact.normalize(
        (
            [1 + 7 * x + (m * x + b) % 7 for x in range(7) if x != m]
            for b, m in (divmod(i, 6) for i in range(k))
        ),
        k,
    )


def best_deletion(larger: Tickets) -> Tickets:
    """Maximize coverage at K by removing the least costly of K+1 tickets."""

    def loss(i: int) -> int:
        rest = larger[:i] + larger[i + 1 :]
        return exact.LossTable(rest).added(larger[i])

    index = min(range(len(larger)), key=loss)
    return larger[:index] + larger[index + 1 :]


def explore(k: int) -> Trial:
    choice = best_known_layout(k, OFFICIAL_ANY_PRIZE)
    if k not in KS or choice is None:
        raise ValueError(f"unsupported K={k}")
    ts = exact.normalize(choice.tickets, k)
    score = exact.covered(ts)
    if Fraction(score, exact.SETS) != choice.probability:
        raise ArithmeticError("catalog probability mismatch")
    # Search needs a ceiling for every edit. For K>=35 only enforce P<=1.
    search = exact.Search(ts, score, bounds().get(k, Fraction(1)), random.Random(SEED + k))
    for name, start in (("catalog", ts), ("cyclic", cyclic_start(k)), ("affine", affine_start(k))):
        search.climb(name, start, 8000, 0)
    search.climb("perturbed", search.kick(5), 6000, 0)
    print(f"K={k} first pass covered={search.score}", file=sys.stderr, flush=True)
    return choice, search


def refine(trial: Trial, larger: Tickets | None) -> dict[str, object]:
    choice, search = trial
    k = choice.ticket_count
    baseline = exact.normalize(choice.tickets, k)
    if larger is not None:
        search.climb("drop_one", best_deletion(exact.normalize(larger, k + 1)), 8000, 0)
    # Kicks can move downhill. All climbs accept strict integer gains only.
    for size in (2, 9, 4, 7, 3):
        search.climb(f"kick_{size}", search.kick(size), 6000, 0)
    search.climb("polish", search.best, 12000, 0)
    before = search.score
    search.sweep()  # Also test edits outside the linear, balanced neighborhood.
    if search.score > before:
        search.climb("follow_up", search.best, 12000, 0)

    best = exact.normalize(search.best, k)
    old = choice.probability
    new = Fraction(search.score, exact.SETS)
    if new < old or (new == old and best != baseline):
        raise ArithmeticError("baseline not preserved")
    # PR #660 compares integer coverage and ranked loss masks to independent
    # official enumerators on both the original and a permuted number pool.
    ranked = exact.verify(best, new, search.upper)
    if not 0 <= ranked <= new:
        raise ArithmeticError("ranked event must be contained in any prize")
    upper = bounds().get(k)
    print(f"K={k} verified, delta={float(100 * (new - old)):+.8f} pp", file=sys.stderr, flush=True)
    return {
        "k": k,
        "seed": SEED + k,
        "baseline_source": choice.source,
        "baseline_sha256": exact.digest(baseline),
        "old_exact": str(old),
        "new_exact": str(new),
        "ranked_exact": str(ranked),
        "upper_bound": str(upper) if upper is not None else None,
        "delta_pp": str(100 * (new - old)),
        "gap_pp": str(100 * (upper - new)) if upper is not None else None,
        "status": "IMPROVED" if new > old else "NO_IMPROVEMENT",
        "tickets": best,
        "sha256": exact.digest(best),
        "single_evaluations": search.singles,
        "exchange_evaluations": search.exchanges,
        "start_covered_sets": search.starts,
    }


def build_report() -> dict[str, object]:
    catalog = [[(x.source, x.tickets) for x in layout_candidates(k)] for k in KS]
    if exact.digest(catalog) != CATALOG_SHA:
        raise ValueError(f"catalog differs from {PIN}")
    with ProcessPoolExecutor(max_workers=2) as workers:
        trials = list(workers.map(explore, KS))
        # Freeze every neighbor before refinement, independent of worker order.
        neighbors = [search.best for _, search in trials[1:]]
        rows = list(workers.map(refine, trials, [*neighbors, None]))
    for key in ("new_exact", "ranked_exact"):
        values = [Fraction(str(row[key])) for row in rows]
        if any(a > b for a, b in pairwise(values)):
            raise ArithmeticError(f"non-monotone {key}")
    return {
        "catalog_commit": PIN,
        "catalog_sha256": CATALOG_SHA,
        "certificate": exact.CERT.as_posix(),
        "certificate_sha256": exact.CERT_SHA,
        "objective": OFFICIAL_ANY_PRIZE,
        "ranked_event": OFFICIAL_RANKED_PRIZE,
        "outcomes": exact.dp.BIG_LOTTO.outcome_count,
        "seven_sets": exact.SETS,
        "improved_count": sum(row["status"] == "IMPROVED" for row in rows),
        "draws_read": 0,
        "scratch_db_copies": 0,
        "rows": rows,
    }


def print_table(rows: list[dict[str, object]]) -> None:
    print(
        f"improved_count={sum(r['status'] == 'IMPROVED' for r in rows)} / {len(rows)}",
        file=sys.stderr,
    )
    print("K | old | new | delta pp | gap pp | status | SHA-256", file=sys.stderr)
    for row in rows:
        old, new = Fraction(str(row["old_exact"])), Fraction(str(row["new_exact"]))
        gap = row["gap_pp"]
        distance = "N/A" if gap is None else f"{float(Fraction(str(gap))):.8f}"
        print(
            f"{row['k']} | {old} ({100 * float(old):.8f}%) | {new} ({100 * float(new):.8f}%)"
            f" | {float(100 * (new - old)):+.8f} | {distance} | {row['status']} | {row['sha256']}",
            file=sys.stderr,
        )


def main() -> None:
    report = build_report()
    encoded = json.dumps(report, indent=2)
    print_table(json.loads(encoded)["rows"])
    print("Fraction any_error=0 ranked_error=0 relabel=PASS monotonicity=PASS", file=sys.stderr)
    print(
        f"draws_read={report['draws_read']} scratch_db_copies={report['scratch_db_copies']}",
        file=sys.stderr,
    )
    print(encoded)


if __name__ == "__main__":
    main()
