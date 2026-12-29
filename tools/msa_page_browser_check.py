#!/usr/bin/env python3
"""Open every App.vue hash route in Chrome and record its visible data state.

The checker uses Chrome's local DevTools Protocol and the already installed
``websockets`` package. It only visits loopback URLs and writes screenshots and
CSV output beneath the caller-provided scratch directory.

Run it while the local API and Vite are bound to loopback, for example::

    python tools/msa_page_browser_check.py --base-url http://127.0.0.1:5173 \
        --output-dir /path/to/task-scratch

Use ``--route data-operations --fault malformed`` or ``--fault hang`` to
exercise the browser-side failure and timeout classifications on one route.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import csv
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, cast
from urllib.parse import urlsplit
from urllib.request import urlopen

from websockets.asyncio.client import ClientConnection, connect

from lottolab.application.local_runtime import (
    B649_GOALC_HEALTH_PATH_ENV,
    default_b649_goalc_health_path,
)

MAX_TIMEOUT_MS = 60_000
ROUTE_RE = re.compile(r"\broute\s*===\s*['\"]([^'\"]+)['\"]")
PERIOD_RE = re.compile(
    r"(?:(?:期號|期別|期|period(?:\s*(?:id|number))?|draw(?:\s*(?:id|number))?)"
    r"\s*[:#\uFF1A]?\s*(?P<labelled>\d{9})(?!\d)"
    r"|(?:第\s*)?(?P<suffix>\d{9})\s*期)",
    re.IGNORECASE,
)
MISSING_SOURCE_RE = re.compile(
    r"not configured|尚未設定|未設定.*(資料來源|資料庫|storage)|(資料來源|資料庫).*尚未設定",
    re.IGNORECASE,
)
PAGE_ERROR_ALERT_RE = re.compile(
    r"error|failed|failure|invalid response|could not|couldn't|unable to|"
    r"錯誤|失敗|無法.*(?:載入|讀取|取得)|未能.*(?:載入|讀取|取得)",
    re.IGNORECASE,
)
EMPTY_ROW_RE = re.compile(r"no (?:data|results|records)|尚無.*(資料|紀錄)|沒有資料", re.I)
LATEST_ROUTES = {"history", "draw-history", "b649-current-forecast"}
CUTOFFS = {
    "big-lotto": 115000011,
    "t539": 115000102,
    "p638": 114000065,
}


@dataclass(slots=True)
class PageSnapshot:
    data_rows: int
    source_not_configured: bool
    alert_visible: bool
    loading_visible: bool
    max_period: int | None
    max_period_element: str | None
    cutoff_notice_visible: bool
    debug_table_rows: int = 0
    debug_body_text_length: int = 0


@dataclass(slots=True)
class RequestRecord:
    url: str
    started_at: float
    ended_at: float | None = None
    status: int | None = None
    failure: str | None = None
    source_not_configured: bool = False

    @property
    def seconds(self) -> float:
        end = time.monotonic() if self.ended_at is None else self.ended_at
        return max(0.0, end - self.started_at)


@dataclass(slots=True)
class PageState:
    route: str
    started_at: float = field(default_factory=time.monotonic)
    requests: dict[str, RequestRecord] = field(default_factory=dict[str, RequestRecord])
    console_errors: list[str] = field(default_factory=list[str])
    held_fetches: list[str] = field(default_factory=list[str])
    fault_injected: bool = False


@dataclass(frozen=True, slots=True)
class PageResult:
    route: str
    result: str
    seconds: float
    data_rows: int
    reason: str
    max_period: int | None
    max_period_element: str | None
    note: str
    screenshot: str
    requests: tuple[RequestRecord, ...]


class CdpClient:
    """Small async CDP client with one reader task and request futures."""

    def __init__(self, websocket: ClientConnection) -> None:
        self.websocket = websocket
        self.next_id = 0
        self.pending: dict[int, asyncio.Future[dict[str, object]]] = {}
        self.events: asyncio.Queue[dict[str, object]] = asyncio.Queue()
        self.reader: asyncio.Task[None] | None = None

    def start(self) -> None:
        self.reader = asyncio.create_task(self._read_messages())

    async def close(self) -> None:
        if self.reader is not None:
            self.reader.cancel()
            with suppress(asyncio.CancelledError):
                await self.reader

    async def command(
        self,
        method: str,
        params: Mapping[str, object] | None = None,
        session_id: str | None = None,
        timeout: float = 10.0,
    ) -> dict[str, object]:
        self.next_id += 1
        request_id = self.next_id
        future = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        message: dict[str, object] = {"id": request_id, "method": method}
        if params:
            message["params"] = dict(params)
        if session_id is not None:
            message["sessionId"] = session_id
        await self.websocket.send(json.dumps(message))
        try:
            return await asyncio.wait_for(future, timeout)
        finally:
            self.pending.pop(request_id, None)

    async def _read_messages(self) -> None:
        try:
            async for raw in self.websocket:
                decoded = raw if isinstance(raw, str) else raw.decode("utf-8")
                value: object = json.loads(decoded)
                if not isinstance(value, dict):
                    continue
                message = cast(dict[str, object], value)
                request_id = message.get("id")
                if isinstance(request_id, int):
                    future = self.pending.get(request_id)
                    if future is not None and not future.done():
                        error = _as_mapping(message.get("error"))
                        if error is not None:
                            future.set_exception(RuntimeError(str(error.get("message", error))))
                        else:
                            result = message.get("result", {})
                            future.set_result(
                                cast(dict[str, object], result) if isinstance(result, dict) else {}
                            )
                elif isinstance(message.get("method"), str):
                    await self.events.put(message)
        except asyncio.CancelledError:
            raise
        except Exception as error:  # pragma: no cover - browser transport failures
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(RuntimeError(f"Chrome DevTools connection lost: {error}"))


def app_routes(app_source: Path) -> tuple[str, ...]:
    """Read route names from the actual pageFromHash implementation."""
    source = app_source.read_text(encoding="utf-8")
    marker = "function pageFromHash(): Page {"
    start = source.find(marker)
    if start < 0:
        raise ValueError(f"could not find pageFromHash in {app_source}")
    end = source.find("\n}\n", start)
    if end < 0:
        raise ValueError(f"could not find end of pageFromHash in {app_source}")
    routes = tuple(dict.fromkeys(ROUTE_RE.findall(source[start : end + 2])))
    if not routes:
        raise ValueError("pageFromHash did not declare any routes")
    return routes


def _as_mapping(value: object) -> Mapping[str, object] | None:
    if isinstance(value, Mapping):
        return cast(Mapping[str, object], value)
    return None


def _extract_periods(text: str) -> tuple[int, ...]:
    values = {
        int(group)
        for match in PERIOD_RE.finditer(text)
        for group in match.groupdict().values()
        if group is not None
    }
    return tuple(sorted(values))


def _has_page_error_alert(value: object) -> bool:
    if not isinstance(value, list):
        return False
    for item in cast(list[object], value):
        alert = _as_mapping(item)
        if alert is None:
            continue
        class_name = str(alert.get("className", ""))
        if "page-load-error" in class_name or "state-panel--error" in class_name:
            return True
        text = str(alert.get("text", ""))
        if PAGE_ERROR_ALERT_RE.search(text):
            return True
    return False


def _response_is_not_configured(body: object) -> bool:
    if not isinstance(body, str):
        return False
    try:
        payload: object = json.loads(body)
    except json.JSONDecodeError:
        return False
    response = _as_mapping(payload)
    if response is None:
        return False
    code = response.get("error_code")
    return isinstance(code, str) and "NOT_CONFIGURED" in code.upper()


def _finish_request(record: RequestRecord, ended_at: float) -> None:
    if record.ended_at is None:
        record.ended_at = ended_at


async def _response_is_not_configured_for_request(
    cdp: CdpClient, request_id: str, session_id: str
) -> bool:
    try:
        response = await cdp.command(
            "Network.getResponseBody", {"requestId": request_id}, session_id, timeout=1
        )
    except Exception:
        return False
    body = response.get("body")
    if not isinstance(body, str):
        return False
    if response.get("base64Encoded") is True:
        try:
            body = base64.b64decode(body).decode("utf-8", errors="replace")
        except (ValueError, binascii.Error):
            return False
    return _response_is_not_configured(body)


def classify_page(
    *,
    rows: int,
    source_not_configured: bool,
    alert_visible: bool,
    console_error: str | None,
    request_error: tuple[str, int] | None,
    timed_out: bool,
    pending_request: str | None,
    designed_empty_reason: str | None = None,
    user_action_reason: str | None = None,
) -> tuple[str, str]:
    """Map observed browser state to the requested five outcomes."""
    if timed_out or pending_request is not None:
        request = _safe_request_path_text(pending_request) if pending_request else "未完成請求"
        return "太慢", f"等待逾時; 仍未完成請求: {request}"
    if source_not_configured:
        request = request_error[0] if request_error is not None else "資料來源設定"
        return "資料來源沒設定", f"頁面明確顯示來源未設定: {request}"
    if console_error is not None:
        return "打不開", f"瀏覽器錯誤: {console_error}"
    if user_action_reason is not None:
        return "需要使用者按鈕", user_action_reason
    if request_error is not None:
        path, status = request_error
        return "打不開", f"請求 HTTP {status}: {path}"
    if alert_visible:
        return "打不開", "頁面顯示錯誤訊息, role=alert"
    if designed_empty_reason is not None:
        return "依設計不顯示資料", designed_empty_reason
    if rows < 1:
        return "打不開", "沒有看見可見的真實資料列"
    return "正常", ""


def official_local_start_environment(
    repository_root: Path,
    inherited_environment: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build the environment used by the documented local runtime controller."""

    environment = dict(os.environ if inherited_environment is None else inherited_environment)
    environment["PYTHONPATH"] = str(repository_root / "src")
    environment.setdefault(
        B649_GOALC_HEALTH_PATH_ENV,
        str(default_b649_goalc_health_path(repository_root)),
    )
    return environment


def official_local_runtime_command(action: Literal["start", "status", "stop"]) -> tuple[str, ...]:
    """Return the installed project CLI command used by ``lottolab local``."""

    executable = Path(sys.prefix) / "bin" / "lottolab"
    if not executable.is_file():
        raise FileNotFoundError("the active virtual environment has no lottolab executable")
    return (str(executable), "local", action)


def route_document_url(base_url: str, route: str, load_token: str) -> str:
    """Build a unique document URL so each hash route gets a full page load."""

    base = base_url.rstrip("/")
    return f"{base}/?msa_page_audit={load_token}#/{route}"


def ordered_routes(routes: tuple[str, ...], reverse: bool) -> tuple[str, ...]:
    return tuple(reversed(routes)) if reverse else routes


def _local_runtime_action(action: Literal["start", "stop"]) -> int:
    """Start or stop only the official controller's own fixed-port services."""

    repository_root = Path(__file__).resolve().parents[1]
    environment = official_local_start_environment(repository_root)
    status = subprocess.run(
        official_local_runtime_command("status"),
        cwd=repository_root,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    status_text = status.stdout.strip()
    if action == "start":
        if status.returncode != 0 or "state=stopped" not in status_text:
            raise RuntimeError(
                "refusing to reuse or replace a local service that is not stopped: "
                + (status_text or status.stderr.strip())
            )
        if "both ports are free" not in status_text:
            raise RuntimeError(
                "local runtime status did not confirm that both fixed ports are free"
            )
    elif status.returncode != 0 or "state=running ownership=verified" not in status_text:
        raise RuntimeError(
            "refusing to stop a local service not verified as controller-owned: "
            + (status_text or status.stderr.strip())
        )

    completed = subprocess.run(
        official_local_runtime_command(action),
        cwd=repository_root,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    output = completed.stdout.strip()
    if completed.returncode != 0:
        raise RuntimeError(output or completed.stderr.strip() or f"local {action} failed")
    if action == "start" and "state=running ownership=verified" not in output:
        raise RuntimeError("official local start did not report verified running ownership")
    if action == "stop" and "state=stopped" not in output:
        raise RuntimeError("official local stop did not report stopped state")
    print(output)
    return 0


def _chrome_binary() -> str:
    override = os.environ.get("CHROME_BIN")
    if override:
        if Path(override).is_file():
            return override
        raise FileNotFoundError("CHROME_BIN does not point to a file")
    candidates = (
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/usr/bin/google-chrome",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
    )
    for candidate in candidates:
        if Path(candidate).is_file():
            return candidate
    for name in ("google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return found
    raise FileNotFoundError("Chrome/Chromium was not found; set CHROME_BIN")


async def _wait_for_debugger(profile: Path, process: subprocess.Popen[bytes]) -> tuple[int, str]:
    marker = profile / "DevToolsActivePort"
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"Chrome exited before DevTools started (code {process.returncode})")
        if marker.is_file():
            lines = marker.read_text(encoding="utf-8").splitlines()
            if len(lines) >= 2:
                port = int(lines[0])
                try:
                    with urlopen(f"http://127.0.0.1:{port}/json/version", timeout=0.25) as response:
                        version = json.load(response)
                    version_map = _as_mapping(version)
                    if version_map is not None:
                        websocket_url = version_map.get("webSocketDebuggerUrl")
                        if isinstance(websocket_url, str):
                            return port, websocket_url
                except (OSError, ValueError):
                    pass
        await asyncio.sleep(0.1)
    raise TimeoutError("Chrome DevTools did not start within 20 seconds")


async def _event_loop(
    cdp: CdpClient,
    session_id: str,
    state_holder: list[PageState | None],
    base_host: str,
    fault: str | None,
) -> None:
    while True:
        message = await cdp.events.get()
        method = message.get("method")
        raw_params = message.get("params")
        if not isinstance(method, str) or not isinstance(raw_params, dict):
            continue
        params = cast(dict[str, object], raw_params)
        state = state_holder[0]
        if method == "Network.requestWillBeSent" and state is not None:
            request_id = params.get("requestId")
            request = _as_mapping(params.get("request"))
            url = request.get("url") if request is not None else None
            if isinstance(request_id, str) and isinstance(url, str):
                parsed = urlsplit(url)
                if (
                    parsed.scheme in {"http", "https"}
                    and parsed.netloc == base_host
                    and parsed.path != "/favicon.ico"
                ):
                    state.requests[request_id] = RequestRecord(url, time.monotonic())
        elif method == "Network.responseReceived" and state is not None:
            request_id = params.get("requestId")
            response = _as_mapping(params.get("response"))
            record = state.requests.get(request_id) if isinstance(request_id, str) else None
            if record is not None and response is not None:
                status = response.get("status")
                if isinstance(status, (int, float)):
                    record.status = int(status)
        elif method in {"Network.loadingFinished", "Network.loadingFailed"}:
            request_id = params.get("requestId")
            record = (
                state.requests.get(request_id)
                if state is not None and isinstance(request_id, str)
                else None
            )
            if record is not None:
                if method == "Network.loadingFailed":
                    error_text = params.get("errorText")
                    record.failure = str(error_text or "request failed")
                elif (
                    isinstance(request_id, str)
                    and record.status is not None
                    and record.status >= 400
                ):
                    if urlsplit(record.url).path.startswith("/api/"):
                        record.source_not_configured = (
                            await _response_is_not_configured_for_request(
                                cdp, request_id, session_id
                            )
                        )
                _finish_request(record, time.monotonic())
        elif method in {"Runtime.exceptionThrown", "Runtime.consoleAPICalled", "Log.entryAdded"}:
            if state is not None:
                error_location = _console_error_location(method, params)
                if error_location is not None and error_location not in state.console_errors:
                    state.console_errors.append(error_location)
        elif method == "Fetch.requestPaused":
            request_id = params.get("requestId")
            network_id = params.get("networkId")
            request = _as_mapping(params.get("request"))
            url = request.get("url") if request is not None else None
            if not isinstance(request_id, str) or not isinstance(url, str):
                continue
            parsed = urlsplit(url)
            is_api = parsed.netloc == base_host and parsed.path.startswith("/api/")
            if state is not None and is_api and isinstance(network_id, str):
                state.requests.setdefault(network_id, RequestRecord(url, time.monotonic()))
            inject = state is not None and is_api and fault is not None and not state.fault_injected
            if not inject:
                await cdp.command("Fetch.continueRequest", {"requestId": request_id}, session_id)
                continue
            assert state is not None
            state.fault_injected = True
            if fault == "hang":
                state.held_fetches.append(request_id)
                continue
            if fault == "malformed":
                malformed_body = base64.b64encode(b'{"broken":').decode("ascii")
                await cdp.command(
                    "Fetch.fulfillRequest",
                    {
                        "requestId": request_id,
                        "responseCode": 200,
                        "responseHeaders": [
                            {"name": "content-type", "value": "application/json"},
                            {"name": "access-control-allow-origin", "value": "*"},
                        ],
                        "body": malformed_body,
                    },
                    session_id,
                )
            else:
                await cdp.command("Fetch.continueRequest", {"requestId": request_id}, session_id)


def _console_error_location(method: str, params: Mapping[str, object]) -> str | None:
    if method == "Runtime.exceptionThrown":
        details = _as_mapping(params.get("exceptionDetails"))
        if details is not None:
            line = details.get("lineNumber", 0)
            url = details.get("url", "browser runtime")
            return f"{_url_path(str(url))}:{line}"
    if method == "Runtime.consoleAPICalled" and params.get("type") == "error":
        stack = _as_mapping(params.get("stackTrace"))
        if stack is not None:
            frames = stack.get("callFrames")
            if isinstance(frames, list) and frames and isinstance(frames[0], dict):
                frame = cast(dict[str, object], frames[0])
                return f"{_url_path(str(frame.get('url', 'console')))}:{frame.get('lineNumber', 0)}"
        return "console.error"
    if method == "Log.entryAdded":
        entry = _as_mapping(params.get("entry"))
        if (
            entry is not None
            and entry.get("level") == "error"
            and entry.get("source") != "network"
        ):
            return f"{_url_path(str(entry.get('url', 'browser log')))}:{entry.get('lineNumber', 0)}"
    return None


def _url_path(url: str) -> str:
    parsed = urlsplit(url)
    return parsed.path or "browser runtime"


async def _evaluate(cdp: CdpClient, session_id: str, expression: str) -> object:
    result = await cdp.command(
        "Runtime.evaluate",
        {"expression": expression, "returnByValue": True, "awaitPromise": True},
        session_id,
    )
    exception = _as_mapping(result.get("exceptionDetails"))
    if exception is not None:
        exception_text = exception.get("text")
        exception_value = _as_mapping(exception.get("exception"))
        description = exception_value.get("description") if exception_value else None
        safe_description = (
            re.sub(r"\b\d{3,}\b", "[number]", description)[:160]
            if isinstance(description, str) else "unknown JavaScript exception"
        )
        line = exception.get("lineNumber")
        column = exception.get("columnNumber")
        raise RuntimeError(
            "Chrome page snapshot JavaScript evaluation failed"
            f" ({exception_text}; {safe_description}; line={line}; column={column})"
        )
    value = _as_mapping(result.get("result"))
    if value is None:
        return None
    return value.get("value")


async def _snapshot(cdp: CdpClient, session_id: str) -> PageSnapshot:
    expression = r"""(() => {
      const visible = (element) => {
        const style = getComputedStyle(element);
        return style.display !== 'none' && style.visibility !== 'hidden' &&
          element.getClientRects().length > 0;
      };
      const text = document.body?.innerText ?? '';
      const content = document.querySelector('main') || document.body;
      const rowElements = [...document.body.querySelectorAll(
        __ROW_SELECTOR__)]
        .filter((element) => {
          const semanticRow = element.matches('tr, [role="row"]');
          const hasCells = element.querySelector('td, [role="cell"]');
          return visible(element) && (!semanticRow || hasCells) &&
            !/no (data|results|records)|尚無.*(資料|紀錄)|沒有資料/i.test(element.innerText);
        });
      const alerts = [...document.querySelectorAll(
        '[role="alert"], .page-load-error, .state-panel--error')]
        .filter(visible)
        .map((element) => ({
          text: element.innerText ?? '',
          className: typeof element.className === 'string' ? element.className : '',
        }));
      const loading = [...document.querySelectorAll(
        '[aria-busy="true"], .page-load-message, .skeleton-loader')]
        .some(visible) || /載入中|Loading(?:…|\.{1,3})/i.test(text);
      const periodPattern = new RegExp(
        '(?:期號|期別|期|period\\s*(?:id|number)?|draw\\s*(?:id|number)?)' +
          '\\s*[:#\\uFF1A]?\\s*(\\d{9})(?!\\d)|(?:第\\s*)?(\\d{9})\\s*期',
        'ig');
      const periodsIn = (value) => [...value.matchAll(periodPattern)]
        .map((match) => match[0]);
      const periodCandidates = [...content.querySelectorAll('*')]
        .filter(visible)
        .map((element) => ({ element, text: element.innerText ?? '' }))
        .map((candidate) => ({ ...candidate, periods: periodsIn(candidate.text) }))
        .filter((candidate) => candidate.periods.length > 0)
        .filter((candidate) => ![...candidate.element.children].some((child) =>
          visible(child) && periodsIn(child.innerText ?? '').length > 0))
        .flatMap((candidate) => {
          const element = candidate.element;
          const classes = [...element.classList].filter(Boolean).slice(0, 3).join('.');
          const hint = `${element.tagName.toLowerCase()}` +
            (element.id ? `#${element.id}` : '') + (classes ? `.${classes}` : '');
          return candidate.periods.map((text) => ({ text, element: hint }));
        });
      const cutoffNotice = /大樂透成績只顯示到挑選期終點|挑選期終點之後的成績不顯示/i.test(text);
      return {
        rows: new Set(rowElements).size,
        debugTableRows: document.querySelectorAll('table tr').length,
        debugBodyTextLength: text.length,
        missing: new RegExp(
          'not configured|尚未設定|未設定.*(資料來源|資料庫|storage)|' +
          '(資料來源|資料庫).*尚未設定', 'i').test(text),
        alerts,
        loading,
        periods: periodCandidates,
        cutoffNotice,
      };
    })()"""
    expression = expression.replace("__ROW_SELECTOR__", json.dumps(_page_row_selector()))
    raw = await _evaluate(cdp, session_id, expression)
    if not isinstance(raw, dict):
        return PageSnapshot(0, False, False, True, None, None, False)
    value = cast(dict[str, object], raw)
    rows = value.get("rows")
    debug_table_rows = value.get("debugTableRows")
    debug_body_text_length = value.get("debugBodyTextLength")
    raw_periods = value.get("periods")
    period_observations: list[tuple[int, str]] = []
    if isinstance(raw_periods, list):
        for observation in cast(list[object], raw_periods):
            item = _as_mapping(observation)
            if item is None:
                continue
            text = item.get("text")
            element = item.get("element")
            if isinstance(text, str) and isinstance(element, str):
                period_observations.extend(
                    (period, element) for period in _extract_periods(text)
                )
    max_period_observation = max(period_observations, default=None, key=lambda item: item[0])
    return PageSnapshot(
        data_rows=int(rows) if isinstance(rows, (int, float)) else 0,
        source_not_configured=value.get("missing") is True,
        alert_visible=_has_page_error_alert(value.get("alerts")),
        loading_visible=value.get("loading") is True,
        max_period=max_period_observation[0] if max_period_observation is not None else None,
        max_period_element=(
            max_period_observation[1] if max_period_observation is not None else None
        ),
        cutoff_notice_visible=value.get("cutoffNotice") is True,
        debug_table_rows=(
            int(debug_table_rows) if isinstance(debug_table_rows, (int, float)) else 0
        ),
        debug_body_text_length=(
            int(debug_body_text_length)
            if isinstance(debug_body_text_length, (int, float)) else 0
        ),
    )


def _page_load_is_busy(pending_api_count: int) -> bool:
    return pending_api_count > 0


def _requires_visible_rows(route: str) -> bool:
    return route in {"b649-current-forecast", "strategy-forecast-research"}


def _snapshot_has_content(snapshot: PageSnapshot) -> bool:
    return snapshot.debug_body_text_length > 0


def _page_row_selector() -> str:
    return (
        'table tr, [role="row"], [role="listitem"], [role="gridcell"], li, '
        '.data-row, .strategy-card, .b649-current-forecast__ticket, [class*="card"]'
    )


def _should_redact_screenshot(route: str, snapshot: PageSnapshot, timed_out: bool) -> bool:
    # Snapshot detection can miss content while a page is still painting.
    # Keep persisted screenshots safe even when period extraction is incomplete.
    del route, snapshot, timed_out
    return True


async def _wait_for_page(
    cdp: CdpClient,
    session_id: str,
    state: PageState,
    timeout_ms: int,
) -> tuple[PageSnapshot, bool, str | None]:
    deadline = time.monotonic() + timeout_ms / 1000
    stable_polls = 0
    last_snapshot = PageSnapshot(0, False, False, True, None, None, False)
    while time.monotonic() < deadline:
        last_snapshot = await _snapshot(cdp, session_id)
        pending = [record for record in state.requests.values() if record.ended_at is None]
        pending_api = [
            record for record in pending if urlsplit(record.url).path.startswith("/api/")
        ]
        busy = _page_load_is_busy(len(pending_api))
        content_ready = _snapshot_has_content(last_snapshot)
        rows_ready = not _requires_visible_rows(state.route) or last_snapshot.data_rows > 0
        if not busy and content_ready and rows_ready:
            stable_polls += 1
            if stable_polls >= 6:
                return last_snapshot, False, None
        else:
            stable_polls = 0
        if pending_api:
            pending_request = _url_path(max(pending_api, key=lambda item: item.started_at).url)
        else:
            pending_request = None
        if (
            (last_snapshot.alert_visible or last_snapshot.source_not_configured)
            and not pending_api
            and stable_polls >= 2
        ):
            return last_snapshot, False, None
        await asyncio.sleep(0.3)
    pending = [record for record in state.requests.values() if record.ended_at is None]
    pending_api = [record for record in pending if urlsplit(record.url).path.startswith("/api/")]
    pending_request = (
        _url_path(max(pending_api, key=lambda item: item.started_at).url) if pending_api else None
    )
    return last_snapshot, True, pending_request


async def _screenshot(
    cdp: CdpClient,
    session_id: str,
    destination: Path,
    redact: bool,
    row_count: int,
) -> None:
    if redact:
        await _evaluate(
            cdp,
            session_id,
            "(() => { document.body.innerHTML = '"
            + _redacted_screenshot_html(row_count)
            + "'; })()",
        )
    response = await cdp.command(
        "Page.captureScreenshot", {"format": "png", "captureBeyondViewport": True}, session_id
    )
    encoded = response.get("data")
    if not isinstance(encoded, str):
        raise RuntimeError("Chrome did not return screenshot bytes")
    destination.write_bytes(base64.b64decode(encoded))


def _redacted_screenshot_html(row_count: int) -> str:
    return (
        f"<main><p>已檢查 {row_count} 筆資料列. "
        "超過挑選期終點的期號、開獎號碼與命中資料已遮蔽。</p></main>"
    )


def _cutoff(route: str) -> int:
    if route.startswith("t539") or route == "historical-base-data":
        return CUTOFFS["t539"]
    if route.startswith("p638"):
        return CUTOFFS["p638"]
    return CUTOFFS["big-lotto"]


def _request_path(record: RequestRecord) -> str:
    return _url_path(record.url)


def _safe_request_path_text(path: str) -> str:
    return re.sub(r"(?<=/)[^/]*\d{9}[^/]*(?=/|$)", "<period-id>", path)


def _safe_request_path(record: RequestRecord) -> str:
    """Hide period-bearing path segments while retaining the endpoint shape."""
    return _safe_request_path_text(_request_path(record))


def _no_visible_rows_reason(route: str, state: PageState) -> str:
    api_requests = [
        request
        for request in state.requests.values()
        if urlsplit(request.url).path.startswith("/api/") and request.status is not None
    ]
    if api_requests:
        unique: list[tuple[str, int]] = []
        seen: set[tuple[str, int]] = set()
        for request in api_requests:
            item = (_safe_request_path(request), request.status or 0)
            if item in seen:
                continue
            seen.add(item)
            unique.append(item)
        summaries = [f"{path} HTTP {status}" for path, status in unique[:3]]
        remaining = len(unique) - len(summaries)
        suffix = f"; 另有 {remaining} 個 API 請求" if remaining else ""
        return "沒有看見可見的真實資料列; 已完成資料請求: " + ", ".join(summaries) + suffix
    if route == "future-modules":
        return (
            "沒有看見可見的真實資料列; 此路由是 FutureModulesPage.vue 靜態路線圖, "
            "未發出資料 API 請求"
        )
    if route == "live-zone-split-bets":
        return (
            "沒有看見可見的真實資料列; 頁面尚未發出 /api/v1/live-zone-split-bets, "
            "需按 Generate 才會產生結果"
        )
    return "沒有看見可見的真實資料列; 頁面沒有發出資料 API 請求"


def _designed_empty_reason(route: str, cutoff_notice_visible: bool) -> str | None:
    if route == "future-modules":
        return "此路由是 FutureModulesPage.vue 靜態路線圖，不提供動態資料列。"  # noqa: RUF001
    if route == "live-zone-split-bets":
        return "開頁不會產生投注結果；必須按 Generate 才會呼叫生成 API。"  # noqa: RUF001
    if cutoff_notice_visible and route in {
        "replay-overview",
        "all-strategy-replay",
        "b649-replay",
        "b649-multi-ticket-records",
        "b649-owner-ranking",
    }:
        return "頁面依大樂透挑選期終點隱藏含後續期別的整批紀錄。"
    return None


def _result_for_route(
    route: str,
    state: PageState,
    snapshot: PageSnapshot,
    timed_out: bool,
    pending_request: str | None,
    elapsed: float,
    screenshot: str,
) -> PageResult:
    request_errors = [
        (_safe_request_path(request), request.status)
        for request in state.requests.values()
        if request.status is not None and request.status >= 400
    ]
    error_pair = (request_errors[0][0], request_errors[0][1]) if request_errors else None
    result, reason = classify_page(
        rows=snapshot.data_rows,
        source_not_configured=snapshot.source_not_configured
        or any(request.source_not_configured for request in state.requests.values()),
        alert_visible=snapshot.alert_visible,
        console_error=state.console_errors[0] if state.console_errors else None,
        request_error=error_pair,
        timed_out=timed_out,
        pending_request=pending_request,
        designed_empty_reason=_designed_empty_reason(route, snapshot.cutoff_notice_visible),
        user_action_reason=(
            "尚無已完成的前瞻成績；頁面提供複製每週預覽更新指令的按鈕"  # noqa: RUF001
            if route == "forward-results"
            and error_pair == ("/api/forward-results/latest", 404)
            else None
        ),
    )
    if result == "打不開" and reason == "沒有看見可見的真實資料列":
        reason = _no_visible_rows_reason(route, state)
        reason += (
            f"; diagnostics table_rows={snapshot.debug_table_rows}"
            f" body_text_chars={snapshot.debug_body_text_length}"
        )
    latest_note = "最新開獎或前瞻頁" if route in LATEST_ROUTES else ""
    over_cutoff = snapshot.max_period is not None and snapshot.max_period > _cutoff(route)
    if over_cutoff:
        note_parts = [
            "畫面含超過挑選期終點的資料；期號與內容已遮蔽"  # noqa: RUF001
        ]
        if latest_note:
            note_parts.append(latest_note)
        note = "; ".join(note_parts)
    else:
        note = latest_note
    return PageResult(
        route=route,
        result=result,
        seconds=elapsed,
        data_rows=snapshot.data_rows,
        reason=reason,
        max_period=None if over_cutoff else snapshot.max_period,
        max_period_element=None if over_cutoff else snapshot.max_period_element,
        note=note,
        screenshot=screenshot,
        requests=tuple(state.requests.values()),
    )


async def _inspect_routes(
    args: argparse.Namespace, routes: tuple[str, ...]
) -> tuple[PageResult, ...]:
    output_dir = cast(Path, args.output_dir)
    base_url = cast(str, args.base_url)
    fault = cast(str | None, args.fault)
    timeout_ms = cast(int, args.timeout_ms)
    profile = output_dir / ".chrome-profile"
    profile.mkdir(parents=True, exist_ok=True)
    chrome = _chrome_binary()
    command = [
        chrome,
        "--headless=new",
        "--disable-gpu",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-extensions",
        "--incognito",
        "--disable-cache",
        "--disk-cache-size=1",
        "--media-cache-size=1",
        "--remote-debugging-address=127.0.0.1",
        "--remote-debugging-port=0",
        f"--user-data-dir={profile}",
        "about:blank",
    ]
    if os.geteuid() == 0:
        command.insert(1, "--no-sandbox")
    process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    cdp: CdpClient | None = None
    try:
        debugger_port, browser_ws = await _wait_for_debugger(profile, process)
        del debugger_port
        websocket = await connect(browser_ws, max_size=50 * 1024 * 1024)
        cdp = CdpClient(websocket)
        cdp.start()
        created = await cdp.command("Target.createTarget", {"url": "about:blank"})
        target_id = created.get("targetId")
        if not isinstance(target_id, str):
            raise RuntimeError("Chrome did not create a page target")
        attached = await cdp.command(
            "Target.attachToTarget", {"targetId": target_id, "flatten": True}
        )
        session_id = attached.get("sessionId")
        if not isinstance(session_id, str):
            raise RuntimeError("Chrome did not attach the page target")
        base = base_url.rstrip("/")
        base_host = urlsplit(base).netloc
        await cdp.command("Page.enable", session_id=session_id)
        await cdp.command("Runtime.enable", session_id=session_id)
        await cdp.command("Network.enable", session_id=session_id)
        await cdp.command("Log.enable", session_id=session_id)
        await cdp.command(
            "Emulation.setDeviceMetricsOverride",
            {"width": 1440, "height": 1000, "deviceScaleFactor": 1, "mobile": False},
            session_id,
        )
        if fault is not None:
            await cdp.command(
                "Fetch.enable",
                {"patterns": [{"urlPattern": f"{base}/*", "requestStage": "Request"}]},
                session_id,
            )
        state_holder: list[PageState | None] = [None]
        event_task = asyncio.create_task(
            _event_loop(cdp, session_id, state_holder, base_host, fault)
        )
        results: list[PageResult] = []
        screenshot_dir = output_dir / "screenshots"
        screenshot_dir.mkdir(parents=True, exist_ok=True)
        load_id = time.monotonic_ns()
        for index, route in enumerate(routes):
            state = PageState(route)
            state_holder[0] = state
            started = time.monotonic()
            with suppress(RuntimeError, TimeoutError):
                await cdp.command("Page.stopLoading", session_id=session_id, timeout=2)
            await cdp.command(
                "Page.navigate",
                {"url": route_document_url(base, route, f"{load_id}-{index}")},
                session_id,
            )
            snapshot, timed_out, pending_request = await _wait_for_page(
                cdp, session_id, state, timeout_ms
            )
            page_finished_at = time.monotonic()
            for request_record in state.requests.values():
                _finish_request(request_record, page_finished_at)
            elapsed = page_finished_at - started
            screenshot_path = screenshot_dir / f"{route}.png"
            await _screenshot(
                cdp,
                session_id,
                screenshot_path,
                _should_redact_screenshot(route, snapshot, timed_out),
                snapshot.data_rows,
            )
            result = _result_for_route(
                route,
                state,
                snapshot,
                timed_out,
                pending_request,
                elapsed,
                str(screenshot_path),
            )
            results.append(result)
            print(
                f"{route}: {result.result} {result.seconds:.2f}s "
                f"rows={result.data_rows} request={result.reason or '-'}"
            )
            if fault is not None:
                expected = "打不開" if fault == "malformed" else "太慢"
                if not state.fault_injected:
                    raise RuntimeError(
                        f"fault injection did not intercept an API request for {route}"
                    )
                if result.result != expected:
                    raise RuntimeError(
                        f"fault={fault} expected {expected}, observed {result.result}"
                    )
                for request_id in state.held_fetches:
                    with suppress(RuntimeError, TimeoutError):
                        await cdp.command(
                            "Fetch.failRequest",
                            {"requestId": request_id, "errorReason": "Aborted"},
                            session_id,
                        )
                break
        event_task.cancel()
        with suppress(asyncio.CancelledError):
            await event_task
        return tuple(results)
    finally:
        if cdp is not None:
            with suppress(Exception):
                await cdp.command("Browser.close", timeout=2)
            await cdp.close()
        _stop_chrome_process(process)


def _stop_chrome_process(process: subprocess.Popen[bytes]) -> None:
    """Stop only the Chrome child started by this checker, with a clear failure."""

    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired as error:
            raise RuntimeError("owned Chrome process did not exit after SIGKILL") from error


def _write_outputs(output_dir: Path, results: tuple[PageResult, ...]) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    pages_path = output_dir / "pages.csv"
    fields = (
        "頁名",
        "路由",
        "結果",
        "秒數",
        "資料列數",
        "原因",
        "最高期號",
        "期號畫面元素",
        "備註",
        "截圖",
    )
    with pages_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for result in results:
            writer.writerow(
                {
                    "頁名": result.route,
                    "路由": f"#/{result.route}",
                    "結果": result.result,
                    "秒數": f"{result.seconds:.3f}",
                    "資料列數": result.data_rows,
                    "原因": result.reason,
                    "最高期號": result.max_period if result.max_period is not None else "",
                    "期號畫面元素": result.max_period_element or "",
                    "備註": result.note,
                    "截圖": Path(result.screenshot).name,
                }
            )
    slowest = sorted(results, key=lambda result: result.seconds, reverse=True)[:5]
    with (output_dir / "slowest-five.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=("頁名", "請求", "秒數", "建議修法"))
        writer.writeheader()
        for result in slowest:
            slow_request = max(result.requests, key=lambda item: item.seconds, default=None)
            request = _safe_request_path(slow_request) if slow_request is not None else "無網路請求"
            recommendation = (
                "將該查詢分頁或快取, 並讓已完成區塊先顯示。"
                if request.startswith("/api/")
                else "拆分此頁載入工作, 避免整頁等待單一資源。"
            )
            writer.writerow(
                {
                    "頁名": result.route,
                    "請求": request,
                    "秒數": f"{slow_request.seconds if slow_request else result.seconds:.3f}",
                    "建議修法": recommendation,
                }
            )
    print(f"pages={len(results)} output={pages_path}")
    print(f"screenshots={len(results)} directory={output_dir / 'screenshots'}")


def _validate_base_url(value: str) -> str:
    parsed = urlsplit(value)
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("base URL must be an http loopback address")
    if (
        parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("base URL must not include credentials, query, or fragment")
    return value.rstrip("/")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:5173")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--route", action="append", default=[])
    parser.add_argument("--reverse", action="store_true")
    parser.add_argument("--timeout-ms", type=int, default=MAX_TIMEOUT_MS)
    parser.add_argument("--fault", choices=("malformed", "hang"))
    parser.add_argument("--local-runtime-action", choices=("start", "stop"))
    args = parser.parse_args()
    if not 100 <= args.timeout_ms <= MAX_TIMEOUT_MS:
        parser.error("--timeout-ms must be between 100 and 60000")
    try:
        args.base_url = _validate_base_url(cast(str, args.base_url))
    except ValueError as error:
        parser.error(str(error))
    return args


async def async_main(args: argparse.Namespace) -> int:
    runtime_action = cast(Literal["start", "stop"] | None, args.local_runtime_action)
    if runtime_action is not None:
        if cast(str | None, args.fault) is not None:
            raise ValueError("local runtime actions cannot be combined with fault injection")
        return _local_runtime_action(runtime_action)
    repository_root = Path(__file__).resolve().parents[1]
    routes = app_routes(repository_root / "frontend/src/App.vue")
    route_args = cast(list[str], args.route)
    selected_routes = tuple(route_args) if route_args else routes
    requested_routes = ordered_routes(selected_routes, bool(args.reverse))
    unknown_routes = sorted(set(requested_routes) - set(routes))
    if unknown_routes:
        raise ValueError(f"unknown App.vue routes: {', '.join(unknown_routes)}")
    results = await _inspect_routes(args, requested_routes)
    if cast(str | None, args.fault) is None:
        _write_outputs(cast(Path, args.output_dir), results)
    return 0


def main() -> int:
    args = parse_args()
    try:
        return asyncio.run(async_main(args))
    except (OSError, RuntimeError, TimeoutError, ValueError) as error:
        print(f"page browser check failed: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
