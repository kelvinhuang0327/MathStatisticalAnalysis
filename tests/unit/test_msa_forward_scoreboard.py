from __future__ import annotations

import hashlib
import json
import sqlite3
from fractions import Fraction
from pathlib import Path
from typing import cast

import pytest
from tools import msa_forward_scoreboard
from tools.msa_forward_scoreboard import main


def _signed_settlement(
    *,
    lottery_type: str = "BIG_LOTTO",
    draw_number: str,
    strategy_version: str = "v1",
    won: bool | None,
    status: str = "SCORED",
    main_numbers: tuple[int, ...] = (1, 2, 3, 4, 5, 6),
    special_number: int | None = None,
    strategy_parameters: dict[str, object] | None = None,
    strategy_version_hash: str | None = None,
) -> dict[str, object]:
    archived_ticket: dict[str, object] = {
        "ticket_id": f"alpha@{strategy_version}#1",
        "strategy_id": "alpha",
        "strategy_version": strategy_version,
        "position": 1,
        "main_numbers": list(main_numbers),
    }
    if strategy_parameters is not None:
        archived_ticket["strategy_parameters"] = strategy_parameters
    if strategy_version_hash is not None:
        archived_ticket["strategy_version_hash"] = strategy_version_hash
    settled_ticket = dict(archived_ticket)
    if won is not None:
        settled_ticket["any_prize"] = won
    if special_number is not None:
        archived_ticket["special_number"] = special_number
        settled_ticket["special_number"] = special_number
    if won is not None:
        settled_ticket["main_hits"] = 3 if won else 0
        settled_ticket["special_number_hit"] = False
        settled_ticket["prize_tier"] = "TEST" if won else None

    record: dict[str, object] = {
        "key": {
            "lottery_type": lottery_type,
            "target_draw_number": draw_number,
            "forecast_stream_id": "test-stream",
            "version": 1,
        },
        "status": status,
        "target_draw_date": "2030-01-03",
        "run_id": f"run-{draw_number}",
        "provenance_class": "NATIVE_GENERATED",
        "original_execution_provenance_status": "COMPLETE",
        "payload_sha256": "a" * 64,
        "source_payload_sha256": "b" * 64,
        "provenance_envelope_sha256": "c" * 64,
        "execution_source_identity": {"source_commit_oid": "fixture"},
        "forecast_snapshot_sha256": "d" * 64,
        "draw_date": "2030-01-03" if status == "SCORED" else None,
        "winning_main_numbers": [1, 2, 3, 40, 41, 42] if status == "SCORED" else None,
        "winning_special_number": 49 if status == "SCORED" else None,
        "ticket_count": 1,
        "repeated_ticket_count": 0,
        "archived_tickets": [archived_ticket],
        "exact_portfolio_probability": (
            {"numerator": "3629", "denominator": "249711"}
            if status == "SCORED" and lottery_type == "BIG_LOTTO"
            else None
        ),
        "any_prize": won,
        "tickets": [settled_ticket] if status == "SCORED" else [],
    }
    if status == "PROJECTED_NUMBER_MISMATCH":
        record["numbering_basis"] = "SCHEDULE_PROJECTED"
        record["actual_draws"] = [{"draw_number": "115000999", "draw_date": "2030-01-03"}]
        record["mismatch_reason"] = "no official draw has both projected number/date"
    canonical = json.dumps(
        json.loads(json.dumps(record, allow_nan=False)),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    record["settlement_sha256"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return record


def _write_log(path: Path, records: list[dict[str, object]]) -> None:
    path.write_text(
        "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
        encoding="utf-8",
    )


def _run_json(log_dir: Path, capsys: pytest.CaptureFixture[str]) -> dict[str, object]:
    assert main(["--log-dir", str(log_dir), "--format", "json"]) == 0
    return cast(dict[str, object], json.loads(capsys.readouterr().out))


def test_empty_directory_reports_no_settled_records(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    result = _run_json(tmp_path / "empty", capsys)
    assert result["status"] == "NO_SETTLED_RECORDS"
    assert result["evaluated_draws"] == 0
    assert result["groups"] == []
    assert "PASS" not in json.dumps(result)


def test_versions_are_split_and_three_period_values_are_exact(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    log_dir = tmp_path / "settlements"
    log_dir.mkdir()
    records = [
        _signed_settlement(
            draw_number="115000001",
            won=True,
            strategy_parameters={"threshold": 1},
        ),
        _signed_settlement(
            draw_number="115000003",
            won=None,
            status="OUTCOME_UNAVAILABLE",
            strategy_parameters={"threshold": 1},
        ),
        _signed_settlement(
            draw_number="115000004",
            won=True,
            strategy_parameters={"threshold": 2},
        ),
    ]
    _write_log(log_dir / "settlements.jsonl", records)

    result = _run_json(log_dir, capsys)
    groups = cast(list[dict[str, object]], result["groups"])
    assert len(groups) == 2
    v1 = next(group for group in groups if group["missing_draws"] == 1)
    v2 = next(group for group in groups if group["settled_draws"] == 1)
    assert v1["strategy_version_hash"] != v2["strategy_version_hash"]
    assert v1["settled_draws"] == 2
    assert v1["evaluated_draws"] == 1
    assert v1["wins"] == 1
    assert v1["missing_draws"] == 1
    assert v1["observed_rate"] == 1.0
    assert v1["mean_exact_expected_rate"] == float(Fraction(3629, 249711))
    assert v1["predictive_delta"] == float(1 - Fraction(3629, 249711))
    assert v1["shadow_e_value"] is None
    assert v2["evaluated_draws"] == 1
    assert v2["shadow_e_value"] == float(Fraction(3011393, 181450))
    assert result["status"] == "DESCRIPTIVE_ONLY"
    assert "不單獨宣稱顯著" in cast(str, v1["status_note"])


def test_projected_number_mismatch_is_missing_and_never_a_scored_period(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    log_dir = tmp_path / "projected-mismatch"
    log_dir.mkdir()
    _write_log(
        log_dir / "settlements.jsonl",
        [
            _signed_settlement(
                draw_number="115000003", won=None, status="OUTCOME_UNAVAILABLE"
            ),
            _signed_settlement(
                draw_number="115000003", won=None, status="PROJECTED_NUMBER_MISMATCH"
            ),
        ],
    )

    result = _run_json(log_dir, capsys)

    groups = cast(list[dict[str, object]], result["groups"])
    assert len(groups) == 1
    assert groups[0]["settled_draws"] == 1
    assert groups[0]["evaluated_draws"] == 0
    assert groups[0]["wins"] == 0
    assert groups[0]["missing_draws"] == 1
    assert groups[0]["observed_rate"] is None


def test_log_bytes_are_unchanged(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    log_path = log_dir / "settlement.json"
    _write_log(log_path, [_signed_settlement(draw_number="115000001", won=True)])
    before = hashlib.sha256(log_path.read_bytes()).hexdigest()

    result = _run_json(log_dir, capsys)

    after = hashlib.sha256(log_path.read_bytes()).hexdigest()
    assert before == after
    assert result["status"] == "DESCRIPTIVE_ONLY"


def test_recorded_strategy_version_hash_takes_precedence(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    log_dir = tmp_path / "declared-hash"
    log_dir.mkdir()
    expected_hash = "e" * 64
    _write_log(
        log_dir / "settlement.json",
        [
            _signed_settlement(
                draw_number="115000001",
                won=True,
                strategy_version_hash=expected_hash,
            )
        ],
    )

    result = _run_json(log_dir, capsys)

    groups = cast(list[dict[str, object]], result["groups"])
    assert groups[0]["strategy_version_hash"] == expected_hash


def test_db_scan_settles_only_drawn_versions_and_does_not_write(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    database = tmp_path / "synthetic.db"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE draws (lottery_type TEXT NOT NULL, draw_number TEXT NOT NULL)"
        )
        connection.executemany(
            "INSERT INTO draws VALUES (?, ?)",
            [("BIG_LOTTO", "115000001"), ("BIG_LOTTO", "115000002")],
        )
        connection.execute(
            """
            CREATE TABLE research_live_forecast_versions (
                lottery_type TEXT NOT NULL,
                target_draw_number TEXT NOT NULL,
                forecast_stream_id TEXT NOT NULL,
                version INTEGER NOT NULL
            )
            """
        )
        connection.executemany(
            "INSERT INTO research_live_forecast_versions VALUES (?, ?, ?, ?)",
            [
                ("BIG_LOTTO", "115000001", "test-stream", 1),
                ("BIG_LOTTO", "115000003", "test-stream", 2),
            ],
        )
    record = _signed_settlement(draw_number="115000001", won=True)
    seen_targets: list[str] = []

    class SettlementStub:
        def to_dict(self) -> dict[str, object]:
            return record

    def settle_stub(
        *,
        forecast_repository: object,
        draw_db: str | Path,
        key: msa_forward_scoreboard.ForecastVersionKey,
    ) -> msa_forward_scoreboard.LiveForecastSettlement:
        del forecast_repository, draw_db
        seen_targets.append(key.target_draw_number)
        return cast(msa_forward_scoreboard.LiveForecastSettlement, SettlementStub())

    monkeypatch.setattr(msa_forward_scoreboard, "settle_live_forecast_version", settle_stub)
    before = hashlib.sha256(database.read_bytes()).hexdigest()

    assert main(["--db", str(database), "--format", "json"]) == 0

    after = hashlib.sha256(database.read_bytes()).hexdigest()
    result = cast(dict[str, object], json.loads(capsys.readouterr().out))
    assert before == after
    assert seen_targets == ["115000001"]
    assert result["status"] == "DESCRIPTIVE_ONLY"
    assert result["evaluated_draws"] == 1


def test_future_lottery_types_are_accepted_from_settlement_logs(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    log_dir = tmp_path / "future-lotteries"
    log_dir.mkdir()
    records = [
        _signed_settlement(
            lottery_type="DAILY_539",
            draw_number="115000001",
            won=True,
            main_numbers=(1, 2, 3, 4, 5),
        ),
        _signed_settlement(
            lottery_type="POWER_LOTTO",
            draw_number="115000002",
            won=False,
            main_numbers=(1, 2, 3, 4, 5, 6),
            special_number=1,
        ),
    ]
    _write_log(log_dir / "settlements.jsonl", records)

    result = _run_json(log_dir, capsys)
    groups = cast(list[dict[str, object]], result["groups"])
    assert {group["lottery_type"] for group in groups} == {"DAILY_539", "POWER_LOTTO"}
    assert all(group["mean_exact_expected_rate"] is not None for group in groups)


def test_text_output_is_short_for_one_group(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    log_dir = tmp_path / "text"
    log_dir.mkdir()
    _write_log(log_dir / "one.json", [_signed_settlement(draw_number="115000001", won=True)])

    assert main(["--log-dir", str(log_dir), "--format", "text"]) == 0
    output = capsys.readouterr().out
    assert len(output.splitlines()) < 35
    assert "BIG_LOTTO" in output
