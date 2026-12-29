# pyright: reportPrivateUsage=false
from __future__ import annotations

import dataclasses
import json
import os
import random
import sqlite3
from collections.abc import Mapping
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import pytest
from tools import msa_build_exact_expectation_cache as builder

from lottolab.application import replay_official_ranking as ranking
from lottolab.application.replay_official_ranking import (
    BigLottoExpectations,
    configure_exact_expectation_cache,
    portfolio_geometry_key,
    portfolio_geometry_key_json,
)

SINGLE = BigLottoExpectations(Fraction(4654, 249711), Fraction(7729, 249711))
ONE_TICKET = ((1, 2, 3, 4, 5, 6),)


def _empty_registry(_env: Mapping[str, str]) -> dict[str, str]:
    return {}


def _forbid_registry(_env: Mapping[str, str]) -> dict[str, str]:
    pytest.fail("must not read registry when CLI args are missing")


def _install_fast_probability(monkeypatch: pytest.MonkeyPatch) -> None:
    def evaluate(_tickets: object, **_kwargs: object) -> object:
        return SimpleNamespace(m3_plus=SINGLE.rule_o, official_any_prize=SINGLE.current)

    monkeypatch.setattr(ranking, "ranking_draws", lambda: object())
    monkeypatch.setattr(ranking, "evaluate_portfolio", evaluate)
    configure_exact_expectation_cache(None)
    ranking._geometry_probability.cache_clear()


def _scratch_output(root: Path) -> Path:
    scratch = root / ".task-data" / "_scratch"
    scratch.mkdir(parents=True, exist_ok=True)
    return scratch / "output.sqlite3"


def _write_source_db(
    database: Path,
    cells: list[tuple[str, str, str, object, tuple[tuple[int, ...], ...]]],
) -> None:
    database.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(database) as connection:
        connection.executescript(
            "CREATE TABLE replay_backfill_cells("
            "cell_identity TEXT PRIMARY KEY,"
            "lottery_type TEXT NOT NULL,"
            "strategy_id TEXT NOT NULL DEFAULT 'strategy',"
            "strategy_version TEXT NOT NULL DEFAULT 'v1',"
            "execution_version TEXT NOT NULL DEFAULT 'exec-v1',"
            "execution_status TEXT NOT NULL,"
            "target_draw_id);"
            "CREATE TABLE replay_backfill_tickets("
            "cell_identity TEXT NOT NULL,"
            "ticket_position INTEGER NOT NULL,"
            "main_numbers_json TEXT NOT NULL,"
            "PRIMARY KEY(cell_identity,ticket_position));"
        )
        for cell_identity, lottery_type, status, target_draw_id, tickets in cells:
            connection.execute(
                "INSERT INTO replay_backfill_cells "
                "(cell_identity,lottery_type,execution_status,target_draw_id) VALUES (?,?,?,?)",
                (cell_identity, lottery_type, status, target_draw_id),
            )
            for position, ticket in enumerate(tickets, start=1):
                connection.execute(
                    "INSERT INTO replay_backfill_tickets VALUES (?,?,?)",
                    (cell_identity, position, json.dumps(ticket)),
                )


def _forbid_db_open(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbid(*_args: object, **_kwargs: object) -> sqlite3.Connection:
        pytest.fail("database must not be opened on invalid arguments or forbidden source")

    monkeypatch.setattr(sqlite3, "connect", forbid)


def test_main_missing_db_fails_without_opening_registered_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registered = tmp_path / "official.sqlite3"
    _write_source_db(registered, [("c1", "BIG_LOTTO", "COMPLETE", "115000011", ONE_TICKET)])
    monkeypatch.setenv("LOTTOLAB_REPLAY_BACKFILL_DB", str(registered))
    monkeypatch.setattr(builder, "project_database_environment", _forbid_registry)
    _forbid_db_open(monkeypatch)
    output = _scratch_output(tmp_path)

    with pytest.raises(SystemExit) as exc:
        builder.main(["--max-draw-id", "115000011", "--output", str(output)])

    assert exc.value.code != 0
    assert not output.exists()


def test_main_missing_max_draw_id_fails_without_opening_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source.sqlite3"
    _write_source_db(source, [("c1", "BIG_LOTTO", "COMPLETE", "115000011", ONE_TICKET)])
    monkeypatch.setattr(builder, "project_database_environment", _forbid_registry)
    _forbid_db_open(monkeypatch)
    output = _scratch_output(tmp_path)

    with pytest.raises(SystemExit) as exc:
        builder.main(["--db", str(source), "--output", str(output)])

    assert exc.value.code != 0
    assert not output.exists()


@pytest.mark.parametrize(
    "raw_value",
    ["0", "-1", "abc", "115.5", "+115", "\uff11\uff11\uff15"],
)
def test_main_rejects_invalid_max_draw_id_without_opening_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw_value: str
) -> None:
    source = tmp_path / "source.sqlite3"
    _write_source_db(source, [("c1", "BIG_LOTTO", "COMPLETE", "115000011", ONE_TICKET)])
    _forbid_db_open(monkeypatch)
    output = _scratch_output(tmp_path)

    with pytest.raises(SystemExit) as exc:
        builder.main(["--db", str(source), "--max-draw-id", raw_value, "--output", str(output)])

    assert exc.value.code != 0
    assert not output.exists()


def test_rejects_source_inside_project_data_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _install_fast_probability(monkeypatch)
    output = _scratch_output(tmp_path)
    data_db = tmp_path / "data" / "databases" / "official.sqlite3"
    _write_source_db(data_db, [("c1", "BIG_LOTTO", "COMPLETE", "115000011", ONE_TICKET)])
    missing_data_db = tmp_path / "data" / "missing.sqlite3"
    _forbid_db_open(monkeypatch)

    with pytest.raises(ValueError, match="data/"):
        builder.prepare_plan(data_db, output, project_root=tmp_path, max_draw_id=115000011)
    with pytest.raises(ValueError, match="data/"):
        builder.prepare_plan(missing_data_db, output, project_root=tmp_path, max_draw_id=115000011)

    monkeypatch.setattr(builder, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(builder, "project_database_environment", _empty_registry)
    assert (
        builder.main(["--db", str(data_db), "--max-draw-id", "115000011", "--output", str(output)])
        != 0
    )
    assert "data/" in capsys.readouterr().err


def test_rejects_symlink_source_leaf_parent_broken_and_relative(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _install_fast_probability(monkeypatch)
    output = _scratch_output(tmp_path)
    real_dir = tmp_path / "real"
    real_db = real_dir / "source.sqlite3"
    _write_source_db(real_db, [("c1", "BIG_LOTTO", "COMPLETE", "115000011", ONE_TICKET)])
    leaf_link = tmp_path / "leaf.sqlite3"
    leaf_link.symlink_to(real_db)
    parent_link = tmp_path / "dir_link"
    parent_link.symlink_to(real_dir)
    broken_link = tmp_path / "broken.sqlite3"
    broken_link.symlink_to(tmp_path / "does-not-exist.sqlite3")
    _forbid_db_open(monkeypatch)

    for candidate in (leaf_link, parent_link / "source.sqlite3", broken_link):
        with pytest.raises(ValueError, match="symlink"):
            builder.prepare_plan(candidate, output, project_root=tmp_path, max_draw_id=115000011)

    monkeypatch.setattr(builder, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(builder, "project_database_environment", _empty_registry)
    assert (
        builder.main(
            ["--db", str(leaf_link), "--max-draw-id", "115000011", "--output", str(output)]
        )
        != 0
    )
    assert "symlink" in capsys.readouterr().err

    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError, match="symlink"):
        builder._validate_source_path(Path("leaf.sqlite3"), project_root=tmp_path)


def test_rejects_registered_db_by_resolved_path_and_samefile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _install_fast_probability(monkeypatch)
    output = _scratch_output(tmp_path)
    registered = tmp_path / "outside" / "official.sqlite3"
    _write_source_db(registered, [("c1", "BIG_LOTTO", "COMPLETE", "115000011", ONE_TICKET)])
    hardlink = tmp_path / "outside" / "hardlink.sqlite3"
    os.link(registered, hardlink)
    nonexistent_registered = tmp_path / "outside" / "absent.sqlite3"
    _forbid_db_open(monkeypatch)

    def registry(_env: Mapping[str, str]) -> dict[str, str]:
        return {"LOTTOLAB_REPLAY_BACKFILL_DB": str(registered)}

    with pytest.raises(ValueError, match="registered"):
        builder.prepare_plan(
            registered,
            output,
            project_root=tmp_path,
            max_draw_id=115000011,
            registered_databases=(nonexistent_registered, registered),
        )
    with pytest.raises(ValueError, match="registered"):
        builder.prepare_plan(
            hardlink,
            output,
            project_root=tmp_path,
            max_draw_id=115000011,
            registered_databases=(registered,),
        )
    with pytest.raises(ValueError, match="registered"):
        builder._validate_source_path(
            nonexistent_registered,
            project_root=tmp_path,
            registered_databases=(nonexistent_registered,),
        )

    monkeypatch.setattr(builder, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(builder, "project_database_environment", registry)
    assert (
        builder.main(["--db", str(hardlink), "--max-draw-id", "115000011", "--output", str(output)])
        != 0
    )
    assert "registered" in capsys.readouterr().err


def test_validate_source_path_rejects_directory(tmp_path: Path) -> None:
    directory = tmp_path / "folder"
    directory.mkdir()
    with pytest.raises(ValueError, match="file"):
        builder._validate_source_path(directory, project_root=tmp_path)


def test_max_draw_id_allows_in_bounds_and_ignores_non_big_lotto_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fast_probability(monkeypatch)
    output = _scratch_output(tmp_path)
    source = tmp_path / "source.sqlite3"
    _write_source_db(
        source,
        [
            ("c1", "BIG_LOTTO", "COMPLETE", "115000010", ONE_TICKET),
            ("c2", "BIG_LOTTO", "COMPLETE", "115000011", ONE_TICKET),
            ("c3", "DAILY_539", "COMPLETE", "115999999", ONE_TICKET),
            ("c4", "BIG_LOTTO", "FAILED", "115999999", ONE_TICKET),
        ],
    )
    nonexistent_registered = tmp_path / "absent-official.sqlite3"

    def registry(_env: Mapping[str, str]) -> dict[str, str]:
        return {"LOTTOLAB_REPLAY_BACKFILL_DB": str(nonexistent_registered)}

    plan = builder.prepare_plan(
        source,
        output,
        project_root=tmp_path,
        max_draw_id=115000011,
        registered_databases=(nonexistent_registered,),
    )
    assert plan.grid_count == 2

    monkeypatch.setattr(builder, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(builder, "project_database_environment", registry)
    assert (
        builder.main(["--db", str(source), "--max-draw-id", "115000011", "--output", str(output)])
        == 0
    )
    assert not output.exists()


def test_max_draw_id_filters_out_of_bounds_in_sql_and_excludes_from_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fast_probability(monkeypatch)
    output = _scratch_output(tmp_path)
    source = tmp_path / "source.sqlite3"
    two_tickets = ((1, 2, 3, 4, 5, 6), (1, 2, 7, 8, 9, 10))
    _write_source_db(
        source,
        [
            ("c1", "BIG_LOTTO", "COMPLETE", "115000010", ONE_TICKET),
            ("c2", "BIG_LOTTO", "COMPLETE", "115000011", ONE_TICKET),
            ("c3", "BIG_LOTTO", "COMPLETE", "115000012", two_tickets),
        ],
    )
    # Add an out-of-bounds cell with invalid ticket JSON to prove SQL excludes it
    # before Python ever reads or parses post-cutoff tickets.
    with sqlite3.connect(source) as connection:
        connection.execute(
            "INSERT INTO replay_backfill_cells "
            "(cell_identity,lottery_type,execution_status,target_draw_id) VALUES (?,?,?,?)",
            ("c4", "BIG_LOTTO", "COMPLETE", "115000013"),
        )
        connection.execute(
            "INSERT INTO replay_backfill_tickets VALUES (?,?,?)",
            ("c4", 1, "not-valid-json"),
        )

    plan = builder.prepare_plan(source, output, project_root=tmp_path, max_draw_id=115000011)
    one_key = (1, portfolio_geometry_key_json(portfolio_geometry_key(ONE_TICKET)))
    two_key = (2, portfolio_geometry_key_json(portfolio_geometry_key(two_tickets)))
    assert plan.grid_count == 2
    assert set(plan.geometries) == {one_key}
    assert two_key not in plan.geometries

    assert builder.execute_plan(plan) == 1
    written = builder._read_cache_rows(output)
    assert set(written) == {one_key}
    assert two_key not in written


@pytest.mark.parametrize(
    "bad_draw_id",
    [
        "",
        "0",
        "000",
        "-1",
        "+115000011",
        "115000011a",
        "115 000011",
        "\uff11\uff11\uff15\uff10\uff10\uff10\uff10\uff11\uff11",
        "115.0",
        115000011,
        None,
    ],
)
def test_max_draw_id_rejects_non_decimal_target_draw_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_draw_id: object
) -> None:
    _install_fast_probability(monkeypatch)
    output = _scratch_output(tmp_path)
    source = tmp_path / "source.sqlite3"
    _write_source_db(source, [("c1", "BIG_LOTTO", "COMPLETE", bad_draw_id, ONE_TICKET)])

    with pytest.raises(ValueError, match="invalid target_draw_id"):
        builder.prepare_plan(source, output, project_root=tmp_path, max_draw_id=115000011)


@pytest.mark.parametrize("bad_cap", [0, -1, True, False, "115000011"])
def test_prepare_plan_rejects_invalid_max_draw_id_without_opening_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_cap: object
) -> None:
    output = _scratch_output(tmp_path)
    source = tmp_path / "source.sqlite3"
    _write_source_db(source, [("c1", "BIG_LOTTO", "COMPLETE", "115000011", ONE_TICKET)])
    _forbid_db_open(monkeypatch)

    with pytest.raises(ValueError, match="positive integer"):
        builder.prepare_plan(
            source,
            output,
            project_root=tmp_path,
            max_draw_id=bad_cap,  # type: ignore[arg-type]
        )


@pytest.mark.parametrize("raw_workers", ["0", "-1", "5", "abc", "1.5", "+2"])
def test_main_rejects_invalid_workers_without_opening_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw_workers: str
) -> None:
    source = tmp_path / "source.sqlite3"
    _write_source_db(source, [("c1", "BIG_LOTTO", "COMPLETE", "115000011", ONE_TICKET)])
    _forbid_db_open(monkeypatch)
    output = _scratch_output(tmp_path)

    with pytest.raises(SystemExit) as exc:
        builder.main(
            [
                "--db",
                str(source),
                "--max-draw-id",
                "115000011",
                "--workers",
                raw_workers,
                "--output",
                str(output),
            ]
        )

    assert exc.value.code != 0
    assert not output.exists()


@pytest.mark.parametrize("bad_workers", [0, -1, 5, True, "2"])
def test_execute_plan_rejects_invalid_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_workers: object
) -> None:
    _install_fast_probability(monkeypatch)
    output = _scratch_output(tmp_path)
    source = tmp_path / "source.sqlite3"
    _write_source_db(source, [("c1", "BIG_LOTTO", "COMPLETE", "115000011", ONE_TICKET)])
    plan = builder.prepare_plan(source, output, project_root=tmp_path, max_draw_id=115000011)

    with pytest.raises(ValueError, match="workers"):
        builder.execute_plan(plan, workers=bad_workers)  # type: ignore[arg-type]


def test_parallel_workers_matches_single_process_exactly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(ranking.EXACT_EXPECTATION_CACHE_DB_ENV, raising=False)
    configure_exact_expectation_cache(None)
    ranking._geometry_probability.cache_clear()
    source = tmp_path / "source.sqlite3"
    portfolios = [
        ((1, 2, 3, 4, 5, 6), (7, 8, 9, 10, 11, 12)),
        ((1, 2, 3, 4, 5, 6), (1, 7, 8, 9, 10, 11)),
        ((1, 2, 3, 4, 5, 6), (1, 2, 7, 8, 9, 10)),
    ]
    _write_source_db(
        source,
        [
            (f"c{idx}", "BIG_LOTTO", "COMPLETE", "115000011", tickets)
            for idx, tickets in enumerate(portfolios, start=1)
        ],
    )
    scratch = tmp_path / ".task-data" / "_scratch"
    scratch.mkdir(parents=True, exist_ok=True)
    out_single = scratch / "single.sqlite3"
    out_parallel = scratch / "parallel.sqlite3"

    plan_single = dataclasses.replace(
        builder.prepare_plan(source, out_single, project_root=tmp_path, max_draw_id=115000011),
        measured_rows={},
    )
    plan_parallel = dataclasses.replace(
        builder.prepare_plan(source, out_parallel, project_root=tmp_path, max_draw_id=115000011),
        measured_rows={},
    )

    assert builder.execute_plan(plan_single, workers=1) == 3
    assert builder.execute_plan(plan_parallel, workers=2) == 3

    rows_single = builder._read_cache_rows(out_single)
    rows_parallel = builder._read_cache_rows(out_parallel)
    assert len(rows_single) == 3
    assert rows_parallel == rows_single


def test_multiple_sources_and_strategy_level_missing_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _install_fast_probability(monkeypatch)
    monkeypatch.setattr(builder, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(builder, "project_database_environment", _empty_registry)
    source_a = tmp_path / "a.sqlite3"
    source_b = tmp_path / "b.sqlite3"
    tickets_a = ((1, 2, 3, 4, 5, 6),)
    tickets_b = ((1, 2, 3, 4, 5, 7),)
    _write_source_db(source_a, [("a", "BIG_LOTTO", "COMPLETE", "115000011", tickets_a)])
    _write_source_db(source_b, [("b", "BIG_LOTTO", "COMPLETE", "115000011", tickets_b)])
    output = _scratch_output(tmp_path)

    assert builder.main(
        [
            "--db", str(source_a), "--db", str(source_b), "--max-draw-id", "115000011",
            "--output", str(output), "--list-missing",
        ]
    ) == 0
    captured = capsys.readouterr().out
    assert "來源:" in captured
    assert f"缺口 {source_a} strategy@v1: 1 組" in captured
    assert f"缺口 {source_b} strategy@v1: 1 組" in captured
    assert not output.exists()


def test_active_only_filters_execution_lineage_versions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fast_probability(monkeypatch)
    source = tmp_path / "source.sqlite3"
    active_tickets = ((1, 2, 3, 4, 5, 6),)
    superseded_tickets = ((1, 2, 3, 4, 5, 6), (7, 8, 9, 10, 11, 12))
    ambiguous_tickets = ((1, 2, 3, 4, 5, 6), (1, 7, 8, 9, 10, 11))
    _write_source_db(
        source,
        [
            ("active", "BIG_LOTTO", "COMPLETE", "115000011", active_tickets),
            ("superseded", "BIG_LOTTO", "COMPLETE", "115000011", superseded_tickets),
            ("ambiguous", "BIG_LOTTO", "COMPLETE", "115000011", ambiguous_tickets),
        ],
    )
    with sqlite3.connect(source) as connection:
        connection.execute(
            "UPDATE replay_backfill_cells SET execution_version='exec-active' "
            "WHERE cell_identity='active'"
        )
        connection.execute(
            "UPDATE replay_backfill_cells SET execution_version='exec-old' "
            "WHERE cell_identity='superseded'"
        )
        connection.execute(
            "UPDATE replay_backfill_cells SET strategy_version='v2', execution_version='exec-amb' "
            "WHERE cell_identity='ambiguous'"
        )
        connection.execute(
            "CREATE TABLE replay_backfill_execution_lineage (decision_id TEXT PRIMARY KEY)"
        )
    def fake_resolve(
        _conn: sqlite3.Connection, _lottery: str | None = None
    ) -> tuple[SimpleNamespace, ...]:
        return (
            SimpleNamespace(
                cohort_key=("BIG_LOTTO", "strategy", "v1"),
                lineage_status="RESOLVED",
                effective_execution_version="exec-active",
            ),
            SimpleNamespace(
                cohort_key=("BIG_LOTTO", "strategy", "v2"),
                lineage_status="AMBIGUOUS",
                effective_execution_version=None,
            ),
        )

    monkeypatch.setattr(builder, "_resolve_execution_lineage_groups", fake_resolve)
    plan = builder.prepare_plan(
        source,
        _scratch_output(tmp_path),
        project_root=tmp_path,
        max_draw_id=115000011,
        active_only=True,
    )
    active_key = (1, portfolio_geometry_key_json(portfolio_geometry_key(active_tickets)))
    assert plan.grid_count == 1
    assert set(plan.geometries) == {active_key}
    selected = builder.prepare_plan(
        source,
        _scratch_output(tmp_path),
        project_root=tmp_path,
        max_draw_id=115000011,
        selected_strategies=("strategy@v2",),
    )
    assert selected.grid_count == 1
    assert len(selected.geometries) == 1


def test_source_with_invalid_ticket_data_is_rejected(tmp_path: Path) -> None:
    source = tmp_path / "source.sqlite3"
    _write_source_db(
        source,
        [("c1", "BIG_LOTTO", "COMPLETE", "115000011", (("bad",),))],  # type: ignore[arg-type]
    )
    with pytest.raises(ValueError, match="invalid ticket JSON"):
        builder.prepare_plan(
            source,
            _scratch_output(tmp_path),
            project_root=tmp_path,
            max_draw_id=115000011,
        )


def test_seed_cache_with_corrupt_geometry_is_rejected(tmp_path: Path) -> None:
    seed = tmp_path / "seed.sqlite3"
    with sqlite3.connect(seed) as connection:
        connection.execute(builder.EXACT_EXPECTATION_SCHEMA)
        connection.execute(
            "INSERT INTO exact_any_prize_expectation VALUES (1,'not-json','1/2','1/2','bad')"
        )
    source = tmp_path / "source.sqlite3"
    _write_source_db(source, [("c1", "BIG_LOTTO", "COMPLETE", "115000011", ONE_TICKET)])
    with pytest.raises((ValueError, sqlite3.Error)):
        builder.prepare_plan(
            source, _scratch_output(tmp_path), seed_cache=seed,
            project_root=tmp_path, max_draw_id=115000011,
        )


def test_seed_database_backup_preserves_legacy_tables(tmp_path: Path) -> None:
    seed = tmp_path / "seed.sqlite3"
    output = _scratch_output(tmp_path)
    with sqlite3.connect(seed) as connection:
        connection.execute("CREATE TABLE exact_expectation (value TEXT NOT NULL)")
        connection.execute("INSERT INTO exact_expectation VALUES ('preserved')")

    builder._copy_seed_database(seed, output)

    with sqlite3.connect(output) as connection:
        row = connection.execute("SELECT value FROM exact_expectation").fetchone()
        assert row == ("preserved",)


def test_resume_after_interruption_and_second_run_only_adds_new_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fast_probability(monkeypatch)
    output = _scratch_output(tmp_path)
    source = tmp_path / "source.sqlite3"
    rng = random.Random(20261222)
    geometries: dict[str, tuple[tuple[int, ...], ...]] = {}
    while len(geometries) < 105:
        tickets = tuple(tuple(sorted(rng.sample(range(1, 50), 6))) for _ in range(3))
        text = portfolio_geometry_key_json(portfolio_geometry_key(tickets))
        geometries.setdefault(text, tickets)
    initial_portfolios = list(geometries.values())[:103]
    extra_portfolios = list(geometries.values())[103:]

    _write_source_db(
        source,
        [
            (f"c{idx}", "BIG_LOTTO", "COMPLETE", "115000011", tickets)
            for idx, tickets in enumerate(initial_portfolios, start=1)
        ],
    )
    plan = builder.prepare_plan(source, output, project_root=tmp_path, max_draw_id=115000011)
    assert len(plan.geometries) == 103

    calls = 0
    serialize = BigLottoExpectations.cache_values

    def interrupt_after_100(
        pair: BigLottoExpectations, count: int, geometry: str
    ) -> tuple[str, str, str]:
        nonlocal calls
        calls += 1
        if calls > 100:
            raise RuntimeError("simulated interruption")
        return serialize(pair, count, geometry)

    with monkeypatch.context() as patch:
        patch.setattr(BigLottoExpectations, "cache_values", interrupt_after_100)
        with pytest.raises(RuntimeError, match="simulated interruption"):
            builder.execute_plan(plan, workers=1)
    assert len(builder._read_cache_rows(output)) == 100

    # Resume writes only the remaining 3 keys.
    resumed = builder.prepare_plan(source, output, project_root=tmp_path, max_draw_id=115000011)
    assert resumed.output_key_count == 100
    assert len(resumed.missing_keys) == 3
    assert builder.execute_plan(resumed, workers=1) == 3
    assert len(builder._read_cache_rows(output)) == 103

    # Second run on the same output DB with 2 new geometries only adds those 2 keys.
    with sqlite3.connect(source) as connection:
        for offset, tickets in enumerate(extra_portfolios, start=104):
            cell_id = f"c{offset}"
            connection.execute(
                "INSERT INTO replay_backfill_cells "
                "(cell_identity,lottery_type,execution_status,target_draw_id) VALUES (?,?,?,?)",
                (cell_id, "BIG_LOTTO", "COMPLETE", "115000011"),
            )
            for pos, ticket in enumerate(tickets, start=1):
                connection.execute(
                    "INSERT INTO replay_backfill_tickets VALUES (?,?,?)",
                    (cell_id, pos, json.dumps(ticket)),
                )

    second_plan = builder.prepare_plan(
        source, output, project_root=tmp_path, max_draw_id=115000011
    )
    assert second_plan.output_key_count == 103
    assert len(second_plan.missing_keys) == 2
    assert builder.execute_plan(second_plan, workers=1) == 2
    assert len(builder._read_cache_rows(output)) == 105
