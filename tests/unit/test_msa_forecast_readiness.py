# ruff: noqa: RUF001 -- Traditional Chinese expectations use full-width punctuation.

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from tools.msa_forecast_readiness import (
    CONSENSUS_METHOD,
    EXPECTED_STREAM_IDS,
    PORTFOLIO_METHOD,
    assess_readiness,
    collect_snapshot,
    format_text,
)

NOW = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
SCHEDULED = datetime(2026, 12, 25, 12, 30, tzinfo=UTC)
DRAW_NUMBER = "115000117"
DRAW_DATE = "2026-12-25"


def _write_json(path: Path, payload: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _prediction(stream_id: str, created_at: datetime = NOW - timedelta(hours=1)) -> dict[str, Any]:
    return {
        "lottery_type": "BIG_LOTTO",
        "draw_number": DRAW_NUMBER,
        "draw_date": DRAW_DATE,
        "strategy_id": stream_id,
        "prediction_temporal_class": "PRE_DRAW",
        "availability": "AVAILABLE",
        "prediction_created_at": created_at.isoformat(),
        "scheduled_at": SCHEDULED.isoformat(),
        "tickets": [{}],
    }


def _write_complete_tree(root: Path) -> None:
    health: dict[str, object] = {
        "current_status": "PREDRAW_READY",
        "current_target": {
            "draw_number": DRAW_NUMBER,
            "draw_date": DRAW_DATE,
            "lottery_type": "BIG_LOTTO",
            "scheduled_at": SCHEDULED.isoformat(),
        },
        "finished_at": NOW.isoformat(),
        "stale_after_seconds": 900,
        "consecutive_failures": 0,
        "last_success_at": NOW.isoformat(),
        "announcement": {"status": "REFRESHED"},
        "warnings": [],
    }
    _write_json(root / "scheduler" / "health.json", health)
    for stream_id in EXPECTED_STREAM_IDS:
        _write_json(
            root / "predictions" / DRAW_NUMBER / stream_id / "prediction.json",
            _prediction(stream_id),
        )
    consensus = {
        "target_draw": {"draw_number": DRAW_NUMBER, "draw_date": DRAW_DATE},
        "created_at": (NOW - timedelta(minutes=30)).isoformat(),
        "scheduled_at": SCHEDULED.isoformat(),
        "target_result_used": False,
        "pre_outcome_temporal_integrity": "PASS",
    }
    _write_json(
        root
        / "forecasts"
        / DRAW_NUMBER
        / CONSENSUS_METHOD
        / "1.0.0"
        / "final_forecast_payload.json",
        consensus,
    )
    portfolio = {
        "target_draw": {"draw_number": DRAW_NUMBER, "draw_date": DRAW_DATE},
        "scheduled_at": SCHEDULED.isoformat(),
        "target_result_used": False,
        "outcome_used": "NO",
        "portfolio_status": "COMPLETE",
        "k5_status": "COMPLETE",
        "k10_status": "COMPLETE",
        "k20_status": "COMPLETE",
    }
    portfolio_path = (
        root
        / "forecasts"
        / DRAW_NUMBER
        / PORTFOLIO_METHOD
        / "5.0.0"
        / "final_portfolio_payload.json"
    )
    _write_json(portfolio_path, portfolio)
    fixed_mtime = (NOW - timedelta(minutes=20)).timestamp()
    os.utime(portfolio_path, (fixed_mtime, fixed_mtime))


def _evaluate(root: Path):
    return assess_readiness(collect_snapshot(root, NOW))


def test_complete_on_time_files_return_zero(tmp_path: Path) -> None:
    _write_complete_tree(tmp_path)

    result = _evaluate(tmp_path)

    assert result.exit_code == 0
    assert len(result.ready_streams) == 11
    assert result.missing_streams == ()
    assert result.consensus_complete is True
    assert result.portfolio_complete is True
    assert "檔案修改時間佐證" in format_text(result)


def test_missing_one_stream_returns_one_even_when_health_says_ready(tmp_path: Path) -> None:
    _write_complete_tree(tmp_path)
    missing = tmp_path / "predictions" / DRAW_NUMBER / EXPECTED_STREAM_IDS[-1] / "prediction.json"
    missing.unlink()

    result = _evaluate(tmp_path)

    assert result.exit_code == 1
    assert result.missing_streams == (EXPECTED_STREAM_IDS[-1],)


def test_foreign_twelfth_stream_returns_one(tmp_path: Path) -> None:
    _write_complete_tree(tmp_path)
    foreign_id = "legacy_biglotto__unexpected_stream"
    _write_json(
        tmp_path / "predictions" / DRAW_NUMBER / foreign_id / "prediction.json",
        _prediction(foreign_id),
    )

    result = _evaluate(tmp_path)

    assert result.exit_code == 1
    assert result.foreign_files == (foreign_id,)


def test_prediction_created_after_draw_time_returns_one(tmp_path: Path) -> None:
    _write_complete_tree(tmp_path)
    late_path = tmp_path / "predictions" / DRAW_NUMBER / EXPECTED_STREAM_IDS[0] / "prediction.json"
    _write_json(
        late_path,
        _prediction(EXPECTED_STREAM_IDS[0], SCHEDULED + timedelta(seconds=1)),
    )

    result = _evaluate(tmp_path)

    assert result.exit_code == 1
    assert EXPECTED_STREAM_IDS[0] in result.missing_streams


def test_bad_health_json_is_unjudgeable(tmp_path: Path) -> None:
    _write_complete_tree(tmp_path)
    (tmp_path / "scheduler" / "health.json").write_text("{bad", encoding="utf-8")

    result = _evaluate(tmp_path)

    assert result.exit_code == 2


def test_scheduler_error_without_target_is_actionable_exit_one(tmp_path: Path) -> None:
    _write_complete_tree(tmp_path)
    health_path = tmp_path / "scheduler" / "health.json"
    health = json.loads(health_path.read_text(encoding="utf-8"))
    health["current_status"] = "ERROR"
    health["current_target"] = None
    health["next_target"] = None
    health["consecutive_failures"] = 1
    _write_json(health_path, health)

    result = _evaluate(tmp_path)

    assert result.exit_code == 1


def test_health_ready_does_not_override_incomplete_artifact(tmp_path: Path) -> None:
    _write_complete_tree(tmp_path)
    portfolio_path = (
        tmp_path
        / "forecasts"
        / DRAW_NUMBER
        / PORTFOLIO_METHOD
        / "5.0.0"
        / "final_portfolio_payload.json"
    )
    payload = json.loads(portfolio_path.read_text(encoding="utf-8"))
    payload["k10_status"] = "PENDING"
    _write_json(portfolio_path, payload)
    fixed_mtime = (NOW - timedelta(minutes=20)).timestamp()
    os.utime(portfolio_path, (fixed_mtime, fixed_mtime))

    result = _evaluate(tmp_path)

    assert result.exit_code == 1
    assert result.portfolio_complete is False


def test_missing_operation_folder_is_unjudgeable(tmp_path: Path) -> None:
    result = _evaluate(tmp_path / "absent")

    assert result.exit_code == 2


def test_invalid_target_identity_is_unjudgeable(tmp_path: Path) -> None:
    _write_complete_tree(tmp_path)
    health_path = tmp_path / "scheduler" / "health.json"
    health = json.loads(health_path.read_text(encoding="utf-8"))
    current_target = health["current_target"]
    assert isinstance(current_target, dict)
    current_target["draw_number"] = "../../outside"
    _write_json(health_path, health)

    result = _evaluate(tmp_path)

    assert result.exit_code == 2


def test_stale_health_with_complete_pre_draw_files_is_only_a_notice(tmp_path: Path) -> None:
    _write_complete_tree(tmp_path)
    health_path = tmp_path / "scheduler" / "health.json"
    health = json.loads(health_path.read_text(encoding="utf-8"))
    health["finished_at"] = (NOW - timedelta(hours=2)).isoformat()
    _write_json(health_path, health)

    result = _evaluate(tmp_path)

    assert result.exit_code == 0
    assert result.stale is True


def test_text_output_has_at_most_ten_lines(tmp_path: Path) -> None:
    _write_complete_tree(tmp_path)

    result = _evaluate(tmp_path)

    assert len(format_text(result).splitlines()) <= 10


@pytest.mark.parametrize(
    ("diagnostic", "expected"),
    [
        ("certificate verify failed: Fortinet issuer", "憑證被換掉／簽發者異常"),
        ("official schedule is unavailable", "其他（本機記錄未保留憑證細節）"),
    ],
)
def test_schedule_failure_cause_is_classified(diagnostic: str, expected: str) -> None:
    from tools.msa_forecast_readiness import classify_schedule_failure

    assert classify_schedule_failure("SYNC_WARNING_DB_FALLBACK", (diagnostic,)) == expected
