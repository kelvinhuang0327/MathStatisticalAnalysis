#!/usr/bin/env python3
"""Screen Big Lotto portfolios with exact expectations before a full replay.

CSV and replay-store sources are read only. Every supplied draw ID is checked
against the current selection endpoint before its outcome is read or scored.
"""

from __future__ import annotations

import argparse
import csv
import json
import random
import re
import sqlite3
import sys
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, cast

from lottolab.application.backtest_protocol_v3 import minimum_detectable_gain, periods_needed
from lottolab.application.holdout.promotion import selection_upper_bound
from lottolab.application.replay_official_ranking import (
    era_scorer,
    exact_portfolio_probability,
    iid_period_probability,
)
from lottolab.application.win_rate_multiple_comparison import holm_adjust
from lottolab.application.win_rate_reliability import poisson_binomial_upper_tail

PROJECT_ROOT = Path(__file__).resolve().parents[1]
LOTTERY_TYPE = "BIG_LOTTO"
CONCLUSION_CODES = ("結構增益較高", "只是運氣範圍內", "資料不足")


class PrecheckError(ValueError):
    """Invalid or incomplete portfolio evidence."""


@dataclass(frozen=True, slots=True)
class Period:
    draw_id: str
    tickets: tuple[tuple[int, ...], ...]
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
    special_column: str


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


def _draw_id(value: object, upper_bound: int) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 9
        or not value.isascii()
        or not value.isdecimal()
    ):
        raise PrecheckError(f"invalid draw ID: {value!r}")
    draw_number = int(value)
    if draw_number <= 0:
        raise PrecheckError(f"draw ID must be positive: {value!r}")
    if draw_number > upper_bound:
        raise PrecheckError(
            f"draw ID {value} exceeds the BIG_LOTTO selection endpoint {upper_bound}"
        )
    return value


def _numbers(raw: object, *, count: int, label: str) -> tuple[int, ...]:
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
        if not 1 <= number <= 49:
            raise PrecheckError(f"{label} number is outside 1..49: {number}")
        values.append(number)
    if len(set(values)) != count:
        raise PrecheckError(f"{label} contains a repeated number")
    return tuple(sorted(values))


def _parse_tickets(raw: object, *, label: str) -> tuple[tuple[int, ...], ...]:
    if not isinstance(raw, str) or not raw.strip():
        raise PrecheckError(f"{label} has no tickets")
    tickets: list[tuple[int, ...]] = []
    for position, part in enumerate(raw.split("/"), start=1):
        if not re.fullmatch(r"[0-9\s,]+", part):
            raise PrecheckError(f"{label} ticket {position} has invalid characters")
        pieces = [piece for piece in re.split(r"[\s,]+", part.strip()) if piece]
        tickets.append(_numbers(pieces, count=6, label=f"{label} ticket {position}"))
    if not tickets:
        raise PrecheckError(f"{label} has no tickets")
    return tuple(tickets)


def _parse_draw(
    raw_main: object, raw_special: object, *, label: str
) -> tuple[tuple[int, ...], int]:
    if isinstance(raw_main, str):
        if not re.fullmatch(r"[0-9\s,]+", raw_main):
            raise PrecheckError(f"{label} winning numbers have invalid characters")
        main_values: object = [
            value for value in re.split(r"[\s,]+", raw_main.strip()) if value
        ]
    else:
        main_values = raw_main
    main = _numbers(main_values, count=6, label=f"{label} winning numbers")
    if isinstance(raw_special, str) and raw_special.isascii() and raw_special.isdecimal():
        special = int(raw_special)
    elif type(raw_special) is int:
        special = raw_special
    else:
        raise PrecheckError(f"{label} has an invalid special number: {raw_special!r}")
    if not 1 <= special <= 49 or special in main:
        raise PrecheckError(f"{label} special number is invalid or overlaps the main draw")
    return main, special


def _score(
    draw_id: str,
    tickets: tuple[tuple[int, ...], ...],
    main: tuple[int, ...],
    special: int,
) -> bool:
    return any(
        era_scorer.score_ticket(draw_id, ticket, main, special)["is_winner"]
        for ticket in tickets
    )


def _portfolio(
    name: str,
    source: str,
    rows: Sequence[tuple[str, tuple[tuple[int, ...], ...], bool]],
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


def read_csv_portfolio(source: CsvSource, *, upper_bound: int) -> Portfolio:
    """Read one candidate from a CSV with explicit evidence-column names."""
    rows: list[tuple[str, tuple[tuple[int, ...], ...], bool]] = []
    try:
        stream = source.path.open(encoding="utf-8-sig", newline="")
    except OSError as error:
        raise PrecheckError(f"cannot open CSV {source.path}: {error}") from error
    with stream:
        reader = csv.DictReader(stream)
        required = {
            source.draw_id_column,
            source.tickets_column,
            source.winning_main_column,
            source.special_column,
        }
        missing = required - set(reader.fieldnames or ())
        if missing:
            raise PrecheckError(f"{source.path}: missing CSV columns: {', '.join(sorted(missing))}")
        seen: set[str] = set()
        for row_number, row in enumerate(reader, start=2):
            label = f"{source.path}:{row_number}"
            draw_id = _draw_id(row[source.draw_id_column], upper_bound)
            if draw_id in seen:
                raise PrecheckError(f"{label}: duplicate draw ID {draw_id}")
            seen.add(draw_id)
            tickets = _parse_tickets(row[source.tickets_column], label=label)
            main, special = _parse_draw(
                row[source.winning_main_column], row[source.special_column], label=label
            )
            rows.append((draw_id, tickets, _score(draw_id, tickets, main, special)))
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


def read_replay_portfolio(source: ReplaySource, *, upper_bound: int) -> Portfolio:
    """Read complete cells for one strategy through a read-only SQLite handle."""
    if not source.path.is_file():
        raise PrecheckError(f"replay database does not exist: {source.path}")
    uri = source.path.resolve().as_uri() + "?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as error:
        raise PrecheckError(f"cannot open replay database read only: {error}") from error
    rows: list[tuple[str, tuple[tuple[int, ...], ...], bool]] = []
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
            if lottery != LOTTERY_TYPE:
                raise PrecheckError(
                    f"{source.name}: unsupported lottery type in replay data: {lottery}"
                )
            draw_id = _draw_id(raw_draw_id, upper_bound)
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
            (source.strategy_id, LOTTERY_TYPE, upper_bound),
        ).fetchall()
        for raw_draw_id, raw_payload in selected:
            draw_id = _draw_id(raw_draw_id, upper_bound)
            label = f"{source.name}:{draw_id}"
            payload = _json_object(raw_payload, label=label)
            if payload.get("strategy_id") != source.strategy_id:
                raise PrecheckError(f"{label}: payload strategy ID does not match the row")
            if payload.get("target_draw_id") != draw_id:
                raise PrecheckError(f"{label}: payload draw ID does not match the row")
            raw_tickets = payload.get("predicted_tickets")
            if not isinstance(raw_tickets, list) or not raw_tickets:
                raise PrecheckError(f"{label}: predicted_tickets is empty or invalid")
            tickets: list[tuple[int, ...]] = []
            ticket_rows = cast(list[object], raw_tickets)
            for position, raw_ticket in enumerate(ticket_rows, start=1):
                if not isinstance(raw_ticket, dict):
                    raise PrecheckError(f"{label}: ticket {position} is not an object")
                ticket_payload = cast(dict[str, Any], raw_ticket)
                tickets.append(
                    _numbers(
                        ticket_payload.get("main_numbers"),
                        count=6,
                        label=f"{label} ticket {position}",
                    )
                )
            winning = payload.get("winning_numbers")
            if not isinstance(winning, dict):
                raise PrecheckError(f"{label}: winning_numbers is missing")
            winning_payload = cast(dict[str, Any], winning)
            main, special = _parse_draw(
                winning_payload.get("main_numbers"),
                winning_payload.get("special_number"),
                label=label,
            )
            success = _score(draw_id, tuple(tickets), main, special)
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


def _required_successes(probabilities: tuple[float, ...], alpha: float) -> int | None:
    """Use the existing Poisson-binomial tail in a monotone binary search."""
    if not probabilities:
        return None
    low = 0
    high = len(probabilities)
    while low < high:
        middle = (low + high) // 2
        if poisson_binomial_upper_tail(middle, probabilities) < alpha:
            high = middle
        else:
            low = middle + 1
    if poisson_binomial_upper_tail(low, probabilities) >= alpha:
        return None
    return low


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


def _summarize(portfolio: Portfolio) -> dict[str, Any]:
    periods = [portfolio.periods[draw_id] for draw_id in sorted(portfolio.periods, key=int)]
    probabilities: list[float] = []
    baselines: list[float] = []
    for period in periods:
        rule_o = int(period.draw_id) < era_scorer.BOUNDARY
        exact = exact_portfolio_probability(period.tickets, rule_o=rule_o)
        baseline = iid_period_probability(LOTTERY_TYPE, len(period.tickets), rule_o=rule_o)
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
    required_005 = required_successes(probability_tuple, 0.05)
    required_0005 = required_successes(probability_tuple, 0.005)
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
        "one_sided_p": poisson_binomial_upper_tail(successes, probability_tuple),
        "holm_adjusted_one_sided_p": None,
        "required_successes_p_lt_0_05": required_005,
        "required_successes_p_lt_0_005": required_0005,
        "minimum_detectable_gain": mde,
        "periods_needed_for_observed_predictive_gain": (
            periods_needed(exact_expectation, predictive_gain) if predictive_gain > 0 else None
        ),
        "_probabilities": probability_tuple,
    }


def _group_summaries(groups: Sequence[CandidateGroup]) -> list[dict[str, Any]]:
    summaries: list[dict[str, Any]] = []
    for group in groups:
        summary = _summarize(group.representative)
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
) -> tuple[float, float]:
    if iterations < 1:
        raise PrecheckError("simulation count must be positive")
    observed_best_rate = max(float(item["success_rate"]) for item in summaries)
    by_draw: dict[str, list[tuple[int, tuple[int, ...]]]] = defaultdict(list)
    trial_counts = [0] * len(groups)
    for candidate_index, group in enumerate(groups):
        for draw_id, period in group.representative.periods.items():
            ticket_masks = tuple(
                sum(1 << (number - 1) for number in ticket)
                for ticket in period.tickets
            )
            by_draw[draw_id].append((candidate_index, ticket_masks))
            trial_counts[candidate_index] += 1

    rng = random.Random(seed)
    reached = 0
    for _ in range(iterations):
        successes = [0] * len(groups)
        for draw_id in sorted(by_draw, key=int):
            draw = rng.sample(range(1, 50), 7)
            main = tuple(sorted(draw[:6]))
            main_mask = sum(1 << (number - 1) for number in main)
            special_mask = 1 << (draw[6] - 1)
            historical_rule = int(draw_id) < era_scorer.BOUNDARY
            for candidate_index, ticket_masks in by_draw[draw_id]:
                portfolio_wins = False
                for ticket_mask in ticket_masks:
                    main_hits = (ticket_mask & main_mask).bit_count()
                    special_hit = bool(ticket_mask & special_mask)
                    tier = era_scorer.TIERS.get((main_hits, special_hit))
                    if tier is not None and not (tier == "SEVENTH" and historical_rule):
                        portfolio_wins = True
                        break
                if portfolio_wins:
                    successes[candidate_index] += 1
        best_rate = max(
            successes[index] / trial_counts[index] for index in range(len(groups))
        )
        if best_rate >= observed_best_rate:
            reached += 1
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
    if lottery_type != LOTTERY_TYPE:
        raise PrecheckError(
            f"unsupported lottery type: {lottery_type}; only BIG_LOTTO is supported"
        )
    if not candidates:
        raise PrecheckError("at least one candidate is required")
    all_names = [item.name for item in (*candidates, *incumbents)]
    if len(set(all_names)) != len(all_names):
        raise PrecheckError("candidate and incumbent names must be unique")
    groups = group_identical_candidates(candidates)
    summaries = _group_summaries(groups)
    comparisons = compare_incumbents(groups, incumbents)
    observed_best_rate, best_probability = simulate_best_probability(
        groups, summaries, seed=seed, iterations=simulations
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
        "lottery_type": LOTTERY_TYPE,
        "evaluation_range": {
            "start_draw_id": min(candidate_draw_ids, key=int),
            "end_draw_id": max(candidate_draw_ids, key=int),
            "selection_endpoint": selection_upper_bound(LOTTERY_TYPE),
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
    lines = [
        "# 大樂透候選策略快篩",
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


def _csv_specs(raw: Sequence[Sequence[str]]) -> list[CsvSource]:
    return [
        CsvSource(
            name=name,
            path=Path(path),
            draw_id_column=draw_id_column,
            tickets_column=tickets_column,
            winning_main_column=winning_main_column,
            special_column=special_column,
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
    parser.add_argument("--lottery-type", default=LOTTERY_TYPE)
    parser.add_argument(
        "--candidate-csv",
        action="append",
        nargs=6,
        metavar=("NAME", "PATH", "DRAW_ID_COL", "TICKETS_COL", "WINNING_MAIN_COL", "SPECIAL_COL"),
        default=[],
        help="add a CSV candidate; repeat for each candidate",
    )
    parser.add_argument(
        "--incumbent-csv",
        action="append",
        nargs=6,
        metavar=("NAME", "PATH", "DRAW_ID_COL", "TICKETS_COL", "WINNING_MAIN_COL", "SPECIAL_COL"),
        default=[],
        help="add a CSV incumbent; repeat for each incumbent",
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
        if args.lottery_type != LOTTERY_TYPE:
            raise PrecheckError(
                f"unsupported lottery type: {args.lottery_type}; "
                "only BIG_LOTTO is supported"
            )
        if not any((args.candidate_csv, args.candidate_replay)):
            raise PrecheckError("supply at least one --candidate-csv or --candidate-replay")
        upper_bound = selection_upper_bound(args.lottery_type)
        candidates = [
            read_csv_portfolio(item, upper_bound=upper_bound)
            for item in _csv_specs(args.candidate_csv)
        ] + [
            read_replay_portfolio(item, upper_bound=upper_bound)
            for item in _replay_specs(args.candidate_replay)
        ]
        incumbents = [
            read_csv_portfolio(item, upper_bound=upper_bound)
            for item in _csv_specs(args.incumbent_csv)
        ] + [
            read_replay_portfolio(item, upper_bound=upper_bound)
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
