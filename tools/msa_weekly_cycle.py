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
from collections.abc import Callable, Sequence
from datetime import date, datetime, timedelta
from fractions import Fraction
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfo

if not __package__:
    _ROOT = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(_ROOT), str(_ROOT / "src")]

from lottolab.research.exact_coverage_baseline import exact_random_portfolio_coverage
from tools import msa_main_freshness, msa_sync_draws, msa_weekly_purchase_plan

TAIPEI = ZoneInfo("Asia/Taipei")
SCRATCH_COMPONENTS = (".task-data", "_scratch")
DEFAULT_OUTPUT_ROOT_NAME = "weekly-cycle"
DEFAULT_RECORDS_NAME = "records.jsonl"

CommandRunner = Callable[..., subprocess.CompletedProcess[str]]


class CycleError(RuntimeError):
    """A cycle step stopped before later tools could run."""

    def __init__(self, step: str, reason: str, command: Sequence[str] | None = None) -> None:
        self.step = step
        self.reason = reason
        self.command = tuple(command or ())
        super().__init__(reason)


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
        raise CycleError(step, f"exit {completed.returncode}: {details}", command)
    return completed.stdout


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
    lines = [
        f"Owner 要做的事：若正式庫有缺口，請在互動終端機執行 `{owner_command}`，並輸入 `y` 確認。",
        "",
        "# 每週前瞻一頁摘要",
        "",
        f"- 私有複本結算來源：{draw_source}",
        "- 本頁只列描述統計；沒有顯著性或策略有效判定。",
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
        lines.extend(_line_table(settled_records))
    else:
        lines.append("目前沒有已結算紀錄。")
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
) -> Path:
    worktree_root = Path(__file__).resolve().parents[1]
    main_root = main_checkout_root(worktree_root)
    output_root = _checked_output_root(output_root, main_root)
    if "B649" in str(records_path).upper():
        raise CycleError("paths", "--records must not contain B649")
    if any(part.lower() == "lotterynew" for part in records_path.resolve().parts):
        raise CycleError("paths", "--records must not contain a LotteryNew directory")
    output_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    observed = datetime.now(TAIPEI)
    run_name = f"run-{observed:%Y%m%dT%H%M%S}-{os.getpid()}-{observed.microsecond:06d}"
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

    sync_command = [
        python,
        str(worktree_root / "tools" / "msa_sync_draws.py"),
        "--official",
        "--database",
        str(database_path),
        "--as-of",
        as_of.isoformat(),
    ]
    sync_preview = _run_step(
        "draw-sync-preview",
        sync_command,
        cwd=worktree_root,
        env=environment,
        run_root=run_root,
        runner=runner,
    )

    clone_database = run_root / "private" / "lottolab.db"
    clone_holder = f"wfc1-weekly-forward-cycle-{run_name.removeprefix('run-')}"
    clone_tool = worktree_root / "tools" / "msa_scratch_clone_guard.py"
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
        _run_step(
            "official-draw-stage",
            fetch_command,
            cwd=worktree_root,
            env=environment,
            run_root=run_root,
            runner=runner,
        )
        stage_database = stage_root / "staged_draws.sqlite3"
        try:
            appended = apply_private_official_stage(
                stage_database,
                clone_database,
                run_root / "private-sync-backups",
            )
        except (OSError, ValueError, RuntimeError) as error:
            raise CycleError("private-draw-sync", str(error)) from error
        (run_root / "private-draw-sync.txt").write_text(
            f"private_clone_appended={appended}\nsource={stage_database}\n", encoding="utf-8"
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

        owner_command = _command_text(
            [python, str(worktree_root / "tools" / "msa_sync_draws.py"), "--official", "--execute"]
        )
        summary = render_summary(
            owner_command=owner_command,
            sync_preview=sync_preview,
            settled_records=settled_records,
            planned_records=planned_records,
            weekly_report=cast(dict[str, object], weekly_report),
            plan_week=week,
            draw_source=f"受控私有複本 {clone_database}；官方資料經 msa_fetch_official_draws 驗證",
            write_result=write_result,
        )
        summary_path = run_root / "weekly-cycle.md"
        summary_path.write_text(summary, encoding="utf-8")
        (run_root / "weekly-report.json").write_text(
            json.dumps(weekly_report, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )
        return summary_path
    finally:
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
        summary_path = run_cycle(
            output_root=output_root,
            records_path=records_path,
            database_path=database_path,
            week=week,
            budgets=args.budget,
            as_of=as_of,
            write=args.write,
            runner=runner,
        )
    except CycleError as error:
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
