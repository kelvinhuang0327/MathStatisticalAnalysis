"""Run exact incremental Big Lotto layout searches without draw data."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any, cast

from lottolab.application.biglotto_layout_catalog import (
    OFFICIAL_ANY_PRIZE,
    exact_win_probability,
)
from lottolab.application.biglotto_searched_layouts_r3 import current_best_big_lotto
from lottolab.application.biglotto_searched_layouts_r4 import (
    current_best_big_lotto as current_best_big_lotto_r4,
)
from lottolab.application.layout_win_probability import layout_ceiling

type Ticket = tuple[int, ...]
type Layout = tuple[Ticket, ...]

TOTAL_7_SETS = 85_900_584
OFFICIAL_OUTCOME_MULTIPLIER = 7
SEARCH_METHODS = ("single", "exchange")
COMPARISON_COUNTS = (33, 38, 44)
SOURCE_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BINARY_NAME = "biglotto-exact-search"


@dataclass(frozen=True, slots=True)
class CandidateStart:
    source: str
    tickets: Layout
    losing_sets: int


@dataclass(frozen=True, slots=True)
class RunSummary:
    run_id: str
    ticket_count: int
    start_losing_sets: int
    best_losing_sets: int
    cpu_seconds: float
    method: str
    status: str


def _roundtrip_json(value: object) -> object:
    return json.loads(json.dumps(value))


def _read_json(path: Path) -> object:
    return _roundtrip_json(json.loads(path.read_text(encoding="utf-8")))


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    cleaned = _roundtrip_json(value)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(cleaned, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(path)


def _normalize_layout(value: object, ticket_count: int) -> Layout:
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"expected exactly {ticket_count} tickets")
    raw_tickets = cast(list[object] | tuple[object, ...], value)
    if len(raw_tickets) != ticket_count:
        raise ValueError(f"expected exactly {ticket_count} tickets")
    tickets: list[Ticket] = []
    for index, raw_ticket in enumerate(raw_tickets, start=1):
        if not isinstance(raw_ticket, (list, tuple)):
            raise ValueError(f"ticket {index} must contain exactly 6 numbers")
        raw_numbers = cast(list[object] | tuple[object, ...], raw_ticket)
        if len(raw_numbers) != 6:
            raise ValueError(f"ticket {index} must contain exactly 6 numbers")
        numbers: list[int] = []
        for number in raw_numbers:
            if type(number) is not int:
                raise ValueError(f"ticket {index} contains a non-integer number")
            if not 1 <= number <= 49:
                raise ValueError(f"ticket {index} contains a number outside 1..49")
            numbers.append(number)
        ticket = tuple(sorted(numbers))
        if len(set(ticket)) != 6:
            raise ValueError(f"ticket {index} contains duplicate numbers")
        tickets.append(ticket)
    if len(set(tickets)) != ticket_count:
        raise ValueError("portfolio contains duplicate tickets")
    return tuple(sorted(tickets))


def _ticket_count_from_probability(tickets: Layout) -> int:
    probability = exact_win_probability(tickets, OFFICIAL_ANY_PRIZE)
    losing = TOTAL_7_SETS * (1 - probability)
    if losing.denominator != 1:
        raise ValueError("exact probability did not map to an integer seven-number set count")
    return int(losing)


def _baseline_losing_sets(ticket_count: int) -> int:
    baseline = current_best_big_lotto(ticket_count)
    if baseline is None:
        raise ValueError(f"K{ticket_count} has no R3 baseline layout")
    probability = _ticket_count_from_probability(baseline.tickets)
    if not 0 <= probability <= TOTAL_7_SETS:
        raise ValueError(f"K{ticket_count} has an invalid R3 losing-set count")
    return probability


def load_seed_payload(path: Path) -> dict[str, Any]:
    payload = _read_json(path)
    if not isinstance(payload, dict):
        raise ValueError(f"seed file has no seeds mapping: {path}")
    typed_payload = cast(dict[str, Any], payload)
    if not isinstance(typed_payload.get("seeds"), dict):
        raise ValueError(f"seed file has no seeds mapping: {path}")
    typed_payload["seeds"] = cast(dict[str, Any], typed_payload["seeds"])
    if (
        typed_payload.get("lottery") != "BIG_LOTTO"
        or typed_payload.get("total_7_sets") != TOTAL_7_SETS
    ):
        raise ValueError("seed file is not for the expected Big Lotto seven-set universe")
    return typed_payload


def _current_layout(ticket_count: int) -> Layout | None:
    current = current_best_big_lotto(ticket_count)
    if current is None:
        return None
    return _normalize_layout(current.tickets, ticket_count)


def candidate_starts(ticket_count: int, seed_payload: dict[str, Any]) -> tuple[CandidateStart, ...]:
    """Score the seed, current layout, and both available adjacent-count starts."""
    if not 21 <= ticket_count <= 54:
        raise ValueError("search count must be in 21..54")
    expected_baseline = _baseline_losing_sets(ticket_count)
    starts: dict[Layout, CandidateStart] = {}

    def add(source: str, raw_tickets: object) -> None:
        tickets = _normalize_layout(raw_tickets, ticket_count)
        losing_sets = _ticket_count_from_probability(tickets)
        previous = starts.get(tickets)
        if previous is None or losing_sets < previous.losing_sets:
            starts[tickets] = CandidateStart(source, tickets, losing_sets)

    current = _current_layout(ticket_count)
    if current is None:
        raise ValueError(f"no current Big Lotto layout is available for K{ticket_count}")
    current_losing = _ticket_count_from_probability(current)
    if current_losing != expected_baseline:
        raise ValueError(
            f"K{ticket_count}: current layout has {current_losing} losing sets, "
            f"table has {expected_baseline}"
        )
    add("current_layout", current)

    seed_row = seed_payload["seeds"].get(str(ticket_count))
    if seed_row is not None:
        if not isinstance(seed_row, dict):
            raise ValueError(f"K{ticket_count} seed record is not an object")
        typed_seed_row = cast(dict[str, Any], seed_row)
        seed_tickets = _normalize_layout(typed_seed_row.get("tickets"), ticket_count)
        seed_losing = _ticket_count_from_probability(seed_tickets)
        if seed_losing != typed_seed_row.get("losing_after"):
            raise ValueError(f"K{ticket_count} seed score disagrees with exact repo scoring")
        add("seed_file", seed_tickets)

    previous = _current_layout(ticket_count - 1)
    if previous is not None:
        append_ticket = next(ticket for ticket in current if ticket not in previous)
        add("previous_count_plus_one", (*previous, append_ticket))

    following = _current_layout(ticket_count + 1)
    if following is not None:
        add("following_count_minus_one", following[:-1])

    return tuple(sorted(starts.values(), key=lambda item: (item.losing_sets, item.source)))


def _seed_numbers(raw_seed: object) -> int:
    if type(raw_seed) is not int or raw_seed < 0:
        raise ValueError("seed must be a non-negative integer")
    return raw_seed


def _compile_binary(output_dir: Path) -> Path:
    source = SOURCE_ROOT / "tools" / "biglotto_exact_layout_search.c"
    binary = output_dir / DEFAULT_BINARY_NAME
    output_dir.mkdir(parents=True, exist_ok=True)
    if not binary.exists() or binary.stat().st_mtime_ns < source.stat().st_mtime_ns:
        subprocess.run(
            [
                "clang",
                "-O3",
                "-mcpu=native",
                "-Wall",
                "-Wextra",
                "-Werror",
                "-o",
                str(binary),
                str(source),
                "-lm",
            ],
            check=True,
        )
    return binary


def _flatten(tickets: Layout) -> list[str]:
    return [str(number) for ticket in tickets for number in ticket]


def _parse_fields(line: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for token in line.split():
        if "=" in token:
            key, value = token.split("=", maxsplit=1)
            fields[key] = value
    return fields


def _parse_ticket_line(line: str, ticket_count: int) -> tuple[dict[str, str], Layout]:
    fields = _parse_fields(line)
    match = re.search(r"(?:^|\s)tickets=(.*)$", line)
    if match is None:
        raise ValueError(f"search event has no ticket payload: {line}")
    raw_numbers = [int(value) for value in match.group(1).split()]
    if len(raw_numbers) != 6 * ticket_count:
        raise ValueError(f"K{ticket_count} event contains the wrong number of ticket values")
    rows = [raw_numbers[index : index + 6] for index in range(0, len(raw_numbers), 6)]
    return fields, _normalize_layout(rows, ticket_count)


class RunStore:
    def __init__(self, output_dir: Path) -> None:
        self.output_dir = output_dir
        self.state_path = output_dir / "search-state.json"
        self.best_dir = output_dir / "best"
        self.best_dir.mkdir(parents=True, exist_ok=True)
        if self.state_path.exists():
            payload = _read_json(self.state_path)
            if not isinstance(payload, dict):
                raise ValueError("search state is not a JSON object")
            self.state: dict[str, Any] = cast(dict[str, Any], payload)
        else:
            self.state = {"schema": 1, "runs": {}, "continuation": {}}
        if not isinstance(self.state.get("runs"), dict):
            raise ValueError("search state has no runs mapping")
        if not isinstance(self.state.get("continuation"), dict):
            raise ValueError("search state has no continuation mapping")

    def save(self) -> None:
        _write_json(self.state_path, self.state)

    def best_path(self, ticket_count: int) -> Path:
        return self.best_dir / f"k{ticket_count}.json"

    def read_best(self, ticket_count: int) -> dict[str, Any] | None:
        path = self.best_path(ticket_count)
        if not path.exists():
            return None
        payload = _read_json(path)
        if not isinstance(payload, dict):
            raise ValueError(f"best K{ticket_count} checkpoint is not an object")
        return cast(dict[str, Any], payload)

    def save_best(
        self,
        ticket_count: int,
        tickets: Layout,
        losing_sets: int,
        baseline: int,
        source: str,
        cpu_seconds: float,
        seed: int,
        method: str,
        run_id: str,
    ) -> bool:
        if losing_sets >= baseline:
            return False
        prior = self.read_best(ticket_count)
        if prior is not None and int(prior["losing_sets"]) <= losing_sets:
            return False
        verified = _ticket_count_from_probability(tickets)
        if verified != losing_sets:
            raise ValueError(
                f"C/repo score mismatch for K{ticket_count}: C={losing_sets}, repo={verified}"
            )
        payload = {
            "ticket_count": ticket_count,
            "baseline_losing_sets": baseline,
            "losing_sets": losing_sets,
            "official_outcomes": (TOTAL_7_SETS - losing_sets) * OFFICIAL_OUTCOME_MULTIPLIER,
            "gain_percentage_points": 100.0 * (baseline - losing_sets) / TOTAL_7_SETS,
            "cpu_seconds": cpu_seconds,
            "seed": seed,
            "method": method,
            "source": source,
            "run_id": run_id,
            "tickets": [list(ticket) for ticket in tickets],
        }
        _write_json(self.best_path(ticket_count), payload)
        return True


def _append_progress(output_dir: Path, line: str) -> None:
    progress = output_dir / "progress.md"
    progress.parent.mkdir(parents=True, exist_ok=True)
    with progress.open("a", encoding="utf-8") as stream:
        stream.write(f"- {time.strftime('%Y-%m-%d %H:%M:%S')}: {line}\n")


def _process_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _summary_from_state(run_id: str, entry: dict[str, Any]) -> RunSummary:
    return RunSummary(
        run_id=run_id,
        ticket_count=int(entry["ticket_count"]),
        start_losing_sets=int(entry["start_losing_sets"]),
        best_losing_sets=int(entry["best_losing_sets"]),
        cpu_seconds=float(entry.get("cpu_seconds", 0.0)),
        method=str(entry["method"]),
        status=str(entry["status"]),
    )


def run_search(
    *,
    store: RunStore,
    run_id: str,
    ticket_count: int,
    start_tickets: Layout,
    cpu_seconds: float,
    seed: int,
    method: str,
    hot_temperature: float = 2000.0,
    cold_temperature: float = 80.0,
) -> RunSummary:
    if method not in ("single", "exchange", "mixed"):
        raise ValueError(f"unsupported search method: {method}")
    if cpu_seconds <= 0:
        raise ValueError("CPU budget must be positive")
    baseline = _baseline_losing_sets(ticket_count)
    start_tickets = _normalize_layout(start_tickets, ticket_count)
    start_losing = _ticket_count_from_probability(start_tickets)
    runs = cast(dict[str, Any], store.state["runs"])
    previous = runs.get(run_id)
    if isinstance(previous, dict):
        previous_run = cast(dict[str, Any], previous)
        if previous_run.get("status") == "completed":
            return _summary_from_state(run_id, previous_run)

    prior_cpu = 0.0
    if isinstance(previous, dict):
        previous_run = cast(dict[str, Any], previous)
        if previous_run.get("status") == "running":
            pid = previous_run.get("pid")
            if type(pid) is int and _process_exists(pid):
                raise RuntimeError(f"run {run_id} is already active as PID {pid}")
        prior_cpu = float(previous_run.get("cpu_seconds", 0.0))
        checkpoint = store.read_best(ticket_count)
        if checkpoint is not None and int(checkpoint["losing_sets"]) < start_losing:
            start_tickets = _normalize_layout(checkpoint["tickets"], ticket_count)
            start_losing = int(checkpoint["losing_sets"])
    remaining = max(0.01, cpu_seconds - prior_cpu)
    binary = _compile_binary(store.output_dir)
    args = [
        "nice",
        "-n",
        "15",
        str(binary),
        "search",
        str(ticket_count),
        f"{remaining:.6f}",
        str(_seed_numbers(seed)),
        f"{hot_temperature:.6f}",
        f"{cold_temperature:.6f}",
        method,
        *_flatten(start_tickets),
    ]
    entry: dict[str, Any] = {
        "ticket_count": ticket_count,
        "method": method,
        "status": "running",
        "budget_cpu_seconds": cpu_seconds,
        "cpu_seconds": prior_cpu,
        "pid": None,
        "seed": seed,
        "start_losing_sets": start_losing,
        "best_losing_sets": start_losing,
        "updated_at": time.time(),
    }
    runs[run_id] = entry
    store.save()
    _append_progress(store.output_dir, f"started {run_id}, remaining CPU budget {remaining:.1f}s")

    process = subprocess.Popen(
        args,
        cwd=SOURCE_ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    entry["pid"] = process.pid
    store.save()
    run_best = start_losing
    final_cpu = 0.0
    if process.stdout is None:
        process.kill()
        raise RuntimeError("failed to read C search output")
    for line in process.stdout:
        print(line, end="", flush=True)
        if line.startswith("HEARTBEAT "):
            fields = _parse_fields(line)
            final_cpu = float(fields.get("cpu", "0"))
            entry["cpu_seconds"] = prior_cpu + final_cpu
            entry["best_losing_sets"] = min(run_best, int(fields.get("best", run_best)))
            entry["updated_at"] = time.time()
            store.save()
            continue
        if not (line.startswith("IMPROVE ") or line.startswith("BEST ")):
            if line.startswith("FINAL "):
                fields = _parse_fields(line)
                final_cpu = float(fields.get("cpu", "0"))
                entry["cpu_seconds"] = prior_cpu + final_cpu
                entry["updated_at"] = time.time()
                store.save()
            continue
        fields, found_tickets = _parse_ticket_line(line, ticket_count)
        losing_sets = int(fields["losing"])
        event_cpu = float(fields["cpu"])
        run_best = min(run_best, losing_sets)
        entry["best_losing_sets"] = min(int(entry["best_losing_sets"]), losing_sets)
        entry["cpu_seconds"] = prior_cpu + event_cpu
        entry["updated_at"] = time.time()
        store.save()
        if store.save_best(
            ticket_count,
            found_tickets,
            losing_sets,
            baseline,
            f"search_{method}",
            prior_cpu + event_cpu,
            seed,
            method,
            run_id,
        ):
            _append_progress(
                store.output_dir,
                f"K{ticket_count} improved to {losing_sets} losing sets "
                f"at {prior_cpu + event_cpu:.1f} CPU seconds",
            )
    return_code = process.wait()
    if return_code != 0:
        entry["status"] = "failed"
        entry["pid"] = None
        entry["return_code"] = return_code
        entry["cpu_seconds"] = prior_cpu + final_cpu
        store.save()
        raise RuntimeError(f"C search {run_id} exited with code {return_code}")
    entry["status"] = "completed"
    entry["pid"] = None
    entry["cpu_seconds"] = prior_cpu + final_cpu
    entry["best_losing_sets"] = run_best
    entry["updated_at"] = time.time()
    store.save()
    _append_progress(
        store.output_dir,
        f"completed {run_id}, CPU {prior_cpu + final_cpu:.1f}s, best {run_best} losing sets",
    )
    return _summary_from_state(run_id, entry)


def _best_start(store: RunStore, starts: tuple[CandidateStart, ...], ticket_count: int) -> Layout:
    baseline = _baseline_losing_sets(ticket_count)
    for item in starts:
        if store.save_best(
            ticket_count,
            item.tickets,
            item.losing_sets,
            baseline,
            item.source,
            0.0,
            0,
            item.source,
            "starting_layouts",
        ):
            _append_progress(
                store.output_dir,
                f"K{ticket_count} start set improved to {item.losing_sets} "
                f"losing sets from {item.source}",
            )
    checkpoint = store.read_best(ticket_count)
    if checkpoint is not None and int(checkpoint["losing_sets"]) < starts[0].losing_sets:
        return _normalize_layout(checkpoint["tickets"], ticket_count)
    return starts[0].tickets


def run_self_check(
    seed_file: Path,
    output_dir: Path,
    ticket_count: int = 33,
    steps: int = 2000,
    seed: int = 20261226,
    inject_delta_error: bool = False,
) -> int:
    payload = load_seed_payload(seed_file)
    starts = candidate_starts(ticket_count, payload)
    chosen = starts[0]
    binary = _compile_binary(output_dir)
    args = [
        "nice",
        "-n",
        "15",
        str(binary),
        "self-check",
        str(ticket_count),
        str(_seed_numbers(seed)),
        str(steps),
        *_flatten(chosen.tickets),
    ]
    if inject_delta_error:
        args.append("--inject-delta-error")
    result = subprocess.run(args, cwd=SOURCE_ROOT, text=True, capture_output=True, check=False)
    print(result.stdout, end="")
    print(result.stderr, end="", file=sys.stderr)
    if inject_delta_error:
        if result.returncode == 0:
            raise RuntimeError("self-check passed after the deliberate delta error")
        print("EXPECTED_FAILURE: injected delta error was detected")
        return 0
    if result.returncode != 0:
        return result.returncode
    if "SELF_CHECK_PASS" not in result.stdout or "diff=0" not in result.stdout:
        raise RuntimeError("self-check did not report a zero difference")
    return 0


def _run_comparison(output_dir: Path, seed_file: Path, seconds: float) -> str:
    payload = load_seed_payload(seed_file)
    store = RunStore(output_dir)
    method_totals: dict[str, int] = {method: 0 for method in SEARCH_METHODS}
    comparison_rows: list[dict[str, object]] = []
    for ticket_count in COMPARISON_COUNTS:
        starts = candidate_starts(ticket_count, payload)
        start = _best_start(store, starts, ticket_count)
        for method in SEARCH_METHODS:
            run_id = f"compare-k{ticket_count}-{method}"
            summary = run_search(
                store=store,
                run_id=run_id,
                ticket_count=ticket_count,
                start_tickets=start,
                cpu_seconds=seconds,
                seed=20261226 + ticket_count,
                method=method,
            )
            gain = max(0, summary.start_losing_sets - summary.best_losing_sets)
            method_totals[method] += gain
            comparison_rows.append(
                {
                    "ticket_count": ticket_count,
                    "method": method,
                    "cpu_seconds": summary.cpu_seconds,
                    "start_losing_sets": summary.start_losing_sets,
                    "best_losing_sets": summary.best_losing_sets,
                    "gain_percentage_points": 100.0 * gain / TOTAL_7_SETS,
                    "seed": 20261226 + ticket_count,
                }
            )
    selected = max(SEARCH_METHODS, key=lambda method: (method_totals[method], method == "single"))
    comparison = {
        "comparison_cpu_seconds_per_run": seconds,
        "methods": list(SEARCH_METHODS),
        "counts": list(COMPARISON_COUNTS),
        "rows": comparison_rows,
        "total_losing_sets_reduced": method_totals,
        "selected_method": selected,
        "selection_basis": (
            "sum of exact losing-set reductions across K33, K38, K44 "
            "at equal CPU budgets"
        ),
    }
    _write_json(output_dir / "method-comparison.json", comparison)
    _append_progress(output_dir, f"selected {selected} search method from the 3-count comparison")
    print(f"SELECTED_METHOD={selected}")
    return selected


def _selected_method(output_dir: Path) -> str:
    path = output_dir / "method-comparison.json"
    if not path.exists():
        raise ValueError("run the 33/38/44 method comparison first")
    payload = _read_json(path)
    if not isinstance(payload, dict):
        raise ValueError("method comparison file is invalid")
    typed_payload = cast(dict[str, Any], payload)
    if typed_payload.get("selected_method") not in SEARCH_METHODS:
        raise ValueError("method comparison file is invalid")
    return str(typed_payload["selected_method"])


def run_first_round(
    output_dir: Path,
    seed_file: Path,
    seconds_per_count: float = 300.0,
    first_count: int = 21,
    last_count: int = 54,
) -> None:
    payload = load_seed_payload(seed_file)
    store = RunStore(output_dir)
    method = _selected_method(output_dir)
    for ticket_count in range(first_count, last_count + 1):
        starts = candidate_starts(ticket_count, payload)
        start_records = cast(dict[str, Any], store.state.setdefault("starts", {}))
        start_records[str(ticket_count)] = [
            {"source": item.source, "losing_sets": item.losing_sets}
            for item in starts
        ]
        store.save()
        start = _best_start(store, starts, ticket_count)
        summary = run_search(
            store=store,
            run_id=f"first-k{ticket_count}",
            ticket_count=ticket_count,
            start_tickets=start,
            cpu_seconds=seconds_per_count,
            seed=26122600 + ticket_count,
            method=method,
        )
        print(
            f"FIRST_ROUND K{ticket_count}: {summary.start_losing_sets} -> "
            f"{summary.best_losing_sets}, CPU={summary.cpu_seconds:.1f}s, {summary.status}",
            flush=True,
        )


def run_continuation(
    output_dir: Path,
    seconds_per_round: float = 300.0,
    max_cpu_per_count: float = 1800.0,
    small_gain_threshold_pp: float = 0.003,
) -> None:
    store = RunStore(output_dir)
    method = _selected_method(output_dir)
    comparison_cpu_by_count: dict[int, float] = {}
    comparison_path = output_dir / "method-comparison.json"
    if comparison_path.exists():
        comparison_payload = _read_json(comparison_path)
        if not isinstance(comparison_payload, dict):
            raise ValueError("method comparison file is invalid")
        comparison = cast(dict[str, Any], comparison_payload)
        rows = comparison.get("rows")
        if not isinstance(rows, list):
            raise ValueError("method comparison file has no run rows")
        for raw_row in cast(list[object], rows):
            if not isinstance(raw_row, dict):
                raise ValueError("method comparison contains an invalid row")
            row = cast(dict[str, Any], raw_row)
            count = row.get("ticket_count")
            seconds = row.get("cpu_seconds")
            if type(count) is not int or not isinstance(seconds, (int, float)):
                raise ValueError("method comparison row is missing count or CPU seconds")
            comparison_cpu_by_count[count] = comparison_cpu_by_count.get(
                count, 0.0
            ) + float(seconds)
    for ticket_count in range(21, 55):
        best = store.read_best(ticket_count)
        if best is None:
            continue
        continuation = cast(dict[str, Any], store.state["continuation"])
        record = continuation.setdefault(str(ticket_count), {"consecutive_small": 0})
        if record.get("stopped"):
            continue
        runs = cast(dict[str, Any], store.state["runs"])
        first = runs.get(f"first-k{ticket_count}")
        if not isinstance(first, dict):
            continue
        first_run = cast(dict[str, Any], first)
        if first_run.get("status") != "completed":
            continue
        # The comparison runs count toward the per-count 1,800 CPU second cap.
        used_cpu = float(first_run.get("cpu_seconds", 0.0)) + comparison_cpu_by_count.get(
            ticket_count, 0.0
        )
        for round_number in range(1, 6):
            run_id = f"extra-k{ticket_count}-round{round_number}"
            existing = runs.get(run_id)
            existing_run = (
                cast(dict[str, Any], existing) if isinstance(existing, dict) else {}
            )
            if existing_run.get("status") == "completed":
                summary = _summary_from_state(run_id, existing_run)
                before = int(
                    existing_run.get("round_start_losing_sets", summary.start_losing_sets)
                )
                after = summary.best_losing_sets
                gain_pp = 100.0 * max(0, before - after) / TOTAL_7_SETS
                used_cpu += float(existing_run.get("cpu_seconds", 0.0))
            else:
                current = store.read_best(ticket_count)
                if current is None:
                    break
                before = int(current["losing_sets"])
                budget = min(seconds_per_round, max_cpu_per_count - used_cpu)
                if budget <= 0:
                    record["stopped"] = "maximum_cpu_budget"
                    store.save()
                    break
                summary = run_search(
                    store=store,
                    run_id=run_id,
                    ticket_count=ticket_count,
                    start_tickets=_normalize_layout(current["tickets"], ticket_count),
                    cpu_seconds=budget,
                    seed=27122600 + ticket_count * 10 + round_number,
                    method=method,
                )
                after = summary.best_losing_sets
                gain_pp = 100.0 * max(0, before - after) / TOTAL_7_SETS
                store.state["runs"][run_id]["round_start_losing_sets"] = before
                used_cpu += summary.cpu_seconds
                store.save()
            if gain_pp < small_gain_threshold_pp:
                record["consecutive_small"] = int(record.get("consecutive_small", 0)) + 1
            else:
                record["consecutive_small"] = 0
            record["last_gain_percentage_points"] = gain_pp
            record["cpu_seconds"] = used_cpu
            if int(record["consecutive_small"]) >= 2:
                record["stopped"] = "two_consecutive_gains_below_threshold"
            elif used_cpu >= max_cpu_per_count:
                record["stopped"] = "maximum_cpu_budget"
            store.save()
            print(
                f"CONTINUE K{ticket_count} round={round_number} gain={gain_pp:.6f}pp "
                f"CPU={used_cpu:.1f}s",
                flush=True,
            )
            if record.get("stopped"):
                break


def print_status(output_dir: Path) -> None:
    store = RunStore(output_dir)
    for ticket_count in range(21, 55):
        baseline = _baseline_losing_sets(ticket_count)
        best = store.read_best(ticket_count)
        if best is None:
            print(f"K{ticket_count}: baseline_losing={baseline} improved=no")
            continue
        loss = int(best["losing_sets"])
        print(
            f"K{ticket_count}: baseline_losing={baseline} best_losing={loss} "
            f"gain_pp={100.0 * (baseline - loss) / TOTAL_7_SETS:.6f}"
        )


def verify_final_layouts(output_dir: Path) -> dict[str, Any]:
    """Cross-check every final count with the repository API and C full recount."""
    store = RunStore(output_dir)
    binary = _compile_binary(output_dir)
    report: dict[str, Any] = {
        "schema_version": 1,
        "lottery": "BIG_LOTTO",
        "total_7_sets": TOTAL_7_SETS,
        "draw_data_read": False,
        "database_opened": False,
        "comparisons": {},
    }
    comparisons = cast(dict[str, Any], report["comparisons"])
    previous_probability = 0
    for ticket_count in range(21, 55):
        saved = store.read_best(ticket_count)
        if saved is None:
            current = current_best_big_lotto_r4(ticket_count)
            if current is None:
                raise ValueError(f"no final layout exists for K{ticket_count}")
            tickets = _normalize_layout(current.tickets, ticket_count)
        else:
            tickets = _normalize_layout(saved["tickets"], ticket_count)
        repo_losing = _ticket_count_from_probability(tickets)
        command = [
            "nice",
            "-n",
            "15",
            str(binary),
            "self-check",
            str(ticket_count),
            str(26122700 + ticket_count),
            "1",
            *_flatten(tickets),
        ]
        c_result = subprocess.run(
            command,
            cwd=SOURCE_ROOT,
            text=True,
            capture_output=True,
            check=False,
        )
        if c_result.returncode != 0 or "SELF_CHECK_PASS" not in c_result.stdout:
            raise ValueError(f"C exact recount failed for K{ticket_count}: {c_result.stdout}")
        start_match = re.search(r"\bstart=(\d+)\b", c_result.stdout)
        if start_match is None:
            raise ValueError(f"C exact recount omitted its initial count for K{ticket_count}")
        c_losing = int(start_match.group(1))
        if c_losing != repo_losing:
            raise ValueError(
                f"C/repo exact recount mismatch for K{ticket_count}: {c_losing} != {repo_losing}"
            )
        previous_best = current_best_big_lotto(ticket_count)
        if previous_best is None:
            raise ValueError(f"no R3 baseline layout exists for K{ticket_count}")
        baseline_losing = _ticket_count_from_probability(previous_best.tickets)
        probability_numerator = TOTAL_7_SETS - repo_losing
        baseline_numerator = TOTAL_7_SETS - baseline_losing
        if probability_numerator < previous_probability:
            raise ValueError(f"K{ticket_count} reduced the chance below K{ticket_count - 1}")
        previous_probability = probability_numerator
        if probability_numerator < baseline_numerator:
            raise ValueError(f"K{ticket_count} is worse than its pre-search baseline")
        ceiling, _ = layout_ceiling("BIG_LOTTO", ticket_count)
        probability = Fraction(TOTAL_7_SETS - repo_losing, TOTAL_7_SETS)
        if ceiling is not None and probability > ceiling:
            raise ValueError(f"K{ticket_count} exceeds its exact layout ceiling")
        runs = cast(dict[str, dict[str, Any]], store.state["runs"])
        first_round = runs.get(f"first-k{ticket_count}")
        if first_round is None or first_round.get("status") != "completed":
            raise ValueError(f"K{ticket_count} has no completed first-round search")
        compare_cpu = sum(
            float(entry.get("cpu_seconds", 0.0))
            for run_id, entry in runs.items()
            if run_id.startswith(f"compare-k{ticket_count}-")
        )
        comparisons[str(ticket_count)] = {
            "baseline_losing_sets": baseline_losing,
            "new_losing_sets": repo_losing,
            "repo_exact_losing_sets": repo_losing,
            "c_exact_losing_sets": c_losing,
            "c_self_check": c_result.stdout.strip(),
            "legal_unique_tickets": True,
            "ceiling_ok": True,
            "baseline_probability": str(previous_best.probability),
            "new_probability": str(exact_win_probability(tickets, OFFICIAL_ANY_PRIZE)),
            "improved": repo_losing < baseline_losing,
            "first_round_cpu_seconds": float(first_round["cpu_seconds"]),
            "comparison_cpu_seconds": compare_cpu,
            "total_cpu_seconds": float(first_round["cpu_seconds"]) + compare_cpu,
            "seed": int(first_round["seed"]),
            "method": str(first_round["method"]),
            "best_found_cpu_seconds": None if saved is None else float(saved["cpu_seconds"]),
        }
    _write_json(output_dir / "verification.json", report)
    _append_progress(output_dir, "verified all 34 layouts with exact repo and C recounts")
    return report


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed-file", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("self-check")
    check.add_argument("--count", type=int, default=33)
    check.add_argument("--steps", type=int, default=2000)
    check.add_argument("--seed", type=int, default=20261226)
    check.add_argument("--inject-delta-error", action="store_true")
    compare = commands.add_parser("compare")
    compare.add_argument("--seconds-per-run", type=float, default=60.0)
    first = commands.add_parser("first-round")
    first.add_argument("--seconds-per-count", type=float, default=300.0)
    first.add_argument("--first-count", type=int, default=21)
    first.add_argument("--last-count", type=int, default=54)
    continuation = commands.add_parser("continue")
    continuation.add_argument("--seconds-per-round", type=float, default=300.0)
    continuation.add_argument("--max-cpu-per-count", type=float, default=1800.0)
    continuation.add_argument("--small-gain-threshold-pp", type=float, default=0.003)
    commands.add_parser("status")
    commands.add_parser("verify")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    if args.command == "self-check":
        return run_self_check(
            args.seed_file,
            args.output_dir,
            args.count,
            args.steps,
            args.seed,
            args.inject_delta_error,
        )
    if args.command == "compare":
        _run_comparison(args.output_dir, args.seed_file, args.seconds_per_run)
        return 0
    if args.command == "first-round":
        run_first_round(
            args.output_dir,
            args.seed_file,
            args.seconds_per_count,
            args.first_count,
            args.last_count,
        )
        return 0
    if args.command == "continue":
        run_continuation(
            args.output_dir,
            args.seconds_per_round,
            args.max_cpu_per_count,
            args.small_gain_threshold_pp,
        )
        return 0
    if args.command == "status":
        print_status(args.output_dir)
        return 0
    if args.command == "verify":
        report = verify_final_layouts(args.output_dir)
        print(f"VERIFIED_LAYOUTS={len(report['comparisons'])}")
        return 0
    raise AssertionError(f"unknown command: {args.command}")


if __name__ == "__main__":
    raise SystemExit(main())
