from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import cast

import pytest
from tools import msa_loop_forward_export as exporter


def _prediction(**overrides: object) -> dict[str, object]:
    return {
        "strategy_id": "stream-a",
        "strategy_version": "1",
        "prediction_created_at": "2026-12-11T19:59:59+08:00",
        "draw_date": "2026-12-11",
        "prediction_temporal_class": "PRE_DRAW",
        "tickets": [{"predicted_numbers": [1, 2, 3, 4, 5, 6]}],
        **overrides,
    }


def _setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    loop = tmp_path / "loop"
    (loop / "predictions").mkdir(parents=True)
    (loop / "config.json").write_text("{}", encoding="utf-8")
    boundaries = tmp_path / "holdout_boundaries.json"
    boundaries.write_text(
        json.dumps({"BIG_LOTTO": {"holdout_draw_ids": ["115000012"],
                                  "deferred_selection_draw_ids": ["115000112"]}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(exporter, "_BOUNDARY_FILE", boundaries)
    db = tmp_path / "unused.db"
    db.touch()
    return loop, db, tmp_path / "output"


def _write_prediction(loop: Path, number: str, filename: str, value: object) -> None:
    folder = loop / "predictions" / number / "stream-a"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / filename).write_text(json.dumps(value), encoding="utf-8")


def test_reserved_and_deferred_periods_never_reach_draw_query(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop, db, output = _setup(tmp_path, monkeypatch)
    (loop / "predictions" / "115000012").mkdir()
    (loop / "predictions" / "115000112").mkdir()
    def fail_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        raise AssertionError("reserved-only periods must not open the draw database")

    monkeypatch.setattr(exporter.sqlite3, "connect", fail_connect)
    manifest = exporter.export(loop, db, output, "115000012")
    assert manifest["reserved_excluded_without_draw_read"] == ["115000012", "115000112"]


@pytest.mark.parametrize(
    ("kind", "expected_reason", "scored"),
    [
        ("late", "20:00", 0),
        ("missing-time", "預測時間", 0),
        ("duplicate-ticket", "重複", 0),
        ("two-valid", "earliest selected", 1),
        ("no-draw", "沒有開獎資料", 0),
        ("no-prediction", "整期缺預測", 0),
    ],
)
def test_full_export_exclusion_and_missing_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, expected_reason: str, scored: int
) -> None:
    loop, db, output = _setup(tmp_path, monkeypatch)
    number = "115000113"
    draw = {"draw_date": "2026-12-11", "main": [1, 2, 3, 4, 5, 7], "special": 8}

    def load_draws(database: Path, allowed: set[str]) -> dict[str, dict[str, object]]:
        return cast(dict[str, dict[str, object]], {number: draw}) if kind != "no-draw" else {}

    monkeypatch.setattr(
        exporter,
        "_load_draws",
        load_draws,
    )
    if kind != "no-prediction":
        pred = _prediction()
        if kind == "late":
            pred["prediction_created_at"] = "2026-12-11T20:00:01+08:00"
        elif kind == "missing-time":
            del pred["prediction_created_at"]
        elif kind == "duplicate-ticket":
            pred["tickets"] = [
                {"predicted_numbers": [1, 2, 3, 4, 5, 6]},
                {"predicted_numbers": [1, 2, 3, 4, 5, 6]},
            ]
        _write_prediction(loop, number, "first.json", pred)
        if kind == "two-valid":
            later = _prediction(prediction_created_at="2026-12-11T19:58:00+08:00")
            later["tickets"] = [{"predicted_numbers": [7, 8, 9, 10, 11, 12]}]
            _write_prediction(loop, number, "second.json", later)
    else:
        (loop / "predictions" / number).mkdir()
    manifest = exporter.export(loop, db, output, number)
    records = (output / "records" / "forecasts.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(records) == scored
    serialized_manifest = json.dumps(manifest, ensure_ascii=False)
    assert expected_reason in serialized_manifest
    if kind == "two-valid":
        record = cast(dict[str, object], json.loads(records[0]))
        assert record["draw_date"] == "2026-12-11"
        archived = cast(list[dict[str, object]], record["archived_tickets"])
        assert archived[0]["main_numbers"] == [7, 8, 9, 10, 11, 12]
        assert "earliest selected" in serialized_manifest
