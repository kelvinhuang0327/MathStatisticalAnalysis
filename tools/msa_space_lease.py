#!/usr/bin/env python3
"""Reserve a share of available data-volume space for heavy tasks."""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import math
import os
import re
import stat
import subprocess
import sys
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import NotRequired, TypedDict, cast

if __package__:
    from .msa_space_snapshot import (  # pyright: ignore[reportPrivateUsage]
        _read_available_bytes,  # pyright: ignore[reportPrivateUsage]
        private_size_for_path,
    )
else:
    from msa_space_snapshot import (  # pyright: ignore[reportPrivateUsage]
        _read_available_bytes,  # pyright: ignore[reportPrivateUsage]
        private_size_for_path,
    )

DEFAULT_ROOT = Path(
    "/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis/.task-data/_scratch/space-leases"
)
_ALLOWED_PATH_ROOTS = (
    DEFAULT_ROOT.parent,
    DEFAULT_ROOT.parents[3] / ".task-worktrees",
)
_APFS_CLONE_HOLDER_SUFFIX = ".holder.json"
_APFS_CLONE_EXIT = 6
_APFS_CLONE_PATH_GUIDANCE = (
    "--path 只列本任務新增的輸出資料夾\uff0c複本放在另一個不列入 --path 的資料夾\uff0c"
    "另外用 df 監看。"
)
GIB = 1024**3
TAIPEI = dt.timezone(dt.timedelta(hours=8))
_MAX_LEASE_BYTES = sys.maxsize


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> object:
    raise ValueError(f"invalid JSON numeric constant: {value}")


class Lease(TypedDict):
    code: str
    need_gib: float
    pid: int | None
    created_at: str
    expires_at: str
    paths: NotRequired[list[str]]


@dataclass(frozen=True)
class ReservationDecision:
    active_leases: tuple[Lease, ...]
    reserved_gib: float
    available_gib: float
    requested_gib: float
    remaining_gib: float
    available_bytes: int
    reserved_bytes: int | None
    requested_bytes: int | None
    remaining_bytes: int | None
    insufficient_bytes: int | None
    max_heavy: int
    allowed: bool
    reason: str


class _AllocationSize(int):
    fallback_files: int

    def __new__(cls, value: int, fallback_files: int) -> _AllocationSize:
        result = int.__new__(cls, value)
        result.fallback_files = fallback_files
        return result


def _now_taipei() -> dt.datetime:
    return dt.datetime.now(TAIPEI)


def _gib_bytes(value: float) -> int | None:
    byte_count = value * GIB
    if not math.isfinite(byte_count):
        return None
    return math.ceil(byte_count)


def _reservation_decision(
    active_leases: list[Lease],
    available_bytes: int,
    need_gib: float,
    max_heavy: int,
    usage_by_lease: dict[int, tuple[int, int]] | None = None,
) -> ReservationDecision:
    """Decide capacity from the lease state and the latest disk snapshot."""

    def used_gib(lease: Lease) -> float:
        if usage_by_lease is None:
            return _lease_used_gib(lease)
        if not lease.get("paths"):
            return 0.0
        usage = usage_by_lease.get(id(lease))
        if usage is None:
            raise ValueError("preview usage snapshot is incomplete")
        return usage[0] / GIB

    reserved_gib = sum(max(lease["need_gib"] - used_gib(lease), 0.0) for lease in active_leases)
    available_gib = available_bytes / GIB
    remaining_gib = available_gib - reserved_gib
    enough_space = not (remaining_gib < need_gib)
    has_slot = len(active_leases) < max_heavy

    if enough_space and has_slot:
        reason = "AVAILABLE"
    elif not enough_space and not has_slot:
        reason = "INSUFFICIENT_SPACE_AND_MAX_PARALLEL"
    elif not enough_space:
        reason = "INSUFFICIENT_SPACE"
    else:
        reason = "MAX_PARALLEL"

    reserved_bytes = _gib_bytes(reserved_gib)
    requested_bytes = _gib_bytes(need_gib)
    remaining_bytes = available_bytes - reserved_bytes if reserved_bytes is not None else None
    insufficient_bytes = (
        max(0, requested_bytes - remaining_bytes)
        if requested_bytes is not None and remaining_bytes is not None
        else None
    )
    return ReservationDecision(
        active_leases=tuple(active_leases),
        reserved_gib=reserved_gib,
        available_gib=available_gib,
        requested_gib=need_gib,
        remaining_gib=remaining_gib,
        available_bytes=available_bytes,
        reserved_bytes=reserved_bytes,
        requested_bytes=requested_bytes,
        remaining_bytes=remaining_bytes,
        insufficient_bytes=insufficient_bytes,
        max_heavy=max_heavy,
        allowed=enough_space and has_slot,
        reason=reason,
    )


def _code(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value):
        raise argparse.ArgumentTypeError("code must be a single safe filename")
    return value


def _positive_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("must be a positive finite number")
    return number


def _positive_int(value: str) -> int:
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def _validated_path(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        raise ValueError("path must be an absolute path")
    try:
        resolved = path.resolve(strict=False)
        allowed_roots = tuple(root.resolve(strict=False) for root in _ALLOWED_PATH_ROOTS)
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"cannot resolve path: {value}") from exc
    if not any(root in resolved.parents for root in allowed_roots):
        raise ValueError(
            "path must be beneath the project .task-data/_scratch or workspace .task-worktrees"
        )
    return resolved


def _path_argument(value: str) -> str:
    try:
        return str(_validated_path(value))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _allocated_bytes(paths: list[str]) -> _AllocationSize:
    """Measure private bytes, falling back to allocated blocks for regular files.

    APFS shared blocks between multiple clones count toward none of the clones;
    the ``check --floor-gib`` available-space floor guards against that case.
    Directories and symlinks retain their allocated-block accounting, traversal
    does not follow symlinks, and hard links are counted once per device/inode.
    """
    pending = [_validated_path(value) for value in paths]
    seen: set[tuple[int, int]] = set()
    allocated_bytes = 0
    fallback_files = 0
    while pending:
        path = pending.pop()
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        identity = (info.st_dev, info.st_ino)
        if identity in seen:
            continue
        seen.add(identity)
        if stat.S_ISREG(info.st_mode):
            try:
                allocated_bytes += private_size_for_path(path)
            except OSError:
                allocated_bytes += info.st_blocks * 512
                fallback_files += 1
        else:
            allocated_bytes += info.st_blocks * 512
        if not stat.S_ISDIR(info.st_mode):
            continue
        with os.scandir(path) as entries:
            pending.extend(Path(entry.path) for entry in entries)
    return _AllocationSize(allocated_bytes, fallback_files)


def _lease_usage(lease: Lease) -> tuple[int, int]:
    paths = lease.get("paths")
    if paths is None:
        return 0, 0
    measured = _allocated_bytes(paths)
    fallback_files = getattr(measured, "fallback_files", 0)
    return measured, fallback_files


def _find_apfs_clone_paths(paths: list[str]) -> list[str]:
    """Return clone paths marked by clone-guard holder sidecars under paths."""
    pending = [_validated_path(value) for value in paths]
    seen: set[tuple[int, int]] = set()
    clone_paths: set[str] = set()
    while pending:
        path = pending.pop()
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        identity = (info.st_dev, info.st_ino)
        if identity in seen:
            continue
        seen.add(identity)

        if path.name.endswith(_APFS_CLONE_HOLDER_SUFFIX):
            clone_path = str(path)[: -len(_APFS_CLONE_HOLDER_SUFFIX)]
            clone_paths.add(clone_path)
        elif stat.S_ISREG(info.st_mode):
            holder_path = Path(f"{path}{_APFS_CLONE_HOLDER_SUFFIX}")
            try:
                holder_path.lstat()
            except FileNotFoundError:
                pass
            else:
                clone_paths.add(str(path))

        if stat.S_ISDIR(info.st_mode):
            with os.scandir(path) as entries:
                pending.extend(Path(entry.path) for entry in entries)
    return sorted(clone_paths)


def _lease_used_bytes(lease: Lease) -> int:
    return _lease_usage(lease)[0]


def _lease_used_gib(lease: Lease) -> float:
    return _lease_used_bytes(lease) / GIB


def _lease_usage_suffix(
    lease: Lease, usage_by_lease: dict[int, tuple[int, int]] | None = None
) -> str:
    paths = lease.get("paths", [])
    if not paths:
        return ""
    if usage_by_lease is None:
        used_bytes, fallback_files = _lease_usage(lease)
    else:
        try:
            used_bytes, fallback_files = usage_by_lease[id(lease)]
        except KeyError as exc:
            raise RuntimeError("preview usage snapshot is incomplete") from exc
    used_gib = used_bytes / GIB
    overrun = " OVERRUN" if used_gib > lease["need_gib"] else ""
    return (
        f" used_bytes={used_bytes} used_gib={used_gib:.3f}{overrun} FALLBACK_FILES={fallback_files}"
    )


@contextmanager
def _locked(root: Path) -> Generator[None]:
    root.mkdir(parents=True, exist_ok=True)
    fd = os.open(root, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _read_leases(root: Path) -> list[Lease]:
    leases: list[Lease] = []
    for entry in sorted(root.glob("*.json")):
        raw: object = json.loads(
            entry.read_text(encoding="utf-8"),
            object_pairs_hook=_unique_json_object,
            parse_constant=_reject_json_constant,
        )
        if not isinstance(raw, dict):
            raise ValueError(f"invalid lease: {entry}")
        data = cast(dict[str, object], raw)
        code, need, pid = data.get("code"), data.get("need_gib"), data.get("pid")
        created, expires = data.get("created_at"), data.get("expires_at")
        paths_value = data.get("paths", [])
        if (
            not isinstance(code, str)
            or code != entry.stem
            or not isinstance(need, (int, float))
            or isinstance(need, bool)
            or (pid is not None and (type(pid) is not int or pid <= 0))
            or not isinstance(created, str)
            or not isinstance(expires, str)
            or not isinstance(paths_value, list)
        ):
            raise ValueError(f"invalid lease: {entry}")
        try:
            need_gib = float(need)
            need_bytes = need_gib * GIB
        except (OverflowError, ValueError) as exc:
            raise ValueError(f"invalid lease reservation: {entry}") from exc
        if (
            not math.isfinite(need_gib)
            or need_gib <= 0
            or not math.isfinite(need_bytes)
            or need_bytes > _MAX_LEASE_BYTES
        ):
            raise ValueError(f"invalid lease reservation: {entry}")
        paths: list[str] = []
        for path_value in cast(list[object], paths_value):
            if not isinstance(path_value, str):
                raise ValueError(f"invalid lease: {entry}")
            paths.append(path_value)
        try:
            for path in paths:
                _validated_path(path)
        except ValueError as exc:
            raise ValueError(f"invalid lease path: {entry}") from exc
        try:
            created_at = dt.datetime.fromisoformat(created)
            expires_at = dt.datetime.fromisoformat(expires)
            if created_at.utcoffset() is None or expires_at.utcoffset() is None:
                raise ValueError("timestamps must include an offset")
            if expires_at <= created_at:
                raise ValueError("lease expiry must follow creation")
        except (OverflowError, ValueError) as exc:
            raise ValueError(f"invalid timestamp interval: {entry}") from exc
        leases.append(cast(Lease, data))
    return leases


def _read_preview_snapshot(root: Path) -> list[Lease]:
    """Read leases without creating a directory or lock; reject a moving root."""
    try:
        before = root.stat()
    except FileNotFoundError:
        return []
    if not stat.S_ISDIR(before.st_mode):
        raise NotADirectoryError(root)

    leases = _read_leases(root)
    after = root.stat()
    if (
        before.st_dev != after.st_dev
        or before.st_ino != after.st_ino
        or before.st_mtime_ns != after.st_mtime_ns
    ):
        raise RuntimeError("lease directory changed during preview")
    return leases


def _lease_states(leases: list[Lease], now: dt.datetime) -> list[tuple[Lease, str]]:
    return [(lease, _state(lease, now)) for lease in leases]


def _print_preview(
    code: str,
    decision: ReservationDecision,
    states: list[tuple[Lease, str]],
    duplicate: bool,
    usage_by_lease: dict[int, tuple[int, int]] | None = None,
) -> None:
    reason = "DUPLICATE_NAME" if duplicate else decision.reason

    def metric(value: int | None) -> str:
        return str(value) if value is not None else "OVERFLOW"

    print(
        "PREVIEW snapshot=INSTANTANEOUS_NOT_RESERVED "
        f"code={code} available_bytes={decision.available_bytes} "
        f"reserved_bytes={metric(decision.reserved_bytes)} "
        f"requested_bytes={metric(decision.requested_bytes)} "
        f"remaining_bytes={metric(decision.remaining_bytes)} "
        f"insufficient_bytes={metric(decision.insufficient_bytes)} "
        f"active_count={len(decision.active_leases)} max_heavy={decision.max_heavy} "
        f"reason={reason}"
    )
    for lease, state in states:
        if lease.get("paths"):
            print(
                f"LEASE_USAGE {lease['code']} need_gib={lease['need_gib']}"
                f"{_lease_usage_suffix(lease, usage_by_lease)}"
            )
        if state in {"EXPIRED", "PID_GONE"}:
            print(f"MANUAL_CONFIRMATION_REQUIRED {lease['code']} state={state}")


def _state(lease: Lease, now: dt.datetime) -> str:
    if dt.datetime.fromisoformat(lease["expires_at"]) <= now:
        return "EXPIRED"
    pid = lease["pid"]
    if pid is not None:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return "PID_GONE"
        except PermissionError:
            pass
    return "ACTIVE"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    acquire = commands.add_parser("acquire")
    acquire.add_argument("--code", required=True, type=_code)
    acquire.add_argument("--need-gib", required=True, type=_positive_float)
    acquire.add_argument("--max-heavy", type=_positive_int, default=2)
    acquire.add_argument("--hours", type=_positive_float, default=12)
    acquire.add_argument("--pid", type=_positive_int)
    acquire.add_argument("--path", action="append", type=_path_argument, default=[])
    preview = commands.add_parser("preview")
    preview.add_argument("--code", required=True, type=_code)
    preview.add_argument("--need-gib", required=True, type=_positive_float)
    preview.add_argument("--max-heavy", type=_positive_int, default=2)
    preview.add_argument("--path", action="append", type=_path_argument, default=[])
    release = commands.add_parser("release")
    release.add_argument("--code", required=True, type=_code)
    check = commands.add_parser("check")
    check.add_argument("--code", required=True, type=_code)
    check.add_argument("--floor-gib", type=_positive_float, default=1.5)
    commands.add_parser("status")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    root = Path(os.environ.get("MSA_SPACE_LEASE_ROOT", str(DEFAULT_ROOT)))
    try:
        if args.command == "preview":
            leases = _read_preview_snapshot(root)
            now = _now_taipei()
            states = _lease_states(leases, now)
            duplicate = any(lease["code"] == args.code for lease in leases)
            active = [lease for lease, state in states if state == "ACTIVE"]
            usage_by_lease = {
                id(lease): _lease_usage(lease) for lease, _ in states if lease.get("paths")
            }
            if duplicate:
                decision = _reservation_decision(
                    active,
                    _read_available_bytes(),
                    args.need_gib,
                    args.max_heavy,
                    usage_by_lease,
                )
                _print_preview(args.code, decision, states, True, usage_by_lease)
                return 3

            clone_paths = _find_apfs_clone_paths(args.path)
            if clone_paths:
                for clone_path in clone_paths:
                    print(f"APFS_CLONE_IN_PATH clone={clone_path}")
                    print(_APFS_CLONE_PATH_GUIDANCE)
                return _APFS_CLONE_EXIT

            decision = _reservation_decision(
                active,
                _read_available_bytes(),
                args.need_gib,
                args.max_heavy,
                usage_by_lease,
            )
            _print_preview(args.code, decision, states, False, usage_by_lease)
            return 0 if decision.allowed else 4

        with _locked(root):
            if args.command == "release":
                target = root / f"{args.code}.json"
                try:
                    target.unlink()
                except FileNotFoundError:
                    print(f"NOT_FOUND {args.code}")
                else:
                    print(f"RELEASED {args.code}")
                return 0

            leases = _read_leases(root)
            now = dt.datetime.now(TAIPEI)
            if args.command == "status":
                for lease in leases:
                    print(
                        f"{_state(lease, now)} {lease['code']} "
                        f"need_gib={lease['need_gib']} pid={lease['pid']} "
                        f"expires_at={lease['expires_at']}"
                        f"{_lease_usage_suffix(lease)}"
                    )
                return 0

            if args.command == "check":
                target = next((lease for lease in leases if lease["code"] == args.code), None)
                if target is None:
                    print(f"NOT_FOUND {args.code}")
                    return 2
                clone_paths = _find_apfs_clone_paths(target.get("paths", []))
                used_bytes, fallback_files = _lease_usage(target)
                used_gib = used_bytes / GIB
                available_bytes = _read_available_bytes()
                available_gib = available_bytes / GIB
                overrun = used_gib > target["need_gib"]
                low_space = available_gib < args.floor_gib
                print(
                    f"CHECK {args.code} USED_BYTES={used_bytes} USED_GIB={used_gib:.3f} "
                    f"NEED_GIB={target['need_gib']:.3f} "
                    f"AVAILABLE_BYTES={available_bytes} AVAILABLE_GIB={available_gib:.3f} "
                    f"FLOOR_GIB={args.floor_gib:.3f} FALLBACK_FILES={fallback_files}"
                )
                for clone_path in clone_paths:
                    print(f"APFS_CLONE_IN_PATH clone={clone_path}")
                    print(_APFS_CLONE_PATH_GUIDANCE)
                if overrun:
                    print(f"OVERRUN used_gib={used_gib:.3f} need_gib={target['need_gib']:.3f}")
                if low_space:
                    print(
                        f"LOW_SPACE available_gib={available_gib:.3f} "
                        f"floor_gib={args.floor_gib:.3f}"
                    )
                return 5 if overrun or low_space else 0

            if (root / f"{args.code}.json").exists():
                print(f"DUPLICATE {args.code}")
                return 3
            clone_paths = _find_apfs_clone_paths(args.path)
            if clone_paths:
                for clone_path in clone_paths:
                    print(f"APFS_CLONE_IN_PATH clone={clone_path}")
                    print(_APFS_CLONE_PATH_GUIDANCE)
                return _APFS_CLONE_EXIT
            states = _lease_states(leases, now)
            active = [lease for lease, state in states if state == "ACTIVE"]
            decision = _reservation_decision(
                active, _read_available_bytes(), args.need_gib, args.max_heavy
            )
            if not decision.allowed:
                print(
                    f"BLOCKED available_gib={decision.available_gib:.3f} "
                    f"reserved_gib={decision.reserved_gib:.3f}"
                )
                for lease in decision.active_leases:
                    print(f"ACTIVE {lease['code']} need_gib={lease['need_gib']}")
                return 4
            lease: Lease = {
                "code": args.code,
                "need_gib": args.need_gib,
                "pid": args.pid,
                "created_at": now.isoformat(),
                "expires_at": (now + dt.timedelta(hours=args.hours)).isoformat(),
            }
            if args.path:
                lease["paths"] = list(dict.fromkeys(args.path))
            try:
                fd = os.open(
                    root / f"{args.code}.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
                )
            except FileExistsError:
                print(f"DUPLICATE {args.code}")
                return 3
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                json.dump(lease, output, ensure_ascii=False)
                output.write("\n")
            print(f"ACQUIRED {args.code} need_gib={args.need_gib}")
            return 0
    except (OSError, ValueError, OverflowError, subprocess.SubprocessError) as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
