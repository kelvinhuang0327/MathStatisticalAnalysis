#!/usr/bin/env python3
"""Report whether read-only work can use the formal replay database."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, cast

ROOT = Path(__file__).resolve().parents[1]
if not (ROOT / "data/databases/replay-backfill.sqlite3").exists():
    primary = ROOT.parents[1] / "MathStatisticalAnalysis"
    if (primary / "data/databases/replay-backfill.sqlite3").exists():
        ROOT = primary  # pyright: ignore[reportConstantRedefinition]


def _json(path: Path) -> dict[str, Any] | None:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 2_000_000:
            return None
        value: object = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(value, dict):
            return cast(dict[str, Any], value)
        return None
    except (OSError, UnicodeError, ValueError):
        return None


def _alive(pid: object) -> bool | None:
    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return None


def _queue_outcome(root: Path, queue_data: dict[str, Any]) -> str | None:
    """Describe completed queue writes without changing read eligibility."""
    items = queue_data.get("items")
    total = queue_data.get("total_items")
    if not isinstance(items, list):
        return None
    valid_items: list[dict[str, Any]] = [
        cast(dict[str, Any], item)
        for item in cast(list[object], items)
        if isinstance(item, dict)
    ]
    written = sum(1 for item in valid_items if item.get("state") == "完成")
    not_started = sum(1 for item in valid_items if item.get("state") == "未開始")
    if isinstance(total, int) and total > len(valid_items):
        not_started += total - len(valid_items)
    marker = root / "data/databases/replay-backfill.sqlite3.batch-integrity.json"
    if marker.exists() or marker.is_symlink():
        marker_data = _json(marker)
        marker_items = marker_data.get("written_items") if marker_data else None
        if isinstance(marker_items, list) and marker_items:
            integrity = "待整批檢查"
        elif isinstance(marker_items, list):
            integrity = "待整批檢查（尚無寫入）"  # noqa: RUF001
        else:
            integrity = "狀態無法判斷"
    else:
        integrity = "未執行"
        run_id = queue_data.get("run_id")
        if isinstance(run_id, str):
            changelog = root / "data/databases/MERGE_CHANGELOG.jsonl"
            try:
                with changelog.open("rb") as stream:
                    stream.seek(0, os.SEEK_END)
                    end = stream.tell()
                    stream.seek(max(0, end - 1_000_000))
                    records: list[dict[str, Any]] = []
                    for line in stream.read().splitlines():
                        if not line:
                            continue
                        record: object = json.loads(line)
                        if isinstance(record, dict):
                            records.append(cast(dict[str, Any], record))
            except (OSError, ValueError, UnicodeError):
                records = []
            passed = any(
                record.get("operation") == "import_queue_batch_integrity_check"
                and record.get("batch_run_id") == run_id
                and record.get("foreign_key_check") == "ok"
                and record.get("integrity_check") == "ok"
                for record in records
            )
            if passed:
                integrity = "通過"
    phase = queue_data.get("phase")
    if written == 0:
        return (
            f"匯入佇列：正式庫沒有被改；已寫入 0 份，未開始 {not_started} 份；"  # noqa: RUF001
            f"整批檢查{integrity}"
        )
    if phase == "COMPLETED" and written == total and integrity == "通過":
        return f"匯入佇列：全部完成 {written}/{total} 份；整批檢查通過"  # noqa: RUF001
    return f"匯入佇列：已寫入 {written} 份，未開始 {not_started} 份；整批檢查{integrity}"  # noqa: RUF001


def assess(root: Path = ROOT) -> tuple[str, list[str], str | None]:
    database = root / "data/databases/replay-backfill.sqlite3"
    lock_directory = root / "data/databases/locks"
    queue_directory = root / ".task-data/_scratch/msa-import-queue"
    evidence: list[str] = []
    try:
        st = database.stat()
        identity = f"size={st.st_size} mtime_ns={st.st_mtime_ns} inode={st.st_ino}"
        evidence.append(f"formal database {identity}")
    except OSError as exc:
        return "UNKNOWN", [f"formal database stat failed: {exc}"], None
    sidecars = [Path(f"{database}{suffix}") for suffix in ("-journal", "-wal", "-shm")]
    present_sidecars = [str(path) for path in sidecars if path.exists() or path.is_symlink()]
    if present_sidecars:
        evidence.append("SQLite sidecar present: " + ", ".join(present_sidecars))

    lease_files = list(lock_directory.glob("*.lease.json"))
    live_lease = False
    uncertain_lease = False
    for path in lease_files:
        data = _json(path)
        if data is None:
            uncertain_lease = True
            evidence.append(f"unreadable lease: {path}")
            continue
        pid = data.get("creator_pid")
        alive = _alive(pid)
        if alive is True:
            live_lease = True
            task_id = data.get("task_id", "unknown")
            evidence.append(f"writer lease {path.name}; pid={pid} alive; task={task_id}")
        elif alive is None:
            uncertain_lease = True
            evidence.append(f"writer lease {path.name}; creator status unknown")
        else:
            evidence.append(f"stale writer lease {path.name}; creator pid={pid} is gone")

    queue_data = _json(queue_directory / "latest.json")
    queue_phase = None
    if queue_data is not None:
        queue_phase = queue_data.get("phase")
        queue_pid = queue_data.get("pid")
        if queue_phase in {"PREFLIGHT", "RUNNING", "WAITING_SPACE", "WAITING_OWNER"}:
            queue_alive = _alive(queue_pid)
            if queue_alive is False:
                queue_phase = "INTERRUPTED"
                recorded_phase = queue_data.get("phase")
                evidence.append(
                    f"queue recorded phase={recorded_phase} but pid={queue_pid} is gone"
                )
            elif queue_alive is None:
                uncertain_lease = True
                evidence.append("active queue phase has no verifiable live process")
            else:
                evidence.append(f"queue writer pid={queue_pid} is alive")
        evidence.append(f"import queue phase={queue_phase}")
    elif (queue_directory / "latest.json").exists():
        uncertain_lease = True
        evidence.append("import queue status file is malformed or unreadable")

    marker = root / "data/databases/replay-backfill.sqlite3.batch-integrity.json"
    if marker.exists() or marker.is_symlink():
        marker_data = _json(marker)
        if marker_data is None:
            uncertain_lease = True
            evidence.append("batch marker is malformed or unreadable")
        else:
            written = marker_data.get("written_items", [])
            count = len(cast(list[object], written)) if isinstance(written, list) else "unknown"
            evidence.append(f"batch marker present; written_items={count}")
            if isinstance(written, list) and written:
                live_lease = True

    active_queue = queue_phase in {"PREFLIGHT", "RUNNING", "WAITING_SPACE", "WAITING_OWNER"}
    if present_sidecars:
        return "WAIT", evidence, None
    if live_lease or active_queue:
        if live_lease:
            try:
                sys.path.insert(0, str(ROOT / "tools"))
                from msa_scratch_clone_guard import pre_import_backup

                backup = pre_import_backup(database)
            except (ImportError, OSError, RuntimeError, ValueError) as exc:
                evidence.append(f"verified pre-import backup unavailable: {exc}")
            else:
                if backup is not None:
                    evidence.append(f"verified pre-import backup={backup.path}")
                    command = (
                        f".venv/bin/python -B tools/msa_scratch_clone_guard.py clone "
                        f"--source {database} --dest <scratch-clone-directory> "
                        "--holder <task-id> --allow-pre-import-backup"
                    )
                    return "USE_BACKUP", evidence, command
        return "WAIT", evidence, None
    if uncertain_lease:
        return "UNKNOWN", evidence, None

    changelog = root / "data/databases/MERGE_CHANGELOG.jsonl"
    try:
        with changelog.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            end = stream.tell()
            stream.seek(max(0, end - 65536))
            lines = stream.read().splitlines()
        parsed: object = json.loads(lines[-1]) if lines else None
        if not isinstance(parsed, dict):
            raise ValueError("last changelog record is not an object")
        record: dict[str, object] = cast(dict[str, object], parsed)
        operation = record.get("operation")
        digest = record.get("after_sha256", "missing")
        evidence.append(f"last MERGE_CHANGELOG operation={operation} after_sha256={digest}")
    except (OSError, ValueError, UnicodeError) as exc:
        return "UNKNOWN", [*evidence, f"last changelog unavailable: {exc}"], None

    if queue_phase in {"INTERRUPTED", "FAILED"}:
        outcome = _queue_outcome(root, queue_data or {})
        if outcome is not None:
            evidence.append(outcome)
        else:
            evidence.append("上次匯入中斷或失敗；佇列未記錄寫入項目")  # noqa: RUF001
    return "READ_FORMAL", evidence, None


def resumable() -> int:
    scratch = ROOT / ".task-data/_scratch"
    current, _evidence, _ = assess()
    if current not in {"READ_FORMAL", "USE_BACKUP"}:
        print(f"STATE={current}")
        print("RESUMABLE_COUNT=0")
        return 0
    continued_codes: set[str] = set()
    guard_roots = list(scratch.glob("run-guard-*"))
    for guard_root in guard_roots:
        for owner_path in guard_root.glob("*/owner.json"):
            owner = _json(owner_path)
            continued_from = owner.get("continued_from") if owner else None
            if isinstance(continued_from, str):
                continued_codes.add(continued_from)
    found = 0
    for guard_root in guard_roots:
        for done in guard_root.glob("*/DONE"):
            try:
                if done.is_symlink():
                    continue
                parsed: object = json.loads(done.read_text(encoding="utf-8"))
                if not isinstance(parsed, dict):
                    continue
                record: dict[str, object] = cast(dict[str, object], parsed)
                reason = record.get("reason")
                next_step = record.get("next_step")
                import_wait = record.get("waiting_on") == "import" or _waiting_record(
                    reason, next_step
                )
                if not import_wait:
                    continue
                code = record.get("code")
                if not isinstance(code, str):
                    continue
                if code in continued_codes:
                    continue
                print(f"TASK={code} STATE={current} DONE={done}")
                print(f"COMMAND=.venv/bin/python -B tools/msa_duplicate_state.py {code}")
                found += 1
            except (OSError, UnicodeError, ValueError):
                continue
    print(f"RESUMABLE_COUNT={found}")
    return 0


def _waiting_record(reason: object, next_step: object) -> bool:
    reason_text = reason if isinstance(reason, str) else ""
    next_text = next_step if isinstance(next_step, str) else ""
    text = f"{reason_text} {next_text}".casefold()
    return any(term in text for term in ("匯入", "import", "msa_import_queue", "ehl2")) and any(
        term in text
        for term in (
            "等", "等待", "匯入完成", "匯入結束", "匯入中斷", "匯入恢復",
            "匯入後才能", "匯入完成後", "等正式庫", "wait for import", "waiting for import",
            "after import", "import completes", "import finishes",
            "持續持有 writer lock", "程序結束後", "仍在執行", "still running",
            "interrupted", "unresolved", "ehl2", "y/n", "source process",
            "程序結束", "程序仍",
        )
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--resumable", action="store_true")
    args = parser.parse_args()
    if args.resumable:
        return resumable()
    state, evidence, command = assess()
    print(f"STATE={state}")
    for item in evidence:
        print(f"EVIDENCE={item}")
    if command:
        print(f"COMMAND={command}")
    return 0 if state != "UNKNOWN" else 2


if __name__ == "__main__":
    raise SystemExit(main())
