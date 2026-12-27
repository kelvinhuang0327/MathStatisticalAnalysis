"""Independent source-parity repairs for the final two 539 strategies."""

from __future__ import annotations

import random
from collections import Counter
from dataclasses import replace

from lottolab.strategies.adapters import powerlotto_biglotto_core as core
from lottolab.strategies.adapters import powerlotto_wave5 as wave5
from lottolab.strategies.adapters.daily539_biglotto_portable import (
    DAILY539_BIGLOTTO_PORTABLE_SPECS,
    Daily539BigLottoPortableAdapter,
)
from lottolab.strategies.adapters.daily539_source_parity_extra import (
    newest_first,
    source_markov_ticket,
)
from lottolab.strategies.adapters.powerlotto_wave1 import P638HistoryRow

# pyright: reportPrivateUsage=false


def source_zdp(history: tuple[P638HistoryRow, ...]) -> tuple[tuple[int, ...], ...]:
    candidates = core.weighted_candidates(
        (
            (core.deviation_ticket(history), 1.5),
            (source_markov_ticket(history), 1.5),
            (core.statistical_ticket(history), 2.0),
        ),
        limit=30,
        excluded=core.kill_numbers(history, 10),
    )
    low = [n for n in candidates if n <= 13]
    middle = [n for n in candidates if 13 < n <= 26]
    high = [n for n in candidates if n > 26]
    rows: list[tuple[int, ...]] = []
    for heavy, others in ((low, middle + high), (middle, low + high), (high, low + middle)):
        rng = random.Random(42)
        selected = list(heavy[:4])
        for number in others:
            if len(selected) >= 5:
                break
            if number not in selected:
                selected.append(number)
        while len(selected) < 5:
            selected.append(rng.randint(1, 39))
        rows.append(core.ticket(selected))
    return tuple(rows)


def source_diversified(history: tuple[P638HistoryRow, ...]) -> tuple[tuple[int, ...], ...]:
    history = history[-1000:]
    rng = random.Random(42)
    stats = wave5._structural_stats(history)
    pool_1 = sorted(set(wave5._bayesian_desc_ticket(history)) | set(wave5._v6_frequency(history)))
    first = core.ticket(pool_1[:5])
    for _ in range(150):
        sample = core.ticket(rng.sample(pool_1, 5))
        if wave5._valid_structure(sample, stats):
            first = sample
            break
    graph_input = history[:500] if len(history) > 500 else history
    adjacency = wave5._graph_adjacency(graph_input)
    nodes = list(range(1, 40))
    scale = 1.0 / (len(nodes) - 1)
    degree = {node: len(adjacency[node]) * scale for node in nodes}
    between = wave5._betweenness(nodes, adjacency)
    centrality = {node: degree[node] * 0.7 + between[node] * 0.3 for node in nodes}
    pool_2 = [n for n, _ in sorted(centrality.items(), key=lambda item: -item[1])][:20]
    second = core.ticket(pool_2[:5])
    for _ in range(150):
        sample = core.ticket(rng.sample(pool_2, 5))
        if wave5._valid_structure(sample, stats):
            second = sample
            break
    tails = Counter(number % 10 for draw in newest_first(history[-100:]) for number in draw.numbers)
    hot_tails = [tail for tail, _ in tails.most_common(5)]
    skewed = (
        sum(
            1
            for draw in history[-10:]
            if (ratio := sum(n % 2 for n in draw.numbers) / 5) >= 0.8 or ratio <= 0.2
        )
        >= 2
    )
    odds = [n for n in range(1, 40) if n % 2]
    evens = [n for n in range(1, 40) if not n % 2]
    pool_3 = [n for n in odds + evens if n % 10 in hot_tails]
    if len(pool_3) < 12:
        pool_3 = list(range(1, 40))
    third = core.ticket(pool_3[:5])
    for _ in range(200):
        sample = core.ticket(rng.sample(pool_3, 5))
        if sum(n % 2 for n in sample) >= (5 if skewed else 3) and wave5._valid_structure(
            sample, stats
        ):
            third = sample
            break
    return (first, second, third)


def source_parity_last_adapters() -> tuple[Daily539BigLottoPortableAdapter, ...]:
    specs = {spec.strategy_id: spec for spec in DAILY539_BIGLOTTO_PORTABLE_SPECS}
    predictors = {
        "t539_biglotto_zdp_3bet": source_zdp,
        "t539_biglotto_diversified_ensemble_v6_3bet": source_diversified,
    }
    return tuple(
        Daily539BigLottoPortableAdapter(
            replace(
                specs[strategy_id],
                strategy_id=f"{strategy_id}_sourcefix",
                strategy_name=f"{specs[strategy_id].strategy_name} (來源修正版)",
                strategy_version="v1-source-parity",
                predictor=predictor,
                source_paths=("src/lottolab/strategies/adapters/daily539_source_parity_last.py",),
            )
        )
        for strategy_id, predictor in predictors.items()
    )
