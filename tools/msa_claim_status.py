#!/usr/bin/env python3
"""Read one task code's recent msa_run_guard evidence without changing it."""

from __future__ import annotations

import argparse
import json
import os
import stat
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo

TAIPEI = ZoneInfo("Asia/Taipei")
DEFAULT_LOOKBACK_DAYS = 7
MAX_ATTEMPT_LOG_BYTES = 64 * 1024 * 1024
MAX_RETURNED_ATTEMPTS = 20
MAX_BATCH_CODES = 100


def _safe_code(value: str) -> str:
    if not value or value in {".", ".."} or "\0" in value or "/" in value or "\\" in value:
        raise ValueError("code must be one non-empty path component")
    return value


def _lstat_kind(path: Path) -> str:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return "missing"
    except OSError as exc:
        return f"error:{exc}"
    if stat.S_ISLNK(mode):
        return "symlink"
    if stat.S_ISDIR(mode):
        return "directory"
    if stat.S_ISREG(mode):
        return "file"
    return "other"


def _read_json_object(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None, "missing"
    except OSError as exc:
        return None, f"cannot_open:{exc}"
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return None, "not_regular_file"
        with os.fdopen(descriptor, "r", encoding="utf-8") as stream:
            descriptor = -1
            loaded: object = json.load(stream)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"invalid_json:{exc}"
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    if not isinstance(loaded, dict):
        return None, "not_object"
    return cast(dict[str, Any], loaded), None


def _read_attempts_for_codes(
    path: Path, codes: set[str]
) -> tuple[dict[str, list[dict[str, Any]]], int, str | None]:
    found_by_code: dict[str, list[dict[str, Any]]] = {code: [] for code in codes}
    kind = _lstat_kind(path)
    if kind == "missing":
        return found_by_code, 0, None
    if kind != "file":
        return found_by_code, 0, f"attempt_log_{kind}"
    try:
        if path.stat().st_size > MAX_ATTEMPT_LOG_BYTES:
            return found_by_code, 0, "attempt_log_exceeds_64_mib_bound"
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        return found_by_code, 0, f"attempt_log_cannot_open:{exc}"

    malformed = 0
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return found_by_code, 0, "attempt_log_not_regular_file"
        with os.fdopen(descriptor, "r", encoding="utf-8") as stream:
            descriptor = -1
            for line_number, line in enumerate(stream, start=1):
                try:
                    loaded: object = json.loads(line)
                except json.JSONDecodeError:
                    malformed += 1
                    continue
                if not isinstance(loaded, dict):
                    malformed += 1
                    continue
                record = cast(dict[str, Any], loaded)
                record_code = record.get("code")
                if not isinstance(record_code, str) or record_code not in found_by_code:
                    continue
                found_by_code[record_code].append(
                    {
                        "line": line_number,
                        "ts": record.get("ts"),
                        "mode": record.get("mode"),
                        "exit": record.get("exit"),
                        "reason": record.get("reason"),
                        "matched_path": record.get("matched_path"),
                    }
                )
    except (OSError, UnicodeDecodeError) as exc:
        empty_by_code: dict[str, list[dict[str, Any]]] = {code: [] for code in codes}
        return empty_by_code, malformed, f"attempt_log_read_error:{exc}"
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    return found_by_code, malformed, None


def _read_attempts(path: Path, code: str) -> tuple[list[dict[str, Any]], int, str | None]:
    found_by_code, malformed, error = _read_attempts_for_codes(path, {code})
    return found_by_code[code], malformed, error


def _dated_roots(scratch_root: Path, as_of: date, days: int) -> list[tuple[date, Path]]:
    return [
        (
            as_of - timedelta(days=offset),
            scratch_root / f"run-guard-{(as_of - timedelta(days=offset)):%Y%m%d}",
        )
        for offset in range(days)
    ]


def _progress_evidence(
    owner: dict[str, Any], scratch_root: Path
) -> tuple[dict[str, Any], str | None]:
    """Observe only the declared progress file; it never proves task completion."""
    raw_path = owner.get("output_root_path")
    normalized = owner.get("output_root_normalized")
    if isinstance(raw_path, str) and raw_path:
        output_root = Path(raw_path)
    elif isinstance(normalized, str) and normalized:
        output_root = scratch_root.parent / normalized
    else:
        return {"status": "NOT_RECORDED", "path": None}, None

    if not output_root.is_absolute() or ".." in output_root.parts:
        return {"status": "UNKNOWN", "path": str(output_root)}, "owner_output_root_invalid"

    root = Path(os.path.abspath(os.fspath(scratch_root)))
    candidate = Path(os.path.abspath(os.fspath(output_root)))
    try:
        relative = candidate.relative_to(root)
    except ValueError:
        return {"status": "UNKNOWN", "path": str(candidate)}, "owner_output_root_outside_scratch"

    current = root
    for part in relative.parts:
        current = current / part
        kind = _lstat_kind(current)
        if kind == "symlink":
            return {"status": "UNKNOWN", "path": str(candidate)}, "owner_output_root_symlink"
        if kind.startswith("error:"):
            return {"status": "UNKNOWN", "path": str(candidate)}, "owner_output_root_unreadable"
        if kind not in {"directory", "missing"}:
            return {"status": "UNKNOWN", "path": str(candidate)}, "owner_output_root_not_directory"

    progress_path = candidate / "progress.md"
    kind = _lstat_kind(progress_path)
    if kind == "missing":
        return {"status": "MISSING", "path": str(progress_path)}, None
    if kind != "file":
        return {"status": "UNKNOWN", "path": str(progress_path), "file_kind": kind}, (
            "progress_file_not_regular"
        )
    try:
        metadata = progress_path.lstat()
    except OSError:
        return {"status": "UNKNOWN", "path": str(progress_path), "file_kind": "error"}, (
            "progress_file_stat_failed"
        )
    return {
        "status": "PRESENT",
        "path": str(progress_path),
        "size_bytes": metadata.st_size,
        "mtime_epoch_seconds": metadata.st_mtime,
    }, None


BatchAttemptData = tuple[str, dict[str, list[dict[str, Any]]], int, str | None]


def _status_for_code(
    scratch_root: Path,
    code: str,
    *,
    as_of: date | None = None,
    days: int = DEFAULT_LOOKBACK_DAYS,
    batch_attempt_data: dict[date, BatchAttemptData] | None = None,
) -> dict[str, Any]:
    """Return a bounded status summary; absence is never evidence of completion."""
    code = _safe_code(code)
    if not 1 <= days <= DEFAULT_LOOKBACK_DAYS:
        raise ValueError(f"days must be between 1 and {DEFAULT_LOOKBACK_DAYS}")
    if as_of is None:
        as_of = datetime.now(TAIPEI).date()

    root_kind = _lstat_kind(scratch_root)
    if root_kind != "directory":
        raise OSError(f"scratch root must be a real directory, got {root_kind}: {scratch_root}")

    owners: list[dict[str, Any]] = []
    markers: dict[str, list[str]] = {"DONE": [], "RELEASED": []}
    attempts: list[dict[str, Any]] = []
    malformed_attempt_lines = 0
    issues: list[str] = []

    for day, guard_root in _dated_roots(scratch_root, as_of, days):
        root_kind = _lstat_kind(guard_root)
        if root_kind not in {"missing", "directory"}:
            issues.append(f"guard_root_{root_kind}:{guard_root}")
        elif root_kind == "directory":
            code_dir = guard_root / code
            code_kind = _lstat_kind(code_dir)
            if code_kind not in {"missing", "directory"}:
                issues.append(f"claim_directory_{code_kind}:{code_dir}")
            elif code_kind == "directory":
                owner_path = code_dir / "owner.json"
                owner, owner_error = _read_json_object(owner_path)
                if owner_error not in {None, "missing"}:
                    issues.append(f"owner_{owner_error}:{owner_path}")
                elif owner is not None:
                    if owner.get("code") != code:
                        issues.append(f"owner_code_mismatch:{owner_path}")
                    else:
                        branch = owner.get("branch")
                        goal = owner.get("goal")
                        created_at = owner.get("created_at")
                        progress, progress_issue = _progress_evidence(owner, scratch_root)
                        owners.append(
                            {
                                "path": str(owner_path),
                                "date": day.isoformat(),
                                "branch": branch if isinstance(branch, str) else None,
                                "goal": goal if isinstance(goal, str) else None,
                                "created_at": created_at if isinstance(created_at, str) else None,
                                "progress_evidence": progress,
                            }
                        )
                        if progress_issue is not None:
                            issues.append(f"{progress_issue}:{owner_path}")
                elif owner_error == "missing":
                    issues.append(f"owner_missing:{owner_path}")

                for marker_name in markers:
                    marker_path = code_dir / marker_name
                    marker_kind = _lstat_kind(marker_path)
                    if marker_kind == "file":
                        markers[marker_name].append(str(marker_path))
                    elif marker_kind not in {"missing"}:
                        issues.append(f"marker_{marker_kind}:{marker_path}")

        attempt_root = scratch_root / "msa-guard-attempts"
        if batch_attempt_data is None:
            attempt_root_kind = _lstat_kind(attempt_root)
            if attempt_root_kind == "directory":
                attempt_path = attempt_root / f"{day:%Y%m%d}.jsonl"
                dated_attempts, malformed, attempt_error = _read_attempts(attempt_path, code)
                attempts.extend({**event, "path": str(attempt_path)} for event in dated_attempts)
                malformed_attempt_lines += malformed
                if attempt_error is not None:
                    issues.append(f"{attempt_error}:{attempt_path}")
            elif attempt_root_kind != "missing":
                issues.append(f"attempt_root_{attempt_root_kind}:{attempt_root}")
        else:
            attempt_root_kind, dated_by_code, malformed, attempt_error = batch_attempt_data[day]
            if attempt_root_kind == "directory":
                attempt_path = attempt_root / f"{day:%Y%m%d}.jsonl"
                dated_attempts = dated_by_code[code]
                attempts.extend({**event, "path": str(attempt_path)} for event in dated_attempts)
                malformed_attempt_lines += malformed
                if attempt_error is not None:
                    issues.append(f"{attempt_error}:{attempt_path}")
            elif attempt_root_kind != "missing":
                issues.append(f"attempt_root_{attempt_root_kind}:{attempt_root}")

    claim_attempts = [
        event
        for event in attempts
        if event.get("mode") == "claim"
        and event.get("exit") == 0
        and event.get("reason") == "CLAIMED"
    ]
    preview_attempts = [
        event
        for event in attempts
        if event.get("mode") == "check"
        and event.get("exit") == 0
        and event.get("reason") == "PREVIEW_OK"
    ]
    already_done_attempts = [
        event
        for event in attempts
        if event.get("mode") == "finish"
        and event.get("exit") == 0
        and event.get("reason") == "ALREADY_DONE"
    ]
    owner_directories = {str(Path(str(owner["path"])).parent) for owner in owners}
    matching_claim_attempts = [
        event for event in claim_attempts if event.get("matched_path") in owner_directories
    ]
    matching_already_done_attempts = [
        event for event in already_done_attempts if event.get("matched_path") in owner_directories
    ]
    attempts.sort(key=lambda item: (str(item.get("ts") or ""), int(item["line"])))
    latest_attempt = attempts[-1] if attempts else None

    if issues:
        status = "UNKNOWN"
    elif len(owners) > 1:
        status = "CONFLICTING_OWNER_RECORDS"
    elif (
        len(markers["DONE"]) > 1
        or len(markers["RELEASED"]) > 1
        or (markers["DONE"] and markers["RELEASED"])
    ):
        status = "CONFLICTING_TERMINAL_MARKERS"
    elif markers["RELEASED"]:
        status = "RELEASED"
    elif markers["DONE"]:
        status = "FINISHED"
    elif owners and matching_already_done_attempts:
        status = "FINISH_REPORTED_ALREADY_DONE_NO_MARKER"
    elif owners:
        status = "CLAIMED_NO_DONE"
    elif claim_attempts:
        status = "CLAIM_OWNER_MISSING"
    elif latest_attempt is not None and latest_attempt.get("mode") == "check":
        status = (
            "PREVIEW_OK_NO_CLAIM"
            if latest_attempt.get("exit") == 0 and latest_attempt.get("reason") == "PREVIEW_OK"
            else "PREVIEW_BLOCKED_NO_CLAIM"
        )
    elif latest_attempt is not None and latest_attempt.get("mode") == "claim":
        status = "BLOCKED_NO_CLAIM"
    elif already_done_attempts:
        status = "FINISH_REPORTED_NO_OWNER_RECORD"
    elif attempts:
        status = "ATTEMPTS_WITHOUT_OWNER_RECORD"
    elif malformed_attempt_lines:
        status = "UNKNOWN"
    else:
        status = "NOT_FOUND_IN_LOOKBACK"

    return {
        "code": code,
        "status": status,
        "as_of": as_of.isoformat(),
        "lookback_days": days,
        "owner_records": owners,
        "done_markers": markers["DONE"],
        "released_markers": markers["RELEASED"],
        "matching_claim_attempts": len(matching_claim_attempts),
        "claim_attempts": len(claim_attempts),
        "preview_attempts": len(preview_attempts),
        "already_done_attempts": len(already_done_attempts),
        "matching_already_done_attempts": len(matching_already_done_attempts),
        "unmatched_already_done_attempts": len(already_done_attempts)
        - len(matching_already_done_attempts),
        "attempt_count": len(attempts),
        "malformed_attempt_lines": malformed_attempt_lines,
        "attempts": attempts[-MAX_RETURNED_ATTEMPTS:],
        "issues": issues,
    }


def status_for_code(
    scratch_root: Path,
    code: str,
    *,
    as_of: date | None = None,
    days: int = DEFAULT_LOOKBACK_DAYS,
) -> dict[str, Any]:
    """Return a bounded status summary; absence is never evidence of completion."""
    return _status_for_code(scratch_root, code, as_of=as_of, days=days)


def status_for_codes(
    scratch_root: Path,
    codes: list[str],
    *,
    as_of: date | None = None,
    days: int = DEFAULT_LOOKBACK_DAYS,
) -> dict[str, Any]:
    """Reconcile a bounded explicit code list without scanning or changing claims."""
    if not codes:
        raise ValueError("at least one code is required")
    if len(codes) > MAX_BATCH_CODES:
        raise ValueError(f"batch is limited to {MAX_BATCH_CODES} codes")
    safe_codes = [_safe_code(code) for code in codes]
    if len(set(safe_codes)) != len(safe_codes):
        raise ValueError("batch codes must be unique")
    if as_of is None:
        as_of = datetime.now(TAIPEI).date()
    if not 1 <= days <= DEFAULT_LOOKBACK_DAYS:
        raise ValueError(f"days must be between 1 and {DEFAULT_LOOKBACK_DAYS}")
    root_kind = _lstat_kind(scratch_root)
    if root_kind != "directory":
        raise OSError(f"scratch root must be a real directory, got {root_kind}: {scratch_root}")

    attempt_root = scratch_root / "msa-guard-attempts"
    attempt_root_kind = _lstat_kind(attempt_root)
    batch_attempt_data: dict[date, BatchAttemptData] = {}
    for day, _ in _dated_roots(scratch_root, as_of, days):
        if attempt_root_kind == "directory":
            attempt_path = attempt_root / f"{day:%Y%m%d}.jsonl"
            dated_by_code, malformed, attempt_error = _read_attempts_for_codes(
                attempt_path, set(safe_codes)
            )
        else:
            dated_by_code, malformed, attempt_error = {}, 0, None
        batch_attempt_data[day] = (
            attempt_root_kind,
            dated_by_code,
            malformed,
            attempt_error,
        )

    results = [
        _status_for_code(
            scratch_root,
            code,
            as_of=as_of,
            days=days,
            batch_attempt_data=batch_attempt_data,
        )
        for code in safe_codes
    ]
    counts: dict[str, int] = {}
    for result in results:
        status = str(result["status"])
        counts[status] = counts.get(status, 0) + 1
    return {
        "as_of": as_of.isoformat(),
        "lookback_days": days,
        "requested_codes": safe_codes,
        "status_counts": dict(sorted(counts.items())),
        "results": results,
    }


def _default_scratch_root() -> Path:
    repository = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=repository,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or "git rev-parse failed"
        raise RuntimeError(detail)
    common_dir = Path(result.stdout.strip()).resolve()
    return common_dir.parent / ".task-data" / "_scratch"


def _positive_days(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("days must be a positive integer") from exc
    if not 1 <= parsed <= DEFAULT_LOOKBACK_DAYS:
        raise argparse.ArgumentTypeError(f"days must be between 1 and {DEFAULT_LOOKBACK_DAYS}")
    return parsed


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--code",
        action="append",
        required=True,
        help="one exact msa_run_guard code; repeat for a bounded explicit batch",
    )
    parser.add_argument("--days", type=_positive_days, default=DEFAULT_LOOKBACK_DAYS)
    parser.add_argument(
        "--scratch-root",
        type=Path,
        help="bounded guard-data root (defaults to the main checkout's .task-data/_scratch)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        scratch_root = args.scratch_root or _default_scratch_root()
        result = (
            status_for_code(scratch_root, args.code[0], days=args.days)
            if len(args.code) == 1
            else status_for_codes(scratch_root, args.code, days=args.days)
        )
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"ERROR={exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
