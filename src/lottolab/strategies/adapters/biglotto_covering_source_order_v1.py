# pyright: reportPrivateUsage=false

"""Source-order compatible version of the covering research portfolio."""

from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.base import CausalDrawRow, PortfolioBetAdapter
from lottolab.strategies.adapters.biglotto_anti_consensus import LegacyNumpyRandomState
from lottolab.strategies.adapters.biglotto_batch16 import (
    _COVERING_GROUP_SIZE,
    _COVERING_MIN_HISTORY,
    _COVERING_NATIVE_TICKET_COUNT,
    _MAX_NUM,
    _covering_cooccurrence_guided,
    _covering_signal_guided,
)

_CoveringLegacyNumpyRandomState = LegacyNumpyRandomState

_COVERING_SOURCE_ORDER_ID = (
    "legacy_biglotto__covering_strategy_research__214ecc206fc9__source_order_v1"
)


def _covering_source_order_zero_overlap(n_bets: int, *, seed: int) -> list[list[int]]:
    """Use the donor's seeded NumPy ``RandomState.choice`` and shuffle order."""

    rng = _CoveringLegacyNumpyRandomState(seed)
    take = min(6 * n_bets, _MAX_NUM)
    numbers = rng.choice_without_replacement(list(range(1, _MAX_NUM + 1)), take)
    bets: list[list[int]] = []
    for index in range(n_bets):
        start = index * 6
        if start + 6 <= len(numbers):
            bets.append(sorted(numbers[start : start + 6]))
        else:
            already_used = set(numbers[:start])
            remaining = [
                number for number in range(1, _MAX_NUM + 1) if number not in already_used
            ]
            remaining[:] = rng.permutation(remaining)
            bets.append(sorted(remaining[:6]))
    return bets


def _covering_source_order_anchor_k(
    n_bets: int, k_anchors: int, *, seed: int
) -> list[list[int]]:
    """Use the donor's seeded NumPy shuffle for anchor and fallback order."""

    rng = _CoveringLegacyNumpyRandomState(seed)
    all_numbers = rng.permutation(list(range(1, _MAX_NUM + 1)))
    anchors = sorted(all_numbers[:k_anchors])
    remaining = all_numbers[k_anchors:]
    unique_per_bet = 6 - k_anchors
    bets: list[list[int]] = []
    for index in range(n_bets):
        start = index * unique_per_bet
        if start + unique_per_bet <= len(remaining):
            unique = remaining[start : start + unique_per_bet]
        else:
            used = {number for bet in bets for number in bet}
            fallback = [
                number
                for number in range(1, _MAX_NUM + 1)
                if number not in set(anchors) and number not in used
            ]
            fallback[:] = rng.permutation(fallback)
            unique = fallback[:unique_per_bet]
        bets.append(sorted(anchors + unique))
    return bets


def _covering_source_order_random_baseline(n_bets: int, *, seed: int) -> list[list[int]]:
    """Port ``main``'s five independent NumPy choice calls in source order."""

    rng = _CoveringLegacyNumpyRandomState(seed)
    population = list(range(1, _MAX_NUM + 1))
    return [sorted(rng.choice_without_replacement(population, 6)) for _ in range(n_bets)]


def _covering_source_order_portfolio(
    history: tuple[CausalDrawRow, ...],
) -> tuple[tuple[int, ...], ...]:
    """Preserve all eight source groups while matching their NumPy RNG calls."""

    groups = [
        _covering_source_order_zero_overlap(_COVERING_GROUP_SIZE, seed=42),
        _covering_source_order_anchor_k(_COVERING_GROUP_SIZE, 2, seed=42),
        _covering_source_order_anchor_k(_COVERING_GROUP_SIZE, 3, seed=42),
        _covering_source_order_anchor_k(_COVERING_GROUP_SIZE, 4, seed=42),
        _covering_source_order_random_baseline(_COVERING_GROUP_SIZE, seed=42),
        _covering_signal_guided(history),
        _covering_cooccurrence_guided(history, _COVERING_GROUP_SIZE, window=100, seed=42),
        _covering_source_order_zero_overlap(
            _COVERING_GROUP_SIZE, seed=len(history) % 10000
        ),
    ]
    return tuple(tuple(bet) for group in groups for bet in group)


class BigLottoCoveringStrategyResearchSourceOrderV1Adapter(PortfolioBetAdapter):
    """Versioned port that retains the donor's NumPy RNG call sequence."""

    strategy_id = _COVERING_SOURCE_ORDER_ID
    strategy_name = "大樂透 覆蓋策略科學研究組合 (原始亂數序)"
    strategy_version = "v1.0"
    min_history = _COVERING_MIN_HISTORY
    supported_lottery_types = (LotteryType.BIG_LOTTO,)
    native_ticket_count = _COVERING_NATIVE_TICKET_COUNT

    def _predict_all(
        self,
        history: tuple[CausalDrawRow, ...],
        lottery_type: LotteryType,
    ) -> tuple[tuple[int, ...], ...]:
        return _covering_source_order_portfolio(history)


