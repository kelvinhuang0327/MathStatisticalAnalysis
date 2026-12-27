"""The shared Big Lotto annealing engine accepts K16-K20 and counts them exactly."""

from __future__ import annotations

import shutil

import pytest

from lottolab.application.biglotto_layout_catalog import (
    OFFICIAL_ANY_PRIZE,
    best_known_layout,
    exact_win_probability,
)
from lottolab.research import biglotto_k21_k54_anneal_r3 as engine


def _require_cc() -> None:
    if shutil.which("cc") is None:
        pytest.skip("no C compiler (cc) available to run the search engine")


def test_c_exact_count_matches_python_at_k16() -> None:
    _require_cc()
    choice = best_known_layout(16, OFFICIAL_ANY_PRIZE)
    assert choice is not None
    result = engine._run_c(choice.tickets, 0, 1)  # pyright: ignore[reportPrivateUsage]
    expected = engine.TOTAL - int(choice.probability * engine.TOTAL)
    assert result["old_losing"] == result["new_losing"] == expected


def test_exchange_moves_return_an_exactly_counted_layout() -> None:
    _require_cc()
    choice = best_known_layout(17, OFFICIAL_ANY_PRIZE)
    assert choice is not None
    result = engine._run_c(choice.tickets, 1, 7, exchange_permille=500)  # pyright: ignore[reportPrivateUsage]
    tickets = tuple(tuple(ticket) for ticket in result["tickets"])
    probability = exact_win_probability(tickets, OFFICIAL_ANY_PRIZE)
    assert result["new_losing"] == engine.TOTAL - int(probability * engine.TOTAL)


def test_ticket_count_range() -> None:
    with pytest.raises(ValueError, match=r"16\.\.54"):
        engine._run_c(((1, 2, 3, 4, 5, 6),) * 15, 0, 1)  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(ValueError, match="exchange_permille"):
        engine._run_c(((1, 2, 3, 4, 5, 6),) * 16, 0, 1, exchange_permille=1001)  # pyright: ignore[reportPrivateUsage]
