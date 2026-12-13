"""Pre-draw forward log of structural ("_layout") tickets (plan tasks N3 and D1).

Before each draw, every strategy's next tickets are written twice:
the structural variant (the strategy's preferred numbers on the best-known
layout, the default) and the original tickets beside it. Each line of the log
is one strategy for one target draw. Lines are hash-chained, so a later edit or
a removed line breaks the chain, and each line carries the time it was written,
so only lines written before the draw are counted when the draw is scored.

The log is plain JSON Lines in a file the caller chooses (a ``_scratch`` copy,
never the formal database). Scoring reports descriptive statistics only: the
success rate of each version, the mean exact win probability (the exact
expectation) and the random-ticket probability. It runs no validity test.

Big Lotto, 539 and Power Lotto lines share the format; ``lottery_type`` tells
them apart. A Power Lotto ticket lists its six first-zone numbers and then its
second-zone number. Each lottery is best kept in its own log file, because
draw ids of different lotteries can be equal; scoring only reads the lines of
the lottery it is asked for.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime, time, timedelta, timezone
from fractions import Fraction
from pathlib import Path
from typing import Final, Protocol, cast

from lottolab.application.biglotto_layout_catalog import OFFICIAL_ANY_PRIZE
from lottolab.application.biglotto_structural_variants import StructuralVariant
from lottolab.application.layout_paired_backtest import portfolio_wins
from lottolab.application.other_lottery_forward_variants import power_portfolio_wins, t539_wins

FORWARD_LOG_VERSION: Final = "structural-forward-log-v1"
LOTTERY_TYPES: Final = ("BIG_LOTTO", "DAILY_539", "POWER_LOTTO")
GENESIS_HASH: Final = "0" * 64
TAIPEI: Final = timezone(timedelta(hours=8))
# All three lotteries are drawn at about 20:30 Taipei time; a line must be written earlier.
DRAW_CUTOFF_LOCAL: Final = time(20, 0)


class ForwardLogError(ValueError):
    """The log is malformed, its chain is broken, or a write is not allowed."""


class LoggedVariant(Protocol):
    """What a line needs from a structural variant, for any of the lotteries."""

    @property
    def source_strategy_id(self) -> str: ...
    @property
    def definition(self) -> str: ...
    @property
    def tickets(self) -> tuple[tuple[int, ...], ...]: ...
    @property
    def original_tickets(self) -> tuple[tuple[int, ...], ...]: ...
    @property
    def structural_probability(self) -> Fraction: ...
    @property
    def original_probability(self) -> Fraction: ...
    @property
    def random_probability(self) -> Fraction: ...


def _check_lottery(lottery_type: str) -> str:
    if lottery_type not in LOTTERY_TYPES:
        raise ForwardLogError(f"unknown lottery type {lottery_type!r}")
    return lottery_type


@dataclass(frozen=True, slots=True)
class ForwardRecord:
    version: str
    lottery_type: str
    target_draw_id: str
    target_draw_date: str
    recorded_at: str
    history_last_draw_id: str
    source_commit: str
    strategy_id: str
    strategy_version: str
    definition: str
    structural_tickets: tuple[tuple[int, ...], ...]
    original_tickets: tuple[tuple[int, ...], ...]
    structural_probability: str
    original_probability: str
    random_probability: str
    previous_hash: str
    record_hash: str = ""

    def body(self) -> dict[str, object]:
        payload = asdict(self)
        payload.pop("record_hash")
        return payload


def draw_cutoff(target_draw_date: str) -> datetime:
    """Latest moment a line for this draw may be written (20:00 Taipei time)."""
    return datetime.combine(date.fromisoformat(target_draw_date), DRAW_CUTOFF_LOCAL, TAIPEI)


def _canonical(payload: Mapping[str, object]) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _hash(payload: Mapping[str, object]) -> str:
    return hashlib.sha256(_canonical(payload).encode()).hexdigest()


def _utc_text(moment: datetime) -> str:
    if moment.tzinfo is None:
        raise ForwardLogError("recorded_at must be timezone-aware")
    return moment.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_utc(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def build_records(
    variants: Sequence[tuple[LoggedVariant, str]] | Sequence[tuple[StructuralVariant, str]],
    *,
    target_draw_id: str,
    target_draw_date: str,
    history_last_draw_id: str,
    source_commit: str,
    recorded_at: datetime,
    previous_hash: str,
    lottery_type: str = "BIG_LOTTO",
) -> tuple[ForwardRecord, ...]:
    """Chain one record per ``(variant, strategy_version)`` after ``previous_hash``.

    Refuses to build records at or after the draw cutoff, so a line can never
    claim to be a pre-draw prediction when it was not.
    """
    if recorded_at >= draw_cutoff(target_draw_date):
        raise ForwardLogError(
            f"draw {target_draw_id} on {target_draw_date} is past its cutoff; "
            "forward lines must be written before the draw"
        )
    if int(history_last_draw_id) >= int(target_draw_id):
        raise ForwardLogError("history must end before the target draw")
    lottery = _check_lottery(lottery_type)
    stamp = _utc_text(recorded_at)
    records: list[ForwardRecord] = []
    link = previous_hash
    rows = cast(Sequence[tuple[LoggedVariant, str]], variants)
    for variant, strategy_version in sorted(rows, key=lambda item: item[0].source_strategy_id):
        unsigned = ForwardRecord(
            version=FORWARD_LOG_VERSION,
            lottery_type=lottery,
            target_draw_id=target_draw_id,
            target_draw_date=target_draw_date,
            recorded_at=stamp,
            history_last_draw_id=history_last_draw_id,
            source_commit=source_commit,
            strategy_id=variant.source_strategy_id,
            strategy_version=strategy_version,
            definition=variant.definition,
            structural_tickets=variant.tickets,
            original_tickets=variant.original_tickets,
            structural_probability=str(variant.structural_probability),
            original_probability=str(variant.original_probability),
            random_probability=str(variant.random_probability),
            previous_hash=link,
        )
        record = replace(unsigned, record_hash=_hash(unsigned.body()))
        records.append(record)
        link = record.record_hash
    return tuple(records)


def _tickets(raw: object) -> tuple[tuple[int, ...], ...]:
    if not isinstance(raw, list):
        raise ForwardLogError("tickets must be a list")
    tickets: list[tuple[int, ...]] = []
    for ticket in cast(list[object], raw):
        if not isinstance(ticket, list) or any(
            type(number) is not int for number in cast(list[object], ticket)
        ):
            raise ForwardLogError("each ticket must be a list of integers")
        tickets.append(tuple(cast(list[int], ticket)))
    return tuple(tickets)


def parse_line(line: str) -> ForwardRecord:
    try:
        raw: object = json.loads(line)
    except json.JSONDecodeError as error:
        raise ForwardLogError(f"not JSON: {error}") from error
    if not isinstance(raw, dict):
        raise ForwardLogError("each line must be a JSON object")
    data = cast(dict[str, object], raw)
    expected = set(ForwardRecord.__dataclass_fields__)
    if set(data) != expected:
        raise ForwardLogError(f"unexpected fields: {sorted(set(data) ^ expected)}")

    def text(key: str) -> str:
        value = data[key]
        if type(value) is not str:
            raise ForwardLogError(f"{key} must be a string")
        return value

    record = ForwardRecord(
        version=text("version"),
        lottery_type=text("lottery_type"),
        target_draw_id=text("target_draw_id"),
        target_draw_date=text("target_draw_date"),
        recorded_at=text("recorded_at"),
        history_last_draw_id=text("history_last_draw_id"),
        source_commit=text("source_commit"),
        strategy_id=text("strategy_id"),
        strategy_version=text("strategy_version"),
        definition=text("definition"),
        structural_tickets=_tickets(data["structural_tickets"]),
        original_tickets=_tickets(data["original_tickets"]),
        structural_probability=text("structural_probability"),
        original_probability=text("original_probability"),
        random_probability=text("random_probability"),
        previous_hash=text("previous_hash"),
        record_hash=text("record_hash"),
    )
    if record.version != FORWARD_LOG_VERSION:
        raise ForwardLogError(f"unknown log version {record.version!r}")
    if _hash(record.body()) != record.record_hash:
        raise ForwardLogError(f"record hash mismatch at {record.strategy_id}")
    return record


def read_log(path: Path) -> tuple[ForwardRecord, ...]:
    """Read and verify the whole chain. A missing file is an empty log."""
    if not path.exists():
        return ()
    records: list[ForwardRecord] = []
    link = GENESIS_HASH
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            record = parse_line(line)
        except ForwardLogError as error:
            raise ForwardLogError(f"line {number}: {error}") from error
        if record.previous_hash != link:
            raise ForwardLogError(f"line {number}: chain broken")
        records.append(record)
        link = record.record_hash
    return tuple(records)


def last_hash(records: Sequence[ForwardRecord]) -> str:
    return records[-1].record_hash if records else GENESIS_HASH


def new_variants[V: LoggedVariant | StructuralVariant](
    existing: Iterable[ForwardRecord],
    variants: Sequence[tuple[V, str]],
    target_draw_id: str,
    lottery_type: str = "BIG_LOTTO",
) -> tuple[tuple[V, str], ...]:
    """Drop strategies already logged for this draw; the first line counts."""
    logged = {
        r.strategy_id
        for r in existing
        if r.target_draw_id == target_draw_id and r.lottery_type == lottery_type
    }
    return tuple(item for item in variants if item[0].source_strategy_id not in logged)


def append_records(path: Path, records: Sequence[ForwardRecord]) -> None:
    """Append records after checking they extend the file's current chain."""
    current = read_log(path)
    if records and records[0].previous_hash != last_hash(current):
        raise ForwardLogError("records do not extend the current chain")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        for record in records:
            stream.write(_canonical(asdict(record)) + "\n")


@dataclass(frozen=True, slots=True)
class DrawOutcome:
    draw_id: str
    main_numbers: tuple[int, ...]
    special_number: int | None


@dataclass(frozen=True, slots=True)
class StrategyForwardScore:
    strategy_id: str
    periods: int
    structural_successes: int
    original_successes: int
    structural_rate: float
    original_rate: float
    structural_expectation: float
    original_expectation: float
    random_baseline: float
    structural_minus_random: float
    structural_z: float | None


def portfolio_won(
    lottery_type: str, tickets: Sequence[Sequence[int]], outcome: DrawOutcome
) -> bool:
    """Whether any ticket wins any official prize of its lottery."""
    if lottery_type == "BIG_LOTTO":
        if outcome.special_number is None:
            raise ForwardLogError(f"Big Lotto draw {outcome.draw_id} has no special number")
        return portfolio_wins(
            tickets, outcome.main_numbers, outcome.special_number, OFFICIAL_ANY_PRIZE
        )
    if lottery_type == "DAILY_539":
        return t539_wins(tickets, outcome.main_numbers)
    if lottery_type == "POWER_LOTTO":
        if outcome.special_number is None:
            raise ForwardLogError(f"Power Lotto draw {outcome.draw_id} has no second zone")
        return power_portfolio_wins(tickets, outcome.main_numbers, outcome.special_number)
    raise ForwardLogError(f"unknown lottery type {lottery_type!r}")


def score_log(
    records: Iterable[ForwardRecord],
    outcomes: Mapping[str, DrawOutcome],
    lottery_type: str = "BIG_LOTTO",
) -> tuple[tuple[StrategyForwardScore, ...], int]:
    """Score lines written before their draw against the drawn numbers.

    Only lines of ``lottery_type`` are read, and ``outcomes`` must be that
    lottery's draws. Returns per-strategy scores and the number of lines left
    out because they were written at or after their draw's cutoff (they never
    count).
    """
    lottery = _check_lottery(lottery_type)
    late = 0
    groups: dict[str, list[tuple[ForwardRecord, DrawOutcome]]] = {}
    for record in records:
        if record.lottery_type != lottery:
            continue
        outcome = outcomes.get(record.target_draw_id)
        if outcome is None:
            continue
        if _parse_utc(record.recorded_at) >= draw_cutoff(record.target_draw_date):
            late += 1
            continue
        groups.setdefault(record.strategy_id, []).append((record, outcome))
    scores: list[StrategyForwardScore] = []
    for strategy_id, rows in sorted(groups.items()):
        n = len(rows)
        structural = original = 0
        structural_p = original_p = random_p = Fraction()
        for record, outcome in rows:
            structural += portfolio_won(lottery, record.structural_tickets, outcome)
            original += portfolio_won(lottery, record.original_tickets, outcome)
            structural_p += Fraction(record.structural_probability)
            original_p += Fraction(record.original_probability)
            random_p += Fraction(record.random_probability)
        mean_structural = float(structural_p / n)
        variance = sum(
            float(Fraction(r.structural_probability) * (1 - Fraction(r.structural_probability)))
            for r, _ in rows
        )
        z = (structural - float(structural_p)) / math.sqrt(variance) if variance > 0 else None
        scores.append(
            StrategyForwardScore(
                strategy_id=strategy_id,
                periods=n,
                structural_successes=structural,
                original_successes=original,
                structural_rate=structural / n,
                original_rate=original / n,
                structural_expectation=mean_structural,
                original_expectation=float(original_p / n),
                random_baseline=float(random_p / n),
                structural_minus_random=structural / n - float(random_p / n),
                structural_z=z,
            )
        )
    return tuple(scores), late
