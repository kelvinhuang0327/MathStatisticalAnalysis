"""539 successor predictors that preserve their donor's history ordering."""

from __future__ import annotations

import random
from collections import Counter, defaultdict
from dataclasses import replace
from typing import cast

from lottolab.strategies.adapters import biglotto_batch15_cross_lottery_core as batch
from lottolab.strategies.adapters import powerlotto_biglotto_core as core
from lottolab.strategies.adapters import powerlotto_wave3 as wave3
from lottolab.strategies.adapters import powerlotto_wave4 as wave4
from lottolab.strategies.adapters import powerlotto_wave5 as wave5
from lottolab.strategies.adapters.daily539_biglotto_portable import (
    DAILY539_BIGLOTTO_PORTABLE_SPECS,
    Daily539BigLottoPortableAdapter,
    Daily539BigLottoPortableSpec,
    Daily539PortableHistoryRow,
)
from lottolab.strategies.adapters.daily539_source_parity_zone import (
    _source_frequency_ticket,
    source_zone_balance_ticket,
)
from lottolab.strategies.adapters.powerlotto_wave1 import P638HistoryRow

# pyright: reportPrivateUsage=false


def source_markov_ticket(history: tuple[P638HistoryRow, ...]) -> tuple[int, ...]:
    """Mirror the source engine's comparison of the first and last draw IDs."""
    if len(history) > 1 and history[0].draw > history[-1].draw:
        history = tuple(reversed(history))
    return core.markov_ticket(history)


def source_tme_optimizer(history: tuple[P638HistoryRow, ...]) -> tuple[tuple[int, ...], ...]:
    return (
        core.statistical_ticket(history),
        core.deviation_ticket(history),
        source_markov_ticket(history),
        core.hot_cold_mix_ticket(history),
    )


def source_variant_history(history: tuple[P638HistoryRow, ...]) -> tuple[tuple[int, ...], ...]:
    # The original port already implements the donor's windowing and Markov order.
    original = wave4._variant_history_11bet(history)
    source_zone = source_zone_balance_ticket(
        cast(tuple[Daily539PortableHistoryRow, ...], history[-100:])
    )
    return (*original[:-1], source_zone)


def newest_first(history: tuple[P638HistoryRow, ...]) -> tuple[P638HistoryRow, ...]:
    """Mirror the source database's newest-to-oldest return order."""
    return tuple(reversed(history))


def source_two_bet(history: tuple[P638HistoryRow, ...], mode: str) -> tuple[tuple[int, ...], ...]:
    desc = newest_first(history)
    if mode == "v2":
        parts = (
            (core.deviation_ticket(desc), 1.5),
            (source_markov_ticket(desc), 1.5),
            (core.statistical_ticket(desc), 1.2),
            (core.bayesian_ticket(desc), 1.0),
            (_source_frequency_ticket(cast(tuple[Daily539PortableHistoryRow, ...], desc)), 1.0),
        )
        candidates = core.weighted_candidates(parts, limit=18)
        return (core.ticket(candidates[:5]), core.ticket(candidates[4:9]))
    if mode == "elite":
        parts = (
            (core.deviation_ticket(desc), 2.5),
            (source_markov_ticket(desc), 2.0),
            (core.statistical_ticket(desc), 1.5),
            (source_zone_balance_ticket(cast(tuple[Daily539PortableHistoryRow, ...], desc)), 1.5),
            (_source_frequency_ticket(cast(tuple[Daily539PortableHistoryRow, ...], desc)), 1.0),
        )
        candidates = core.weighted_candidates(parts, limit=20, excluded=core.kill_numbers(desc, 8))
        second = candidates[5:10] if len(candidates) >= 10 else candidates[:5]
        return (core.ticket(candidates[:5]), core.ticket(second))
    weights = (2.0, 2.0, 2.0) if mode == "final" else (2.0, 1.5, 1.0)
    parts = (
        (core.deviation_ticket(desc), weights[0]),
        (source_markov_ticket(desc), weights[1]),
        (core.statistical_ticket(desc), weights[2]),
    )
    candidates = core.weighted_candidates(parts, limit=15 if mode == "final" else 12)
    if mode != "final":
        return (core.ticket(candidates[:5]), core.ticket(candidates[3:8]))
    pool = candidates[3:12]
    second = [n for n in pool if n >= wave4.HIGH_HALF_START][:3]
    for n in pool:
        if n not in second and len(second) < 5:
            second.append(n)
    return (core.ticket(candidates[:5]), core.ticket(second))


def source_gemini_v1(history: tuple[P638HistoryRow, ...]) -> tuple[tuple[int, ...], ...]:
    return source_two_bet(history, "optimizer")


def source_optimizer_v2(history: tuple[P638HistoryRow, ...]) -> tuple[tuple[int, ...], ...]:
    return source_two_bet(history, "v2")


def source_optimizer_final(history: tuple[P638HistoryRow, ...]) -> tuple[tuple[int, ...], ...]:
    return source_two_bet(history, "final")


def source_elite(history: tuple[P638HistoryRow, ...]) -> tuple[tuple[int, ...], ...]:
    return source_two_bet(history, "elite")


def source_enhanced_dual(history: tuple[P638HistoryRow, ...]) -> tuple[tuple[int, ...], ...]:
    desc = newest_first(history)
    excluded = wave5._negative_excluded(desc)
    first = source_zone_balance_ticket(cast(tuple[Daily539PortableHistoryRow, ...], history[-500:]))
    second = wave5._bayesian_desc_ticket(history[-300:])
    if excluded:
        first = wave5._filter_prediction(first, excluded, desc)
        second = wave5._filter_prediction(second, excluded, desc)
    return (core.ticket(first), core.ticket(second))


def source_phase2(history: tuple[P638HistoryRow, ...]) -> tuple[tuple[int, ...], ...]:
    recent = Counter(number for draw in history[-30:] for number in draw.numbers)
    hot = [number for number, _ in recent.most_common(4)]
    cold = [number for number in range(1, 40) if recent.get(number, 0) == 0]
    if len(cold) < 2:
        cold = [number for number, _ in recent.most_common()[-2:]]
    selected = hot[:3] + cold[:2]
    for number in range(1, 40):
        if number not in selected and len(selected) < 5:
            selected.append(number)
    return (
        wave3._gemini_markov_ticket(history),
        wave3._gemini_statistical_ticket(history),
        wave3._gemini_deviation_ticket(history),
        wave3._gemini_frequency_ticket(history),
        wave3._gemini_trend_ticket(history),
        wave3._gemini_bayesian_ticket(history),
        wave3._ticket(selected[:5]),
    )


def source_engine(method: str, history: tuple[P638HistoryRow, ...]) -> tuple[int, ...]:
    if method == "markov":
        return source_markov_ticket(history)
    if method == "zone_balance":
        return source_zone_balance_ticket(cast(tuple[Daily539PortableHistoryRow, ...], history))
    return wave5._engine_output(method, history)


def source_dms(history: tuple[P638HistoryRow, ...]) -> tuple[tuple[int, ...], ...]:
    methods = (
        "frequency",
        "bayesian",
        "markov",
        "trend",
        "deviation",
        "statistical",
        "zone_balance",
        "hot_cold_mix",
    )
    performance: Counter[str] = Counter()
    for index in range(10, 30):
        offset = 30 - index
        actual = set(history[-offset].numbers)
        for method in methods:
            try:
                performance[method] += len(set(source_engine(method, history[:-offset])) & actual)
            except Exception:
                continue
    rows: list[tuple[int, ...]] = []
    for method, _ in performance.most_common(3):
        try:
            rows.append(source_engine(method, history))
        except Exception:
            continue
    while len(rows) < 3:
        rows.append(core.statistical_ticket(history))
    return tuple(rows)


def source_hpsb(history: tuple[P638HistoryRow, ...]) -> tuple[tuple[int, ...], ...]:
    methods = ("hot_cold_mix", "markov", "deviation", "trend", "statistical")
    if len(history) < 20:
        votes: defaultdict[int, float] = defaultdict(float)
        for name, weight in (
            ("statistical", 1.5),
            ("markov", 2.0),
            ("repeat_booster", 1.2),
            ("bayesian", 1.5),
            ("hot_cold_mix", 1.2),
            ("deviation", 0.8),
        ):
            try:
                values = (
                    core.repeat_booster_ticket(history)
                    if name == "repeat_booster"
                    else source_engine(name, history)
                )
                for rank, number in enumerate(values):
                    votes[number] += weight * (0.8 + 0.2 * ((5 - rank) / 5))
            except ValueError:
                continue
        return (wave5._apply_zdp(sorted(votes, key=lambda number: votes[number], reverse=True)),)
    performance: Counter[str] = Counter()
    for name in methods:
        for index in range(len(history) - 15, len(history)):
            if index <= 0:
                continue
            try:
                if (
                    len(set(source_engine(name, history[:index])) & set(history[index].numbers))
                    >= 3
                ):
                    performance[name] += 1
            except ValueError:
                continue
    chosen = performance.most_common(1)[0][0] if performance else "hot_cold_mix"
    return (wave5._apply_zdp(list(source_engine(chosen, history))),)


def source_asm(history: tuple[P638HistoryRow, ...]) -> tuple[tuple[int, ...], ...]:
    top = core.weighted_candidates(
        (
            (core.deviation_ticket(history), 2.0),
            (source_markov_ticket(history), 1.5),
            (core.statistical_ticket(history), 1.0),
        ),
        limit=15,
        excluded=core.kill_numbers(history, 10),
    )
    return tuple(
        core.ticket([top[index] for index in indices])
        for indices in (
            (0, 1, 2, 3, 4),
            (0, 1, 5, 6, 7),
            (2, 3, 4, 8, 9),
        )
    )


def source_cag(history: tuple[P638HistoryRow, ...]) -> tuple[tuple[int, ...], ...]:
    candidates = core.weighted_candidates(
        (
            (core.deviation_ticket(history), 2.0),
            (source_markov_ticket(history), 1.5),
            (core.statistical_ticket(history), 1.0),
        ),
        limit=15,
        excluded=core.kill_numbers(history, 10),
    )
    matrix = wave5._cooccurrence_matrix(history)
    rows: list[tuple[int, ...]] = []
    for anchor in candidates[:3]:
        companions = [(n, matrix[anchor][n]) for n in set(candidates) if n != anchor]
        companions.sort(key=lambda pair: (pair[1], -candidates.index(pair[0])), reverse=True)
        rows.append(core.ticket([anchor, *(number for number, _ in companions[:4])]))
    return tuple(rows)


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


def source_batch_dms(
    history: tuple[P638HistoryRow, ...], solo: bool
) -> tuple[tuple[int, ...], ...]:
    def predict(name: str, rows: tuple[P638HistoryRow, ...]) -> tuple[int, ...]:
        numbers = tuple(row.numbers for row in rows)
        if name == "markov" and len(rows) > 1 and rows[0].draw > rows[-1].draw:
            numbers = tuple(reversed(numbers))
        return dict(batch._DMS_METHODS)[name](numbers, batch.DAILY539_GAME)

    if solo and len(history) <= 50:
        return (predict("hot_cold_mix", history),)
    scores: list[tuple[str, int]] = []
    for name, _ in batch._DMS_METHODS:
        hits = 0
        for index in range(len(history) - 15, len(history)):
            if index <= 0:
                continue
            try:
                if len(set(predict(name, history[:index])) & set(history[index].numbers)) >= 3:
                    hits += 1
            except ValueError:
                continue
        scores.append((name, hits))
    scores.sort(key=lambda pair: pair[1], reverse=True)
    result: list[tuple[int, ...]] = []
    for name, _ in scores[: 1 if solo else 2]:
        try:
            result.append(predict(name, history))
        except ValueError:
            if solo:
                raise
    return tuple(result)


def source_dms_solo(history: tuple[P638HistoryRow, ...]) -> tuple[tuple[int, ...], ...]:
    return source_batch_dms(history, True)


def source_dm_dms(history: tuple[P638HistoryRow, ...]) -> tuple[tuple[int, ...], ...]:
    return source_batch_dms(history, False)


def source_parity_extra_adapters() -> tuple[Daily539BigLottoPortableAdapter, ...]:
    predictors = {
        "t539_biglotto_tme_optimizer_4bet": source_tme_optimizer,
        "t539_biglotto_variant_history_11bet": source_variant_history,
        "t539_biglotto_gemini_v1_2bet": source_gemini_v1,
        "t539_biglotto_two_bet_optimizer_2bet": source_gemini_v1,
        "t539_biglotto_two_bet_optimizer_v2_2bet": source_optimizer_v2,
        "t539_biglotto_two_bet_final_2bet": source_optimizer_final,
        "t539_biglotto_two_bet_elite_2bet": source_elite,
        "t539_biglotto_enhanced_dual_2bet": source_enhanced_dual,
        "t539_biglotto_gemini_phase2_7bet": source_phase2,
        "t539_biglotto_dms_3bet": source_dms,
        "t539_biglotto_hpsb_1bet": source_hpsb,
        "t539_biglotto_asm_3bet": source_asm,
        "t539_biglotto_cag_3bet": source_cag,
        "t539_biglotto_zdp_3bet": source_zdp,
        "t539_biglotto_diversified_ensemble_v6_3bet": source_diversified,
    }
    specs = {spec.strategy_id: spec for spec in DAILY539_BIGLOTTO_PORTABLE_SPECS}
    extras = tuple(
        Daily539BigLottoPortableAdapter(
            Daily539BigLottoPortableSpec(
                source_strategy_id=source_id,
                strategy_id=f"{strategy_id}_sourcefix",
                strategy_name=f"{strategy_id} (來源修正版)",
                strategy_version="v1-source-parity",
                native_ticket_count=count,
                min_history=1,
                predictor=predictor,
                source_paths=("src/lottolab/strategies/adapters/daily539_source_parity_extra.py",),
            )
        )
        for strategy_id, source_id, count, predictor in (
            (
                "t539_biglotto_dm_dms_2bet",
                "legacy_biglotto__test_dm_dms_biglotto__bad71858012d",
                2,
                source_dm_dms,
            ),
            (
                "t539_biglotto_dms_1bet",
                "legacy_biglotto__test_dms_biglotto__10e39919c3a1",
                1,
                source_dms_solo,
            ),
        )
    )
    return extras + tuple(
        Daily539BigLottoPortableAdapter(
            replace(
                specs[strategy_id],
                strategy_id=f"{strategy_id}_sourcefix",
                strategy_name=f"{specs[strategy_id].strategy_name} (來源修正版)",
                strategy_version="v1-source-parity",
                predictor=predictor,
                source_paths=("src/lottolab/strategies/adapters/daily539_source_parity_extra.py",),
            )
        )
        for strategy_id, predictor in predictors.items()
    )
