from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path
from typing import cast

import pytest
from tools import msa_progress as progress


def _manifest(
    path: Path,
    run_id: str,
    strategies: list[str],
    *,
    complete: bool = True,
) -> progress.StageSummary:
    expected = {"cells": len(strategies), "targets": 1, "strategies": len(strategies)}
    observed = dict(expected)
    if not complete:
        observed["cells"] = max(0, len(strategies) - 1)
    path.write_text(
        json.dumps(
            {
                "manifest_version": 2,
                "task_id": path.parent.name,
                "run_ids": [run_id],
                "runs": [
                    {
                        "run_id": run_id,
                        "lottery_type": "BIG_LOTTO",
                        "expected_counts": expected,
                        "observed_counts": observed,
                        "status_counts": {"OK": observed["cells"]},
                    }
                ],
                "strategies": [
                    {
                        "run_id": run_id,
                        "strategy_id": strategy_id,
                        "strategy_version": "v1",
                    }
                    for strategy_id in strategies
                ],
            }
        ),
        encoding="utf-8",
    )
    return progress.inspect_stage_manifest(path)


def test_pending_files_dedupe_and_report_outside_strategy_and_missing_exclusion(
    tmp_path: Path,
) -> None:
    first = _manifest(
        tmp_path / "first.json",
        "run-1",
        ["native-a", "outside-id", "excluded-current"],
    )
    second = _manifest(tmp_path / "second.json", "run-2", ["native-a"])
    report = progress.build_report(
        main_commit="a" * 40,
        executable={
            ("BIG_LOTTO", "native-a", "v1"),
            ("BIG_LOTTO", "native-b", "v1"),
            ("BIG_LOTTO", "excluded-current", "v1"),
        },
        exclusions={
            ("BIG_LOTTO", "retired-id", "v1"),
            ("BIG_LOTTO", "excluded-current", "v1"),
        },
        exclusion_entry_count=2,
        enabled_from_database=set(),
        imported_run_ids=set(),
        stage_summaries=[first, second],
    )

    pending = report["pending_files"]
    assert isinstance(pending, list)
    pending_rows = cast(list[dict[str, object]], pending)
    assert [row["new_strategy_count"] for row in pending_rows] == [1, 0]
    assert [row["already_pending_count"] for row in pending_rows] == [0, 1]
    assert pending_rows[0]["outside_current_list"] == ["outside-id"]
    assert pending_rows[0]["excluded_count"] == 1
    denominator = cast(dict[str, object], report["denominator"])
    assert denominator["exclusion_entries_not_in_current_list"] == ["retired-id"]
    assert report["uncovered_count"] == 1


def test_malformed_and_incomplete_manifests_are_reported(tmp_path: Path) -> None:
    broken_path = tmp_path / "broken.json"
    broken_path.write_text("{broken", encoding="utf-8")
    broken = progress.inspect_stage_manifest(broken_path)
    incomplete = _manifest(tmp_path / "incomplete.json", "run-open", ["native-a"], complete=False)
    report = progress.build_report(
        main_commit="b" * 40,
        executable={("BIG_LOTTO", "native-a", "v1")},
        exclusions=set(),
        exclusion_entry_count=0,
        enabled_from_database=set(),
        imported_run_ids=set(),
        stage_summaries=[broken, incomplete],
    )

    issues = report["issues"]
    assert isinstance(issues, list)
    issue_rows = cast(list[dict[str, object]], issues)
    assert {row["status"] for row in issue_rows} == {"格式錯誤", "回放未完成"}


def test_discovery_finds_nested_manifest_without_a_name_allowlist(tmp_path: Path) -> None:
    nested = tmp_path / "task" / "group" / "stage"
    nested.mkdir(parents=True)
    marker = nested / "MERGE_PENDING.json"
    marker.write_text("{}", encoding="utf-8")

    assert progress.discover_manifests(tmp_path) == [marker]


def test_imported_manifest_run_is_skipped_after_reading_run_ids(tmp_path: Path) -> None:
    stage = _manifest(tmp_path / "imported.json", "already-imported", ["native-a"])
    imported = progress.inspect_stage_manifest(
        stage.path,
        imported_run_ids={"already-imported"},
    )

    assert imported.status == "已匯入"
    assert not imported.identities


def test_active_import_lease_stops_before_database_open(tmp_path: Path) -> None:
    database = tmp_path / "missing.sqlite3"
    lease = tmp_path / "active.lease.json"
    lease.write_text("{}", encoding="utf-8")

    with pytest.raises(progress.ImportInProgressError, match="未讀取正式庫"):
        progress.read_formal_inventory(database, lease)
    assert not database.exists()


def test_formal_inventory_counts_activate_lineage_only(tmp_path: Path) -> None:
    database = tmp_path / "formal.sqlite3"
    lease = tmp_path / "inactive.lease.json"
    connection = sqlite3.connect(database)
    connection.executescript(
        "CREATE TABLE replay_backfill_execution_lineage("
        "decision_type TEXT, lottery_type TEXT, strategy_id TEXT, strategy_version TEXT);"
        "CREATE TABLE replay_backfill_runs(run_id TEXT);"
    )
    connection.executemany(
        "INSERT INTO replay_backfill_execution_lineage VALUES(?,?,?,?)",
        [
            ("ACTIVATE", "BIG_LOTTO", "native-a", "v1"),
            ("ACTIVATE", "BIG_LOTTO", "native-a", "v1"),
            ("SUPERSEDE", "BIG_LOTTO", "native-b", "v1"),
            ("ACTIVATE", "POWER_LOTTO", "native-c", "v2"),
        ],
    )
    connection.execute("INSERT INTO replay_backfill_runs VALUES('imported-run')")
    connection.commit()
    connection.close()

    activated, imported, _before_stat = progress.read_formal_inventory(database, lease)

    assert activated == {
        ("BIG_LOTTO", "native-a", "v1"),
        ("POWER_LOTTO", "native-c", "v2"),
    }
    assert imported == {"imported-run"}


def test_stale_checkout_is_rejected(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def failed_git_run(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=["git", "merge-base"], returncode=1, stdout="", stderr=""
        )

    monkeypatch.setattr(
        progress.subprocess,
        "run",
        failed_git_run,
    )

    with pytest.raises(progress.ProgressError, match="尚未包含最新 origin/main"):
        progress.ensure_source_matches_origin_main(tmp_path, "c" * 40)


def test_replacement_pairs_use_only_documented_suffixes() -> None:
    identities = {
        ("BIG_LOTTO", "native-a", "v1"),
        ("BIG_LOTTO", "native-a_sourcefix", "v2"),
        ("BIG_LOTTO", "native-b__sourcefix_extra", "v1"),
    }

    assert len(progress.replacement_pairs(identities)) == 1
    assert progress.method_count(identities) == 2


def test_replacement_pair_suffix_can_appear_inside_the_strategy_id() -> None:
    identities = {
        ("BIG_LOTTO", "native-c_extra", "v1"),
        ("BIG_LOTTO", "native-c_sourcefix_extra", "v2"),
    }

    assert len(progress.replacement_pairs(identities)) == 1


def test_enabled_method_count_uses_replacements_in_the_full_denominator() -> None:
    old = ("BIG_LOTTO", "native-a", "v1")
    revised = ("BIG_LOTTO", "native-a_sourcefix", "v2")
    unrelated = ("BIG_LOTTO", "native-b", "v1")
    denominator = {old, revised, unrelated}
    enabled = {old, unrelated}
    pairs = progress.replacement_pairs(denominator)

    assert progress.method_count(enabled, paired_replacements=pairs) == 1
