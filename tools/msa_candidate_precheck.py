#!/usr/bin/env python3
"""Screen lottery portfolios with exact expectations before a full replay.

CSV and replay-store sources are read only. Every supplied draw ID is checked
against the current selection endpoint before its outcome is read or scored.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import random
import re
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, cast

import numpy as np

from lottolab.application.backtest_protocol_v3 import minimum_detectable_gain, periods_needed
from lottolab.application.holdout.promotion import selection_upper_bound
from lottolab.application.replay_official_ranking import (
    era_scorer,
    exact_daily_539_portfolio_probability,
    exact_portfolio_probability,
    exact_power_lotto_portfolio_probability,
    iid_period_probability,
    score_period,
)
from lottolab.application.win_rate_multiple_comparison import holm_adjust
from lottolab.domain.lottery_rules import (
    BIG_LOTTO_RULE_CONTRACT,
    DAILY_539_RULE_CONTRACT,
    POWER_LOTTO_RULE_CONTRACT,
)
from lottolab.domain.prize_evaluation import (
    DAILY_FIVE39_PRIZE_RULE_CONTRACT,
    POWER_LOTTO_PRIZE_RULE_CONTRACT,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
LOTTERY_TYPE = "BIG_LOTTO"
LOTTERY_TYPES = (LOTTERY_TYPE, "DAILY_539", "POWER_LOTTO")
CONCLUSION_CODES = ("結構增益較高", "只是運氣範圍內", "資料不足")
Ticket = tuple[int, ...] | tuple[tuple[int, ...], int]


class PrecheckError(ValueError):
    """Invalid or incomplete portfolio evidence."""


@dataclass(frozen=True, slots=True)
class Period:
    draw_id: str
    tickets: tuple[Ticket, ...]
    success: bool


@dataclass(frozen=True, slots=True)
class Portfolio:
    name: str
    source: str
    periods: dict[str, Period]
    missing_periods: int = 0

    @property
    def ticket_count(self) -> int:
        return len(next(iter(self.periods.values())).tickets)


@dataclass(frozen=True, slots=True)
class CsvSource:
    name: str
    path: Path
    draw_id_column: str
    tickets_column: str
    winning_main_column: str
    special_column: str | None


@dataclass(frozen=True, slots=True)
class ReplaySource:
    name: str
    path: Path
    strategy_id: str


@dataclass(frozen=True, slots=True)
class CandidateGroup:
    names: tuple[str, ...]
    representative: Portfolio
    signature: str


def _draw_id(
    value: object, upper_bound: int, *, lottery_type: str = LOTTERY_TYPE
) -> str:
    valid_lengths = (9,) if lottery_type == LOTTERY_TYPE else (8, 9)
    if (
        not isinstance(value, str)
        or len(value) not in valid_lengths
        or not value.isascii()
        or not value.isdecimal()
    ):
        raise PrecheckError(f"invalid draw ID: {value!r}")
    draw_number = int(value)
    if draw_number <= 0:
        raise PrecheckError(f"draw ID must be positive: {value!r}")
    if draw_number > upper_bound:
        raise PrecheckError(
            f"draw ID {value} exceeds the {lottery_type} selection endpoint {upper_bound}"
        )
    return value


def _numbers(
    raw: object,
    *,
    count: int,
    label: str,
    minimum: int = 1,
    maximum: int = 49,
) -> tuple[int, ...]:
    if not isinstance(raw, (list, tuple)):
        raise PrecheckError(f"{label} must contain exactly {count} numbers")
    sequence = cast(list[object] | tuple[object, ...], raw)
    if len(sequence) != count:
        raise PrecheckError(f"{label} must contain exactly {count} numbers")
    values: list[int] = []
    for value in sequence:
        if type(value) is int:
            number = value
        elif isinstance(value, str) and value.isascii() and value.isdecimal():
            number = int(value)
        else:
            raise PrecheckError(f"{label} contains an invalid number: {value!r}")
        if not minimum <= number <= maximum:
            raise PrecheckError(f"{label} number is outside {minimum}..{maximum}: {number}")
        values.append(number)
    if len(set(values)) != count:
        raise PrecheckError(f"{label} contains a repeated number")
    return tuple(sorted(values))


def _main_spec(lottery_type: str) -> tuple[int, int]:
    if lottery_type == LOTTERY_TYPE:
        return (
            BIG_LOTTO_RULE_CONTRACT.main_number_count,
            BIG_LOTTO_RULE_CONTRACT.main_number_max,
        )
    if lottery_type == "DAILY_539":
        return (
            DAILY_539_RULE_CONTRACT.main_number_count,
            DAILY_539_RULE_CONTRACT.main_number_max,
        )
    if lottery_type == "POWER_LOTTO":
        return (
            POWER_LOTTO_RULE_CONTRACT.main_number_count,
            POWER_LOTTO_RULE_CONTRACT.main_number_max,
        )
    raise PrecheckError(f"unsupported lottery type: {lottery_type}")


def _parse_tickets(
    raw: object, *, label: str, lottery_type: str = LOTTERY_TYPE
) -> tuple[Ticket, ...]:
    if not isinstance(raw, str) or not raw.strip():
        raise PrecheckError(f"{label} has no tickets")
    main_count, main_maximum = _main_spec(lottery_type)
    tickets: list[Ticket] = []
    for position, part in enumerate(raw.split("/"), start=1):
        ticket_label = f"{label} ticket {position}"
        if lottery_type == "POWER_LOTTO":
            if part.count(":") != 1:
                raise PrecheckError(f"{ticket_label} must use MAIN_NUMBERS:ZONE2 format")
            raw_main, raw_zone2 = part.split(":", maxsplit=1)
            if not re.fullmatch(r"[0-9\s,]+", raw_main):
                raise PrecheckError(f"{ticket_label} has invalid main-number characters")
            main_values = [piece for piece in re.split(r"[\s,]+", raw_main.strip()) if piece]
            main = _numbers(
                main_values,
                count=main_count,
                label=f"{ticket_label} main numbers",
                maximum=main_maximum,
            )
            zone2 = _numbers(
                [raw_zone2.strip()],
                count=1,
                label=f"{ticket_label} second-zone number",
                maximum=8,
            )[0]
            tickets.append((main, zone2))
        else:
            if not re.fullmatch(r"[0-9\s,]+", part):
                raise PrecheckError(f"{ticket_label} has invalid characters")
            pieces = [piece for piece in re.split(r"[\s,]+", part.strip()) if piece]
            tickets.append(
                _numbers(
                    pieces,
                    count=main_count,
                    label=ticket_label,
                    maximum=main_maximum,
                )
            )
    if not tickets:
        raise PrecheckError(f"{label} has no tickets")
    return tuple(tickets)


def _parse_draw(
    raw_main: object,
    raw_special: object,
    *,
    label: str,
    lottery_type: str = LOTTERY_TYPE,
) -> tuple[tuple[int, ...], int | None]:
    main_count, main_maximum = _main_spec(lottery_type)
    if isinstance(raw_main, str):
        if not re.fullmatch(r"[0-9\s,]+", raw_main):
            raise PrecheckError(f"{label} winning numbers have invalid characters")
        main_values: object = [
            value for value in re.split(r"[\s,]+", raw_main.strip()) if value
        ]
    else:
        main_values = raw_main
    main = _numbers(
        main_values,
        count=main_count,
        label=f"{label} winning numbers",
        maximum=main_maximum,
    )
    if lottery_type == "DAILY_539":
        if raw_special is not None:
            raise PrecheckError(f"{label} DAILY_539 draw must not have a special number")
        return main, None
    maximum = 8 if lottery_type == "POWER_LOTTO" else 49
    label_text = "second-zone number" if maximum == 8 else "special number"
    special = _numbers(
        [raw_special],
        count=1,
        label=f"{label} {label_text}",
        maximum=maximum,
    )[0]
    if lottery_type == LOTTERY_TYPE and special in main:
        raise PrecheckError(f"{label} special number is invalid or overlaps the main draw")
    return main, special


def _score(
    draw_id: str,
    tickets: tuple[Ticket, ...],
    main: tuple[int, ...],
    special: int | None,
    *,
    lottery_type: str = LOTTERY_TYPE,
) -> bool:
    if lottery_type == LOTTERY_TYPE:
        if special is None:
            raise PrecheckError(f"{draw_id}: BIG_LOTTO special number is missing")
        return any(
            era_scorer.score_ticket(
                draw_id, cast(tuple[int, ...], ticket), main, special
            )["is_winner"]
            for ticket in tickets
        )
    if lottery_type == "DAILY_539":
        scored = score_period(
            lottery_type, cast(tuple[tuple[int, ...], ...], tickets), main
        )
    else:
        mains = tuple(cast(tuple[int, ...], ticket[0]) for ticket in tickets)
        zones = tuple(ticket[1] for ticket in tickets)
        scored = score_period(lottery_type, mains, main, special, zones)
    if scored is None:
        raise PrecheckError(f"{draw_id}: incomplete {lottery_type} draw evidence")
    return scored


def _portfolio(
    name: str,
    source: str,
    rows: Sequence[tuple[str, tuple[Ticket, ...], bool]],
    *,
    missing_periods: int = 0,
) -> Portfolio:
    if not rows:
        raise PrecheckError(f"{name}: no evaluated periods")
    periods: dict[str, Period] = {}
    ticket_counts: set[int] = set()
    for draw_id, tickets, success in rows:
        if draw_id in periods:
            raise PrecheckError(f"{name}: duplicate draw ID {draw_id}")
        if type(success) is not bool:
            raise PrecheckError(f"{name}: success value for {draw_id} is not boolean")
        ticket_counts.add(len(tickets))
        periods[draw_id] = Period(draw_id=draw_id, tickets=tickets, success=success)
    if len(ticket_counts) != 1:
        raise PrecheckError(f"{name}: ticket count is inconsistent between periods")
    return Portfolio(
        name=name, source=source, periods=periods, missing_periods=missing_periods
    )


def read_csv_portfolio(
    source: CsvSource, *, upper_bound: int, lottery_type: str = LOTTERY_TYPE
) -> Portfolio:
    """Read one candidate from a CSV with explicit evidence-column names."""
    if lottery_type == "DAILY_539" and source.special_column is not None:
        raise PrecheckError("DAILY_539 has no special column; use '-' for SPECIAL_COL")
    if lottery_type != "DAILY_539" and source.special_column is None:
        raise PrecheckError(f"{lottery_type} requires a special-number CSV column")
    rows: list[tuple[str, tuple[Ticket, ...], bool]] = []
    try:
        stream = source.path.open(encoding="utf-8-sig", newline="")
    except OSError as error:
        raise PrecheckError(f"cannot open CSV {source.path}: {error}") from error
    with stream:
        reader = csv.DictReader(stream)
        required = {source.draw_id_column, source.tickets_column, source.winning_main_column}
        if source.special_column is not None:
            required.add(source.special_column)
        missing = required - set(reader.fieldnames or ())
        if missing:
            raise PrecheckError(f"{source.path}: missing CSV columns: {', '.join(sorted(missing))}")
        seen: set[str] = set()
        for row_number, row in enumerate(reader, start=2):
            label = f"{source.path}:{row_number}"
            declared_lottery = row.get("lottery_type")
            if declared_lottery and declared_lottery != lottery_type:
                raise PrecheckError(
                    f"{label}: CSV lottery type {declared_lottery} does not match {lottery_type}"
                )
            draw_id = _draw_id(
                row[source.draw_id_column], upper_bound, lottery_type=lottery_type
            )
            if draw_id in seen:
                raise PrecheckError(f"{label}: duplicate draw ID {draw_id}")
            seen.add(draw_id)
            tickets = _parse_tickets(
                row[source.tickets_column], label=label, lottery_type=lottery_type
            )
            main, special = _parse_draw(
                row[source.winning_main_column],
                row[source.special_column] if source.special_column is not None else None,
                label=label,
                lottery_type=lottery_type,
            )
            rows.append(
                (
                    draw_id,
                    tickets,
                    _score(draw_id, tickets, main, special, lottery_type=lottery_type),
                )
            )
    return _portfolio(source.name, f"csv:{source.path}", rows)


def _json_object(raw: object, *, label: str) -> dict[str, Any]:
    if not isinstance(raw, str):
        raise PrecheckError(f"{label}: payload is not JSON text")
    try:
        value: object = json.loads(raw)
    except json.JSONDecodeError as error:
        raise PrecheckError(f"{label}: invalid payload JSON") from error
    if not isinstance(value, dict):
        raise PrecheckError(f"{label}: payload must be a JSON object")
    return cast(dict[str, Any], value)


def read_replay_portfolio(
    source: ReplaySource, *, upper_bound: int, lottery_type: str = LOTTERY_TYPE
) -> Portfolio:
    """Read complete cells for one strategy through a read-only SQLite handle."""
    if not source.path.is_file():
        raise PrecheckError(f"replay database does not exist: {source.path}")
    uri = source.path.resolve().as_uri() + "?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as error:
        raise PrecheckError(f"cannot open replay database read only: {error}") from error
    rows: list[tuple[str, tuple[Ticket, ...], bool]] = []
    missing_ids: set[str] = set()
    try:
        connection.execute("PRAGMA query_only=ON")
        table_exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='replay_backfill_cells'"
        ).fetchone()
        if table_exists is None:
            raise PrecheckError(f"{source.path}: replay_backfill_cells table is missing")
        metadata = connection.execute(
            "SELECT lottery_type,strategy_version,target_draw_id,execution_status "
            "FROM replay_backfill_cells WHERE strategy_id=? "
            "ORDER BY target_draw_id,strategy_version",
            (source.strategy_id,),
        ).fetchall()
        if not metadata:
            raise PrecheckError(f"{source.name}: strategy ID not found: {source.strategy_id}")
        versions: set[str] = set()
        seen_ids: set[str] = set()
        for lottery, version, raw_draw_id, status in metadata:
            if lottery != lottery_type:
                raise PrecheckError(
                    f"{source.name}: replay lottery type {lottery} does not match {lottery_type}"
                )
            draw_id = _draw_id(raw_draw_id, upper_bound, lottery_type=lottery_type)
            if draw_id in seen_ids:
                raise PrecheckError(f"{source.name}: duplicate draw ID {draw_id}")
            seen_ids.add(draw_id)
            versions.add(str(version))
            if status == "MISSING":
                missing_ids.add(draw_id)
            elif status != "COMPLETE":
                raise PrecheckError(
                    f"{source.name}: draw {raw_draw_id} has incomplete replay status {status}"
                )
        if len(versions) != 1:
            raise PrecheckError(
                f"{source.name}: strategy ID resolves to multiple versions; specify a unique ID"
            )
        selected = connection.execute(
            "SELECT target_draw_id,payload_json FROM replay_backfill_cells "
            "WHERE strategy_id=? AND lottery_type=? AND execution_status='COMPLETE' "
            "AND CAST(target_draw_id AS INTEGER)<=? "
            "ORDER BY target_draw_id,strategy_version",
            (source.strategy_id, lottery_type, upper_bound),
        ).fetchall()
        for raw_draw_id, raw_payload in selected:
            draw_id = _draw_id(raw_draw_id, upper_bound, lottery_type=lottery_type)
            label = f"{source.name}:{draw_id}"
            payload = _json_object(raw_payload, label=label)
            if payload.get("strategy_id") != source.strategy_id:
                raise PrecheckError(f"{label}: payload strategy ID does not match the row")
            if payload.get("target_draw_id") != draw_id:
                raise PrecheckError(f"{label}: payload draw ID does not match the row")
            raw_tickets = payload.get("predicted_tickets")
            if not isinstance(raw_tickets, list) or not raw_tickets:
                raise PrecheckError(f"{label}: predicted_tickets is empty or invalid")
            tickets: list[Ticket] = []
            ticket_rows = cast(list[object], raw_tickets)
            for position, raw_ticket in enumerate(ticket_rows, start=1):
                if not isinstance(raw_ticket, dict):
                    raise PrecheckError(f"{label}: ticket {position} is not an object")
                ticket_payload = cast(dict[str, Any], raw_ticket)
                main_count, main_maximum = _main_spec(lottery_type)
                ticket_main = _numbers(
                    ticket_payload.get("main_numbers"),
                    count=main_count,
                    label=f"{label} ticket {position} main numbers",
                    maximum=main_maximum,
                )
                if lottery_type == "POWER_LOTTO":
                    ticket_zone = _numbers(
                        [ticket_payload.get("special_number")],
                        count=1,
                        label=f"{label} ticket {position} second-zone number",
                        maximum=8,
                    )[0]
                    tickets.append((ticket_main, ticket_zone))
                else:
                    if (
                        lottery_type == "DAILY_539"
                        and ticket_payload.get("special_number") is not None
                    ):
                        raise PrecheckError(
                            f"{label}: DAILY_539 ticket must not have a special number"
                        )
                    tickets.append(ticket_main)
            winning = payload.get("winning_numbers")
            if not isinstance(winning, dict):
                raise PrecheckError(f"{label}: winning_numbers is missing")
            winning_payload = cast(dict[str, Any], winning)
            main, special = _parse_draw(
                winning_payload.get("main_numbers"),
                winning_payload.get("special_number"),
                label=label,
                lottery_type=lottery_type,
            )
            success = _score(
                draw_id, tuple(tickets), main, special, lottery_type=lottery_type
            )
            saved_success = payload.get("combination_success")
            if type(saved_success) is not bool or saved_success is not success:
                raise PrecheckError(f"{label}: saved success does not match the official scorer")
            rows.append((draw_id, tuple(tickets), success))
    except sqlite3.Error as error:
        raise PrecheckError(f"{source.name}: cannot read replay rows: {error}") from error
    finally:
        connection.close()
    if set(draw_id for draw_id, _, _ in rows) & missing_ids:
        raise PrecheckError(f"{source.name}: a draw ID is both complete and missing")
    return _portfolio(
        source.name,
        f"replay:{source.path}:{source.strategy_id}",
        rows,
        missing_periods=len(missing_ids),
    )


def _poisson_binomial_distribution(probabilities: Sequence[float]) -> list[float]:
    """Build the exact-count distribution once for all tail lookups."""
    distribution = np.array([1.0], dtype=np.float64)
    for raw in probabilities:
        probability = float(raw)
        if not 0.0 <= probability <= 1.0:
            raise ValueError("probabilities must lie in [0, 1]")
        next_distribution = np.zeros(len(distribution) + 1, dtype=np.float64)
        next_distribution[:-1] = distribution * (1.0 - probability)
        next_distribution[1:] += distribution * probability
        distribution = next_distribution
    return distribution.tolist()


def _distribution_upper_tail(successes: int, distribution: Sequence[float]) -> float:
    if successes <= 0:
        return 1.0
    if successes >= len(distribution):
        return 0.0
    return min(1.0, math.fsum(distribution[successes:]))


def _required_successes_from_distribution(
    distribution: Sequence[float], alpha: float
) -> int | None:
    if len(distribution) <= 1:
        return None
    low = 0
    high = len(distribution) - 1
    while low < high:
        middle = (low + high) // 2
        if _distribution_upper_tail(middle, distribution) < alpha:
            high = middle
        else:
            low = middle + 1
    if _distribution_upper_tail(low, distribution) >= alpha:
        return None
    return low


def _required_successes(probabilities: tuple[float, ...], alpha: float) -> int | None:
    """Use the existing Poisson-binomial tail in a monotone binary search."""
    return _required_successes_from_distribution(
        _poisson_binomial_distribution(probabilities), alpha
    )


@lru_cache(maxsize=32)
def required_successes(probabilities: tuple[float, ...], alpha: float) -> int | None:
    return _required_successes(probabilities, alpha)


def _candidate_signature(portfolio: Portfolio) -> str:
    identity: object = [
        [draw_id, [list(ticket) for ticket in portfolio.periods[draw_id].tickets]]
        for draw_id in sorted(portfolio.periods, key=int)
    ]
    # Keep JSON serialization canonical before it becomes a comparison key.
    normalized = json.loads(json.dumps(identity, ensure_ascii=True))
    return json.dumps(normalized, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def group_identical_candidates(candidates: Sequence[Portfolio]) -> tuple[CandidateGroup, ...]:
    groups: dict[str, list[Portfolio]] = {}
    for candidate in candidates:
        groups.setdefault(_candidate_signature(candidate), []).append(candidate)
    return tuple(
        CandidateGroup(
            names=tuple(item.name for item in items),
            representative=items[0],
            signature=signature,
        )
        for signature, items in sorted(groups.items(), key=lambda item: item[1][0].name)
    )


def _summarize(
    portfolio: Portfolio, *, lottery_type: str = LOTTERY_TYPE
) -> dict[str, Any]:
    periods = [portfolio.periods[draw_id] for draw_id in sorted(portfolio.periods, key=int)]
    probabilities: list[float] = []
    baselines: list[float] = []
    for period in periods:
        rule_o = lottery_type == LOTTERY_TYPE and int(period.draw_id) < era_scorer.BOUNDARY
        if lottery_type == LOTTERY_TYPE:
            exact = exact_portfolio_probability(
                cast(tuple[tuple[int, ...], ...], period.tickets), rule_o=rule_o
            )
        elif lottery_type == "DAILY_539":
            exact = exact_daily_539_portfolio_probability(
                cast(tuple[tuple[int, ...], ...], period.tickets)
            )
        else:
            exact = exact_power_lotto_portfolio_probability(
                cast(tuple[tuple[tuple[int, ...], int], ...], period.tickets)
            )
        baseline = iid_period_probability(lottery_type, len(period.tickets), rule_o=rule_o)
        if baseline is None:
            raise PrecheckError(f"{portfolio.name}: random baseline is unavailable")
        probabilities.append(float(exact))
        baselines.append(float(baseline))
    probability_tuple = tuple(probabilities)
    successes = sum(period.success for period in periods)
    trials = len(periods)
    exact_expectation = sum(probabilities) / trials
    random_baseline = sum(baselines) / trials
    success_rate = successes / trials
    predictive_gain = success_rate - exact_expectation
    mde = minimum_detectable_gain(exact_expectation, trials)
    distribution = _poisson_binomial_distribution(probability_tuple)
    one_sided_p = _distribution_upper_tail(successes, distribution)
    required_005 = _required_successes_from_distribution(distribution, 0.05)
    required_0005 = _required_successes_from_distribution(distribution, 0.005)
    return {
        "name": portfolio.name,
        "source": portfolio.source,
        "start_draw_id": periods[0].draw_id,
        "end_draw_id": periods[-1].draw_id,
        "periods": trials,
        "successes": successes,
        "missing_periods": portfolio.missing_periods,
        "ticket_count": portfolio.ticket_count,
        "success_rate": success_rate,
        "random_baseline": random_baseline,
        "exact_expectation": exact_expectation,
        "structural_gain": exact_expectation - random_baseline,
        "predictive_gain": predictive_gain,
        "one_sided_p": one_sided_p,
        "holm_adjusted_one_sided_p": None,
        "required_successes_p_lt_0_05": required_005,
        "required_successes_p_lt_0_005": required_0005,
        "minimum_detectable_gain": mde,
        "periods_needed_for_observed_predictive_gain": (
            periods_needed(exact_expectation, predictive_gain) if predictive_gain > 0 else None
        ),
        "_probabilities": probability_tuple,
    }


def _group_summaries(
    groups: Sequence[CandidateGroup], *, lottery_type: str = LOTTERY_TYPE
) -> list[dict[str, Any]]:
    summaries: list[dict[str, Any]] = []
    for group in groups:
        summary = _summarize(group.representative, lottery_type=lottery_type)
        summary["candidate_names"] = list(group.names)
        summary["merged_identical_candidates"] = len(group.names)
        summaries.append(summary)
    adjusted = holm_adjust([float(item["one_sided_p"]) for item in summaries])
    for summary, adjusted_p in zip(summaries, adjusted, strict=True):
        summary["holm_adjusted_one_sided_p"] = adjusted_p
    return summaries


def compare_incumbents(
    groups: Sequence[CandidateGroup], incumbents: Sequence[Portfolio]
) -> list[dict[str, Any]]:
    comparisons: list[dict[str, Any]] = []
    for group in groups:
        candidate = group.representative
        for incumbent in incumbents:
            common = sorted(set(candidate.periods) & set(incumbent.periods), key=int)
            if not common:
                raise PrecheckError(
                    f"candidate {candidate.name} and incumbent {incumbent.name} "
                    "have no common draw IDs"
                )
            if candidate.ticket_count != incumbent.ticket_count:
                raise PrecheckError(
                    f"candidate {candidate.name} and incumbent {incumbent.name} "
                    "have inconsistent ticket counts"
                )
            candidate_only = sum(
                candidate.periods[draw_id].success and not incumbent.periods[draw_id].success
                for draw_id in common
            )
            incumbent_only = sum(
                incumbent.periods[draw_id].success and not candidate.periods[draw_id].success
                for draw_id in common
            )
            comparisons.append(
                {
                    "candidate_names": list(group.names),
                    "incumbent_name": incumbent.name,
                    "periods": len(common),
                    "candidate_only_successes": candidate_only,
                    "incumbent_only_successes": incumbent_only,
                }
            )
    return comparisons


def simulate_best_probability(
    groups: Sequence[CandidateGroup],
    summaries: Sequence[dict[str, Any]],
    *,
    seed: int,
    iterations: int,
    lottery_type: str = LOTTERY_TYPE,
) -> tuple[float, float]:
    if iterations < 1:
        raise PrecheckError("simulation count must be positive")
    observed_best_rate = max(float(item["success_rate"]) for item in summaries)
    draw_ids = sorted(
        {
            draw_id
            for group in groups
            for draw_id in group.representative.periods
        },
        key=int,
    )
    draw_indexes = {draw_id: index for index, draw_id in enumerate(draw_ids)}
    trial_counts = [0] * len(groups)
    maximum_tickets = max(
        group.representative.ticket_count for group in groups
    )
    ticket_masks = np.zeros(
        (len(draw_ids), len(groups), maximum_tickets), dtype=np.uint64
    )
    zone2_values = np.zeros(
        (len(draw_ids), len(groups), maximum_tickets), dtype=np.uint8
    )
    active_candidates = np.zeros((len(draw_ids), len(groups)), dtype=np.bool_)
    for candidate_index, group in enumerate(groups):
        for draw_id, period in group.representative.periods.items():
            draw_index = draw_indexes[draw_id]
            active_candidates[draw_index, candidate_index] = True
            trial_counts[candidate_index] += 1
            for ticket_index, ticket in enumerate(period.tickets):
                if lottery_type == "POWER_LOTTO":
                    main, zone2 = cast(tuple[tuple[int, ...], int], ticket)
                    ticket_masks[draw_index, candidate_index, ticket_index] = sum(
                        1 << (number - 1) for number in main
                    )
                    zone2_values[draw_index, candidate_index, ticket_index] = zone2
                else:
                    main = cast(tuple[int, ...], ticket)

                    ticket_masks[draw_index, candidate_index, ticket_index] = sum(
                        1 << (number - 1) for number in main
                    )
    rng = random.Random(seed)
    main_draw_masks = np.empty((iterations, len(draw_ids)), dtype=np.uint64)
    special_draw_masks = (
        np.empty((iterations, len(draw_ids)), dtype=np.uint64)
        if lottery_type == LOTTERY_TYPE
        else None
    )
    zone2_draws = (
        np.empty((iterations, len(draw_ids)), dtype=np.uint8)
        if lottery_type == "POWER_LOTTO"
        else None
    )
    for iteration in range(iterations):
        for draw_index in range(len(draw_ids)):
            if lottery_type == LOTTERY_TYPE:
                draw = rng.sample(range(1, 50), 7)
                main_draw_masks[iteration, draw_index] = sum(
                    1 << (number - 1) for number in draw[:6]
                )
                assert special_draw_masks is not None
                special_draw_masks[iteration, draw_index] = 1 << (draw[6] - 1)
            elif lottery_type == "DAILY_539":
                draw = rng.sample(range(1, 40), 5)
                main_draw_masks[iteration, draw_index] = sum(
                    1 << (number - 1) for number in draw
                )
            else:
                draw = rng.sample(range(1, 39), 6)
                main_draw_masks[iteration, draw_index] = sum(
                    1 << (number - 1) for number in draw
                )
                assert zone2_draws is not None
                zone2_draws[iteration, draw_index] = rng.randrange(1, 9)

    successes = np.zeros((iterations, len(groups)), dtype=np.uint32)
    batch_size = 16
    daily_winning_hits = np.array(
        [
            DAILY_FIVE39_PRIZE_RULE_CONTRACT.resolve(match_count=hit) is not None
            for hit in range(6)
        ],
        dtype=np.bool_,
    )
    power_winning_hits = np.array(
        [
            [
                POWER_LOTTO_PRIZE_RULE_CONTRACT.resolve(
                    zone1_hits=hit, zone2_hit=zone_hit
                )
                is not None
                for zone_hit in (False, True)
            ]
            for hit in range(7)
        ],
        dtype=np.bool_,
    )
    historical_rules = np.fromiter(
        (int(draw_id) < era_scorer.BOUNDARY for draw_id in draw_ids),
        dtype=np.bool_,
        count=len(draw_ids),
    )
    for batch_start in range(0, len(draw_ids), batch_size):
        batch_end = min(batch_start + batch_size, len(draw_ids))
        batch_masks = ticket_masks[batch_start:batch_end]
        hits = np.bitwise_count(
            np.bitwise_and(
                main_draw_masks[:, batch_start:batch_end, np.newaxis, np.newaxis],
                batch_masks[np.newaxis, :, :, :],
            )
        )
        if lottery_type == LOTTERY_TYPE:
            assert special_draw_masks is not None
            special_hits = np.bitwise_and(
                special_draw_masks[:, batch_start:batch_end, np.newaxis, np.newaxis],
                batch_masks[np.newaxis, :, :, :],
            ) != 0
            ticket_wins = (hits >= 3) | (
                (hits == 2)
                & special_hits
                & ~historical_rules[batch_start:batch_end][
                    np.newaxis, :, np.newaxis, np.newaxis
                ]
            )
        elif lottery_type == "DAILY_539":
            ticket_wins = daily_winning_hits[hits]
        else:
            assert zone2_draws is not None
            zone2_hits = (
                zone2_values[batch_start:batch_end][np.newaxis, :, :, :]
                == zone2_draws[:, batch_start:batch_end, np.newaxis, np.newaxis]
            )
            ticket_wins = power_winning_hits[hits, zone2_hits.astype(np.intp)]
        candidate_wins = np.any(ticket_wins, axis=3)
        candidate_wins &= active_candidates[batch_start:batch_end][np.newaxis, :, :]
        successes += candidate_wins.sum(axis=1, dtype=np.uint32)

    rates = successes / np.asarray(trial_counts, dtype=np.float64)[np.newaxis, :]
    best_rates = np.max(rates, axis=1)
    reached = int(np.count_nonzero(best_rates >= observed_best_rate))
    return observed_best_rate, reached / iterations


def _conclusion(summary: dict[str, Any], *, best_probability: float) -> str:
    if best_probability >= 0.05 or float(summary["holm_adjusted_one_sided_p"]) >= 0.05:
        return "只是運氣範圍內"
    mde = summary["minimum_detectable_gain"]
    structural_gain = float(summary["structural_gain"])
    if mde is None or structural_gain <= float(mde):
        return "資料不足"
    return "結構增益較高"


def _public_summary(summary: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in summary.items() if not key.startswith("_")}


def build_report(
    candidates: Sequence[Portfolio],
    incumbents: Sequence[Portfolio] = (),
    *,
    seed: int = 20261222,
    simulations: int = 1000,
    lottery_type: str = LOTTERY_TYPE,
) -> dict[str, Any]:
    if lottery_type not in LOTTERY_TYPES:
        raise PrecheckError(
            f"unsupported lottery type: {lottery_type}; "
            f"choose one of {', '.join(LOTTERY_TYPES)}"
        )
    if not candidates:
        raise PrecheckError("at least one candidate is required")
    all_names = [item.name for item in (*candidates, *incumbents)]
    if len(set(all_names)) != len(all_names):
        raise PrecheckError("candidate and incumbent names must be unique")
    groups = group_identical_candidates(candidates)
    summaries = _group_summaries(groups, lottery_type=lottery_type)
    comparisons = compare_incumbents(groups, incumbents)
    observed_best_rate, best_probability = simulate_best_probability(
        groups,
        summaries,
        seed=seed,
        iterations=simulations,
        lottery_type=lottery_type,
    )
    for summary in summaries:
        summary["conclusion_code"] = _conclusion(summary, best_probability=best_probability)
    overall = "只是運氣範圍內"
    if all(int(item["periods"]) < 30 for item in summaries):
        overall = "資料不足"
    elif best_probability < 0.05 and all(
        float(item["holm_adjusted_one_sided_p"]) < 0.05 for item in summaries
    ):
        overall = (
            "結構增益較高"
            if any(
                item["minimum_detectable_gain"] is not None
                and float(item["structural_gain"]) > float(item["minimum_detectable_gain"])
                for item in summaries
            )
            else "資料不足"
        )
    candidate_draw_ids = [
        draw_id for candidate in candidates for draw_id in candidate.periods
    ]
    return {
        "lottery_type": lottery_type,
        "evaluation_range": {
            "start_draw_id": min(candidate_draw_ids, key=int),
            "end_draw_id": max(candidate_draw_ids, key=int),
            "selection_endpoint": selection_upper_bound(lottery_type),
        },
        "candidate_count": len(candidates),
        "unique_candidate_group_count": len(groups),
        "candidates": [_public_summary(item) for item in summaries],
        "selection_bias_simulation": {
            "null_model": (
                "all unique candidates have no predictive power; "
                "one shared random draw per period"
            ),
            "seed": seed,
            "iterations": simulations,
            "observed_best_success_rate": observed_best_rate,
            "probability_best_random_candidate_reaches_observed_score": best_probability,
        },
        "incumbent_status": "未比較現任" if not incumbents else "已比較現任",
        "incumbent_comparisons": comparisons,
        "conclusion_code": overall,
    }


def render_markdown(report: dict[str, Any]) -> str:
    candidates_raw = report["candidates"]
    if not isinstance(candidates_raw, list):
        raise PrecheckError("internal report candidate format is invalid")
    candidates = cast(list[object], candidates_raw)
    lottery_type = report["lottery_type"]
    title = {
        "BIG_LOTTO": "大樂透候選策略快篩",
        "DAILY_539": "今彩 539 候選策略快篩",
        "POWER_LOTTO": "威力彩候選策略快篩",
    }.get(lottery_type)
    if title is None:
        raise PrecheckError(f"internal report has unsupported lottery type: {lottery_type}")
    lines = [
        f"# {title}",
        "",
        f"評估期號: {report['evaluation_range']['start_draw_id']}-"
        f"{report['evaluation_range']['end_draw_id']}"
        f" (上限 {report['evaluation_range']['selection_endpoint']})",
        f"候選組數: {report['candidate_count']}; "
        f"合併相同票表後: {report['unique_candidate_group_count']}",
        f"現任比較: {report['incumbent_status']}",
        f"整體結論: {report['conclusion_code']}",
        "",
        "| 候選 | 成功/期數 | 成功率 | 隨機基準 | 精確期望 | 結構增益 | "
        "預測增益 | 單尾 p | Holm p | p<0.05 需成功 | p<0.005 需成功 | "
        "最小可驗增益 | 結論 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for item in candidates:
        if not isinstance(item, dict):
            raise PrecheckError("internal candidate summary format is invalid")
        summary = cast(dict[str, Any], item)
        name = ", ".join(summary["candidate_names"])
        required_005 = summary["required_successes_p_lt_0_05"]
        required_0005 = summary["required_successes_p_lt_0_005"]
        mde = summary["minimum_detectable_gain"]
        mde_text = f"{float(mde):.4%}" if mde is not None else "N/A"
        lines.append(
            f"| {name} | {summary['successes']}/{summary['periods']} | "
            f"{float(summary['success_rate']):.4%} | "
            f"{float(summary['random_baseline']):.4%} | "
            f"{float(summary['exact_expectation']):.4%} | "
            f"{float(summary['structural_gain']):+.4%} | "
            f"{float(summary['predictive_gain']):+.4%} | "
            f"{float(summary['one_sided_p']):.6f} | "
            f"{float(summary['holm_adjusted_one_sided_p']):.6f} | "
            f"{required_005 if required_005 is not None else '不可達'} | "
            f"{required_0005 if required_0005 is not None else '不可達'} | "
            f"{mde_text} | {summary['conclusion_code']} |"
        )
    simulation = report["selection_bias_simulation"]
    lines.extend(
        [
            "",
            f"選擇偏差模擬: seed={simulation['seed']}, iterations={simulation['iterations']},",
            "最好隨機候選達到觀察最高成功率的比例 "
            f"{float(simulation['probability_best_random_candidate_reaches_observed_score']):.2%}。",
            "",
        ]
    )
    comparisons_raw = report["incumbent_comparisons"]
    if not isinstance(comparisons_raw, list):
        raise PrecheckError("internal incumbent comparison format is invalid")
    comparisons = cast(list[object], comparisons_raw)
    if comparisons:
        lines.extend(
            [
                "## 現任共同期號比較",
                "",
                "| 候選 | 現任 | 共同期數 | 只有候選中 | 只有現任中 |",
                "|---|---|---:|---:|---:|",
            ]
        )
        for item in comparisons:
            if not isinstance(item, dict):
                raise PrecheckError("internal incumbent comparison item is invalid")
            comparison = cast(dict[str, Any], item)
            lines.append(
                f"| {', '.join(comparison['candidate_names'])} | "
                f"{comparison['incumbent_name']} | "
                f"{comparison['periods']} | {comparison['candidate_only_successes']} | "
                f"{comparison['incumbent_only_successes']} |"
            )
        lines.append("")
    else:
        lines.extend(["未比較現任。", ""])
    return "\n".join(lines)


def render_json(report: dict[str, Any]) -> str:
    """Return canonical, byte-stable JSON for a report."""
    normalized: Any = json.loads(json.dumps(report, ensure_ascii=False))
    return json.dumps(normalized, ensure_ascii=False, sort_keys=True, indent=2) + "\n"


def _main_checkout_root() -> Path:
    git_metadata = PROJECT_ROOT / ".git"
    if git_metadata.is_dir():
        return PROJECT_ROOT.resolve()
    if not git_metadata.is_file():
        raise PrecheckError("cannot identify the project Git metadata")
    reference = git_metadata.read_text(encoding="utf-8").strip()
    if not reference.startswith("gitdir: "):
        raise PrecheckError("invalid project Git metadata")
    git_directory = Path(reference.removeprefix("gitdir: "))
    if not git_directory.is_absolute():
        git_directory = PROJECT_ROOT / git_directory
    git_directory = git_directory.resolve()
    common_file = git_directory / "commondir"
    if not common_file.is_file():
        raise PrecheckError("worktree common Git directory is missing")
    common_directory = Path(common_file.read_text(encoding="utf-8").strip())
    if not common_directory.is_absolute():
        common_directory = git_directory / common_directory
    common_directory = common_directory.resolve()
    if common_directory.name != ".git":
        raise PrecheckError("unexpected common Git directory")
    return common_directory.parent


def _csv_specs(
    raw: Sequence[Sequence[str]], *, lottery_type: str
) -> list[CsvSource]:
    return [
        CsvSource(
            name=name,
            path=Path(path),
            draw_id_column=draw_id_column,
            tickets_column=tickets_column,
            winning_main_column=winning_main_column,
            special_column=(
                None
                if lottery_type == "DAILY_539" and special_column == "-"
                else special_column
            ),
        )
        for name, path, draw_id_column, tickets_column, winning_main_column, special_column in raw
    ]


def _replay_specs(raw: Sequence[Sequence[str]]) -> list[ReplaySource]:
    return [
        ReplaySource(name=name, path=Path(path), strategy_id=strategy_id)
        for name, path, strategy_id in raw
    ]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lottery-type", choices=LOTTERY_TYPES, default=LOTTERY_TYPE)
    parser.add_argument(
        "--candidate-csv",
        action="append",
        nargs=6,
        metavar=("NAME", "PATH", "DRAW_ID_COL", "TICKETS_COL", "WINNING_MAIN_COL", "SPECIAL_COL"),
        default=[],
        help=(
            "add a CSV candidate; repeat for each candidate. Keep the six existing "
            "arguments for BIG_LOTTO. For DAILY_539, set SPECIAL_COL to '-' and "
            "use five main numbers in TICKETS_COL. For POWER_LOTTO, write each "
            "ticket as 'n1 n2 n3 n4 n5 n6:zone2' and use SPECIAL_COL for the "
            "winning second-zone column."
        ),
    )
    parser.add_argument(
        "--incumbent-csv",
        action="append",
        nargs=6,
        metavar=("NAME", "PATH", "DRAW_ID_COL", "TICKETS_COL", "WINNING_MAIN_COL", "SPECIAL_COL"),
        default=[],
        help=(
            "add a CSV incumbent; repeat for each incumbent, using the same "
            "lottery-specific CSV format as --candidate-csv"
        ),
    )
    parser.add_argument(
        "--candidate-replay",
        action="append",
        nargs=3,
        metavar=("NAME", "DATABASE", "STRATEGY_ID"),
        default=[],
        help="add a replay-store candidate; repeat for each strategy",
    )
    parser.add_argument(
        "--incumbent-replay",
        action="append",
        nargs=3,
        metavar=("NAME", "DATABASE", "STRATEGY_ID"),
        default=[],
        help="add a replay-store incumbent; repeat for each strategy",
    )
    parser.add_argument("--seed", type=int, default=20261222)
    parser.add_argument("--simulations", type=int, default=1000)
    parser.add_argument("--output-dir", type=Path, required=True)
    return parser


def _write_outputs(report: dict[str, Any], output_dir: Path) -> None:
    scratch_root = (_main_checkout_root() / ".task-data" / "_scratch").resolve()
    resolved = output_dir.resolve()
    if resolved == scratch_root or scratch_root not in resolved.parents:
        raise PrecheckError(f"output directory must be under {scratch_root}")
    resolved.mkdir(parents=True, exist_ok=True)
    (resolved / "candidate_precheck.json").write_text(
        render_json(report),
        encoding="utf-8",
    )
    (resolved / "candidate_precheck.md").write_text(render_markdown(report), encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if not any((args.candidate_csv, args.candidate_replay)):
            raise PrecheckError("supply at least one --candidate-csv or --candidate-replay")
        upper_bound = selection_upper_bound(args.lottery_type)
        candidates = [
            read_csv_portfolio(item, upper_bound=upper_bound, lottery_type=args.lottery_type)
            for item in _csv_specs(args.candidate_csv, lottery_type=args.lottery_type)
        ] + [
            read_replay_portfolio(
                item, upper_bound=upper_bound, lottery_type=args.lottery_type
            )
            for item in _replay_specs(args.candidate_replay)
        ]
        incumbents = [
            read_csv_portfolio(item, upper_bound=upper_bound, lottery_type=args.lottery_type)
            for item in _csv_specs(args.incumbent_csv, lottery_type=args.lottery_type)
        ] + [
            read_replay_portfolio(
                item, upper_bound=upper_bound, lottery_type=args.lottery_type
            )
            for item in _replay_specs(args.incumbent_replay)
        ]
        report = build_report(
            candidates,
            incumbents,
            seed=args.seed,
            simulations=args.simulations,
            lottery_type=args.lottery_type,
        )
        _write_outputs(report, args.output_dir)
    except (PrecheckError, OSError, ValueError, sqlite3.Error) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    print(f"JSON: {args.output_dir / 'candidate_precheck.json'}")
    print(f"Markdown: {args.output_dir / 'candidate_precheck.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
