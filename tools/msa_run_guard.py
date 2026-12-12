"""Claim task and target run guards in the shared scratch directory."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import NoReturn
from zoneinfo import ZoneInfo

TAIPEI = ZoneInfo("Asia/Taipei")
ROOT_OVERRIDE_ENV = "MSA_RUN_GUARD_ROOT"
# The shared launcher feeds the origin/main blob on stdin from the primary
# checkout's tools directory, even when no guard file exists there.
REPOSITORY_ROOT = Path.cwd() if __file__ == "<stdin>" else Path(__file__).resolve().parents[1]


def _positive_integer(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive integer") from exc
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def _single_component(value: str, label: str) -> str:
    if not value or value in {".", ".."} or "\0" in value:
        raise ValueError(f"{label} must be a non-empty path component")
    if os.sep in value or (os.altsep is not None and os.altsep in value):
        raise ValueError(f"{label} must not contain a path separator")
    return value


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="msa_run_guard.py", description=__doc__, allow_abbrev=False
    )
    parser.add_argument("identifier", help="unique task code")
    parser.add_argument("--pr", type=_positive_integer, help="pull request number")
    parser.add_argument("--branch", help="shared Git branch")
    parser.add_argument("--goal", help="shared task target")
    parser.add_argument(
        "--check-only", action="store_true", help="check conflicts without claiming any guard"
    )
    return parser


def _taipei_now() -> datetime:
    return datetime.now(TAIPEI)


def _scratch_root(today: datetime) -> Path:
    override = os.environ.get(ROOT_OVERRIDE_ENV)
    if override is not None:
        if not override:
            raise ValueError(f"{ROOT_OVERRIDE_ENV} must not be empty")
        return Path(override).absolute()

    result = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=REPOSITORY_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or "git rev-parse failed"
        raise RuntimeError(detail)
    common_dir = Path(result.stdout.strip()).resolve()
    main_checkout = common_dir.parent
    date_key = today.strftime("%Y%m%d")
    return main_checkout / ".task-data" / "_scratch" / f"run-guard-{date_key}"


def _rollback_empty_directories(paths: list[Path]) -> None:
    for path in reversed(paths):
        with contextlib.suppress(OSError):
            # Never remove contents added by another process or partial metadata.
            os.rmdir(path)


def _print_existing(path: Path) -> None:
    print(f"EXISTS={path}")


def _run(args: argparse.Namespace) -> int:
    try:
        identifier = _single_component(args.identifier, "identifier")
        branch_component = (
            f"branch-{_single_component(args.branch.replace('/', '__'), 'branch')}"
            if args.branch is not None
            else None
        )
        goal_component = (
            f"goal-{_single_component(args.goal, 'goal')}" if args.goal is not None else None
        )
        components = [identifier]
        if args.pr is not None:
            components.append(f"pr-{args.pr}")
        if branch_component is not None:
            components.append(branch_component)
        if goal_component is not None:
            components.append(goal_component)
        components = list(dict.fromkeys(components))

        now = _taipei_now()
        root = _scratch_root(now)
        legacy_root = root.parent / f"run-guard-{now:%Y-%m-%d}"
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"ERROR={exc}", file=sys.stderr)
        return 1

    for directory in (legacy_root, root):
        if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
            print(f"ERROR=invalid guard directory: {directory}", file=sys.stderr)
            return 1
        for component in components:
            target = directory / component
            if os.path.lexists(target):
                _print_existing(target)
                return 3

    # A preview is never a reservation. Retain exclusive mkdir and rollback
    # below so two prompts that both passed preview cannot both proceed.
    if args.check_only:
        print(f"CHECK_ONLY={root} (not claimed)")
        return 0

    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"ERROR=cannot create guard root {root}: {exc}", file=sys.stderr)
        return 1

    created: list[Path] = []
    for component in components:
        legacy_path = legacy_root / component
        if os.path.lexists(legacy_path):
            _rollback_empty_directories(created)
            _print_existing(legacy_path)
            return 3

        target = root / component
        try:
            os.mkdir(target)
        except FileExistsError:
            _rollback_empty_directories(created)
            _print_existing(target)
            return 3
        except OSError as exc:
            _rollback_empty_directories(created)
            print(f"ERROR=cannot create guard {target}: {exc}", file=sys.stderr)
            return 1
        created.append(target)

    owner = {
        "created_at": now.isoformat(),
        "code": identifier,
        "pr": args.pr,
        "branch": args.branch,
        "goal": args.goal,
        "pid": os.getpid(),
    }
    for index, directory in enumerate(created):
        try:
            with (directory / "owner.json").open("x", encoding="utf-8") as owner_file:
                json.dump(owner, owner_file, ensure_ascii=False, sort_keys=True)
                owner_file.write("\n")
        except OSError as exc:
            _rollback_empty_directories(created[index:])
            print(f"ERROR=cannot write owner metadata in {directory}: {exc}", file=sys.stderr)
            return 1
        print(f"CREATED={directory}")
    return 0


def main() -> NoReturn:
    parser = _build_parser()
    args = parser.parse_args()
    raise SystemExit(_run(args))


if __name__ == "__main__":
    main()
