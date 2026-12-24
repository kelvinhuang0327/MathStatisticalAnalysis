# ruff: noqa: RUF001

from __future__ import annotations

import json
import sqlite3
import subprocess
from datetime import date
from pathlib import Path

from tools import msa_weekly_forward_sources


def test_collect_forward_sources_uses_one_database_and_keeps_sources_separate(
    tmp_path: Path,
) -> None:
    database = tmp_path / "draws.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE draws (lottery_type TEXT, draw_number TEXT, draw_date TEXT)"
        )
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
    assert "大樂透：無（尚無 2026-12-24 起的可用開獎期）" in result.sections
