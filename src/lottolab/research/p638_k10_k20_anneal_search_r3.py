"""Power Lotto K=10..20 exact simulated annealing search (task PWS1, R3).

Pure combinatorial search with no draw history and no database access.
All evaluations count exact losing outcomes over all 8 * C(38, 6) = 22,085,448
legal draws: a ticket wins if it matches >= 3 first-zone numbers, or matches
>= 1 first-zone number and the second-zone number.

Results are best-known layouts found by simulated annealing, NEVER proven
optima. ``p638_k10_k20_anneal_search_r3.c`` performs exact incremental scoring
with a full recomputation check at the end of every round; every accepted final
layout is cross-checked by both ``exact_power_success`` and the C helper's
independent full recomputation.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any, Final, cast

from lottolab.application.layout_win_probability import layout_ceiling
from lottolab.application.other_lottery_layout_search import best_known_power
from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.application.power_lotto_searched_layouts_r2 import POWER_LAYOUTS_R2

type PowerTicket = tuple[tuple[int, ...], int]
type PowerLayout = tuple[PowerTicket, ...]

NUMBERS: Final = 38
PICK: Final = 6
ZONES: Final = 8
OUTCOMES: Final = 8 * math.comb(NUMBERS, PICK)
K_VALUES: Final = tuple(range(10, 21))
MIN_CPU_SECONDS_PER_K: Final = 1800.0
MIN_SEEDS_PER_K: Final = 3
MIN_RANDOM_BALANCED_STARTS: Final = 10
MIN_ZONE_ALLOCATIONS: Final = 3
MAX_LOAD_15M: Final = 20.0

REPO_ROOT = Path(__file__).resolve().parents[3]
SOURCE_PATH = Path(__file__).with_suffix(".c")
CERTIFICATE_PATH = (
    REPO_ROOT / "docs/research/matrix-native-results/p638-k10-k20-anneal-search-r3.json"
)
MODULE: Final = "lottolab.research.p638_k10_k20_anneal_search_r3"
CHECK_COMMAND: Final = f"PYTHONPATH=src python -m {MODULE} --check"

# Three distinct 8-zone ticket-count allocations (sorted descending, summing to K)
# compared for every K=10..20.
ZONE_ALLOCATIONS: Final[dict[int, tuple[tuple[int, ...], ...]]] = {
    10: (
        (2, 2, 1, 1, 1, 1, 1, 1),
        (3, 1, 1, 1, 1, 1, 1, 1),
        (2, 2, 2, 1, 1, 1, 1, 0),
    ),
    11: (
        (2, 2, 2, 1, 1, 1, 1, 1),
        (3, 2, 1, 1, 1, 1, 1, 1),
        (4, 1, 1, 1, 1, 1, 1, 1),
    ),
    12: (
        (2, 2, 2, 2, 1, 1, 1, 1),
        (3, 2, 2, 1, 1, 1, 1, 1),
        (3, 3, 1, 1, 1, 1, 1, 1),
    ),
    13: (
        (2, 2, 2, 2, 2, 1, 1, 1),
        (3, 2, 2, 2, 1, 1, 1, 1),
        (3, 3, 2, 1, 1, 1, 1, 1),
    ),
    14: (
        (2, 2, 2, 2, 2, 2, 1, 1),
        (3, 2, 2, 2, 2, 1, 1, 1),
        (3, 3, 2, 2, 1, 1, 1, 1),
    ),
    15: (
        (2, 2, 2, 2, 2, 2, 2, 1),
        (3, 2, 2, 2, 2, 2, 1, 1),
        (3, 3, 2, 2, 2, 1, 1, 1),
    ),
    16: (
        (2, 2, 2, 2, 2, 2, 2, 2),
        (3, 2, 2, 2, 2, 2, 2, 1),
        (3, 3, 2, 2, 2, 2, 1, 1),
    ),
    17: (
        (3, 2, 2, 2, 2, 2, 2, 2),
        (3, 3, 2, 2, 2, 2, 2, 1),
        (4, 2, 2, 2, 2, 2, 2, 1),
    ),
    18: (
        (3, 3, 2, 2, 2, 2, 2, 2),
        (3, 3, 3, 2, 2, 2, 2, 1),
        (4, 2, 2, 2, 2, 2, 2, 2),
    ),
    19: (
        (3, 3, 3, 2, 2, 2, 2, 2),
        (3, 3, 3, 3, 2, 2, 2, 1),
        (4, 3, 2, 2, 2, 2, 2, 2),
    ),
    20: (
        (3, 3, 3, 3, 2, 2, 2, 2),
        (3, 3, 3, 3, 3, 2, 2, 1),
        (4, 3, 3, 2, 2, 2, 2, 2),
    ),
}

# Seed plan per K (3 seeds x 620s = 1860 CPU s >= 1800 CPU s):
# Each seed runs:
#   4 random balanced starts on alloc0 (fixed, 25s each = 100s)
#   1 random balanced start on alloc1 (fixed, 40s)
#   1 random balanced start on alloc2 (fixed, 40s)
#   1 deep run (free, 440s)
SEED_BASE_IDS: Final = (1, 2, 3)
RAND_ALLOC0_COUNT: Final = 4
RAND_ALLOC0_SEC: Final = 25.0
ALLOC_ALT_SEC: Final = 40.0
DEEP_RUN_SEC: Final = 440.0


def canonical(layout: Sequence[PowerTicket]) -> PowerLayout:
    ordered = tuple(sorted((tuple(sorted(nums)), zone) for nums, zone in layout))
    if not ordered or len(set(ordered)) != len(ordered):
        raise ValueError("empty layout or duplicate tickets")
    for nums, zone in ordered:
        if (
            len(nums) != PICK
            or len(set(nums)) != PICK
            or any(type(n) is not int or not 1 <= n <= NUMBERS for n in nums)
        ):
            raise ValueError("zone1 must contain six distinct integers in 1..38")
        if type(zone) is not int or not 1 <= zone <= ZONES:
            raise ValueError("zone2 must be an integer in 1..8")
    return ordered


def layout_digest(layout: PowerLayout) -> str:
    payload = [{"zone1": list(nums), "zone2": zone} for nums, zone in canonical(layout)]
    normalized = json.loads(json.dumps(payload))
    encoded = json.dumps(normalized, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def zone_histogram(layout: PowerLayout) -> tuple[int, ...]:
    counts = Counter(zone for _, zone in layout)
    return tuple(sorted((counts.get(z, 0) for z in range(1, ZONES + 1)), reverse=True))


def exact_losing_outcomes(layout: PowerLayout) -> int:
    prob = exact_power_success(layout)
    num = prob * OUTCOMES
    if num.denominator != 1:
        raise ValueError(f"probability {prob} is not an integer multiple of 1/{OUTCOMES}")
    return OUTCOMES - int(num)


def format_layout_text(layout: PowerLayout) -> str:
    return "".join(f"{' '.join(str(n) for n in nums)} {zone}\n" for nums, zone in canonical(layout))


def parse_layout_text(text: str, k: int) -> PowerLayout:
    tickets: list[PowerTicket] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [int(tok) for tok in line.split()]
        if len(parts) != 7:
            raise ValueError(f"expected 7 integers per ticket line, got: {raw!r}")
        tickets.append((tuple(sorted(parts[:6])), parts[6]))
    if len(tickets) != k:
        raise ValueError(f"expected {k} tickets, got {len(tickets)}")
    return canonical(tickets)


def source_stamp() -> str:
    return hashlib.sha256(SOURCE_PATH.read_bytes()).hexdigest()


def compile_helper(directory: Path) -> Path:
    compiler = shutil.which("cc")
    if compiler is None:
        raise RuntimeError("a C compiler (cc) is required")
    binary = directory / "p638_k10_k20_anneal_r3"
    subprocess.run(
        [
            compiler,
            "-O3",
            "-std=c11",
            "-Wall",
            "-Wextra",
            "-o",
            str(binary),
            str(SOURCE_PATH),
            "-lm",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return binary


def verify_with_helper(binary: Path, layout: PowerLayout) -> int:
    norm = canonical(layout)
    with tempfile.NamedTemporaryFile("w", suffix=".txt", encoding="utf-8", delete=False) as fh:
        tmp = Path(fh.name)
        fh.write(format_layout_text(norm))
    try:
        done = subprocess.run(
            [str(binary), "verify", str(len(norm)), str(tmp)],
            check=True,
            capture_output=True,
            text=True,
        )
        return int(done.stdout.strip())
    finally:
        tmp.unlink(missing_ok=True)


def random_balanced_start(k: int, rng: random.Random, zone_hist: tuple[int, ...]) -> PowerLayout:
    """Create a legal random layout with balanced number frequencies and target zone histogram."""
    if sum(zone_hist) != k or len(zone_hist) != ZONES:
        raise ValueError(f"invalid zone_hist {zone_hist} for k={k}")
    total_slots = k * PICK
    base_freq, extra = divmod(total_slots, NUMBERS)
    for _attempt in range(200):
        # Build a shuffled pool where each number appears base_freq or base_freq+1 times.
        nums = list(range(1, NUMBERS + 1))
        rng.shuffle(nums)
        pool: list[int] = []
        for idx, n in enumerate(nums):
            pool.extend([n] * (base_freq + (1 if idx < extra else 0)))
        rng.shuffle(pool)
        tickets_main: list[list[int]] = [[] for _ in range(k)]
        ok = True
        for val in pool:
            choices = [
                i for i in range(k) if len(tickets_main[i]) < PICK and val not in tickets_main[i]
            ]
            if not choices:
                ok = False
                break
            min_len = min(len(tickets_main[i]) for i in choices)
            least = [i for i in choices if len(tickets_main[i]) == min_len]
            tickets_main[rng.choice(least)].append(val)
        if not ok:
            continue
        sorted_mains = [tuple(sorted(t)) for t in tickets_main]
        # Assign zones matching zone_hist, greedily minimizing overlap inside each zone.
        zone_slots: list[int] = []
        for z_idx, cnt in enumerate(zone_hist, start=1):
            zone_slots.extend([z_idx] * cnt)
        order = list(range(k))
        rng.shuffle(order)
        assigned: dict[int, int] = {}
        zone_sets: dict[int, set[int]] = {z: set() for z in range(1, ZONES + 1)}
        remaining = list(zone_slots)
        for ti in order:
            tset = set(sorted_mains[ti])
            unique_rem = sorted(set(remaining))
            best_z = min(
                unique_rem,
                key=lambda z: (len(tset & zone_sets[z]), rng.random()),
            )
            assigned[ti] = best_z
            zone_sets[best_z].update(tset)
            remaining.remove(best_z)
        layout = [(sorted_mains[i], assigned[i]) for i in range(k)]
        if len(set(layout)) == k:
            return canonical(layout)
    raise RuntimeError(f"failed to construct random balanced layout for k={k}")


_last_load_log_ts = 0.0


def _wait_for_load(progress_path: Path | None = None, lock: threading.Lock | None = None) -> None:
    global _last_load_log_ts
    while True:
        try:
            load15 = os.getloadavg()[2]
        except OSError:
            return
        if load15 <= MAX_LOAD_15M:
            return
        if progress_path is not None and lock is not None:
            now = time.monotonic()
            with lock:
                if now - _last_load_log_ts >= 300.0:
                    _last_load_log_ts = now
                    with progress_path.open("a", encoding="utf-8") as fh:
                        ts = time.strftime("%H:%M:%S")
                        fh.write(
                            f"- [{ts}] Waiting for load15={load15:.2f} <= {MAX_LOAD_15M:.1f}\n"
                        )
        time.sleep(30.0)


@dataclass(frozen=True)
class SubRunSpec:
    run_id: str
    k: int
    seed_group: int
    c_seed: int
    zone_mode: str
    target_hist: tuple[int, ...]
    budget_sec: float
    start_kind: str
    start_layout: PowerLayout


def _write_text_retry(path: Path, text: str, attempts: int = 20) -> None:
    if not path.exists():
        for idx in range(attempts):
            try:
                path.write_text(text, encoding="utf-8")
                return
            except PermissionError:
                if idx + 1 >= attempts:
                    raise
                time.sleep(0.05 * min(idx + 1, 5))
    for idx in range(attempts):
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{idx}.tmp")
        try:
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, path)
            return
        except PermissionError:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
            if idx + 1 >= attempts:
                raise
            time.sleep(0.05 * min(idx + 1, 5))


def _run_one(
    binary: Path,
    runs_dir: Path,
    spec: SubRunSpec,
    progress_path: Path | None = None,
    lock: threading.Lock | None = None,
    improv_lock: threading.Lock | None = None,
) -> dict[str, Any]:
    meta_path = runs_dir / f"{spec.run_id}.json"
    out_path = runs_dir / f"{spec.run_id}.txt"
    start_path = runs_dir / f"{spec.run_id}.start.txt"
    if meta_path.is_file() and out_path.is_file():
        cached = cast(dict[str, Any], json.loads(meta_path.read_text(encoding="utf-8")))
        if cached.get("round_recheck_mismatches") == 0 and cached.get(
            "final_full_loss"
        ) == cached.get("best_loss"):
            return cached

    _wait_for_load(progress_path, lock)
    _write_text_retry(start_path, format_layout_text(spec.start_layout))
    cmd = [
        "nice",
        "-n",
        "10",
        str(binary),
        "search",
        str(spec.k),
        str(start_path),
        f"{spec.budget_sec:.1f}",
        str(spec.c_seed),
        "-",
        spec.zone_mode,
    ]
    improv_path = runs_dir / f"k{spec.k}_improvements.jsonl"
    summary: dict[str, Any] | None = None
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None and proc.stderr is not None
    for line in proc.stdout:
        stripped = line.strip()
        if not stripped:
            continue
        parsed = cast(dict[str, Any], json.loads(stripped))
        if parsed.get("event") == "improvement":
            parsed["run_id"] = spec.run_id
            encoded = json.dumps(parsed, separators=(",", ":")) + "\n"
            if improv_lock is not None:
                with improv_lock, improv_path.open("a", encoding="utf-8") as fh:
                    fh.write(encoded)
            else:
                with improv_path.open("a", encoding="utf-8") as fh:
                    fh.write(encoded)
        else:
            summary = parsed
    stderr_text = proc.stderr.read()
    rc = proc.wait()
    if rc != 0:
        raise RuntimeError(f"command {cmd} failed with rc={rc}: {stderr_text}")
    if summary is None:
        raise RuntimeError(f"no final summary JSON from {spec.run_id}: {stderr_text}")
    if summary.get("round_recheck_mismatches", 1) != 0:
        raise RuntimeError(f"incremental mismatch in {spec.run_id}: {summary}")
    if summary.get("final_full_loss") != summary.get("best_loss"):
        raise RuntimeError(f"final loss mismatch in {spec.run_id}: {summary}")
    raw_tickets = summary.pop("tickets", None)
    if raw_tickets is None:
        raise RuntimeError(f"missing tickets in final summary for {spec.run_id}")
    best_layout = canonical(tuple((tuple(int(x) for x in t[0]), int(t[1])) for t in raw_tickets))
    content = (
        format_layout_text(best_layout)
        + f"# loss {summary['best_loss']} ev {summary['evaluations']} "
        + f"cpu {summary['cpu_seconds']:.2f} seed {summary['seed']} "
        + f"zone_mode {summary['zone_mode']} tag final\n"
    )
    _write_text_retry(out_path, content)
    summary["run_id"] = spec.run_id
    summary["seed_group"] = spec.seed_group
    summary["start_kind"] = spec.start_kind
    summary["target_hist"] = list(spec.target_hist)
    summary["final_hist"] = list(zone_histogram(best_layout))
    summary["budget_sec"] = spec.budget_sec
    summary["layout_sha256"] = layout_digest(best_layout)
    _write_text_retry(meta_path, json.dumps(summary, indent=2, ensure_ascii=False) + "\n")
    return summary


def _append_progress(progress_path: Path, lock: threading.Lock, line: str) -> None:
    with lock, progress_path.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def _load_pilot_seeds(path: Path) -> dict[int, PowerLayout]:
    data = cast(dict[str, Any], json.loads(path.read_text(encoding="utf-8")))
    power = cast(dict[str, Any], data.get("POWER_LOTTO", {}))
    result: dict[int, PowerLayout] = {}
    for k_str, entry in power.items():
        k = int(k_str)
        raw_tickets = cast(list[list[Any]], entry["tickets"])
        layout = canonical(tuple((tuple(int(x) for x in t[0]), int(t[1])) for t in raw_tickets))
        result[k] = layout
    return result


def _repo_baseline(k: int) -> PowerLayout:
    """Return the pre-R3 baseline layout (best_known_power / POWER_LAYOUTS_R2)."""
    known = best_known_power(k)
    r2 = POWER_LAYOUTS_R2.get(k)
    if r2 is not None and (known is None or r2[1] > known.probability):
        return canonical(r2[0])
    if known is None:
        raise LookupError(f"missing pre-R3 baseline for K={k}")
    return canonical(known.tickets)


def _best_layout_from_runs(
    runs_dir: Path, k: int, candidates: list[tuple[int, PowerLayout]]
) -> tuple[int, PowerLayout]:
    best_loss, best_layout = min(candidates, key=lambda item: item[0])
    for meta_path in sorted(runs_dir.glob(f"k{k}_*.json")):
        meta = cast(dict[str, Any], json.loads(meta_path.read_text(encoding="utf-8")))
        loss = int(meta["best_loss"])
        if loss < best_loss:
            out_path = meta_path.with_suffix(".txt")
            best_layout = parse_layout_text(out_path.read_text(encoding="utf-8"), k)
            best_loss = loss
    return best_loss, best_layout


def run_search_campaign(
    work_dir: Path,
    pilot_seeds_path: Path,
    workers: int,
    k_filter: Sequence[int] | None = None,
) -> int:
    if workers < 1 or workers > 3:
        raise ValueError("workers must be in 1..3")
    runs_dir = work_dir / "runs"
    bin_dir = work_dir / "bin"
    runs_dir.mkdir(parents=True, exist_ok=True)
    bin_dir.mkdir(parents=True, exist_ok=True)
    progress_path = work_dir / "progress.md"
    lock = threading.Lock()
    improv_lock = threading.Lock()

    binary = bin_dir / "p638_k10_k20_anneal_r3"
    stamp_file = bin_dir / "source.sha256"
    cur_stamp = source_stamp()
    if (
        not binary.is_file()
        or not stamp_file.is_file()
        or stamp_file.read_text(encoding="utf-8").strip() != cur_stamp
    ):
        binary = compile_helper(bin_dir)
        stamp_file.write_text(cur_stamp + "\n", encoding="utf-8")

    ks = list(k_filter) if k_filter else list(K_VALUES)
    pilots = _load_pilot_seeds(pilot_seeds_path)
    baselines: dict[int, PowerLayout] = {k: _repo_baseline(k) for k in ks}
    baseline_losses: dict[int, int] = {k: verify_with_helper(binary, baselines[k]) for k in ks}
    pilot_losses: dict[int, int] = {
        k: verify_with_helper(binary, pilots[k]) for k in ks if k in pilots
    }

    _append_progress(
        progress_path,
        lock,
        f"\n## Campaign started {time.strftime('%Y-%m-%d %H:%M:%S %z')} "
        f"(workers={workers}, ks={ks}, src_sha256={source_stamp()[:12]})",
    )

    for seed_group in SEED_BASE_IDS:
        _append_progress(
            progress_path,
            lock,
            f"\n### Seed group {seed_group} ({time.strftime('%H:%M:%S')})",
        )
        # Phase A: random balanced starts + alternative zone allocations (fixed zone mode).
        phase_a: list[SubRunSpec] = []
        for k in ks:
            alloc0, alloc1, alloc2 = ZONE_ALLOCATIONS[k]
            for idx in range(RAND_ALLOC0_COUNT):
                c_seed = k * 100_000 + seed_group * 1_000 + idx + 1
                rng = random.Random(c_seed)
                phase_a.append(
                    SubRunSpec(
                        run_id=f"k{k}_s{seed_group}_a0_r{idx + 1}",
                        k=k,
                        seed_group=seed_group,
                        c_seed=c_seed,
                        zone_mode="fixed",
                        target_hist=alloc0,
                        budget_sec=RAND_ALLOC0_SEC,
                        start_kind=f"random_balanced_alloc0_{idx + 1}",
                        start_layout=random_balanced_start(k, rng, alloc0),
                    )
                )
            for alt_idx, hist in ((1, alloc1), (2, alloc2)):
                c_seed = k * 100_000 + seed_group * 1_000 + 100 + alt_idx
                rng = random.Random(c_seed)
                phase_a.append(
                    SubRunSpec(
                        run_id=f"k{k}_s{seed_group}_a{alt_idx}",
                        k=k,
                        seed_group=seed_group,
                        c_seed=c_seed,
                        zone_mode="fixed",
                        target_hist=hist,
                        budget_sec=ALLOC_ALT_SEC,
                        start_kind=f"random_balanced_alloc{alt_idx}",
                        start_layout=random_balanced_start(k, rng, hist),
                    )
                )

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [
                pool.submit(_run_one, binary, runs_dir, spec, progress_path, lock, improv_lock)
                for spec in phase_a
            ]
            for fut in as_completed(futs):
                res = fut.result()
                _append_progress(
                    progress_path,
                    lock,
                    f"- {res['run_id']}: start={res['start_loss']} best={res['best_loss']} "
                    f"({100.0 - 100.0 * res['best_loss'] / OUTCOMES:.4f}%) ev={res['evaluations']} "
                    f"cpu={res['cpu_seconds']:.1f}s rounds={res['rounds']} "
                    f"hist={res['final_hist']}",
                )

        # Phase B: deep free-zone SA run per K (440 CPU s).
        phase_b: list[SubRunSpec] = []
        for k in ks:
            cands: list[tuple[int, PowerLayout]] = [(baseline_losses[k], baselines[k])]
            if k in pilots:
                cands.append((pilot_losses[k], pilots[k]))
            best_so_far_loss, best_so_far_layout = _best_layout_from_runs(runs_dir, k, cands)
            if seed_group == 1:
                start_kind, start_layout = "repo_baseline", baselines[k]
            elif seed_group == 2 and k in pilots:
                start_kind, start_layout = "pilot_seed", pilots[k]
            else:
                start_kind, start_layout = "best_so_far", best_so_far_layout
            c_seed = k * 100_000 + seed_group * 1_000 + 900
            phase_b.append(
                SubRunSpec(
                    run_id=f"k{k}_s{seed_group}_deep",
                    k=k,
                    seed_group=seed_group,
                    c_seed=c_seed,
                    zone_mode="free",
                    target_hist=zone_histogram(start_layout),
                    budget_sec=DEEP_RUN_SEC,
                    start_kind=start_kind,
                    start_layout=start_layout,
                )
            )
            _ = best_so_far_loss

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [
                pool.submit(_run_one, binary, runs_dir, spec, progress_path, lock, improv_lock)
                for spec in phase_b
            ]
            for fut in as_completed(futs):
                res = fut.result()
                base_l = baseline_losses[int(res["K"])]
                gain_pp = 100.0 * (base_l - int(res["best_loss"])) / OUTCOMES
                _append_progress(
                    progress_path,
                    lock,
                    f"- **{res['run_id']}** ({res['start_kind']}): start={res['start_loss']} "
                    f"best={res['best_loss']} ({100.0 - 100.0 * res['best_loss'] / OUTCOMES:.4f}%, "
                    f"vs_base={gain_pp:+.4f} pp) ev={res['evaluations']} "
                    f"cpu={res['cpu_seconds']:.1f}s rounds={res['rounds']} "
                    f"hist={res['final_hist']}",
                )

    _append_progress(
        progress_path,
        lock,
        f"\n## Campaign finished {time.strftime('%Y-%m-%d %H:%M:%S %z')}",
    )
    return 0


def assemble_certificate(work_dir: Path, pilot_seeds_path: Path | None = None) -> dict[str, Any]:
    runs_dir = work_dir / "runs"
    pilots = (
        _load_pilot_seeds(pilot_seeds_path)
        if pilot_seeds_path and pilot_seeds_path.is_file()
        else {}
    )
    results: list[dict[str, Any]] = []
    improved_ks: list[int] = []

    with tempfile.TemporaryDirectory() as tmp_dir:
        binary = compile_helper(Path(tmp_dir))
        stamp = source_stamp()

        for k in K_VALUES:
            base_layout = _repo_baseline(k)
            base_loss = exact_losing_outcomes(base_layout)
            c_base_loss = verify_with_helper(binary, base_layout)
            if base_loss != c_base_loss:
                raise RuntimeError(f"baseline mismatch for K={k}: py={base_loss} c={c_base_loss}")

            meta_files = sorted(runs_dir.glob(f"k{k}_*.json"))
            runs: list[dict[str, Any]] = []
            best_loss = base_loss
            best_layout = base_layout
            best_source = "baseline"
            if k in pilots:
                p_loss = exact_losing_outcomes(pilots[k])
                if p_loss < best_loss:
                    best_loss, best_layout, best_source = p_loss, pilots[k], "pilot_seed"

            total_cpu = 0.0
            total_evals = 0
            total_rounds = 0
            total_mismatches = 0
            seed_groups: set[int] = set()
            random_starts = 0
            zone_alloc_best: dict[tuple[int, ...], int] = {}

            for mp in meta_files:
                meta = cast(dict[str, Any], json.loads(mp.read_text(encoding="utf-8")))
                runs.append(meta)
                total_cpu += float(meta["cpu_seconds"])
                total_evals += int(meta["evaluations"])
                total_rounds += int(meta["rounds"])
                total_mismatches += int(meta["round_recheck_mismatches"])
                seed_groups.add(int(meta["seed_group"]))
                if str(meta["start_kind"]).startswith("random_balanced"):
                    random_starts += 1
                if meta["zone_mode"] == "fixed":
                    hist_key = tuple(int(x) for x in meta["target_hist"])
                    loss_val = int(meta["best_loss"])
                    if hist_key not in zone_alloc_best or loss_val < zone_alloc_best[hist_key]:
                        zone_alloc_best[hist_key] = loss_val

                if int(meta["best_loss"]) < best_loss:
                    cand_layout = parse_layout_text(
                        mp.with_suffix(".txt").read_text(encoding="utf-8"), k
                    )
                    cand_loss = exact_losing_outcomes(cand_layout)
                    if cand_loss != int(meta["best_loss"]):
                        raise RuntimeError(
                            f"run {meta['run_id']} best_loss mismatch: "
                            f"py={cand_loss} run={meta['best_loss']}"
                        )
                    best_loss = cand_loss
                    best_layout = cand_layout
                    best_source = str(meta["run_id"])

            # Cross-verify final best layout with BOTH Python and C full recomputation.
            py_loss = exact_losing_outcomes(best_layout)
            c_loss = verify_with_helper(binary, best_layout)
            if py_loss != c_loss or py_loss != best_loss:
                raise RuntimeError(
                    f"final mismatch K={k}: py={py_loss} c={c_loss} best={best_loss}"
                )

            prob = Fraction(OUTCOMES - best_loss, OUTCOMES)
            base_prob = Fraction(OUTCOMES - base_loss, OUTCOMES)
            ceiling, ceiling_kind = layout_ceiling("POWER_LOTTO", k)
            if ceiling is not None and prob > ceiling:
                raise RuntimeError(f"K={k} probability {prob} exceeds ceiling {ceiling}")
            if best_loss < base_loss:
                improved_ks.append(k)

            # Collect exact compact per-allocation comparison.
            alloc_summary = [
                {
                    "zone_counts_desc": list(hist),
                    "best_losing_outcomes": zone_alloc_best[hist],
                    "win_percent": round(100.0 * (OUTCOMES - zone_alloc_best[hist]) / OUTCOMES, 6),
                }
                for hist in ZONE_ALLOCATIONS[k]
                if hist in zone_alloc_best
            ]

            results.append(
                {
                    "K": k,
                    "status": "IMPROVED" if best_loss < base_loss else "NO_IMPROVEMENT",
                    "proven_optimal": False,
                    "best_source": best_source,
                    "baseline_losing_outcomes": base_loss,
                    "baseline_probability": f"{base_prob.numerator}/{base_prob.denominator}",
                    "losing_outcomes": best_loss,
                    "probability": f"{prob.numerator}/{prob.denominator}",
                    "win_percent": round(float(prob) * 100.0, 6),
                    "delta_losing_outcomes": base_loss - best_loss,
                    "gain_pp": round(float(prob - base_prob) * 100.0, 6),
                    "ceiling_probability": None
                    if ceiling is None
                    else f"{ceiling.numerator}/{ceiling.denominator}",
                    "ceiling_kind": ceiling_kind,
                    "gap_to_ceiling_pp": None
                    if ceiling is None
                    else round(float(ceiling - prob) * 100.0, 6),
                    "zone2_counts": [
                        sum(z == i for _, z in best_layout) for i in range(1, ZONES + 1)
                    ],
                    "zone2_counts_desc": list(zone_histogram(best_layout)),
                    "layout_sha256": layout_digest(best_layout),
                    "tickets": [{"zone1": list(nums), "zone2": zone} for nums, zone in best_layout],
                    "search": {
                        "draw_data_used_for_selection": False,
                        "total_cpu_seconds": round(total_cpu, 2),
                        "seed_groups": sorted(seed_groups),
                        "total_runs": len(runs),
                        "total_evaluations": total_evals,
                        "total_rounds": total_rounds,
                        "round_recheck_mismatches": total_mismatches,
                        "random_balanced_starts": random_starts,
                        "zone_allocations_compared": alloc_summary,
                        "runs": [
                            {
                                "run_id": r["run_id"],
                                "seed_group": r["seed_group"],
                                "seed": r["seed"],
                                "zone_mode": r["zone_mode"],
                                "start_kind": r["start_kind"],
                                "start_loss": r["start_loss"],
                                "best_loss": r["best_loss"],
                                "final_full_loss": r["final_full_loss"],
                                "evaluations": r["evaluations"],
                                "cpu_seconds": r["cpu_seconds"],
                                "rounds": r["rounds"],
                                "round_recheck_mismatches": r["round_recheck_mismatches"],
                            }
                            for r in runs
                        ],
                    },
                }
            )

    payload: dict[str, Any] = {
        "schema": "p638_k10_k20_anneal_search_r3",
        "lottery_type": "POWER_LOTTO",
        "event": "main >= 3 or (main >= 1 and zone2 matches) on any ticket",
        "outcomes": OUTCOMES,
        "claim": "best_known_not_proven_optimal",
        "draw_data_used": False,
        "helper_source": str(SOURCE_PATH.relative_to(REPO_ROOT)),
        "helper_source_sha256": stamp,
        "check_command": CHECK_COMMAND,
        "improved_k": improved_ks,
        "improved_count": len(improved_ks),
        "results": results,
    }
    return cast(dict[str, Any], json.loads(json.dumps(payload)))


def check_certificate(path: Path = CERTIFICATE_PATH) -> list[str]:
    stored = cast(dict[str, Any], json.loads(path.read_text(encoding="utf-8")))
    mismatches: list[str] = []
    if stored.get("helper_source_sha256") != source_stamp():
        mismatches.append("helper_source_sha256")
    if stored.get("draw_data_used") is not False:
        mismatches.append("draw_data_used")
    if stored.get("outcomes") != OUTCOMES:
        mismatches.append("outcomes")
    rows = cast(list[dict[str, Any]], stored.get("results", []))
    if [int(r["K"]) for r in rows] != list(K_VALUES):
        mismatches.append("K_VALUES")
        return mismatches

    with tempfile.TemporaryDirectory() as tmp_dir:
        binary = compile_helper(Path(tmp_dir))
        prev_prob = Fraction(0)
        for row in rows:
            k = int(row["K"])
            if row.get("proven_optimal") is not False:
                mismatches.append(f"K{k}:proven_optimal")
            raw_tickets = cast(list[dict[str, Any]], row["tickets"])
            layout = canonical(
                tuple((tuple(int(n) for n in t["zone1"]), int(t["zone2"])) for t in raw_tickets)
            )
            if len(layout) != k:
                mismatches.append(f"K{k}:len")
            if layout_digest(layout) != row["layout_sha256"]:
                mismatches.append(f"K{k}:layout_sha256")
            py_loss = exact_losing_outcomes(layout)
            c_loss = verify_with_helper(binary, layout)
            if py_loss != c_loss:
                mismatches.append(f"K{k}:py_vs_c({py_loss}!={c_loss})")
            if py_loss != int(row["losing_outcomes"]):
                mismatches.append(f"K{k}:losing_outcomes")
            prob = Fraction(OUTCOMES - py_loss, OUTCOMES)
            if prob != Fraction(str(row["probability"])):
                mismatches.append(f"K{k}:probability")
            if prob <= prev_prob:
                mismatches.append(f"K{k}:monotonic")
            prev_prob = prob
            base_prob = Fraction(str(row["baseline_probability"]))
            if prob < base_prob:
                mismatches.append(f"K{k}:regressed_vs_baseline")
            ceiling, _ = layout_ceiling("POWER_LOTTO", k)
            if ceiling is not None and prob > ceiling:
                mismatches.append(f"K{k}:exceeds_ceiling")
            search = cast(dict[str, Any], row["search"])
            if search.get("round_recheck_mismatches") != 0:
                mismatches.append(f"K{k}:round_recheck_mismatches")
            if float(search.get("total_cpu_seconds", 0.0)) < MIN_CPU_SECONDS_PER_K:
                mismatches.append(f"K{k}:cpu_seconds")
            if len(cast(list[Any], search.get("seed_groups", []))) < MIN_SEEDS_PER_K:
                mismatches.append(f"K{k}:seed_groups")
            if int(search.get("random_balanced_starts", 0)) < MIN_RANDOM_BALANCED_STARTS:
                mismatches.append(f"K{k}:random_balanced_starts")
            if (
                len(cast(list[Any], search.get("zone_allocations_compared", [])))
                < MIN_ZONE_ALLOCATIONS
            ):
                mismatches.append(f"K{k}:zone_allocations_compared")
    return mismatches


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--check", action="store_true", help="recompute and verify the R3 certificate"
    )
    mode.add_argument("--run", action="store_true", help="run the resumable K=10..20 SA campaign")
    mode.add_argument(
        "--assemble", action="store_true", help="assemble certificate JSON from --work"
    )
    parser.add_argument("--work", type=Path, help="working directory for runs and progress.md")
    parser.add_argument(
        "--pilot-seeds", type=Path, help="optional JSON with POWER_LOTTO pilot seeds"
    )
    parser.add_argument("--workers", type=int, default=3, help="max concurrent C processes (1..3)")
    parser.add_argument("--k", type=int, nargs="*", help="optional subset of K values for --run")
    args = parser.parse_args(argv)

    if args.check:
        mismatches = check_certificate()
        if mismatches:
            for item in mismatches:
                print(f"mismatch: {item}")
            return 1
        print(f"OK: {CERTIFICATE_PATH.relative_to(REPO_ROOT)} verified (Python exact == C full)")
        return 0

    if args.run:
        if args.work is None or args.pilot_seeds is None:
            parser.error("--run requires --work and --pilot-seeds")
        return run_search_campaign(args.work, args.pilot_seeds, args.workers, args.k)

    if args.work is None:
        parser.error("--assemble requires --work")
    payload = assemble_certificate(args.work, args.pilot_seeds)
    CERTIFICATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    CERTIFICATE_PATH.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(f"wrote {CERTIFICATE_PATH.relative_to(REPO_ROOT)} (improved={payload['improved_k']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
