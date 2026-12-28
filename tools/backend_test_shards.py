"""Assign pytest files to deterministic CI shards and verify node coverage."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import math
import os
import statistics
import subprocess
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction
from functools import cache
from itertools import permutations
from pathlib import Path
from typing import Any, cast

import pytest

try:
    from tools.backend_shard_config import SHARD_COUNT, SHARD_IDS
    from tools.msa_write_guard import require_safe_write_root
except ModuleNotFoundError as exc:
    if exc.name != "tools":
        raise
    from backend_shard_config import SHARD_COUNT, SHARD_IDS
    from msa_write_guard import require_safe_write_root

try:
    from tools.msa_shard_evidence import build_wrapper_record
except ModuleNotFoundError as exc:
    if exc.name != "tools":
        raise
    from backend_shard_config import SHARD_COUNT, SHARD_IDS
    from msa_shard_evidence import build_wrapper_record

ROOT = Path(__file__).resolve().parents[1]
TIMINGS_PATH = Path(__file__).with_name("backend_test_timings.json")
CERTIFICATE_FILES = (
    "tests/unit/test_b649_three_max_profiles_shared_certificate_r2.py",
    "tests/unit/test_b649_min_s2_owner_a_exact_bound_r1.py",
    "tests/unit/test_b649_min_s2_owner_b_exact_bound_r1.py",
    "tests/unit/test_b649_min_s2_post_t256_next_owner_cap248_cert_r1.py",
    "tests/unit/test_b649_min_s2_t249_bonf5_single_row_composition_r1.py",
    "tests/unit/test_b649_min_s2_t249_dual_profile_composition_r1.py",
    "tests/unit/test_b649_min_s2_three_tied_owner_combined_authority_r1.py",
    "tests/unit/test_b649_min_s2_two_bonf5_owners_exact_composition_r1.py",
    "tests/unit/test_b649_min_s2_two_tied_owner_exact_cert_r1.py",
    "tests/unit/test_b649_min_s2_bonferroni5_target_cert_r1.py",
    "tests/unit/test_b649_min_s2_bonf5_tied_owners_cert_r1.py",
)
DEFAULT_TEST_FILE_SECONDS = 1.0
BOUNDED_COVERAGE_PARITY_FILE = "tests/unit/test_bounded_coverage_optimizer_fast.py"
_slow_oracle_cache_patcher: pytest.MonkeyPatch | None = None


@dataclass(frozen=True)
class ShardPlan:
    assignments: dict[str, list[str]]
    untimed_files: tuple[str, ...]
    stale_timing_files: tuple[str, ...]
    default_seconds: float


class NodeIdCollector:
    """Capture collected pytest node IDs without running test bodies."""

    def __init__(self) -> None:
        self.node_ids: list[str] = []

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        self.node_ids = [item.nodeid for item in session.items]


def _canonical_portfolio_shape(
    portfolio: tuple[tuple[int, ...], ...],
) -> tuple[tuple[int, ...], ...]:
    """Canonicalize a ticket hypergraph under ticket order and number relabeling."""
    best_masks: tuple[int, ...] | None = None
    best_shape: tuple[tuple[int, ...], ...] | None = None
    for ordered_tickets in permutations(portfolio):
        masks_by_number: dict[int, int] = {}
        for ticket_index, ticket in enumerate(ordered_tickets):
            ticket_bit = 1 << ticket_index
            for number in ticket:
                masks_by_number[number] = masks_by_number.get(number, 0) | ticket_bit
        masks = tuple(sorted(masks_by_number.values()))
        if best_masks is None or masks < best_masks:
            best_masks = masks
            best_shape = tuple(
                tuple(
                    number_index + 1
                    for number_index, mask in enumerate(masks)
                    if mask & (1 << ticket_index)
                )
                for ticket_index in range(len(ordered_tickets))
            )
    assert best_shape is not None
    return best_shape


def patch_slow_coverage_oracle_cache() -> pytest.MonkeyPatch:
    """Memoize exact slow-oracle calls for equivalent ticket and pool-number labels."""
    from lottolab.research import bounded_coverage_optimizer as slow_optimizer

    original: Callable[
        [int, int, int, tuple[tuple[int, ...], ...]], Fraction
    ] = slow_optimizer.exact_portfolio_coverage

    @cache
    def evaluate(
        pool_size: int,
        draw_size: int,
        minimum_matches: int,
        canonical_portfolio: tuple[tuple[int, ...], ...],
    ) -> Fraction:
        return original(pool_size, draw_size, minimum_matches, canonical_portfolio)

    def cached_exact_coverage(
        pool_size: int,
        draw_size: int,
        minimum_matches: int,
        portfolio: tuple[tuple[int, ...], ...],
    ) -> Fraction:
        return evaluate(
            pool_size,
            draw_size,
            minimum_matches,
            _canonical_portfolio_shape(portfolio),
        )

    patcher = pytest.MonkeyPatch()
    patcher.setattr(slow_optimizer, "exact_portfolio_coverage", cached_exact_coverage)
    return patcher


@pytest.hookimpl
def pytest_collection_finish(session: pytest.Session) -> None:
    """Install the exact slow-oracle cache only when its parity test file is collected."""
    global _slow_oracle_cache_patcher
    if _slow_oracle_cache_patcher is not None:
        return
    if any(
        item.nodeid.partition("::")[0] == BOUNDED_COVERAGE_PARITY_FILE
        for item in session.items
    ):
        _slow_oracle_cache_patcher = patch_slow_coverage_oracle_cache()


@pytest.hookimpl
def pytest_unconfigure(config: pytest.Config) -> None:
    """Restore the slow exact oracle after the pytest process exits."""
    del config
    global _slow_oracle_cache_patcher
    if _slow_oracle_cache_patcher is not None:
        _slow_oracle_cache_patcher.undo()
        _slow_oracle_cache_patcher = None


def _load_timing_payload() -> dict[str, Any]:
    try:
        payload: Any = json.loads(TIMINGS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Could not read timing data at {TIMINGS_PATH}: {exc}") from exc

    if not isinstance(payload, dict):
        raise ValueError("Timing data must be a JSON object")
    return cast(dict[str, Any], payload)


def _load_timings(payload: dict[str, Any] | None = None) -> dict[str, float]:
    if payload is None:
        payload = _load_timing_payload()
    raw_timings_value = payload.get("timings_seconds")
    if not isinstance(raw_timings_value, dict) or not raw_timings_value:
        raise ValueError("Timing data must contain a non-empty timings_seconds object")

    raw_timings = cast(dict[object, object], raw_timings_value)
    timings: dict[str, float] = {}
    for path_value, value in raw_timings.items():
        if not isinstance(path_value, str):
            raise ValueError(f"Invalid test file path in timing data: {path_value!r}")
        path = path_value
        if not path.startswith("tests/") or not path.endswith(".py"):
            raise ValueError(f"Invalid test file path in timing data: {path!r}")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"Invalid duration for {path}: {value!r}")
        seconds = float(value)
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError(f"Invalid duration for {path}: {value!r}")
        timings[path] = seconds
    return timings


def _load_defaulted_files(payload: dict[str, Any]) -> set[str]:
    raw_defaulted = payload.get("defaulted_seconds", {})
    if not isinstance(raw_defaulted, dict):
        raise ValueError("Timing data defaulted_seconds must be an object")
    defaulted: set[str] = set()
    for path_value, value in cast(dict[object, object], raw_defaulted).items():
        if not isinstance(path_value, str) or not path_value.startswith("tests/"):
            raise ValueError(f"Invalid defaulted test file path: {path_value!r}")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"Invalid default duration for {path_value}: {value!r}")
        seconds = float(value)
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError(f"Invalid default duration for {path_value}: {value!r}")
        defaulted.add(path_value)
    return defaulted


def build_assignment_plan(
    timings: dict[str, float],
    test_files: set[str] | list[str] | tuple[str, ...],
    defaulted_files: set[str] | frozenset[str] = frozenset(),
    *,
    shard_ids: tuple[str, ...] | None = None,
) -> ShardPlan:
    active_shards = SHARD_IDS if shard_ids is None else shard_ids
    if not active_shards or len(set(active_shards)) != len(active_shards):
        raise ValueError("Shard IDs must be a non-empty unique tuple")
    certificate_set = set(CERTIFICATE_FILES)
    current_files = set(test_files)
    assignments: dict[str, list[str]] = {shard_id: [] for shard_id in active_shards}
    loads = {shard_id: 0.0 for shard_id in active_shards}
    known_files = current_files - certificate_set - defaulted_files
    known_files.intersection_update(timings)
    untimed_files = tuple(sorted(current_files - certificate_set - known_files))
    stale_timing_files = tuple(sorted((set(timings) | defaulted_files) - current_files))
    known_durations = [timings[path] for path in known_files]
    default_seconds = (
        float(statistics.median(known_durations)) if known_durations else DEFAULT_TEST_FILE_SECONDS
    )

    for path in sorted(known_files, key=lambda path: (-timings[path], path)):
        shard_id = min(
            active_shards,
            key=lambda candidate: (loads[candidate], len(assignments[candidate]), candidate),
        )
        assignments[shard_id].append(path)
        loads[shard_id] += timings[path]

    for path in untimed_files:
        duration = timings.get(path, default_seconds)
        if path in defaulted_files and duration == 0:
            duration = default_seconds
        if duration == 0:
            shard_id = min(
                active_shards,
                key=lambda candidate: (len(assignments[candidate]), loads[candidate], candidate),
            )
        else:
            shard_id = min(
                active_shards,
                key=lambda candidate: (loads[candidate], len(assignments[candidate]), candidate),
            )
        assignments[shard_id].append(path)
        loads[shard_id] += duration

    for paths in assignments.values():
        paths.sort()
    return ShardPlan(
        assignments=assignments,
        untimed_files=untimed_files,
        stale_timing_files=stale_timing_files,
        default_seconds=default_seconds,
    )


def _report_timing_differences(plan: ShardPlan) -> None:
    untimed_summary = ",".join(plan.untimed_files) or "NONE"
    stale_summary = ",".join(plan.stale_timing_files) or "NONE"
    print(f"UNTIMED_TEST_FILES={untimed_summary}")
    print(f"STALE_TIMING_FILES={stale_summary}")
    print(f"DEFAULT_TEST_FILE_SECONDS={plan.default_seconds:.3f}")


def _report_shard_estimate_summary(
    plan: ShardPlan, timings: dict[str, float], no_record_file_count: int
) -> None:
    estimates = {
        shard_id: sum(
            timings.get(path, plan.default_seconds) for path in plan.assignments[shard_id]
        )
        for shard_id in plan.assignments
    }
    slowest = max(estimates.values(), default=0.0)
    fastest = min(estimates.values(), default=0.0)
    ratio = (
        "INF"
        if fastest == 0 and slowest > 0
        else f"{slowest / fastest:.3f}"
        if fastest > 0
        else "1.000"
    )
    estimate_text = ",".join(
        f"{shard_id}:{estimates[shard_id]:.1f}" for shard_id in plan.assignments
    )
    print(
        f"SHARD_ESTIMATE_SECONDS={estimate_text} "
        f"SLOWEST_FASTEST_RATIO={ratio} NO_RECORD_FILES={no_record_file_count}"
    )


def _collect_node_ids() -> list[str]:
    collector = NodeIdCollector()
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        exit_code = pytest.main(["--collect-only", "-q", "tests"], plugins=[collector])
    if exit_code != pytest.ExitCode.OK:
        details = (stdout.getvalue() + stderr.getvalue())[-4000:]
        raise RuntimeError(f"pytest collection failed with {exit_code}:\n{details}")
    return collector.node_ids


def _test_file_for_node_id(node_id: str) -> str:
    return Path(node_id.split("::", maxsplit=1)[0]).as_posix()


def _node_ids_sha256(node_ids: list[str]) -> str:
    """Fingerprint the complete, sorted collected-node set without logging IDs."""
    return hashlib.sha256("\0".join(sorted(node_ids)).encode("utf-8")).hexdigest()


def _selected_test_files(node_ids: list[str]) -> set[str]:
    selection_file = os.environ.get("MSA_CI_SELECTION_FILE")
    if not selection_file:
        return {_test_file_for_node_id(node_id) for node_id in node_ids}
    payload = json.loads(Path(selection_file).read_text(encoding="utf-8"))
    if payload.get("run_all") is True:
        return {_test_file_for_node_id(node_id) for node_id in node_ids}
    tests = payload.get("tests")
    if not isinstance(tests, list):
        raise ValueError("CI selector report does not contain a tests list")
    selected: set[str] = set()
    for row_value in cast(list[object], tests):
        if not isinstance(row_value, dict):
            raise ValueError("CI selector report has an invalid test row")
        row = cast(dict[object, object], row_value)
        if not isinstance(row.get("path"), str):
            raise ValueError("CI selector report has an invalid test row")
        selected_path = row["path"]
        if isinstance(selected_path, str):
            selected.add(selected_path)
    return selected


def check_integrity(
    node_ids: list[str] | None = None,
    timing_payload: dict[str, Any] | None = None,
    selected_files: set[str] | None = None,
) -> int:
    if timing_payload is None:
        timing_payload = _load_timing_payload()
    timings = _load_timings(timing_payload)
    defaulted_files = _load_defaulted_files(timing_payload)
    if node_ids is None:
        node_ids = _collect_node_ids()
    collected_files = {_test_file_for_node_id(node_id) for node_id in node_ids}
    selected = collected_files if selected_files is None else selected_files
    unknown_selected = selected - collected_files
    if unknown_selected:
        print(f"::error::CI selection includes uncollected test files: {sorted(unknown_selected)}")
        return 1
    plan = build_assignment_plan(timings, selected, defaulted_files)
    expected_node_ids = [
        node_id
        for node_id in node_ids
        if _test_file_for_node_id(node_id) in selected
        or _test_file_for_node_id(node_id) in CERTIFICATE_FILES
    ]
    expected_counts = Counter(expected_node_ids)
    missing_certificates = sorted(
        path
        for path in CERTIFICATE_FILES
        if path not in collected_files or not (ROOT / path).is_file()
    )

    certificate_ids = [
        node_id for node_id in node_ids if _test_file_for_node_id(node_id) in CERTIFICATE_FILES
    ]
    shard_ids: dict[str, list[str]] = {}
    for shard_id, paths in plan.assignments.items():
        assigned_files = set(paths)
        shard_ids[shard_id] = [
            node_id for node_id in node_ids if _test_file_for_node_id(node_id) in assigned_files
        ]

    combined = certificate_ids + [node_id for values in shard_ids.values() for node_id in values]
    actual_counts = Counter(combined)
    collected_duplicate_count = sum(max(count - 1, 0) for count in expected_counts.values())
    duplicate_count = sum(max(count - 1, 0) for count in actual_counts.values())
    missing_count = sum((expected_counts - actual_counts).values())
    extra_count = sum((actual_counts - expected_counts).values())
    passed = not (
        missing_certificates
        or collected_duplicate_count
        or duplicate_count
        or missing_count
        or extra_count
    )

    print(f"SHARD_INTEGRITY={'PASS' if passed else 'FAIL'}")
    print(f"COLLECTED_TEST_NODE_IDS={len(node_ids)}")
    print(f"DUPLICATE_COLLECTED_TEST_NODE_IDS={collected_duplicate_count}")
    print(f"CERTIFICATE_TEST_NODE_IDS={len(certificate_ids)}")
    print(f"SHARDED_TEST_NODE_IDS={sum(map(len, shard_ids.values()))}")
    print(f"ASSIGNED_TEST_NODE_IDS={len(combined)}")
    unrun_files = collected_files - selected - set(CERTIFICATE_FILES)
    print(f"SELECTED_TEST_FILE_COUNT={len(selected - set(CERTIFICATE_FILES))}")
    print(f"UNRUN_TEST_FILE_COUNT={len(unrun_files)}")
    print(f"UNRUN_TEST_NODE_COUNT={len(node_ids) - len(combined)}")
    if unrun_files:
        print("UNRUN_TEST_REASON=not selected by PR affected-test analysis")
        for path in sorted(unrun_files):
            print(f"UNRUN_TEST_FILE={path}")
    print(f"DUPLICATE_TEST_NODE_IDS={duplicate_count}")
    print(f"MISSING_TEST_NODE_IDS={missing_count}")
    print(f"EXTRA_TEST_NODE_IDS={extra_count}")
    print(f"MISSING_CERTIFICATE_FILES={len(missing_certificates)}")
    _report_timing_differences(plan)
    no_record_files = (defaulted_files | (collected_files - set(timings))) & collected_files
    _report_shard_estimate_summary(plan, timings, len(no_record_files))

    for shard_id in SHARD_IDS:
        paths = plan.assignments[shard_id]
        baseline_seconds = sum(
            timings.get(path, plan.default_seconds)
            for path in paths
        )
        print(
            f"{shard_id}: files={len(paths)} node_ids={len(shard_ids[shard_id])} "
            f"estimated_seconds={baseline_seconds:.2f}"
        )

    if passed:
        certificate_files: list[dict[str, Any]] = []
        for path in CERTIFICATE_FILES:
            file_node_ids = [
                node_id for node_id in certificate_ids if _test_file_for_node_id(node_id) == path
            ]
            certificate_files.append(
                {
                    "test_file": path,
                    "collected_node_count": len(file_node_ids),
                    "collected_node_ids_sha256": _node_ids_sha256(file_node_ids),
                }
            )
        manifest = {
            "schema_version": 1,
            "collected_node_count": len(combined),
            "selected_test_file_count": len(selected - set(CERTIFICATE_FILES)),
            "unrun_test_file_count": len(unrun_files),
            "unrun_test_node_count": len(node_ids) - len(combined),
            "certificate_node_count": len(certificate_ids),
            "certificate_files": certificate_files,
            "shards": [
                {
                    "shard": shard_id,
                    "collected_node_count": len(shard_ids[shard_id]),
                    "assigned_file_count": len(plan.assignments[shard_id]),
                    "collected_node_ids_sha256": _node_ids_sha256(shard_ids[shard_id]),
                }
                for shard_id in SHARD_IDS
            ],
        }
        manifest = json.loads(json.dumps(manifest, sort_keys=True, separators=(",", ":")))
        print(
            "BACKEND_TEST_NODE_MANIFEST_JSON="
            + json.dumps(manifest, sort_keys=True, separators=(",", ":"), allow_nan=False)
        )

    for heading, paths in (("MISSING_CERTIFICATE_PATH", missing_certificates),):
        for path in paths:
            print(f"{heading}={path}")

    return 0 if passed else 1


def run_pytest_files(paths: tuple[str, ...] | list[str], *, shard_id: str | None = None) -> int:
    if not paths:
        if shard_id is None:
            print("No pytest files were assigned", file=sys.stderr)
            return 2
        print(
            "MSA_EMPTY_SHARD_JSON="
            + json.dumps(
                {"schema_version": 1, "shard": shard_id, "selected_file_count": 0},
                sort_keys=True,
                separators=(",", ":"),
            ),
            flush=True,
        )
        return 0
    missing = [path for path in paths if not (ROOT / path).is_file()]
    if missing:
        for path in missing:
            print(f"::error::Assigned pytest file does not exist: {path}", file=sys.stderr)
        return 2
    launcher = ROOT / "tools/run_focused_pytest.sh"
    env = os.environ.copy()
    if shard_id is not None:
        configured_plugins = [
            plugin.strip() for plugin in env.get("PYTEST_PLUGINS", "").split(",") if plugin.strip()
        ]
        for plugin in ("tools.backend_test_durations", "tools.backend_test_shards"):
            if plugin not in configured_plugins:
                configured_plugins.append(plugin)
        env["PYTEST_PLUGINS"] = ",".join(configured_plugins)
        env["MSA_BACKEND_TEST_SHARD"] = shard_id
        env["MSA_PYTEST_GROUP_KEY"] = shard_id
    result = subprocess.run([str(launcher), *paths], cwd=ROOT, check=False, env=env)
    if shard_id is not None:
        wrapper_record = build_wrapper_record(shard_id, result.returncode, env)
        print(
            "MSA_SHARD_WRAPPER_JSON="
            + json.dumps(wrapper_record, sort_keys=True, separators=(",", ":"), allow_nan=False),
            flush=True,
        )
    return result.returncode


def _refresh_timings() -> int:
    payload = _load_timing_payload()
    timings = _load_timings(payload)
    defaulted_files = _load_defaulted_files(payload)
    node_ids = _collect_node_ids()
    collected_files = {_test_file_for_node_id(node_id) for node_id in node_ids}
    missing_certificates = sorted(
        path
        for path in CERTIFICATE_FILES
        if path not in collected_files or not (ROOT / path).is_file()
    )
    if missing_certificates:
        for path in missing_certificates:
            print(f"::error::Required certificate file is missing: {path}", file=sys.stderr)
        return 1

    plan = build_assignment_plan(timings, collected_files, defaulted_files)
    measured_durations = [
        timings[path]
        for path in collected_files - set(CERTIFICATE_FILES) - defaulted_files
        if path in timings
    ]
    default_seconds = (
        float(statistics.median(measured_durations))
        if measured_durations
        else DEFAULT_TEST_FILE_SECONDS
    )
    new_timings: dict[str, float] = {}
    new_defaulted: dict[str, float] = {}
    for path in sorted(collected_files):
        if path in plan.untimed_files:
            new_timings[path] = default_seconds
            new_defaulted[path] = default_seconds
        else:
            new_timings[path] = timings[path]

    payload["timings_seconds"] = new_timings
    payload["defaulted_seconds"] = new_defaulted
    raw_overrides = payload.get("timing_overrides_seconds")
    if isinstance(raw_overrides, dict):
        typed_overrides = cast(dict[object, object], raw_overrides)
        payload["timing_overrides_seconds"] = {
            path: value
            for path, value in typed_overrides.items()
            if isinstance(path, str) and path in collected_files
        }
    payload.pop("defaulted_file_shard_bias", None)
    payload.pop("defaulted_file_shard_bias_source", None)
    TIMINGS_PATH.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    _report_timing_differences(plan)
    print(f"TIMING_FILE_REFRESHED={TIMINGS_PATH}")
    print(f"STALE_TIMING_FILES_REMOVED={len(plan.stale_timing_files)}")
    print(f"NO_RECORD_DURATION_FILES={len(new_defaulted)}")
    print(f"NO_RECORD_DURATION_PATHS={','.join(sorted(new_defaulted)) or 'NONE'}")
    return 0


def read_ci_duration_records(
    record_paths: list[Path],
) -> tuple[dict[str, list[float]], list[tuple[int, int]], int]:
    """Read complete shard records from at least three successful CI runs."""
    if not record_paths:
        raise ValueError("At least three successful CI run records are required")

    observed: dict[str, list[float]] = {}
    run_shards: dict[tuple[int, int], set[str]] = {}
    seen_run_shards: set[tuple[int, int, str]] = set()
    seen_run_files: set[tuple[int, int, str]] = set()
    record_count = 0

    for record_path in record_paths:
        try:
            lines = record_path.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise ValueError(f"Could not read CI duration records at {record_path}: {exc}") from exc

        for line_number, line in enumerate(lines, start=1):
            if not line.strip():
                continue
            location = f"{record_path}:{line_number}"
            try:
                raw_entry: Any = json.loads(line)
                entry_value: Any = json.loads(json.dumps(raw_entry, allow_nan=False))
            except (json.JSONDecodeError, TypeError, ValueError) as exc:
                raise ValueError(f"Invalid JSON CI duration record at {location}: {exc}") from exc
            if not isinstance(entry_value, dict):
                raise ValueError(f"CI duration record at {location} must be an object")
            entry = cast(dict[str, Any], entry_value)

            run_id = entry.get("run_id")
            run_attempt = entry.get("run_attempt", 1)
            shard = entry.get("shard")
            record_value = entry.get("record")
            if isinstance(run_id, bool) or not isinstance(run_id, int) or run_id < 1:
                raise ValueError(f"Invalid CI run_id at {location}: {run_id!r}")
            if (
                isinstance(run_attempt, bool)
                or not isinstance(run_attempt, int)
                or run_attempt < 1
            ):
                raise ValueError(f"Invalid CI run_attempt at {location}: {run_attempt!r}")
            if not isinstance(shard, str) or shard not in SHARD_IDS:
                raise ValueError(f"Invalid CI shard at {location}: {shard!r}")
            if not isinstance(record_value, dict):
                raise ValueError(f"Missing CI duration object at {location}")
            record = cast(dict[str, Any], record_value)
            exit_code = record.get("pytest_exit_code")
            if (
                record.get("schema_version") != 1
                or record.get("shard") != shard
                or record.get("complete") is not True
                or isinstance(exit_code, bool)
                or exit_code != 0
            ):
                raise ValueError(f"CI duration record at {location} is incomplete or unsuccessful")
            has_full_file_totals = "observed_file_totals" in record
            all_file_totals_value = record.get("observed_file_totals")
            if not has_full_file_totals:
                files_value = record.get("files")
                if not isinstance(files_value, list):
                    raise ValueError(f"CI duration files at {location} must be an array")
                file_rows: list[tuple[object, object, object]] = [
                    (
                        cast(dict[str, Any], file_value).get("test_file"),
                        cast(dict[str, Any], file_value).get("observed_total_seconds"),
                        cast(dict[str, Any], file_value).get("complete"),
                    )
                    for file_value in cast(list[object], files_value)
                    if isinstance(file_value, dict)
                ]
                if len(file_rows) != len(cast(list[object], files_value)):
                    raise ValueError(f"Invalid CI file duration at {location}")
            else:
                if not isinstance(all_file_totals_value, list):
                    raise ValueError(
                        f"CI observed_file_totals at {location} must be an array"
                    )
                file_rows = []
                for file_value in cast(list[object], all_file_totals_value):
                    if not isinstance(file_value, list) or len(cast(list[object], file_value)) != 2:
                        raise ValueError(f"Invalid CI file duration at {location}")
                    file_pair = cast(list[object], file_value)
                    file_rows.append((file_pair[0], file_pair[1], True))
                file_count = record.get("file_count")
                if (
                    isinstance(file_count, bool)
                    or not isinstance(file_count, int)
                    or file_count != len(file_rows)
                ):
                    raise ValueError(f"CI observed_file_totals count mismatch at {location}")

            run_key = (run_id, run_attempt)
            run_shard = (run_id, run_attempt, shard)
            if run_shard in seen_run_shards:
                raise ValueError(
                    f"Duplicate CI shard record for run {run_id} attempt {run_attempt}: {shard}"
                )
            seen_run_shards.add(run_shard)
            run_shards.setdefault(run_key, set()).add(shard)
            record_count += 1

            for test_file, duration, file_complete in file_rows:
                if (
                    not isinstance(test_file, str)
                    or not test_file.startswith("tests/")
                    or not test_file.endswith(".py")
                    or any(part in {"", ".", ".."} for part in Path(test_file).parts)
                ):
                    raise ValueError(f"Invalid CI test file path at {location}: {test_file!r}")
                if file_complete is not True:
                    raise ValueError(f"Incomplete CI file duration for {test_file} at {location}")
                if isinstance(duration, bool) or not isinstance(duration, (int, float)):
                    raise ValueError(
                        f"Invalid CI duration for {test_file} at {location}: {duration!r}"
                    )
                seconds = float(duration)
                if not math.isfinite(seconds) or seconds < 0:
                    raise ValueError(
                        f"Invalid CI duration for {test_file} at {location}: {duration!r}"
                    )
                run_file = (run_id, run_attempt, test_file)
                if run_file in seen_run_files:
                    raise ValueError(
                        f"Duplicate CI duration for {test_file} in run {run_id} "
                        f"attempt {run_attempt}"
                    )
                seen_run_files.add(run_file)
                observed.setdefault(test_file, []).append(seconds)

    run_refs = sorted(run_shards)
    if len(run_refs) < 3:
        raise ValueError(
            f"At least three successful CI runs with {SHARD_COUNT} shard records each are required"
        )
    expected_shards = set(SHARD_IDS)
    for run_id, run_attempt in run_refs:
        run_key = (run_id, run_attempt)
        if run_shards[run_key] != expected_shards:
            missing = ",".join(sorted(expected_shards - run_shards[run_key])) or "NONE"
            extra = ",".join(sorted(run_shards[run_key] - expected_shards)) or "NONE"
            raise ValueError(
                f"CI run {run_id} attempt {run_attempt} must contain all {SHARD_COUNT} "
                "shard records; "
                f"missing={missing}, extra={extra}"
            )
    return observed, run_refs, record_count


def read_ci_shard_run_totals(
    record_paths: list[Path],
) -> list[tuple[int, int, dict[str, float]]]:
    """Read complete current-shard totals for read-only drift recommendations."""
    if not record_paths:
        raise ValueError("At least one successful CI run record is required")

    totals_by_run: dict[tuple[int, int], dict[str, float]] = {}
    for record_path in record_paths:
        try:
            lines = record_path.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise ValueError(f"Could not read CI duration records at {record_path}: {exc}") from exc

        for line_number, line in enumerate(lines, start=1):
            if not line.strip():
                continue
            location = f"{record_path}:{line_number}"
            try:
                raw_entry: Any = json.loads(line)
                entry_value: Any = json.loads(json.dumps(raw_entry, allow_nan=False))
            except (json.JSONDecodeError, TypeError, ValueError) as exc:
                raise ValueError(f"Invalid JSON CI duration record at {location}: {exc}") from exc
            if not isinstance(entry_value, dict):
                raise ValueError(f"CI duration record at {location} must be an object")
            entry = cast(dict[str, Any], entry_value)
            run_id = entry.get("run_id")
            run_attempt = entry.get("run_attempt", 1)
            shard = entry.get("shard")
            record_value = entry.get("record")
            if isinstance(run_id, bool) or not isinstance(run_id, int) or run_id < 1:
                raise ValueError(f"Invalid CI run_id at {location}: {run_id!r}")
            if (
                isinstance(run_attempt, bool)
                or not isinstance(run_attempt, int)
                or run_attempt < 1
            ):
                raise ValueError(f"Invalid CI run_attempt at {location}: {run_attempt!r}")
            if not isinstance(shard, str) or shard not in SHARD_IDS:
                raise ValueError(f"Invalid CI shard at {location}: {shard!r}")
            if not isinstance(record_value, dict):
                raise ValueError(f"Missing CI duration object at {location}")
            record = cast(dict[str, Any], record_value)
            duration = record.get("observed_total_seconds")
            if (
                record.get("schema_version") != 1
                or record.get("shard") != shard
                or record.get("complete") is not True
                or isinstance(record.get("pytest_exit_code"), bool)
                or record.get("pytest_exit_code") != 0
                or isinstance(duration, bool)
                or not isinstance(duration, (int, float))
                or not math.isfinite(float(duration))
                or float(duration) < 0
            ):
                raise ValueError(
                    f"CI duration record at {location} is incomplete or unsuccessful"
                )

            run_key = (run_id, run_attempt)
            run_totals = totals_by_run.setdefault(run_key, {})
            if shard in run_totals:
                raise ValueError(
                    f"Duplicate CI shard record for run {run_id} attempt {run_attempt}: {shard}"
                )
            run_totals[shard] = float(duration)

    if not totals_by_run:
        raise ValueError("At least one successful CI run record is required")
    expected_shards = set(SHARD_IDS)
    for run_id, run_attempt in sorted(totals_by_run):
        run_key = (run_id, run_attempt)
        actual_shards = set(totals_by_run[run_key])
        if actual_shards != expected_shards:
            missing = ",".join(sorted(expected_shards - actual_shards)) or "NONE"
            extra = ",".join(sorted(actual_shards - expected_shards)) or "NONE"
            raise ValueError(
                f"CI run {run_id} attempt {run_attempt} must contain all {SHARD_COUNT} "
                f"shard records; missing={missing}, extra={extra}"
            )
    return [
        (run_id, run_attempt, totals_by_run[(run_id, run_attempt)])
        for run_id, run_attempt in sorted(totals_by_run)
    ]


def should_rebuild_timing_table(over_threshold: list[bool]) -> bool:
    """Recommend a refresh only after the latest three complete runs drift."""
    return len(over_threshold) >= 3 and all(over_threshold[-3:])


def _refresh_timings_from_ci(record_paths: list[Path]) -> int:
    """Refresh the complete file inventory from per-file CI medians."""
    payload = _load_timing_payload()
    node_ids = _collect_node_ids()
    collected_files = {_test_file_for_node_id(node_id) for node_id in node_ids}
    missing_certificates = sorted(
        path
        for path in CERTIFICATE_FILES
        if path not in collected_files or not (ROOT / path).is_file()
    )
    if missing_certificates:
        for path in missing_certificates:
            print(f"::error::Required certificate file is missing: {path}", file=sys.stderr)
        return 1

    observed, run_refs, record_count = read_ci_duration_records(record_paths)
    observed_medians = {
        path: round(float(statistics.median(values)), 3)
        for path, values in observed.items()
        if path in collected_files and values
    }
    if not observed_medians:
        print("::error::No per-file duration measurements are available for median estimates")
        return 1
    default_seconds = round(float(statistics.median(observed_medians.values())), 3)
    new_timings: dict[str, float] = {}
    new_defaulted: dict[str, float] = {}
    for path in sorted(collected_files):
        measured_seconds = observed_medians.get(path)
        if measured_seconds is not None:
            new_timings[path] = measured_seconds
        else:
            new_timings[path] = default_seconds
            new_defaulted[path] = default_seconds

    stale_ci_files = sorted(set(observed) - collected_files)
    payload["timings_seconds"] = new_timings
    payload["defaulted_seconds"] = new_defaulted
    payload["timing_overrides_seconds"] = {}
    payload["measurement"] = (
        "Per-file medians of complete successful CI backend shard records; files missing from "
        "all supplied records use the median of measured per-file medians."
    )
    payload["source_run_ids"] = [run_id for run_id, _ in run_refs]
    payload["source_run_attempts"] = [run_attempt for _, run_attempt in run_refs]
    payload["source_record_count"] = record_count
    payload["source_shard_count"] = SHARD_COUNT
    payload["source_step"] = f"Run backend test shard 1..{SHARD_COUNT}"
    payload.pop("defaulted_file_shard_bias", None)
    payload.pop("defaulted_file_shard_bias_source", None)
    for obsolete_key in ("source_run_id", "source_head", "source_url"):
        payload.pop(obsolete_key, None)

    normalized_payload = json.loads(json.dumps(payload, allow_nan=False))
    TIMINGS_PATH.write_text(
        json.dumps(normalized_payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    plan = build_assignment_plan(new_timings, collected_files, set(new_defaulted))
    print(
        "TIMING_CI_RUNS="
        + ",".join(f"{run_id}:{run_attempt}" for run_id, run_attempt in run_refs)
    )
    print(f"TIMING_CI_SHARD_RECORDS={record_count}")
    print(f"TIMING_RECORDED_TEST_FILES={len(set(observed) & collected_files)}")
    print(f"NO_RECORD_DURATION_FILES={len(new_defaulted)}")
    print(f"NO_RECORD_DURATION_PATHS={','.join(sorted(new_defaulted)) or 'NONE'}")
    print(f"STALE_CI_RECORD_FILES={len(stale_ci_files)}")
    _report_timing_differences(plan)
    print(f"TIMING_FILE_REFRESHED={TIMINGS_PATH}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--check", action="store_true", help="collect and verify all node IDs")
    actions.add_argument("--run-shard", choices=SHARD_IDS, help="run one deterministic test shard")
    actions.add_argument(
        "--run-certificates",
        action="store_true",
        help="run each certificate file separately",
    )
    actions.add_argument(
        "--refresh-timings",
        nargs="*",
        type=Path,
        metavar="CI_JSONL",
        help=(
            "refresh timing inventory; with three or more per-run CI JSONL inputs, use the "
            "median observed duration for each file and the measured-file median for missing files"
        ),
    )
    actions.add_argument(
        "--drift",
        nargs="+",
        type=Path,
        metavar="CI_JSONL",
        help=(
            "recommend a timing refresh only after the latest three complete runs "
            "exceed estimates by 30%%"
        ),
    )
    parser.add_argument(
        "--allow-main-checkout",
        action="store_true",
        help="explicitly allow the timing inventory to be written in the primary checkout",
    )
    args = parser.parse_args()

    if args.check:
        try:
            node_ids = _collect_node_ids()
            return check_integrity(
                node_ids=node_ids,
                selected_files=_selected_test_files(node_ids),
            )
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(f"::error::Could not load affected-test selection: {exc}", file=sys.stderr)
            return 1

    if args.refresh_timings is not None:
        try:
            require_safe_write_root(ROOT, allow_main_checkout=args.allow_main_checkout)
        except RuntimeError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if args.refresh_timings:
            return _refresh_timings_from_ci(args.refresh_timings)
        return _refresh_timings()

    if args.drift is not None:
        try:
            run_totals = read_ci_shard_run_totals(args.drift)
            timing_payload = _load_timing_payload()
            timings = _load_timings(timing_payload)
            defaulted_files = _load_defaulted_files(timing_payload)
            plan = build_assignment_plan(timings, set(timings), defaulted_files)
        except (RuntimeError, ValueError) as exc:
            print(f"::error::Could not evaluate shard timing drift: {exc}", file=sys.stderr)
            return 1

        estimates = {
            shard_id: sum(
                timings.get(path, plan.default_seconds) for path in plan.assignments[shard_id]
            )
            for shard_id in SHARD_IDS
        }
        over_threshold: list[bool] = []
        for run_id, run_attempt, actual_totals in run_totals:
            slowest_shard = max(SHARD_IDS, key=lambda shard_id: (actual_totals[shard_id], shard_id))
            actual_seconds = actual_totals[slowest_shard]
            estimated_seconds = estimates[slowest_shard]
            over = actual_seconds > estimated_seconds * 1.3
            over_threshold.append(over)
            print(
                f"DRIFT_RUN={run_id}:{run_attempt} SLOWEST_SHARD={slowest_shard} "
                f"ACTUAL_SECONDS={actual_seconds:.1f} ESTIMATE_SECONDS={estimated_seconds:.1f} "
                f"OVER_30_PERCENT={'YES' if over else 'NO'}"
            )
        if should_rebuild_timing_table(over_threshold):
            print("DRIFT_RECOMMENDATION=REBUILD_TIMINGS")
        else:
            print("DRIFT_RECOMMENDATION=NO_CHANGE")
        return 0

    if args.run_certificates:
        missing = [path for path in CERTIFICATE_FILES if not (ROOT / path).is_file()]
        if missing:
            for path in missing:
                print(f"::error::Certificate pytest file does not exist: {path}", file=sys.stderr)
            return 2
        for path in CERTIFICATE_FILES:
            print(f"CI_CERTIFICATE_PROCESS_START={path}", flush=True)
            certificate_environment = os.environ.copy()
            certificate_environment["MSA_PYTEST_GROUP_KEY"] = f"certificate:{path}"
            result = subprocess.run(
                [str(ROOT / "tools/run_focused_pytest.sh"), path],
                cwd=ROOT,
                check=False,
                env=certificate_environment,
            )
            if result.returncode != 0:
                return result.returncode
        return 0

    assert args.run_shard is not None
    timing_payload = _load_timing_payload()
    timings = _load_timings(timing_payload)
    defaulted_files = _load_defaulted_files(timing_payload)
    node_ids = _collect_node_ids()
    all_test_files = {_test_file_for_node_id(node_id) for node_id in node_ids}
    try:
        test_files = _selected_test_files(node_ids) & all_test_files
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"::error::Could not load affected-test selection: {exc}", file=sys.stderr)
        return 1
    plan = build_assignment_plan(timings, test_files, defaulted_files)
    _report_timing_differences(plan)
    paths = plan.assignments[args.run_shard]
    print(f"CI_TEST_SHARD={args.run_shard} FILES={len(paths)}", flush=True)
    return run_pytest_files(paths, shard_id=args.run_shard)


if __name__ == "__main__":
    raise SystemExit(main())
