from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import cast

import pytest
from tools import msa_repair_delta

from lottolab.infrastructure.persistence import project_database_paths


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_changelog(path: Path, records: list[dict[str, object]]) -> None:
    normalized = json.loads(json.dumps(records))
    path.write_text(
        "".join(json.dumps(record, sort_keys=True) + "\n" for record in normalized),
        encoding="utf-8",
    )


def test_repin_cli_uses_registered_replay_backfill_database(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    formal_db = tmp_path / "replay-backfill.sqlite3"
    changelog = tmp_path / "MERGE_CHANGELOG.jsonl"
    delta = tmp_path / "repair-delta.sqlite3"
    calls: list[tuple[Path, Path, Path]] = []

    def registered_environment(_environment: Mapping[str, str]) -> dict[str, str]:
        return {"LOTTOLAB_REPLAY_BACKFILL_DB": str(formal_db)}

    def fake_repin(
        delta_path: Path,
        *,
        target_path: Path,
        changelog_path: Path,
    ) -> dict[str, object]:
        calls.append((delta_path, target_path, changelog_path))
        return {
            "old_target_sha256": "a" * 64,
            "new_target_sha256": "a" * 64,
            "merge_changelog_entries_between_baselines": 0,
            "checked_rows": 1,
            "table_rows": {"replay_backfill_tickets": 1},
        }

    monkeypatch.setattr(
        project_database_paths,
        "project_database_environment",
        registered_environment,
    )
    monkeypatch.setattr(project_database_paths, "project_database_directory", lambda: tmp_path)
    monkeypatch.setattr(msa_repair_delta, "repin_delta", fake_repin)

    assert msa_repair_delta.main(
        [
            "repin",
            "--delta",
            str(delta),
            "--target",
            str(formal_db),
            "--changelog",
            str(changelog),
        ]
    ) == 0
    assert calls == [(delta, formal_db, changelog)]
    assert "REPIN PASSED" in capsys.readouterr().out

    assert msa_repair_delta.main(
        [
            "repin",
            "--delta",
            str(delta),
            "--target",
            str(tmp_path / "other.sqlite3"),
            "--changelog",
            str(changelog),
        ]
    ) == 1
    assert calls == [(delta, formal_db, changelog)]
    assert "must be the registered formal database" in capsys.readouterr().err


def test_missing_changelog_hashes_link_through_the_backup_and_next_record(
    tmp_path: Path,
) -> None:
    target = tmp_path / "replay-backfill.sqlite3"
    changelog = tmp_path / "MERGE_CHANGELOG.jsonl"
    backup = tmp_path / "previous.sqlite3"
    target.write_bytes(b"current target")
    backup.write_bytes(b"missing-record before")
    old = hashlib.sha256(b"old baseline").hexdigest()
    before_missing = hashlib.sha256(backup.read_bytes()).hexdigest()
    after_missing = hashlib.sha256(b"next baseline").hexdigest()
    current = _sha256(target)
    _write_changelog(
        changelog,
        [
            {
                "time_utc": "2026-12-15T04:27:02Z",
                "operation": "known_transition",
                "target": str(target.resolve()),
                "before_sha256": old,
                "after_sha256": before_missing,
            },
            {
                "time_utc": "2026-12-16T02:04:40Z",
                "operation": "legacy_transition",
                "target": str(target.resolve()),
                "backup": str(backup),
            },
            {
                "time_utc": "2026-12-16T03:00:00Z",
                "operation": "next_transition",
                "target": str(target.resolve()),
                "before_sha256": after_missing,
                "after_sha256": current,
            },
        ],
    )

    result = msa_repair_delta.check_changelog_link(
        target_path=target,
        changelog_path=changelog,
        old_sha256=old,
    )
    segments = cast(list[dict[str, str]], result["segments"])

    assert len(segments) == 3
    assert segments[1] == {
        "time_utc": "2026-12-16T02:04:40Z",
        "operation": "legacy_transition",
        "before_sha256": before_missing,
        "after_sha256": after_missing,
        "source": f"backup:{backup}",
    }


@pytest.mark.parametrize(
    ("backup_mode", "expected_message"),
    [
        ("missing", "backup is missing"),
        ("modified", "does not connect to the preceding target hash"),
        ("symlink", "backup is a symlink"),
    ],
)
def test_missing_changelog_backup_failures_name_the_record(
    tmp_path: Path,
    backup_mode: str,
    expected_message: str,
) -> None:
    target = tmp_path / "replay-backfill.sqlite3"
    changelog = tmp_path / "MERGE_CHANGELOG.jsonl"
    backup = tmp_path / "previous.sqlite3"
    target.write_bytes(b"current target")
    old = hashlib.sha256(b"old baseline").hexdigest()
    before = hashlib.sha256(b"linked baseline").hexdigest()
    if backup_mode == "modified":
        backup.write_bytes(b"tampered backup")
    elif backup_mode == "symlink":
        original = tmp_path / "real-backup.sqlite3"
        original.write_bytes(b"linked baseline")
        backup.symlink_to(original)
    _write_changelog(
        changelog,
        [
            {
                "time_utc": "2026-12-15T04:27:02Z",
                "operation": "known_transition",
                "target": str(target.resolve()),
                "before_sha256": old,
                "after_sha256": before,
            },
            {
                "time_utc": "2026-12-16T02:04:40Z",
                "operation": "legacy_transition",
                "target": str(target.resolve()),
                "backup": str(backup),
            },
        ],
    )

    with pytest.raises(ValueError, match=expected_message) as exc_info:
        msa_repair_delta.check_changelog_link(
            target_path=target,
            changelog_path=changelog,
            old_sha256=old,
        )
    assert "2026-12-16T02:04:40Z" in str(exc_info.value)
    assert "legacy_transition" in str(exc_info.value)


def test_link_check_cli_is_read_only_and_reports_backup_source(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    formal_db = tmp_path / "replay-backfill.sqlite3"
    changelog = tmp_path / "MERGE_CHANGELOG.jsonl"
    backup = tmp_path / "previous.sqlite3"
    formal_db.write_bytes(b"current target")
    backup.write_bytes(b"old baseline")
    old = _sha256(backup)
    current = _sha256(formal_db)
    _write_changelog(
        changelog,
        [
            {
                "time_utc": "2026-12-16T02:04:40Z",
                "operation": "legacy_transition",
                "target": str(formal_db.resolve()),
                "backup": str(backup),
            }
        ],
    )
    original_log = changelog.read_bytes()
    original_target = formal_db.read_bytes()

    def registered_environment(_environment: Mapping[str, str]) -> dict[str, str]:
        return {"LOTTOLAB_REPLAY_BACKFILL_DB": str(formal_db)}

    monkeypatch.setattr(
        project_database_paths,
        "project_database_environment",
        registered_environment,
    )
    monkeypatch.setattr(project_database_paths, "project_database_directory", lambda: tmp_path)

    assert msa_repair_delta.main(
        [
            "link-check",
            "--old",
            old,
            "--target",
            str(formal_db),
            "--changelog",
            str(changelog),
        ]
    ) == 0

    output = capsys.readouterr().out
    assert f"LINK CHECK PASSED: old={old} target={current} segments=1" in output
    assert f"source=backup:{backup}" in output
    assert "legacy_transition" in output and "PASS" in output
    assert formal_db.read_bytes() == original_target
    assert changelog.read_bytes() == original_log
