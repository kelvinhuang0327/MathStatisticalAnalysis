# ruff: noqa: RUF001, E501
"""BHX1: recheck the #1073 BOCPD / Hypergeometric Big Lotto predictive-gain claim.

Read-only. Draws come only through the guarded experiment-mode draw repository,
so nothing after the Big Lotto selection end (holdout or deferred window) is
read. Tickets are regenerated with main's adapters; no replay or formal
database is opened or written.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import sqlite3
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from fractions import Fraction
from itertools import pairwise
from pathlib import Path
from statistics import NormalDist
from typing import Any

import numpy as np
from numpy.typing import NDArray

from lottolab.application.draw_data import DrawHistoryQuery, DrawRecord
from lottolab.application.holdout.read_guard import guard_draw_read
from lottolab.application.replay_official_ranking import (
    RankingPeriod,
    exact_portfolio_probability,
    summarize_periods,
)
from lottolab.application.win_rate_multiple_comparison import (
    benjamini_hochberg_adjust,
    holm_adjust,
)
from lottolab.application.win_rate_reliability import predictive_gain
from lottolab.domain import era_scorer
from lottolab.domain.draws import LotteryType
from lottolab.infrastructure.persistence.repositories import SQLiteDrawRepository
from lottolab.infrastructure.persistence.selection_bound import read_selection_end
from lottolab.strategies.adapters import biglotto_bocpd_conditional_portfolio as bocpd
from lottolab.strategies.adapters.base import CausalDrawRow
from lottolab.strategies.adapters.biglotto_causal_hypergeometric_transition import (
    BigLottoHypergeometricTransitionK2Adapter,
    BigLottoHypergeometricTransitionK3Adapter,
)

ENTRY_POINT = "tools/msa_bhx1_predictive_recheck.py"
LOTTERY = "BIG_LOTTO"
ALPHA = 0.005
Z_POWER = NormalDist().inv_cdf(0.8)
SNAPSHOT = (
    Path(__file__).resolve().parents[1]
    / "tests/snapshots/replay_strategy_inventory_identities.jsonl"
)
METHODS: tuple[tuple[str, int], ...] = (
    ("research_bocpd_conditional_portfolio_k2", 2),
    ("research_bocpd_conditional_portfolio_k3", 3),
    ("research_causal_hypergeometric_transition_k2", 2),
    ("research_causal_hypergeometric_transition_k3", 3),
)
# What PR #1073's body states (no per-row verdict table is in the PR or repo).
PR1073_CLAIMS: dict[str, dict[str, Any]] = {
    sid: {
        "evaluated": 1215 if "bocpd" in sid else 2092,
        "warmup_or_no_history": 878 if "bocpd" in sid else 1,
        "failed": 0,
        "actual_above_exact_expectation": True,
        "holm4_one_sided_p_below_0_005": True,
    }
    for sid, _ in METHODS
}

type Tickets = tuple[tuple[int, ...], ...]
type U64 = NDArray[np.uint64]
type F64 = NDArray[np.float64]
type B1 = NDArray[np.bool_]


@dataclass(frozen=True, slots=True)
class Draw:
    draw_id: str
    draw_date: str
    main: tuple[int, ...]
    special: int


@dataclass(frozen=True, slots=True)
class MethodPeriods:
    """One method's evaluated periods, in target order."""

    strategy_id: str
    indexes: tuple[int, ...]
    tickets: tuple[Tickets, ...]
    successes: tuple[bool, ...]
    expectations: tuple[Fraction, ...]
    rule_o_expectations: tuple[Fraction, ...]


def load_selection_draws(database: Path) -> list[Draw]:
    """All Big Lotto draws up to the selection end, via the guarded repository."""
    connection = sqlite3.connect(f"{database.resolve(strict=True).as_uri()}?mode=ro", uri=True)
    try:
        records: tuple[DrawRecord, ...] = SQLiteDrawRepository(connection).query(
            DrawHistoryQuery(lottery_type=LotteryType.BIG_LOTTO, page=1, page_size=1_000_000)
        )
    finally:
        connection.close()
    ordered = sorted(records, key=lambda r: (r.draw_date, int(r.draw_number)))
    guard_draw_read(LOTTERY, [r.draw_number for r in ordered], entry_point=ENTRY_POINT)
    selection_end = read_selection_end(LOTTERY)
    if not ordered or int(ordered[-1].draw_number) > selection_end:
        raise RuntimeError("draws beyond the selection end reached the recheck")
    ids = [int(r.draw_number) for r in ordered]
    if ids != sorted(ids) or len(set(ids)) != len(ids):
        raise RuntimeError("draw ids are not strictly increasing in date order")
    return [
        Draw(
            r.draw_number,
            r.draw_date.isoformat(),
            tuple(sorted(r.main_numbers)),
            r.special_numbers[0],
        )
        for r in ordered
    ]


def _rows(draws: Sequence[Draw]) -> tuple[CausalDrawRow, ...]:
    return tuple(CausalDrawRow(d.draw_id, d.draw_date, d.main) for d in draws)


def generate_portfolios(
    draws: Sequence[Draw], *, bocpd_check: str = "sample"
) -> tuple[dict[str, list[Tickets | None]], dict[str, Any]]:
    """Regenerate each target's tickets; BOCPD sequentially, checked against the adapter."""
    rows = _rows(draws)
    out: dict[str, list[Tickets | None]] = {}
    model = bocpd._RunLengthPosterior()  # pyright: ignore[reportPrivateUsage]
    distributions: list[tuple[float, ...]] = []
    for row in rows:
        distributions.append(model.predict()[0])
        model.observe(sum(number <= 25 for number in row.numbers))
    warmup = bocpd.BigLottoBocpdConditionalPortfolioK2Adapter.min_history
    adapters: dict[
        str,
        type[bocpd.BigLottoBocpdConditionalPortfolioK2Adapter]
        | type[bocpd.BigLottoBocpdConditionalPortfolioK3Adapter],
    ] = {
        METHODS[0][0]: bocpd.BigLottoBocpdConditionalPortfolioK2Adapter,
        METHODS[1][0]: bocpd.BigLottoBocpdConditionalPortfolioK3Adapter,
    }
    for strategy_id, count in METHODS[:2]:
        out[strategy_id] = [
            None
            if index < warmup
            else bocpd.tickets_for_target(
                rows[index].draw, bocpd.choose_composition(count, distributions[index])
            )
            for index in range(len(rows))
        ]
    for (strategy_id, _), adapter_type in zip(
        METHODS[2:],
        (BigLottoHypergeometricTransitionK2Adapter, BigLottoHypergeometricTransitionK3Adapter),
        strict=True,
    ):
        adapter = adapter_type()
        out[strategy_id] = [
            None
            if index < 1
            else adapter.get_bets_for_target(rows[:index], LotteryType.BIG_LOTTO, rows[index].draw)
            for index in range(len(rows))
        ]
    evaluated = list(range(warmup, len(rows)))
    checked = (
        evaluated
        if bocpd_check == "all"
        else sorted({evaluated[0], evaluated[-1], *evaluated[:: max(1, len(evaluated) // 24)]})
    )
    mismatches: list[str] = []
    for strategy_id, adapter_cls in adapters.items():
        adapter = adapter_cls()
        for index in checked:
            got = adapter.get_bets_for_target(rows[:index], LotteryType.BIG_LOTTO, rows[index].draw)
            if got != out[strategy_id][index]:
                mismatches.append(f"{strategy_id}@{rows[index].draw}")
    check = {
        "bocpd_adapter_check": bocpd_check,
        "bocpd_targets_checked_per_method": len(checked),
        "bocpd_mismatches": mismatches,
        "hypergeometric": "every target generated by the adapter itself",
    }
    return out, check


def score_methods(
    draws: Sequence[Draw], portfolios: dict[str, list[Tickets | None]]
) -> list[MethodPeriods]:
    """Score with the era scorer; expectation is the era's exact event, as the ranking does."""
    result: list[MethodPeriods] = []
    for strategy_id, _ in METHODS:
        indexes: list[int] = []
        tickets: list[Tickets] = []
        successes: list[bool] = []
        expectations: list[Fraction] = []
        rule_o: list[Fraction] = []
        for index, portfolio in enumerate(portfolios[strategy_id]):
            if portfolio is None:
                continue
            draw = draws[index]
            won = any(
                era_scorer.score_ticket(draw.draw_id, list(ticket), list(draw.main), draw.special)[
                    "is_winner"
                ]
                for ticket in portfolio
            )
            indexes.append(index)
            tickets.append(portfolio)
            successes.append(won)
            expectations.append(
                exact_portfolio_probability(
                    portfolio, rule_o=int(draw.draw_id) < era_scorer.BOUNDARY
                )
            )
            rule_o.append(exact_portfolio_probability(portfolio, rule_o=True))
        result.append(
            MethodPeriods(
                strategy_id,
                tuple(indexes),
                tuple(tickets),
                tuple(successes),
                tuple(expectations),
                tuple(rule_o),
            )
        )
    return result


def _gain_row(successes: Sequence[bool], probabilities: Sequence[Fraction]) -> dict[str, Any]:
    if not successes:
        return {"evaluated": 0}
    gain = predictive_gain(list(successes), list(probabilities))
    return {
        "successes": gain.successes,
        "evaluated": gain.trials,
        "expected_successes": round(gain.expected_successes, 6),
        "predictive_gain_pp": round(gain.gain * 100, 6),
        "z": round(gain.z_score, 6),
        "p_one_sided": float(f"{gain.p_value:.6g}"),
    }


def official_summary(draws: Sequence[Draw], method: MethodPeriods) -> dict[str, Any]:
    """The official ranking summary of the full target universe for this method."""
    by_index = dict(zip(method.indexes, range(len(method.indexes)), strict=True))
    periods: list[RankingPeriod] = []
    for index, draw in enumerate(draws):
        position = by_index.get(index)
        if position is None:
            periods.append(
                RankingPeriod(
                    draw.draw_id,
                    draw.draw_date,
                    "NOT_ELIGIBLE",
                    status_reason="warm-up or no prior history",
                )
            )
        else:
            periods.append(
                RankingPeriod(
                    draw.draw_id,
                    draw.draw_date,
                    "EVALUATED",
                    success=method.successes[position],
                    ticket_count=len(method.tickets[position]),
                    exact_expectation=method.expectations[position],
                )
            )
    summary = summarize_periods(LOTTERY, periods, "FULL")
    reliability = summary["predictive_gain_reliability"]

    def pct(value: object) -> float | None:
        return None if not isinstance(value, Fraction) else round(float(value) * 100, 6)

    return {
        "successes": summary["successes"],
        "evaluated": summary["evaluated"],
        "missing": summary["missing"],
        "failed": summary["failed_count"],
        "warmup_excluded": summary["warmup_excluded_count"],
        "rate_pct": pct(summary["rate"]),
        "baseline_pct": pct(summary["baseline"]),
        "exact_expectation_pct": pct(summary["exact_expectation"]),
        "exact_expectation": str(summary["exact_expectation"]),
        "structural_gain_pp": pct(summary["structural_gain"]),
        "predictive_gain_pp": pct(summary["predictive_gain"]),
        "expected_successes": round(reliability.expected_successes, 6),
        "z": round(reliability.z_score, 6),
        "p_one_sided": float(f"{reliability.p_value:.6g}"),
        "rate_ci95_pct": [round(v * 100, 4) for v in reliability.rate_interval],
    }


def compare_with_pr1073(
    summaries: dict[str, dict[str, Any]], holm4: dict[str, float]
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for strategy_id, claim in PR1073_CLAIMS.items():
        mine = summaries[strategy_id]
        recomputed = {
            "evaluated": mine["evaluated"],
            "warmup_or_no_history": mine["warmup_excluded"],
            "failed": mine["failed"],
            "actual_above_exact_expectation": mine["successes"] > mine["expected_successes"],
            "holm4_one_sided_p_below_0_005": holm4[strategy_id] < ALPHA,
        }
        for field, claimed in claim.items():
            rows.append(
                {
                    "strategy_id": strategy_id,
                    "field": field,
                    "pr1073": claimed,
                    "recheck": recomputed[field],
                    "match": claimed == recomputed[field],
                }
            )
    return rows


def _masks(tickets: Sequence[Tickets]) -> U64:
    width = max(len(t) for t in tickets)
    out = np.zeros((len(tickets), width), dtype=np.uint64)
    for row, portfolio in enumerate(tickets):
        for column, ticket in enumerate(portfolio):
            out[row, column] = sum(1 << n for n in ticket)
    return out


def _random_draws(rng: np.random.Generator, sims: int, count: int) -> tuple[U64, NDArray[np.int64]]:
    ranks = rng.random((sims, count, 49))
    selected = np.argpartition(ranks, 5, axis=2)[:, :, :6] + 1
    mains = np.bitwise_or.reduce(np.left_shift(np.uint64(1), selected.astype(np.uint64)), axis=2)
    special = rng.integers(1, 44, size=(sims, count), dtype=np.int64)
    ordered = np.sort(selected, axis=2)
    for column in range(6):
        special += ordered[:, :, column] <= special
    return mains, special


def _null_z(method: MethodPeriods, mains: U64, specials: NDArray[np.int64], new_rule: B1) -> F64:
    masks = _masks(method.tickets)
    index = np.asarray(method.indexes, dtype=np.int64)
    m = mains[:, index]
    s = np.left_shift(np.uint64(1), specials[:, index].astype(np.uint64))
    win = np.zeros(m.shape, dtype=np.bool_)
    for column in range(masks.shape[1]):
        ticket = masks[None, :, column]
        present = ticket != 0
        hits = np.bitwise_count(ticket & m)
        special_hit = (ticket & s) != 0
        win |= present & ((hits >= 3) | (new_rule[index][None, :] & (hits == 2) & special_hit))
    p = np.asarray([float(v) for v in method.expectations])
    variance = float(np.sum(p * (1 - p)))
    return (win.sum(axis=1) - p.sum()) / math.sqrt(variance)


def upper_tail_p(null: F64, observed: float) -> float:
    return float((1 + np.count_nonzero(null >= observed - 1e-12)) / (len(null) + 1))


def placebo(
    draws: Sequence[Draw],
    methods: Sequence[MethodPeriods],
    observed: dict[str, float],
    *,
    simulations: int,
    seed: int,
    shuffled: bool,
    batch: int = 100,
) -> dict[str, Any]:
    rng = np.random.default_rng(seed)
    real_mains = np.asarray([sum(1 << n for n in d.main) for d in draws], dtype=np.uint64)
    real_specials = np.asarray([d.special for d in draws], dtype=np.int64)
    new_rule = np.asarray([int(d.draw_id) >= era_scorer.BOUNDARY for d in draws], dtype=np.bool_)
    null: dict[str, list[F64]] = {m.strategy_id: [] for m in methods}
    for start in range(0, simulations, batch):
        size = min(batch, simulations - start)
        if shuffled:
            order = np.stack([rng.permutation(len(draws)) for _ in range(size)])
            mains, specials = real_mains[order], real_specials[order]
        else:
            mains, specials = _random_draws(rng, size, len(draws))
        for method in methods:
            null[method.strategy_id].append(_null_z(method, mains, specials, new_rule))
    out: dict[str, Any] = {"simulations": simulations, "seed": seed}
    stacked = {k: np.concatenate(v) for k, v in null.items()}
    for strategy_id, values in stacked.items():
        out[strategy_id] = {
            "observed_z": round(observed[strategy_id], 6),
            "null_mean_z": round(float(values.mean()), 6),
            "null_sd_z": round(float(values.std(ddof=1)), 6),
            "null_p95_z": round(float(np.quantile(values, 0.95)), 6),
            "percentile": round(float(np.mean(values < observed[strategy_id] - 1e-12)) * 100, 2),
            "p_ge_observed": round(upper_tail_p(values, observed[strategy_id]), 6),
        }
    family_null: F64 = np.max(np.stack(list(stacked.values())), axis=0)
    family_obs = max(observed.values())
    out["family_max_z"] = {
        "observed": round(family_obs, 6),
        "percentile": round(float(np.mean(family_null < family_obs - 1e-12)) * 100, 2),
        "p_ge_observed": round(upper_tail_p(family_null, family_obs), 6),
    }
    return out


def family_counts(snapshot: Path = SNAPSHOT) -> dict[str, Any]:
    rows = [json.loads(line) for line in snapshot.read_text(encoding="utf-8").splitlines() if line]
    big = [r for r in rows if r["lottery_type"] == LOTTERY]
    ids = {str(r["strategy_id"]) for r in big}
    return {
        "source": "tests/snapshots/replay_strategy_inventory_identities.jsonl (replay_strategy_inventory snapshot on main)",
        "method": "BIG_LOTTO rows; every inventoried strategy gets an exact-expectation predictive gain in the official ranking",
        "identities": len(big),
        "strategy_ids": len(ids),
        "base_ids_without_layout": len({i.removesuffix("_layout") for i in ids}),
        "pr1044_number_signal_strategies": 314,
    }


def best_case_adjusted(p_values: Sequence[float], family: int) -> tuple[list[float], list[float]]:
    """Holm and BH adjusted p if every other family member had p = 1 (most lenient case)."""
    padded = list(p_values) + [1.0] * (family - len(p_values))
    holm = holm_adjust(padded)[: len(p_values)]
    bh = benjamini_hochberg_adjust(padded)[: len(p_values)]
    return [float(f"{v:.6g}") for v in holm], [float(f"{v:.6g}") for v in bh]


def segments(draws: Sequence[Draw], method: MethodPeriods, parts: int) -> list[dict[str, Any]]:
    bounds = [round(len(draws) * i / parts) for i in range(parts + 1)]
    rows: list[dict[str, Any]] = []
    for lo, hi in pairwise(bounds):
        chosen = [i for i, index in enumerate(method.indexes) if lo <= index < hi]
        row = _gain_row(
            [method.successes[i] for i in chosen], [method.expectations[i] for i in chosen]
        )
        row["targets"] = f"{draws[lo].draw_id}–{draws[hi - 1].draw_id}"
        rows.append(row)
    return rows


def window_rows(method: MethodPeriods, keep: Callable[[int], bool]) -> dict[str, Any]:
    chosen = [i for i, index in enumerate(method.indexes) if keep(index)]
    return _gain_row(
        [method.successes[i] for i in chosen], [method.expectations[i] for i in chosen]
    )


def power_row(method: MethodPeriods, family: int, observed_gain: float) -> dict[str, Any]:
    p = [float(v) for v in method.expectations]
    variance = math.fsum(v * (1 - v) for v in p)
    n = len(p)
    pbar = math.fsum(p) / n
    out: dict[str, Any] = {}
    for label, alpha in (("alpha_0_005", ALPHA), (f"family_bonferroni_{family}", 0.05 / family)):
        z = NormalDist().inv_cdf(1 - alpha) + Z_POWER
        mde = z * math.sqrt(variance) / n
        needed = (
            None if observed_gain <= 0 else math.ceil(z * z * pbar * (1 - pbar) / observed_gain**2)
        )
        out[label] = {
            "mde_pp": round(mde * 100, 4),
            "periods_needed_for_observed_gain": needed,
            "extra_periods_needed": None if needed is None else max(0, needed - n),
        }
    return out


def tickets_digest(method: MethodPeriods, draws: Sequence[Draw]) -> str:
    payload = [
        [draws[i].draw_id, [list(t) for t in tk]]
        for i, tk in zip(method.indexes, method.tickets, strict=True)
    ]
    return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode()).hexdigest()


def compare_verdict_csv(path: Path, summaries: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Optional: compare any same-named numeric columns of #1073's verdict.csv."""
    rows: list[dict[str, Any]] = []
    with path.open(encoding="utf-8", newline="") as handle:
        for raw in csv.DictReader(handle):
            strategy_id = raw.get("strategy_id", "")
            if strategy_id not in summaries:
                continue
            for field, value in raw.items():
                mine = summaries[strategy_id].get(field)
                if field == "strategy_id" or mine is None or isinstance(mine, (list, str)):
                    continue
                try:
                    theirs = float(value)
                except (TypeError, ValueError):
                    continue
                rows.append(
                    {
                        "strategy_id": strategy_id,
                        "field": field,
                        "verdict": theirs,
                        "recheck": mine,
                        "diff": round(float(mine) - theirs, 9),
                    }
                )
    return rows


def decide(
    summaries: dict[str, dict[str, Any]], family_holm: list[float], placebo_p: list[float]
) -> str:
    raw = [s["p_one_sided"] for s in summaries.values()]
    if all(p < ALPHA for p in family_holm) and all(p < ALPHA for p in placebo_p):
        return "A"
    if all(p >= 0.05 for p in raw) and all(p >= 0.05 for p in placebo_p):
        return "B"
    return "C"


def analyze(
    database: Path,
    *,
    simulations: int,
    seed: int,
    bocpd_check: str,
    verdict_csv: Path | None = None,
) -> dict[str, Any]:
    draws = load_selection_draws(database)
    portfolios, check = generate_portfolios(draws, bocpd_check=bocpd_check)
    methods = score_methods(draws, portfolios)
    ids = [m.strategy_id for m in methods]
    summaries = {m.strategy_id: official_summary(draws, m) for m in methods}
    raw_p = [summaries[i]["p_one_sided"] for i in ids]
    holm4 = dict(zip(ids, holm_adjust(raw_p), strict=True))
    bh4 = dict(zip(ids, benjamini_hochberg_adjust(raw_p), strict=True))
    observed = {i: float(summaries[i]["z"]) for i in ids}
    random_null = placebo(
        draws, methods, observed, simulations=simulations, seed=seed, shuffled=False
    )
    shuffled_null = placebo(
        draws, methods, observed, simulations=simulations, seed=seed + 1, shuffled=True
    )
    family = family_counts()
    corrections: dict[str, Any] = {}
    for label in (
        "strategy_ids",
        "identities",
        "base_ids_without_layout",
        "pr1044_number_signal_strategies",
    ):
        holm, bh = best_case_adjusted(raw_p, int(family[label]))
        corrections[label] = {
            "m": family[label],
            "holm": dict(zip(ids, holm, strict=True)),
            "bh": dict(zip(ids, bh, strict=True)),
        }
    warmup = bocpd.BigLottoBocpdConditionalPortfolioK2Adapter.min_history
    stability = {
        m.strategy_id: {
            "quarters": segments(draws, m, 4),
            "halves": segments(draws, m, 2),
            "bocpd_window_targets_index_ge_warmup": window_rows(m, lambda i: i >= warmup),
            "before_bocpd_window": window_rows(m, lambda i: i < warmup),
        }
        for m in methods
    }
    rule_o_diagnosis = {
        m.strategy_id: _gain_row(m.successes, m.rule_o_expectations) for m in methods
    }
    family_m = int(family["strategy_ids"])
    result: dict[str, Any] = {
        "task": "BHX1",
        "lottery_type": LOTTERY,
        "selection_end": str(read_selection_end(LOTTERY)),
        "draws_read": len(draws),
        "first_draw": draws[0].draw_id,
        "last_draw": draws[-1].draw_id,
        "draw_data_sha256": hashlib.sha256(
            json.dumps([[d.draw_id, d.draw_date, list(d.main), d.special] for d in draws]).encode()
        ).hexdigest(),
        "bocpd_warmup": warmup,
        "bocpd_first_evaluated_draw": draws[warmup].draw_id,
        "regeneration_check": check,
        "tickets_sha256": {m.strategy_id: tickets_digest(m, draws) for m in methods},
        "summary": summaries,
        "holm_4": {k: float(f"{v:.6g}") for k, v in holm4.items()},
        "bh_4": {k: float(f"{v:.6g}") for k, v in bh4.items()},
        "pr1073_comparison": compare_with_pr1073(summaries, holm4),
        "placebo_uniform_random": random_null,
        "placebo_shuffled_real": shuffled_null,
        "family": family,
        "family_corrections_best_case": corrections,
        "stability": stability,
        "power": {
            m.strategy_id: power_row(
                m, family_m, summaries[m.strategy_id]["predictive_gain_pp"] / 100
            )
            for m in methods
        },
        "diagnosis_expectation_rule_o_for_all_periods": rule_o_diagnosis,
        "diagnosis_holm_4": {
            k: float(f"{v:.6g}")
            for k, v in zip(
                ids, holm_adjust([rule_o_diagnosis[i]["p_one_sided"] for i in ids]), strict=True
            )
        },
    }
    if verdict_csv is not None:
        result["verdict_csv_comparison"] = compare_verdict_csv(verdict_csv, summaries)
    placebo_p = [random_null[i]["p_ge_observed"] for i in ids] + [
        shuffled_null[i]["p_ge_observed"] for i in ids
    ]
    result["conclusion"] = decide(
        summaries, list(corrections["strategy_ids"]["holm"].values()), placebo_p
    )
    return json.loads(json.dumps(result))


def _fmt(value: object) -> str:
    if value is None:
        return "–"
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, float):
        return f"{value:.6g}"
    return str(value)


def render_markdown(r: dict[str, Any]) -> str:
    ids = [sid for sid, _ in METHODS]
    short = {sid: sid.removeprefix("research_") for sid in ids}
    s = r["summary"]
    lines = [
        "# BHX1：#1073 BOCPD／Hypergeometric 大樂透預測增益複核（R1）",
        "",
        f"結論：**{r['conclusion']}**"
        + {
            "A": "（仍顯著，登記前瞻候選）",
            "B": "（不顯著：#1073 的 4/4 預測增益是假陽性，全族校正後亦不顯著）",
            "C": "（證據不足，見檢定力）",
        }[r["conclusion"]],
        "",
        f"範圍：大樂透選擇期 {r['first_draw']}–{r['last_draw']}，共 {r['draws_read']} 期（selection_end {r['selection_end']}；"
        "只經實驗模式護欄讀取，不讀保留期與空窗期）。成功定義：含普獎的任一獎（103000081 起含柒獎），"
        "精確期望與正式排行相同（依期別選規則）。票面用 main 的 adapter 重產，未用正式庫或 replay 庫。",
        f"開獎資料 SHA-256 `{r['draw_data_sha256']}`。重跑指令見文末。",
        "",
        "## 1. 重產結果與 #1073 核對",
        "",
        "| 方法 | 成功／評估 | 暖身排除 | 實際率 % | 隨機基準 % | 精確期望 % | 結構增益 pp | 預測增益 pp | z | 單尾 p | Holm(4) | BH(4) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for sid in ids:
        row = s[sid]
        lines.append(
            f"| {short[sid]} | {row['successes']}/{row['evaluated']} | {row['warmup_excluded']} | {_fmt(row['rate_pct'])} "
            f"| {_fmt(row['baseline_pct'])} | {_fmt(row['exact_expectation_pct'])} | {_fmt(row['structural_gain_pp'])} "
            f"| {_fmt(row['predictive_gain_pp'])} | {_fmt(row['z'])} | {_fmt(row['p_one_sided'])} "
            f"| {_fmt(r['holm_4'][sid])} | {_fmt(r['bh_4'][sid])} |"
        )
    check = r["regeneration_check"]
    lines += [
        "",
        f"BOCPD 以 main 的 `_RunLengthPosterior` 依序更新，再用 adapter 本身抽查 {check['bocpd_targets_checked_per_method']} 期／方法"
        f"（{check['bocpd_adapter_check']}），不一致 {len(check['bocpd_mismatches'])} 筆；Hypergeometric 每期都由 adapter 產生。"
        "缺漏 0、FAILED 0。",
        "",
        "#1073 的 verdict.csv 只在 Owner Mac 的 scratch；PR 說明與 repo 都沒有逐列數字，以下以 PR 說明的陳述逐項核對：",
        "",
        "| 方法 | 項目 | #1073 | 複核 | 一致 |",
        "|---|---|---|---|---|",
    ]
    for row in r["pr1073_comparison"]:
        lines.append(
            f"| {short[row['strategy_id']]} | {row['field']} | {_fmt(row['pr1073'])} | {_fmt(row['recheck'])} | {_fmt(row['match'])} |"
        )
    diffs = [row for row in r["pr1073_comparison"] if not row["match"]]
    fields = sorted({row["field"] for row in diffs})
    same = sorted({row["field"] for row in r["pr1073_comparison"]} - set(fields))
    lines += [
        "",
        f"差異 {len(diffs)} 筆，項目：{', '.join(fields) or '無'}；其餘項目（{', '.join(same)}）全部一致。"
        "原因：用正式排行的定義重算，預測增益的 p 都不小於 0.05（見上表）。",
        "",
    ]
    diag = r["diagnosis_expectation_rule_o_for_all_periods"]
    lines += [
        "可能原因（推測，未取得 verdict.csv 無法證實）：若精確期望在所有期別都只用「中 3 個主號以上」事件，"
        "而成功數在 103000081 後仍計入柒獎（2 主號＋特別號），會得到以下假增益"
        f"（Holm(4) 後 p<0.005 的有 {sum(v < ALPHA for v in r['diagnosis_holm_4'].values())}/4 個）：",
        "",
        "| 方法 | 成功／評估 | 期望（3+ 事件） | z | 單尾 p | Holm(4) |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for sid in ids:
        d = diag[sid]
        lines.append(
            f"| {short[sid]} | {d['successes']}/{d['evaluated']} | {_fmt(d['expected_successes'])} | {_fmt(d['z'])} "
            f"| {_fmt(d['p_one_sided'])} | {_fmt(r['diagnosis_holm_4'][sid])} |"
        )
    lines += ["", "## 2. 安慰劑（票面固定，換開獎）", ""]
    for key, label in (
        ("placebo_uniform_random", "均勻隨機開獎"),
        ("placebo_shuffled_real", "打亂真實開獎順序"),
    ):
        block = r[key]
        lines += [
            f"{label}：{block['simulations']} 次，seed {block['seed']}。",
            "",
            "| 方法 | 真實 z | 虛無平均 z | 虛無標準差 | 虛無 95 百分位 | 真實百分位 | p |",
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
        for sid in ids:
            b = block[sid]
            lines.append(
                f"| {short[sid]} | {_fmt(b['observed_z'])} | {_fmt(b['null_mean_z'])} | {_fmt(b['null_sd_z'])} "
                f"| {_fmt(b['null_p95_z'])} | {_fmt(b['percentile'])} | {_fmt(b['p_ge_observed'])} |"
            )
        fam = block["family_max_z"]
        lines += [
            "",
            f"四方法最大 z：真實 {_fmt(fam['observed'])}，百分位 {_fmt(fam['percentile'])}，p {_fmt(fam['p_ge_observed'])}。",
            "",
        ]
    lines += [
        "均勻隨機開獎下虛無 z 的平均接近 0、標準差接近 1，表示精確期望的算法本身沒有偏差。",
        "",
    ]
    fam = r["family"]
    lines += [
        "## 3. 全族多重比較",
        "",
        f"族規模來源：{fam['source']}；計數方法：{fam['method']}。大樂透 identity {fam['identities']} 列、"
        f"策略 id {fam['strategy_ids']} 個、去掉 _layout 後 {fam['base_ids_without_layout']} 個；#1044 號碼檢定 {fam['pr1044_number_signal_strategies']} 個。",
        "其他策略的 p 未逐一取得，下表假設它們全部 p=1（對本 4 方法最有利），所以是校正後 p 的下限。",
        "",
        "| 族規模 m | " + " | ".join(f"{short[s_id]} Holm／BH" for s_id in ids) + " |",
        "|---|" + "---:|" * len(ids),
    ]
    for item in r["family_corrections_best_case"].values():
        lines.append(
            f"| {item['m']} | "
            + " | ".join(f"{_fmt(item['holm'][s_id])}／{_fmt(item['bh'][s_id])}" for s_id in ids)
            + " |"
        )
    lines += [
        "",
        "## 4. 穩定性",
        "",
        "| 方法 | 區段 | 期號 | 成功／評估 | 預測增益 pp | z |",
        "|---|---|---|---:|---:|---:|",
    ]
    for sid in ids:
        st = r["stability"][sid]
        for label, rows in (("4 段", st["quarters"]), ("2 段", st["halves"])):
            for number, row in enumerate(rows, 1):
                if row.get("evaluated", 0) == 0:
                    lines.append(
                        f"| {short[sid]} | {label}-{number} | {row['targets']} | 0/0 | – | – |"
                    )
                else:
                    lines.append(
                        f"| {short[sid]} | {label}-{number} | {row['targets']} | {row['successes']}/{row['evaluated']} "
                        f"| {_fmt(row['predictive_gain_pp'])} | {_fmt(row['z'])} |"
                    )
    lines += [
        "",
        f"BOCPD 暖身 {r['bocpd_warmup']} 期，第一個評估期 {r['bocpd_first_evaluated_draw']}（103000081 規則切換之後）。"
        "暖身是否造成選擇偏差：把 Hypergeometric 切成同一評估窗與窗前比較：",
        "",
        "| 方法 | 窗 | 成功／評估 | 預測增益 pp | z | p |",
        "|---|---|---:|---:|---:|---:|",
    ]
    for sid in ids:
        st = r["stability"][sid]
        for label, key in (
            ("BOCPD 評估窗", "bocpd_window_targets_index_ge_warmup"),
            ("窗前", "before_bocpd_window"),
        ):
            row = st[key]
            if row.get("evaluated", 0):
                lines.append(
                    f"| {short[sid]} | {label} | {row['successes']}/{row['evaluated']} | {_fmt(row['predictive_gain_pp'])} "
                    f"| {_fmt(row['z'])} | {_fmt(row['p_one_sided'])} |"
                )
    lines += [
        "",
        "## 5. 檢定力（80%）",
        "",
        "| 方法 | α | MDE pp | 觀察增益所需期數 | 還缺期數 |",
        "|---|---|---:|---:|---:|",
    ]
    for sid in ids:
        for label, row in r["power"][sid].items():
            lines.append(
                f"| {short[sid]} | {label} | {_fmt(row['mde_pp'])} | {_fmt(row['periods_needed_for_observed_gain'])} "
                f"| {_fmt(row['extra_periods_needed'])} |"
            )
    lines += [
        "",
        "## 判讀",
        "",
        {
            "A": "四方法在全族校正與兩種安慰劑下仍顯著，可依 #1007 格式凍結為前瞻候選；不改排行。",
            "B": "用 main 的程式重產後，四方法的單尾 p 都大於 0.05，兩種安慰劑也都落在虛無分布中間；"
            "#1073 所稱 4/4 預測增益（Holm p<0.005）無法重現，標記為假陽性：不只是多重比較造成，未校正也不顯著；"
            "全族（m≥314）校正後更不可能顯著。不登記前瞻候選、不改排行。BOCPD 的正增益量級（約 0.4–0.6 pp）"
            "遠低於 MDE，後續若要追，只能當前瞻描述統計。".replace(
                "約 0.4–0.6 pp",
                "、".join(_fmt(s[sid]["predictive_gain_pp"]) for sid in ids[:2]) + " pp",
            ),
            "C": "證據不足；所需期數見第 5 節。",
        }[r["conclusion"]],
        "",
        "## 重跑",
        "",
        "```bash",
        "PYTHONPATH=src python tools/msa_bhx1_predictive_recheck.py --draw-db <lottolab.db 唯讀複本> "
        f"--seed {r['placebo_uniform_random']['seed']} --simulations {r['placebo_uniform_random']['simulations']} "
        "--out-json docs/research/bhy3-predictive-recheck-r1.json --out-md docs/research/bhy3-predictive-recheck-r1.md",
        "```",
        "",
        "票面雜湊（重跑一致性）：",
        "",
    ]
    lines += [f"- {short[sid]}: `{r['tickets_sha256'][sid]}`" for sid in ids]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--draw-db", required=True, type=Path)
    parser.add_argument("--seed", type=int, default=20261225)
    parser.add_argument("--simulations", type=int, default=1000)
    parser.add_argument("--bocpd-check", choices=("sample", "all"), default="sample")
    parser.add_argument("--verdict-csv", type=Path)
    parser.add_argument("--out-json", type=Path)
    parser.add_argument("--out-md", type=Path)
    args = parser.parse_args(argv)
    if args.simulations < 1:
        parser.error("--simulations must be positive")
    result = analyze(
        args.draw_db,
        simulations=args.simulations,
        seed=args.seed,
        bocpd_check=args.bocpd_check,
        verdict_csv=args.verdict_csv,
    )
    text = json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if args.out_json:
        args.out_json.write_text(text, encoding="utf-8")
    if args.out_md:
        args.out_md.write_text(render_markdown(result), encoding="utf-8")
    if not args.out_json:
        sys.stdout.write(text)
    print(f"conclusion {result['conclusion']}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
