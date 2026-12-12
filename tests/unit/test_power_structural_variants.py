"""Power structural variants use both zones and respect selection boundaries."""

from __future__ import annotations

import json
import sqlite3
from fractions import Fraction
from pathlib import Path

import pytest
from tools import msa_structural_variants as cli

from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.application.replay_official_ranking import score_period
from lottolab.infrastructure.persistence.replay_backfill_store import SCHEMA_SQL


def test_power_variant_is_exact_and_preserves_zone_preferences() -> None:
    tickets = (((1, 2, 3, 4, 5, 6), 3), ((1, 2, 3, 4, 5, 7), 3))
    variant = cli.power_variant("demo", tickets)
    assert variant.strategy_id == "demo_layout"
    assert variant.original_probability == exact_power_success(tickets)
    assert variant.structural_probability == exact_power_success(variant.tickets)
    assert variant.structural_probability > variant.original_probability
    assert variant.tickets[0][1] == 3
    assert len({ticket[1] for ticket in variant.tickets}) == 2
    assert {n for ticket, _ in tickets for n in ticket} <= {
        n for ticket, _ in variant.tickets for n in ticket
    }


def test_unknown_layout_keeps_original() -> None:
    tickets = (((1, 2, 3, 4, 5, 6), 4),)
    variant = cli.power_variant("single", tickets)
    assert variant.tickets == tickets
    assert variant.structural_probability == variant.original_probability


@pytest.mark.parametrize("matches", range(7))
@pytest.mark.parametrize("zone_matches", (False, True))
def test_enumeration_prize_condition_matches_ranking(
    matches: int, zone_matches: bool
) -> None:
    ticket = (1, 2, 3, 4, 5, 6)
    winning = tuple(range(1, matches + 1)) + tuple(range(7, 13 - matches))
    result = score_period("POWER_LOTTO", (ticket,), winning, 1 if zone_matches else 2, (1,))
    assert result == (matches >= 3 or (matches >= 1 and zone_matches))


def test_power_cli_ignores_later_cells_and_keeps_database_read_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    database = tmp_path / "copy.db"
    with sqlite3.connect(database) as connection:
        connection.executescript(SCHEMA_SQL)
        for draw in ("114000065", "114000066"):
            connection.execute(
                "INSERT INTO replay_backfill_cells(cell_identity,lottery_type,strategy_id,"
                "strategy_version,execution_version,dataset_identity,target_draw_id,"
                "target_draw_date,execution_status,result_identity,payload_json) "
                "VALUES (?, 'POWER_LOTTO','demo','v','e','d',?,?,'COMPLETE','r','{}')",
                (draw, draw, draw),
            )
            for position, special in enumerate((3, 3)):
                connection.execute(
                    "INSERT INTO replay_backfill_tickets(cell_identity,ticket_position,"
                    "main_numbers_json,special_numbers_json) VALUES (?,?,?,?)",
                    (draw, position, json.dumps([1, 2, 3, 4, 5, 6 + position]),
                     json.dumps([special])),
                )
    before = database.read_bytes()
    assert cli.main(["--database", str(database), "--lottery", "POWER_LOTTO"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["definition"] == "OFFICIAL_ANY_PRIZE"
    assert payload["selection_end"] == "114000065"
    [variant] = payload["variants"]
    assert variant["strategy_id"] == "demo_layout"
    assert variant["target_draw_id"] == "114000065"
    assert Fraction(*variant["structural_win_probability_exact"]) > Fraction(
        *variant["original_win_probability_exact"]
    )
    assert database.read_bytes() == before
    assert cli.main(
        ["--database", str(database), "--lottery", "POWER_LOTTO", "--definition",
         "OFFICIAL_RANKED_PRIZE"]
    ) == 2
    assert "requires OFFICIAL_ANY_PRIZE" in capsys.readouterr().err
