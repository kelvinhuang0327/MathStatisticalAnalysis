"""Weekly purchase list -> forward log: preview/write, pre-draw time guard, settlement."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfo

import pytest
from tools import msa_forward_settle as settle_cli
from tools import msa_weekly_purchase_plan as plan_cli

from lottolab.application.forward_weekly_report import (
    ForwardReportError,
    build_report,
    load_observations,
)
from lottolab.application.weekly_plan_settlement import (
    DrawnNumbers,
    SettlementInputError,
    read_pre_draw_record,
    record_sha256,
    settle_record,
)
from lottolab.application.weekly_purchase_plan import (
    LateRecordError,
    build_week_plan,
    forecast_stream_id,
    forward_records,
    require_pre_draw,
)
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw

TAIPEI = ZoneInfo("Asia/Taipei")
MONDAY = date(2026, 12, 21)
SUNDAY_NOON = datetime(2026, 12, 20, 12, tzinfo=TAIPEI)
LAST = ReplayDraw(LotteryType.DAILY_539, "115000300", date(2026, 12, 19), (2, 9, 16, 23, 30), None)


def _loader(*draws: ReplayDraw) -> plan_cli.DrawLoader:
    return lambda _db, lottery: tuple(d for d in (LAST, *draws) if d.lottery_type is lottery)


def _db(tmp_path: Path) -> Path:
    database = tmp_path / "copy" / "lottolab.db"
    database.parent.mkdir(exist_ok=True)
    database.write_bytes(b"")
    return database


def _issue(
    tmp_path: Path,
    log: Path,
    *,
    now: datetime,
    budgets: tuple[int, ...] = (2000,),
    write: bool = True,
) -> int:
    argv = ["--format", "record", "--db", str(_db(tmp_path)), "--week", MONDAY.isoformat()]
    argv += ["--budget", *map(str, budgets), "--log", str(log)]
    return plan_cli.main(
        [*argv, "--write"] if write else argv,
        now=now,
        draw_loader=_loader(),
        commit_reader=lambda: "0" * 40,
    )


def _lines(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_record_time_must_be_strictly_before_the_draw_cutoff() -> None:
    cutoff = datetime(2026, 12, 21, 20, tzinfo=TAIPEI)
    require_pre_draw(cutoff - timedelta(microseconds=1), MONDAY)
    for late in (cutoff, cutoff.astimezone(UTC), cutoff + timedelta(hours=3)):
        with pytest.raises(LateRecordError, match="not before"):
            require_pre_draw(late, MONDAY)
    with pytest.raises(ValueError, match="timezone-aware"):
        require_pre_draw(datetime(2026, 12, 21, 9), MONDAY)
    week = build_week_plan(2000, MONDAY)
    numbers = {("DAILY_539", MONDAY + timedelta(days=i)): f"11500030{i + 1}" for i in range(3)}
    with pytest.raises(LateRecordError):
        forward_records(week, numbers, recorded_at=cutoff.isoformat(), source_commit=None)


def test_preview_is_the_default_and_write_appends_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "forward" / "weekly.jsonl"
    assert _issue(tmp_path, log, now=SUNDAY_NOON, write=False) == 0
    out = capsys.readouterr()
    assert len(out.out.splitlines()) == 3 and "preview only" in out.err
    assert not log.exists()

    assert _issue(tmp_path, log, now=SUNDAY_NOON, budgets=(1000, 2000)) == 0
    assert "wrote 5 records" in capsys.readouterr().out
    records = _lines(log)
    keys = {json.dumps(r["key"], sort_keys=True) for r in records}
    assert len(keys) == 5  # budgets 1000 and 2000 both buy Monday, under separate streams
    streams = {cast(dict[str, object], r["key"])["forecast_stream_id"] for r in records}
    assert streams == {forecast_stream_id(1000), forecast_stream_id(2000)}
    # Both budgets cover the same draw and K, so the report reads one stream at a time
    # (#765); together the two streams hold all 5 records.
    observations = load_observations(log.parent)
    with pytest.raises(ForwardReportError, match="select one with --forecast-stream-id"):
        build_report(observations, {})
    used = [
        build_report(observations, {}, forecast_stream_id=forecast_stream_id(budget))[
            "records_used"
        ]
        for budget in (1000, 2000)
    ]
    assert sum(cast(list[int], used)) == 5 and all(cast(list[int], used))

    later = SUNDAY_NOON + timedelta(hours=1)
    assert _issue(tmp_path, log, now=later, budgets=(2000,)) == 0
    assert "wrote 0 records" in capsys.readouterr().out
    assert _lines(log) == records  # the first pre-draw record stands


def test_write_at_or_after_the_draw_cutoff_is_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "forward" / "weekly.jsonl"
    monday_cutoff = datetime(2026, 12, 21, 20, tzinfo=TAIPEI)
    assert _issue(tmp_path, log, now=monday_cutoff) == 2
    assert "past 20:00" in capsys.readouterr().err and not log.exists()
    assert _issue(tmp_path, log, now=monday_cutoff - timedelta(seconds=1)) == 0
    assert [r["recorded_at"] for r in _lines(log)] == ["2026-12-21T11:59:59+00:00"] * 3


@pytest.mark.parametrize(
    ("argv_tail", "message"),
    [
        (["--format", "record", "--write"], "needs --format record and --log"),
        (["--format", "json", "--write", "--log", "LOG"], "needs --format record"),
        (["--format", "record", "--write", "--log", "data/x.jsonl"], "data/"),
        (["--format", "record", "--write", "--log", "x.db"], ".jsonl"),
    ],
)
def test_write_only_goes_to_a_forward_jsonl_log(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], argv_tail: list[str], message: str
) -> None:
    tail = [str(tmp_path / a) if a in {"LOG", "data/x.jsonl", "x.db"} else a for a in argv_tail]
    argv = ["--db", str(_db(tmp_path)), "--week", MONDAY.isoformat(), *tail]
    assert plan_cli.main(argv, now=SUNDAY_NOON, draw_loader=_loader()) == 2
    assert message in capsys.readouterr().err
    written = [p for p in tmp_path.rglob("*") if p.suffix in {".jsonl", ".db"}]
    assert written == [tmp_path / "copy" / "lottolab.db"]


def _issued(tmp_path: Path) -> tuple[Path, list[dict[str, object]]]:
    log = tmp_path / "forward" / "weekly.jsonl"
    assert _issue(tmp_path, log, now=SUNDAY_NOON) == 0
    return log, _lines(log)


def _settle(tmp_path: Path, records: Path, *draws: ReplayDraw) -> int:
    argv = ["--records", str(records), "--draw-db", str(_db(tmp_path))]
    return settle_cli.main(argv, draw_loader=_loader(*draws))


def _draw(number: str, day: int, numbers: tuple[int, ...]) -> ReplayDraw:
    return ReplayDraw(LotteryType.DAILY_539, number, date(2026, 12, day), numbers, None)


def test_settlement_refuses_a_record_made_at_the_draw_time(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _log, records = _issued(tmp_path)
    capsys.readouterr()
    late = dict(records[0])
    late["recorded_at"] = datetime(2026, 12, 21, 12, tzinfo=UTC).isoformat()  # 20:00 Taipei
    late["settlement_sha256"] = record_sha256(late)
    edited = tmp_path / "forward" / "late.jsonl"
    edited.write_text(json.dumps(late) + "\n", encoding="utf-8")
    assert _settle(tmp_path, edited, _draw("115000301", 21, (1, 3, 18, 29, 37))) == 2
    assert "not before the 2026-12-21 draw" in capsys.readouterr().err
    with pytest.raises(SettlementInputError, match="not before"):
        read_pre_draw_record(late)


def test_settlement_refuses_tampered_or_mismatched_inputs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log, records = _issued(tmp_path)
    capsys.readouterr()
    tampered = dict(records[0]) | {"ticket_count": 18}
    with pytest.raises(SettlementInputError, match="hash mismatch"):
        read_pre_draw_record(tampered)
    pre = read_pre_draw_record(records[0])
    wrong_day = DrawnNumbers(LotteryType.DAILY_539, "115000301", date(2026, 12, 22), (1,) * 5, None)
    with pytest.raises(SettlementInputError, match="was drawn on 2026-12-22"):
        settle_record(pre, wrong_day)
    # A Monday draw under another number means the record was numbered wrongly.
    assert _settle(tmp_path, log, _draw("115000999", 21, (1, 2, 3, 4, 5))) == 2
    assert "expects 115000301" in capsys.readouterr().err
    # The output must not overwrite the pre-draw log or go under data/.
    argv = ["--records", str(log), "--draw-db", str(_db(tmp_path))]
    assert settle_cli.main([*argv, "--output", str(log)], draw_loader=_loader()) == 2
    data_out = tmp_path / "data" / "s.jsonl"
    assert settle_cli.main([*argv, "--output", str(data_out)], draw_loader=_loader()) == 2
    assert not data_out.exists()
    # Version mode keeps its required options.
    assert settle_cli.main(["--draw-db", str(_db(tmp_path))]) == 2


def test_settled_records_keep_the_key_and_score_each_ticket(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log, records = _issued(tmp_path)
    capsys.readouterr()
    assert _settle(tmp_path, log, _draw("115000301", 21, (1, 3, 18, 29, 37))) == 0
    out = capsys.readouterr()
    assert "settled 1 records; 2 still wait" in out.err
    (settled,) = [json.loads(line) for line in out.out.splitlines()]
    assert settled["key"] == records[0]["key"]
    assert settled["status"] == "SCORED" and settled["any_prize"] is True
    assert settled["settlement_sha256"] == record_sha256(settled)
    assert settled["archived_tickets"] == records[0]["archived_tickets"]
    tickets = cast(list[dict[str, object]], settled["tickets"])
    assert len(tickets) == 19 and tickets[0]["main_hits"] == 5
    assert tickets[0]["prize_tier"] is not None
