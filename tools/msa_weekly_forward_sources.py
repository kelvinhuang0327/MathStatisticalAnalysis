#!/usr/bin/env python3
# ruff: noqa: RUF001
"""Collect descriptive forward results from the two read-only forecast sources."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import date
from fractions import Fraction
from pathlib import Path
from typing import cast

from lottolab.application.biglotto_layout_catalog import OFFICIAL_ANY_PRIZE, random_win_probability
from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound
from lottolab.application.holdout.read_guard import guard_draw_read
from lottolab.application.other_lottery_win_probability_audit import (
    random_win_probability as other_random_win_probability,
)
from lottolab.research.exact_coverage_baseline import exact_random_portfolio_coverage

TAIPEI_FORWARD_START = date(2026, 12, 24)
SOURCE_TIMEOUT_SECONDS = 120.0
Runner = Callable[..., subprocess.CompletedProcess[str]]


@dataclass(frozen=True, slots=True)
class ForwardSourceBlock:
    """One source's already formatted rows and an optional source failure."""

    source_id: str
    title: str
    columns: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]
    error: str | None = None
    notes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ForwardSourceSummary:
    """Rendered forward sections plus source failures that require a nonzero exit."""

    sections: str
    failures: tuple[str, ...]
    sources: tuple[ForwardSourceBlock, ...]
    draw_through: tuple[tuple[str, str], ...]

    def as_document(self, *, generated_at: str, run_mode: str) -> dict[str, object]:
        """Return the structured sidecar from the same formatted source rows."""

        return {
            "schema_version": 1,
            "generated_at": generated_at,
            "run_mode": run_mode,
            "disclaimer": "只供追蹤，不能據此宣稱策略有效",
            "draw_through": dict(self.draw_through),
            "sources": [asdict(source) for source in self.sources],
        }


class ForwardSourceError(ValueError):
    """A read-only forward source could not produce its descriptive output."""


def _object(value: object, field: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ForwardSourceError(f"{field} must be a JSON object")
    return cast(dict[str, object], value)


def _array(value: object, field: str) -> list[object]:
    if not isinstance(value, list):
        raise ForwardSourceError(f"{field} must be a JSON array")
    return cast(list[object], value)


def _safe_reason(value: str) -> str:
    line = next((item.strip() for item in reversed(value.splitlines()) if item.strip()), value)
    line = re.sub(r"\b\d{6,}\b", "[期號隱去]", line)
    return line[:240] or "工具沒有提供錯誤內容"


def _api_safe_reason(value: str) -> str:
    """Keep source diagnostics useful without returning machine-local paths."""

    return re.sub(
        r"/(?:Users|private|tmp|var|Volumes|home)/[^\s,;()]+",
        "[本機路徑隱去]",
        _safe_reason(value),
    )


def _text(value: object, field: str) -> str:
    if type(value) is not str:
        raise ForwardSourceError(f"{field} must be a string")
    return value


def _int(value: object, field: str, *, default: int | None = None) -> int:
    if type(value) is int:
        return value
    if default is not None:
        return default
    raise ForwardSourceError(f"{field} must be an integer")


def _percent(value: object) -> str:
    if type(value) is not int and type(value) is not float:
        return "無（來源沒有提供數值）"
    return f"{float(value):.4%}"


def _fraction(value: object) -> Fraction | None:
    if isinstance(value, dict):
        raw = cast(dict[str, object], value)
        numerator = raw.get("numerator")
        denominator = raw.get("denominator")
        if isinstance(numerator, (int, str)) and isinstance(denominator, (int, str)):
            try:
                return Fraction(int(numerator), int(denominator))
            except (ValueError, ZeroDivisionError):
                return None
    if isinstance(value, str):
        try:
            return Fraction(value)
        except (ValueError, ZeroDivisionError):
            return None
    return None


def _random_baseline(lottery: str, ticket_count: int) -> Fraction | None:
    if ticket_count < 1:
        return None
    if lottery == "BIG_LOTTO":
        return random_win_probability(OFFICIAL_ANY_PRIZE, ticket_count)
    if lottery == "DAILY_539":
        return exact_random_portfolio_coverage(39, 5, 2, ticket_count)
    if lottery == "POWER_LOTTO":
        return other_random_win_probability("POWER_LOTTO", ticket_count)
    return None


def _format_count(value: int, *, evaluated: int, reason: str) -> str:
    if evaluated == 0:
        return f"無（{reason}）"
    return str(value)


def _format_expected(total: Fraction, count: int) -> str:
    if count < 1:
        return "無（尚無已評估期）"
    return f"{float(total / count):.4%}"


def _table_row(cells: Sequence[str]) -> str:
    return "| " + " | ".join(cells) + " |"


def _draw_through(database: Path, as_of: date) -> tuple[tuple[str, str], ...]:
    """Read only the latest forward draw within each experiment selection bound."""

    result: list[tuple[str, str]] = []
    uri = f"file:{database.resolve()}?mode=ro"
    try:
        with sqlite3.connect(uri, uri=True) as connection:
            connection.execute("PRAGMA query_only=ON")
            for lottery in ("BIG_LOTTO", "DAILY_539", "POWER_LOTTO"):
                upper_bound = draw_upper_bound(lottery, DrawReadMode.EXPERIMENT)
                row = connection.execute(
                    """
                    SELECT draw_number
                    FROM draws
                    WHERE lottery_type = ?
                      AND CAST(draw_number AS INTEGER) <= ?
                      AND draw_date >= ?
                      AND draw_date <= ?
                    ORDER BY CAST(draw_number AS INTEGER) DESC
                    LIMIT 1
                    """,
                    (lottery, upper_bound, TAIPEI_FORWARD_START.isoformat(), as_of.isoformat()),
                ).fetchone()
                if row is not None and type(row[0]) is str:
                    visible = guard_draw_read(
                        lottery,
                        (row[0],),
                        entry_point="tools/msa_weekly_forward_sources.py",
                        mode=DrawReadMode.EXPERIMENT,
                    )
                    if visible:
                        result.append((lottery, visible[0]))
    except sqlite3.Error:
        return ()
    return tuple(result)


def _format_weekly_records(
    records_json: bytes,
    settled_records: Sequence[dict[str, object]],
    *,
    as_of: date,
) -> tuple[list[str], tuple[tuple[str, ...], ...]]:
    registered: list[dict[str, object]] = []
    for line_number, line in enumerate(records_json.decode("utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            value: object = json.loads(line)
        except json.JSONDecodeError as error:
            raise ForwardSourceError(f"每週登記紀錄第 {line_number} 行不是有效 JSON") from error
        record = _object(value, f"每週登記紀錄第 {line_number} 行")
        date_value = record.get("target_draw_date", record.get("draw_date"))
        if type(date_value) is str and date.fromisoformat(date_value) >= TAIPEI_FORWARD_START:
            registered.append(record)

    settled_by_key: dict[tuple[str, str, str, int], dict[str, object]] = {}
    for record in settled_records:
        key = record.get("key")
        if not isinstance(key, dict):
            continue
        key_obj = cast(dict[str, object], key)
        try:
            identity = (
                _text(key_obj.get("lottery_type"), "settled key lottery_type"),
                _text(key_obj.get("target_draw_number"), "settled key target_draw_number"),
                _text(key_obj.get("forecast_stream_id"), "settled key forecast_stream_id"),
                _int(key_obj.get("version"), "settled key version", default=1),
            )
        except ForwardSourceError:
            continue
        settled_by_key[identity] = record

    grouped: dict[tuple[str, str, int], dict[str, object]] = {}
    for record in registered:
        key_value = record.get("key")
        key = cast(dict[str, object], key_value) if isinstance(key_value, dict) else {}
        lottery_value = key.get("lottery_type")
        lottery = lottery_value if type(lottery_value) is str else "未知"
        stream_value = key.get("forecast_stream_id")
        stream = stream_value if type(stream_value) is str else "未知"
        raw_count = record.get("ticket_count")
        if type(raw_count) is int:
            ticket_count = raw_count
        else:
            tickets_value = record.get("tickets")
            ticket_count = (
                len(cast(list[object], tickets_value))
                if isinstance(tickets_value, list)
                else 0
            )
        row = grouped.setdefault(
            (lottery, stream, ticket_count),
            {
                "successes": 0,
                "evaluated": 0,
                "missing": 0,
                "pending": 0,
                "expected": Fraction(0, 1),
                "expected_count": 0,
            },
        )
        identity = (
            lottery,
            str(key.get("target_draw_number", "")),
            str(key.get("forecast_stream_id", "")),
            _int(key.get("version"), "registered key version", default=1),
        )
        settled = settled_by_key.get(identity)
        if settled is None:
            date_value = record.get("target_draw_date", record.get("draw_date"))
            if type(date_value) is str and date.fromisoformat(date_value) <= as_of:
                row["missing"] = cast(int, row["missing"]) + 1
            else:
                row["pending"] = cast(int, row["pending"]) + 1
            continue
        outcome = settled.get("any_prize")
        if type(outcome) is not bool:
            date_value = record.get("target_draw_date", record.get("draw_date"))
            if type(date_value) is str and date.fromisoformat(date_value) <= as_of:
                row["missing"] = cast(int, row["missing"]) + 1
            else:
                row["pending"] = cast(int, row["pending"]) + 1
            continue
        row["successes"] = cast(int, row["successes"]) + int(outcome)
        row["evaluated"] = cast(int, row["evaluated"]) + 1
        exact = _fraction(settled.get("exact_portfolio_probability"))
        if exact is not None:
            row["expected"] = cast(Fraction, row["expected"]) + exact
            row["expected_count"] = cast(int, row["expected_count"]) + 1

    lines = [
        "## 來源一：每週登記（只列 2026-12-24 起的前瞻紀錄）",
        "",
        "| 彩種 | 串流 | 票數 | 成功期數 | 評估期數 | 缺漏 | 等開獎 | 精確期望 | 隨機基準 |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    result_rows: list[tuple[str, ...]] = []
    if not grouped:
        cells = (
            "無",
            "無",
            "無",
            "無（尚無前瞻登記）",
            "無（尚無前瞻登記）",
            "無（沒有前瞻資料）",
            "無（沒有前瞻資料）",
            "無（沒有已評估期）",
            "無（沒有票數可計算）",
        )
        lines.append(_table_row(cells))
        result_rows.append(cells)
    for (lottery, stream, ticket_count), row in sorted(grouped.items()):
        evaluated = cast(int, row["evaluated"])
        expected_count = cast(int, row["expected_count"])
        baseline = _random_baseline(lottery, ticket_count)
        success_text = _format_count(
            cast(int, row["successes"]), evaluated=evaluated, reason="尚無已評估期"
        )
        evaluated_text = (
            str(evaluated) if evaluated else "無（尚無已評估期）"
        )
        cells = (
            lottery,
            stream,
            str(ticket_count) if ticket_count else "無（票數未提供）",
            success_text,
            evaluated_text,
            str(row["missing"]),
            str(row["pending"]),
            _format_expected(cast(Fraction, row["expected"]), expected_count),
            f"{float(baseline):.4%}" if baseline is not None else "無（票數未提供）",
        )
        result_rows.append(cells)
        lines.append(_table_row(cells))
    return lines, tuple(result_rows)


def _read_json_process(
    *,
    step: str,
    command: Sequence[str],
    cwd: Path,
    environment: dict[str, str],
    diagnostics_root: Path,
    runner: Runner,
    started_at: float,
) -> dict[str, object]:
    remaining = SOURCE_TIMEOUT_SECONDS - (time.monotonic() - started_at)
    if remaining <= 0:
        raise ForwardSourceError(f"{step} 超過 120 秒")
    try:
        completed = runner(
            list(command),
            cwd=cwd,
            env=environment,
            capture_output=True,
            check=False,
            text=True,
            timeout=remaining,
        )
    except subprocess.TimeoutExpired as error:
        raise ForwardSourceError(f"{step} 超過 120 秒") from error
    except OSError as error:
        raise ForwardSourceError(f"{step} 無法啟動：{type(error).__name__}") from error
    (diagnostics_root / f"{step}.stdout.txt").write_text(completed.stdout or "", encoding="utf-8")
    (diagnostics_root / f"{step}.stderr.txt").write_text(completed.stderr or "", encoding="utf-8")
    if completed.returncode != 0:
        detail = _safe_reason(completed.stderr or completed.stdout or "")
        raise ForwardSourceError(f"{step} 退出碼 {completed.returncode}：{detail}")
    try:
        value: object = json.loads(completed.stdout)
    except json.JSONDecodeError as error:
        raise ForwardSourceError(f"{step} 輸出不是有效 JSON") from error
    return _object(value, step)


def _ticket_counts(records_path: Path) -> dict[str, list[int]]:
    counts: dict[str, list[int]] = defaultdict(list)
    if not records_path.is_file():
        return counts
    for line_number, line in enumerate(records_path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            record = _object(json.loads(line), f"匯出預測第 {line_number} 行")
        except json.JSONDecodeError as error:
            raise ForwardSourceError(f"匯出預測第 {line_number} 行不是有效 JSON") from error
        key_value = record.get("key")
        key = cast(dict[str, object], key_value) if isinstance(key_value, dict) else {}
        stream = key.get("forecast_stream_id")
        tickets_value = record.get("tickets")
        if type(stream) is str and isinstance(tickets_value, list):
            counts[stream].append(len(cast(list[object], tickets_value)))
    return counts


def _immediate_lines(
    scoreboard: dict[str, object], manifest: dict[str, object], export_root: Path
) -> tuple[list[str], tuple[tuple[str, ...], ...], tuple[str, ...]]:
    groups = [
        _object(value, "scoreboard group")
        for value in _array(scoreboard.get("groups"), "groups")
    ]
    missing_rows = [
        _object(value, "missing row")
        for value in _array(manifest.get("missing", []), "missing")
    ]
    ticket_counts = _ticket_counts(export_root / "records" / "forecasts.jsonl")
    pending_by_stream: dict[str, int] = defaultdict(int)
    missing_by_stream: dict[str, int] = defaultdict(int)
    unassigned_missing = 0
    for row in missing_rows:
        stream_value = row.get("stream")
        reason_value = row.get("reason")
        if stream_value == "*" or type(stream_value) is not str:
            unassigned_missing += 1
            continue
        if reason_value == "沒有開獎資料":
            pending_by_stream[stream_value] += 1
        else:
            missing_by_stream[stream_value] += 1

    lines = [
        "## 來源二：即時預測排程",
        "",
        "| 彩種 | 串流 | 成功期數 | 評估期數 | 缺漏 | 等開獎 | 精確期望 | 隨機基準 |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    by_stream = {
        _text(group.get("strategy_id"), "group.strategy_id"): group for group in groups
    }
    streams_value = manifest.get("streams", [])
    streams = [
        _text(value, "manifest stream") for value in _array(streams_value, "streams")
    ]
    result_rows: list[tuple[str, ...]] = []
    notes: list[str] = []
    for stream in sorted(set(streams) | set(by_stream)):
        group = by_stream.get(stream)
        if group is None:
            cells = (
                "BIG_LOTTO",
                stream,
                "無（沒有已評估期）",
                "無（沒有已評估期）",
                str(missing_by_stream.get(stream, 0)),
                str(pending_by_stream.get(stream, 0)),
                "無（沒有已評估期）",
                "無（沒有可用票數）",
            )
            result_rows.append(cells)
            lines.append(_table_row(cells))
            continue
        evaluated = _int(group.get("evaluated_draws"), "evaluated_draws")
        successes = _int(group.get("wins"), "wins")
        exact = group.get("mean_exact_expected_rate")
        random_values = [
            _random_baseline("BIG_LOTTO", count)
            for count in ticket_counts.get(stream, [])
        ]
        random_values = [value for value in random_values if value is not None]
        baseline_text = (
            f"{float(sum(random_values, Fraction(0, 1)) / len(random_values)):.4%}"
            if random_values
            else "無（沒有可用票數）"
        )
        missing = _int(group.get("missing_draws"), "missing_draws") + missing_by_stream.get(
            stream, 0
        )
        cells = (
            "BIG_LOTTO",
            stream,
            _format_count(successes, evaluated=evaluated, reason="尚無已評估期"),
            str(evaluated) if evaluated else "無（尚無已評估期）",
            str(missing),
            str(pending_by_stream.get(stream, 0)),
            _percent(exact) if evaluated else "無（尚無已評估期）",
            baseline_text,
        )
        result_rows.append(cells)
        lines.append(_table_row(cells))
    if not set(streams) and not by_stream:
        cells = (
            "BIG_LOTTO",
            "無",
            "無（尚無資料）",
            "無（尚無資料）",
            "無（沒有串流）",
            "無（沒有待開獎串流）",
            "無（沒有已評估期）",
            "無（沒有票數）",
        )
        result_rows.append(cells)
        lines.append(_table_row(cells))
    if unassigned_missing:
        lines.append("")
        lines.append(f"- 未對應到串流的缺漏：{unassigned_missing} 筆。")
        notes.append(f"未對應到串流的缺漏：{unassigned_missing} 筆。")
    return lines, tuple(result_rows), tuple(notes)


def _frozen_lines(
    frozen: dict[str, object],
) -> tuple[list[str], tuple[tuple[str, ...], ...]]:
    candidates = [
        _object(value, "candidate")
        for value in _array(frozen.get("candidates"), "candidates")
    ]
    lines = [
        "## 來源三：7 個凍結候選",
        "",
        "| 彩種 | 候選 | 成功期數 | 評估期數 | 缺漏 | 等開獎 | 精確期望 | 隨機基準 |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    result_rows: list[tuple[str, ...]] = []
    for candidate in candidates:
        lottery = _text(candidate.get("lottery_type"), "candidate.lottery_type")
        strategy = _text(candidate.get("strategy_id"), "candidate.strategy_id")
        evaluated = _int(candidate.get("evaluated"), "candidate.evaluated")
        successes = _int(candidate.get("successes"), "candidate.successes")
        missing = _int(candidate.get("missing"), "candidate.missing")
        pending_text = candidate.get("pending_text")
        pending = (
            _text(pending_text, "candidate.pending_text")
            if pending_text is not None
            else "無（候選來源未提供待開獎狀態）"
        )
        expected = candidate.get("exact_expectation")
        baseline = candidate.get("random_baseline")
        count_note = "尚無已評估期" if evaluated == 0 else ""
        missing_text = str(missing) if evaluated else f"無（{count_note}）"
        cells = (
            lottery,
            strategy,
            _format_count(successes, evaluated=evaluated, reason=count_note),
            str(evaluated) if evaluated else f"無（{count_note}）",
            missing_text,
            pending,
            _percent(expected) if evaluated else f"無（{count_note}）",
            _percent(baseline),
        )
        result_rows.append(cells)
        lines.append(_table_row(cells))
    if not candidates:
        cells = (
            "無",
            "無",
            "無（沒有候選資料）",
            "無（沒有候選資料）",
            "無（沒有候選資料）",
            "無（沒有待開獎資料）",
            "無（沒有候選資料）",
            "無（沒有候選資料）",
        )
        lines.append(_table_row(cells))
        result_rows.append(cells)
    lines.extend(
        (
            "",
            "以上三個區塊各自統計，不可加總；同一期不同串流的票面可能重疊。",
        )
    )
    return lines, tuple(result_rows)


def collect_forward_sources(
    *,
    database: Path,
    loop_root: Path,
    run_root: Path,
    worktree_root: Path,
    records_json: bytes,
    settled_records: Sequence[dict[str, object]],
    as_of: date,
    runner: Runner,
) -> ForwardSourceSummary:
    """Run the two additional sources after registration and render all forward blocks."""
    diagnostics_root = run_root / "forward-sources"
    diagnostics_root.mkdir(mode=0o700, exist_ok=True)
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(worktree_root / "src")
    python = sys.executable
    failures: list[str] = []

    immediate_error: str | None = None
    immediate_rows: tuple[tuple[str, ...], ...] = ()
    immediate_notes: tuple[str, ...] = ()
    scoreboard: dict[str, object] | None = None
    manifest: dict[str, object] | None = None
    if not loop_root.is_dir():
        immediate_error = f"即時預測排程資料夾不存在：{loop_root}"
    else:
        export_root = run_root / "immediate-forward-export"
        started_at = time.monotonic()
        export_command = (
            python,
            str(worktree_root / "tools" / "msa_loop_forward_export.py"),
            "--loop-root",
            str(loop_root),
            "--draw-db",
            str(database),
            "--output",
            str(export_root),
        )
        try:
            manifest = _read_json_process(
                step="immediate-export",
                command=export_command,
                cwd=worktree_root,
                environment=environment,
                diagnostics_root=diagnostics_root,
                runner=runner,
                started_at=started_at,
            )
            scoreboard_command = (
                python,
                str(worktree_root / "tools" / "msa_forward_scoreboard.py"),
                "--log-dir",
                str(export_root / "records"),
                "--format",
                "json",
            )
            scoreboard = _read_json_process(
                step="immediate-scoreboard",
                command=scoreboard_command,
                cwd=worktree_root,
                environment=environment,
                diagnostics_root=diagnostics_root,
                runner=runner,
                started_at=started_at,
            )
        except ForwardSourceError as error:
            immediate_error = str(error)
    if immediate_error is not None:
        failures.append(f"即時預測排程：{immediate_error}")
        immediate_lines = [
            "## 來源二：即時預測排程",
            "",
            "來源未算到；欄位無法提供。",
            "",
        ]
    else:
        assert scoreboard is not None and manifest is not None
        try:
            immediate_lines, immediate_rows, immediate_notes = _immediate_lines(
                scoreboard, manifest, run_root / "immediate-forward-export"
            )
        except ForwardSourceError as error:
            failures.append(f"即時預測排程：{error}")
            immediate_error = str(error)
            immediate_lines = [
                "## 來源二：即時預測排程",
                "",
                "來源未算到；欄位無法提供。",
                "",
            ]

    frozen_error: str | None = None
    frozen_rows: tuple[tuple[str, ...], ...] = ()
    frozen: dict[str, object] | None = None
    frozen_started = time.monotonic()
    frozen_command = (
        python,
        str(worktree_root / "tools" / "msa_frozen_candidates_forward.py"),
        "--db",
        str(database),
    )
    try:
        frozen = _read_json_process(
            step="frozen-candidates",
            command=frozen_command,
            cwd=worktree_root,
            environment=environment,
            diagnostics_root=diagnostics_root,
            runner=runner,
            started_at=frozen_started,
        )
        frozen_lines, frozen_rows = _frozen_lines(frozen)
    except ForwardSourceError as error:
        frozen_error = str(error)
        failures.append(f"凍結候選：{frozen_error}")
        frozen_lines = [
            "## 來源三：7 個凍結候選",
            "",
            "來源未算到；欄位無法提供。",
            "",
        ]

    weekly_error: str | None = None
    weekly_rows: tuple[tuple[str, ...], ...] = ()
    try:
        weekly_lines, weekly_rows = _format_weekly_records(
            records_json, settled_records, as_of=as_of
        )
    except (ForwardSourceError, UnicodeDecodeError, ValueError) as error:
        weekly_error = str(error)
        weekly_lines = [
            "## 來源一：每週登記",
            "",
            "來源未算到；欄位無法提供。",
            "",
        ]
        failures.append(f"每週登記：{_safe_reason(str(error))}")

    weekly_columns = (
        "彩種",
        "串流",
        "票數",
        "成功期數",
        "評估期數",
        "缺漏",
        "等開獎",
        "精確期望",
        "隨機基準",
    )
    immediate_columns = (
        "彩種",
        "串流",
        "成功期數",
        "評估期數",
        "缺漏",
        "等開獎",
        "精確期望",
        "隨機基準",
    )
    frozen_columns = (
        "彩種",
        "候選",
        "成功期數",
        "評估期數",
        "缺漏",
        "等開獎",
        "精確期望",
        "隨機基準",
    )
    sources = (
        ForwardSourceBlock(
            "weekly_registration",
            "每週登記",
            weekly_columns,
            weekly_rows,
            _api_safe_reason(weekly_error) if weekly_error is not None else None,
        ),
        ForwardSourceBlock(
            "immediate_schedule",
            "即時預測排程",
            immediate_columns,
            immediate_rows,
            _api_safe_reason(immediate_error) if immediate_error is not None else None,
            tuple(_api_safe_reason(note) for note in immediate_notes),
        ),
        ForwardSourceBlock(
            "frozen_candidates",
            "7 個凍結候選",
            frozen_columns,
            frozen_rows,
            _api_safe_reason(frozen_error) if frozen_error is not None else None,
        ),
    )

    sections = [
        "",
        *weekly_lines,
        "",
        *immediate_lines,
        "",
        *frozen_lines,
    ]
    return ForwardSourceSummary(
        "\n".join(sections).rstrip(),
        tuple(failures),
        sources,
        _draw_through(database, as_of),
    )
