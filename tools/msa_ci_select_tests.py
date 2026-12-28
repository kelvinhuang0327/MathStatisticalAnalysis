"""Select PR backend test files conservatively; emit full-suite reasons on uncertainty."""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

try:
    from tools.msa_import_dependents import ImportGraphError, affected_files
except ModuleNotFoundError as error:
    if error.name != "tools":
        raise
    from msa_import_dependents import ImportGraphError, affected_files

REPO_ROOT = Path(__file__).resolve().parents[1]
SELECTOR_PATH = "tools/msa_ci_select_tests.py"
SHARD_PATHS = {
    "tools/backend_test_shards.py",
    "tools/backend_shard_config.py",
    "tools/msa_ci_shard_gate.py",
    "tools/msa_import_dependents.py",
    "tools/msa_shard_evidence.py",
}
PROJECT_WIDE_PATHS = {"pyproject.toml", "uv.lock", "pytest.ini", "tox.ini"}
CERTIFICATE_FILES = {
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
}
SHARD_IDS = tuple(f"shard-{index}" for index in range(1, 7))


def _git(*args: str) -> bytes:
    result = subprocess.run(
        ["git", "-C", str(REPO_ROOT), *args], check=False, capture_output=True
    )
    if result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git {' '.join(args)} failed: {detail}")
    return result.stdout


def _changes(base: str, head: str) -> list[tuple[str, str, str | None]]:
    output = _git("diff", "--name-status", "-z", "--find-renames", base, head, "--")
    fields = [item.decode("utf-8") for item in output.split(b"\0") if item]
    changes: list[tuple[str, str, str | None]] = []
    index = 0
    while index < len(fields):
        status = fields[index]
        index += 1
        if status.startswith(("R", "C")):
            if index + 1 >= len(fields):
                raise RuntimeError("git returned a truncated rename/copy record")
            old_path, new_path = fields[index : index + 2]
            changes.append((status[0], old_path, new_path))
            index += 2
        else:
            if index >= len(fields):
                raise RuntimeError("git returned a truncated change record")
            changes.append((status, fields[index], None))
            index += 1
    return changes


def _is_pytest_file(path: str) -> bool:
    name = Path(path).name
    return path.startswith("tests/") and (
        (name.startswith("test_") and name.endswith(".py")) or name.endswith("_test.py")
    )


def _all_test_files(treeish: str = "HEAD") -> list[str]:
    paths = _git("ls-tree", "-r", "--name-only", treeish, "--", "tests").decode(
        "utf-8"
    )
    return sorted(path for path in paths.splitlines() if _is_pytest_file(path))


def _tests_mentioning(treeish: str, text: str) -> set[str]:
    result = subprocess.run(
        [
            "git",
            "-C",
            str(REPO_ROOT),
            "grep",
            "-I",
            "-l",
            "-F",
            "-e",
            text,
            treeish,
            "--",
            "tests",
        ],
        check=False,
        capture_output=True,
    )
    if result.returncode == 1:
        return set()
    if result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git grep for test references failed: {detail}")
    prefix = treeish.encode("utf-8") + b":"
    return {
        path
        for line in result.stdout.splitlines()
        if line.startswith(prefix)
        for path in (line.removeprefix(prefix).decode("utf-8"),)
        if _is_pytest_file(path)
    }


def _fallback(
    reason: str, changed_paths: list[str], *, treeish: str = "HEAD"
) -> dict[str, Any]:
    tests = _all_test_files(treeish)
    return {
        "schema_version": 1,
        "run_all": True,
        "reason": reason,
        "changed_paths": changed_paths,
        "tests": [{"path": path, "reasons": ["full-suite fallback: " + reason]} for path in tests],
        "shards": _shards_for(tests, treeish=treeish),
    }


def _shards_for(test_files: list[str], *, treeish: str = "HEAD") -> dict[str, list[str]]:
    try:
        payload = json.loads(_git("show", f"{treeish}:tools/backend_test_timings.json"))
        raw_timings = payload["timings_seconds"]
        if not isinstance(raw_timings, dict):
            raise ValueError("timings_seconds is not an object")
        raw_timing_rows = cast(dict[object, object], raw_timings)
        timings: dict[str, float] = {}
        for path, value in raw_timing_rows.items():
            if (
                isinstance(path, str)
                and isinstance(value, (int, float))
                and not isinstance(value, bool)
            ):
                timings[path] = float(value)
        raw_defaulted = payload.get("defaulted_seconds", {})
        defaulted: set[str] = (
            {
                key
                for key in cast(dict[object, object], raw_defaulted)
                if isinstance(key, str)
            }
            if isinstance(raw_defaulted, dict)
            else set()
        )
        current = set(test_files) - CERTIFICATE_FILES
        known_files = (current - defaulted) & set(timings)
        untimed_files = sorted(current - known_files)
        known = [timings[path] for path in known_files]
        default_seconds = float(statistics.median(known)) if known else 1.0
    except (OSError, KeyError, TypeError, ValueError, RuntimeError, json.JSONDecodeError):
        return {
            shard: sorted(test_files) if index == 0 else []
            for index, shard in enumerate(SHARD_IDS)
        }
    assignments: dict[str, list[str]] = {shard: [] for shard in SHARD_IDS}
    loads = {shard: 0.0 for shard in SHARD_IDS}
    for path in sorted(known_files, key=lambda item: (-timings[item], item)):
        shard = min(SHARD_IDS, key=lambda item: (loads[item], len(assignments[item]), item))
        assignments[shard].append(path)
        loads[shard] += timings[path]
    for path in untimed_files:
        duration = timings.get(path, default_seconds)
        if path in defaulted and duration == 0:
            duration = default_seconds
        if duration == 0:
            shard = min(
                SHARD_IDS,
                key=lambda item: (len(assignments[item]), loads[item], item),
            )
        else:
            shard = min(SHARD_IDS, key=lambda item: (loads[item], len(assignments[item]), item))
        assignments[shard].append(path)
        loads[shard] += duration
    for paths in assignments.values():
        paths.sort()
    return assignments


def select_tests(base: str, head: str, *, full_ci: bool = False) -> dict[str, Any]:
    try:
        changes = _changes(base, head)
        changed_paths = sorted(
            {
                path
                for _status, old_path, new_path in changes
                for path in (old_path, new_path)
                if path
            }
        )
        if full_ci:
            return _fallback(
                "full suite explicitly required by event or full-ci label",
                changed_paths,
                treeish=head,
            )
        for status, old_path, new_path in changes:
            current = new_path or old_path
            if status.startswith("D") or status.startswith("R"):
                return _fallback(
                    f"deleted or renamed path: {old_path}", changed_paths, treeish=head
                )
            if current.startswith(".github/"):
                return _fallback(
                    f"CI configuration changed: {current}", changed_paths, treeish=head
                )
            if current in PROJECT_WIDE_PATHS:
                return _fallback(
                    f"shared Python/test configuration changed: {current}",
                    changed_paths,
                    treeish=head,
                )
            if current in SHARD_PATHS or current == SELECTOR_PATH:
                return _fallback(
                    f"test selection or sharding tool changed: {current}",
                    changed_paths,
                    treeish=head,
                )
            if Path(current).name == "conftest.py":
                return _fallback(
                    f"pytest conftest changed: {current}", changed_paths, treeish=head
                )
            if current.startswith("tests/architecture/"):
                return _fallback(
                    f"architecture test changed: {current}", changed_paths, treeish=head
                )
            if current.startswith("tests/") and not current.endswith(".py"):
                return _fallback(
                    f"test fixture or sample changed: {current}", changed_paths, treeish=head
                )
            if current == "AGENTS.md":
                continue
            if not current.endswith(".py"):
                return _fallback(
                    f"non-Python dependency cannot be traced: {current}",
                    changed_paths,
                    treeish=head,
                )
            if not current.startswith(("src/", "tests/", "tools/")):
                return _fallback(
                    f"Python path outside analyzed roots: {current}", changed_paths, treeish=head
                )

        agents_changed = any(
            status.startswith(("A", "M", "T")) and (new_path or old_path) == "AGENTS.md"
            for status, old_path, new_path in changes
        )
        python_changes = [
            old_path
            for status, old_path, new_path in changes
            if status.startswith(("A", "M", "T")) and (new_path or old_path).endswith(".py")
        ]
        if not python_changes and not agents_changed:
            return _fallback("no safely analyzable Python changes", changed_paths, treeish=head)

        selected: dict[str, set[str]] = {}
        tests = set(_all_test_files(head))
        if agents_changed:
            agents_matches = _tests_mentioning(head, "AGENTS.md") & tests
            if not agents_matches:
                return _fallback(
                    "no test reader could be traced for AGENTS.md",
                    changed_paths,
                    treeish=head,
                )
            for test in sorted(agents_matches):
                selected.setdefault(test, set()).add("test source mentions AGENTS.md")
        for path in python_changes:
            if path in tests:
                selected.setdefault(path, set()).add(f"test file changed: {path}")
        if python_changes:
            depended = affected_files(REPO_ROOT, python_changes, treeish=head)
            for path in sorted(depended & tests):
                selected.setdefault(path, set()).add(
                    "imports changed module (transitive import graph)"
                )
            # Imports miss string-based loaders. Match each changed module spelling in
            # committed test text; a positive match adds that test, and an empty result
            # fails closed because the module may be loaded through an opaque registry.
            for source in python_changes:
                module = source[:-3].replace("/", ".")
                aliases = {module, Path(source).name, Path(source).stem}
                matches: set[str] = set()
                for alias in aliases:
                    if alias:
                        matches.update(_tests_mentioning(head, alias) & tests)
                for test in matches:
                    selected.setdefault(test, set()).add(
                        f"test source mentions changed module {source} (dynamic-load safeguard)"
                    )
                if source not in tests and not (depended & tests) and not matches:
                    return _fallback(
                        f"no test reader could be traced for changed module: {source}",
                        changed_paths,
                        treeish=head,
                    )
        for path in sorted(test for test in tests if test.startswith("tests/architecture/")):
            selected.setdefault(path, set()).add("architecture test suite runs on every PR")
        if not selected:
            return _fallback("affected test set is empty or uncertain", changed_paths, treeish=head)
        reason = (
            "affected tests traced from changed Python files and AGENTS.md"
            if python_changes and agents_changed
            else "affected tests traced from AGENTS.md"
            if agents_changed
            else "affected tests traced from changed Python files"
        )
        return {
            "schema_version": 1,
            "run_all": False,
            "reason": reason,
            "changed_paths": changed_paths,
            "tests": [
                {"path": path, "reasons": sorted(reasons)}
                for path, reasons in sorted(selected.items())
            ],
            "shards": _shards_for(sorted(selected), treeish=head),
        }
    except (OSError, UnicodeError, RuntimeError, ImportGraphError) as error:
        try:
            return _fallback(f"analysis failed closed: {error}", [], treeish=head)
        except RuntimeError:
            return {
                "schema_version": 1,
                "run_all": True,
                "reason": f"analysis failed and full test inventory unavailable: {error}",
                "changed_paths": [],
                "tests": [],
                "shards": {shard: [] for shard in SHARD_IDS},
            }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True, help="base commit or ref")
    parser.add_argument("--head", required=True, help="PR head commit or ref")
    parser.add_argument("--full-ci", action="store_true", help="force a full backend test suite")
    args = parser.parse_args(argv)
    report = select_tests(args.base, args.head, full_ci=args.full_ci)
    report = json.loads(json.dumps(report, sort_keys=True))
    print(json.dumps(report, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    if report["run_all"] and not report["tests"]:
        print(
            "::error::Full test inventory is unavailable; refusing an empty CI selection.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
