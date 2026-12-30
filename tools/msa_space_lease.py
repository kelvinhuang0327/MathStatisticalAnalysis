#!/usr/bin/env python3
"""Reserve data-volume space for heavy tasks and check lease safety.

When active reservations exceed available capacity, ``check`` selects the
newest reservations (then code order for equal timestamps) to yield until the
remaining reservations fit. Floor, per-task overrun, and heavy-task limits
remain hard stops for every task. A selected task is never stopped or
released automatically; its owner must release its lease.

Use the full task code registered with msa_start, and list every folder the task
writes to with --path. Run ``check`` every 10 minutes during long steps. When
``acquire`` exits 4, or ``check`` exits 5 because the machine is over capacity,
stop writing new files and run ``wait``; close the task only after ``wait`` times
out with exit 4. When ``check`` exits 5 because this task wrote more than it
reserved, stop at once and ``release``. Space written only by a heavy job belongs
in ``msa_heavy_submit.py submit --reserve-space-gib`` instead.
"""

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
import tempfile
import time
from collections.abc import Generator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import NotRequired, TextIO, TypedDict, cast

if __package__:
    from . import msa_run_guard, msa_task_owner  # pyright: ignore[reportPrivateUsage]
    from .msa_main_freshness import check_official_tool_version
    from .msa_space_snapshot import (  # pyright: ignore[reportPrivateUsage]
        _read_available_bytes,  # pyright: ignore[reportPrivateUsage]
        private_size_for_path,
    )
else:
    import msa_run_guard  # type: ignore[no-redef]  # pyright: ignore[reportPrivateUsage]
    import msa_task_owner  # type: ignore[no-redef]
    from msa_main_freshness import check_official_tool_version
    from msa_space_snapshot import (  # pyright: ignore[reportPrivateUsage]
        _read_available_bytes,  # pyright: ignore[reportPrivateUsage]
        private_size_for_path,
    )

DEFAULT_ROOT = Path(
    "/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis/.task-data/_scratch/space-leases"
)
_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_ALLOWED_PATH_ROOTS = (
    _PROJECT_ROOT / ".task-data" / "_scratch",
    DEFAULT_ROOT.parent,
    DEFAULT_ROOT.parents[3] / ".task-worktrees",
)
# Databases whose rollback journal and backups an import lists as its own output.
_FORMAL_DATABASE_NAMES = ("lottolab.db", "replay-backfill.sqlite3")
_APFS_CLONE_HOLDER_SUFFIX = ".holder.json"
_APFS_CLONE_EXIT = 6
_APFS_CLONE_PATH_GUIDANCE = (
    "--path 只列本任務新增的輸出資料夾\uff0c複本放在另一個不列入 --path 的資料夾\uff0c"
    "另外用 df 監看。"
)
GIB = 1024**3
HEAVY_MIN_GIB = 3.0
TAIPEI = dt.timezone(dt.timedelta(hours=8))
_MAX_LEASE_BYTES = sys.maxsize
_IMPORT_LEASE_CODE = re.compile(r"msa-(?:merge-import|import-queue)-\d+")
IDLE_TIMEOUT_MINUTES = 30
MAX_HEAVY_LEASES = 2
WAIT_POLL_SECONDS = 30
WAIT_REPORT_SECONDS = 300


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


@dataclass(frozen=True)
class LeaseParticipation:
    counted: bool
    basis: str
    state: str
    evidence: Path | None = None
    owner_code: str | None = None
    match_method: str = "none"
    match_reason: str | None = None


@dataclass(frozen=True)
class GuardSnapshot:
    current_root: Path
    roots: tuple[Path, ...]
    continued_codes: frozenset[str] | None
    registrations: msa_task_owner.RegistrationSnapshot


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
    active_heavy_count = sum(lease["need_gib"] >= HEAVY_MIN_GIB for lease in active_leases)
    has_slot = need_gib < HEAVY_MIN_GIB or active_heavy_count < max_heavy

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


def _capacity_yield_codes(
    active_leases: list[Lease], available_bytes: int, preferred_code: str | None = None
) -> list[str]:
    """Return the newest active reservations needed to fit available capacity."""
    remaining = list(active_leases)
    decision = _reservation_decision(remaining, available_bytes, 0, MAX_HEAVY_LEASES + 1)
    if decision.remaining_bytes is not None and decision.remaining_bytes >= 0:
        return []

    ordered = sorted(active_leases, key=lambda lease: lease["code"])
    ordered.sort(key=lambda lease: dt.datetime.fromisoformat(lease["created_at"]), reverse=True)
    if preferred_code is not None:
        ordered.sort(key=lambda lease: lease["code"] != preferred_code)
    yielded: list[str] = []
    for lease in ordered:
        remaining.remove(lease)
        yielded.append(lease["code"])
        decision = _reservation_decision(remaining, available_bytes, 0, MAX_HEAVY_LEASES + 1)
        if decision.remaining_bytes is not None and decision.remaining_bytes >= 0:
            break
    return yielded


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
    if any(root in resolved.parents for root in allowed_roots):
        return resolved
    for project_root in (_PROJECT_ROOT, DEFAULT_ROOT.parents[2]):
        database_root = (project_root / "data" / "databases").resolve(strict=False)
        backup_root = (database_root / "backups").resolve(strict=False)
        for name in _FORMAL_DATABASE_NAMES:
            if resolved == database_root / f"{name}-journal" or (
                resolved.parent == backup_root
                and resolved.name.startswith(f"{name}.")
                and resolved.suffix == ".sqlite3"
            ):
                return resolved
    if not any(root in resolved.parents for root in allowed_roots):
        raise ValueError(
            "path must be beneath project scratch/worktrees, or be a merge journal/backup"
        )
    return resolved


def validate_lease_path(value: str) -> str:
    """Validate and resolve a tracked path for space leases."""
    return str(_validated_path(value))


def _path_argument(value: str) -> str:
    try:
        return validate_lease_path(value)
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


def _held_by_running_import(lease: Lease) -> bool:
    """Whether another live process is importing into the files of this lease.

    Reading the APFS private size of a large clone delays every write to that file.
    One check of the 22 GB import preview held back a formal import for minutes.
    """
    pid = lease["pid"]
    return (
        pid is not None
        and pid != os.getpid()
        and _IMPORT_LEASE_CODE.fullmatch(lease["code"]) is not None
        and _audit_pid(pid) != "PID_GONE"
    )


def _lease_usage(lease: Lease) -> tuple[int, int]:
    paths = lease.get("paths")
    if paths is None:
        return 0, 0
    if _held_by_running_import(lease):
        # Counting nothing as used keeps the whole reservation, which never frees extra space.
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
    lease: Lease,
    usage_by_lease: dict[int, tuple[int, int]] | None = None,
    *,
    unmeasured: bool = False,
) -> str:
    if unmeasured:
        return " used_bytes=UNMEASURED used_gib=UNMEASURED measurement=未量"
    paths = lease.get("paths", [])
    if not paths:
        return ""
    if _held_by_running_import(lease):
        return " used_bytes=UNMEASURED used_gib=UNMEASURED measurement=匯入進行中"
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


def _read_lease(entry: Path, *, allow_invalid_pid: bool = False) -> Lease:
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
    invalid_pid = pid is not None and (type(pid) is not int or pid <= 0)
    if (
        not isinstance(code, str)
        or code != entry.stem
        or not isinstance(need, (int, float))
        or isinstance(need, bool)
        or (invalid_pid and not allow_invalid_pid)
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
    return cast(Lease, data)


def _read_leases(root: Path) -> list[Lease]:
    return [
        _read_lease(entry)
        for entry in sorted(root.glob("*.json"))
        if not entry.name.startswith(".msa-wait-")
    ]


def _audit_pid(pid: object) -> str:
    if pid is None:
        return "PID_NONE"
    if type(pid) is not int or pid <= 0:
        return "PID_INVALID"
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return "PID_GONE"
    except PermissionError:
        return "PID_EPERM"
    except OSError:
        return "PID_UNVERIFIED"
    except OverflowError:
        return "PID_INVALID"
    return "PID_ALIVE"


def _run_lsof(sentinel_path: Path) -> subprocess.CompletedProcess[str]:
    del sentinel_path  # The open sentinel is checked against lsof output by the caller.
    return subprocess.run(
        ["lsof", "-nP", "-w", "-F", "pn", "-u", str(os.getuid())],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


def _lsof_snapshot() -> tuple[str, list[str], str | None]:
    try:
        with tempfile.NamedTemporaryFile(prefix="msa-space-lease-audit-") as sentinel:
            sentinel_path = Path(sentinel.name).resolve(strict=True)
            result = _run_lsof(sentinel_path)
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
        return "UNVERIFIED", [], f"lsof failed: {exc}"
    if result.returncode != 0:
        return "UNVERIFIED", [], f"lsof exited with status {result.returncode}"
    names = [line[1:] for line in result.stdout.splitlines() if line.startswith("n")]
    if str(sentinel_path) not in names:
        return "UNVERIFIED", [], "lsof output did not include the open sentinel"
    return "VERIFIED", names, None


def _lsof_matches(path: str, names: list[str]) -> list[str]:
    target = Path(path).resolve(strict=False)
    matches: list[str] = []
    for name in names:
        candidate_name = name.removesuffix(" (deleted)")
        try:
            candidate = Path(candidate_name).resolve(strict=False)
            candidate.relative_to(target)
        except (OSError, RuntimeError, ValueError):
            continue
        matches.append(name)
    return matches


def _audit_record(
    entry: Path,
    lease: Lease,
    now: dt.datetime,
    lsof_coverage: str,
    lsof_names: list[str],
    lsof_error: str | None,
) -> tuple[dict[str, object], bool]:
    record: dict[str, object] = {"file": entry.name, "verdict": "UNKNOWN"}
    expires_at = dt.datetime.fromisoformat(lease["expires_at"])
    state = "EXPIRED" if expires_at <= now else "ACTIVE"
    pid_status = _audit_pid(cast(object, lease["pid"]))
    paths = lease.get("paths", [])
    paths_unspecified = not paths
    existing_paths: list[str] = []
    missing_paths: list[str] = []
    errors: list[str] = []
    private_bytes: int | None = None
    fallback_files: int | None = None
    clone_paths: list[str] = []
    open_paths: list[str] = []
    try:
        for raw_path in paths:
            path = _validated_path(raw_path)
            try:
                path.lstat()
            except FileNotFoundError:
                missing_paths.append(str(path))
            else:
                existing_paths.append(str(path))
        if paths and not _held_by_running_import(lease):
            measured = _allocated_bytes(paths)
            private_bytes = int(measured)
            fallback_files = getattr(measured, "fallback_files", 0)
            clone_paths = _find_apfs_clone_paths(paths)
    except (OSError, ValueError, RuntimeError) as exc:
        errors.append(f"path inspection failed: {exc}")

    if existing_paths:
        if lsof_coverage == "VERIFIED":
            for path in existing_paths:
                open_paths.extend(_lsof_matches(path, lsof_names))
            open_paths = sorted(set(open_paths))
        elif lsof_error:
            errors.append(lsof_error)

    record.update(
        {
            "code": lease["code"],
            "state": state,
            "pid": lease["pid"],
            "pid_status": pid_status,
            "paths_status": "PATHS_UNSPECIFIED" if paths_unspecified else "TRACKED",
            "paths": list(paths),
            "existing_paths": existing_paths,
            "missing_paths": missing_paths,
            "private_bytes": private_bytes,
            "fallback_files": fallback_files,
            "apfs_clone_paths": clone_paths,
            "lsof_coverage": lsof_coverage if existing_paths else "NOT_REQUIRED",
            "open_paths": open_paths,
            "errors": errors,
        }
    )
    if state == "ACTIVE":
        verdict = "ACTIVE_HOLD"
    elif pid_status in {"PID_ALIVE", "PID_EPERM"} or open_paths:
        verdict = "EXPIRED_STILL_IN_USE"
    elif clone_paths:
        verdict = "EXPIRED_CLONE_PRESENT"
    elif errors or pid_status not in {"PID_GONE", "PID_NONE"}:
        verdict = "UNKNOWN"
    elif paths_unspecified:
        verdict = "EXPIRED_NO_TRACKED_PATHS_MANUAL_CHECK"
    else:
        verdict = "EXPIRED_RELEASE_CANDIDATE"
    record["verdict"] = verdict
    return record, bool(errors)


def _audit(root: Path, *, expired_only: bool, as_json: bool) -> int:
    try:
        root_info = root.stat()
        if not stat.S_ISDIR(root_info.st_mode):
            raise NotADirectoryError(root)
        entries = sorted(
            entry for entry in root.glob("*.json") if not entry.name.startswith(".msa-wait-")
        )
    except FileNotFoundError:
        entries = []
    except OSError as exc:
        records: list[dict[str, object]] = [
            {"file": str(root), "verdict": "UNKNOWN", "error": str(exc)}
        ]
        if as_json:
            print(
                json.dumps(
                    {"command": "audit", "expired_only": expired_only, "records": records}, indent=2
                )
            )
        else:
            print(f"AUDIT_ERROR root={root} error={exc}")
        return 1

    now = _now_taipei()
    selected: list[tuple[Path, Lease | None, str | None]] = []
    errors_found = False
    for entry in entries:
        try:
            lease = _read_lease(entry, allow_invalid_pid=True)
        except (OSError, ValueError, OverflowError) as exc:
            selected.append((entry, None, str(exc)))
            errors_found = True
            continue
        is_expired = dt.datetime.fromisoformat(lease["expires_at"]) <= now
        if not expired_only or is_expired:
            selected.append((entry, lease, None))

    has_existing_paths = False
    for _, lease, _ in selected:
        if lease is None:
            continue
        try:
            for raw_path in lease.get("paths", []):
                if _validated_path(raw_path).exists():
                    has_existing_paths = True
                    break
        except (OSError, ValueError, RuntimeError):
            continue
        if has_existing_paths:
            break

    if has_existing_paths:
        lsof_coverage, lsof_names, lsof_error = _lsof_snapshot()
    else:
        lsof_coverage, lsof_names, lsof_error = "NOT_REQUIRED", [], None

    records: list[dict[str, object]] = []
    for entry, lease, error in selected:
        if lease is None:
            records.append({"file": entry.name, "verdict": "UNKNOWN", "error": error})
            continue
        record, has_error = _audit_record(entry, lease, now, lsof_coverage, lsof_names, lsof_error)
        records.append(record)
        errors_found = errors_found or has_error

    if any(record.get("verdict") == "UNKNOWN" for record in records):
        errors_found = True
    if as_json:
        print(
            json.dumps(
                {"command": "audit", "expired_only": expired_only, "records": records},
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
        )
    else:
        for record in records:
            print("AUDIT " + json.dumps(record, ensure_ascii=False, sort_keys=True))
    return 1 if errors_found else 0


def _read_preview_snapshot(root: Path, *, check_directory_mtime: bool = True) -> list[Lease]:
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
        or (check_directory_mtime and before.st_mtime_ns != after.st_mtime_ns)
    ):
        raise RuntimeError("lease directory changed during preview")
    return leases


def _print_preview(
    code: str,
    decision: ReservationDecision,
    states: Sequence[tuple[Lease, LeaseParticipation | str]],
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
        basis = state.basis if isinstance(state, LeaseParticipation) else state
        if basis in {"EXPIRED", "PID_GONE"}:
            print(f"MANUAL_CONFIRMATION_REQUIRED {lease['code']} state={basis}")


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


def _guard_snapshot(now: dt.datetime) -> GuardSnapshot:
    scratch_root = DEFAULT_ROOT.parent
    roots = msa_task_owner.registration_roots(scratch_root, now, days=7)
    current_root = scratch_root / f"run-guard-{now:%Y%m%d}"
    registrations = msa_task_owner.load_registration_snapshot(roots)
    return GuardSnapshot(
        current_root,
        roots,
        registrations.continued_codes,
        registrations,
    )


def _read_check_activity(root: Path, code: str) -> tuple[dt.datetime | None, bool]:
    path = root / f".msa-check-{code}.activity"
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return None, False
    except OSError:
        return None, True
    if not stat.S_ISREG(metadata.st_mode):
        return None, True
    try:
        loaded: object = json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=_unique_json_object,
            parse_constant=_reject_json_constant,
        )
    except FileNotFoundError:
        return None, False
    except (OSError, ValueError, RecursionError):
        return None, True
    if not isinstance(loaded, dict):
        return None, True
    record = cast(dict[str, object], loaded)
    if record.get("code") != code:
        return None, True
    checked_at = record.get("checked_at")
    if not isinstance(checked_at, str):
        return None, True
    try:
        parsed = dt.datetime.fromisoformat(checked_at)
    except (OverflowError, ValueError):
        return None, True
    if parsed.utcoffset() is None:
        return None, True
    return parsed, False


def _write_check_activity(root: Path, code: str, now: dt.datetime) -> None:
    path = root / f".msa-check-{code}.activity"
    record = {"code": code, "checked_at": now.isoformat()}
    payload = (json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".msa-check-{code}.", suffix=".tmp", dir=root
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary_path, path)
    finally:
        with suppress(FileNotFoundError):
            temporary_path.unlink()


def _wait_record_path(root: Path, code: str) -> Path:
    return root / f".msa-wait-{code}-{os.getpid()}-{time.monotonic_ns()}.json"


def _lease_roster_signature(root: Path) -> tuple[tuple[str, int, int, int, int], ...]:
    signature: list[tuple[str, int, int, int, int]] = []
    for entry in sorted(root.glob("*.json")):
        if entry.name.startswith(".msa-wait-"):
            continue
        info = entry.stat()
        signature.append((entry.name, info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size))
    return tuple(signature)


def _lease_snapshot(
    root: Path,
) -> tuple[list[Lease], tuple[tuple[str, int, int, int, int], ...]] | None:
    try:
        root_before = root.stat()
    except FileNotFoundError:
        return [], ()
    if not stat.S_ISDIR(root_before.st_mode):
        raise NotADirectoryError(root)
    before = _lease_roster_signature(root)
    leases = _read_preview_snapshot(root, check_directory_mtime=False)
    after = _lease_roster_signature(root)
    try:
        root_after = root.stat()
    except FileNotFoundError as exc:
        raise RuntimeError("lease directory changed during snapshot") from exc
    if root_before.st_dev != root_after.st_dev or root_before.st_ino != root_after.st_ino:
        raise RuntimeError("lease directory changed during snapshot")
    if before != after:
        return None
    return leases, after


def _locked_lease_snapshot(
    root: Path,
) -> tuple[list[Lease], tuple[tuple[str, int, int, int, int], ...]] | None:
    """Read one lease roster while holding the lock, without measuring paths."""
    with _locked(root):
        return _lease_snapshot(root)


def _lease_roster_matches(
    root: Path, signature: tuple[tuple[str, int, int, int, int], ...]
) -> bool:
    """Check a measured snapshot under lock; this only stats lease entries."""
    if not root.exists():
        return not signature
    with _locked(root):
        return _lease_roster_signature(root) == signature


def _waiter_records(root: Path) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    for path in root.glob(".msa-wait-*.json"):
        try:
            data: object = json.loads(
                path.read_text(encoding="utf-8"), object_pairs_hook=_unique_json_object
            )
        except (OSError, ValueError, RecursionError) as exc:
            raise ValueError(f"invalid waiter record: {path.name}") from exc
        if not isinstance(data, dict):
            continue
        record = cast(dict[str, object], data)
        if not isinstance(record.get("created_at"), str) or not isinstance(record.get("code"), str):
            continue
        pid = record.get("pid")
        if type(pid) is int and _audit_pid(pid) == "PID_GONE":
            continue
        if record.get("state") == "WAITING":
            records.append(record)
    records.sort(key=lambda item: (str(item["created_at"]), str(item["code"])))
    return records


def _waiter_roster_signature(root: Path) -> tuple[tuple[str, int, int, int, int], ...]:
    signature: list[tuple[str, int, int, int, int]] = []
    for entry in sorted(root.glob(".msa-wait-*.json")):
        info = entry.stat()
        signature.append((entry.name, info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size))
    return tuple(signature)


def _waiter_code_state(root: Path, code: str) -> tuple[bool, list[Path]]:
    duplicate = False
    abandoned: list[Path] = []
    for path in root.glob(f".msa-wait-{code}-*.json"):
        try:
            existing: object = json.loads(
                path.read_text(encoding="utf-8"),
                object_pairs_hook=_unique_json_object,
            )
        except (OSError, ValueError, RecursionError) as exc:
            raise ValueError(f"invalid waiter record: {path.name}") from exc
        if not isinstance(existing, dict):
            continue
        record = cast(dict[str, object], existing)
        pid = record.get("pid")
        if record.get("state") != "WAITING":
            continue
        if type(pid) is int and _audit_pid(pid) == "PID_GONE":
            abandoned.append(path)
        else:
            duplicate = True
    return duplicate, abandoned


def _atomic_write_json(path: Path, value: dict[str, object]) -> None:
    payload = (json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n").encode()
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        with suppress(FileNotFoundError):
            temporary.unlink()


def _wait_command(root: Path, args: argparse.Namespace) -> int:
    """Wait in FIFO order, measuring leases outside the shared lock."""
    started = time.monotonic()
    deadline = started + args.max_minutes * 60
    waiter_path = _wait_record_path(root, args.code)
    waiter: dict[str, object] = {}

    while True:
        with _locked(root):
            observed = _lease_snapshot(root)
            waiter_signature = _waiter_roster_signature(root)
        if observed is None:
            continue
        leases, lease_signature = observed
        try:
            duplicate, abandoned = _waiter_code_state(root, args.code)
        except ValueError as exc:
            if _waiter_roster_signature(root) != waiter_signature:
                continue
            print(f"ERROR {exc}", file=sys.stderr)
            return 1
        if _waiter_roster_signature(root) != waiter_signature:
            continue

        current = next((lease for lease in leases if lease["code"] == args.code), None)
        current_used_gib = (
            _lease_used_gib(current) if current is not None and current.get("paths") else 0
        )
        paths = current.get("paths", []) if current is not None else args.path
        if current is None and paths:
            current_used_gib = _allocated_bytes(paths) / GIB
        lease_need = current["need_gib"] if current is not None else args.need_gib
        if lease_need is None:
            lease_need = 0.0
        if duplicate:
            outcome = "duplicate"
        elif current is not None and current_used_gib > current["need_gib"]:
            outcome = "overrun"
        elif current is None and args.path and args.need_gib is None:
            outcome = "missing-size"
        elif current is None and current_used_gib > lease_need:
            outcome = "overrun"
        else:
            outcome = "create"

        final_message: str | None = None
        final_code = 0
        with _locked(root):
            if (
                _lease_roster_signature(root) != lease_signature
                or _waiter_roster_signature(root) != waiter_signature
            ):
                continue
            for abandoned_path in abandoned:
                try:
                    existing_value: object = json.loads(
                        abandoned_path.read_text(encoding="utf-8"),
                        object_pairs_hook=_unique_json_object,
                    )
                except (OSError, ValueError, RecursionError) as exc:
                    print(
                        f"ERROR invalid waiter record: {abandoned_path.name}: {exc}",
                        file=sys.stderr,
                    )
                    return 1
                if isinstance(existing_value, dict):
                    existing_record = cast(dict[str, object], existing_value)
                    existing_record["state"] = "ABANDONED"
                    _atomic_write_json(abandoned_path, existing_record)
            if outcome == "overrun":
                final_message = (
                    f"OVERRUN code={args.code} used_gib={current_used_gib:.3f} "
                    f"need_gib={lease_need:.3f}"
                )
                final_code = 5
            elif outcome == "missing-size":
                final_message = "ERROR --need-gib is required when --path is supplied"
                final_code = 1
            elif outcome == "duplicate":
                final_message = f"DUPLICATE_WAIT {args.code}"
                final_code = 3
            else:
                wait_need = max(0.0, lease_need - current_used_gib)
                waiter: dict[str, object] = {
                    "code": args.code,
                    "state": "WAITING",
                    "created_at": _now_taipei().isoformat(),
                    "need_gib": lease_need,
                    "request_need_gib": wait_need,
                    "paths": paths,
                    "pid": os.getpid(),
                    "had_lease": current is not None,
                    "expires_at": current.get("expires_at")
                    if current
                    else (_now_taipei() + dt.timedelta(hours=12)).isoformat(),
                }
                _atomic_write_json(waiter_path, waiter)
                if current is not None:
                    (root / f"{args.code}.json").unlink()
        if final_message is not None:
            print(final_message, file=sys.stderr if final_code == 1 else sys.stdout)
            return final_code
        break

    assert waiter
    consecutive = 0
    next_report = started + args.report_seconds
    try:
        while True:
            with _locked(root):
                snapshot = _lease_snapshot(root)
                waiter_signature = _waiter_roster_signature(root)
            if snapshot is None:
                consecutive = 0
                continue
            leases, roster_signature = snapshot
            try:
                records = _waiter_records(root)
            except (OSError, ValueError, RuntimeError) as exc:
                print(f"ERROR {exc}", file=sys.stderr)
                return 1
            position = next(
                (idx for idx, record in enumerate(records) if record.get("code") == args.code),
                None,
            )
            if position is None:
                print(f"ERROR waiter record disappeared: {args.code}", file=sys.stderr)
                return 1
            raw_need_gib = waiter.get("request_need_gib", waiter.get("need_gib"))
            if not isinstance(raw_need_gib, (int, float)) or isinstance(raw_need_gib, bool):
                print(f"ERROR invalid waiter size: {args.code}", file=sys.stderr)
                return 1
            need_gib = float(raw_need_gib)
            now = _now_taipei()
            wake_time = msa_run_guard._recent_wake_time(now)  # pyright: ignore[reportPrivateUsage]
            states = _lease_states(leases, now, root, wake_time)
            usage_by_lease = _lease_usage_snapshot(states)
            active = [lease for lease, state in states if state.counted]
            available = _read_available_bytes()
            floor_ok = available >= args.floor_gib * GIB
            decision = _reservation_decision(
                active, available, need_gib, MAX_HEAVY_LEASES, usage_by_lease
            )
            with _locked(root):
                if (
                    _lease_roster_signature(root) != roster_signature
                    or _waiter_roster_signature(root) != waiter_signature
                ):
                    consecutive = 0
                    continue
            eligible = position == 0 and floor_ok and decision.allowed
            consecutive = consecutive + 1 if eligible else 0
            if consecutive >= 2:
                latest_available = _read_available_bytes()
                latest_decision = _reservation_decision(
                    active,
                    latest_available,
                    need_gib,
                    MAX_HEAVY_LEASES,
                    usage_by_lease,
                )
                with _locked(root):
                    try:
                        latest_signature = _lease_roster_signature(root)
                        latest_waiter_signature = _waiter_roster_signature(root)
                    except OSError as exc:
                        print(f"ERROR {exc}", file=sys.stderr)
                        return 1
                    if (
                        latest_signature != roster_signature
                        or latest_waiter_signature != waiter_signature
                    ):
                        consecutive = 0
                        continue
                    if position != 0:
                        consecutive = 0
                        continue
                    if latest_available < args.floor_gib * GIB or not latest_decision.allowed:
                        consecutive = 0
                        continue
                    raw_pid = waiter.get("pid")
                    raw_lease_need = waiter.get("need_gib")
                    if not isinstance(raw_lease_need, (int, float)) or isinstance(
                        raw_lease_need, bool
                    ):
                        print(f"ERROR invalid lease size: {args.code}", file=sys.stderr)
                        return 1
                    new_lease: Lease = {
                        "code": args.code,
                        "need_gib": float(raw_lease_need),
                        "pid": raw_pid if type(raw_pid) is int else None,
                        "created_at": now.isoformat(),
                        "expires_at": str(waiter["expires_at"]),
                    }
                    paths = waiter.get("paths", [])
                    if (
                        isinstance(paths, list)
                        and all(isinstance(path, str) for path in cast(list[object], paths))
                        and paths
                    ):
                        new_lease["paths"] = cast(list[str], paths)
                    if dt.datetime.fromisoformat(new_lease["expires_at"]) <= now:
                        waiter["state"] = "ABANDONED"
                        _atomic_write_json(waiter_path, waiter)
                        print(f"ERROR original lease expired while waiting: {args.code}")
                        return 4
                    if float(raw_lease_need) > 0:
                        _atomic_write_json(
                            root / f"{args.code}.json", cast(dict[str, object], new_lease)
                        )
                    waiter["state"] = "COMPLETE"
                    _atomic_write_json(waiter_path, waiter)
                    print(
                        f"READY {args.code} waited_minutes={(time.monotonic() - started) / 60:.2f}"
                    )
                    return 0
            elapsed = time.monotonic()
            if elapsed >= deadline:
                with _locked(root):
                    waiter["state"] = "ABANDONED"
                    _atomic_write_json(waiter_path, waiter)
                print(f"WAIT_TIMEOUT {args.code} waited_minutes={(elapsed - started) / 60:.2f}")
                return 4
            if elapsed >= next_report:
                reason = (
                    "FLOOR"
                    if not floor_ok
                    else "CAPACITY"
                    if not decision.allowed
                    else "FIFO"
                )
                shortfall = max(
                    0.0,
                    need_gib - decision.remaining_gib,
                    args.floor_gib - available / GIB,
                )
                shortfall_bytes = max(
                    decision.insufficient_bytes or 0,
                    math.ceil(args.floor_gib * GIB) - available if not floor_ok else 0,
                )
                holders = ",".join(
                    f"{lease['code']}:{lease['need_gib']:.3f}GiB" for lease in active
                ) or "none"
                print(
                    f"WAITING {args.code} reason={reason} "
                    f"available_gib={available / GIB:.3f} shortfall_gib={shortfall:.3f} "
                    f"shortfall_bytes={shortfall_bytes} holders={holders} ahead={position} "
                    f"waited_minutes={(elapsed - started) / 60:.1f}",
                    flush=True,
                )
                next_report += args.report_seconds
            time.sleep(min(args.poll_seconds, max(0.0, deadline - time.monotonic())))
    except KeyboardInterrupt:
        with _locked(root):
            waiter["state"] = "ABANDONED"
            _atomic_write_json(waiter_path, waiter)
        print(f"WAIT_CANCELLED {args.code}")
        return 4


def _claim_activity_basis(
    claim_path: Path,
    current_root: Path,
    now: dt.datetime,
    wake_time: dt.datetime | None = None,
) -> tuple[str, Path | None]:
    try:
        owner = msa_run_guard._read_owner(claim_path)  # pyright: ignore[reportPrivateUsage]
        if not owner:
            return "UNKNOWN", None
        latest = msa_run_guard._owner_created_epoch(  # pyright: ignore[reportPrivateUsage]
            owner, claim_path
        )
        wake_epoch = wake_time.timestamp() if wake_time is not None else None
        output_path = msa_run_guard._output_path_for_owner(  # pyright: ignore[reportPrivateUsage]
            owner, current_root
        )
        if output_path is not None:
            output_time, overflow = msa_run_guard._output_activity(  # pyright: ignore[reportPrivateUsage]
                output_path
            )
            if overflow:
                return "RECENT", claim_path
            if output_time is not None:
                latest = max(latest, output_time)
        activity_epoch = max(latest, wake_epoch) if wake_epoch is not None else latest
        if now.timestamp() - activity_epoch < IDLE_TIMEOUT_MINUTES * 60:
            return "RECENT", claim_path

        branch = owner.get("branch")
        if branch is not None and not isinstance(branch, str):
            return "UNKNOWN", claim_path
        if isinstance(branch, str) and branch:
            worktree_time = msa_run_guard._worktree_activity(  # pyright: ignore[reportPrivateUsage]
                branch, now.timestamp()
            )
            effective_worktree_time = (
                max(worktree_time, wake_epoch)
                if worktree_time is not None and wake_epoch is not None
                else worktree_time
            )
            if (
                effective_worktree_time is not None
                and now.timestamp() - effective_worktree_time < IDLE_TIMEOUT_MINUTES * 60
            ):
                return "RECENT", claim_path
    except (OSError, RuntimeError, ValueError, OverflowError):
        return "UNKNOWN", claim_path
    return "IDLE", claim_path


def _lease_participation(
    lease: Lease,
    now: dt.datetime,
    root: Path,
    snapshot: GuardSnapshot,
    wake_time: dt.datetime | None = None,
) -> LeaseParticipation:
    legacy_state = _state(lease, now)
    code = lease["code"]
    match = msa_task_owner.resolve_owner(
        snapshot.registrations,
        code,
        lease.get("paths", []),
    )
    owner_code = match.task.code if match.task is not None else None

    def result(
        counted: bool,
        basis: str,
        state: str,
        evidence: Path | None = None,
    ) -> LeaseParticipation:
        return LeaseParticipation(
            counted,
            basis,
            state,
            evidence,
            owner_code,
            match.method,
            match.reason,
        )

    if legacy_state == "EXPIRED":
        return result(False, "EXPIRED", legacy_state)

    if snapshot.continued_codes is None:
        return result(True, "GUARD_READ_FAILED", legacy_state)
    if match.method in {"ambiguous", "unreadable"}:
        basis = "OWNER_AMBIGUOUS" if match.method == "ambiguous" else "GUARD_READ_FAILED"
        return result(True, basis, legacy_state)
    matched_code = owner_code or code
    if matched_code in snapshot.continued_codes:
        return result(False, "CONTINUED", "IGNORED")

    try:
        claim_paths = msa_run_guard._active_identifier_paths(  # pyright: ignore[reportPrivateUsage]
            matched_code, list(snapshot.roots)
        )
    except (OSError, RuntimeError, ValueError, OverflowError):
        return result(True, "GUARD_READ_FAILED", legacy_state)
    try:
        done_flags = [
            msa_run_guard._entry_is_done(  # pyright: ignore[reportPrivateUsage]
                path, list(snapshot.roots)
            )
            for path in claim_paths
        ]
    except (OSError, RuntimeError, ValueError, OverflowError):
        return result(True, "GUARD_READ_FAILED", legacy_state)
    if any(done_flags):
        if all(done_flags):
            return result(False, "DONE", "IGNORED", claim_paths[0])
        return result(True, "GUARD_AMBIGUOUS", legacy_state)

    checked_at, check_error = _read_check_activity(root, code)
    if check_error:
        return result(True, "CHECK_RECORD_UNREADABLE", legacy_state)
    if checked_at is not None:
        latest_check = max(
            checked_at.timestamp(),
            wake_time.timestamp() if wake_time is not None else checked_at.timestamp(),
        )
        if now.timestamp() - latest_check < IDLE_TIMEOUT_MINUTES * 60:
            return result(True, "RECENT_CHECK", "ACTIVE")
    if lease["pid"] is not None and legacy_state == "ACTIVE":
        return result(True, "PID_ALIVE", "ACTIVE")
    if not claim_paths:
        if legacy_state == "PID_GONE":
            return result(False, "PID_GONE", legacy_state)
        return result(True, "CLAIM_NOT_FOUND", "ACTIVE")

    active_evidence: Path | None = None
    for claim_path in claim_paths:
        activity, evidence = _claim_activity_basis(
            claim_path, snapshot.current_root, now, wake_time
        )
        if activity == "UNKNOWN":
            return result(True, "GUARD_ACTIVITY_UNKNOWN", "ACTIVE", evidence)
        if activity == "RECENT":
            active_evidence = claim_path
    if active_evidence is not None:
        return result(True, "RECENT_RUN_ACTIVITY", "ACTIVE", active_evidence)
    if legacy_state == "PID_GONE":
        return result(False, "PID_GONE", legacy_state)
    return result(False, "IDLE_TIMEOUT_30M", "IGNORED", claim_paths[0])


def _lease_states(
    leases: list[Lease],
    now: dt.datetime,
    root: Path,
    wake_time: dt.datetime | None = None,
    snapshot: GuardSnapshot | None = None,
) -> list[tuple[Lease, LeaseParticipation]]:
    if not leases:
        return []
    observed_snapshot = snapshot or _guard_snapshot(now)
    return [
        (lease, _lease_participation(lease, now, root, observed_snapshot, wake_time))
        for lease in leases
    ]


def _warn_task_owner(
    code: str,
    paths: list[str],
    snapshot: GuardSnapshot,
    *,
    stream: TextIO | None = None,
) -> None:
    match = msa_task_owner.resolve_owner(snapshot.registrations, code, paths)
    warning = msa_task_owner.mismatch_warning(match, code, "--code")
    if warning is not None:
        print(warning, file=stream or sys.stderr)


def _print_ignored(
    states: list[tuple[Lease, LeaseParticipation]], *, stream: TextIO | None = None
) -> None:
    for lease, participation in states:
        if participation.counted:
            continue
        evidence = f" evidence={participation.evidence}" if participation.evidence else ""
        print(
            f"IGNORED {lease['code']} need_gib={lease['need_gib']} "
            f"basis={participation.basis}{evidence}",
            file=stream,
        )


def _lease_usage_snapshot(
    states: Sequence[tuple[Lease, LeaseParticipation]],
) -> dict[int, tuple[int, int]]:
    return {
        id(lease): _lease_usage(lease)
        for lease, participation in states
        if participation.counted and lease.get("paths")
    }


def _status(root: Path, *, measure_untracked: bool) -> int:
    while True:
        observed = _locked_lease_snapshot(root)
        if observed is None:
            continue
        leases, signature = observed
        now = _now_taipei()
        wake_time = msa_run_guard._recent_wake_time(now)  # pyright: ignore[reportPrivateUsage]
        snapshot = _guard_snapshot(now)
        states = _lease_states(leases, now, root, wake_time, snapshot)
        usage_by_lease = {
            id(lease): _lease_usage(lease)
            for lease, participation in states
            if lease.get("paths") and (participation.counted or measure_untracked)
        }
        if not _lease_roster_matches(root, signature):
            continue
        for lease, participation in states:
            state = (
                participation.state
                if participation.counted or participation.basis in {"EXPIRED", "PID_GONE"}
                else "IGNORED"
            )
            match_detail = (
                f" owner_reason={participation.match_reason.replace(' ', '_')}"
                if participation.match_reason
                else ""
            )
            unmeasured = not participation.counted and not measure_untracked
            print(
                f"{state} {lease['code']} "
                f"need_gib={lease['need_gib']} pid={lease['pid']} "
                f"expires_at={lease['expires_at']}"
                f" owner={participation.owner_code or '-'}"
                f" owner_match={participation.match_method}"
                f"{match_detail}"
                f"{_lease_usage_suffix(lease, usage_by_lease, unmeasured=unmeasured)}"
            )
            if not participation.counted:
                evidence = (
                    f" evidence={participation.evidence}" if participation.evidence else ""
                )
                print(f"IGNORED {lease['code']} basis={participation.basis}{evidence}")
        return 0


def _acquire(root: Path, args: argparse.Namespace) -> int:
    while True:
        observed = _locked_lease_snapshot(root)
        if observed is None:
            continue
        leases, signature = observed
        if any(lease["code"] == args.code for lease in leases):
            if not _lease_roster_matches(root, signature):
                continue
            print(f"DUPLICATE {args.code}")
            return 3

        clone_paths = _find_apfs_clone_paths(args.path)
        if clone_paths:
            if not _lease_roster_matches(root, signature):
                continue
            for clone_path in clone_paths:
                print(f"APFS_CLONE_IN_PATH clone={clone_path}")
                print(_APFS_CLONE_PATH_GUIDANCE)
            return _APFS_CLONE_EXIT

        now = _now_taipei()
        wake_time = msa_run_guard._recent_wake_time(now)  # pyright: ignore[reportPrivateUsage]
        snapshot = _guard_snapshot(now)
        _warn_task_owner(args.code, args.path, snapshot)
        states = _lease_states(leases, now, root, wake_time, snapshot)
        usage_by_lease = _lease_usage_snapshot(states)
        active = [lease for lease, state in states if state.counted]
        decision = _reservation_decision(
            active,
            _read_available_bytes(),
            args.need_gib,
            args.max_heavy,
            usage_by_lease,
        )

        with _locked(root):
            if _lease_roster_signature(root) != signature:
                continue
            if decision.allowed:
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

        if not decision.allowed:
            insufficient_gib = max(0.0, decision.requested_gib - decision.remaining_gib)
            print(
                f"BLOCKED available_gib={decision.available_gib:.3f} "
                f"reserved_gib={decision.reserved_gib:.3f} "
                f"reason={decision.reason} "
                f"insufficient_gib={insufficient_gib:.3f}"
            )
            print(
                f"WAIT_COMMAND=tools/msa_space_lease.py wait --code {args.code} "
                f"--need-gib {args.need_gib:g} --floor-gib 4 --max-minutes 90"
            )
            for lease in decision.active_leases:
                used = usage_by_lease.get(id(lease), (0, 0))[0] / GIB
                print(
                    f"ACTIVE {lease['code']} need_gib={lease['need_gib']} "
                    f"used_gib={used:.3f} expires_at={lease['expires_at']}"
                )
            _print_ignored(states)
            return 4
        print(f"ACQUIRED {args.code} need_gib={args.need_gib}")
        _print_ignored(states)
        return 0


def _check(root: Path, args: argparse.Namespace) -> int:
    while True:
        observed = _locked_lease_snapshot(root)
        if observed is None:
            continue
        leases, signature = observed
        target = next((lease for lease in leases if lease["code"] == args.code), None)
        if target is None:
            if not _lease_roster_matches(root, signature):
                continue
            print(f"NOT_FOUND {args.code}")
            return 2

        now = _now_taipei()
        wake_time = msa_run_guard._recent_wake_time(now)  # pyright: ignore[reportPrivateUsage]
        snapshot = _guard_snapshot(now)
        before_states = _lease_states(leases, now, root, wake_time, snapshot)
        before_participation = next(
            participation
            for lease, participation in before_states
            if lease["code"] == args.code
        )
        terminal_stop = before_participation.basis in {"EXPIRED", "DONE", "CONTINUED"}
        lines: list[str] = []
        if terminal_stop:
            lines.append(f"LEASE_NOT_COUNTED code={args.code} basis={before_participation.basis}")
        heartbeat_error: OSError | None = None
        if not terminal_stop:
            try:
                _write_check_activity(root, args.code, now)
            except OSError as exc:
                heartbeat_error = exc
        states = _lease_states(leases, now, root, wake_time, snapshot)
        if heartbeat_error is not None:
            states = [
                (
                    item,
                    LeaseParticipation(True, "CHECK_WRITE_FAILED", "ACTIVE")
                    if item["code"] == args.code
                    else participation,
                )
                for item, participation in states
            ]
            lines.append(f"CHECK_ACTIVITY_ERROR code={args.code} detail={heartbeat_error}")
        elif before_participation.basis in {"IDLE_TIMEOUT_30M", "PID_GONE"}:
            lines.append(f"REACTIVATED {args.code} basis=RECENT_CHECK")

        target = next(item for item, _ in states if item["code"] == args.code)
        clone_paths = _find_apfs_clone_paths(target.get("paths", []))
        usage_by_lease = _lease_usage_snapshot(states)
        if target.get("paths") and id(target) not in usage_by_lease:
            usage_by_lease[id(target)] = _lease_usage(target)
        used_bytes, fallback_files = usage_by_lease.get(id(target), (0, 0))
        used_gib = used_bytes / GIB
        available_bytes = _read_available_bytes()
        available_gib = available_bytes / GIB
        overrun = used_gib > target["need_gib"]
        low_space = available_gib < args.floor_gib
        active = [item for item, participation in states if participation.counted]
        capacity = _reservation_decision(
            active, available_bytes, 0, MAX_HEAVY_LEASES + 1, usage_by_lease
        )
        active_heavy_count = sum(item["need_gib"] >= HEAVY_MIN_GIB for item in active)
        capacity_overrun = capacity.remaining_bytes is None or capacity.remaining_bytes < 0
        yield_codes = (
            _capacity_yield_codes(
                active,
                available_bytes,
                args.code
                if before_participation.basis in {"IDLE_TIMEOUT_30M", "PID_GONE"}
                else None,
            )
            if capacity_overrun
            else []
        )
        too_many_heavy = active_heavy_count > MAX_HEAVY_LEASES
        lines.append(
            f"CHECK {args.code} USED_BYTES={used_bytes} USED_GIB={used_gib:.3f} "
            f"NEED_GIB={target['need_gib']:.3f} "
            f"AVAILABLE_BYTES={available_bytes} AVAILABLE_GIB={available_gib:.3f} "
            f"FLOOR_GIB={args.floor_gib:.3f} FALLBACK_FILES={fallback_files}"
        )
        if capacity_overrun or too_many_heavy:
            reason = (
                "INSUFFICIENT_SPACE_AND_MAX_PARALLEL"
                if capacity_overrun and too_many_heavy
                else "INSUFFICIENT_SPACE"
                if capacity_overrun
                else "MAX_PARALLEL"
            )
            if capacity_overrun and args.code not in yield_codes and not too_many_heavy:
                lines.append(
                    f"CAPACITY_WARN code={args.code} available_gib={available_gib:.3f} "
                    f"reserved_gib={capacity.reserved_gib:.3f} "
                    f"yield_codes={','.join(yield_codes)}"
                )
            else:
                lines.extend(
                    [
                        f"REACTIVATION_BLOCKED code={args.code} reason={reason} "
                        f"available_gib={available_gib:.3f} "
                        f"reserved_gib={capacity.reserved_gib:.3f} "
                        f"active_heavy={active_heavy_count} max_heavy={MAX_HEAVY_LEASES}",
                        f"WAIT_COMMAND=tools/msa_space_lease.py wait --code {args.code} "
                        f"--floor-gib {args.floor_gib:g} --max-minutes 90",
                    ]
                )
        for clone_path in clone_paths:
            lines.append(f"APFS_CLONE_IN_PATH clone={clone_path}")
            lines.append(_APFS_CLONE_PATH_GUIDANCE)
        if overrun:
            lines.append(f"OVERRUN used_gib={used_gib:.3f} need_gib={target['need_gib']:.3f}")
        if low_space:
            lines.append(
                f"LOW_SPACE available_gib={available_gib:.3f} floor_gib={args.floor_gib:.3f}"
            )

        with _locked(root):
            if _lease_roster_signature(root) != signature:
                continue
        print("\n".join(lines))
        return (
            5
            if overrun
            or low_space
            or (capacity_overrun and args.code in yield_codes)
            or too_many_heavy
            or terminal_stop
            or heartbeat_error is not None
            else 0
        )


def _preview(root: Path, args: argparse.Namespace) -> int:
    while True:
        snapshot = _lease_snapshot(root)
        if snapshot is None:
            continue
        leases, signature = snapshot
        now = _now_taipei()
        wake_time = msa_run_guard._recent_wake_time(now)  # pyright: ignore[reportPrivateUsage]
        guard_snapshot = _guard_snapshot(now)
        states = _lease_states(leases, now, root, wake_time, guard_snapshot)
        duplicate = any(lease["code"] == args.code for lease in leases)
        active = [lease for lease, state in states if state.counted]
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
            if not _lease_roster_matches(root, signature):
                continue
            _print_preview(args.code, decision, states, True, usage_by_lease)
            if sys.stderr.isatty():
                _print_ignored(states, stream=sys.stderr)
            return 3

        clone_paths = _find_apfs_clone_paths(args.path)
        if clone_paths:
            if not _lease_roster_matches(root, signature):
                continue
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
        if not _lease_roster_matches(root, signature):
            continue
        _print_preview(args.code, decision, states, False, usage_by_lease)
        if sys.stderr.isatty():
            _print_ignored(states, stream=sys.stderr)
        return 0 if decision.allowed else 4


def _release(root: Path, args: argparse.Namespace) -> int:
    with _locked(root):
        target = root / f"{args.code}.json"
        try:
            target.unlink()
        except FileNotFoundError:
            print(f"NOT_FOUND {args.code}")
        else:
            print(f"RELEASED {args.code}")
    return 0


def can_acquire_lease(
    root: Path,
    *,
    code: str,
    need_gib: float,
    paths: Sequence[str] = (),
    max_heavy: int = MAX_HEAVY_LEASES,
) -> tuple[bool, str]:
    """Check whether a space lease can be acquired right now without creating one."""
    validated_paths = [validate_lease_path(path) for path in paths]
    while True:
        snapshot = _lease_snapshot(root)
        if snapshot is None:
            continue
        leases, signature = snapshot
        if any(lease["code"] == code for lease in leases):
            if not _lease_roster_matches(root, signature):
                continue
            return False, "DUPLICATE"
        if _find_apfs_clone_paths(validated_paths):
            if not _lease_roster_matches(root, signature):
                continue
            return False, "APFS_CLONE_IN_PATH"
        now = _now_taipei()
        wake_time = msa_run_guard._recent_wake_time(now)  # pyright: ignore[reportPrivateUsage]
        guard_snapshot = _guard_snapshot(now)
        states = _lease_states(leases, now, root, wake_time, guard_snapshot)
        active = [lease for lease, state in states if state.counted]
        usage_by_lease = _lease_usage_snapshot(states)
        decision = _reservation_decision(
            active,
            _read_available_bytes(),
            need_gib,
            max_heavy,
            usage_by_lease,
        )
        if not _lease_roster_matches(root, signature):
            continue
        return decision.allowed, decision.reason


def acquire_lease(
    root: Path,
    *,
    code: str,
    need_gib: float,
    paths: Sequence[str] = (),
    pid: int | None = None,
    max_heavy: int = MAX_HEAVY_LEASES,
    hours: float = 12.0,
) -> tuple[bool, str]:
    """Atomically acquire a space lease, measuring existing leases outside the lock."""
    validated_paths = list(dict.fromkeys(validate_lease_path(path) for path in paths))
    while True:
        observed = _locked_lease_snapshot(root)
        if observed is None:
            continue
        leases, signature = observed
        if any(lease["code"] == code for lease in leases):
            if not _lease_roster_matches(root, signature):
                continue
            return False, "DUPLICATE"
        if _find_apfs_clone_paths(validated_paths):
            if not _lease_roster_matches(root, signature):
                continue
            return False, "APFS_CLONE_IN_PATH"
        now = _now_taipei()
        wake_time = msa_run_guard._recent_wake_time(now)  # pyright: ignore[reportPrivateUsage]
        guard_snapshot = _guard_snapshot(now)
        states = _lease_states(leases, now, root, wake_time, guard_snapshot)
        usage_by_lease = _lease_usage_snapshot(states)
        active = [lease for lease, state in states if state.counted]
        decision = _reservation_decision(
            active,
            _read_available_bytes(),
            need_gib,
            max_heavy,
            usage_by_lease,
        )
        with _locked(root):
            if _lease_roster_signature(root) != signature:
                continue
            if not decision.allowed:
                return False, decision.reason
            lease: Lease = {
                "code": code,
                "need_gib": need_gib,
                "pid": pid,
                "created_at": now.isoformat(),
                "expires_at": (now + dt.timedelta(hours=hours)).isoformat(),
            }
            if validated_paths:
                lease["paths"] = validated_paths
            try:
                fd = os.open(
                    root / f"{code}.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
                )
            except FileExistsError:
                return False, "DUPLICATE"
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                json.dump(lease, output, ensure_ascii=False)
                output.write("\n")
            return True, "ACQUIRED"


def release_lease(root: Path, *, code: str) -> bool:
    """Release a space lease if present, without creating missing lease roots."""
    if not root.exists():
        return False
    with _locked(root):
        target = root / f"{code}.json"
        try:
            target.unlink()
        except FileNotFoundError:
            return False
        return True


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
    check = commands.add_parser(
        "check",
        help=(
            "Check lease safety; when reservations exceed capacity, "
            "only selected newest leases stop"
        ),
    )
    check.add_argument("--code", required=True, type=_code)
    check.add_argument("--floor-gib", type=_positive_float, default=1.5)
    wait = commands.add_parser("wait")
    wait.add_argument("--code", required=True, type=_code)
    wait.add_argument("--need-gib", type=_positive_float)
    wait.add_argument("--path", action="append", type=_path_argument, default=[])
    wait.add_argument("--floor-gib", type=_positive_float, default=4.0)
    wait.add_argument("--max-minutes", type=_positive_float, default=90.0)
    wait.add_argument("--poll-seconds", type=_positive_float, default=WAIT_POLL_SECONDS)
    wait.add_argument("--report-seconds", type=_positive_float, default=WAIT_REPORT_SECONDS)
    status = commands.add_parser("status")
    status.add_argument(
        "--measure-untracked",
        action="store_true",
        help="Measure path usage for expired and otherwise uncounted leases too.",
    )
    audit = commands.add_parser("audit")
    audit.add_argument("--expired-only", action="store_true")
    audit.add_argument("--json", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    action_args = sys.argv[1:] if argv is None else argv
    version_status = check_official_tool_version("msa_space_lease", action_args)
    if version_status != 0:
        return version_status
    args = _parser().parse_args(action_args)
    root = Path(os.environ.get("MSA_SPACE_LEASE_ROOT", str(DEFAULT_ROOT)))
    try:
        if args.command == "wait":
            if args.need_gib is None:
                with _locked(root):
                    current = next(
                        (lease for lease in _read_leases(root) if lease["code"] == args.code), None
                    )
                    if current is not None:
                        args.need_gib = current["need_gib"]
                        if not args.path:
                            args.path = current.get("paths", [])
                    elif args.path:
                        print(
                            "ERROR --need-gib is required when --path is supplied", file=sys.stderr
                        )
                        return 1
            return _wait_command(root, args)
        if args.command == "audit":
            return _audit(root, expired_only=args.expired_only, as_json=args.json)
        if args.command == "status":
            return _status(root, measure_untracked=args.measure_untracked)
        if args.command == "preview":
            return _preview(root, args)
        if args.command == "release":
            return _release(root, args)
        if args.command == "check":
            return _check(root, args)
        return _acquire(root, args)
    except (OSError, ValueError, OverflowError, subprocess.SubprocessError) as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return 1

if __name__ == "__main__":
    raise SystemExit(main())
