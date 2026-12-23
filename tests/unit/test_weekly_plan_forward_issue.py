"""Weekly purchase list -> forward log: preview/write, pre-draw time guard, settlement."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfo

import pytest
from tools import msa_forward_settle as settle_cli
from tools import msa_forward_weekly_report as weekly_report_cli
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


def _history_loader(last: ReplayDraw) -> plan_cli.DrawLoader:
    return lambda _db, lottery: (last,) if last.lottery_type is lottery else ()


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


def test_weekly_cycle_registration_appends_once_and_then_refuses_same_week(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    week = MONDAY + timedelta(days=7)
    log = tmp_path / "forward" / "weekly.jsonl"
    db = _db(tmp_path)
    assert (
        plan_cli.main(
            [
                "--format",
                "record",
                "--db",
                str(db),
                "--project-numbering",
                "--week",
                week.isoformat(),
                "--budget",
                "1000",
                "--log",
                str(log),
            ],
            now=SUNDAY_NOON,
            draw_loader=_loader(),
            commit_reader=lambda: "0" * 40,
        )
        == 0
    )
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert records and all(record["week_start"] == week.isoformat() for record in records)

    written, skipped = plan_cli.append_records(
        log,
        records,
        reject_week_start=week.isoformat(),
    )
    assert written == len(records) and skipped == 0
    original = log.read_bytes()
    with pytest.raises(plan_cli.InputError, match="already registered"):
        plan_cli.append_records(log, records, reject_week_start=week.isoformat())
    with pytest.raises(plan_cli.InputError, match="already registered"):
        plan_cli.append_records(log, [], reject_week_start=week.isoformat())
    assert log.read_bytes() == original


def test_write_at_or_after_the_draw_cutoff_is_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "forward" / "weekly.jsonl"
    monday_cutoff = datetime(2026, 12, 21, 20, tzinfo=TAIPEI)
    assert _issue(tmp_path, log, now=monday_cutoff) == 2
    assert "past 20:00" in capsys.readouterr().err and not log.exists()
    assert _issue(tmp_path, log, now=monday_cutoff - timedelta(seconds=1)) == 0
    assert [r["recorded_at"] for r in _lines(log)] == ["2026-12-21T11:59:59+00:00"] * 3


@pytest.mark.parametrize("budget", (100, 300, 500, 1000))
def test_from_date_keeps_only_the_original_week_subset_even_when_empty(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], budget: int
) -> None:
    week_day = date(2026, 12, 16)
    from_date = date(2026, 12, 16)
    now = datetime(2026, 12, 16, 19, 0, tzinfo=TAIPEI)
    last = ReplayDraw(
        LotteryType.DAILY_539, "115000300", date(2026, 12, 12), (2, 9, 16, 23, 30), None
    )
    original = build_week_plan(budget, week_day)
    expected_week = replace(
        original, draws=tuple(draw for draw in original.draws if draw.draw_date >= from_date)
    )
    assert expected_week.week_start == date(2026, 12, 14)
    assert not expected_week.purchases
    expected_numbers = plan_cli.draw_numbers(
        _db(tmp_path),
        [expected_week],
        loader=_history_loader(last),
        closed_dates=(),
        now=now,
    )
    expected_records = forward_records(
        expected_week,
        expected_numbers,
        recorded_at=now.astimezone(UTC).isoformat(),
        source_commit="0" * 40,
    )
    assert expected_numbers == {} and expected_records == []

    assert (
        plan_cli.main(
            [
                "--format",
                "record",
                "--db",
                str(_db(tmp_path)),
                "--week",
                week_day.isoformat(),
                "--from-date",
                from_date.isoformat(),
                "--budget",
                str(budget),
            ],
            now=now,
            draw_loader=_history_loader(last),
            commit_reader=lambda: "0" * 40,
        )
        == 0
    )
    out = capsys.readouterr()
    assert out.out == ""
    assert "draws kept 6/10, excluded 4; purchases kept 0/" in out.err
    assert f"budget {budget}:" in out.err


def test_from_date_records_match_the_original_week_subset_and_keep_first_write(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    week_day = date(2026, 12, 16)
    from_date = date(2026, 12, 16)
    last = ReplayDraw(
        LotteryType.DAILY_539, "115000300", date(2026, 12, 12), (2, 9, 16, 23, 30), None
    )
    db = _db(tmp_path)
    original = build_week_plan(2000, week_day)
    expected_week = replace(
        original, draws=tuple(draw for draw in original.draws if draw.draw_date >= from_date)
    )
    expected_now = datetime(2026, 12, 16, 19, 59, tzinfo=TAIPEI)
    expected_numbers = plan_cli.draw_numbers(
        db,
        [expected_week],
        loader=_history_loader(last),
        closed_dates=(),
        now=expected_now,
    )
    assert expected_numbers[("DAILY_539", from_date)] == "115000303"
    expected_records = forward_records(
        expected_week,
        expected_numbers,
        recorded_at=expected_now.astimezone(UTC).isoformat(),
        source_commit="0" * 40,
    )
    assert len(expected_records) == 1
    assert expected_week.purchases[0].draw_date == from_date
    assert expected_week.purchases[0].cost == 100

    argv = [
        "--format",
        "record",
        "--db",
        str(db),
        "--week",
        week_day.isoformat(),
        "--from-date",
        from_date.isoformat(),
        "--budget",
        "2000",
    ]
    assert (
        plan_cli.main(
            argv,
            now=expected_now,
            draw_loader=_history_loader(last),
            commit_reader=lambda: "0" * 40,
        )
        == 0
    )
    out = capsys.readouterr()
    actual_records = [json.loads(line) for line in out.out.splitlines()]
    assert actual_records == expected_records
    assert actual_records[0]["target_draw_date"] == from_date.isoformat()
    assert cast(dict[str, object], actual_records[0]["key"]) == cast(
        dict[str, object], expected_records[0]["key"]
    )
    tickets = cast(list[dict[str, object]], actual_records[0]["archived_tickets"])
    assert len(tickets) == 2
    assert actual_records[0]["ticket_count"] == len(tickets)
    assert len(tickets) * expected_week.purchases[0].game.price == expected_week.purchases[0].cost
    assert "purchases kept 1/3, excluded 2" in out.err

    log = tmp_path / "forward" / "from-date.jsonl"
    first_now = datetime(2026, 12, 16, 18, 0, tzinfo=TAIPEI)
    second_now = datetime(2026, 12, 16, 19, 0, tzinfo=TAIPEI)
    for clock in (first_now, second_now):
        assert (
            plan_cli.main(
                [*argv, "--log", str(log), "--write"],
                now=clock,
                draw_loader=_history_loader(last),
                commit_reader=lambda: "0" * 40,
            )
            == 0
        )
        capsys.readouterr()
    stored = _lines(log)
    assert len(stored) == 1
    assert stored[0]["recorded_at"] == first_now.astimezone(UTC).isoformat()
    assert stored[0]["key"] == expected_records[0]["key"]


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (
            ["--format", "json", "--week", "2026-12-16", "--from-date", "2026-12-16"],
            "requires --format record",
        ),
        (["--format", "record", "--from-date", "2026-12-16"], "explicit --week"),
        (
            ["--format", "record", "--week", "2026-12-16", "--from-date", "2026-12-13"],
            "must be within the explicit week",
        ),
        (
            ["--format", "record", "--week", "2026-12-16", "--from-date", "2026-12-21"],
            "must be within the explicit week",
        ),
    ],
)
def test_from_date_requires_record_format_explicit_week_and_same_week(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], argv: list[str], message: str
) -> None:
    args = [*argv, "--db", str(_db(tmp_path))]
    assert plan_cli.main(args, now=SUNDAY_NOON, draw_loader=_loader()) == 2
    assert message in capsys.readouterr().err


def test_from_date_still_rejects_a_selected_draw_at_or_after_cutoff(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = _db(tmp_path)
    last = ReplayDraw(
        LotteryType.DAILY_539, "115000300", date(2026, 12, 12), (2, 9, 16, 23, 30), None
    )
    cutoff = datetime(2026, 12, 15, 20, 0, tzinfo=TAIPEI)
    args = [
        "--format",
        "record",
        "--db",
        str(db),
        "--week",
        "2026-12-16",
        "--from-date",
        "2026-12-15",
        "--budget",
        "1000",
    ]
    assert plan_cli.main(args, now=cutoff, draw_loader=_history_loader(last)) == 2
    out = capsys.readouterr()
    assert "past 20:00" in out.err


def test_from_date_preserves_roc_draw_id_rollover_and_closed_date_guard(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = _db(tmp_path)
    week_day = date(2026, 12, 30)
    from_date = date(2027, 1, 1)
    last = ReplayDraw(
        LotteryType.DAILY_539, "115000300", date(2026, 12, 26), (2, 9, 16, 23, 30), None
    )
    now = datetime(2026, 12, 31, 12, 0, tzinfo=TAIPEI)
    args = [
        "--format",
        "record",
        "--db",
        str(db),
        "--week",
        week_day.isoformat(),
        "--from-date",
        from_date.isoformat(),
        "--budget",
        "5000",
    ]
    assert (
        plan_cli.main(
            args,
            now=now,
            draw_loader=_history_loader(last),
            commit_reader=lambda: "0" * 40,
        )
        == 0
    )
    out = capsys.readouterr()
    records = [json.loads(line) for line in out.out.splitlines()]
    assert [r["target_draw_date"] for r in records] == ["2027-01-01", "2027-01-02"]
    assert [cast(dict[str, object], r["key"])["target_draw_number"] for r in records] == [
        "116000001",
        "116000002",
    ]

    assert (
        plan_cli.main(
            [*args, "--closed-date", "2027-01-01"],
            now=now,
            draw_loader=_history_loader(last),
            commit_reader=lambda: "0" * 40,
        )
        == 2
    )
    assert "already drawn or closed" in capsys.readouterr().err


def test_project_numbering_crosses_one_week_and_records_its_start(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    last = ReplayDraw(
        LotteryType.DAILY_539, "115000300", date(2026, 12, 14), (2, 9, 16, 23, 30), None
    )
    argv = [
        "--format",
        "record",
        "--db",
        str(_db(tmp_path)),
        "--week",
        MONDAY.isoformat(),
        "--budget",
        "2000",
        "--project-numbering",
    ]
    assert (
        plan_cli.main(
            argv,
            now=SUNDAY_NOON,
            draw_loader=_history_loader(last),
            commit_reader=lambda: "0" * 40,
        )
        == 0
    )
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert records
    assert records[0]["target_draw_date"] == "2026-12-21"
    assert cast(dict[str, object], records[0]["key"])["target_draw_number"] == "115000306"
    assert all(record["numbering_basis"] == "SCHEDULE_PROJECTED" for record in records)
    assert all(
        record["numbering_projection_start"]
        == {"draw_number": "115000300", "draw_date": "2026-12-14"}
        for record in records
    )


def test_project_numbering_steps_over_an_explicit_closed_date(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    last = ReplayDraw(
        LotteryType.DAILY_539, "115000300", date(2026, 12, 14), (2, 9, 16, 23, 30), None
    )
    assert (
        plan_cli.main(
            [
                "--format",
                "record",
                "--db",
                str(_db(tmp_path)),
                "--week",
                MONDAY.isoformat(),
                "--budget",
                "2000",
                "--project-numbering",
                "--closed-date",
                "2026-12-15",
            ],
            now=SUNDAY_NOON,
            draw_loader=_history_loader(last),
            commit_reader=lambda: "0" * 40,
        )
        == 0
    )
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    monday = next(record for record in records if record["target_draw_date"] == "2026-12-21")
    assert cast(dict[str, object], monday["key"])["target_draw_number"] == "115000305"


def test_project_numbering_refuses_to_cross_more_than_four_weeks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    last = ReplayDraw(
        LotteryType.DAILY_539, "115000300", date(2026, 12, 14), (2, 9, 16, 23, 30), None
    )
    assert (
        plan_cli.main(
            [
                "--format",
                "record",
                "--db",
                str(_db(tmp_path)),
                "--week",
                "2027-01-18",
                "--budget",
                "2000",
                "--project-numbering",
            ],
            now=SUNDAY_NOON,
            draw_loader=_history_loader(last),
            commit_reader=lambda: "0" * 40,
        )
        == 2
    )
    assert "maximum projection horizon of 28 days" in capsys.readouterr().err


def test_projected_number_mismatches_are_missing_with_a_report_reason(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log, records = _issued(tmp_path)
    capsys.readouterr()
    for record in records:
        record["numbering_basis"] = "SCHEDULE_PROJECTED"
        record["numbering_projection_start"] = {
            "draw_number": "115000300",
            "draw_date": "2026-12-19",
        }
        record["settlement_sha256"] = record_sha256(record)
    projected = log.with_name("projected.jsonl")
    projected.write_text(
        "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
        encoding="utf-8",
    )
    settled = log.with_name("settled.jsonl")
    actual = (
        ReplayDraw(
            LotteryType.DAILY_539,
            "115000999",
            date(2026, 12, 21),
            (1, 3, 18, 29, 37),
            None,
        ),
        ReplayDraw(
            LotteryType.DAILY_539,
            "115000302",
            date(2026, 12, 25),
            (1, 3, 18, 29, 37),
            None,
        ),
    )
    assert (
        settle_cli.main(
            [
                "--records",
                str(projected),
                "--draw-db",
                str(_db(tmp_path)),
                "--output",
                str(settled),
            ],
            draw_loader=lambda _db, lottery: actual if lottery is LotteryType.DAILY_539 else (),
        )
        == 0
    )
    capsys.readouterr()
    mismatches = _lines(settled)
    assert len(mismatches) == 3
    assert {record["status"] for record in mismatches} == {"PROJECTED_NUMBER_MISMATCH"}
    report = build_report(load_observations(log.parent), {})
    rows = cast(list[dict[str, object]], report["summary"])
    daily_rows = [
        row for row in rows if row["lottery_type"] == "DAILY_539" and "missing_draws" in row
    ]
    assert sum(cast(int, row["missing_draws"]) for row in daily_rows) == 3
    reasons = [
        reason
        for row in daily_rows
        for reason in cast(list[dict[str, object]], row.get("missing_reasons", []))
    ]
    assert len(reasons) == 3
    assert all(reason["status"] == "PROJECTED_NUMBER_MISMATCH" for reason in reasons)
    assert all("no official draw has both" in cast(str, reason["reason"]) for reason in reasons)
    assert weekly_report_cli.main(["--log-dir", str(log.parent)]) == 0
    markdown = capsys.readouterr().out
    assert "PROJECTED_NUMBER_MISMATCH" in markdown
    assert "no official draw has both" in markdown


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
