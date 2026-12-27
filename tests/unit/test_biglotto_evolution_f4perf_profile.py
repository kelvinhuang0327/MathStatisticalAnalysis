"""Equivalence and cache-scope checks for the isolated F4PERF prototype."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from typing import cast

import pytest
from tools import profile_biglotto_evolution_f4perf as f4perf
from tools.profile_biglotto_evolution_f4perf import (
    ProfiledAdapter,
    _CachedAnyPrizeDevelopmentEngine,
    _run_group,
    run_benchmark,
    synthetic_history,
)

from lottolab.application.historical_replay_adapters import (
    BigLottoReplayAdapter,
    binding_from_implementation,
)
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw
from lottolab.strategies.adapters import biglotto_batch16 as legacy
from lottolab.strategies.adapters.base import CausalDrawRow
from lottolab.strategies.adapters.biglotto_evolution_any_prize import (
    PrizeHistoryRow,
    _AnyPrizeDevelopmentEngine,
    _candidate_identity,
    _valid_ticket,
)


class _FixedCandidate(legacy._EvoStrategy):
    def __init__(self, ticket: tuple[int, ...]) -> None:
        self.name = "f4perf-fixed"
        self.category = "test"
        self.params = {"ticket": ticket}
        self.ticket = ticket

    def predict(self, draws: list[list[int]], n_select: int = 6) -> list[int]:
        del draws
        return list(self.ticket[:n_select])


class _FailingCandidate(_FixedCandidate):
    def predict(self, draws: list[list[int]], n_select: int = 6) -> list[int]:
        del draws, n_select
        raise RuntimeError("fixed prediction failure")


def _replay_draws(rows: tuple[PrizeHistoryRow, ...]) -> tuple[ReplayDraw, ...]:
    return tuple(
        ReplayDraw(
            LotteryType.BIG_LOTTO,
            row.draw,
            date.fromisoformat(row.date),
            row.numbers,
            row.special_number,
        )
        for row in rows
    )


def _target_after(history: tuple[ReplayDraw, ...], draw_number: str) -> ReplayDraw:
    return ReplayDraw(
        LotteryType.BIG_LOTTO,
        draw_number,
        history[-1].draw_date + timedelta(days=3),
        (1, 2, 3, 4, 5, 6),
        7,
    )


def test_prototype_preserves_full_evolution_candidates_scores_failures_and_ticket_order() -> None:
    history = synthetic_history(551)
    baseline = ProfiledAdapter(prototype=False)
    prototype = ProfiledAdapter(prototype=True)

    baseline_tickets = baseline.get_bets(history, LotteryType.BIG_LOTTO)
    prototype_tickets = prototype.get_bets(history, LotteryType.BIG_LOTTO)

    assert prototype_tickets == baseline_tickets
    assert prototype.profile.score_trace == baseline.profile.score_trace
    assert prototype.profile.development_failures == baseline.profile.development_failures
    assert prototype.profile.prototype_metric_cache_hits > 0
    assert baseline.profile.prototype_metric_cache_hits == 0
    assert len(prototype_tickets) == len(baseline_tickets)
    assert all(_valid_ticket(ticket) for ticket in prototype_tickets)


def test_candidate_metric_cache_reuses_same_identity_and_isolated_per_history() -> None:
    first_draws = [[1, 2, 3, 4, 5, 6] for _ in range(501)]
    second_draws = [[44, 45, 46, 47, 48, 49] for _ in range(501)]
    specials = tuple(7 for _ in range(501))
    candidate = _FixedCandidate((1, 2, 3, 4, 5, 6))
    baseline = _AnyPrizeDevelopmentEngine(first_draws, specials, seed=42)
    prototype = _CachedAnyPrizeDevelopmentEngine(first_draws, specials, seed=42)
    baseline.population = [candidate]
    prototype.population = [candidate]

    baseline.evaluate_population()
    baseline.evaluate_population()
    prototype.evaluate_population()
    prototype.evaluate_population()

    assert prototype.cache_hits == 1
    assert prototype.cache_misses == 1
    assert [result.hits_array for result in prototype.results] == [
        result.hits_array for result in baseline.results
    ]
    assert [result.relative_random_edge for result in prototype.results] == [
        result.relative_random_edge for result in baseline.results
    ]

    other_history = _CachedAnyPrizeDevelopmentEngine(second_draws, specials, seed=42)
    other_history.population = [candidate]
    other_history.evaluate_population()
    assert other_history.cache_hits == 0
    assert other_history.cache_misses == 1
    assert other_history.results[0].hits_array != prototype.results[0].hits_array
    assert _candidate_identity(candidate) == _candidate_identity(
        other_history.results[0].strategy_ref
    )

    other_seed = _CachedAnyPrizeDevelopmentEngine(first_draws, specials, seed=43)
    other_seed.population = [candidate]
    other_seed.evaluate_population()
    assert other_seed.cache_hits == 0
    assert other_seed.cache_misses == 1

    other_cutoff = _CachedAnyPrizeDevelopmentEngine(first_draws, specials, seed=42)
    other_cutoff.population = [candidate]
    other_cutoff.evaluate_population(n_test=1)
    other_cutoff.evaluate_population(n_test=2)
    assert other_cutoff.cache_hits == 0
    assert other_cutoff.cache_misses == 2


def test_prototype_keeps_candidate_exception_classification() -> None:
    draws = [[1, 2, 3, 4, 5, 6] for _ in range(501)]
    specials = tuple(7 for _ in range(501))
    candidate = _FailingCandidate((1, 2, 3, 4, 5, 6))
    baseline = _AnyPrizeDevelopmentEngine(draws, specials, seed=42)
    prototype = _CachedAnyPrizeDevelopmentEngine(draws, specials, seed=42)
    baseline.population = [candidate]
    prototype.population = [candidate]

    baseline.evaluate_population()
    prototype.evaluate_population()

    assert dict(prototype.development_failures) == dict(baseline.development_failures)
    assert dict(prototype.development_failures) == {"PREDICTION_RuntimeError": 1}


def test_expected_count_replay_tickets_and_future_target_share_only_exact_history_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = synthetic_history(552)
    first_history = _replay_draws(rows[:551])
    next_history = _replay_draws(rows[:552])
    candidate = _FixedCandidate((1, 2, 3, 4, 5, 6))
    adapter = ProfiledAdapter(prototype=True)
    fit_calls = 0

    def fixed_fit(
        _development: tuple[CausalDrawRow, ...],
    ) -> tuple[legacy._EvoStrategy, ...]:
        nonlocal fit_calls
        fit_calls += 1
        return (candidate,)

    monkeypatch.setattr(adapter, "_fit_candidates", fixed_fit)
    binding = binding_from_implementation(adapter)
    replay = BigLottoReplayAdapter((binding,))
    target = _target_after(first_history, "200000000")

    assert replay.expected_native_ticket_count(binding.strategy, first_history, target) == 1
    first_tickets = replay.generate(binding.strategy, first_history, target)
    assert fit_calls == 1

    altered_target = replace(target, main_numbers=(10, 11, 12, 13, 14, 15), special_number=16)
    assert replay.generate(binding.strategy, first_history, altered_target) == first_tickets
    assert fit_calls == 1

    next_target = _target_after(next_history, "200000001")
    assert replay.expected_native_ticket_count(binding.strategy, next_history, next_target) == 1
    assert fit_calls == 2

    restarted = ProfiledAdapter(prototype=True)
    restart_fit_calls = 0

    def restart_fit(
        _development: tuple[CausalDrawRow, ...],
    ) -> tuple[legacy._EvoStrategy, ...]:
        nonlocal restart_fit_calls
        restart_fit_calls += 1
        return (candidate,)

    monkeypatch.setattr(restarted, "_fit_candidates", restart_fit)
    restarted_binding = binding_from_implementation(restarted)
    restarted_replay = BigLottoReplayAdapter((restarted_binding,))
    assert restarted_replay.generate(
        restarted_binding.strategy, first_history, target
    ) == first_tickets
    assert restart_fit_calls == 1


@pytest.mark.parametrize(
    ("drift_field", "expected_difference"),
    [
        ("tickets", "warm[2].tickets"),
        ("score_trace", "warm[2].profile.score_trace"),
        ("development_failures", "warm[2].profile.development_failures"),
        ("validation_failure_count", "warm[2].profile.validation_failure_count"),
    ],
)
def test_every_cold_and_warm_repetition_is_checked(
    monkeypatch: pytest.MonkeyPatch,
    drift_field: str,
    expected_difference: str,
) -> None:
    history = synthetic_history(551)
    calls = 0

    def timed_call(
        adapter: ProfiledAdapter, _history: tuple[PrizeHistoryRow, ...]
    ) -> dict[str, object]:
        nonlocal calls
        del adapter
        calls += 1
        profile: dict[str, object] = {
            "fit_calls": 1,
            "candidate_count": 1,
            "validation_candidates": 1,
            "score_trace": [[1, 0, "candidate"]],
            "development_failures": {},
            "validation_failure_count": 0,
            "validation_prediction_calls_upper_bound": 50,
            "development_seconds": 0.5,
            "validation_seconds": 0.2,
            "ticket_and_wrapper_seconds": 0.1,
            "prototype_metric_cache_hits": 0,
            "prototype_metric_cache_misses": 1,
        }
        tickets = ((1, 2, 3, 4, 5, 6),)
        if calls == 6:
            if drift_field == "tickets":
                tickets = ((2, 3, 4, 5, 6, 7),)
            else:
                profile[drift_field] = (
                    [[0, 0, "candidate"]]
                    if drift_field == "score_trace"
                    else {"PREDICTION_RuntimeError": 1}
                    if drift_field == "development_failures"
                    else 1
                )
        return {
            "elapsed_seconds": 1.0,
            "peak_traced_bytes": 10,
            "tickets": tickets,
            "profile": profile,
        }

    monkeypatch.setattr(f4perf, "_timed_call", timed_call)
    result = _run_group(history, prototype=True, repeats=3)
    assert calls == 6
    assert result["ticket_equivalent"] is (drift_field != "tickets")
    assert result["profile_equivalent"] is (drift_field == "tickets")
    assert result["repetition_equivalent"] is False
    assert result["first_repetition_difference"] == expected_difference


def test_all_identical_repetitions_pass_and_keep_independent_snapshots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    history = synthetic_history(551)

    def timed_call(
        adapter: ProfiledAdapter, _history: tuple[PrizeHistoryRow, ...]
    ) -> dict[str, object]:
        del adapter
        return {
            "elapsed_seconds": 1.0,
            "peak_traced_bytes": 10,
            "tickets": ((1, 2, 3, 4, 5, 6),),
            "profile": {
                "fit_calls": 1,
                "candidate_count": 1,
                "validation_candidates": 1,
                "score_trace": [[1, 0, "candidate"]],
                "development_failures": {},
                "validation_failure_count": 0,
                "validation_prediction_calls_upper_bound": 50,
                "development_seconds": 0.5,
                "validation_seconds": 0.2,
                "ticket_and_wrapper_seconds": 0.1,
                "prototype_metric_cache_hits": 0,
                "prototype_metric_cache_misses": 1,
            },
        }

    monkeypatch.setattr(f4perf, "_timed_call", timed_call)
    result = _run_group(history, prototype=True, repeats=3)
    assert result["repetition_equivalent"] is True
    cold = result["cold_repetitions"]
    warm = result["warm_repetitions"]
    assert isinstance(cold, list) and isinstance(warm, list)
    cold_runs = cast(list[dict[str, object]], cold)
    warm_runs = cast(list[dict[str, object]], warm)
    assert len(cold_runs) == len(warm_runs) == 3
    assert cold_runs[0] is not cold_runs[1]
    assert warm_runs[0] is not warm_runs[1]


@pytest.mark.parametrize("prefixes", [(551, 551, 601), (551, 601)])
def test_run_benchmark_rejects_duplicate_or_too_few_prefixes_before_running(
    monkeypatch: pytest.MonkeyPatch, prefixes: tuple[int, ...]
) -> None:
    def unexpected_group(
        _history: tuple[PrizeHistoryRow, ...], *, prototype: bool, repeats: int
    ) -> dict[str, object]:
        del prototype, repeats
        raise AssertionError("benchmark started before validation")

    monkeypatch.setattr(
        f4perf,
        "_run_group",
        unexpected_group,
    )
    with pytest.raises(ValueError, match=r"unique|three prefix"):
        run_benchmark(prefixes, 3, synthetic_history(max(prefixes)))


def test_baseline_mode_never_reports_equivalence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def baseline_group(
        _history: tuple[PrizeHistoryRow, ...], *, prototype: bool, repeats: int
    ) -> dict[str, object]:
        del prototype, repeats
        return {
            "cold_development_median_seconds": 1.0,
            "cold_validation_median_seconds": 1.0,
            "cold_ticket_and_wrapper_median_seconds": 1.0,
        }

    monkeypatch.setattr(
        f4perf,
        "_run_group",
        baseline_group,
    )
    result = run_benchmark((551, 601, 651), 3, synthetic_history(651), mode="baseline")
    assert result["all_prefixes_bitwise_equivalent"] is None


def test_compare_mode_rejects_late_prototype_repetition_drift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def repetition(score: int) -> dict[str, object]:
        return {
            "tickets": ((1, 2, 3, 4, 5, 6),),
            "profile": {
                "score_trace": [[score, 0, "candidate"]],
                "development_failures": {},
                "validation_failure_count": 0,
            },
        }

    def group(*, prototype: bool) -> dict[str, object]:
        cold = [repetition(1) for _ in range(3)]
        warm = [repetition(1) for _ in range(3)]
        if prototype:
            warm[2] = repetition(0)
        return {
            "cold_median_seconds": 2.0 if not prototype else 1.0,
            "warm_median_seconds": 2.0 if not prototype else 1.0,
            "ticket_signature": [[1, 2, 3, 4, 5, 6]],
            "score_trace": [[1, 0, "candidate"]],
            "development_failures": {},
            "repetition_equivalent": not prototype,
            "cold_repetitions": cold,
            "warm_repetitions": warm,
        }

    def run_group(
        _history: tuple[PrizeHistoryRow, ...], *, prototype: bool, repeats: int
    ) -> dict[str, object]:
        assert repeats == 3
        return group(prototype=prototype)

    monkeypatch.setattr(f4perf, "_run_group", run_group)
    result = run_benchmark((551, 601, 651), 3, synthetic_history(651), mode="compare")
    assert result["all_prefixes_bitwise_equivalent"] is False
    prefixes = cast(dict[str, dict[str, object]], result["prefix_results"])
    assert prefixes["551"]["bitwise_equivalent"] is False
    assert prefixes["551"]["first_equivalence_difference"] == (
        "prototype.warm[2].profile.score_trace"
    )
