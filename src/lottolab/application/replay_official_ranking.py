"""Rule-bound primitives for the formal replay ranking.

A period counts as a win when any ticket wins any official prize. For Big Lotto
that includes 普獎 (three main numbers without the special), the project's one
success definition (OFFICIAL_ANY_PRIZE); 539 and Power Lotto count every tier.

Big Lotto uses the historical issue boundary for 柒獎 (two main plus
special). The optional read-only cache stores both fair-draw events together.
Callers must establish that saved tickets and draws are complete before scoring.
"""

import hashlib
import json
import logging
import math
import os
import re
import sqlite3
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from fractions import Fraction
from functools import cache, lru_cache
from itertools import groupby
from math import comb
from pathlib import Path
from threading import Lock
from typing import Any, TypeGuard, cast

from lottolab.application.big_lotto_bitparallel_probability import evaluate_big_lotto_bitparallel
from lottolab.application.biglotto_best_layout import Tickets, validate_big_lotto_tickets
from lottolab.application.geometry_class_probability import (
    geometry_class_composition_count,
    geometry_class_expectations,
)
from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.application.t539_best_layout import exact_t539_success_probability
from lottolab.domain import era_scorer
from lottolab.domain.lottery_rules import (
    BIG_LOTTO_RULE_CONTRACT,
    DAILY_539_RULE_CONTRACT,
    POWER_LOTTO_RULE_CONTRACT,
    BigLottoPrizeTier,
    resolve_big_lotto_prize_tier,
    score_big_lotto_ticket,
)
from lottolab.domain.prize_evaluation import (
    DAILY_FIVE39_PRIZE_RULE_CONTRACT,
    POWER_LOTTO_PRIZE_RULE_CONTRACT,
)
from lottolab.research.b649_official_any_prize_exact import (
    DrawMasks,
    all_main_draw_masks,
)
from lottolab.research.b649_official_ranked_prize_exact import (
    evaluate_portfolio as evaluate_ranked_portfolio,
)
from lottolab.research.b649_official_ranked_prize_exact import (
    independent_random_official_ranked_prize,
)

JsonObject = dict[str, Any]
_draws_lock = Lock()
EXACT_EXPECTATION_CACHE_DB_ENV = "LOTTOLAB_EXACT_EXPECTATION_CACHE_DB"
_exact_expectation_cache_lock = Lock()
_exact_expectation_cache_path: str | None = None
_exact_expectation_cache_connection: sqlite3.Connection | None = None
_logger = logging.getLogger(__name__)
_DEFAULT_BITPARALLEL_EVALUATOR = evaluate_big_lotto_bitparallel
# Keep the established module-level evaluation hook for callers and tests that
# replace the slow-route evaluator. Its production implementation is now exact
# and bit-parallel; the independent reference remains in the research engine.
evaluate_portfolio = _DEFAULT_BITPARALLEL_EVALUATOR

# K3 sample medians at this ceiling are 10x+ for 4-10 tickets and within 10% for 11+.
# Local process_time measurements put grouped counting at 0.10-0.23 s through
# 430k compositions and about 1.5 s near 2m; bit-parallel was 0.1-0.4 s.
GEOMETRY_CLASS_COMPOSITION_MAX = 450_000

# Win definition shared by every lottery in the ranking.
RANKING_WIN_DEFINITION = "OFFICIAL_ANY_PRIZE"
# Any-prize values live in their own table, so a cache built for the old
# ranked-prize event (普獎 excluded) is never read as any-prize values.
EXACT_EXPECTATION_CACHE_TABLE = "exact_any_prize_expectation"
# Schema v2 stores both events for one geometry. Reject v1 current-only rows.
EXACT_EXPECTATION_SCHEMA = f"""
CREATE TABLE {EXACT_EXPECTATION_CACHE_TABLE} (
    ticket_count INTEGER NOT NULL,
    geometry_key TEXT NOT NULL,
    rule_o TEXT NOT NULL,
    current TEXT NOT NULL,
    checksum TEXT NOT NULL,
    PRIMARY KEY(ticket_count,geometry_key)
) WITHOUT ROWID
"""


@dataclass(frozen=True, slots=True)
class BigLottoExpectations:
    rule_o: Fraction
    current: Fraction

    def __post_init__(self) -> None:
        if not 0 < self.rule_o <= self.current <= 1:
            raise ValueError("invalid exact expectation probabilities")

    def cache_values(self, ticket_count: int, geometry: str) -> tuple[str, str, str]:
        old, current = str(self.rule_o), str(self.current)
        payload = f"{ticket_count}|{geometry}|{old}|{current}"
        return old, current, hashlib.sha256(payload.encode()).hexdigest()

    @classmethod
    def from_cache(
        cls, ticket_count: int, geometry: str, old: object, current: object, checksum: object
    ) -> "BigLottoExpectations":
        if not isinstance(old, str) or not isinstance(current, str):
            raise ValueError("exact expectations must be fractions in text form")
        # At most C(49, 6) * 43 outcomes. Reject exponents and oversized
        # integers before Fraction attempts to interpret untrusted text.
        if not all(re.fullmatch(r"[0-9]{1,9}(/[0-9]{1,9})?", v) for v in (old, current)):
            raise ValueError("invalid exact expectation fraction")
        pair = cls(Fraction(old), Fraction(current))
        if pair.cache_values(ticket_count, geometry) != (old, current, checksum):
            raise ValueError("invalid exact expectation checksum or fraction format")
        if ticket_count == 1 and (
            pair.rule_o != single_ticket_probability("BIG_LOTTO", rule_o=True)
            or pair.current != single_ticket_probability("BIG_LOTTO")
        ):
            raise ValueError("exact expectation cache has an invalid one-ticket sentinel")
        return pair


def validate_exact_expectation_cache(
    connection: sqlite3.Connection, *, query_only: bool = True
) -> None:
    if query_only:
        connection.execute("PRAGMA query_only=ON")
    columns = connection.execute(f"PRAGMA table_info({EXACT_EXPECTATION_CACHE_TABLE})").fetchall()
    expected = (
        ("ticket_count", "INTEGER", 1, 1),
        ("geometry_key", "TEXT", 1, 2),
        ("rule_o", "TEXT", 1, 0),
        ("current", "TEXT", 1, 0),
        ("checksum", "TEXT", 1, 0),
    )
    actual = tuple((row[1], str(row[2]).upper(), row[3], row[5]) for row in columns)
    if actual != expected:
        raise ValueError(
            f"{EXACT_EXPECTATION_CACHE_TABLE} table is missing or has an incompatible schema"
        )

    sentinel_key = "[[0,43],[1,6]]"
    row = connection.execute(
        f"SELECT rule_o,current,checksum FROM {EXACT_EXPECTATION_CACHE_TABLE} "
        "WHERE ticket_count=1 AND geometry_key=?",
        (sentinel_key,),
    ).fetchone()
    if row is not None:
        BigLottoExpectations.from_cache(1, sentinel_key, *row)


def open_exact_expectation_cache_read_only(path: str | Path) -> sqlite3.Connection:
    """Open and validate the persistent cache without permitting database writes."""
    database = Path(path).expanduser().resolve(strict=True)
    connection = sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True, check_same_thread=False)
    try:
        validate_exact_expectation_cache(connection)
    except (sqlite3.Error, TypeError, ValueError, ZeroDivisionError):
        connection.close()
        raise
    return connection


def configure_exact_expectation_cache(path: str | Path | None) -> None:
    """Select one optional read-only cache for this process; invalid files fail closed."""
    global _exact_expectation_cache_connection, _exact_expectation_cache_path

    resolved = None if path is None or str(path) == "" else str(Path(path).expanduser().resolve())
    with _exact_expectation_cache_lock:
        if resolved == _exact_expectation_cache_path:
            return
        if _exact_expectation_cache_connection is not None:
            _exact_expectation_cache_connection.close()
            _exact_expectation_cache_connection = None
        _geometry_probability.cache_clear()
        _exact_expectation_cache_path = resolved
        if resolved is None:
            return
        try:
            _exact_expectation_cache_connection = open_exact_expectation_cache_read_only(resolved)
        except (OSError, sqlite3.Error, TypeError, ValueError, ZeroDivisionError) as exc:
            _logger.warning("Ignoring exact expectation cache at %s: %s", resolved, exc)


def _disable_exact_expectation_cache_locked(reason: str) -> None:
    global _exact_expectation_cache_connection

    if _exact_expectation_cache_connection is not None:
        _exact_expectation_cache_connection.close()
        _exact_expectation_cache_connection = None
    _logger.warning("Ignoring exact expectation cache: %s", reason)


def _persistent_exact_expectation(
    key: tuple[tuple[int, int], ...], ticket_count: int
) -> BigLottoExpectations | None:
    environment_path = os.environ.get(EXACT_EXPECTATION_CACHE_DB_ENV)
    if environment_path:
        selected = str(Path(environment_path).expanduser().resolve())
        with _exact_expectation_cache_lock:
            configured = _exact_expectation_cache_path
        if selected != configured:
            configure_exact_expectation_cache(selected)

    geometry_key = portfolio_geometry_key_json(key)
    with _exact_expectation_cache_lock:
        connection = _exact_expectation_cache_connection
        if connection is None:
            return None
        try:
            row = connection.execute(
                f"SELECT rule_o,current,checksum FROM {EXACT_EXPECTATION_CACHE_TABLE} "
                "WHERE ticket_count=? AND geometry_key=?",
                (ticket_count, geometry_key),
            ).fetchone()
        except sqlite3.Error as exc:
            _disable_exact_expectation_cache_locked(str(exc))
            return None
        if row is None:
            return None
        try:
            return BigLottoExpectations.from_cache(ticket_count, geometry_key, *row)
        except (TypeError, ValueError, ZeroDivisionError) as exc:
            _disable_exact_expectation_cache_locked(str(exc))
            return None


def portfolio_geometry_key(tickets: tuple[tuple[int, ...], ...]) -> tuple[tuple[int, int], ...]:
    """Count number membership patterns; invariant under renumbering the pool."""
    membership = [0] * 49
    for index, ticket in enumerate(tickets):
        if (
            len(ticket) != 6
            or len(set(ticket)) != 6
            or any(type(number) is not int or not 1 <= number <= 49 for number in ticket)
        ):
            raise ValueError("invalid Big Lotto ticket")
        for number in ticket:
            membership[number - 1] |= 1 << index
    if not tickets:
        raise ValueError("empty portfolio")
    return tuple(sorted(Counter(membership).items()))


def portfolio_geometry_key_json(key: tuple[tuple[int, int], ...]) -> str:
    """Serialize a geometry key in the stable compact form used by SQLite caches."""
    return json.dumps([list(part) for part in key], separators=(",", ":"))


def representative_tickets_from_geometry_key(
    key: tuple[tuple[int, int], ...], ticket_count: int
) -> tuple[tuple[int, ...], ...]:
    """Rebuild one portfolio with the requested membership geometry."""
    if type(ticket_count) is not int or ticket_count < 1:
        raise ValueError("ticket count must be a positive integer")
    for membership, count in key:
        if type(membership) is not int or membership < 0 or type(count) is not int or count < 1:
            raise ValueError("invalid portfolio geometry key")
    if (
        sum(count for _, count in key) != 49
        or max(mask for mask, _ in key).bit_length() != ticket_count
    ):
        raise ValueError("geometry key does not match pool or ticket count")
    tickets: list[list[int]] = [[] for _ in range(ticket_count)]
    number = 1
    for membership, count in key:
        for _ in range(count):
            for index, ticket in enumerate(tickets):
                if membership & (1 << index):
                    ticket.append(number)
            number += 1
    result = tuple(tuple(ticket) for ticket in tickets)
    if any(len(ticket) != 6 for ticket in result) or portfolio_geometry_key(result) != key:
        raise ValueError("geometry key does not describe a valid Big Lotto portfolio")
    return result


@cache
def _build_ranking_draws() -> DrawMasks:
    return all_main_draw_masks(49, 6)


def ranking_draws() -> DrawMasks:
    """Construct the shared draw space once, including concurrent requests."""
    with _draws_lock:
        return _build_ranking_draws()


def compute_geometry_expectations(
    key: tuple[tuple[int, int], ...], ticket_count: int
) -> BigLottoExpectations:
    """Return both exact events using the faster exact route for this geometry."""
    composition_count = geometry_class_composition_count(key, ticket_count)
    if composition_count <= GEOMETRY_CLASS_COMPOSITION_MAX:
        rule_o, current = geometry_class_expectations(key, ticket_count)
        return BigLottoExpectations(rule_o, current)

    tickets = representative_tickets_from_geometry_key(key, ticket_count)
    evaluator = (
        evaluate_portfolio
        if evaluate_portfolio is not _DEFAULT_BITPARALLEL_EVALUATOR
        else evaluate_big_lotto_bitparallel
    )
    result = evaluator(tickets)
    return BigLottoExpectations(result.m3_plus, result.official_any_prize)


@cache
def _geometry_probability(
    key: tuple[tuple[int, int], ...], ticket_count: int
) -> BigLottoExpectations:
    return _persistent_exact_expectation(key, ticket_count) or compute_geometry_expectations(
        key, ticket_count
    )


def exact_portfolio_probability(
    tickets: tuple[tuple[int, ...], ...], *, rule_o: bool = False
) -> Fraction:
    """Nonhistorical callers retain the current any-prize event."""
    pair = _geometry_probability(portfolio_geometry_key(tickets), len(tickets))
    return pair.rule_o if rule_o else pair.current


@cache
def _ranked_geometry_probability(key: tuple[tuple[int, int], ...], ticket_count: int) -> Fraction:
    tickets = representative_tickets_from_geometry_key(key, ticket_count)
    return evaluate_ranked_portfolio(tickets, draws=ranking_draws()).official_ranked_prize


def exact_ranked_portfolio_probability(tickets: tuple[tuple[int, ...], ...]) -> Fraction:
    """Exact chance of a prize above 普獎, for the OFFICIAL_RANKED_PRIZE research tables."""
    return _ranked_geometry_probability(portfolio_geometry_key(tickets), len(tickets))


def iid_ranked_period_probability(ticket_count: int) -> Fraction:
    """Independent random tickets under OFFICIAL_RANKED_PRIZE (普獎 excluded)."""
    return independent_random_official_ranked_prize(ticket_count)


def _membership_geometry_key(
    tickets: tuple[tuple[int, ...], ...], *, ticket_size: int, number_pool: int
) -> tuple[tuple[int, int], ...]:
    if not tickets:
        raise ValueError("empty portfolio")
    membership = [0] * number_pool
    for ticket_index, ticket in enumerate(tickets):
        if (
            len(ticket) != ticket_size
            or len(set(ticket)) != ticket_size
            or any(type(number) is not int or not 1 <= number <= number_pool for number in ticket)
        ):
            raise ValueError("invalid ticket in portfolio")
        for number in ticket:
            membership[number - 1] |= 1 << ticket_index
    return tuple(sorted(Counter(membership).items()))


def _representative_tickets_from_membership_geometry(
    key: tuple[tuple[int, int], ...], ticket_count: int
) -> tuple[tuple[int, ...], ...]:
    tickets: list[list[int]] = [[] for _ in range(ticket_count)]
    number = 1
    for membership, count in key:
        for _ in range(count):
            for ticket_index, ticket in enumerate(tickets):
                if membership & (1 << ticket_index):
                    ticket.append(number)
            number += 1
    return tuple(tuple(ticket) for ticket in tickets)


@lru_cache(maxsize=4096)
def _daily_539_geometry_probability(
    key: tuple[tuple[int, int], ...], ticket_count: int
) -> Fraction:
    tickets = _representative_tickets_from_membership_geometry(key, ticket_count)
    return exact_t539_success_probability(tickets)


def exact_daily_539_portfolio_probability(
    tickets: tuple[tuple[int, ...], ...],
) -> Fraction:
    """Return the exact DAILY_539 success chance, cached by number geometry."""
    key = _membership_geometry_key(tickets, ticket_size=5, number_pool=39)
    return _daily_539_geometry_probability(key, len(tickets))


@lru_cache(maxsize=131072)
def _power_lotto_geometry_probability(
    key: tuple[tuple[int, int], ...], zone_classes: tuple[int, ...]
) -> Fraction:
    mains = _representative_tickets_from_membership_geometry(key, len(zone_classes))
    tickets = tuple(
        (main, zone_class + 1) for main, zone_class in zip(mains, zone_classes, strict=True)
    )
    return exact_power_success(tickets)


def exact_power_lotto_portfolio_probability(
    tickets: tuple[tuple[tuple[int, ...], int], ...],
) -> Fraction:
    """Return exact Power Lotto success chance, cached by both zone geometries."""
    mains = tuple(main for main, _zone in tickets)
    key = _membership_geometry_key(mains, ticket_size=6, number_pool=38)
    zone_indexes: dict[int, int] = {}
    zone_classes: list[int] = []
    for _main, zone in tickets:
        if type(zone) is not int or not 1 <= zone <= 8:
            raise ValueError("zone 2 must be an integer in 1..8")
        if zone not in zone_indexes:
            zone_indexes[zone] = len(zone_indexes)
        zone_classes.append(zone_indexes[zone])
    return _power_lotto_geometry_probability(key, tuple(zone_classes))


def _is_execution_cohort_key(value: object) -> TypeGuard[tuple[str, str, str]]:
    if not isinstance(value, tuple):
        return False
    parts = cast(tuple[object, ...], value)
    return len(parts) == 3 and all(isinstance(part, str) for part in parts)


def _uses_rule_o(draw_id: str) -> bool:
    """Match the historical scorer's positive ASCII issue contract."""
    if not draw_id.isascii() or not draw_id.isdecimal():
        raise ValueError("invalid historical target_draw_id")
    issue = int(draw_id)
    if issue <= 0:
        raise ValueError("invalid historical target_draw_id")
    return issue < era_scorer.BOUNDARY


@lru_cache(maxsize=4)
def single_ticket_probability(lottery_type: str, *, rule_o: bool = False) -> Fraction | None:
    """Count winning legal tickets exactly under the selected prize contract."""
    if lottery_type == "BIG_LOTTO":
        rule = BIG_LOTTO_RULE_CONTRACT
        total = rule.main_number_max - rule.main_number_min + 1
        size = rule.main_number_count
        if rule_o:
            wins = sum(
                comb(size, hits) * comb(total - size, size - hits) for hits in range(3, size + 1)
            )
            return Fraction(wins, comb(total, size))
        prize_rule = rule.prize_rule
        assert prize_rule is not None
        wins = sum(
            comb(size, tier.main_hits)
            * comb(total - size - 1, size - tier.main_hits - int(tier.special_hit))
            for tier in prize_rule.tiers
            if 0 <= size - tier.main_hits - int(tier.special_hit) <= total - size - 1
        )
        return Fraction(wins, comb(total, size))
    if lottery_type == "DAILY_539":
        rule = DAILY_539_RULE_CONTRACT
        prize_rule = DAILY_FIVE39_PRIZE_RULE_CONTRACT
        prize_rule.validate()
        total = rule.main_number_max - rule.main_number_min + 1
        size = rule.main_number_count
        wins = sum(
            comb(size, tier.match_count) * comb(total - size, size - tier.match_count)
            for tier in prize_rule.tiers
        )
        return Fraction(wins, comb(total, size))
    if lottery_type == "POWER_LOTTO":
        rule = POWER_LOTTO_RULE_CONTRACT
        prize_rule = POWER_LOTTO_PRIZE_RULE_CONTRACT
        prize_rule.validate()
        zone1_pool = rule.main_number_max - rule.main_number_min + 1
        zone1_ticket_size = rule.main_number_count
        zone2_pool = rule.special_number_max - rule.special_number_min + 1
        total = comb(zone1_pool, zone1_ticket_size) * zone2_pool
        winning = 0
        for zone1_hits in range(zone1_ticket_size + 1):
            zone1_draws = comb(zone1_ticket_size, zone1_hits) * comb(
                zone1_pool - zone1_ticket_size, zone1_ticket_size - zone1_hits
            )
            zone2_draws = (zone2_pool - 1) * (
                prize_rule.resolve(zone1_hits=zone1_hits, zone2_hit=False) is not None
            ) + (prize_rule.resolve(zone1_hits=zone1_hits, zone2_hit=True) is not None)
            winning += zone1_draws * zone2_draws
        return Fraction(winning, total)
    raise ValueError("unsupported lottery type")


@lru_cache(maxsize=128, typed=True)
def iid_period_probability(
    lottery_type: str, ticket_count: int, *, rule_o: bool = False
) -> Fraction | None:
    """Probability of the ranking event with independent tickets with replacement."""
    if type(ticket_count) is not int or ticket_count < 1:
        raise ValueError("ticket_count must be a positive integer")
    probability = single_ticket_probability(lottery_type, rule_o=rule_o)
    return None if probability is None else 1 - (1 - probability) ** ticket_count


def _score_big_lotto_period(
    tickets: Tickets,
    winning_main: tuple[int, ...],
    winning_special: int | None,
    *,
    target_draw_id: str | None = None,
) -> tuple[bool, Tickets]:
    """Validate before sorting, preserving positions and repeated paid tickets."""
    if (
        type(tickets) is not tuple
        or not tickets
        or any(type(ticket) is not tuple for ticket in tickets)
        or winning_special is None
    ):
        raise ValueError("incomplete Big Lotto evidence")
    validated = validate_big_lotto_tickets(tickets)
    scoring = tuple(tuple(sorted(ticket)) for ticket in validated)
    if target_draw_id is not None:
        # The historical scorer checks membership but does not require canonical
        # draw order. Keep the stricter saved-evidence rule of this ranking.
        if winning_main != tuple(sorted(winning_main)):
            raise ValueError("noncanonical Big Lotto draw")
        won = any(
            era_scorer.score_ticket(target_draw_id, ticket, winning_main, winning_special)[
                "is_winner"
            ]
            for ticket in scoring
        )
        return won, scoring
    for ticket in scoring:
        score = score_big_lotto_ticket(
            predicted_main_numbers=ticket,
            winning_main_numbers=winning_main,
            winning_special_number=winning_special,
        )
        tier = resolve_big_lotto_prize_tier(score.main_hits, score.special_hit)
        if isinstance(tier, BigLottoPrizeTier):
            return True, scoring
    return False, scoring


def score_period(
    lottery_type: str,
    tickets: tuple[tuple[int, ...], ...],
    winning_main: tuple[int, ...],
    winning_special: int | None = None,
    ticket_specials: tuple[int, ...] | None = None,
) -> bool | None:
    """Score complete evidence; invalid or unverified evidence remains unknown."""
    if lottery_type == "POWER_LOTTO":
        rule = POWER_LOTTO_RULE_CONTRACT
        if (
            type(tickets) is not tuple
            or not tickets
            or type(winning_special) is not int
            or not rule.special_number_min <= winning_special <= rule.special_number_max
            or type(ticket_specials) is not tuple
            or len(ticket_specials) != len(tickets)
        ):
            return None

        def valid_main(numbers: tuple[int, ...]) -> bool:
            return (
                type(numbers) is tuple
                and len(numbers) == rule.main_number_count
                and all(
                    type(number) is int and rule.main_number_min <= number <= rule.main_number_max
                    for number in numbers
                )
                and len(set(numbers)) == len(numbers)
            )

        if (
            not valid_main(winning_main)
            or not all(valid_main(ticket) for ticket in tickets)
            or any(
                type(number) is not int
                or not rule.special_number_min <= number <= rule.special_number_max
                for number in ticket_specials
            )
        ):
            return None
        prize_rule = POWER_LOTTO_PRIZE_RULE_CONTRACT
        return any(
            prize_rule.resolve(
                zone1_hits=len(set(ticket) & set(winning_main)),
                zone2_hit=ticket_special == winning_special,
            )
            is not None
            for ticket, ticket_special in zip(tickets, ticket_specials, strict=True)
        )
    if lottery_type not in ("BIG_LOTTO", "DAILY_539"):
        raise ValueError("unsupported lottery type")
    if not tickets:
        return None
    if lottery_type == "BIG_LOTTO":
        if ticket_specials is not None:
            return None
        try:
            return _score_big_lotto_period(tickets, winning_main, winning_special)[0]
        except (TypeError, ValueError):
            return None
    rule = DAILY_539_RULE_CONTRACT

    def valid(numbers: tuple[int, ...]) -> bool:
        return (
            type(numbers) is tuple
            and len(numbers) == rule.main_number_count
            and all(
                type(n) is int and rule.main_number_min <= n <= rule.main_number_max
                for n in numbers
            )
            and len(set(numbers)) == len(numbers)
        )

    if not valid(winning_main) or not all(valid(ticket) for ticket in tickets):
        return None
    prize_rule = DAILY_FIVE39_PRIZE_RULE_CONTRACT
    return any(
        prize_rule.resolve(match_count=len(set(ticket) & set(winning_main))) is not None
        for ticket in tickets
    )


def ranking_target_sort_key(draw_date: str, draw_id: str) -> tuple[str, int, int, str]:
    """Order dates first, then ASCII decimal IDs numerically and other IDs lexically."""
    if draw_id.isascii() and draw_id.isdecimal():
        try:
            return (draw_date, 0, int(draw_id), draw_id)
        except ValueError:
            pass  # Overlong numeric evidence is still reportable as UNKNOWN.
    return (draw_date, 1, 0, draw_id)


@dataclass(frozen=True, slots=True)
class RankingPeriod:
    """One target within an already isolated strategy and ticket-count cohort."""

    target_draw_id: str
    target_draw_date: str
    status: str  # EVALUATED, UNKNOWN, MISSING, FAILED or NOT_ELIGIBLE
    success: bool | None = None
    ticket_count: int | None = None
    status_reason: str | None = None
    exact_expectation: Fraction | None = None
    ticket_evidence_digest: bytes | None = field(default=None, repr=False, compare=False)


_MAX_INTERNED_TICKET_EVIDENCE_DIGESTS = 4096


def _intern_ticket_evidence_digest(
    digest: bytes, cache: dict[bytes, bytes]
) -> bytes:
    """Reuse repeated evidence digests while bounding retained cache entries."""
    cached = cache.get(digest)
    if cached is not None:
        return cached
    if len(cache) < _MAX_INTERNED_TICKET_EVIDENCE_DIGESTS:
        cache[digest] = digest
    return digest


def _leading_warmup_period_ids(periods: Iterable[RankingPeriod]) -> set[str]:
    """Return the opening NOT_ELIGIBLE segment when every such period precedes evaluation."""
    ordered = sorted(
        periods, key=lambda p: ranking_target_sort_key(p.target_draw_date, p.target_draw_id)
    )
    first_evaluated = next(
        (index for index, period in enumerate(ordered) if period.status == "EVALUATED"), None
    )
    if first_evaluated is None:
        return set()
    warmup_count = 0
    for period in ordered:
        if period.status != "NOT_ELIGIBLE":
            break
        warmup_count += 1
    if warmup_count == 0 or any(
        period.status == "NOT_ELIGIBLE" for period in ordered[warmup_count:]
    ):
        return set()
    return {period.target_draw_id for period in ordered[:warmup_count]}


def summarize_periods(lottery_type: str, periods: list[RankingPeriod], window: str) -> JsonObject:
    """Summarize one cohort; the caller must supply its complete target universe.

    Missing targets cannot be inferred from a list of existing cells. Explicit
    MISSING periods preserve that distinction from incomplete evidence.
    """
    sizes = {"FULL": None, "RECENT_750": 750, "RECENT_300": 300, "RECENT_50": 50}
    if window not in sizes:
        raise ValueError("unsupported window")
    if len({p.target_draw_id for p in periods}) != len(periods):
        raise ValueError("duplicate target")
    for period in periods:
        if period.status not in ("EVALUATED", "UNKNOWN", "MISSING", "FAILED", "NOT_ELIGIBLE"):
            raise ValueError("invalid period status")
        if period.status == "EVALUATED":
            if type(period.success) is not bool or type(period.ticket_count) is not int:
                raise ValueError("evaluated period requires success and ticket count")
            if period.ticket_count < 1 or single_ticket_probability(lottery_type) is None:
                raise ValueError("unscorable evaluated period")
        elif period.success is not None:
            raise ValueError("unknown or missing period cannot have a success value")
    ordered = sorted(
        periods, key=lambda p: ranking_target_sort_key(p.target_draw_date, p.target_draw_id)
    )
    size = sizes[window]
    selected = ordered if size is None else ordered[-size:]
    warmup_ids = _leading_warmup_period_ids(ordered)
    selected_warmup_ids = {p.target_draw_id for p in selected} & warmup_ids
    evaluated = [p for p in selected if p.status == "EVALUATED"]
    counts = {p.ticket_count for p in evaluated}
    if len(counts) > 1:
        raise ValueError("ticket counts must not be mixed in a cohort")
    successes = sum(p.success is True for p in evaluated)
    warmup_excluded_count = len(selected_warmup_ids)
    not_eligible_count = sum(p.status == "NOT_ELIGIBLE" for p in selected) - warmup_excluded_count
    baseline: Fraction | None = None
    window_complete = (
        bool(evaluated)
        and len(evaluated) + warmup_excluded_count == len(selected)
        and not_eligible_count == 0
        and not any(p.status in ("MISSING", "UNKNOWN", "FAILED") for p in selected)
    )
    if window_complete:
        probabilities: list[Fraction] = []
        for period in evaluated:
            assert period.ticket_count is not None
            probability = iid_period_probability(
                lottery_type,
                period.ticket_count,
                rule_o=lottery_type == "BIG_LOTTO" and _uses_rule_o(period.target_draw_id),
            )
            assert probability is not None
            probabilities.append(probability)
        baseline = sum(probabilities, Fraction()) / len(evaluated)
    rate = Fraction(successes, len(evaluated)) if window_complete else None
    exact_expectation: Fraction | None = None
    if (
        lottery_type in ("BIG_LOTTO", "DAILY_539", "POWER_LOTTO")
        and window_complete
        and all(p.exact_expectation is not None for p in evaluated)
    ):
        exact_expectation = sum(
            (p.exact_expectation for p in evaluated if p.exact_expectation is not None), Fraction()
        ) / len(evaluated)
    reliability = _predictive_gain_reliability(evaluated) if exact_expectation is not None else None
    return {
        "target_ids": [p.target_draw_id for p in selected],
        "start_date": selected[0].target_draw_date if selected else None,
        "end_date": selected[-1].target_draw_date if selected else None,
        "successes": successes,
        "evaluated": len(evaluated),
        "missing": sum(p.status == "MISSING" for p in selected),
        "unknown": sum(p.status == "UNKNOWN" for p in selected),
        "failed_count": sum(p.status == "FAILED" for p in selected),
        "not_eligible_count": not_eligible_count,
        "warmup_excluded_count": warmup_excluded_count,
        "status_reasons": sorted(
            {
                p.status_reason
                for p in selected
                if p.status_reason is not None and p.target_draw_id not in selected_warmup_ids
            }
        ),
        "rate": rate,
        "baseline": baseline,
        "delta": None if rate is None or baseline is None else rate - baseline,
        "exact_expectation": exact_expectation,
        "structural_gain": (
            None if exact_expectation is None or baseline is None else exact_expectation - baseline
        ),
        "predictive_gain": (
            None if exact_expectation is None or rate is None else rate - exact_expectation
        ),
        "predictive_gain_reliability": reliability,
    }


def _predictive_gain_reliability(evaluated: list[RankingPeriod]) -> Any | None:
    """Exact p-value and interval of the predictive gain (read-only display fields).

    Imported lazily because ``win_rate_reliability`` imports ``RankingPeriod``.
    """
    from lottolab.application.win_rate_reliability import predictive_gain_from_periods

    return predictive_gain_from_periods(evaluated)


def _saved_numbers(encoded: str) -> tuple[int, ...]:
    """An empty JSON object or string is not an empty ticket zone."""
    values: object = json.loads(encoded)
    if not isinstance(values, list):
        raise ValueError("ticket numbers must be an array")
    return tuple(cast(list[int], values))


def _stable_group_sort_key(key: tuple[Any, ...]) -> tuple[tuple[str, str], ...]:
    """Order persisted group identities consistently, including nullable fields."""
    return tuple((type(value).__name__, str(value)) for value in key)


def _ranking_draw_id(record: JsonObject) -> str:
    """Keep missing/invalid identities unscorable, even for a matched target and cell."""
    value = record.get("target_draw_id")
    if type(value) is int:
        return str(value)
    return value if type(value) is str else ""


def _aggregate_ranking_materialized(
    lottery_type: str,
    window: str,
    targets: list[JsonObject],
    cells: Iterable[JsonObject],
    names: dict[tuple[str, str], str],
    run_diagnostics: list[JsonObject] | None = None,
    draw_evidence_by_row: dict[int, str | None] | None = None,
    outcomes_by_row: dict[int, tuple[tuple[str, ...], bytes]] | None = None,
    *,
    confirmed_future: frozenset[tuple[str, str, str]] | None = None,
) -> list[JsonObject]:
    """Build run-isolated cohorts from persisted evidence, without modifying it."""
    from lottolab.application.strategy_dispositions import (
        alias_targets,
        is_zero_predictive_gain,
    )

    active_confirmed_future = (
        _resolve_confirmed_future_keys() if confirmed_future is None else confirmed_future
    )

    aliases = alias_targets(lottery_type)
    target_by_run: dict[str, dict[str, JsonObject]] = {}
    for target in targets:
        target_by_run.setdefault(target["run_id"], {})[_ranking_draw_id(target)] = target
    groups: dict[tuple[Any, ...], dict[str, RankingPeriod]] = {}
    discovered: set[tuple[Any, ...]] = set()
    matrix_status: dict[tuple[Any, ...], tuple[bool, str | None]] = {}
    scoped_cell_ids: set[str] = set()
    expected_identity_runs: set[str] = set()
    expected_identities_by_run: dict[str, set[tuple[str, str, str, str]]] = {}
    lineage_status: dict[tuple[Any, ...], str] = {}
    qualification_status: dict[tuple[Any, ...], set[str]] = {}
    qualification_required: set[tuple[Any, ...]] = set()
    conflicting_draws: set[tuple[str, str]] = set()
    ticket_evidence_digest_cache: dict[bytes, bytes] = {}
    selected_target_ids = {issue for by_id in target_by_run.values() for issue in by_id}
    for cell in cells:
        if cell.get("run_diagnostic") == "INVALID_MANIFEST_NO_STRATEGY_IDENTITY":
            run_id = cell.get("run_id")
            if isinstance(run_id, str):
                expected_identity_runs.add(run_id)
            if run_diagnostics is not None:
                run_diagnostics.append(
                    {
                        "kind": "INVALID_MANIFEST_NO_STRATEGY_IDENTITY",
                        "run_id": cell["run_id"],
                        "matrix_reason": cell["manifest_matrix_reason"],
                        "successes": 0,
                        "evaluated": 0,
                        "denominator": 0,
                        "rate": None,
                        "baseline": None,
                        "delta": None,
                        "rank": None,
                    }
                )
            continue
        cell_identity_value = cell.get("cell_identity")
        if isinstance(cell_identity_value, str):
            if cell_identity_value in scoped_cell_ids:
                continue
            if cell.get("scope_status") in {
                "OUTSIDE_MANIFEST",
                "UNLINKED",
                "WINDOW_UNDETERMINED",
            }:
                scoped_cell_ids.add(cell_identity_value)
        run = cell["run_id"]
        draw_id = _ranking_draw_id(cell)
        base_key = (
            cell["strategy_id"],
            cell["strategy_version"],
            cell["execution_version"],
            cell["dataset_identity"],
            run,
            cell.get("scope_status", "MANIFEST"),
        )
        scope = base_key[-1]
        if cell.get("manifest_expected") is True and isinstance(run, str):
            expected_identity_runs.add(run)
            identity_values = (
                cell.get("strategy_id"),
                cell.get("strategy_version"),
                cell.get("execution_version"),
                cell.get("dataset_identity"),
            )
            if all(isinstance(value, str) for value in identity_values):
                expected_identities_by_run.setdefault(run, set()).add(
                    cast(tuple[str, str, str, str], identity_values)
                )
        if scope == "MANIFEST" and isinstance(run, str) and run in expected_identity_runs:
            identity_values = (
                cell.get("strategy_id"),
                cell.get("strategy_version"),
                cell.get("execution_version"),
                cell.get("dataset_identity"),
            )
            if not all(isinstance(value, str) for value in identity_values) or cast(
                tuple[str, str, str, str], identity_values
            ) not in expected_identities_by_run.get(run, set()):
                continue
        if window != "FULL" and scope == "OUTSIDE_MANIFEST" and draw_id not in selected_target_ids:
            continue
        discovered.add(base_key)
        qualification_reasons = qualification_status.setdefault(base_key, set())
        metadata_keys = (
            "manifest_rule",
            "manifest_rule_boundary_exclusive",
            "manifest_scorer_identity",
            "manifest_prize_rule_version",
        )
        if any(key in cell for key in metadata_keys):
            qualification_required.add(base_key)
            scorer_identity = cell.get("manifest_scorer_identity")
            if not isinstance(scorer_identity, str) or not scorer_identity.strip():
                qualification_reasons.add("RANK_QUALIFICATION_SCORER_IDENTITY_MISSING")
            rule = cell.get("manifest_rule")
            boundary = cell.get("manifest_rule_boundary_exclusive")
            if not isinstance(rule, str) or not rule.strip() or boundary is None:
                qualification_reasons.add("RANK_QUALIFICATION_HISTORICAL_RULE_METADATA_MISSING")
            prize_rule_version = cell.get("manifest_prize_rule_version")
            if not isinstance(prize_rule_version, str) or not prize_rule_version.strip():
                qualification_reasons.add("RANK_QUALIFICATION_PRIZE_RULE_VERSION_MISSING")
        lineage_reason = cell.get("lineage_withheld_reason")
        if isinstance(lineage_reason, str) and lineage_reason:
            lineage_status[base_key] = lineage_reason
        if cell.get("manifest_expected") is True:
            matrix_status[base_key] = (
                cell.get("manifest_matrix_valid") is True,
                cell.get("manifest_matrix_reason"),
            )
            continue
        if cell.get("ranking_window_included", True) is False:
            continue
        target = target_by_run.get(run, {}).get(draw_id)
        if target is not None and target["target_draw_date"] != cell["target_draw_date"]:
            conflicting_draws.add((run, draw_id))
        if (
            target is not None
            and not target.get("target_unverified")
            and cell.get("payload_winning_present")
        ):
            try:
                winning = cell["payload_winning_numbers"]
                if winning is not None:
                    if not isinstance(winning, dict):
                        raise ValueError("invalid winning evidence")
                    winning = cast(JsonObject, winning)
                    if "main_numbers" in winning:
                        payload_main = winning["main_numbers"]
                        target_main = json.loads(target["main"])
                        payload_main_list: list[Any] = (
                            cast(list[Any], payload_main) if isinstance(payload_main, list) else []
                        )
                        if (
                            not isinstance(payload_main, list)
                            or any(type(n) is not int for n in payload_main_list)
                            or sorted(payload_main_list) != sorted(target_main)
                        ):
                            conflicting_draws.add((run, draw_id))
                    if "special_number" in winning:
                        payload_special = winning["special_number"]
                        target_special = json.loads(target["special"])
                        if (payload_special is not None and type(payload_special) is not int) or (
                            [] if payload_special is None else [payload_special]
                        ) != target_special:
                            conflicting_draws.add((run, draw_id))
            except (KeyError, TypeError, ValueError, json.JSONDecodeError):
                conflicting_draws.add((run, draw_id))
        saved = cell["tickets"]
        persisted_count = cell.get("ticket_count", len(saved))
        count = persisted_count if type(persisted_count) is int and persisted_count > 0 else None
        provenance_status = cell.get("source_history_provenance_status", "UNKNOWN")
        if provenance_status not in ("VERIFIED", "UNKNOWN", "UNVERIFIED"):
            provenance_status = "UNKNOWN"
        if provenance_status != "VERIFIED":
            qualification_reasons.add(
                f"RANK_QUALIFICATION_SOURCE_HISTORY_PROVENANCE_{provenance_status}"
            )
        outcome = None
        exact_expectation = None
        ticket_evidence_digest = None
        saved_tickets: list[tuple[int, tuple[int, ...], tuple[int, ...]]] = []
        try:
            if (
                lineage_reason is None
                and provenance_status == "VERIFIED"
                and base_key[-1] == "MANIFEST"
                and count is not None
                and len(saved) == count
                and cell["execution_status"] == "COMPLETE"
                and cell.get("ticket_evidence_valid") is True
                and target is not None
                and not target.get("target_unverified")
                and target["target_draw_date"] == cell["target_draw_date"]
            ):
                saved_tickets = [
                    (position, _saved_numbers(main), _saved_numbers(special))
                    for position, main, special in saved
                ]
                winning_main = tuple(json.loads(target["main"]))
                winning_special = tuple(json.loads(target["special"]))
                ticket_specials = (
                    tuple(t[2][0] for t in saved_tickets)
                    if lottery_type == "POWER_LOTTO" and all(len(t[2]) == 1 for t in saved_tickets)
                    else None
                )
                special_evidence_valid = (
                    len(winning_special) == 1 and ticket_specials is not None
                    if lottery_type == "POWER_LOTTO"
                    else all(not t[2] for t in saved_tickets)
                    and (lottery_type != "BIG_LOTTO" or len(winning_special) == 1)
                    and (lottery_type != "DAILY_539" or not winning_special)
                )
                if (
                    all(
                        type(position) is int and position == i
                        for i, (position, _, _) in enumerate(saved_tickets, 1)
                    )
                    and special_evidence_valid
                ):
                    tickets = tuple(t[1] for t in saved_tickets)
                    if lottery_type == "BIG_LOTTO":
                        rule_o = _uses_rule_o(draw_id)
                        won, scoring = _score_big_lotto_period(
                            tickets, winning_main, winning_special[0], target_draw_id=draw_id
                        )
                        exact_expectation = exact_portfolio_probability(scoring, rule_o=rule_o)
                        outcome = won
                    else:
                        outcome = score_period(
                            lottery_type,
                            tickets,
                            winning_main,
                            winning_special[0] if winning_special else None,
                            ticket_specials=ticket_specials,
                        )
                    if lottery_type == "DAILY_539" and outcome is not None:
                        exact_expectation = exact_daily_539_portfolio_probability(tickets)
                    elif (
                        lottery_type == "POWER_LOTTO"
                        and outcome is not None
                        and ticket_specials is not None
                    ):
                        exact_expectation = exact_power_lotto_portfolio_probability(
                            tuple(
                                (ticket[1], ticket_special)
                                for ticket, ticket_special in zip(
                                    saved_tickets, ticket_specials, strict=True
                                )
                            )
                        )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            pass
        execution_status = cell.get("execution_status")
        if execution_status == "FAILED":
            period_status = "FAILED"
            period_reason = "FAILED"
        elif execution_status == "NOT_ELIGIBLE":
            period_status = "NOT_ELIGIBLE"
            period_reason = "NOT_ELIGIBLE"
        elif (
            execution_status == "MISSING"
            and target is not None
            and not target.get("target_unverified")
        ):
            period_status = "MISSING"
            period_reason = None
        elif lineage_reason is not None:
            period_status = "UNKNOWN"
            period_reason = f"EXECUTION_LINEAGE_WITHHELD:{lineage_reason}"
        elif provenance_status != "VERIFIED":
            period_status = "UNKNOWN"
            period_reason = f"SOURCE_HISTORY_PROVENANCE_{provenance_status}"
        else:
            period_status = "UNKNOWN" if outcome is None else "EVALUATED"
            period_reason = None if outcome is not None else str(execution_status or "UNKNOWN")
        if lineage_reason is not None and period_status in ("FAILED", "NOT_ELIGIBLE"):
            period_reason = f"{period_reason}; EXECUTION_LINEAGE_WITHHELD:{lineage_reason}"
        if provenance_status != "VERIFIED" and period_status in ("FAILED", "NOT_ELIGIBLE"):
            period_reason = f"{period_reason}; SOURCE_HISTORY_PROVENANCE_{provenance_status}"
        key = (*base_key, count)
        group = groups.setdefault(key, {})
        if period_status == "EVALUATED":
            # Positions and number ordering do not change a ticket portfolio;
            # repeated tickets and the second area do change it.
            canonical = tuple(
                sorted(
                    (tuple(sorted(main)), tuple(sorted(special)))
                    for _, main, special in saved_tickets
                )
            )
            ticket_evidence_digest = _intern_ticket_evidence_digest(
                hashlib.sha256(repr(canonical).encode("ascii")).digest(),
                ticket_evidence_digest_cache,
            )
        if draw_id in group:
            conflicting_draws.add((run, draw_id))
            group[draw_id] = RankingPeriod(
                draw_id,
                cell["target_draw_date"],
                "UNKNOWN",
                status_reason="DUPLICATE_EXPECTED_KEY",
            )
        else:
            group[draw_id] = RankingPeriod(
                draw_id,
                cell["target_draw_date"],
                period_status,
                outcome if period_status == "EVALUATED" else None,
                count,
                period_reason,
                exact_expectation if period_status == "EVALUATED" else None,
                ticket_evidence_digest if period_status == "EVALUATED" else None,
            )
    # A disagreement in any linked cell invalidates that draw across all
    # strategies, regardless of iteration order.
    for key, periods in groups.items():
        run, scope = key[4], key[5]
        if scope in ("MANIFEST", "WINDOW_UNDETERMINED"):
            for draw_id, period in list(periods.items()):
                if (run, draw_id) in conflicting_draws:
                    periods[draw_id] = RankingPeriod(
                        draw_id,
                        period.target_draw_date,
                        "UNKNOWN",
                        ticket_count=period.ticket_count,
                    )
    grouped_base_keys = {key[:-1] for key in groups}
    for base_key in sorted(discovered - grouped_base_keys, key=_stable_group_sort_key):
        groups[(*base_key, None)] = {}
    for base_key in sorted(discovered, key=_stable_group_sort_key):
        no_count_key = (*base_key, None)
        no_count_periods = groups.get(no_count_key)
        counted_keys = [key for key in groups if key[:-1] == base_key and key[-1] is not None]
        if no_count_periods is None or len(counted_keys) != 1:
            continue
        counted_key = counted_keys[0]
        counted_periods = groups[counted_key]
        if any(draw_id in counted_periods for draw_id in no_count_periods):
            continue
        combined_periods = {**counted_periods, **no_count_periods}
        run, scope = base_key[4], base_key[5]
        scoped_targets = (
            target_by_run.get(run, {}) if scope in ("MANIFEST", "WINDOW_UNDETERMINED") else {}
        )
        for draw_id, target in scoped_targets.items():
            if draw_id not in combined_periods:
                combined_periods[draw_id] = RankingPeriod(
                    draw_id,
                    target["target_draw_date"],
                    "UNKNOWN"
                    if (
                        scope == "WINDOW_UNDETERMINED"
                        or target.get("target_unverified")
                        or (run, draw_id) in conflicting_draws
                    )
                    else "MISSING",
                )
        warmup_ids = _leading_warmup_period_ids(combined_periods.values())
        moved_ids = warmup_ids & no_count_periods.keys()
        if moved_ids:
            for draw_id in moved_ids:
                counted_periods[draw_id] = no_count_periods.pop(draw_id)
            if not no_count_periods:
                groups.pop(no_count_key)
    rows: list[JsonObject] = []
    reliability_by_row: dict[int, Any] = {}
    for (strategy, version, execution, dataset, run, scope, count), periods in groups.items():
        base_key = (strategy, version, execution, dataset, run, scope)
        scoped_targets = (
            target_by_run.get(run, {}) if scope in ("MANIFEST", "WINDOW_UNDETERMINED") else {}
        )
        for draw_id, target in scoped_targets.items():
            if draw_id not in periods:
                periods[draw_id] = RankingPeriod(
                    draw_id,
                    target["target_draw_date"],
                    "UNKNOWN"
                    if (
                        scope == "WINDOW_UNDETERMINED"
                        or target.get("target_unverified")
                        or (run, draw_id) in conflicting_draws
                    )
                    else "MISSING",
                )
        summary = summarize_periods(
            lottery_type,
            list(periods.values()),
            "FULL" if scope == "WINDOW_UNDETERMINED" else window,
        )
        missing_target_evidence = (
            sum(
                bool(target_by_run.get(run, {}).get(draw_id, {}).get("target_unverified"))
                for draw_id in summary["target_ids"]
            )
            if scope in ("MANIFEST", "WINDOW_UNDETERMINED")
            else 0
        )
        conflicting_target_evidence = (
            sum((run, draw_id) in conflicting_draws for draw_id in summary["target_ids"])
            if scope in ("MANIFEST", "WINDOW_UNDETERMINED")
            else 0
        )
        rate, baseline, delta = (summary.pop(k) for k in ("rate", "baseline", "delta"))
        exact, structural, predictive = (
            summary.pop(k, None)
            for k in ("exact_expectation", "structural_gain", "predictive_gain")
        )
        reliability = summary.pop("predictive_gain_reliability", None)
        status_reasons = summary.pop("status_reasons", [])
        failed_count = summary.pop("failed_count", 0)
        not_eligible_count = summary.pop("not_eligible_count", 0)
        warmup_excluded_count = summary.pop("warmup_excluded_count", 0)
        incomplete_window = (
            not summary["target_ids"]
            or summary["evaluated"] + warmup_excluded_count != len(summary["target_ids"])
            or summary["missing"] > 0
            or summary["unknown"] > 0
            or failed_count > 0
            or not_eligible_count > 0
        )
        qualification_reasons = qualification_status.get(base_key, set())
        if scope == "MANIFEST" and incomplete_window and base_key in qualification_required:
            qualification_reasons.add("RANK_QUALIFICATION_INCOMPLETE_WINDOW")
        matrix_valid, matrix_reason = matrix_status.get(base_key, (True, None))
        lineage_reason = lineage_status.get(base_key)
        if (
            not matrix_valid
            or scope != "MANIFEST"
            or lineage_reason is not None
            or qualification_reasons
        ):
            rate = baseline = delta = None
            exact = structural = predictive = None
            reliability = None
        name = names.get((strategy, version)) or names.get((strategy, ""))
        merged_into = aliases.get(strategy)
        reasons: list[str] = []
        if merged_into is not None:
            reasons.append(f"重複別名, 已合併到 {merged_into}, 不另排名")
        if not matrix_valid:
            reasons.append(f"run matrix invalid: {matrix_reason or 'unknown reason'}")
        if lineage_reason is not None:
            reasons.append(f"execution lineage withheld: {lineage_reason}")
        reasons.extend(sorted(qualification_reasons))
        if scope != "MANIFEST":
            reasons.append("非 run manifest 預期格 (僅供診斷)")
        if failed_count:
            reasons.append(f"FAILED cells: {failed_count}")
        if not_eligible_count:
            reasons.append(f"NOT_ELIGIBLE cells: {not_eligible_count}")
        ordinary_unknown = summary["unknown"]
        if ordinary_unknown:
            reasons.append(
                "目標清單或日期不足, 窗口無法判定"
                if scope == "WINDOW_UNDETERMINED"
                else (
                    "不在 run 評估清單或未連結 run"
                    if scope != "MANIFEST"
                    else ("票券、開獎或注數證據不完整")
                )
            )
        reasons.extend(status_reasons)
        rows.append(
            {
                "strategy_id": strategy,
                "strategy_name": name or strategy,
                "registered": name is not None,
                "strategy_version": version,
                "execution_version": execution,
                "dataset_identity": dataset,
                "run_id": run,
                "scope_status": scope,
                "missing_target_evidence": missing_target_evidence,
                "conflicting_target_evidence": conflicting_target_evidence,
                "ticket_count": count,
                **summary,
                "failed_count": failed_count,
                "not_eligible_count": not_eligible_count,
                "warmup_excluded_count": warmup_excluded_count,
                "rate": None if rate is None else float(rate),
                "baseline": None if baseline is None else float(baseline),
                "delta": None if delta is None else float(delta),
                "exact_expectation": None if exact is None else float(exact),
                "structural_gain": None if structural is None else float(structural),
                "predictive_gain": None if predictive is None else float(predictive),
                **reliability_fields(reliability),
                "merged_into": merged_into,
                "zero_predictive_gain": False,
                **dict.fromkeys(STRUCTURAL_PAIRING_FIELDS),
                "unknown_reason": "; ".join(reasons) if reasons else None,
                "rank": None,
                "ticket_sequence_fingerprint": None,
                "represented_by_run_id": None,
                "run_outcome_conflict": False,
            }
        )
        if reliability is not None:
            reliability_by_row[id(rows[-1])] = reliability
        if rate is not None:
            if draw_evidence_by_row is not None:
                draw_evidence_by_row[id(rows[-1])] = _draw_evidence_digest(
                    summary["target_ids"][warmup_excluded_count:], target_by_run.get(run, {})
                )
            evaluated_ids = summary["target_ids"][warmup_excluded_count:]
            if outcomes_by_row is not None and all(
                draw_id in periods and type(periods[draw_id].success) is bool
                for draw_id in evaluated_ids
            ):
                ordered_outcomes = sorted(
                    (
                        draw_id,
                        cast(bool, periods[draw_id].success),
                    )
                    for draw_id in evaluated_ids
                )
                outcomes_by_row[id(rows[-1])] = (
                    tuple(draw_id for draw_id, _ in ordered_outcomes),
                    bytes(outcome for _, outcome in ordered_outcomes),
                )
            ordered_evaluated_ids = sorted(evaluated_ids)
            if ordered_evaluated_ids and all(
                draw_id in periods and periods[draw_id].ticket_evidence_digest is not None
                for draw_id in ordered_evaluated_ids
            ):
                digest = hashlib.sha256()
                for draw_id in ordered_evaluated_ids:
                    period_evidence = periods[draw_id].ticket_evidence_digest
                    assert period_evidence is not None
                    digest.update(draw_id.encode("utf-8") + b"\0" + period_evidence)
                rows[-1]["ticket_sequence_fingerprint"] = digest.hexdigest()
    cohorts: dict[tuple[Any, ...], list[JsonObject]] = {}
    for row in rows:
        if (
            row["scope_status"] == "MANIFEST"
            and row["rate"] is not None
            and not row["unknown"]
            and not row["missing"]
            and row["ticket_count"] is not None
            and row["merged_into"] is None
        ):
            cohorts.setdefault(
                (
                    row["ticket_count"],
                    row["strategy_version"],
                    row["dataset_identity"],
                    row["execution_version"],
                    row["run_id"],
                    frozenset(row["target_ids"][row["warmup_excluded_count"] :]),
                ),
                [],
            ).append(row)
    for cohort in cohorts.values():
        cohort.sort(
            key=lambda row: (
                -Fraction(row["successes"], row["evaluated"]),
                row["strategy_id"],
            )
        )
        rank = 0
        for row in cohort:
            key = (lottery_type, str(row["strategy_id"]), str(row["strategy_version"]))
            if key in active_confirmed_future:
                row["rank"] = None
                row["ranking_exclusion_reason"] = CONFIRMED_FUTURE_PARAMETERS_REASON
            else:
                rank += 1
                row["rank"] = rank
        annotate_cohort_reliability(cohort, reliability_by_row)
        for row in cohort:
            row["zero_predictive_gain"] = is_zero_predictive_gain(row.get("predictive_gain_shrunk"))
    for row in rows:
        if row.get("ranking_exclusion_reason") != CONFIRMED_FUTURE_PARAMETERS_REASON:
            row["ranking_exclusion_reason"] = ranking_exclusion_reason(row)
    return rows


@lru_cache(maxsize=16384)
def _canonical_numbers(encoded: str) -> str:
    return json.dumps(sorted(json.loads(encoded)), separators=(",", ":"))


def _draw_evidence_digest(draw_ids: list[str], targets: dict[str, JsonObject]) -> str | None:
    """Fingerprint the date and winning numbers behind every evaluated draw.

    ``None`` means a draw has no verified evidence, so nothing can confirm that
    another row was scored against the same result.
    """
    digest = hashlib.sha256()
    try:
        for draw_id in sorted(draw_ids):
            target = targets[draw_id]
            if target.get("target_unverified"):
                return None
            evidence = (
                draw_id,
                str(target["target_draw_date"]),
                _canonical_numbers(target["main"]),
                _canonical_numbers(target["special"]),
            )
            digest.update(("|".join(evidence) + "\n").encode())
    except (KeyError, TypeError, ValueError):
        return None
    return digest.hexdigest()


COMPARISON_FIELDS = (
    "comparison_rank",
    "comparison_group_id",
    "comparison_group_size",
    "comparison_p_holm",
    "comparison_note",
    "same_tickets_as",
)


def _comparison_order(row: JsonObject) -> tuple[Any, ...]:
    """Success rate, then structural gain (unknown last), then strategy identity."""
    structural = row["structural_gain"]
    return (
        -Fraction(row["successes"], row["evaluated"]),
        structural is None,
        0.0 if structural is None else -structural,
        row["strategy_id"],
        row["strategy_version"],
        row["execution_version"],
        row["dataset_identity"],
        row["run_id"],
    )


def _comparison_duplicate_signature(row: JsonObject) -> JsonObject:
    """Normalize the evaluation fields used to decide whether a duplicate is identical."""
    ignored = {"run_id", "dataset_identity", "rank", "predictive_gain_p_holm", *COMPARISON_FIELDS}
    payload = {key: value for key, value in row.items() if key not in ignored}
    return json.loads(json.dumps(payload, sort_keys=True, allow_nan=False))


def _annotate_ticket_comparison(
    group: list[JsonObject],
    *,
    lottery_type: str,
    window: str,
    ticket_count: int,
    evidence: str,
    note: str | None,
) -> None:
    """Count each verified ticket sequence once while retaining every row."""
    from lottolab.application.win_rate_multiple_comparison import holm_adjust

    sequences: dict[str, list[JsonObject]] = {}
    for row in group:
        fingerprint = row.get("ticket_sequence_fingerprint")
        if not isinstance(fingerprint, str):
            row["comparison_note"] = (
                "NOT_RANKED"
                if row.get("ranking_exclusion_reason") == CONFIRMED_FUTURE_PARAMETERS_REASON
                else "TICKET_EVIDENCE_UNVERIFIED"
            )
            continue
        sequences.setdefault(fingerprint, []).append(row)
    portfolios = [sorted(members, key=_comparison_order) for members in sequences.values()]
    portfolios.sort(key=lambda members: _comparison_order(members[0]))
    if not portfolios:
        return
    if len(portfolios) == 1 and len(portfolios[0]) == 1:
        only = portfolios[0][0]
        if only.get("rank") is None:
            only["comparison_note"] = "NOT_RANKED"
        else:
            only["comparison_group_size"] = 1
            only["comparison_note"] = note or "SINGLE_ROW_GROUP"
        return
    identity = json.dumps([lottery_type, window, ticket_count, evidence])
    group_id = hashlib.sha256(identity.encode()).hexdigest()[:16]
    representatives = [members[0] for members in portfolios]
    # Missing p-values remain unreported, but still occupy their portfolio's
    # comparison slot so the adjustment never silently shrinks the family.
    adjusted = holm_adjust(
        [
            1.0 if row["predictive_gain_p_value"] is None else row["predictive_gain_p_value"]
            for row in representatives
        ]
    )
    p_by_id = {
        id(row): p
        for row, p in zip(representatives, adjusted, strict=True)
        if row["predictive_gain_p_value"] is not None
    }
    rankable_portfolios: list[tuple[JsonObject, list[JsonObject]]] = []
    for members in portfolios:
        representative = members[0]
        ranked_members = [row for row in members if row.get("rank") is not None]
        unranked_members = [row for row in members if row.get("rank") is None]
        for row in unranked_members:
            row["comparison_p_holm"] = p_by_id.get(id(representative))
            row["comparison_note"] = "NOT_RANKED"
        if ranked_members:
            rankable_portfolios.append((representative, ranked_members))
    if not rankable_portfolios:
        return
    if len(rankable_portfolios) == 1 and len(rankable_portfolios[0][1]) == 1:
        representative, ranked_members = rankable_portfolios[0]
        ranked_members[0]["comparison_group_size"] = 1
        ranked_members[0]["comparison_p_holm"] = p_by_id.get(id(representative))
        ranked_members[0]["comparison_note"] = note or "SINGLE_ROW_GROUP"
        return
    for position, (representative, ranked_members) in enumerate(rankable_portfolios, 1):
        ranked_rep = ranked_members[0]
        for row in ranked_members:
            row["comparison_rank"] = position
            row["comparison_group_id"] = group_id
            row["comparison_group_size"] = len(rankable_portfolios)
            row["comparison_p_holm"] = p_by_id.get(id(representative))
            row["comparison_note"] = note
            if len(ranked_members) > 1:
                row["same_tickets_as"] = (
                    ranked_members[1]["strategy_id"]
                    if row is ranked_rep
                    else ranked_rep["strategy_id"]
                )


def annotate_comparison_groups(
    rows: list[JsonObject],
    draw_evidence_by_row: dict[int, str | None],
    *,
    lottery_type: str,
    window: str,
) -> None:
    """Compare every ranked row that played the same tickets-per-draw on the same draws.

    One call covers one lottery and window. A group shares the ticket count, the
    evaluated draw set (warm-up removed) and the evidence behind each draw, across
    runs. ``rank`` and ``predictive_gain_p_holm`` keep their per-run meaning.
    """
    from lottolab.application.win_rate_multiple_comparison import holm_adjust

    pools: dict[tuple[int, frozenset[str]], dict[str, list[JsonObject]]] = {}
    for row in rows:
        row.update(dict.fromkeys(COMPARISON_FIELDS))
        is_confirmed_future = (
            row.get("ranking_exclusion_reason") == CONFIRMED_FUTURE_PARAMETERS_REASON
        )
        if row["rank"] is None and not is_confirmed_future:
            row["comparison_note"] = "NOT_RANKED"
            continue
        evidence = draw_evidence_by_row.get(id(row))
        if evidence is None:
            row["comparison_note"] = (
                "NOT_RANKED" if is_confirmed_future else "DRAW_EVIDENCE_UNVERIFIED"
            )
            continue
        draws = frozenset(row["target_ids"][row["warmup_excluded_count"] :])
        pool = pools.setdefault((row["ticket_count"], draws), {})
        pool.setdefault(evidence, []).append(row)
    for (ticket_count, _), pool in pools.items():
        for evidence, group in pool.items():
            note = "DRAW_EVIDENCE_MISMATCH" if len(pool) > 1 else None
            if any("ticket_sequence_fingerprint" in row for row in group):
                _annotate_ticket_comparison(
                    group,
                    lottery_type=lottery_type,
                    window=window,
                    ticket_count=ticket_count,
                    evidence=evidence,
                    note=note,
                )
                continue
            rows_by_strategy: dict[str, list[JsonObject]] = {}
            for row in group:
                rows_by_strategy.setdefault(row["strategy_id"], []).append(row)
            duplicates: list[JsonObject] = []
            comparable: list[JsonObject] = []
            for strategy_rows in rows_by_strategy.values():
                if len(strategy_rows) == 1:
                    comparable.append(strategy_rows[0])
                    continue
                canonical = sorted(
                    strategy_rows,
                    key=lambda row: (row["dataset_identity"], row["run_id"]),
                )
                signature = _comparison_duplicate_signature(canonical[0])
                if all(_comparison_duplicate_signature(row) == signature for row in canonical[1:]):
                    comparable.append(canonical[0])
                    duplicates.extend(canonical[1:])
                else:
                    duplicates.extend(canonical)
            for row in duplicates:
                row["comparison_group_size"] = 1
                row["comparison_note"] = "DUPLICATE_STRATEGY"
            if len(comparable) == 1:
                only = comparable[0]
                if only.get("rank") is None:
                    only["comparison_note"] = "NOT_RANKED"
                else:
                    only["comparison_group_size"] = 1
                    only["comparison_note"] = note or "SINGLE_ROW_GROUP"
                continue
            if not comparable:
                continue
            scored = [row for row in comparable if row["predictive_gain_p_value"] is not None]
            adjusted = holm_adjust([row["predictive_gain_p_value"] for row in scored])
            for row, p_holm in zip(scored, adjusted, strict=True):
                row["comparison_p_holm"] = p_holm
            rankable = [row for row in comparable if row.get("rank") is not None]
            for row in comparable:
                if row.get("rank") is None:
                    row["comparison_note"] = "NOT_RANKED"
            if not rankable:
                continue
            if len(rankable) == 1:
                rankable[0]["comparison_group_size"] = 1
                rankable[0]["comparison_note"] = note or "SINGLE_ROW_GROUP"
                continue
            identity = json.dumps([lottery_type, window, ticket_count, evidence])
            group_id = hashlib.sha256(identity.encode()).hexdigest()[:16]
            for position, row in enumerate(sorted(rankable, key=_comparison_order), 1):
                row["comparison_rank"] = position
                row["comparison_group_id"] = group_id
                row["comparison_group_size"] = len(rankable)
                row["comparison_note"] = note


def annotate_strategy_representatives(
    rows: list[JsonObject],
    outcomes_by_row: Mapping[int, tuple[tuple[str, ...], bytes] | dict[str, bool]],
) -> None:
    """Mark contained runs only when every overlapping outcome agrees."""
    groups: dict[tuple[Any, ...], list[JsonObject]] = {}
    for row in rows:
        row["represented_by_run_id"] = None
        row["run_outcome_conflict"] = False
        evidence = outcomes_by_row.get(id(row))
        if row.get("rank") is None or evidence is None or _outcome_count(evidence) == 0:
            continue
        key = tuple(
            row.get(field)
            for field in ("strategy_id", "strategy_version", "execution_version", "ticket_count")
        )
        groups.setdefault(key, []).append(row)
    for group in groups.values():
        if len(group) < 2:
            continue
        for index, row in enumerate(group):
            for other in group[index + 1 :]:
                if _outcomes_conflict(outcomes_by_row[id(row)], outcomes_by_row[id(other)]):
                    row["run_outcome_conflict"] = True
                    other["run_outcome_conflict"] = True
        ordered = sorted(
            group,
            key=lambda row: (
                -_outcome_count(outcomes_by_row[id(row)]),
                str(row.get("run_id", "")),
                str(row.get("dataset_identity", "")),
            ),
        )
        representatives: list[JsonObject] = []
        for row in ordered:
            if row["run_outcome_conflict"]:
                continue
            representative = next(
                (
                    candidate
                    for candidate in representatives
                    if _outcome_draws_subset(
                        outcomes_by_row[id(row)], outcomes_by_row[id(candidate)]
                    )
                ),
                None,
            )
            if representative is None:
                representatives.append(row)
            else:
                row["represented_by_run_id"] = representative["run_id"]


def _outcome_count(evidence: tuple[tuple[str, ...], bytes] | Mapping[str, bool]) -> int:
    if isinstance(evidence, Mapping):
        return len(evidence)
    draw_ids, outcome_bits = evidence
    if len(draw_ids) != len(outcome_bits):
        raise ValueError("outcome draw ids and bits must have equal lengths")
    return len(draw_ids)


def _outcome_items(
    evidence: tuple[tuple[str, ...], bytes] | Mapping[str, bool],
) -> Iterable[tuple[str, bool]]:
    if isinstance(evidence, Mapping):
        yield from sorted(evidence.items())
        return
    draw_ids, outcome_bits = evidence
    if len(draw_ids) != len(outcome_bits):
        raise ValueError("outcome draw ids and bits must have equal lengths")
    if tuple(sorted(draw_ids)) != draw_ids:
        raise ValueError("compact outcome draw ids must be sorted")
    yield from (
        (draw_id, bool(outcome))
        for draw_id, outcome in zip(draw_ids, outcome_bits, strict=True)
    )


def _outcomes_conflict(
    left: tuple[tuple[str, ...], bytes] | Mapping[str, bool],
    right: tuple[tuple[str, ...], bytes] | Mapping[str, bool],
) -> bool:
    left_items = iter(_outcome_items(left))
    right_items = iter(_outcome_items(right))
    left_item = next(left_items, None)
    right_item = next(right_items, None)
    while left_item is not None and right_item is not None:
        if left_item[0] == right_item[0]:
            if bool(left_item[1]) != bool(right_item[1]):
                return True
            left_item = next(left_items, None)
            right_item = next(right_items, None)
        elif left_item[0] < right_item[0]:
            left_item = next(left_items, None)
        else:
            right_item = next(right_items, None)
    return False


def _outcome_draws_subset(
    subset: tuple[tuple[str, ...], bytes] | Mapping[str, bool],
    superset: tuple[tuple[str, ...], bytes] | Mapping[str, bool],
) -> bool:
    small_items = iter(_outcome_items(subset))
    large_items = iter(_outcome_items(superset))
    small = next(small_items, None)
    large = next(large_items, None)
    while small is not None and large is not None:
        if small[0] == large[0]:
            small = next(small_items, None)
            large = next(large_items, None)
        elif small[0] < large[0]:
            return False
        else:
            large = next(large_items, None)
    return small is None


RELIABILITY_FIELDS = (
    "predictive_gain_ci_low",
    "predictive_gain_ci_high",
    "predictive_gain_p_value",
    "predictive_gain_p_holm",
    "predictive_gain_shrunk",
    "minimum_detectable_gain",
)

CONFIRMED_FUTURE_PARAMETERS_REASON = "CONFIRMED_FUTURE_PARAMETERS"

RANKING_EXCLUSION_REASONS = (
    "NO_MANIFEST",
    "CUTOFF_UNKNOWN",
    "SOURCE_UNKNOWN",
    CONFIRMED_FUTURE_PARAMETERS_REASON,
)


def _resolve_confirmed_future_keys(
    *,
    parameter_sources: Any | None = None,
    parameter_sources_path: Path | None = None,
) -> frozenset[tuple[str, str, str]]:
    from lottolab.application.strategy_parameter_sources import (
        DEFAULT_PARAMETER_SOURCE_PATH,
        confirmed_future_parameter_keys,
        require_strategy_parameter_sources,
    )

    registry = (
        parameter_sources
        if parameter_sources is not None
        else require_strategy_parameter_sources(
            parameter_sources_path or DEFAULT_PARAMETER_SOURCE_PATH
        )
    )
    return confirmed_future_parameter_keys(registry)


def ranking_exclusion_reason(row: JsonObject) -> str | None:
    """Return the fail-closed exclusion class for a default-ranking row."""
    if row.get("rank") is not None:
        return None
    scope = row.get("scope_status")
    if scope in ("OUTSIDE_MANIFEST", "UNLINKED"):
        return "NO_MANIFEST"
    if scope == "WINDOW_UNDETERMINED":
        return "CUTOFF_UNKNOWN"
    target_ids = row.get("target_ids")
    if (
        not isinstance(target_ids, list)
        or not target_ids
        or not isinstance(row.get("start_date"), str)
        or not isinstance(row.get("end_date"), str)
    ):
        return "CUTOFF_UNKNOWN"
    reason = str(row.get("unknown_reason") or "")
    if any(
        marker in reason
        for marker in (
            "RANK_QUALIFICATION_SOURCE_HISTORY_PROVENANCE_",
            "NO_EXPLICIT_LINEAGE",
            "EXECUTION_LINEAGE_WITHHELD",
        )
    ):
        return "SOURCE_UNKNOWN"
    if (
        row.get("ranking_exclusion_reason") == CONFIRMED_FUTURE_PARAMETERS_REASON
        or row.get("parameter_lookahead_status") == "CONFIRMED_FUTURE"
    ):
        return CONFIRMED_FUTURE_PARAMETERS_REASON
    return None


def ranking_eligibility_summary(rows: list[JsonObject]) -> JsonObject:
    """Count unique strategy versions by default-ranking eligibility."""
    from collections import Counter

    versions: dict[tuple[str, str], list[JsonObject]] = {}
    for row in rows:
        versions.setdefault(
            (str(row.get("strategy_id", "")), str(row.get("strategy_version", ""))), []
        ).append(row)
    counts: Counter[str] = Counter()
    for version_rows in versions.values():
        reasons = {ranking_exclusion_reason(row) for row in version_rows}
        if None in reasons:
            counts["INCLUDED"] += 1
            continue
        if "NO_MANIFEST" in reasons:
            counts["NO_MANIFEST"] += 1
        elif "SOURCE_UNKNOWN" in reasons:
            counts["SOURCE_UNKNOWN"] += 1
        elif "CUTOFF_UNKNOWN" in reasons:
            counts["CUTOFF_UNKNOWN"] += 1
        elif CONFIRMED_FUTURE_PARAMETERS_REASON in reasons:
            counts[CONFIRMED_FUTURE_PARAMETERS_REASON] += 1
        else:
            counts["CUTOFF_UNKNOWN"] += 1
    return {
        "strategy_versions": len(versions),
        "included": counts["INCLUDED"],
        "excluded": len(versions) - counts["INCLUDED"],
        "excluded_by_reason": {reason: counts[reason] for reason in RANKING_EXCLUSION_REASONS},
    }


def reliability_fields(reliability: Any | None) -> JsonObject:
    """Per-row display fields; cohort-level ones are filled in after ranking."""
    fields: JsonObject = dict.fromkeys(RELIABILITY_FIELDS)
    if reliability is not None:
        low, high = reliability.rate_interval
        fields["predictive_gain_ci_low"] = low - reliability.expected_rate
        fields["predictive_gain_ci_high"] = high - reliability.expected_rate
        fields["predictive_gain_p_value"] = reliability.p_value
        fields["minimum_detectable_gain"] = minimum_detectable_gain(
            reliability.variance, reliability.trials
        )
    return fields


def minimum_detectable_gain(variance: float, trials: int) -> float | None:
    """Smallest win-rate gain over the exact expectation these periods can detect.

    Uses the no-skill variance (sum of p(1-p) over the periods), a one-sided
    5% test and 80% power. A gain smaller than this is not evidence either way.
    """
    from lottolab.application.backtest_protocol_v3 import Z_ALPHA, Z_POWER

    if trials <= 0 or variance <= 0:
        return None
    return (Z_ALPHA + Z_POWER) * math.sqrt(variance) / trials


def annotate_cohort_reliability(cohort: list[JsonObject], by_row: dict[int, Any]) -> None:
    """Holm-adjusted p-values and shrunk gains within one ranked cohort.

    Display only: the rank above is already fixed and is not changed here.
    """
    from lottolab.application.win_rate_multiple_comparison import holm_adjust
    from lottolab.application.win_rate_reliability import shrink_predictive_gains

    scored = [(row, by_row[id(row)]) for row in cohort if id(row) in by_row]
    if not scored:
        return
    adjusted = holm_adjust([gain.p_value for _, gain in scored])
    shrunk = shrink_predictive_gains([(row["strategy_id"], gain) for row, gain in scored])
    for (row, _), p_holm, shrink in zip(scored, adjusted, shrunk, strict=True):
        row["predictive_gain_p_holm"] = p_holm
        row["predictive_gain_shrunk"] = shrink.shrunk_gain


def aggregate_ranking(
    lottery_type: str,
    window: str,
    targets: list[JsonObject],
    cells: Iterable[JsonObject],
    names: dict[tuple[str, str], str],
    *,
    run_diagnostics: list[JsonObject] | None = None,
    lineage_resolutions: Iterable[Any] | None = None,
    parameter_sources: Any | None = None,
    parameter_sources_path: Path | None = None,
) -> list[JsonObject]:
    """Aggregate run partitions after applying explicit cohort execution lineage."""
    confirmed_future = _resolve_confirmed_future_keys(
        parameter_sources=parameter_sources,
        parameter_sources_path=parameter_sources_path,
    )
    resolution_by_cohort: dict[tuple[str, str, str], Any | None] = {}
    for resolution in lineage_resolutions or ():
        cohort_key: object = getattr(resolution, "cohort_key", None)
        if not _is_execution_cohort_key(cohort_key):
            continue
        if cohort_key in resolution_by_cohort:
            resolution_by_cohort[cohort_key] = None
        else:
            resolution_by_cohort[cohort_key] = resolution

    def lineage_filtered_cells() -> Iterable[JsonObject]:
        for cell in cells:
            if cell.get("run_diagnostic") == "INVALID_MANIFEST_NO_STRATEGY_IDENTITY":
                yield cell
                continue
            strategy_id: object = cell.get("strategy_id")
            strategy_version: object = cell.get("strategy_version")
            resolution = (
                resolution_by_cohort.get((lottery_type, strategy_id, strategy_version))
                if isinstance(strategy_id, str) and isinstance(strategy_version, str)
                else None
            )
            status = getattr(resolution, "lineage_status", None)
            effective = getattr(resolution, "effective_execution_version", None)
            if status != "RESOLVED" or not isinstance(effective, str) or not effective:
                reason = (
                    getattr(resolution, "reason", "MISSING_EXECUTION_LINEAGE_RESOLUTION")
                    if resolution is not None
                    else "MISSING_EXECUTION_LINEAGE_RESOLUTION"
                )
                withheld = dict(cell)
                withheld["lineage_withheld_reason"] = str(reason)
                yield withheld
            elif cell.get("execution_version") == effective:
                yield cell

    target_groups: dict[str, list[JsonObject]] = {}
    for target in targets:
        target_groups.setdefault(target["run_id"], []).append(target)
    rows: list[JsonObject] = []
    draw_evidence_by_row: dict[int, str | None] = {}
    outcomes_by_row: dict[int, tuple[tuple[str, ...], bytes]] = {}
    completed: set[str] = set()
    aggregation_cells = cells if lineage_resolutions is None else lineage_filtered_cells()
    for run_id, group in groupby(aggregation_cells, key=lambda cell: cell["run_id"]):
        if run_id in completed:
            raise ValueError("ranking input must have contiguous run groups")
        completed.add(run_id)
        rows.extend(
            _aggregate_ranking_materialized(
                lottery_type,
                window,
                target_groups.get(run_id, []),
                group,
                names,
                run_diagnostics,
                draw_evidence_by_row,
                outcomes_by_row,
                confirmed_future=confirmed_future,
            )
        )
    annotate_comparison_groups(rows, draw_evidence_by_row, lottery_type=lottery_type, window=window)
    annotate_strategy_representatives(rows, outcomes_by_row)
    link_structural_variants(rows, lottery_type=lottery_type, window=window)
    return rows


STRUCTURAL_SUFFIX = "_layout"
STRUCTURAL_PAIRING_FIELDS = (
    "structural_parent_id",
    "structural_variant_id",
    "original_rate",
    "original_evaluated",
)


type _StrategyKey = tuple[str, str, int]  # strategy id, version, native ticket count


@lru_cache(maxsize=3)
def _layout_parents(lottery_type: str) -> dict[_StrategyKey, _StrategyKey]:
    """Resolve the registered wrapper, including its parent's actual version."""
    if lottery_type == "BIG_LOTTO":
        # The layout catalog imports ranking probabilities, so load adapters lazily.
        from lottolab.application.biglotto_layout_replay import LAYOUT_ADAPTER_TYPES

        return {
            (adapter.strategy_id, adapter.strategy_version, adapter.native_ticket_count): (
                adapter.parent_strategy_id,
                adapter.parent_adapter_type.strategy_version,
                adapter.native_ticket_count,
            )
            for adapter in LAYOUT_ADAPTER_TYPES
        }
    if lottery_type not in ("DAILY_539", "POWER_LOTTO"):
        return {}
    from lottolab.application.other_lottery_layout_replay import (
        LAYOUT_VERSION_SUFFIX,
        power_layout_bindings,
        t539_layout_bindings,
    )

    bindings = t539_layout_bindings if lottery_type == "DAILY_539" else power_layout_bindings
    parents: dict[_StrategyKey, _StrategyKey] = {}
    try:
        layouts = bindings()
    except (OSError, ValueError) as exc:
        _logger.warning("Cannot verify %s layout bindings: %s", lottery_type, exc)
        return {}
    for binding in layouts:
        strategy = binding.strategy
        parent = getattr(binding.implementation, "parent_strategy_id", None)
        version, count = strategy.strategy_version, strategy.native_ticket_count
        if isinstance(parent, str) and version.endswith(LAYOUT_VERSION_SUFFIX):
            parents[strategy.strategy_id, version, count] = (
                parent,
                version.removesuffix(LAYOUT_VERSION_SUFFIX),
                count,
            )
    return parents


def _comparable_targets(row: JsonObject) -> frozenset[str] | None:
    rate, count = row.get("rate"), row.get("ticket_count")
    ids, evaluated = row.get("target_ids"), row.get("evaluated")
    warmup_excluded_count = row.get("warmup_excluded_count", 0)
    if (
        row.get("scope_status") != "MANIFEST"
        or row.get("merged_into") is not None
        or isinstance(rate, bool)
        or not isinstance(rate, (int, float))
        or not 0 <= rate <= 1
        or type(count) is not int
        or count <= 0
        or type(evaluated) is not int
        or evaluated <= 0
        or type(warmup_excluded_count) is not int
        or warmup_excluded_count < 0
        or not isinstance(ids, list)
        or any(
            row.get(k, 0) != 0
            for k in (
                "unknown",
                "missing",
                "failed_count",
                "not_eligible_count",
                "missing_target_evidence",
                "conflicting_target_evidence",
            )
        )
    ):
        return None
    for key in ("strategy_version", "run_id", "dataset_identity", "execution_version"):
        value = row.get(key)
        if not isinstance(value, str) or not value.strip() or value == "UNKNOWN":
            return None
    targets = cast(list[object], ids)
    if warmup_excluded_count > len(targets):
        return None
    evaluated_targets = targets[warmup_excluded_count:]
    if len(evaluated_targets) != evaluated or any(
        not isinstance(draw, str) or not draw.strip() for draw in evaluated_targets
    ):
        return None
    unique = frozenset(cast(list[str], evaluated_targets))
    return unique if len(unique) == evaluated else None


def link_structural_variants(
    rows: list[JsonObject], *, lottery_type: str | None = None, window: str | None = None
) -> None:
    """Annotate only one-to-one comparisons within the same evaluated draw set.

    The API supplies lottery and window once per response. A run identifies
    either row independently. Dataset and execution identities must agree
    because no compatibility mapping for different sources is available.
    """
    originals: dict[tuple[Any, ...], list[JsonObject]] = {}
    variants: dict[tuple[Any, ...], list[JsonObject]] = {}
    # Avoid building long draw sets for strategies with no layout in this response.
    parent_ids = {
        name.removesuffix(STRUCTURAL_SUFFIX)
        for row in rows
        if isinstance(name := row.get("strategy_id"), str) and name.endswith(STRUCTURAL_SUFFIX)
    }
    for row in rows:
        row.update(dict.fromkeys(STRUCTURAL_PAIRING_FIELDS))
        name = row.get("strategy_id")
        if not isinstance(name, str) or not (
            name in parent_ids or name.endswith(STRUCTURAL_SUFFIX)
        ):
            continue
        game = row.get("lottery_type", lottery_type)
        scope = row.get("window", window)
        if not isinstance(game, str) or scope not in (
            "FULL",
            "RECENT_750",
            "RECENT_300",
            "RECENT_50",
        ):
            continue
        targets = _comparable_targets(row)
        if targets is None:
            continue
        strategy = (name, row["strategy_version"], row["ticket_count"])
        if name.endswith(STRUCTURAL_SUFFIX):
            parent = _layout_parents(game).get(strategy)
            if parent is None:
                continue
            group = variants
        else:
            parent = strategy
            group = originals
        key = (game, scope, parent, row["dataset_identity"], row["execution_version"], targets)
        group.setdefault(key, []).append(row)

    for key, children in variants.items():
        candidates = originals.get(key, [])
        if len(children) != 1 or len(candidates) != 1:
            continue
        child, original = children[0], candidates[0]
        child["structural_parent_id"] = original["strategy_id"]
        child["original_rate"] = original["rate"]
        child["original_evaluated"] = original["evaluated"]
        original["structural_variant_id"] = child["strategy_id"]
