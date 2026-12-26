"""Source-order V6 portfolio for POWER_LOTTO; the older port stays unchanged."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import random
from collections import Counter

from lottolab.strategies.adapters.powerlotto_biglotto_core import ticket
from lottolab.strategies.adapters.powerlotto_wave1 import (
    P638FirstZoneTicketSet,
    P638HistoryRow,
    P638StrategySpec,
)
from lottolab.strategies.adapters.powerlotto_wave5 import (
    _bayesian_desc_ticket,
    _betweenness,
    _graph_adjacency,
    _structural_stats,
    _v6_frequency,
    _valid_structure,
)


def _predict_v6(history: tuple[P638HistoryRow, ...]) -> P638FirstZoneTicketSet:
    """Preserve the source's newest-first tail-frequency insertion order."""
    history = history[-1000:]
    rng = random.Random(42)
    stats = _structural_stats(history)
    pool_1 = sorted(set(_bayesian_desc_ticket(history)) | set(_v6_frequency(history)))
    first = ticket(pool_1[:6])
    for _ in range(150):
        sample = ticket(rng.sample(pool_1, 6))
        if _valid_structure(sample, stats):
            first = sample
            break

    graph_input = history[:500] if len(history) > 500 else history
    adjacency = _graph_adjacency(graph_input)
    nodes = list(range(1, 39))
    scale = 1.0 / (len(nodes) - 1)
    degree = {node: len(adjacency[node]) * scale for node in nodes}
    between = _betweenness(nodes, adjacency)
    centrality = {node: degree[node] * 0.7 + between[node] * 0.3 for node in nodes}
    pool_2 = [number for number, _ in sorted(centrality.items(), key=lambda item: -item[1])][:20]
    second = ticket(pool_2[:6])
    for _ in range(150):
        sample = ticket(rng.sample(pool_2, 6))
        if _valid_structure(sample, stats):
            second = sample
            break

    tails = Counter(number % 10 for draw in reversed(history[-100:]) for number in draw.numbers)
    hot_tails = [tail for tail, _ in tails.most_common(5)]
    skewed = (
        sum(
            1
            for draw in history[-10:]
            if (odd_ratio := sum(number % 2 for number in draw.numbers) / 6) >= 0.8
            or odd_ratio <= 0.2
        )
        >= 2
    )
    target_odds = 5 if skewed else 3
    odds = [number for number in range(1, 39) if number % 2]
    evens = [number for number in range(1, 39) if not number % 2]
    pool_3 = [number for number in odds + evens if number % 10 in hot_tails]
    if len(pool_3) < 12:
        pool_3 = list(range(1, 39))
    third = ticket(pool_3[:6])
    for _ in range(200):
        sample = ticket(rng.sample(pool_3, 6))
        if sum(number % 2 for number in sample) >= target_odds and _valid_structure(sample, stats):
            third = sample
            break
    return first, second, third


V6_SOURCE_PARITY_V1 = P638StrategySpec(
    strategy_id="power_biglotto_diversified_ensemble_v6_3bet__source_parity_v1",
    strategy_version="v1-source-tail-order-p638",
    native_ticket_count=3,
    min_history=1,
    source_paths=(
        "src/lottolab/strategies/adapters/powerlotto_v6_source_parity.py",
        "src/lottolab/strategies/adapters/powerlotto_wave5.py",
        "src/lottolab/strategies/adapters/powerlotto_biglotto_core.py",
        "src/lottolab/strategies/adapters/powerlotto_wave1.py",
        "src/lottolab/strategies/adapters/base.py",
        "src/lottolab/strategies/powerlotto_second_zone.py",
    ),
    provenance=(
        "Frozen tools/biglotto_diversified_ensemble_v6.py with seed 42 and newest-first "
        "tail-frequency tie order, adapted to P638 first-zone bounds. Second-zone "
        "composition follows the existing P638 replay contract."
    ),
    _predictor=_predict_v6,
)
