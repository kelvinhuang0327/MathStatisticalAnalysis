"""Exact audit and layout table for 539 and Power Lotto (plan task P4)."""

from __future__ import annotations

import json
from fractions import Fraction

import pytest
from tools import msa_other_lottery_audit as cli

from lottolab.application import power_lotto_best_layout as power_layouts
from lottolab.application import t539_best_layout as t539_layouts
from lottolab.application.other_lottery_win_probability_audit import (
    DAILY_539,
    POWER_LOTTO,
    audit_power,
    audit_t539,
    audit_to_json,
    layout_table,
    random_win_probability,
    single_ticket_probability,
)
from lottolab.application.power_lotto_exact import exact_power_success

CLUSTERED_539 = ((1, 2, 3, 4, 5), (1, 2, 3, 4, 6), (1, 2, 3, 5, 6))


def test_single_ticket_probabilities_match_the_exact_evaluators() -> None:
    assert single_ticket_probability(DAILY_539) == t539_layouts.exact_t539_success_probability(
        [(1, 2, 3, 4, 5)]
    )
    assert single_ticket_probability(POWER_LOTTO) == exact_power_success(
        [((1, 2, 3, 4, 5, 6), 1)]
    )
    single = single_ticket_probability(DAILY_539)
    assert random_win_probability(DAILY_539, 2) == 1 - (1 - single) ** 2
    with pytest.raises(ValueError, match="positive"):
        random_win_probability(DAILY_539, 0)
    with pytest.raises(ValueError, match="unsupported lottery"):
        single_ticket_probability("BIG_LOTTO")


@pytest.mark.parametrize("lottery", [DAILY_539, POWER_LOTTO])
def test_every_stored_layout_beats_random_tickets(lottery: str) -> None:
    rows = layout_table(lottery)
    stored = (
        t539_layouts.BEST_LAYOUT_SUCCESS_PROBABILITIES
        if lottery == DAILY_539
        else power_layouts.BEST_LAYOUT_SUCCESS_PROBABILITIES
    )
    assert [row.ticket_count for row in rows] == [1, *sorted(stored)]
    assert rows[0].structural_gain == 0
    for row in rows[1:]:
        assert row.best_known_probability == stored[row.ticket_count]
        assert row.structural_gain > 0
    proven = {row.ticket_count for row in rows if row.proven_optimal}
    if lottery == POWER_LOTTO:
        assert proven == {1, 2, 3, 4, 5, 7}


def test_t539_clustered_portfolio_loses_and_remap_recovers() -> None:
    audit = audit_t539(CLUSTERED_539)
    assert audit.probability == t539_layouts.exact_t539_success_probability(CLUSTERED_539)
    assert audit.structural_gain < 0
    assert audit.best_known_probability == Fraction(62521, 191919)
    assert audit.remapped_probability == audit.best_known_probability
    payload = audit_to_json(audit)
    assert payload["remapped_tickets"] == [[1, 2, 3, 4, 5], [6, 7, 8, 9, 10], [11, 12, 13, 14, 15]]
    assert payload["gap_to_best_known_percent"] == 16.4413

    six = audit_t539(tuple(tuple(range(start, start + 5)) for start in (1, 6, 11, 16, 21, 26)))
    assert six.best_known_probability is None
    assert six.remapped_tickets is None
    with pytest.raises(ValueError, match="at least one"):
        audit_t539(())


def test_power_portfolio_remap_reaches_the_stored_layout() -> None:
    tickets = (((1, 2, 3, 4, 5, 6), 1), ((1, 2, 3, 4, 5, 7), 1))
    audit = audit_power(tickets)
    assert audit.probability == exact_power_success(tickets)
    assert audit.remapped_probability == power_layouts.BEST_LAYOUT_SUCCESS_PROBABILITIES[2]
    assert audit.remapped_probability is not None
    assert audit.remapped_probability > audit.probability
    payload = audit_to_json(audit)
    assert payload["tickets"] == [
        {"numbers": [1, 2, 3, 4, 5, 6], "zone": 1},
        {"numbers": [1, 2, 3, 4, 5, 7], "zone": 1},
    ]


def test_cli(capsys: pytest.CaptureFixture[str]) -> None:
    text = ";".join(",".join(map(str, ticket)) for ticket in CLUSTERED_539)
    assert cli.main(["--lottery", DAILY_539, "--tickets", text]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["remapped_probability"] == "62521/191919"

    assert cli.main(["--lottery", DAILY_539, "--tickets", text, "--table"]) == 0
    assert "今彩539" in capsys.readouterr().out

    power = "1,2,3,4,5,6+1;1,2,3,4,5,7+1"
    assert cli.main(["--lottery", POWER_LOTTO, "--tickets", power, "--table"]) == 0
    assert "威力彩" in capsys.readouterr().out

    assert cli.main(["--lottery", POWER_LOTTO, "--layouts", "--table"]) == 0
    assert "7 | " in capsys.readouterr().out
    assert cli.main(["--lottery", DAILY_539, "--layouts"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["ticket_count"] == 1

    assert cli.main(["--lottery", POWER_LOTTO, "--tickets", "1,2,3,4,5,6"]) == 2
    assert "+zone" in capsys.readouterr().err
    assert cli.main(["--lottery", DAILY_539, "--tickets", "1,2,x"]) == 2
