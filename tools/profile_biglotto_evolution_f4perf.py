"""Profile the frozen v0.5 Big Lotto evolution adapter and an isolated cache prototype.

This tool is research-only. It does not change the registered adapter or read any
historical database. The prototype keeps a per-fit cache of development metrics
for identical candidate identities and sample counts.
"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import argparse
import gc
import hashlib
import json
import statistics
import time
import tracemalloc
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from random import Random
from typing import Literal, cast

from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters import biglotto_batch16 as legacy
from lottolab.strategies.adapters.base import CausalDrawRow
from lottolab.strategies.adapters.biglotto_evolution_any_prize import (
    BigLottoAnyPrizeEvolutionAdapter,
    PrizeHistoryRow,
    _AnyPrizeDevelopmentEngine,
    _candidate_identity,
    _evaluate_any_prize,
)
from lottolab.strategies.adapters.biglotto_evolution_strict import DevelopmentPredictionFailure


@dataclass(frozen=True, slots=True)
class _CachedFailure:
    reason: str


type _MetricResult = legacy._EvoMetrics | _CachedFailure


class _CachedAnyPrizeDevelopmentEngine(_AnyPrizeDevelopmentEngine):
    """Same seeded/pruned evolution engine with per-fit candidate metric reuse."""

    def __init__(
        self, draws: list[list[int]], specials: tuple[int, ...], seed: int = 42
    ) -> None:
        super().__init__(draws, specials, seed)
        self._metric_cache: dict[tuple[str, int], _MetricResult] = {}
        self.cache_hits = 0
        self.cache_misses = 0

    def evaluate_population(self, n_test: int = legacy._EVOLUTION_N_TEST) -> None:
        self.results = []
        rejected: set[str] = set()
        for candidate in self.population:
            identity = _candidate_identity(candidate)
            if identity in rejected:
                continue
            key = (identity, n_test)
            cached = self._metric_cache.get(key)
            if cached is None:
                self.cache_misses += 1
                try:
                    metrics = _evaluate_any_prize(candidate, self.draws, self.specials, n_test)
                except DevelopmentPredictionFailure as exc:
                    cached = _CachedFailure(str(exc))
                else:
                    cached = metrics
                self._metric_cache[key] = cached
            else:
                self.cache_hits += 1
            try:
                if isinstance(cached, _CachedFailure):
                    raise DevelopmentPredictionFailure(cached.reason)
                metrics = cached
            except DevelopmentPredictionFailure as exc:
                rejected.add(identity)
                self.development_failures[str(exc)] += 1
                continue
            result = legacy._EvoResult(
                name=candidate.name,
                strategy_ref=candidate,
                relative_random_edge=metrics.edge_ge3,
                hit_ge3=metrics.hit_ge3,
                leakage_flag=metrics.leakage_flag,
                hits_array=metrics.hits_array,
            )
            self.results.append(result)
            if result.relative_random_edge > 0.001 and not metrics.leakage_flag:
                self.hof_hits[self._strategy_key(candidate)] = metrics.hits_array
        if rejected:
            self.population = [
                candidate
                for candidate in self.population
                if _candidate_identity(candidate) not in rejected
            ]
            self.results = [
                result
                for result in self.results
                if _candidate_identity(result.strategy_ref) not in rejected
            ]
            self.hall_of_fame = [
                result
                for result in self.hall_of_fame
                if _candidate_identity(result.strategy_ref) not in rejected
            ]


def _fit_cached_candidates(
    development: tuple[CausalDrawRow, ...], adapter: ProfiledAdapter
) -> tuple[legacy._EvoStrategy, ...]:
    rows = cast(tuple[PrizeHistoryRow, ...], development)
    specials: list[int] = []
    for row in rows:
        special = row.special_number
        if type(special) is not int:
            raise ValueError("missing development special number")
        specials.append(special)
    engine = _CachedAnyPrizeDevelopmentEngine(
        [list(row.numbers) for row in rows], tuple(specials), seed=42
    )
    engine.initialize()
    for _ in range(10):
        engine.evolve_one_generation()
    adapter.last_development_failures = dict(engine.development_failures)
    adapter.last_prototype_cache_hits = engine.cache_hits
    adapter.last_prototype_cache_misses = engine.cache_misses
    candidates = [result.strategy_ref for result in engine.hall_of_fame] or list(engine.population)
    unique: dict[str, legacy._EvoStrategy] = {}
    for candidate in candidates:
        unique.setdefault(_candidate_identity(candidate), candidate)
    return tuple(unique.values())


@dataclass(slots=True)
class _Profile:
    development_seconds: float = 0.0
    validation_seconds: float = 0.0
    ticket_and_wrapper_seconds: float = 0.0
    uncached_total_seconds: float = 0.0
    fit_calls: int = 0
    validation_candidates: int = 0
    validation_failure_count: int = 0
    validation_prediction_calls_upper_bound: int = 0
    candidate_count: int = 0
    exact_history_cache_hits: int = 0
    prototype_metric_cache_hits: int = 0
    prototype_metric_cache_misses: int = 0
    score_trace: tuple[tuple[int, int, str], ...] = ()
    development_failures: dict[str, int] | None = None


class ProfiledAdapter(BigLottoAnyPrizeEvolutionAdapter):
    """Instrument adapter calls while keeping the registered implementation intact."""

    def __init__(self, *, prototype: bool) -> None:
        super().__init__()
        self.prototype = prototype
        self.profile = _Profile()
        self.last_prototype_cache_hits = 0
        self.last_prototype_cache_misses = 0

    def _fit_candidates(
        self, development: tuple[CausalDrawRow, ...]
    ) -> tuple[legacy._EvoStrategy, ...]:
        started = time.perf_counter()
        self.profile.fit_calls += 1
        if self.prototype:
            candidates = _fit_cached_candidates(development, self)
        else:
            candidates = super()._fit_candidates(development)
        self.profile.development_seconds += time.perf_counter() - started
        self.profile.candidate_count = len(candidates)
        self.profile.prototype_metric_cache_hits += self.last_prototype_cache_hits
        self.profile.prototype_metric_cache_misses += self.last_prototype_cache_misses
        self.profile.development_failures = dict(self.last_development_failures)
        return candidates

    def _validation_scores(
        self,
        history: tuple[CausalDrawRow, ...],
        candidates: tuple[legacy._EvoStrategy, ...],
    ) -> tuple[tuple[int, int, str, legacy._EvoStrategy], ...]:
        started = time.perf_counter()
        scores = super()._validation_scores(history, candidates)
        self.profile.validation_seconds += time.perf_counter() - started
        self.profile.validation_candidates += len(candidates)
        self.profile.validation_failure_count += len(candidates) - len(scores)
        self.profile.validation_prediction_calls_upper_bound += len(candidates) * 50
        self.profile.score_trace = tuple(
            (wins, secondary, identity) for wins, secondary, identity, _ in scores
        )
        return scores

    def _predict_all(
        self, history: tuple[CausalDrawRow, ...], lottery_type: LotteryType
    ) -> tuple[tuple[int, ...], ...]:
        cache_hit = history == self._cached_history and self._cached_portfolio is not None
        if cache_hit:
            self.profile.exact_history_cache_hits += 1
        development_before = self.profile.development_seconds
        validation_before = self.profile.validation_seconds
        started = time.perf_counter()
        predictions = super()._predict_all(history, lottery_type)
        elapsed = time.perf_counter() - started
        if not cache_hit:
            development = self.profile.development_seconds - development_before
            validation = self.profile.validation_seconds - validation_before
            self.profile.uncached_total_seconds += elapsed
            self.profile.ticket_and_wrapper_seconds += max(0.0, elapsed - development - validation)
        return predictions


def synthetic_history(length: int = 651) -> tuple[PrizeHistoryRow, ...]:
    """Produce a deterministic, valid history without reading project data."""
    rng = Random(20261227)
    first_day = date(2000, 1, 1)
    result: list[PrizeHistoryRow] = []
    for index in range(length):
        numbers = rng.sample(range(1, 50), 7)
        result.append(
            PrizeHistoryRow(
                str(100000001 + index),
                (first_day + timedelta(days=3 * index)).isoformat(),
                tuple(sorted(numbers[:6])),
                numbers[6],
            )
        )
    return tuple(result)


def load_selection_history(path: Path) -> tuple[tuple[PrizeHistoryRow, ...], str]:
    """Load only the sanitized rows emitted by the main checkout bounded reader."""
    raw_payload: object = json.loads(path.read_text(encoding="utf-8"))
    raw_payload = json.loads(json.dumps(raw_payload))
    if not isinstance(raw_payload, dict):
        raise ValueError("selection history must be an object")
    payload = cast(dict[str, object], raw_payload)
    if payload.get("lottery_type") != "BIG_LOTTO":
        raise ValueError("selection history must identify BIG_LOTTO")
    raw_rows_value = payload.get("rows")
    if not isinstance(raw_rows_value, list):
        raise ValueError("selection history rows must be a list")
    raw_rows = cast(list[object], raw_rows_value)
    rows: list[PrizeHistoryRow] = []
    for raw in raw_rows:
        if not isinstance(raw, dict):
            raise ValueError("selection history row must be an object")
        row = cast(dict[str, object], raw)
        draw = row.get("draw")
        draw_date = row.get("date")
        numbers = row.get("numbers")
        special = row.get("special_number")
        if (
            type(draw) is not str
            or type(draw_date) is not str
            or type(numbers) is not list
            or not all(type(number) is int for number in cast(list[object], numbers))
            or type(special) is not int
        ):
            raise ValueError("selection history row fields are invalid")
        rows.append(
            PrizeHistoryRow(
                draw,
                draw_date,
                tuple(cast(list[int], numbers)),
                special,
            )
        )
    canonical = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return tuple(rows), digest


def _timed_call(
    adapter: ProfiledAdapter, history: tuple[PrizeHistoryRow, ...]
) -> dict[str, object]:
    gc.collect()
    tracemalloc.start()
    started = time.perf_counter()
    tickets = adapter.get_bets(history, LotteryType.BIG_LOTTO)
    elapsed = time.perf_counter() - started
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    profile = adapter.profile
    return {
        "elapsed_seconds": elapsed,
        "peak_traced_bytes": peak,
        "tickets": tickets,
        "profile": {
            "fit_calls": profile.fit_calls,
            "candidate_count": profile.candidate_count,
            "validation_candidates": profile.validation_candidates,
            "validation_failure_count": profile.validation_failure_count,
            "validation_prediction_calls_upper_bound": (
                profile.validation_prediction_calls_upper_bound
            ),
            "development_seconds": profile.development_seconds,
            "validation_seconds": profile.validation_seconds,
            "ticket_and_wrapper_seconds": profile.ticket_and_wrapper_seconds,
            "uncached_total_seconds": profile.uncached_total_seconds,
            "exact_history_cache_hits": profile.exact_history_cache_hits,
            "prototype_metric_cache_hits": profile.prototype_metric_cache_hits,
            "prototype_metric_cache_misses": profile.prototype_metric_cache_misses,
            "score_trace": [list(score) for score in profile.score_trace],
            "development_failures": dict(profile.development_failures or {}),
        },
    }


def _median(values: list[float]) -> float:
    return round(statistics.median(values), 6)


def _profile_difference(first: dict[str, object], other: dict[str, object]) -> str | None:
    first_profile = cast(dict[str, object], first["profile"])
    other_profile = cast(dict[str, object], other["profile"])
    for field in ("score_trace", "development_failures", "validation_failure_count"):
        if first_profile.get(field) != other_profile.get(field):
            return f"profile.{field}"
    return None


def _repetition_difference(first: dict[str, object], other: dict[str, object]) -> str | None:
    if first.get("tickets") != other.get("tickets"):
        return "tickets"
    return _profile_difference(first, other)


def _validate_benchmark_inputs(
    prefix_lengths: tuple[int, ...], repeats: int, history_length: int | None = None
) -> None:
    if repeats < 3:
        raise ValueError("repeats must be at least 3")
    if len(prefix_lengths) < 3 or any(length < 551 for length in prefix_lengths):
        raise ValueError("at least three prefix lengths of 551 or more are required")
    if len(set(prefix_lengths)) != len(prefix_lengths):
        raise ValueError("prefix lengths must be unique")
    if history_length is not None and max(prefix_lengths) > history_length:
        raise ValueError("prefix length exceeds available history rows")


def _run_group(
    history: tuple[PrizeHistoryRow, ...], *, prototype: bool, repeats: int
) -> dict[str, object]:
    cold: list[dict[str, object]] = []
    warm_adapter: ProfiledAdapter | None = None
    for index in range(repeats):
        adapter = ProfiledAdapter(prototype=prototype)
        cold.append(_timed_call(adapter, history))
        if index == 0:
            warm_adapter = adapter
    if warm_adapter is None:
        raise ValueError("at least one cold repetition is required")
    warm: list[dict[str, object]] = [
        _timed_call(warm_adapter, history) for _ in range(repeats)
    ]
    first = cold[0]
    first_tickets = cast(tuple[tuple[int, ...], ...], first["tickets"])
    all_repetitions = [*cold, *warm]
    ticket_equivalent = all(item["tickets"] == first_tickets for item in all_repetitions)
    first_difference = None
    profile_difference = None
    for phase, phase_runs in (("cold", cold), ("warm", warm)):
        for index, item in enumerate(phase_runs):
            difference = _repetition_difference(first, item)
            if difference is not None and first_difference is None:
                first_difference = f"{phase}[{index}].{difference}"
            difference = _profile_difference(first, item)
            if difference is not None and profile_difference is None:
                profile_difference = f"{phase}[{index}].{difference}"
        if first_difference is not None and profile_difference is not None:
            break
    first_profile = cast(dict[str, object], first["profile"])
    return {
        "cold_median_seconds": _median(
            [cast(float, item["elapsed_seconds"]) for item in cold]
        ),
        "cold_peak_traced_bytes": max(
            cast(int, item["peak_traced_bytes"]) for item in cold
        ),
        "cold_fit_calls_median": int(
            statistics.median(
                cast(
                    int,
                    cast(dict[str, object], item["profile"])["fit_calls"],
                )
                for item in cold
            )
        ),
        "cold_development_median_seconds": _median(
            [
                cast(float, cast(dict[str, object], item["profile"])["development_seconds"])
                for item in cold
            ]
        ),
        "cold_validation_median_seconds": _median(
            [
                cast(float, cast(dict[str, object], item["profile"])["validation_seconds"])
                for item in cold
            ]
        ),
        "cold_ticket_and_wrapper_median_seconds": _median(
            [
                cast(
                    float,
                    cast(dict[str, object], item["profile"])["ticket_and_wrapper_seconds"],
                )
                for item in cold
            ]
        ),
        "candidate_count": first_profile["candidate_count"],
        "validation_candidate_count": first_profile["validation_candidates"],
        "validation_failure_count": first_profile["validation_failure_count"],
        "validation_prediction_calls_upper_bound": first_profile[
            "validation_prediction_calls_upper_bound"
        ],
        "prototype_metric_cache_hits": first_profile["prototype_metric_cache_hits"],
        "prototype_metric_cache_misses": first_profile["prototype_metric_cache_misses"],
        "warm_median_seconds": _median(
            [cast(float, item["elapsed_seconds"]) for item in warm]
        ),
        "warm_peak_traced_bytes": max(
            cast(int, item["peak_traced_bytes"]) for item in warm
        ),
        "warm_exact_history_cache_hits": warm_adapter.profile.exact_history_cache_hits,
        "ticket_equivalent": ticket_equivalent,
        "profile_equivalent": profile_difference is None,
        "repetition_equivalent": ticket_equivalent and first_difference is None,
        "first_repetition_difference": first_difference,
        "cold_repetitions": cold,
        "warm_repetitions": warm,
        "ticket_signature": [list(ticket) for ticket in first_tickets],
        "score_trace": first_profile["score_trace"],
        "development_failures": first_profile["development_failures"],
    }


def run_benchmark(
    prefix_lengths: tuple[int, ...],
    repeats: int,
    history: tuple[PrizeHistoryRow, ...] | None = None,
    *,
    mode: Literal["baseline", "compare"] = "baseline",
    history_source: str = "fixed deterministic synthetic history, seed 20261227",
    history_digest: str | None = None,
) -> dict[str, object]:
    _validate_benchmark_inputs(prefix_lengths, repeats)
    if history is None:
        history = synthetic_history(max(prefix_lengths))
    _validate_benchmark_inputs(prefix_lengths, repeats, len(history))
    results: dict[str, object] = {}
    equivalence: dict[str, bool] = {}
    for length in prefix_lengths:
        print(
            json.dumps({"event": "prefix-start", "history_length": length}),
            flush=True,
        )
        prefix = history[:length]
        baseline = _run_group(prefix, prototype=False, repeats=repeats)
        if mode == "baseline":
            results[str(length)] = {
                "history_length": length,
                "development_length": length - 50,
                "holdout_length": 50,
                "baseline": baseline,
            }
            print(
                json.dumps({
                    "event": "prefix-complete",
                    "history_length": length,
                    "development_median_seconds": baseline[
                        "cold_development_median_seconds"
                    ],
                    "validation_median_seconds": baseline[
                        "cold_validation_median_seconds"
                    ],
                    "ticket_and_wrapper_median_seconds": baseline[
                        "cold_ticket_and_wrapper_median_seconds"
                    ],
                }),
                flush=True,
            )
            continue
        prototype = _run_group(prefix, prototype=True, repeats=repeats)
        baseline_cold = cast(list[dict[str, object]], baseline["cold_repetitions"])
        baseline_warm = cast(list[dict[str, object]], baseline["warm_repetitions"])
        prototype_cold = cast(list[dict[str, object]], prototype["cold_repetitions"])
        prototype_warm = cast(list[dict[str, object]], prototype["warm_repetitions"])
        reference = baseline_cold[0]
        differences: list[str] = []
        for group_name, runs, start_index in (
            ("baseline.cold", baseline_cold[1:], 1),
            ("baseline.warm", baseline_warm, 0),
            ("prototype.cold", prototype_cold, 0),
            ("prototype.warm", prototype_warm, 0),
        ):
            for offset, item in enumerate(runs):
                difference = _repetition_difference(reference, item)
                if difference is not None:
                    differences.append(f"{group_name}[{start_index + offset}].{difference}")
        same = (
            cast(bool, baseline["repetition_equivalent"])
            and cast(bool, prototype["repetition_equivalent"])
            and not differences
        )
        equivalence[str(length)] = same
        results[str(length)] = {
            "history_length": length,
            "development_length": length - 50,
            "holdout_length": 50,
            "baseline": baseline,
            "prototype": prototype,
            "cold_speedup": round(
                cast(float, baseline["cold_median_seconds"])
                / cast(float, prototype["cold_median_seconds"]),
                4,
            ),
            "warm_speedup": round(
                cast(float, baseline["warm_median_seconds"])
                / max(cast(float, prototype["warm_median_seconds"]), 1e-9),
                4,
            ),
            "bitwise_equivalent": same,
            "first_equivalence_difference": differences[0] if differences else None,
        }
        prefix_result = cast(dict[str, object], results[str(length)])
        print(
            json.dumps({
                "event": "prefix-complete",
                "history_length": length,
                "bitwise_equivalent": same,
                "cold_speedup": prefix_result["cold_speedup"],
                "warm_speedup": prefix_result["warm_speedup"],
            }),
            flush=True,
        )
    return {
        "protocol": {
            "benchmark_mode": mode,
            "adapter": "BigLottoAnyPrizeEvolutionAdapter v0.5",
            "seed": 42,
            "population": 80,
            "generation_loops": 10,
            "internal_holdout": 50,
            "selection_rule": (
                "original adapter candidate generation, score, prune, order, validity "
                "and failure rules"
            ),
            "prototype_cache_scope": (
                "one _fit_candidates invocation; key is full candidate identity and n_test"
            ),
            "measurement": (
                "perf_counter with tracemalloc Python allocation peak; cold creates a "
                "new adapter; warm repeats the exact history on one adapter"
            ),
            "repeats_per_condition": repeats,
            "history_source": history_source,
            "history_sha256_canonical_payload": history_digest,
            "target_draw_included": False,
        },
        "prefix_results": results,
        "all_prefixes_bitwise_equivalent": (
            all(equivalence.values()) if mode == "compare" else None
        ),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--history-json", type=Path)
    parser.add_argument("--mode", choices=("baseline", "compare"), default="baseline")
    parser.add_argument("--prefix-lengths", type=int, nargs="+", default=(551, 601, 651))
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    try:
        _validate_benchmark_inputs(tuple(args.prefix_lengths), args.repeats)
    except ValueError as exc:
        parser.error(str(exc))
    if args.history_json is None:
        report = run_benchmark(
            tuple(args.prefix_lengths), args.repeats, mode=args.mode
        )
    else:
        history, digest = load_selection_history(args.history_json)
        report = run_benchmark(
            tuple(args.prefix_lengths),
            args.repeats,
            history,
            mode=args.mode,
            history_source="bounded BIG_LOTTO selection-only replay source",
            history_digest=digest,
        )
    report = json.loads(json.dumps(report))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps({
        "output": str(args.output),
        "all_prefixes_bitwise_equivalent": report["all_prefixes_bitwise_equivalent"],
        "benchmark_mode": args.mode,
        "prefix_lengths": args.prefix_lengths,
        "repeats": args.repeats,
    }, ensure_ascii=False))
    if args.mode == "baseline":
        return 0
    return 0 if report["all_prefixes_bitwise_equivalent"] is True else 1


if __name__ == "__main__":
    raise SystemExit(main())
