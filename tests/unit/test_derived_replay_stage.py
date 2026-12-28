from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from tools import msa_merge

from lottolab.infrastructure.persistence.derived_replay_stage import (
    create_derived_stage_slice,
)
from lottolab.infrastructure.persistence.replay_backfill_store import (
    SCHEMA_CHECKSUM,
    SCHEMA_SQL,
    SCHEMA_VERSION,
)
from lottolab.infrastructure.persistence.replay_stage_manifest import (
    build_stage_merge_manifest,
    validate_stage_merge_manifest,
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _source_stage(
    path: Path, *, missing_cell: bool = False, reverse_manifest_strategies: bool = False
) -> Path:
    source_hash = "a" * 64
    targets = ("100", "101")
    strategies = (
        {"strategy_id": "auto54", "strategy_version": "v1", "strategy_name": "Auto54"},
        {"strategy_id": "cover40", "strategy_version": "v2", "strategy_name": "Cover40"},
    )
    manifest: dict[str, Any] = {
        "run_id": "original-run",
        "lottery_type": "BIG_LOTTO",
        "dataset_identity": "fixture-dataset",
        "execution_version": "fixture-execution-v1",
        "source_hash": source_hash,
        "expected_cells": len(targets) * len(strategies),
        "target_draw_ids": list(targets),
        "targets": [
            {
                "draw_number": draw_id,
                "draw_date": f"2026-01-0{index + 1}",
                "source_identity": "fixture-dataset",
            }
            for index, draw_id in enumerate(targets)
        ],
        "strategies": (
            list(reversed(strategies)) if reverse_manifest_strategies else list(strategies)
        ),
    }
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_schema(version,checksum) VALUES(?,?)",
            (SCHEMA_VERSION, SCHEMA_CHECKSUM),
        )
        connection.execute(
            "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells,created_at) "
            "VALUES(?,?,?,?)",
            (
                "original-run",
                json.dumps(manifest, sort_keys=True),
                manifest["expected_cells"],
                "2026-01-03T00:00:00Z",
            ),
        )
        for index, draw_id in enumerate(targets):
            connection.execute(
                "INSERT INTO replay_backfill_targets VALUES(?,?,?,?,?,?,?)",
                (
                    "original-run",
                    "BIG_LOTTO",
                    draw_id,
                    f"2026-01-0{index + 1}",
                    "[1,2,3,4,5,6]",
                    "7",
                    "fixture-dataset",
                ),
            )
        for strategy in strategies:
            connection.execute(
                "INSERT INTO replay_backfill_strategy_inventory VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "original-run",
                    "BIG_LOTTO",
                    strategy["strategy_id"],
                    strategy["strategy_version"],
                    strategy["strategy_name"],
                    "ONLINE",
                    "READY",
                    "NATIVE_REPLAY",
                    1,
                    len(targets),
                    "NOT_REQUIRED",
                    "fixture-dataset",
                ),
            )
        connection.execute(
            "INSERT INTO replay_backfill_sources VALUES(?,?,?,?,?,?)",
            (
                "original-run",
                "fixture-dataset",
                "DRAW_SNAPSHOT",
                "fixture://draws",
                source_hash,
                0,
            ),
        )
        for strategy in strategies:
            for draw_id in targets:
                cell_identity = f"cell:{strategy['strategy_id']}:{draw_id}"
                payload = {
                    "source_history_provenance_status": "VERIFIED",
                    "selected_strategy": strategy["strategy_id"],
                    "target_draw_id": draw_id,
                }
                encoded_payload = json.dumps(payload, sort_keys=True, separators=(",", ":"))
                result_identity = hashlib.sha256(encoded_payload.encode()).hexdigest()
                connection.execute(
                    "INSERT INTO replay_backfill_cells VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        cell_identity,
                        "BIG_LOTTO",
                        strategy["strategy_id"],
                        strategy["strategy_version"],
                        "fixture-execution-v1",
                        "fixture-dataset",
                        draw_id,
                        f"2026-01-0{int(draw_id) - 99}",
                        "COMPLETE",
                        result_identity,
                        encoded_payload,
                        1,
                    ),
                )
                connection.execute(
                    "INSERT INTO replay_backfill_run_cells VALUES(?,?)",
                    ("original-run", cell_identity),
                )
                connection.execute(
                    "INSERT INTO replay_backfill_tickets VALUES(?,?,?,?,?,?,?)",
                    (cell_identity, 1, "[1,2,3,4,5,6]", "7", 2, 0, "none"),
                )
                connection.execute(
                    "INSERT INTO replay_backfill_tickets VALUES(?,?,?,?,?,?,?)",
                    (cell_identity, 2, "[2,3,4,5,6,7]", "8", 1, 0, "none"),
                )
                connection.execute(
                    "INSERT INTO replay_backfill_training VALUES(?,?,?,?,?,?,?,?)",
                    (
                        cell_identity,
                        "NOT_REQUIRED",
                        None,
                        None,
                        None,
                        None,
                        "fixture-trainer",
                        hashlib.sha256(cell_identity.encode()).hexdigest(),
                    ),
                )
        if missing_cell:
            connection.execute(
                "DELETE FROM replay_backfill_run_cells WHERE cell_identity=?",
                ("cell:cover40:101",),
            )
    return path


def _derive(tmp_path: Path, *, source: Path | None = None) -> tuple[Path, dict[str, Any]]:
    stage = source or _source_stage(tmp_path / "source.sqlite3")
    result = create_derived_stage_slice(
        stage,
        tmp_path / "derived.sqlite3",
        source_run_id="original-run",
        selected_strategies=(("auto54", "v1"),),
        task_id="F4SLICE_SYNTHETIC",
        store_commit="a" * 40,
        created_at="2026-01-04T00:00:00Z",
    )
    return Path(result["database"]), result


def _rebuilt_merge_manifest(
    stage: Path, *, derived_slice: dict[str, Any] | None
) -> tuple[dict[str, Any], str]:
    stage_hash = _sha256(stage)
    with sqlite3.connect(stage.as_uri() + "?mode=ro", uri=True) as connection:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        manifest = build_stage_merge_manifest(
            connection,
            task_id="F4SLICE_SYNTHETIC",
            db_path=str(stage),
            db_sha256=stage_hash,
            store_commit="a" * 40,
            created_at="2026-01-04T00:00:00Z",
        )
    if derived_slice is not None:
        manifest["derived_slice"] = derived_slice
    return manifest, stage_hash


@pytest.mark.synthetic
def test_derived_stage_preserves_exact_subset_and_distinct_lineage(tmp_path: Path) -> None:
    source = _source_stage(tmp_path / "source.sqlite3")
    source_hash = _sha256(source)
    derived, result = _derive(tmp_path, source=source)
    assert _sha256(source) == source_hash
    assert result["source_run_id"] == "original-run"
    assert result["derived_run_id"] != "original-run"
    assert result["expected_cells"] == 2
    with sqlite3.connect(derived.as_uri() + "?mode=ro", uri=True) as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM replay_backfill_run_cells").fetchone()[0] == 2
        )
        assert connection.execute(
            "SELECT DISTINCT strategy_id FROM replay_backfill_cells"
        ).fetchall() == [("auto54",)]
    manifest = json.loads((derived.parent / "MERGE_PENDING.json").read_text(encoding="utf-8"))
    assert manifest["derived_slice"]["source_stage_sha256"] == source_hash
    assert manifest["derived_slice"]["source_run_id"] == "original-run"


@pytest.mark.synthetic
def test_derived_stage_normalizes_selected_strategy_order(tmp_path: Path) -> None:
    source = _source_stage(tmp_path / "source.sqlite3", reverse_manifest_strategies=True)
    result = create_derived_stage_slice(
        source,
        tmp_path / "derived.sqlite3",
        source_run_id="original-run",
        selected_strategies=(("auto54", "v1"), ("cover40", "v2")),
        task_id="F4SLICE_SYNTHETIC",
        store_commit="a" * 40,
        created_at="2026-01-04T00:00:00Z",
    )
    with sqlite3.connect(Path(result["database"]).as_uri() + "?mode=ro", uri=True) as connection:
        connection.execute("PRAGMA query_only=ON")
        run_manifest = json.loads(
            connection.execute(
                "SELECT manifest_json FROM replay_backfill_runs WHERE run_id=?",
                (result["derived_run_id"],),
            ).fetchone()[0]
        )
    assert [
        (item["strategy_id"], item["strategy_version"]) for item in run_manifest["strategies"]
    ] == [("auto54", "v1"), ("cover40", "v2")]


@pytest.mark.synthetic
def test_official_merge_stage_info_accepts_verified_derived_stage(tmp_path: Path) -> None:
    derived, result = _derive(tmp_path)

    manifest, stage_hash, manifest_hash = msa_merge._stage_info(  # pyright: ignore[reportPrivateUsage]
        derived, derived.parent / "MERGE_PENDING.json"
    )

    assert stage_hash == result["database_sha256"]
    assert manifest_hash == _sha256(derived.parent / "MERGE_PENDING.json")
    assert manifest["derived_slice"]["derived_run_id"] == result["derived_run_id"]


@pytest.mark.synthetic
@pytest.mark.parametrize(
    "selected",
    [
        (),
        (("auto54", "v1"), ("auto54", "v1")),
        (("absent", "v1"),),
    ],
)
def test_derived_stage_rejects_empty_duplicate_or_unavailable_selection(
    tmp_path: Path, selected: tuple[tuple[str, str], ...]
) -> None:
    source = _source_stage(tmp_path / "source.sqlite3")
    with pytest.raises(ValueError):
        create_derived_stage_slice(
            source,
            tmp_path / "derived.sqlite3",
            source_run_id="original-run",
            selected_strategies=selected,
            task_id="F4SLICE_SYNTHETIC",
            store_commit="a" * 40,
        )


@pytest.mark.synthetic
def test_derived_stage_rejects_incomplete_original_matrix(tmp_path: Path) -> None:
    source = _source_stage(tmp_path / "source.sqlite3", missing_cell=True)
    with pytest.raises(ValueError, match="complete expected matrix"):
        create_derived_stage_slice(
            source,
            tmp_path / "derived.sqlite3",
            source_run_id="original-run",
            selected_strategies=(("auto54", "v1"),),
            task_id="F4SLICE_SYNTHETIC",
            store_commit="a" * 40,
        )


@pytest.mark.synthetic
@pytest.mark.parametrize(
    "mutation", ["cell_identity", "result_identity", "payload_bytes", "ticket_order"]
)
def test_merge_manifest_rejects_changed_payload_or_ticket_order(
    tmp_path: Path, mutation: str
) -> None:
    derived, _result = _derive(tmp_path)
    manifest_path = derived.parent / "MERGE_PENDING.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    with sqlite3.connect(derived) as connection:
        if mutation == "payload_bytes":
            connection.execute(
                "UPDATE replay_backfill_cells SET payload_json=payload_json || ' ' "
                "WHERE strategy_id='auto54' AND target_draw_id='100'"
            )
        elif mutation == "result_identity":
            connection.execute(
                "UPDATE replay_backfill_cells SET result_identity=? "
                "WHERE strategy_id='auto54' AND target_draw_id='100'",
                ("f" * 64,),
            )
        elif mutation == "cell_identity":
            connection.execute(
                "UPDATE replay_backfill_run_cells SET cell_identity='cell:changed' "
                "WHERE cell_identity='cell:auto54:100'"
            )
            connection.execute(
                "UPDATE replay_backfill_tickets SET cell_identity='cell:changed' "
                "WHERE cell_identity='cell:auto54:100'"
            )
            connection.execute(
                "UPDATE replay_backfill_training SET cell_identity='cell:changed' "
                "WHERE cell_identity='cell:auto54:100'"
            )
            connection.execute(
                "UPDATE replay_backfill_cells SET cell_identity='cell:changed' "
                "WHERE cell_identity='cell:auto54:100'"
            )
        else:
            connection.execute(
                "UPDATE replay_backfill_tickets SET ticket_position=9 "
                "WHERE cell_identity='cell:auto54:100' AND ticket_position=1"
            )
    stage_hash = _sha256(derived)
    manifest["db_sha256"] = stage_hash
    with sqlite3.connect(derived.as_uri() + "?mode=ro", uri=True) as connection:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        with pytest.raises(ValueError, match="derived"):
            validate_stage_merge_manifest(connection, manifest, db_sha256=stage_hash)


@pytest.mark.synthetic
def test_merge_manifest_rejects_source_bytes_changed_after_derivation(tmp_path: Path) -> None:
    derived, _result = _derive(tmp_path)
    source = tmp_path / "source.sqlite3"
    manifest_path = derived.parent / "MERGE_PENDING.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    with sqlite3.connect(source) as connection:
        connection.execute(
            "UPDATE replay_backfill_sources SET source_locator='fixture://changed' "
            "WHERE run_id='original-run'"
        )
    stage_hash = _sha256(derived)
    with sqlite3.connect(derived.as_uri() + "?mode=ro", uri=True) as connection:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        with pytest.raises(ValueError, match="source bytes changed"):
            validate_stage_merge_manifest(connection, manifest, db_sha256=stage_hash)


@pytest.mark.synthetic
def test_merge_manifest_rejects_removed_outer_derived_slice_proof(tmp_path: Path) -> None:
    derived, _result = _derive(tmp_path)
    manifest = json.loads((derived.parent / "MERGE_PENDING.json").read_text(encoding="utf-8"))
    stage_hash = _sha256(derived)
    manifest.pop("derived_slice")
    with sqlite3.connect(derived.as_uri() + "?mode=ro", uri=True) as connection:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        with pytest.raises(ValueError, match=r"derived.*outer slice proof"):
            validate_stage_merge_manifest(connection, manifest, db_sha256=stage_hash)


@pytest.mark.synthetic
def test_merge_manifest_rejects_removed_inner_derived_slice_proof(tmp_path: Path) -> None:
    derived, _result = _derive(tmp_path)
    manifest_path = derived.parent / "MERGE_PENDING.json"
    original_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    with sqlite3.connect(derived) as connection:
        raw_run_manifest = connection.execute(
            "SELECT manifest_json FROM replay_backfill_runs WHERE run_id=?",
            (original_manifest["derived_slice"]["derived_run_id"],),
        ).fetchone()[0]
        run_manifest = json.loads(raw_run_manifest)
        run_manifest.pop("derived_slice")
        connection.execute(
            "UPDATE replay_backfill_runs SET manifest_json=? WHERE run_id=?",
            (
                json.dumps(run_manifest, sort_keys=True, separators=(",", ":")),
                original_manifest["derived_slice"]["derived_run_id"],
            ),
        )
    manifest, stage_hash = _rebuilt_merge_manifest(
        derived, derived_slice=original_manifest["derived_slice"]
    )
    with sqlite3.connect(derived.as_uri() + "?mode=ro", uri=True) as connection:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        with pytest.raises(ValueError, match="derived outer proof"):
            validate_stage_merge_manifest(connection, manifest, db_sha256=stage_hash)


@pytest.mark.synthetic
def test_merge_manifest_rejects_removed_outer_and_inner_proof_for_derived_run_id(
    tmp_path: Path,
) -> None:
    derived, result = _derive(tmp_path)
    with sqlite3.connect(derived) as connection:
        raw_run_manifest = connection.execute(
            "SELECT manifest_json FROM replay_backfill_runs WHERE run_id=?",
            (result["derived_run_id"],),
        ).fetchone()[0]
        run_manifest = json.loads(raw_run_manifest)
        run_manifest.pop("derived_slice")
        connection.execute(
            "UPDATE replay_backfill_runs SET manifest_json=? WHERE run_id=?",
            (
                json.dumps(run_manifest, sort_keys=True, separators=(",", ":")),
                result["derived_run_id"],
            ),
        )
    manifest, stage_hash = _rebuilt_merge_manifest(derived, derived_slice=None)
    with sqlite3.connect(derived.as_uri() + "?mode=ro", uri=True) as connection:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        with pytest.raises(ValueError, match="derived run is missing"):
            validate_stage_merge_manifest(connection, manifest, db_sha256=stage_hash)


@pytest.mark.synthetic
def test_merge_manifest_rejects_rewritten_inner_derived_identity(tmp_path: Path) -> None:
    derived, result = _derive(tmp_path)
    manifest_path = derived.parent / "MERGE_PENDING.json"
    outer_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    with sqlite3.connect(derived) as connection:
        raw_run_manifest = connection.execute(
            "SELECT manifest_json FROM replay_backfill_runs WHERE run_id=?",
            (result["derived_run_id"],),
        ).fetchone()[0]
        run_manifest = json.loads(raw_run_manifest)
        run_manifest["derived_slice"]["source_run_manifest_sha256"] = "f" * 64
        connection.execute(
            "UPDATE replay_backfill_runs SET manifest_json=? WHERE run_id=?",
            (
                json.dumps(run_manifest, sort_keys=True, separators=(",", ":")),
                result["derived_run_id"],
            ),
        )
    manifest, stage_hash = _rebuilt_merge_manifest(
        derived, derived_slice=outer_manifest["derived_slice"]
    )
    with sqlite3.connect(derived.as_uri() + "?mode=ro", uri=True) as connection:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        with pytest.raises(ValueError, match=r"derived run ID|source lineage"):
            validate_stage_merge_manifest(connection, manifest, db_sha256=stage_hash)


@pytest.mark.synthetic
def test_existing_v2_manifest_without_derived_extension_stays_valid(tmp_path: Path) -> None:
    source = _source_stage(tmp_path / "source.sqlite3")
    stage_hash = _sha256(source)
    with sqlite3.connect(source.as_uri() + "?mode=ro", uri=True) as connection:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        manifest = build_stage_merge_manifest(
            connection,
            task_id="EXISTING_V2_FIXTURE",
            db_path=str(source),
            db_sha256=stage_hash,
            store_commit="a" * 40,
            created_at="2026-01-04T00:00:00Z",
        )
        assert "derived_slice" not in manifest
        validate_stage_merge_manifest(connection, manifest, db_sha256=stage_hash)
