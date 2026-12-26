"""Source-parity successor to the frozen Big Lotto V6 ensemble."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import random
from collections import Counter

from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.base import CausalDrawRow
from lottolab.strategies.adapters.biglotto_wave10 import (
    _MAX_NUM,
    _MIN_NUM,
    _PICK,
    BigLottoDiversifiedEnsembleV6Adapter,
    _bayesian_desc_ticket,
    _betweenness_centrality,
    _degree_centrality,
    _detect_regime,
    _graph_adjacency,
    _structural_stats,
    _v6_frequency_ticket,
    _validate_combination,
)


class BigLottoDiversifiedEnsembleV6SourceParityAdapter(BigLottoDiversifiedEnsembleV6Adapter):
    """Preserve the source's newest-first encounter order when tails tie."""

    strategy_id = (
        "legacy_biglotto__biglotto_diversified_ensemble_v6__8caaac8fcb5d__source_parity_v1"
    )
    strategy_name = "大樂透多樣化集成 V6（原始同票版）"  # noqa: RUF001
    strategy_version = "v1"

    def _predict_all(
        self,
        history: tuple[CausalDrawRow, ...],
        lottery_type: LotteryType,
    ) -> tuple[tuple[int, ...], ...]:
        rng = random.Random(42)
        regime = _detect_regime(history)
        stats = _structural_stats(history)

        bayesian_ticket = _bayesian_desc_ticket(history)
        frequency_ticket = _v6_frequency_ticket(history)
        pool_1 = sorted(set(bayesian_ticket) | set(frequency_ticket))
        final_bet1 = tuple(sorted(pool_1[:_PICK]))
        for _attempt in range(150):
            sample = tuple(sorted(rng.sample(pool_1, _PICK)))
            if _validate_combination(sample, stats):
                final_bet1 = sample
                break

        graph_input = history[:500] if len(history) > 500 else history
        adjacency = _graph_adjacency(graph_input, lookback=500)
        nodes = list(range(_MIN_NUM, _MAX_NUM + 1))
        degree_centrality = _degree_centrality(nodes, adjacency)
        betweenness_centrality = _betweenness_centrality(nodes, adjacency)
        centrality_scores = {
            number: degree_centrality.get(number, 0.0) * 0.7
            + betweenness_centrality.get(number, 0.0) * 0.3
            for number in range(_MIN_NUM, _MAX_NUM + 1)
        }
        pool_2 = [
            number
            for number, _score in sorted(centrality_scores.items(), key=lambda item: -item[1])
        ][:20]
        final_bet2 = tuple(sorted(pool_2[:_PICK]))
        for _attempt in range(150):
            sample = tuple(sorted(rng.sample(pool_2, _PICK)))
            if _validate_combination(sample, stats):
                final_bet2 = sample
                break

        tail_frequency: Counter[int] = Counter()
        for draw in reversed(history[-100:]):
            tail_frequency.update(number % 10 for number in draw.numbers)
        hot_tails = [tail for tail, _count in tail_frequency.most_common(5)]
        target_odd_count = 5 if regime == "SKEWED" else 3
        odd_numbers = [number for number in range(1, 50) if number % 2 == 1]
        even_numbers = [number for number in range(1, 49) if number % 2 == 0]
        pool_3 = [number for number in (odd_numbers + even_numbers) if number % 10 in hot_tails]
        if len(pool_3) < 12:
            pool_3 = list(range(_MIN_NUM, _MAX_NUM + 1))
        final_bet3 = tuple(sorted(pool_3[:_PICK]))
        for _attempt in range(200):
            sample = tuple(sorted(rng.sample(pool_3, _PICK)))
            if sum(
                1 for number in sample if number % 2 == 1
            ) >= target_odd_count and _validate_combination(sample, stats):
                final_bet3 = sample
                break

        return (final_bet1, final_bet2, final_bet3)
