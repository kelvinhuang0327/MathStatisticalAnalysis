# pyright: reportPrivateUsage=false

"""Source-order compatible version of the sum constraint portfolio."""

from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.base import CausalDrawRow, PortfolioBetAdapter
from lottolab.strategies.adapters.biglotto_batch17 import (
    _MAX_NUM,
    _SUMC_FOURIER_WINDOW,
    _SUMC_MIN_HISTORY,
    _SUMC_NATIVE_TICKET_COUNT,
    _SUMC_POOL_SIZE,
    _dft_positive_magnitudes,
    _dft_tables,
    _sumc_cold_pool,
    _sumc_sum_select_from_pool,
    _sumc_sum_target,
    _sumc_tail_pool,
)

_SUMC_SOURCE_ORDER_ID = (
    "legacy_biglotto__backtest_sum_constraint__acb3b118300d__source_order_v1"
)

def _sumc_legacy_numpy_argsort(values: list[float]) -> list[int]:
    """Reproduce the donor's NumPy default float argsort tie permutation.

    This is the small-array indirect introsort used by NumPy's default float
    argsort: median-of-three partitioning and insertion sort for short runs.
    The source order is intentionally pinned because the donor calls
    ``np.argsort(scores[1:])[::-1]`` without a stable tie-break key.
    """

    indices = list(range(len(values)))
    if len(indices) < 2:
        return indices
    stack: list[tuple[int, int, int]] = []
    lower = 0
    upper = len(indices) - 1
    depth = (len(indices).bit_length() - 1) * 2
    while True:
        if depth < 0:
            raise AssertionError("unexpected NumPy introsort heap fallback")
        while upper - lower > 15:
            middle = lower + ((upper - lower) >> 1)
            if values[indices[middle]] < values[indices[lower]]:
                indices[middle], indices[lower] = indices[lower], indices[middle]
            if values[indices[upper]] < values[indices[middle]]:
                indices[upper], indices[middle] = indices[middle], indices[upper]
            if values[indices[middle]] < values[indices[lower]]:
                indices[middle], indices[lower] = indices[lower], indices[middle]
            pivot = values[indices[middle]]
            left = lower
            right = upper - 1
            indices[middle], indices[right] = indices[right], indices[middle]
            while True:
                left += 1
                while values[indices[left]] < pivot:
                    left += 1
                right -= 1
                while pivot < values[indices[right]]:
                    right -= 1
                if left >= right:
                    break
                indices[left], indices[right] = indices[right], indices[left]
            pivot_slot = upper - 1
            indices[left], indices[pivot_slot] = indices[pivot_slot], indices[left]
            depth -= 1
            if left - lower < upper - left:
                stack.append((left + 1, upper, depth))
                upper = left - 1
            else:
                stack.append((lower, left - 1, depth))
                lower = left + 1

        for position in range(lower + 1, upper + 1):
            value_index = indices[position]
            cursor = position
            previous = position - 1
            while cursor > lower and values[value_index] < values[indices[previous]]:
                indices[cursor] = indices[previous]
                cursor -= 1
                previous -= 1
            indices[cursor] = value_index
        if not stack:
            break
        lower, upper, depth = stack.pop()
    return indices


def _sumc_source_order_fourier_pool(
    history: tuple[CausalDrawRow, ...],
    *,
    window: int = _SUMC_FOURIER_WINDOW,
    pool_size: int = _SUMC_POOL_SIZE,
) -> list[int]:
    """Use the donor's ``np.argsort(scores[1:])[::-1]`` candidate order."""

    recent = history[-window:] if len(history) >= window else history
    width = len(recent)
    bitstreams: dict[int, list[float]] = {n: [0.0] * width for n in range(1, _MAX_NUM + 1)}
    for index, draw in enumerate(recent):
        for number in draw.numbers:
            if number <= _MAX_NUM:
                bitstreams[number][index] = 1.0

    cos_table, sin_table = _dft_tables(width)
    scores = [0.0] * (_MAX_NUM + 1)
    if cos_table:
        for number in range(1, _MAX_NUM + 1):
            bits = bitstreams[number]
            if sum(bits) < 2:
                continue
            magnitudes = _dft_positive_magnitudes(bits, cos_table, sin_table)
            if not magnitudes:
                continue
            peak_index = max(range(len(magnitudes)), key=lambda index: magnitudes[index])
            frequency = (peak_index + 1) / width
            period = 1.0 / frequency
            if 2 < period < width / 2:
                last_hit = max(index for index, value in enumerate(bits) if value == 1.0)
                gap = (width - 1) - last_hit
                scores[number] = 1.0 / (abs(gap - period) + 1.0)

    ranked = _sumc_legacy_numpy_argsort(scores[1:])[::-1]
    return [index + 1 for index in ranked[:pool_size]]


def _sumc_generate_source_order_v1(history: tuple[CausalDrawRow, ...]) -> list[list[int]]:
    """Run the same sum constraint with the donor's exact Fourier tie order."""

    target_low, target_high = _sumc_sum_target(history)
    fourier_pool = _sumc_source_order_fourier_pool(history)
    bet1 = _sumc_sum_select_from_pool(fourier_pool, target_low, target_high)

    cold_pool = _sumc_cold_pool(history, exclude=frozenset(bet1), pool_size=_SUMC_POOL_SIZE)
    bet2 = _sumc_sum_select_from_pool(cold_pool, target_low, target_high)

    tail_pool = _sumc_tail_pool(
        history, exclude=frozenset(bet1) | frozenset(bet2), pool_size=_SUMC_POOL_SIZE
    )
    bet3 = _sumc_sum_select_from_pool(tail_pool, target_low, target_high)
    return [bet1, bet2, bet3]


class BigLottoBacktestSumConstraintSourceOrderV1Adapter(PortfolioBetAdapter):
    """Versioned sum-constraint port with source-compatible Fourier ties."""

    strategy_id = _SUMC_SOURCE_ORDER_ID
    strategy_name = "大樂透 總和回歸約束三注 (原始排序序)"
    strategy_version = "v1.0"
    min_history = _SUMC_MIN_HISTORY
    supported_lottery_types = (LotteryType.BIG_LOTTO,)
    native_ticket_count = _SUMC_NATIVE_TICKET_COUNT

    def _predict_all(
        self,
        history: tuple[CausalDrawRow, ...],
        lottery_type: LotteryType,
    ) -> tuple[tuple[int, ...], ...]:
        return tuple(tuple(bet) for bet in _sumc_generate_source_order_v1(history))


