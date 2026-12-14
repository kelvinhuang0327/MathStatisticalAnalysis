import hashlib
import json
import sqlite3
from pathlib import Path

from tools.msa_backfill_strategy_source_manifests import build_manifest


def test_recovered_source_manifest_requires_exact_replay_code_hash(tmp_path: Path) -> None:
    root = tmp_path / "project"
    source_path = root / "src/lottolab/strategies/adapters/verified.py"
    source_path.parent.mkdir(parents=True)
    source_bytes = b"class Adapter: pass\n"
    source_path.write_bytes(source_bytes)
    digest = hashlib.sha256(source_bytes).hexdigest()
    database = tmp_path / "replay.sqlite3"
    manifest = {
        "lottery_type": "BIG_LOTTO",
        "strategies": [
            {"strategy_id": "verified", "strategy_version": "v2"},
            {"strategy_id": "stale", "strategy_version": "v1"},
        ],
        "strategy_sources": {
            "verified": {
                "source": "lottolab.strategies.adapters.verified:Adapter",
                "source_sha256": digest,
                "source_kind": "PRODUCTION_CATALOG",
                "source_identity": "replay-source-identity",
                "catalog_provenance": ["replay-record"],
            },
            "stale": {
                "source": "lottolab.strategies.adapters.verified:Adapter",
                "source_sha256": "0" * 64,
            },
        },
    }
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE replay_backfill_runs "
            "(run_id TEXT, manifest_json TEXT)"
        )
        connection.execute(
            "INSERT INTO replay_backfill_runs VALUES (?,?)",
            ("run-1", json.dumps(manifest)),
        )

    before_hash = hashlib.sha256(database.read_bytes()).hexdigest()
    result = build_manifest(database, root)
    after_hash = hashlib.sha256(database.read_bytes()).hexdigest()

    assert result["entry_count"] == 1
    assert result["source_scope"] == "IMPLEMENTATION_BYTES_ONLY"
    entry = result["entries"][0]
    assert entry["strategy_id"] == "verified"
    assert entry["sha256"] == digest
    assert entry["replay_record_sha256"] == digest
    assert entry["evidence_run_ids"] == ["run-1"]
    assert entry["source_history_cutoff_status"] == "UNKNOWN"
    assert before_hash == after_hash
