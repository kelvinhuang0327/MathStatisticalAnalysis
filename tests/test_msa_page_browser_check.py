import importlib.util
import sys
from collections.abc import Callable
from pathlib import Path
from typing import cast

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


def test_historical_base_data_uses_its_default_t539_cutoff() -> None:
    assert cutoff_for_route("historical-base-data") == 115000102
    assert cutoff_for_route("p638-historical-replay") == 114000065
    assert cutoff_for_route("b649-replay") == 115000011
