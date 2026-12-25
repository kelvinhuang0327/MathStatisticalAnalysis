"""Causal native replay for the seven EH five-ticket portfolio gates."""

from __future__ import annotations

import math
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import ClassVar, cast

import numpy as np
import numpy.typing as npt

from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.base import CausalDrawRow, PortfolioBetAdapter
from lottolab.strategies.adapters.biglotto_wave1 import BigLottoEchoPhase2Adapter
from lottolab.strategies.adapters.biglotto_wave7 import (
    BigLottoFiveMeAdapter,
    BigLottoZoneBalanceFiveAdapter,
)

DONOR_ORDER = ("5ME", "Zone Balance", "Echo")
_SOURCE_ADAPTERS = (
    BigLottoFiveMeAdapter(),
    BigLottoZoneBalanceFiveAdapter(),
    BigLottoEchoPhase2Adapter(),
)
_NVAR_DIMENSION = 54
_NVAR_ZERO_VECTOR = (0.0,) * _NVAR_DIMENSION
_NVAR_ZERO_MATRIX = tuple(_NVAR_ZERO_VECTOR for _ in range(_NVAR_DIMENSION))
_NVAR_ZERO_Y = (0.0, 0.0, 0.0)
_NVAR_ZERO_XY = tuple(_NVAR_ZERO_Y for _ in range(_NVAR_DIMENSION))
FloatArray = npt.NDArray[np.float64]
Vector3 = tuple[float, float, float]
Success3 = tuple[bool, bool, bool]
Portfolio = tuple[tuple[tuple[int, ...], ...], ...]


@lru_cache(maxsize=8192)
def _source_portfolios(history: tuple[CausalDrawRow, ...]) -> Portfolio:
    """Generate all three current portfolios from the supplied causal history."""
    portfolios = tuple(
        adapter.get_bets(history, LotteryType.BIG_LOTTO) for adapter in _SOURCE_ADAPTERS
    )
    return portfolios


def _score_sources(
    portfolios: Portfolio, winning_numbers: tuple[int, ...]
) -> tuple[Vector3, Success3]:
    winning = set(winning_numbers)
    hits = tuple(
        max(len(winning.intersection(ticket)) for ticket in portfolio)
        for portfolio in portfolios
    )
    hit_counts = cast(tuple[int, int, int], hits)
    return (
        cast(Vector3, tuple(hit / 6.0 for hit in hit_counts)),
        cast(Success3, tuple(hit >= 3 for hit in hit_counts)),
    )


def _distance(left: Sequence[float], right: Sequence[float]) -> float:
    return math.sqrt(sum((a - b) ** 2 for a, b in zip(left, right, strict=True)))


def _recurrence_feature(states: Sequence[Vector3]) -> tuple[float, float]:
    """EH03 recurrence rate and determinism over the preceding 30 states."""
    embedded = tuple(
        (*states[index], *states[index + 1]) for index in range(len(states) - 1)
    )
    size = len(embedded)
    matrix = tuple(
        tuple(int(_distance(left, right) <= 1.0) for right in embedded)
        for left in embedded
    )
    recurrence_points = sum(
        matrix[row][column]
        for row in range(size)
        for column in range(size)
        if row != column
    )
    if recurrence_points == 0:
        return 0.0, 0.0

    diagonal_points = 0
    for offset in range(1, size):
        lines = (
            [matrix[index][index + offset] for index in range(size - offset)],
            [matrix[index + offset][index] for index in range(size - offset)],
        )
        for line in lines:
            run_length = 0
            for point in (*line, 0):
                if point:
                    run_length += 1
                else:
                    if run_length >= 2:
                        diagonal_points += run_length
                    run_length = 0
    return recurrence_points / (size * (size - 1)), diagonal_points / recurrence_points


def _h0_feature(states: Sequence[Vector3]) -> tuple[float, float]:
    """EH08 normalized finite H0 persistence features over 30 prior states."""
    points = tuple(
        (*states[index], *states[index + 1]) for index in range(len(states) - 1)
    )
    edges = sorted(
        (_distance(points[left], points[right]), left, right)
        for left in range(len(points))
        for right in range(left + 1, len(points))
    )
    parent = list(range(len(points)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    deaths: list[float] = []
    for weight, left, right in edges:
        left_root = find(left)
        right_root = find(right)
        if left_root == right_root:
            continue
        low, high = sorted((left_root, right_root))
        parent[high] = low
        deaths.append(weight)
        if len(deaths) == len(points) - 1:
            break
    scale = math.sqrt(6.0)
    return sum(deaths) / ((len(points) - 1) * scale), max(deaths) / scale


def _mmd_squared(left: Sequence[Vector3], right: Sequence[Vector3]) -> float:
    def mean_kernel(a: Sequence[Vector3], b: Sequence[Vector3]) -> float:
        values = (
            math.exp(-sum((x - y) ** 2 for x, y in zip(first, second, strict=True)) / 0.5)
            for first in a
            for second in b
        )
        return math.fsum(values) / (len(a) * len(b))

    value = mean_kernel(left, left) + mean_kernel(right, right) - 2 * mean_kernel(left, right)
    return max(value, 0.0)


def _wasserstein_distance(states: Sequence[Success3]) -> float:
    reference = states[-100:-20]
    recent = states[-20:]
    projected_reference = tuple(
        (*tuple(float(value) for value in row), sum(row) / 3.0) for row in reference
    )
    projected_recent = tuple(
        (*tuple(float(value) for value in row), sum(row) / 3.0) for row in recent
    )
    axis_distances: list[float] = []
    for axis in range(4):
        left = sorted(row[axis] for row in projected_reference)
        right = sorted(row[axis] for row in projected_recent * 4)
        axis_distances.append(sum(abs(a - b) for a, b in zip(left, right, strict=True)) / 80.0)
    return sum(axis_distances) / 4.0


def _nearest_rank_p90(values: Sequence[float]) -> float:
    return sorted(values)[math.ceil(0.9 * len(values)) - 1]


@dataclass(frozen=True, slots=True)
class _DetectorState:
    count: int = 0
    mean: float = 0.0
    cplus: float = 0.0
    cminus: float = 0.0
    minplus: float = 0.0
    minminus: float = 0.0

    def update(self, value: float) -> tuple[_DetectorState, bool]:
        count = self.count + 1
        mean = self.mean + (value - self.mean) / count
        cplus = self.cplus + value - mean - 0.01
        cminus = self.cminus + mean - value - 0.01
        minplus = min(self.minplus, cplus)
        minminus = min(self.minminus, cminus)
        alarm = count >= 30 and max(cplus - minplus, cminus - minminus) > 2.0
        if alarm:
            return _DetectorState(), True
        return _DetectorState(count, mean, cplus, cminus, minplus, minminus), False


@dataclass(frozen=True, slots=True)
class _GateState:
    values: tuple[Vector3, ...] = ()
    successes: tuple[Success3, ...] = ()
    eh03_features: tuple[tuple[float, float] | None, ...] = ()
    eh08_features: tuple[tuple[float, float] | None, ...] = ()
    eh11_distances: tuple[float, ...] = ()
    eh12_distances: tuple[float, ...] = ()
    nvar_count: int = 0
    nvar_sum_x: tuple[float, ...] = _NVAR_ZERO_VECTOR
    nvar_sum_xx: tuple[tuple[float, ...], ...] = _NVAR_ZERO_MATRIX
    nvar_sum_y: tuple[float, float, float] = _NVAR_ZERO_Y
    nvar_sum_xy: tuple[tuple[float, float, float], ...] = _NVAR_ZERO_XY
    detector: _DetectorState = _DetectorState()
    segment_start: int = 0


def _nvar_features(states: Sequence[Vector3], target_index: int) -> tuple[float, ...]:
    lagged = tuple(value for lag in range(1, 4) for value in states[target_index - lag])
    quadratic = tuple(
        lagged[left] * lagged[right]
        for left in range(9)
        for right in range(left, 9)
    )
    return (*lagged, *quadratic)


NvarSums = tuple[
    int,
    tuple[float, ...],
    tuple[tuple[float, ...], ...],
    tuple[float, float, float],
    tuple[tuple[float, float, float], ...],
]


def _append_nvar_sample(
    state: _GateState, states: Sequence[Vector3], label: Success3, target_index: int
) -> NvarSums:
    feature = _nvar_features(states, target_index)
    values = tuple(float(item) for item in label)
    sum_x = tuple(state.nvar_sum_x[index] + feature[index] for index in range(54))
    sum_xx = tuple(
        tuple(
            state.nvar_sum_xx[row][column] + feature[row] * feature[column]
            for column in range(54)
        )
        for row in range(54)
    )
    sum_y = cast(
        tuple[float, float, float],
        tuple(state.nvar_sum_y[index] + values[index] for index in range(3)),
    )
    sum_xy = tuple(
        cast(
            tuple[float, float, float],
            tuple(
                state.nvar_sum_xy[row][column] + feature[row] * values[column]
                for column in range(3)
            ),
        )
        for row in range(54)
    )
    return state.nvar_count + 1, sum_x, sum_xx, sum_y, sum_xy


def _advance_state(
    method: str,
    state: _GateState,
    history: tuple[CausalDrawRow, ...],
) -> _GateState:
    target_index = len(history) - 2
    portfolios = _source_portfolios(history[:-1])
    value, success = _score_sources(portfolios, history[-1].numbers)

    recurrence_feature = (
        _recurrence_feature(state.values[target_index - 30 : target_index])
        if method == "eh03" and target_index >= 30
        else None
    )
    h0_feature = (
        _h0_feature(state.values[target_index - 30 : target_index])
        if method == "eh08" and target_index >= 30
        else None
    )
    eh11_distances = state.eh11_distances
    if method == "eh11" and target_index >= 100:
        eh11_distances = (*eh11_distances, _mmd_squared(
            state.values[target_index - 20 : target_index],
            state.values[target_index - 100 : target_index - 20],
        ))
    eh12_distances = state.eh12_distances
    if method == "eh12" and target_index >= 100:
        eh12_distances = (
            *eh12_distances,
            _wasserstein_distance(state.successes[:target_index]),
        )

    nvar_count = state.nvar_count
    nvar_sum_x = state.nvar_sum_x
    nvar_sum_xx = state.nvar_sum_xx
    nvar_sum_y = state.nvar_sum_y
    nvar_sum_xy = state.nvar_sum_xy
    if method == "eh07" and target_index >= 3:
        nvar_count, nvar_sum_x, nvar_sum_xx, nvar_sum_y, nvar_sum_xy = (
            _append_nvar_sample(state, state.values, success, target_index)
        )

    detector = state.detector
    segment_start = state.segment_start
    if method == "eh15":
        failures = sum(not item for item in success) / 3.0
        detector, alarm = detector.update(failures)
        if alarm:
            segment_start = target_index + 1

    return _GateState(
        values=(*state.values, value),
        successes=(*state.successes, success),
        eh03_features=(*state.eh03_features, recurrence_feature),
        eh08_features=(*state.eh08_features, h0_feature),
        eh11_distances=eh11_distances,
        eh12_distances=eh12_distances,
        nvar_count=nvar_count,
        nvar_sum_x=nvar_sum_x,
        nvar_sum_xx=nvar_sum_xx,
        nvar_sum_y=nvar_sum_y,
        nvar_sum_xy=nvar_sum_xy,
        detector=detector,
        segment_start=segment_start,
    )


@dataclass(frozen=True, slots=True)
class _CachedState:
    history: tuple[CausalDrawRow, ...]
    state: _GateState


_STATE_CACHE: dict[str, _CachedState] = {}
_STATE_CACHE_LOCK = threading.RLock()


def _state_for(method: str, history: tuple[CausalDrawRow, ...]) -> _GateState:
    """Resume only from an identical history prefix; changed histories rebuild."""
    if not history:
        return _GateState()
    with _STATE_CACHE_LOCK:
        cached = _STATE_CACHE.get(method)
        if (
            cached is not None
            and len(cached.history) <= len(history)
            and history[: len(cached.history)] == cached.history
        ):
            state = cached.state
            start = len(cached.history)
            if start == len(history):
                return state
        else:
            state = _GateState()
            first_prefix = history[:1]
            cached = _CachedState(first_prefix, state)
            _STATE_CACHE[method] = cached
            start = 1
        for size in range(start + 1, len(history) + 1):
            prefix = history[:size]
            state = _advance_state(method, state, prefix)
            _STATE_CACHE[method] = _CachedState(prefix, state)
        return state


def clear_eh_k5_gate_caches() -> None:
    """Clear deterministic prefix caches for tests and isolated replays."""
    with _STATE_CACHE_LOCK:
        _STATE_CACHE.clear()
    _source_portfolios.cache_clear()


def _event_kernel_donor(successes: Sequence[Success3]) -> int:
    events = np.asarray(
        [tuple(float(not value) for value in row) for row in successes], dtype=float
    )
    target_index = len(events)
    if max(0, target_index - 20) < 100:
        return 0

    def feature(index: int) -> FloatArray:
        weights = 0.8 ** np.arange(20, dtype=float)
        return (events[index - 20 : index][::-1] * weights[:, None]).sum(axis=0) / weights.sum()

    training = events[20:target_index]
    design = np.asarray([feature(index) for index in range(20, target_index)], dtype=float)
    current = feature(target_index)
    risks: list[float] = []
    for donor in range(3):
        mean_x = design.mean(axis=0)
        mean_y = float(training[:, donor].mean())
        centered_x = design - mean_x
        beta = np.linalg.solve(
            centered_x.T @ centered_x / len(design) + 0.05 * np.eye(3),
            centered_x.T @ (training[:, donor] - mean_y) / len(design),
        )
        norm = float(np.abs(beta).sum())
        if norm > 0.75:
            beta *= 0.75 / norm
        risks.append(float(np.clip(mean_y + beta @ (current - mean_x), 0.0, 1.0)))
    best = min(risks)
    return next(index for index, risk in enumerate(risks) if risk <= best + 1e-12)


def _nvar_donor(state: _GateState, target_index: int) -> int:
    if state.nvar_count < 100:
        return 0
    count = state.nvar_count
    sum_x = np.asarray(state.nvar_sum_x, dtype=float)
    sum_xx = np.asarray(state.nvar_sum_xx, dtype=float)
    sum_y = np.asarray(state.nvar_sum_y, dtype=float)
    sum_xy = np.asarray(state.nvar_sum_xy, dtype=float)
    mean_y = sum_y / count
    mean_x = sum_x / count
    covariance = sum_xx / count - np.outer(mean_x, mean_x)
    cross = sum_xy / count - np.outer(mean_x, mean_y)
    beta = np.linalg.solve(covariance + 0.1 * np.eye(54), cross)
    current = np.asarray(_nvar_features(state.values, target_index))
    scores = np.clip(mean_y + (current - mean_x) @ beta, 0.0, 1.0)
    top = float(scores.max())
    return next(index for index, value in enumerate(scores) if top - float(value) <= 1e-12)


def _recurrence_donor(state: _GateState, target_index: int) -> int:
    if target_index < 30:
        return 0
    current = _recurrence_feature(state.values[target_index - 30 : target_index])
    candidates = [
        (feature, index)
        for index, feature in enumerate(state.eh03_features)
        if 30 <= index <= target_index - 30 and feature is not None
    ]
    if len(candidates) < 20:
        return 0
    ranked = sorted((_distance(current, feature), index) for feature, index in candidates)
    nearest = ranked[:20]
    rates = tuple(
        sum(int(state.successes[index][donor]) for _distance_value, index in nearest) / 20.0
        for donor in range(3)
    )
    return max(range(3), key=lambda donor: rates[donor])


def _h0_donor(state: _GateState, target_index: int) -> int:
    if target_index < 30:
        return 0
    current = _h0_feature(state.values[target_index - 30 : target_index])
    candidates = [
        (feature, index)
        for index, feature in enumerate(state.eh08_features)
        if 30 <= index < target_index - 30 and feature is not None
    ]
    if len(candidates) < 20:
        return 0
    ranked = sorted((_distance(current, feature), index) for feature, index in candidates)
    tied: list[int] = []
    start = 0
    while start < len(ranked):
        anchor = ranked[start][0]
        end = start + 1
        while end < len(ranked) and ranked[end][0] - anchor <= 1e-12:
            end += 1
        tied.extend(
            index
            for _distance_value, index in sorted(ranked[start:end], key=lambda row: row[1])
        )
        start = end
    nearest = tied[:20]
    if len(nearest) < 20:
        return 0
    counts = tuple(
        sum(int(state.successes[index][donor]) for index in nearest)
        for donor in range(3)
    )
    return max(range(3), key=lambda donor: (counts[donor], -donor))


def _mmd_donor(state: _GateState, target_index: int) -> int:
    if target_index < 100:
        return 0
    distance = _mmd_squared(
        state.values[target_index - 20 : target_index],
        state.values[target_index - 100 : target_index - 20],
    )
    calibration = state.eh11_distances[-100:]
    if len(calibration) < 40 or distance <= _nearest_rank_p90(calibration):
        return 0
    counts = tuple(
        sum(int(row[donor]) for row in state.successes[target_index - 20 : target_index])
        for donor in range(3)
    )
    return max(range(3), key=lambda donor: counts[donor])


def _wasserstein_donor(state: _GateState, target_index: int) -> int:
    if target_index < 100:
        return 0
    distance = _wasserstein_distance(state.successes[:target_index])
    calibration = state.eh12_distances[-100:]
    if len(calibration) < 40 or distance <= _nearest_rank_p90(calibration):
        return 0
    counts = tuple(
        sum(int(row[donor]) for row in state.successes[target_index - 20 : target_index])
        for donor in range(3)
    )
    return max(range(3), key=lambda donor: counts[donor])


def _changepoint_donor(state: _GateState, target_index: int) -> int:
    start = max(state.segment_start, target_index - 60)
    if target_index - start < 30:
        return 0
    counts = tuple(
        sum(int(row[donor]) for row in state.successes[start:target_index])
        for donor in range(3)
    )
    return max(range(3), key=lambda donor: counts[donor])


def _selected_donor(method: str, state: _GateState, target_index: int) -> int:
    if method == "eh03":
        return _recurrence_donor(state, target_index)
    if method == "eh06":
        return _event_kernel_donor(state.successes)
    if method == "eh07":
        return _nvar_donor(state, target_index)
    if method == "eh08":
        return _h0_donor(state, target_index)
    if method == "eh11":
        return _mmd_donor(state, target_index)
    if method == "eh12":
        return _wasserstein_donor(state, target_index)
    if method == "eh15":
        return _changepoint_donor(state, target_index)
    raise ValueError(f"unknown EH gate method: {method}")


class _BigLottoEHK5GateAdapter(PortfolioBetAdapter):
    min_history: ClassVar[int] = 1
    supported_lottery_types: ClassVar[tuple[LotteryType, ...]] = (LotteryType.BIG_LOTTO,)
    native_ticket_count: ClassVar[int] = 5
    method: ClassVar[str]

    def _predict_all(
        self,
        history: tuple[CausalDrawRow, ...],
        lottery_type: LotteryType,
    ) -> tuple[tuple[int, ...], ...]:
        del lottery_type
        state = _state_for(self.method, history)
        portfolios = _source_portfolios(history)
        target_index = len(history) - 1
        donor = _selected_donor(self.method, state, target_index)
        return portfolios[donor]


class BigLottoEH03RecurrenceGateAdapter(_BigLottoEHK5GateAdapter):
    strategy_id = "research_biglotto_eh03_k5_saved_portfolio_gate_v1"
    strategy_name = "EH03 Recurrence State Gate K5（歷史研究）"  # noqa: RUF001
    strategy_version = "v1.0.0"
    method = "eh03"


class BigLottoEH06EventKernelGateAdapter(_BigLottoEHK5GateAdapter):
    strategy_id = "research_biglotto_eh06_k5_event_kernel_gate_v1"
    strategy_name = "EH06 Event Kernel Gate K5（歷史研究）"  # noqa: RUF001
    strategy_version = "v1.0.0"
    method = "eh06"


class BigLottoEH07NvarGateAdapter(_BigLottoEHK5GateAdapter):
    strategy_id = "research_biglotto_eh07_k5_nvar_gate_v1"
    strategy_name = "EH07 NVAR Gate K5（歷史研究）"  # noqa: RUF001
    strategy_version = "v1.0.0"
    method = "eh07"


class BigLottoEH08H0PersistenceGateAdapter(_BigLottoEHK5GateAdapter):
    strategy_id = "research_biglotto_eh08_k5_h0_persistence_gate_v1"
    strategy_name = "EH08 H0 Persistence Gate K5（歷史研究）"  # noqa: RUF001
    strategy_version = "v1.0.0"
    method = "eh08"


class BigLottoEH11MmdGateAdapter(_BigLottoEHK5GateAdapter):
    strategy_id = "research_biglotto_eh11_k5_saved_portfolio_gate_v1"
    strategy_name = "EH11 MMD Gate K5（歷史研究）"  # noqa: RUF001
    strategy_version = "v1.0.0"
    method = "eh11"


class BigLottoEH12WassersteinGateAdapter(_BigLottoEHK5GateAdapter):
    strategy_id = "research_biglotto_eh12_k5_saved_portfolio_gate_v1"
    strategy_name = "EH12 Wasserstein Window Shift K5（歷史研究）"  # noqa: RUF001
    strategy_version = "v1.0.0"
    method = "eh12"


class BigLottoEH15ChangePointGateAdapter(_BigLottoEHK5GateAdapter):
    strategy_id = "research_biglotto_eh15_k5_changepoint_gate_v1"
    strategy_name = "EH15 ChangePoint G11 K5（歷史研究）"  # noqa: RUF001
    strategy_version = "v1.0.0"
    method = "eh15"


__all__ = [
    "BigLottoEH03RecurrenceGateAdapter",
    "BigLottoEH06EventKernelGateAdapter",
    "BigLottoEH07NvarGateAdapter",
    "BigLottoEH08H0PersistenceGateAdapter",
    "BigLottoEH11MmdGateAdapter",
    "BigLottoEH12WassersteinGateAdapter",
    "BigLottoEH15ChangePointGateAdapter",
    "clear_eh_k5_gate_caches",
]
