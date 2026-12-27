#!/usr/bin/env python3
"""Preview and safely garbage-collect expired or PID_GONE space-lease files.

By default this tool is strictly read-only: it never creates locks, modifies or
removes lease JSON files, or deletes any task output directory. ``--execute``
requires an interactive terminal and an exact lowercase ``y`` confirmation, then
re-verifies each candidate under the same directory ``flock`` used by
``tools/msa_space_lease.py`` before unlinking only the lease JSON file.

Expired or PID_GONE leases whose referenced directories still occupy at least
``--min-leftover-mib`` (default 50 MiB) are reported as
``LEFTOVER_DIR_FOR_REVIEW`` so the Owner can review them separately via
``tools/msa_delete.py``.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import math
import os
import re
import shlex
import stat
import sys
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal, TextIO, cast

if __package__:
    from .msa_space_lease import DEFAULT_ROOT, GIB, TAIPEI, Lease
    from .msa_space_snapshot import private_size_for_path
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tools.msa_space_lease import DEFAULT_ROOT, GIB, TAIPEI, Lease
    from tools.msa_space_snapshot import private_size_for_path

MIB = 1024**2
DEFAULT_MIN_LEFTOVER_MIB = 50.0
SCHEMA_VERSION = 1
_MAX_LEASE_BYTES = sys.maxsize
_SAFE_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_WAIT_PREFIX = ".msa-wait-"

MAIN_CHECKOUT = Path("/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis")
MAIN_PYTHON = MAIN_CHECKOUT / ".venv/bin/python"
MAIN_TOOL = MAIN_CHECKOUT / "tools/msa_space_lease_gc.py"
MAIN_DELETE_TOOL = MAIN_CHECKOUT / "tools/msa_delete.py"

LeaseStatus = Literal[
    "ACTIVE_KEEP",
    "RELEASABLE_EXPIRED",
    "RELEASABLE_PID_GONE",
    "INVALID_JSON",
]
RELEASABLE_STATUSES: frozenset[str] = frozenset({"RELEASABLE_EXPIRED", "RELEASABLE_PID_GONE"})


@dataclass(frozen=True)
class LeaseEntry:
    file: str
    code: str | None
    status: LeaseStatus
    reason: str
    pid: int | None
    pid_status: str
    need_gib: float | None
    created_at: str | None
    expires_at: str | None
    paths: list[str]
    error: str | None = None


@dataclass(frozen=True)
class LeftoverDir:
    path: str
    status: Literal["LEFTOVER_DIR_FOR_REVIEW"]
    bytes: int
    mib: float
    gib: float
    lease_codes: list[str]
    fallback_files: int
    referenced_by_active: bool
    errors: list[str]
    review_command: str


@dataclass(frozen=True)
class ExecutionItem:
    file: str
    code: str | None
    action: str
    before_status: LeaseStatus
    after_status: LeaseStatus | None
    reason: str


@dataclass(frozen=True)
class ScanReport:
    schema_version: int
    mode: Literal["preview", "execute"]
    root: str
    checked_at: str
    min_leftover_mib: float
    min_leftover_bytes: int
    summary: dict[str, int | float]
    leases: list[dict[str, object]]
    leftover_dirs: list[dict[str, object]]
    owner_command: str
    execution: dict[str, object] | None = None


def _now_taipei() -> dt.datetime:
    return dt.datetime.now(TAIPEI)


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> object:
    raise ValueError(f"invalid JSON numeric constant: {value}")


def _is_interactive(stream: TextIO) -> bool:
    isatty = getattr(stream, "isatty", None)
    return bool(callable(isatty) and isatty())


def _default_root() -> Path:
    return Path(os.environ.get("MSA_SPACE_LEASE_ROOT", str(DEFAULT_ROOT)))


def _non_negative_float(value: str) -> float:
    try:
        number = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a non-negative finite number") from exc
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError("must be a non-negative finite number")
    return number


def _pid_status(pid: int | None) -> str:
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
    except OverflowError:
        return "PID_INVALID"
    except OSError:
        return "PID_UNVERIFIED"
    return "PID_ALIVE"


def _parse_and_validate_lease(entry: Path) -> tuple[Lease, tuple[int, int]]:
    info = entry.lstat()
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(f"symlink lease entry is not allowed: {entry.name}")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"non-regular lease entry is not allowed: {entry.name}")

    raw_text = entry.read_text(encoding="utf-8")
    raw: object = json.loads(
        raw_text,
        object_pairs_hook=_unique_json_object,
        parse_constant=_reject_json_constant,
    )
    if not isinstance(raw, dict):
        raise ValueError(f"lease JSON must be an object: {entry.name}")
    data = cast(dict[str, object], raw)

    code = data.get("code")
    need = data.get("need_gib")
    pid = data.get("pid")
    created = data.get("created_at")
    expires = data.get("expires_at")
    paths_value = data.get("paths", [])

    if not isinstance(code, str) or not _SAFE_CODE_RE.fullmatch(code) or code != entry.stem:
        raise ValueError(f"invalid or mismatched code in {entry.name}")
    if not isinstance(need, (int, float)) or isinstance(need, bool):
        raise ValueError(f"invalid need_gib in {entry.name}")
    try:
        need_gib = float(need)
        need_bytes = need_gib * GIB
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"invalid need_gib in {entry.name}") from exc
    if (
        not math.isfinite(need_gib)
        or need_gib <= 0
        or not math.isfinite(need_bytes)
        or need_bytes > _MAX_LEASE_BYTES
    ):
        raise ValueError(f"out-of-range need_gib in {entry.name}")
    if pid is not None and (type(pid) is not int or pid <= 0):
        raise ValueError(f"invalid pid in {entry.name}")
    if not isinstance(created, str) or not isinstance(expires, str):
        raise ValueError(f"missing timestamps in {entry.name}")
    try:
        created_at = dt.datetime.fromisoformat(created)
        expires_at = dt.datetime.fromisoformat(expires)
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"invalid ISO timestamp in {entry.name}") from exc
    if created_at.utcoffset() is None or expires_at.utcoffset() is None:
        raise ValueError(f"timestamps must include timezone offset in {entry.name}")
    if expires_at <= created_at:
        raise ValueError(f"expires_at must follow created_at in {entry.name}")
    if not isinstance(paths_value, list):
        raise ValueError(f"paths must be a list in {entry.name}")
    paths: list[str] = []
    for raw_path in cast(list[object], paths_value):
        if not isinstance(raw_path, str) or not Path(raw_path).is_absolute():
            raise ValueError(f"paths must contain absolute path strings in {entry.name}")
        paths.append(raw_path)

    lease: Lease = {
        "code": code,
        "need_gib": need_gib,
        "pid": pid,
        "created_at": created,
        "expires_at": expires,
    }
    if paths:
        lease["paths"] = paths
    return lease, (info.st_dev, info.st_ino)


def _classify_lease(entry: Path, now: dt.datetime) -> tuple[LeaseEntry, tuple[int, int] | None]:
    try:
        lease, file_identity = _parse_and_validate_lease(entry)
    except (OSError, ValueError, UnicodeDecodeError, RecursionError, OverflowError) as exc:
        return (
            LeaseEntry(
                file=entry.name,
                code=None,
                status="INVALID_JSON",
                reason="INVALID_JSON_SKIPPED",
                pid=None,
                pid_status="PID_UNKNOWN",
                need_gib=None,
                created_at=None,
                expires_at=None,
                paths=[],
                error=str(exc),
            ),
            None,
        )

    expires_at = dt.datetime.fromisoformat(lease["expires_at"])
    pid_state = _pid_status(lease["pid"])
    if expires_at <= now:
        status: LeaseStatus = "RELEASABLE_EXPIRED"
        reason = "EXPIRED"
    elif pid_state == "PID_GONE":
        status = "RELEASABLE_PID_GONE"
        reason = "PID_GONE"
    else:
        status = "ACTIVE_KEEP"
        reason = pid_state if lease["pid"] is not None else "UNEXPIRED_PID_NONE"

    return (
        LeaseEntry(
            file=entry.name,
            code=lease["code"],
            status=status,
            reason=reason,
            pid=lease["pid"],
            pid_status=pid_state,
            need_gib=lease["need_gib"],
            created_at=lease["created_at"],
            expires_at=lease["expires_at"],
            paths=list(lease.get("paths", [])),
        ),
        file_identity,
    )


def _measure_path_bytes(target: Path) -> tuple[int, int, list[str]]:
    """Measure private bytes under ``target`` without following symlinks."""
    errors: list[str] = []
    try:
        root_info = target.lstat()
    except FileNotFoundError:
        return 0, 0, []
    except OSError as exc:
        return 0, 0, [f"{target}: {exc}"]

    pending: list[tuple[Path, os.stat_result | None]] = [(target, root_info)]
    seen: set[tuple[int, int]] = set()
    allocated_bytes = 0
    fallback_files = 0
    while pending:
        path, known_info = pending.pop()
        try:
            info = known_info if known_info is not None else path.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            errors.append(f"{path}: {exc}")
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
        try:
            with os.scandir(path) as entries:
                for child in entries:
                    pending.append((Path(child.path), None))
        except OSError as exc:
            errors.append(f"{path}: {exc}")
    return allocated_bytes, fallback_files, errors


def _format_command(parts: list[str]) -> str:
    return " ".join(shlex.quote(part) for part in parts)


def _build_owner_command(root: Path, min_leftover_mib: float) -> str:
    parts = [str(MAIN_PYTHON), "-B", str(MAIN_TOOL), "--execute"]
    if root != DEFAULT_ROOT:
        parts.extend(["--root", str(root)])
    if min_leftover_mib != DEFAULT_MIN_LEFTOVER_MIB:
        parts.extend(["--min-leftover-mib", f"{min_leftover_mib:g}"])
    return _format_command(parts)


def _build_review_command(path: str) -> str:
    return _format_command([str(MAIN_PYTHON), "-B", str(MAIN_DELETE_TOOL), path])


def _is_same_or_nested(candidate: Path, other: Path) -> bool:
    return candidate == other or other in candidate.parents


def _deduplicated_total_bytes(dirs: list[LeftoverDir]) -> int:
    """Sum leftover bytes without double-counting nested flagged directories."""
    ordered = sorted(
        ((Path(item.path).resolve(strict=False), item.bytes) for item in dirs),
        key=lambda pair: (len(pair[0].parts), str(pair[0])),
    )
    kept_roots: list[Path] = []
    total = 0
    for path, size_bytes in ordered:
        if any(_is_same_or_nested(path, existing) for existing in kept_roots):
            continue
        kept_roots.append(path)
        total += size_bytes
    return total


def _list_lease_files(root: Path) -> list[Path]:
    try:
        info = root.stat()
    except FileNotFoundError:
        return []
    if not stat.S_ISDIR(info.st_mode):
        raise NotADirectoryError(f"lease root is not a directory: {root}")
    return sorted(entry for entry in root.glob("*.json") if not entry.name.startswith(_WAIT_PREFIX))


def _scan(
    root: Path,
    *,
    min_leftover_mib: float,
    now: dt.datetime,
) -> tuple[list[LeaseEntry], list[LeftoverDir]]:
    entries: list[LeaseEntry] = []
    for path in _list_lease_files(root):
        lease_entry, _ = _classify_lease(path, now)
        entries.append(lease_entry)

    active_paths: list[Path] = []
    for entry in entries:
        if entry.status == "ACTIVE_KEEP":
            active_paths.extend(Path(p).resolve(strict=False) for p in entry.paths)

    releasable_path_codes: dict[str, set[str]] = {}
    for entry in entries:
        if entry.status not in RELEASABLE_STATUSES or entry.code is None:
            continue
        for raw_path in entry.paths:
            resolved = str(Path(raw_path).resolve(strict=False))
            releasable_path_codes.setdefault(resolved, set()).add(entry.code)

    min_leftover_bytes = math.ceil(min_leftover_mib * MIB)
    leftover_dirs: list[LeftoverDir] = []
    for resolved_str in sorted(releasable_path_codes):
        resolved_path = Path(resolved_str)
        used_bytes, fallback_files, errors = _measure_path_bytes(resolved_path)
        if used_bytes < min_leftover_bytes:
            continue
        referenced_by_active = any(
            _is_same_or_nested(resolved_path, active) or _is_same_or_nested(active, resolved_path)
            for active in active_paths
        )
        leftover_dirs.append(
            LeftoverDir(
                path=resolved_str,
                status="LEFTOVER_DIR_FOR_REVIEW",
                bytes=used_bytes,
                mib=round(used_bytes / MIB, 2),
                gib=round(used_bytes / GIB, 4),
                lease_codes=sorted(releasable_path_codes[resolved_str]),
                fallback_files=fallback_files,
                referenced_by_active=referenced_by_active,
                errors=errors,
                review_command=_build_review_command(resolved_str),
            )
        )
    leftover_dirs.sort(key=lambda item: (-item.bytes, item.path))
    return entries, leftover_dirs


def _build_report(
    root: Path,
    *,
    mode: Literal["preview", "execute"],
    min_leftover_mib: float,
    now: dt.datetime,
    entries: list[LeaseEntry],
    leftover_dirs: list[LeftoverDir],
    execution: dict[str, object] | None = None,
) -> ScanReport:
    expired_count = sum(1 for item in entries if item.status == "RELEASABLE_EXPIRED")
    pid_gone_count = sum(1 for item in entries if item.status == "RELEASABLE_PID_GONE")
    active_count = sum(1 for item in entries if item.status == "ACTIVE_KEEP")
    invalid_count = sum(1 for item in entries if item.status == "INVALID_JSON")
    total_leftover_bytes = _deduplicated_total_bytes(leftover_dirs)
    released_count = 0
    skipped_count = 0
    if execution is not None:
        raw_results = cast(list[dict[str, object]], execution.get("results", []))
        released_count = sum(1 for row in raw_results if row.get("action") == "RELEASED")
        skipped_count = sum(1 for row in raw_results if row.get("action") != "RELEASED")

    summary: dict[str, int | float] = {
        "total_files": len(entries),
        "releasable_count": expired_count + pid_gone_count,
        "releasable_expired_count": expired_count,
        "releasable_pid_gone_count": pid_gone_count,
        "active_keep_count": active_count,
        "invalid_json_count": invalid_count,
        "leftover_dir_count": len(leftover_dirs),
        "leftover_total_bytes": total_leftover_bytes,
        "leftover_total_mib": round(total_leftover_bytes / MIB, 2),
        "leftover_total_gib": round(total_leftover_bytes / GIB, 4),
        "released_count": released_count,
        "skipped_count": skipped_count,
    }
    return ScanReport(
        schema_version=SCHEMA_VERSION,
        mode=mode,
        root=str(root),
        checked_at=now.isoformat(),
        min_leftover_mib=min_leftover_mib,
        min_leftover_bytes=math.ceil(min_leftover_mib * MIB),
        summary=summary,
        leases=[asdict(entry) for entry in entries],
        leftover_dirs=[asdict(item) for item in leftover_dirs],
        owner_command=_build_owner_command(root, min_leftover_mib),
        execution=execution,
    )


@contextmanager
def _locked_root(root: Path) -> Generator[None]:
    fd = os.open(root, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _execute_releases(root: Path, candidates: list[LeaseEntry]) -> list[ExecutionItem]:
    """Re-verify and unlink only releasable lease JSON files under flock."""
    results: list[ExecutionItem] = []
    with _locked_root(root):
        resolved_root = root.resolve(strict=True)
        for candidate in candidates:
            target = root / candidate.file
            if (
                target.parent.resolve(strict=False) != resolved_root
                or target.suffix != ".json"
                or target.name.startswith(_WAIT_PREFIX)
            ):
                results.append(
                    ExecutionItem(
                        file=candidate.file,
                        code=candidate.code,
                        action="SKIPPED_UNSAFE_PATH",
                        before_status=candidate.status,
                        after_status=None,
                        reason="target path failed containment check",
                    )
                )
                continue
            try:
                target.lstat()
            except FileNotFoundError:
                results.append(
                    ExecutionItem(
                        file=candidate.file,
                        code=candidate.code,
                        action="SKIPPED_MISSING",
                        before_status=candidate.status,
                        after_status=None,
                        reason="lease file already absent",
                    )
                )
                continue

            recheck_now = _now_taipei()
            after_entry, file_identity = _classify_lease(target, recheck_now)
            if after_entry.status == "ACTIVE_KEEP":
                results.append(
                    ExecutionItem(
                        file=candidate.file,
                        code=after_entry.code,
                        action="SKIPPED_BECAME_ACTIVE",
                        before_status=candidate.status,
                        after_status=after_entry.status,
                        reason=after_entry.reason,
                    )
                )
                continue
            if after_entry.status == "INVALID_JSON" or file_identity is None:
                results.append(
                    ExecutionItem(
                        file=candidate.file,
                        code=candidate.code,
                        action="SKIPPED_INVALID_JSON",
                        before_status=candidate.status,
                        after_status=after_entry.status,
                        reason=after_entry.error or "invalid lease JSON on recheck",
                    )
                )
                continue
            if after_entry.status not in RELEASABLE_STATUSES:
                results.append(
                    ExecutionItem(
                        file=candidate.file,
                        code=after_entry.code,
                        action="SKIPPED_NOT_RELEASABLE",
                        before_status=candidate.status,
                        after_status=after_entry.status,
                        reason=after_entry.reason,
                    )
                )
                continue
            try:
                latest_info = target.lstat()
                if stat.S_ISLNK(latest_info.st_mode) or not stat.S_ISREG(latest_info.st_mode):
                    results.append(
                        ExecutionItem(
                            file=candidate.file,
                            code=after_entry.code,
                            action="SKIPPED_UNSAFE_PATH",
                            before_status=candidate.status,
                            after_status=after_entry.status,
                            reason="lease file is no longer a regular file",
                        )
                    )
                    continue
                if (latest_info.st_dev, latest_info.st_ino) != file_identity:
                    results.append(
                        ExecutionItem(
                            file=candidate.file,
                            code=after_entry.code,
                            action="SKIPPED_CHANGED_ON_DISK",
                            before_status=candidate.status,
                            after_status=after_entry.status,
                            reason="lease inode changed before unlink",
                        )
                    )
                    continue
                target.unlink()
            except FileNotFoundError:
                results.append(
                    ExecutionItem(
                        file=candidate.file,
                        code=after_entry.code,
                        action="SKIPPED_MISSING",
                        before_status=candidate.status,
                        after_status=after_entry.status,
                        reason="lease file removed concurrently",
                    )
                )
                continue
            results.append(
                ExecutionItem(
                    file=candidate.file,
                    code=after_entry.code,
                    action="RELEASED",
                    before_status=candidate.status,
                    after_status=after_entry.status,
                    reason=after_entry.reason,
                )
            )
    return results


def _read_confirmation(prompt: str, *, stdin: TextIO, output: TextIO) -> str | None:
    print(prompt, end="", file=output, flush=True)
    try:
        line = stdin.readline()
    except (EOFError, KeyboardInterrupt, OSError):
        return None
    if not line:
        return None
    return line.rstrip("\r\n")


def _print_text_report(report: ScanReport, *, stream: TextIO) -> None:
    summary = report.summary
    print(f"SPACE_LEASE_GC mode={report.mode} root={report.root}", file=stream)
    print(
        f"checked_at={report.checked_at} min_leftover_mib={report.min_leftover_mib:g}",
        file=stream,
    )
    print(
        "SUMMARY "
        f"total={summary['total_files']} "
        f"releasable={summary['releasable_count']} "
        f"(expired={summary['releasable_expired_count']}, "
        f"pid_gone={summary['releasable_pid_gone_count']}) "
        f"active_keep={summary['active_keep_count']} "
        f"invalid_json={summary['invalid_json_count']} "
        f"leftover_dirs={summary['leftover_dir_count']} "
        f"leftover_bytes={summary['leftover_total_bytes']} "
        f"leftover_gib={summary['leftover_total_gib']:.4f}",
        file=stream,
    )
    if report.leases:
        print("", file=stream)
        print("LEASES:", file=stream)
        for item in report.leases:
            code = item["code"] or "-"
            line = (
                f"  {item['status']:20s} file={item['file']} code={code} "
                f"pid={item['pid']} expires_at={item['expires_at'] or '-'} "
                f"reason={item['reason']}"
            )
            if item["error"]:
                line += f" error={item['error']}"
            print(line, file=stream)

    if report.leftover_dirs:
        print("", file=stream)
        print(
            f"LEFTOVER_DIRS (>= {report.min_leftover_mib:g} MiB; never auto-deleted):",
            file=stream,
        )
        for item in report.leftover_dirs:
            active_note = " REFERENCED_BY_ACTIVE" if item["referenced_by_active"] else ""
            codes = ",".join(cast(list[str], item["lease_codes"]))
            print(
                f"  {item['status']} bytes={item['bytes']} "
                f"mib={item['mib']:.2f} gib={item['gib']:.4f} "
                f"codes={codes}{active_note} path={item['path']}",
                file=stream,
            )
            print(f"    review: {item['review_command']}", file=stream)

    if report.execution is not None:
        print("", file=stream)
        print(
            f"EXECUTION confirmed={report.execution['confirmed']} "
            f"released={summary['released_count']} skipped={summary['skipped_count']}",
            file=stream,
        )
        for row in cast(list[dict[str, object]], report.execution.get("results", [])):
            print(
                f"  {row['action']:22s} file={row['file']} "
                f"before={row['before_status']} after={row['after_status'] or '-'} "
                f"reason={row['reason']}",
                file=stream,
            )

    print("", file=stream)
    print(f"OWNER_COMMAND={report.owner_command}", file=stream)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=None,
        help="Lease directory (defaults to MSA_SPACE_LEASE_ROOT or the project space-leases dir).",
    )
    parser.add_argument(
        "--min-leftover-mib",
        type=_non_negative_float,
        default=DEFAULT_MIN_LEFTOVER_MIB,
        help="Report leftover directories >= this size in MiB (default: 50).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON output.",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Release only confirmed RELEASABLE_EXPIRED/RELEASABLE_PID_GONE lease JSON files.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(sys.argv[1:] if argv is None else argv)
    root = (args.root if args.root is not None else _default_root()).expanduser()
    now = _now_taipei()

    if args.execute and not (_is_interactive(sys.stdin) and _is_interactive(sys.stdout)):
        print(
            "REFUSED: --execute requires an interactive terminal for lowercase 'y' confirmation.",
            file=sys.stderr,
        )
        return 2

    try:
        entries, leftover_dirs = _scan(root, min_leftover_mib=args.min_leftover_mib, now=now)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return 1

    candidates = [entry for entry in entries if entry.status in RELEASABLE_STATUSES]

    if not args.execute:
        report = _build_report(
            root,
            mode="preview",
            min_leftover_mib=args.min_leftover_mib,
            now=now,
            entries=entries,
            leftover_dirs=leftover_dirs,
        )
        if args.json:
            print(json.dumps(asdict(report), ensure_ascii=False, indent=2))
        else:
            _print_text_report(report, stream=sys.stdout)
        return 0

    prompt_stream = sys.stderr if args.json else sys.stdout
    if not candidates:
        report = _build_report(
            root,
            mode="execute",
            min_leftover_mib=args.min_leftover_mib,
            now=now,
            entries=entries,
            leftover_dirs=leftover_dirs,
            execution={"confirmed": False, "results": [], "note": "no releasable leases"},
        )
        if args.json:
            print(json.dumps(asdict(report), ensure_ascii=False, indent=2))
        else:
            _print_text_report(report, stream=sys.stdout)
        return 0

    preview_report = _build_report(
        root,
        mode="preview",
        min_leftover_mib=args.min_leftover_mib,
        now=now,
        entries=entries,
        leftover_dirs=leftover_dirs,
    )
    _print_text_report(preview_report, stream=prompt_stream)
    print(file=prompt_stream)
    answer = _read_confirmation(
        f"Enter exact lowercase 'y' to release {len(candidates)} lease JSON file(s) "
        "(data directories will NOT be deleted): ",
        stdin=sys.stdin,
        output=prompt_stream,
    )
    if answer != "y":
        print(
            "ABORTED: confirmation was not exact lowercase 'y'; no leases released.",
            file=sys.stderr,
        )
        return 2

    try:
        execution_items = _execute_releases(root, candidates)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return 1

    final_report = _build_report(
        root,
        mode="execute",
        min_leftover_mib=args.min_leftover_mib,
        now=_now_taipei(),
        entries=entries,
        leftover_dirs=leftover_dirs,
        execution={
            "confirmed": True,
            "results": [asdict(item) for item in execution_items],
        },
    )
    if args.json:
        print(json.dumps(asdict(final_report), ensure_ascii=False, indent=2))
    else:
        _print_text_report(final_report, stream=sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
