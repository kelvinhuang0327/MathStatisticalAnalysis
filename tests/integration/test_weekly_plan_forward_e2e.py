"""Synthetic end to end: weekly list issue -> settle -> weekly report, against hand counts."""

from __future__ import annotations

import json
from datetime import date, datetime
from fractions import Fraction
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfo

import pytest
from tools import msa_forward_scoreboard, msa_forward_settle, msa_forward_weekly_report
from tools import msa_weekly_purchase_plan as plan_cli

from lottolab.application.weekly_purchase_plan import build_week_plan, strategy_version_hash
from lottolab.infrastructure.imports.csv_draws import parse_draw_csv
from lottolab.infrastructure.persistence.draw_schema import LocalDataPaths, initialize_schema
from lottolab.infrastructure.persistence.repositories import SQLiteDrawDataRepository

TAIPEI = ZoneInfo("Asia/Taipei")
MONDAY = date(2026, 12, 21)
BUDGET = 2000
# Sunday noon before the week: the injected clock, never the real one.
ISSUED_AT = datetime(2026, 12, 20, 12, 0, tzinfo=TAIPEI)
HEADER = "LOTTERY_TYPE,DRAW_NUMBER,DRAW_DATE,MAIN_NUMBERS,SPECIAL_NUMBERS,SOURCE_NAME\n"
MON_WIN = (1, 2, 11, 18, 30)  # equals the first Monday ticket: a 5-hit prize
TUE_LOSS = (1, 3, 7, 8, 25)  # shares at most one number with every Tuesday ticket


def _import(paths: LocalDataPaths, rows: list[str]) -> None:
    parsed = parse_draw_csv(HEADER + "".join(rows), filename="synthetic.csv")
    assert parsed.is_valid, parsed.errors
    result = SQLiteDrawDataRepository(paths).apply_valid_import(parsed)
    assert result.inserted_count == len(rows)


def _row(number: str, day: str, numbers: tuple[int, ...]) -> str:
    return f"DAILY_539,{number},{day},{'|'.join(map(str, numbers))},,synthetic\n"


def _json_lines(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_issue_settle_report_matches_hand_counts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    week = build_week_plan(BUDGET, MONDAY)
    purchases = week.purchases
    # Hand view of the plan: 539 Mon and Tue each use the current 20-ticket layout.
    assert [(d.draw_date.day, len(d.tickets)) for d in purchases] == [(21, 20), (22, 20)]
    tue_tickets = [set(t.main_numbers) for t in purchases[1].tickets]
    assert max(len(set(TUE_LOSS) & t) for t in tue_tickets) == 1
    assert purchases[0].tickets[0].main_numbers == MON_WIN
    assert purchases[2].tickets[0].main_numbers == (1, 2, 3, 4, 5)

    draw_dir = tmp_path / "draw-copy"
    paths = LocalDataPaths(draw_dir, draw_dir / "lottolab.db")
    initialize_schema(paths)
    _import(paths, [_row("115000300", "2026-12-19", (2, 9, 16, 23, 30))])
    log_dir = tmp_path / "forward"
    log = log_dir / "weekly-plan.jsonl"
    common = ["--format", "record", "--db", str(paths.database), "--week", "2026-12-21"]

    # Issue: preview by default writes nothing, --write appends two records.
    argv = [*common, "--budget", str(BUDGET), "--log", str(log)]
    assert plan_cli.main(argv, now=ISSUED_AT, commit_reader=lambda: "c" * 40) == 0
    assert len(capsys.readouterr().out.splitlines()) == 2 and not log.exists()
    assert plan_cli.main([*argv, "--write"], now=ISSUED_AT, commit_reader=lambda: "c" * 40) == 0
    assert "wrote 2 records" in capsys.readouterr().out
    issued = _json_lines(log)
    assert [r["target_draw_date"] for r in issued] == ["2026-12-21", "2026-12-22"]
    keys = [cast(dict[str, object], r["key"]) for r in issued]
    assert [k["target_draw_number"] for k in keys] == ["115000301", "115000302"]
    assert all(r["recorded_at"] == "2026-12-20T04:00:00+00:00" for r in issued)

    # Before any draw, settlement finds nothing to score.
    settled_path = log_dir / "weekly-plan-settled.jsonl"
    settle_argv = ["--records", str(log), "--draw-db", str(paths.database)]
    assert msa_forward_settle.main([*settle_argv, "--output", str(settled_path)]) == 0
    assert "settled 0 records; 2 still wait" in capsys.readouterr().err

    # The week's draws arrive; settle again.
    _import(
        paths,
        [
            _row("115000301", "2026-12-21", MON_WIN),
            _row("115000302", "2026-12-22", TUE_LOSS),
        ],
    )
    assert msa_forward_settle.main([*settle_argv, "--output", str(settled_path)]) == 0
    assert "settled 2 records; 0 still wait" in capsys.readouterr().err
    settled = _json_lines(settled_path)
    assert [r["status"] for r in settled] == ["SCORED"] * 2
    assert [r["any_prize"] for r in settled] == [True, False]
    mon_tickets = cast(list[dict[str, object]], settled[0]["tickets"])
    assert mon_tickets[0]["main_hits"] == 5 and mon_tickets[0]["any_prize"] is True
    tue_tickets_settled = cast(list[dict[str, object]], settled[1]["tickets"])
    assert sum(t["any_prize"] is True for t in tue_tickets_settled) == 0
    assert all(cast(int, t["main_hits"]) <= 1 for t in tue_tickets_settled)

    # Weekly report over the log directory (pre-draw and settled files together).
    report_argv = ["--log-dir", str(log_dir), "--format", "json"]
    assert msa_forward_weekly_report.main(report_argv) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["records_used"] == 2 and report["through_week"] == "2026-W52"
    rows = cast(list[dict[str, object]], report["summary"])
    cells = {(r["lottery_type"], r["ticket_count"]): r for r in rows if r.get("status") == "OK"}
    assert set(cells) == {("DAILY_539", 20)}

    # Hand counts. K=20: Mon win + Tue loss -> 1/2 against 81293/82251.
    k20 = cells[("DAILY_539", 20)]
    p20 = Fraction(81293, 82251)
    assert (k20["wins"], k20["evaluated_draws"], k20["missing_draws"]) == (1, 2, 0)
    assert k20["observed_rate_exact"] == "1/2"
    assert k20["theoretical_rate_exact"] == f"{p20.numerator}/{p20.denominator}"
    gap20 = Fraction(1, 2) - p20
    assert k20["gap_exact"] == f"{gap20.numerator}/{gap20.denominator}" == "-80335/164502"

    # The forward scoreboard reads the same directory: 1 win in 2 evaluated draws.
    assert msa_forward_scoreboard.main(["--log-dir", str(log_dir)]) == 0
    board = json.loads(capsys.readouterr().out)
    (group,) = cast(list[dict[str, object]], board["groups"])
    assert group["strategy_version_hash"] == strategy_version_hash(BUDGET)
    assert (group["wins"], group["evaluated_draws"], group["missing_draws"]) == (1, 2, 0)
