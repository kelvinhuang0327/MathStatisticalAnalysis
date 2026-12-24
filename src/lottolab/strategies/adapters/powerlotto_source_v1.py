"""Source-parity helpers for POWER_LOTTO migrations.

These helpers are separate from frozen strategy implementations.  Their input
is the history in the order supplied by the original caller, which is not
necessarily chronological.
"""

from lottolab.strategies.adapters.powerlotto_biglotto_core import (
    markov_ticket,
    zone_balance_ticket,
)
from lottolab.strategies.adapters.powerlotto_wave1 import P638HistoryRow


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
