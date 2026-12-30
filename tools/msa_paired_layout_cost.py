#!/usr/bin/env python3
"""Compare registered same-cost Big Lotto parent and layout portfolios."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
import tempfile
from collections import Counter
from collections.abc import Generator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import date
from fractions import Fraction
from pathlib import Path
from typing import cast

from lottolab.application.biglotto_best_layout import validate_big_lotto_tickets
from lottolab.application.biglotto_layout_catalog import (
    OFFICIAL_ANY_PRIZE,
    exact_win_probability,
)
from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound
from lottolab.application.layout_paired_backtest import (
    PairedPeriod,
    mcnemar_exact_p_value,
    portfolio_wins,
)
from lottolab.application.replay_official_ranking import (
    portfolio_geometry_key,
    portfolio_geometry_key_json,
    representative_tickets_from_geometry_key,
)
from lottolab.domain.draws import LotteryType
from lottolab.infrastructure.official_draw_sync import OfficialDraw, validate_draw
from lottolab.research.b649_official_any_prize_exact import independent_random_official_any_prize

MAIN = Path("/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis")
LOTTERY = LotteryType.BIG_LOTTO.value
PAIRS = (
    (
        "anti_consensus_k6",
        "legacy_biglotto__anti_consensus_strategy__a454ddd26cef__source_parity_v1",
        "v1.0",
        "legacy_biglotto__anti_consensus_strategy__a454ddd26cef__source_parity_v1_layout",
        "v1.0+layout_v1",
        6,
    ),
    (
        "apriori_k13",
        "legacy_biglotto__backtest_apriori__2abb53765703__source_parity_v1",
        "v1.0",
        "legacy_biglotto__backtest_apriori__2abb53765703__source_parity_v1_layout",
        "v1.0+layout_v1",
        13,
    ),
)
_DRAW_ID = re.compile(r"^[0-9]{8,9}$")


class InputError(ValueError):
    """The stage does not provide a complete, comparable cohort."""


def _strict_int_tuple(value: object, label: str) -> tuple[int, ...]:
    if not isinstance(value, list):
        raise InputError(f"{label} must be a JSON list")
    values = cast(list[object], value)
    if any(type(item) is not int for item in values):
        raise InputError(f"{label} must contain only integers")
    return tuple(cast(int, item) for item in values)


@dataclass(frozen=True, slots=True)
class Side:
    run_id: str
    dataset_identity: str
    execution_version: str
    periods: dict[str, PairedPeriod]
    statuses: Counter[str]
    draw_dates: dict[str, str]


def _json_hash(value: object) -> str:
    round_tripped = json.loads(json.dumps(value, ensure_ascii=False))
    encoded = json.dumps(
        round_tripped, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def _safe_scratch_output(path: Path) -> Path:
    requested = path.expanduser().absolute()
    scratch = (MAIN / ".task-data" / "_scratch").resolve(strict=True)
    if not requested.is_relative_to(scratch) or any(
        part.is_symlink() for part in (requested, *requested.parents)
    ):
        raise InputError("output must be in a non-symlink project _scratch path")
    resolved = requested.resolve(strict=False)
    if not resolved.is_relative_to(scratch):
        raise InputError("output must remain in project _scratch")
    return resolved


def _write_json_atomic(path: Path, value: object) -> None:
    output = _safe_scratch_output(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    temp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=output.parent, prefix=f".{output.name}.", delete=False
        ) as stream:
            temp_name = stream.name
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, output)
    finally:
        if temp_name is not None:
            with suppress(FileNotFoundError):
                Path(temp_name).unlink()


def compare_portfolios(
    left: dict[str, PairedPeriod],
    right: dict[str, PairedPeriod],
    *,
    expected_ticket_count: int,
    exact_probabilities: dict[str, Fraction] | None = None,
) -> dict[str, object]:
    """Score identical target periods and expose exclusions and paired outcomes."""
    if expected_ticket_count < 1:
        raise ValueError("expected_ticket_count must be positive")
    common = sorted(set(left) & set(right), key=int)
    if not common:
        raise ValueError("no common periods")
    all_left = set(left)
    all_right = set(right)
    both = left_only = right_only = neither = 0
    left_expected = right_expected = 0.0
    for draw_id in common:
        first = left[draw_id]
        second = right[draw_id]
        if first.target_draw_id != second.target_draw_id:
            raise ValueError("period key mismatch")
        if (
            first.winning_main != second.winning_main
            or first.winning_special != second.winning_special
        ):
            raise ValueError(f"paired targets disagree for draw {draw_id}")
        if (
            len(first.tickets) != expected_ticket_count
            or len(second.tickets) != expected_ticket_count
        ):
            raise ValueError(f"paired ticket count mismatch for draw {draw_id}")
        first_win = portfolio_wins(
            first.tickets, first.winning_main, first.winning_special, OFFICIAL_ANY_PRIZE
        )
        second_win = portfolio_wins(
            second.tickets, second.winning_main, second.winning_special, OFFICIAL_ANY_PRIZE
        )
        if first_win and second_win:
            both += 1
        elif first_win:
            left_only += 1
        elif second_win:
            right_only += 1
        else:
            neither += 1
        left_expected += float(_exact_probability(first.tickets, exact_probabilities))
        right_expected += float(_exact_probability(second.tickets, exact_probabilities))
    periods = len(common)
    left_won = both + left_only
    right_won = both + right_only
    left_expected_rate = left_expected / periods
    right_expected_rate = right_expected / periods
    random_rate = float(independent_random_official_any_prize(expected_ticket_count))
    return {
        "ticket_count": expected_ticket_count,
        "periods": periods,
        "left_periods": len(all_left),
        "right_periods": len(all_right),
        "left_only_periods": len(all_left - all_right),
        "right_only_periods": len(all_right - all_left),
        "common_target_draw_ids_sha256": _json_hash(common),
        "paired_outcomes": {
            "both_won": both,
            "left_only_won": left_only,
            "right_only_won": right_only,
            "neither_won": neither,
            "check_sum": both + left_only + right_only + neither,
        },
        "left": {
            "successes": left_won,
            "rate_percent": 100 * left_won / periods,
            "exact_expected_rate_percent": 100 * left_expected_rate,
            "structure_gain_percentage_points": 100 * (left_expected_rate - random_rate),
            "prediction_gain_percentage_points": 100 * (left_won / periods - left_expected_rate),
        },
        "right": {
            "successes": right_won,
            "rate_percent": 100 * right_won / periods,
            "exact_expected_rate_percent": 100 * right_expected_rate,
            "structure_gain_percentage_points": 100 * (right_expected_rate - random_rate),
            "prediction_gain_percentage_points": 100 * (right_won / periods - right_expected_rate),
        },
        "random_baseline_percent": 100 * random_rate,
        "observed_difference_percentage_points": 100 * (right_won - left_won) / periods,
        "mcnemar_two_sided_p": mcnemar_exact_p_value(left_only, right_only),
    }


def _exact_probability(
    tickets: tuple[tuple[int, ...], ...], exact_probabilities: dict[str, Fraction] | None
) -> Fraction:
    if exact_probabilities is None:
        return exact_win_probability(tickets, OFFICIAL_ANY_PRIZE)
    key = portfolio_geometry_key_json(portfolio_geometry_key(tickets))
    try:
        return exact_probabilities[key]
    except KeyError as exc:
        raise InputError(f"exact cache lacks portfolio geometry {key}") from exc


def _safe_scratch_file(path: Path) -> Path:
    resolved = path.expanduser().resolve(strict=True)
    scratch = (MAIN / ".task-data" / "_scratch").resolve(strict=True)
    if not resolved.is_relative_to(scratch) or not resolved.is_file():
        raise InputError("database must be a regular file under project _scratch")
    if (
        any(part.casefold() == "lotterynew" for part in resolved.parts)
        or "b649" in str(resolved).casefold()
    ):
        raise InputError("database path is protected")
    original = path.expanduser()
    if any(part.is_symlink() for part in (original, *original.parents)):
        raise InputError("database path must not contain symlinks")
    return resolved


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


@contextmanager
def _shared_writer_lock(database: Path) -> Generator[None]:
    lock_path = Path(f"{database}.writer.lock")
    try:
        metadata = lock_path.lstat()
    except FileNotFoundError as exc:
        raise InputError("adjacent writer lock is missing") from exc
    if not stat.S_ISREG(metadata.st_mode):
        raise InputError("adjacent writer lock is not a regular file")
    descriptor = lock_path.open("rb")
    try:
        if (lock_path.stat().st_dev, lock_path.stat().st_ino) != (metadata.st_dev, metadata.st_ino):
            raise InputError("adjacent writer lock changed while opening")
        try:
            fcntl.flock(descriptor.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError as exc:
            raise InputError("stage writer lock is held") from exc
        yield
    finally:
        descriptor.close()


def _choose_run(
    connection: sqlite3.Connection,
    end_id: int,
    run_id: str | None,
    identities: tuple[tuple[str, str], tuple[str, str]],
) -> str:
    placeholders = ",".join("(?,?)" for _ in identities)
    rows = connection.execute(
        "SELECT rc.run_id,c.strategy_id,c.strategy_version "
        "FROM replay_backfill_cells c "
        "JOIN replay_backfill_run_cells rc ON rc.cell_identity=c.cell_identity "
        "WHERE c.lottery_type=? AND (c.strategy_id,c.strategy_version) IN (" + placeholders + ") "
        "AND c.target_draw_id<>'' AND c.target_draw_id NOT GLOB '*[^0-9]*' "
        "AND CAST(c.target_draw_id AS INTEGER)<=? "
        "GROUP BY rc.run_id,c.strategy_id,c.strategy_version",
        (LOTTERY, *(value for item in identities for value in item), end_id),
    ).fetchall()
    keys_by_run: dict[str, set[tuple[str, str]]] = {}
    for raw_run, raw_id, raw_version in rows:
        keys_by_run.setdefault(str(raw_run), set()).add((str(raw_id), str(raw_version)))
    required = set(identities)
    candidates = sorted(run for run, keys in keys_by_run.items() if required <= keys)
    if run_id is not None:
        if run_id not in candidates:
            raise InputError("requested run does not contain all four registered identities")
        return run_id
    if len(candidates) != 1:
        raise InputError(
            f"expected one run containing all four identities, found {len(candidates)}"
        )
    return candidates[0]


def _read_side(
    connection: sqlite3.Connection,
    *,
    run_id: str,
    strategy_id: str,
    strategy_version: str,
    end_id: int,
) -> Side:
    query_end_id = draw_upper_bound(LOTTERY, DrawReadMode.EXPERIMENT)
    if query_end_id is None or query_end_id != end_id:
        raise InputError("experiment cutoff changed before reading paired targets")
    rows = connection.execute(
        "SELECT c.cell_identity,c.target_draw_id,c.target_draw_date,c.execution_status,"
        "c.dataset_identity,c.execution_version,t.actual_main_numbers_json,"
        "t.actual_special_numbers_json "
        "FROM replay_backfill_cells c "
        "JOIN replay_backfill_run_cells rc ON rc.cell_identity=c.cell_identity "
        "LEFT JOIN replay_backfill_targets t ON t.run_id=rc.run_id "
        "AND t.target_draw_id=c.target_draw_id AND t.lottery_type=c.lottery_type "
        "AND t.target_draw_id<>'' AND t.target_draw_id NOT GLOB '*[^0-9]*' "
        "AND CAST(t.target_draw_id AS INTEGER)<=? "
        "WHERE rc.run_id=? AND c.lottery_type=? AND c.strategy_id=? "
        "AND c.strategy_version=? AND c.target_draw_id<>'' "
        "AND c.target_draw_id NOT GLOB '*[^0-9]*' "
        "AND CAST(c.target_draw_id AS INTEGER)<=? "
        "ORDER BY CAST(c.target_draw_id AS INTEGER)",
        (query_end_id, run_id, LOTTERY, strategy_id, strategy_version, query_end_id),
    ).fetchall()
    periods: dict[str, PairedPeriod] = {}
    seen_draw_ids: set[str] = set()
    statuses: Counter[str] = Counter()
    draw_dates: dict[str, str] = {}
    dataset_values: set[str] = set()
    execution_values: set[str] = set()
    for raw in rows:
        (
            cell_id,
            raw_draw,
            raw_draw_date,
            raw_status,
            raw_dataset,
            raw_execution,
            main_raw,
            special_raw,
        ) = raw
        draw_id = str(raw_draw)
        if not _DRAW_ID.fullmatch(draw_id) or int(draw_id) > end_id:
            raise InputError("query returned a draw outside the guarded selection window")
        if draw_id in seen_draw_ids:
            raise InputError(f"duplicate identity and draw in selected run: {draw_id}")
        seen_draw_ids.add(draw_id)
        draw_dates[draw_id] = str(raw_draw_date)
        status = str(raw_status)
        statuses[status] += 1
        dataset_values.add(str(raw_dataset))
        execution_values.add(str(raw_execution))
        if status != "COMPLETE":
            continue
        if main_raw is None or special_raw is None:
            raise InputError(f"COMPLETE cell lacks its same-run draw target at {draw_id}")
        raw_tickets = cast(
            list[tuple[str]],
            connection.execute(
                "SELECT main_numbers_json FROM replay_backfill_tickets "
                "WHERE cell_identity=? ORDER BY ticket_position",
                (cell_id,),
            ).fetchall(),
        )
        try:
            tickets = validate_big_lotto_tickets(
                tuple(tuple(json.loads(str(row[0]))) for row in raw_tickets)
            )
            winning_main_raw = _strict_int_tuple(json.loads(str(main_raw)), "main numbers")
            special = _strict_int_tuple(json.loads(str(special_raw)), "special numbers")
            winning_main = validate_big_lotto_tickets((winning_main_raw,))[0]
            official_draw = OfficialDraw(
                LotteryType.BIG_LOTTO,
                draw_id,
                date.fromisoformat(draw_dates[draw_id]),
                winning_main,
                special,
            )
            validate_draw(official_draw)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise InputError(f"invalid ticket or target at draw {draw_id}") from exc
        periods[draw_id] = PairedPeriod(draw_id, tickets, winning_main, special[0])
    if len(dataset_values) > 1 or len(execution_values) > 1:
        raise InputError("strategy rows mix dataset or execution identities")
    return Side(
        run_id,
        next(iter(dataset_values), ""),
        next(iter(execution_values), ""),
        periods,
        statuses,
        draw_dates,
    )


def analyze_database(
    database: Path,
    *,
    run_id: str | None = None,
    pair_name: str | None = None,
    exact_cache_paths: tuple[Path, ...] = (),
) -> dict[str, object]:
    safe_database = _safe_scratch_file(database)
    selection_end = draw_upper_bound(LOTTERY, DrawReadMode.EXPERIMENT)
    if selection_end is None:
        raise InputError("Big Lotto experiment cutoff is unavailable")
    before_stat = safe_database.stat()
    before_identity = (
        before_stat.st_dev,
        before_stat.st_ino,
        before_stat.st_size,
        before_stat.st_mtime_ns,
    )
    with _shared_writer_lock(safe_database):
        before_sha = _hash_file(safe_database)
        uri = safe_database.as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True)
        try:
            connection.execute("PRAGMA query_only=ON")
            connection.execute("BEGIN")
            comparisons: list[dict[str, object]] = []
            run_ids: dict[str, str] = {}
            selected_pairs = tuple(
                pair for pair in PAIRS if pair_name is None or pair[0] == pair_name
            )
            if not selected_pairs:
                raise InputError(f"unknown pair: {pair_name}")
            for (
                name,
                left_id,
                left_version,
                right_id,
                right_version,
                expected_count,
            ) in selected_pairs:
                chosen_run = _choose_run(
                    connection,
                    selection_end,
                    run_id,
                    ((left_id, left_version), (right_id, right_version)),
                )
                run_ids[name] = chosen_run
                left = _read_side(
                    connection,
                    run_id=chosen_run,
                    strategy_id=left_id,
                    strategy_version=left_version,
                    end_id=selection_end,
                )
                right = _read_side(
                    connection,
                    run_id=chosen_run,
                    strategy_id=right_id,
                    strategy_version=right_version,
                    end_id=selection_end,
                )
                if (
                    left.dataset_identity != right.dataset_identity
                    or left.execution_version != right.execution_version
                ):
                    raise InputError(f"{name} sides do not use one dataset and execution version")
                if any(
                    left.draw_dates[draw] != right.draw_dates[draw]
                    for draw in set(left.periods) & set(right.periods)
                ):
                    raise InputError(f"{name} sides disagree on a target date")
                left_wrong = {
                    draw: len(period.tickets)
                    for draw, period in left.periods.items()
                    if len(period.tickets) != expected_count
                }
                right_wrong = {
                    draw: len(period.tickets)
                    for draw, period in right.periods.items()
                    if len(period.tickets) != expected_count
                }
                if left_wrong or right_wrong:
                    raise InputError(
                        f"{name} ticket count mismatch: {len(left_wrong)} left, "
                        f"{len(right_wrong)} right"
                    )
                exact_probabilities = _load_exact_cache(
                    exact_cache_paths,
                    pair_name=name,
                    run_id=chosen_run,
                    source_sha256=before_sha,
                    selection_end_draw_id=str(selection_end),
                )
                if exact_probabilities is not None:
                    required_geometry_keys = {
                        portfolio_geometry_key_json(portfolio_geometry_key(period.tickets))
                        for side in (left, right)
                        for period in side.periods.values()
                    }
                    cached_geometry_keys = set(exact_probabilities)
                    missing_geometry_count = len(required_geometry_keys - cached_geometry_keys)
                    extra_geometry_count = len(cached_geometry_keys - required_geometry_keys)
                    if missing_geometry_count or extra_geometry_count:
                        raise InputError(
                            "exact geometry cache coverage does not match the selected portfolios: "
                            f"missing={missing_geometry_count} extra={extra_geometry_count}"
                        )
                row = compare_portfolios(
                    left.periods,
                    right.periods,
                    expected_ticket_count=expected_count,
                    exact_probabilities=exact_probabilities,
                )
                row.update(
                    {
                        "pair_id": name,
                        "exact_geometry_cache_count": (
                            0 if exact_probabilities is None else len(exact_probabilities)
                        ),
                        "left_identity": {"strategy_id": left_id, "strategy_version": left_version},
                        "right_identity": {
                            "strategy_id": right_id,
                            "strategy_version": right_version,
                        },
                        "run_id": chosen_run,
                        "dataset_identity": left.dataset_identity,
                        "execution_version": left.execution_version,
                        "left_status_counts": dict(sorted(left.statuses.items())),
                        "right_status_counts": dict(sorted(right.statuses.items())),
                        "left_evaluated_draws_sha256": _json_hash(sorted(left.periods, key=int)),
                        "right_evaluated_draws_sha256": _json_hash(sorted(right.periods, key=int)),
                    }
                )
                comparisons.append(row)
        finally:
            connection.close()
        after_stat = safe_database.stat()
        after_identity = (
            after_stat.st_dev,
            after_stat.st_ino,
            after_stat.st_size,
            after_stat.st_mtime_ns,
        )
        after_sha = _hash_file(safe_database)
        if before_identity != after_identity or before_sha != after_sha:
            raise InputError("stage database changed during read-only comparison")
    return {
        "lottery_type": LOTTERY,
        "selection_end_draw_id": str(selection_end),
        "definition": OFFICIAL_ANY_PRIZE,
        "run_ids": run_ids,
        "source_path": str(safe_database),
        "source_stat": {
            "device": after_stat.st_dev,
            "inode": after_stat.st_ino,
            "size": after_stat.st_size,
            "mtime_ns": after_stat.st_mtime_ns,
        },
        "source_sha256_before": before_sha,
        "source_sha256_after": after_sha,
        "comparisons": comparisons,
    }


def profile_database(
    database: Path, *, run_id: str | None = None, pair_name: str | None = None
) -> dict[str, object]:
    """Count exact portfolio geometries without evaluating their probabilities."""
    safe_database = _safe_scratch_file(database)
    selection_end = draw_upper_bound(LOTTERY, DrawReadMode.EXPERIMENT)
    if selection_end is None:
        raise InputError("Big Lotto experiment cutoff is unavailable")
    before_stat = safe_database.stat()
    before_identity = (
        before_stat.st_dev,
        before_stat.st_ino,
        before_stat.st_size,
        before_stat.st_mtime_ns,
    )
    with _shared_writer_lock(safe_database):
        before_sha = _hash_file(safe_database)
        connection = sqlite3.connect(safe_database.as_uri() + "?mode=ro", uri=True)
        try:
            connection.execute("PRAGMA query_only=ON")
            connection.execute("BEGIN")
            pairs = tuple(pair for pair in PAIRS if pair_name is None or pair[0] == pair_name)
            if not pairs:
                raise InputError(f"unknown pair: {pair_name}")
            reports: list[dict[str, object]] = []
            run_ids: dict[str, str] = {}
            for name, left_id, left_version, right_id, right_version, expected_count in pairs:
                chosen_run = _choose_run(
                    connection,
                    selection_end,
                    run_id,
                    ((left_id, left_version), (right_id, right_version)),
                )
                run_ids[name] = chosen_run
                left = _read_side(
                    connection,
                    run_id=chosen_run,
                    strategy_id=left_id,
                    strategy_version=left_version,
                    end_id=selection_end,
                )
                right = _read_side(
                    connection,
                    run_id=chosen_run,
                    strategy_id=right_id,
                    strategy_version=right_version,
                    end_id=selection_end,
                )
                if len(left.periods) != len(right.periods) or set(left.periods) != set(
                    right.periods
                ):
                    raise InputError(f"{name} does not have the same COMPLETE target periods")
                if any(
                    len(period.tickets) != expected_count
                    for period in (*left.periods.values(), *right.periods.values())
                ):
                    raise InputError(f"{name} has an unexpected ticket count")

                def profile(side: Side) -> dict[str, object]:
                    frequency = Counter(
                        portfolio_geometry_key(period.tickets) for period in side.periods.values()
                    )
                    return {
                        "complete_periods": len(side.periods),
                        "unique_geometries": len(frequency),
                        "largest_geometry_frequency": max(frequency.values(), default=0),
                        "geometry_frequency_sha256": _json_hash(
                            sorted((key, value) for key, value in frequency.items())
                        ),
                        "geometry_frequency": [
                            {
                                "geometry_key_json": portfolio_geometry_key_json(key),
                                "geometry_key": key,
                                "periods": count,
                            }
                            for key, count in sorted(frequency.items())
                        ],
                        "status_counts": dict(sorted(side.statuses.items())),
                    }

                reports.append(
                    {
                        "pair_id": name,
                        "ticket_count": expected_count,
                        "run_id": chosen_run,
                        "left": profile(left),
                        "right": profile(right),
                    }
                )
        finally:
            connection.close()
        after_stat = safe_database.stat()
        after_identity = (
            after_stat.st_dev,
            after_stat.st_ino,
            after_stat.st_size,
            after_stat.st_mtime_ns,
        )
        after_sha = _hash_file(safe_database)
        if before_identity != after_identity or before_sha != after_sha:
            raise InputError("stage database changed during read-only geometry profile")
    return {
        "lottery_type": LOTTERY,
        "selection_end_draw_id": str(selection_end),
        "source_path": str(safe_database),
        "source_sha256_before": before_sha,
        "source_sha256_after": after_sha,
        "run_ids": run_ids,
        "profiles": reports,
    }


def _decode_geometry_key(value: object) -> tuple[tuple[int, int], ...]:
    if not isinstance(value, (list, tuple)):
        raise InputError("geometry key must be a JSON list")
    pairs: list[tuple[int, int]] = []
    values = cast(list[object] | tuple[object, ...], value)
    for raw_pair in values:
        if not isinstance(raw_pair, (list, tuple)):
            raise InputError("geometry key entry must be an integer pair")
        pair = cast(list[object] | tuple[object, ...], raw_pair)
        if len(pair) != 2:
            raise InputError("geometry key entry must be an integer pair")
        if type(pair[0]) is not int or type(pair[1]) is not int:
            raise InputError("geometry key entry must be an integer pair")
        pairs.append((pair[0], pair[1]))
    return tuple(pairs)


def build_exact_cache(
    database: Path, *, pair_name: str, output: Path, run_id: str | None = None
) -> dict[str, object]:
    """Checkpoint official exact probabilities, one portfolio geometry at a time."""
    profile = profile_database(database, run_id=run_id, pair_name=pair_name)
    reports = cast(list[dict[str, object]], profile["profiles"])
    if len(reports) != 1 or reports[0]["pair_id"] != pair_name:
        raise InputError("geometry profile does not match the requested pair")
    report = reports[0]
    ticket_count = cast(int, report["ticket_count"])
    geometry_keys: dict[str, tuple[tuple[int, int], ...]] = {}
    for side_name in ("left", "right"):
        side = cast(dict[str, object], report[side_name])
        entries = cast(list[dict[str, object]], side["geometry_frequency"])
        for entry in entries:
            key_json = cast(str, entry["geometry_key_json"])
            geometry_key = _decode_geometry_key(entry["geometry_key"])
            if key_json != portfolio_geometry_key_json(geometry_key):
                raise InputError("geometry profile key encoding does not match its key")
            geometry_keys[key_json] = geometry_key

    output_path = _safe_scratch_output(output)
    expected_metadata = {
        "schema_version": 1,
        "lottery_type": LOTTERY,
        "selection_end_draw_id": profile["selection_end_draw_id"],
        "source_sha256": profile["source_sha256_after"],
        "definition": OFFICIAL_ANY_PRIZE,
        "pair_id": pair_name,
        "run_id": report["run_id"],
        "ticket_count": ticket_count,
        "geometry_key_count": len(geometry_keys),
    }
    probabilities: dict[str, Fraction] = {}
    if output_path.exists():
        saved_raw: object = json.loads(output_path.read_text(encoding="utf-8"))
        if not isinstance(saved_raw, dict):
            raise InputError("exact cache checkpoint must be a JSON object")
        saved = cast(dict[str, object], saved_raw)
        if any(saved.get(key) != value for key, value in expected_metadata.items()):
            raise InputError("exact cache checkpoint metadata does not match current source")
        items = saved.get("items")
        if not isinstance(items, list):
            raise InputError("exact cache checkpoint items must be a JSON list")
        for raw_item in cast(list[object], items):
            if not isinstance(raw_item, dict):
                raise InputError("exact cache item must be a JSON object")
            item = cast(dict[str, object], raw_item)
            key_json = item.get("geometry_key_json")
            numerator = item.get("numerator")
            denominator = item.get("denominator")
            if (
                not isinstance(key_json, str)
                or key_json not in geometry_keys
                or type(numerator) is not int
                or type(denominator) is not int
                or denominator <= 0
            ):
                raise InputError("exact cache checkpoint contains an invalid item")
            if key_json in probabilities:
                raise InputError("exact cache checkpoint contains a duplicate geometry")
            probability = Fraction(numerator, denominator)
            if probability < 0 or probability > 1:
                raise InputError("exact cache checkpoint probability is outside 0..1")
            probabilities[key_json] = probability

    def save_checkpoint(complete: bool) -> None:
        items = [
            {
                "geometry_key_json": key_json,
                "numerator": probability.numerator,
                "denominator": probability.denominator,
            }
            for key_json, probability in sorted(probabilities.items())
        ]
        _write_json_atomic(
            output_path,
            {
                **expected_metadata,
                "completed_geometry_count": len(probabilities),
                "complete": complete,
                "items": items,
            },
        )

    save_checkpoint(complete=False)
    ordered_keys = sorted(geometry_keys)
    for index, key_json in enumerate(ordered_keys, start=1):
        if key_json in probabilities:
            continue
        tickets = representative_tickets_from_geometry_key(geometry_keys[key_json], ticket_count)
        probability = exact_win_probability(tickets, OFFICIAL_ANY_PRIZE)
        probabilities[key_json] = probability
        save_checkpoint(complete=False)
        print(f"EXACT_GEOMETRY={index}/{len(ordered_keys)}", flush=True)
    if len(probabilities) != len(geometry_keys):
        raise InputError("exact geometry cache did not reach full coverage")
    save_checkpoint(complete=True)
    return {
        **expected_metadata,
        "completed_geometry_count": len(probabilities),
        "complete": True,
        "output_path": str(output_path),
    }


def _load_exact_cache(
    paths: tuple[Path, ...],
    *,
    pair_name: str,
    run_id: str,
    source_sha256: str,
    selection_end_draw_id: str,
) -> dict[str, Fraction] | None:
    matches: list[Path] = []
    for path in paths:
        safe_path = _safe_scratch_file(path)
        data_raw: object = json.loads(safe_path.read_text(encoding="utf-8"))
        if not isinstance(data_raw, dict):
            raise InputError("exact cache must be a JSON object")
        data = cast(dict[str, object], data_raw)
        if data.get("pair_id") == pair_name:
            matches.append(safe_path)
    if not matches:
        return None
    if len(matches) != 1:
        raise InputError(f"multiple exact caches supplied for {pair_name}")
    cache_raw: object = json.loads(matches[0].read_text(encoding="utf-8"))
    cache = cast(dict[str, object], cache_raw)
    if (
        cache.get("complete") is not True
        or cache.get("lottery_type") != LOTTERY
        or cache.get("selection_end_draw_id") != selection_end_draw_id
        or cache.get("source_sha256") != source_sha256
        or cache.get("run_id") != run_id
        or cache.get("pair_id") != pair_name
        or cache.get("definition") != OFFICIAL_ANY_PRIZE
    ):
        raise InputError(f"exact cache for {pair_name} is incomplete or belongs to another source")
    raw_items = cache.get("items")
    if not isinstance(raw_items, list):
        raise InputError("exact cache items must be a JSON list")
    result: dict[str, Fraction] = {}
    for raw_item in cast(list[object], raw_items):
        if not isinstance(raw_item, dict):
            raise InputError("exact cache item must be a JSON object")
        item = cast(dict[str, object], raw_item)
        key_json = item.get("geometry_key_json")
        numerator = item.get("numerator")
        denominator = item.get("denominator")
        if (
            not isinstance(key_json, str)
            or type(numerator) is not int
            or type(denominator) is not int
            or denominator <= 0
        ):
            raise InputError("exact cache item has an invalid schema")
        if key_json in result:
            raise InputError("exact cache contains duplicate geometry keys")
        probability = Fraction(numerator, denominator)
        if probability < 0 or probability > 1:
            raise InputError("exact cache probability is outside 0..1")
        result[key_json] = probability
    if len(result) != cache.get("geometry_key_count"):
        raise InputError("exact cache does not contain every geometry")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--run-id")
    parser.add_argument("--pair", choices=tuple(pair[0] for pair in PAIRS))
    parser.add_argument("--profile-only", action="store_true")
    parser.add_argument("--build-exact-cache", action="store_true")
    parser.add_argument("--exact-cache", action="append", type=Path, default=[])
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.build_exact_cache:
            if args.profile_only or args.pair is None or args.exact_cache:
                raise InputError(
                    "--build-exact-cache requires --pair and cannot combine with cache input"
                )
            result = build_exact_cache(
                args.database,
                pair_name=args.pair,
                run_id=args.run_id,
                output=args.output,
            )
            print(f"OUTPUT={result['output_path']}")
            print(
                f"EXACT_GEOMETRIES={result['completed_geometry_count']} "
                f"COMPLETE={result['complete']} SOURCE_SHA256={result['source_sha256']}"
            )
            return 0
        if args.profile_only:
            if args.exact_cache:
                raise InputError("--profile-only cannot combine with --exact-cache")
            result = profile_database(args.database, run_id=args.run_id, pair_name=args.pair)
        else:
            result = analyze_database(
                args.database,
                run_id=args.run_id,
                pair_name=args.pair,
                exact_cache_paths=tuple(args.exact_cache),
            )
        output = _safe_scratch_output(args.output)
        _write_json_atomic(output, result)
        print(f"OUTPUT={output}")
        print(f"SOURCE_SHA256={result['source_sha256_after']}")
        key = "profiles" if args.profile_only else "comparisons"
        for pair in cast(list[dict[str, object]], result[key]):
            if args.profile_only:
                left = cast(dict[str, object], pair["left"])
                right = cast(dict[str, object], pair["right"])
                print(
                    f"{pair['pair_id']} K={pair['ticket_count']} "
                    f"periods={left['complete_periods']} "
                    f"geometries={left['unique_geometries']}/{right['unique_geometries']}"
                )
            else:
                left = cast(dict[str, object], pair["left"])
                right = cast(dict[str, object], pair["right"])
                print(
                    f"{pair['pair_id']} periods={pair['periods']} "
                    f"left={left['successes']}/{pair['periods']} "
                    f"right={right['successes']}/{pair['periods']} "
                    f"difference_pp={pair['observed_difference_percentage_points']:.4f}"
                )
        return 0
    except (OSError, sqlite3.Error, TypeError, ValueError, json.JSONDecodeError) as exc:
        print(f"paired layout cost failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
