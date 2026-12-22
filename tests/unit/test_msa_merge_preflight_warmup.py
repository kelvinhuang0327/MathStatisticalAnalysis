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
    HeldVersionEvidenceDiagnostic,
    SourcePreflightHooks,
    format_held_version_diagnostics,
    format_held_version_evidence_diagnostics,
    inspect_held_version_completeness,
    inspect_held_version_evidence,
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
    *,
    dataset_identity: str = "dataset:synthetic",
    error_reasons: dict[str, str] | None = None,
    source_provenance_status: str = "VERIFIED",
    payload_json_overrides: dict[str, str] | None = None,
) -> list[str]:
    lottery_type, strategy_id, strategy_version, execution_version = hold
    cell_ids: list[str] = []
    for index, (target_draw_id, status) in enumerate(rows):
        cell_identity = f"{'|'.join(hold)}|{target_draw_id}|{index}"
        payload_value: dict[str, str] = {
            "source_history_provenance_status": source_provenance_status,
        }
        if error_reasons is not None and target_draw_id in error_reasons:
            payload_value["error_reason"] = error_reasons[target_draw_id]
        payload = (
            payload_json_overrides[target_draw_id]
            if payload_json_overrides is not None and target_draw_id in payload_json_overrides
            else json.dumps(payload_value)
        )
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
                dataset_identity,
                target_draw_id,
                "2025-01-01",
                status,
                f"result:{cell_identity}",
                payload,
            ),
        )
        cell_ids.append(cell_identity)
    connection.commit()
    return cell_ids


def _link_run(
    connection: sqlite3.Connection,
    *,
    run_id: str,
    hold: ActivatedHold,
    cell_ids: Sequence[str],
    target_draw_ids: Sequence[str],
    dataset_identity: str = "dataset:synthetic",
) -> None:
    manifest = {
        "run_id": run_id,
        "expected_cells": len(target_draw_ids),
        "lottery_type": hold[0],
        "dataset_identity": dataset_identity,
        "execution_version": hold[3],
        "strategies": [
            {"strategy_id": hold[1], "strategy_version": hold[2]},
        ],
        "targets": [
            {"draw_number": target_draw_id, "draw_date": "2025-01-01"}
            for target_draw_id in target_draw_ids
        ],
    }
    connection.execute(
        "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells) VALUES(?,?,?)",
        (run_id, json.dumps(manifest), len(target_draw_ids)),
    )
    connection.executemany(
        "INSERT INTO replay_backfill_run_cells(run_id,cell_identity) VALUES(?,?)",
        [(run_id, cell_identity) for cell_identity in cell_ids],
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


def test_evidence_does_not_infer_history_from_leading_status_shape() -> None:
    connection = _create_stage_db(":memory:")
    try:
        cell_ids = _insert_cells(connection, HOLD, [("101", "NOT_ELIGIBLE"), ("102", "COMPLETE")])
        _link_run(
            connection,
            run_id="run-full",
            hold=HOLD,
            cell_ids=cell_ids,
            target_draw_ids=["101", "102"],
        )
        status = inspect_held_version_completeness(connection, HOLD)
        evidence = inspect_held_version_evidence(connection, HOLD, status)
    finally:
        connection.close()

    assert status.classification == "LEADING_WARMUP_ONLY"
    assert evidence.same_run_coverage == "SINGLE_RUN_COMPLETE"
    assert evidence.status_reason == "UNKNOWN"
    assert evidence.unknown_reason_cells == 1
    line = format_held_version_evidence_diagnostics([evidence])[0]
    assert line.startswith("HOLD_EVIDENCE BIG_LOTTO|strat_a|v1|exec-2 ")
    assert "runs=run-full" in line
    assert "single_run_coverage=SINGLE_RUN_COMPLETE" in line
    assert "status_reason=UNKNOWN" in line
    assert "101" not in line and "102" not in line


def test_evidence_recognizes_explicit_insufficient_history_reason() -> None:
    connection = _create_stage_db(":memory:")
    try:
        cell_ids = _insert_cells(
            connection,
            HOLD,
            [("101", "NOT_ELIGIBLE"), ("102", "COMPLETE")],
            error_reasons={
                "101": "INSUFFICIENT_CAUSAL_HISTORY_REQUIRED_878_GOT_877",
            },
        )
        _link_run(
            connection,
            run_id="run-history",
            hold=HOLD,
            cell_ids=cell_ids,
            target_draw_ids=["101", "102"],
        )
        status = inspect_held_version_completeness(connection, HOLD)
        evidence = inspect_held_version_evidence(connection, HOLD, status)
    finally:
        connection.close()

    assert status.classification == "LEADING_WARMUP_ONLY"
    assert evidence.status_reason == "INSUFFICIENT_HISTORY"
    assert evidence.reason_cells == 1
    assert evidence.same_run_coverage == "SINGLE_RUN_COMPLETE"


@pytest.mark.parametrize(
    "payload",
    [
        '{"source_history_provenance_status":"UNKNOWN",'
        '"source_history_provenance_status":"VERIFIED",'
        '"error_reason":"InsufficientHistory: required causal history unavailable"}',
        '{"source_history_provenance_status":"VERIFIED",'
        '"error_reason":"not a warmup",'
        '"error_reason":"InsufficientHistory: required causal history unavailable"}',
        '{"source_history_provenance_status":"VERIFIED",'
        '"error_reason":"InsufficientHistory: required causal history unavailable",'
        '"unused":{"key":1,"key":2}}',
    ],
    ids=["duplicate-provenance", "duplicate-reason", "nested-duplicate"],
)
def test_evidence_rejects_ambiguous_or_nonstandard_persisted_payload(payload: str) -> None:
    connection = _create_stage_db(":memory:")
    try:
        cell_ids = _insert_cells(
            connection,
            HOLD,
            [("101", "NOT_ELIGIBLE"), ("102", "COMPLETE")],
            payload_json_overrides={"101": payload},
        )
        _link_run(
            connection,
            run_id="run-ambiguous-history",
            hold=HOLD,
            cell_ids=cell_ids,
            target_draw_ids=["101", "102"],
        )
        status = inspect_held_version_completeness(connection, HOLD)
        evidence = inspect_held_version_evidence(connection, HOLD, status)
    finally:
        connection.close()

    assert status.classification == "LEADING_WARMUP_ONLY"
    assert evidence.status_reason == "UNKNOWN"
    assert evidence.reason_cells == 0
    assert evidence.unknown_reason_cells == 1


def test_evidence_requires_verified_source_provenance_for_reason() -> None:
    connection = _create_stage_db(":memory:")
    try:
        cell_ids = _insert_cells(
            connection,
            HOLD,
            [("101", "NOT_ELIGIBLE"), ("102", "COMPLETE")],
            error_reasons={"101": "INSUFFICIENT_CAUSAL_HISTORY_REQUIRED_878_GOT_877"},
            source_provenance_status="UNVERIFIED",
        )
        _link_run(
            connection,
            run_id="run-unverified-source",
            hold=HOLD,
            cell_ids=cell_ids,
            target_draw_ids=["101", "102"],
        )
        status = inspect_held_version_completeness(connection, HOLD)
        evidence = inspect_held_version_evidence(connection, HOLD, status)
    finally:
        connection.close()

    assert evidence.status_reason == "UNKNOWN"
    assert evidence.reason_cells == 0
    assert evidence.unknown_reason_cells == 1


def test_evidence_distinguishes_same_status_counts_by_dataset_fingerprint() -> None:
    evidence_by_dataset: list[HeldVersionEvidenceDiagnostic] = []
    diagnostics: list[HeldVersionDiagnostic] = []
    for dataset_identity in ("dataset:alpha", "dataset:beta"):
        connection = _create_stage_db(":memory:")
        try:
            cell_ids = _insert_cells(
                connection,
                HOLD,
                [("101", "NOT_ELIGIBLE"), ("102", "COMPLETE")],
                dataset_identity=dataset_identity,
            )
            _link_run(
                connection,
                run_id=f"run-{dataset_identity.rsplit(':', 1)[1]}",
                hold=HOLD,
                cell_ids=cell_ids,
                target_draw_ids=["101", "102"],
                dataset_identity=dataset_identity,
            )
            status = inspect_held_version_completeness(connection, HOLD)
            diagnostics.append(status)
            evidence_by_dataset.append(inspect_held_version_evidence(connection, HOLD, status))
        finally:
            connection.close()

    assert diagnostics[0] == diagnostics[1]
    assert evidence_by_dataset[0].dataset_count == evidence_by_dataset[1].dataset_count == 1
    assert evidence_by_dataset[0].dataset_fingerprint != evidence_by_dataset[1].dataset_fingerprint
    assert all(item.same_run_coverage == "SINGLE_RUN_COMPLETE" for item in evidence_by_dataset)


def test_evidence_flags_cells_split_across_runs() -> None:
    connection = _create_stage_db(":memory:")
    try:
        cell_ids = _insert_cells(connection, HOLD, [("101", "NOT_ELIGIBLE"), ("102", "COMPLETE")])
        _link_run(
            connection,
            run_id="run-a",
            hold=HOLD,
            cell_ids=cell_ids[:1],
            target_draw_ids=["101"],
        )
        _link_run(
            connection,
            run_id="run-b",
            hold=HOLD,
            cell_ids=cell_ids[1:],
            target_draw_ids=["102"],
        )
        status = inspect_held_version_completeness(connection, HOLD)
        evidence = inspect_held_version_evidence(connection, HOLD, status)
    finally:
        connection.close()

    assert evidence.run_ids == ("run-a", "run-b")
    assert evidence.same_run_coverage == "CROSS_RUN"


def test_evidence_flags_missing_run_link_without_losing_status_count() -> None:
    connection = _create_stage_db(":memory:")
    try:
        cell_ids = _insert_cells(connection, HOLD, [("101", "NOT_ELIGIBLE"), ("102", "COMPLETE")])
        _link_run(
            connection,
            run_id="run-partial",
            hold=HOLD,
            cell_ids=cell_ids[:1],
            target_draw_ids=["101", "102"],
        )
        status = inspect_held_version_completeness(connection, HOLD)
        evidence = inspect_held_version_evidence(connection, HOLD, status)
    finally:
        connection.close()

    assert status.total_cells == evidence.cell_count == 2
    assert evidence.missing_run_link_cells == 1
    assert evidence.same_run_coverage == "MISSING_RUN_LINK"


def test_evidence_flags_missing_manifest_target() -> None:
    connection = _create_stage_db(":memory:")
    try:
        cell_ids = _insert_cells(connection, HOLD, [("101", "NOT_ELIGIBLE"), ("102", "COMPLETE")])
        _link_run(
            connection,
            run_id="run-missing-target",
            hold=HOLD,
            cell_ids=cell_ids,
            target_draw_ids=["101", "102", "103"],
        )
        status = inspect_held_version_completeness(connection, HOLD)
        evidence = inspect_held_version_evidence(connection, HOLD, status)
    finally:
        connection.close()

    assert evidence.roster_target_count == 3
    assert evidence.same_run_coverage == "TARGET_ROSTER_MISMATCH"


def test_evidence_flags_multiple_run_links_for_one_cell() -> None:
    connection = _create_stage_db(":memory:")
    try:
        cell_ids = _insert_cells(connection, HOLD, [("101", "COMPLETE")])
        for run_id in ("run-a", "run-b"):
            _link_run(
                connection,
                run_id=run_id,
                hold=HOLD,
                cell_ids=cell_ids,
                target_draw_ids=["101"],
            )
        status = inspect_held_version_completeness(connection, HOLD)
        evidence = inspect_held_version_evidence(connection, HOLD, status)
    finally:
        connection.close()

    assert evidence.multiple_run_link_cells == 1
    assert evidence.same_run_coverage == "MULTIPLE_RUN_LINKS"


def test_evidence_flags_numeric_equivalent_target_ids() -> None:
    connection = _create_stage_db(":memory:")
    try:
        cell_ids = _insert_cells(connection, HOLD, [("1", "NOT_ELIGIBLE"), ("001", "COMPLETE")])
        _link_run(
            connection,
            run_id="run-duplicate-target",
            hold=HOLD,
            cell_ids=cell_ids,
            target_draw_ids=["1"],
        )
        status = inspect_held_version_completeness(connection, HOLD)
        evidence = inspect_held_version_evidence(connection, HOLD, status)
    finally:
        connection.close()

    assert evidence.duplicate_numeric_target_ids == 1
    assert evidence.same_run_coverage == "DUPLICATE_NUMERIC_TARGET_ID"


def test_evidence_reports_failure_status_without_exposing_raw_reason() -> None:
    connection = _create_stage_db(":memory:")
    try:
        cell_ids = _insert_cells(
            connection,
            HOLD,
            [("101", "FAILED"), ("102", "COMPLETE")],
            error_reasons={"101": "FAILED_EXECUTION: RuntimeError: private detail"},
        )
        _link_run(
            connection,
            run_id="run-failure",
            hold=HOLD,
            cell_ids=cell_ids,
            target_draw_ids=["101", "102"],
        )
        status = inspect_held_version_completeness(connection, HOLD)
        evidence = inspect_held_version_evidence(connection, HOLD, status)
        line = format_held_version_evidence_diagnostics([evidence])[0]
    finally:
        connection.close()

    assert status.classification == "HAS_FAILED_CELLS"
    assert evidence.status_reason == "FAILED_STATUS"
    assert evidence.same_run_coverage == "SINGLE_RUN_COMPLETE"
    assert "private detail" not in line and "RuntimeError" not in line


def test_evidence_marks_no_data_and_unsupported_link_schema_unverified() -> None:
    empty = _create_stage_db(":memory:")
    try:
        empty_status = inspect_held_version_completeness(empty, HOLD)
        empty_evidence = inspect_held_version_evidence(empty, HOLD, empty_status)
    finally:
        empty.close()

    unsupported = sqlite3.connect(":memory:")
    try:
        unsupported.execute(
            "CREATE TABLE replay_backfill_cells (cell_identity TEXT, lottery_type TEXT, "
            "strategy_id TEXT, strategy_version TEXT, execution_version TEXT, "
            "dataset_identity TEXT, target_draw_id TEXT, target_draw_date TEXT, "
            "execution_status TEXT, result_identity TEXT, payload_json TEXT)"
        )
        unsupported.execute(
            "INSERT INTO replay_backfill_cells VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                "cell-one",
                *HOLD,
                "dataset:synthetic",
                "101",
                "2025-01-01",
                "NOT_ELIGIBLE",
                "result-one",
                json.dumps({"source_history_provenance_status": "VERIFIED"}),
            ),
        )
        status = inspect_held_version_completeness(unsupported, HOLD)
        evidence = inspect_held_version_evidence(unsupported, HOLD, status)
    finally:
        unsupported.close()

    assert empty_evidence.cell_count == 0
    assert empty_evidence.same_run_coverage == "NO_DATA"
    assert empty_evidence.evidence_state == "UNVERIFIED_NO_DATA"
    assert status.total_cells == evidence.cell_count == 1
    assert evidence.same_run_coverage == "UNVERIFIED"
    assert evidence.evidence_state == "UNSUPPORTED_RUN_LINK_SCHEMA"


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
    evidence_lines = [line for line in lines if line.startswith("HOLD_EVIDENCE")]
    assert len(evidence_lines) == 2
    assert all("runs=NONE" in line for line in evidence_lines)
    assert all("single_run_coverage=MISSING_RUN_LINK" in line for line in evidence_lines)
    assert "status_reason=UNKNOWN" in evidence_lines[0]
    assert "status_reason=FAILED_STATUS" in evidence_lines[1]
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
    assert len([line for line in lines if line.startswith("HOLD_EVIDENCE")]) == 1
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


def test_run_source_preflight_preserves_counts_but_marks_schema_unverified(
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
    evidence_lines = [line for line in lines if line.startswith("HOLD_EVIDENCE")]
    assert len(evidence_lines) == 1
    assert "cells=2" in evidence_lines[0]
    assert "single_run_coverage=UNVERIFIED" in evidence_lines[0]
    assert "evidence=UNVERIFIED_STAGE_SCHEMA" in evidence_lines[0]
    # Calls: schema, cell provenance, then counts-only evidence under unsupported schema.
    assert len(opened) == 3
    assert opened[2].begin_count == 1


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
