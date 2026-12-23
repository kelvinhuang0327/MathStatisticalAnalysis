# ruff: noqa: RUF001
"""Describe predictive-gain placebo distributions from a read-only replay clone."""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any, cast

import numpy as np
from numpy.typing import NDArray

from lottolab.application.replay_official_ranking import (
    RankingPeriod,
    configure_exact_expectation_cache,
    exact_daily_539_portfolio_probability,
    exact_portfolio_probability,
    exact_power_lotto_portfolio_probability,
    summarize_periods,
)
from lottolab.domain.prize_evaluation import POWER_LOTTO_PRIZE_RULE_CONTRACT

LOTTERIES: dict[str, tuple[str, int, int, int]] = {
    "BIG_LOTTO": ("大樂透", 115000011, 49, 6),
    "DAILY_539": ("今彩 539", 115000102, 39, 5),
    "POWER_LOTTO": ("威力彩", 114000065, 38, 6),
}
BIG_LOTTO_NEW_RULE_START = 103000081
FIXED_LAYOUT_VERSION = "FIXED_BEST_KNOWN_LAYOUT_R1"
RETIRED_PREFIX = "retired-before-terminal:"
METRIC_NAMES = ("positive_share", "mean_gain_pp", "share_z_over_1_645", "max_z", "mean_z")
METRIC_LABELS = {
    "positive_share": "增益為正策略占比",
    "mean_gain_pp": "平均預測增益（百分點）",
    "share_z_over_1_645": "單策略 z > 1.645 占比",
    "max_z": "最高單策略 z",
    "mean_z": "平均單策略 z",
}

type U64 = NDArray[np.uint64]
type I64 = NDArray[np.int64]
type I32 = NDArray[np.int32]
type F64 = NDArray[np.float64]
type B1 = NDArray[np.bool_]


@dataclass(slots=True)
class LoadedData:
    lottery: str
    strategy_ids: list[str]
    strategy_versions: list[str]
    execution_versions: list[str]
    dataset_identities: list[str]
    draw_ids: list[int]
    draw_main_masks: U64
    draw_specials: I64
    cell_strategy: I32
    cell_draw: I32
    cell_cutoffs: I64
    ticket_offsets: I64
    ticket_masks: U64
    ticket_specials: I64
    ticket_cell_index: I32
    cell_ticket_counts: I64
    expected_old: F64
    expected_current: F64
    cell_successes: B1
    cell_missing_counts: I64
    ticket_count_by_strategy: I64
    cutoff_violations: int
    missing_cutoffs: int
    hit_mismatches: int
    fixed_layout_strategies: list[str]
    ambiguous_execution_groups: int
    selected_period_counts: I64
    dataset_period_counts: dict[str, int]


@dataclass(frozen=True, slots=True)
class Candidate:
    strategy_id: str
    strategy_version: str
    execution_version: str
    dataset_identity: str
    periods: int
    missing: int


def _db_connection(path: Path) -> sqlite3.Connection:
    resolved = path.expanduser().resolve(strict=True)
    connection = sqlite3.connect(f"{resolved.as_uri()}?mode=ro&immutable=1", uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA temp_store=MEMORY")
    return connection


def _positive_issue(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    try:
        issue = int(value)
    except ValueError:
        return None
    return (
        issue
        if issue > 0 and str(value).strip().isascii() and str(value).strip().isdecimal()
        else None
    )


def _active_execution_versions(
    connection: sqlite3.Connection, lottery: str, selection_end: int
) -> tuple[dict[tuple[str, str], str], int]:
    """Resolve the current version from lineage without reading any cell outcomes."""
    del selection_end
    decisions: dict[tuple[str, str], list[tuple[str, str, str | None]]] = defaultdict(list)
    for row in connection.execute(
        "SELECT decision_type,strategy_id,strategy_version,execution_version,"
        "replacement_execution_version FROM replay_backfill_execution_lineage "
        "WHERE lottery_type=?",
        (lottery,),
    ):
        decisions[(str(row["strategy_id"]), str(row["strategy_version"]))].append(
            (
                str(row["decision_type"]),
                str(row["execution_version"]),
                None
                if row["replacement_execution_version"] is None
                else str(row["replacement_execution_version"]),
            )
        )

    active: dict[tuple[str, str], str] = {}
    ambiguous = 0
    for cohort, rows in decisions.items():
        roots = [version for kind, version, _ in rows if kind == "ACTIVATE"]
        if len(roots) != 1:
            ambiguous += 1
            continue
        retired: set[str] = set()
        outgoing: dict[str, str] = {}
        incoming: dict[str, str] = {}
        invalid = False
        for kind, version, replacement in rows:
            if kind == "ACTIVATE":
                if replacement is not None:
                    invalid = True
                continue
            if kind != "SUPERSEDE" or not replacement or replacement == version:
                invalid = True
                continue
            if replacement.startswith(RETIRED_PREFIX):
                if replacement != f"{RETIRED_PREFIX}{version}" or version in retired:
                    invalid = True
                retired.add(version)
                continue
            if version in outgoing or replacement in incoming:
                invalid = True
            outgoing[version] = replacement
            incoming[replacement] = version
        root = roots[0]
        if root in incoming:
            invalid = True
        chain: list[str] = []
        cursor = root
        while cursor not in chain:
            chain.append(cursor)
            next_version = outgoing.get(cursor)
            if next_version is None:
                break
            cursor = next_version
        if cursor in chain[:-1] or retired.intersection(chain):
            invalid = True
        nodes = {root}
        for prior, replacement in outgoing.items():
            nodes.update((prior, replacement))
        if set(chain) != nodes:
            invalid = True
        if invalid:
            ambiguous += 1
            continue
        active[cohort] = chain[-1]
    return active, ambiguous


def _number_tuple(raw: object, label: str, count: int, low: int, high: int) -> tuple[int, ...]:
    if not isinstance(raw, list):
        raise ValueError(f"invalid {label}")
    raw_values = cast(list[object], raw)
    if len(raw_values) != count or any(type(value) is not int for value in raw_values):
        raise ValueError(f"invalid {label}")
    values = tuple(cast(int, value) for value in raw_values)
    if len(set(values)) != count or any(value < low or value > high for value in values):
        raise ValueError(f"out-of-range or duplicate values in {label}")
    return values


def _single_int(raw: object, label: str) -> int:
    if not isinstance(raw, list):
        raise ValueError(f"invalid {label}")
    values = cast(list[object], raw)
    if len(values) != 1 or type(values[0]) is not int:
        raise ValueError(f"invalid {label}")
    return values[0]


def _ticket_fields(
    ticket: object, lottery: str, number_count: int, number_max: int
) -> tuple[tuple[int, ...], int | None]:
    if not isinstance(ticket, dict):
        raise ValueError("ticket must be an object")
    ticket_object = cast(dict[str, Any], ticket)
    main = _number_tuple(
        ticket_object.get("main_numbers"), "main numbers", number_count, 1, number_max
    )
    if lottery == "POWER_LOTTO":
        special: object = ticket_object.get("special_number")
        if special is None:
            raw_special = ticket_object.get("special_numbers")
            special = _single_int(raw_special, "Power Lotto second-zone number")
        if type(special) is not int or not 1 <= special <= 8:
            raise ValueError("invalid Power Lotto second-zone number")
        return main, special
    if ticket_object.get("special_number") is not None or ticket_object.get(
        "special_numbers"
    ) not in (None, []):
        raise ValueError("unexpected special number")
    return main, None


def _exact_expectations(
    lottery: str, tickets: tuple[tuple[tuple[int, ...], int | None], ...]
) -> tuple[float, float]:
    if lottery == "BIG_LOTTO":
        main = tuple(ticket[0] for ticket in tickets)
        return (
            float(exact_portfolio_probability(main, rule_o=True)),
            float(exact_portfolio_probability(main, rule_o=False)),
        )
    if lottery == "DAILY_539":
        main = tuple(ticket[0] for ticket in tickets)
        probability = float(exact_daily_539_portfolio_probability(main))
        return probability, probability
    power = tuple((ticket[0], int(ticket[1])) for ticket in tickets if ticket[1] is not None)
    if len(power) != len(tickets):
        raise ValueError("Power Lotto ticket is missing its second-zone number")
    probability = float(exact_power_lotto_portfolio_probability(power))
    return probability, probability


def _expectation_key(
    lottery: str, tickets: tuple[tuple[tuple[int, ...], int | None], ...]
) -> tuple[object, ...]:
    number_pool = LOTTERIES[lottery][2]
    membership = [0] * number_pool
    for ticket_index, (main, _special) in enumerate(tickets):
        for number in main:
            membership[number - 1] |= 1 << ticket_index
    main_geometry = tuple(sorted(Counter(membership).items()))
    if lottery != "POWER_LOTTO":
        return lottery, len(tickets), main_geometry
    zone_classes: dict[int, int] = {}
    zone_pattern: list[int] = []
    for _main, special in tickets:
        if special is None:
            raise ValueError("Power Lotto ticket is missing its second-zone number")
        if special not in zone_classes:
            zone_classes[special] = len(zone_classes)
        zone_pattern.append(zone_classes[special])
    return lottery, len(tickets), main_geometry, tuple(zone_pattern)


def load_data(database: Path, lottery: str, draw_database: Path | None = None) -> LoadedData:
    """Load active, longest-coverage strategy datasets up to the pinned selection end."""
    if lottery not in LOTTERIES:
        raise ValueError(f"unsupported lottery: {lottery}")
    _label, selection_end, number_max, number_count = LOTTERIES[lottery]
    connection = _db_connection(database)
    try:
        active, ambiguous = _active_execution_versions(connection, lottery, selection_end)
        if not active:
            raise ValueError(f"no unambiguous active execution versions for {lottery}")
        candidates: list[Candidate] = []
        for cohort_number, ((strategy_id, strategy_version), execution_version) in enumerate(
            sorted(active.items()), 1
        ):
            if cohort_number % 100 == 0:
                print(
                    f"{lottery}: checked active lineage {cohort_number}/{len(active)}",
                    file=sys.stderr,
                    flush=True,
                )
            grouped: dict[str, dict[str, int]] = {}
            for row in connection.execute(
                "SELECT dataset_identity,target_draw_id,execution_status "
                "FROM replay_backfill_cells WHERE lottery_type=? AND strategy_id=? "
                "AND strategy_version=? AND execution_version=? "
                "AND CAST(target_draw_id AS INTEGER)<=?",
                (lottery, strategy_id, strategy_version, execution_version, selection_end),
            ):
                draw_id = _positive_issue(row["target_draw_id"])
                if draw_id is None or draw_id > selection_end:
                    continue
                dataset = str(row["dataset_identity"])
                counts = grouped.setdefault(dataset, {"periods": 0, "missing": 0})
                if row["execution_status"] == "COMPLETE":
                    counts["periods"] += 1
                else:
                    counts["missing"] += 1
            for dataset, counts in grouped.items():
                if counts["periods"] > 0:
                    candidates.append(
                        Candidate(
                            strategy_id=strategy_id,
                            strategy_version=strategy_version,
                            execution_version=execution_version,
                            dataset_identity=dataset,
                            periods=counts["periods"],
                            missing=counts["missing"],
                        )
                    )
        best_by_strategy: dict[str, Candidate] = {}
        for row in candidates:
            strategy_id = row.strategy_id
            existing = best_by_strategy.get(strategy_id)
            candidate_key = (
                -row.periods,
                row.strategy_version,
                row.execution_version,
                row.dataset_identity,
            )
            existing_key = (
                (
                    -existing.periods,
                    existing.strategy_version,
                    existing.execution_version,
                    existing.dataset_identity,
                )
                if existing is not None
                else None
            )
            if existing_key is None or candidate_key < existing_key:
                best_by_strategy[strategy_id] = row
        fixed = sorted(
            strategy
            for strategy, row in best_by_strategy.items()
            if row.strategy_version == FIXED_LAYOUT_VERSION
        )
        selected = {
            strategy: row
            for strategy, row in best_by_strategy.items()
            if strategy not in set(fixed)
        }
        if not selected:
            raise ValueError(f"no active predictive strategies remain for {lottery}")

        target_records: dict[int, tuple[tuple[int, ...], int]] = {}
        target_conflicts = 0
        outcome_connection = (
            _db_connection(draw_database) if draw_database is not None else connection
        )
        try:
            if draw_database is None:
                target_query = (
                    "SELECT target_draw_id AS draw_id,actual_main_numbers_json AS main_json,"
                    "actual_special_numbers_json AS special_json FROM replay_backfill_targets "
                    "WHERE lottery_type=? AND CAST(target_draw_id AS INTEGER)<=?"
                )
            else:
                target_query = (
                    "SELECT draw_number AS draw_id,main_numbers_json AS main_json,"
                    "special_numbers_json AS special_json FROM draws WHERE lottery_type=? "
                    "AND CAST(draw_number AS INTEGER)<=?"
                )
            for row in outcome_connection.execute(target_query, (lottery, selection_end)):
                draw_id = _positive_issue(row["draw_id"])
                if draw_id is None or draw_id > selection_end:
                    continue
                main = _number_tuple(
                    json.loads(row["main_json"]), "draw main numbers", number_count, 1, number_max
                )
                special_values: object = json.loads(row["special_json"])
                if lottery == "POWER_LOTTO":
                    special = _single_int(special_values, f"second-zone draw for {draw_id}")
                    if not 1 <= special <= 8:
                        raise ValueError(f"out-of-range second-zone draw for {draw_id}")
                elif lottery == "BIG_LOTTO":
                    special = _single_int(special_values, f"special draw for {draw_id}")
                else:
                    if special_values not in (None, []):
                        raise ValueError(f"unexpected 539 special draw for {draw_id}")
                    special = 0
                record = (main, special)
                prior = target_records.get(draw_id)
                if prior is not None and prior != record:
                    target_conflicts += 1
                else:
                    target_records[draw_id] = record
        finally:
            if outcome_connection is not connection:
                outcome_connection.close()
        if target_conflicts:
            raise ValueError(f"conflicting target outcome rows: {target_conflicts}")

        strategy_ids = sorted(selected)
        strategy_index = {strategy: index for index, strategy in enumerate(strategy_ids)}
        draw_ids = sorted(target_records)
        if not draw_ids:
            raise ValueError(f"no selected target draws found for {lottery}")
        draw_index = {draw_id: index for index, draw_id in enumerate(draw_ids)}
        draw_main_masks = np.asarray(
            [sum(1 << number for number in target_records[draw_id][0]) for draw_id in draw_ids],
            dtype=np.uint64,
        )
        draw_specials = np.asarray(
            [target_records[draw_id][1] for draw_id in draw_ids], dtype=np.int64
        )
        cell_strategy: list[int] = []
        cell_draw: list[int] = []
        cell_cutoffs: list[int] = []
        ticket_offsets = [0]
        ticket_masks: list[int] = []
        ticket_specials: list[int] = []
        cell_ticket_counts: list[int] = []
        expected_old: list[float] = []
        expected_current: list[float] = []
        successes: list[bool] = []
        missing_counts = np.zeros(len(strategy_ids), dtype=np.int64)
        ticket_totals = np.zeros(len(strategy_ids), dtype=np.int64)
        cutoff_violations = 0
        missing_cutoffs = 0
        hit_mismatches = 0
        selected_period_counts: dict[str, int] = {}
        exact_cache: dict[tuple[object, ...], tuple[float, float]] = {}
        for strategy, row in selected.items():
            selected_period_counts[strategy] = row.periods
            missing_counts[strategy_index[strategy]] = row.missing

        for strategy_number, strategy in enumerate(strategy_ids, 1):
            if strategy_number == 1 or strategy_number % 10 == 0:
                print(
                    f"{lottery}: loading strategy {strategy_number}/{len(strategy_ids)}",
                    file=sys.stderr,
                    flush=True,
                )
            chosen = selected[strategy]
            si = strategy_index[strategy]
            cursor = connection.execute(
                "SELECT target_draw_id,execution_status,payload_json "
                "FROM replay_backfill_cells WHERE lottery_type=? AND strategy_id=? "
                "AND strategy_version=? AND execution_version=? AND dataset_identity=? "
                "AND CAST(target_draw_id AS INTEGER)<=? ORDER BY CAST(target_draw_id AS INTEGER)",
                (
                    lottery,
                    strategy,
                    chosen.strategy_version,
                    chosen.execution_version,
                    chosen.dataset_identity,
                    selection_end,
                ),
            )
            for row in cursor:
                draw_id = _positive_issue(row["target_draw_id"])
                if (
                    draw_id is None
                    or draw_id > selection_end
                    or row["execution_status"] != "COMPLETE"
                ):
                    continue
                if draw_id not in draw_index:
                    missing_counts[si] += 1
                    continue
                payload_raw = row["payload_json"]
                decoded_payload = json.loads(payload_raw)
                if not isinstance(decoded_payload, dict):
                    missing_counts[si] += 1
                    continue
                payload = cast(dict[str, Any], decoded_payload)
                cutoff = _positive_issue(payload.get("cutoff_draw_id"))
                if cutoff is None:
                    missing_cutoffs += 1
                    cutoff_violations += 1
                else:
                    cell_cutoffs.append(cutoff)
                    cutoff_violations += int(cutoff >= draw_id)
                raw_tickets = payload.get("predicted_tickets")
                raw_hits = payload.get("hit_details")
                if not isinstance(raw_tickets, list) or not raw_tickets:
                    missing_counts[si] += 1
                    continue
                try:
                    raw_ticket_list = cast(list[object], raw_tickets)
                    tickets = tuple(
                        _ticket_fields(ticket, lottery, number_count, number_max)
                        for ticket in raw_ticket_list
                    )
                    actual_main, actual_special = target_records[draw_id]
                    ticket_wins: list[bool] = []
                    ticket_hit_counts: list[int] = []
                    ticket_special_hits: list[bool] = []
                    for ticket in tickets:
                        main_hits = len(set(ticket[0]).intersection(actual_main))
                        special_hit = (
                            actual_special in ticket[0]
                            if lottery == "BIG_LOTTO"
                            else ticket[1] is not None and ticket[1] == actual_special
                        )
                        ticket_hit_counts.append(main_hits)
                        ticket_special_hits.append(special_hit)
                        if lottery == "DAILY_539":
                            ticket_wins.append(main_hits >= 2)
                        elif lottery == "BIG_LOTTO":
                            ticket_wins.append(
                                main_hits >= 3
                                or (
                                    draw_id >= BIG_LOTTO_NEW_RULE_START
                                    and main_hits >= 2
                                    and special_hit
                                )
                            )
                        else:
                            ticket_wins.append(
                                POWER_LOTTO_PRIZE_RULE_CONTRACT.resolve(
                                    zone1_hits=main_hits, zone2_hit=special_hit
                                )
                                is not None
                            )
                    raw_hit_list = (
                        cast(list[object], raw_hits) if isinstance(raw_hits, list) else []
                    )
                    if not isinstance(raw_hits, list) or len(raw_hit_list) != len(tickets):
                        hit_mismatches += 1
                    by_position: dict[int, dict[str, Any]] = {}
                    for raw_detail in raw_hit_list:
                        if not isinstance(raw_detail, dict):
                            continue
                        detail_object = cast(dict[str, Any], raw_detail)
                        raw_position = detail_object.get("ticket_position")
                        if isinstance(raw_position, int) and not isinstance(raw_position, bool):
                            position = raw_position
                        elif isinstance(raw_position, str) and raw_position.isdecimal():
                            position = int(raw_position)
                        else:
                            continue
                        by_position[position] = detail_object
                    for position, winner, main_hits, special_hit in zip(
                        range(1, len(tickets) + 1),
                        ticket_wins,
                        ticket_hit_counts,
                        ticket_special_hits,
                        strict=True,
                    ):
                        detail = by_position.get(position)
                        if detail is None:
                            hit_mismatches += 1
                            continue
                        if "is_winner" not in detail or bool(detail["is_winner"]) != winner:
                            hit_mismatches += 1
                        for key in ("main_hit_count", "main_matches", "match_count", "zone1_hits"):
                            if key in detail:
                                hit_mismatches += int(detail[key] != main_hits)
                        for key in ("special_hit", "zone2_hit"):
                            if key in detail:
                                hit_mismatches += int(bool(detail[key]) != special_hit)
                    exact_key = _expectation_key(lottery, tickets)
                    expectation = exact_cache.get(exact_key)
                    if expectation is None:
                        expectation = _exact_expectations(lottery, tickets)
                        exact_cache[exact_key] = expectation
                    for main, special in tickets:
                        ticket_masks.append(sum(1 << number for number in main))
                        ticket_specials.append(0 if special is None else special)
                    ticket_offsets.append(len(ticket_masks))
                    cell_ticket_counts.append(len(tickets))
                    cell_strategy.append(si)
                    cell_draw.append(draw_index[draw_id])
                    expected_old.append(expectation[0])
                    expected_current.append(expectation[1])
                    successes.append(any(ticket_wins))
                    ticket_totals[si] += len(tickets)
                except (KeyError, TypeError, ValueError, json.JSONDecodeError):
                    missing_counts[si] += 1

        if not cell_strategy:
            raise ValueError(f"no verifiable selected cells for {lottery}")
        if np.any(
            np.bincount(np.asarray(cell_strategy, dtype=np.int32), minlength=len(strategy_ids)) == 0
        ):
            raise ValueError("a selected strategy has no verifiable complete cells")
        return LoadedData(
            lottery=lottery,
            strategy_ids=strategy_ids,
            strategy_versions=[selected[strategy].strategy_version for strategy in strategy_ids],
            execution_versions=[selected[strategy].execution_version for strategy in strategy_ids],
            dataset_identities=[selected[strategy].dataset_identity for strategy in strategy_ids],
            draw_ids=draw_ids,
            draw_main_masks=draw_main_masks,
            draw_specials=draw_specials,
            cell_strategy=np.asarray(cell_strategy, dtype=np.int32),
            cell_draw=np.asarray(cell_draw, dtype=np.int32),
            cell_cutoffs=np.asarray(cell_cutoffs, dtype=np.int64),
            ticket_offsets=np.asarray(ticket_offsets, dtype=np.int64),
            ticket_masks=np.asarray(ticket_masks, dtype=np.uint64),
            ticket_specials=np.asarray(ticket_specials, dtype=np.int64),
            ticket_cell_index=np.repeat(
                np.arange(len(cell_strategy), dtype=np.int32),
                np.diff(np.asarray(ticket_offsets, dtype=np.int64)),
            ),
            cell_ticket_counts=np.asarray(cell_ticket_counts, dtype=np.int64),
            expected_old=np.asarray(expected_old, dtype=np.float64),
            expected_current=np.asarray(expected_current, dtype=np.float64),
            cell_successes=np.asarray(successes, dtype=np.bool_),
            cell_missing_counts=missing_counts,
            ticket_count_by_strategy=ticket_totals,
            cutoff_violations=cutoff_violations,
            missing_cutoffs=missing_cutoffs,
            hit_mismatches=hit_mismatches,
            fixed_layout_strategies=fixed,
            ambiguous_execution_groups=ambiguous,
            selected_period_counts=np.asarray(
                [selected_period_counts[strategy] for strategy in strategy_ids], dtype=np.int64
            ),
            dataset_period_counts={
                str(count): sum(selected[strategy].periods == count for strategy in strategy_ids)
                for count in sorted({row.periods for row in selected.values()})
            },
        )
    finally:
        connection.close()


def _aggregate_metrics(
    success: B1, strategy: I32, expected: F64, strategy_count: int
) -> tuple[NDArray[np.float64], F64, F64]:
    periods = np.bincount(strategy, minlength=strategy_count).astype(np.float64)
    if np.any(periods == 0):
        raise ValueError("every included strategy needs at least one evaluated period")
    successes = np.bincount(strategy, weights=success.astype(np.float64), minlength=strategy_count)
    expectation = np.bincount(strategy, weights=expected, minlength=strategy_count)
    variance = np.bincount(strategy, weights=expected * (1.0 - expected), minlength=strategy_count)
    gain = (successes - expectation) / periods
    z = np.divide(
        successes - expectation,
        np.sqrt(variance),
        out=np.zeros(strategy_count, dtype=np.float64),
        where=variance > 1e-15,
    )
    metrics = np.asarray(
        [
            np.mean(gain > 0),
            np.mean(gain) * 100.0,
            np.mean(z > 1.6448536269514722),
            np.max(z),
            np.mean(z),
        ],
        dtype=np.float64,
    )
    return metrics, gain, z


def empirical_upper_tail_pvalue(distribution: F64, observed: float) -> float:
    """Return a finite-sample, one-sided Monte Carlo tail probability."""
    if distribution.ndim != 1 or len(distribution) < 1 or not math.isfinite(observed):
        raise ValueError(
            "a nonempty one-dimensional null distribution and finite observed value are required"
        )
    return float((1 + np.count_nonzero(distribution >= observed - 1e-12)) / (len(distribution) + 1))


def random_main_draws(rng: np.random.Generator, count: int, pool: int, choose: int) -> U64:
    ranks = rng.random((count, pool))
    numbers = np.argpartition(ranks, choose - 1, axis=1)[:, :choose] + 1
    bits = np.left_shift(np.uint64(1), numbers.astype(np.uint64))
    return np.bitwise_or.reduce(bits, axis=1)


def _random_big_lotto_draws(rng: np.random.Generator, count: int) -> tuple[U64, I64]:
    ranks = rng.random((count, 49))
    selected = np.argpartition(ranks, 5, axis=1)[:, :6] + 1
    main_bits = np.left_shift(np.uint64(1), selected.astype(np.uint64))
    main_sorted = np.sort(selected, axis=1)
    special = rng.integers(1, 44, size=count, dtype=np.int64)
    for column in range(6):
        special += main_sorted[:, column] <= special
    return np.bitwise_or.reduce(main_bits, axis=1), special


def _simulate_null(
    data: LoadedData, simulations: int, seed: int, *, shuffled_real: bool, batch_size: int = 8
) -> NDArray[np.float64]:
    rng = np.random.default_rng(seed)
    pool = LOTTERIES[data.lottery][2]
    choose = LOTTERIES[data.lottery][3]
    expected = (
        np.where(
            np.asarray(data.draw_ids, dtype=np.int64)[data.cell_draw] < BIG_LOTTO_NEW_RULE_START,
            data.expected_old,
            data.expected_current,
        )
        if data.lottery == "BIG_LOTTO"
        else data.expected_current
    )
    results = np.empty((simulations, len(METRIC_NAMES)), dtype=np.float64)
    ticket_draw_index = data.cell_draw[data.ticket_cell_index]  # type: ignore[attr-defined]
    for start in range(0, simulations, batch_size):
        stop = min(start + batch_size, simulations)
        count = stop - start
        if shuffled_real:
            permutations = np.stack([rng.permutation(len(data.draw_ids)) for _ in range(count)])
            mains = data.draw_main_masks[permutations]
            specials = data.draw_specials[permutations]
        elif data.lottery == "BIG_LOTTO":
            generated = [_random_big_lotto_draws(rng, len(data.draw_ids)) for _ in range(count)]
            mains = np.stack([item[0] for item in generated])
            specials = np.stack([item[1] for item in generated])
        else:
            mains = np.stack(
                [random_main_draws(rng, len(data.draw_ids), pool, choose) for _ in range(count)]
            )
            if data.lottery == "POWER_LOTTO":
                specials = rng.integers(1, 9, size=(count, len(data.draw_ids)), dtype=np.int64)
            else:
                specials = np.zeros((count, len(data.draw_ids)), dtype=np.int64)
        ticket_mains = mains[:, ticket_draw_index]
        hits = np.bitwise_count(data.ticket_masks[None, :] & ticket_mains).astype(np.int16)
        if data.lottery == "DAILY_539":
            ticket_wins = hits >= 2
        elif data.lottery == "BIG_LOTTO":
            ticket_rules = (
                np.asarray(data.draw_ids, dtype=np.int64)[ticket_draw_index]
                >= BIG_LOTTO_NEW_RULE_START
            )
            bonus_bits = np.left_shift(
                np.uint64(1), specials[:, ticket_draw_index].astype(np.uint64)
            )
            special_hit = (data.ticket_masks[None, :] & bonus_bits) != 0
            ticket_wins = (hits >= 3) | (ticket_rules[None, :] & (hits >= 2) & special_hit)
        else:
            special_hit = data.ticket_specials[None, :] == specials[:, ticket_draw_index]
            ticket_wins = np.zeros(hits.shape, dtype=np.bool_)
            for main_hits in range(7):
                for has_special in (False, True):
                    if (
                        POWER_LOTTO_PRIZE_RULE_CONTRACT.resolve(
                            zone1_hits=main_hits, zone2_hit=has_special
                        )
                        is not None
                    ):
                        ticket_wins |= (hits == main_hits) & (special_hit == has_special)
        cell_wins = np.logical_or.reduceat(ticket_wins, data.ticket_offsets[:-1], axis=1)
        for offset in range(count):
            metrics, _, _ = _aggregate_metrics(
                cell_wins[offset], data.cell_strategy, expected, len(data.strategy_ids)
            )
            results[start + offset] = metrics
        if stop % max(batch_size, 100) == 0 or stop == simulations:
            print(
                f"{data.lottery}: {'permuted' if shuffled_real else 'random'} placebo "
                f"{stop}/{simulations}",
                file=sys.stderr,
                flush=True,
            )
    return results


def _effective_independent_count(residuals: F64) -> tuple[float, int, int]:
    valid = np.isfinite(residuals)
    filled = np.nan_to_num(residuals, nan=0.0)
    mask = valid.astype(np.float64)
    counts = mask @ mask.T
    sum_left = filled @ mask.T
    sum_right = sum_left.T
    cross = filled @ filled.T
    squares = (filled * filled) @ mask.T
    square_right = squares.T
    safe_count = np.maximum(counts, 1.0)
    covariance = cross - (sum_left * sum_right) / safe_count
    variance_left = np.maximum(squares - (sum_left * sum_left) / safe_count, 0.0)
    variance_right = np.maximum(square_right - (sum_right * sum_right) / safe_count, 0.0)
    denominator = np.sqrt(variance_left * variance_right)
    correlation = np.divide(
        covariance, denominator, out=np.zeros_like(covariance), where=denominator > 1e-15
    )
    diagonal = np.diag(correlation)
    np.fill_diagonal(correlation, np.where(diagonal > 0.0, 1.0, 0.0))
    eigenvalues = np.maximum(np.linalg.eigvalsh((correlation + correlation.T) / 2.0), 0.0)
    total = float(eigenvalues.sum())
    effective = total * total / float(np.square(eigenvalues).sum()) if total > 0 else 0.0
    overlaps = counts[np.triu_indices_from(counts, k=1)]
    positive_overlaps = overlaps[overlaps > 0]
    return (
        effective,
        int(positive_overlaps.min()) if len(positive_overlaps) else 0,
        int(positive_overlaps.max()) if len(positive_overlaps) else 0,
    )


def lag_curve(data: LoadedData) -> list[dict[str, float | int]]:
    strategy_count = len(data.strategy_ids)
    target_ids = np.asarray(data.draw_ids, dtype=np.int64)
    result: list[dict[str, float | int]] = []
    for lag in range(31):
        kept = data.cell_draw + lag < len(data.draw_ids)
        selected_cells = np.flatnonzero(kept)
        if len(selected_cells) == 0:
            result.append(
                {"lag": lag, "cells": 0, "mean_gain_pp": math.nan, "positive_share": math.nan}
            )
            continue
        ticket_parts: list[U64] = []
        special_parts: list[I64] = []
        offsets = [0]
        for cell in selected_cells:
            first = int(data.ticket_offsets[cell])
            last = int(data.ticket_offsets[cell + 1])
            ticket_parts.append(data.ticket_masks[first:last])
            special_parts.append(data.ticket_specials[first:last])
            offsets.append(offsets[-1] + last - first)
        ticket_masks = np.concatenate(ticket_parts)
        ticket_specials = np.concatenate(special_parts)
        lag_cell_draw = data.cell_draw[selected_cells] + lag
        ticket_draw = lag_cell_draw[
            np.repeat(np.arange(len(selected_cells)), np.diff(data.ticket_offsets)[selected_cells])
        ]
        ticket_hits = np.bitwise_count(ticket_masks & data.draw_main_masks[ticket_draw]).astype(
            np.int16
        )
        if data.lottery == "DAILY_539":
            ticket_win = ticket_hits >= 2
        elif data.lottery == "BIG_LOTTO":
            special_bits = np.left_shift(
                np.uint64(1), data.draw_specials[ticket_draw].astype(np.uint64)
            )
            special_hit = (ticket_masks & special_bits) != 0
            rule_current = target_ids[ticket_draw] >= BIG_LOTTO_NEW_RULE_START
            ticket_win = (ticket_hits >= 3) | (rule_current & (ticket_hits >= 2) & special_hit)
        else:
            special_hit = ticket_specials == data.draw_specials[ticket_draw]
            ticket_win = np.zeros(len(ticket_hits), dtype=np.bool_)
            for main_hits in range(7):
                for has_special in (False, True):
                    if (
                        POWER_LOTTO_PRIZE_RULE_CONTRACT.resolve(
                            zone1_hits=main_hits, zone2_hit=has_special
                        )
                        is not None
                    ):
                        ticket_win |= (ticket_hits == main_hits) & (special_hit == has_special)
        cell_win = np.logical_or.reduceat(ticket_win, np.asarray(offsets[:-1], dtype=np.int64))
        lag_expected = np.empty(len(selected_cells), dtype=np.float64)
        if data.lottery == "BIG_LOTTO":
            future_is_new_rule = target_ids[lag_cell_draw] >= BIG_LOTTO_NEW_RULE_START
            lag_expected = np.where(
                future_is_new_rule,
                data.expected_current[selected_cells],
                data.expected_old[selected_cells],
            )
        else:
            lag_expected[:] = data.expected_current[selected_cells]
        metrics, _, _ = _aggregate_metrics(
            cell_win,
            data.cell_strategy[selected_cells],
            lag_expected,
            strategy_count,
        )
        result.append(
            {
                "lag": lag,
                "cells": len(selected_cells),
                "mean_gain_pp": float(metrics[1]),
                "positive_share": float(metrics[0]),
            }
        )
    return result


def analyze(
    database: Path,
    lottery: str,
    simulations: int,
    seed: int,
    exact_cache: Path | None = None,
    draw_database: Path | None = None,
) -> dict[str, Any]:
    if simulations < 1:
        raise ValueError("simulations must be positive")
    if exact_cache is not None:
        configure_exact_expectation_cache(exact_cache)
    started = time.perf_counter()
    data = load_data(database, lottery, draw_database)
    expected = (
        np.where(
            np.asarray(data.draw_ids, dtype=np.int64)[data.cell_draw] < BIG_LOTTO_NEW_RULE_START,
            data.expected_old,
            data.expected_current,
        )
        if lottery == "BIG_LOTTO"
        else data.expected_current
    )
    observed_metrics, gains, z_values = _aggregate_metrics(
        data.cell_successes, data.cell_strategy, expected, len(data.strategy_ids)
    )
    random_null = _simulate_null(data, simulations, seed, shuffled_real=False)
    permuted_null = _simulate_null(data, simulations, seed + 1, shuffled_real=True)
    strategies: list[dict[str, Any]] = []
    periods = np.bincount(data.cell_strategy, minlength=len(data.strategy_ids)).astype(np.int64)
    wins = np.bincount(
        data.cell_strategy,
        weights=data.cell_successes.astype(np.float64),
        minlength=len(data.strategy_ids),
    ).astype(np.int64)
    expectations = np.bincount(
        data.cell_strategy, weights=expected, minlength=len(data.strategy_ids)
    )
    residual = np.full((len(data.strategy_ids), len(data.draw_ids)), np.nan, dtype=np.float64)
    residual[data.cell_strategy, data.cell_draw] = data.cell_successes.astype(np.float64) - expected
    official_differences: list[float] = []
    sample_indices = np.linspace(
        0, len(data.strategy_ids) - 1, min(20, len(data.strategy_ids)), dtype=int
    )
    for index, strategy in enumerate(data.strategy_ids):
        strategy_gain = float(gains[index])
        strategies.append(
            {
                "strategy_id": strategy,
                "strategy_version": data.strategy_versions[index],
                "execution_version": data.execution_versions[index],
                "dataset_identity": data.dataset_identities[index],
                "periods": int(periods[index]),
                "successes": int(wins[index]),
                "missing_cells": int(data.cell_missing_counts[index]),
                "tickets": int(data.ticket_count_by_strategy[index]),
                "mean_exact_expectation": float(expectations[index] / periods[index]),
                "success_rate": float(wins[index] / periods[index]),
                "predictive_gain": strategy_gain,
                "predictive_gain_pp": strategy_gain * 100.0,
                "z": float(z_values[index]),
            }
        )
    for index in sample_indices:
        mask = data.cell_strategy == index
        strategy_periods = [
            RankingPeriod(
                target_draw_id=str(data.draw_ids[int(draw)]),
                target_draw_date=str(data.draw_ids[int(draw)]),
                status="EVALUATED",
                success=bool(success),
                ticket_count=int(data.cell_ticket_counts[mask][0]),
                exact_expectation=Fraction(str(float(probability))),
            )
            for draw, success, probability in zip(
                data.cell_draw[mask], data.cell_successes[mask], expected[mask], strict=True
            )
        ]
        official = summarize_periods(lottery, strategy_periods, "FULL")
        official_gain = official["predictive_gain"]
        if not isinstance(official_gain, Fraction):
            raise ValueError("official ranking omitted predictive_gain for a complete strategy")
        official_differences.append(abs(float(official_gain) - float(gains[index])))
    effective_count, min_overlap, max_overlap = _effective_independent_count(residual)

    def null_summary(values: NDArray[np.float64]) -> dict[str, Any]:
        summaries: dict[str, Any] = {}
        for metric_index, name in enumerate(METRIC_NAMES):
            distribution = values[:, metric_index]
            summaries[name] = {
                "mean": float(np.mean(distribution)),
                "p05": float(np.quantile(distribution, 0.05)),
                "p95": float(np.quantile(distribution, 0.95)),
                "p_ge_observed": empirical_upper_tail_pvalue(
                    distribution, float(observed_metrics[metric_index])
                ),
                "distribution": distribution.tolist(),
            }
        return summaries

    _label, selection_end, _pool, _draw_size = LOTTERIES[lottery]
    return {
        "schema_version": 1,
        "lottery": lottery,
        "selection_end": selection_end,
        "selection_period_start": min(data.draw_ids[int(index)] for index in data.cell_draw),
        "selection_period_end": max(data.draw_ids[int(index)] for index in data.cell_draw),
        "strategy_count": len(data.strategy_ids),
        "effective_independent_strategies": effective_count,
        "pairwise_overlap_min": min_overlap,
        "pairwise_overlap_max": max_overlap,
        "evaluated_cells": len(data.cell_strategy),
        "tickets": len(data.ticket_masks),
        "missing_cells": int(data.cell_missing_counts.sum()),
        "cutoff_violations": int(data.cutoff_violations),
        "missing_cutoffs": int(data.missing_cutoffs),
        "hit_recalculation_mismatches": int(data.hit_mismatches),
        "ambiguous_execution_groups_excluded": data.ambiguous_execution_groups,
        "fixed_layout_references_excluded": data.fixed_layout_strategies,
        "selected_period_count_groups": data.dataset_period_counts,
        "strategies": strategies,
        "observed": {
            name: float(observed_metrics[index]) for index, name in enumerate(METRIC_NAMES)
        },
        "random_draws": null_summary(random_null),
        "permuted_real_draws": null_summary(permuted_null),
        "lag_curve": lag_curve(data),
        "official_predictive_gain_sample_count": len(official_differences),
        "official_predictive_gain_max_abs_diff": max(official_differences, default=0.0),
        "simulations": simulations,
        "seed": seed,
        "elapsed_seconds": time.perf_counter() - started,
    }


def render_summary(result: dict[str, Any]) -> str:
    label, _end, _pool, _draw_size = LOTTERIES[result["lottery"]]
    observed = result["observed"]
    random = result["random_draws"]
    shuffled = result["permuted_real_draws"]

    def format_value(name: str, value: float) -> str:
        if name in ("positive_share", "share_z_over_1_645"):
            return f"{value:.1%}"
        if name == "mean_gain_pp":
            return f"{value:+.3f}"
        return f"{value:.3f}"

    def format_range(name: str, metric: dict[str, Any]) -> str:
        return (
            f"{format_value(name, float(metric['mean']))}（"
            f"{format_value(name, float(metric['p05']))}–"
            f"{format_value(name, float(metric['p95']))}）"
        )

    lines = [
        f"# {label} 預測增益安慰劑分析",
        "",
        (
            f"挑選期上限 `{result['selection_end']}`；"
            f"實際資料範圍 `{result['selection_period_start']}–"
            f"{result['selection_period_end']}`。"
        ),
        (
            f"{result['strategy_count']} 個策略、{result['evaluated_cells']:,} 個完整期別策略格、"
            f"{result['tickets']:,} 注；缺漏 {result['missing_cells']:,} 格。"
        ),
        (
            f"等效獨立策略數 {result['effective_independent_strategies']:.2f}；"
            f"命中重算不符 {result['hit_recalculation_mismatches']}；"
            f"截止期違規 {result['cutoff_violations']}（缺少截止值 {result['missing_cutoffs']}）。"
        ),
        "",
        "| 指標 | 觀測 | 隨機開獎平均（5%–95%） | p | 打亂真實開獎平均（5%–95%） | p |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for name in METRIC_NAMES:
        random_metric = random[name]
        shuffled_metric = shuffled[name]
        observed_text = format_value(name, float(observed[name]))
        random_text = format_range(name, random_metric)
        shuffled_text = format_range(name, shuffled_metric)
        lines.append(
            f"| {METRIC_LABELS[name]} | {observed_text} | {random_text} "
            f"| {random_metric['p_ge_observed']:.4f} | {shuffled_text} "
            f"| {shuffled_metric['p_ge_observed']:.4f} |"
        )
    fixed = result["fixed_layout_references_excluded"]
    lag_rows = result["lag_curve"]
    lag_first = "、".join(f"+{row['lag']}:{row['mean_gain_pp']:+.2f}" for row in lag_rows[:16])
    lag_second = "、".join(f"+{row['lag']}:{row['mean_gain_pp']:+.2f}" for row in lag_rows[16:])
    lines.extend(
        [
            "",
            f"排除固定排法參考 {len(fixed)} 組。",
            (
                "正式排行 predictive_gain 抽查 "
                f"{result['official_predictive_gain_sample_count']} 組，"
                f"最大絕對差 {result['official_predictive_gain_max_abs_diff']:.3g}。"
            ),
            "",
            "錯開曲線：各期數對應平均增益（百分點），依預測票往後對照真實開獎：",
            f"+0–+15：{lag_first}。",
            f"+16–+30：{lag_second}。",
            "",
        ]
    )
    if result["lottery"] == "BIG_LOTTO":
        period_groups = result["selected_period_count_groups"]
        period_text = "、".join(
            f"{int(period_count):,} 期 {strategy_count} 組"
            for period_count, strategy_count in sorted(
                period_groups.items(), key=lambda item: int(item[0]), reverse=True
            )
        )
        lines.append(f"大樂透評估期數分布（含 2,093/750 期欄）：{period_text}。")
        lines.append("")
    if result["hit_recalculation_mismatches"] or result["cutoff_violations"]:
        classification = "偏差"
        reason = "命中或截止期核對出現不符"
    else:
        observed_gain = float(observed["mean_gain_pp"])
        inside_random = (
            float(random["mean_gain_pp"]["p05"])
            <= observed_gain
            <= float(random["mean_gain_pp"]["p95"])
        )
        inside_shuffled = (
            float(shuffled["mean_gain_pp"]["p05"])
            <= observed_gain
            <= float(shuffled["mean_gain_pp"]["p95"])
        )
        if inside_random and inside_shuffled:
            classification = "運氣可解釋"
            reason = "平均增益落在兩種安慰劑的中央 90% 範圍"
        else:
            classification = "不尋常但未證實"
            reason = "平均增益至少超出一種安慰劑的中央 90% 範圍；這不是有效性證明"
    lines.append(
        f"**判讀：{classification}。** {reason}。"
        "所有結果僅描述回放與安慰劑分布，不改排行，也不宣稱策略有效。"
    )
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--database", required=True, type=Path, help="read-only replay database clone"
    )
    parser.add_argument("--lottery", required=True, choices=tuple(LOTTERIES))
    parser.add_argument("--simulations", required=True, type=int)
    parser.add_argument("--seed", required=True, type=int)
    parser.add_argument("--json-output", required=True, type=Path)
    parser.add_argument("--summary-output", required=True, type=Path)
    parser.add_argument(
        "--exact-cache", type=Path, help="optional read-only exact expectation cache clone"
    )
    parser.add_argument(
        "--draw-database", type=Path, help="optional read-only LottoLab draw database clone"
    )
    args = parser.parse_args(argv)
    result = analyze(
        args.database,
        args.lottery,
        args.simulations,
        args.seed,
        args.exact_cache,
        args.draw_database,
    )
    json_value = json.loads(json.dumps(result, allow_nan=False))
    args.json_output.parent.mkdir(parents=True, exist_ok=True)
    args.summary_output.parent.mkdir(parents=True, exist_ok=True)
    args.json_output.write_text(
        json.dumps(json_value, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )
    args.summary_output.write_text(render_summary(json_value), encoding="utf-8")
    print(
        json.dumps(
            {
                "lottery": args.lottery,
                "strategies": result["strategy_count"],
                "cells": result["evaluated_cells"],
                "mean_gain_pp": result["observed"]["mean_gain_pp"],
                "simulations": result["simulations"],
                "elapsed_seconds": result["elapsed_seconds"],
                "json_output": str(args.json_output),
                "summary_output": str(args.summary_output),
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
