from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from tools import msa_outside_denominator as report


def test_known_registration_sources_are_classified_with_reasons() -> None:
    item = SimpleNamespace(
        lottery_type=SimpleNamespace(value="POWER_LOTTO"),
        strategy_id="power_biglotto_example_2bet",
        strategy_version="v0.1",
        source_kind="REPLAY_BACKFILL_IMPORTED_RESULT",
        replay_data_status=SimpleNamespace(value="NO_HISTORY"),
        execution_capability=SimpleNamespace(value="UNAVAILABLE"),
        execution_block_reason="NO_CURRENT_NATIVE_BINDING",
    )
    category, reason = report.classify(item, {})
    assert category == "威力彩匯入歷史結果"
    assert "PBG1" in reason


def test_unknown_registration_is_visible_and_diagnostic() -> None:
    item = SimpleNamespace(
        lottery_type=SimpleNamespace(value="BIG_LOTTO"),
        strategy_id="unanticipated",
        strategy_version="v1",
        source_kind="NEW_SOURCE",
        replay_data_status=SimpleNamespace(value="NEW_STATUS"),
        execution_capability=SimpleNamespace(value="NEW_CAPABILITY"),
        execution_block_reason=None,
    )
    category, reason = report.classify(item, {})
    assert category == "未分類"
    assert "NEW_SOURCE/NEW_STATUS/NEW_CAPABILITY" in reason


def test_power_lotto_imports_are_never_mistaken_for_random_controls() -> None:
    item = SimpleNamespace(
        lottery_type=SimpleNamespace(value="POWER_LOTTO"),
        strategy_id="power_biglotto_alpha_1bet",
        strategy_version="v0.1",
        source_kind="REPLAY_BACKFILL_IMPORTED_RESULT",
        replay_data_status=SimpleNamespace(value="NO_HISTORY"),
        execution_capability=SimpleNamespace(value="UNAVAILABLE"),
        execution_block_reason="NO_CURRENT_NATIVE_BINDING",
    )
    category, _ = report.classify(item, {})
    assert category != "隨機對照"


def test_unexplained_guard_fails_only_for_complete_long_noncontrols() -> None:
    assert report.is_unexplained_complete(750, False, "")
    assert not report.is_unexplained_complete(749, False, "")
    assert not report.is_unexplained_complete(750, True, "")
    assert not report.is_unexplained_complete(750, False, "known exclusion")


def test_fail_option_returns_nonzero_for_unexplained_750_period_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    fake_item = SimpleNamespace(
        lottery_type=SimpleNamespace(value="BIG_LOTTO"),
        strategy_id="synthetic-long-run",
        strategy_version="v1",
        source_kind="CODE_ONLY",
        replay_data_status=SimpleNamespace(value="CODE_ONLY"),
        execution_capability=SimpleNamespace(value="UNAVAILABLE"),
        execution_block_reason=None,
        wrapper_callable=None,
        native_ticket_count=1,
    )
    snapshot_path = tmp_path / "snapshot.json"
    snapshot_path.write_text(
        json.dumps(
            {
                "rankings": {
                    "BIG_LOTTO/FULL": [
                        {
                            "strategy_id": "synthetic-long-run",
                            "strategy_version": "v1",
                            "evaluated": 750,
                            "missing": 0,
                            "failed_count": 0,
                            "unknown": 0,
                            "rank": None,
                            "ticket_count": 1,
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    config_path = tmp_path / "classification.json"
    config_path.write_text(
        json.dumps(
            {
                "schema": "msa-outside-denominator-classification/1",
                "exceptions": [
                    {
                        "lottery_type": "BIG_LOTTO",
                        "strategy_id": "synthetic-long-run",
                        "strategy_version": "v1",
                        "category": "測試例外",
                        "reason": "",
                        "disposition": "",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(report, "CONFIG", config_path)

    def fake_load_inventory() -> Any:
        return SimpleNamespace(items=(fake_item,))

    def fake_load_policy(_path: Path) -> tuple[list[object], str]:
        return [], ""

    def fake_build_report(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"lotteries": {"BIG_LOTTO": {"identity_dispositions": []}}}

    monkeypatch.setattr(report, "load_replay_strategy_inventory", fake_load_inventory)
    monkeypatch.setattr(report.coverage, "load_exclusion_policy", fake_load_policy)
    monkeypatch.setattr(report.coverage, "build_report", fake_build_report)
    result, exit_code = report.build([snapshot_path], fail_unexplained=True)
    assert exit_code != 0
    assert result["unexplained_complete_noncontrol"][0]["strategy_id"] == "synthetic-long-run"


def test_snapshot_filters_dates_by_date_and_keeps_numeric_early_draw_ids(tmp_path: Path) -> None:
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(
        json.dumps(
            {
                "rankings": {
                    "BIG_LOTTO/FULL": [
                        {"strategy_id": "before", "end_date": "2026-02-06"},
                        {"strategy_id": "after", "end_date": "2026-02-07"},
                        {"strategy_id": "old-id", "end_draw_id": "96000001"},
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    rows, _ = report._rows_from_snapshot(  # pyright: ignore[reportPrivateUsage]
        [snapshot], {"BIG_LOTTO": "2026-02-06"}
    )
    assert [row["strategy_id"] for row in rows["BIG_LOTTO"]] == ["before", "old-id"]


def test_database_periods_keeps_execution_versions_separate(tmp_path: Path) -> None:
    database = tmp_path / "backfill.sqlite3"
    connection = report.sqlite3.connect(database)
    connection.execute(
        "CREATE TABLE replay_backfill_cells (lottery_type TEXT, strategy_id TEXT, "
        "strategy_version TEXT, execution_version TEXT, target_draw_id TEXT, execution_status TEXT)"
    )
    for execution_version, start in (("run-a", 96000001), ("run-b", 97000001)):
        connection.executemany(
            "INSERT INTO replay_backfill_cells VALUES "
            "('BIG_LOTTO','split-run','v1',?,?, 'COMPLETE')",
            [(execution_version, str(start + offset)) for offset in range(400)],
        )
    connection.commit()
    connection.close()
    item = SimpleNamespace(
        lottery_type=SimpleNamespace(value="BIG_LOTTO"),
        strategy_id="split-run",
        strategy_version="v1",
    )
    periods = report._database_periods(  # pyright: ignore[reportPrivateUsage]
        database, [item]
    )
    assert periods[("BIG_LOTTO", "split-run", "v1")] == 400




def test_selection_end_dates_come_from_the_guarded_repository(tmp_path: Path) -> None:
    database = tmp_path / "draws.sqlite3"
    connection = report.sqlite3.connect(database)
    connection.execute(
        "CREATE TABLE draws (id INTEGER, lottery_type TEXT, draw_number TEXT, draw_date TEXT, "
        "main_numbers_json TEXT, special_numbers_json TEXT, normalized_record_hash TEXT, "
        "source_name TEXT, source_reference TEXT, ingestion_run_id TEXT, created_at TEXT, "
        "updated_at TEXT)"
    )
    connection.executemany(
        "INSERT INTO draws VALUES (?, ?, ?, '2000-01-02', '[1,2,3,4,5,6]', '[7]', 'h', 's', "
        "'r', 'run', '2000-01-02T00:00:00Z', '2000-01-02T00:00:00Z')",
        [
            (index, lottery, str(draw))
            for index, (lottery, draw) in enumerate(report.LIMITS.items(), 1)
        ],
    )
    connection.commit()
    connection.close()
    assert report._selection_end_dates(database) == {  # pyright: ignore[reportPrivateUsage]
        lottery: "2000-01-02" for lottery in report.LIMITS
    }


def test_only_classified_random_controls_skip_the_period_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_item(strategy_id: str, source_kind: str) -> Any:
        return SimpleNamespace(
            lottery_type=SimpleNamespace(value="BIG_LOTTO"),
            strategy_id=strategy_id,
            strategy_version="v1",
            source_kind=source_kind,
            replay_data_status=SimpleNamespace(value="NO_HISTORY"),
            execution_capability=SimpleNamespace(value="UNAVAILABLE"),
            execution_block_reason=None,
            wrapper_callable=None,
            native_ticket_count=1,
        )

    items = (
        fake_item("method_random_split", "REPLAY_BACKFILL_IMPORTED_RESULT"),
        fake_item("stage_random_control", "REPLAY_BACKFILL_STAGE_CANDIDATE"),
    )
    queried: list[str] = []

    def fake_periods(_database: Path, inventory: Any) -> dict[tuple[str, str, str], int]:
        queried.extend(item.strategy_id for item in inventory)
        return {}

    def fake_load_policy(_path: Path) -> tuple[list[object], str]:
        return [], ""

    def fake_build_report(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"lotteries": {}}

    monkeypatch.setattr(
        report, "load_replay_strategy_inventory", lambda: SimpleNamespace(items=items)
    )
    monkeypatch.setattr(report.coverage, "load_exclusion_policy", fake_load_policy)
    monkeypatch.setattr(report.coverage, "build_report", fake_build_report)
    monkeypatch.setattr(report, "_database_periods", fake_periods)
    result, _ = report.build([], database=tmp_path / "unused.sqlite3")
    assert queried == ["method_random_split"]
    assert result["scope"]["random_control_period_lookup"] == "對照組，未查 1 個"  # noqa: RUF001
