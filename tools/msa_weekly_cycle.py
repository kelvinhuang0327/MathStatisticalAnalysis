#!/usr/bin/env python3
# ruff: noqa: RUF001
"""Run the weekly official-draw preview, settlement, registration, and report cycle."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction
from itertools import pairwise
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfo

if not __package__:
    _ROOT = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(_ROOT), str(_ROOT / "src")]

from lottolab.application.holdout.promotion import CUTOVER
from lottolab.domain.draws import LotteryType
from lottolab.infrastructure.taiwan_lottery_draw_provider import DrawProviderTLSVerificationError
from lottolab.research.exact_coverage_baseline import exact_random_portfolio_coverage
from tools import (
    msa_forward_next,
    msa_forward_structural_log,
    msa_main_freshness,
    msa_sync_draws,
    msa_weekly_forward_sources,
    msa_weekly_purchase_plan,
    msa_weekly_registration_deadline,
)

TAIPEI = ZoneInfo("Asia/Taipei")
SCRATCH_COMPONENTS = (".task-data", "_scratch")
DEFAULT_OUTPUT_ROOT_NAME = "weekly-cycle"
DEFAULT_RECORDS_NAME = "records.jsonl"
OFFLINE_FILENAME = "offline-settlement.json"
NOT_CHECKED = "本次未核對官網"
UNREACHABLE_TEXT = {"TLS_VERIFICATION": "官網憑證被攔截（TLS 驗證失敗）", "NETWORK": "連不上官網"}
# Lunar New Year adds draws off the regular weekdays (Big Lotto daily, 539 on Sundays).
# The extras of 2023-2026 all fell between 21 January and 2 March.
NEW_YEAR_WINDOW = ((1, 15), (3, 10))
EXTRA_DRAW_LOTTERIES = (LotteryType.BIG_LOTTO, LotteryType.DAILY_539)

CommandRunner = Callable[..., subprocess.CompletedProcess[str]]


class CycleError(RuntimeError):
    """A cycle step stopped before later tools could run."""

    def __init__(
        self,
        step: str,
        reason: str,
        command: Sequence[str] | None = None,
        *,
        stderr: str = "",
        summary_path: Path | None = None,
    ) -> None:
        self.step = step
        self.reason = reason
        self.command = tuple(command or ())
        self.stderr = stderr
        self.summary_path = summary_path
        super().__init__(reason)


@dataclass(frozen=True)
class DrawGap:
    """One reason the local database cannot vouch for every draw up to the check date."""

    message: str
    first_uncovered: date | None  # None when an earlier check date cannot help


def _date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("date must use YYYY-MM-DD") from error


def main_checkout_root(worktree_root: Path) -> Path:
    result = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=worktree_root,
        capture_output=True,
        check=False,
        text=True,
        timeout=20,
    )
    if result.returncode != 0:
        raise CycleError("repository", result.stderr.strip() or "cannot resolve the main checkout")
    common_dir = Path(result.stdout.strip()).resolve()
    if common_dir.name != ".git":
        raise CycleError("repository", f"unexpected Git common directory: {common_dir}")
    return common_dir.parent


def _checked_output_root(path: Path, main_root: Path) -> Path:
    resolved = path.resolve()
    scratch_root = main_root.joinpath(*SCRATCH_COMPONENTS).resolve()
    if not resolved.is_relative_to(scratch_root) or resolved == scratch_root:
        raise CycleError("paths", f"--output-root must be a child of {scratch_root}")
    if "B649" in str(resolved).upper():
        raise CycleError("paths", "--output-root must not contain B649")
    if any(part.lower() == "lotterynew" for part in resolved.parts):
        raise CycleError("paths", "--output-root must not contain a LotteryNew directory")
    return resolved


def _command_text(command: Sequence[str]) -> str:
    return shlex.join([str(part) for part in command])


def _write_forward_results(run_root: Path, document: dict[str, object]) -> Path:
    """Publish the completed source projection atomically inside this run."""

    destination = run_root / "forward-results.json"
    file_descriptor, temporary_name = tempfile.mkstemp(
        dir=run_root,
        prefix=".forward-results-",
        suffix=".tmp",
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(file_descriptor, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(document, ensure_ascii=False, sort_keys=True, indent=2))
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
    finally:
        if temporary.exists():
            temporary.unlink()
    return destination


def _run_step(
    step: str,
    command: Sequence[str],
    *,
    cwd: Path,
    env: dict[str, str],
    run_root: Path,
    runner: CommandRunner,
) -> str:
    try:
        completed = runner(
            list(command),
            cwd=cwd,
            env=env,
            capture_output=True,
            check=False,
            text=True,
            timeout=180,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise CycleError(step, f"{type(error).__name__}: {error}", command) from error
    (run_root / f"{step}.stdout.txt").write_text(completed.stdout, encoding="utf-8")
    (run_root / f"{step}.stderr.txt").write_text(completed.stderr, encoding="utf-8")
    if completed.returncode != 0:
        details = (
            completed.stderr.strip()
            or completed.stdout.strip()
            or "tool exited without output"
        )
        raise CycleError(
            step, f"exit {completed.returncode}: {details}", command, stderr=completed.stderr
        )
    return completed.stdout


def _unreachable_reason(error: CycleError) -> str | None:
    """Why the official site could not be reached, or None for every other failure."""
    lines = error.stderr.splitlines()
    if error.step == "draw-sync-preview":
        marker = msa_sync_draws.UNREACHABLE_MARKER
        for line in lines:
            if line.startswith(marker):
                return line.removeprefix(marker)
    elif error.step == "official-draw-stage":
        # That tool prints a traceback; its last line names the exception.
        tls = DrawProviderTLSVerificationError
        if any(line.startswith(f"{tls.__module__}.{tls.__qualname__}:") for line in lines):
            return "TLS_VERIFICATION"
    return None


def _days(after: date, through: date) -> Iterator[date]:
    day = after + timedelta(days=1)
    while day <= through:
        yield day
        day += timedelta(days=1)


def local_draw_gaps(
    lottery: LotteryType,
    draws: Sequence[tuple[str, date]],
    *,
    check_date: date,
    now: datetime,
) -> list[DrawGap]:
    """What keeps ``draws`` from proving every draw since the switch date to ``check_date``.

    Period numbers rise by one within a year, so a skipped number is a missing draw.
    After the latest stored draw only the calendar is left: an absent regular draw day
    counts as missing. ``now`` is Taipei time; today's draw is not expected before 20:00.
    """
    name = lottery.value
    ordered = sorted(draws, key=lambda row: (row[1], int(row[0])))
    earlier = [row for row in ordered if row[1] < CUTOVER]
    rows = earlier[-1:] + ordered[len(earlier) :]
    if not rows:
        return [DrawGap(f"{name}：本機沒有開獎資料，無法判斷缺哪些期", None)]
    weekdays = msa_forward_next.SCHEDULES[lottery]
    gaps: list[DrawGap] = []
    for (before_number, before), (number, day) in pairwise(rows):
        first = int(before_number[-6:]) + 1
        if number[:-6] != before_number[:-6]:
            first = 1
            gaps.extend(
                DrawGap(f"{name} {missed}：本機沒有這一期（年底）", None)
                for missed in _days(before, date(before.year, 12, 31))
                if missed.weekday() in weekdays
            )
        missing = [f"{number[:-6]}{sequence:06d}" for sequence in range(first, int(number[-6:]))]
        if missing:
            expected = [
                missed.isoformat()
                for missed in _days(before, day - timedelta(days=1))
                if missed.weekday() in weekdays
            ]
            gaps.append(
                DrawGap(
                    f"{name} 缺期號 {'、'.join(missing)}（{before} 與 {day} 之間；"
                    f"例行開獎日 {'、'.join(expected) or '無法判斷'}）",
                    None,
                )
            )
    for day in _days(rows[-1][1], check_date):
        if day == now.date() and now.time() < msa_forward_next.DRAW_CUTOFF:
            continue
        month_day = (day.month, day.day)
        if day.weekday() in weekdays:
            note = "（今天已過 20:00，可能已開獎）" if day == now.date() else ""
            gaps.append(DrawGap(f"{name} {day}：本機沒有這一期{note}", day))
        elif (
            lottery in EXTRA_DRAW_LOTTERIES
            and NEW_YEAR_WINDOW[0] <= month_day <= NEW_YEAR_WINDOW[1]
        ):
            gaps.append(DrawGap(f"{name} {day}：春節期間可能加開，本機無法判斷是否開獎", day))
    return gaps


def require_complete_local_draws(
    database: Path,
    *,
    check_date: date,
    now: datetime,
    loader: msa_forward_next.DrawLoader,
) -> None:
    """Stop unless the local copy holds every draw of all three lotteries to ``check_date``."""
    gaps: list[DrawGap] = []
    for lottery in msa_forward_next.SCHEDULES:
        try:
            draws = [(row.draw_number, row.draw_date) for row in loader(database, lottery)]
            gaps.extend(local_draw_gaps(lottery, draws, check_date=check_date, now=now))
        except (OSError, ValueError, RuntimeError) as error:
            raise CycleError(
                "local-draw-completeness", f"cannot check {lottery.value}: {error}"
            ) from error
    if not gaps:
        return
    reason = f"本機開獎庫無法證明到 {check_date} 為止每一期都在：" + "".join(
        f"\n  - {gap.message}" for gap in gaps
    )
    uncovered = [gap.first_uncovered for gap in gaps if gap.first_uncovered is not None]
    if len(uncovered) == len(gaps):
        complete = min(uncovered) - timedelta(days=1)
        reason += (
            f"\n本機完整到 {complete}；若只要結算到那一天，可加 --local-through {complete}"
            "（之後的期別保持待開獎）。"
        )
    raise CycleError("local-draw-completeness", reason)


def _offline_runs(output_root: Path) -> list[Path]:
    return sorted(output_root.glob(f"run-*/{OFFLINE_FILENAME}"))


def _write_offline_settlement(
    path: Path,
    *,
    reason: str,
    check_date: date,
    created_at: datetime,
    database_sha256: str,
    settled_records: Sequence[dict[str, object]],
) -> None:
    """Keep the draws an unchecked settlement used, so a later run can compare them."""
    fields = (
        "key",
        "status",
        "draw_date",
        "winning_main_numbers",
        "winning_special_number",
        "any_prize",
        "actual_draws",
    )
    document = {
        "official_check": "NOT_CHECKED",
        "reason": reason,
        "check_date": check_date.isoformat(),
        "created_at": created_at.isoformat(),
        "formal_database_sha256": database_sha256,
        "settlements": [{name: record.get(name) for name in fields} for record in settled_records],
    }
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(document, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)


def _used_draws(
    settlement: dict[str, object],
) -> list[tuple[str, str, tuple[int, ...] | None, tuple[int, ...]]]:
    """(period, date, main numbers or None, special numbers) one settlement relied on."""
    key = cast(dict[str, object], settlement["key"])
    main = settlement.get("winning_main_numbers")
    if isinstance(main, list):
        special = settlement.get("winning_special_number")
        return [
            (
                str(key["target_draw_number"]),
                str(settlement["draw_date"]),
                tuple(sorted(cast(list[int], main))),
                () if special is None else (cast(int, special),),
            )
        ]
    observed = cast(list[dict[str, object]], settlement.get("actual_draws") or [])
    return [(str(row["draw_number"]), str(row["draw_date"]), None, ()) for row in observed]


def recheck_offline_settlements(output_root: Path, stage_database: Path) -> list[str]:
    """Compare what earlier unchecked settlements used with this run's official data."""
    runs = _offline_runs(output_root)
    if not runs:
        return []
    official = msa_sync_draws.load_official_source(stage_database)
    matched: set[str] = set()
    differing: set[str] = set()
    outside: set[str] = set()
    unreadable: list[str] = []
    for path in runs:
        try:
            document = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
            for settlement in cast(list[dict[str, object]], document["settlements"]):
                key = cast(dict[str, object], settlement["key"])
                lottery = str(key["lottery_type"])
                stream = str(key.get("forecast_stream_id", ""))
                for number, day, main, special in _used_draws(settlement):
                    label = f"{lottery} {number}（{stream}）"
                    draw = official.get((lottery, number))
                    if draw is None:
                        outside.add(label)
                    elif draw.date == day and (
                        main is None
                        or (tuple(sorted(draw.main)), tuple(draw.special)) == (main, special)
                    ):
                        matched.add(label)
                    else:
                        used = "" if main is None else f" {list(main)} {list(special)}"
                        differing.add(
                            f"{label}：當時用 {day}{used}，官方 "
                            f"{draw.date} {list(draw.main)} {list(draw.special)}"
                        )
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            unreadable.append(f"- 無法讀取 {path}：{error}")
    return [
        f"- 一致 {len(matched)} 筆；需要更正 {len(differing)} 筆；"
        f"超出本次官網覆核範圍 {len(outside)} 筆",
        *(f"- 需要更正：{line}" for line in sorted(differing)),
        *(f"- 未能覆核：{line}" for line in sorted(outside)),
        *unreadable,
    ]


def _note_offline_history(error: CycleError, output_root: Path) -> None:
    """On a data failure, point at the unchecked settlements that may be affected."""
    runs = _offline_runs(output_root)
    if not runs or _unreachable_reason(error) is not None:
        return
    error.reason += (
        f"\n先前有 {len(runs)} 次{NOT_CHECKED}的結算，所用期號與號碼在 "
        f"{output_root}/run-*/{OFFLINE_FILENAME}，請與上面的期號對照。"
    )
    error.args = (error.reason,)


def _jsonl(text: str, source: str) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            document = json.loads(line)
        except json.JSONDecodeError as error:
            raise CycleError(source, f"invalid JSON on line {line_number}: {error}") from error
        if not isinstance(document, dict):
            raise CycleError(source, f"line {line_number} is not a JSON object")
        records.append(cast(dict[str, object], document))
    return records


def _snapshot(path: Path) -> tuple[int, int, str]:
    metadata = path.stat()
    return metadata.st_size, metadata.st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest()


def _exact_text(value: object) -> str:
    if isinstance(value, dict):
        fraction = cast(dict[str, object], value)
        numerator = fraction.get("numerator")
        denominator = fraction.get("denominator")
        if numerator is not None and denominator is not None:
            if isinstance(numerator, (int, str)) and isinstance(denominator, (int, str)):
                try:
                    rate = float(numerator) / float(denominator)
                except (ValueError, ZeroDivisionError):
                    return f"{numerator}/{denominator}"
                return f"{rate:.4%} ({numerator}/{denominator})"
            return f"{numerator}/{denominator}"
    return "未提供"


def _percent(value: object) -> str:
    if value is None:
        return "未提供"
    if isinstance(value, Fraction):
        return f"{float(value):.4%}"
    if isinstance(value, (float, int)):
        return f"{value:.4%}"
    text = str(value)
    try:
        number = float(text)
    except ValueError:
        return text
    return f"{number:.4%}"


def random_baseline_probability(lottery: str, ticket_count: int) -> Fraction | None:
    if type(ticket_count) is not int or ticket_count < 1:
        return None
    if lottery == "DAILY_539":
        return exact_random_portfolio_coverage(39, 5, 2, ticket_count)
    if lottery == "BIG_LOTTO":
        from lottolab.application.biglotto_layout_catalog import (
            OFFICIAL_ANY_PRIZE,
            random_win_probability,
        )

        return random_win_probability(OFFICIAL_ANY_PRIZE, ticket_count)
    if lottery == "POWER_LOTTO":
        from lottolab.application.other_lottery_win_probability_audit import (
            random_win_probability,
        )

        return random_win_probability(lottery, ticket_count)
    return None


def _line_table(
    records: Sequence[dict[str, object]],
    result_note: str = "",
) -> list[str]:
    lines = [
        "| 彩種 | 開獎日／期號 | 票數 | 結果 | 精確期望 | 隨機基準 |",
        "|---|---|---:|---|---:|---:|",
    ]
    for record in records:
        key = record.get("key")
        key_object = cast(dict[str, object], key) if isinstance(key, dict) else {}
        lottery = str(key_object.get("lottery_type", "未知"))
        ticket_count = record.get("ticket_count")
        count = ticket_count if isinstance(ticket_count, int) else 0
        draw_date = record.get("target_draw_date", record.get("draw_date", "未知"))
        draw_number = key_object.get("target_draw_number", "未知")
        won = record.get("any_prize")
        if won is True:
            result = "是"
        elif won is False:
            result = "否"
        else:
            result = "待開獎"
        if won is not None:
            result += result_note
        baseline = random_baseline_probability(lottery, count)
        lines.append(
            f"| {lottery} | {draw_date}／{draw_number} | {count} | {result} | "
            f"{_exact_text(record.get('exact_portfolio_probability'))} | {_percent(baseline)} |"
        )
    return lines


def render_summary(
    *,
    owner_command: str,
    sync_preview: str,
    settled_records: Sequence[dict[str, object]],
    planned_records: Sequence[dict[str, object]],
    weekly_report: dict[str, object],
    plan_week: date,
    draw_source: str,
    write_result: str,
    unchecked_reason: str | None = None,
    check_date: date | None = None,
    recheck_lines: Sequence[str] = (),
    next_registration_line: str | None = None,
    forward_sections: str = "",
    source_failures: Sequence[str] = (),
) -> str:
    report_rows_value = weekly_report.get("summary", [])
    all_report_rows = (
        cast(list[dict[str, object]], report_rows_value)
        if isinstance(report_rows_value, list)
        else []
    )
    report_rows = [
        row
        for row in all_report_rows
        if any(
            type(row.get(key)) is int and cast(int, row[key]) > 0
            for key in ("evaluated_draws", "missing_draws")
        )
    ]
    action = f"若正式庫有缺口，請在互動終端機執行 `{owner_command}`，並輸入 `y` 確認。"
    unchecked_lines: list[str] = []
    if unchecked_reason is not None:
        why = UNREACHABLE_TEXT.get(unchecked_reason, unchecked_reason)
        action = f"{NOT_CHECKED}（{why}）；連得上官網時請再跑一次本流程覆核。{action}"
        unchecked_lines.append(
            f"- **{NOT_CHECKED}**：{why}。結算與期號只依本機開獎庫；"
            f"本機到 {check_date} 為止沒有缺期。"
        )
    lines: list[str] = []
    if source_failures:
        lines.append(
            "前瞻來源未算到："
            + "；".join(source_failures)
            + "；登記已完成，不用重登。"
        )
    else:
        lines.append(f"Owner 要做的事：{action}")
    if next_registration_line is not None:
        lines.append(next_registration_line)
    if source_failures:
        lines.append(f"Owner 要做的事：{action}")
    lines += [
        "",
        "# 每週前瞻一頁摘要",
        "",
        f"- 私有複本結算來源：{draw_source}",
        "- 本頁只列描述統計；沒有顯著性或策略有效判定。",
        *unchecked_lines,
        "",
        "## 開獎缺口與正式庫同步預覽",
        "",
        "```text",
        *sync_preview.rstrip().splitlines(),
        "```",
        "",
        "## 已結算紀錄",
        "",
    ]
    if settled_records:
        note = "" if unchecked_reason is None else "（未核對官網）"
        lines.extend(_line_table(settled_records, note))
    else:
        lines.append("目前沒有已結算紀錄。")
    if recheck_lines:
        lines += ["", "## 先前未核對官網的結算覆核", "", *recheck_lines]
    lines += [
        "",
        "## 下週登記",
        "",
        f"- 週起始日：{plan_week.isoformat()}",
        f"- 模式：{write_result}",
        "",
    ]
    if planned_records:
        lines.extend(_line_table(planned_records))
    else:
        lines.append("本週計畫沒有可登記的購買期別。")
    lines += ["", "## 累計成功期數／評估期數", ""]
    if report_rows:
        lines += [
            "| 彩種 | 票數 | 成功／評估 | 缺漏 | 實際成功率 | 平均精確期望 | 隨機基準 |",
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
        for row in report_rows:
            lottery = row.get("lottery_type")
            ticket_count = row.get("ticket_count")
            random_baseline = (
                random_baseline_probability(lottery, ticket_count)
                if isinstance(lottery, str) and type(ticket_count) is int
                else None
            )
            lines.append(
                f"| {lottery if isinstance(lottery, str) else '未知'} | "
                f"{ticket_count if type(ticket_count) is int else '未知'} | "
                f"{row.get('wins', 0)}／{row.get('evaluated_draws', 0)} | "
                f"{row.get('missing_draws', 0)} | {_percent(row.get('observed_rate'))} | "
                f"{_percent(row.get('theoretical_rate'))} | {_percent(random_baseline)} |"
            )
    else:
        lines.append("週報沒有可彙總的觀測。")
    lines.append("")
    if forward_sections:
        lines.extend(forward_sections.strip().splitlines())
        lines.append("")
    return "\n".join(lines)


def apply_private_official_stage(
    stage_database: Path, clone_database: Path, scratch_root: Path
) -> int:
    source = msa_sync_draws.load_official_source(stage_database)
    capture = io.StringIO()
    with contextlib.redirect_stdout(capture):
        count, _backup = msa_sync_draws.execute_sync(
            source,
            clone_database,
            scratch_root,
            confirm=lambda _prompt: True,
            source_path=stage_database,
            source_name=msa_sync_draws.OFFICIAL_API_SOURCE_NAME,
            source_sha256=msa_sync_draws.hash_source_file_sha256(stage_database),
        )
    return count


def next_registration_week(records: bytes, plan_week: date) -> date:
    """Return the first unregistered Monday using the weekly cycle's rule."""
    registered_weeks: set[date] = set()
    for record in _jsonl(records.decode("utf-8"), "records"):
        value = record.get("week_start")
        if type(value) is str:
            try:
                registered_weeks.add(date.fromisoformat(value))
            except ValueError:
                continue
    return msa_weekly_registration_deadline.next_unregistered_week(registered_weeks, plan_week)


def _next_registration_deadline(records: bytes, plan_week: date) -> str:
    next_week = next_registration_week(records, plan_week)
    return f"下一次最晚登記：{next_week.isoformat()}（週一 20:00，台北時間）"


def _preview_records_from_read_only_database(
    database: Path,
    *,
    week: date,
    budgets: Sequence[int],
    observed: datetime,
    draw_loader: msa_forward_next.DrawLoader | None,
    worktree_root: Path,
) -> list[dict[str, object]]:
    """Build the usual preview records through the shared planner without a DB copy."""

    weeks = [msa_weekly_purchase_plan.build_week_plan(budget, week) for budget in budgets]
    projection_starts: dict[str, tuple[str, date]] = {}
    draw_numbers = msa_weekly_purchase_plan.draw_numbers(
        database,
        weeks,
        loader=draw_loader or msa_forward_structural_log.load_draws,
        closed_dates=(),
        now=observed,
        project_numbering=True,
        projection_starts=projection_starts,
    )
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=worktree_root,
            capture_output=True,
            check=False,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        source_commit = None
    else:
        source_commit = completed.stdout.strip() if completed.returncode == 0 else None
    recorded_at = observed.astimezone(UTC).isoformat()
    return [
        record
        for planned_week in weeks
        for record in msa_weekly_purchase_plan.forward_records(
            planned_week,
            draw_numbers,
            recorded_at=recorded_at,
            source_commit=source_commit,
            numbering_projection_starts=projection_starts,
        )
    ]


def run_cycle(
    *,
    output_root: Path,
    records_path: Path,
    database_path: Path,
    week: date,
    budgets: Sequence[int],
    as_of: date,
    write: bool,
    runner: CommandRunner = subprocess.run,
    local_draws_if_unreachable: bool = False,
    draw_loader: msa_forward_next.DrawLoader | None = None,
    now: datetime | None = None,
    local_through: date | None = None,
    read_only_local_preview: bool = False,
) -> Path:
    worktree_root = Path(__file__).resolve().parents[1]
    main_root = main_checkout_root(worktree_root)
    output_root = _checked_output_root(output_root, main_root)
    if "B649" in str(records_path).upper():
        raise CycleError("paths", "--records must not contain B649")
    if any(part.lower() == "lotterynew" for part in records_path.resolve().parts):
        raise CycleError("paths", "--records must not contain a LotteryNew directory")
    if read_only_local_preview and write:
        raise CycleError("arguments", "read-only local preview cannot register records")
    if read_only_local_preview and local_draws_if_unreachable:
        raise CycleError(
            "arguments",
            "read-only local preview cannot be combined with the unreachable-site fallback",
        )
    if read_only_local_preview:
        official_database = main_root / "data" / "databases" / "lottolab.db"
        if database_path.resolve() != official_database.resolve():
            raise CycleError(
                "paths", "read-only local preview must use the official project draw database"
            )
    output_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    started = datetime.now(TAIPEI)
    observed = started if now is None else now.astimezone(TAIPEI)
    # Only for the fallback; the official tools keep --as-of, which they reject when it
    # is older than the latest draw on the official page.
    check_date = min(local_through or as_of, observed.date())
    run_name = f"run-{started:%Y%m%dT%H%M%S}-{os.getpid()}-{started.microsecond:06d}"
    run_root = output_root / run_name
    run_root.mkdir(mode=0o700)
    python = sys.executable
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(worktree_root / "src")

    try:
        formal_before = _snapshot(database_path)
    except OSError as error:
        raise CycleError("paths", f"cannot read official draw database: {error}") from error
    records_before = records_path.read_bytes() if records_path.exists() else b""

    unchecked: str | None = None  # set when this run goes on without the official site
    if read_only_local_preview:
        sync_preview = "使用本機開獎庫唯讀預覽；未連線官網或建立複本。"
        (run_root / "draw-sync-preview.stdout.txt").write_text(
            sync_preview + "\n", encoding="utf-8"
        )
        (run_root / "draw-sync-preview.stderr.txt").write_text("", encoding="utf-8")
    else:
        sync_command = [
            python,
            str(worktree_root / "tools" / "msa_sync_draws.py"),
            "--official",
            "--database",
            str(database_path),
            "--as-of",
            as_of.isoformat(),
        ]
        try:
            sync_preview = _run_step(
                "draw-sync-preview",
                sync_command,
                cwd=worktree_root,
                env=environment,
                run_root=run_root,
                runner=runner,
            )
        except CycleError as error:
            unchecked = _unreachable_reason(error) if local_draws_if_unreachable else None
            if unchecked is None:
                _note_offline_history(error, output_root)
                raise
            sync_preview = error.stderr

    clone_database = (
        database_path if read_only_local_preview else run_root / "private" / "lottolab.db"
    )
    clone_holder = f"wfc1-weekly-forward-cycle-{run_name.removeprefix('run-')}"
    clone_tool = worktree_root / "tools" / "msa_scratch_clone_guard.py"
    if not read_only_local_preview:
        clone_database.parent.mkdir(mode=0o700)  # the clone guard needs an existing folder
        clone_command = [
            python,
            str(clone_tool),
            "clone",
            "--source",
            str(database_path),
            "--dest",
            str(clone_database),
            "--holder",
            clone_holder,
            "--purpose",
            "weekly forward settlement and next-week numbering",
        ]
        _run_step(
            "private-draw-clone",
            clone_command,
            cwd=worktree_root,
            env=environment,
            run_root=run_root,
            runner=runner,
        )

    try:
        if not read_only_local_preview:
            # The guard leaves the clone 0444; the draw loader and the private sync need 0600.
            try:
                os.chmod(clone_database, 0o600)
            except OSError as error:
                raise CycleError("private-draw-clone", str(error)) from error
        recheck_lines: list[str] = []
        if unchecked is None and not read_only_local_preview:
            stage_root = run_root / "fetch" / ".task-data" / "_scratch" / "official-draws-stage"
            fetch_command = [
                python,
                str(worktree_root / "tools" / "msa_fetch_official_draws.py"),
                "--database",
                str(clone_database),
                "--output-dir",
                str(stage_root),
                "--as-of",
                as_of.isoformat(),
            ]
            try:
                _run_step(
                    "official-draw-stage",
                    fetch_command,
                    cwd=worktree_root,
                    env=environment,
                    run_root=run_root,
                    runner=runner,
                )
            except CycleError as error:
                unchecked = _unreachable_reason(error) if local_draws_if_unreachable else None
                if unchecked is None:
                    _note_offline_history(error, output_root)
                    raise
            else:
                stage_database = stage_root / "staged_draws.sqlite3"
                try:
                    appended = apply_private_official_stage(
                        stage_database,
                        clone_database,
                        run_root / "private-sync-backups",
                    )
                    recheck_lines = recheck_offline_settlements(output_root, stage_database)
                except (OSError, ValueError, RuntimeError) as error:
                    raise CycleError("private-draw-sync", str(error)) from error
                (run_root / "private-draw-sync.txt").write_text(
                    f"private_clone_appended={appended}\nsource={stage_database}\n",
                    encoding="utf-8",
                )
        if unchecked is not None:
            require_complete_local_draws(
                clone_database,
                check_date=check_date,
                now=observed,
                loader=draw_loader or msa_forward_structural_log.load_draws,
            )

        settlement_dir = run_root / "settlement"
        settlement_dir.mkdir(mode=0o700)
        settlement_path = settlement_dir / "settled.jsonl"
        settle_command = [
            python,
            str(worktree_root / "tools" / "msa_forward_settle.py"),
            "--records",
            str(records_path),
            "--draw-db",
            str(clone_database),
            "--output",
            str(settlement_path),
        ]
        _run_step(
            "settlement",
            settle_command,
            cwd=worktree_root,
            env=environment,
            run_root=run_root,
            runner=runner,
        )
        settled_records = _jsonl(settlement_path.read_text(encoding="utf-8"), "settlement")
        if unchecked is not None:
            _write_offline_settlement(
                run_root / OFFLINE_FILENAME,
                reason=unchecked,
                check_date=check_date,
                created_at=observed,
                database_sha256=formal_before[2],
                settled_records=settled_records,
            )

        plan_command = [
            python,
            str(worktree_root / "tools" / "msa_weekly_purchase_plan.py"),
            "--format",
            "record",
            "--project-numbering",
            "--db",
            str(clone_database),
            "--week",
            week.isoformat(),
            "--budget",
            *[str(budget) for budget in budgets],
            "--log",
            str(records_path),
        ]
        if read_only_local_preview:
            try:
                planned_for_week = _preview_records_from_read_only_database(
                    database_path,
                    week=week,
                    budgets=budgets,
                    observed=observed,
                    draw_loader=draw_loader,
                    worktree_root=worktree_root,
                )
            except (OSError, ValueError, msa_weekly_purchase_plan.InputError) as error:
                raise CycleError("next-week-preview", str(error), plan_command) from error
            plan_stdout = "".join(
                json.dumps(record, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n"
                for record in planned_for_week
            )
            (run_root / "next-week-preview.stdout.txt").write_text(
                plan_stdout, encoding="utf-8"
            )
            (run_root / "next-week-preview.stderr.txt").write_text(
                "read-only local preview; shared purchase planner\n", encoding="utf-8"
            )
        else:
            plan_stdout = _run_step(
                "next-week-preview",
                plan_command,
                cwd=worktree_root,
                env=environment,
                run_root=run_root,
                runner=runner,
            )
        planned_records = _jsonl(plan_stdout, "next-week-preview")
        write_result = "預覽；records.jsonl 未變"
        if write:
            try:
                written, skipped = msa_weekly_purchase_plan.append_records(
                    records_path,
                    planned_records,
                    reject_week_start=week.isoformat(),
                )
            except (OSError, ValueError, msa_weekly_purchase_plan.InputError) as error:
                raise CycleError("next-week-registration", str(error), plan_command) from error
            write_result = f"已追加 {written} 筆；已略過 {skipped} 筆"

        report_command = [
            python,
            str(worktree_root / "tools" / "msa_forward_weekly_report.py"),
            "--log-dir",
            str(settlement_dir),
            "--format",
            "json",
        ]
        report_text = _run_step(
            "weekly-report",
            report_command,
            cwd=worktree_root,
            env=environment,
            run_root=run_root,
            runner=runner,
        )
        try:
            weekly_report = json.loads(report_text)
        except json.JSONDecodeError as error:
            raise CycleError(
                "weekly-report",
                f"tool returned invalid JSON: {error}",
                report_command,
            ) from error
        if not isinstance(weekly_report, dict):
            raise CycleError(
                "weekly-report",
                "tool returned a non-object JSON document",
                report_command,
            )

        if not write and records_path.exists() and records_path.read_bytes() != records_before:
            raise CycleError("read-only-check", "records.jsonl changed during preview")
        try:
            formal_after = _snapshot(database_path)
        except OSError as error:
            raise CycleError(
                "read-only-check", f"cannot recheck official database: {error}"
            ) from error
        if formal_after != formal_before:
            raise CycleError("read-only-check", "official draw database changed during the cycle")

        records_after_registration = records_path.read_bytes() if records_path.exists() else b""
        source_failures: list[str] = []
        forward_sections = ""
        source_summary: msa_weekly_forward_sources.ForwardSourceSummary
        try:
            source_summary = msa_weekly_forward_sources.collect_forward_sources(
                database=clone_database,
                loop_root=main_root.parent
                / ".task-data"
                / "B649_OPERATIONAL_PREDICTION_LOOP_R1",
                run_root=run_root,
                worktree_root=worktree_root,
                records_json=records_after_registration,
                settled_records=settled_records,
                as_of=as_of,
                runner=runner,
            )
            forward_sections = source_summary.sections
            source_failures = list(source_summary.failures)
        except Exception as error:
            source_failures.append(
                f"前瞻來源彙整：執行錯誤（{type(error).__name__}）；診斷資料在 {run_root}"
            )
            forward_sections = "\n".join(
                (
                    "## 來源一：每週登記",
                    "",
                    "來源未算到；欄位無法提供。",
                    "",
                    "## 來源二：即時預測排程",
                    "",
                    "來源未算到；欄位無法提供。",
                    "",
                    "## 來源三：7 個凍結候選",
                    "",
                    "來源未算到；欄位無法提供。",
                )
            )
            detail = f"來源彙整失敗（{type(error).__name__}）"
            source_summary = msa_weekly_forward_sources.ForwardSourceSummary(
                sections=forward_sections,
                failures=tuple(source_failures),
                sources=(
                    msa_weekly_forward_sources.ForwardSourceBlock(
                        "weekly_registration", "每週登記", (), (), detail
                    ),
                    msa_weekly_forward_sources.ForwardSourceBlock(
                        "immediate_schedule", "即時預測排程", (), (), detail
                    ),
                    msa_weekly_forward_sources.ForwardSourceBlock(
                        "frozen_candidates", "7 個凍結候選", (), (), detail
                    ),
                ),
                draw_through=(),
            )
        if not write and records_path.exists() and records_path.read_bytes() != records_before:
            raise CycleError(
                "read-only-check", "records.jsonl changed while collecting forward sources"
            )
        try:
            formal_after_sources = _snapshot(database_path)
        except OSError as error:
            raise CycleError(
                "read-only-check", f"cannot recheck official database: {error}"
            ) from error
        if formal_after_sources != formal_before:
            raise CycleError(
                "read-only-check", "official draw database changed while collecting sources"
            )

        owner_command = (
            "本次未執行開獎資料寫入指令"
            if read_only_local_preview
            else _command_text(
                [
                    python,
                    str(worktree_root / "tools" / "msa_sync_draws.py"),
                    "--official",
                    "--execute",
                ]
            )
        )
        if read_only_local_preview:
            draw_source = "本機正式開獎庫唯讀；未連線官網核對"
            cast(dict[str, object], weekly_report)["official_check"] = "NOT_CHECKED"
        else:
            draw_source = f"受控私有複本 {clone_database}；官方資料經 msa_fetch_official_draws 驗證"
        if unchecked is not None:
            draw_source = f"受控私有複本 {clone_database}；只用本機開獎庫，{NOT_CHECKED}"
            cast(dict[str, object], weekly_report)["official_check"] = "NOT_CHECKED"
        summary = render_summary(
            owner_command=owner_command,
            sync_preview=sync_preview,
            settled_records=settled_records,
            planned_records=planned_records,
            weekly_report=cast(dict[str, object], weekly_report),
            plan_week=week,
            draw_source=draw_source,
            write_result=write_result,
            unchecked_reason=unchecked,
            check_date=check_date,
            recheck_lines=recheck_lines,
            next_registration_line=_next_registration_deadline(
                records_after_registration, week
            ),
            forward_sections=forward_sections,
            source_failures=source_failures,
        )
        summary_path = run_root / "weekly-cycle.md"
        summary_path.write_text(summary, encoding="utf-8")
        (run_root / "weekly-report.json").write_text(
            json.dumps(weekly_report, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )
        generated_at = datetime.now(TAIPEI).isoformat(timespec="seconds")
        _write_forward_results(
            run_root,
            source_summary.as_document(
                generated_at=generated_at,
                run_mode="registered" if write else "preview",
            ),
        )
        if source_failures:
            raise CycleError(
                "forward-sources",
                "; ".join(source_failures),
                summary_path=summary_path,
            )
        return summary_path
    finally:
        if not read_only_local_preview:
            release_command = [
                python,
                str(clone_tool),
                "release",
                "--clone",
                str(clone_database),
                "--holder",
                clone_holder,
            ]
            release = runner(
                release_command,
                cwd=worktree_root,
                env=environment,
                capture_output=True,
                check=False,
                text=True,
                timeout=180,
            )
            (run_root / "clone-release.txt").write_text(
                release.stdout + release.stderr, encoding="utf-8"
            )
            if release.returncode != 0:
                print(
                    f"WARNING: clone holder release failed for {clone_database}: "
                    f"{release.stderr.strip() or release.stdout.strip()}",
                    file=sys.stderr,
                )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--database", type=Path, help="official project draw database")
    parser.add_argument("--records", type=Path, help="forward records JSONL")
    parser.add_argument("--output-root", type=Path, help="task scratch output root")
    parser.add_argument("--week", type=_date, help="Monday date for the week to register")
    parser.add_argument("--budget", type=int, nargs="+", default=[100, 300, 500, 1000])
    parser.add_argument("--as-of", type=_date, help="official draw preview end date")
    parser.add_argument("--write", action="store_true", help="append next-week records once")
    parser.add_argument(
        "--read-only-local-preview",
        action="store_true",
        help=(
            "use the local official draw database read-only, without network access or a copy; "
            "cannot be combined with --write"
        ),
    )
    parser.add_argument(
        "--local-draws-if-unreachable",
        action="store_true",
        help=(
            "only when the official site cannot be reached (network or intercepted "
            "certificate): go on with the local draw database after proving no draw is missing"
        ),
    )
    parser.add_argument(
        "--local-through",
        type=_date,
        help=(
            "with --local-draws-if-unreachable: require local draws only up to this date "
            "(default: --as-of); later draws stay waiting"
        ),
    )
    return parser


def main(argv: Sequence[str] | None = None, *, runner: CommandRunner = subprocess.run) -> int:
    invocation_args = list(sys.argv[1:] if argv is None else argv)
    version_status = msa_main_freshness.check_official_tool_version(
        "msa_weekly_cycle", invocation_args, tool_path=Path(__file__)
    )
    if version_status:
        return version_status
    args = _parser().parse_args(argv)
    worktree_root = Path(__file__).resolve().parents[1]
    try:
        main_root = main_checkout_root(worktree_root)
        output_root = args.output_root or (
            main_root / ".task-data" / "_scratch" / DEFAULT_OUTPUT_ROOT_NAME
        )
        records_path = args.records or (
            main_root / ".task-data" / "forward-weekly-any-prize" / DEFAULT_RECORDS_NAME
        )
        database_path = args.database or main_root / "data" / "databases" / "lottolab.db"
        now_day = datetime.now(TAIPEI).date()
        week = args.week or now_day + timedelta(days=7 - now_day.weekday())
        as_of = args.as_of or now_day
        if week.weekday() != 0:
            raise CycleError("arguments", "--week must be a Monday")
        if any(budget < 1 for budget in args.budget):
            raise CycleError("arguments", "--budget values must be positive")
        if args.local_through is not None and not args.local_draws_if_unreachable:
            raise CycleError("arguments", "--local-through needs --local-draws-if-unreachable")
        if args.read_only_local_preview and args.local_draws_if_unreachable:
            raise CycleError(
                "arguments",
                "--read-only-local-preview cannot be combined with --local-draws-if-unreachable",
            )
        summary_path = run_cycle(
            output_root=output_root,
            records_path=records_path,
            database_path=database_path,
            week=week,
            budgets=args.budget,
            as_of=as_of,
            write=args.write,
            runner=runner,
            local_draws_if_unreachable=args.local_draws_if_unreachable,
            local_through=args.local_through,
            read_only_local_preview=args.read_only_local_preview,
        )
    except CycleError as error:
        if error.summary_path is not None:
            print(error.summary_path.read_text(encoding="utf-8"), end="")
            print(f"SUMMARY_PATH={error.summary_path}")
            print(f"STOP at {error.step}: {error.reason}", file=sys.stderr)
            print("登記已完成，不用重登。", file=sys.stderr)
            return 2
        print(f"STOP at {error.step}: {error.reason}", file=sys.stderr)
        if error.command:
            print(f"Failed command: {_command_text(error.command)}", file=sys.stderr)
        rerun = [sys.executable, str(Path(__file__).resolve()), *invocation_args]
        print(f"Rerun command: {_command_text(rerun)}", file=sys.stderr)
        if error.step == "next-week-registration" and "already registered" in error.reason:
            print("Preview the already registered week by removing --write.", file=sys.stderr)
        return 2
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"STOP at cycle: {error}", file=sys.stderr)
        rerun = [sys.executable, str(Path(__file__).resolve()), *invocation_args]
        print(f"Rerun command: {_command_text(rerun)}", file=sys.stderr)
        return 2
    print(summary_path.read_text(encoding="utf-8"), end="")
    print(f"SUMMARY_PATH={summary_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
