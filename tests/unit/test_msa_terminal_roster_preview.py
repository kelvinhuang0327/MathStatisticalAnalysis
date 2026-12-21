from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import cast

import pytest
import tools.msa_terminal_roster_preview as preview

from lottolab.application.holdout import promotion
from lottolab.infrastructure.persistence.replay_backfill_lineage import (
    install_cell_lineage_schema,
    install_execution_lineage_schema,
)
from lottolab.infrastructure.persistence.replay_backfill_store import (
    SCHEMA_CHECKSUM,
    SCHEMA_SQL,
    SCHEMA_VERSION,
)

COHORT = ("DAILY_539", "multi", "v1")
TARGETS = ["115000001", "115000002"]


@pytest.fixture(autouse=True)
def synthetic_selection_boundary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        promotion,
        "load_boundaries",
        lambda: {"DAILY_539": {"selection_end": "115000102"}},
    )
    monkeypatch.setattr(
        preview,
        "project_database_directory",
        lambda: tmp_path / "formal-data" / "databases",
    )


def _roster_bytes(*, targets: list[str] | None = None, **changes: object) -> bytes:
    summary: dict[str, object] = {
        "contract_id": "contract-1",
        "lottery_type": COHORT[0],
        "strategy_id": COHORT[1],
        "strategy_version": COHORT[2],
        "dataset_identity": "dataset-1",
        "target_draw_ids": TARGETS if targets is None else targets,
        "precommitted_at": "2025-12-01T00:00:00Z",
        "selection_boundary": "115000102",
    }
    summary.update(changes)
    normalized_summary = json.loads(json.dumps(summary))
    summary_digest = hashlib.sha256(
        json.dumps(
            normalized_summary,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
    ).hexdigest()
    return json.dumps(
        [{**summary, "precommitted": True, "source_summary_sha256": summary_digest}],
        separators=(",", ":"),
    ).encode("utf-8")


def _write_roster(path: Path, raw: bytes) -> str:
    path.write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def _connection() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.execute("PRAGMA foreign_keys=ON")
    connection.executescript(SCHEMA_SQL)
    connection.execute(
        "INSERT INTO replay_backfill_schema(version,checksum) VALUES(?,?)",
        (SCHEMA_VERSION, SCHEMA_CHECKSUM),
    )
    connection.commit()
    for install in (install_cell_lineage_schema, install_execution_lineage_schema):
        connection.execute("BEGIN IMMEDIATE")
        assert install(connection)
        connection.commit()
    return connection


def _seed_run(
    connection: sqlite3.Connection,
    *,
    run_id: str,
    created_at: str,
    execution_version: str,
    targets: list[str],
    statuses: list[str],
    manifest: dict[str, object],
) -> None:
    connection.execute(
        "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells,created_at) "
        "VALUES(?,?,?,?)",
        (run_id, json.dumps(manifest, separators=(",", ":")), len(targets), created_at),
    )
    for index, target_id in enumerate(targets):
        cell_identity = f"cell:{run_id}:{index}"
        payload: dict[str, object] = {}
        if statuses[index] == "NOT_ELIGIBLE":
            payload = {
                "source_history_provenance_status": "VERIFIED",
                "error_reason": "InsufficientHistory: required causal history unavailable",
            }
        connection.execute(
            "INSERT INTO replay_backfill_cells("
            "cell_identity,lottery_type,strategy_id,strategy_version,execution_version,"
            "dataset_identity,target_draw_id,target_draw_date,execution_status,result_identity,"
            "payload_json,attempts) VALUES(?,?,?,?,?,?,?,?,?,?,?,1)",
            (
                cell_identity,
                COHORT[0],
                COHORT[1],
                COHORT[2],
                execution_version,
                "dataset-1",
                target_id,
                f"2026-01-{index + 1:02d}",
                statuses[index],
                f"result:{run_id}:{index}",
                json.dumps(payload, separators=(",", ":")),
            ),
        )
        connection.execute(
            "INSERT INTO replay_backfill_run_cells(run_id,cell_identity) VALUES(?,?)",
            (run_id, cell_identity),
        )


def _seed_candidate(
    connection: sqlite3.Connection,
    contract: dict[str, object],
    *,
    warmup: bool = False,
    partial: bool = False,
) -> None:
    _seed_run(
        connection,
        run_id="run-old",
        created_at="2026-01-01T00:00:00Z",
        execution_version="exec-old",
        targets=TARGETS,
        statuses=["COMPLETE", "COMPLETE"],
        manifest={},
    )
    targets = TARGETS[:1] if partial else TARGETS
    statuses = ["NOT_ELIGIBLE", "COMPLETE"] if warmup else ["COMPLETE", "COMPLETE"]
    if partial:
        statuses = ["COMPLETE"]
    manifest: dict[str, object] = {
        "run_id": "run-new",
        "lottery_type": COHORT[0],
        "dataset_identity": contract["dataset_identity"],
        "selection_contract_id": contract["contract_id"],
        "target_draw_ids": TARGETS,
        "source_summary_sha256": contract["source_summary_sha256"],
        "strategies": [
            {
                "strategy_id": COHORT[1],
                "strategy_version": COHORT[2],
                "execution_version": "exec-new",
            }
        ],
    }
    _seed_run(
        connection,
        run_id="run-new",
        created_at="2026-02-01T00:00:00Z",
        execution_version="exec-new",
        targets=targets,
        statuses=statuses,
        manifest=manifest,
    )
    connection.commit()


def _db_path(tmp_path: Path, *, warmup: bool = False, partial: bool = False) -> Path:
    database = tmp_path / "synthetic-replay.sqlite3"
    connection = _connection()
    contract = json.loads(_roster_bytes())
    contract_obj = cast(dict[str, object], contract[0])
    _seed_candidate(connection, contract_obj, warmup=warmup, partial=partial)
    with sqlite3.connect(database) as file_connection:
        connection.backup(file_connection)
    connection.close()
    return database


def _args(database: Path, roster: Path, digest: str, evidence: Path) -> list[str]:
    return [
        "--db",
        str(database),
        "--evidence-directory",
        str(evidence),
        "--roster",
        str(roster),
        "--roster-sha256",
        digest,
    ]


def test_complete_roster_produces_read_only_preview(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    database = _db_path(tmp_path)
    roster = tmp_path / "roster.json"
    digest = _write_roster(roster, _roster_bytes())

    assert preview.main(_args(database, roster, digest, tmp_path / "evidence")) == 0

    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "PASS"
    assert result["candidates"] == 1
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM replay_backfill_execution_lineage").fetchone()[
                0
            ]
            == 0
        )


def test_leading_trusted_warmup_and_full_roster_require_opt_in(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    database = _db_path(tmp_path, warmup=True)
    roster = tmp_path / "roster.json"
    digest = _write_roster(roster, _roster_bytes())
    args = _args(database, roster, digest, tmp_path / "evidence")

    assert preview.main(args) == 0
    assert json.loads(capsys.readouterr().out)["candidates"] == 0
    assert preview.main([*args, "--allow-leading-warmup"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["candidates"] == 1


def test_roster_hash_mismatch_rejects_before_sqlite_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    database = tmp_path / "does-not-need-to-exist.sqlite3"
    roster = tmp_path / "roster.json"
    _write_roster(roster, _roster_bytes())
    opened: list[object] = []

    def record_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        opened.append((args, kwargs))
        raise AssertionError("SQLite must not open before the roster hash passes")

    monkeypatch.setattr(preview.sqlite3, "connect", record_connect)
    arguments = _args(database, roster, "0" * 64, tmp_path / "evidence")

    assert preview.main(arguments) == 2
    assert opened == []
    assert "external SHA-256" in capsys.readouterr().out


def test_recursive_duplicate_json_key_is_rejected(tmp_path: Path) -> None:
    roster = tmp_path / "roster.json"
    raw = b'[{"outer":{"same":1,"same":2}}]'
    digest = _write_roster(roster, raw)

    with pytest.raises(ValueError, match="duplicate JSON key"):
        preview.load_precommitted_rosters(roster, digest)


@pytest.mark.parametrize(
    "raw",
    [
        b'[{"contract_id":"missing-other-fields"}]',
        _roster_bytes(strategy_id=""),
        _roster_bytes(),
    ],
    ids=["missing-identity-schema", "empty-identity", "valid-baseline"],
)
def test_missing_or_duplicate_roster_identity_is_rejected(tmp_path: Path, raw: bytes) -> None:
    roster = tmp_path / "roster.json"
    if raw == _roster_bytes():
        raw = b"[" + raw[1:-1] + b"," + raw[1:-1] + b"]"
    digest = _write_roster(roster, raw)

    with pytest.raises(
        ValueError, match=r"schema mismatch|invalid strategy_id|duplicate roster identity"
    ):
        preview.load_precommitted_rosters(roster, digest)


def test_partial_run_missing_a_rostered_period_is_skipped(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    database = _db_path(tmp_path, partial=True)
    roster = tmp_path / "roster.json"
    digest = _write_roster(roster, _roster_bytes())

    assert preview.main(_args(database, roster, digest, tmp_path / "evidence")) == 0

    result = json.loads(capsys.readouterr().out)
    assert result["candidates"] == 0
    assert "INDEPENDENT_ROSTER_MISMATCH" in result["skipped_reasons"]


def test_roster_symlink_is_rejected_before_parsing(tmp_path: Path) -> None:
    target = tmp_path / "roster-target.json"
    _write_roster(target, _roster_bytes())
    symlink = tmp_path / "roster-link.json"
    symlink.symlink_to(target)

    with pytest.raises(ValueError, match="regular file"):
        preview.load_precommitted_rosters(symlink, hashlib.sha256(target.read_bytes()).hexdigest())


def test_formal_database_is_rejected_before_sqlite_open(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    formal_database = tmp_path / "formal-data" / "databases" / "lottolab.db"
    formal_database.parent.mkdir(parents=True)
    formal_database.write_bytes(b"synthetic formal database")
    roster = tmp_path / "roster.json"
    digest = _write_roster(roster, _roster_bytes())

    assert preview.main(_args(formal_database, roster, digest, tmp_path / "evidence")) == 2

    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "REJECTED"
    assert "formal lottolab.db" in result["reason"]
