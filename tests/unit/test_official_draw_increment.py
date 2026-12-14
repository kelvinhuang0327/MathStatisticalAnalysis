"""Official draw increment: fixture parsing and whole-batch validation (no network)."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest
from tools.msa_sync_draws import fixture_transport

from lottolab.application.draw_automation import DrawProviderContractError, ProviderDrawRecord
from lottolab.domain.draws import LotteryType
from lottolab.infrastructure.official_draw_increment import (
    OfficialBatchRejected,
    StoredDraw,
    next_period,
    validate_increment,
)
from lottolab.infrastructure.taiwan_lottery_draw_provider import TaiwanLotteryDrawProvider

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures/official_draws/tlcapiweb_2026-12-14"
AS_OF = date(2026, 12, 14)
BIG, D539, POWER = LotteryType.BIG_LOTTO, LotteryType.DAILY_539, LotteryType.POWER_LOTTO


def _fixture_records(game: LotteryType) -> tuple[ProviderDrawRecord, ...]:
    provider = TaiwanLotteryDrawProvider(transport=fixture_transport(FIXTURES))
    return provider.fetch_draws(
        lottery_type=game, date_from=date(2026, 12, 1), date_to=AS_OF
    ).records


def _by_number(game: LotteryType) -> dict[str, ProviderDrawRecord]:
    return {record.draw_number: record for record in _fixture_records(game)}


def test_fixture_parses_all_three_games() -> None:
    big, daily, power = _by_number(BIG), _by_number(D539), _by_number(POWER)
    assert (len(big), len(daily), len(power)) == (5, 11, 3)

    stored_big = big["115000112"]
    assert stored_big.draw_date == date(2026, 12, 8)
    assert stored_big.main_numbers == (7, 12, 13, 40, 44, 45)
    assert stored_big.special_numbers == (33,)

    assert daily["115000296"].main_numbers == (5, 14, 21, 23, 30)
    assert daily["115000296"].special_numbers == ()

    second_zone = power["115000098"]
    assert second_zone.main_numbers == (3, 5, 15, 17, 25, 34)
    assert second_zone.special_numbers == (2,)
    assert all(1 <= record.special_numbers[0] <= 8 for record in power.values())


def test_fixture_extra_draw_off_the_weekly_schedule_is_parsed() -> None:
    extra = _by_number(BIG)["115000114"]
    # Big Lotto normally draws on Tuesday and Friday; 2026-12-12 is a Saturday.
    assert extra.draw_date == date(2026, 12, 12)
    assert extra.draw_date.weekday() == 5
    assert extra.special_numbers == (40,)


def test_fixture_rows_missing_power_second_zone_are_rejected(tmp_path: Path) -> None:
    body = json.loads((FIXTURES / "SuperLotto638Result.json").read_text(encoding="utf-8"))
    body["content"]["superLotto638Res"][0]["drawNumberSize"].pop()
    (tmp_path / "SuperLotto638Result.json").write_text(json.dumps(body), encoding="utf-8")
    provider = TaiwanLotteryDrawProvider(transport=fixture_transport(tmp_path))
    with pytest.raises(DrawProviderContractError, match="unexpected length"):
        provider.fetch_draws(lottery_type=POWER, date_from=date(2026, 12, 1), date_to=AS_OF)


def _stored(record: ProviderDrawRecord) -> StoredDraw:
    return StoredDraw(
        record.draw_number, record.draw_date, record.main_numbers, record.special_numbers
    )


def _existing() -> dict[LotteryType, tuple[StoredDraw, ...]]:
    return {
        game: tuple(
            _stored(record)
            for record in _fixture_records(game)
            if record.draw_date <= date(2026, 12, 8)
        )
        for game in (BIG, D539, POWER)
    }


def _fetched_from(
    day: date,
) -> dict[LotteryType, list[ProviderDrawRecord]]:
    return {
        game: [record for record in _fixture_records(game) if record.draw_date >= day]
        for game in (BIG, D539, POWER)
    }


def _row(
    game: LotteryType, number: str, day: date, main: tuple[int, ...], special: tuple[int, ...]
) -> ProviderDrawRecord:
    return ProviderDrawRecord(game, number, day, main, special)


def test_valid_batch_returns_only_new_consecutive_draws() -> None:
    fetched = _fetched_from(date(2026, 12, 7))
    accepted = validate_increment(_existing(), fetched, as_of=AS_OF)
    assert [r.draw_number for r in accepted[BIG]] == ["115000113", "115000114"]
    assert [r.draw_number for r in accepted[D539]] == [
        "115000297",
        "115000298",
        "115000299",
        "115000300",
    ]
    assert [r.draw_number for r in accepted[POWER]] == ["115000099"]


def test_no_new_draws_is_an_empty_increment() -> None:
    fetched = {
        game: [r for r in rows if r.draw_date <= date(2026, 12, 8)]
        for game, rows in _fetched_from(date(2026, 12, 7)).items()
    }
    accepted = validate_increment(_existing(), fetched, as_of=AS_OF)
    assert all(rows == () for rows in accepted.values())


def _replace(
    rows: list[ProviderDrawRecord], number: str, new: ProviderDrawRecord | None
) -> list[ProviderDrawRecord]:
    kept = [r for r in rows if r.draw_number != number]
    return kept if new is None else [*kept, new]


VIOLATIONS: dict[str, tuple[LotteryType, str, ProviderDrawRecord | None, str]] = {
    "skipped_period": (BIG, "115000113", None, "not consecutive"),
    "main_out_of_range": (
        BIG,
        "115000113",
        _row(BIG, "115000113", date(2026, 12, 11), (3, 9, 18, 27, 36, 50), (12,)),
        "main number outside 1-49",
    ),
    "power_second_zone_out_of_range": (
        POWER,
        "115000099",
        _row(POWER, "115000099", date(2026, 12, 10), (6, 13, 20, 27, 34, 38), (9,)),
        "special number outside 1-8",
    ),
    "power_main_out_of_range": (
        POWER,
        "115000099",
        _row(POWER, "115000099", date(2026, 12, 10), (6, 13, 20, 27, 34, 39), (8,)),
        "main number outside 1-38",
    ),
    "wrong_main_count": (
        D539,
        "115000297",
        _row(D539, "115000297", date(2026, 12, 9), (2, 11, 19, 28), ()),
        "expected 5 main numbers",
    ),
    "539_has_no_special": (
        D539,
        "115000297",
        _row(D539, "115000297", date(2026, 12, 9), (2, 11, 19, 28, 37), (1,)),
        "expected 0 special numbers",
    ),
    "repeated_main_number": (
        D539,
        "115000297",
        _row(D539, "115000297", date(2026, 12, 9), (2, 11, 11, 28, 37), ()),
        "repeated main number",
    ),
    "big_special_repeats_main": (
        BIG,
        "115000113",
        _row(BIG, "115000113", date(2026, 12, 11), (3, 9, 18, 27, 36, 45), (45,)),
        "special number repeats a main number",
    ),
    "overwrite_existing_draw": (
        BIG,
        "115000112",
        _row(BIG, "115000112", date(2026, 12, 8), (7, 12, 13, 40, 44, 46), (33,)),
        "never overwritten",
    ),
    "existing_draw_missing_from_source": (POWER, "115000098", None, "not confirmed"),
    "date_after_as_of": (
        POWER,
        "115000099",
        _row(POWER, "115000099", date(2026, 12, 17), (6, 13, 20, 27, 34, 38), (8,)),
        "after 2026-12-14",
    ),
    "older_gap_backfill": (
        D539,
        "115000999",
        _row(D539, "115000999", date(2026, 12, 6), (1, 2, 3, 4, 5), ()),
        "gaps are not back-filled",
    ),
}


@pytest.mark.parametrize("case", sorted(VIOLATIONS))
def test_any_violation_rejects_the_whole_batch(case: str) -> None:
    game, number, replacement, message = VIOLATIONS[case]
    fetched = _fetched_from(date(2026, 12, 7))
    fetched[game] = _replace(fetched[game], number, replacement)
    with pytest.raises(OfficialBatchRejected, match=message) as raised:
        validate_increment(_existing(), fetched, as_of=AS_OF)
    # The other two games are valid, yet nothing is returned for them either.
    assert raised.value.violations
    assert all(game.value in violation for violation in raised.value.violations)


def test_duplicate_period_rejects_the_batch() -> None:
    fetched = _fetched_from(date(2026, 12, 7))
    fetched[POWER].append(fetched[POWER][-1])
    with pytest.raises(OfficialBatchRejected, match="returned 2 times"):
        validate_increment(_existing(), fetched, as_of=AS_OF)


def test_missing_game_rejects_the_batch() -> None:
    fetched = _fetched_from(date(2026, 12, 7))
    del fetched[D539]
    with pytest.raises(OfficialBatchRejected, match="all three games"):
        validate_increment(_existing(), fetched, as_of=AS_OF)


def test_period_rolls_over_with_the_calendar_year() -> None:
    assert next_period("115000105", date(2026, 12, 29)) == "115000106"
    assert next_period("115000105", date(2027, 1, 1)) == "116000001"
    assert next_period("115000105", date(2028, 1, 1)) is None

    existing = _existing()
    anchor = StoredDraw("115000120", date(2026, 12, 29), (1, 2, 3, 4, 5, 6), (7,))
    existing[BIG] = (anchor,)
    fetched = _fetched_from(date(2026, 12, 7))
    fetched[BIG] = [
        _row(BIG, "115000120", anchor.draw_date, anchor.main_numbers, anchor.special_numbers),
        _row(BIG, "116000001", date(2027, 1, 1), (8, 9, 10, 11, 12, 13), (14,)),
    ]
    accepted = validate_increment(existing, fetched, as_of=date(2027, 1, 2))
    assert [r.draw_number for r in accepted[BIG]] == ["116000001"]

    fetched[BIG][1] = _row(BIG, "115000121", date(2027, 1, 1), (8, 9, 10, 11, 12, 13), (14,))
    with pytest.raises(OfficialBatchRejected, match="expected 116000001"):
        validate_increment(existing, fetched, as_of=date(2027, 1, 2))
