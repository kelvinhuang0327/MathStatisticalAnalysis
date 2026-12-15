"""Synthetic SQLite contract tests for the B152E outcome-free evidence producer."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import hashlib
import json
import sqlite3
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from tools import msa_biglotto_selection_batches as batches
from tools import msa_biglotto_selection_evidence as evidence

from lottolab.application.holdout.promotion import DrawReadMode
from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.biglotto_causal_weighted_subset_odds import WEIGHTED_SUBSET_IDS

_EXECUTION = batches.execution_source_identity()

DRAW_ROWS = [
    ("99000099", "2010-12-31"),
    ("100000001", "2011-01-02"),
]
_SECRET = "NEVER_EMIT_DRAW_OR_TICKET_SECRET_4821"


def sha_text(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def ids_sha(rows: list[tuple[str, str]]) -> str:
    return hashlib.sha256("".join(f"{row[0]}\n" for row in rows).encode()).hexdigest()


def create_draw_db(path: Path, rows: list[tuple[str, str]] = DRAW_ROWS) -> str:
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE draws (lottery_type TEXT, draw_number TEXT, draw_date TEXT, "
            "main_numbers_json TEXT, special_numbers_json TEXT)"
        )
        connection.executemany(
            "INSERT INTO draws VALUES ('BIG_LOTTO',?,?,?,?)",
            [(number, day, json.dumps([_SECRET]), json.dumps([_SECRET])) for number, day in rows],
        )
    return evidence._sha256(path)


def create_replay_db(
    path: Path,
    *,
    run_id: str = "run-a",
    strategy_id: str = "research_biglotto__synthetic",
    dataset_identity: str = "dataset-a",
    execution_version: str = _EXECUTION,
    statuses: tuple[str, ...] = ("COMPLETE", "FAILED"),
    target_rows: list[tuple[str, str]] = DRAW_ROWS,
    dataset_source_hash: str | None = None,
) -> str:
    source_hash = dataset_source_hash or sha_text(f"source:{dataset_identity}")
    with sqlite3.connect(path) as connection:
        connection.executescript(
            "CREATE TABLE replay_backfill_runs (run_id TEXT PRIMARY KEY, expected_cells INTEGER);"
            "CREATE TABLE replay_backfill_run_cells (run_id TEXT, cell_identity TEXT);"
            "CREATE TABLE replay_backfill_cells (cell_identity TEXT, lottery_type TEXT, "
            "strategy_id TEXT, strategy_version TEXT, execution_version TEXT, "
            "dataset_identity TEXT, target_draw_id TEXT, execution_status TEXT, payload_json TEXT);"
            "CREATE TABLE replay_backfill_sources (run_id TEXT, source_identity TEXT, "
            "source_hash TEXT, artifact_only INTEGER);"
        )
        connection.execute(
            "INSERT INTO replay_backfill_runs VALUES (?,?)", (run_id, len(target_rows))
        )
        connection.execute(
            "INSERT INTO replay_backfill_sources VALUES (?,?,?,0)",
            (run_id, dataset_identity, source_hash),
        )
        for index, ((target_id, _), status) in enumerate(zip(target_rows, statuses, strict=True)):
            cell_id = f"cell-{index}"
            connection.execute(
                "INSERT INTO replay_backfill_cells VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    cell_id,
                    "BIG_LOTTO",
                    strategy_id,
                    "v1",
                    execution_version,
                    dataset_identity,
                    target_id,
                    status,
                    json.dumps({"ticket": _SECRET, "outcome": _SECRET}),
                ),
            )
            connection.execute(
                "INSERT INTO replay_backfill_run_cells VALUES (?,?)", (run_id, cell_id)
            )
    return evidence._sha256(path)


def run_spec(
    *,
    run_id: str = "run-a",
    strategy_id: str = "research_biglotto__synthetic",
    dataset_identity: str = "dataset-a",
    execution_version: str = _EXECUTION,
    target_rows: list[tuple[str, str]] = DRAW_ROWS,
) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "run_expected_cells": len(target_rows),
        "target_draw_ids": [row[0] for row in target_rows],
        "strategies": [
            {
                "strategy_id": strategy_id,
                "strategy_version": "v1",
                "execution_version": execution_version,
                "dataset_identity": dataset_identity,
            }
        ],
        "run_state": "COMPLETE",
        "run_state_evidence_sha256": sha_text(f"state:{run_id}"),
    }


def replay_source(
    path: Path,
    source_hash: str,
    *,
    run: dict[str, Any] | None = None,
    dataset_identity: str = "dataset-a",
    run_id: str = "run-a",
    dataset_hash: str | None = None,
    coverage_complete: bool = True,
) -> dict[str, Any]:
    return {
        "database": {"path": str(path), "sha256": source_hash},
        "coverage_complete": coverage_complete,
        "coverage_evidence_sha256": sha_text(f"coverage:{path.name}"),
        "runs": [run or run_spec(run_id=run_id, dataset_identity=dataset_identity)],
        "dataset_identity_proofs": [
            {
                "run_id": run_id,
                "dataset_identity": dataset_identity,
                "source_hash": dataset_hash or sha_text(f"source:{dataset_identity}"),
            }
        ],
    }


def make_manifest(
    tmp_path: Path,
    *,
    draw_rows: list[tuple[str, str]] = DRAW_ROWS,
    sources: list[dict[str, Any]] | None = None,
    replay_sources_complete: bool = True,
    source_hash: str | None = None,
    latest: int = 2,
) -> tuple[dict[str, Any], Path, Path, list[Path]]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    draw_db = tmp_path / "selection.sqlite3"
    draw_hash = create_draw_db(draw_db, draw_rows)
    replay_paths: list[Path] = []
    if sources is None:
        replay_db = tmp_path / "replay.sqlite3"
        replay_hash = create_replay_db(replay_db, target_rows=draw_rows)
        replay_paths.append(replay_db)
        sources = [replay_source(replay_db, replay_hash, run=run_spec(target_rows=draw_rows))]
    manifest_path = tmp_path / "manifest.json"
    manifest: dict[str, Any] = {
        "schema_version": 1,
        "selection_index": {
            "database": {"path": str(draw_db), "sha256": source_hash or draw_hash},
            "start_date": min(row[1] for row in draw_rows),
            "end_date": max(row[1] for row in draw_rows),
            "expected_count": len(draw_rows),
            "expected_draw_ids_sha256": ids_sha(draw_rows),
            "index_complete": True,
            "completeness_evidence_sha256": sha_text("complete-index-attestation"),
        },
        "replay_sources": sources,
        "replay_sources_complete": replay_sources_complete,
        "replay_sources_completeness_evidence_sha256": sha_text("all-source-set-attestation"),
        "planning": {
            "latest": latest,
            "datasets": {
                "ordinary": {
                    "dataset_identity": "dataset-a",
                    "proof_run_id": "run-a",
                    "source_index": 0,
                },
                "cohort": None,
            },
            "cohort_ids": None,
        },
    }
    return manifest, manifest_path, draw_db, replay_paths


def emit(manifest: dict[str, Any], manifest_path: Path, selection_end: int = 999_999_999):
    return evidence.build_evidence(manifest, manifest_path, selection_end=selection_end)


def test_emits_exact_batches_payload_and_real_plan_accepts_roc_year_boundary(
    tmp_path: Path,
) -> None:
    manifest, manifest_path, draw_db, replay_paths = make_manifest(tmp_path)
    draw_hash_before = evidence._sha256(draw_db)
    replay_hash_before = evidence._sha256(replay_paths[0])
    payload, diagnostics = emit(manifest, manifest_path)

    assert set(payload) == {
        "draws",
        "latest",
        "index_complete",
        "execution_version",
        "datasets",
        "completed",
        "in_flight",
        "failed",
        "evidence_complete",
    }
    assert payload["draws"] == [
        {"draw_number": "99000099", "draw_date": "2010-12-31"},
        {"draw_number": "100000001", "draw_date": "2011-01-02"},
    ]
    assert payload["index_complete"] is True
    assert payload["evidence_complete"] is True
    assert payload["datasets"] == {"ordinary": "dataset-a", "cohort": None}
    assert len(payload["completed"]) == 1
    assert len(payload["failed"]) == 1
    assert diagnostics["selection_index"]["observed_count"] == 2
    assert diagnostics["outcome_or_ticket_fields_emitted"] is False
    encoded = json.dumps([payload, diagnostics], sort_keys=True)
    assert _SECRET not in encoded
    binding = SimpleNamespace(
        strategy=SimpleNamespace(
            strategy_id="research_biglotto__synthetic", strategy_version="v1", min_history=0
        )
    )
    first_plan = batches.plan(
        payload, (binding,), {"research_biglotto__synthetic": {}}, 999_999_999
    )
    second_payload, second_diagnostics = emit(deepcopy(manifest), manifest_path)
    second_plan = batches.plan(
        second_payload, (binding,), {"research_biglotto__synthetic": {}}, 999_999_999
    )
    assert first_plan == second_plan
    assert diagnostics == second_diagnostics
    assert first_plan["results"][0]["cells"][0]["draw_number"] == "99000099"
    assert evidence._sha256(draw_db) == draw_hash_before
    assert evidence._sha256(replay_paths[0]) == replay_hash_before


def test_same_six_key_from_multiple_sources_deduplicates(tmp_path: Path) -> None:
    first = tmp_path / "first.sqlite3"
    second = tmp_path / "second.sqlite3"
    first_hash = create_replay_db(first)
    second_hash = create_replay_db(second)
    manifest, manifest_path, _, _ = make_manifest(
        tmp_path,
        sources=[replay_source(first, first_hash), replay_source(second, second_hash)],
    )
    payload, diagnostics = emit(manifest, manifest_path)
    assert len(payload["completed"]) == 1
    assert len(payload["failed"]) == 1
    assert payload["evidence_complete"] is True
    assert diagnostics["cross_source_same_six_key_duplicate_count"] == 2


def test_same_six_key_cross_status_becomes_unknown_not_pending(tmp_path: Path) -> None:
    first = tmp_path / "first.sqlite3"
    second = tmp_path / "second.sqlite3"
    first_hash = create_replay_db(first)
    second_hash = create_replay_db(second, statuses=("FAILED", "COMPLETE"))
    manifest, manifest_path, _, _ = make_manifest(
        tmp_path,
        sources=[replay_source(first, first_hash), replay_source(second, second_hash)],
    )
    payload, diagnostics = emit(manifest, manifest_path)
    assert payload["completed"] == []
    assert payload["failed"] == []
    assert payload["evidence_complete"] is False
    assert diagnostics["cross_source_same_six_key_cross_status_conflict_count"] == 2
    binding = SimpleNamespace(
        strategy=SimpleNamespace(
            strategy_id="research_biglotto__synthetic", strategy_version="v1", min_history=0
        )
    )
    result = batches.plan(payload, (binding,), {"research_biglotto__synthetic": {}}, 999_999_999)
    assert result["scheduled_cells"] == 0
    assert result["cell_counts"]["evidence_insufficient"] == 2


def test_typed_closure_is_unknown_and_never_scheduled(tmp_path: Path) -> None:
    replay_db = tmp_path / "replay.sqlite3"
    replay_hash = create_replay_db(replay_db, statuses=("TYPED_CLOSURE", "COMPLETE"))
    source = replay_source(replay_db, replay_hash)
    manifest, manifest_path, _, _ = make_manifest(tmp_path, sources=[source])
    payload, diagnostics = emit(manifest, manifest_path)
    assert payload["completed"] == [
        {
            "lottery_type": "BIG_LOTTO",
            "strategy_id": "research_biglotto__synthetic",
            "strategy_version": "v1",
            "execution_version": _EXECUTION,
            "dataset_identity": "dataset-a",
            "target_draw_id": "100000001",
        }
    ]
    assert payload["evidence_complete"] is False
    assert diagnostics["replay_sources"][0]["unknown_or_typed_closure_count"] == 1
    binding = SimpleNamespace(
        strategy=SimpleNamespace(
            strategy_id="research_biglotto__synthetic", strategy_version="v1", min_history=0
        )
    )
    result = batches.plan(payload, (binding,), {"research_biglotto__synthetic": {}}, 999_999_999)
    assert result["scheduled_cells"] == 0
    assert result["cell_counts"]["evidence_insufficient"] == 1


def test_unsupported_status_is_unknown_and_never_scheduled(tmp_path: Path) -> None:
    replay_db = tmp_path / "replay.sqlite3"
    replay_hash = create_replay_db(replay_db, statuses=("UNRECOGNIZED_STATUS", "COMPLETE"))
    manifest, manifest_path, _, _ = make_manifest(
        tmp_path, sources=[replay_source(replay_db, replay_hash)]
    )
    payload, diagnostics = emit(manifest, manifest_path)
    assert payload["evidence_complete"] is False
    assert len(payload["completed"]) == 1
    assert "unknown_cell_status" in diagnostics["replay_sources"][0]["issues"]
    binding = SimpleNamespace(
        strategy=SimpleNamespace(
            strategy_id="research_biglotto__synthetic", strategy_version="v1", min_history=0
        )
    )
    result = batches.plan(payload, (binding,), {"research_biglotto__synthetic": {}}, 999_999_999)
    assert result["scheduled_cells"] == 0
    assert result["cell_counts"]["evidence_insufficient"] == 1


def test_logical_identity_with_different_execution_or_dataset_is_not_collapsed(
    tmp_path: Path,
) -> None:
    first = tmp_path / "first.sqlite3"
    second = tmp_path / "second.sqlite3"
    first_hash = create_replay_db(first)
    second_hash = create_replay_db(
        second,
        run_id="run-b",
        dataset_identity="dataset-b",
        execution_version="execution-b",
    )
    second_run = run_spec(
        run_id="run-b", dataset_identity="dataset-b", execution_version="execution-b"
    )
    second_source = replay_source(
        second, second_hash, run=second_run, run_id="run-b", dataset_identity="dataset-b"
    )
    manifest, manifest_path, _, _ = make_manifest(
        tmp_path,
        sources=[replay_source(first, first_hash), second_source],
    )
    payload, _ = emit(manifest, manifest_path)
    assert len(payload["completed"]) == 2
    assert len(payload["failed"]) == 2
    binding = SimpleNamespace(
        strategy=SimpleNamespace(
            strategy_id="research_biglotto__synthetic", strategy_version="v1", min_history=0
        )
    )
    result = batches.plan(payload, (binding,), {"research_biglotto__synthetic": {}}, 999_999_999)
    assert result["cell_counts"]["identity_conflict"] == 2


def test_gaps_duplicates_and_upper_bound_fail_closed(tmp_path: Path) -> None:
    gap_rows = [("99000099", "2010-12-30"), ("99000101", "2010-12-31")]
    manifest, manifest_path, _, _ = make_manifest(tmp_path / "gap", draw_rows=gap_rows)
    payload, diagnostics = emit(manifest, manifest_path)
    assert payload["index_complete"] is False
    assert diagnostics["selection_index"]["missing_period_gap_count"] == 1

    duplicate_rows = [("99000099", "2010-12-31"), ("99000100", "2010-12-31")]
    duplicate_manifest, duplicate_path, _, _ = make_manifest(
        tmp_path / "duplicate", draw_rows=duplicate_rows
    )
    duplicate_payload, duplicate_diagnostics = emit(duplicate_manifest, duplicate_path)
    assert duplicate_payload["index_complete"] is False
    assert duplicate_diagnostics["selection_index"]["duplicate_draw_date_count"] == 1

    repeated_ids = [("99000099", "2010-12-30"), ("99000099", "2010-12-31")]
    repeated_manifest, repeated_path, _, _ = make_manifest(
        tmp_path / "repeated-id", draw_rows=repeated_ids
    )
    repeated_manifest["replay_sources"] = []
    repeated_manifest["replay_sources_complete"] = False
    repeated_manifest["planning"]["datasets"] = {"ordinary": None, "cohort": None}
    repeated_payload, repeated_diagnostics = emit(repeated_manifest, repeated_path)
    assert repeated_payload["index_complete"] is False
    assert repeated_diagnostics["selection_index"]["duplicate_draw_id_count"] == 1

    upper_manifest, upper_path, _, _ = make_manifest(tmp_path / "upper")
    upper_payload, upper_diagnostics = emit(upper_manifest, upper_path, selection_end=100_000_000)
    assert upper_payload["index_complete"] is False
    assert upper_diagnostics["selection_index"]["upper_bound_violation_count"] == 1


def test_selection_query_applies_canonical_experiment_cutoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest, manifest_path, _, _ = make_manifest(tmp_path)

    def synthetic_experiment_bound(_lottery: LotteryType, _mode: DrawReadMode) -> int:
        return 100_000_000

    monkeypatch.setattr(
        evidence,
        "draw_upper_bound",
        synthetic_experiment_bound,
    )

    draws, complete, diagnostics = evidence._load_selection(
        manifest["selection_index"], manifest_path.parent, 100_000_000
    )

    assert [row["draw_number"] for row in draws] == ["99000099"]
    assert complete is False
    assert diagnostics["observed_count"] == 1
    assert "selection_count_mismatch" in diagnostics["issues"]
    assert "selection_id_digest_mismatch" in diagnostics["issues"]


@pytest.mark.parametrize("mismatch", ["id_digest", "row_count"])
def test_selection_attestation_mismatch_blocks_scheduling(tmp_path: Path, mismatch: str) -> None:
    manifest, manifest_path, _, _ = make_manifest(tmp_path)
    if mismatch == "id_digest":
        manifest["selection_index"]["expected_draw_ids_sha256"] = sha_text("wrong-period-list")
        expected_issue = "selection_id_digest_mismatch"
    else:
        manifest["selection_index"]["expected_count"] += 1
        expected_issue = "selection_count_mismatch"
    payload, diagnostics = emit(manifest, manifest_path)
    assert payload["index_complete"] is False
    assert expected_issue in diagnostics["selection_index"]["issues"]
    binding = SimpleNamespace(
        strategy=SimpleNamespace(
            strategy_id="research_biglotto__synthetic", strategy_version="v1", min_history=0
        )
    )
    result = batches.plan(payload, (binding,), {"research_biglotto__synthetic": {}}, 999_999_999)
    assert result["scheduled_cells"] == 0
    assert result["cell_counts"]["evidence_insufficient"] == 2


def test_dataset_hash_mismatch_and_unattested_source_set_remain_unknown(tmp_path: Path) -> None:
    replay_db = tmp_path / "replay.sqlite3"
    replay_hash = create_replay_db(replay_db)
    bad_source = replay_source(replay_db, replay_hash, dataset_hash=sha_text("wrong"))
    manifest, manifest_path, _, _ = make_manifest(
        tmp_path, sources=[bad_source], replay_sources_complete=False
    )
    payload, diagnostics = emit(manifest, manifest_path)
    assert payload["evidence_complete"] is False
    assert payload["datasets"]["ordinary"] is None
    assert payload["completed"] == []
    assert "dataset_identity_source_proof_mismatch" in diagnostics["replay_sources"][0]["issues"]


def test_cohort_count_hash_and_order_are_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    ids = ["99000099", "100000001"]
    monkeypatch.setattr(batches, "COHORT_COUNT", 2)
    monkeypatch.setattr(batches, "COHORT_DRAW_IDS_SHA256", evidence._id_digest(ids))
    assert evidence._validated_cohort(ids, ids) == (ids, True, "PASS")
    assert evidence._validated_cohort(list(reversed(ids)), ids)[1:] == (False, "DIGEST_MISMATCH")
    reversed_ids = list(reversed(ids))
    monkeypatch.setattr(batches, "COHORT_DRAW_IDS_SHA256", evidence._id_digest(reversed_ids))
    assert evidence._validated_cohort(reversed_ids, ids)[1:] == (False, "ORDER_MISMATCH")


def test_missing_real_cohort_roster_stays_unknown_and_is_not_scheduled(
    tmp_path: Path,
) -> None:
    manifest, manifest_path, _, _ = make_manifest(tmp_path)
    payload, diagnostics = emit(manifest, manifest_path)
    assert "cohort_ids" not in payload
    assert diagnostics["cohort"]["status"] == "NOT_SUPPLIED"
    assert diagnostics["cohort"]["expected_count"] == batches.COHORT_COUNT
    strategy_id = sorted(WEIGHTED_SUBSET_IDS)[0]
    binding = SimpleNamespace(
        strategy=SimpleNamespace(strategy_id=strategy_id, strategy_version="v1", min_history=0)
    )
    result = batches.plan(payload, (binding,), {strategy_id: {}}, 999_999_999)
    assert result["category_counts"] == {"fixed_cohort": 1}
    assert result["scheduled_cells"] == 0
    assert result["cell_counts"]["evidence_insufficient"] == 2


def test_declared_2187_period_roster_without_source_is_unknown(tmp_path: Path) -> None:
    manifest, manifest_path, _, _ = make_manifest(tmp_path)
    manifest["selection_index"]["expected_count"] = 2_187
    payload, diagnostics = emit(manifest, manifest_path)
    assert payload["index_complete"] is False
    assert diagnostics["selection_index"]["manifest_expected_count"] == 2_187
    assert diagnostics["selection_index"]["observed_count"] == 2
    assert "selection_count_mismatch" in diagnostics["selection_index"]["issues"]
    binding = SimpleNamespace(
        strategy=SimpleNamespace(
            strategy_id="research_biglotto__synthetic", strategy_version="v1", min_history=0
        )
    )
    result = batches.plan(payload, (binding,), {"research_biglotto__synthetic": {}}, 999_999_999)
    assert result["scheduled_cells"] == 0


def test_sqlite_authorizer_forbids_reading_draw_outcomes_payloads_and_tickets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest, manifest_path, _, _ = make_manifest(tmp_path)
    denied_reads: list[tuple[str | None, str | None]] = []
    observed_reads: list[tuple[str | None, str | None]] = []
    original_connect = sqlite3.connect
    forbidden_columns = {
        ("draws", "main_numbers_json"),
        ("draws", "special_numbers_json"),
        ("replay_backfill_runs", "manifest_json"),
        ("replay_backfill_cells", "payload_json"),
    }

    def guarded_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        connection = original_connect(*args, **kwargs)

        def authorize(
            action: int,
            table: str | None,
            column: str | None,
            database: str | None,
            trigger: str | None,
        ) -> int:
            del database, trigger
            if action != sqlite3.SQLITE_READ:
                return sqlite3.SQLITE_OK
            observed_reads.append((table, column))
            forbidden = (table, column) in forbidden_columns or table in {
                "replay_backfill_targets",
                "replay_backfill_tickets",
            }
            if forbidden:
                denied_reads.append((table, column))
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        connection.set_authorizer(authorize)
        return connection

    monkeypatch.setattr(evidence.sqlite3, "connect", guarded_connect)
    payload, _ = emit(manifest, manifest_path)
    assert payload["index_complete"] is True
    assert denied_reads == []
    assert ("draws", "draw_number") in observed_reads
    assert ("draws", "draw_date") in observed_reads
    assert ("replay_backfill_cells", "target_draw_id") in observed_reads


@pytest.mark.parametrize("sidecar_suffix", ["-wal", "-journal"])
def test_sqlite_sidecar_blocks_snapshot(tmp_path: Path, sidecar_suffix: str) -> None:
    manifest, manifest_path, draw_db, _ = make_manifest(tmp_path)
    Path(f"{draw_db}{sidecar_suffix}").write_bytes(b"synthetic-sidecar")
    with pytest.raises(evidence.EvidenceError, match="sidecars"):
        emit(manifest, manifest_path)


def test_sqlite_wal_journal_mode_blocks_snapshot(tmp_path: Path) -> None:
    manifest, manifest_path, draw_db, _ = make_manifest(tmp_path)
    connection = sqlite3.connect(draw_db)
    assert connection.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    connection.close()
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(f"{draw_db}{suffix}")
        if sidecar.exists():
            sidecar.unlink()
    manifest["selection_index"]["database"]["sha256"] = evidence._sha256(draw_db)
    with pytest.raises((evidence.EvidenceError, sqlite3.Error)):
        emit(manifest, manifest_path)


def test_manifest_json_duplicate_keys_are_rejected(tmp_path: Path) -> None:
    path = tmp_path / "duplicate.json"
    path.write_text('{"schema_version":1,"schema_version":1}', encoding="utf-8")
    with pytest.raises(evidence.EvidenceError, match="duplicate JSON key"):
        evidence._read_json(path)


def test_cli_writes_separate_payload_and_diagnostics_and_runs_real_plan(
    tmp_path: Path,
) -> None:
    manifest, manifest_path, draw_db, replay_paths = make_manifest(tmp_path)
    manifest_path.write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
    payload_out = tmp_path / "out" / "payload.json"
    diagnostics_out = tmp_path / "out" / "diagnostics.json"
    source_hashes = [evidence._sha256(draw_db), *(evidence._sha256(path) for path in replay_paths)]
    exit_code = evidence.main(
        [
            "--manifest",
            str(manifest_path),
            "--payload-out",
            str(payload_out),
            "--diagnostics-out",
            str(diagnostics_out),
        ]
    )
    assert exit_code == 0
    payload = json.loads(payload_out.read_text(encoding="utf-8"))
    diagnostics = json.loads(diagnostics_out.read_text(encoding="utf-8"))
    assert set(payload) <= {
        "draws",
        "latest",
        "index_complete",
        "execution_version",
        "datasets",
        "completed",
        "in_flight",
        "failed",
        "evidence_complete",
        "cohort_ids",
    }
    assert diagnostics["batch_planner_acceptance"] == "PASS"
    assert source_hashes == [
        evidence._sha256(draw_db),
        *(evidence._sha256(path) for path in replay_paths),
    ]


def test_cli_refuses_output_that_aliases_source_database(tmp_path: Path) -> None:
    manifest, manifest_path, draw_db, _ = make_manifest(tmp_path)
    manifest_path.write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
    source_hash = evidence._sha256(draw_db)
    with pytest.raises(SystemExit) as exit_info:
        evidence.main(
            [
                "--manifest",
                str(manifest_path),
                "--payload-out",
                str(draw_db),
                "--diagnostics-out",
                str(tmp_path / "diagnostics.json"),
            ]
        )
    assert exit_info.value.code == 2
    assert evidence._sha256(draw_db) == source_hash
