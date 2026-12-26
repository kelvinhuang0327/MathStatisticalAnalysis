# ruff: noqa: RUF001
# pyright: reportUnknownVariableType=false, reportUnknownMemberType=false

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

from fastapi import FastAPI
from fastapi.testclient import TestClient

from lottolab.interfaces.api.forward_results import create_forward_results_router


def _document(
    *,
    generated_at: datetime | None = None,
    immediate_error: str | None = None,
) -> dict[str, object]:
    timestamp = generated_at or datetime(2026, 12, 26, 10, 0, tzinfo=UTC)
    return {
        "schema_version": 1,
        "generated_at": timestamp.isoformat(),
        "run_mode": "preview",
        "disclaimer": "只供追蹤，不能據此宣稱策略有效",
        "draw_through": {"BIG_LOTTO": "115000010"},
        "sources": [
            {
                "source_id": "weekly_registration",
                "title": "每週登記",
                "columns": ["彩種", "成功期數", "評估期數"],
                "rows": [["BIG_LOTTO", "1", "3"]],
                "error": None,
                "notes": [],
            },
            {
                "source_id": "immediate_schedule",
                "title": "即時預測排程",
                "columns": ["彩種", "成功期數", "評估期數"],
                "rows": [] if immediate_error else [["BIG_LOTTO", "2", "4"]],
                "error": immediate_error,
                "notes": [],
            },
            {
                "source_id": "frozen_candidates",
                "title": "7 個凍結候選",
                "columns": ["彩種", "成功期數", "評估期數"],
                "rows": [["DAILY_539", "0", "5"]],
                "error": None,
                "notes": [],
            },
        ],
    }


def _client(output_root: Path) -> TestClient:
    app = FastAPI()
    app.include_router(create_forward_results_router(lambda: output_root))
    return TestClient(app)


def _write_result(output_root: Path, run_name: str, document: object) -> Path:
    run_root = output_root / run_name
    run_root.mkdir(parents=True)
    result_path = run_root / "forward-results.json"
    result_path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    return result_path


def test_missing_and_incomplete_runs_return_404(tmp_path: Path) -> None:
    output_root = tmp_path / "weekly"
    (output_root / "run-20261226T110000-1-000001").mkdir(parents=True)
    (output_root / "run-20261226T110000-1-000001" / ".forward-results-pending.tmp").write_text(
        "{}", encoding="utf-8"
    )

    response = _client(output_root).get("/api/forward-results/latest")

    assert response.status_code == 404
    assert response.json()["error_code"] == "FORWARD_RESULTS_NOT_FOUND"


def test_corrupt_latest_published_result_does_not_fall_back(tmp_path: Path) -> None:
    output_root = tmp_path / "weekly"
    _write_result(output_root, "run-20261226T100000-1-000001", _document())
    newest = _write_result(output_root, "run-20261226T110000-1-000002", {"broken": True})
    newest.write_text("{broken", encoding="utf-8")

    response = _client(output_root).get("/api/forward-results/latest")

    assert response.status_code == 500
    assert response.json()["error_code"] == "FORWARD_RESULTS_INVALID"
    assert str(output_root) not in response.text
    assert '"rows"' not in response.text


def test_incomplete_newer_run_is_ignored_and_latest_source_failure_is_explicit(
    tmp_path: Path,
) -> None:
    output_root = tmp_path / "weekly"
    _write_result(
        output_root,
        "run-20261226T100000-1-000001",
        _document(immediate_error="即時匯出失敗；[本機路徑隱去]"),
    )
    (output_root / "run-20261226T110000-1-000002").mkdir()

    response = _client(output_root).get("/api/forward-results/latest")

    assert response.status_code == 200
    payload = cast(dict[str, object], response.json())
    sources = cast(list[dict[str, object]], payload["sources"])
    assert sources[1]["error"] == "即時匯出失敗；[本機路徑隱去]"
    assert sources[1]["rows"] == []
    assert "BIG_LOTTO" not in json.dumps(sources[1], ensure_ascii=False)
    assert str(output_root) not in response.text


def test_nine_day_old_result_is_returned_for_the_page_to_mark_stale(tmp_path: Path) -> None:
    output_root = tmp_path / "weekly"
    generated_at = datetime.now(UTC) - timedelta(days=9)
    _write_result(
        output_root,
        "run-20261226T100000-1-000001",
        _document(generated_at=generated_at),
    )

    response = _client(output_root).get("/api/forward-results/latest")

    assert response.status_code == 200
    payload = cast(dict[str, object], response.json())
    assert payload["generated_at"] == generated_at.isoformat().replace("+00:00", "Z")
