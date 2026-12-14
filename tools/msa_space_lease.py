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
from typing import TypedDict, cast

if __package__:
    from .msa_space_snapshot import _read_available_bytes  # pyright: ignore[reportPrivateUsage]
else:
    from msa_space_snapshot import _read_available_bytes  # pyright: ignore[reportPrivateUsage]

DEFAULT_ROOT = Path(
    "/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis"
    "/.task-data/_scratch/space-leases"
)
GIB = 1024**3
TAIPEI = dt.timezone(dt.timedelta(hours=8))


class Lease(TypedDict):
    code: str
    need_gib: float
    pid: int | None
    created_at: str
    expires_at: str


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


def _now_taipei() -> dt.datetime:
    return dt.datetime.now(TAIPEI)


def _gib_bytes(value: float) -> int | None:
    byte_count = value * GIB
    if not math.isfinite(byte_count):
        return None
    return math.ceil(byte_count)


def _reservation_decision(
    active_leases: list[Lease], available_bytes: int, need_gib: float, max_heavy: int
) -> ReservationDecision:
    """Purely decide capacity from the already-read lease and disk snapshot."""
    reserved_gib = sum(lease["need_gib"] for lease in active_leases)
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
    remaining_bytes = (
        available_bytes - reserved_bytes if reserved_bytes is not None else None
    )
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
        raw: object = json.loads(entry.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"invalid lease: {entry}")
        data = cast(dict[str, object], raw)
        code, need, pid = data.get("code"), data.get("need_gib"), data.get("pid")
        created, expires = data.get("created_at"), data.get("expires_at")
        if (
            not isinstance(code, str) or code != entry.stem
            or not isinstance(need, (int, float)) or isinstance(need, bool)
            or not math.isfinite(need) or need <= 0
            or (pid is not None and (type(pid) is not int or pid <= 0))
            or not isinstance(created, str) or not isinstance(expires, str)
        ):
            raise ValueError(f"invalid lease: {entry}")
        if dt.datetime.fromisoformat(created).utcoffset() is None:
            raise ValueError(f"invalid timestamp: {entry}")
        if dt.datetime.fromisoformat(expires).utcoffset() is None:
            raise ValueError(f"invalid timestamp: {entry}")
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
    code: str, decision: ReservationDecision, states: list[tuple[Lease, str]], duplicate: bool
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
    preview = commands.add_parser("preview")
    preview.add_argument("--code", required=True, type=_code)
    preview.add_argument("--need-gib", required=True, type=_positive_float)
    preview.add_argument("--max-heavy", type=_positive_int, default=2)
    release = commands.add_parser("release")
    release.add_argument("--code", required=True, type=_code)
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
            active = [lease for lease, state in states if state == "ACTIVE"]
            decision = _reservation_decision(
                active, _read_available_bytes(), args.need_gib, args.max_heavy
            )
            duplicate = any(lease["code"] == args.code for lease in leases)
            _print_preview(args.code, decision, states, duplicate)
            if duplicate:
                return 3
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
                    print(f"{_state(lease, now)} {lease['code']} "
                          f"need_gib={lease['need_gib']} pid={lease['pid']} "
                          f"expires_at={lease['expires_at']}")
                return 0

            if (root / f"{args.code}.json").exists():
                print(f"DUPLICATE {args.code}")
                return 3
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
                "code": args.code, "need_gib": args.need_gib, "pid": args.pid,
                "created_at": now.isoformat(),
                "expires_at": (now + dt.timedelta(hours=args.hours)).isoformat(),
            }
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
