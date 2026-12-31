"""Source-parity successors for Power Lotto replay."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

from collections.abc import Callable

from lottolab.strategies.adapters.cross_lottery_spr4_mwsc import source_mwsc_3bet
from lottolab.strategies.adapters.powerlotto_biglotto_core import numpy_argsort
from lottolab.strategies.adapters.powerlotto_spr4_orthogonal import predict as orthogonal_predict
from lottolab.strategies.adapters.powerlotto_wave1 import (
    P638FirstZoneTicketSet,
    P638HistoryRow,
    P638StrategySpec,
    _fourier_rhythm_fixed_window_scores,
)
from lottolab.strategies.adapters.powerlotto_wave2 import (
    _apriori_scores,
    _lag_reversion_scores,
    _lead_lag_scores,
    _momentum_scores,
)

_Score = Callable[[tuple[P638HistoryRow, ...]], dict[int, float]]


def _ranked(
    history: tuple[P638HistoryRow, ...],
    scores_for_history: _Score,
) -> P638FirstZoneTicketSet:
    scores = scores_for_history(history)
    ranked = tuple(
        index + 1 for index in reversed(numpy_argsort([scores[n] for n in range(1, 39)]))
    )
    return (tuple(sorted(ranked[:6])), tuple(sorted(ranked[6:12])))


def _apriori(history: tuple[P638HistoryRow, ...]) -> P638FirstZoneTicketSet:
    return _ranked(history, _apriori_scores)


def _lag(history: tuple[P638HistoryRow, ...]) -> P638FirstZoneTicketSet:
    return _ranked(history, _lag_reversion_scores)


def _lead(history: tuple[P638HistoryRow, ...]) -> P638FirstZoneTicketSet:
    return _ranked(history, _lead_lag_scores)


def _momentum(history: tuple[P638HistoryRow, ...]) -> P638FirstZoneTicketSet:
    return _ranked(history, _momentum_scores)


def _fourier_rhythm(history: tuple[P638HistoryRow, ...]) -> P638FirstZoneTicketSet:
    return _ranked(history, _fourier_rhythm_fixed_window_scores)


_SOURCE = "src/lottolab/strategies/adapters/powerlotto_spr4_source_parity.py"


def _spec(
    old_id: str,
    donor: str,
    predictor: Callable[[tuple[P638HistoryRow, ...]], P638FirstZoneTicketSet],
    *,
    min_history: int = 30,
) -> P638StrategySpec:
    return P638StrategySpec(
        strategy_id=f"{old_id}__source_parity_v1",
        strategy_version="v1-p638-spr4-source-parity",
        native_ticket_count=2,
        min_history=min_history,
        source_paths=(donor, _SOURCE),
        provenance=(
            f"source-ranking successor_of:{old_id}; donor:{donor}; "
            "NumPy 1.26.2 legacy float64 argsort tie order; "
            "second zone uses the existing P638 shared predictor"
        ),
        _predictor=predictor,
    )


SPR4_RANK_STRATEGIES: tuple[P638StrategySpec, ...] = (
    _spec("power_apriori_2bet", "tools/power_apriori_audit.py", _apriori),
    _spec("lag_reversion_2bet", "tools/power_lag_reversion.py", _lag),
    _spec("power_lead_lag_2bet", "tools/power_lead_lag_audit.py", _lead),
    _spec("power_momentum_2bet", "tools/power_momentum_audit.py", _momentum),
    _spec(
        "power_fourier_rhythm_2bet",
        "lottery_api/models/p93_tierb_replay_adapters.py",
        _fourier_rhythm,
        min_history=100,
    ),
)

SPR4_SOURCE_STRATEGIES: tuple[P638StrategySpec, ...] = (
    *SPR4_RANK_STRATEGIES,
    P638StrategySpec(
        strategy_id="power_biglotto_mwsc_3bet__source_parity_v1",
        strategy_version="v1-p638-spr4-source-parity",
        native_ticket_count=3,
        min_history=30,
        source_paths=("tools/test_mwsc.py", _SOURCE),
        provenance="MWSC source-parity successor; second zone uses the shared P638 predictor",
        _predictor=source_mwsc_3bet,
    ),
    P638StrategySpec(
        strategy_id="power_orthogonal_5bet__source_parity_v1",
        strategy_version="v1-p638-spr4-source-parity",
        native_ticket_count=5,
        min_history=30,
        source_paths=("source_p128_phase2.py", _SOURCE),
        provenance="Orthogonal source-parity successor; second zone uses the shared P638 predictor",
        _predictor=orthogonal_predict,
    ),
)
