#!/usr/bin/env python3
"""Report registered Git worktree counts and location changes without scanning them.

The command reads one ``git worktree list --porcelain -z`` snapshot. It does not
inspect worktree contents, run per-worktree Git commands, or change repository
state. JSON output can be saved by the caller and supplied later with
``--previous`` to report population deltas.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from typing import cast

CommandRunner = Callable[..., subprocess.CompletedProcess[bytes]]

_COMMAND_TIMEOUT_SECONDS = 30
_SCHEMA = "msa-worktree-count/1"
_GIT_PREFIX = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false"]
_KNOWN_FIELDS = frozenset(
    {"worktree", "HEAD", "branch", "detached", "locked", "prunable", "bare"}
)


def _clean_git_environment() -> dict[str, str]:
    env = os.environ.copy()
    for variable in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        env.pop(variable, None)
    return env


def _default_command_runner(
    argv: list[str], *, cwd: Path, timeout: int
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        argv,
        cwd=cwd,
        capture_output=True,
        check=False,
        env=_clean_git_environment(),
        timeout=timeout,
    )


def _run(
    runner: CommandRunner,
    args: Sequence[str],
    *,
    cwd: Path,
) -> subprocess.CompletedProcess[bytes]:
    argv = [*_GIT_PREFIX, *args]
    try:
        completed = runner(argv, cwd=cwd, timeout=_COMMAND_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"could not run {' '.join(argv)}: {exc}") from exc
    if completed.returncode != 0:
        detail = os.fsdecode(completed.stderr).strip() or os.fsdecode(completed.stdout).strip()
        raise RuntimeError(
            f"command failed ({completed.returncode}): {' '.join(argv)}"
            + (f": {detail}" if detail else "")
        )
    return completed


def _absolute_lexical_path(value: str | Path) -> Path:
    path = Path(value)
    if not path.is_absolute():
        raise ValueError(f"path is not absolute: {value}")
    return Path(os.path.normpath(os.fspath(path)))


def _primary_checkout(repo_path: Path, runner: CommandRunner) -> Path:
    result = _run(
        runner,
        ["rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=repo_path,
    )
    common_dir_text = os.fsdecode(result.stdout).strip()
    common_dir = Path(common_dir_text)
    if not common_dir.is_absolute() or common_dir.name != ".git":
        raise RuntimeError(f"cannot locate a non-bare primary checkout from {common_dir_text!r}")
    return _absolute_lexical_path(common_dir.parent)


def parse_porcelain(output: bytes) -> list[dict[str, object]]:
    """Parse Git's NUL-delimited worktree porcelain, rejecting incomplete records."""
    records: list[dict[str, object]] = []
    fields: dict[str, str | bool] = {}

    def finish_record() -> None:
        if not fields:
            return
        raw_path = fields.get("worktree")
        if not isinstance(raw_path, str) or not raw_path:
            raise ValueError("worktree record is missing its path")
        path = _absolute_lexical_path(raw_path)
        bare = fields.get("bare") is True
        head = fields.get("HEAD")
        if not bare and (not isinstance(head, str) or not head):
            raise ValueError(f"worktree record is missing HEAD: {raw_path}")
        raw_branch = fields.get("branch")
        branch: str | None = None
        if isinstance(raw_branch, str):
            if not raw_branch.startswith("refs/heads/") or len(raw_branch) == len("refs/heads/"):
                raise ValueError(f"invalid branch ref in worktree record: {raw_branch!r}")
            branch = raw_branch.removeprefix("refs/heads/")
        detached = fields.get("detached") is True
        if branch is not None and detached:
            raise ValueError(f"worktree record is both attached and detached: {raw_path}")
        records.append(
            {
                "path": os.fspath(path),
                "head": head if isinstance(head, str) else None,
                "branch": branch,
                "detached": detached,
                "locked": fields.get("locked") is not None,
                "prunable": fields.get("prunable") is not None,
                "bare": bare,
            }
        )

    for raw_token in output.split(b"\0"):
        if not raw_token:
            finish_record()
            fields = {}
            continue
        token = os.fsdecode(raw_token)
        key, separator, value = token.partition(" ")
        if key not in _KNOWN_FIELDS:
            raise ValueError(f"unknown field in worktree porcelain: {key!r}")
        if key in fields:
            raise ValueError(f"duplicate {key!r} field in worktree porcelain")
        if key == "worktree":
            if not separator or not value:
                raise ValueError("worktree field has no path")
            if fields:
                raise ValueError("worktree record started before the previous record ended")
            fields[key] = value
        elif key in {"detached", "locked", "prunable", "bare"}:
            fields[key] = True
        else:
            if not separator or not value:
                raise ValueError(f"{key} field has no value")
            if not fields:
                raise ValueError(f"{key} field appeared before a worktree path")
            fields[key] = value

    finish_record()
    if not records:
        raise ValueError("git worktree list returned no records")
    paths = [cast(str, row["path"]) for row in records]
    if len(paths) != len(set(paths)):
        raise ValueError("git worktree list returned duplicate paths")
    return records


def _location(path: str, primary_checkout: Path) -> str:
    worktree_path = _absolute_lexical_path(path)
    if worktree_path == primary_checkout:
        return "main_checkout"
    try:
        relative = worktree_path.relative_to(primary_checkout)
    except ValueError:
        try:
            sibling_relative = worktree_path.relative_to(primary_checkout.parent)
        except ValueError:
            return "external/other"
        if not sibling_relative.parts:
            return "external/other"
        return f"external/{sibling_relative.parts[0]}"
    if not relative.parts:
        return "main_checkout"
    return f"inside_main_checkout/{relative.parts[0]}"


def _location_group(location: str) -> str:
    if location == "main_checkout":
        return "main_checkout"
    if location.startswith("inside_main_checkout/"):
        return "inside_main_checkout"
    return "external"


def _count_int(value: object, *, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"previous snapshot {field} must be a nonnegative integer")
    return value


def _load_previous(path: Path, current_root: Path) -> dict[str, object]:
    try:
        parsed: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read previous snapshot {path}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("previous snapshot must be a JSON object")
    previous = cast(dict[str, object], parsed)
    if previous.get("schema") != _SCHEMA:
        raise ValueError(f"previous snapshot schema must be {_SCHEMA}")
    raw_root = previous.get("repository_root")
    if not isinstance(raw_root, str) or _absolute_lexical_path(raw_root) != current_root:
        raise ValueError("previous snapshot repository_root does not match this checkout")
    total = _count_int(previous.get("total_worktrees"), field="total_worktrees")
    observed_at = previous.get("observed_at_utc")
    if not isinstance(observed_at, str) or not observed_at:
        raise ValueError("previous snapshot observed_at_utc must be a nonempty string")
    raw_locations = previous.get("location_counts")
    if not isinstance(raw_locations, Mapping):
        raise ValueError("previous snapshot location_counts must be an object")
    locations: dict[str, int] = {}
    location_items = cast(Mapping[object, object], raw_locations).items()
    for key_value, count_value in location_items:
        if not isinstance(key_value, str) or not key_value:
            raise ValueError("previous snapshot location_counts keys must be nonempty strings")
        locations[key_value] = _count_int(count_value, field=f"location_counts[{key_value}]")
    if sum(locations.values()) != total:
        raise ValueError("previous snapshot location counts do not equal total_worktrees")
    return {
        "observed_at_utc": observed_at,
        "total_worktrees": total,
        "location_counts": locations,
    }


def collect_report(
    repo_path: Path,
    *,
    target: int = 102,
    previous_path: Path | None = None,
    command_runner: CommandRunner = _default_command_runner,
) -> dict[str, object]:
    """Build one count snapshot and optional deltas without inspecting tree contents."""
    if isinstance(target, bool) or target < 0:
        raise ValueError("target must be a nonnegative integer")
    started = perf_counter()
    repo_path = _absolute_lexical_path(repo_path)
    primary_checkout = _primary_checkout(repo_path, command_runner)
    porcelain = _run(
        command_runner,
        ["worktree", "list", "--porcelain", "-z"],
        cwd=primary_checkout,
    )
    worktrees = parse_porcelain(porcelain.stdout)
    location_counts: dict[str, int] = {}
    group_counts = {"main_checkout": 0, "inside_main_checkout": 0, "external": 0}
    flags = {"detached": 0, "locked": 0, "prunable": 0, "bare": 0}
    for worktree in worktrees:
        location = _location(cast(str, worktree["path"]), primary_checkout)
        location_counts[location] = location_counts.get(location, 0) + 1
        group_counts[_location_group(location)] += 1
        for flag in flags:
            flags[flag] += int(worktree[flag] is True)
    total = len(worktrees)
    if sum(location_counts.values()) != total or sum(group_counts.values()) != total:
        raise RuntimeError("worktree location counts do not equal the porcelain record count")

    observed_at = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    report: dict[str, object] = {
        "schema": _SCHEMA,
        "observed_at_utc": observed_at,
        "repository_root": os.fspath(primary_checkout),
        "source": "git worktree list --porcelain -z",
        "total_worktrees": total,
        "target": target,
        "target_status": {
            "at_or_below_target": total <= target,
            "over_target_by": max(0, total - target),
            "remaining_to_target": max(0, target - total),
        },
        "location_counts": dict(sorted(location_counts.items())),
        "location_groups": group_counts,
        "flags": flags,
    }
    if previous_path is not None:
        previous = _load_previous(previous_path, primary_checkout)
        previous_locations = cast(dict[str, int], previous["location_counts"])
        delta_locations = {
            key: location_counts.get(key, 0) - previous_locations.get(key, 0)
            for key in sorted(location_counts.keys() | previous_locations.keys())
        }
        previous_total = cast(int, previous["total_worktrees"])
        previous_groups = {"main_checkout": 0, "inside_main_checkout": 0, "external": 0}
        for location, count in previous_locations.items():
            previous_groups[_location_group(location)] += count
        report["previous"] = {
            "observed_at_utc": previous["observed_at_utc"],
            "total_worktrees": previous_total,
        }
        report["delta"] = {
            "total_worktrees": total - previous_total,
            "location_counts": delta_locations,
            "location_groups": {
                group: group_counts[group] - previous_groups[group] for group in group_counts
            },
        }
    else:
        report["previous"] = None
        report["delta"] = None
    report["elapsed_seconds"] = round(perf_counter() - started, 6)
    return report


def _nonnegative_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a nonnegative integer") from exc
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be a nonnegative integer")
    return parsed


def _format_human(report: Mapping[str, object]) -> str:
    groups = cast(dict[str, int], report["location_groups"])
    flags = cast(dict[str, int], report["flags"])
    target_status = cast(dict[str, object], report["target_status"])
    lines = [
        f"Worktrees: {report['total_worktrees']}",
        f"Target: <= {report['target']} (over by {target_status['over_target_by']})",
        "Locations: "
        + ", ".join(f"{name}={groups[name]}" for name in groups),
        "Flags: " + ", ".join(f"{name}={count}" for name, count in flags.items()),
        "Location counts:",
    ]
    location_counts = cast(dict[str, int], report["location_counts"])
    lines.extend(f"  {name}: {count}" for name, count in location_counts.items())
    delta = report["delta"]
    if isinstance(delta, dict):
        lines.append(
            f"Change since {cast(dict[str, object], report['previous'])['observed_at_utc']}: "
            f"{cast(dict[str, object], delta)['total_worktrees']:+} worktrees"
        )
        delta_locations = cast(dict[str, int], cast(dict[str, object], delta)["location_counts"])
        lines.extend(
            f"  change {name}: {change:+}" for name, change in delta_locations.items() if change
        )
    else:
        lines.append("Change: no previous snapshot")
    lines.append(f"Elapsed: {report['elapsed_seconds']} s")
    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Count registered worktrees from one porcelain snapshot; "
            "never inspect or delete them."
        ),
        allow_abbrev=False,
    )
    parser.add_argument("--json", action="store_true", help="write a JSON snapshot to stdout")
    parser.add_argument(
        "--previous",
        "--previous-snapshot",
        dest="previous",
        type=Path,
        help="compare with a prior JSON snapshot from this tool",
    )
    parser.add_argument(
        "--target",
        type=_nonnegative_int,
        default=102,
        metavar="COUNT",
        help="advisory worktree target (default: 102; no deletion or enforcement)",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    command_runner: CommandRunner = _default_command_runner,
    cwd: Path | None = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = collect_report(
            cwd if cwd is not None else Path.cwd(),
            target=args.target,
            previous_path=args.previous,
            command_runner=command_runner,
        )
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, ensure_ascii=True, indent=2, sort_keys=True))
    else:
        sys.stdout.write(_format_human(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
