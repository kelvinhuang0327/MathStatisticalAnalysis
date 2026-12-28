from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from tools import msa_page_source_check as source_check


class _Response:
    def __init__(self, status: int, payload: object) -> None:
        self.status = status
        self._raw = json.dumps(payload).encode("utf-8")

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self, size: int = -1) -> bytes:
        return self._raw if size < 0 else self._raw[:size]


class _Opener:
    def __init__(self, response: _Response | None = None, error: Exception | None = None) -> None:
        self.response = response
        self.error = error
        self.request_method: str | None = None
        self.timeout: float | None = None

    def open(self, request: Any, timeout: float) -> _Response:
        self.request_method = request.get_method()
        self.timeout = timeout
        if self.error is not None:
            raise self.error
        assert self.response is not None
        return self.response

def _probe(
    monkeypatch: pytest.MonkeyPatch,
    *,
    status: int | None = None,
    payload: object = None,
    error: Exception | None = None,
) -> tuple[source_check.ProbeResult, _Opener]:
    response = _Response(status, payload) if status is not None else None
    opener = _Opener(response=response, error=error)

    def build_test_opener(*_handlers: object) -> _Opener:
        return opener

    monkeypatch.setattr(
        source_check,
        "build_opener",
        build_test_opener,
    )
    result = source_check.probe_endpoint("http://127.0.0.1:8000", "/api/check", 0.2)
    return result, opener


def test_probe_reports_data_and_uses_get_with_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    result, opener = _probe(monkeypatch, status=200, payload={"items": [{"id": "one"}]})

    assert result.state == "AVAILABLE"
    assert result.data_count == 1
    assert source_check.classify_page((result,)) == "有資料"
    assert opener.request_method == "GET"
    assert opener.timeout == 0.2


def test_probe_reports_not_configured_without_counting_error_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, _ = _probe(
        monkeypatch,
        status=503,
        payload={"error_code": "HISTORICAL_RESULTS_NOT_CONFIGURED", "message": "not configured"},
    )

    assert result.state == "NOT_CONFIGURED"
    assert result.data_count == 0
    assert source_check.classify_page((result,)) == "完全沒有來源"


def test_probe_reports_timeout_separately_from_empty_data(monkeypatch: pytest.MonkeyPatch) -> None:
    result, _ = _probe(monkeypatch, error=TimeoutError("timed out"))

    assert result.state == "TIMEOUT"
    assert result.http_status == "TIMEOUT"
    assert result.data_count is None
    assert source_check.classify_page((result,)) == "逾時"


def test_probe_reports_server_error_without_treating_error_body_as_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, _ = _probe(monkeypatch, status=500, payload={"detail": "unavailable"})

    assert result.state == "SERVER_ERROR"
    assert result.http_status == "500"
    assert result.data_count is None
    assert source_check.classify_page((result,)) == "伺服器錯誤"


def test_probe_uses_the_b649_summary_source_report_count(monkeypatch: pytest.MonkeyPatch) -> None:
    result, _ = _probe(
        monkeypatch,
        status=200,
        payload={"records_available": True, "source_report_count": 7},
    )
    assert result.data_count == 7

    result, _ = _probe(
        monkeypatch,
        status=200,
        payload={"records_available": False, "source_report_count": None},
    )
    assert result.data_count == 0


def test_csv_covers_all_routes_and_has_no_empty_fields(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    def fake_probe(_base: str, endpoint: str, _timeout: float) -> source_check.ProbeResult:
        configured = endpoint != source_check.HISTORICAL_RUNS
        return source_check.ProbeResult(
            endpoint=endpoint,
            http_status="200" if configured else "503",
            data_count=1 if configured else 0,
            seconds=0.01,
            state="AVAILABLE" if configured else "NOT_CONFIGURED",
        )

    monkeypatch.setattr(source_check, "probe_endpoint", fake_probe)
    output = tmp_path / "pages.csv"
    source_check.write_pages_csv(output, "http://127.0.0.1:8000", 1.0)

    with output.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(source_check.csv.DictReader(handle))
    assert tuple(row["route_name"] for row in rows) == source_check.ROUTE_NAMES
    assert len(rows) == 29
    fields = ("page", "endpoint", "http_status", "data_count", "seconds", "判定")
    assert all(all(row[field] for field in fields) for row in rows)
    missing_page = next(row for row in rows if row["route_name"] == "historical-success-windows")
    assert missing_page["判定"] == "完全沒有來源"
