# ruff: noqa: RUF001

from __future__ import annotations

import subprocess
from datetime import date
from pathlib import Path

import pytest
from tools import msa_sync_draws, msa_weekly_cycle


def test_network_failure_stops_cycle_before_clone_or_settlement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    main_root = tmp_path / "main"
    scratch_root = main_root / ".task-data" / "_scratch"
    scratch_root.mkdir(parents=True)
    database = main_root / "data" / "databases" / "lottolab.db"
    database.parent.mkdir(parents=True)
    database.write_bytes(b"official draw database snapshot")
    records = main_root / ".task-data" / "forward-weekly-any-prize" / "records.jsonl"
    records.parent.mkdir(parents=True)
    records.write_text("{}\n", encoding="utf-8")

    def fake_main_root(_root: Path) -> Path:
        return main_root

    monkeypatch.setattr(msa_weekly_cycle, "main_checkout_root", fake_main_root)

    calls: list[list[str]] = []

    def fail_network(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        return subprocess.CompletedProcess(command, 1, "", "network unreachable")

    with pytest.raises(msa_weekly_cycle.CycleError, match="network unreachable") as error:
        msa_weekly_cycle.run_cycle(
            output_root=scratch_root / "weekly-cycle",
            records_path=records,
            database_path=database,
            week=date(2026, 12, 28),
            budgets=(100,),
            as_of=date(2026, 12, 23),
            write=False,
            runner=fail_network,
        )

    assert error.value.step == "draw-sync-preview"
    assert len(calls) == 1
    assert database.read_bytes() == b"official draw database snapshot"
    assert records.read_text(encoding="utf-8") == "{}\n"


def test_private_official_sync_writes_only_the_clone_and_accepts_already_synced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage = tmp_path / "staged_draws.sqlite3"
    stage.write_bytes(b"stage")
    formal = tmp_path / "formal.db"
    formal.write_bytes(b"formal")
    clone = tmp_path / "private" / "lottolab.db"
    clone.parent.mkdir()
    clone.write_bytes(b"clone")
    sync_results = iter((2, 0))
    targets: list[Path] = []

    def fake_load_official(_path: Path) -> dict[tuple[str, str], msa_sync_draws.Draw]:
        return {}

    monkeypatch.setattr(msa_sync_draws, "load_official_source", fake_load_official)

    def fake_execute(
        _source: object,
        target: Path,
        _scratch: Path,
        **_kwargs: object,
    ) -> tuple[int, Path | None]:
        targets.append(target)
        count = next(sync_results)
        if count:
            target.write_bytes(b"clone with verified official updates")
        return count, None

    monkeypatch.setattr(msa_sync_draws, "execute_sync", fake_execute)
    assert msa_weekly_cycle.apply_private_official_stage(stage, clone, tmp_path / "backup") == 2
    first_clone = clone.read_bytes()
    assert first_clone == b"clone with verified official updates"
    assert msa_weekly_cycle.apply_private_official_stage(stage, clone, tmp_path / "backup") == 0
    assert clone.read_bytes() == first_clone
    assert formal.read_bytes() == b"formal"
    assert targets == [clone, clone]


def test_preview_cycle_runs_all_steps_and_keeps_formal_inputs_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    main_root = tmp_path / "main"
    scratch_root = main_root / ".task-data" / "_scratch"
    scratch_root.mkdir(parents=True)
    database = main_root / "data" / "databases" / "lottolab.db"
    database.parent.mkdir(parents=True)
    database.write_bytes(b"official snapshot")
    records = main_root / ".task-data" / "forward-weekly-any-prize" / "records.jsonl"
    records.parent.mkdir(parents=True)
    records.write_text("pre-draw record\n", encoding="utf-8")
    original_database = database.read_bytes()
    original_records = records.read_bytes()

    def fake_main_root(_root: Path) -> Path:
        return main_root

    monkeypatch.setattr(msa_weekly_cycle, "main_checkout_root", fake_main_root)
    def apply_stage_without_writes(
        _stage: Path, _clone: Path, _scratch_root: Path
    ) -> int:
        return 0

    monkeypatch.setattr(
        msa_weekly_cycle, "apply_private_official_stage", apply_stage_without_writes
    )
    calls: list[str] = []

    def successful_tool(
        command: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        tool_name = Path(command[1]).name
        calls.append(tool_name)
        if command[2:3] == ["clone"]:
            tool_name = "clone"
            calls[-1] = tool_name
            clone = Path(command[command.index("--dest") + 1])
            clone.parent.mkdir(parents=True, exist_ok=True)
            clone.write_bytes(b"private clone")
        elif tool_name == "msa_fetch_official_draws.py":
            stage = Path(command[command.index("--output-dir") + 1])
            stage.mkdir(parents=True, exist_ok=True)
            (stage / "staged_draws.sqlite3").write_bytes(b"official stage")
        elif tool_name == "msa_forward_settle.py":
            settlement = Path(command[command.index("--output") + 1])
            settlement.write_text(
                '{"key":{"lottery_type":"DAILY_539","target_draw_number":"115000307"},'
                '"target_draw_date":"2026-12-21","ticket_count":1,"any_prize":false,'
                '"exact_portfolio_probability":{"numerator":"1","denominator":"5"}}\n',
                encoding="utf-8",
            )
        elif tool_name == "msa_forward_weekly_report.py":
            return subprocess.CompletedProcess(
                command,
                0,
                '{"summary":[{"lottery_type":"DAILY_539","ticket_count":1,'
                '"wins":0,"evaluated_draws":1,"missing_draws":0,'
                '"observed_rate":0,"theoretical_rate":0.2,"table_p0":0.113973}]}',
                "",
            )
        elif tool_name == "msa_weekly_purchase_plan.py":
            preview = {
                "key": {
                    "lottery_type": "DAILY_539",
                    "target_draw_number": "115000314",
                    "forecast_stream_id": "weekly_any_prize_budget_100twd",
                },
                "week_start": "2026-12-28",
                "target_draw_date": "2026-12-28",
                "ticket_count": 1,
                "exact_portfolio_probability": {"numerator": "1", "denominator": "5"},
                "any_prize": None,
            }
            preview_text = __import__("json").dumps(preview) + "\n"
            return subprocess.CompletedProcess(command, 0, preview_text, "")
        elif command[2:3] == ["release"]:
            tool_name = "release"
            calls[-1] = tool_name
        return subprocess.CompletedProcess(command, 0, "preview ok\n", "")

    summary_path = msa_weekly_cycle.run_cycle(
        output_root=scratch_root / "weekly-cycle",
        records_path=records,
        database_path=database,
        week=date(2026, 12, 28),
        budgets=(100,),
        as_of=date(2026, 12, 23),
        write=False,
        runner=successful_tool,
    )

    assert calls == [
        "msa_sync_draws.py",
        "clone",
        "msa_fetch_official_draws.py",
        "msa_forward_settle.py",
        "msa_weekly_purchase_plan.py",
        "msa_forward_weekly_report.py",
        "release",
    ]
    assert database.read_bytes() == original_database
    assert records.read_bytes() == original_records
    summary = summary_path.read_text(encoding="utf-8")
    assert summary.splitlines()[0].startswith("Owner 要做的事：")
    assert "115000307" in summary and "115000314" in summary
    assert "0／1" in summary
    assert "20.0000% (1/5)" in summary


def test_summary_starts_with_full_owner_sync_instruction() -> None:
    owner_command = (
        "/project/.venv/bin/python /project/tools/msa_sync_draws.py --official --execute"
    )
    summary = msa_weekly_cycle.render_summary(
        owner_command=owner_command,
        sync_preview="DAILY_539: to_append=1 periods=[\"115000308\"]\n",
        settled_records=[],
        planned_records=[],
        weekly_report={"summary": []},
        plan_week=date(2026, 12, 28),
        draw_source="private clone",
        write_result="preview",
    )

    assert summary.splitlines()[0].startswith("Owner 要做的事：")
    assert owner_command in summary.splitlines()[0]
    assert "115000308" in summary
    assert "沒有顯著性" in summary


def test_summary_omits_report_cells_without_evaluated_or_missing_draws() -> None:
    summary = msa_weekly_cycle.render_summary(
        owner_command=(
            "/project/.venv/bin/python /project/tools/msa_sync_draws.py --official --execute"
        ),
        sync_preview="preview",
        settled_records=[],
        planned_records=[],
        weekly_report={
            "summary": [
                {
                    "lottery_type": "BIG_LOTTO",
                    "ticket_count": 1,
                    "status": "NO_DATA",
                    "evaluated_draws": 0,
                    "missing_draws": 0,
                },
                {
                    "lottery_type": "DAILY_539",
                    "ticket_count": 2,
                    "status": "OK",
                    "evaluated_draws": 1,
                    "missing_draws": 0,
                    "wins": 0,
                    "observed_rate": 0.0,
                    "theoretical_rate": 0.2,
                    "table_p0": 0.1,
                },
            ]
        },
        plan_week=date(2026, 12, 28),
        draw_source="private clone",
        write_result="preview",
    )

    assert "BIG_LOTTO" not in summary
    assert "DAILY_539" in summary
