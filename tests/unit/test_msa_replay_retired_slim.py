from __future__ import annotations

import csv
import json
import shutil
import sqlite3
from pathlib import Path

import pytest
from tools import msa_replay_retired_slim
from tools.msa_replay_retired_slim import lineage_states, resolve_removable_replacements

MARKER_PREFIX = msa_replay_retired_slim.RETIRED_EXECUTION_PREFIX


def _db(*, with_cells: bool = False) -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.execute(
        "CREATE TABLE replay_backfill_execution_lineage ("
        "decision_type TEXT,lottery_type TEXT,strategy_id TEXT,strategy_version TEXT,"
        "execution_version TEXT,replacement_execution_version TEXT)"
    )
    if with_cells:
        connection.execute(
            "CREATE TABLE replay_backfill_cells ("
            "cell_identity TEXT PRIMARY KEY,lottery_type TEXT,strategy_id TEXT,"
            "strategy_version TEXT,execution_version TEXT,payload_json TEXT)"
        )
    return connection


def _decision(
    connection: sqlite3.Connection,
    kind: str,
    strategy: str,
    execution: str,
    replacement: str | None = None,
    *,
    lottery: str = "POWER_LOTTO",
    version: str = "v1",
) -> None:
    connection.execute(
        "INSERT INTO replay_backfill_execution_lineage VALUES(?,?,?,?,?,?)",
        (kind, lottery, strategy, version, execution, replacement),
    )


def _cell(
    connection: sqlite3.Connection,
    cell_id: str,
    strategy: str,
    execution: str,
    *,
    lottery: str = "POWER_LOTTO",
    version: str = "v1",
    payload: str = "{}",
) -> None:
    connection.execute(
        "INSERT INTO replay_backfill_cells VALUES(?,?,?,?,?,?)",
        (cell_id, lottery, strategy, version, execution, payload),
    )


def test_single_multi_step_and_marker_chains_map_to_effective_terminal() -> None:
    connection = _db()
    # 1-step replacement
    _decision(connection, "ACTIVATE", "single", "v1")
    _decision(connection, "SUPERSEDE", "single", "v1", "v2")
    # 2-step chain
    _decision(connection, "ACTIVATE", "chain2", "e1")
    _decision(connection, "SUPERSEDE", "chain2", "e1", "e2")
    _decision(connection, "SUPERSEDE", "chain2", "e2", "e3")
    # 8-step chain
    _decision(connection, "ACTIVATE", "chain8", "s0")
    for idx in range(8):
        _decision(connection, "SUPERSEDE", "chain8", f"s{idx}", f"s{idx + 1}")
    # single retirement marker
    _decision(connection, "ACTIVATE", "marker_one", "terminal")
    _decision(connection, "SUPERSEDE", "marker_one", "old", f"{MARKER_PREFIX}old")
    # multiple retirement markers under one active terminal
    _decision(connection, "ACTIVATE", "marker_many", "live")
    for idx in range(4):
        _decision(connection, "SUPERSEDE", "marker_many", f"r{idx}", f"{MARKER_PREFIX}r{idx}")
    # combined retirement markers + multi-step chain
    _decision(connection, "ACTIVATE", "combined", "t1")
    _decision(connection, "SUPERSEDE", "combined", "r1", f"{MARKER_PREFIX}r1")
    _decision(connection, "SUPERSEDE", "combined", "r2", f"{MARKER_PREFIX}r2")
    _decision(connection, "SUPERSEDE", "combined", "t1", "t2")
    _decision(connection, "SUPERSEDE", "combined", "t2", "t3")
    # single activated execution with no supersession
    _decision(connection, "ACTIVATE", "unique", "only")

    replacements, effective, superseded = resolve_removable_replacements(connection)
    candidates, legacy_effective, _ = lineage_states(connection)

    expected_replacements = {
        ("POWER_LOTTO", "single", "v1", "v1"): ("POWER_LOTTO", "single", "v1", "v2"),
        ("POWER_LOTTO", "chain2", "v1", "e1"): ("POWER_LOTTO", "chain2", "v1", "e3"),
        ("POWER_LOTTO", "chain2", "v1", "e2"): ("POWER_LOTTO", "chain2", "v1", "e3"),
        **{
            ("POWER_LOTTO", "chain8", "v1", f"s{idx}"): ("POWER_LOTTO", "chain8", "v1", "s8")
            for idx in range(8)
        },
        ("POWER_LOTTO", "marker_one", "v1", "old"): (
            "POWER_LOTTO",
            "marker_one",
            "v1",
            "terminal",
        ),
        **{
            ("POWER_LOTTO", "marker_many", "v1", f"r{idx}"): (
                "POWER_LOTTO",
                "marker_many",
                "v1",
                "live",
            )
            for idx in range(4)
        },
        ("POWER_LOTTO", "combined", "v1", "r1"): ("POWER_LOTTO", "combined", "v1", "t3"),
        ("POWER_LOTTO", "combined", "v1", "r2"): ("POWER_LOTTO", "combined", "v1", "t3"),
        ("POWER_LOTTO", "combined", "v1", "t1"): ("POWER_LOTTO", "combined", "v1", "t3"),
        ("POWER_LOTTO", "combined", "v1", "t2"): ("POWER_LOTTO", "combined", "v1", "t3"),
    }
    expected_effective = {
        ("POWER_LOTTO", "single", "v1", "v2"),
        ("POWER_LOTTO", "chain2", "v1", "e3"),
        ("POWER_LOTTO", "chain8", "v1", "s8"),
        ("POWER_LOTTO", "marker_one", "v1", "terminal"),
        ("POWER_LOTTO", "marker_many", "v1", "live"),
        ("POWER_LOTTO", "combined", "v1", "t3"),
        ("POWER_LOTTO", "unique", "v1", "only"),
    }
    assert replacements == expected_replacements
    assert effective == expected_effective
    assert not (set(replacements) & effective)
    assert candidates == set(expected_replacements)
    assert legacy_effective == expected_effective
    assert superseded[("POWER_LOTTO", "chain2", "v1")] == [("e1", "e2"), ("e2", "e3")]


@pytest.mark.parametrize(
    ("case", "decisions"),
    [
        (
            "no_activation_root",
            [("SUPERSEDE", "old", "new")],
        ),
        (
            "multiple_activation_roots",
            [("ACTIVATE", "a", None), ("ACTIVATE", "b", None), ("SUPERSEDE", "a", "c")],
        ),
        (
            "activation_root_has_predecessor",
            [("ACTIVATE", "new", None), ("SUPERSEDE", "old", "new")],
        ),
        (
            "fork_outgoing_branch",
            [
                ("ACTIVATE", "v1", None),
                ("SUPERSEDE", "v1", "v2"),
                ("SUPERSEDE", "v1", "v3"),
            ],
        ),
        (
            "merge_incoming_branch",
            [
                ("ACTIVATE", "v1", None),
                ("SUPERSEDE", "v1", "v3"),
                ("SUPERSEDE", "v2", "v3"),
            ],
        ),
        (
            "duplicate_supersede_edge",
            [
                ("ACTIVATE", "v1", None),
                ("SUPERSEDE", "v1", "v2"),
                ("SUPERSEDE", "v1", "v2"),
            ],
        ),
        (
            "broken_disconnected_edge",
            [("ACTIVATE", "v1", None), ("SUPERSEDE", "v2", "v3")],
        ),
        (
            "broken_two_component_chain",
            [
                ("ACTIVATE", "v1", None),
                ("SUPERSEDE", "v1", "v2"),
                ("SUPERSEDE", "v3", "v4"),
            ],
        ),
        (
            "direct_cycle",
            [
                ("ACTIVATE", "v1", None),
                ("SUPERSEDE", "v1", "v2"),
                ("SUPERSEDE", "v2", "v1"),
            ],
        ),
        (
            "lasso_cycle",
            [
                ("ACTIVATE", "v1", None),
                ("SUPERSEDE", "v1", "v2"),
                ("SUPERSEDE", "v2", "v3"),
                ("SUPERSEDE", "v3", "v2"),
            ],
        ),
        (
            "disconnected_cycle",
            [
                ("ACTIVATE", "v1", None),
                ("SUPERSEDE", "v2", "v3"),
                ("SUPERSEDE", "v3", "v2"),
            ],
        ),
        (
            "self_loop",
            [("ACTIVATE", "v1", None), ("SUPERSEDE", "v1", "v1")],
        ),
        (
            "invalid_retirement_marker_target",
            [
                ("ACTIVATE", "t", None),
                ("SUPERSEDE", "old", f"{MARKER_PREFIX}other"),
            ],
        ),
        (
            "duplicate_retirement_marker",
            [
                ("ACTIVATE", "t", None),
                ("SUPERSEDE", "old", f"{MARKER_PREFIX}old"),
                ("SUPERSEDE", "old", f"{MARKER_PREFIX}old"),
            ],
        ),
        (
            "retired_marker_collides_with_terminal",
            [
                ("ACTIVATE", "v1", None),
                ("SUPERSEDE", "v1", "v2"),
                ("SUPERSEDE", "v2", f"{MARKER_PREFIX}v2"),
            ],
        ),
        (
            "retired_marker_collides_with_root",
            [
                ("ACTIVATE", "v1", None),
                ("SUPERSEDE", "v1", "v2"),
                ("SUPERSEDE", "v1", f"{MARKER_PREFIX}v1"),
            ],
        ),
        (
            "retired_marker_collides_with_middle",
            [
                ("ACTIVATE", "v1", None),
                ("SUPERSEDE", "v1", "v2"),
                ("SUPERSEDE", "v2", "v3"),
                ("SUPERSEDE", "v2", f"{MARKER_PREFIX}v2"),
            ],
        ),
        (
            "activate_with_replacement",
            [("ACTIVATE", "v1", "v2")],
        ),
        (
            "supersede_with_none_replacement",
            [("ACTIVATE", "v1", None), ("SUPERSEDE", "v1", None)],
        ),
        (
            "supersede_with_blank_replacement",
            [("ACTIVATE", "v1", None), ("SUPERSEDE", "v1", "   ")],
        ),
        (
            "unknown_decision_type",
            [("ACTIVATE", "v1", None), ("RETIRE", "v0", None)],
        ),
        (
            "blank_execution_version",
            [("ACTIVATE", "v1", None), ("SUPERSEDE", " ", "v2")],
        ),
    ],
)
def test_invalid_or_ambiguous_cohorts_are_retained_completely(
    case: str, decisions: list[tuple[str, str, str | None]]
) -> None:
    connection = _db()
    for kind, execution, replacement in decisions:
        _decision(connection, kind, case, execution, replacement)

    replacements, effective, _superseded = resolve_removable_replacements(connection)

    assert replacements == {}, f"expected no candidates for {case}"
    assert effective == set(), f"expected no effective execution for {case}"


def test_observed_cells_guard_rejects_unlinked_execution_and_missing_terminal() -> None:
    connection = _db(with_cells=True)
    # Valid chain v1 -> v2, but extra unlinked execution v99 is stored in cells
    _decision(connection, "ACTIVATE", "unlinked", "v1")
    _decision(connection, "SUPERSEDE", "unlinked", "v1", "v2")
    _cell(connection, "c-u1", "unlinked", "v1")
    _cell(connection, "c-u2", "unlinked", "v2")
    _cell(connection, "c-u99", "unlinked", "v99")

    # Valid chain m1 -> m2, but terminal m2 has 0 cells in storage
    _decision(connection, "ACTIVATE", "missing_terminal", "m1")
    _decision(connection, "SUPERSEDE", "missing_terminal", "m1", "m2")
    _cell(connection, "c-m1", "missing_terminal", "m1")

    # Valid chain ok1 -> ok2 with all observed executions accounted for
    _decision(connection, "ACTIVATE", "ok", "ok1")
    _decision(connection, "SUPERSEDE", "ok", "ok1", "ok2")
    _cell(connection, "c-o1", "ok", "ok1")
    _cell(connection, "c-o2", "ok", "ok2")

    replacements, effective, _ = resolve_removable_replacements(connection)

    assert replacements == {
        ("POWER_LOTTO", "ok", "v1", "ok1"): ("POWER_LOTTO", "ok", "v1", "ok2")
    }
    assert effective == {("POWER_LOTTO", "ok", "v1", "ok2")}


def test_missing_lineage_keeps_every_execution() -> None:
    connection = sqlite3.connect(":memory:")
    candidates, effective, superseded = lineage_states(connection)

    assert candidates == set()
    assert effective == set()
    assert superseded == {}


def test_interrupted_clone_leaves_no_published_output_or_partial_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source.sqlite3"
    connection = sqlite3.connect(source)
    connection.execute(
        "CREATE TABLE replay_backfill_cells (cell_identity TEXT PRIMARY KEY, "
        "lottery_type TEXT, strategy_id TEXT, strategy_version TEXT, "
        "execution_version TEXT, payload_json TEXT)"
    )
    connection.execute(
        "CREATE TABLE replay_backfill_execution_lineage (decision_type TEXT, "
        "lottery_type TEXT, strategy_id TEXT, strategy_version TEXT, execution_version TEXT, "
        "replacement_execution_version TEXT)"
    )
    connection.commit()
    connection.close()
    output = tmp_path / "result"

    def fail_after_partial_clone(_source: Path, destination: Path) -> None:
        destination.write_bytes(b"partial")
        raise OSError("simulated interruption")

    def allow_test_output(path: Path) -> Path:
        return path

    monkeypatch.setattr(msa_replay_retired_slim, "_require_scratch_output", allow_test_output)
    monkeypatch.setattr(msa_replay_retired_slim, "_clone_apfs", fail_after_partial_clone)
    monkeypatch.setattr(msa_replay_retired_slim.sys, "platform", "darwin")

    with pytest.raises(OSError, match="simulated interruption"):
        msa_replay_retired_slim.slim(source, output, None)

    assert not output.exists()
    assert not list(tmp_path.glob(".result.partial-*"))


def _slim_fixture(path: Path) -> None:
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE replay_backfill_cells (cell_identity TEXT PRIMARY KEY, "
        "lottery_type TEXT, strategy_id TEXT, strategy_version TEXT, "
        "execution_version TEXT, payload_json TEXT)"
    )
    connection.execute(
        "CREATE TABLE replay_backfill_tickets (ticket_identity TEXT PRIMARY KEY, "
        "cell_identity TEXT REFERENCES replay_backfill_cells(cell_identity), "
        "main_numbers_json TEXT, special_numbers_json TEXT)"
    )
    connection.execute(
        "CREATE TABLE replay_backfill_execution_lineage (decision_type TEXT, "
        "lottery_type TEXT, strategy_id TEXT, strategy_version TEXT, execution_version TEXT, "
        "replacement_execution_version TEXT)"
    )
    connection.executemany(
        "INSERT INTO replay_backfill_execution_lineage VALUES(?,?,?,?,?,?)",
        [
            ("ACTIVATE", "POWER_LOTTO", "method", "v1", "old", None),
            ("SUPERSEDE", "POWER_LOTTO", "method", "v1", "old", "current"),
        ],
    )
    cells = [
        (f"old-{index:04}", "POWER_LOTTO", "method", "v1", "old", "x" * 1024)
        for index in range(1000)
    ]
    cells.append(("current-0000", "POWER_LOTTO", "method", "v1", "current", "live"))
    connection.executemany(
        "INSERT INTO replay_backfill_cells VALUES(?,?,?,?,?,?)", cells
    )
    connection.executemany(
        "INSERT INTO replay_backfill_tickets VALUES(?,?,?,?)",
        [
            (f"ticket-{index:04}", f"old-{index:04}", "[1,2,3]", "[4]")
            for index in range(1000)
        ],
    )
    connection.commit()
    connection.close()


def _allow_scratch_output(path: Path) -> Path:
    return path


def _copy_clone_for_test(origin: Path, target: Path) -> None:
    shutil.copyfile(origin, target)


def test_inventory_counts_strategy_versions_and_execution_versions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source.sqlite3"
    _slim_fixture(source)
    output = tmp_path / "inventory.csv"
    monkeypatch.setattr(
        msa_replay_retired_slim, "_require_scratch_output", _allow_scratch_output
    )

    msa_replay_retired_slim.inventory(source, output)

    with output.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    retired = next(row for row in rows if row["lineage_state"] == "retired")
    active = next(row for row in rows if row["lineage_state"] == "active")
    total = next(row for row in rows if row["lineage_state"] == "all_classified")
    unclassified = next(row for row in rows if row["lineage_state"] == "unclassified")
    assert retired["strategy_version_count"] == "1"
    assert retired["execution_version_count"] == "1"
    assert retired["cell_count"] == "1000"
    assert retired["ticket_count"] == "1000"
    assert int(retired["content_bytes"]) > 0
    assert active["cell_count"] == "1"
    assert active["ticket_count"] == "0"
    assert total["strategy_version_count"] == "1"
    assert total["execution_version_count"] == "2"
    assert total["cell_count"] == "1001"
    assert unclassified["cell_count"] == "0"


def test_default_slim_skips_vacuum_and_flag_runs_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "source.sqlite3"
    _slim_fixture(source)
    monkeypatch.setattr(msa_replay_retired_slim.sys, "platform", "darwin")
    monkeypatch.setattr(
        msa_replay_retired_slim, "_require_scratch_output", _allow_scratch_output
    )
    monkeypatch.setattr(
        msa_replay_retired_slim, "_clone_apfs", _copy_clone_for_test
    )

    retained = tmp_path / "retained"
    assert msa_replay_retired_slim.main(
        ["slim", str(source), "--output", str(retained), "--lottery", "POWER_LOTTO"]
    ) == 0
    output = capsys.readouterr().out
    assert "SPACE_PREFLIGHT_ALGORITHM=" in output
    assert "SPACE_PREFLIGHT_DELETED_CELLS=1000" in output
    retained_connection = sqlite3.connect(retained / "slim.sqlite3")
    assert retained_connection.execute("PRAGMA freelist_count").fetchone()[0] > 0
    assert retained_connection.execute(
        "SELECT COUNT(*) FROM replay_backfill_cells WHERE execution_version='old'"
    ).fetchone()[0] == 0
    assert retained_connection.execute(
        "SELECT COUNT(*) FROM replay_backfill_cells WHERE execution_version='current'"
    ).fetchone()[0] == 1
    retained_connection.close()

    vacuumed = tmp_path / "vacuumed"
    assert msa_replay_retired_slim.main(
        [
            "slim",
            str(source),
            "--output",
            str(vacuumed),
            "--lottery",
            "POWER_LOTTO",
            "--vacuum",
        ]
    ) == 0
    vacuumed_connection = sqlite3.connect(vacuumed / "slim.sqlite3")
    assert vacuumed_connection.execute("PRAGMA freelist_count").fetchone()[0] == 0
    vacuumed_connection.close()


def _rich_chain_fixture(path: Path) -> None:
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute(
        "CREATE TABLE replay_backfill_cells (cell_identity TEXT PRIMARY KEY, "
        "lottery_type TEXT, strategy_id TEXT, strategy_version TEXT, "
        "execution_version TEXT, payload_json TEXT)"
    )
    connection.execute(
        "CREATE TABLE replay_backfill_tickets (ticket_identity TEXT PRIMARY KEY, "
        "cell_identity TEXT REFERENCES replay_backfill_cells(cell_identity), "
        "main_numbers_json TEXT, special_numbers_json TEXT)"
    )
    connection.execute(
        "CREATE TABLE replay_backfill_run_cells (run_id TEXT, "
        "cell_identity TEXT REFERENCES replay_backfill_cells(cell_identity))"
    )
    connection.execute(
        "CREATE TABLE replay_backfill_training ("
        "cell_identity TEXT PRIMARY KEY REFERENCES replay_backfill_cells(cell_identity), "
        "metrics_json TEXT)"
    )
    connection.execute(
        "CREATE TABLE replay_backfill_cell_lineage (decision_id TEXT PRIMARY KEY, "
        "cell_identity TEXT REFERENCES replay_backfill_cells(cell_identity), note TEXT)"
    )
    connection.execute(
        "CREATE TABLE replay_backfill_execution_lineage (decision_type TEXT, "
        "lottery_type TEXT, strategy_id TEXT, strategy_version TEXT, execution_version TEXT, "
        "replacement_execution_version TEXT)"
    )
    # Valid 3-step chain (c0 -> c1 -> c2 -> c3) + empty marker r0 + non-empty marker r1
    _decision(connection, "ACTIVATE", "chain3", "c0")
    _decision(connection, "SUPERSEDE", "chain3", "c0", "c1")
    _decision(connection, "SUPERSEDE", "chain3", "c1", "c2")
    _decision(connection, "SUPERSEDE", "chain3", "c2", "c3")
    _decision(connection, "SUPERSEDE", "chain3", "r0", f"{MARKER_PREFIX}r0")
    _decision(connection, "SUPERSEDE", "chain3", "r1", f"{MARKER_PREFIX}r1")
    # Valid multi-marker cohort
    _decision(connection, "ACTIVATE", "markers", "live")
    _decision(connection, "SUPERSEDE", "markers", "m1", f"{MARKER_PREFIX}m1")
    _decision(connection, "SUPERSEDE", "markers", "m2", f"{MARKER_PREFIX}m2")
    # Invalid cohorts (must stay completely untouched)
    _decision(connection, "ACTIVATE", "forked", "f1")
    _decision(connection, "SUPERSEDE", "forked", "f1", "f2")
    _decision(connection, "SUPERSEDE", "forked", "f1", "f3")
    _decision(connection, "ACTIVATE", "cyclic", "y1")
    _decision(connection, "SUPERSEDE", "cyclic", "y1", "y2")
    _decision(connection, "SUPERSEDE", "cyclic", "y2", "y1")
    _decision(connection, "ACTIVATE", "broken", "b1")
    _decision(connection, "SUPERSEDE", "broken", "b2", "b3")

    entries = [
        ("chain3", "c0"),
        ("chain3", "c1"),
        ("chain3", "c2"),
        ("chain3", "c3"),
        ("chain3", "r1"),
        ("markers", "m1"),
        ("markers", "m2"),
        ("markers", "live"),
        ("forked", "f1"),
        ("forked", "f2"),
        ("forked", "f3"),
        ("cyclic", "y1"),
        ("cyclic", "y2"),
        ("broken", "b1"),
        ("broken", "b2"),
        ("broken", "b3"),
        ("unactivated", "u1"),
    ]
    for strategy, execution in entries:
        cell_id = f"cell-{strategy}-{execution}"
        _cell(connection, cell_id, strategy, execution, payload=json.dumps({"s": strategy}))
        connection.execute(
            "INSERT INTO replay_backfill_tickets VALUES(?,?,?,?)",
            (f"tk-{strategy}-{execution}", cell_id, "[1,2,3,4,5,6]", "[7]"),
        )
        connection.execute(
            "INSERT INTO replay_backfill_run_cells VALUES(?,?)",
            (f"run-{strategy}", cell_id),
        )
        connection.execute(
            "INSERT INTO replay_backfill_training VALUES(?,?)",
            (cell_id, json.dumps({"ok": True})),
        )
        connection.execute(
            "INSERT INTO replay_backfill_cell_lineage VALUES(?,?,?)",
            (f"dec-{strategy}-{execution}", cell_id, "synthetic"),
        )
    connection.commit()
    connection.close()


def _dump_all_tables(path: Path) -> dict[str, list[tuple[object, ...]]]:
    connection = sqlite3.connect(path)
    try:
        tables = [
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            )
        ]
        return {
            table: sorted(
                connection.execute(f'SELECT * FROM "{table}"').fetchall(),
                key=lambda row: json.dumps(list(row), ensure_ascii=False, sort_keys=True),
            )
            for table in tables
        }
    finally:
        connection.close()


def test_end_to_end_candidates_slim_and_restore_multi_step_chains(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "rich.sqlite3"
    _rich_chain_fixture(source)
    before_dump = _dump_all_tables(source)
    monkeypatch.setattr(msa_replay_retired_slim.sys, "platform", "darwin")
    monkeypatch.setattr(
        msa_replay_retired_slim, "_require_scratch_output", _allow_scratch_output
    )
    monkeypatch.setattr(
        msa_replay_retired_slim, "_clone_apfs", _copy_clone_for_test
    )

    candidates_csv = tmp_path / "candidates.csv"
    assert msa_replay_retired_slim.main(
        ["candidates", str(source), "--output", str(candidates_csv), "--lottery", "POWER_LOTTO"]
    ) == 0
    cand_out = capsys.readouterr().out
    assert "CANDIDATE_EXECUTIONS=7" in cand_out
    assert "NON_EMPTY_CANDIDATES=6" in cand_out
    assert "EFFECTIVE_SELECTED=0" in cand_out
    with candidates_csv.open(encoding="utf-8", newline="") as stream:
        cand_rows = list(csv.DictReader(stream))
    assert {
        (row["strategy_id"], row["execution_version"], row["effective_execution_version"])
        for row in cand_rows
    } == {
        ("chain3", "c0", "c3"),
        ("chain3", "c1", "c3"),
        ("chain3", "c2", "c3"),
        ("chain3", "r1", "c3"),
        ("markers", "m1", "live"),
        ("markers", "m2", "live"),
    }

    slim_dir = tmp_path / "slimmed"
    assert msa_replay_retired_slim.main(
        ["slim", str(source), "--output", str(slim_dir), "--lottery", "POWER_LOTTO"]
    ) == 0
    slim_out = capsys.readouterr().out
    assert "SLIMMED_EXECUTIONS=6" in slim_out
    assert "SLIMMED_CELLS=6" in slim_out

    slim_db = slim_dir / "slim.sqlite3"
    bundle = slim_dir / "bundle"
    manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    assert len(manifest["executions"]) == 6
    assert all("effective_replacement" in entry for entry in manifest["executions"])

    conn = sqlite3.connect(slim_db)
    remaining = {
        (str(r[0]), str(r[1]))
        for r in conn.execute(
            "SELECT strategy_id, execution_version FROM replay_backfill_cells"
        )
    }
    assert remaining == {
        ("chain3", "c3"),
        ("markers", "live"),
        ("forked", "f1"),
        ("forked", "f2"),
        ("forked", "f3"),
        ("cyclic", "y1"),
        ("cyclic", "y2"),
        ("broken", "b1"),
        ("broken", "b2"),
        ("broken", "b3"),
        ("unactivated", "u1"),
    }
    assert conn.execute(
        "SELECT * FROM replay_backfill_execution_lineage ORDER BY 1,2,3,4,5,6"
    ).fetchall() == sorted(before_dump["replay_backfill_execution_lineage"])
    conn.close()

    # Restore every archived execution and verify byte-exact equality across all tables.
    for entry in manifest["executions"]:
        lottery, strategy, version, execution = entry["identity"]
        assert msa_replay_retired_slim.main(
            [
                "restore",
                str(slim_db),
                str(bundle),
                "--lottery",
                lottery,
                "--strategy-id",
                strategy,
                "--strategy-version",
                version,
                "--execution-version",
                execution,
            ]
        ) == 0

    after_restore_dump = _dump_all_tables(slim_db)
    assert after_restore_dump == before_dump
    verify_conn = sqlite3.connect(slim_db)
    assert verify_conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert verify_conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    verify_conn.close()
