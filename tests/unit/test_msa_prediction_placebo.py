from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import numpy as np
from tools.msa_prediction_placebo import (
    LoadedData,
    empirical_upper_tail_pvalue,
    lag_curve,
    load_data,
    random_main_draws,
)

from lottolab.application.replay_official_ranking import exact_daily_539_portfolio_probability


def _cell_payload(draw_id: int, main_numbers: list[int]) -> str:
    return json.dumps(
        {
            "cutoff_draw_id": str(draw_id - 1),
            "predicted_tickets": [
                {"main_numbers": main_numbers, "special_number": None, "ticket_position": 1}
            ],
            "hit_details": [
                {"ticket_position": 1, "zone1_hits": 5, "zone2_hit": False, "is_winner": True}
            ],
        }
    )


def test_load_data_chooses_longest_dataset_and_checks_draw_evidence(tmp_path: Path) -> None:
    database = tmp_path / "replay.sqlite3"
    connection = sqlite3.connect(database)
    connection.executescript(
        """
        CREATE TABLE replay_backfill_execution_lineage(
            decision_type TEXT, lottery_type TEXT, strategy_id TEXT,
            strategy_version TEXT, execution_version TEXT,
            replacement_execution_version TEXT
        );
        CREATE TABLE replay_backfill_cells(
            lottery_type TEXT, strategy_id TEXT, strategy_version TEXT,
            execution_version TEXT, dataset_identity TEXT, target_draw_id TEXT,
            execution_status TEXT, payload_json TEXT
        );
        CREATE TABLE replay_backfill_targets(
            lottery_type TEXT, target_draw_id TEXT, actual_main_numbers_json TEXT,
            actual_special_numbers_json TEXT
        );
        INSERT INTO replay_backfill_execution_lineage VALUES
            ('ACTIVATE','DAILY_539','alpha','v1','exec-1',NULL);
        """
    )
    target_ids = (114999998, 114999999, 115000000)
    main = [1, 2, 3, 4, 5]
    for draw_id in target_ids:
        connection.execute(
            "INSERT INTO replay_backfill_targets VALUES(?,?,?,?)",
            ("DAILY_539", str(draw_id), json.dumps(main), "[]"),
        )
        connection.execute(
            "INSERT INTO replay_backfill_cells VALUES(?,?,?,?,?,?,?,?)",
            (
                "DAILY_539",
                "alpha",
                "v1",
                "exec-1",
                "full",
                str(draw_id),
                "COMPLETE",
                _cell_payload(draw_id, main),
            ),
        )
    for draw_id in target_ids[-2:]:
        connection.execute(
            "INSERT INTO replay_backfill_cells VALUES(?,?,?,?,?,?,?,?)",
            (
                "DAILY_539",
                "alpha",
                "v1",
                "exec-1",
                "recent-2",
                str(draw_id),
                "COMPLETE",
                _cell_payload(draw_id, main),
            ),
        )
    connection.commit()
    connection.close()
    before = hashlib.sha256(database.read_bytes()).hexdigest()

    loaded = load_data(database, "DAILY_539")

    assert loaded.dataset_identities == ["full"]
    assert len(loaded.cell_strategy) == 3
    assert loaded.hit_mismatches == 0
    assert loaded.cutoff_violations == 0
    assert loaded.missing_cutoffs == 0
    assert hashlib.sha256(database.read_bytes()).hexdigest() == before


def test_big_lotto_rechecks_bonus_ball_as_zone_two_hit(tmp_path: Path) -> None:
    database = tmp_path / "big-lotto.sqlite3"
    connection = sqlite3.connect(database)
    connection.executescript(
        """
        CREATE TABLE replay_backfill_execution_lineage(
            decision_type TEXT, lottery_type TEXT, strategy_id TEXT,
            strategy_version TEXT, execution_version TEXT,
            replacement_execution_version TEXT
        );
        CREATE TABLE replay_backfill_cells(
            lottery_type TEXT, strategy_id TEXT, strategy_version TEXT,
            execution_version TEXT, dataset_identity TEXT, target_draw_id TEXT,
            execution_status TEXT, payload_json TEXT
        );
        CREATE TABLE replay_backfill_targets(
            lottery_type TEXT, target_draw_id TEXT, actual_main_numbers_json TEXT,
            actual_special_numbers_json TEXT
        );
        INSERT INTO replay_backfill_execution_lineage VALUES
            ('ACTIVATE','BIG_LOTTO','bonus-hit','v1','exec-1',NULL);
        """
    )
    draw_id = 115000011
    winning_main = [1, 2, 3, 4, 5, 6]
    ticket_main = [1, 2, 8, 9, 10, 11]
    payload = {
        "cutoff_draw_id": str(draw_id - 1),
        "predicted_tickets": [
            {"main_numbers": ticket_main, "special_number": None, "ticket_position": 1}
        ],
        "hit_details": [
            {"ticket_position": 1, "zone1_hits": 2, "zone2_hit": True, "is_winner": True}
        ],
    }
    connection.execute(
        "INSERT INTO replay_backfill_targets VALUES(?,?,?,?)",
        ("BIG_LOTTO", str(draw_id), json.dumps(winning_main), json.dumps([8])),
    )
    connection.execute(
        "INSERT INTO replay_backfill_cells VALUES(?,?,?,?,?,?,?,?)",
        (
            "BIG_LOTTO",
            "bonus-hit",
            "v1",
            "exec-1",
            "full",
            str(draw_id),
            "COMPLETE",
            json.dumps(payload),
        ),
    )
    connection.commit()
    connection.close()

    loaded = load_data(database, "BIG_LOTTO")

    assert loaded.hit_mismatches == 0
    assert loaded.cell_successes.tolist() == [True]


def test_synthetic_shared_draw_null_calibration_and_signal() -> None:
    rng = np.random.default_rng(20261223)
    strategy_probabilities = np.linspace(0.12, 0.68, 25)
    false_positives = 0
    for _ in range(200):
        null_draws = rng.random((199, 120))
        null_gain = (null_draws[:, :, None] < strategy_probabilities).mean(axis=(1, 2)) - float(
            strategy_probabilities.mean()
        )
        observed_draws = rng.random(120)
        observed_gain = float(
            (observed_draws[:, None] < strategy_probabilities).mean()
            - strategy_probabilities.mean()
        )
        false_positives += empirical_upper_tail_pvalue(null_gain, observed_gain) < 0.05

    false_positive_rate = false_positives / 200
    assert 0.02 <= false_positive_rate <= 0.09

    null_draws = rng.random((999, 160))
    null_gain = (null_draws[:, :, None] < strategy_probabilities).mean(axis=(1, 2)) - float(
        strategy_probabilities.mean()
    )
    signaled_draws = rng.random(160) * 0.45
    signaled_gain = float(
        (signaled_draws[:, None] < strategy_probabilities).mean() - strategy_probabilities.mean()
    )
    assert empirical_upper_tail_pvalue(null_gain, signaled_gain) < 0.05


def test_lookahead_ticket_only_stands_out_at_current_draw() -> None:
    draw_count = 2500
    draw_masks = random_main_draws(np.random.default_rng(4381), draw_count, 39, 5)
    exact = float(exact_daily_539_portfolio_probability(((1, 2, 3, 4, 5),)))
    loaded = LoadedData(
        lottery="DAILY_539",
        strategy_ids=["leaked-answer"],
        strategy_versions=["synthetic"],
        execution_versions=["synthetic"],
        dataset_identities=["synthetic"],
        draw_ids=list(range(100000001, 100000001 + draw_count)),
        draw_main_masks=draw_masks,
        draw_specials=np.zeros(draw_count, dtype=np.int64),
        cell_strategy=np.zeros(draw_count, dtype=np.int32),
        cell_draw=np.arange(draw_count, dtype=np.int32),
        cell_cutoffs=np.arange(100000000, 100000000 + draw_count, dtype=np.int64),
        ticket_offsets=np.arange(draw_count + 1, dtype=np.int64),
        ticket_masks=draw_masks.copy(),
        ticket_specials=np.zeros(draw_count, dtype=np.int64),
        ticket_cell_index=np.arange(draw_count, dtype=np.int32),
        cell_ticket_counts=np.ones(draw_count, dtype=np.int64),
        expected_old=np.full(draw_count, exact, dtype=np.float64),
        expected_current=np.full(draw_count, exact, dtype=np.float64),
        cell_successes=np.ones(draw_count, dtype=np.bool_),
        cell_missing_counts=np.zeros(1, dtype=np.int64),
        ticket_count_by_strategy=np.asarray([draw_count], dtype=np.int64),
        cutoff_violations=0,
        missing_cutoffs=0,
        hit_mismatches=0,
        fixed_layout_strategies=[],
        ambiguous_execution_groups=0,
        selected_period_counts=np.asarray([draw_count], dtype=np.int64),
        dataset_period_counts={str(draw_count): 1},
    )

    curve = lag_curve(loaded)

    assert curve[0]["mean_gain_pp"] > 40
    assert max(abs(float(row["mean_gain_pp"])) for row in curve[1:]) < 8
