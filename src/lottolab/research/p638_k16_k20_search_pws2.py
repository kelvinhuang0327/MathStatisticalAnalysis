"""Power Lotto K16-K20 layout search with the fast exact objective (task PWS2).

Pure combinatorics: no draw history and no database access. For each K in
16..20 the PWF tabu helper (``p638_fast_exact_eval.c``) runs from the stored
best-known layout and from two new starts (a zone-2 balanced random layout and
a seeded low-overlap greedy layout), with fixed seeds and a fixed CPU budget.
A layout is accepted only if three exact counts agree and beat the stored one:
the helper's incremental tables, the helper's direct full count, and the
independent Python bitset enumeration ``exact_power_success``.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from itertools import combinations
from pathlib import Path
from typing import Any, Final, cast

from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.research import p638_fast_exact_eval as pwf
from lottolab.research.p638_k10_k20_anneal_search_r3 import (
    NUMBERS,
    OUTCOMES,
    PICK,
    ZONES,
    PowerLayout,
    canonical,
    exact_losing_outcomes,
    format_layout_text,
    layout_digest,
    parse_layout_text,
    random_balanced_start,
)

K_VALUES: Final = (16, 17, 18, 19, 20)
SEED_BASE: Final = 2026122516000
# (variant, CPU seconds); 900 CPU seconds per K in total.
RUNS: Final = (("cur", 400.0), ("bal", 250.0), ("greedy", 250.0))
MAX_CPU_SECONDS_PER_K: Final = 900.0
GREEDY_CANDIDATES: Final = 4000
RESULT_PATH: Final = (
    Path(__file__).resolve().parents[3] / "docs/certificates/p638-k16-k20-search-pws2.json"
)
STARTS: Final = {
    "cur": "stored best-known layout (current_best_power)",
    "bal": "seeded random layout, balanced number frequencies, most even zone-2 histogram",
    "greedy": "seeded low-overlap greedy zone-1 tickets, zone 2 by least overlap, even histogram",
}


def run_seed(k: int, variant_index: int) -> int:
    return SEED_BASE + 10 * k + variant_index


def balanced_histogram(k: int) -> tuple[int, ...]:
    base, extra = divmod(k, ZONES)
    return tuple(base + (1 if i < extra else 0) for i in range(ZONES))


def _assign_zones(mains: list[tuple[int, ...]], rng: random.Random) -> PowerLayout:
    remaining = [
        z for z, cnt in enumerate(balanced_histogram(len(mains)), start=1) for _ in range(cnt)
    ]
    order = list(range(len(mains)))
    rng.shuffle(order)
    unions: dict[int, set[int]] = {z: set() for z in range(1, ZONES + 1)}
    zones: dict[int, int] = {}
    for ti in order:
        ticket = set(mains[ti])
        zone = min(sorted(set(remaining)), key=lambda z: (len(ticket & unions[z]), rng.random()))
        zones[ti] = zone
        unions[zone] |= ticket
        remaining.remove(zone)
    return canonical([(mains[i], zones[i]) for i in range(len(mains))])


def greedy_low_overlap_start(k: int, rng: random.Random) -> PowerLayout:
    """Add tickets one by one, each the sampled 6-set with the least overlap so far."""
    mains: list[tuple[int, ...]] = []
    freq = [0] * (NUMBERS + 1)
    pairs: set[tuple[int, int]] = set()
    while len(mains) < k:
        best: tuple[tuple[int, int, int, int, float], tuple[int, ...]] | None = None
        for _ in range(GREEDY_CANDIDATES):
            cand = tuple(sorted(rng.sample(range(1, NUMBERS + 1), PICK)))
            if cand in mains:
                continue
            cs = set(cand)
            overlaps = [len(cs.intersection(t)) for t in mains]
            key = (
                max(overlaps, default=0),
                sum(1 for p in combinations(cand, 2) if p in pairs),
                sum(o * o for o in overlaps),
                sum(freq[n] for n in cand),
                rng.random(),
            )
            if best is None or key < best[0]:
                best = (key, cand)
        assert best is not None
        mains.append(best[1])
        pairs.update(combinations(best[1], 2))
        for n in best[1]:
            freq[n] += 1
    return _assign_zones(mains, rng)


def start_layout(k: int, variant: str, seed: int) -> PowerLayout:
    if variant == "cur":
        return pwf.current_layout(k)
    rng = random.Random(seed)
    if variant == "bal":
        return random_balanced_start(k, rng, balanced_histogram(k))
    if variant == "greedy":
        return greedy_low_overlap_start(k, rng)
    raise ValueError(variant)


def _run_one(binary: Path, work: Path, k: int, index: int, variant: str, cpu: float) -> None:
    seed = run_seed(k, index)
    run_dir = work / f"k{k}_{variant}"
    run_dir.mkdir(parents=True, exist_ok=True)
    done = run_dir / "summary.json"
    if done.exists():
        return
    summary, best = pwf.tabu(binary, start_layout(k, variant, seed), cpu, seed, run_dir)
    (run_dir / "best.txt").write_text(format_layout_text(best), encoding="utf-8")
    summary["variant"] = variant
    done.write_text(json.dumps(summary, sort_keys=True) + "\n", encoding="utf-8")


def run_campaign(work: Path, workers: int = 4) -> None:
    """Run every (K, start) once; finished runs are skipped on resume."""
    work.mkdir(parents=True, exist_ok=True)
    binary = pwf.compile_helper(work, native=True)
    jobs = [(k, i, v, cpu) for k in K_VALUES for i, (v, cpu) in enumerate(RUNS)]
    jobs.sort(key=lambda j: -j[3])
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for fut in [pool.submit(_run_one, binary, work, *job) for job in jobs]:
            fut.result()


def _percent(prob: Fraction) -> float:
    return round(float(prob) * 100, 6)


def _tickets_json(layout: PowerLayout) -> list[dict[str, Any]]:
    return [{"zone1": list(nums), "zone2": zone} for nums, zone in canonical(layout)]


def assemble(work: Path) -> dict[str, Any]:
    binary = pwf.compile_helper(work, native=True)
    results: list[dict[str, Any]] = []
    for k in K_VALUES:
        stored = pwf.current_layout(k)
        old_loss = exact_losing_outcomes(stored)
        old_prob = Fraction(OUTCOMES - old_loss, OUTCOMES)
        runs: list[dict[str, Any]] = []
        best_loss, best_layout = old_loss, stored
        for index, (variant, _cpu) in enumerate(RUNS):
            run_dir = work / f"k{k}_{variant}"
            summary = cast(dict[str, Any], json.loads((run_dir / "summary.json").read_text()))
            if int(summary["seed"]) != run_seed(k, index):
                raise ValueError(f"K={k} {variant}: unexpected seed {summary['seed']}")
            layout = parse_layout_text((run_dir / "best.txt").read_text(encoding="utf-8"), k)
            runs.append(
                {
                    key: summary[key]
                    for key in (
                        "variant",
                        "seed",
                        "start_loss",
                        "best_loss",
                        "final_full_loss",
                        "evaluations",
                        "iterations",
                        "restarts",
                        "cpu_seconds",
                        "evals_per_cpu_s",
                        "direct_checks",
                        "recheck_mismatches",
                    )
                }
            )
            if int(summary["best_loss"]) < best_loss:
                best_loss, best_layout = int(summary["best_loss"]), layout
        cpu_total = round(sum(float(r["cpu_seconds"]) for r in runs), 2)
        row: dict[str, Any] = {
            "K": k,
            "old_losing_outcomes": old_loss,
            "old_probability": str(old_prob),
            "old_percent": _percent(old_prob),
            "old_layout_sha256": layout_digest(stored),
            "best_found_losing_outcomes": min(int(r["best_loss"]) for r in runs),
            "cpu_seconds": cpu_total,
            "seeds": [int(r["seed"]) for r in runs],
            "runs": runs,
        }
        if best_loss < old_loss:
            python_loss = exact_losing_outcomes(best_layout)
            table_loss, direct_loss = pwf.table_and_direct(binary, best_layout, work)
            if not python_loss == table_loss == direct_loss == best_loss:
                raise ValueError(f"K={k}: exact counts disagree for the found layout")
            new_prob = exact_power_success(best_layout)
            row.update(
                status="IMPROVED",
                new_losing_outcomes=python_loss,
                new_probability=str(new_prob),
                new_percent=_percent(new_prob),
                delta_pp=round(float(new_prob - old_prob) * 100, 6),
                exact_counts={
                    "python_bitset": python_loss,
                    "fast_tables": table_loss,
                    "helper_direct": direct_loss,
                },
                layout_sha256=layout_digest(best_layout),
                tickets=_tickets_json(best_layout),
            )
        else:
            row.update(
                status="NO_IMPROVEMENT",
                new_losing_outcomes=old_loss,
                new_probability=str(old_prob),
                new_percent=_percent(old_prob),
                delta_pp=0.0,
                layout_sha256=layout_digest(stored),
            )
        results.append(row)
    return {
        "schema": "p638_k16_k20_search_pws2",
        "lottery_type": "POWER_LOTTO",
        "outcomes": OUTCOMES,
        "event": "main >= 3 or (main >= 1 and zone2 matches) on any ticket",
        "draw_data_used": False,
        "helper_source": "src/lottolab/research/p638_fast_exact_eval.c",
        "helper_source_sha256": pwf.source_stamp(),
        "search_method": "full-neighbourhood tabu (number moves, zone swaps, zone moves), "
        "restart from best with 4-8 random moves after a stall",
        "starts": STARTS,
        "max_cpu_seconds_per_k": MAX_CPU_SECONDS_PER_K,
        "improved_k": [r["K"] for r in results if r["status"] == "IMPROVED"],
        "results": results,
    }


def check_results(path: Path = RESULT_PATH) -> list[str]:
    """Re-check the recorded rows with the Python exact count only."""
    data = cast(dict[str, Any], json.loads(path.read_text(encoding="utf-8")))
    errors: list[str] = []
    if data.get("draw_data_used") is not False:
        errors.append("draw_data_used must be false")
    if data.get("helper_source_sha256") != pwf.source_stamp():
        errors.append("helper source hash differs from the recorded run")
    for row in cast(list[dict[str, Any]], data["results"]):
        k = int(row["K"])
        if float(row["cpu_seconds"]) > MAX_CPU_SECONDS_PER_K + 5:
            errors.append(f"K={k}: CPU budget exceeded")
        current = exact_losing_outcomes(pwf.current_layout(k))
        if row["status"] == "IMPROVED":
            layout = canonical([(tuple(t["zone1"]), int(t["zone2"])) for t in row["tickets"]])
            loss = exact_losing_outcomes(layout)
            if loss != int(row["new_losing_outcomes"]) or loss >= int(row["old_losing_outcomes"]):
                errors.append(f"K={k}: recorded layout loses {loss}")
            if layout_digest(layout) != row["layout_sha256"]:
                errors.append(f"K={k}: layout hash differs")
            if current > loss:
                errors.append(f"K={k}: selector does not serve the improved layout")
        else:
            if current != int(row["old_losing_outcomes"]):
                errors.append(
                    f"K={k}: stored layout loses {current}, recorded {row['old_losing_outcomes']}"
                )
            if int(row["best_found_losing_outcomes"]) < current:
                errors.append(f"K={k}: NO_IMPROVEMENT but search found fewer losing outcomes")
    return errors


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", type=Path, metavar="WORK_DIR", help="run (or resume) the search")
    parser.add_argument("--assemble", type=Path, metavar="WORK_DIR", help="write the result file")
    parser.add_argument("--check", action="store_true", help="re-check the recorded result file")
    args = parser.parse_args(argv)
    if args.check:
        errors = check_results()
        print("\n".join(errors) if errors else "OK")
        return 1 if errors else 0
    if args.run is not None:
        run_campaign(args.run)
        return 0
    if args.assemble is not None:
        data = json.loads(json.dumps(assemble(args.assemble)))
        RESULT_PATH.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(data["improved_k"]))
        return 0
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
