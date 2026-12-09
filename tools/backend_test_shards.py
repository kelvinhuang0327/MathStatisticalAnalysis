"""Assign pytest files to deterministic CI shards and verify node coverage."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import math
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any, cast

import pytest

ROOT = Path(__file__).resolve().parents[1]
TIMINGS_PATH = Path(__file__).with_name("backend_test_timings.json")
SHARD_IDS = ("shard-1", "shard-2", "shard-3", "shard-4", "shard-5")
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


class NodeIdCollector:
    """Capture collected pytest node IDs without running test bodies."""

    def __init__(self) -> None:
        self.node_ids: list[str] = []

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        self.node_ids = [item.nodeid for item in session.items]


def _load_timings() -> dict[str, float]:
    try:
        payload: Any = json.loads(TIMINGS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Could not read timing data at {TIMINGS_PATH}: {exc}") from exc

    if not isinstance(payload, dict):
        raise ValueError("Timing data must be a JSON object")
    raw_payload = cast(dict[str, object], payload)
    raw_timings_value = raw_payload.get("timings_seconds")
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


def _make_file_assignments(timings: dict[str, float]) -> dict[str, list[str]]:
    certificate_set = set(CERTIFICATE_FILES)
    assignments: dict[str, list[str]] = {shard_id: [] for shard_id in SHARD_IDS}
    loads = {shard_id: 0.0 for shard_id in SHARD_IDS}
    files = sorted(
        (path for path in timings if path not in certificate_set),
        key=lambda path: (-timings[path], path),
    )
    if not files:
        raise ValueError("Timing data contains no non-certificate test files")

    for path in files:
        shard_id = min(SHARD_IDS, key=lambda candidate: (loads[candidate], candidate))
        assignments[shard_id].append(path)
        loads[shard_id] += timings[path]

    for paths in assignments.values():
        paths.sort()
    return assignments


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


def _check_integrity() -> int:
    timings = _load_timings()
    assignments = _make_file_assignments(timings)
    node_ids = _collect_node_ids()
    expected_counts = Counter(node_ids)
    collected_files = {_test_file_for_node_id(node_id) for node_id in node_ids}
    missing_timing = sorted(collected_files - set(timings))
    missing_certificates = sorted(set(CERTIFICATE_FILES) - collected_files)
    unassigned_files = sorted(
        collected_files - set(CERTIFICATE_FILES) - {
            path for paths in assignments.values() for path in paths
        }
    )

    certificate_ids = [
        node_id for node_id in node_ids if _test_file_for_node_id(node_id) in CERTIFICATE_FILES
    ]
    shard_ids: dict[str, list[str]] = {}
    for shard_id, paths in assignments.items():
        assigned_files = set(paths)
        shard_ids[shard_id] = [
            node_id for node_id in node_ids if _test_file_for_node_id(node_id) in assigned_files
        ]

    combined = certificate_ids + [node_id for values in shard_ids.values() for node_id in values]
    actual_counts = Counter(combined)
    duplicate_count = sum(max(count - 1, 0) for count in actual_counts.values())
    missing_count = sum((expected_counts - actual_counts).values())
    extra_count = sum((actual_counts - expected_counts).values())
    passed = not (
        missing_timing
        or missing_certificates
        or unassigned_files
        or duplicate_count
        or missing_count
        or extra_count
    )

    print(f"SHARD_INTEGRITY={'PASS' if passed else 'FAIL'}")
    print(f"COLLECTED_TEST_NODE_IDS={len(node_ids)}")
    print(f"CERTIFICATE_TEST_NODE_IDS={len(certificate_ids)}")
    print(f"SHARDED_TEST_NODE_IDS={sum(map(len, shard_ids.values()))}")
    print(f"ASSIGNED_TEST_NODE_IDS={len(combined)}")
    print(f"DUPLICATE_TEST_NODE_IDS={duplicate_count}")
    print(f"MISSING_TEST_NODE_IDS={missing_count}")
    print(f"EXTRA_TEST_NODE_IDS={extra_count}")
    print(f"MISSING_TIMING_FILES={len(missing_timing)}")
    print(f"MISSING_CERTIFICATE_FILES={len(missing_certificates)}")
    print(f"UNASSIGNED_TEST_FILES={len(unassigned_files)}")

    for shard_id in SHARD_IDS:
        paths = assignments[shard_id]
        baseline_seconds = sum(timings[path] for path in paths)
        print(
            f"{shard_id}: files={len(paths)} node_ids={len(shard_ids[shard_id])} "
            f"baseline_seconds={baseline_seconds:.2f}"
        )

    for heading, paths in (
        ("MISSING_TIMING_PATH", missing_timing),
        ("MISSING_CERTIFICATE_PATH", missing_certificates),
        ("UNASSIGNED_TEST_PATH", unassigned_files),
    ):
        for path in paths:
            print(f"{heading}={path}")

    return 0 if passed else 1


def _run_pytest_files(paths: tuple[str, ...] | list[str]) -> int:
    if not paths:
        print("No pytest files were assigned", file=sys.stderr)
        return 2
    missing = [path for path in paths if not (ROOT / path).is_file()]
    if missing:
        for path in missing:
            print(f"::error::Assigned pytest file does not exist: {path}", file=sys.stderr)
        return 2
    launcher = ROOT / "tools/run_focused_pytest.sh"
    result = subprocess.run([str(launcher), *paths], cwd=ROOT, check=False)
    return result.returncode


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
    args = parser.parse_args()

    if args.check:
        return _check_integrity()

    if args.run_certificates:
        missing = [path for path in CERTIFICATE_FILES if not (ROOT / path).is_file()]
        if missing:
            for path in missing:
                print(f"::error::Certificate pytest file does not exist: {path}", file=sys.stderr)
            return 2
        for path in CERTIFICATE_FILES:
            print(f"CI_CERTIFICATE_PROCESS_START={path}", flush=True)
            result = subprocess.run(
                [str(ROOT / "tools/run_focused_pytest.sh"), path],
                cwd=ROOT,
                check=False,
            )
            if result.returncode != 0:
                return result.returncode
        return 0

    timings = _load_timings()
    assignments = _make_file_assignments(timings)
    assert args.run_shard is not None
    paths = assignments[args.run_shard]
    print(f"CI_TEST_SHARD={args.run_shard} FILES={len(paths)}", flush=True)
    return _run_pytest_files(paths)


if __name__ == "__main__":
    raise SystemExit(main())
