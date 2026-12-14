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
import subprocess
import sys
from collections.abc import Generator
from contextlib import contextmanager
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
    release = commands.add_parser("release")
    release.add_argument("--code", required=True, type=_code)
    commands.add_parser("status")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    root = Path(os.environ.get("MSA_SPACE_LEASE_ROOT", str(DEFAULT_ROOT)))
    try:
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
            active = [lease for lease in leases if _state(lease, now) == "ACTIVE"]
            reserved = sum(lease["need_gib"] for lease in active)
            available = _read_available_bytes() / GIB
            if available - reserved < args.need_gib or len(active) >= args.max_heavy:
                print(f"BLOCKED available_gib={available:.3f} reserved_gib={reserved:.3f}")
                for lease in active:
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
