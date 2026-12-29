import importlib.util
import re
import subprocess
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


class _PageResultLike(Protocol):
    max_period: int | None
    max_period_element: str | None
    note: str


class _OwnedProcessLike(Protocol):
    def poll(self) -> int | None: ...
    def terminate(self) -> None: ...
    def kill(self) -> None: ...
    def wait(self, timeout: float | None = None) -> int: ...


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
designed_empty_reason = cast(
    Callable[[str, bool], str | None], subject.__dict__.get("_designed_empty_reason")
)
route_document_url = cast(
    Callable[[str, str, str], str], subject.__dict__.get("route_document_url")
)
ordered_routes = cast(
    Callable[[tuple[str, ...], bool], tuple[str, ...]], subject.__dict__.get("ordered_routes")
)
official_local_start_environment = cast(
    Callable[[Path, dict[str, str] | None], dict[str, str]],
    subject.__dict__.get("official_local_start_environment"),
)
result_for_route = cast(
    Callable[..., _PageResultLike], subject.__dict__["_result_for_route"]
)
write_outputs = cast(Callable[[Path, tuple[object, ...]], None], subject.__dict__["_write_outputs"])
redacted_screenshot_html = cast(Callable[[int], str], subject.__dict__["_redacted_screenshot_html"])
page_load_is_busy = cast(
    Callable[[int], bool], subject.__dict__["_page_load_is_busy"]
)
requires_visible_rows = cast(
    Callable[[str], bool], subject.__dict__["_requires_visible_rows"]
)
snapshot_has_content = cast(
    Callable[[object], bool], subject.__dict__["_snapshot_has_content"]
)
page_row_selector = cast(Callable[[], str], subject.__dict__["_page_row_selector"])
should_redact_screenshot = cast(
    Callable[[str, object, bool], bool], subject.__dict__["_should_redact_screenshot"]
)
stop_chrome_process = cast(
    Callable[[_OwnedProcessLike], None], subject.__dict__["_stop_chrome_process"]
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


def test_forward_results_missing_snapshot_prompts_user_for_update_button() -> None:
    result, reason = classify_page(
        rows=0,
        source_not_configured=False,
        alert_visible=True,
        console_error=None,
        request_error=("/api/forward-results/latest", 404),
        timed_out=False,
        pending_request=None,
        user_action_reason="尚無已完成前瞻結果；頁面提供更新指令按鈕",  # noqa: RUF001
    )

    assert result == "需要使用者按鈕"
    assert "更新指令按鈕" in reason


def test_classify_page_reports_expected_empty_routes_without_calling_them_broken() -> None:
    reason = designed_empty_reason("future-modules", False)

    assert reason is not None
    assert classify_page(
        rows=0,
        source_not_configured=False,
        alert_visible=False,
        console_error=None,
        request_error=None,
        timed_out=False,
        pending_request=None,
        designed_empty_reason=reason,
    ) == ("依設計不顯示資料", reason)


def test_each_route_document_url_forces_a_distinct_full_load() -> None:
    first = route_document_url("http://127.0.0.1:5173", "t539-replay", "run-0")
    second = route_document_url("http://127.0.0.1:5173", "future-modules", "run-1")

    assert first.endswith("?msa_page_audit=run-0#/t539-replay")
    assert second.endswith("?msa_page_audit=run-1#/future-modules")
    assert first.split("#", maxsplit=1)[0] != second.split("#", maxsplit=1)[0]


def test_route_batch_can_run_in_reverse_order() -> None:
    routes = ("data-operations", "history", "ranking-matrix")

    assert ordered_routes(routes, False) == routes
    assert ordered_routes(routes, True) == tuple(reversed(routes))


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


def test_extract_periods_uses_only_visibly_labelled_period_values() -> None:
    assert extract_periods(
        "期號：115000011，第 115000102 期，Draw ID: 114000065; "  # noqa: RUF001
        "T539_EXTEND_115000296_c159da43 id 895052122"
    ) == (114000065, 115000011, 115000102)
    assert extract_periods("T539_EXTEND_115000296_c159da43 id 895052122") == ()


def test_page_output_redacts_period_and_content_after_the_cutoff(tmp_path: Path) -> None:
    snapshot = subject.PageSnapshot(
        data_rows=1,
        source_not_configured=False,
        alert_visible=False,
        loading_visible=False,
        max_period=115000012,
        max_period_element="td.period",
        cutoff_notice_visible=False,
    )
    result = result_for_route(
        "b649-current-forecast",
        page_state_type(route="b649-current-forecast"),
        snapshot,
        False,
        None,
        0.25,
        str(tmp_path / "page.png"),
    )

    assert result.max_period is None
    assert result.max_period_element is None
    assert "115000012" not in result.note
    write_outputs(tmp_path, (result,))
    output = (tmp_path / "pages.csv").read_text(encoding="utf-8-sig")
    assert "115000012" not in output
    assert "期號與內容已遮蔽" in output


def test_redacted_screenshot_summary_contains_no_post_cutoff_period() -> None:
    markup = redacted_screenshot_html(4)

    assert "4 筆資料列" in markup
    assert "期號、開獎號碼與命中資料已遮蔽" in markup
    assert "115000012" not in markup


def test_page_wait_ignores_pending_non_api_requests() -> None:
    assert page_load_is_busy(0) is False
    assert page_load_is_busy(1) is True


def test_prediction_pages_wait_for_visible_rows_after_api_completion() -> None:
    assert requires_visible_rows("b649-current-forecast") is True
    assert requires_visible_rows("strategy-forecast-research") is True
    assert requires_visible_rows("data-operations") is False


def test_page_wait_does_not_accept_the_blank_document_before_spa_render() -> None:
    blank = subject.PageSnapshot(0, False, False, True, None, None, False)
    rendered = subject.PageSnapshot(
        0, False, False, False, None, None, False, debug_body_text_length=12
    )

    assert snapshot_has_content(blank) is False
    assert snapshot_has_content(rendered) is True


def test_snapshot_row_selector_covers_tables_and_forecast_tickets() -> None:
    selector = page_row_selector()

    assert "table tr" in selector
    assert ".b649-current-forecast__ticket" in selector
    assert ".data-row" in selector


def test_saved_screenshots_are_redacted_when_period_detection_is_incomplete() -> None:
    snapshot = subject.PageSnapshot(
        data_rows=0,
        source_not_configured=False,
        alert_visible=False,
        loading_visible=True,
        max_period=None,
        max_period_element=None,
        cutoff_notice_visible=False,
    )

    assert should_redact_screenshot("b649-current-forecast", snapshot, True) is True
    assert should_redact_screenshot("data-operations", snapshot, False) is True


def test_chrome_cleanup_kills_only_its_child_after_terminate_timeout() -> None:
    class FakeProcess:
        def __init__(self) -> None:
            self.returncode: int | None = None
            self.events: list[str] = []
            self.waits = 0

        def poll(self) -> int | None:
            return self.returncode

        def terminate(self) -> None:
            self.events.append("terminate")

        def kill(self) -> None:
            self.events.append("kill")

        def wait(self, timeout: float | None = None) -> int:
            self.waits += 1
            if self.waits == 1:
                raise subprocess.TimeoutExpired(
                    "owned-chrome", timeout if timeout is not None else 0.0
                )
            self.returncode = -9
            self.events.append("reaped")
            return self.returncode

    process = FakeProcess()

    stop_chrome_process(process)

    assert process.events == ["terminate", "kill", "reaped"]
    assert process.waits == 2


def test_official_local_start_uses_default_b649_scheduler_health_path(tmp_path: Path) -> None:
    repository_root = tmp_path / "workspace" / "MathStatisticalAnalysis"

    environment = official_local_start_environment(repository_root, {})

    assert environment["LOTTOLAB_B649_GOALC_HEALTH_PATH"] == str(
        tmp_path
        / "workspace"
        / ".task-data"
        / "B649_OPERATIONAL_PREDICTION_LOOP_R1"
        / "scheduler"
        / "health.json"
    )


def test_official_local_start_preserves_an_explicit_scheduler_health_path(tmp_path: Path) -> None:
    configured = str(tmp_path / "owner-health.json")

    environment = official_local_start_environment(
        tmp_path / "workspace" / "MathStatisticalAnalysis",
        {"LOTTOLAB_B649_GOALC_HEALTH_PATH": configured},
    )

    assert environment["LOTTOLAB_B649_GOALC_HEALTH_PATH"] == configured


def test_official_local_start_uses_task_checkout_pythonpath(tmp_path: Path) -> None:
    repository_root = tmp_path / "workspace" / "MathStatisticalAnalysis"

    environment = official_local_start_environment(
        repository_root,
        {"PYTHONPATH": "/task/worktree/src"},
    )

    assert environment["PYTHONPATH"] == str(repository_root / "src")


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
