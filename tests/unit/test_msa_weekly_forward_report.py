from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterator
from fractions import Fraction
from pathlib import Path
from typing import cast

import pytest
from tools import msa_weekly_forward_report as report


def _settlement(
    *,
    lottery_type: str,
    draw_number: str,
    draw_date: str,
    ticket_count: int,
    won: bool | None,
    probability: Fraction | None,
    stream_id: str = "fixture-stream",
    version: int = 1,
) -> dict[str, object]:
    scored = won is not None
    record: dict[str, object] = {
        "key": {
            "lottery_type": lottery_type,
            "target_draw_number": draw_number,
            "forecast_stream_id": stream_id,
            "version": version,
        },
        "status": "SCORED" if scored else "OUTCOME_UNAVAILABLE",
        "target_draw_date": draw_date,
        "run_id": f"fixture-{draw_number}-v{version}",
        "provenance_class": "NATIVE_GENERATED",
        "original_execution_provenance_status": "COMPLETE",
        "payload_sha256": "a" * 64,
        "source_payload_sha256": "b" * 64,
        "provenance_envelope_sha256": "c" * 64,
        "execution_source_identity": {"source_commit_oid": "fixture"},
        "forecast_snapshot_sha256": "d" * 64,
        "draw_date": draw_date if scored else None,
        "winning_main_numbers": [1, 2, 3, 4, 5, 6] if scored else None,
        "winning_special_number": 49 if scored else None,
        "ticket_count": ticket_count,
        "repeated_ticket_count": 0,
        "archived_tickets": [{"strategy_id": "fixture", "main_numbers": [1, 2, 3, 4, 5, 6]}],
        "exact_portfolio_probability": (
            None
            if probability is None
            else {
                "numerator": str(probability.numerator),
                "denominator": str(probability.denominator),
            }
        ),
        "any_prize": won,
        "tickets": [],
    }
    canonical = json.dumps(
        json.loads(json.dumps(record, ensure_ascii=False, allow_nan=False)),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    record["settlement_sha256"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return record


@pytest.fixture
def synthetic_settlements(tmp_path: Path) -> Iterator[tuple[Path, dict[tuple[str, int, int], int]]]:
    log_dir = tmp_path / "settlements"
    log_dir.mkdir()
    records = [
        _settlement(
            lottery_type="BIG_LOTTO",
            draw_number="115000001",
            draw_date="2026-01-06",
            ticket_count=1,
            won=True,
            probability=Fraction(1, 4),
        ),
        _settlement(
            lottery_type="BIG_LOTTO",
            draw_number="115000002",
            draw_date="2026-01-09",
            ticket_count=1,
            won=False,
            probability=Fraction(1, 2),
        ),
        _settlement(
            lottery_type="BIG_LOTTO",
            draw_number="115000003",
            draw_date="2026-01-13",
            ticket_count=1,
            won=False,
            probability=Fraction(1, 4),
        ),
        _settlement(
            lottery_type="DAILY_539",
            draw_number="115000001",
            draw_date="2026-01-07",
            ticket_count=2,
            won=True,
            probability=Fraction(1, 5),
        ),
        _settlement(
            lottery_type="POWER_LOTTO",
            # Outside the POWER_LOTTO holdout and deferred windows: the report's
            # draw read refuses reserved draws even when the bound is widened.
            draw_number="115000099",
            draw_date="2026-01-08",
            ticket_count=1,
            won=False,
            probability=Fraction(1, 10),
        ),
        _settlement(
            lottery_type="BIG_LOTTO",
            draw_number="115000004",
            draw_date="2026-01-08",
            ticket_count=2,
            won=None,
            probability=None,
        ),
    ]
    (log_dir / "settlements.jsonl").write_text(
        "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in records),
        encoding="utf-8",
    )
    yield log_dir, {
        ("BIG_LOTTO", 1, 1): 10,
        ("BIG_LOTTO", 1, 2): 6,
        ("BIG_LOTTO", 2, 1): 40,
        ("BIG_LOTTO", 2, 2): 20,
        ("DAILY_539", 2, 1): 20,
        ("DAILY_539", 2, 2): 10,
        ("POWER_LOTTO", 1, 1): 30,
        ("POWER_LOTTO", 1, 2): 15,
    }


def _json_report(
    log_dir: Path, targets: dict[tuple[str, int, int], int]
) -> dict[str, object]:
    records = report.read_settlements(log_dir)
    return report.build_weekly_report(records, targets)


def _row(
    payload: dict[str, object], week: str, lottery_type: str, ticket_count: int
) -> dict[str, object]:
    weeks = cast(list[dict[str, object]], payload["weeks"])
    week_entry = next(item for item in weeks if item["iso_week"] == week)
    rows = cast(list[dict[str, object]], week_entry["rows"])
    return next(
        item
        for item in rows
        if item["lottery_type"] == lottery_type and item["ticket_count"] == ticket_count
    )


def _wide_draw_bound(_lottery: str) -> int:
    return 999_999_999


def test_big_lotto_weekly_rate_gap_and_remaining_match_hand_calculation(
    synthetic_settlements: tuple[Path, dict[tuple[str, int, int], int]],
) -> None:
    log_dir, targets = synthetic_settlements
    payload = _json_report(log_dir, targets)

    row = _row(payload, "2026-W02", "BIG_LOTTO", 1)
    assert row["wins"] == 1
    assert row["settled_periods"] == 2
    assert row["observed_rate"] == 0.5
    assert row["theoretical_probability"] == 0.375
    assert row["gap"] == 0.125
    assert row["remaining_plus_1pp"] == 8
    assert row["remaining_plus_2pp"] == 4


def test_cumulative_remaining_is_updated_for_the_following_week(
    synthetic_settlements: tuple[Path, dict[tuple[str, int, int], int]],
) -> None:
    log_dir, targets = synthetic_settlements
    row = _row(_json_report(log_dir, targets), "2026-W03", "BIG_LOTTO", 1)

    assert row["wins"] == 0
    assert row["settled_periods"] == 1
    assert row["observed_rate"] == 0.0
    assert row["theoretical_probability"] == 0.25
    assert row["gap"] == -0.25
    assert row["cumulative_settled_periods"] == 3
    assert row["remaining_plus_1pp"] == 7
    assert row["remaining_plus_2pp"] == 3


def test_daily_539_weekly_statistics_match_hand_calculation(
    synthetic_settlements: tuple[Path, dict[tuple[str, int, int], int]],
) -> None:
    log_dir, targets = synthetic_settlements
    row = _row(_json_report(log_dir, targets), "2026-W02", "DAILY_539", 2)

    assert row["wins"] == 1
    assert row["settled_periods"] == 1
    assert row["observed_rate"] == 1.0
    assert row["theoretical_probability"] == 0.2
    assert row["gap"] == 0.8
    assert row["remaining_plus_1pp"] == 19
    assert row["remaining_plus_2pp"] == 9


def test_power_lotto_weekly_statistics_match_hand_calculation(
    synthetic_settlements: tuple[Path, dict[tuple[str, int, int], int]],
) -> None:
    log_dir, targets = synthetic_settlements
    row = _row(_json_report(log_dir, targets), "2026-W02", "POWER_LOTTO", 1)

    assert row["wins"] == 0
    assert row["settled_periods"] == 1
    assert row["observed_rate"] == 0.0
    assert row["theoretical_probability"] == 0.1
    assert row["gap"] == -0.1
    assert row["remaining_plus_1pp"] == 29
    assert row["remaining_plus_2pp"] == 14


def test_missing_lottery_and_ticket_count_show_no_data_and_do_not_fail(
    synthetic_settlements: tuple[Path, dict[tuple[str, int, int], int]],
) -> None:
    log_dir, targets = synthetic_settlements
    row = _row(_json_report(log_dir, targets), "2026-W02", "POWER_LOTTO", 2)

    assert row["status"] == "NO_DATA"
    assert row["observed_rate"] is None
    assert row["theoretical_probability"] is None
    assert row["gap"] is None
    assert row["remaining_plus_1pp"] is None
    assert "尚無資料" in report.render_markdown(_json_report(log_dir, targets))


def test_outcome_unavailable_does_not_increment_period_progress(
    synthetic_settlements: tuple[Path, dict[tuple[str, int, int], int]],
) -> None:
    log_dir, targets = synthetic_settlements
    row = _row(_json_report(log_dir, targets), "2026-W02", "BIG_LOTTO", 2)

    assert row["status"] == "OUTCOME_UNAVAILABLE"
    assert row["forecast_records"] == 1
    assert row["outcome_unavailable_periods"] == 1
    assert row["settled_periods"] == 0
    assert row["observed_rate"] is None
    assert row["remaining_plus_1pp"] == 40
    assert row["remaining_plus_2pp"] == 20


def test_json_and_markdown_render_the_same_statistics(
    synthetic_settlements: tuple[Path, dict[tuple[str, int, int], int]],
) -> None:
    log_dir, targets = synthetic_settlements
    payload = _json_report(log_dir, targets)

    json_output = json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False)
    json_payload = json.loads(json_output)
    markdown = report.render_markdown(payload)

    assert _row(json_payload, "2026-W02", "BIG_LOTTO", 1)["gap"] == 0.125
    assert "2026-W02" in markdown
    assert "0.50%" not in markdown
    assert "+12.50 個百分點" in markdown


def test_database_source_is_read_only_and_settles_archived_versions(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    database = tmp_path / "synthetic.db"
    draw_number = "114000100"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE draws (lottery_type TEXT NOT NULL, draw_number TEXT NOT NULL)"
        )
        connection.execute("INSERT INTO draws VALUES (?, ?)", ("BIG_LOTTO", draw_number))
        connection.execute(
            """
            CREATE TABLE research_live_forecast_versions (
                lottery_type TEXT NOT NULL,
                target_draw_number TEXT NOT NULL,
                target_draw_date TEXT NOT NULL,
                forecast_stream_id TEXT NOT NULL,
                version INTEGER NOT NULL,
                committed_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            "INSERT INTO research_live_forecast_versions VALUES (?, ?, ?, ?, ?, ?)",
            ("BIG_LOTTO", draw_number, "2025-01-07", "fixture-stream", 1, "2025-01-07T10:00:00Z"),
        )
        connection.execute(
            "INSERT INTO research_live_forecast_versions VALUES (?, ?, ?, ?, ?, ?)",
            ("BIG_LOTTO", draw_number, "2025-01-07", "fixture-stream", 2, "2025-01-07T12:30:00Z"),
        )
    database_hash = hashlib.sha256(database.read_bytes()).hexdigest()
    settlement = _settlement(
        lottery_type="BIG_LOTTO",
        draw_number=draw_number,
        draw_date="2025-01-07",
        ticket_count=1,
        won=True,
        probability=Fraction(1, 4),
    )

    class SettlementStub:
        def to_dict(self) -> dict[str, object]:
            return settlement

    def settle_stub(
        *,
        forecast_repository: object,
        draw_db: str | Path,
        key: report.ForecastVersionKey,
    ) -> report.LiveForecastSettlement:
        del forecast_repository, draw_db
        assert key.target_draw_number == draw_number
        assert key.version == 1
        return cast(report.LiveForecastSettlement, SettlementStub())

    monkeypatch.setattr(report, "settle_live_forecast_version", settle_stub)
    sample_file = _sample_file(
        tmp_path,
        {("BIG_LOTTO", 1, 1): 10, ("BIG_LOTTO", 1, 2): 6},
    )

    assert report.main(
        [
            "--db",
            str(database),
            "--power-results",
            str(sample_file),
            "--format",
            "json",
        ]
    ) == 0

    payload = json.loads(capsys.readouterr().out)
    row = _row(payload, "2025-W02", "BIG_LOTTO", 1)
    assert row["wins"] == 1
    assert row["settled_periods"] == 1
    assert row["observed_rate"] == 1.0
    assert row["theoretical_probability"] == 0.25
    assert row["remaining_plus_1pp"] == 9

    assert report.main(
        [
            "--db",
            str(database),
            "--power-results",
            str(sample_file),
            "--format",
            "markdown",
        ]
    ) == 0
    markdown = capsys.readouterr().out
    assert "+75.00 個百分點" in markdown
    assert hashlib.sha256(database.read_bytes()).hexdigest() == database_hash


def test_logged_settlements_verify_pre_draw_versions_and_cover_all_lotteries(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    synthetic_settlements: tuple[Path, dict[tuple[str, int, int], int]],
    tmp_path: Path,
) -> None:
    log_dir, _targets = synthetic_settlements
    research_database = tmp_path / "research.db"
    draw_database = tmp_path / "draws.db"
    log_records = [
        json.loads(line)
        for line in (log_dir / "settlements.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    unavailable_big_lotto_record = _settlement(
        lottery_type="BIG_LOTTO",
        draw_number="115000001",
        draw_date="2026-01-06",
        ticket_count=1,
        won=None,
        probability=None,
    )
    log_records.insert(0, unavailable_big_lotto_record)
    (log_dir / "settlements.jsonl").write_text(
        "\n".join(json.dumps(record) for record in log_records) + "\n", encoding="utf-8"
    )
    with sqlite3.connect(research_database) as connection:
        connection.execute(
            """
            CREATE TABLE research_live_forecast_versions (
                lottery_type TEXT NOT NULL,
                target_draw_number TEXT NOT NULL,
                forecast_stream_id TEXT NOT NULL,
                version INTEGER NOT NULL,
                target_draw_date TEXT NOT NULL,
                committed_at TEXT NOT NULL
            )
            """
        )
        for record in log_records:
            key = record["key"]
            connection.execute(
                "INSERT INTO research_live_forecast_versions VALUES (?, ?, ?, ?, ?, ?)",
                (
                    key["lottery_type"],
                    key["target_draw_number"],
                    key["forecast_stream_id"],
                    key["version"],
                    record["target_draw_date"],
                    f"{record['target_draw_date']}T10:00:00Z",
                ),
            )
    with sqlite3.connect(draw_database) as connection:
        connection.execute(
            "CREATE TABLE draws (lottery_type TEXT NOT NULL, draw_number TEXT NOT NULL)"
        )
        connection.executemany(
            "INSERT INTO draws VALUES (?, ?)",
            [
                (record["key"]["lottery_type"], record["key"]["target_draw_number"])
                for record in log_records
            ],
        )
    monkeypatch.setattr(report, "draw_upper_bound", _wide_draw_bound)
    power_file = _sample_file(
        tmp_path,
        {
            ("BIG_LOTTO", 1, 1): 10,
            ("BIG_LOTTO", 1, 2): 6,
            ("DAILY_539", 2, 1): 20,
            ("DAILY_539", 2, 2): 10,
            ("POWER_LOTTO", 1, 1): 30,
            ("POWER_LOTTO", 1, 2): 15,
        },
    )
    database_hashes = {
        path: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in (research_database, draw_database)
    }

    assert report.main(
        [
            "--log-dir",
            str(log_dir),
            "--research-db",
            str(research_database),
            "--draw-db",
            str(draw_database),
            "--power-results",
            str(power_file),
            "--format",
            "json",
        ]
    ) == 0

    payload = json.loads(capsys.readouterr().out)
    daily_row = _row(payload, "2026-W02", "DAILY_539", 2)
    power_row = _row(payload, "2026-W02", "POWER_LOTTO", 1)
    assert (daily_row["observed_rate"], daily_row["theoretical_probability"]) == (1.0, 0.2)
    assert (power_row["observed_rate"], power_row["theoretical_probability"]) == (0.0, 0.1)
    assert {
        path: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in (research_database, draw_database)
    } == database_hashes


def test_logged_settlements_reject_forecasts_committed_after_draw_cutoff(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    log_dir = tmp_path / "settlements"
    log_dir.mkdir()
    record = _settlement(
        lottery_type="BIG_LOTTO",
        draw_number="115000001",
        draw_date="2026-01-06",
        ticket_count=1,
        won=True,
        probability=Fraction(1, 4),
    )
    (log_dir / "settlements.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")
    research_database = tmp_path / "research.db"
    draw_database = tmp_path / "draws.db"
    with sqlite3.connect(research_database) as connection:
        connection.execute(
            """
            CREATE TABLE research_live_forecast_versions (
                lottery_type TEXT NOT NULL,
                target_draw_number TEXT NOT NULL,
                forecast_stream_id TEXT NOT NULL,
                version INTEGER NOT NULL,
                target_draw_date TEXT NOT NULL,
                committed_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            "INSERT INTO research_live_forecast_versions VALUES (?, ?, ?, ?, ?, ?)",
            ("BIG_LOTTO", "115000001", "fixture-stream", 1, "2026-01-06", "2026-01-06T12:00:00Z"),
        )
    with sqlite3.connect(draw_database) as connection:
        connection.execute(
            "CREATE TABLE draws (lottery_type TEXT NOT NULL, draw_number TEXT NOT NULL)"
        )
        connection.execute("INSERT INTO draws VALUES (?, ?)", ("BIG_LOTTO", "115000001"))
    monkeypatch.setattr(report, "draw_upper_bound", _wide_draw_bound)
    power_file = _sample_file(tmp_path, {("BIG_LOTTO", 1, 1): 10, ("BIG_LOTTO", 1, 2): 6})

    assert report.main(
        [
            "--log-dir",
            str(log_dir),
            "--research-db",
            str(research_database),
            "--draw-db",
            str(draw_database),
            "--power-results",
            str(power_file),
            "--format",
            "json",
        ]
    ) == 2

    assert "committed after its draw cutoff" in capsys.readouterr().err


def test_empty_report_lists_missing_combinations_without_error() -> None:
    targets = {("BIG_LOTTO", 1, 1): 10, ("BIG_LOTTO", 1, 2): 6}
    payload = report.build_weekly_report((), targets)
    output = report.render_markdown(payload)

    assert output.count("尚無資料") >= 30
    assert "10 / 10" in output
    assert "6 / 6" in output


def _sample_file(tmp_path: Path, targets: dict[tuple[str, int, int], int]) -> Path:
    rows: dict[str, list[dict[str, object]]] = {lottery: [] for lottery in report.LOTTERIES}
    for (lottery_type, ticket_count, gain_pp), n_exact in targets.items():
        row: dict[str, object] | None = next(
            (item for item in rows[lottery_type] if item["ticket_count"] == ticket_count),
            None,
        )
        if row is None:
            row = {"ticket_count": ticket_count, "gains": []}
            rows[lottery_type].append(row)
        cast(list[dict[str, object]], row["gains"]).append(
            {"gain_pp": gain_pp, "n_exact": n_exact}
        )
    path = tmp_path / "sample.json"
    path.write_text(
        json.dumps({"payload": {"lotteries": rows}}, ensure_ascii=False), encoding="utf-8"
    )
    return path
