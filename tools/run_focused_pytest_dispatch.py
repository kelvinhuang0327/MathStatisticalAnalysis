"""Run the CI certificate isolation contract for local pytest invocations too."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from backend_test_shards import CERTIFICATE_FILES

ROOT = Path(__file__).resolve().parents[1]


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


def main() -> int:
    base = Path(sys.argv[1])
    options, groups = partition(sys.argv[2:])
    if not groups:
        return 4
    overall = 5
    for index, group in enumerate(groups):
        process_base = base if len(groups) == 1 else base / str(index)
        command = [
            sys.executable,
            "-B",
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            f"--basetemp={process_base}",
            *options,
            *group,
        ]
        print(f"MSA_PYTEST_PROCESS={index} TARGETS={group}", flush=True)
        rc = subprocess.run(command, cwd=ROOT, check=False).returncode
        if rc == 5:
            continue
        if rc != 0:
            if rc != 1 or "-x" in options:
                return rc
            overall = 1
        elif overall == 5:
            overall = 0
    return overall


if __name__ == "__main__":
    raise SystemExit(main())
