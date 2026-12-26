# ruff: noqa: RUF001

from __future__ import annotations

import json
import sqlite3
import subprocess
from datetime import date
from pathlib import Path

import pytest
from tools import msa_weekly_forward_sources

from lottolab.application.holdout.promotion import DrawReadMode, reserved_draw_ids
from lottolab.application.holdout.read_guard import HoldoutReadError


def test_draw_through_refuses_reserved_issue_even_if_sql_bound_is_broken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "draws.sqlite3"
    holdout_draw = next(iter(reserved_draw_ids("BIG_LOTTO")[0]))
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE draws (lottery_type TEXT, draw_number TEXT, draw_date TEXT)"
        )
        connection.execute(
            "INSERT INTO draws VALUES (?, ?, ?)",
            ("BIG_LOTTO", str(holdout_draw), "2026-12-25"),
        )

    def broken_unlimited_bound(_lottery: str, _mode: DrawReadMode) -> int:
        return 999999999

    monkeypatch.setattr(
        msa_weekly_forward_sources, "draw_upper_bound", broken_unlimited_bound
    )

    with pytest.raises(HoldoutReadError, match="holdout draw"):
        msa_weekly_forward_sources._draw_through(  # pyright: ignore[reportPrivateUsage]
            database, date(2026, 12, 25)
        )


def test_collect_forward_sources_uses_one_database_and_keeps_sources_separate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "draws.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE draws (lottery_type TEXT, draw_number TEXT, draw_date TEXT)"
        )
        connection.executemany(
            "INSERT INTO draws VALUES (?, ?, ?)",
            [
                ("BIG_LOTTO", "115000010", "2026-12-25"),
                ("DAILY_539", "115000100", "2026-12-25"),
                ("POWER_LOTTO", "114000064", "2026-12-25"),
            ],
        )
    def fake_draw_upper_bound(lottery: str, _mode: DrawReadMode) -> int:
        return {
            "BIG_LOTTO": 115000011,
            "DAILY_539": 115000102,
            "POWER_LOTTO": 114000065,
        }[lottery]

    monkeypatch.setattr(msa_weekly_forward_sources, "draw_upper_bound", fake_draw_upper_bound)
    loop_root = tmp_path / "loop"
    loop_root.mkdir()
    run_root = tmp_path / "run"
    run_root.mkdir()
    worktree_root = Path(__file__).resolve().parents[2]
    commands: list[list[str]] = []

    def runner(
        command: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        tool_name = Path(command[1]).name
        if tool_name == "msa_loop_forward_export.py":
            export_root = Path(command[command.index("--output") + 1])
            records = export_root / "records"
            records.mkdir(parents=True)
            (records / "forecasts.jsonl").write_text(
                json.dumps(
                    {
                        "key": {"forecast_stream_id": "stream-a"},
                        "tickets": [{"main_numbers": [1, 2, 3, 4, 5, 6]}],
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(
                command,
                0,
                json.dumps(
                    {
                        "streams": ["stream-a"],
                        "missing": [
                            {
                                "draw": "115000117",
                                "stream": "stream-a",
                                "reason": "沒有開獎資料",
                            }
                        ],
                    }
                ),
                "",
            )
        if tool_name == "msa_forward_scoreboard.py":
            return subprocess.CompletedProcess(
                command,
                0,
                json.dumps(
                    {
                        "groups": [
                            {
                                "strategy_id": "stream-a",
                                "evaluated_draws": 4,
                                "wins": 1,
                                "missing_draws": 0,
                                "mean_exact_expected_rate": 0.2,
                            }
                        ]
                    }
                ),
                "",
            )
        return subprocess.CompletedProcess(
            command,
            0,
            json.dumps(
                {
                    "candidates": [
                        {
                            "lottery_type": "DAILY_539",
                            "strategy_id": "candidate-a",
                            "successes": 0,
                            "evaluated": 0,
                            "missing": 0,
                            "pending_text": "等開獎",
                            "exact_expectation": None,
                            "random_baseline": 0.2,
                        }
                    ]
                }
            ),
            "",
        )

    registered = {
        "key": {
            "lottery_type": "DAILY_539",
            "target_draw_number": "115000321",
            "forecast_stream_id": "weekly_any_prize_budget_100twd",
        },
        "week_start": "2026-12-28",
        "target_draw_date": "2026-12-28",
        "ticket_count": 1,
    }
    result = msa_weekly_forward_sources.collect_forward_sources(
        database=database,
        loop_root=loop_root,
        run_root=run_root,
        worktree_root=worktree_root,
        records_json=(json.dumps(registered) + "\n").encode(),
        settled_records=(),
        as_of=date(2026, 12, 25),
        runner=runner,
    )

    export_command = next(c for c in commands if c[1].endswith("msa_loop_forward_export.py"))
    scoreboard_command = next(c for c in commands if c[1].endswith("msa_forward_scoreboard.py"))
    frozen_command = next(c for c in commands if c[1].endswith("msa_frozen_candidates_forward.py"))
    assert export_command[export_command.index("--draw-db") + 1] == str(database)
    assert frozen_command[frozen_command.index("--db") + 1] == str(database)
    assert scoreboard_command[scoreboard_command.index("--log-dir") + 1] == str(
        run_root / "immediate-forward-export" / "records"
    )
    assert result.failures == ()
    assert "| BIG_LOTTO | stream-a | 1 | 4 | 0 | 1 | 20.0000% |" in result.sections
    assert "| DAILY_539 | weekly_any_prize_budget_100twd |" in result.sections
    assert "| DAILY_539 | candidate-a | 無（尚無已評估期） |" in result.sections
    assert "以上三個區塊各自統計，不可加總" in result.sections
    assert "同一期不同串流的票面可能重疊" in result.sections
    assert result.draw_through == (
        ("BIG_LOTTO", "115000010"),
        ("DAILY_539", "115000100"),
        ("POWER_LOTTO", "114000064"),
    )
    document = json.loads(
        json.dumps(
            result.as_document(
                generated_at="2026-12-26T10:00:00+08:00", run_mode="preview"
            )
        )
    )
    weekly = document["sources"][0]
    assert isinstance(weekly, dict)
    assert weekly["rows"][0] == [
        "DAILY_539",
        "weekly_any_prize_budget_100twd",
        "1",
        "無（尚無已評估期）",
        "無（尚無已評估期）",
        "0",
        "1",
        "無（尚無已評估期）",
        "11.3973%",
    ]
