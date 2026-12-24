"""Regression checks for source-engine history ordering."""

from lottolab.strategies.adapters.powerlotto_biglotto_core import markov_ticket
from lottolab.strategies.adapters.powerlotto_source_v1 import (
    source_engine_history,
    source_markov_ticket,
)
from lottolab.strategies.adapters.powerlotto_wave1 import P638HistoryRow


def _row(draw: str, date: str, numbers: tuple[int, ...]) -> P638HistoryRow:
    return P638HistoryRow(draw=draw, date=date, numbers=numbers, second_number=1)


def test_source_order_preserves_string_comparison_across_identifier_lengths() -> None:
    old = _row("99000032", "2010-04-22", (1, 2, 3, 4, 5, 6))
    new = _row("104000010", "2015-02-02", (7, 8, 9, 10, 11, 12))

    assert source_engine_history((old, new)) == (new, old)
    assert source_markov_ticket((old, new)) == markov_ticket((new, old))


def test_source_order_handles_descending_equal_and_short_histories() -> None:
    old = _row("114000001", "2025-01-02", (1, 2, 3, 4, 5, 6))
    new = _row("114000002", "2025-01-06", (7, 8, 9, 10, 11, 12))

    assert source_engine_history((new, old)) == (old, new)
    assert source_engine_history((old, new)) == (old, new)
    assert source_engine_history((old, old)) == (old, old)
    assert source_engine_history((old,)) == (old,)
    assert source_engine_history(()) == ()
