from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import IO, Any, cast

import pytest
from tools import msa_merge_interruption_evidence as evidence

SOURCE = "/scratch/kreg3/stage.sqlite3"
TARGET = "/formal/replay-backfill.sqlite3"
START = "2026-12-29T11:31:29.517705+00:00"
SOURCE_SHA = "a" * 64
BEFORE_SHA = "b" * 64


def _response_runner(
    responses: list[SimpleNamespace],
) -> Callable[..., Any]:
    def run_fake(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        return responses.pop(0)

    return run_fake


def _status(**updates: object) -> dict[str, object]:
    row: dict[str, object] = {
        "pid": 38550,
        "source_path": SOURCE,
        "entered_at": START,
        "stage": "寫入中",
        "run_id": "run-38550",
        "source_sha256": SOURCE_SHA,
    }
    row.update(updates)
    return row


def _changelog(**updates: object) -> dict[str, object]:
    row: dict[str, object] = {
        "pid": 38550,
        "source_path": SOURCE,
        "target": TARGET,
        "run_id": "run-38550",
        "source_sha256": SOURCE_SHA,
        "operation": "import",
        "before_sha256": BEFORE_SHA,
        "after_sha256": "c" * 64,
        "integrity_check": "ok",
        "foreign_key_check": "ok",
    }
    row.update(updates)
    return row


def _verification() -> dict[str, object]:
    record: dict[str, object] = {
        "verified_at": "2026-12-29T13:09:36Z",
        "source_path": TARGET,
        "sha256": BEFORE_SHA,
        "quick_check": "ok",
        "size_bytes": 1234,
    }
    normalized = json.loads(json.dumps(record, ensure_ascii=False))
    record["record_sha256"] = hashlib.sha256(
        json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return record


def _classify(
    *,
    merge: list[dict[str, object]] | None = None,
    queue: list[dict[str, object]] | None = None,
    changelog: list[dict[str, object]] | None = None,
    verification: dict[str, object] | None = None,
    process: str = "ABSENT",
) -> dict[str, object]:
    return evidence.classify(
        pid=38550,
        source=SOURCE,
        target=TARGET,
        started_at=START,
        merge_records=merge or [],
        queue_records=queue or [],
        changelog_records=changelog or [],
        verification=verification,
        current_process=process,
    )


def test_same_invocation_requires_terminal_status_and_linked_changelog() -> None:
    report = _classify(
        merge=[_status(stage="完成", result="success", exit_code=0)],
        changelog=[_changelog()],
    )
    assert report["classification"] == "COMPLETED_SAME_RUN"


def test_interrupted_write_stays_unknown_without_terminal_exit() -> None:
    report = _classify(
        merge=[_status()],
        changelog=[_changelog()],
    )
    assert report["classification"] == "INTERRUPTED_UNKNOWN"
    assert "same-invocation terminal exit" in cast(list[str], report["missing"])


def test_pid_reuse_does_not_link_another_process_to_the_import() -> None:
    report = _classify(merge=[_status()], process="REUSED")
    assert report["classification"] == "INTERRUPTED_UNKNOWN"
    assert "PID currently belongs to a different process" in cast(list[str], report["evidence"])


def test_process_started_before_stage_timestamp_is_same_invocation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stage_entered_at = "2026-12-29T14:23:15.824949+00:00"
    responses = [
        SimpleNamespace(
            returncode=0,
            stdout=f"python tools/msa_merge.py --source {SOURCE} --execute",
        ),
        SimpleNamespace(returncode=0, stdout="Tue Dec 29 14:15:18 2026"),
    ]
    monkeypatch.setattr(evidence.subprocess, "run", _response_runner(responses))
    assert evidence.process_identity(38550, Path(SOURCE), stage_entered_at) == "MATCHES"


def test_process_started_after_stage_timestamp_is_pid_reuse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stage_entered_at = "2026-12-29T14:23:15.824949+00:00"
    responses = [
        SimpleNamespace(
            returncode=0,
            stdout=f"python tools/msa_merge.py --source {SOURCE} --execute",
        ),
        SimpleNamespace(returncode=0, stdout="Tue Dec 29 14:25:18 2026"),
    ]
    monkeypatch.setattr(evidence.subprocess, "run", _response_runner(responses))
    assert evidence.process_identity(38550, Path(SOURCE), stage_entered_at) == "REUSED"


def test_queue_pid_start_token_mismatch_is_pid_reused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row: dict[str, object] = {
        "phase": "PREFLIGHT",
        "pid": 1162,
        "pid_start": "Mon Dec 28 00:00:00 2026",
    }
    monkeypatch.setattr(
        evidence.subprocess,
        "run",
        _response_runner(
            [SimpleNamespace(returncode=0, stdout="Tue Dec 29 14:15:18 2026")]
        ),
    )
    assert evidence.observe_queue_phase(row) == "PID_REUSED"


def test_later_matching_snapshot_does_not_prove_completion_or_rollback() -> None:
    report = _classify(
        merge=[_status()],
        changelog=[{"after_sha256": BEFORE_SHA}],
        verification=_verification(),
    )
    assert report["classification"] == "INTERRUPTED_UNKNOWN"
    later = report["later_snapshot"]
    assert isinstance(later, dict)
    assert later["classification"] == "LATER_SNAPSHOT_MATCHES_PRIOR_CHANGELOG"
    assert "not linked to its completion or rollback" in later["note"]


def test_invalid_verification_self_digest_is_not_accepted() -> None:
    record = _verification()
    record["size_bytes"] = 9999
    report = _classify(merge=[_status()], changelog=[{"after_sha256": BEFORE_SHA}],
                       verification=record)
    assert report["classification"] == "INTERRUPTED_UNKNOWN"
    assert report["later_snapshot"] is None
    assert "valid verification-record self-digest" in cast(list[str], report["missing"])


def test_rollback_requires_same_invocation_record_and_matching_hashes() -> None:
    rollback_status = _status(
        stage="失敗",
        result="rolled_back",
        exit_code=1,
        before_sha256=BEFORE_SHA,
        after_sha256=BEFORE_SHA,
    )
    rollback_record = _changelog(
        operation="rollback",
        before_sha256=BEFORE_SHA,
        after_sha256=BEFORE_SHA,
    )
    assert _classify(merge=[rollback_status], changelog=[rollback_record])[
        "classification"
    ] == "ROLLED_BACK_SAME_RUN"
    rollback_record.pop("pid")
    assert _classify(merge=[rollback_status], changelog=[rollback_record])[
        "classification"
    ] == "INTERRUPTED_UNKNOWN"


def test_collect_only_stats_formal_database_and_never_opens_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    formal = root / "data/databases/replay-backfill.sqlite3"
    formal.parent.mkdir(parents=True)
    formal.write_bytes(b"not a database and must not be opened")
    merge_dir = root / ".task-data/_scratch/msa_merge_status"
    merge_dir.mkdir(parents=True)
    (merge_dir / "latest.json").write_text(
        json.dumps(_status()), encoding="utf-8"
    )
    queue_dir = root / ".task-data/_scratch/msa-import-queue"
    queue_dir.mkdir(parents=True)
    (queue_dir / "latest.json").write_text("{}", encoding="utf-8")
    changelog = root / "data/databases/MERGE_CHANGELOG.jsonl"
    changelog.write_text("", encoding="utf-8")

    def guarded_open(path: Path, *args: Any, **kwargs: Any) -> IO[Any]:
        del args
        if path.suffix in {".sqlite3", ".db"}:
            raise AssertionError("SQLite file was opened")
        if kwargs.get("encoding") is not None:
            return cast(IO[Any], open(path, encoding="utf-8"))
        return cast(IO[Any], open(path, "rb"))

    def absent_process_identity(
        pid: int, source_path: Path, started_at: str | None
    ) -> str:
        del pid, source_path, started_at
        return "ABSENT"

    monkeypatch.setattr(evidence, "process_identity", absent_process_identity)
    monkeypatch.setattr(Path, "open", guarded_open)
    report = evidence.collect(root, 38550, Path(SOURCE), START, None)
    assert report["classification"] == "INTERRUPTED_UNKNOWN"
    assert report["formal_database_opened"] is False
    target_stat = cast(dict[str, Any], report["formal_target_stat"])
    assert target_stat["size_bytes"] == len(
        b"not a database and must not be opened"
    )


def test_collect_never_opens_any_database_or_writes_formal_or_queue_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    source = _write_complete_guard_fixture(root)
    formal = root / "data/databases/replay-backfill.sqlite3"
    backup = root / "data/databases/backups/replay-backfill.sqlite3.backup"
    backup.parent.mkdir(parents=True)
    backup.write_bytes(b"backup fixture")
    queue = root / ".task-data/_scratch/msa-import-queue"
    formal_directory = root / "data/databases"
    source_stat = root / ".task-data/_scratch/msa_merge_status/latest.json"
    queue_state = queue / "latest.json"
    changelog = formal_directory / "MERGE_CHANGELOG.jsonl"
    tracked = [source, formal, backup, source_stat, queue_state, changelog]
    before_bytes = {path: path.read_bytes() for path in tracked}
    before_entries = sorted(path.relative_to(root) for path in root.rglob("*"))
    original_open = Path.open

    def guarded_open(path: Path, mode: str = "r", *args: Any, **kwargs: Any) -> IO[Any]:
        if path.suffix in {".sqlite3", ".db", ".backup"}:
            raise AssertionError(f"SQLite or backup file was opened: {path}")
        writing = any(flag in mode for flag in ("w", "a", "x", "+"))
        if writing and (
            path.is_relative_to(formal_directory) or path.is_relative_to(queue)
        ):
            raise AssertionError(f"protected path was opened for writing: {path}")
        return original_open(path, mode, *args, **kwargs)

    def denied_sqlite_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        del args, kwargs
        raise AssertionError("SQLite connection was opened")

    monkeypatch.setattr(evidence, "process_identity", _absent_process_identity)
    monkeypatch.setattr(Path, "open", guarded_open)
    monkeypatch.setattr(sqlite3, "connect", denied_sqlite_connect)

    report = evidence.collect(root, 38550, source, START, None)

    monkeypatch.setattr(Path, "open", original_open)
    after_bytes = {path: path.read_bytes() for path in tracked}
    after_entries = sorted(path.relative_to(root) for path in root.rglob("*"))
    assert report["formal_database_opened"] is False
    assert report["recovery_or_import_started"] is False
    assert before_bytes == after_bytes
    assert before_entries == after_entries


def _write_complete_guard_fixture(root: Path, marker: dict[str, object] | None = None) -> Path:
    source = root / "stage.sqlite3"
    source.write_bytes(b"stage metadata only")
    merge_dir = root / ".task-data/_scratch/msa_merge_status"
    merge_dir.mkdir(parents=True)
    (merge_dir / "latest.json").write_text(
        json.dumps(
            _status(
                source_path=str(source), stage="完成", result="success", exit_code=0
            )
        ),
        encoding="utf-8",
    )
    (merge_dir / "history.jsonl").write_text("", encoding="utf-8")
    queue_dir = root / ".task-data/_scratch/msa-import-queue"
    (queue_dir / "runs").mkdir(parents=True)
    (queue_dir / "latest.json").write_text(
        json.dumps({"phase": "COMPLETED"}), encoding="utf-8"
    )
    databases = root / "data/databases"
    (databases / "locks").mkdir(parents=True)
    (databases / "MERGE_CHANGELOG.jsonl").write_text("", encoding="utf-8")
    (databases / "replay-backfill.sqlite3").write_bytes(b"metadata only")
    if marker is not None:
        (databases / "replay-backfill.sqlite3.batch-integrity.json").write_text(
            json.dumps(marker), encoding="utf-8"
        )
    return source


def _absent_process_identity(
    pid: int, source_path: Path, expected_started_at: str | None
) -> str:
    del pid, source_path, expected_started_at
    return "ABSENT"


def _matching_process_identity(
    pid: int, source_path: Path, expected_started_at: str | None
) -> str:
    del pid, source_path, expected_started_at
    return "MATCHES"


def test_active_merge_requires_wait(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    source = _write_complete_guard_fixture(root)
    merge_latest = root / ".task-data/_scratch/msa_merge_status/latest.json"
    merge_latest.write_text(
        json.dumps(_status(source_path=str(source), stage="寫入中")), encoding="utf-8"
    )
    monkeypatch.setattr(evidence, "process_identity", _matching_process_identity)

    report = evidence.collect(root, 38550, source, START, None)

    assert report["classification"] == "IN_PROGRESS"
    assert report["global_read_guard"] == "WAIT"


def test_missing_invocation_records_remain_unknown() -> None:
    report = _classify()

    assert report["classification"] == "INTERRUPTED_UNKNOWN"
    assert "retained PID/source-bound status row" in cast(list[str], report["missing"])
    assert "same-invocation terminal exit" in cast(list[str], report["missing"])


def test_source_sha_mismatch_cannot_complete_invocation() -> None:
    report = _classify(
        merge=[_status(stage="完成", result="success", exit_code=0)],
        changelog=[_changelog(source_sha256="d" * 64)],
    )

    assert report["classification"] == "INTERRUPTED_UNKNOWN"
    assert report["same_invocation_changelog_records"] == []


def test_contradictory_success_and_integrity_evidence_stays_unknown() -> None:
    report = _classify(
        merge=[_status(stage="完成", result="success", exit_code=0)],
        changelog=[_changelog(integrity_check="failed")],
    )

    assert report["classification"] == "INTERRUPTED_UNKNOWN"
    linked = cast(list[dict[str, object]], report["same_invocation_changelog_records"])
    assert len(linked) == 1
    assert linked[0]["integrity_check"] == "failed"


def test_old_batch_record_cannot_complete_current_invocation() -> None:
    old_batch = _changelog(run_id="older-run")
    report = _classify(
        merge=[_status(stage="完成", result="success", exit_code=0)],
        changelog=[old_batch],
    )

    assert report["classification"] == "INTERRUPTED_UNKNOWN"
    assert report["same_invocation_changelog_records"] == []


def test_symlinked_latest_status_is_not_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    source = _write_complete_guard_fixture(root)
    latest = root / ".task-data/_scratch/msa_merge_status/latest.json"
    external = tmp_path / "external-status.json"
    external.write_text(json.dumps(_status(source_path=str(source))), encoding="utf-8")
    latest.unlink()
    latest.symlink_to(external)
    monkeypatch.setattr(evidence, "process_identity", _absent_process_identity)

    report = evidence.collect(root, 38550, source, START, None)

    assert report["diagnostic"]["global_read_guard_input_issues"]
    assert report["global_read_guard"] == "UNKNOWN"


@pytest.mark.parametrize(
    "marker_value",
    [
        {},
        {"written_items": "not-a-list"},
        {"written_items": None},
    ],
    ids=["missing-written-items", "wrong-written-items-type", "null-written-items"],
)
def test_malformed_batch_marker_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    marker_value: dict[str, object],
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    source = _write_complete_guard_fixture(root, marker_value)
    monkeypatch.setattr(evidence, "process_identity", _absent_process_identity)

    report = evidence.collect(root, 38550, source, START, None)

    metadata = cast(dict[str, object], report["formal_write_metadata"])
    assert metadata["batch_marker_written_items"] is None
    assert metadata["batch_marker_written_items_valid"] is False
    assert report["global_read_guard"] == "UNKNOWN"


def test_valid_batch_marker_uses_written_item_count_for_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    source = _write_complete_guard_fixture(root, {"written_items": [{}]})
    monkeypatch.setattr(evidence, "process_identity", _absent_process_identity)

    report = evidence.collect(root, 38550, source, START, None)

    metadata = cast(dict[str, object], report["formal_write_metadata"])
    assert metadata["batch_marker_written_items"] == 1
    assert metadata["batch_marker_written_items_valid"] is True
    assert report["global_read_guard"] == "WAIT"


def test_empty_valid_batch_marker_requires_independent_state_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    source = _write_complete_guard_fixture(root, {"written_items": []})
    monkeypatch.setattr(evidence, "process_identity", _absent_process_identity)

    report = evidence.collect(root, 38550, source, START, None)

    metadata = cast(dict[str, object], report["formal_write_metadata"])
    assert metadata["batch_marker_written_items"] == 0
    assert metadata["batch_marker_written_items_valid"] is True
    assert report["global_read_guard"] == "REQUIRES_INDEPENDENT_FORMAL_READ_STATE_CHECK"


@pytest.mark.parametrize(
    "missing_input",
    [
        "merge-latest",
        "merge-latest-malformed",
        "merge-latest-schema",
        "merge-history",
        "queue-latest",
        "queue-latest-malformed",
        "queue-latest-phase",
        "runs-directory",
        "run-state",
        "run-state-malformed",
        "run-state-phase",
        "lease-directory",
        "changelog",
        "changelog-malformed",
        "formal-target",
    ],
)
def test_missing_guard_inputs_are_unknown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    missing_input: str,
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    source = _write_complete_guard_fixture(root)
    scratch = root / ".task-data/_scratch"
    merge_dir = scratch / "msa_merge_status"
    queue_dir = scratch / "msa-import-queue"
    databases = root / "data/databases"
    if missing_input == "merge-latest":
        (merge_dir / "latest.json").unlink()
    elif missing_input == "merge-latest-malformed":
        (merge_dir / "latest.json").write_text("{bad", encoding="utf-8")
    elif missing_input == "merge-latest-schema":
        (merge_dir / "latest.json").write_text(
            json.dumps(_status(stage="unrecognized")), encoding="utf-8"
        )
    elif missing_input == "merge-history":
        (merge_dir / "history.jsonl").unlink()
    elif missing_input == "queue-latest":
        (queue_dir / "latest.json").unlink()
    elif missing_input == "queue-latest-malformed":
        (queue_dir / "latest.json").write_text("[]", encoding="utf-8")
    elif missing_input == "queue-latest-phase":
        (queue_dir / "latest.json").write_text(
            json.dumps({"phase": "unrecognized"}), encoding="utf-8"
        )
    elif missing_input == "runs-directory":
        (queue_dir / "runs").rmdir()
    elif missing_input == "run-state":
        (queue_dir / "runs/run-1").mkdir()
    elif missing_input == "run-state-malformed":
        run_dir = queue_dir / "runs/run-1"
        run_dir.mkdir()
        (run_dir / "state.json").write_text("{bad", encoding="utf-8")
    elif missing_input == "run-state-phase":
        run_dir = queue_dir / "runs/0123456789abcdef0123456789abcdef"
        run_dir.mkdir()
        (run_dir / "state.json").write_text(
            json.dumps({"run_id": run_dir.name, "phase": "unrecognized"}),
            encoding="utf-8",
        )
    elif missing_input == "lease-directory":
        (databases / "locks").rmdir()
    elif missing_input == "changelog":
        (databases / "MERGE_CHANGELOG.jsonl").unlink()
    elif missing_input == "changelog-malformed":
        (databases / "MERGE_CHANGELOG.jsonl").write_text("[]\n", encoding="utf-8")
    else:
        (databases / "replay-backfill.sqlite3").unlink()
    monkeypatch.setattr(evidence, "process_identity", _absent_process_identity)

    report = evidence.collect(root, 38550, source, START, None)

    assert report["global_read_guard"] == "UNKNOWN"


@pytest.mark.parametrize("directory", ["runs", "leases"])
def test_symlink_guard_directories_are_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, directory: str
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    source = _write_complete_guard_fixture(root)
    if directory == "runs":
        guarded = root / ".task-data/_scratch/msa-import-queue/runs"
    else:
        guarded = root / "data/databases/locks"
    replacement = root / "replacement"
    replacement.mkdir()
    guarded.rmdir()
    guarded.symlink_to(replacement, target_is_directory=True)
    monkeypatch.setattr(evidence, "process_identity", _absent_process_identity)

    report = evidence.collect(root, 38550, source, START, None)

    assert report["global_read_guard"] == "UNKNOWN"


def test_exact_source_and_time_are_required() -> None:
    wrong_source = _status(source_path="/scratch/other.sqlite3")
    wrong_time = _status(entered_at="2026-12-29T11:32:00+00:00")
    assert _classify(merge=[wrong_source], changelog=[_changelog()])[
        "classification"
    ] == "INTERRUPTED_UNKNOWN"
    assert _classify(merge=[wrong_time], changelog=[_changelog()])[
        "classification"
    ] == "INTERRUPTED_UNKNOWN"
