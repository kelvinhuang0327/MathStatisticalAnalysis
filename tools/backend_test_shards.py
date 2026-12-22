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
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import pytest

try:
    from tools.msa_shard_evidence import build_wrapper_record
except ModuleNotFoundError as exc:
    if exc.name != "tools":
        raise
    from msa_shard_evidence import build_wrapper_record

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
DEFAULT_TEST_FILE_SECONDS = 1.0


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
) -> ShardPlan:
    certificate_set = set(CERTIFICATE_FILES)
    current_files = set(test_files)
    assignments: dict[str, list[str]] = {shard_id: [] for shard_id in SHARD_IDS}
    loads = {shard_id: 0.0 for shard_id in SHARD_IDS}
    known_files = current_files - certificate_set - defaulted_files
    known_files.intersection_update(timings)
    untimed_files = tuple(sorted(current_files - certificate_set - known_files))
    stale_timing_files = tuple(sorted((set(timings) | defaulted_files) - current_files))
    known_durations = [timings[path] for path in known_files]
    default_seconds = (
        float(statistics.median(known_durations)) if known_durations else DEFAULT_TEST_FILE_SECONDS
    )

    for path in sorted(known_files, key=lambda path: (-timings[path], path)):
        shard_id = min(SHARD_IDS, key=lambda candidate: (loads[candidate], candidate))
        assignments[shard_id].append(path)
        loads[shard_id] += timings[path]

    for path in untimed_files:
        shard_id = min(SHARD_IDS, key=lambda candidate: (loads[candidate], candidate))
        assignments[shard_id].append(path)
        loads[shard_id] += default_seconds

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


def check_integrity(
    node_ids: list[str] | None = None,
    timing_payload: dict[str, Any] | None = None,
) -> int:
    if timing_payload is None:
        timing_payload = _load_timing_payload()
    timings = _load_timings(timing_payload)
    defaulted_files = _load_defaulted_files(timing_payload)
    if node_ids is None:
        node_ids = _collect_node_ids()
    collected_files = {_test_file_for_node_id(node_id) for node_id in node_ids}
    plan = build_assignment_plan(timings, collected_files, defaulted_files)
    expected_counts = Counter(node_ids)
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
    print(f"DUPLICATE_TEST_NODE_IDS={duplicate_count}")
    print(f"MISSING_TEST_NODE_IDS={missing_count}")
    print(f"EXTRA_TEST_NODE_IDS={extra_count}")
    print(f"MISSING_CERTIFICATE_FILES={len(missing_certificates)}")
    _report_timing_differences(plan)

    for shard_id in SHARD_IDS:
        paths = plan.assignments[shard_id]
        baseline_seconds = sum(
            timings[path]
            if path in timings and path not in defaulted_files
            else plan.default_seconds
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
            "collected_node_count": len(node_ids),
            "certificate_node_count": len(certificate_ids),
            "certificate_files": certificate_files,
            "shards": [
                {
                    "shard": shard_id,
                    "collected_node_count": len(shard_ids[shard_id]),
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
        print("No pytest files were assigned", file=sys.stderr)
        return 2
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
        if "tools.backend_test_durations" not in configured_plugins:
            configured_plugins.append("tools.backend_test_durations")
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
    new_timings: dict[str, float] = {}
    new_defaulted: dict[str, float] = {}
    certificate_set = set(CERTIFICATE_FILES)
    for path in sorted(collected_files):
        if path in certificate_set:
            if path in timings:
                new_timings[path] = timings[path]
            continue
        if path in plan.untimed_files:
            new_timings[path] = plan.default_seconds
            new_defaulted[path] = plan.default_seconds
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
    TIMINGS_PATH.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    _report_timing_differences(plan)
    print(f"TIMING_FILE_REFRESHED={TIMINGS_PATH}")
    print(f"STALE_TIMING_FILES_REMOVED={len(plan.stale_timing_files)}")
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
        action="store_true",
        help="refresh the timing inventory; new files receive the current median estimate",
    )
    args = parser.parse_args()

    if args.check:
        return check_integrity()

    if args.refresh_timings:
        return _refresh_timings()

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
    test_files = {_test_file_for_node_id(node_id) for node_id in node_ids}
    plan = build_assignment_plan(timings, test_files, defaulted_files)
    _report_timing_differences(plan)
    paths = plan.assignments[args.run_shard]
    print(f"CI_TEST_SHARD={args.run_shard} FILES={len(paths)}", flush=True)
    return run_pytest_files(paths, shard_id=args.run_shard)


if __name__ == "__main__":
    raise SystemExit(main())
