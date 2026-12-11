"""Structural ("_layout") variants of strategy portfolios (plan task S1)."""

from __future__ import annotations

import json
import random
import sqlite3
from fractions import Fraction
from itertools import combinations, islice
from pathlib import Path

import pytest
from tools import msa_structural_variants as cli

from lottolab.application.biglotto_layout_catalog import (
    OFFICIAL_ANY_PRIZE,
    OFFICIAL_RANKED_PRIZE,
    best_known_layout,
    exact_win_probability,
)
from lottolab.application.biglotto_structural_variants import (
    structural_strategy_id,
    structural_variant,
    structural_variants,
)
from lottolab.domain.draws import LotteryType
from lottolab.infrastructure.persistence.replay_backfill_store import SCHEMA_SQL
from lottolab.strategies.adapters.base import CausalDrawRow
from lottolab.strategies.adapters.biglotto_wave5 import BigLottoVariantHistoryAdapter
from lottolab.strategies.adapters.biglotto_wave6 import (
    BigLottoAutoOptimizerAlphaAdapter,
    BigLottoTenBetBacktestAdapter,
)

CLUSTERED = (
    (1, 2, 3, 4, 5, 6),
    (1, 2, 3, 4, 5, 7),
    (1, 2, 3, 4, 6, 7),
    (1, 2, 3, 5, 6, 7),
    (1, 2, 4, 5, 6, 7),
)


def _history(count: int) -> tuple[CausalDrawRow, ...]:
    generator = random.Random(20261211)
    return tuple(
        CausalDrawRow(
            draw=f"{index:09d}",
            date=f"2020-{(index % 12) + 1:02d}-{(index % 28) + 1:02d}",
            numbers=tuple(sorted(generator.sample(range(1, 50), 6))),
        )
        for index in range(1, count + 1)
    )


def test_variant_id_gets_the_layout_suffix() -> None:
    assert structural_strategy_id("demo") == "demo_layout"
    with pytest.raises(ValueError, match="not a source strategy id"):
        structural_strategy_id("demo_layout")
    with pytest.raises(ValueError, match="not a source strategy id"):
        structural_strategy_id("")


@pytest.mark.parametrize(
    ("adapter_class", "ticket_count"),
    [
        (BigLottoTenBetBacktestAdapter, 10),
        (BigLottoVariantHistoryAdapter, 11),
        (BigLottoAutoOptimizerAlphaAdapter, 20),
    ],
)
def test_real_strategies_never_lose_win_probability(
    adapter_class: type[BigLottoTenBetBacktestAdapter]
    | type[BigLottoVariantHistoryAdapter]
    | type[BigLottoAutoOptimizerAlphaAdapter],
    ticket_count: int,
) -> None:
    produced = adapter_class().get_bets(_history(300), LotteryType.BIG_LOTTO)[:ticket_count]
    assert len(produced) == ticket_count

    variant = structural_variant(adapter_class.strategy_id, produced)

    assert variant.strategy_id == adapter_class.strategy_id + "_layout"
    assert variant.original_tickets == produced
    assert variant.original_probability == exact_win_probability(produced, OFFICIAL_ANY_PRIZE)
    assert variant.structural_probability == exact_win_probability(
        variant.tickets, OFFICIAL_ANY_PRIZE
    )
    assert variant.structural_probability >= variant.original_probability
    choice = best_known_layout(ticket_count, OFFICIAL_ANY_PRIZE)
    assert choice is not None
    assert variant.structural_probability == choice.probability
    assert variant.structural_probability > variant.random_probability
    preferred = {number for ticket in produced for number in ticket}
    kept = {number for ticket in variant.tickets for number in ticket}
    assert kept <= preferred or preferred <= kept


def test_ten_tickets_reach_the_proven_k10_optimum() -> None:
    spread = tuple(tuple(range(start, start + 6)) for start in (10, 16, 22, 28, 34))
    variant = structural_variant("demo", CLUSTERED + spread)
    assert variant.structural_probability == Fraction(536005, 1827672)
    assert variant.gain > 0


def test_ranked_definition_and_repeated_tickets() -> None:
    repeated = CLUSTERED + CLUSTERED[:1]
    variant = structural_variant("demo", repeated, OFFICIAL_RANKED_PRIZE)
    assert variant.definition == OFFICIAL_RANKED_PRIZE
    assert len(set(variant.tickets)) == len(repeated)
    assert variant.structural_probability >= variant.original_probability
    assert variant.structural_probability == exact_win_probability(
        variant.tickets, OFFICIAL_RANKED_PRIZE
    )


def test_original_already_best_is_kept() -> None:
    disjoint = tuple(tuple(range(start, start + 6)) for start in (1, 7, 13))
    variant = structural_variant("demo", disjoint)
    assert variant.tickets == disjoint
    assert variant.gain == 0


def test_unsupported_counts_are_reported_not_dropped() -> None:
    twenty_six = tuple(islice(combinations(range(1, 50), 6), 26))
    variants, unsupported = structural_variants({"ok": CLUSTERED, "big": twenty_six})
    assert [variant.strategy_id for variant in variants] == ["ok_layout"]
    assert [(item.source_strategy_id, item.ticket_count) for item in unsupported] == [
        ("big", 26)
    ]
    with pytest.raises(ValueError, match="exactly 6 numbers"):
        structural_variant("bad", ((1, 2, 3),))


def _database(path: Path) -> None:
    rows = {
        "clustered": [
            ("115000010", "2026-01-01", ((1, 7, 13, 19, 25, 31),)),
            ("115000011", "2026-01-08", CLUSTERED),
            ("999999999", "2027-01-01", ((8, 9, 10, 11, 12, 13),)),
        ],
        "big": [
            ("115000011", "2026-01-08", tuple(islice(combinations(range(1, 50), 6), 26)))
        ],
    }
    with sqlite3.connect(path) as connection:
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_runs(run_id, manifest_json, expected_cells) "
            "VALUES ('run-1', '{}', 3)"
        )
        for strategy_id, cells in rows.items():
            for draw_id, date, tickets in cells:
                cell = f"{strategy_id}-{draw_id}"
                connection.execute(
                    "INSERT INTO replay_backfill_cells(cell_identity, lottery_type, strategy_id, "
                    "strategy_version, execution_version, dataset_identity, target_draw_id, "
                    "target_draw_date, execution_status, result_identity, payload_json) "
                    "VALUES (?, 'BIG_LOTTO', ?, 'v1', 'e1', 'd1', ?, ?, 'COMPLETE', 'r', '{}')",
                    (cell, strategy_id, draw_id, date),
                )
                connection.execute(
                    "INSERT INTO replay_backfill_run_cells VALUES ('run-1', ?)", (cell,)
                )
                for position, ticket in enumerate(tickets):
                    connection.execute(
                        "INSERT INTO replay_backfill_tickets(cell_identity, ticket_position, "
                        "main_numbers_json, special_numbers_json) VALUES (?, ?, ?, '[]')",
                        (cell, position, json.dumps(list(ticket))),
                    )


def test_cli_lists_variants_from_a_database_copy_read_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    database = tmp_path / "copy.db"
    _database(database)
    before = database.read_bytes()

    assert cli.main(["--database", str(database)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["run_id"] == "ALL_RUNS"
    assert payload["definition"] == OFFICIAL_RANKED_PRIZE
    assert payload["selection_end"] == "115000011"
    [variant] = payload["variants"]
    expected = structural_variant("clustered", CLUSTERED, OFFICIAL_RANKED_PRIZE)
    assert variant["strategy_id"] == "clustered_layout"
    assert variant["target_draw_id"] == "115000011"
    assert variant["original_tickets"] == [list(ticket) for ticket in CLUSTERED]
    assert variant["tickets"] == [list(ticket) for ticket in expected.tickets]
    assert variant["gain_percentage_points"] > 0
    assert Fraction(*variant["original_win_probability_exact"]) == expected.original_probability
    assert Fraction(*variant["structural_win_probability_exact"]) == expected.structural_probability
    assert payload["unsupported"][0]["source_strategy_id"] == "big"
    assert database.read_bytes() == before

    assert (
        cli.main(
            [
                "--database",
                str(database),
                "--strategy-id",
                "clustered",
                "--definition",
                OFFICIAL_ANY_PRIZE,
            ]
        )
        == 0
    )
    any_payload = json.loads(capsys.readouterr().out)
    [any_variant] = any_payload["variants"]
    any_expected = structural_variant("clustered", CLUSTERED, OFFICIAL_ANY_PRIZE)
    assert any_payload["definition"] == OFFICIAL_ANY_PRIZE
    assert (
        Fraction(*any_variant["original_win_probability_exact"])
        == any_expected.original_probability
    )
    assert (
        Fraction(*any_variant["structural_win_probability_exact"])
        == any_expected.structural_probability
    )

    assert cli.main(["--database", str(database), "--strategy-id", "clustered", "--table"]) == 0
    table = capsys.readouterr().out
    assert "定義: OFFICIAL_RANKED_PRIZE" in table
    assert "clustered_layout | 5 |" in table
    assert "big" not in table
    assert cli.main(["--database", str(database), "--strategy-id", "none"]) == 2
    assert "no COMPLETE" in capsys.readouterr().err
    assert cli.main(["--database", str(tmp_path / "missing.db")]) == 2
