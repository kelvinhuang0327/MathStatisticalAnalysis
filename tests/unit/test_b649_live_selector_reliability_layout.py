"""Synthetic acceptance for causal reliability ranking and separate S1 layouts."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from fractions import Fraction
from typing import cast

import pytest

from lottolab.application.b649_next_undrawn_forecast import (
    ForecastRequest,
    PreparedForecast,
    native_generation_config,
    prepare_forecast,
)
from lottolab.application.replay_official_ranking import (
    RankingPeriod,
    exact_portfolio_probability,
    iid_period_probability,
)
from lottolab.application.win_rate_multiple_comparison import holm_adjust
from lottolab.application.win_rate_reliability import (
    PredictiveGain,
    predictive_gain_from_periods,
    shrink_predictive_gains,
)
from lottolab.domain.b649_next_undrawn_forecast import (
    ForecastContractError,
    GenerationConfig,
    ObservationStatus,
    ReplayObservation,
    TicketSet,
    history_ref,
    rational_payload,
)
from lottolab.domain.draws import LotteryType
from lottolab.domain.exact_native_replay import Draw
from lottolab.domain.prize_evaluation import evaluate_lottery_prize
from lottolab.domain.prospective_observer import (
    ObservationTarget,
    ProducerDependency,
    ProducerFingerprint,
)
from lottolab.domain.strategies import LifecycleStatus, ResponseShape, StrategyDescriptor

TICKET_ONE = (1, 2, 3, 4, 5, 6)
TICKET_TWO = (7, 8, 9, 10, 11, 12)
PORTFOLIOS: dict[str, TicketSet] = {
    "duplicate_strategy": (TICKET_ONE, TICKET_ONE),
    "spread_strategy": (TICKET_ONE, TICKET_TWO),
}


def _descriptor(strategy_id: str) -> StrategyDescriptor:
    return StrategyDescriptor(
        strategy_id,
        strategy_id,
        "fixture-v1",
        (LotteryType.BIG_LOTTO,),
        LifecycleStatus.ONLINE,
        True,
        "fixture:ticket_snapshot",
        min_history=1,
        response_shape=ResponseShape.PORTFOLIO,
        native_ticket_count=2,
    )


def _request() -> ForecastRequest:
    results = (
        ((1, 2, 3, 4, 5, 6), 7),
        ((1, 2, 3, 4, 5, 6), 7),
        ((20, 21, 22, 23, 24, 25), 26),
        ((7, 8, 9, 10, 20, 21), 22),
        ((20, 21, 22, 23, 24, 25), 26),
        ((1, 2, 3, 4, 5, 6), 7),
    )
    history = tuple(
        Draw(
            f"{115000080 + index:09d}",
            date(2099, 1, 1) + timedelta(days=index),
            main,
            special,
        )
        for index, (main, special) in enumerate(results)
    )
    catalog = tuple(_descriptor(strategy_id) for strategy_id in PORTFOLIOS)
    configs = tuple(native_generation_config(descriptor, history) for descriptor in catalog)
    producer = ProducerFingerprint.create(
        producer_id="fixture-producer",
        producer_version="fixture-v1",
        dependencies=(ProducerDependency("fixture://producer", "a" * 64, "fixture code"),),
    )
    observations: list[ReplayObservation] = []
    for descriptor in catalog:
        for index, draw in enumerate(history):
            if index < descriptor.min_history:
                continue
            observations.append(
                ReplayObservation(
                    descriptor.strategy_id,
                    descriptor.version,
                    descriptor.native_ticket_count,
                    draw.draw_number,
                    draw.draw_date,
                    history_ref(history[:index]).history_sha256,
                    native_generation_config(descriptor, history[:index]).sha256,
                    ObservationStatus.EVALUATED,
                    PORTFOLIOS[descriptor.strategy_id],
                    producer_fingerprint=producer.digest,
                )
            )
    return ForecastRequest(
        ObservationTarget(LotteryType.BIG_LOTTO, "115000086", date(2099, 1, 7)),
        history,
        history_ref(history),
        "b" * 64,
        catalog,
        configs,
        tuple(observations),
        producer,
        fixture_only=True,
    )


class _Generator:
    def generate(
        self,
        descriptor: StrategyDescriptor,
        config: GenerationConfig,
        history: tuple[Draw, ...],
    ) -> TicketSet:
        del config, history
        return PORTFOLIOS[descriptor.strategy_id]


def _bucket(prepared: PreparedForecast, k: int) -> dict[str, object]:
    payload = prepared.bundle.payload()
    buckets = cast(list[dict[str, object]], payload["buckets"])
    return next(bucket for bucket in buckets if bucket["native_k"] == k)


def _periods(request: ForecastRequest, strategy_id: str) -> list[RankingPeriod]:
    observations = {
        observation.draw_number: observation
        for observation in request.observations
        if observation.strategy_id == strategy_id
    }
    periods: list[RankingPeriod] = []
    for draw in request.history[1:]:
        tickets = observations[draw.draw_number].tickets
        assert tickets is not None
        success = any(
            evaluate_lottery_prize(
                lottery_type=LotteryType.BIG_LOTTO,
                predicted_main_numbers=ticket,
                predicted_special_number=None,
                winning_main_numbers=draw.main_numbers,
                winning_special_number=draw.special_number,
            ).is_winner
            for ticket in tickets
        )
        periods.append(
            RankingPeriod(
                target_draw_id=draw.draw_number,
                target_draw_date=draw.draw_date.isoformat(),
                status="EVALUATED",
                success=success,
                ticket_count=len(tickets),
                exact_expectation=exact_portfolio_probability(tickets),
            )
        )
    return periods


def _selection_evidence(bucket: dict[str, object], strategy_id: str) -> dict[str, object]:
    candidates = cast(list[dict[str, object]], bucket["candidates"])
    candidate = next(row for row in candidates if row["strategy_id"] == strategy_id)
    return cast(dict[str, object], candidate["selection_evidence"])


def test_exact_dual_gains_reliability_holm_and_shrinkage_match_library_apis() -> None:
    request = _request()
    bucket = _bucket(prepare_forecast(request, _Generator()), 2)
    strategy_id = "duplicate_strategy"
    evidence = _selection_evidence(bucket, strategy_id)
    periods = _periods(request, strategy_id)
    reliability = predictive_gain_from_periods(periods)
    assert reliability is not None
    expected_structure = sum(
        (period.exact_expectation for period in periods if period.exact_expectation is not None),
        Fraction(),
    ) / len(periods)
    random_baseline = iid_period_probability("BIG_LOTTO", 2)
    assert random_baseline is not None
    actual_rate = Fraction(sum(period.success is True for period in periods), len(periods))

    assert evidence["evaluated_periods"] == 5
    assert evidence["success_periods"] == 2
    assert evidence["random_expected_hit_rate"] == rational_payload(random_baseline)
    assert evidence["exact_structure_expected_hit_rate"] == rational_payload(expected_structure)
    assert evidence["structural_gain"] == rational_payload(expected_structure - random_baseline)
    assert evidence["actual_hit_rate"] == rational_payload(actual_rate)
    assert evidence["predictive_gain"] == rational_payload(actual_rate - expected_structure)
    assert evidence["predictive_gain_p_value"] == reliability.p_value
    ci_low, ci_high = reliability.rate_interval
    assert evidence["predictive_gain_ci_low"] == pytest.approx(ci_low - float(expected_structure))
    assert evidence["predictive_gain_ci_high"] == pytest.approx(ci_high - float(expected_structure))

    ids = sorted(PORTFOLIOS)
    group_reliability = [predictive_gain_from_periods(_periods(request, item)) for item in ids]
    assert all(item is not None for item in group_reliability)
    valid_reliability = cast(list[PredictiveGain], group_reliability)
    expected_holm = holm_adjust([item.p_value for item in valid_reliability])
    expected_shrunk = shrink_predictive_gains(list(zip(ids, valid_reliability, strict=True)))
    candidate_rank = ids.index(strategy_id)
    assert evidence["predictive_gain_p_holm"] == expected_holm[candidate_rank]
    assert evidence["predictive_gain_shrunk"] == expected_shrunk[candidate_rank].shrunk_gain
    expected_scores = {
        item: (
            expected_shrunk[index].shrunk_gain,
            expected_holm[index],
            valid_reliability[index].gain,
        )
        for index, item in enumerate(ids)
    }
    expected_robust_order = sorted(
        ids,
        key=lambda item: (
            -expected_scores[item][0],
            expected_scores[item][1],
            -expected_scores[item][2],
            item,
        ),
    )
    assert bucket["robust_ranked_strategy_ids"] == expected_robust_order
    for rank, item in enumerate(expected_robust_order, 1):
        assert _selection_evidence(bucket, item)["robust_rank"] == rank


def test_future_observation_is_rejected_and_cutoff_ranking_is_deterministic() -> None:
    request = _request()
    first = _bucket(prepare_forecast(request, _Generator()), 2)
    repeated = _bucket(prepare_forecast(request, _Generator()), 2)
    assert first["robust_ranked_strategy_ids"] == repeated["robust_ranked_strategy_ids"]
    for strategy_id in PORTFOLIOS:
        first_evidence = _selection_evidence(first, strategy_id)
        repeated_evidence = _selection_evidence(repeated, strategy_id)
        assert first_evidence["predictive_gain_shrunk"] == repeated_evidence[
            "predictive_gain_shrunk"
        ]

    future = replace(request.observations[0], draw_number="115000086")
    with pytest.raises(
        ForecastContractError,
        match="EVIDENCE_OUTSIDE_CANONICAL_UNIVERSE_OR_CAUSAL_HISTORY",
    ):
        future_request = replace(request, observations=(*request.observations, future))
        prepare_forecast(future_request, _Generator())


def test_layout_variant_is_separate_and_restores_duplicate_ticket_coverage() -> None:
    request = _request()
    prepared = prepare_forecast(request, _Generator())
    bucket = _bucket(prepared, 2)
    duplicate_evidence = _selection_evidence(bucket, "duplicate_strategy")
    layout = cast(dict[str, object], duplicate_evidence["latest_layout_variant"])

    assert layout["status"] == "AVAILABLE"
    assert layout["identity_relation"] == "SEPARATE_STRUCTURAL_VARIANT"
    assert layout["source_strategy_id"] == "duplicate_strategy"
    assert layout["strategy_id"] == "duplicate_strategy_layout"
    assert layout["duplicate_ticket_count"] == 1
    assert layout["unique_ticket_count"] == 1
    original_probability = cast(dict[str, str], layout["original_coverage_probability"])
    layout_probability = cast(dict[str, str], layout["layout_coverage_probability"])
    delta = cast(dict[str, str], layout["coverage_probability_delta"])
    original_value = Fraction(
        int(original_probability["numerator"]), int(original_probability["denominator"])
    )
    layout_value = Fraction(
        int(layout_probability["numerator"]), int(layout_probability["denominator"])
    )
    delta_value = Fraction(int(delta["numerator"]), int(delta["denominator"]))
    assert layout_value >= original_value
    assert delta_value == layout_value - original_value
    assert delta_value > 0

    selected = cast(dict[str, object], bucket["selected"])
    selected_layout = cast(dict[str, object], bucket["selected_layout_variant"])
    assert selected["strategy_id"] == "spread_strategy"
    assert selected_layout["source_strategy_id"] == selected["strategy_id"]
    assert selected_layout["strategy_id"] == "spread_strategy_layout"
    assert bucket["tickets"] == [list(ticket) for ticket in PORTFOLIOS["spread_strategy"]]
    assert request.observations[0].tickets == PORTFOLIOS["duplicate_strategy"]
