"""Unit tests for read-only HOLD_DETAIL warmup vs failure diagnostics."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from tools.msa_merge_preflight import (
    ACCEPT_ACTIVATED_HOLDS_FLAG,
    ActivatedHold,
    HeldVersionDiagnostic,
    SourcePreflightHooks,
    format_held_version_diagnostics,
    inspect_held_version_completeness,
    run_source_preflight,
)

from lottolab.infrastructure.persistence.replay_backfill_store import (
    SCHEMA_CHECKSUM,
    SCHEMA_SQL,
    SCHEMA_VERSION,
)

pytestmark = pytest.mark.synthetic

HOLD: ActivatedHold = ("BIG_LOTTO", "strat_a", "v1", "exec-2")
OTHER_HOLD: ActivatedHold = ("BIG_LOTTO", "strat_b", "v1", "exec-3")


def _create_stage_db(path: Path | str) -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    connection.executescript(SCHEMA_SQL)
    connection.execute(
        "INSERT INTO replay_backfill_schema(version, checksum) VALUES(?, ?)",
        (SCHEMA_VERSION, SCHEMA_CHECKSUM),
    )
    connection.commit()
    return connection


def _insert_cells(
    connection: sqlite3.Connection,
    hold: ActivatedHold,
    rows: Sequence[tuple[str, str]],
) -> None:
    lottery_type, strategy_id, strategy_version, execution_version = hold
    for index, (target_draw_id, status) in enumerate(rows):
        cell_identity = f"{'|'.join(hold)}|{target_draw_id}|{index}"
        payload = json.dumps({"source_history_provenance_status": "VERIFIED"})
        connection.execute(
            """
            INSERT INTO replay_backfill_cells(
                cell_identity,
                lottery_type,
                strategy_id,
                strategy_version,
                execution_version,
                dataset_identity,
                target_draw_id,
                target_draw_date,
                execution_status,
                result_identity,
                payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cell_identity,
                lottery_type,
                strategy_id,
                strategy_version,
                execution_version,
                "dataset:synthetic",
                target_draw_id,
                "2025-01-01",
                status,
                f"result:{cell_identity}",
                payload,
            ),
        )
    connection.commit()


def test_leading_warmup_only_one_cell() -> None:
    connection = _create_stage_db(":memory:")
    try:
        # Insert out of numeric order (10 before 2) to prove numeric sorting is used.
        _insert_cells(
            connection,
            HOLD,
            [
                ("10", "COMPLETE"),
                ("1", "NOT_ELIGIBLE"),
                ("2", "COMPLETE"),
            ],
        )
        diag = inspect_held_version_completeness(connection, HOLD)
    finally:
        connection.close()

    assert diag == HeldVersionDiagnostic(
        hold=HOLD,
        total_cells=3,
        complete_cells=2,
        leading_not_eligible=1,
        nonleading_not_eligible=0,
        failed_cells=0,
        other_status_cells=0,
        classification="LEADING_WARMUP_ONLY",
    )


def test_leading_warmup_only_300_cells_with_numeric_sort() -> None:
    connection = _create_stage_db(":memory:")
    try:
        rows = [(str(i), "NOT_ELIGIBLE") for i in range(1, 301)] + [
            (str(i), "COMPLETE") for i in range(301, 306)
        ]
        # Reverse insertion order so lexicographic sort would break leading detection.
        _insert_cells(connection, HOLD, list(reversed(rows)))
        diag = inspect_held_version_completeness(connection, HOLD)
    finally:
        connection.close()

    assert diag == HeldVersionDiagnostic(
        hold=HOLD,
        total_cells=305,
        complete_cells=5,
        leading_not_eligible=300,
        nonleading_not_eligible=0,
        failed_cells=0,
        other_status_cells=0,
        classification="LEADING_WARMUP_ONLY",
    )


def test_all_complete() -> None:
    connection = _create_stage_db(":memory:")
    try:
        _insert_cells(connection, HOLD, [("101", "COMPLETE"), ("102", "COMPLETE")])
        diag = inspect_held_version_completeness(connection, HOLD)
    finally:
        connection.close()

    assert diag == HeldVersionDiagnostic(
        hold=HOLD,
        total_cells=2,
        complete_cells=2,
        leading_not_eligible=0,
        nonleading_not_eligible=0,
        failed_cells=0,
        other_status_cells=0,
        classification="ALL_COMPLETE",
    )


def test_has_failed_cells_and_mixed_with_warmup() -> None:
    connection = _create_stage_db(":memory:")
    try:
        _insert_cells(
            connection,
            HOLD,
            [
                ("1", "NOT_ELIGIBLE"),
                ("2", "COMPLETE"),
                ("3", "FAILED"),
                ("4", "NOT_ELIGIBLE"),
                ("5", "MISSING"),
            ],
        )
        diag = inspect_held_version_completeness(connection, HOLD)
    finally:
        connection.close()

    assert diag == HeldVersionDiagnostic(
        hold=HOLD,
        total_cells=5,
        complete_cells=1,
        leading_not_eligible=1,
        nonleading_not_eligible=1,
        failed_cells=1,
        other_status_cells=1,
        classification="HAS_FAILED_CELLS",
    )


def test_has_nonleading_not_eligible_gap_and_trailing() -> None:
    connection = _create_stage_db(":memory:")
    try:
        _insert_cells(
            connection,
            HOLD,
            [
                ("1", "NOT_ELIGIBLE"),
                ("2", "COMPLETE"),
                ("3", "NOT_ELIGIBLE"),
                ("10", "COMPLETE"),
                ("11", "NOT_ELIGIBLE"),
            ],
        )
        diag = inspect_held_version_completeness(connection, HOLD)
    finally:
        connection.close()

    assert diag == HeldVersionDiagnostic(
        hold=HOLD,
        total_cells=5,
        complete_cells=2,
        leading_not_eligible=1,
        nonleading_not_eligible=2,
        failed_cells=0,
        other_status_cells=0,
        classification="HAS_NONLEADING_NOT_ELIGIBLE",
    )


@pytest.mark.parametrize(
    ("rows", "expected_leading", "expected_other"),
    [
        ([], 0, 0),
        ([("1", "NOT_ELIGIBLE"), ("2", "NOT_ELIGIBLE")], 2, 0),
        ([("1", "MISSING")], 0, 1),
    ],
)
def test_no_complete_cells(
    rows: list[tuple[str, str]], expected_leading: int, expected_other: int
) -> None:
    connection = _create_stage_db(":memory:")
    try:
        _insert_cells(connection, HOLD, rows)
        diag = inspect_held_version_completeness(connection, HOLD)
    finally:
        connection.close()

    assert diag == HeldVersionDiagnostic(
        hold=HOLD,
        total_cells=len(rows),
        complete_cells=0,
        leading_not_eligible=expected_leading,
        nonleading_not_eligible=0,
        failed_cells=0,
        other_status_cells=expected_other,
        classification="NO_COMPLETE_CELLS",
    )


def test_other_incomplete() -> None:
    connection = _create_stage_db(":memory:")
    try:
        _insert_cells(
            connection,
            HOLD,
            [
                ("1", "NOT_ELIGIBLE"),
                ("2", "COMPLETE"),
                ("3", "PARTIAL"),
            ],
        )
        diag = inspect_held_version_completeness(connection, HOLD)
    finally:
        connection.close()

    assert diag == HeldVersionDiagnostic(
        hold=HOLD,
        total_cells=3,
        complete_cells=1,
        leading_not_eligible=1,
        nonleading_not_eligible=0,
        failed_cells=0,
        other_status_cells=1,
        classification="OTHER_INCOMPLETE",
    )


@pytest.mark.parametrize(
    "bad_draw_id",
    ["0", "000", "-1", "+1", "114A", " 10", "١٢٣", "²", ""],
)
def test_non_numeric_target_id_does_not_guess_order(bad_draw_id: str) -> None:
    connection = _create_stage_db(":memory:")
    try:
        _insert_cells(
            connection,
            HOLD,
            [
                ("1", "NOT_ELIGIBLE"),
                (bad_draw_id, "COMPLETE"),
                ("3", "FAILED"),
                ("4", "MISSING"),
            ],
        )
        diag = inspect_held_version_completeness(connection, HOLD)
    finally:
        connection.close()

    assert diag == HeldVersionDiagnostic(
        hold=HOLD,
        total_cells=4,
        complete_cells=1,
        leading_not_eligible=0,
        nonleading_not_eligible=1,
        failed_cells=1,
        other_status_cells=1,
        classification="NON_NUMERIC_TARGET_ID",
    )


def test_inspect_filters_exact_four_tuple() -> None:
    connection = _create_stage_db(":memory:")
    try:
        _insert_cells(connection, HOLD, [("1", "NOT_ELIGIBLE"), ("2", "COMPLETE")])
        _insert_cells(connection, ("DAILY_539", *HOLD[1:]), [("1", "FAILED")])
        _insert_cells(connection, (HOLD[0], "other", HOLD[2], HOLD[3]), [("1", "FAILED")])
        _insert_cells(connection, (HOLD[0], HOLD[1], "v2", HOLD[3]), [("1", "FAILED")])
        _insert_cells(connection, (HOLD[0], HOLD[1], HOLD[2], "exec-9"), [("1", "FAILED")])
        diag = inspect_held_version_completeness(connection, HOLD)
    finally:
        connection.close()

    assert diag.classification == "LEADING_WARMUP_ONLY"
    assert diag.total_cells == 2
    assert diag.failed_cells == 0


def test_format_held_version_diagnostics_is_deterministic() -> None:
    lines = format_held_version_diagnostics(
        [
            HeldVersionDiagnostic(
                hold=HOLD,
                total_cells=5,
                complete_cells=2,
                leading_not_eligible=3,
                nonleading_not_eligible=0,
                failed_cells=0,
                other_status_cells=0,
                classification="LEADING_WARMUP_ONLY",
            ),
            HeldVersionDiagnostic(
                hold=OTHER_HOLD,
                total_cells=2,
                complete_cells=1,
                leading_not_eligible=0,
                nonleading_not_eligible=0,
                failed_cells=1,
                other_status_cells=0,
                classification="HAS_FAILED_CELLS",
            ),
        ]
    )
    assert lines == [
        "HOLD_DETAIL BIG_LOTTO|strat_a|v1|exec-2 classification=LEADING_WARMUP_ONLY "
        "total=5 complete=2 leading_warmup=3 nonleading_not_eligible=0 failed=0 other=0",
        "HOLD_DETAIL BIG_LOTTO|strat_b|v1|exec-3 classification=HAS_FAILED_CELLS "
        "total=2 complete=1 leading_warmup=0 nonleading_not_eligible=0 failed=1 other=0",
    ]


class _RegistryOk:
    @property
    def status(self) -> str:
        return "OK"


class _TrackingConnection:
    def __init__(self, inner: sqlite3.Connection) -> None:
        self._inner = inner
        self.begin_count = 0

    def execute(self, sql: str, parameters: Sequence[Any] = ()) -> sqlite3.Cursor:
        if sql.strip().upper() == "BEGIN":
            self.begin_count += 1
        return self._inner.execute(sql, parameters)

    def close(self) -> None:
        self._inner.close()


def _make_preflight_world(
    tmp_path: Path,
    *,
    holds: tuple[ActivatedHold, ...],
    accept_activated_holds: bool = False,
    schema_fails: bool = False,
    fail_diagnostic_readonly: bool = False,
) -> tuple[Path, SourcePreflightHooks, list[_TrackingConnection]]:
    root = tmp_path / "root"
    root.mkdir()
    target = tmp_path / "target.sqlite3"
    target.write_bytes(b"target")
    source = tmp_path / "stage.sqlite3"
    connection = _create_stage_db(source)
    _insert_cells(connection, HOLD, [("1", "NOT_ELIGIBLE"), ("2", "COMPLETE")])
    _insert_cells(connection, OTHER_HOLD, [("1", "FAILED"), ("2", "COMPLETE")])
    connection.close()

    manifest = {
        "manifest_version": 1,
        "db_path": str(source),
        "store_commit": "a" * 40,
    }
    (tmp_path / "MERGE_PENDING.json").write_text(json.dumps(manifest), encoding="utf-8")

    opened: list[_TrackingConnection] = []

    def readonly(path: Path) -> Any:
        # Fourth readonly call happens only for diagnostics when schema_ok and holds are truthy.
        if fail_diagnostic_readonly and len(opened) >= 3:
            raise RuntimeError("diagnostic open failed\nsecond line")
        raw = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
        tracked = _TrackingConnection(raw)
        opened.append(tracked)
        return tracked

    def verify_schema(_conn: sqlite3.Connection) -> None:
        if schema_fails:
            raise ValueError("bad schema")

    def verify_registry(_root: Path) -> _RegistryOk:
        return _RegistryOk()

    def validate_manifest(
        _conn: sqlite3.Connection, _manifest: dict[str, Any], *, db_sha256: str
    ) -> None:
        return None

    hooks = SourcePreflightHooks(
        canonical_root=lambda: root,
        verify_registry=verify_registry,
        registered_target=lambda: target,
        require_write_ready=lambda _path: None,
        resolve_source=lambda path: path,
        validate_database_path=lambda path: path,
        source_database_hash=lambda _path: "b" * 64,
        sha256_file=lambda _path: "c" * 64,
        readonly=readonly,
        verify_stage_schema=verify_schema,
        validate_manifest=validate_manifest,
        verify_store_commit=lambda _commit: None,
        check_target=lambda _target, _source: "0 overlapping cell keys",
        manifest_version=1,
        activated_holds=lambda _target, _source: holds,
        accept_activated_holds=accept_activated_holds,
    )
    return source, hooks, opened


def test_run_source_preflight_blocks_without_flag_and_prints_hold_detail(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source, hooks, opened = _make_preflight_world(
        tmp_path, holds=(HOLD, OTHER_HOLD), accept_activated_holds=False
    )

    rc = run_source_preflight(source, hooks)
    lines = capsys.readouterr().out.splitlines()

    assert rc == 1
    # Existing WOULD_HOLD prefix filter must stay untouched.
    assert [line for line in lines if line.startswith("WOULD_HOLD")] == [
        "WOULD_HOLD BIG_LOTTO|strat_a|v1|exec-2",
        "WOULD_HOLD BIG_LOTTO|strat_b|v1|exec-3",
        "WOULD_HOLD total: 2 cohorts, 2 execution versions",
    ]
    assert [line for line in lines if line.startswith("HOLD_DETAIL")] == [
        "HOLD_DETAIL BIG_LOTTO|strat_a|v1|exec-2 classification=LEADING_WARMUP_ONLY "
        "total=2 complete=1 leading_warmup=1 nonleading_not_eligible=0 failed=0 other=0",
        "HOLD_DETAIL BIG_LOTTO|strat_b|v1|exec-3 classification=HAS_FAILED_CELLS "
        "total=2 complete=1 leading_warmup=0 nonleading_not_eligible=0 failed=1 other=0",
    ]
    # Ordering: HOLD_DETAIL lines appear immediately after WOULD_HOLD total.
    total_index = lines.index("WOULD_HOLD total: 2 cohorts, 2 execution versions")
    assert lines[total_index + 1].startswith("HOLD_DETAIL BIG_LOTTO|strat_a|v1|exec-2 ")
    assert lines[total_index + 2].startswith("HOLD_DETAIL BIG_LOTTO|strat_b|v1|exec-3 ")
    # Single readonly connection with a single BEGIN for all holds combined.
    # Calls: schema, manifest contents, cell provenance, hold diagnostics.
    assert len(opened) == 4
    assert opened[3].begin_count == 1
    assert "Preflight: blocked" in lines


def test_run_source_preflight_passes_with_flag_and_keeps_hold_detail(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source, hooks, opened = _make_preflight_world(
        tmp_path, holds=(HOLD,), accept_activated_holds=True
    )

    rc = run_source_preflight(source, hooks)
    lines = capsys.readouterr().out.splitlines()

    assert rc == 0
    assert (
        "PASS activated cohort holds: 1 cohorts with lineage decisions would be held from the "
        f"official ranking; accepted with {ACCEPT_ACTIVATED_HOLDS_FLAG}"
    ) in lines
    assert [line for line in lines if line.startswith("HOLD_DETAIL")] == [
        "HOLD_DETAIL BIG_LOTTO|strat_a|v1|exec-2 classification=LEADING_WARMUP_ONLY "
        "total=2 complete=1 leading_warmup=1 nonleading_not_eligible=0 failed=0 other=0",
    ]
    assert len(opened) == 4
    assert opened[3].begin_count == 1
    assert ACCEPT_ACTIVATED_HOLDS_FLAG in lines[-1]


def test_run_source_preflight_without_holds_emits_no_hold_detail(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source, hooks, opened = _make_preflight_world(tmp_path, holds=())

    rc = run_source_preflight(source, hooks)
    lines = capsys.readouterr().out.splitlines()

    assert rc == 0
    assert not any("WOULD_HOLD" in line for line in lines)
    assert not any("HOLD_DETAIL" in line for line in lines)
    assert not any("activated cohort holds" in line for line in lines)
    # Calls: schema, manifest contents, cell provenance (no diagnostic call).
    assert len(opened) == 3
    assert [line.split(":", 1)[0].split(" ", 1)[1] for line in lines[:8]] == [
        "registry",
        "manifest",
        "schema",
        "manifest contents",
        "store commit",
        "cell provenance",
        "six-column key overlap",
        "space",
    ]
    assert [line.split(":", 1)[0] for line in lines[8:]] == [
        "Preflight",
        "Verified stage path",
        "Verified stage SHA-256",
        "Verified stage cells",
        "Acceptance",
        "Owner command (interactive; review it and type y yourself to confirm)",
    ]


def test_run_source_preflight_skips_diagnostics_when_schema_failed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source, hooks, opened = _make_preflight_world(
        tmp_path, holds=(HOLD,), accept_activated_holds=True, schema_fails=True
    )

    rc = run_source_preflight(source, hooks)
    lines = capsys.readouterr().out.splitlines()

    assert rc == 1
    assert any(line.startswith("FAIL schema:") for line in lines)
    assert any(line.startswith("PASS activated cohort holds:") for line in lines)
    assert not any(line.startswith("HOLD_DETAIL") for line in lines)
    # Calls: schema, cell provenance (manifest contents skipped, diagnostics skipped).
    assert len(opened) == 2


def test_run_source_preflight_diagnostic_error_preserves_check_outcome(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source, hooks, _ = _make_preflight_world(
        tmp_path,
        holds=(HOLD,),
        accept_activated_holds=True,
        fail_diagnostic_readonly=True,
    )

    rc = run_source_preflight(source, hooks)
    lines = capsys.readouterr().out.splitlines()

    assert rc == 0
    assert any(line.startswith("PASS activated cohort holds:") for line in lines)
    assert "HOLD_DETAIL unavailable: diagnostic open failed second line" in lines
    assert "Preflight: ready" in lines
