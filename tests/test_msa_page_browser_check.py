import importlib.util
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Protocol, cast

subject_path = Path(__file__).resolve().parents[1] / "tools/msa_page_browser_check.py"
subject_spec = importlib.util.spec_from_file_location(
    "msa_page_browser_check_subject", subject_path
)
assert subject_spec is not None and subject_spec.loader is not None
subject = importlib.util.module_from_spec(subject_spec)
sys.modules[subject_spec.name] = subject
subject_spec.loader.exec_module(subject)
app_routes = cast(Callable[[Path], tuple[str, ...]], subject.__dict__["app_routes"])
classify_page = cast(Callable[..., tuple[str, str]], subject.__dict__["classify_page"])
cutoff_for_route = cast(Callable[[str], int], subject.__dict__["_cutoff"])
console_error_location = cast(
    Callable[[str, dict[str, object]], str | None],
    subject.__dict__["_console_error_location"],
)
period_re = cast(re.Pattern[str], subject.__dict__["PERIOD_RE"])
extract_periods = cast(Callable[[str], tuple[int, ...]], subject.__dict__["_extract_periods"])
has_page_error_alert = cast(Callable[[object], bool], subject.__dict__["_has_page_error_alert"])
response_is_not_configured = cast(
    Callable[[object], bool], subject.__dict__["_response_is_not_configured"]
)
finish_request = cast(Callable[[object, float], None], subject.__dict__["_finish_request"])
request_record_type = cast(Callable[..., object], subject.__dict__["RequestRecord"])
page_state_type = cast(Callable[..., object], subject.__dict__["PageState"])
no_visible_rows_reason = cast(
    Callable[[str, object], str], subject.__dict__["_no_visible_rows_reason"]
)


class _RequestRecordLike(Protocol):
    @property
    def seconds(self) -> float: ...


def test_app_routes_extracts_canonical_names_and_aliases(tmp_path: Path) -> None:
    app_source = tmp_path / "App.vue"
    app_source.write_text(
        "function pageFromHash(): Page {\n"
        "  if (route === 'data-operations' || route === 'data-center') return 'data-operations'\n"
        "  return 'data-operations'\n"
        "}\n\nconst next = true\n",
        encoding="utf-8",
    )

    assert app_routes(app_source) == ("data-operations", "data-center")


def test_classify_page_reports_configured_source_without_rows() -> None:
    result, reason = classify_page(
        rows=0,
        source_not_configured=True,
        alert_visible=False,
        console_error=None,
        request_error=("/api/v1/historical-results/runs", 503),
        timed_out=False,
        pending_request=None,
    )

    assert result == "資料來源沒設定"
    assert "/api/v1/historical-results/runs" in reason


def test_classify_page_reports_timeout_before_other_page_states() -> None:
    result, reason = classify_page(
        rows=0,
        source_not_configured=False,
        alert_visible=False,
        console_error=None,
        request_error=None,
        timed_out=True,
        pending_request="/api/v1/ingestion-runs",
    )

    assert result == "太慢"
    assert "/api/v1/ingestion-runs" in reason


def test_classify_page_rejects_errors_even_when_rows_are_present() -> None:
    result, reason = classify_page(
        rows=3,
        source_not_configured=False,
        alert_visible=False,
        console_error="/src/features/history/HistoryPage.vue:88",
        request_error=None,
        timed_out=False,
        pending_request=None,
    )

    assert result == "打不開"
    assert "HistoryPage.vue:88" in reason


def test_classify_page_requires_visible_data_rows() -> None:
    result, reason = classify_page(
        rows=0,
        source_not_configured=False,
        alert_visible=False,
        console_error=None,
        request_error=None,
        timed_out=False,
        pending_request=None,
    )

    assert result == "打不開"
    assert "真實資料列" in reason


def test_no_visible_rows_reason_identifies_successful_request_without_exposing_period_id() -> None:
    request = request_record_type(
        url="http://127.0.0.1:8000/api/v1/t539-historical/runs/T539_EXTEND_115000296_c159da43/success-windows",
        started_at=0.0,
        status=200,
    )
    state = page_state_type(route="t539-strategy-analysis", requests={"1": request})

    reason = no_visible_rows_reason("t539-strategy-analysis", state)

    assert "/api/v1/t539-historical/runs/<period-id>/success-windows HTTP 200" in reason
    assert "115000296" not in reason


def test_no_visible_rows_reason_explains_pages_without_automatic_data_requests() -> None:
    static_reason = no_visible_rows_reason(
        "future-modules", page_state_type(route="future-modules")
    )
    interactive_reason = no_visible_rows_reason(
        "live-zone-split-bets", page_state_type(route="live-zone-split-bets")
    )

    assert "FutureModulesPage.vue" in static_reason
    assert "尚未發出 /api/v1/live-zone-split-bets" in interactive_reason
    assert "Generate" in interactive_reason


def test_classify_page_accepts_clean_visible_data_rows() -> None:
    assert classify_page(
        rows=2,
        source_not_configured=False,
        alert_visible=False,
        console_error=None,
        request_error=None,
        timed_out=False,
        pending_request=None,
    ) == ("正常", "")


def test_console_error_location_ignores_network_log_entries() -> None:
    assert (
        console_error_location(
            "Log.entryAdded",
            {
                "entry": {
                    "level": "error",
                    "source": "network",
                    "url": "http://127.0.0.1:8000/api/v1/historical-results/runs",
                    "lineNumber": 0,
                }
            },
        )
        is None
    )


def test_period_detection_ignores_unlabelled_nine_digit_ids() -> None:
    assert period_re.findall("strategy id 895052122") == []


def test_extract_periods_keeps_draw_tokens_and_ignores_unrelated_ids() -> None:
    assert extract_periods("B649115000011 T539_EXTEND_115000296_c159da43 id 895052122") == (
        115000011,
        115000296,
    )


def test_not_configured_api_error_code_is_recognized() -> None:
    assert response_is_not_configured(
        '{"error_code":"HISTORICAL_RESULTS_NOT_CONFIGURED","message":"not configured"}'
    )
    assert not response_is_not_configured(
        '{"error_code":"SOURCE_UNAVAILABLE","message":"not configured"}'
    )
    assert not response_is_not_configured('{"broken":')


def test_alert_detection_ignores_required_field_validation() -> None:
    assert not has_page_error_alert([{"text": "Date is required.", "className": "field-error"}])
    assert has_page_error_alert([{"text": "Could not load the page.", "className": ""}])
    assert has_page_error_alert([{"text": "Load failed.", "className": "state-panel--error"}])


def test_request_duration_freezes_at_page_close() -> None:
    record = cast(
        _RequestRecordLike,
        request_record_type("http://127.0.0.1/api/rankings", 10.0),
    )
    finish_request(record, 70.0)
    finish_request(record, 180.0)

    assert record.seconds == 60.0


def test_historical_base_data_uses_its_default_t539_cutoff() -> None:
    assert cutoff_for_route("historical-base-data") == 115000102
    assert cutoff_for_route("p638-historical-replay") == 114000065
    assert cutoff_for_route("b649-replay") == 115000011
