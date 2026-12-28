"""A holdout read fails on every guarded draw-reading path.

``tests/architecture/test_holdout_read_entry_points.py`` maps each draw-reading
entry point and loader to one of the tests below, or allow-lists it with a
reason. Bulk loaders already cap their SQL at the selection end; to prove the
post-read guard is really there, these tests simulate a missing cap by giving
the loader an unlimited bound and check that the read then fails instead of
returning holdout or deferred draws.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
import tools.forward_weekly_report_sources as forward_weekly_report_sources
import tools.msa_biglotto_selection_evidence as selection_evidence
import tools.msa_forecast_due as forecast_due
import tools.msa_forward_final_test as forward_final_test
import tools.msa_forward_scoreboard as forward_scoreboard
import tools.msa_replay_source as replay_source
import tools.msa_ticket_family_audit as ticket_family_audit
import tools.msa_weekly_forward_sources as weekly_forward_sources
import tools.run_t539_p638_multiwindow_null_benchmark as multiwindow_benchmark

import lottolab.application.holdout.forward_export_draws as forward_export_draws
import lottolab.application.use_cases.replay_exact_native_targets as exact_native
import lottolab.infrastructure.persistence.ordered_candidate_materialization_reader as ordered
import lottolab.infrastructure.persistence.replay_backfill_store as backfill_store
import lottolab.infrastructure.persistence.repositories as repositories
import lottolab.infrastructure.persistence.research_repository as research_repository
import lottolab.infrastructure.replay_backed_batch_import as batch_import
import lottolab.interfaces.cli.replay_backfill as replay_backfill_cli
import lottolab.research.b649_eh02_dataset as eh02
import lottolab.research.b649_full_history_layout_backtest_r1 as b649_layout
import lottolab.research.other_lottery_layout_historical_backtest_r1 as other_layout
import lottolab.research.p638_full_history_layout_backtest_r1 as p638_layout
import lottolab.research.p638_k10_k20_layout_search_r1 as p638_search
import lottolab.research.powerlotto_wave1 as powerlotto_wave1
import lottolab.research.t539_full_history_layout_backtest_r1 as t539_layout
import lottolab.research.weekly_budget_backtest as weekly_budget
from lottolab.application.holdout.promotion import DrawReadMode, load_boundaries
from lottolab.application.holdout.read_guard import (
    PROMOTION_ENTRY_POINT,
    HoldoutReadError,
    assert_no_reserved_draws,
    guard_draw_read,
    reserved_draw_window,
)
from lottolab.application.live_forecast_settlement import (
    ForecastSettlementError,
    ForecastVersionKey,
)
from lottolab.application.live_forecast_settlement import (
    _read_draw_outcome as read_draw_outcome,  # pyright: ignore[reportPrivateUsage]
)
from lottolab.application.weekly_budget import GAMES
from lottolab.domain.draws import LotteryType
from lottolab.infrastructure.imports.csv_draws import parse_draw_csv
from lottolab.infrastructure.persistence.draw_schema import (
    DATA_DIRECTORY_ENV,
    LocalDataPaths,
    resolve_local_data_paths,
)
from lottolab.infrastructure.persistence.replay_history_reader import SQLiteDrawHistoryReader
from lottolab.infrastructure.persistence.replay_target_outcome_reader import (
    SQLiteReplayTargetOutcomeReader,
)
from lottolab.infrastructure.persistence.repositories import (
    SQLiteDrawDataRepository,
    SQLiteDrawRepository,
)

_REFUSED = r"holdout|exceeds selection end|deferred"
_MAIN = {
    "BIG_LOTTO": ("1|2|3|4|5|6", "7"),
    "DAILY_539": ("1|2|3|4|5", ""),
    "POWER_LOTTO": ("1|2|3|4|5|6", "7"),
}


def test_forward_export_draw_loader_refuses_reserved_ids_before_sql(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_connect(*_args: object, **_kwargs: object) -> sqlite3.Connection:
        raise AssertionError("reserved IDs must be refused before opening the database")

    monkeypatch.setattr(forward_export_draws.sqlite3, "connect", fail_connect)
    with pytest.raises(HoldoutReadError, match="deferred"):
        forward_export_draws.load_forward_export_draws(Path("unused.db"), ["115000112"])


class _UnlimitedBound(int):
    """Stand-in for a missing SQL cap.

    It binds as a limit above every draw, yet compares equal to any frozen
    selection end, so loaders that pin their R1 end still run their query.
    """

    def __new__(cls) -> _UnlimitedBound:
        return super().__new__(cls, 999_999_999)

    def __eq__(self, other: object) -> bool:
        return True

    def __ne__(self, other: object) -> bool:
        return False

    def __gt__(self, other: int) -> bool:
        return False

    def __hash__(self) -> int:
        return 0


def _unlimited(*_args: object, **_kwargs: object) -> int:
    return _UnlimitedBound()


def _no_exclusion(*_args: object, **_kwargs: object) -> tuple[str, tuple[object, ...]]:
    return "", ()


def _no_bound(*_args: object, **_kwargs: object) -> None:
    return None


def _no_excluded_ids(*_args: object, **_kwargs: object) -> tuple[str, ...]:
    return ()


def _windows(lottery: str) -> tuple[str, str, str]:
    """Selection end, first holdout draw and first deferred draw."""

    boundary = cast(dict[str, Any], load_boundaries()[lottery])
    return (
        str(boundary["selection_end"]),
        str(cast(list[str], boundary["holdout_draw_ids"])[0]),
        str(cast(list[str], boundary["deferred_selection_draw_ids"])[0]),
    )


def _official_paths(tmp_path: Path) -> LocalDataPaths:
    """An official-schema draw DB holding selection-end, holdout and deferred draws."""

    paths = resolve_local_data_paths(environ={DATA_DIRECTORY_ENV: str(tmp_path / "data")})
    header = "lottery_type,draw_number,draw_date,main_numbers,special_numbers,source"
    for lottery, (main, special) in _MAIN.items():
        rows = [header]
        for day, draw in enumerate(_windows(lottery), start=1):
            rows.append(f"{lottery},{draw},2026-0{day}-0{day},{main},{special},synthetic")
        document = parse_draw_csv("\n".join((*rows, "")), filename=f"{lottery}.csv")
        assert document.is_valid, document.errors
        SQLiteDrawDataRepository(paths).apply_valid_import(document)
    return paths


# --- the guard itself -------------------------------------------------------


@pytest.mark.parametrize("lottery", tuple(lottery.value for lottery in LotteryType))
def test_guard_refuses_holdout_in_every_non_promotion_mode(lottery: str) -> None:
    selection_end, holdout, deferred = _windows(lottery)
    assert reserved_draw_window(lottery, holdout) == "holdout"
    assert reserved_draw_window(lottery, deferred) == "deferred"
    assert reserved_draw_window(lottery, selection_end) is None
    assert guard_draw_read(lottery, [selection_end], entry_point="tools/x.py") == [selection_end]
    for mode in (DrawReadMode.EXPERIMENT, DrawReadMode.STANDARD):
        with pytest.raises(HoldoutReadError, match=rf"tools/x\.py .*{PROMOTION_ENTRY_POINT}"):
            guard_draw_read(lottery, [holdout], entry_point="tools/x.py", mode=mode)
    with pytest.raises(HoldoutReadError, match="deferred next-selection period"):
        guard_draw_read(lottery, [deferred], entry_point="tools/x.py")
    with pytest.raises(HoldoutReadError, match="refused promotion read mode"):
        guard_draw_read(
            lottery, [selection_end], entry_point="tools/x.py", mode=DrawReadMode.PROMOTION
        )


@pytest.mark.parametrize("lottery", tuple(lottery.value for lottery in LotteryType))
def test_forward_guard_refuses_holdout_and_deferred(lottery: str) -> None:
    selection_end, holdout, deferred = _windows(lottery)
    assert_no_reserved_draws(lottery, [selection_end, "999999999"], entry_point="report")
    with pytest.raises(HoldoutReadError, match="holdout draw"):
        assert_no_reserved_draws(lottery, [holdout], entry_point="report")
    with pytest.raises(HoldoutReadError, match="deferred next-selection window"):
        assert_no_reserved_draws(lottery, [deferred], entry_point="report")


def test_guard_errors_stay_value_errors_for_existing_callers() -> None:
    assert issubclass(HoldoutReadError, ValueError)


# --- guarded loaders ---------------------------------------------------------


def test_draw_repository_holdout_read_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    paths = _official_paths(tmp_path)
    _selection_end, holdout, _deferred = _windows("BIG_LOTTO")
    connection = sqlite3.connect(paths.database)
    try:
        for mode in (DrawReadMode.EXPERIMENT, DrawReadMode.STANDARD):
            reader = SQLiteDrawRepository(connection, mode=mode)
            assert reader.find(LotteryType.BIG_LOTTO, holdout) is None
        monkeypatch.setattr(repositories, "draw_upper_bound", _unlimited)
        monkeypatch.setattr(repositories, "draw_excluded_ids", _no_excluded_ids)
        with pytest.raises(HoldoutReadError, match=_REFUSED):
            SQLiteDrawRepository(connection).find(LotteryType.BIG_LOTTO, holdout)
    finally:
        connection.close()


def test_replay_history_reader_holdout_read_fails(tmp_path: Path) -> None:
    _selection_end, holdout, _deferred = _windows("BIG_LOTTO")
    paths = LocalDataPaths(tmp_path, tmp_path / "never-opened.db")
    for mode in (DrawReadMode.EXPERIMENT, DrawReadMode.STANDARD):
        with pytest.raises(HoldoutReadError, match=_REFUSED):
            SQLiteDrawHistoryReader(paths, mode=mode).read_causal_history(
                LotteryType.BIG_LOTTO, holdout
            )


def test_replay_target_outcome_reader_holdout_read_fails(tmp_path: Path) -> None:
    _selection_end, holdout, _deferred = _windows("POWER_LOTTO")
    paths = LocalDataPaths(tmp_path, tmp_path / "never-opened.db")
    for mode in (DrawReadMode.EXPERIMENT, DrawReadMode.STANDARD):
        with pytest.raises(HoldoutReadError, match=_REFUSED):
            SQLiteReplayTargetOutcomeReader(paths, mode=mode).load_target_outcome(
                LotteryType.POWER_LOTTO, holdout
            )


def test_load_draw_snapshot_holdout_read_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    paths = _official_paths(tmp_path)
    selection_end, _holdout, _deferred = _windows("DAILY_539")
    snapshot = backfill_store.load_draw_snapshot(paths.database, LotteryType.DAILY_539)
    assert [draw.draw_number for draw in snapshot] == [selection_end]
    monkeypatch.setattr(backfill_store, "draw_upper_bound", _unlimited)
    monkeypatch.setattr(backfill_store, "draw_exclusion_clause", _no_exclusion)
    for mode in (DrawReadMode.EXPERIMENT, DrawReadMode.STANDARD):
        with pytest.raises(HoldoutReadError, match=_REFUSED):
            backfill_store.load_draw_snapshot(paths.database, LotteryType.DAILY_539, mode=mode)


def test_replay_backed_batch_import_holdout_read_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    selection_end, holdout, deferred = _windows("BIG_LOTTO")
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute(
            "CREATE TABLE draws_big_lotto_canonical_main (draw TEXT, date TEXT, numbers TEXT, "
            "special INTEGER)"
        )
        connection.executemany(
            "INSERT INTO draws_big_lotto_canonical_main VALUES (?, ?, '[1,2,3,4,5,6]', 7)",
            [(selection_end, "2026-01-01"), (holdout, "2026-02-02"), (deferred, "2026-03-03")],
        )
        read_draws = batch_import._read_draws  # pyright: ignore[reportPrivateUsage]
        draws, _supplemented = read_draws(connection, ())
        assert [draw.draw_number for draw in draws] == [selection_end]
        monkeypatch.setattr(batch_import, "draw_upper_bound", _unlimited)
        monkeypatch.setattr(batch_import, "draw_exclusion_clause", _no_exclusion)
        with pytest.raises(HoldoutReadError, match=_REFUSED):
            read_draws(connection, ())
    finally:
        connection.close()


def test_ordered_candidate_reader_holdout_read_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    paths = _official_paths(tmp_path)
    monkeypatch.setattr(ordered, "draw_upper_bound", _unlimited)
    monkeypatch.setattr(ordered, "draw_exclusion_clause", _no_exclusion)
    reader = ordered.SQLiteOrderedCandidateMaterializationReader(paths)
    with pytest.raises(HoldoutReadError, match=_REFUSED):
        reader.read_source_snapshot(LotteryType.BIG_LOTTO)


def test_research_draw_bindings_holdout_read_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    selection_end, holdout, _deferred = _windows("DAILY_539")
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute(
            "CREATE TABLE research_draw_bindings (lottery_type TEXT, draw_data_version TEXT, "
            "draw_number TEXT, draw_date TEXT, main_numbers_json TEXT)"
        )
        connection.executemany(
            "INSERT INTO research_draw_bindings VALUES ('DAILY_539', 'v1', ?, ?, '[1,2,3,4,5]')",
            [(selection_end, "2026-01-01"), (holdout, "2026-02-02")],
        )
        fetch = research_repository.fetch_research_draw_bindings_for_dataset
        rows, _total = fetch(connection, lottery_type="DAILY_539", draw_data_version="v1")
        assert [row[0] for row in rows] == [selection_end]
        monkeypatch.setattr(research_repository, "draw_upper_bound", _unlimited)
        monkeypatch.setattr(research_repository, "draw_exclusion_clause", _no_exclusion)
        with pytest.raises(HoldoutReadError, match=_REFUSED):
            fetch(connection, lottery_type="DAILY_539", draw_data_version="v1")
    finally:
        connection.close()


def test_exact_native_authoritative_draws_holdout_read_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    paths = _official_paths(tmp_path)
    monkeypatch.setattr(exact_native, "draw_upper_bound", _unlimited)
    monkeypatch.setattr(exact_native, "draw_exclusion_clause", _no_exclusion)
    with pytest.raises(HoldoutReadError, match=_REFUSED):
        exact_native.load_authoritative_draws(paths.database)


def test_eh02_dataset_holdout_read_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    selection_end, holdout, _deferred = _windows("DAILY_539")
    database = tmp_path / "t539.db"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE source_draws (lottery_type TEXT, draw_id TEXT, draw_date TEXT, "
            "main_numbers_json TEXT)"
        )
        connection.executemany(
            "INSERT INTO source_draws VALUES ('DAILY_539', ?, ?, '[1,2,3,4,5]')",
            [(selection_end, "2026-01-01"), (holdout, "2026-02-02")],
        )
    connection.close()
    monkeypatch.setattr(eh02, "draw_upper_bound", _unlimited)
    monkeypatch.setattr(eh02, "draw_exclusion_clause", _no_exclusion)
    with pytest.raises(HoldoutReadError, match=_REFUSED):
        eh02.load_t539_history(database)


def test_powerlotto_wave1_holdout_read_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    selection_end, holdout, _deferred = _windows("POWER_LOTTO")
    draws = tuple(
        powerlotto_wave1.PowerLottoDrawRecord(draw, day, (1, 2, 3, 4, 5, 6), 7, "synthetic")
        for draw, day in ((selection_end, "2025-01-01"), (holdout, "2025-02-02"))
    )
    visible = powerlotto_wave1._draws_for_read_mode  # pyright: ignore[reportPrivateUsage]
    assert [draw.draw_number for draw in visible(draws, DrawReadMode.EXPERIMENT)] == [selection_end]
    assert [draw.draw_number for draw in visible(draws, DrawReadMode.STANDARD)] == [selection_end]
    monkeypatch.setattr(powerlotto_wave1, "draw_upper_bound", _no_bound)
    monkeypatch.setattr(powerlotto_wave1, "draw_excluded_ids", _no_excluded_ids)
    for mode in (DrawReadMode.EXPERIMENT, DrawReadMode.STANDARD):
        with pytest.raises(HoldoutReadError, match=_REFUSED):
            visible(draws, mode)


def test_weekly_budget_history_holdout_read_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    paths = _official_paths(tmp_path)
    monkeypatch.setattr(weekly_budget, "draw_upper_bound", _unlimited)
    big_lotto = next(game for game in GAMES if game.lottery is LotteryType.BIG_LOTTO)
    connection = sqlite3.connect(paths.database)
    try:
        read_game = weekly_budget._read_game  # pyright: ignore[reportPrivateUsage]
        with pytest.raises(HoldoutReadError, match=_REFUSED):
            read_game(connection, big_lotto)
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("module", "loader"),
    [
        (b649_layout, "load_selection"),
        (t539_layout, "load_selection"),
        (p638_layout, "load_selection"),
        (other_layout, "load_draws"),
        (p638_search, "load_power_draws"),
    ],
)
def test_layout_backtest_loaders_holdout_read_fails(
    module: Any, loader: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    paths = _official_paths(tmp_path)
    monkeypatch.setattr(module, "draw_upper_bound", _unlimited)
    with pytest.raises(HoldoutReadError, match=_REFUSED):
        getattr(module, loader)(paths.database)


def test_replay_backfill_cli_provenance_holdout_read_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    paths = _official_paths(tmp_path)
    monkeypatch.setattr(replay_backfill_cli, "draw_upper_bound", _unlimited)
    monkeypatch.setattr(replay_backfill_cli, "draw_exclusion_clause", _no_exclusion)
    evidence = replay_backfill_cli.source_history_provenance(
        paths.database, LotteryType.BIG_LOTTO, "0" * 64
    )
    # The provenance check records read failures instead of raising; it fails
    # closed with no checked records.
    assert evidence["read_error_type"] == "HoldoutReadError"
    assert evidence["checked_record_count"] == 0
    assert evidence["status"] == "UNKNOWN"


def test_live_forecast_settlement_refuses_reserved_targets(tmp_path: Path) -> None:
    for lottery in ("BIG_LOTTO", "POWER_LOTTO"):
        _selection_end, holdout, deferred = _windows(lottery)
        for draw in (holdout, deferred):
            key = ForecastVersionKey(lottery, draw, "stream", 1)
            with pytest.raises(ForecastSettlementError, match=r"holdout|deferred"):
                read_draw_outcome(tmp_path / "never-opened.db", key, "2026-01-01")


# --- guarded entry points with their own draw SQL ---------------------------


def _draw_identity_db(tmp_path: Path, lottery: str, draw: str) -> Path:
    database = tmp_path / "draw-identities.db"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE draws (lottery_type TEXT, draw_number TEXT)")
        connection.execute("INSERT INTO draws VALUES (?, ?)", (lottery, draw))
    connection.close()
    return database


def test_forward_scoreboard_holdout_read_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _selection_end, holdout, _deferred = _windows("BIG_LOTTO")
    database = _draw_identity_db(tmp_path, "BIG_LOTTO", holdout)
    monkeypatch.setattr(forward_scoreboard, "draw_upper_bound", _unlimited)
    read_keys = forward_scoreboard._read_database_keys  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(forward_scoreboard.ScoreboardInputError, match="holdout draw"):
        read_keys(database)


def test_forecast_due_holdout_read_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    paths = _official_paths(tmp_path)

    def no_reserved_ids(_lottery: str) -> tuple[frozenset[int], frozenset[int]]:
        return frozenset(), frozenset()

    monkeypatch.setattr(
        forecast_due,
        "reserved_draw_ids",
        no_reserved_ids,
    )

    with pytest.raises(forecast_due.DueCheckError, match="holdout draw"):
        forecast_due.load_draw_inventory(paths.database)


def test_replay_source_holdout_read_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _selection_end, holdout, _deferred = _windows("BIG_LOTTO")
    directory = tmp_path / "private"
    directory.mkdir(mode=0o700)
    database = directory / "lottolab.db"
    with sqlite3.connect(database) as connection:
        columns = ",".join(("lottery_type", *replay_source.COPY_COLUMNS))
        connection.execute(f"CREATE TABLE draws ({columns})")
        connection.execute(
            "INSERT INTO draws (lottery_type, draw_number) VALUES ('BIG_LOTTO', ?)", (holdout,)
        )
    database.chmod(0o600)

    @contextmanager
    def bare_open(*_args: object, **_kwargs: object) -> Generator[sqlite3.Connection]:
        connection = sqlite3.connect(database, isolation_level=None)
        try:
            yield connection
        finally:
            connection.close()

    monkeypatch.setattr(replay_source, "open_database", bare_open)
    monkeypatch.setattr(replay_source, "draw_upper_bound", _unlimited)
    with pytest.raises(HoldoutReadError, match="holdout draw"):
        replay_source.select_scoped_rows(database, "BIG_LOTTO")
    with pytest.raises(HoldoutReadError, match="holdout draw"):
        replay_source.verify(database)


def test_forward_final_test_holdout_read_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _selection_end, holdout, deferred = _windows("DAILY_539")
    database = tmp_path / "final-test.db"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE draws (lottery_type TEXT, draw_number TEXT, draw_date TEXT, "
            "main_numbers_json TEXT, special_numbers_json TEXT)"
        )
        connection.execute(
            "INSERT INTO draws VALUES ('DAILY_539', ?, '2026-06-01', '[1,2,3,4,5]', '[]')",
            (holdout,),
        )
    connection.close()
    with pytest.raises(HoldoutReadError, match="deferred"):
        forward_final_test.read_forward_draws(database, "DAILY_539", deferred)
    monkeypatch.setattr(forward_final_test, "draw_upper_bound", _unlimited)
    with pytest.raises(HoldoutReadError, match="holdout draw"):
        forward_final_test.read_selection_history(database, "DAILY_539")


def test_weekly_forward_report_holdout_read_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _selection_end, _holdout, deferred = _windows("DAILY_539")
    database = _draw_identity_db(tmp_path, "DAILY_539", deferred)
    monkeypatch.setattr(forward_weekly_report_sources, "draw_upper_bound", _unlimited)
    with pytest.raises(forward_weekly_report_sources.ForwardReportError, match="deferred"):
        forward_weekly_report_sources.latest_draw_by_lottery(database)


def test_weekly_forward_sources_draw_through_refuses_holdout_ids(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _selection_end, holdout, _deferred = _windows("BIG_LOTTO")
    database = tmp_path / "weekly-forward-draws.db"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE draws (lottery_type TEXT, draw_number TEXT, draw_date TEXT)"
        )
        connection.execute(
            "INSERT INTO draws VALUES (?, ?, ?)",
            ("BIG_LOTTO", holdout, "2026-12-25"),
        )
    monkeypatch.setattr(weekly_forward_sources, "draw_upper_bound", _unlimited)

    with pytest.raises(HoldoutReadError, match="holdout draw"):
        weekly_forward_sources._draw_through(  # pyright: ignore[reportPrivateUsage]
            database, date(2026, 12, 25)
        )


def test_multiwindow_benchmark_holdout_read_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    _selection_end, holdout, _deferred = _windows("POWER_LOTTO")
    observation = SimpleNamespace(target_id=holdout, cutoff_draw_id=None)
    source = SimpleNamespace(strategies=(SimpleNamespace(observations=(observation,)),))

    class _Reader:
        def __init__(self, _database: Path, _lottery_type: str) -> None:
            pass

        def load_source(self, _run_id: str) -> object:
            return source

    monkeypatch.setattr(multiwindow_benchmark, "SQLiteMultiWindowSuccessSourceReader", _Reader)
    load = multiwindow_benchmark._load_analysis  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(HoldoutReadError, match="holdout draw"):
        load(Path("unused.db"), "POWER_LOTTO", "run")


def test_selection_evidence_holdout_read_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _selection_end, holdout, _deferred = _windows("BIG_LOTTO")
    database = tmp_path / "selection.db"
    year = int(holdout) // 1_000_000 + 1911
    draw_date = f"{year}-01-01"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE draws (lottery_type TEXT, draw_number TEXT, draw_date TEXT, "
            "main_numbers_json TEXT, special_numbers_json TEXT)"
        )
        connection.execute(
            "INSERT INTO draws VALUES ('BIG_LOTTO',?,?,?,?)",
            (holdout, draw_date, '[1,2,3,4,5,6]', '[7]'),
        )
    source_hash = hashlib.sha256(database.read_bytes()).hexdigest()
    selection = {
        "database": {"path": str(database), "sha256": source_hash},
        "start_date": draw_date,
        "end_date": draw_date,
        "expected_count": 1,
        "expected_draw_ids_sha256": hashlib.sha256(f"{holdout}\n".encode()).hexdigest(),
        "index_complete": True,
        "completeness_evidence_sha256": "a" * 64,
    }
    monkeypatch.setattr(selection_evidence, "draw_upper_bound", _unlimited)

    with pytest.raises(HoldoutReadError, match="holdout draw"):
        selection_evidence._load_selection(  # pyright: ignore[reportPrivateUsage]
            selection, tmp_path, _UnlimitedBound()
        )


def test_ticket_family_audit_holdout_read_fails(tmp_path: Path) -> None:
    _selection_end, holdout, _deferred = _windows("BIG_LOTTO")
    backfill_db = tmp_path / "ticket-family-backfill.sqlite3"
    draw_db = tmp_path / "ticket-family-draws.sqlite3"
    with sqlite3.connect(backfill_db) as connection:
        for table in (
            "replay_backfill_runs",
            "replay_backfill_targets",
            "replay_backfill_cells",
            "replay_backfill_run_cells",
            "replay_backfill_tickets",
        ):
            connection.execute(f"CREATE TABLE {table} (id INTEGER)")
    with sqlite3.connect(draw_db) as connection:
        connection.execute("CREATE TABLE draws (draw_number TEXT)")
    summary = ticket_family_audit.SummaryRow(
        identity=ticket_family_audit.Identity(
            "holdout-run", "strategy", "v1", "exec-v1", "dataset-v1"
        ),
        source_row_number=1,
        lottery="BIG_LOTTO",
        window="FULL",
        ranked=True,
        ticket_count=1,
        target_ids=(int(holdout),),
        all_target_ids=(int(holdout),),
        warmup_excluded_count=0,
        successes=0,
        evaluated=1,
        structural_gain=None,
        raw_p=None,
        product_rank=None,
        product_group_size=None,
        product_holm=None,
        product_group_id=None,
    )

    with pytest.raises(HoldoutReadError, match="holdout draw"):
        ticket_family_audit.load_database_evidence(
            [summary], database=backfill_db, draw_database=draw_db
        )


def test_independent_prize_recount_holdout_read_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    from tools import msa_independent_prize_recount as recount

    from lottolab.application.holdout.promotion import reserved_draw_ids

    holdout, _deferred = reserved_draw_ids("BIG_LOTTO")
    draw_number = min(holdout)

    def loose_bound(_lottery: str, _mode: recount.DrawReadMode) -> int:
        return draw_number

    monkeypatch.setattr(recount, "draw_upper_bound", loose_bound)
    with sqlite3.connect(":memory:") as connection:
        connection.row_factory = sqlite3.Row
        connection.executescript(
            """
            CREATE TABLE replay_backfill_cells (
                cell_identity, target_draw_id, target_draw_date, execution_status,
                payload_json, lottery_type, strategy_id, strategy_version,
                execution_version, dataset_identity);
            CREATE TABLE replay_backfill_run_cells (run_id, cell_identity);
            CREATE TABLE replay_backfill_targets (
                run_id, lottery_type, target_draw_id, target_draw_date,
                actual_main_numbers_json, actual_special_numbers_json, source_identity);
            CREATE TABLE draws (
                lottery_type, draw_number, draw_date, main_numbers_json,
                special_numbers_json);
            """
        )
        connection.execute(
            "INSERT INTO draws VALUES ('BIG_LOTTO', ?, '', '[]', '[]')", (str(draw_number),)
        )
        row = dict.fromkeys(
            (
                "run_id",
                "strategy_id",
                "strategy_version",
                "execution_version",
                "dataset_identity",
            ),
            "x",
        )
        with pytest.raises(HoldoutReadError):
            recount._read_evidence(  # pyright: ignore[reportPrivateUsage]
                connection,
                connection,
                {**row, "lottery": "BIG_LOTTO", "evaluation_ids": [str(draw_number)]},
                draw_number,
            )
