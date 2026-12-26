# ruff: noqa: RUF001

from __future__ import annotations

import contextlib
import io
import json
import socket
import ssl
import stat
import subprocess
import sys
from datetime import date, datetime, timedelta
from email.message import Message
from pathlib import Path
from urllib.error import HTTPError, URLError

import pytest
from tools import (
    msa_fetch_official_draws,
    msa_forward_next,
    msa_sync_draws,
    msa_weekly_cycle,
)

from lottolab.application import biglotto_layout_catalog, other_lottery_win_probability_audit
from lottolab.application.draw_automation import (
    DrawProviderContractError,
    DrawProviderUnavailableError,
)
from lottolab.application.weekly_plan_settlement import record_sha256
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw
from lottolab.infrastructure.taiwan_lottery_draw_provider import (
    DrawProviderTLSVerificationError,
    TaiwanLotteryDrawProvider,
)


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
    records.write_text("{}\n", encoding="utf-8")
    original_database = database.read_bytes()
    original_records = records.read_bytes()
    (main_root.parent / ".task-data" / "B649_OPERATIONAL_PREDICTION_LOOP_R1").mkdir(
        parents=True
    )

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
            clone.write_bytes(b"private clone")
            clone.chmod(0o444)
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
        elif tool_name == "msa_loop_forward_export.py":
            export_root = Path(command[command.index("--output") + 1])
            export_records = export_root / "records"
            export_records.mkdir(parents=True)
            (export_records / "forecasts.jsonl").write_text("", encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, '{"streams":[],"missing":[]}', "")
        elif tool_name == "msa_forward_scoreboard.py":
            return subprocess.CompletedProcess(command, 0, '{"groups":[]}', "")
        elif tool_name == "msa_frozen_candidates_forward.py":
            return subprocess.CompletedProcess(command, 0, '{"candidates":[]}', "")
        elif tool_name == "msa_loop_forward_export.py":
            export_root = Path(command[command.index("--output") + 1])
            export_records = export_root / "records"
            export_records.mkdir(parents=True)
            (export_records / "forecasts.jsonl").write_text("", encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, '{"streams":[],"missing":[]}', "")
        elif tool_name == "msa_forward_scoreboard.py":
            return subprocess.CompletedProcess(command, 0, '{"groups":[]}', "")
        elif tool_name == "msa_frozen_candidates_forward.py":
            return subprocess.CompletedProcess(command, 0, '{"candidates":[]}', "")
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
        "msa_loop_forward_export.py",
        "msa_forward_scoreboard.py",
        "msa_frozen_candidates_forward.py",
        "release",
    ]
    assert database.read_bytes() == original_database
    assert records.read_bytes() == original_records
    summary = summary_path.read_text(encoding="utf-8")
    assert summary.splitlines()[0].startswith("Owner 要做的事：")
    assert "下一次最晚登記：2026-12-28（週一 20:00，台北時間）" in summary.splitlines()[1]
    assert "## 來源一：每週登記" in summary
    assert "## 來源二：即時預測排程" in summary
    assert "## 來源三：7 個凍結候選" in summary
    assert "115000307" in summary and "115000314" in summary
    assert "0／1" in summary
    assert "20.0000% (1/5)" in summary
    results_path = summary_path.with_name("forward-results.json")
    results_document = json.loads(results_path.read_text(encoding="utf-8"))
    assert results_document["run_mode"] == "preview"
    assert len(results_document["sources"]) == 3
    weekly_row = results_document["sources"][0]["rows"][0]
    weekly_markdown_row = next(line for line in summary.splitlines() if line.startswith("| 無 |"))
    assert weekly_markdown_row == "| " + " | ".join(weekly_row) + " |"
    assert list(summary_path.parent.glob(".forward-results-*.tmp")) == []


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


def test_forward_additions_preserve_the_existing_summary_bytes() -> None:
    legacy = msa_weekly_cycle.render_summary(
        owner_command="/project/tools/msa_sync_draws.py --official --execute",
        sync_preview="preview\n",
        settled_records=[],
        planned_records=[],
        weekly_report={"summary": []},
        plan_week=date(2026, 12, 28),
        draw_source="private clone",
        write_result="preview",
    )
    augmented = msa_weekly_cycle.render_summary(
        owner_command="/project/tools/msa_sync_draws.py --official --execute",
        sync_preview="preview\n",
        settled_records=[],
        planned_records=[],
        weekly_report={"summary": []},
        plan_week=date(2026, 12, 28),
        draw_source="private clone",
        write_result="preview",
        next_registration_line="下一次最晚登記：2026-12-28（週一 20:00，台北時間）",
        forward_sections="## 新增來源區塊",
    )
    first_newline = augmented.index("\n")
    second_newline = augmented.index("\n", first_newline + 1)
    without_deadline = augmented[: first_newline + 1] + augmented[second_newline + 1 :]

    assert without_deadline.startswith(legacy)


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


def test_summary_uses_exact_random_ticket_baseline_not_sample_table_p0() -> None:
    summary = msa_weekly_cycle.render_summary(
        owner_command="/project/tools/msa_sync_draws.py --official --execute",
        sync_preview="preview",
        settled_records=[
            {
                "key": {
                    "lottery_type": "DAILY_539",
                    "target_draw_number": "115000307",
                },
                "target_draw_date": "2026-12-21",
                "ticket_count": 2,
                "any_prize": True,
                "exact_portfolio_probability": {
                    "numerator": "2034",
                    "denominator": "9139",
                },
            }
        ],
        planned_records=[
            {
                "key": {
                    "lottery_type": "DAILY_539",
                    "target_draw_number": "115000313",
                },
                "target_draw_date": "2026-12-28",
                "ticket_count": 19,
                "any_prize": None,
                "exact_portfolio_probability": {
                    "numerator": "43366",
                    "denominator": "44289",
                },
            }
        ],
        weekly_report={
            "summary": [
                {
                    "lottery_type": "DAILY_539",
                    "ticket_count": 2,
                    "wins": 1,
                    "evaluated_draws": 1,
                    "missing_draws": 0,
                    "observed_rate": 1.0,
                    "theoretical_rate": 2034 / 9139,
                    "table_p0": 2034 / 9139,
                },
                {
                    "lottery_type": "DAILY_539",
                    "ticket_count": 19,
                    "wins": 0,
                    "evaluated_draws": 1,
                    "missing_draws": 0,
                    "observed_rate": 0.0,
                    "theoretical_rate": 43366 / 44289,
                    "table_p0": None,
                },
            ]
        },
        plan_week=date(2026, 12, 28),
        draw_source="private clone",
        write_result="preview",
    )

    assert (
        "| DAILY_539 | 2026-12-21／115000307 | 2 | 是 | 22.2563% (2034/9139) | "
        "21.4957% |"
    ) in summary
    assert (
        "| DAILY_539 | 2026-12-28／115000313 | 19 | 待開獎 | "
        "97.9160% (43366/44289) | 89.9661% |"
    ) in summary
    assert (
        "| DAILY_539 | 2 | 1／1 | 0 | 100.0000% | 22.2563% | 21.4957% |"
    ) in summary
    assert (
        "| DAILY_539 | 19 | 0／1 | 0 | 0.0000% | 97.9160% | 89.9661% |"
    ) in summary


def test_random_baseline_uses_existing_helpers_for_other_lotteries() -> None:
    assert msa_weekly_cycle.random_baseline_probability(
        "BIG_LOTTO", 2
    ) == biglotto_layout_catalog.random_win_probability(
        biglotto_layout_catalog.OFFICIAL_ANY_PRIZE, 2
    )
    assert msa_weekly_cycle.random_baseline_probability(
        "POWER_LOTTO", 2
    ) == other_lottery_win_probability_audit.random_win_probability("POWER_LOTTO", 2)
    assert msa_weekly_cycle.random_baseline_probability("UNKNOWN", 2) is None


LOCAL_FLAG = "--local-draws-if-unreachable"
NOON = datetime(2026, 12, 23, 12, 0, tzinfo=msa_weekly_cycle.TAIPEI)
CERTIFICATE_BLOCKED = URLError(ssl.SSLCertVerificationError(1, "CERTIFICATE_VERIFY_FAILED"))


def _calendar(lottery: LotteryType, through: date = date(2026, 12, 22)) -> list[tuple[str, date]]:
    """Every regular draw from the week before the switch date, numbered in order."""
    days = [date(2026, 12, 4) + timedelta(days=offset) for offset in range(60)]
    drawn = [
        day
        for day in days
        if day <= through and day.weekday() in msa_forward_next.SCHEDULES[lottery]
    ]
    return [(f"115000{index:03d}", day) for index, day in enumerate(drawn, start=100)]


def _loader(*missing: tuple[LotteryType, date]) -> msa_forward_next.DrawLoader:
    def load(_database: Path, lottery: LotteryType) -> tuple[ReplayDraw, ...]:
        special = None if lottery is LotteryType.DAILY_539 else 7
        size = 5 if lottery is LotteryType.DAILY_539 else 6
        return tuple(
            ReplayDraw(lottery, number, day, tuple(range(1, size + 1)), special)
            for number, day in _calendar(lottery)
            if (lottery, day) not in missing
        )

    return load


def test_read_only_local_preview_uses_official_db_without_clone_or_network(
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
    records.write_text("{}\n", encoding="utf-8")
    database_before = database.read_bytes()
    records_before = records.read_bytes()
    def fake_main_root(_root: Path) -> Path:
        return main_root

    monkeypatch.setattr(msa_weekly_cycle, "main_checkout_root", fake_main_root)

    source_summary = msa_weekly_cycle.msa_weekly_forward_sources.ForwardSourceSummary(
        sections=(
            "## 來源一：每週登記\n\n| 彩種 | 成績 |\n| --- | --- |\n| 大樂透 | 0／0 |\n\n"
            "## 來源二：即時預測排程\n\n| 彩種 | 成績 |\n| --- | --- |\n| 今彩 539 | 1／2 |\n\n"
            "## 來源三：7 個凍結候選\n\n| 彩種 | 成績 |\n| --- | --- |\n| 威力彩 | 2／3 |"
        ),
        failures=(),
        sources=(
            msa_weekly_cycle.msa_weekly_forward_sources.ForwardSourceBlock(
                "weekly_registration", "每週登記", ("彩種", "成績"), (("大樂透", "0／0"),)
            ),
            msa_weekly_cycle.msa_weekly_forward_sources.ForwardSourceBlock(
                "immediate_schedule", "即時預測排程", ("彩種", "成績"), (("今彩 539", "1／2"),)
            ),
            msa_weekly_cycle.msa_weekly_forward_sources.ForwardSourceBlock(
                "frozen_candidates", "7 個凍結候選", ("彩種", "成績"), (("威力彩", "2／3"),)
            ),
        ),
        draw_through=(
            ("BIG_LOTTO", "115000011"),
            ("DAILY_539", "115000102"),
            ("POWER_LOTTO", "114000065"),
        ),
    )

    def collect_read_only(
        **kwargs: object,
    ) -> msa_weekly_cycle.msa_weekly_forward_sources.ForwardSourceSummary:
        assert kwargs["database"] == database
        return source_summary

    monkeypatch.setattr(
        msa_weekly_cycle.msa_weekly_forward_sources,
        "collect_forward_sources",
        collect_read_only,
    )
    calls: list[str] = []

    def local_tools_only(
        command: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        tool_name = Path(command[1]).name
        calls.append(tool_name)
        if tool_name == "msa_forward_settle.py":
            assert command[command.index("--draw-db") + 1] == str(database)
            Path(command[command.index("--output") + 1]).write_text("", encoding="utf-8")
        elif tool_name == "msa_forward_weekly_report.py":
            return subprocess.CompletedProcess(command, 0, '{"summary": []}', "")
        else:
            raise AssertionError(f"unexpected tool in local read-only preview: {tool_name}")
        return subprocess.CompletedProcess(command, 0, "", "")

    summary_path = msa_weekly_cycle.run_cycle(
        output_root=scratch_root / "weekly-cycle",
        records_path=records,
        database_path=database,
        week=date(2026, 12, 28),
        budgets=(100,),
        as_of=date(2026, 12, 23),
        write=False,
        runner=local_tools_only,
        now=NOON,
        draw_loader=_loader(),
        read_only_local_preview=True,
    )

    assert calls == ["msa_forward_settle.py", "msa_forward_weekly_report.py"]
    assert database.read_bytes() == database_before
    assert records.read_bytes() == records_before
    assert not (summary_path.parent / "private").exists()
    summary = summary_path.read_text(encoding="utf-8")
    assert "本機正式開獎庫唯讀；未連線官網核對" in summary
    document = json.loads(
        summary_path.with_name("forward-results.json").read_text(encoding="utf-8")
    )
    assert document["run_mode"] == "preview"
    assert [source["rows"][0][1] for source in document["sources"]] == ["0／0", "1／2", "2／3"]
    assert json.loads(summary_path.with_name("weekly-report.json").read_text(encoding="utf-8"))[
        "official_check"
    ] == "NOT_CHECKED"


def _planned_record() -> dict[str, object]:
    record: dict[str, object] = {
        "key": {
            "lottery_type": "DAILY_539",
            "target_draw_number": "115000114",
            "forecast_stream_id": "weekly_any_prize_budget_100twd",
        },
        "week_start": "2026-12-28",
        "target_draw_date": "2026-12-28",
        "ticket_count": 1,
        "any_prize": None,
    }
    record["settlement_sha256"] = record_sha256(record)
    return record


SETTLED = {
    "key": {
        "lottery_type": "DAILY_539",
        "target_draw_number": "115000112",
        "forecast_stream_id": "weekly_any_prize_budget_100twd",
    },
    "status": "SCORED",
    "target_draw_date": "2026-12-21",
    "draw_date": "2026-12-21",
    "winning_main_numbers": [1, 2, 3, 4, 5],
    "winning_special_number": None,
    "ticket_count": 1,
    "any_prize": True,
}


class _Tools:
    """Stand-ins for the step tools; the two official ones can fail through their real main()."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        root: Path,
        *,
        preview_error: BaseException | None = None,
        stage_error: BaseException | None = None,
        forward_failure: str | None = None,
    ) -> None:
        self.calls: list[str] = []
        self.preview_error = preview_error
        self.stage_error = stage_error
        self.forward_failure = forward_failure
        self.patch = monkeypatch
        self.root = root

    def __call__(
        self, command: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        name = Path(command[1]).name
        if command[2:3] in (["clone"], ["release"]):
            name = command[2]
        self.calls.append(name)
        output = ""
        if name == "msa_sync_draws.py" and self.preview_error is not None:
            return self._run_sync(command, self.preview_error)
        if name == "msa_fetch_official_draws.py":
            if self.stage_error is not None:
                return self._run_fetch(command, self.stage_error)
            stage = Path(command[command.index("--output-dir") + 1])
            stage.mkdir(parents=True, exist_ok=True)
            (stage / "staged_draws.sqlite3").write_bytes(b"official stage")
        elif name == "clone":
            # Like the real clone guard: never create the folder, leave the clone read-only.
            clone = Path(command[command.index("--dest") + 1])
            clone.write_bytes(b"private clone")
            clone.chmod(0o444)
        elif name == "msa_forward_settle.py":
            draw_db = Path(command[command.index("--draw-db") + 1])
            assert stat.S_IMODE(draw_db.stat().st_mode) == 0o600  # the draw loader requires it
            settled = Path(command[command.index("--output") + 1])
            settled.write_text(json.dumps(SETTLED) + "\n", encoding="utf-8")
        elif name == "msa_weekly_purchase_plan.py":
            output = json.dumps(_planned_record()) + "\n"
        elif name == "msa_forward_weekly_report.py":
            output = '{"summary":[]}'
        elif name == "msa_loop_forward_export.py":
            if self.forward_failure == "timeout":
                raise subprocess.TimeoutExpired(command, 120)
            export_root = Path(command[command.index("--output") + 1])
            export_records = export_root / "records"
            export_records.mkdir(parents=True)
            (export_records / "forecasts.jsonl").write_text("", encoding="utf-8")
            output = '{"streams":[],"missing":[]}'
        elif name == "msa_forward_scoreboard.py":
            output = '{"groups":[]}'
        elif name == "msa_frozen_candidates_forward.py":
            if self.forward_failure == "frozen-error":
                return subprocess.CompletedProcess(
                    command, 2, "", "candidate catalog unavailable"
                )
            output = '{"candidates":[]}'
        return subprocess.CompletedProcess(command, 0, output, "")

    def _run_sync(
        self, command: list[str], error: BaseException
    ) -> subprocess.CompletedProcess[str]:
        if isinstance(error, subprocess.TimeoutExpired):
            raise error

        def fail(*_args: object, **_kwargs: object) -> object:
            raise error

        self.patch.setattr(msa_sync_draws, "_official_sync_plan", fail)
        self.patch.setattr(msa_sync_draws, "_project_root", lambda: self.root)
        self.patch.setattr(sys, "argv", command[1:])
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = msa_sync_draws.main()
        return subprocess.CompletedProcess(command, code, "", stderr.getvalue())

    def _run_fetch(
        self, command: list[str], error: BaseException
    ) -> subprocess.CompletedProcess[str]:
        def nothing(*_args: object, **_kwargs: object) -> None:
            return None

        def fail(*_args: object, **_kwargs: object) -> object:
            raise error

        self.patch.setattr(msa_fetch_official_draws, "_validate_cli_paths", nothing)
        self.patch.setattr(msa_fetch_official_draws, "load_database_snapshot", nothing)
        self.patch.setattr(msa_fetch_official_draws, "run_staging", fail)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = msa_fetch_official_draws.main(command[2:])
        return subprocess.CompletedProcess(command, code, "", stderr.getvalue())


def _project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    """(output root, records, formal database) inside a throwaway main checkout."""
    main_root = tmp_path / "main"
    scratch_root = main_root / ".task-data" / "_scratch"
    scratch_root.mkdir(parents=True)
    database = main_root / "data" / "databases" / "lottolab.db"
    database.parent.mkdir(parents=True)
    database.write_bytes(b"official snapshot")
    records = main_root / ".task-data" / "forward-weekly-any-prize" / "records.jsonl"
    records.parent.mkdir(parents=True)
    records.write_text("", encoding="utf-8")

    def fake_main_root(_root: Path) -> Path:
        return main_root

    def apply_nothing(_stage: Path, _clone: Path, _scratch: Path) -> int:
        return 0

    monkeypatch.setattr(msa_weekly_cycle, "main_checkout_root", fake_main_root)
    monkeypatch.setattr(msa_weekly_cycle, "apply_private_official_stage", apply_nothing)
    (main_root.parent / ".task-data" / "B649_OPERATIONAL_PREDICTION_LOOP_R1").mkdir(
        parents=True
    )
    return scratch_root / "weekly-cycle", records, database


def _run(
    paths: tuple[Path, Path, Path],
    tools: _Tools,
    *,
    local: bool = True,
    write: bool = False,
    loader: msa_forward_next.DrawLoader | None = None,
    local_through: date | None = None,
) -> str:
    output_root, records, database = paths
    return msa_weekly_cycle.run_cycle(
        output_root=output_root,
        records_path=records,
        database_path=database,
        week=date(2026, 12, 28),
        budgets=(100,),
        as_of=NOON.date(),
        write=write,
        runner=tools,
        local_draws_if_unreachable=local,
        draw_loader=loader or _loader(),
        now=NOON,
        local_through=local_through,
    ).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        pytest.param(CERTIFICATE_BLOCKED, "TLS_VERIFICATION", id="certificate"),
        pytest.param(DrawProviderTLSVerificationError("x"), "TLS_VERIFICATION", id="api-tls"),
        pytest.param(URLError(socket.gaierror(8, "unknown host")), "NETWORK", id="dns"),
        pytest.param(URLError(ConnectionRefusedError()), "NETWORK", id="refused"),
        pytest.param(TimeoutError(), "NETWORK", id="timeout"),
        pytest.param(ConnectionResetError(), "NETWORK", id="reset"),
        pytest.param(
            HTTPError("https://example.invalid", 503, "busy", Message(), None),
            None,
            id="http-status",
        ),
        pytest.param(ValueError("official records conflict"), None, id="conflict"),
        pytest.param(FileNotFoundError("no draw database"), None, id="local-file"),
        pytest.param(DrawProviderUnavailableError("rtCode=1"), None, id="api-error-code"),
        pytest.param(DrawProviderContractError("not valid UTF-8 JSON"), None, id="format"),
        pytest.param(URLError("no host given"), None, id="bad-url"),
    ],
)
def test_only_an_unreachable_official_site_is_named_as_such(
    error: BaseException, reason: str | None
) -> None:
    assert msa_sync_draws.unreachable_reason(error) == reason


@pytest.mark.parametrize(
    ("transport_error", "reason"),
    [
        (CERTIFICATE_BLOCKED, "TLS_VERIFICATION"),
        (URLError(socket.gaierror(8, "unknown host")), "NETWORK"),
        (HTTPError("https://example.invalid", 403, "no", Message(), None), None),
    ],
)
def test_reason_survives_the_provider_wrapping(
    transport_error: Exception, reason: str | None
) -> None:
    def fail(_url: str) -> bytes:
        raise transport_error

    with pytest.raises(DrawProviderUnavailableError) as raised:
        TaiwanLotteryDrawProvider(transport=fail).fetch_draws(
            lottery_type=LotteryType.DAILY_539,
            date_from=date(2026, 12, 23),
            date_to=date(2026, 12, 23),
        )
    assert msa_sync_draws.unreachable_reason(raised.value) == reason


def test_without_the_option_a_blocked_certificate_still_stops_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _project(tmp_path, monkeypatch)
    tools = _Tools(monkeypatch, tmp_path, preview_error=CERTIFICATE_BLOCKED)

    with pytest.raises(msa_weekly_cycle.CycleError) as raised:
        _run(paths, tools, local=False)

    assert raised.value.step == "draw-sync-preview"
    assert tools.calls == ["msa_sync_draws.py"]


@pytest.mark.parametrize("failing", ["preview_error", "stage_error"])
def test_unreachable_site_settles_from_local_draws_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    paths = _project(tmp_path, monkeypatch)
    output_root, records, database = paths
    error = (
        CERTIFICATE_BLOCKED
        if failing == "preview_error"
        else DrawProviderTLSVerificationError("TLS 憑證驗證失敗")
    )
    tools = _Tools(
        monkeypatch,
        tmp_path,
        preview_error=error if failing == "preview_error" else None,
        stage_error=error if failing == "stage_error" else None,
    )

    summary = _run(paths, tools)

    fetched = ["msa_fetch_official_draws.py"] if failing == "stage_error" else []
    assert tools.calls == [
        "msa_sync_draws.py",
        "clone",
        *fetched,
        "msa_forward_settle.py",
        "msa_weekly_purchase_plan.py",
        "msa_forward_weekly_report.py",
        "msa_loop_forward_export.py",
        "msa_forward_scoreboard.py",
        "msa_frozen_candidates_forward.py",
        "release",
    ]
    assert summary.splitlines()[0].startswith("Owner 要做的事：本次未核對官網")
    assert "- **本次未核對官網**：官網憑證被攔截" in summary
    assert "| 是（未核對官網） |" in summary
    [sidecar] = output_root.glob("run-*/offline-settlement.json")
    saved = json.loads(sidecar.read_text(encoding="utf-8"))
    assert saved["official_check"] == "NOT_CHECKED"
    assert saved["reason"] == "TLS_VERIFICATION"
    assert saved["settlements"][0]["winning_main_numbers"] == [1, 2, 3, 4, 5]
    report = json.loads((sidecar.parent / "weekly-report.json").read_text(encoding="utf-8"))
    assert report["official_check"] == "NOT_CHECKED"
    assert database.read_bytes() == b"official snapshot"
    assert records.read_text(encoding="utf-8") == ""


@pytest.mark.parametrize("failure", ["missing-loop", "frozen-error", "timeout"])
def test_forward_source_failure_keeps_weekly_preview_and_writes_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    paths = _project(tmp_path, monkeypatch)
    output_root, records, database = paths
    records_before = records.read_bytes()
    database_before = database.read_bytes()
    loop_root = records.parents[3] / ".task-data" / "B649_OPERATIONAL_PREDICTION_LOOP_R1"
    if failure == "missing-loop":
        loop_root.rmdir()
    tools = _Tools(
        monkeypatch,
        tmp_path,
        forward_failure={
            "missing-loop": None,
            "frozen-error": "frozen-error",
            "timeout": "timeout",
        }[failure],
    )

    with pytest.raises(msa_weekly_cycle.CycleError) as raised:
        msa_weekly_cycle.run_cycle(
            output_root=output_root,
            records_path=records,
            database_path=database,
            week=date(2026, 12, 28),
            budgets=(100,),
            as_of=NOON.date(),
            write=False,
            runner=tools,
            local_draws_if_unreachable=True,
            draw_loader=_loader(),
            now=NOON,
        )

    error = raised.value
    assert error.step == "forward-sources"
    assert error.summary_path is not None and error.summary_path.is_file()
    summary = error.summary_path.read_text(encoding="utf-8")
    first_two_lines = summary.splitlines()[:2]
    assert "前瞻來源未算到" in first_two_lines[0]
    assert "登記已完成，不用重登" in first_two_lines[0]
    assert first_two_lines[1] == "下一次最晚登記：2026-12-28（週一 20:00，台北時間）"
    assert "## 下週登記" in summary
    assert "## 來源一：每週登記" in summary
    assert "## 來源二：即時預測排程" in summary
    assert "## 來源三：7 個凍結候選" in summary
    if failure == "missing-loop":
        assert "即時預測排程資料夾不存在" in summary
    elif failure == "frozen-error":
        assert "candidate catalog unavailable" in summary
    else:
        assert "超過 120 秒" in summary
    assert records.read_bytes() == records_before
    assert database.read_bytes() == database_before


def test_forward_source_failure_after_write_does_not_repeat_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output_root, records, database = _project(tmp_path, monkeypatch)
    tools = _Tools(monkeypatch, tmp_path, forward_failure="frozen-error")

    with pytest.raises(msa_weekly_cycle.CycleError) as raised:
        msa_weekly_cycle.run_cycle(
            output_root=output_root,
            records_path=records,
            database_path=database,
            week=date(2026, 12, 28),
            budgets=(100,),
            as_of=NOON.date(),
            write=True,
            runner=tools,
            local_draws_if_unreachable=True,
            draw_loader=_loader(),
            now=NOON,
        )

    assert raised.value.summary_path is not None
    summary = raised.value.summary_path.read_text(encoding="utf-8")
    assert "已追加 1 筆" in summary
    assert "登記已完成，不用重登" in summary.splitlines()[0]
    assert summary.splitlines()[1] == "下一次最晚登記：2027-01-04（週一 20:00，台北時間）"
    registered_rows = [
        json.loads(line)
        for line in records.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(registered_rows) == 1


@pytest.mark.parametrize(
    ("kind", "error"),
    [
        pytest.param("preview_error", ValueError("official records conflict"), id="conflict"),
        pytest.param("preview_error", DrawProviderContractError("bad JSON"), id="format"),
        pytest.param("preview_error", OSError("disk"), id="other-os-error"),
        pytest.param(
            "preview_error",
            HTTPError("https://example.invalid", 500, "boom", Message(), None),
            id="http-status",
        ),
        pytest.param(
            "preview_error", subprocess.TimeoutExpired("sync", 180), id="hung-tool"
        ),
        pytest.param(
            "stage_error",
            msa_fetch_official_draws.StageValidationError(
                "last-30 baseline", [{"kind": "mismatch"}]
            ),
            id="stage-mismatch",
        ),
        pytest.param("stage_error", DrawProviderContractError("bad"), id="stage-format"),
        pytest.param("stage_error", DrawProviderUnavailableError("down"), id="stage-other"),
    ],
)
def test_every_other_failure_still_stops_with_the_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, error: BaseException
) -> None:
    paths = _project(tmp_path, monkeypatch)
    tools = _Tools(
        monkeypatch,
        tmp_path,
        preview_error=error if kind == "preview_error" else None,
        stage_error=error if kind == "stage_error" else None,
    )

    with pytest.raises(msa_weekly_cycle.CycleError) as raised:
        _run(paths, tools)

    assert raised.value.step == (
        "draw-sync-preview" if kind == "preview_error" else "official-draw-stage"
    )
    assert "msa_forward_settle.py" not in tools.calls
    assert not list(paths[0].glob("run-*/offline-settlement.json"))


@pytest.mark.parametrize(
    ("lottery", "missing", "number"),
    [
        (LotteryType.BIG_LOTTO, date(2026, 12, 18), "115000104"),
        (LotteryType.DAILY_539, date(2026, 12, 18), "115000112"),
        (LotteryType.POWER_LOTTO, date(2026, 12, 17), "115000103"),
    ],
)
def test_one_missing_local_draw_stops_before_settlement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lottery: LotteryType,
    missing: date,
    number: str,
) -> None:
    paths = _project(tmp_path, monkeypatch)
    tools = _Tools(monkeypatch, tmp_path, preview_error=CERTIFICATE_BLOCKED)

    with pytest.raises(msa_weekly_cycle.CycleError) as raised:
        _run(paths, tools, loader=_loader((lottery, missing)))

    assert raised.value.step == "local-draw-completeness"
    assert f"{lottery.value} 缺期號 {number}" in raised.value.reason
    assert f"例行開獎日 {missing}" in raised.value.reason
    assert "--local-through" not in raised.value.reason
    assert "msa_forward_settle.py" not in tools.calls
    assert tools.calls[-1] == "release"


@pytest.mark.parametrize(
    ("lottery", "latest"),
    [
        (LotteryType.BIG_LOTTO, date(2026, 12, 22)),
        (LotteryType.DAILY_539, date(2026, 12, 22)),
        (LotteryType.POWER_LOTTO, date(2026, 12, 21)),
    ],
)
def test_missing_latest_draw_names_the_day_and_the_complete_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lottery: LotteryType, latest: date
) -> None:
    paths = _project(tmp_path, monkeypatch)
    tools = _Tools(monkeypatch, tmp_path, preview_error=CERTIFICATE_BLOCKED)

    with pytest.raises(msa_weekly_cycle.CycleError) as raised:
        _run(paths, tools, loader=_loader((lottery, latest)))

    assert f"{lottery.value} {latest}：本機沒有這一期" in raised.value.reason
    assert f"--local-through {latest - timedelta(days=1)}" in raised.value.reason


def test_local_through_narrows_the_check_but_not_the_official_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _project(tmp_path, monkeypatch)
    tools = _Tools(monkeypatch, tmp_path, preview_error=CERTIFICATE_BLOCKED)
    commands: list[list[str]] = []

    def record(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        return tools(command, **kwargs)

    output_root, records, database = paths
    summary = msa_weekly_cycle.run_cycle(
        output_root=output_root,
        records_path=records,
        database_path=database,
        week=date(2026, 12, 28),
        budgets=(100,),
        as_of=NOON.date(),
        write=False,
        runner=record,
        local_draws_if_unreachable=True,
        draw_loader=_loader((LotteryType.DAILY_539, date(2026, 12, 22))),
        now=NOON,
        local_through=date(2026, 12, 21),
    ).read_text(encoding="utf-8")

    assert "本機到 2026-12-21 為止沒有缺期" in summary
    assert commands[0][commands[0].index("--as-of") + 1] == "2026-12-23"


def _gaps(
    lottery: LotteryType,
    draws: list[tuple[str, date]],
    check: date,
    hour: int = 12,
) -> list[str]:
    now = datetime(check.year, check.month, check.day, hour, tzinfo=msa_weekly_cycle.TAIPEI)
    found = msa_weekly_cycle.local_draw_gaps(lottery, draws, check_date=check, now=now)
    return [gap.message for gap in found]


@pytest.mark.parametrize("lottery", list(LotteryType))
def test_exactly_complete_local_draws_pass(lottery: LotteryType) -> None:
    assert _gaps(lottery, _calendar(lottery), date(2026, 12, 22), hour=23) == []


def test_todays_draw_is_expected_only_after_the_cutoff() -> None:
    draws = _calendar(LotteryType.DAILY_539)
    today = date(2026, 12, 23)
    assert _gaps(LotteryType.DAILY_539, draws, today, hour=19) == []
    assert _gaps(LotteryType.DAILY_539, draws, today, hour=20) == [
        "DAILY_539 2026-12-23：本機沒有這一期（今天已過 20:00，可能已開獎）"
    ]


def test_no_local_draws_cannot_be_judged() -> None:
    assert "無法判斷" in _gaps(LotteryType.BIG_LOTTO, [], date(2026, 12, 22))[0]


def test_new_year_boundary_requires_both_sides() -> None:
    complete = [
        ("115000311", date(2026, 12, 30)),
        ("115000312", date(2026, 12, 31)),
        ("116000001", date(2027, 1, 1)),
    ]
    assert _gaps(LotteryType.DAILY_539, complete, date(2027, 1, 1)) == []
    assert _gaps(LotteryType.DAILY_539, [complete[0], complete[2]], date(2027, 1, 1)) == [
        "DAILY_539 2026-12-31：本機沒有這一期（年底）"
    ]
    assert "缺期號 116000001" in _gaps(
        LotteryType.DAILY_539,
        [complete[1], ("116000002", date(2027, 1, 2))],
        date(2027, 1, 2),
    )[0]


@pytest.mark.parametrize(
    ("lottery", "latest", "unknown"),
    [
        (LotteryType.BIG_LOTTO, date(2027, 2, 9), date(2027, 2, 10)),
        (LotteryType.DAILY_539, date(2027, 2, 13), date(2027, 2, 14)),
    ],
)
def test_lunar_new_year_extra_days_are_never_guessed(
    lottery: LotteryType, latest: date, unknown: date
) -> None:
    assert _gaps(lottery, [("116000020", latest)], unknown, hour=23) == [
        f"{lottery.value} {unknown}：春節期間可能加開，本機無法判斷是否開獎"
    ]
    assert _gaps(LotteryType.POWER_LOTTO, [("116000010", date(2027, 2, 8))], date(2027, 2, 9)) == []


def test_local_registration_keeps_only_the_first_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _project(tmp_path, monkeypatch)
    records = paths[1]
    tools = _Tools(monkeypatch, tmp_path, preview_error=CERTIFICATE_BLOCKED)

    assert "已追加 1 筆" in _run(paths, tools, write=True)
    first = records.read_bytes()
    with pytest.raises(msa_weekly_cycle.CycleError, match="already registered"):
        _run(paths, tools, write=True)

    assert records.read_bytes() == first
    assert len(first.splitlines()) == 1


@pytest.mark.parametrize(
    ("official_numbers", "expected"),
    [
        ((1, 2, 3, 4, 5), "- 一致 1 筆；需要更正 0 筆"),
        ((1, 2, 3, 4, 6), "- 需要更正：DAILY_539 115000112（weekly_any_prize_budget_100twd）"),
    ],
)
def test_next_online_run_rechecks_unchecked_settlements(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    official_numbers: tuple[int, ...],
    expected: str,
) -> None:
    paths = _project(tmp_path, monkeypatch)
    _run(paths, _Tools(monkeypatch, tmp_path, preview_error=CERTIFICATE_BLOCKED))

    def official(_stage: Path) -> dict[tuple[str, str], msa_sync_draws.Draw]:
        return {
            ("DAILY_539", "115000112"): msa_sync_draws.Draw("2026-12-21", official_numbers, ())
        }

    monkeypatch.setattr(msa_sync_draws, "load_official_source", official)
    summary = _run(paths, _Tools(monkeypatch, tmp_path), local=False)

    assert "## 先前未核對官網的結算覆核" in summary
    assert expected in summary
    assert "（未核對官網）" not in summary.split("## 先前未核對官網的結算覆核")[0]


def test_official_conflict_points_at_unchecked_settlements(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _project(tmp_path, monkeypatch)
    _run(paths, _Tools(monkeypatch, tmp_path, preview_error=CERTIFICATE_BLOCKED))
    tools = _Tools(monkeypatch, tmp_path, preview_error=ValueError("official records conflict"))

    with pytest.raises(msa_weekly_cycle.CycleError, match="先前有 1 次本次未核對官網的結算"):
        _run(paths, tools)


def test_command_line_flag_is_off_by_default() -> None:
    parser = msa_weekly_cycle._parser()  # pyright: ignore[reportPrivateUsage]
    assert parser.parse_args([]).local_draws_if_unreachable is False
    assert parser.parse_args([LOCAL_FLAG]).local_draws_if_unreachable is True


def test_local_through_needs_the_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fake_main_root(_root: Path) -> Path:
        return tmp_path

    def never(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise AssertionError(f"no tool may run: {command}")

    monkeypatch.setattr(msa_weekly_cycle, "main_checkout_root", fake_main_root)
    assert msa_weekly_cycle.main(["--local-through", "2026-12-22"], runner=never) == 2
    assert "needs --local-draws-if-unreachable" in capsys.readouterr().err
