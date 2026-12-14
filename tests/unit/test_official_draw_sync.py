from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from lottolab.application.holdout.promotion import (
    DrawReadMode,
    draw_upper_bound,
    visible_history,
)
from lottolab.domain.draws import LotteryType
from lottolab.infrastructure.official_draw_sync import (
    OfficialDraw,
    OfficialDrawPageError,
    parse_official_result_page,
    validate_increment,
)

_PAGE_FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "official_draws"
    / "2026-12-14"
    / "result_all.html"
)


def _page() -> dict[LotteryType, OfficialDraw]:
    return parse_official_result_page(_PAGE_FIXTURE.read_text(encoding="utf-8-sig"))


def _existing() -> dict[LotteryType, tuple[OfficialDraw, ...]]:
    return {
        LotteryType.BIG_LOTTO: (
            OfficialDraw(
                LotteryType.BIG_LOTTO,
                "115000112",
                date(2026, 12, 8),
                (7, 12, 13, 40, 44, 45),
                (33,),
            ),
        ),
        LotteryType.DAILY_539: (
            OfficialDraw(
                LotteryType.DAILY_539,
                "115000296",
                date(2026, 12, 8),
                (5, 14, 21, 23, 30),
                (),
            ),
        ),
        LotteryType.POWER_LOTTO: (
            OfficialDraw(
                LotteryType.POWER_LOTTO,
                "115000098",
                date(2026, 12, 8),
                (3, 8, 12, 17, 21, 32),
                (4,),
            ),
        ),
    }


def _candidates(
    page: dict[LotteryType, OfficialDraw],
) -> dict[LotteryType, tuple[OfficialDraw, ...]]:
    daily = LotteryType.DAILY_539
    return {
        LotteryType.BIG_LOTTO: (page[LotteryType.BIG_LOTTO],),
        daily: (
            OfficialDraw(daily, "115000297", date(2026, 12, 9), (10, 11, 12, 25, 26), ()),
            OfficialDraw(daily, "115000298", date(2026, 12, 10), (2, 14, 30, 32, 39), ()),
            OfficialDraw(daily, "115000299", date(2026, 12, 11), (28, 29, 31, 36, 37), ()),
            page[daily],
        ),
        LotteryType.POWER_LOTTO: (page[LotteryType.POWER_LOTTO],),
    }


def test_recorded_official_page_parses_all_three_lotteries() -> None:
    page = _page()

    assert page[LotteryType.BIG_LOTTO] == OfficialDraw(
        LotteryType.BIG_LOTTO,
        "115000113",
        date(2026, 12, 11),
        (8, 21, 25, 39, 48, 49),
        (38,),
    )
    assert page[LotteryType.DAILY_539].draw_number == "115000300"
    assert page[LotteryType.DAILY_539].special_numbers == ()
    assert page[LotteryType.POWER_LOTTO].draw_number == "115000099"
    assert page[LotteryType.POWER_LOTTO].special_numbers == (3,)


def test_extra_draw_date_is_kept_and_consecutive_period_is_accepted() -> None:
    html = _PAGE_FIXTURE.read_text(encoding="utf-8-sig")
    # Add a second same-week Big Lotto issue to the captured latest-page snapshot.
    extra_draw_html = html.replace("115000113", "115000114", 1).replace(
        "115 年 12 月 11 日", "115 年 12 月 10 日", 1
    )
    page = parse_official_result_page(extra_draw_html)
    assert page[LotteryType.BIG_LOTTO].draw_number == "115000114"
    assert page[LotteryType.BIG_LOTTO].draw_date == date(2026, 12, 10)

    candidates = _candidates(page)
    candidates[LotteryType.BIG_LOTTO] = (
        OfficialDraw(
            LotteryType.BIG_LOTTO,
            "115000113",
            date(2026, 12, 9),
            (2, 6, 14, 24, 30, 46),
            (38,),
        ),
        page[LotteryType.BIG_LOTTO],
    )

    updates = validate_increment(
        _existing(),
        candidates,
        page,
        as_of=date(2026, 12, 14),
    )

    assert [draw.draw_number for draw in updates[LotteryType.BIG_LOTTO]] == [
        "115000113",
        "115000114",
    ]


@pytest.mark.parametrize("failure", ["gap", "range", "quantity", "existing_period"])
def test_any_invalid_lottery_rejects_the_whole_increment(failure: str) -> None:
    page = _page()
    candidates = _candidates(page)
    daily = LotteryType.DAILY_539
    rows = list(candidates[daily])
    if failure == "gap":
        rows.pop(0)
    elif failure == "range":
        rows[0] = OfficialDraw(
            daily,
            rows[0].draw_number,
            rows[0].draw_date,
            (10, 11, 12, 25, 40),
            (),
        )
    elif failure == "quantity":
        rows[0] = OfficialDraw(
            daily,
            rows[0].draw_number,
            rows[0].draw_date,
            (10, 11, 12, 25),
            (),
        )
    else:
        rows.insert(0, _existing()[daily][0])
    candidates[daily] = tuple(rows)

    with pytest.raises(OfficialDrawPageError):
        validate_increment(
            _existing(),
            candidates,
            page,
            as_of=date(2026, 12, 14),
        )


def test_latest_page_must_match_the_final_api_record() -> None:
    page = _page()
    candidates = _candidates(page)
    daily = LotteryType.DAILY_539
    candidates[daily] = candidates[daily][:-1]

    with pytest.raises(OfficialDrawPageError, match="does not match the official page"):
        validate_increment(
            _existing(),
            candidates,
            page,
            as_of=date(2026, 12, 14),
        )


def test_new_results_remain_outside_experiment_and_holdout_bounds_are_unchanged() -> None:
    boundary_path = Path(__file__).resolve().parents[2] / "config" / "holdout_boundaries.json"
    before = boundary_path.read_bytes()
    page = _page()
    additions = validate_increment(
        _existing(),
        _candidates(page),
        page,
        as_of=date(2026, 12, 14),
    )

    for lottery_type, draws in additions.items():
        selection_end = draw_upper_bound(lottery_type.value, DrawReadMode.EXPERIMENT)
        assert selection_end is not None
        periods = [draw.draw_number for draw in draws]
        assert periods
        assert all(int(period) > selection_end for period in periods)
        with pytest.raises(ValueError, match="exceeds selection end"):
            visible_history(lottery_type.value, periods, DrawReadMode.EXPERIMENT)
        assert draw_upper_bound(lottery_type.value, DrawReadMode.EXPERIMENT) == selection_end

    assert boundary_path.read_bytes() == before
