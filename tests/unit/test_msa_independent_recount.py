from __future__ import annotations

import ast
import csv
import json
import shutil
import sqlite3
from pathlib import Path

import pytest
from tools import msa_independent_recount as recount


@pytest.fixture(autouse=True)
def redirect_project_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(recount, "PROJECT_ROOT", tmp_path / "project")
    monkeypatch.setattr(recount, "CANONICAL_MAIN_ROOT", tmp_path / "main-project")


def _write_inputs(root: Path) -> tuple[Path, Path, Path]:
    database = root / "source.sqlite3"
    connection = sqlite3.connect(database)
    connection.executescript(
        """
        CREATE TABLE replay_backfill_cells(
            cell_identity TEXT PRIMARY KEY, lottery_type TEXT, strategy_id TEXT,
            strategy_version TEXT, execution_version TEXT, dataset_identity TEXT,
            target_draw_id TEXT, execution_status TEXT
        );
        CREATE TABLE replay_backfill_run_cells(run_id TEXT, cell_identity TEXT);
        CREATE TABLE replay_backfill_targets(
            run_id TEXT, target_draw_id TEXT, target_draw_date TEXT,
            actual_main_numbers_json TEXT, actual_special_numbers_json TEXT, source_identity TEXT
        );
        CREATE TABLE replay_backfill_tickets(
            cell_identity TEXT, ticket_position INTEGER, main_numbers_json TEXT,
            special_numbers_json TEXT, main_hit_count INTEGER, special_hit INTEGER
        );
        """
    )
    cells = [
        ("b1", "BIG_LOTTO", "big-test", "v1", "e1", "d-big", "103000081"),
        ("b2", "BIG_LOTTO", "big-test", "v1", "e1", "d-big", "103000082"),
        ("p1", "POWER_LOTTO", "power-test", "v1", "e2", "d-power", "114000001"),
    ]
    for cell_id, lottery, strategy, version, execution, dataset, draw_id in cells:
        connection.execute(
            "INSERT INTO replay_backfill_cells VALUES(?,?,?,?,?,?,?,?)",
            (cell_id, lottery, strategy, version, execution, dataset, draw_id, "COMPLETE"),
        )
        run_id = "r-big" if lottery == "BIG_LOTTO" else "r-power"
        connection.execute("INSERT INTO replay_backfill_run_cells VALUES(?,?)", (run_id, cell_id))
    targets = [
        ("r-big", "103000081", "2019-01-01", [1, 2, 7, 8, 9, 10], [3], "draw-big"),
        ("r-big", "103000082", "2019-01-02", [1, 8, 9, 10, 11, 12], [7], "draw-big"),
        ("r-power", "114000001", "2025-01-01", [1, 7, 8, 9, 10, 11], [5], "draw-power"),
    ]
    for run_id, draw_id, draw_date, main, special, identity in targets:
        connection.execute(
            "INSERT INTO replay_backfill_targets VALUES(?,?,?,?,?,?)",
            (run_id, draw_id, draw_date, json.dumps(main), json.dumps(special), identity),
        )
    connection.executemany(
        "INSERT INTO replay_backfill_tickets VALUES(?,?,?,?,?,?)",
        [
            ("b1", 1, json.dumps([1, 2, 3, 4, 5, 6]), "[]", 2, 1),
            ("b2", 1, json.dumps([1, 2, 3, 4, 5, 6]), "[]", 1, 0),
            ("p1", 1, json.dumps([1, 2, 3, 4, 5, 6]), "[5]", 1, 1),
        ],
    )
    connection.commit()
    connection.close()

    snapshot = root / "reference.json"
    snapshot.write_text(
        json.dumps(
            {
                "rankings": {
                    "BIG_LOTTO/FULL": [
                        {
                            "run_id": "r-big",
                            "strategy_id": "big-test",
                            "strategy_version": "v1",
                            "execution_version": "e1",
                            "dataset_identity": "d-big",
                            "rank": 1,
                            "target_ids": ["103000081", "103000082"],
                            "ticket_count": 1,
                            "successes": 1,
                            "evaluated": 2,
                        }
                    ],
                    "POWER_LOTTO/FULL": [
                        {
                            "run_id": "r-power",
                            "strategy_id": "power-test",
                            "strategy_version": "v1",
                            "execution_version": "e2",
                            "dataset_identity": "d-power",
                            "rank": 1,
                            "target_ids": ["114000001"],
                            "ticket_count": 1,
                            "successes": 1,
                            "evaluated": 1,
                        }
                    ],
                }
            }
        ),
        encoding="utf-8",
    )
    cutoffs = root / "cutoffs.json"
    cutoffs.write_text(
        json.dumps(
            {
                "BIG_LOTTO": {"selection_end": "103000082"},
                "DAILY_539": {"selection_end": "100000001"},
                "POWER_LOTTO": {"selection_end": "114000001"},
            }
        ),
        encoding="utf-8",
    )
    return database, snapshot, cutoffs


def _cli(
    database: Path, snapshot: Path, cutoffs: Path, output: Path, strategy: str | None = None
) -> int:
    arguments = [
        "--database",
        str(database),
        "--output-dir",
        str(output),
        "--cutoff-config",
        str(cutoffs),
        "--reference-snapshot",
        str(snapshot),
    ]
    if strategy:
        arguments.extend(["--strategy", strategy])
    return recount.main(arguments)


def _mutate(database: Path, sql: str, parameters: tuple[object, ...]) -> None:
    connection = sqlite3.connect(database)
    connection.execute(sql, parameters)
    connection.commit()
    connection.close()


def _mutation_cases() -> list[tuple[str, str, tuple[object, ...], str, str]]:
    cases: list[tuple[str, str, tuple[object, ...], str, str]] = []
    for index in range(10):
        position = index % 2
        main = [1, 2, 3, 4, 5, 6]
        main[position] = 20 + index
        cases.append(
            (
                "big-test",
                "UPDATE replay_backfill_tickets SET main_numbers_json=? WHERE cell_identity='b1'",
                (json.dumps(main),),
                "103000081",
                str(20 + index),
            )
        )
    for index in range(5):
        cases.append(
            (
                "big-test",
                "UPDATE replay_backfill_targets SET actual_special_numbers_json=? "
                "WHERE run_id='r-big' AND target_draw_id='103000081'",
                (json.dumps([20 + index]),),
                "103000081",
                str(20 + index),
            )
        )
    for index in range(5):
        main = [1, 2, 7, 8, 9, 10]
        main[index % 2] = 30 + index
        cases.append(
            (
                "big-test",
                "UPDATE replay_backfill_targets SET actual_main_numbers_json=? "
                "WHERE run_id='r-big' AND target_draw_id='103000081'",
                (json.dumps(main),),
                "103000081",
                str(30 + index),
            )
        )
    for index in range(3):
        cases.append(
            (
                "power-test",
                "UPDATE replay_backfill_tickets SET special_numbers_json=? "
                "WHERE cell_identity='p1'",
                (json.dumps([20 + index]),),
                "114000001",
                str(20 + index),
            )
        )
    for index in range(3):
        cases.append(
            (
                "power-test",
                "UPDATE replay_backfill_targets SET actual_special_numbers_json=? "
                "WHERE run_id='r-power'",
                (json.dumps([30 + index]),),
                "114000001",
                str(30 + index),
            )
        )
    cases.extend(
        [
            (
                "big-test",
                "DELETE FROM replay_backfill_tickets WHERE cell_identity='b2'",
                (),
                "103000082",
                "TICKET_MISSING",
            ),
            (
                "big-test",
                "INSERT INTO replay_backfill_tickets VALUES('b2',2,?, '[]', 6, 0)",
                (json.dumps([1, 8, 9, 10, 11, 12]),),
                "103000082",
                "TICKET_EXTRA",
            ),
            (
                "big-test",
                "DELETE FROM replay_backfill_targets WHERE run_id='r-big' "
                "AND target_draw_id='103000082'",
                (),
                "103000082",
                "DRAW_EVIDENCE_MISSING",
            ),
            (
                "big-test",
                "DELETE FROM replay_backfill_run_cells WHERE run_id='r-big' AND cell_identity='b2'",
                (),
                "103000082",
                "CELL_MISSING",
            ),
        ]
    )
    assert len(cases) == 30
    return cases


def test_clean_database_matches_reference_without_false_positives(tmp_path: Path) -> None:
    database, snapshot, cutoffs = _write_inputs(tmp_path)
    original_hash = recount.sha256_file(database)
    assert _cli(database, snapshot, cutoffs, tmp_path / "clean") == 0
    assert recount.sha256_file(database) == original_hash
    with (tmp_path / "clean" / "differences.csv").open(encoding="utf-8-sig", newline="") as stream:
        assert list(csv.DictReader(stream)) == []


def test_ticket_count_cohorts_are_recounted_separately(tmp_path: Path) -> None:
    database, snapshot, cutoffs = _write_inputs(tmp_path)
    payload = json.loads(snapshot.read_text(encoding="utf-8"))
    second_cohort = dict(payload["rankings"]["BIG_LOTTO/FULL"][0])
    second_cohort.update({"rank": 2, "ticket_count": 2, "successes": 0, "evaluated": 0})
    payload["rankings"]["BIG_LOTTO/FULL"].append(second_cohort)
    snapshot.write_text(json.dumps(payload), encoding="utf-8")

    output = recount.PROJECT_ROOT / ".task-data" / "_scratch" / "test-cohorts"
    assert _cli(database, snapshot, cutoffs, output) == 0
    with (output / "results.csv").open(encoding="utf-8-sig", newline="") as stream:
        big_rows = [row for row in csv.DictReader(stream) if row["strategy_id"] == "big-test"]
    assert len(big_rows) == 2
    by_count = {int(row["ticket_count"]): row for row in big_rows}
    assert by_count[1]["recounted_evaluated"] == "2"
    assert by_count[2]["recounted_evaluated"] == "0"


def test_thirty_database_mutations_are_reported_at_the_changed_period(tmp_path: Path) -> None:
    base, snapshot, cutoffs = _write_inputs(tmp_path)
    found = 0
    for index, (strategy, sql, parameters, draw_id, marker) in enumerate(_mutation_cases()):
        database = tmp_path / f"mutant-{index:02d}.sqlite3"
        shutil.copy2(base, database)
        _mutate(database, sql, parameters)
        output = tmp_path / f"mutant-output-{index:02d}"
        assert _cli(database, snapshot, cutoffs, output, strategy) == 1
        text = (output / "differences.csv").read_text(encoding="utf-8-sig")
        assert strategy in text
        assert draw_id in text
        assert marker in text
        found += 1
    assert found == 30


def test_post_boundary_reference_is_rejected_without_printing_draw_id(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    database, snapshot, cutoffs = _write_inputs(tmp_path)
    payload = json.loads(snapshot.read_text(encoding="utf-8"))
    payload["rankings"]["BIG_LOTTO/FULL"][0]["target_ids"].append("103000083")
    snapshot.write_text(json.dumps(payload), encoding="utf-8")
    result = _cli(database, snapshot, cutoffs, tmp_path / "too-late")
    captured = capsys.readouterr()
    assert result == 2
    assert "103000083" not in captured.out + captured.err
    assert "draw evidence withheld" in captured.err


def test_post_boundary_database_cell_is_rejected_without_reading_draw_numbers(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    database, snapshot, cutoffs = _write_inputs(tmp_path)
    connection = sqlite3.connect(database)
    connection.execute(
        "INSERT INTO replay_backfill_cells VALUES(?,?,?,?,?,?,?,?)",
        ("b-late", "BIG_LOTTO", "big-test", "v1", "e1", "d-big", "103000083", "COMPLETE"),
    )
    connection.execute("INSERT INTO replay_backfill_run_cells VALUES('r-big','b-late')")
    connection.execute(
        "INSERT INTO replay_backfill_targets VALUES(?,?,?,?,?,?)",
        (
            "r-big",
            "103000083",
            "2019-01-03",
            json.dumps([991, 992, 993, 994, 995, 996]),
            json.dumps([997]),
            "future-draw-secret",
        ),
    )
    connection.commit()
    connection.close()

    result = _cli(database, snapshot, cutoffs, tmp_path / "database-too-late", "big-test")
    captured = capsys.readouterr()
    output = tmp_path / "database-too-late"
    assert result == 2
    assert "991" not in captured.out + captured.err
    assert "103000083" not in captured.out + captured.err
    assert "after the selection boundary" in (output / "results.csv").read_text(
        encoding="utf-8-sig"
    )


def test_recount_module_imports_only_version_guard_from_project(tmp_path: Path) -> None:
    source = Path(recount.__file__ or "")
    tree = ast.parse(source.read_text(encoding="utf-8"))
    top_level = {
        node.names[0].name.split(".", 1)[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
    }
    top_level.update(
        node.module.split(".", 1)[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module
    )
    assert "lottolab" not in top_level
    non_standard = top_level - set(__import__("sys").stdlib_module_names)
    assert non_standard <= {"tools"}


def test_existing_formal_database_path_is_refused(tmp_path: Path) -> None:
    protected = tmp_path / "project" / "data"
    protected.mkdir(parents=True)
    database = protected / "formal.sqlite3"
    database.touch()
    with pytest.raises(recount.RecountError, match="direct reads"):
        recount.validate_database_path(database, tmp_path / "project")
