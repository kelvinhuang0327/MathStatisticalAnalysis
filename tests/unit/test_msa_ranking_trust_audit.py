from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from tools import msa_ranking_trust_audit as audit

_LOTTERY_INFO = {
    "BIG_LOTTO": ("100", "99", [1, 2, 3, 4, 5, 6]),
    "DAILY_539": ("200", "199", [1, 2, 3, 4, 5]),
    "POWER_LOTTO": ("300", "299", [1, 2, 3, 4, 5, 6]),
}


def _create_fixture(path: Path) -> dict[str, str]:
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE replay_backfill_runs (
            run_id TEXT PRIMARY KEY, manifest_json TEXT NOT NULL,
            expected_cells INTEGER NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TABLE replay_backfill_targets (
            run_id TEXT NOT NULL, lottery_type TEXT NOT NULL,
            target_draw_id TEXT NOT NULL, target_draw_date TEXT NOT NULL,
            actual_main_numbers_json TEXT NOT NULL,
            actual_special_numbers_json TEXT NOT NULL, source_identity TEXT NOT NULL
        );
        CREATE TABLE replay_backfill_strategy_inventory (
            run_id TEXT NOT NULL, lottery_type TEXT NOT NULL,
            strategy_id TEXT NOT NULL, strategy_version TEXT NOT NULL,
            display_name TEXT NOT NULL, lifecycle_status TEXT NOT NULL,
            data_status TEXT NOT NULL, source_kind TEXT NOT NULL,
            executable INTEGER NOT NULL, available_target_count INTEGER NOT NULL,
            training_status TEXT NOT NULL, source_identity TEXT NOT NULL
        );
        CREATE TABLE replay_backfill_cells (
            cell_identity TEXT PRIMARY KEY, lottery_type TEXT NOT NULL,
            strategy_id TEXT NOT NULL, strategy_version TEXT NOT NULL,
            execution_version TEXT NOT NULL, dataset_identity TEXT NOT NULL,
            target_draw_id TEXT NOT NULL, target_draw_date TEXT NOT NULL,
            execution_status TEXT NOT NULL, result_identity TEXT NOT NULL,
            payload_json TEXT NOT NULL, attempts INTEGER NOT NULL
        );
        CREATE TABLE replay_backfill_run_cells (
            run_id TEXT NOT NULL, cell_identity TEXT NOT NULL,
            PRIMARY KEY(run_id, cell_identity)
        );
        CREATE TABLE replay_backfill_tickets (
            cell_identity TEXT NOT NULL, ticket_position INTEGER NOT NULL,
            main_numbers_json TEXT NOT NULL, special_numbers_json TEXT NOT NULL,
            main_hit_count INTEGER, special_hit INTEGER, prize_tier TEXT,
            PRIMARY KEY(cell_identity, ticket_position)
        );
        """
    )
    cell_ids: dict[str, str] = {}
    for lottery, (target_id, cutoff_id, winning_numbers) in _LOTTERY_INFO.items():
        run_id = f"run-{lottery}"
        strategies: list[dict[str, Any]] = [
            {
                "strategy_id": "legacy_biglotto__auto_discovery_biglotto__06bcb164db84",
                "strategy_version": "v0.1",
                "ticket_count": 1,
            }
        ]
        strategies.append(
            {
                "strategy_id": "legacy_biglotto__auto_discovery_biglotto__06bcb164db84_layout",
                "strategy_version": "v1" if lottery == "BIG_LOTTO" else "v0.1+layout_v1",
                "ticket_count": 1,
            }
        )
        expected_cells = len(strategies)
        manifest = {
            "lottery_type": lottery,
            "target_draw_ids": [target_id],
            "strategies": strategies,
            "expected_cells": expected_cells,
            "ranking_win_definition": "OFFICIAL_ANY_PRIZE",
            "execution_version": "execution-v1",
            "dataset_identity": "dataset-v1",
        }
        connection.execute(
            "INSERT INTO replay_backfill_runs VALUES (?,?,?,?)",
            (run_id, json.dumps(manifest), expected_cells, "2026-01-01T00:00:00Z"),
        )
        connection.execute(
            "INSERT INTO replay_backfill_targets VALUES (?,?,?,?,?,?,?)",
            (
                run_id,
                lottery,
                target_id,
                "2026-01-01",
                json.dumps(winning_numbers),
                json.dumps(
                    [7] if lottery == "BIG_LOTTO" else [4] if lottery == "POWER_LOTTO" else []
                ),
                "dataset-v1",
            ),
        )
        main_numbers = [1, 2, 3, 4, 5] if lottery == "DAILY_539" else [1, 2, 3, 4, 5, 6]
        special_numbers = [3] if lottery == "POWER_LOTTO" else []
        for strategy in strategies:
            strategy_id = strategy["strategy_id"]
            cell_id = f"cell-{lottery}-{strategy_id}"
            cell_ids[f"{lottery}:{strategy_id}"] = cell_id
            payload: dict[str, Any] = {
                "ticket_count": 1,
                "predicted_tickets": [
                    {
                        "main_numbers": main_numbers,
                        "special_number": special_numbers[0] if special_numbers else None,
                        "ticket_position": 1,
                    }
                ],
            }
            if lottery == "BIG_LOTTO":
                payload.update(cutoff_draw_id=cutoff_id, official_any_prize=False)
            elif lottery == "DAILY_539":
                payload.update(cutoff_draw_id=cutoff_id, combination_success=False)
            else:
                payload.update(
                    cutoff_draw_number=cutoff_id,
                    hit_details=[{"zone1_hits": 0, "zone2_hit": 0}],
                )
            connection.execute(
                "INSERT INTO replay_backfill_strategy_inventory VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    lottery,
                    strategy_id,
                    strategy["strategy_version"],
                    strategy_id,
                    "ACTIVE",
                    "READY",
                    "TEST",
                    1,
                    1,
                    "NOT_REQUIRED",
                    "source-id",
                ),
            )
            connection.execute(
                "INSERT INTO replay_backfill_cells VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    cell_id,
                    lottery,
                    strategy_id,
                    strategy["strategy_version"],
                    "execution-v1",
                    "dataset-v1",
                    target_id,
                    "2026-01-01",
                    "COMPLETE",
                    f"result-{cell_id}",
                    json.dumps(payload),
                    1,
                ),
            )
            connection.execute(
                "INSERT INTO replay_backfill_run_cells VALUES (?,?)", (run_id, cell_id)
            )
            connection.execute(
                "INSERT INTO replay_backfill_tickets VALUES (?,?,?,?,?,?,?)",
                (
                    cell_id,
                    1,
                    json.dumps(main_numbers),
                    json.dumps(special_numbers),
                    0,
                    0 if special_numbers else None,
                    None,
                ),
            )
    connection.commit()
    connection.close()
    return cell_ids


def _open(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path)


def test_complete_synthetic_replay_database_passes(tmp_path: Path) -> None:
    database = tmp_path / "replay.sqlite3"
    _create_fixture(database)

    report = audit.audit_database(database)

    assert report.status == "PASS"
    assert all(
        report.checks[lottery][check].status == "PASS"
        for lottery in audit.LOTTERIES
        for check in audit.CHECKS
    )


def test_default_main_uses_temporary_verified_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    database = tmp_path / "replay.sqlite3"
    _create_fixture(database)
    scratch = tmp_path / ".task-data" / "_scratch" / "ranking-trust-audit"
    scratch.mkdir(parents=True)
    calls: list[tuple[str, Path, Path]] = []

    class FakeClone:
        def __init__(self, source: Path, scratch_path: Path) -> None:
            calls.append(("init", source, scratch_path))

        def __enter__(self) -> Path:
            calls.append(("enter", database, scratch))
            return database

        def __exit__(self, *_: object) -> bool:
            calls.append(("exit", database, scratch))
            return False

    monkeypatch.setattr(audit, "_default_database", lambda: database)
    monkeypatch.setattr(audit, "_scratch_directory", lambda: scratch)
    monkeypatch.setattr(audit, "TemporaryApfsReadonlyScratchDbClone", FakeClone)

    assert audit.main([]) == 0
    assert [call[0] for call in calls] == ["init", "enter", "exit"]
    assert calls[0][1:] == (database, scratch)
    assert "OVERALL: PASS" in capsys.readouterr().out


def _wrong_prize_definition(database: Path, _cells: dict[str, str]) -> None:
    connection = _open(database)
    run_id, raw = connection.execute(
        "SELECT run_id,manifest_json FROM replay_backfill_runs WHERE run_id='run-BIG_LOTTO'"
    ).fetchone()
    manifest = json.loads(raw)
    manifest["ranking_win_definition"] = "OFFICIAL_RANKED_PRIZE"
    connection.execute(
        "UPDATE replay_backfill_runs SET manifest_json=? WHERE run_id=?",
        (json.dumps(manifest), run_id),
    )
    connection.commit()
    connection.close()


def _unsort_ticket(database: Path, cells: dict[str, str]) -> None:
    connection = _open(database)
    connection.execute(
        "UPDATE replay_backfill_tickets SET main_numbers_json=? WHERE cell_identity=?",
        (
            "[6,5,4,3,2,1]",
            cells["DAILY_539:legacy_biglotto__auto_discovery_biglotto__06bcb164db84"],
        ),
    )
    connection.commit()
    connection.close()


def _break_structural_pair(database: Path, cells: dict[str, str]) -> None:
    connection = _open(database)
    cell_id = cells["BIG_LOTTO:legacy_biglotto__auto_discovery_biglotto__06bcb164db84_layout"]
    connection.execute(
        "UPDATE replay_backfill_cells SET strategy_id='orphan_layout' WHERE cell_identity=?",
        (cell_id,),
    )
    connection.execute(
        "UPDATE replay_backfill_strategy_inventory SET strategy_id='orphan_layout' "
        "WHERE run_id='run-BIG_LOTTO' AND strategy_id="
        "'legacy_biglotto__auto_discovery_biglotto__06bcb164db84_layout'"
    )
    run_id, raw = connection.execute(
        "SELECT run_id,manifest_json FROM replay_backfill_runs WHERE run_id='run-BIG_LOTTO'"
    ).fetchone()
    manifest = json.loads(raw)
    next(
        item
        for item in manifest["strategies"]
        if item["strategy_id"] == "legacy_biglotto__auto_discovery_biglotto__06bcb164db84_layout"
    )["strategy_id"] = "orphan_layout"
    connection.execute(
        "UPDATE replay_backfill_runs SET manifest_json=? WHERE run_id=?",
        (json.dumps(manifest), run_id),
    )
    connection.commit()
    connection.close()


def _read_holdout(database: Path, _cells: dict[str, str]) -> None:
    connection = _open(database)
    run_id, raw = connection.execute(
        "SELECT run_id,manifest_json FROM replay_backfill_runs WHERE run_id='run-POWER_LOTTO'"
    ).fetchone()
    manifest = json.loads(raw)
    manifest["holdout_read_count"] = 1
    connection.execute(
        "UPDATE replay_backfill_runs SET manifest_json=? WHERE run_id=?",
        (json.dumps(manifest), run_id),
    )
    connection.commit()
    connection.close()


def _remove_numeric_hit(database: Path, cells: dict[str, str]) -> None:
    connection = _open(database)
    connection.execute(
        "UPDATE replay_backfill_tickets SET main_hit_count=NULL WHERE cell_identity=?",
        (cells["DAILY_539:legacy_biglotto__auto_discovery_biglotto__06bcb164db84"],),
    )
    connection.commit()
    connection.close()


def _use_target_as_cutoff(database: Path, cells: dict[str, str]) -> None:
    connection = _open(database)
    cell_id = cells["DAILY_539:legacy_biglotto__auto_discovery_biglotto__06bcb164db84"]
    raw = connection.execute(
        "SELECT payload_json FROM replay_backfill_cells WHERE cell_identity=?", (cell_id,)
    ).fetchone()[0]
    payload = json.loads(raw)
    payload["cutoff_draw_id"] = "200"
    connection.execute(
        "UPDATE replay_backfill_cells SET payload_json=? WHERE cell_identity=?",
        (json.dumps(payload), cell_id),
    )
    connection.commit()
    connection.close()


def _remove_lottery(database: Path, cells: dict[str, str]) -> None:
    connection = _open(database)
    run_id = "run-POWER_LOTTO"
    cell_ids = [cell for key, cell in cells.items() if key.startswith("POWER_LOTTO:")]
    connection.execute("DELETE FROM replay_backfill_run_cells WHERE run_id=?", (run_id,))
    connection.executemany(
        "DELETE FROM replay_backfill_tickets WHERE cell_identity=?", [(cell,) for cell in cell_ids]
    )
    connection.executemany(
        "DELETE FROM replay_backfill_cells WHERE cell_identity=?", [(cell,) for cell in cell_ids]
    )
    connection.execute("DELETE FROM replay_backfill_targets WHERE run_id=?", (run_id,))
    connection.execute("DELETE FROM replay_backfill_strategy_inventory WHERE run_id=?", (run_id,))
    connection.execute("DELETE FROM replay_backfill_runs WHERE run_id=?", (run_id,))
    connection.commit()
    connection.close()


_FAILURES: tuple[tuple[str, str, Callable[[Path, dict[str, str]], None]], ...] = (
    ("BIG_LOTTO", "prize_definition", _wrong_prize_definition),
    ("DAILY_539", "ticket_sorting", _unsort_ticket),
    ("BIG_LOTTO", "structural_pairing", _break_structural_pair),
    ("POWER_LOTTO", "holdout_zero", _read_holdout),
    ("DAILY_539", "numeric_cells", _remove_numeric_hit),
    ("DAILY_539", "cutoff_verifiable", _use_target_as_cutoff),
    ("POWER_LOTTO", "lottery_data", _remove_lottery),
)


@pytest.mark.parametrize(("lottery", "check", "corrupt"), _FAILURES)
def test_synthetic_fixture_fails_each_required_check(
    tmp_path: Path,
    lottery: str,
    check: str,
    corrupt: Callable[[Path, dict[str, str]], None],
) -> None:
    database = tmp_path / "replay.sqlite3"
    cells = _create_fixture(database)
    corrupt(database, cells)

    report = audit.audit_database(database)

    assert report.checks[lottery][check].status == "FAIL"


_PARENT = "legacy_biglotto__auto_discovery_biglotto__06bcb164db84"


def _update_manifest(
    connection: sqlite3.Connection, lottery: str, mutate: Callable[[Any], None]
) -> None:
    run_id = f"run-{lottery}"
    raw = connection.execute(
        "SELECT manifest_json FROM replay_backfill_runs WHERE run_id=?", (run_id,)
    ).fetchone()[0]
    manifest = json.loads(raw)
    mutate(manifest)
    connection.execute(
        "UPDATE replay_backfill_runs SET manifest_json=?, expected_cells=? WHERE run_id=?",
        (json.dumps(manifest), manifest["expected_cells"], run_id),
    )


def test_no_pairs_is_distinct_from_a_valid_pair_and_preserves_overall_status(
    tmp_path: Path,
) -> None:
    database = tmp_path / "replay.sqlite3"
    cells = _create_fixture(database)
    with _open(database) as connection:
        cell = cells[f"DAILY_539:{_PARENT}_layout"]
        connection.execute("DELETE FROM replay_backfill_run_cells WHERE cell_identity=?", (cell,))
        connection.execute("DELETE FROM replay_backfill_cells WHERE cell_identity=?", (cell,))
        connection.execute("DELETE FROM replay_backfill_tickets WHERE cell_identity=?", (cell,))
        connection.execute(
            "DELETE FROM replay_backfill_strategy_inventory WHERE run_id=? AND strategy_id=?",
            ("run-DAILY_539", f"{_PARENT}_layout"),
        )

        def remove_variant(manifest: Any) -> None:
            manifest["strategies"] = manifest["strategies"][:1]
            manifest["expected_cells"] = 1

        _update_manifest(connection, "DAILY_539", remove_variant)
    report = audit.audit_database(database)
    assert report.status == "PASS"
    assert report.checks["DAILY_539"]["structural_pairing"].status == "NO_PAIRS"
    assert report.counts["DAILY_539"]["verified_pairs"] == 0
    assert "NO_PAIRS 原版/結構版同期配對" in report.render()


@pytest.mark.parametrize("lottery", ["BIG_LOTTO", "DAILY_539", "POWER_LOTTO"])
def test_product_version_mapping_selects_the_real_parent(tmp_path: Path, lottery: str) -> None:
    database = tmp_path / "replay.sqlite3"
    _create_fixture(database)
    report = audit.audit_database(database)
    assert report.checks[lottery]["structural_pairing"].status == "PASS"
    assert report.counts[lottery]["structural_variants"] == 1
    assert report.counts[lottery]["verified_pairs"] == 1


@pytest.mark.parametrize("lottery", ["BIG_LOTTO", "DAILY_539", "POWER_LOTTO"])
def test_wrong_parent_version_with_matching_ticket_count_is_not_selected(
    tmp_path: Path, lottery: str
) -> None:
    database = tmp_path / "replay.sqlite3"
    cells = _create_fixture(database)
    with _open(database) as connection:
        original = cells[f"{lottery}:{_PARENT}"]
        wrong = original + "-wrong-version"
        connection.execute(
            "INSERT INTO replay_backfill_cells SELECT ?,lottery_type,strategy_id,'wrong',"
            "execution_version,dataset_identity,target_draw_id,target_draw_date,execution_status,"
            "result_identity,payload_json,attempts FROM replay_backfill_cells "
            "WHERE cell_identity=?",
            (wrong, original),
        )
        connection.execute(
            "INSERT INTO replay_backfill_run_cells VALUES (?,?)", (f"run-{lottery}", wrong)
        )
        connection.execute(
            "INSERT INTO replay_backfill_tickets SELECT ?,ticket_position,main_numbers_json,"
            "special_numbers_json,main_hit_count,special_hit,prize_tier "
            "FROM replay_backfill_tickets WHERE cell_identity=?",
            (wrong, original),
        )
        connection.execute(
            "INSERT INTO replay_backfill_strategy_inventory SELECT run_id,lottery_type,strategy_id,"
            "'wrong',display_name,lifecycle_status,data_status,source_kind,executable,"
            "available_target_count,training_status,source_identity "
            "FROM replay_backfill_strategy_inventory WHERE run_id=? AND strategy_id=?",
            (f"run-{lottery}", _PARENT),
        )

        def add_wrong(manifest: Any) -> None:
            manifest["strategies"].append(
                {"strategy_id": _PARENT, "strategy_version": "wrong", "ticket_count": 1}
            )
            manifest["expected_cells"] += 1

        _update_manifest(connection, lottery, add_wrong)
        connection.execute("DELETE FROM replay_backfill_tickets WHERE cell_identity=?", (original,))
    report = audit.audit_database(database)
    assert report.checks[lottery]["structural_pairing"].status == "FAIL"
    assert report.counts[lottery]["verified_pairs"] == 0
    assert '"tickets": 1' in report.checks[lottery]["structural_pairing"].detail


@pytest.mark.parametrize(
    ("damage", "reason"),
    [
        ("missing_both", "tickets"),
        ("missing_one", "tickets"),
        ("unequal_counts", "tickets"),
        ("zero_declared", "tickets"),
        ("different_target", "target_set"),
        ("duplicate_cell", "target_set"),
        ("duplicate_target", "target_evidence"),
        ("bad_cutoff", "cutoff"),
        ("wrong_dataset", "execution_dataset"),
        ("wrong_execution", "execution_dataset"),
        ("wrong_lottery", "lottery_or_target"),
        ("wrong_date", "lottery_or_target"),
        ("wrong_definition", "success_definition"),
        ("incomplete", "execution_dataset"),
    ],
)
def test_pair_requires_independent_complete_evidence(
    tmp_path: Path, damage: str, reason: str
) -> None:
    database = tmp_path / "replay.sqlite3"
    cells = _create_fixture(database)
    parent = cells[f"BIG_LOTTO:{_PARENT}"]
    variant = cells[f"BIG_LOTTO:{_PARENT}_layout"]
    with _open(database) as connection:
        if damage in {"missing_both", "missing_one"}:
            connection.execute(
                "DELETE FROM replay_backfill_tickets WHERE cell_identity=?", (parent,)
            )
            if damage == "missing_both":
                connection.execute(
                    "DELETE FROM replay_backfill_tickets WHERE cell_identity=?", (variant,)
                )
        elif damage == "unequal_counts":
            connection.execute(
                "INSERT INTO replay_backfill_tickets SELECT cell_identity,2,main_numbers_json,"
                "special_numbers_json,main_hit_count,special_hit,prize_tier "
                "FROM replay_backfill_tickets WHERE cell_identity=?",
                (variant,),
            )
        elif damage in {"zero_declared", "bad_cutoff", "wrong_definition"}:
            raw = connection.execute(
                "SELECT payload_json FROM replay_backfill_cells WHERE cell_identity=?", (variant,)
            ).fetchone()[0]
            payload = json.loads(raw)
            if damage == "zero_declared":
                payload["ticket_count"] = 0
            elif damage == "bad_cutoff":
                payload["cutoff_draw_id"] = "100"
            else:
                payload["success_definition"] = "OTHER"
            connection.execute(
                "UPDATE replay_backfill_cells SET payload_json=? WHERE cell_identity=?",
                (json.dumps(payload), variant),
            )
        elif damage == "different_target":
            connection.execute(
                "UPDATE replay_backfill_cells SET target_draw_id='101' WHERE cell_identity=?",
                (variant,),
            )
        elif damage == "duplicate_cell":
            connection.execute(
                "INSERT INTO replay_backfill_cells SELECT ?,lottery_type,strategy_id,"
                "strategy_version,"
                "execution_version,dataset_identity,target_draw_id,target_draw_date,execution_status,"
                "result_identity,payload_json,attempts FROM replay_backfill_cells "
                "WHERE cell_identity=?",
                (variant + "-duplicate", variant),
            )
            connection.execute(
                "INSERT INTO replay_backfill_run_cells VALUES (?,?)",
                ("run-BIG_LOTTO", variant + "-duplicate"),
            )
        elif damage == "duplicate_target":
            connection.execute(
                "INSERT INTO replay_backfill_targets SELECT * FROM replay_backfill_targets "
                "WHERE run_id='run-BIG_LOTTO'"
            )
        else:
            column, value = {
                "wrong_dataset": ("dataset_identity", "other"),
                "wrong_execution": ("execution_version", "other"),
                "wrong_lottery": ("lottery_type", "DAILY_539"),
                "wrong_date": ("target_draw_date", "2026-01-02"),
                "incomplete": ("execution_status", "FAILED"),
            }[damage]
            connection.execute(
                f"UPDATE replay_backfill_cells SET {column}=? WHERE cell_identity=?",
                (value, variant),
            )
    report = audit.audit_database(database)
    assert report.checks["BIG_LOTTO"]["structural_pairing"].status == "FAIL"
    assert report.counts["BIG_LOTTO"]["verified_pairs"] == 0
    assert f'"{reason}": 1' in report.checks["BIG_LOTTO"]["structural_pairing"].detail


def test_different_ticket_numbers_remain_comparable(tmp_path: Path) -> None:
    database = tmp_path / "replay.sqlite3"
    cells = _create_fixture(database)
    with _open(database) as connection:
        connection.execute(
            "UPDATE replay_backfill_tickets SET main_numbers_json=? WHERE cell_identity=?",
            ("[7,8,9,10,11,12]", cells[f"BIG_LOTTO:{_PARENT}_layout"]),
        )
    assert audit.audit_database(database).checks["BIG_LOTTO"]["structural_pairing"].status == "PASS"


@pytest.mark.parametrize(
    "damage", ["duplicate_manifest_target", "zero_manifest_tickets", "no_definition"]
)
def test_manifest_evidence_must_be_valid(tmp_path: Path, damage: str) -> None:
    database = tmp_path / "replay.sqlite3"
    _create_fixture(database)
    with _open(database) as connection:

        def mutate(manifest: Any) -> None:
            if damage == "duplicate_manifest_target":
                manifest["target_draw_ids"].append(manifest["target_draw_ids"][0])
            elif damage == "zero_manifest_tickets":
                manifest["strategies"][1]["ticket_count"] = 0
            else:
                del manifest["ranking_win_definition"]

        _update_manifest(connection, "BIG_LOTTO", mutate)
    report = audit.audit_database(database)
    assert report.checks["BIG_LOTTO"]["structural_pairing"].status == "FAIL"
    assert report.counts["BIG_LOTTO"]["verified_pairs"] == 0


@pytest.mark.parametrize("lottery", ["BIG_LOTTO", "DAILY_539", "POWER_LOTTO"])
def test_layout_version_must_follow_product_contract(tmp_path: Path, lottery: str) -> None:
    database = tmp_path / "replay.sqlite3"
    cells = _create_fixture(database)
    variant = cells[f"{lottery}:{_PARENT}_layout"]
    with _open(database) as connection:
        connection.execute(
            "UPDATE replay_backfill_cells SET strategy_version='invalid' WHERE cell_identity=?",
            (variant,),
        )
        connection.execute(
            "UPDATE replay_backfill_strategy_inventory SET strategy_version='invalid' "
            "WHERE run_id=? AND strategy_id=?",
            (f"run-{lottery}", f"{_PARENT}_layout"),
        )

        def mutate(manifest: Any) -> None:
            manifest["strategies"][1]["strategy_version"] = "invalid"

        _update_manifest(connection, lottery, mutate)
    report = audit.audit_database(database)
    assert report.checks[lottery]["structural_pairing"].status == "FAIL"
    assert '"parent_identity": 1' in report.checks[lottery]["structural_pairing"].detail


@pytest.mark.parametrize("damage", ["different_ids", "different_date", "different_source"])
def test_manifest_target_records_must_match_run_evidence(tmp_path: Path, damage: str) -> None:
    database = tmp_path / "replay.sqlite3"
    _create_fixture(database)
    with _open(database) as connection:

        def mutate(manifest: Any) -> None:
            target = {
                "draw_number": "100",
                "draw_date": "2026-01-01",
                "source_identity": "dataset-v1",
            }
            if damage == "different_ids":
                target["draw_number"] = "101"
            elif damage == "different_date":
                target["draw_date"] = "2026-01-02"
            else:
                target["source_identity"] = "other"
            manifest["targets"] = [target]

        _update_manifest(connection, "BIG_LOTTO", mutate)
    report = audit.audit_database(database)
    assert report.checks["BIG_LOTTO"]["structural_pairing"].status == "FAIL"
    assert '"target_evidence": 1' in report.checks["BIG_LOTTO"]["structural_pairing"].detail
