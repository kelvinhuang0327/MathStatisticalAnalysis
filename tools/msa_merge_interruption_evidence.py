#!/usr/bin/env python3
"""Join merge interruption metadata without opening any SQLite database."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any, cast

MAX_JSON_BYTES = 2_000_000
MAX_CHANGELOG_BYTES = 1_000_000
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
MERGE_STAGES = frozenset({"預覽中", "等 y", "寫入中", "完成", "失敗"})
QUEUE_PHASES = frozenset(
    {
        "PREFLIGHT",
        "WAITING_OWNER",
        "WAITING_SPACE",
        "RUNNING",
        "COMPLETED",
        "REJECTED",
        "FAILED",
        "PREFLIGHT_FAILED",
        "TERMINAL_MISMATCH",
        "LOCK_CONFLICT",
        "INTERRUPTED",
        "PID_REUSED",
        "UNKNOWN",
        "IDLE",
        "LAST_RESULT",
    }
)


def read_metadata(path: Path) -> dict[str, Any] | None:
    """Read a small regular JSON metadata file without following symlinks."""
    try:
        metadata = path.lstat()
        if path.is_symlink() or not path.is_file() or metadata.st_size > MAX_JSON_BYTES:
            return None
        value: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    return cast(dict[str, Any], value) if isinstance(value, dict) else None


def read_jsonl_tail(path: Path) -> tuple[list[dict[str, Any]], str | None]:
    """Read only a bounded tail of an append-only metadata log."""
    try:
        if path.is_symlink() or not path.is_file():
            return [], "missing, symlink, or non-regular changelog"
        with path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            end = stream.tell()
            stream.seek(max(0, end - MAX_CHANGELOG_BYTES))
            raw_lines = stream.read().splitlines()
    except OSError as exc:
        return [], f"changelog unreadable: {type(exc).__name__}"
    rows: list[dict[str, Any]] = []
    invalid = False
    for raw in raw_lines:
        if not raw:
            continue
        try:
            value: object = json.loads(raw)
        except (UnicodeError, ValueError):
            invalid = True
            continue
        if isinstance(value, dict):
            rows.append(cast(dict[str, Any], value))
        else:
            invalid = True
    return rows, "one or more tail records were invalid" if invalid else None


def record_digest(record: dict[str, Any]) -> str | None:
    """Validate clone-source-verification record's self-digest."""
    claimed = record.get("record_sha256")
    if not isinstance(claimed, str) or not SHA256_RE.fullmatch(claimed):
        return None
    payload = {key: value for key, value in record.items() if key != "record_sha256"}
    try:
        normalized = json.loads(json.dumps(payload, ensure_ascii=False))
        encoded = json.dumps(
            normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    except (TypeError, ValueError):
        return None
    return claimed if hashlib.sha256(encoded).hexdigest() == claimed else None


def parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def process_identity(
    pid: int, expected_source: Path, expected_started_at: str | None
) -> str:
    """Return MATCHES, ABSENT, REUSED, or UNKNOWN using process metadata only."""
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=2,
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return "UNKNOWN"
    command = result.stdout.strip()
    if result.returncode != 0 or not command:
        return "ABSENT"
    if "tools/msa_merge.py" not in command or str(expected_source) not in command:
        return "REUSED"
    expected = parse_time(expected_started_at)
    if expected is None:
        return "UNKNOWN"
    try:
        start_result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart="],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=2,
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
        )
        actual = datetime.strptime(start_result.stdout.strip(), "%a %b %d %H:%M:%S %Y")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return "UNKNOWN"
    if actual > expected.replace(tzinfo=None).replace(microsecond=0):
        return "REUSED"
    return "MATCHES"


def observe_queue_phase(row: dict[str, Any]) -> str:
    """Mirror the queue's PID-start-token check using process metadata only."""
    phase = row.get("phase")
    if phase not in {"PREFLIGHT", "RUNNING", "WAITING_SPACE", "WAITING_OWNER"}:
        return phase if isinstance(phase, str) and phase in QUEUE_PHASES else "UNKNOWN"
    pid = row.get("pid")
    pid_start = row.get("pid_start")
    if not isinstance(pid, int) or pid <= 0 or not isinstance(pid_start, str):
        return "UNKNOWN"
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart="],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
        )
    except (OSError, subprocess.SubprocessError):
        return "UNKNOWN"
    token = result.stdout.strip()
    if result.returncode != 0 or not token:
        return "INTERRUPTED"
    return phase if token == pid_start else "PID_REUSED"


def same_source(row: dict[str, Any], expected_source: str) -> bool:
    return any(
        row.get(key) == expected_source
        for key in ("source", "source_path", "stage_path", "input_path")
    )


def same_target(row: dict[str, Any], expected_target: str | None) -> bool:
    if expected_target is None:
        return False
    return any(
        row.get(key) == expected_target
        for key in ("target", "target_path", "database_path")
    )


def classify(
    *,
    pid: int,
    source: str,
    started_at: str | None,
    merge_records: list[dict[str, Any]],
    queue_records: list[dict[str, Any]],
    changelog_records: list[dict[str, Any]],
    verification: dict[str, Any] | None,
    current_process: str,
    target: str | None = None,
) -> dict[str, Any]:
    """Classify only evidence that can be tied to this exact invocation."""
    matching_merge = [
        row for row in merge_records
        if row.get("pid") == pid and same_source(row, source)
    ]
    matching_queue = [
        row for row in queue_records
        if row.get("pid") == pid and same_source(row, source)
    ]
    exact_start = parse_time(started_at)
    if exact_start is not None:
        matching_merge = [
            row for row in matching_merge
            if parse_time(row.get("entered_at")) == exact_start
            or parse_time(row.get("started_at")) == exact_start
        ]
        matching_queue = [
            row for row in matching_queue
            if parse_time(row.get("started_at")) == exact_start
            or parse_time(row.get("entered_at")) == exact_start
        ]
    terminal_records = [
        row for row in matching_merge + matching_queue
        if isinstance(row.get("exit_code"), int)
        or row.get("phase") in {"COMPLETED", "FAILED", "ROLLED_BACK"}
        or row.get("stage") in {"完成", "失敗", "已回滾", "回滾完成"}
    ]

    evidence: list[str] = []
    missing: list[str] = []
    linked_changelog: list[dict[str, Any]] = []
    for record in matching_merge + matching_queue:
        run_id = record.get("run_id")
        source_sha = record.get("source_sha256")
        invocation_start = record.get("started_at") or record.get("entered_at")
        linked_changelog.extend(
            row for row in changelog_records
            if row.get("pid") == pid
            and same_source(row, source)
            and same_target(row, target)
            and (
                (isinstance(run_id, str) and run_id in {row.get("run_id"), row.get("batch_run_id")})
                or (
                    isinstance(invocation_start, str)
                    and row.get("started_at") == invocation_start
                )
            )
            and isinstance(source_sha, str)
            and row.get("source_sha256") == source_sha
        )

    if current_process == "MATCHES":
        classification = "IN_PROGRESS"
        evidence.append("exact merge process command and source are currently present")
    elif current_process == "REUSED":
        classification = "INTERRUPTED_UNKNOWN"
        evidence.append("PID currently belongs to a different process")
    else:
        passed = [
            row for row in terminal_records
            if row.get("exit_code") == 0
            and row.get("result") in {"success", "completed"}
            and isinstance(row.get("source_sha256"), str)
            and SHA256_RE.fullmatch(cast(str, row.get("source_sha256"))) is not None
            and any(
                item.get("integrity_check") == "ok"
                and item.get("foreign_key_check") == "ok"
                for item in linked_changelog
            )
        ]
        rolled_back = [
            row for row in terminal_records
            if row.get("result") == "rolled_back"
            and isinstance(row.get("before_sha256"), str)
            and row.get("before_sha256") == row.get("after_sha256")
            and any(
                item.get("pid") == pid
                and same_source(item, source)
                and same_target(item, target)
                and item.get("operation") == "rollback"
                and item.get("after_sha256") == row.get("after_sha256")
                and item.get("run_id") == row.get("run_id")
                and item.get("source_sha256") == row.get("source_sha256")
                for item in changelog_records
            )
        ]
        if passed:
            classification = "COMPLETED_SAME_RUN"
            evidence.append("matching terminal success and integrity/FK changelog records")
        elif rolled_back:
            classification = "ROLLED_BACK_SAME_RUN"
            evidence.append("matching invocation explicitly records rollback")
        elif matching_merge or matching_queue:
            classification = "INTERRUPTED_UNKNOWN"
            evidence.append("matching invocation metadata lacks a terminal outcome")
        else:
            classification = "INTERRUPTED_UNKNOWN"
            evidence.append("no retained status row directly binds PID and source")

    if not matching_merge and not matching_queue:
        missing.extend(["retained PID/source-bound status row", "same-invocation terminal exit"])
    elif not terminal_records:
        missing.append("same-invocation terminal exit")
    if not linked_changelog:
        missing.extend(["same-invocation changelog row", "source SHA linked to the invocation"])
    later_snapshot: dict[str, Any] | None = None
    if verification is not None:
        digest = record_digest(verification)
        verification_time = parse_time(verification.get("verified_at"))
        prior_after = [
            row.get("after_sha256")
            for row in changelog_records
            if row.get("after_sha256") == verification.get("sha256")
        ]
        if (
            digest is not None
            and verification.get("sha256") in prior_after
            and verification.get("quick_check") == "ok"
            and verification_time is not None
            and (exact_start is None or verification_time > exact_start)
        ):
            later_snapshot = {
                "classification": "LATER_SNAPSHOT_MATCHES_PRIOR_CHANGELOG",
                "verified_at": verification.get("verified_at"),
                "sha256": verification.get("sha256"),
                "quick_check": verification.get("quick_check"),
                "record_digest_valid": True,
                "source_path": verification.get("source_path"),
                "note": (
                    "snapshot is later than the invocation and is not linked "
                    "to its completion or rollback"
                ),
            }
            if classification == "INTERRUPTED_UNKNOWN":
                evidence.append("later independent snapshot matches a prior changelog SHA")
        else:
            evidence.append(
                "verification record did not establish a validated later snapshot relation"
            )
            if digest is None:
                missing.append("valid verification-record self-digest")
    else:
        missing.append("verification record")

    return {
        "classification": classification,
        "pid": pid,
        "source": source,
        "started_at": started_at,
        "current_process": current_process,
        "evidence": evidence,
        "missing": list(dict.fromkeys(missing)),
        "same_invocation_merge_records": matching_merge,
        "same_invocation_queue_records": matching_queue,
        "same_invocation_changelog_records": linked_changelog,
        "later_snapshot": later_snapshot,
        "formal_database_opened": False,
        "recovery_or_import_started": False,
    }


def collect(root: Path, pid: int, source: Path, started_at: str | None,
            verification_path: Path | None) -> dict[str, Any]:
    guard_input_issues: list[str] = []
    scratch = root / ".task-data" / "_scratch"
    merge_status = scratch / "msa_merge_status"
    queue_status = scratch / "msa-import-queue"
    latest_merge = read_metadata(merge_status / "latest.json")
    if (
        latest_merge is None
        or not isinstance(latest_merge.get("pid"), int)
        or isinstance(latest_merge.get("pid"), bool)
        or cast(int, latest_merge.get("pid", 0)) <= 0
        or not isinstance(latest_merge.get("source_path"), str)
        or not isinstance(latest_merge.get("entered_at"), str)
        or parse_time(latest_merge.get("entered_at")) is None
        or latest_merge.get("stage") not in MERGE_STAGES
    ):
        guard_input_issues.append("merge status latest metadata missing or unreadable")
    history_path = merge_status / "history.jsonl"
    merge_records: list[dict[str, Any]] = []
    if latest_merge is not None:
        merge_records.append(latest_merge)
    history, history_error = read_jsonl_tail(history_path)
    merge_records.extend(history)
    if history_error is not None:
        guard_input_issues.append("merge status history missing or contains invalid records")
    queue_records: list[dict[str, Any]] = []
    latest_queue = read_metadata(queue_status / "latest.json")
    if (
        latest_queue is None
        or not isinstance(latest_queue.get("phase"), str)
        or latest_queue.get("phase") not in QUEUE_PHASES
    ):
        guard_input_issues.append("queue latest metadata missing or unreadable")
    if latest_queue is not None:
        latest_queue["observed_phase"] = observe_queue_phase(latest_queue)
        queue_records.append(latest_queue)
    runs_directory = queue_status / "runs"
    try:
        runs_directory.lstat()
        if runs_directory.is_symlink() or not runs_directory.is_dir():
            guard_input_issues.append("queue runs directory is a symlink or not a directory")
        else:
            try:
                run_entries = list(runs_directory.iterdir())
            except OSError:
                run_entries = []
                guard_input_issues.append("queue runs directory is not readable")
            for run_dir in run_entries:
                if not run_dir.is_dir() or run_dir.is_symlink():
                    guard_input_issues.append("queue runs directory contains a non-directory entry")
                    continue
                row = read_metadata(run_dir / "state.json")
                if row is None:
                    guard_input_issues.append("queue run state missing or unreadable")
                    continue
                row["observed_phase"] = observe_queue_phase(row)
                queue_records.append(row)
    except OSError:
        guard_input_issues.append("queue runs directory missing or unreadable")
    changelog_path = root / "data" / "databases" / "MERGE_CHANGELOG.jsonl"
    changelog, changelog_error = read_jsonl_tail(changelog_path)
    if changelog_error is not None:
        guard_input_issues.append("merge changelog missing or contains invalid records")
    verification = read_metadata(verification_path) if verification_path else None
    proc = process_identity(pid, source, started_at)
    report = classify(
        pid=pid,
        source=str(source),
        started_at=started_at,
        merge_records=merge_records,
        queue_records=queue_records,
        changelog_records=changelog,
        verification=verification,
        current_process=proc,
        target=str(root / "data" / "databases" / "replay-backfill.sqlite3"),
    )
    target = root / "data" / "databases" / "replay-backfill.sqlite3"
    try:
        stat = target.lstat()
        report["formal_target_stat"] = {
            "size_bytes": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
            "inode": stat.st_ino,
            "is_symlink": target.is_symlink(),
        }
        if target.is_symlink() or not target.is_file():
            guard_input_issues.append("formal target is a symlink or not a regular file")
    except OSError as exc:
        report["formal_target_stat"] = {"error": type(exc).__name__}
        guard_input_issues.append("formal target metadata unavailable")
    report["diagnostic"] = {
        "merge_status_latest_available": latest_merge is not None,
        "merge_history_rows_read": len(history),
        "merge_history_error": history_error,
        "queue_status_latest_available": latest_queue is not None,
        "queue_rows_read": len(queue_records),
        "changelog_tail_rows_read": len(changelog),
        "changelog_error": changelog_error,
        "verification_record_path": str(verification_path) if verification_path else None,
    }
    source_stat: dict[str, Any]
    try:
        source_metadata = source.lstat()
        source_stat = {
            "size_bytes": source_metadata.st_size,
            "mtime_ns": source_metadata.st_mtime_ns,
            "inode": source_metadata.st_ino,
            "is_symlink": source.is_symlink(),
        }
    except OSError as exc:
        source_stat = {"error": type(exc).__name__}
        guard_input_issues.append("source metadata unavailable")
    report["source_stat"] = source_stat
    if source.is_symlink():
        guard_input_issues.append("source is a symlink")

    sidecars: list[str] = []
    for suffix in ("-journal", "-wal", "-shm"):
        candidate = Path(f"{target}{suffix}")
        try:
            candidate.lstat()
            sidecars.append(suffix)
        except FileNotFoundError:
            continue
        except OSError:
            guard_input_issues.append(f"formal target sidecar {suffix} metadata unavailable")
    lease_directory = root / "data" / "databases" / "locks"
    leases: list[dict[str, Any]] = []
    try:
        lease_directory.lstat()
        if lease_directory.is_symlink() or not lease_directory.is_dir():
            guard_input_issues.append("lease directory is a symlink or not a directory")
        else:
            try:
                lease_paths = list(lease_directory.glob("*.lease.json"))
            except OSError:
                lease_paths = []
                guard_input_issues.append("lease directory is not readable")
            for path in lease_paths:
                metadata = read_metadata(path)
                leases.append(
                    {
                        "name": path.name,
                        "readable": metadata is not None,
                        "task_id": metadata.get("task_id") if metadata else None,
                        "creator_pid": metadata.get("creator_pid") if metadata else None,
                    }
                )
                if metadata is None:
                    guard_input_issues.append("lease metadata missing or unreadable")
    except OSError:
        guard_input_issues.append("lease directory missing or unreadable")
    marker_path = root / "data" / "databases" / "replay-backfill.sqlite3.batch-integrity.json"
    marker = read_metadata(marker_path)
    try:
        marker_path.lstat()
        marker_present = True
    except FileNotFoundError:
        marker_present = False
    except OSError:
        marker_present = False
        guard_input_issues.append("batch integrity marker metadata unavailable")
    marker_written: int | None = None
    if marker is not None and isinstance(marker.get("written_items"), list):
        marker_written = len(cast(list[object], marker["written_items"]))
    if marker_present and marker_written is None:
        guard_input_issues.append("batch integrity marker missing written_items list")
    report["formal_write_metadata"] = {
        "sidecars": sidecars,
        "leases": leases,
        "batch_marker_present": marker_present,
        "batch_marker_readable": marker is not None if marker_present else None,
        "batch_marker_written_items": marker_written,
        "batch_marker_written_items_valid": marker_written is not None if marker_present else None,
    }
    if latest_merge is not None:
        latest_pid = latest_merge.get("pid")
        latest_source = latest_merge.get("source_path")
        latest_process = (
            process_identity(
                latest_pid,
                Path(latest_source),
                cast(str | None, latest_merge.get("entered_at")),
            )
            if isinstance(latest_pid, int) and isinstance(latest_source, str)
            else "UNKNOWN"
        )
        report["latest_merge_observation"] = {
            "pid": latest_pid,
            "source": latest_source,
            "stage": latest_merge.get("stage"),
            "entered_at": latest_merge.get("entered_at"),
            "process": latest_process,
        }
    active_queue = [
        row for row in queue_records
        if row.get("observed_phase")
        in {"PREFLIGHT", "RUNNING", "WAITING_SPACE", "WAITING_OWNER"}
    ]
    uncertain_queue = [
        row for row in queue_records
        if row.get("observed_phase") in {"UNKNOWN", "PID_REUSED"}
    ]
    report["queue_guard"] = {
        "active_count": len(active_queue),
        "uncertain_count": len(uncertain_queue),
        "uncertain": [
            {
                "run_id": row.get("run_id"),
                "pid": row.get("pid"),
                "observed_phase": row.get("observed_phase"),
            }
            for row in uncertain_queue
        ],
    }
    latest_observation = cast(dict[str, Any] | None, report.get("latest_merge_observation"))
    latest_merge_active = bool(
        latest_observation
        and latest_observation.get("stage") in {"預覽中", "等 y", "寫入中"}
        and latest_observation.get("process") == "MATCHES"
    )
    latest_merge_uncertain = bool(
        latest_observation
        and latest_observation.get("stage") in {"預覽中", "等 y", "寫入中"}
        and latest_observation.get("process") != "MATCHES"
    )
    report["global_read_guard"] = (
        "WAIT"
        if latest_merge_active or active_queue or sidecars
        or (marker_present and marker_written not in {None, 0})
        else "UNKNOWN"
        if latest_merge_uncertain or uncertain_queue or leases
        or (marker_present and marker is None)
        else "UNKNOWN"
        if uncertain_queue
        else "REQUIRES_INDEPENDENT_FORMAL_READ_STATE_CHECK"
    )
    if report["global_read_guard"] != "WAIT" and guard_input_issues:
        report["global_read_guard"] = "UNKNOWN"
    diagnostics = cast(dict[str, Any], report["diagnostic"])
    diagnostics["global_read_guard_input_issues"] = list(dict.fromkeys(guard_input_issues))
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--pid", type=int, required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--started-at")
    parser.add_argument("--verification-record", type=Path)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    result = collect(args.root, args.pid, args.source, args.started_at, args.verification_record)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"CLASSIFICATION={result['classification']}")
        print(f"PID={result['pid']} PROCESS={result['current_process']}")
        for item in result["evidence"]:
            print(f"EVIDENCE={item}")
        for item in result["missing"]:
            print(f"MISSING={item}")
        print(f"LATER_SNAPSHOT={result['later_snapshot'] or 'none'}")
        print("FORMAL_DATABASE_OPENED=false")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
