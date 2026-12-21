"""Run the CI certificate isolation contract for local pytest invocations too."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

from backend_test_shards import CERTIFICATE_FILES

ROOT = Path(__file__).resolve().parents[1]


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
    base = Path(basetemp_argument)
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
