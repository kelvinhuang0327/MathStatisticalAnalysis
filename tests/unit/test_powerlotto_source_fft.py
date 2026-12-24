# pyright: reportPrivateUsage=false

"""Contracts for the source-exact successors of five P638 Wave 1 strategies."""

from __future__ import annotations

import random
from datetime import date

from lottolab.application.historical_replay_adapters import (
    PowerLottoReplayAdapter,
    binding_from_p638_spec,
)
from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.application.powerlotto_source_fft_layout import (
    powerlotto_source_fft_layout_bindings,
)
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw
from lottolab.strategies.adapters import powerlotto_wave1 as wave1
from lottolab.strategies.adapters.powerlotto_source_fft import (
    POWERLOTTO_WAVE1_AND_SOURCE_FFT,
    SOURCE_FFT_STRATEGIES,
)
from lottolab.strategies.adapters.powerlotto_wave2 import WAVE2_STRATEGIES
from lottolab.strategies.catalog import production_catalog

_EXPECTED = {
    "midfreq_fourier_2bet__source_fft_v1": ("midfreq_fourier_2bet", 2, 10),
    "midfreq_fourier_mk_3bet__source_fft_v1": ("midfreq_fourier_mk_3bet", 3, 30),
    "fourier_rhythm_3bet__source_fft_v1": ("fourier_rhythm_3bet", 3, 10),
    "power_precision_3bet__source_fft_v1": ("power_precision_3bet", 3, 30),
    "pp3_freqort_4bet__source_fft_v1": ("pp3_freqort_4bet", 4, 30),
}


def _history(count: int) -> tuple[wave1.P638HistoryRow, ...]:
    rng = random.Random(20261224)
    rows: list[wave1.P638HistoryRow] = []
    for index in range(count):
        numbers = tuple(sorted(rng.sample(range(1, 39), 6)))
        rows.append(
            wave1.P638HistoryRow(
                draw=f"{index + 1:09d}",
                date=f"{2000 + index // 365:04d}-01-01",
                numbers=numbers,
                second_number=(index % 8) + 1,
            )
        )
    return tuple(rows)


def _exact_fusion(
    history: tuple[wave1.P638HistoryRow, ...],
    *,
    rank_by_combined_score: bool,
) -> tuple[int, ...]:
    midfreq = wave1._midfreq_scores(history)
    fourier = wave1._fourier_scores_exact(history, wave1._FOURIER_LONG_WINDOW)
    midfreq_ranked = sorted(range(1, 39), key=lambda number: (-midfreq[number], number))
    fourier_ranked = sorted(range(1, 39), key=lambda number: (-fourier[number], number))
    candidates = set(midfreq_ranked[:20]) & set(fourier_ranked[:20])
    if rank_by_combined_score:
        intersection = sorted(
            candidates,
            key=lambda number: -(midfreq[number] + fourier[number]),
        )
    else:
        intersection = sorted(candidates, key=lambda number: (-midfreq[number], number))
    if len(intersection) < 6:
        intersection.extend(number for number in midfreq_ranked if number not in intersection)
    return tuple(sorted(intersection[:6]))


def test_source_fft_successors_keep_separate_identities_and_full_shape() -> None:
    assert {spec.strategy_id for spec in SOURCE_FFT_STRATEGIES} == set(_EXPECTED)
    assert len(POWERLOTTO_WAVE1_AND_SOURCE_FFT) == len(wave1.WAVE1_STRATEGIES) + 5
    existing = {spec.strategy_id: spec for spec in wave1.WAVE1_STRATEGIES}
    for spec in SOURCE_FFT_STRATEGIES:
        parent_id, ticket_count, min_history = _EXPECTED[spec.strategy_id]
        parent = existing[parent_id]
        assert spec.strategy_id != parent.strategy_id
        assert spec.strategy_version != parent.strategy_version
        assert spec.native_ticket_count == ticket_count == parent.native_ticket_count
        assert spec.min_history == min_history == parent.min_history
        assert spec.source_paths and "source-exact" in spec.provenance


def test_source_fft_successors_use_exact_periodogram_compositions() -> None:
    history = _history(650)
    by_id = {spec.strategy_id: spec for spec in SOURCE_FFT_STRATEGIES}
    expected = {
        "midfreq_fourier_2bet__source_fft_v1": (
            _exact_fusion(history, rank_by_combined_score=True),
            wave1._ranked_ticket(wave1._fourier_scores_exact(history, 500)),
        ),
        "midfreq_fourier_mk_3bet__source_fft_v1": (
            wave1._ranked_ticket(wave1._midfreq_scores(history)),
            wave1._ranked_ticket(wave1._fourier_scores_exact(history, 500)),
            wave1._markov_ticket(history, 30),
        ),
        "fourier_rhythm_3bet__source_fft_v1": (
            wave1._ranked_ticket(wave1._fourier_scores_exact(history, 500)),
            wave1._ranked_ticket(wave1._fourier_scores_exact(history, 100)),
            wave1._ranked_ticket(wave1._acb_scores(history)),
        ),
        "power_precision_3bet__source_fft_v1": (
            _exact_fusion(history, rank_by_combined_score=False),
            wave1._cold_ticket(history, 100),
            wave1._markov_ticket(history, 30),
        ),
        "pp3_freqort_4bet__source_fft_v1": (
            wave1._ranked_ticket(wave1._midfreq_scores(history)),
            wave1._ranked_ticket(wave1._fourier_scores_exact(history, 500)),
            wave1._cold_ticket(history, 100),
            wave1._markov_ticket(history, 30),
        ),
    }
    for strategy_id, expected_tickets in expected.items():
        spec = by_id[strategy_id]
        actual = spec.predict_tickets(history, LotteryType.POWER_LOTTO)
        assert tuple(ticket[0] for ticket in actual) == expected_tickets


def test_source_fft_successors_and_layouts_are_in_replay_catalogs() -> None:
    source_ids = set(_EXPECTED)
    catalog_ids = {descriptor.strategy_id for descriptor in production_catalog()}
    layout_ids = {
        binding.strategy.strategy_id for binding in powerlotto_source_fft_layout_bindings()
    }
    assert source_ids <= catalog_ids
    assert {f"{strategy_id}_layout" for strategy_id in source_ids} <= layout_ids
    wave2_ids = {spec.strategy_id for spec in WAVE2_STRATEGIES}
    assert not (source_ids & wave2_ids)


def test_source_fft_successors_are_replay_backfill_bindings() -> None:
    bindings, accounts = native_strategy_inventory(LotteryType.POWER_LOTTO)
    bound_ids = {binding.strategy.strategy_id for binding in bindings}
    source_ids = set(_EXPECTED)
    expected_ids = source_ids | {f"{strategy_id}_layout" for strategy_id in source_ids}
    assert expected_ids <= bound_ids
    assert all(accounts[strategy_id]["status"] == "EXECUTABLE" for strategy_id in expected_ids)


def test_future_target_draw_contents_do_not_change_source_fft_tickets() -> None:
    history_rows = _history(650)
    history = tuple(
        ReplayDraw(
            lottery_type=LotteryType.POWER_LOTTO,
            draw_number=row.draw,
            draw_date=date.fromisoformat(row.date),
            main_numbers=row.numbers,
            special_number=row.second_number,
        )
        for row in history_rows
    )
    original_target = ReplayDraw(
        lottery_type=LotteryType.POWER_LOTTO,
        draw_number="999000001",
        draw_date=date(2026, 12, 24),
        main_numbers=(1, 5, 11, 19, 27, 38),
        special_number=2,
    )
    randomized_future_target = ReplayDraw(
        lottery_type=LotteryType.POWER_LOTTO,
        draw_number="999000001",
        draw_date=date(2026, 12, 24),
        main_numbers=(2, 8, 13, 21, 30, 36),
        special_number=7,
    )
    for spec in SOURCE_FFT_STRATEGIES:
        adapter = PowerLottoReplayAdapter((binding_from_p638_spec(spec),))
        strategy = adapter.strategies[0]
        assert adapter.generate(strategy, history, original_target) == adapter.generate(
            strategy, history, randomized_future_target
        )
