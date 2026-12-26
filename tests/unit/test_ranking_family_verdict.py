from __future__ import annotations

from typing import Any

import pytest

from lottolab.application.ranking_family_verdict import family_verdict


def _row(
    strategy_id: str,
    *,
    p_value: float | None,
    exact: float | None = 0.10,
    baseline: float | None = 0.10,
    rank: int | None = 1,
    gain: float | None = 0.0,
) -> dict[str, Any]:
    return {
        "strategy_id": strategy_id,
        "strategy_name": strategy_id.upper(),
        "ticket_count": 5,
        "rank": rank,
        "exact_expectation": exact,
        "baseline": baseline,
        "predictive_gain": gain,
        "predictive_gain_p_value": p_value,
    }


def test_empty_page_has_not_enough_data() -> None:
    result = family_verdict([])
    assert result["verdict"] == "NOT_ENOUGH_DATA"
    assert (result["ranked"], result["tested"], result["best"]) == (0, 0, None)


def test_layout_gain_without_significant_prediction_is_layout_only() -> None:
    rows = [
        _row("structural", p_value=0.03, exact=0.12),
        *(_row(f"plain-{index}", p_value=0.5) for index in range(9)),
    ]
    result = family_verdict(rows)
    # 0.03 alone looks significant; Holm over 10 tests gives 0.3.
    assert result["verdict"] == "LAYOUT_ONLY"
    assert result["layout_above_random"] == 1
    assert (result["tested"], result["holm_significant"], result["bh_significant"]) == (10, 0, 0)
    assert result["best"]["strategy_id"] == "structural"
    assert result["best"]["p_holm"] == pytest.approx(0.3)


def test_prediction_that_survives_holm_is_reported() -> None:
    rows = [_row("edge", p_value=0.0001, gain=0.02), _row("plain", p_value=0.6)]
    result = family_verdict(rows)
    assert result["verdict"] == "PREDICTION_SIGNIFICANT"
    assert result["holm_significant"] == 1
    assert result["best"] == {
        "strategy_id": "edge",
        "strategy_name": "EDGE",
        "ticket_count": 5,
        "predictive_gain": 0.02,
        "p_value": 0.0001,
        "p_holm": pytest.approx(0.0002),
    }


def test_no_layout_and_no_prediction_is_no_edge() -> None:
    result = family_verdict([_row("a", p_value=0.4), _row("b", p_value=0.9)])
    assert result["verdict"] == "NO_EDGE"


def test_unranked_rows_and_missing_values_are_left_out() -> None:
    rows = [
        _row("alias", p_value=0.0001, exact=0.5, rank=None),
        _row("no-p", p_value=None, exact=None),
        _row("ranked", p_value=0.2),
    ]
    result = family_verdict(rows)
    assert (result["ranked"], result["tested"], result["layout_above_random"]) == (2, 1, 0)
    assert result["best"]["strategy_id"] == "ranked"
    assert result["verdict"] == "NO_EDGE"


def test_bh_is_looser_than_holm() -> None:
    rows = [_row(f"s{index}", p_value=0.02) for index in range(3)]
    result = family_verdict(rows)
    assert result["holm_significant"] == 0  # 3 x 0.02 = 0.06
    assert result["bh_significant"] == 3  # all q-values 0.02


def test_identical_ticket_sequences_are_one_family_test() -> None:
    first = _row("first", p_value=0.02)
    duplicate = _row("duplicate", p_value=0.02)
    other = _row("other", p_value=0.6)
    for row, fingerprint in ((first, "same"), (duplicate, "same"), (other, "different")):
        row.update(comparison_group_id="group", ticket_sequence_fingerprint=fingerprint)
    result = family_verdict([first, duplicate, other])
    assert result["ranked"] == 3
    assert result["tested"] == 2
    assert result["best"]["p_holm"] == pytest.approx(0.04)
