"""Exact win-probability audit of one portfolio (plan task A1)."""

from __future__ import annotations

import json
from fractions import Fraction
from pathlib import Path
from typing import cast

import pytest
from tools import msa_win_probability_audit as cli

from lottolab.application.biglotto_layout_catalog import (
    OFFICIAL_ANY_PRIZE,
    OFFICIAL_RANKED_PRIZE,
    disjoint_layout,
    random_win_probability,
)
from lottolab.application.biglotto_win_probability_audit import (
    audit_portfolio,
    audit_to_json,
)

OVERLAPPING_FIVE = (
    (1, 2, 3, 4, 5, 6),
    (1, 2, 3, 4, 5, 7),
    (10, 20, 30, 40, 41, 42),
    (11, 12, 13, 14, 15, 16),
    (21, 22, 23, 24, 25, 26),
)


def test_disjoint_portfolio_already_has_the_best_known_probability() -> None:
    audit = audit_portfolio(disjoint_layout(5))
    ranked, any_prize = audit.definitions
    assert ranked.definition == OFFICIAL_RANKED_PRIZE
    assert ranked.probability == Fraction(237365, 3267957)
    assert any_prize.probability == Fraction(547495, 3579191)
    for item in audit.definitions:
        assert item.gap_to_best_known == 0
        assert item.remapped_probability == item.probability
        assert item.structural_gain == item.probability - random_win_probability(
            item.definition, 5
        )
        assert item.structural_gain > 0


def test_overlapping_portfolio_shows_a_structural_loss_that_remapping_removes() -> None:
    audit = audit_portfolio(OVERLAPPING_FIVE)
    for item in audit.definitions:
        assert item.structural_gain < 0
        gap = item.gap_to_best_known
        assert gap is not None and gap > 0
        assert item.remapped_probability == item.best_known_probability
        assert item.remapped_tickets is not None
        assert {1, 2, 3, 4, 5} <= {n for ticket in item.remapped_tickets for n in ticket}


def test_counts_without_a_known_layout_still_get_exact_and_random_figures() -> None:
    tickets = tuple(tuple(range(start, start + 6)) for start in range(1, 44, 3)) + tuple(
        tuple(range(start, start + 6)) for start in range(2, 34, 3)
    )
    assert len(tickets) == 26
    audit = audit_portfolio(tickets)
    for item in audit.definitions:
        assert item.best_known_source is None
        assert item.gap_to_best_known is None
        assert item.remapped_probability is None
        assert 0 < item.probability < 1


def test_duplicates_are_flagged_and_invalid_tickets_rejected() -> None:
    assert audit_portfolio(((1, 2, 3, 4, 5, 6), (6, 5, 4, 3, 2, 1))).has_duplicate_tickets
    with pytest.raises(ValueError, match="exactly 6 numbers"):
        audit_portfolio(((1, 2, 3, 4, 5),))
    with pytest.raises(ValueError, match="range 1-49"):
        audit_portfolio(((1, 2, 3, 4, 5, 50),))
    with pytest.raises(ValueError, match="at least one ticket"):
        audit_portfolio(())


def test_json_shape_keeps_exact_fractions() -> None:
    payload = audit_to_json(audit_portfolio(disjoint_layout(1)))
    assert payload["ticket_count"] == 1
    entries = cast(list[dict[str, object]], payload["definitions"])
    ranked = entries[0]
    assert ranked["probability"] == "3629/249711"
    assert ranked["probability_percent"] == 1.4533
    assert ranked["structural_gain"] == "0/1"
    assert ranked["best_known_source"] == "disjoint"
    assert entries[1]["definition"] == OFFICIAL_ANY_PRIZE


def test_cli_prints_json_and_table(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["--tickets", "1,2,3,4,5,6;7,8,9,10,11,12"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ticket_count"] == 2

    portfolio = tmp_path / "portfolio.json"
    portfolio.write_text(json.dumps({"tickets": [list(t) for t in OVERLAPPING_FIVE]}))
    assert cli.main(["--json", str(portfolio), "--table"]) == 0
    table = capsys.readouterr().out
    assert "正式排名獎 (不含普獎)" in table
    assert "任何獎 (含普獎)" in table
    assert "結構增益 -" in table


def test_cli_rejects_bad_input(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--tickets", "1,2,x,4,5,6"]) == 2
    assert "comma-separated integers" in capsys.readouterr().err
    bad = tmp_path / "bad.json"
    bad.write_text('{"tickets": [[1, 2, 3, 4, 5, "6"]]}')
    assert cli.main(["--json", str(bad)]) == 2
    assert "JSON array of integers" in capsys.readouterr().err
    assert cli.main(["--json", str(tmp_path / "missing.json")]) == 2
