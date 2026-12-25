"""Only synthetic stores, timestamps and terminal input."""

from __future__ import annotations

import csv
import fcntl
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from tests.msa_tool_version_support import stub_official_tool_version
from tools import msa_merge_marker_retire as retire

from lottolab.infrastructure.persistence.replay_backfill_store import (
    SCHEMA_CHECKSUM,
    SCHEMA_SQL,
)


@pytest.fixture(autouse=True)
def allow_synthetic_cli_version_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_official_tool_version(monkeypatch, retire)


def build(file: Path) -> None:
    with closing(sqlite3.connect(file)) as db:
        db.executescript(SCHEMA_SQL)
        db.execute("INSERT INTO replay_backfill_schema VALUES (2,?)", (SCHEMA_CHECKSUM,))
        db.execute("INSERT INTO replay_backfill_runs VALUES ('run','{}',1,'fixed')")
        db.execute(
            """INSERT INTO replay_backfill_targets VALUES
               ('run','BIG_LOTTO','115000012','fixed','sealed-draw','[]','src')"""
        )
        db.execute(
            """INSERT INTO replay_backfill_cells VALUES
               ('identity','BIG_LOTTO','strategy','v','exec','data','115000012',
                'fixed','COMPLETE','result','sealed-payload',1)"""
        )
        db.execute("INSERT INTO replay_backfill_run_cells VALUES ('run','identity')")
        db.executemany(
            """INSERT INTO replay_backfill_tickets VALUES
               ('identity',?,'sealed-ticket','[]',NULL,0,'sealed-tier')""",
            [(1,), (2,), (3,)],
        )
        db.commit()


def change(file: Path, statement: str) -> None:
    with closing(sqlite3.connect(file)) as db:
        db.execute(statement)
        db.commit()


def manifest(marker: Path, source: Path, *runs: str) -> None:
    marker.write_text(
        json.dumps(
            {
                "db_path": str(source),
                "db_sha256": retire.digest(source.resolve()),
                "run_ids": runs,
                "stage_status": "MERGE_PENDING",
                "strategies": ["a", "b"],
                "table_rows": {"replay_backfill_cells": 1},
            }
        ),
        encoding="utf-8",
    )


class Case:
    def __init__(self, root: Path) -> None:
        self.scratch = root / "scratch"
        self.marker = self.scratch / "task" / retire.PENDING
        self.marker.parent.mkdir(parents=True)
        self.stage = self.marker.with_name("stage.sqlite3")
        self.formal = root / "formal.sqlite3"
        self.lock = root / "locks" / "formal.sqlite3.writer.lock"
        self.lock.parent.mkdir()
        self.lock.write_bytes(b"")
        build(self.stage)
        build(self.formal)
        manifest(self.marker, self.stage, "run")

    def scan(self) -> tuple[retire.Stamp, list[retire.Result]]:
        return retire.preview(self.formal, retire.discover(self.scratch))

    def result(self) -> retire.Result:
        return self.scan()[1][0]


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("/usr/bin/python3 -B tools/msa_merge.py --execute", True),
        ("/usr/bin/python3 -m tools.msa_merge --execute", True),
        ("/usr/bin/python3 -B -m pytest tests/unit/test_msa_merge_marker_retire.py", False),
        ("/bin/zsh -c 'python tools/msa_merge.py --execute'", False),
        ("/usr/bin/python3 -B tools/msa_merge_marker_retire.py", False),
    ],
)
def test_merge_process_detection_matches_only_python_entry_point(
    command: str, expected: bool
) -> None:
    assert retire.is_merge_process_command(command) is expected


@pytest.fixture
def case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Case:
    monkeypatch.setattr(retire, "ensure_idle", lambda: None)
    monkeypatch.setattr(retire, "BATCH", 2)
    return Case(tmp_path.resolve())


def test_identical_subset_and_preview(case: Case) -> None:
    change(case.formal, "INSERT INTO replay_backfill_runs VALUES ('extra','{}',1,'fixed')")
    formal_before = retire.stamp(case.formal)
    item = case.result()
    assert item.category == retire.PROVEN
    assert item.counts["replay_backfill_tickets"] == (3, 0)
    assert item.counts.keys() == retire.BASE_TABLES
    assert case.marker.is_file()
    assert retire.stamp(case.formal) == formal_before
    assert not case.marker.with_name(retire.EVIDENCE).exists()


@pytest.mark.parametrize(
    ("difference", "expected"),
    [
        ("identical", retire.PROVEN),
        ("missing_row", retire.PARTLY),
        ("same_key_different_value", retire.PARTLY),
        ("null_difference", retire.PARTLY),
        ("missing_stage", retire.UNKNOWN),
        ("partial_run_set", retire.PARTLY),
    ],
)
def test_only_exact_match_can_retire(
    case: Case,
    monkeypatch: pytest.MonkeyPatch,
    difference: str,
    expected: str,
) -> None:
    if difference == "missing_row":
        change(case.formal, "DELETE FROM replay_backfill_tickets WHERE ticket_position=3")
    elif difference == "same_key_different_value":
        change(case.formal, "UPDATE replay_backfill_cells SET payload_json='different'")
    elif difference == "null_difference":
        change(case.formal, "UPDATE replay_backfill_tickets SET main_hit_count=0")
    elif difference == "missing_stage":
        case.stage.unlink()
    elif difference == "partial_run_set":
        manifest(case.marker, case.stage, "run", "not-in-formal")

    version, items = case.scan()
    assert items[0].category == expected
    monkeypatch.setattr(retire, "confirm", lambda: None)
    if expected == retire.PROVEN:
        original = case.marker.read_bytes()
        retire.retire(case.scratch, case.formal, version, items)
        assert not case.marker.exists()
        assert case.marker.with_name(retire.EVIDENCE).read_bytes() == original
    else:
        with pytest.raises(retire.Refused, match="no proven markers"):
            retire.retire(case.scratch, case.formal, version, items)
        assert case.marker.is_file()
        assert not case.marker.with_name(retire.EVIDENCE).exists()


def test_marker_changed_after_proof_is_not_retired(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    version, items = case.scan()
    original = case.marker.read_bytes()

    def change_marker_after_confirmation() -> None:
        case.marker.write_bytes(original + b" ")

    monkeypatch.setattr(retire, "confirm", change_marker_after_confirmation)
    with pytest.raises(retire.Refused, match="stage or marker digest changed"):
        retire.retire(case.scratch, case.formal, version, items)
    assert case.marker.read_bytes() == original + b" "
    assert not case.marker.with_name(retire.EVIDENCE).exists()
    assert list(case.marker.parent.glob("*.proof.json")) == []


@pytest.mark.parametrize(
    "statement",
    [
        "DELETE FROM replay_backfill_tickets WHERE ticket_position=3",
        "UPDATE replay_backfill_cells SET payload_json='sealed-different'",
        "UPDATE replay_backfill_tickets SET main_hit_count=0 WHERE ticket_position=2",
        "UPDATE replay_backfill_targets SET actual_main_numbers_json='sealed-changed'",
        "UPDATE replay_backfill_runs SET created_at='different'",
        "DELETE FROM replay_backfill_run_cells",
    ],
)
def test_difference_after_cutoff_returns_counts_only(
    case: Case, statement: str, capsys: pytest.CaptureFixture[str]
) -> None:
    change(case.formal, statement)
    item = case.result()
    assert item.category == retire.PARTLY
    assert sum(delta for _, delta in item.counts.values()) == 1
    folder = case.scratch / "reports"
    folder.mkdir()
    retire.report(case.scratch, [item], folder, 1234567)
    captured = capsys.readouterr()
    text = captured.out + captured.err + repr(item)
    text += "".join(file.read_text(encoding="utf-8") for file in folder.iterdir())
    assert "sealed-" not in text
    assert "115000012" not in text
    assert case.marker.is_file()


@pytest.mark.parametrize(
    ("runs", "expected"),
    [
        (("missing",), retire.ABSENT),
        (("run", "missing"), retire.PARTLY),
        (("run", "run"), retire.UNKNOWN),
        ((), retire.UNKNOWN),
    ],
)
def test_prefilter(case: Case, runs: tuple[str, ...], expected: str) -> None:
    manifest(case.marker, case.stage, *runs)
    item = case.result()
    assert item.category == expected
    assert not item.counts


@pytest.mark.parametrize(
    "sql",
    [
        "ALTER TABLE replay_backfill_tickets ADD COLUMN extra TEXT",
        "CREATE TABLE replay_future(k INTEGER)",
        "DROP TABLE replay_backfill_training",
    ],
)
def test_unknown_schema(case: Case, sql: str) -> None:
    change(case.stage, sql)
    manifest(case.marker, case.stage, "run")
    assert case.result().category == retire.UNKNOWN


@pytest.mark.parametrize("suffix", ["-wal", "-journal", "-shm"])
def test_sidecars(case: Case, suffix: str) -> None:
    Path(str(case.stage) + suffix).write_bytes(b"")
    assert case.result().category == retire.UNKNOWN
    Path(str(case.formal) + suffix).write_bytes(b"")
    with pytest.raises(retire.Refused, match="sidecar"):
        case.scan()


def test_damaged_or_missing(case: Case) -> None:
    case.marker.write_bytes(b"not JSON")
    assert case.result().category == retire.UNKNOWN
    case.marker.write_text('{"run_ids":["run"], "run_ids":[]}', encoding="utf-8")
    assert case.result().category == retire.UNKNOWN
    manifest(case.marker, case.stage, "run")
    case.marker.write_text(case.marker.read_text().replace("stage.sqlite3", "missing.db"))
    assert case.result().reason == "stage missing"


def test_all_top_level_status_fields_are_captured(case: Case) -> None:
    payload = json.loads(case.marker.read_text(encoding="utf-8"))
    payload["source_history_provenance_status"] = "VERIFIED"
    payload["authorization_state"] = "OWNER_REVIEW"
    payload["import_eligibility"] = "READY"
    case.marker.write_text(json.dumps(payload), encoding="utf-8")
    item = case.result()
    assert item.category == retire.PROVEN
    assert item.statuses == (
        "authorization_state=OWNER_REVIEW | import_eligibility=READY | "
        "source_history_provenance_status=VERIFIED | stage_status=MERGE_PENDING"
    )


@pytest.mark.parametrize("target", ["marker", "stage"])
def test_symlink_is_never_proof(case: Case, target: str) -> None:
    folder = case.scratch / "other"
    folder.mkdir()
    marker = folder / retire.PENDING
    if target == "marker":
        marker.symlink_to(case.marker)
    else:
        source = folder / "stage.sqlite3"
        source.symlink_to(case.stage)
        manifest(marker, source, "run")
    assert {item.marker: item.category for item in case.scan()[1]} == {
        marker: retire.UNKNOWN,
        case.marker: retire.PROVEN,
    }


def test_writer_lock_busy(case: Case) -> None:
    with case.lock.open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with pytest.raises(retire.Refused, match="writer lock busy"):
            case.scan()


@pytest.mark.parametrize("target", ["stage", "marker", "formal", "sidecar", "destination"])
def test_recheck_after_yes(case: Case, monkeypatch: pytest.MonkeyPatch, target: str) -> None:
    plan = case.scan()
    evidence = case.marker.with_name(retire.EVIDENCE)

    def confirm() -> None:
        if target == "marker":
            case.marker.write_bytes(b"changed")
        elif target == "sidecar":
            Path(str(case.stage) + "-wal").write_bytes(b"")
        elif target == "destination":
            evidence.write_bytes(b"keep")
        else:
            change(
                case.stage if target == "stage" else case.formal,
                "UPDATE replay_backfill_cells SET attempts=2",
            )

    monkeypatch.setattr(retire, "confirm", confirm)
    with pytest.raises(retire.Refused):
        retire.retire(case.scratch, case.formal, *plan)
    assert case.marker.is_file()
    if target == "destination":
        assert evidence.read_bytes() == b"keep"
    else:
        assert not evidence.exists()
    assert list(case.marker.parent.glob("*.proof.json")) == []


def test_terminal_confirmation_required(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)

    def answer(prompt: str) -> str:
        return reply

    reply = "y"
    monkeypatch.setattr("builtins.input", answer)
    with pytest.raises(retire.Refused):
        retire.retire(case.scratch, case.formal, *case.scan())
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    reply = "yes"
    with pytest.raises(retire.Refused):
        retire.retire(case.scratch, case.formal, *case.scan())
    assert case.marker.is_file()


def test_restore_preserves_bytes_and_proof(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(retire, "confirm", lambda: None)
    original = case.marker.read_bytes()
    evidence = case.marker.with_name(retire.EVIDENCE)
    retire.retire(case.scratch, case.formal, *case.scan())
    assert not case.marker.exists()
    assert evidence.read_bytes() == original
    (proof,) = case.marker.parent.glob("*.proof.json")
    assert "sealed-" not in proof.read_text()
    retire.restore(case.scratch, proof, execute=False)
    assert not case.marker.exists()
    retire.restore(case.scratch, proof, execute=True)
    assert case.marker.read_bytes() == original
    assert not evidence.exists()
    assert proof.is_file()


def test_restore_refuses_new_pending(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(retire, "confirm", lambda: None)
    retire.retire(case.scratch, case.formal, *case.scan())
    (proof,) = case.marker.parent.glob("*.proof.json")
    case.marker.write_bytes(b"new")
    with pytest.raises(retire.Refused):
        retire.restore(case.scratch, proof, execute=True)
    assert case.marker.read_bytes() == b"new"


def test_decisions_include_mixed_stale_and_exclude_recent(case: Case) -> None:
    folder = case.scratch / "reports"
    folder.mkdir()
    results = [case.result()]
    sizes = {
        "task": (1, 0),
        "mixed": (250, 0),
        "large": (200, 0),
        "small": (100, 1),
        "recent": (300, 7 * 86400),
    }
    for name in ("mixed", "large", "small", "recent"):
        results.append(
            retire.Result(
                case.scratch / name / retire.PENDING,
                retire.ABSENT,
                statuses="publication_state=ARCHIVED" if name == "mixed" else "state=PENDING",
                cells=3,
                strategies=2,
            )
        )
    results.append(
        retire.Result(
            case.scratch / "mixed/nested" / retire.PENDING,
            retire.PARTLY,
            statuses="import_eligibility=NOT_READY",
            cells=4,
            strategies=1,
        )
    )
    retire.report(case.scratch, results, folder, 8 * 86400, lambda file: sizes[file.name])
    with (folder / "owner-decision.csv").open(encoding="utf-8-sig") as stream:
        rows = list(csv.DictReader(stream))
    assert [row["private_bytes"] for row in rows] == ["250", "200", "100"]
    assert rows[0]["classifications"] == "NOT_IN_FORMAL | PARTLY_MERGED"
    assert rows[0]["marker_status"] == (
        "import_eligibility=NOT_READY || publication_state=ARCHIVED"
    )
    assert rows[0]["cells"] == "7"
    assert rows[0]["strategies"] == "3"
    with (folder / "markers.csv").open(encoding="utf-8-sig") as stream:
        assert len(list(csv.DictReader(stream))) == len(results)


def test_report_can_live_under_scratch_when_top_level_is_marker_free(case: Case) -> None:
    item = case.result()
    nested_output = case.scratch / "task-output" / "report"
    nested_output.mkdir(parents=True)

    retire.report(case.scratch, [item], nested_output, 1234567)

    assert {path.name for path in nested_output.iterdir()} == {
        "markers.csv",
        "owner-decision.csv",
        "summary.md",
    }


def test_unknown_private_size_is_not_reported_as_releasable(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = case.scratch / "unknown-size"
    folder.mkdir()
    (folder / "payload").write_bytes(b"data")
    decision_folder = case.scratch / "unknown-decision"
    decision_folder.mkdir()
    (decision_folder / "payload").write_bytes(b"data")

    def unsupported_private_size(_path: Path) -> int:
        raise OSError("unsupported platform")

    monkeypatch.setattr(retire, "private_size_for_path", unsupported_private_size)

    size, _latest = retire.measure(folder)
    assert size is None

    results = [
        retire.Result(
            folder / retire.PENDING,
            retire.PROVEN,
            runs=1,
            found=1,
        ),
        retire.Result(
            decision_folder / retire.PENDING,
            retire.ABSENT,
            runs=1,
            found=0,
        ),
    ]
    output = case.scratch / "report-unknown"
    output.mkdir()
    now = max(folder.stat().st_mtime, decision_folder.stat().st_mtime) + 8 * 86400
    retire.report(case.scratch, results, output, now)

    summary = (output / "summary.md").read_text(encoding="utf-8")
    assert "全部標記均已證明且私有大小可量測的資料夾 0 個" in summary
    assert "以上資料夾已量測私有大小合計 0 bytes" in summary
    assert "另有 2 個資料夾私有大小未知" in summary
    assert "## 私有大小未知 (未列入可解除標記清單)" in summary
    eligible = summary.split("## 全部標記均已證明的資料夾", 1)[1].split(
        "## 私有大小未知 (", 1
    )[0]
    unknown = summary.split("## 私有大小未知 (", 1)[1]
    assert "unknown-size" not in eligible
    assert "unknown-decision" not in eligible
    assert "unknown-size" in unknown
    assert "unknown-decision" in unknown
    with (output / "owner-decision.csv").open(encoding="utf-8-sig") as stream:
        (decision_row,) = list(csv.DictReader(stream))
    assert decision_row["private_bytes"] == "unknown"
