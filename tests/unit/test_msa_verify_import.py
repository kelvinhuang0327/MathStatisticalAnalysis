from __future__ import annotations

# ruff: noqa: E501
import importlib.util
import json
import sqlite3
import sys
from argparse import Namespace
from pathlib import Path
from typing import Any

import pytest

MODULE_PATH = Path(__file__).resolve().parents[2] / "tools/msa_verify_import.py"
SPEC = importlib.util.spec_from_file_location("msa_verify_import", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
verify_tool = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(verify_tool)


def _db(path: Path, *, after: bool, mutation: str = "") -> None:
    db = sqlite3.connect(path)
    db.executescript(
        "CREATE TABLE replay_backfill_execution_lineage(decision_type TEXT, lottery_type TEXT, strategy_id TEXT, strategy_version TEXT, execution_version TEXT, replacement_execution_version TEXT, source_locator TEXT);"
        "CREATE TABLE replay_backfill_cells(cell_identity TEXT, lottery_type TEXT, strategy_id TEXT, strategy_version TEXT, execution_version TEXT, target_draw_id TEXT, execution_status TEXT, payload_json TEXT);"
        "CREATE TABLE replay_backfill_tickets(cell_identity TEXT,ticket_position INTEGER,main_numbers_json TEXT,special_numbers_json TEXT,main_hit_count INTEGER,special_hit INTEGER,prize_tier TEXT);"
        "CREATE TABLE replay_backfill_runs(run_id TEXT,manifest_json TEXT);"
        "CREATE TABLE replay_backfill_run_cells(run_id TEXT,cell_identity TEXT);"
        "CREATE TABLE replay_backfill_sources(run_id TEXT,source_identity TEXT);"
        "CREATE TABLE replay_backfill_strategy_inventory(run_id TEXT,strategy_id TEXT);"
        "CREATE TABLE replay_backfill_targets(run_id TEXT,target_draw_id TEXT);"
        "CREATE TABLE replay_backfill_training(cell_identity TEXT);"
        "CREATE INDEX replay_backfill_status ON replay_backfill_cells(execution_status);"
    )
    db.execute(
        "INSERT INTO replay_backfill_execution_lineage VALUES('ACTIVATE','BIG_LOTTO','alpha','v1','old',NULL,'root')"
    )
    db.execute(
        "INSERT INTO replay_backfill_cells VALUES('old-cell','BIG_LOTTO','alpha','v1','old','96000001','COMPLETE','{}')"
    )
    db.execute("INSERT INTO replay_backfill_tickets VALUES('old-cell',1,'[1,2]','[3]',2,0,'none')")
    if after:
        if mutation != "unconnected":
            db.execute(
                "INSERT INTO replay_backfill_execution_lineage VALUES('SUPERSEDE','BIG_LOTTO','alpha','v1','old','new','run-1')"
            )
        if mutation != "missing_cell":
            draw = "115000012" if mutation == "beyond_end" else "96000001"
            db.execute(
                "INSERT INTO replay_backfill_cells VALUES('new-cell','BIG_LOTTO','alpha','v1','new',?,?,?)",
                (draw, "FAILED" if mutation == "failed" else "COMPLETE", "{}"),
            )
            numbers = "[9,9]" if mutation == "number" else "[1,2]"
            hits = 1 if mutation == "hit" else 2
            db.execute(
                "INSERT INTO replay_backfill_tickets VALUES('new-cell',1,?,'[3]',?,0,'none')",
                (numbers, hits),
            )
        db.execute(
            "INSERT INTO replay_backfill_runs VALUES('run-1','{\"target_draw_ids\":[\"96000001\"]}')"
        )
        if mutation == "unrelated":
            db.execute(
                "INSERT INTO replay_backfill_execution_lineage VALUES('ACTIVATE','BIG_LOTTO','beta','v1','b0',NULL,'root')"
            )
            db.execute(
                "INSERT INTO replay_backfill_execution_lineage VALUES('SUPERSEDE','BIG_LOTTO','beta','v1','b0','b1','unrelated')"
            )
    db.commit()
    db.close()


@pytest.fixture
def case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    before, after = tmp_path / "before.sqlite3", tmp_path / "after.sqlite3"
    _db(before, after=False)
    _db(after, after=True)
    log = tmp_path / "MERGE_CHANGELOG.jsonl"
    entry: dict[str, Any] = {
        "backup": str(before),
        "task_id": "synthetic",
        "run_ids": ["run-1"],
        "lineage_takeover": {"runs": [{"superseded": ["BIG_LOTTO|alpha|v1|dataset"]}]},
    }
    log.write_text(json.dumps(entry) + "\n", encoding="utf-8")
    monkeypatch.setattr(verify_tool, "LOG", log)
    monkeypatch.setattr(verify_tool, "DB", after)
    return before, after


def test_synthetic_clean_import_passes(case: tuple[Path, Path]) -> None:
    code, report = verify_tool.verify(Namespace(entry=None, after=None))
    assert code == 0
    assert all(item["status"] == "PASS" for item in report["checks"])


@pytest.mark.parametrize(
    "mutation",
    ["number", "hit", "missing_cell", "unrelated", "failed", "beyond_end", "unconnected"],
)
def test_synthetic_corruption_fails(
    case: tuple[Path, Path], mutation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, after = case
    after.unlink()
    _db(after, after=True, mutation=mutation)
    code, report = verify_tool.verify(Namespace(entry=None, after=None))
    assert code == 1
    assert any(item["status"] == "FAIL" for item in report["checks"])
    rendered = json.dumps(report, ensure_ascii=False)
    assert "alpha" in rendered
    if mutation in {"number", "hit", "missing_cell", "failed", "unconnected"}:
        assert "96000001" in rendered
    if mutation == "beyond_end":
        assert "115000012" in rendered
    if mutation == "unrelated":
        assert "beta" in rendered


def test_missing_backup_exits_two(
    case: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(verify_tool, "LOG", tmp_path / "missing-log.jsonl")
    monkeypatch.setattr(verify_tool, "DB", case[1])
    (tmp_path / "missing-log.jsonl").write_text(
        json.dumps({"backup": str(tmp_path / "absent.sqlite3")}) + "\n", encoding="utf-8"
    )
    monkeypatch.setattr(sys, "argv", ["msa_verify_import.py"])
    assert verify_tool.main() == 2


def test_formal_lease_blocks_read(case: tuple[Path, Path]) -> None:
    _, after = case
    lease = after.parent / "locks/replay-backfill.sqlite3.lease.json"
    lease.parent.mkdir()
    lease.write_text("{}", encoding="utf-8")
    with pytest.raises(verify_tool.Unknown, match="正式庫有寫入租約"):
        verify_tool.verify(Namespace(entry=None, after=None))


def test_nonempty_formal_wal_blocks_read(case: tuple[Path, Path]) -> None:
    _, after = case
    Path(str(after) + "-wal").write_bytes(b"pending")
    with pytest.raises(verify_tool.Unknown, match="非空 -wal"):
        verify_tool.verify(Namespace(entry=None, after=None))


def test_numeric_draw_id_boundary_is_integer_comparison(tmp_path: Path) -> None:
    db = sqlite3.connect(tmp_path / "draws.sqlite3")
    db.execute("CREATE TABLE cells(target_draw_id TEXT)")
    db.executemany("INSERT INTO cells VALUES(?)", [("96000001",), ("115000011",)])
    assert (
        db.execute(
            "SELECT target_draw_id FROM cells WHERE CAST(target_draw_id AS INTEGER)>115000011"
        ).fetchall()
        == []
    )
    db.execute("INSERT INTO cells VALUES('115000012')")
    assert db.execute(
        "SELECT target_draw_id FROM cells WHERE CAST(target_draw_id AS INTEGER)>115000011"
    ).fetchall() == [("115000012",)]
    db.close()
