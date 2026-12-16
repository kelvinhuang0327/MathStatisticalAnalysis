from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import pytest
from tools import msa_repair_delta

from lottolab.infrastructure.persistence import project_database_paths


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
