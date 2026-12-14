"""Plan and validate an append-only increment of official Taiwan Lottery draws.

The official JSON API (``TaiwanLotteryDrawProvider``) is read from each game's
latest stored draw through ``as_of``. The stored latest draw must come back
unchanged, every new draw must continue the period sequence without a gap,
and every number must fit the game's rules. Extra draws (加開) are accepted on
any calendar day as long as their period continues the sequence; no weekday
schedule is assumed. Any violation in any game rejects the whole batch.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Protocol

from lottolab.application.draw_automation import ProviderDrawRecord, ProviderFetchResult
from lottolab.domain.draws import LotteryType

OFFICIAL_PROVIDER_ID = "TAIWAN_LOTTERY_OFFICIAL_API"
_PERIOD = re.compile(r"(?P<year>\d{3})(?P<sequence>\d{6})")


@dataclass(frozen=True, slots=True)
class GameRules:
    main_count: int
    main_pool: int
    special_count: int
    special_pool: int


GAME_RULES: dict[LotteryType, GameRules] = {
    LotteryType.BIG_LOTTO: GameRules(6, 49, 1, 49),
    LotteryType.DAILY_539: GameRules(5, 39, 0, 0),
    # Power Lotto's special number is the second zone (1-8).
    LotteryType.POWER_LOTTO: GameRules(6, 38, 1, 8),
}


@dataclass(frozen=True, slots=True)
class StoredDraw:
    draw_number: str
    draw_date: date
    main_numbers: tuple[int, ...]
    special_numbers: tuple[int, ...]


class OfficialBatchRejected(ValueError):
    """At least one rule failed; no draw from any game may be written."""

    def __init__(self, violations: Sequence[str]) -> None:
        self.violations = tuple(violations)
        super().__init__(
            "official draw batch rejected; nothing will be written:\n  "
            + "\n  ".join(self.violations)
        )


class OfficialDrawSource(Protocol):
    def fetch_draws(
        self,
        *,
        lottery_type: LotteryType,
        date_from: date,
        date_to: date,
    ) -> ProviderFetchResult: ...


def _anchor(rows: Sequence[StoredDraw]) -> StoredDraw:
    return max(rows, key=lambda row: (row.draw_date, row.draw_number))


def next_period(previous: str, next_draw_date: date) -> str | None:
    """Return the period that must follow ``previous`` for a draw on ``next_draw_date``.

    Periods are ``<ROC year><6-digit sequence>`` and restart at ``000001`` in a
    new calendar year.
    """

    match = _PERIOD.fullmatch(previous)
    if match is None:
        return None
    year = int(match.group("year"))
    next_year = next_draw_date.year - 1911
    if next_year == year:
        return f"{year:03d}{int(match.group('sequence')) + 1:06d}"
    if next_year == year + 1:
        return f"{next_year:03d}000001"
    return None


def number_violations(game: LotteryType, record: ProviderDrawRecord) -> list[str]:
    rules = GAME_RULES[game]
    label = f"{game.value} {record.draw_number}"
    main = record.main_numbers
    special = record.special_numbers
    errors: list[str] = []
    if len(main) != rules.main_count:
        errors.append(f"{label}: expected {rules.main_count} main numbers, got {len(main)}")
    if any(type(n) is not int or not 1 <= n <= rules.main_pool for n in main):
        errors.append(f"{label}: main number outside 1-{rules.main_pool}: {list(main)}")
    if len(set(main)) != len(main):
        errors.append(f"{label}: repeated main number: {list(main)}")
    if len(special) != rules.special_count:
        errors.append(
            f"{label}: expected {rules.special_count} special numbers, got {len(special)}"
        )
    if any(type(n) is not int or not 1 <= n <= rules.special_pool for n in special):
        errors.append(f"{label}: special number outside 1-{rules.special_pool}: {list(special)}")
    if game is LotteryType.BIG_LOTTO and set(main) & set(special):
        errors.append(f"{label}: special number repeats a main number")
    return errors


def validate_increment(
    existing: Mapping[LotteryType, Sequence[StoredDraw]],
    fetched: Mapping[LotteryType, Sequence[ProviderDrawRecord]],
    *,
    as_of: date,
) -> dict[LotteryType, tuple[ProviderDrawRecord, ...]]:
    """Return only the new draws per game, or raise ``OfficialBatchRejected``."""

    violations: list[str] = []
    if set(existing) != set(GAME_RULES) or set(fetched) != set(GAME_RULES):
        raise OfficialBatchRejected(["all three games are required in one batch"])

    accepted: dict[LotteryType, tuple[ProviderDrawRecord, ...]] = {}
    for game in GAME_RULES:
        stored = existing[game]
        if not stored:
            violations.append(f"{game.value}: no stored draw to continue from")
            continue
        stored_by_number = {row.draw_number: row for row in stored}
        anchor = _anchor(stored)
        rows = sorted(fetched[game], key=lambda row: (row.draw_date, row.draw_number))

        for number, count in sorted(Counter(row.draw_number for row in rows).items()):
            if count > 1:
                violations.append(f"{game.value} {number}: period returned {count} times")
        for day, count in sorted(Counter(row.draw_date for row in rows).items()):
            if count > 1:
                violations.append(f"{game.value} {day.isoformat()}: {count} draws on one day")

        new_rows: list[ProviderDrawRecord] = []
        anchor_confirmed = False
        for row in rows:
            if row.lottery_type is not game:
                violations.append(f"{game.value} {row.draw_number}: wrong lottery type")
                continue
            violations.extend(number_violations(game, row))
            if row.draw_date > as_of:
                violations.append(
                    f"{game.value} {row.draw_number}: draw date {row.draw_date} after {as_of}"
                )
            previous = stored_by_number.get(row.draw_number)
            if previous is not None:
                same = (
                    previous.draw_date == row.draw_date
                    and previous.main_numbers == row.main_numbers
                    and previous.special_numbers == row.special_numbers
                )
                if not same:
                    violations.append(
                        f"{game.value} {row.draw_number}: differs from the stored draw; "
                        "existing draws are never overwritten"
                    )
                if row.draw_number == anchor.draw_number:
                    anchor_confirmed = same
                continue
            if row.draw_date <= anchor.draw_date:
                violations.append(
                    f"{game.value} {row.draw_number}: not stored and not after the latest "
                    f"stored draw {anchor.draw_number}; gaps are not back-filled here"
                )
                continue
            new_rows.append(row)

        if not anchor_confirmed:
            violations.append(
                f"{game.value} {anchor.draw_number}: latest stored draw was not confirmed "
                "by the official source"
            )

        previous_number, previous_date = anchor.draw_number, anchor.draw_date
        for row in new_rows:
            expected = next_period(previous_number, row.draw_date)
            if row.draw_number != expected:
                violations.append(
                    f"{game.value} {row.draw_number}: period is not consecutive "
                    f"(expected {expected} after {previous_number})"
                )
            if row.draw_date <= previous_date:
                violations.append(f"{game.value} {row.draw_number}: draw date not increasing")
            previous_number, previous_date = row.draw_number, row.draw_date
        accepted[game] = tuple(new_rows)

    if violations:
        raise OfficialBatchRejected(violations)
    return accepted


def fetch_increment(
    source: OfficialDrawSource,
    existing: Mapping[LotteryType, Sequence[StoredDraw]],
    *,
    as_of: date,
) -> dict[LotteryType, tuple[ProviderDrawRecord, ...]]:
    """Read official draws from each game's latest stored date and validate them."""

    fetched: dict[LotteryType, tuple[ProviderDrawRecord, ...]] = {}
    for game in GAME_RULES:
        stored = existing.get(game, ())
        if not stored:
            fetched[game] = ()
            continue
        anchor = _anchor(stored)
        if anchor.draw_date > as_of:
            raise OfficialBatchRejected(
                [f"{game.value}: latest stored draw {anchor.draw_number} is after {as_of}"]
            )
        result = source.fetch_draws(lottery_type=game, date_from=anchor.draw_date, date_to=as_of)
        if result.provider_id != OFFICIAL_PROVIDER_ID:
            raise OfficialBatchRejected([f"unexpected provider {result.provider_id}"])
        fetched[game] = result.records
    return validate_increment(existing, fetched, as_of=as_of)


__all__ = [
    "GAME_RULES",
    "OfficialBatchRejected",
    "StoredDraw",
    "fetch_increment",
    "next_period",
    "number_violations",
    "validate_increment",
]
