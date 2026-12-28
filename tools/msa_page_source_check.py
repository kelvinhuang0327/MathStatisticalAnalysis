#!/usr/bin/env python3
"""Probe page data sources with bounded, read-only GET requests."""

from __future__ import annotations

import argparse
import csv
import json
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

MAX_RESPONSE_BYTES = 4 * 1024 * 1024
DEFAULT_TIMEOUT_SECONDS = 30.0
ROUTE_NAMES = (
    "data-operations",
    "data-center",
    "history",
    "draw-history",
    "best-replay",
    "replay-overview",
    "all-strategy-replay",
    "strategy-intelligence",
    "strategies",
    "strategy-evidence",
    "historical-success-windows",
    "b649-replay",
    "b649-current-forecast",
    "forward-results",
    "strategy-forecast-research",
    "b649-multi-ticket-records",
    "b649-owner-ranking",
    "p638-replay",
    "p638-historical-replay",
    "p638-strategy-analysis",
    "t539-replay",
    "t539-strategy-analysis",
    "future-modules",
    "historical-base-data",
    "live-zone-split-bets",
    "replay-history",
    "ranking-matrix",
    "strategy-ranking",
    "ranking-matrix-results",
)


@dataclass(frozen=True, slots=True)
class PageProbe:
    route_name: str
    page: str
    endpoints: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ProbeResult:
    endpoint: str
    http_status: str
    data_count: int | None
    seconds: float
    state: str


INGESTION_RUNS = "/api/v1/ingestion-runs?page=1&page_size=1"
DRAW_HISTORY_AT_CUTOFF = (
    "/api/v1/draws?lottery_type=BIG_LOTTO&page=1&page_size=1&draw_number=115000011"
)
HISTORICAL_RUNS = "/api/v1/historical-results/runs?limit=1&offset=0"
P638_RUNS = "/api/v1/p638-historical/runs?limit=1&offset=0"
T539_RUNS = "/api/v1/t539-historical/runs?limit=1&offset=0"
B649_RECORDS_SUMMARY = "/api/v1/b649-multi-ticket-records/summary"
B649_RESEARCH_SUMMARY = "/api/v1/b649-research-backtests/summary"
B649_CURRENT_FORECAST = "/api/b649/canonical-forecast/current"
REPLAY_BACKFILL_RUNS = "/api/v1/replay-backfill/runs?lottery_type=BIG_LOTTO&limit=1"
SEALED_084_STATUS = "/api/v1/b649/sealed-084-replays/status"
STRATEGY_OVERVIEW = "/api/v1/strategy-overview"
STRATEGIES = "/api/v1/strategies"
STRATEGY_EVIDENCE = "/api/v1/strategy-evidence"


_PAGE_ENDPOINTS: dict[str, tuple[str, ...]] = {
    "data-operations": (INGESTION_RUNS,),
    "data-center": (INGESTION_RUNS,),
    "history": (DRAW_HISTORY_AT_CUTOFF, HISTORICAL_RUNS),
    "draw-history": (DRAW_HISTORY_AT_CUTOFF, HISTORICAL_RUNS),
    "best-replay": (P638_RUNS, T539_RUNS, B649_RECORDS_SUMMARY),
    "replay-overview": (P638_RUNS, T539_RUNS, B649_RECORDS_SUMMARY),
    "all-strategy-replay": (P638_RUNS, T539_RUNS, B649_RECORDS_SUMMARY),
    "strategy-intelligence": (STRATEGY_OVERVIEW,),
    "strategies": (STRATEGIES,),
    "strategy-evidence": (STRATEGY_EVIDENCE,),
    "historical-success-windows": (HISTORICAL_RUNS,),
    "b649-replay": (B649_RECORDS_SUMMARY,),
    "b649-current-forecast": (B649_CURRENT_FORECAST,),
    "forward-results": ("/api/forward-results/latest",),
    "strategy-forecast-research": (
        B649_CURRENT_FORECAST,
        B649_RECORDS_SUMMARY,
        B649_RESEARCH_SUMMARY,
    ),
    "b649-multi-ticket-records": (B649_RECORDS_SUMMARY,),
    "b649-owner-ranking": (B649_RECORDS_SUMMARY,),
    "p638-replay": (P638_RUNS,),
    "p638-historical-replay": (P638_RUNS,),
    "p638-strategy-analysis": (P638_RUNS,),
    "t539-replay": (T539_RUNS,),
    "t539-strategy-analysis": (T539_RUNS,),
    "future-modules": (STRATEGY_OVERVIEW,),
    "historical-base-data": (P638_RUNS, T539_RUNS),
    "live-zone-split-bets": (STRATEGIES,),
    "replay-history": (HISTORICAL_RUNS, REPLAY_BACKFILL_RUNS),
    "ranking-matrix": (P638_RUNS, T539_RUNS, SEALED_084_STATUS),
    "strategy-ranking": (P638_RUNS, T539_RUNS, SEALED_084_STATUS),
    "ranking-matrix-results": (P638_RUNS, T539_RUNS, SEALED_084_STATUS),
}

_PAGE_LABELS = {
    "data-operations": "資料作業",
    "data-center": "資料作業",
    "history": "開獎歷史",
    "draw-history": "開獎歷史",
    "best-replay": "最佳回放",
    "replay-overview": "回放總覽",
    "all-strategy-replay": "回放總覽",
    "strategy-intelligence": "策略智庫",
    "strategies": "策略型錄",
    "strategy-evidence": "策略證據",
    "historical-success-windows": "歷史成功視窗",
    "b649-replay": "B649 歷史回放",
    "b649-current-forecast": "B649 目前預測",
    "forward-results": "前瞻成績",
    "strategy-forecast-research": "預測研究",
    "b649-multi-ticket-records": "B649 多注紀錄",
    "b649-owner-ranking": "B649 盤主排行",
    "p638-replay": "P638 歷史回放",
    "p638-historical-replay": "P638 歷史重播",
    "p638-strategy-analysis": "P638 策略分析",
    "t539-replay": "T539 歷史回放",
    "t539-strategy-analysis": "T539 策略分析",
    "future-modules": "研究模組",
    "historical-base-data": "歷史開獎資料",
    "live-zone-split-bets": "區域拆分投注",
    "replay-history": "回放紀錄",
    "ranking-matrix": "排行",
    "strategy-ranking": "排行",
    "ranking-matrix-results": "排行",
}

PAGE_PROBES = tuple(
    PageProbe(route_name, _PAGE_LABELS[route_name], _PAGE_ENDPOINTS[route_name])
    for route_name in ROUTE_NAMES
)


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(
        self,
        req: Request,
        fp: object,
        code: int,
        msg: str,
        headers: object,
        newurl: str,
    ) -> None:
        del req, fp, code, msg, headers, newurl
        return None


def _validate_local_base_url(base_url: str) -> str:
    parsed = urlsplit(base_url)
    if (
        parsed.scheme not in {"http", "https"}
        or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("base URL must point to a loopback HTTP service")
    return base_url.rstrip("/")


def _data_count(raw: bytes) -> tuple[int | None, str]:
    if not raw:
        return 0, "AVAILABLE"
    try:
        payload: object = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, "INVALID_RESPONSE"
    if isinstance(payload, list):
        return len(cast(list[object], payload)), "AVAILABLE"
    if not isinstance(payload, dict):
        return 1, "AVAILABLE"
    record = cast(Mapping[str, object], payload)
    error_code = record.get("error_code")
    if isinstance(error_code, str) and (
        "NOT_CONFIGURED" in error_code.upper() or error_code.upper() == "SOURCE_UNAVAILABLE"
    ):
        return 0, "NOT_CONFIGURED"
    records_available = record.get("records_available")
    source_report_count = record.get("source_report_count")
    if records_available is False:
        return 0, "AVAILABLE"
    if (
        isinstance(source_report_count, int)
        and not isinstance(source_report_count, bool)
        and source_report_count >= 0
    ):
        return source_report_count, "AVAILABLE"
    for key in (
        "items",
        "runs",
        "methods",
        "records",
        "rankings",
        "strategies",
        "draws",
        "results",
        "summaries",
        "k5_tickets",
    ):
        rows = record.get(key)
        if isinstance(rows, list):
            return len(cast(list[object], rows)), "AVAILABLE"
    for key in (
        "total_count",
        "total",
        "inventory_count",
        "ranking_count",
        "method_count",
        "record_count",
        "strategy_count",
        "run_count",
        "source_report_count",
        "count",
    ):
        count = record.get(key)
        if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
            return count, "AVAILABLE"
    return 1, "AVAILABLE"


def probe_endpoint(base_url: str, endpoint: str, timeout_seconds: float) -> ProbeResult:
    """Send one bounded GET request and retain only status and row count."""
    if not endpoint.startswith("/") or endpoint.startswith("//"):
        raise ValueError("probe endpoint must be a local absolute path")
    request = Request(
        f"{base_url}{endpoint}",
        method="GET",
        headers={"Accept": "application/json"},
    )
    opener = build_opener(ProxyHandler({}), _NoRedirectHandler())
    started = time.perf_counter()
    try:
        try:
            response = opener.open(request, timeout=timeout_seconds)
        except HTTPError as error:
            raw = error.read(MAX_RESPONSE_BYTES + 1)
            status = error.code
        else:
            with response:
                status = int(response.status)
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        seconds = time.perf_counter() - started
        if len(raw) > MAX_RESPONSE_BYTES:
            return ProbeResult(endpoint, str(status), None, seconds, "INVALID_RESPONSE")
        count, state = _data_count(raw)
        if state != "NOT_CONFIGURED" and status >= 400:
            count = None
        if status >= 500 and state != "NOT_CONFIGURED":
            state = "SERVER_ERROR"
        elif status >= 400 and state != "NOT_CONFIGURED":
            state = "HTTP_ERROR"
        return ProbeResult(endpoint, str(status), count, seconds, state)
    except TimeoutError:
        return ProbeResult(endpoint, "TIMEOUT", None, time.perf_counter() - started, "TIMEOUT")
    except URLError as error:
        state = "TIMEOUT" if isinstance(error.reason, TimeoutError) else "NETWORK_ERROR"
        status = "TIMEOUT" if state == "TIMEOUT" else "NETWORK_ERROR"
        return ProbeResult(endpoint, status, None, time.perf_counter() - started, state)
    except OSError:
        return ProbeResult(
            endpoint,
            "NETWORK_ERROR",
            None,
            time.perf_counter() - started,
            "NETWORK_ERROR",
        )


def classify_page(results: tuple[ProbeResult, ...]) -> str:
    if not results:
        return "檢查設定錯誤"
    states = {result.state for result in results}
    available = any(result.state == "AVAILABLE" for result in results)
    not_configured = "NOT_CONFIGURED" in states
    if not available and states == {"NOT_CONFIGURED"}:
        return "完全沒有來源"
    if available and not_configured:
        return "有資料但部分區塊沒有來源"
    if available and any(
        result.state
        in {"TIMEOUT", "SERVER_ERROR", "HTTP_ERROR", "INVALID_RESPONSE", "NETWORK_ERROR"}
        for result in results
    ):
        return "有資料但部分區塊無法讀取"
    if available and any((result.data_count or 0) > 0 for result in results):
        return "有資料"
    if available:
        return "來源已接上且資料筆數為 0"
    if "TIMEOUT" in states:
        return "逾時"
    if "SERVER_ERROR" in states:
        return "伺服器錯誤"
    if "INVALID_RESPONSE" in states:
        return "來源回應無效"
    if "HTTP_ERROR" in states:
        return "HTTP 錯誤"
    if "NETWORK_ERROR" in states:
        return "連線失敗"
    return "無法判定"


def write_pages_csv(
    output_path: Path,
    base_url: str,
    timeout_seconds: float,
) -> tuple[tuple[PageProbe, tuple[ProbeResult, ...]], ...]:
    """Probe each route's GET sources and write the required page inventory."""
    base = _validate_local_base_url(base_url)
    if not output_path.parent.is_dir():
        raise ValueError("output directory must already exist")
    cache: dict[str, ProbeResult] = {}
    rows: list[tuple[PageProbe, tuple[ProbeResult, ...]]] = []
    for page_probe in PAGE_PROBES:
        probe_results: list[ProbeResult] = []
        for endpoint in page_probe.endpoints:
            if endpoint not in cache:
                cache[endpoint] = probe_endpoint(base, endpoint, timeout_seconds)
            probe_results.append(cache[endpoint])
        rows.append((page_probe, tuple(probe_results)))
    fields = ("route_name", "page", "endpoint", "http_status", "data_count", "seconds", "判定")
    with output_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for page, page_results in rows:
            writer.writerow(
                {
                    "route_name": page.route_name,
                    "page": page.page,
                    "endpoint": " ; ".join(result.endpoint for result in page_results),
                    "http_status": " ; ".join(result.http_status for result in page_results),
                    "data_count": " ; ".join(
                        str(result.data_count) if result.data_count is not None else "N/A"
                        for result in page_results
                    ),
                    "seconds": " ; ".join(f"{result.seconds:.3f}" for result in page_results),
                    "判定": classify_page(page_results),
                }
            )
    return tuple(rows)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS)
    args = parser.parse_args()
    if not 0.1 <= args.timeout <= 120:
        parser.error("--timeout must be between 0.1 and 120 seconds")
    try:
        rows = write_pages_csv(args.output, args.base_url, args.timeout)
    except (OSError, ValueError) as error:
        parser.exit(2, f"page source check failed: {error}\n")
    counts: dict[str, int] = {}
    for _, results in rows:
        decision = classify_page(results)
        counts[decision] = counts.get(decision, 0) + 1
    print(f"pages={len(rows)} output={args.output}")
    for decision, count in sorted(counts.items()):
        print(f"{decision}={count}")
    for page, results in rows:
        status = " ; ".join(result.http_status for result in results)
        data_count = " ; ".join(
            str(result.data_count) if result.data_count is not None else "N/A"
            for result in results
        )
        seconds = " ; ".join(f"{result.seconds:.3f}" for result in results)
        print(
            f"{page.route_name}: HTTP={status} count={data_count} "
            f"seconds={seconds} 判定={classify_page(results)}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
