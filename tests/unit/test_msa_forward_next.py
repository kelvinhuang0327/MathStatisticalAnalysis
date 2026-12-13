from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from tools.msa_forward_next import InputError, main, next_draw_id, target_for_next_draw

from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw

TAIPEI = ZoneInfo("Asia/Taipei")


def _draw(draw_id: str, when: date) -> ReplayDraw:
    return ReplayDraw(LotteryType.BIG_LOTTO, draw_id, when, (1, 2, 3, 4, 5, 6), 49)


def test_next_period_uses_the_next_weekly_draw() -> None:
    target_id, target_date = target_for_next_draw(
        (_draw("115000099", date(2026, 1, 6)),),
        closed_dates=(),
        now=datetime(2026, 1, 8, 12, tzinfo=TAIPEI),
    )

    assert (target_id, target_date) == ("115000100", date(2026, 1, 9))


def test_first_draw_after_calendar_year_change_resets_period_id() -> None:
    target_id, target_date = target_for_next_draw(
        (_draw("115000999", date(2026, 12, 29)),),
        closed_dates=(),
        now=datetime(2026, 12, 30, 12, tzinfo=TAIPEI),
    )

    assert (target_id, target_date) == ("116000001", date(2027, 1, 1))
    assert next_draw_id("115000999", date(2026, 12, 29), target_date) == "116000001"


def test_closed_draw_date_is_read_from_cli_parameter(tmp_path: Path) -> None:
    command: list[str] = []
    draws = (_draw("115000100", date(2026, 12, 22)),)
    result = main(
        [
            "--db",
            str(tmp_path / "draw-copy.db"),
            "--log",
            str(tmp_path / "forward.jsonl"),
            "--closed-date",
            "2026-12-25",
        ],
        now=datetime(2026, 12, 23, 12, tzinfo=TAIPEI),
        draw_loader=lambda _database, _lottery: draws,
        record_runner=command.extend,
    )

    assert result == 0
    assert command[command.index("--target-draw-id") + 1] == "115000101"
    assert command[command.index("--target-draw-date") + 1] == "2026-12-29"
    assert command[-1] == "--write"


@pytest.mark.parametrize("hour, minute", [(20, 0), (20, 1)])
def test_draw_date_at_or_after_2000_refuses_to_write(
    tmp_path: Path, hour: int, minute: int
) -> None:
    called = False

    def record_runner(_command: Sequence[str]) -> None:
        nonlocal called
        called = True

    result = main(
        [
            "--db",
            str(tmp_path / "draw-copy.db"),
            "--log",
            str(tmp_path / "forward.jsonl"),
        ],
        now=datetime(2026, 1, 9, hour, minute, tzinfo=TAIPEI),
        draw_loader=lambda _database, _lottery: (_draw("115000099", date(2026, 1, 6)),),
        record_runner=record_runner,
    )

    assert result == 2
    assert not called


def test_id_year_must_match_latest_draw_date() -> None:
    with pytest.raises(InputError, match="does not match"):
        next_draw_id("114000099", date(2026, 1, 6), date(2026, 1, 9))
