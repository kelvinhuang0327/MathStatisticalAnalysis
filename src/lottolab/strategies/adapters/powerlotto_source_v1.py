"""Source-parity helpers for POWER_LOTTO migrations.

These helpers are separate from frozen strategy implementations.  Their input
is the history in the order supplied by the original caller, which is not
necessarily chronological.
"""

from lottolab.strategies.adapters.powerlotto_biglotto_core import (
    deviation_ticket,
    hot_cold_mix_ticket,
    markov_ticket,
    statistical_ticket,
    zone_balance_ticket,
)
from lottolab.strategies.adapters.powerlotto_wave1 import (
    P638FirstZoneTicketSet,
    P638HistoryRow,
    P638StrategySpec,
)


def source_engine_history(
    history: tuple[P638HistoryRow, ...],
) -> tuple[P638HistoryRow, ...]:
    """Apply the donor engine's exact string-based history-order check.

    Draw identifiers of differing lengths can make this order differ from date
    order; preserving that behavior is necessary for source parity.
    """
    if len(history) > 1 and history[0].draw > history[-1].draw:
        return tuple(reversed(history))
    return history


def source_markov_ticket(history: tuple[P638HistoryRow, ...]) -> tuple[int, ...]:
    """Apply the original Markov ordering rule before the shared algorithm."""
    return markov_ticket(source_engine_history(history))


def source_zone_balance_ticket(history: tuple[P638HistoryRow, ...]) -> tuple[int, ...]:
    """Apply the original zone-balance ordering rule before the shared algorithm."""
    return zone_balance_ticket(source_engine_history(history))


def _tme_optimizer_source_v1(history: tuple[P638HistoryRow, ...]) -> P638FirstZoneTicketSet:
    """Fix the Markov input order while retaining the existing statistical settings."""
    return (
        statistical_ticket(history),
        deviation_ticket(history),
        source_markov_ticket(history),
        hot_cold_mix_ticket(history),
    )


TME_OPTIMIZER_SOURCE_V1 = P638StrategySpec(
    strategy_id="power_biglotto_tme_optimizer_4bet__source_v1",
    strategy_version="v1-source-order-p638",
    native_ticket_count=4,
    min_history=1,
    source_paths=("src/lottolab/strategies/adapters/powerlotto_source_v1.py",),
    provenance=(
        "Experimental source-order correction for the original TME optimizer; "
        "existing product statistical settings are retained and can differ from the donor. "
        "Not registered for replay pending source-parity acceptance."
    ),
    _predictor=_tme_optimizer_source_v1,
)
