"""Run the CI certificate isolation contract for local pytest invocations too."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

from backend_test_shards import CERTIFICATE_FILES  # pyright: ignore[reportMissingTypeStubs]

if str(Path(__file__).resolve().parents[1]) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.msa_heavy_conditions import ConditionChecker

ROOT = Path(__file__).resolve().parents[1]
HEAVY_SLOT_TOOL = ROOT / "tools" / "msa_heavy_slot.py"
_GIB = 1024**3
_FOCUSED_MINIMUM_BYTES = 3 * _GIB


def _target_arguments(arguments: list[str]) -> list[str]:
    targets: list[str] = []
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if argument in ("-k", "-m"):
            index += 2
        elif argument.startswith("-"):
            index += 1
        else:
            targets.append(argument)
            index += 1
    return targets


def _should_use_heavy_slot(
    targets: list[str], environment: Mapping[str, str] | None = None
) -> bool:
    """Gate only architecture, full-suite, and broad file selections outside CI."""

    env = os.environ if environment is None else environment
    ci_value = env.get("CI", "").strip().lower()
    if ci_value not in ("", "0", "false", "no", "off"):
        return False
    if (
        env.get("MSA_HEAVY_SLOT_HELD") == "1"
        or env.get("MSA_HEAVY_SLOT_ATTEMPTED") == "1"
    ):
        return False

    tests_root = (ROOT / "tests").resolve()
    architecture_root = (tests_root / "architecture").resolve()
    selected_files: set[Path] = set()
    includes_architecture = False
    for target in targets:
        path_text = target.split("::", 1)[0]
        candidate = Path(path_text)
        path = candidate.resolve() if candidate.is_absolute() else (ROOT / candidate).resolve()
        if (
            path == tests_root
            or path.is_relative_to(architecture_root)
            or architecture_root.is_relative_to(path)
        ):
            includes_architecture = True

        if path.is_file():
            selected_files.add(path)
        elif path.is_dir():
            selected_files.update(file.resolve() for file in path.rglob("*.py"))

    return includes_architecture or len(selected_files) > 20


def _enter_heavy_slot(dispatch_arguments: list[str]) -> bool:
    command = [
        sys.executable,
        "-B",
        str(HEAVY_SLOT_TOOL),
        "run",
        "--label",
        f"focused-pytest-{os.getpid()}",
        "--wait-forever",
        "--require-free-gib",
        "3",
        "--",
        sys.executable,
        "-B",
        str(Path(__file__).resolve()),
        *dispatch_arguments,
    ]
    try:
        os.execvpe(sys.executable, command, os.environ.copy())
    except OSError as exc:
        print(
            f"WARNING: could not start heavy-slot wrapper: {exc}; refusing to start pytest",
            file=sys.stderr,
            flush=True,
        )
        return False
    return True


def _pytest_space_preflight(
    validated_temp_root: Path, *, include_reservations: bool = False
) -> str | None:
    """Check both pytest output volumes, then reserve-aware space before queueing."""
    root = ROOT.resolve(strict=True)
    destinations: dict[int, Path] = {}
    for destination in (root, validated_temp_root.resolve(strict=True)):
        destinations.setdefault(destination.stat().st_dev, destination)
    for destination in destinations.values():
        available = shutil.disk_usage(destination).free
        if available < _FOCUSED_MINIMUM_BYTES:
            return (
                "pytest disk budget refused (all tests need 3 GiB): "
                f"{available} bytes available, {_FOCUSED_MINIMUM_BYTES} bytes required "
                f"at {destination}"
            )
    if include_reservations:
        checker = ConditionChecker(
            {"free_gib": 3.0},
            project_root=root,
            jobs_root=root / ".task-data" / "_scratch" / "heavy-jobs",
            cwd=root,
            environment=os.environ,
            task_id=f"focused-pytest-{os.getpid()}",
        )
        result = checker.check(force_space=True)
        if not result.satisfied:
            return "pytest disk budget refused by space reservations: " + "; ".join(
                result.missing
            )
    return None


def _finish_basetemp(
    basetemp_argument: str,
    validated_temp_root_argument: str,
    *,
    all_groups_returned_zero: bool,
    keep_requested: bool,
) -> bool:
    """Remove only the exact basetemp created by the validated launcher."""
    reason: str | None = None
    basetemp = Path(basetemp_argument)

    if keep_requested:
        reason = "MSA_PYTEST_KEEP_BASETEMP=1"
    elif not all_groups_returned_zero:
        reason = "not every pytest group returned 0"
    elif os.environ.get("MSA_PYTEST_CREATED_BASETEMP") != basetemp_argument:
        reason = "basetemp does not match this run's mktemp output"
    elif not basetemp.is_absolute() or str(basetemp) != basetemp_argument:
        reason = "basetemp is not the exact absolute path supplied by mktemp"
    elif not basetemp.name.startswith("msa-pytest."):
        reason = "basetemp name does not start with msa-pytest."
    else:
        validated_temp_root = Path(validated_temp_root_argument)
        if (
            not validated_temp_root.is_absolute()
            or str(validated_temp_root) != validated_temp_root_argument
        ):
            reason = "validated system temp root is not an exact absolute path"
        elif basetemp.parent != validated_temp_root:
            reason = "basetemp is not directly beneath the validated system temp root"
        else:
            try:
                if validated_temp_root.resolve(strict=True) != validated_temp_root:
                    reason = "validated system temp root no longer resolves to itself"
                elif basetemp.parent.resolve(strict=True) != validated_temp_root:
                    reason = "basetemp parent is outside the validated system temp root"
                else:
                    basetemp_mode = basetemp.lstat().st_mode
                    if stat.S_ISLNK(basetemp_mode):
                        reason = "basetemp is a symbolic link"
                    elif not stat.S_ISDIR(basetemp_mode):
                        reason = "basetemp is not a directory"
            except OSError as exc:
                reason = f"could not verify basetemp safety: {exc}"

    if reason is not None:
        print(f"MSA_PYTEST_BASETEMP_CLEANUP_SKIPPED={reason}", flush=True)
        print(f"MSA_PYTEST_BASETEMP_KEPT={basetemp_argument}", flush=True)
        return False

    try:
        shutil.rmtree(basetemp)
    except OSError as exc:
        print(f"MSA_PYTEST_BASETEMP_CLEANUP_SKIPPED=removal failed: {exc}", flush=True)
        print(f"MSA_PYTEST_BASETEMP_KEPT={basetemp_argument}", flush=True)
        return False
    return True


def partition(arguments: list[str]) -> tuple[list[str], list[list[str]]]:
    """Keep options intact and assign each selected certificate to its own process."""
    options: list[str] = []
    targets: list[str] = []
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if argument in ("-k", "-m"):
            options.extend(arguments[index : index + 2])
            index += 2
        elif argument.startswith("-"):
            options.append(argument)
            index += 1
        else:
            targets.append(argument)
            index += 1

    remaining = list(targets)
    groups: list[list[str]] = []
    ignores: list[str] = []
    for certificate in CERTIFICATE_FILES:
        cert_path = ROOT / certificate
        if not cert_path.is_file():
            continue
        explicit = [
            target for target in targets if Path(target.split("::", 1)[0]).resolve() == cert_path
        ]
        included_by_directory = any(
            candidate.is_dir() and cert_path.is_relative_to(candidate)
            for target in targets
            for candidate in [Path(target.split("::", 1)[0]).resolve()]
        )
        if included_by_directory:
            groups.append([certificate])
            ignores.append(f"--ignore={certificate}")
        elif explicit:
            groups.append(explicit)
        else:
            continue
        remaining = [target for target in remaining if target not in explicit]
    if remaining:
        groups.append([*remaining, *ignores])
    return options, groups


def _group_environment(index: int, groups: list[list[str]]) -> dict[str, str]:
    group = groups[index]
    return {
        "MSA_PYTEST_GROUP_INDEX": str(index),
        "MSA_PYTEST_GROUP_COUNT": str(len(groups)),
        "MSA_PYTEST_GROUP_CERTIFICATE": (
            "1" if len(group) == 1 and group[0] in CERTIFICATE_FILES else "0"
        ),
    }


def main() -> int:
    if len(sys.argv) < 3:
        return 4

    basetemp_argument = sys.argv[1]
    validated_temp_root_argument = sys.argv[2]
    selected_targets = _target_arguments(sys.argv[3:])
    needs_heavy_slot = _should_use_heavy_slot(selected_targets)
    base = Path(basetemp_argument)
    if os.environ.get("MSA_HEAVY_SLOT_HELD") != "1":
        try:
            space_error = _pytest_space_preflight(
                Path(validated_temp_root_argument), include_reservations=needs_heavy_slot
            )
        except OSError as exc:
            space_error = f"pytest disk budget refused: could not verify available space: {exc}"
        if space_error is not None:
            print(space_error, file=sys.stderr, flush=True)
            return 4
    if needs_heavy_slot and not _enter_heavy_slot(sys.argv[1:]):
        return 75
    options, groups = partition(sys.argv[3:])
    if not groups:
        _finish_basetemp(
            basetemp_argument,
            validated_temp_root_argument,
            all_groups_returned_zero=False,
            keep_requested=os.environ.get("MSA_PYTEST_KEEP_BASETEMP") == "1",
        )
        return 4
    overall = 5
    all_groups_returned_zero = True
    for index, group in enumerate(groups):
        process_base = base if len(groups) == 1 else base / str(index)
        command = [
            sys.executable,
            "-B",
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "-p",
            "tools.msa_pytest_counts",
            f"--basetemp={process_base}",
            *options,
            *group,
        ]
        print(f"MSA_PYTEST_PROCESS={index} TARGETS={group}", flush=True)
        child_environment = os.environ.copy()
        child_environment.update(_group_environment(index, groups))
        rc = subprocess.run(command, cwd=ROOT, env=child_environment, check=False).returncode
        if rc == 5:
            all_groups_returned_zero = False
            continue
        if rc != 0:
            all_groups_returned_zero = False
            if rc != 1 or "-x" in options:
                _finish_basetemp(
                    basetemp_argument,
                    validated_temp_root_argument,
                    all_groups_returned_zero=False,
                    keep_requested=os.environ.get("MSA_PYTEST_KEEP_BASETEMP") == "1",
                )
                return rc
            overall = 1
        elif overall == 5:
            overall = 0
    _finish_basetemp(
        basetemp_argument,
        validated_temp_root_argument,
        all_groups_returned_zero=all_groups_returned_zero,
        keep_requested=os.environ.get("MSA_PYTEST_KEEP_BASETEMP") == "1",
    )
    return overall


if __name__ == "__main__":
    raise SystemExit(main())
