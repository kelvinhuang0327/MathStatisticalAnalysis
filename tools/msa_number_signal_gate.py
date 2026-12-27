"""Test number-level replay scores against random and shuffled draw controls."""

from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass
from pathlib import Path
from statistics import NormalDist
from typing import Any, cast

import numpy as np
from numpy.typing import NDArray

LOTTERIES: dict[str, tuple[int, int, int]] = {
    "BIG_LOTTO": (115000011, 49, 6),
    "DAILY_539": (115000102, 39, 5),
    "POWER_LOTTO": (114000065, 38, 6),
}
SEED = 20261223
FAMILY_ALPHA = 0.005
CALIBRATION_GROUPS = 500
POWER_GROUPS = 200

type U64 = NDArray[np.uint64]
type I64 = NDArray[np.int64]
type F64 = NDArray[np.float64]
type B1 = NDArray[np.bool_]


@dataclass(slots=True)
class GateData:
    lottery: str
    draw_ids: I64
    last_draw_ids: I64
    draw_main_masks: U64
    draw_specials: I64
    scores: F64
    strategy_count: int | None = None
    missing_cells: int = 0


def mask_matrix(masks: U64, number_max: int) -> B1:
    """Expand mask bit n into column n-1; lottery number zero is invalid."""
    if not 1 <= number_max <= 63:
        raise ValueError("number_max must be between 1 and 63")
    uint_mask = (1 << 64) - 1
    allowed = np.uint64(sum(1 << number for number in range(1, number_max + 1)))
    outside_bits = np.uint64(uint_mask ^ int(allowed))
    if np.any(np.bitwise_and(masks, outside_bits)):
        raise ValueError("mask contains bit zero or a number outside the pool")
    bits = np.arange(1, number_max + 1, dtype=np.uint64)
    return np.bitwise_and(masks[:, None], np.left_shift(np.uint64(1), bits)) != 0


def validate_cutoffs(draw_ids: I64, cutoffs: I64) -> None:
    """Reject a target whose declared last input is not strictly in its past."""
    if draw_ids.ndim != 1 or cutoffs.shape != draw_ids.shape:
        raise ValueError("draw IDs and cutoffs must be matching vectors")
    if (
        np.any(draw_ids <= 0)
        or np.any(cutoffs <= 0)
        or np.any(cutoffs >= draw_ids)
        or np.any(np.diff(draw_ids) <= 0)
    ):
        raise ValueError("each declared cutoff must precede its increasing target draw")


def score_statistic(scores: F64, outcomes: B1, draw_size: int) -> tuple[float, float, float]:
    """Return the centered sum, exact conditional null variance, and z statistic."""
    if scores.ndim != 2 or outcomes.shape != scores.shape:
        raise ValueError("scores and outcomes must be matching matrices")
    periods, pool = scores.shape
    if periods == 0 or not 0 < draw_size < pool or not np.all(np.isfinite(scores)):
        raise ValueError("invalid scores or draw size")
    if np.any(np.sum(outcomes, axis=1) != draw_size):
        raise ValueError("each draw must contain exactly draw_size distinct numbers")
    centered = scores - np.mean(scores, axis=1, keepdims=True)
    observed = float(np.sum(centered * outcomes))
    variance = float(
        draw_size * (pool - draw_size) / (pool * (pool - 1)) * np.sum(centered**2)
    )
    if variance <= 0:
        raise ValueError("score table has zero conditional variance")
    return observed, variance, float(observed / math.sqrt(variance))


def replay_scores(
    ticket_masks: U64,
    ticket_cell_index: NDArray[np.int32],
    cell_draw: NDArray[np.int32],
    cell_ticket_counts: I64,
    draw_count: int,
    number_max: int,
) -> F64:
    """Aggregate one equally weighted vote per strategy-period cell."""
    if cell_draw.ndim != 1 or cell_ticket_counts.shape != cell_draw.shape:
        raise ValueError("cell vectors must match")
    if ticket_masks.ndim != 1 or ticket_cell_index.shape != ticket_masks.shape:
        raise ValueError("ticket vectors must match")
    if draw_count <= 0 or np.any(cell_draw < 0) or np.any(cell_draw >= draw_count):
        raise ValueError("invalid cell draw index")
    if np.any(ticket_cell_index < 0) or np.any(ticket_cell_index >= len(cell_draw)):
        raise ValueError("invalid ticket cell index")
    actual_counts = np.bincount(ticket_cell_index, minlength=len(cell_draw))
    if np.any(cell_ticket_counts <= 0) or not np.array_equal(actual_counts, cell_ticket_counts):
        raise ValueError("ticket counts do not match cells")
    tickets = mask_matrix(ticket_masks, number_max)
    weights = 1.0 / cell_ticket_counts[ticket_cell_index]
    ticket_draws = cell_draw[ticket_cell_index]
    scores = np.zeros((draw_count, number_max), dtype=np.float64)
    for number_index in range(number_max):
        scores[:, number_index] = np.bincount(
            ticket_draws,
            weights=weights * tickets[:, number_index],
            minlength=draw_count,
        )
    scores -= np.mean(scores, axis=1, keepdims=True)
    return scores


def _load_replay_module() -> Any:
    project_root = Path(__file__).resolve().parent.parent
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))
    from tools import msa_prediction_placebo

    return msa_prediction_placebo


def export_replay_npz(
    database: Path,
    lottery: str,
    output: Path,
    draw_database: Path | None = None,
) -> dict[str, int | str]:
    """Export cutoff-safe number scores and draw targets from a replay clone."""
    if lottery not in LOTTERIES:
        raise ValueError(f"unsupported lottery: {lottery}")
    _selection_end, number_max, _draw_size = LOTTERIES[lottery]
    module = _load_replay_module()
    # The gate consumes ticket masks and cutoffs, not PLB1's portfolio expectation
    # columns. Keep its lineage, payload, and hit validation intact while skipping
    # the unrelated exact-portfolio enumeration only in this exporter process.
    def skip_unused_expectations(
        _lottery: str,
        _tickets: tuple[tuple[tuple[int, ...], int | None], ...],
    ) -> tuple[float, float]:
        return 0.0, 0.0

    module._exact_expectations = skip_unused_expectations
    loaded = module.load_data(database, lottery, draw_database)
    missing_counts = cast(NDArray[np.int64], loaded.cell_missing_counts)
    if loaded.cutoff_violations or loaded.missing_cutoffs:
        raise ValueError(
            "replay cells have missing or contemporaneous/future cutoffs: "
            f"missing={loaded.missing_cutoffs}, violations={loaded.cutoff_violations}"
        )
    if len(loaded.cell_cutoffs) != len(loaded.cell_draw):
        raise ValueError("replay cutoff vector does not align with validated cells")
    all_scores = replay_scores(
        loaded.ticket_masks,
        loaded.ticket_cell_index,
        loaded.cell_draw,
        loaded.cell_ticket_counts,
        len(loaded.draw_ids),
        number_max,
    )
    active_draws = np.unique(loaded.cell_draw)
    draw_ids = np.asarray(loaded.draw_ids, dtype=np.int64)[active_draws]
    last_draw_ids = np.zeros(len(active_draws), dtype=np.int64)
    active_index = {int(draw): index for index, draw in enumerate(active_draws)}
    for draw, cutoff in zip(loaded.cell_draw, loaded.cell_cutoffs, strict=True):
        row_index = active_index[int(draw)]
        last_draw_ids[row_index] = max(last_draw_ids[row_index], int(cutoff))
    validate_cutoffs(draw_ids, last_draw_ids)
    selection_end = LOTTERIES[lottery][0]
    if np.any(draw_ids > selection_end):
        raise ValueError("replay target is after the pinned selection end")
    main_masks = np.asarray(loaded.draw_main_masks, dtype=np.uint64)[active_draws]
    specials = np.asarray(loaded.draw_specials, dtype=np.int64)[active_draws]
    scores = all_scores[active_draws]
    output.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(
        output,
        lottery=np.asarray(lottery),
        draw_ids=draw_ids,
        last_draw_ids=last_draw_ids,
        draw_main_masks=main_masks,
        draw_specials=specials,
        scores=scores,
        strategy_count=np.asarray(len(loaded.strategy_ids), dtype=np.int64),
        missing_cells=np.asarray(int(np.sum(missing_counts)), dtype=np.int64),
        selection_end=np.asarray(selection_end, dtype=np.int64),
    )
    return {
        "lottery": lottery,
        "strategy_count": len(loaded.strategy_ids),
        "period_count": len(draw_ids),
        "max_draw_id": int(np.max(draw_ids)),
        "missing_cells": int(np.sum(missing_counts)),
    }


def load_scores_npz(path: Path, lottery_override: str | None = None) -> GateData:
    """Load a score archive and validate its complete time and outcome contract."""
    with np.load(path, allow_pickle=False) as archive:
        required = {"draw_ids", "last_draw_ids", "draw_main_masks", "scores"}
        missing = required - set(archive.files)
        if missing:
            raise ValueError(f"score archive is missing keys: {', '.join(sorted(missing))}")
        stored_lottery = str(archive["lottery"].item()) if "lottery" in archive.files else ""
        lottery = lottery_override or stored_lottery
        if lottery not in LOTTERIES:
            raise ValueError(
                "score archive requires --lottery BIG_LOTTO, DAILY_539, or POWER_LOTTO"
            )
        if stored_lottery and stored_lottery != lottery:
            raise ValueError("--lottery does not match the score archive")
        draw_ids = np.asarray(archive["draw_ids"], dtype=np.int64)
        cutoffs = np.asarray(archive["last_draw_ids"], dtype=np.int64)
        masks = np.asarray(archive["draw_main_masks"], dtype=np.uint64)
        scores = np.asarray(archive["scores"], dtype=np.float64)
        specials = (
            np.asarray(archive["draw_specials"], dtype=np.int64)
            if "draw_specials" in archive.files
            else np.zeros(len(draw_ids), dtype=np.int64)
        )
        strategy_count = (
            int(archive["strategy_count"].item()) if "strategy_count" in archive.files else None
        )
        missing_cells = (
            int(archive["missing_cells"].item()) if "missing_cells" in archive.files else 0
        )
    selection_end, pool, draw_size = LOTTERIES[lottery]
    if scores.shape != (len(draw_ids), pool) or masks.shape != (len(draw_ids),):
        raise ValueError("score or outcome dimensions do not match lottery and period IDs")
    if specials.shape != draw_ids.shape or not np.all(np.isfinite(scores)):
        raise ValueError("specials and score values must be finite and aligned")
    validate_cutoffs(draw_ids, cutoffs)
    if np.any(draw_ids > selection_end):
        raise ValueError("target draw is after the pinned selection end")
    outcomes = mask_matrix(masks, pool)
    if np.any(outcomes.sum(axis=1) != draw_size):
        raise ValueError("draw masks contain the wrong number of main numbers")
    if lottery == "POWER_LOTTO" and np.any((specials < 1) | (specials > 8)):
        raise ValueError("Power Lotto second-zone outcomes must be in 1..8")
    if lottery == "BIG_LOTTO" and np.any((specials < 1) | (specials > 49)):
        raise ValueError("Big Lotto special outcomes must be in 1..49")
    if lottery == "DAILY_539" and np.any(specials != 0):
        raise ValueError("Daily 539 must not contain special outcomes")
    return GateData(
        lottery, draw_ids, cutoffs, masks, specials, scores, strategy_count, missing_cells
    )


def _outcome_indices(outcomes: B1) -> NDArray[np.int64]:
    draw_size = len(np.flatnonzero(outcomes[0]))
    result = np.empty((len(outcomes), draw_size), dtype=np.int64)
    for row, values in enumerate(outcomes):
        result[row] = np.flatnonzero(values)
    return result


def empirical_upper_tail_pvalue(null_values: F64, observed: float) -> float:
    if null_values.ndim != 1 or len(null_values) < 1 or not math.isfinite(observed):
        raise ValueError("a nonempty one-dimensional null and finite observed value are required")
    return float((1 + np.count_nonzero(null_values >= observed - 1e-12)) / (len(null_values) + 1))


def conservative_empirical_critical(null_values: F64, alpha: float) -> float:
    """Return a cutoff that can pass the plus-one Monte Carlo p test."""
    if null_values.ndim != 1 or len(null_values) < 1 or not 0 < alpha < 1:
        raise ValueError("a nonempty null vector and alpha in (0, 1) are required")
    allowed_exceedances = max(0, math.floor(alpha * (len(null_values) + 1) - 1))
    index = max(0, len(null_values) - allowed_exceedances - 1)
    return float(np.partition(null_values, index)[index])


def simulate_null_z(
    scores: F64,
    outcomes: B1,
    draw_size: int,
    simulations: int = 2000,
    seed: int = SEED,
    batch_size: int = 8,
) -> tuple[float, float, F64, F64]:
    """Simulate independent random draws and order-shuffled actual draws."""
    _observed_sum, variance, observed_z = score_statistic(scores, outcomes, draw_size)
    centered = scores - np.mean(scores, axis=1, keepdims=True)
    denom = math.sqrt(variance)
    outcome_numbers = _outcome_indices(outcomes)
    period_count, pool = scores.shape
    rng = np.random.default_rng(seed)
    random_z = np.empty(simulations, dtype=np.float64)
    shuffled_z = np.empty(simulations, dtype=np.float64)
    period_rows = np.arange(period_count, dtype=np.int64)[None, :, None]
    for start in range(0, simulations, batch_size):
        count = min(batch_size, simulations - start)
        ranks = rng.random((count, period_count, pool))
        selected = np.argpartition(ranks, draw_size - 1, axis=2)[:, :, :draw_size]
        random_sum = np.sum(centered[period_rows, selected], axis=(1, 2))
        random_z[start : start + count] = random_sum / denom

        permutations = np.argsort(rng.random((count, period_count)), axis=1)
        shuffled_numbers = outcome_numbers[permutations]
        shuffled_sum = np.sum(centered[period_rows, shuffled_numbers], axis=(1, 2))
        shuffled_z[start : start + count] = shuffled_sum / denom
    return (
        observed_z,
        empirical_upper_tail_pvalue(random_z, observed_z),
        random_z,
        shuffled_z,
    )


def _z_for_rows(scores: F64, outcomes: B1, draw_size: int) -> float:
    return score_statistic(scores, outcomes, draw_size)[2]


def time_segment_z(scores: F64, outcomes: B1, draw_size: int) -> list[float | None]:
    return [
        None if len(indices) == 0 else _z_for_rows(scores[indices], outcomes[indices], draw_size)
        for indices in np.array_split(np.arange(len(scores)), 4)
    ]


def lag_z(scores: F64, outcomes: B1, draw_size: int) -> dict[str, float | None]:
    result: dict[str, float | None] = {}
    for lag in (1, 2, 3, 5, 8, 13, 21):
        if len(scores) <= lag:
            result[str(lag)] = None
            continue
        result[str(lag)] = _z_for_rows(scores[:-lag], outcomes[lag:], draw_size)
    return result


def top_ticket(scores: F64, draw_size: int) -> NDArray[np.int64]:
    """Return stable top-k number indexes for every period."""
    return np.argsort(-scores, axis=1, kind="stable")[:, :draw_size]


def _log_comb(n: int, k: int) -> float:
    if k < 0 or k > n:
        return -math.inf
    return math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1)


def biased_hit_distribution(
    pool: int, draw_size: int, top_size: int, log_odds: float
) -> tuple[NDArray[np.int64], F64]:
    """Fisher noncentral-hypergeometric count for winning numbers in top-k."""
    low = max(0, draw_size - (pool - top_size))
    high = min(draw_size, top_size)
    support = np.arange(low, high + 1, dtype=np.int64)
    log_weights = np.asarray(
        [
            _log_comb(top_size, int(hits))
            + _log_comb(pool - top_size, draw_size - int(hits))
            + log_odds * int(hits)
            for hits in support
        ],
        dtype=np.float64,
    )
    log_weights -= np.max(log_weights)
    probabilities = np.exp(log_weights)
    probabilities /= np.sum(probabilities)
    return support, probabilities


def _mean_hit_lift(pool: int, draw_size: int, top_size: int, log_odds: float) -> float:
    support, probabilities = biased_hit_distribution(pool, draw_size, top_size, log_odds)
    return float(np.dot(support, probabilities) - draw_size * top_size / pool)


def log_odds_for_lift(pool: int, draw_size: int, top_size: int, lift: float) -> float:
    if lift < 0:
        raise ValueError("lift must be nonnegative")
    maximum = min(draw_size, top_size) - draw_size * top_size / pool
    if lift >= maximum:
        if math.isclose(lift, maximum, rel_tol=0, abs_tol=1e-12):
            return 50.0
        raise ValueError("requested top-k lift is not attainable")
    low = 0.0
    high = 1.0
    while _mean_hit_lift(pool, draw_size, top_size, high) < lift:
        high *= 2
    for _ in range(64):
        middle = (low + high) / 2
        if _mean_hit_lift(pool, draw_size, top_size, middle) < lift:
            low = middle
        else:
            high = middle
    return (low + high) / 2


def minimum_detectable_lift(
    scores: F64, draw_size: int, critical_z: float | None = None
) -> dict[str, float | bool | None]:
    """Compute an 80% z-power MDE in extra top-k main hits per target period."""
    periods, pool = scores.shape
    center = scores - np.mean(scores, axis=1, keepdims=True)
    top = top_ticket(scores, draw_size)
    top_mask = np.zeros_like(center, dtype=np.bool_)
    top_mask[np.arange(periods)[:, None], top] = True
    top_mean = np.sum(center * top_mask, axis=1) / draw_size
    outside_size = pool - draw_size
    outside_mean = np.sum(center * ~top_mask, axis=1) / outside_size
    total_gap = math.fsum(float(value) for value in top_mean - outside_mean)
    variance = float(
        draw_size * (pool - draw_size) / (pool * (pool - 1)) * np.sum(center**2)
    )
    if periods == 0 or variance <= 0 or total_gap <= 0:
        return {"reachable": False, "extra_top_hits_per_period": None, "expected_z": None}
    alpha = FAMILY_ALPHA / len(LOTTERIES)
    null_cutoff = NormalDist().inv_cdf(1 - alpha) if critical_z is None else critical_z
    target_z = null_cutoff + NormalDist().inv_cdf(0.8)
    lift = target_z * math.sqrt(variance) / total_gap
    maximum = min(draw_size, draw_size) - draw_size * draw_size / pool
    if lift >= maximum:
        return {
            "reachable": False,
            "extra_top_hits_per_period": float(lift),
            "expected_z": target_z,
        }
    return {"reachable": True, "extra_top_hits_per_period": float(lift), "expected_z": target_z}


def _ticket_success(
    lottery: str,
    ticket_indices: NDArray[np.int64],
    draw_masks: U64,
    draw_specials: I64,
    seed: int,
) -> tuple[int, float, float]:
    """Use the official period scorer and return successes and exact baseline."""
    project_root = Path(__file__).resolve().parent.parent
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))
    from lottolab.application.replay_official_ranking import (
        score_period,
        single_ticket_probability,
    )

    actual = mask_matrix(draw_masks, LOTTERIES[lottery][1])
    rng = np.random.default_rng(seed)
    power_ticket_specials = (
        rng.integers(1, 9, size=len(ticket_indices), dtype=np.int64)
        if lottery == "POWER_LOTTO"
        else None
    )
    successes = 0
    baseline_sum = 0.0
    for period, ticket_row in enumerate(ticket_indices):
        ticket = tuple(int(value) + 1 for value in ticket_row)
        winning = tuple(int(value) + 1 for value in np.flatnonzero(actual[period]))
        ticket_specials = (
            (int(power_ticket_specials[period]),) if power_ticket_specials is not None else None
        )
        result = score_period(
            lottery,
            (ticket,),
            winning,
            int(draw_specials[period]) if lottery != "DAILY_539" else None,
            ticket_specials,
        )
        if result is None:
            raise ValueError(f"official scorer rejected period {period}")
        successes += int(result)
        baseline = single_ticket_probability(lottery)
        if baseline is None:
            raise ValueError(f"no exact one-ticket baseline for {lottery}")
        baseline_sum += float(baseline)
    power_special_mean = (
        float(np.mean(power_ticket_specials)) if power_ticket_specials is not None else 0.0
    )
    return successes, baseline_sum / len(ticket_indices), power_special_mean


def _mde_success_lift(
    lottery: str,
    data: GateData,
    ticket_indices: NDArray[np.int64],
    log_odds: float,
) -> float:
    project_root = Path(__file__).resolve().parent.parent
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))
    from lottolab.application.replay_official_ranking import (
        score_period,
        single_ticket_probability,
    )

    baseline = single_ticket_probability(lottery)
    if baseline is None:
        raise ValueError(f"no exact one-ticket baseline for {lottery}")
    baseline_rate = float(baseline)
    predicted_success = 0.0
    pool = LOTTERIES[lottery][1]
    draw_size = LOTTERIES[lottery][2]
    for ticket_row in ticket_indices:
        ticket = tuple(int(value) + 1 for value in ticket_row)
        ticket_set = set(ticket)
        period_success = 0.0
        if lottery == "BIG_LOTTO":
            for special in range(1, pool + 1):
                eligible_top = tuple(number for number in ticket if number != special)
                outside = tuple(
                    number
                    for number in range(1, pool + 1)
                    if number not in ticket_set and number != special
                )
                support, probabilities = biased_hit_distribution(
                    pool - 1, draw_size, len(eligible_top), log_odds
                )
                special_success = 0.0
                for hits, probability in zip(support, probabilities, strict=True):
                    winning = tuple(
                        sorted(eligible_top[: int(hits)] + outside[: draw_size - int(hits)])
                    )
                    won = score_period(lottery, (ticket,), winning, special)
                    if won is None:
                        raise ValueError("official scorer rejected an MDE model outcome")
                    special_success += float(probability) * int(won)
                period_success += special_success / pool
        else:
            outside = tuple(number for number in range(1, pool + 1) if number not in ticket_set)
            support, probabilities = biased_hit_distribution(pool, draw_size, len(ticket), log_odds)
            special_values = range(1, 9) if lottery == "POWER_LOTTO" else (0,)
            for special in special_values:
                special_success = 0.0
                for hits, probability in zip(support, probabilities, strict=True):
                    winning = tuple(sorted(ticket[: int(hits)] + outside[: draw_size - int(hits)]))
                    if lottery == "POWER_LOTTO":
                        won = score_period(lottery, (ticket,), winning, special, (1,))
                    else:
                        won = score_period(lottery, (ticket,), winning)
                    if won is None:
                        raise ValueError("official scorer rejected an MDE model outcome")
                    special_success += float(probability) * int(won)
                period_success += special_success / len(special_values)
        predicted_success += period_success
    return predicted_success / len(ticket_indices) - baseline_rate


def _sample_biased_outcomes(
    rng: np.random.Generator,
    top_indices: NDArray[np.int64],
    pool: int,
    draw_size: int,
    support: NDArray[np.int64],
    probabilities: F64,
) -> B1:
    periods, top_size = top_indices.shape
    hit_counts = cast(
        NDArray[np.int64], rng.choice(support, size=periods, p=probabilities)
    )
    top_mask = np.zeros((periods, pool), dtype=np.bool_)
    top_rows = np.arange(periods, dtype=np.int64)[:, None]
    top_order = np.argsort(rng.random((periods, top_size)), axis=1)
    ordered_top = top_indices[top_rows, top_order]
    top_mask[top_rows, ordered_top] = np.arange(top_size)[None, :] < hit_counts[:, None]
    outside_mask = np.ones((periods, pool), dtype=np.bool_)
    outside_mask[top_rows, top_indices] = False
    outside_indices = np.argsort(
        np.where(outside_mask, rng.random((periods, pool)), np.inf), axis=1
    )[:, : pool - top_size]
    outside_counts = draw_size - hit_counts
    ordered_outside = outside_indices[
        top_rows, np.argsort(rng.random((periods, pool - top_size)), axis=1)
    ]
    rows = np.arange(periods, dtype=np.int64)[:, None]
    top_mask[rows, ordered_outside] = np.arange(pool - top_size)[None, :] < outside_counts[:, None]
    if np.any(np.sum(top_mask, axis=1) != draw_size):
        raise AssertionError("biased draw sampler produced an invalid draw size")
    return top_mask


def calibration_report(data: GateData, seed: int = SEED) -> dict[str, Any]:
    """Run random-score type-I calibration and 80% minimum-effect power check."""
    _selection_end, pool, draw_size = LOTTERIES[data.lottery]
    actual = mask_matrix(data.draw_main_masks, pool)
    rng = np.random.default_rng(seed)
    false_positive_count = 0
    batch_size = 4
    for start in range(0, CALIBRATION_GROUPS, batch_size):
        count = min(batch_size, CALIBRATION_GROUPS - start)
        random_scores = rng.standard_normal((count, len(data.draw_ids), pool))
        random_scores -= np.mean(random_scores, axis=2, keepdims=True)
        random_sums = np.sum(random_scores * actual[None, :, :], axis=(1, 2))
        null_variances = (
            draw_size
            * (pool - draw_size)
            / (pool * (pool - 1))
            * np.sum(random_scores**2, axis=(1, 2))
        )
        z_values = random_sums / np.sqrt(null_variances)
        false_positive_count += int(np.count_nonzero(z_values > NormalDist().inv_cdf(0.95)))

    _actual_z, _actual_p, null_random, null_shuffled = simulate_null_z(
        data.scores, actual, draw_size, simulations=2000, seed=seed
    )
    alpha = FAMILY_ALPHA / len(LOTTERIES)
    critical_random = conservative_empirical_critical(null_random, alpha)
    critical_shuffled = conservative_empirical_critical(null_shuffled, alpha)
    z_threshold = max(critical_random, critical_shuffled)
    mde = minimum_detectable_lift(data.scores, draw_size, z_threshold)
    if not mde["reachable"] or mde["extra_top_hits_per_period"] is None:
        return {
            "random_score_groups": CALIBRATION_GROUPS,
            "random_score_false_positive_rate": false_positive_count / CALIBRATION_GROUPS,
            "random_score_calibration_pass": (
                0.03 <= false_positive_count / CALIBRATION_GROUPS <= 0.07
            ),
            "power_groups": 0,
            "power_rate": None,
            "power_calibration_pass": False,
            "minimum_effect_reachable": False,
        }
    lift = float(mde["extra_top_hits_per_period"])
    log_odds = log_odds_for_lift(pool, draw_size, draw_size, lift)
    support, probabilities = biased_hit_distribution(pool, draw_size, draw_size, log_odds)
    tickets = top_ticket(data.scores, draw_size)
    detections = 0
    for _ in range(POWER_GROUPS):
        synthetic = _sample_biased_outcomes(rng, tickets, pool, draw_size, support, probabilities)
        z = _z_for_rows(data.scores, synthetic, draw_size)
        segment_z = time_segment_z(data.scores, synthetic, draw_size)
        positive_segments = sum(value is not None and value > 0 for value in segment_z)
        detections += int(z > z_threshold and positive_segments >= 3)
    power_rate = detections / POWER_GROUPS
    success_lift = _mde_success_lift(data.lottery, data, tickets, log_odds)
    random_rate = false_positive_count / CALIBRATION_GROUPS
    return {
        "random_score_groups": CALIBRATION_GROUPS,
        "random_score_false_positives": false_positive_count,
        "random_score_false_positive_rate": random_rate,
        "random_score_calibration_pass": 0.03 <= random_rate <= 0.07,
        "power_groups": POWER_GROUPS,
        "power_detected_groups": detections,
        "power_rate": power_rate,
        "power_calibration_pass": 0.70 <= power_rate <= 0.90,
        "minimum_effect_reachable": True,
        "minimum_extra_top_hits_per_period": lift,
        "minimum_effect_success_rate_difference_pp": success_lift * 100.0,
        "fixed_alpha_per_lottery": FAMILY_ALPHA / len(LOTTERIES),
        "random_control_critical_z": critical_random,
        "shuffled_control_critical_z": critical_shuffled,
    }


def analyze(data: GateData, simulations: int = 2000, seed: int = SEED) -> dict[str, Any]:
    """Evaluate a score archive without reading replay or draw databases."""
    if simulations < 2000:
        raise ValueError("at least 2,000 random and shuffled simulations are required")
    _end, pool, draw_size = LOTTERIES[data.lottery]
    validate_cutoffs(data.draw_ids, data.last_draw_ids)
    if np.any(data.draw_ids > _end):
        raise ValueError("target draw is after the pinned selection end")
    actual = mask_matrix(data.draw_main_masks, pool)
    observed_z, random_p, random_null, shuffled_null = simulate_null_z(
        data.scores, actual, draw_size, simulations, seed
    )
    shuffled_p = empirical_upper_tail_pvalue(shuffled_null, observed_z)
    alpha = FAMILY_ALPHA / len(LOTTERIES)
    critical_random = conservative_empirical_critical(random_null, alpha)
    critical_shuffled = conservative_empirical_critical(shuffled_null, alpha)
    critical_z = max(critical_random, critical_shuffled)
    top = top_ticket(data.scores, draw_size)
    hits = np.sum(actual[np.arange(len(actual))[:, None], top], axis=1)
    random_hits = draw_size * draw_size / pool
    mde = minimum_detectable_lift(data.scores, draw_size, critical_z)
    top_successes, baseline_rate, power_special_mean = _ticket_success(
        data.lottery, top, data.draw_main_masks, data.draw_specials, seed
    )
    result: dict[str, Any] = {
        "schema_version": 1,
        "lottery": data.lottery,
        "selection_end": _end,
        "strategy_count": data.strategy_count,
        "period_count": len(data.draw_ids),
        "max_draw_id": int(np.max(data.draw_ids)),
        "min_draw_id": int(np.min(data.draw_ids)),
        "missing_cells": data.missing_cells,
        "score_cutoff_violations": 0,
        "observed_z": observed_z,
        "random_draw_p": random_p,
        "shuffled_draw_p": shuffled_p,
        "random_draw_null_mean_z": float(np.mean(random_null)),
        "shuffled_draw_null_mean_z": float(np.mean(shuffled_null)),
        "random_control_critical_z": critical_random,
        "shuffled_control_critical_z": critical_shuffled,
        "minimum_effect_critical_z": critical_z,
        "time_segment_z": time_segment_z(data.scores, actual, draw_size),
        "lag_z": lag_z(data.scores, actual, draw_size),
        "top_k": draw_size,
        "top_k_random_expected_hits_per_period": random_hits,
        "top_k_observed_hits_per_period": float(np.mean(hits)),
        "top_k_extra_hits_per_period": float(np.mean(hits) - random_hits),
        "one_ticket_successes": top_successes,
        "one_ticket_success_rate": top_successes / len(data.draw_ids),
        "one_ticket_random_baseline_rate": baseline_rate,
        "one_ticket_success_difference_pp": (top_successes / len(data.draw_ids) - baseline_rate)
        * 100.0,
        "minimum_detectable_effect": mde,
        "simulation_count": simulations,
        "seed": seed,
        "scope_note": (
            "POWER_LOTTO score and top-k ticket use first-zone numbers only; "
            "its second-zone ticket "
            f"numbers are independent random values (mean {power_special_mean:.3f})."
            if data.lottery == "POWER_LOTTO"
            else (
                "BIG_LOTTO uses six main numbers and excludes the special number from the signal."
                if data.lottery == "BIG_LOTTO"
                else "DAILY_539 uses five main numbers."
            )
        ),
    }
    if mde["reachable"] and mde["extra_top_hits_per_period"] is not None:
        lift = float(mde["extra_top_hits_per_period"])
        odds = log_odds_for_lift(pool, draw_size, draw_size, lift)
        result["minimum_detectable_effect_success_rate_difference_pp"] = _mde_success_lift(
            data.lottery, data, top, odds
        ) * 100.0
    else:
        result["minimum_detectable_effect_success_rate_difference_pp"] = None
    result["classification"] = "資料不足以分辨" if not mde["reachable"] else "待 Holm 校正"
    return result


def holm_adjust(values: dict[str, float]) -> dict[str, float]:
    """Return monotone Holm-adjusted p-values for a single fixed test family."""
    ordered = sorted(values.items(), key=lambda item: item[1])
    count = len(ordered)
    adjusted: dict[str, float] = {}
    running = 0.0
    for index, (name, value) in enumerate(ordered):
        running = max(running, min(1.0, (count - index) * value))
        adjusted[name] = running
    return adjusted


def classify_family(results: list[dict[str, Any]]) -> dict[str, Any]:
    """Apply each predeclared three-lottery Holm family and classify results."""
    if not results:
        raise ValueError("at least one result is required")
    random_adjusted = holm_adjust(
        {str(result["lottery"]): float(result["random_draw_p"]) for result in results}
    )
    shuffled_adjusted = holm_adjust(
        {str(result["lottery"]): float(result["shuffled_draw_p"]) for result in results}
    )
    classified: list[dict[str, Any]] = []
    for result in results:
        item = dict(result)
        lottery = str(item["lottery"])
        item["holm_random_draw_p"] = random_adjusted[lottery]
        item["holm_shuffled_draw_p"] = shuffled_adjusted[lottery]
        segments = item["time_segment_z"]
        positive_segments = sum(value is not None and float(value) > 0 for value in segments)
        item["positive_time_segments"] = positive_segments
        if not bool(item["minimum_detectable_effect"]["reachable"]):
            item["classification"] = "資料不足以分辨"
        elif (
            item["holm_random_draw_p"] < FAMILY_ALPHA
            and item["holm_shuffled_draw_p"] < FAMILY_ALPHA
            and positive_segments >= 3
        ):
            item["classification"] = "有訊號"
        else:
            item["classification"] = "沒看到訊號"
        classified.append(item)
    return {
        "schema_version": 1,
        "holm_family_count": len(results),
        "holm_alpha_each_family": FAMILY_ALPHA,
        "random_draw_holm": random_adjusted,
        "shuffled_draw_holm": shuffled_adjusted,
        "results": classified,
    }


def _json_dump(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    jsonable = json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))
    path.write_text(json.dumps(jsonable, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--from-replay", type=Path, metavar="DB")
    source.add_argument("--scores", type=Path, metavar="NPZ")
    parser.add_argument("--lottery", choices=tuple(LOTTERIES))
    parser.add_argument("--export-only", action="store_true")
    parser.add_argument("--output-npz", type=Path)
    parser.add_argument("--draw-database", type=Path)
    parser.add_argument("--output-json", type=Path)
    parser.add_argument("--combine-json", nargs="+", type=Path)
    parser.add_argument("--simulations", type=int, default=2000)
    parser.add_argument("--calibrate", action="store_true")
    args = parser.parse_args()
    if args.combine_json:
        items = [json.loads(path.read_text(encoding="utf-8")) for path in args.combine_json]
        combined = classify_family(items)
        if args.output_json:
            _json_dump(args.output_json, combined)
        print(json.dumps(combined, ensure_ascii=False, indent=2))
        return 0
    if args.from_replay:
        if args.lottery is None:
            parser.error("--from-replay requires --lottery")
        if args.export_only:
            if args.output_npz is None:
                parser.error("--export-only requires --output-npz")
            print(
                json.dumps(
                    export_replay_npz(
                        args.from_replay,
                        args.lottery,
                        args.output_npz,
                        args.draw_database,
                    ),
                    ensure_ascii=False,
                )
            )
            return 0
        if args.output_npz is None:
            parser.error(
                "--from-replay requires --output-npz; analyze the resulting NPZ with --scores"
            )
        export_replay_npz(
            args.from_replay,
            args.lottery,
            args.output_npz,
            args.draw_database,
        )
        data = load_scores_npz(args.output_npz, args.lottery)
    elif args.scores:
        if args.export_only or args.output_npz:
            parser.error("--export-only and --output-npz require --from-replay")
        try:
            data = load_scores_npz(args.scores, args.lottery)
        except (OSError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    else:
        parser.error("choose --from-replay, --scores, or --combine-json")
    result = analyze(data, args.simulations)
    if args.calibrate:
        result["calibration"] = calibration_report(data)
    if args.output_json:
        _json_dump(args.output_json, result)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
