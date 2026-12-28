# ruff: noqa: RUF001 -- Traditional Chinese expectations use full-width punctuation.

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import cast

import pytest
from tools import msa_forecast_due as due
from tools import msa_weekly_cycle

from lottolab.application.weekly_plan_record_integrity import weekly_record_sha256


def _record(
    week: str = "2026-12-21",
    *,
    lottery: str = "DAILY_539",
    number: str = "115000001",
    draw_date: str = "2026-12-21",
    status: str = due.UNAVAILABLE,
    stream: str = "weekly_any_prize_budget_100twd",
) -> dict[str, object]:
    record: dict[str, object] = {
        "key": {
            "lottery_type": lottery,
            "target_draw_number": number,
            "forecast_stream_id": stream,
            "version": 1,
        },
        "week_start": week,
        "target_draw_date": draw_date,
        "status": status,
        "recorded_at": "2026-12-20T18:00:00+08:00",
        "ticket_count": 1,
        "archived_tickets": [{"strategy_id": "weekly_any_prize_budget", "numbers": []}],
    }
    record["settlement_sha256"] = weekly_record_sha256(record)
    return record


def _write_records(path: Path, records: list[dict[str, object]]) -> None:
    path.write_text(
        "".join(json.dumps(record, sort_keys=True) + "\n" for record in records),
        encoding="utf-8",
    )


def _lottery(report: dict[str, object], name: str) -> Mapping[str, object]:
    lotteries = cast(Mapping[str, object], report["lotteries"])
    return cast(Mapping[str, object], lotteries[name])


def _commands(report: dict[str, object]) -> Mapping[str, str]:
    return cast(Mapping[str, str], report["commands"])


def _database(path: Path, rows: tuple[tuple[str, str, str], ...] | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE draws (lottery_type TEXT, draw_number TEXT, draw_date TEXT, "
            "main_numbers_json TEXT, special_numbers_json TEXT)"
        )
        connection.executemany(
            "INSERT INTO draws VALUES (?, ?, ?, '[]', '[]')",
            rows
            or (
                ("DAILY_539", "115000001", "2026-12-21"),
                ("BIG_LOTTO", "115000002", "2026-12-23"),
                ("POWER_LOTTO", "115000099", "2026-12-24"),
            ),
        )
    return path


def _base_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    now: datetime,
    records: list[dict[str, object]] | None = None,
    rows: tuple[tuple[str, str, str], ...] | None = None,
    settlement_root: Path | None = None,
) -> dict[str, object]:
    records_path = tmp_path / "records.jsonl"
    _write_records(
        records_path,
        records or [_record(number="115000100", draw_date="2027-01-11")],
    )
    database_path = _database(tmp_path / "draws.db", rows)
    def ready_status(
        _root: Path, _now: datetime
    ) -> tuple[str, int, str | None, str | None]:
        return ("齊全", 0, "115000118", "2026-12-29")

    monkeypatch.setattr(due, "readiness_status", ready_status)
    report = due.build_report(
        records_path=records_path,
        database_path=database_path,
        readiness_root=tmp_path / "readiness",
        settlement_root=settlement_root or tmp_path / "settlements",
        main_root=tmp_path,
        output_root=tmp_path / "output",
        now=now,
    )
    return json.loads(json.dumps(report, ensure_ascii=False, allow_nan=False))


@pytest.mark.parametrize(
    ("now", "expected_week", "seconds", "exit_code"),
    (
        (datetime(2026, 12, 27, 19, 59, tzinfo=due.TAIPEI), "2026-12-28", 86_460, 0),
        (datetime(2026, 12, 27, 20, 0, tzinfo=due.TAIPEI), "2026-12-28", 86_400, 1),
        (datetime(2026, 12, 27, 20, 1, tzinfo=due.TAIPEI), "2026-12-28", 86_340, 1),
        (datetime(2026, 12, 28, 19, 59, tzinfo=due.TAIPEI), "2026-12-28", 60, 1),
        (datetime(2026, 12, 28, 20, 0, tzinfo=due.TAIPEI), "2026-12-28", 0, 1),
        (datetime(2026, 12, 28, 20, 1, tzinfo=due.TAIPEI), "2027-01-04", 604_740, 0),
        (datetime(2026, 12, 31, 12, 0, tzinfo=due.TAIPEI), "2027-01-04", 374_400, 0),
    ),
)
def test_deadline_boundaries_and_cross_year(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    now: datetime,
    expected_week: str,
    seconds: int,
    exit_code: int,
) -> None:
    report = _base_report(
        tmp_path,
        monkeypatch,
        now=now,
        records=[_record(number="115000100", draw_date="2027-01-11")],
    )
    lottery = _lottery(report, "DAILY_539")

    assert cast(str, lottery["next_deadline_taipei"]).startswith(expected_week)
    assert lottery["remaining_seconds"] == seconds
    assert report["exit_code"] == exit_code


def test_weekly_cycle_helper_skips_registered_weeks_across_new_year() -> None:
    records = (
        json.dumps({"week_start": "2026-12-21"})
        + "\n"
        + json.dumps({"week_start": "2026-12-28"})
        + "\n"
    ).encode()

    assert msa_weekly_cycle.next_registration_week(records, date(2026, 12, 21)) == date(
        2027, 1, 4
    )


def test_readiness_fingerprint_hashes_prediction_file_contents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "readiness"
    health_path = root / "scheduler" / "health.json"
    health_path.parent.mkdir(parents=True)
    health_path.write_text(
        json.dumps({"current_target": {"draw_number": "115000118"}}), encoding="utf-8"
    )
    prediction_path = root / "predictions" / "115000118" / "stream-a" / "prediction.json"
    prediction_path.parent.mkdir(parents=True)
    prediction_path.write_text('{"tickets": []}', encoding="utf-8")
    original_hash = due._file_sha256  # pyright: ignore[reportPrivateUsage]
    prediction_hash = "0" * 64

    def fake_hash(path: Path) -> str:
        if path == prediction_path:
            return prediction_hash
        return original_hash(path)

    monkeypatch.setattr(due, "_file_sha256", fake_hash)
    before = due._readiness_fingerprint(root)  # pyright: ignore[reportPrivateUsage]
    prediction_hash = "f" * 64
    after = due._readiness_fingerprint(root)  # pyright: ignore[reportPrivateUsage]

    assert before != after


def test_local_inventory_accepts_eight_digit_historical_periods(tmp_path: Path) -> None:
    inventory = due.load_draw_inventory(
        _database(
            tmp_path / "draws.db",
            (
                ("DAILY_539", "990000001", "2010-12-21"),
                ("BIG_LOTTO", "990000002", "2010-12-23"),
                ("POWER_LOTTO", "990000003", "2010-12-24"),
            ),
        )
    )

    assert inventory.dates == {
        "DAILY_539": date(2010, 12, 21),
        "BIG_LOTTO": date(2010, 12, 23),
        "POWER_LOTTO": date(2010, 12, 24),
    }


def test_missing_week_is_the_next_registration_week(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    records = [
        _record(week="2026-12-21", number="115000100", draw_date="2027-01-11"),
        _record(
            week="2027-01-04",
            number="115000002",
            draw_date="2027-01-04",
            status=due.UNAVAILABLE,
        ),
    ]
    report = _base_report(
        tmp_path,
        monkeypatch,
        now=datetime(2026, 12, 27, 20, 0, tzinfo=due.TAIPEI),
        records=records,
    )
    lottery = _lottery(report, "DAILY_539")

    assert cast(str, lottery["next_deadline_taipei"]).startswith("2026-12-28")
    assert lottery["next_registration_week"] == "2026-12-28"
    assert report["exit_code"] == 1
    assert "尚未登記 2026-12-28 週" in cast(list[str], report["reasons"])[0]


@pytest.mark.parametrize(
    "raw",
    (
        b"{bad json}\n",
        (json.dumps(_record()) + "\n" + json.dumps(_record()) + "\n").encode(),
    ),
)
def test_bad_line_and_duplicate_registration_are_data_errors(raw: bytes) -> None:
    with pytest.raises(due.DueCheckError):
        due.parse_registrations(raw)


def test_missing_records_file_returns_exit_two(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def checkout_root(_root: Path) -> Path:
        return tmp_path

    monkeypatch.setattr(due, "main_checkout_root", checkout_root)

    result = due.main(
        [
            "--records",
            str(tmp_path / "missing.jsonl"),
            "--database",
            str(_database(tmp_path / "draws.db")),
            "--readiness-root",
            str(tmp_path / "readiness"),
        ],
        now=datetime(2026, 12, 26, 15, 0, tzinfo=due.TAIPEI),
    )

    assert result == 2
    error = capsys.readouterr().err
    assert "無法判斷" in error
    assert "required source cannot be read" in error


@pytest.mark.parametrize(
    ("raw", "reason"),
    (
        (b"{bad json}\n", "invalid JSON"),
        (
            (json.dumps(_record()) + "\n" + json.dumps(_record()) + "\n").encode(),
            "duplicates a registered forecast identity",
        ),
    ),
)
def test_bad_or_duplicate_records_return_exit_two_with_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    raw: bytes,
    reason: str,
) -> None:
    records_path = tmp_path / "records.jsonl"
    records_path.write_bytes(raw)
    database_path = _database(tmp_path / "draws.db")

    def checkout_root(_root: Path) -> Path:
        return tmp_path

    def ready_status(
        _root: Path, _now: datetime
    ) -> tuple[str, int, str | None, str | None]:
        return ("齊全", 0, "115000118", "2026-12-29")

    monkeypatch.setattr(due, "main_checkout_root", checkout_root)
    monkeypatch.setattr(
        due,
        "readiness_status",
        ready_status,
    )

    result = due.main(
        [
            "--records",
            str(records_path),
            "--database",
            str(database_path),
            "--readiness-root",
            str(tmp_path / "readiness"),
        ],
        now=datetime(2026, 12, 26, 15, 0, tzinfo=due.TAIPEI),
    )

    assert result == 2
    assert reason in capsys.readouterr().err


def test_draw_database_behind_a_registered_past_target_is_data_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(due.DueCheckError, match="behind"):
        _base_report(
            tmp_path,
            monkeypatch,
            now=datetime(2026, 12, 30, 12, 0, tzinfo=due.TAIPEI),
            records=[_record(number="115000001", draw_date="2026-12-21")],
            rows=(
                ("DAILY_539", "115000000", "2026-12-20"),
                ("BIG_LOTTO", "115000002", "2026-12-23"),
                ("POWER_LOTTO", "115000099", "2026-12-24"),
            ),
        )


def test_draw_database_lag_returns_exit_two_with_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    records_path = tmp_path / "records.jsonl"
    _write_records(records_path, [_record(number="115000001", draw_date="2026-12-21")])
    database_path = _database(
        tmp_path / "draws.db",
        (
            ("DAILY_539", "115000000", "2026-12-20"),
            ("BIG_LOTTO", "115000002", "2026-12-23"),
            ("POWER_LOTTO", "115000099", "2026-12-24"),
        ),
    )

    def checkout_root(_root: Path) -> Path:
        return tmp_path

    def ready_status(
        _root: Path, _now: datetime
    ) -> tuple[str, int, str | None, str | None]:
        return ("齊全", 0, "115000118", "2026-12-29")

    monkeypatch.setattr(due, "main_checkout_root", checkout_root)
    monkeypatch.setattr(
        due,
        "readiness_status",
        ready_status,
    )

    result = due.main(
        [
            "--records",
            str(records_path),
            "--database",
            str(database_path),
            "--readiness-root",
            str(tmp_path / "readiness"),
        ],
        now=datetime(2026, 12, 30, 12, 0, tzinfo=due.TAIPEI),
    )

    assert result == 2
    assert "draw database is behind the registered target" in capsys.readouterr().err


def _ready_snapshot(
    now: datetime, *, stale: bool = False
) -> due.msa_forecast_readiness.ReadinessSnapshot:
    scheduled = datetime(2026, 12, 29, 12, 30, tzinfo=UTC)
    created = datetime(2026, 12, 29, 10, 0, tzinfo=UTC)
    finished = now.astimezone(UTC) - timedelta(hours=2 if stale else 0)
    target = due.msa_forecast_readiness.DrawTarget("115000118", "2026-12-29", scheduled)
    records = tuple(
        due.msa_forecast_readiness.PredictionRecord(
            source=f"{stream}/prediction.json",
            stream_directory=stream,
            strategy_id=stream,
            draw_number=target.draw_number,
            draw_date=target.draw_date,
            lottery_type="BIG_LOTTO",
            temporal_class="PRE_DRAW",
            availability="AVAILABLE",
            created_at=created,
            scheduled_at=scheduled,
            has_tickets=True,
        )
        for stream in due.msa_forecast_readiness.EXPECTED_STREAM_IDS
    )
    evidence = due.msa_forecast_readiness.ArtifactEvidence(True, True, False, "complete")
    return due.msa_forecast_readiness.ReadinessSnapshot(
        now=now.astimezone(UTC),
        root_exists=True,
        health_error=None,
        target=target,
        health_status="PREDRAW_READY",
        health_finished_at=finished,
        stale_after_seconds=900,
        consecutive_failures=0,
        last_success_at=finished.isoformat(),
        announcement_status="REFRESHED",
        announcement_diagnostics=(),
        predictions_directory_exists=True,
        prediction_records=records,
        prediction_errors=(),
        foreign_files=(),
        consensus=evidence,
        portfolio=evidence,
        free_bytes=4 * 1024**3,
        missed_draw_ids=(),
        last_error=None,
    )


def test_big_lotto_schedule_failure_and_stale_health_are_not_normal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    def collect_stale(
        _root: Path, _now: datetime
    ) -> due.msa_forecast_readiness.ReadinessSnapshot:
        return _ready_snapshot(now, stale=True)

    monkeypatch.setattr(due.msa_forecast_readiness, "collect_snapshot", collect_stale)
    stale_state, stale_code, _number, _day = due.readiness_status(tmp_path, now)
    assert (stale_state, stale_code) == ("缺", 1)

    failed = replace(
        _ready_snapshot(now),
        target=None,
        health_status="ERROR",
        consecutive_failures=1,
        predictions_directory_exists=False,
        consensus=due.msa_forecast_readiness.ArtifactEvidence(False, False, False, "missing"),
        portfolio=due.msa_forecast_readiness.ArtifactEvidence(False, False, False, "missing"),
    )
    def collect_failed(
        _root: Path, _now: datetime
    ) -> due.msa_forecast_readiness.ReadinessSnapshot:
        return failed

    monkeypatch.setattr(due.msa_forecast_readiness, "collect_snapshot", collect_failed)
    failed_state, failed_code, _number, _day = due.readiness_status(tmp_path, now)
    assert (failed_state, failed_code) == ("缺", 1)


def test_settlement_status_is_separate_and_output_contains_no_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settlement_root = tmp_path / "weekly-cycle"
    settled_path = settlement_root / "run-1" / "settlement" / "settled.jsonl"
    settled_path.parent.mkdir(parents=True)
    result = _record(status="SCORED")
    result["winning_main_numbers"] = [2, 7, 13, 24, 31]
    result["any_prize"] = True
    result["settlement_sha256"] = weekly_record_sha256(result)
    settled_path.write_text(json.dumps(result) + "\n", encoding="utf-8")
    report = _base_report(
        tmp_path,
        monkeypatch,
        now=datetime(2026, 12, 26, 15, 0, tzinfo=due.TAIPEI),
        records=[_record()],
        settlement_root=settlement_root,
    )
    rendered = due.format_text(report)
    encoded = json.dumps(report, ensure_ascii=False, sort_keys=True)

    assert _lottery(report, "DAILY_539")["drawn_unsettled_count"] == 0
    assert all(
        values["before"] == values["after"]
        for values in report["source_sha256"].values()  # type: ignore[union-attr]
    )
    for forbidden in (
        "winning_main_numbers",
        "winning_special_number",
        "any_prize",
        "success_rate",
        "hit_count",
    ):
        assert forbidden not in rendered
        assert forbidden not in encoded


def test_corrupt_settlement_record_is_a_data_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settlement_root = tmp_path / "weekly-cycle"
    settled_path = settlement_root / "run-1" / "settlement" / "settled.jsonl"
    settled_path.parent.mkdir(parents=True)
    result = _record(status="SCORED")
    result["winning_main_numbers"] = [1, 2, 3, 4, 5]
    settled_path.write_text(json.dumps(result) + "\n", encoding="utf-8")

    with pytest.raises(due.DueCheckError, match="settlement hash mismatch"):
        _base_report(
            tmp_path,
            monkeypatch,
            now=datetime(2026, 12, 26, 15, 0, tzinfo=due.TAIPEI),
            records=[_record()],
            settlement_root=settlement_root,
        )


def test_due_text_identifies_no_weekly_registration_and_owner_write_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = _base_report(
        tmp_path,
        monkeypatch,
        now=datetime(2026, 12, 26, 15, 0, tzinfo=due.TAIPEI),
    )
    text = due.format_text(report)

    assert "大樂透：沒有每週登記" in text
    assert "威力彩：沒有每週登記" in text
    assert "待登記週 2026-12-28" in text
    assert "預覽指令" in text and "--write" in text
    assert "僅由 Owner 執行" in text
    commands = _commands(report)
    assert commands["preview"].startswith("cd ")
    assert "--week 2026-12-28" in commands["preview"]
    assert "--write" not in commands["preview"]
    assert "--holder wkn1-weekly-forecast-due-check" in commands["preview"]
    assert "--write" in commands["write_owner_only"]
    assert "forward-weekly-any-prize/records.jsonl" in commands["write_owner_only"]


@pytest.mark.parametrize(
    ("seconds", "expected"),
    ((73 * 3600, "正常"), (71 * 3600, "需處理"), (0, "需處理"), (-60, "需處理")),
)
def test_progress_summary_deadline_thresholds(seconds: int, expected: str) -> None:
    raw: dict[str, object] = {
        "commands": {"preview": "preview", "write_owner_only": "write"},
        "big_lotto_schedule": {
            "status": "齊全",
            "next_draw_number": "115000118",
            "next_draw_date": "2027-01-01",
        },
        "lotteries": {
            lottery: {
                "weekly_registration": lottery == "DAILY_539",
                "next_deadline_taipei": (
                    "2027-01-04T20:00+08:00" if lottery == "DAILY_539" else None
                ),
                "remaining_seconds": seconds if lottery == "DAILY_539" else None,
                "remaining": "71 小時" if lottery == "DAILY_539" else None,
                "drawn_unsettled_count": 0,
                "last_local_draw_date": "2026-12-24",
            }
            for lottery in due.LOTTERIES
        },
    }
    summary = due.progress_summary(raw, now=datetime(2026, 12, 31, tzinfo=due.TAIPEI))
    rows = cast(list[dict[str, object]], summary["lotteries"])
    daily = next(row for row in rows if row["lottery"] == "DAILY_539")
    power = next(row for row in rows if row["lottery"] == "POWER_LOTTO")
    assert daily["status"] == expected
    assert power["status"] == "沒有登記，無法驗證"
    assert cast(int, daily["draws_behind"]) >= 1
    assert cast(int, power["draws_behind"]) >= 1


def test_progress_summary_marks_unsettled_and_cross_year_lag() -> None:
    raw: dict[str, object] = {
        "commands": {"preview": "preview", "write_owner_only": "write"},
        "big_lotto_schedule": {
            "status": "齊全",
            "next_draw_number": "115000118",
            "next_draw_date": "2027-01-08",
        },
        "lotteries": {
            lottery: {
                "weekly_registration": lottery == "DAILY_539",
                "next_deadline_taipei": (
                    "2027-01-04T20:00+08:00" if lottery == "DAILY_539" else None
                ),
                "remaining_seconds": 10 * 86_400 if lottery == "DAILY_539" else None,
                "remaining": "10 天" if lottery == "DAILY_539" else None,
                "drawn_unsettled_count": 1 if lottery == "DAILY_539" else 0,
                "last_local_draw_date": "2026-12-22",
            }
            for lottery in due.LOTTERIES
        },
    }
    summary = due.progress_summary(raw, now=datetime(2027, 1, 4, tzinfo=due.TAIPEI))
    rows = cast(list[dict[str, object]], summary["lotteries"])
    daily = next(row for row in rows if row["lottery"] == "DAILY_539")
    assert daily["status"] == "需處理"
    assert daily["draws_behind"] == 10
