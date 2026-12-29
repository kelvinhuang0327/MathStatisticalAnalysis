from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Generator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from tests.msa_tool_version_support import stub_official_tool_version
from tests.support.terminal_answers import type_answer_when_prompted
from tools import msa_merge_safety, msa_merge_space, msa_space_lease
from tools.msa_repair_delta import (
    READ_SCOPE_TABLES,
    _big_lotto_selection_end,  # pyright: ignore[reportPrivateUsage]
    _prepare_run_cell_scope_index,  # pyright: ignore[reportPrivateUsage]
    capture_target_baseline,
    create_repair_delta,
    make_repair_manifest,
    record_change,
    repin_delta,
    validate_delta_schema,
)
from tools.msa_stage_full_rank import StageRank

from lottolab.application.use_cases.replay_backfill import BackfillSelection
from lottolab.infrastructure.persistence.project_database_paths import canonical_project_root
from lottolab.infrastructure.persistence.replay_backfill_lineage import (
    install_cell_lineage_schema,
    install_execution_lineage_schema,
    verify_cell_lineage_schema,
    verify_execution_lineage_schema,
)
from lottolab.infrastructure.persistence.replay_backfill_store import SQLiteBackfillStore
from lottolab.interfaces.cli import replay_backfill as replay_cli
from lottolab.interfaces.cli.replay_backfill import write_stage_merge_manifest

TOOL = Path(__file__).resolve().parents[2] / "tools" / "msa_merge.py"
HELPERS_LOADER = SourceFileLoader(
    "g1_replay_helpers", str(Path(__file__).with_name("test_replay_backfill.py"))
)
HELPERS_SPEC = importlib.util.spec_from_loader(HELPERS_LOADER.name, HELPERS_LOADER)
assert HELPERS_SPEC
helpers = importlib.util.module_from_spec(HELPERS_SPEC)
sys.modules[HELPERS_SPEC.name] = helpers
HELPERS_LOADER.exec_module(helpers)
LOADER = SourceFileLoader("msa_merge", str(TOOL))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
assert SPEC
merge = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(merge)
SCRATCH = canonical_project_root() / ".task-data" / "_scratch" / "msa-g1-tests"
pytestmark = pytest.mark.synthetic


@pytest.fixture(autouse=True)
def allow_synthetic_cli_version_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_official_tool_version(monkeypatch, merge)


@dataclass(frozen=True)
class MergeCase:
    root: Path
    source: Path
    target: Path
    manifest: Path
    database_dir: Path


def _make_safe_scratch_case_dir(scratch_root: Path, *, prefix: str = "case-") -> Path:
    for _attempt in range(32):
        candidate = Path(tempfile.mkdtemp(prefix=prefix, dir=scratch_root))
        name = candidate.name.lower()
        if "b649" not in name and "lotterynew" not in name:
            return candidate
        candidate.rmdir()
    raise RuntimeError(
        f"Could not create a safe scratch case directory after 32 attempts in {scratch_root}"
    )


def test_make_safe_scratch_case_dir_retries_reserved_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch_root = tmp_path / "scratch"
    scratch_root.mkdir()
    reserved_b649 = scratch_root / "case-fdb649m0"
    reserved_lotterynew = scratch_root / "case-lotterynew1"
    safe = scratch_root / "case-safe"
    candidates = (reserved_b649, reserved_lotterynew, safe)
    attempts = iter(candidates)

    def make_candidate(*, prefix: str, dir: str | os.PathLike[str]) -> str:
        candidate = next(attempts)
        assert candidate.name.startswith(prefix)
        assert candidate.parent == Path(dir)
        candidate.mkdir()
        return str(candidate)

    monkeypatch.setattr(tempfile, "mkdtemp", make_candidate)

    result = _make_safe_scratch_case_dir(scratch_root)

    assert result == safe
    assert not reserved_b649.exists()
    assert not reserved_lotterynew.exists()
    assert safe.is_dir()


def test_terminal_preview_accepts_registered_readonly_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "copy.sqlite3"
    with sqlite3.connect(target) as connection:
        connection.execute("CREATE TABLE synthetic (id INTEGER)")
    registered = tmp_path / "registered.sqlite3"
    registered.write_bytes(target.read_bytes())
    counter, pages, size = merge._sqlite_header_version(target)
    sidecar = Path(f"{target}.holder.json")
    holder = {
        "holder": "synthetic",
        "pid": 1,
        "created_at": "2026-12-15T00:00:00Z",
        "source_path": str(registered),
        "source_change_counter": counter,
        "source_page_count": pages,
        "source_size_bytes": size,
    }
    sidecar.write_text(json.dumps(holder))
    monkeypatch.setattr(merge, "canonical_project_root", lambda: tmp_path)
    monkeypatch.setattr(merge, "_registered_backfill_database", lambda: registered)

    def allow_scratch(_path: Path, _root: Path) -> bool:
        return True

    def verify_schema(_conn: sqlite3.Connection) -> None:
        return None

    def empty_plan(_conn: sqlite3.Connection, _path: Path) -> Any:
        return merge.TerminalEvidencePlan((), ())

    def deny_access(_path: Any, _mode: int) -> bool:
        return False

    def allow_recovery(_path: Path, _lease: Path | None) -> None:
        return None

    monkeypatch.setattr(merge, "is_project_scratch_database_boundary", allow_scratch)
    monkeypatch.setattr(merge, "verify_execution_lineage_schema", verify_schema)
    monkeypatch.setattr(merge, "plan_terminal_evidence_chains", empty_plan)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    assert merge._chain_terminal_evidence_cohorts(execute=False, clone_target=target) == 0
    writable_output = capsys.readouterr().out
    assert "Clone freshness relative to the registered database: UNKNOWN." in writable_output
    monkeypatch.setattr(merge.os, "access", deny_access)
    assert merge._chain_terminal_evidence_cohorts(execute=False, clone_target=target) == 0
    assert capsys.readouterr().out == writable_output
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before
    sidecar.unlink()
    with pytest.raises(ValueError, match="holder"):
        merge._chain_terminal_evidence_cohorts(execute=False, clone_target=target)
    sidecar.write_text("{}")
    with pytest.raises(ValueError, match="holder"):
        merge._chain_terminal_evidence_cohorts(execute=False, clone_target=target)
    sidecar.write_text(json.dumps({**holder, "released_at": "2026-12-15T01:00:00Z"}))
    with pytest.raises(ValueError, match="holder"):
        merge._chain_terminal_evidence_cohorts(execute=False, clone_target=target)
    sidecar.write_text(json.dumps({**holder, "source_size_bytes": size + 1}))
    with pytest.raises(ValueError, match="version"):
        merge._chain_terminal_evidence_cohorts(execute=False, clone_target=target)
    sidecar.write_text(json.dumps({**holder, "source_path": str(tmp_path / "other.sqlite3")}))
    with pytest.raises(ValueError, match="source"):
        merge._chain_terminal_evidence_cohorts(execute=False, clone_target=target)
    sidecar.write_text(json.dumps(holder))
    with pytest.raises(ValueError, match="registered formal database"):
        merge._chain_terminal_evidence_cohorts(execute=False, clone_target=registered)
    link = tmp_path / "linked.sqlite3"
    link.symlink_to(target)
    with pytest.raises(ValueError, match="symlink"):
        merge._chain_terminal_evidence_cohorts(execute=False, clone_target=link)
    with monkeypatch.context() as patch:

        def outside(_path: Path, _root: Path) -> bool:
            return False

        patch.setattr(merge, "is_project_scratch_database_boundary", outside)
        with pytest.raises(ValueError, match="scratch directory"):
            merge._chain_terminal_evidence_cohorts(execute=False, clone_target=target)
    with monkeypatch.context() as patch:

        def unreadable(_path: Path) -> sqlite3.Connection:
            raise PermissionError("synthetic read denied")

        patch.setattr(merge, "_readonly", unreadable)
        with pytest.raises(PermissionError, match="synthetic read denied"):
            merge._chain_terminal_evidence_cohorts(execute=False, clone_target=target)
    monkeypatch.setattr(merge, "_check_recovery_needed", allow_recovery)
    with pytest.raises(PermissionError, match="not writable"):
        merge._chain_terminal_evidence_cohorts(execute=True, clone_target=target)
    journal = Path(f"{target}-journal")
    journal.touch()
    with pytest.raises(ValueError, match="sidecars"):
        merge._chain_terminal_evidence_cohorts(execute=False, clone_target=target)
    with pytest.raises(ValueError, match="sidecars"):
        merge._chain_terminal_evidence_cohorts(execute=True, clone_target=target)


@pytest.fixture
def case(monkeypatch: pytest.MonkeyPatch) -> Generator[MergeCase]:
    SCRATCH.mkdir(parents=True, exist_ok=True)
    root = _make_safe_scratch_case_dir(SCRATCH)
    try:
        stage_dir = root / "stage"
        stage_dir.mkdir()
        source = stage_dir / "stage.sqlite3"
        target = root / "target.sqlite3"
        helpers._create_empty_backfill_database(target)
        engine, _, _ = helpers.worker(
            root, store=SQLiteBackfillStore(source), source_history_provenance_status="VERIFIED"
        )
        engine.execute(BackfillSelection(latest=2))
        manifest = stage_dir / "MERGE_PENDING.json"
        write_stage_merge_manifest(source, manifest, task_id="G1_TEST", store_commit="a" * 40)
        database_dir = root / "data" / "databases"
        database_dir.mkdir(parents=True)

        def allow_freshness(_tool_name: str, _args: Sequence[str] | None = None) -> int:
            return 0

        monkeypatch.setattr(merge, "check_main_freshness", allow_freshness)
        monkeypatch.setattr(merge, "canonical_project_root", lambda: root)
        monkeypatch.setattr(merge, "_registered_backfill_database", lambda: target)

        def verify_commit(_commit: str) -> None:
            return None

        def verify_registry(_root: Path) -> SimpleNamespace:
            return SimpleNamespace(status="OK", registry_sha256="test")

        monkeypatch.setattr(merge, "_verify_store_commit", verify_commit)
        monkeypatch.setattr(merge, "verify_registry", verify_registry)
        yield MergeCase(root, source, target, manifest, database_dir)
    finally:
        shutil.rmtree(root)


def run_interactive(
    monkeypatch: pytest.MonkeyPatch, case: MergeCase, answer: str, *extra: str
) -> int:
    master, slave = os.openpty()
    try:
        with os.fdopen(slave, "r", encoding="utf-8") as terminal, monkeypatch.context() as patch:
            type_answer_when_prompted(patch, master, (answer + "\n").encode())
            patch.setattr(sys, "stdin", terminal)
            return merge.main(["--source", str(case.source), *extra])
    finally:
        os.close(master)


def test_import_flow_audits_every_repository_file_against_merge_dependencies(
    tmp_path: Path,
) -> None:
    case_root = tmp_path / "audited-merge-case"
    stage_dir = case_root / "stage"
    stage_dir.mkdir(parents=True)
    source = stage_dir / "stage.sqlite3"
    target = case_root / "target.sqlite3"
    helpers._create_empty_backfill_database(target)
    with sqlite3.connect(target) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("BEGIN")
        install_cell_lineage_schema(connection)
        install_execution_lineage_schema(connection)
    engine, _, _ = helpers.worker(
        case_root,
        store=SQLiteBackfillStore(source),
        source_history_provenance_status="VERIFIED",
    )
    engine.execute(BackfillSelection(latest=2))
    manifest = stage_dir / "MERGE_PENDING.json"
    write_stage_merge_manifest(source, manifest, task_id="MFG1_AUDIT", store_commit="a" * 40)

    runner = tmp_path / "audited_merge_flow.py"
    runner.write_text(
        '''from __future__ import annotations
import builtins
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

repo = Path(sys.argv[1]).resolve()
project = Path(sys.argv[2]).resolve()
source = Path(sys.argv[3]).resolve()
target = Path(sys.argv[4]).resolve()
tracked = set(subprocess.check_output(["git", "ls-files"], cwd=repo, text=True).splitlines())
dependencies = json.loads(os.environ["MSA_MERGE_AUDIT_DEPENDENCIES"])
read_files: set[str] = set()

def record(event: str, args: tuple[object, ...]) -> None:
    if event != "open" or not args:
        return
    raw_path = args[0]
    if not isinstance(raw_path, (str, bytes, os.PathLike)):
        return
    mode = args[1] if len(args) > 1 else None
    if isinstance(mode, str):
        is_read = "r" in mode or "+" in mode
    elif isinstance(mode, int):
        is_read = (mode & os.O_ACCMODE) == os.O_RDONLY
    else:
        is_read = True
    if not is_read:
        return
    try:
        path = Path(os.fsdecode(raw_path)).resolve()
        relative = path.relative_to(repo).as_posix()
    except (OSError, ValueError):
        return
    if relative in tracked:
        read_files.add(relative)

sys.addaudithook(record)
from tools import msa_merge
from tools import msa_merge_space

msa_merge.check_official_tool_version = lambda *_args, **_kwargs: 0
msa_merge.check_main_freshness = lambda *_args, **_kwargs: 0
msa_merge_space.msa_space_lease.check_official_tool_version = lambda *_args, **_kwargs: 0
msa_merge_space.msa_space_lease._ALLOWED_PATH_ROOTS = (project,)
# Keep import lease checks in the flow while avoiding the macOS-only df path on CI.
msa_merge_space.msa_space_lease._read_available_bytes = lambda: 100 * 1024**3
msa_merge.canonical_project_root = lambda: project
msa_merge._registered_backfill_database = lambda: target
msa_merge.is_project_scratch_database_boundary = lambda _path, _root: True
msa_merge._resolve_stage_source = lambda path: Path(path).resolve()
msa_merge._resolve_stage_manifest_path = lambda path, _source: Path(path).resolve()
msa_merge.verify_registry = lambda _root: SimpleNamespace(status="OK", registry_sha256="test")
msa_merge._verify_store_commit = lambda _commit: None

pending_answers = []
real_input = builtins.input

def answer_after_prompt(prompt=""):
    os.write(master, pending_answers.pop())
    return real_input(prompt)

builtins.input = answer_after_prompt
check_status = msa_merge.main(["--source", str(source), "--check"])
master, slave = os.openpty()
pending_answers.append(b"y\\n")
terminal = os.fdopen(slave, "r", encoding="utf-8")
old_stdin = sys.stdin
try:
    sys.stdin = terminal
    import_status = msa_merge.main(["--source", str(source)])
finally:
    sys.stdin = old_stdin
    terminal.close()
    os.close(master)

with sqlite3.connect(target) as connection:
    run_id = connection.execute("SELECT run_id FROM replay_backfill_runs LIMIT 1").fetchone()[0]
    lottery_type = connection.execute(
        "SELECT lottery_type FROM replay_backfill_cells LIMIT 1"
    ).fetchone()[0]
master, slave = os.openpty()
pending_answers.append(b"y\\n")
terminal = os.fdopen(slave, "r", encoding="utf-8")
try:
    sys.stdin = terminal
    activation_status = msa_merge.main([
        "--activate-run", run_id, "--lottery-type", lottery_type,
        "--execute",
    ])
finally:
    sys.stdin = old_stdin
    terminal.close()
    os.close(master)
print("MSA_AUDIT_JSON=" + json.dumps({
    "statuses": [check_status, import_status, activation_status],
    "read_files": sorted(read_files),
    "dependencies": sorted(dependencies),
}, ensure_ascii=False))
''',
        encoding="utf-8",
    )
    environment = os.environ.copy()
    repo_root = Path(__file__).resolve().parents[2]
    environment["PYTHONPATH"] = str(repo_root / "src") + os.pathsep + str(repo_root)
    from tools import msa_main_freshness

    dependencies = msa_main_freshness.merge_dependency_paths(str(repo_root))
    assert dependencies is not None
    environment["MSA_MERGE_AUDIT_DEPENDENCIES"] = json.dumps(sorted(dependencies))
    result = subprocess.run(
        [
            sys.executable,
            str(runner),
            str(repo_root),
            str(case_root),
            str(source),
            str(target),
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
        env=environment,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    line = next(line for line in result.stdout.splitlines() if line.startswith("MSA_AUDIT_JSON="))
    report = json.loads(line.removeprefix("MSA_AUDIT_JSON="))
    read_files = set(report["read_files"])
    dependencies = set(report["dependencies"])
    assert report["statuses"] == [0, 0, 0], result.stdout + result.stderr
    assert {
        "config/holdout_boundaries.json",
        "config/strategy_source_parity.json",
    } <= read_files
    assert read_files <= dependencies, sorted(read_files - dependencies)
    report_path = os.environ.get("MSA_MERGE_AUDIT_REPORT")
    if report_path:
        report_payload = json.loads(
            json.dumps(
                {
                    "read_file_count": len(read_files),
                    "dependency_file_count": len(dependencies),
                    "read_files": sorted(read_files),
                    "dependency_files": sorted(dependencies),
                },
                ensure_ascii=False,
            )
        )
        Path(report_path).write_text(
            json.dumps(report_payload, ensure_ascii=False, indent=2) + "\\n",
            encoding="utf-8",
        )


def execute_database(path: Path, statements: Sequence[tuple[str, tuple[object, ...]]]) -> None:
    connection = sqlite3.connect(path)
    try:
        with connection:
            for sql, params in statements:
                connection.execute(sql, params)
    finally:
        connection.close()


def run_lineage_install_interactive(monkeypatch: pytest.MonkeyPatch, answer: str) -> int:
    master, slave = os.openpty()
    try:
        with os.fdopen(slave, "r", encoding="utf-8") as terminal, monkeypatch.context() as patch:
            type_answer_when_prompted(patch, master, (answer + "\n").encode())
            patch.setattr(sys, "stdin", terminal)
            return merge.main(["--install-lineage-schema"])
    finally:
        os.close(master)


def install_lineage_direct(target: Path, *, cell: bool, execution: bool) -> None:
    with sqlite3.connect(target) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("BEGIN IMMEDIATE")
        if cell:
            install_cell_lineage_schema(connection)
        if execution:
            install_execution_lineage_schema(connection)


def prepare_repair_delta(
    case: MergeCase,
    *,
    big_lotto_target_draw_id: str = "1000001",
) -> Path:
    with sqlite3.connect(case.target) as connection:
        connection.execute(
            "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells,created_at) "
            "VALUES (?,?,1,'2026-01-01T00:00:00Z')",
            ("G1_TEST_REPAIR", '{"state":"before"}'),
        )
        connection.execute(
            "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells,created_at) "
            "VALUES (?,?,1,'2026-01-01T00:00:00Z')",
            ("G1_TEST_BIG", '{"lottery_type":"BIG_LOTTO"}'),
        )
        connection.execute(
            "INSERT INTO replay_backfill_cells "
            "(cell_identity,lottery_type,strategy_id,strategy_version,execution_version,"
            "dataset_identity,target_draw_id,target_draw_date,execution_status,result_identity,"
            "payload_json,attempts) VALUES (?,?,?,?,?,?,?,?,?,?,?,1)",
            (
                "G1_TEST_BIG_CELL",
                "BIG_LOTTO",
                "test_strategy",
                "1",
                "1",
                "test_dataset",
                big_lotto_target_draw_id,
                "2026-01-01",
                "COMPLETE",
                "test_result",
                "{}",
            ),
        )
        connection.execute(
            "INSERT INTO replay_backfill_run_cells(run_id,cell_identity) VALUES (?,?)",
            ("G1_TEST_BIG", "G1_TEST_BIG_CELL"),
        )
        connection.execute(
            "INSERT INTO replay_backfill_tickets "
            "(cell_identity,ticket_position,main_numbers_json,special_numbers_json,"
            "main_hit_count,special_hit,prize_tier) VALUES (?,?,?,?,?,?,?)",
            ("G1_TEST_BIG_CELL", 1, "[1,2,3,4,5,6]", "[7]", 0, 0, None),
        )
        connection.execute(
            "INSERT INTO replay_backfill_tickets "
            "(cell_identity,ticket_position,main_numbers_json,special_numbers_json,"
            "main_hit_count,special_hit,prize_tier) VALUES (?,?,?,?,?,?,?)",
            ("G1_TEST_BIG_CELL", 2, "[7,8,9,10,11,12]", "[13]", 0, 0, None),
        )
    with closing(merge._readonly(case.target)) as target:
        columns = tuple(
            str(row[1]) for row in target.execute("PRAGMA table_info(replay_backfill_runs)")
        )
        values = target.execute(
            "SELECT * FROM replay_backfill_runs WHERE run_id='G1_TEST_REPAIR'"
        ).fetchone()
        schema_hash, read_scope = capture_target_baseline(
            target,
            cell_identities=("G1_TEST_BIG_CELL",),
        )
    assert values is not None
    before = dict(zip(columns, values, strict=True))
    after = {**before, "manifest_json": '{"state":"after"}'}
    delta_path = case.source.parent / "repair-delta.sqlite3"
    delta = create_repair_delta(delta_path)
    try:
        record_change(
            delta,
            table_name="replay_backfill_runs",
            key={"run_id": "G1_TEST_REPAIR"},
            operation="UPDATE",
            before_row=before,
            after_row=after,
            reason="synthetic merge integration test",
        )
        with closing(merge._readonly(case.target)) as target:
            cell_columns = tuple(
                str(row[1]) for row in target.execute("PRAGMA table_info(replay_backfill_cells)")
            )
            cell_values = target.execute(
                "SELECT * FROM replay_backfill_cells WHERE cell_identity='G1_TEST_BIG_CELL'"
            ).fetchone()
            assert cell_values is not None
            before_cell = dict(zip(cell_columns, cell_values, strict=True))
            after_cell = {**before_cell, "payload_json": '{"state":"after"}'}
            record_change(
                delta,
                table_name="replay_backfill_cells",
                key={"cell_identity": "G1_TEST_BIG_CELL"},
                operation="UPDATE",
                before_row=before_cell,
                after_row=after_cell,
                reason="synthetic repair-cell scope",
            )
            run_cell = target.execute(
                "SELECT run_id,cell_identity FROM replay_backfill_run_cells "
                "WHERE cell_identity='G1_TEST_BIG_CELL'"
            ).fetchone()
            assert run_cell is not None
            before_run_cell = {"run_id": str(run_cell[0]), "cell_identity": str(run_cell[1])}
            record_change(
                delta,
                table_name="replay_backfill_run_cells",
                key=before_run_cell,
                operation="DELETE",
                before_row=before_run_cell,
                after_row=None,
                reason="synthetic repair membership scope",
            )
            if int(big_lotto_target_draw_id) <= _big_lotto_selection_end():
                ticket = target.execute(
                    "SELECT * FROM replay_backfill_tickets WHERE cell_identity='G1_TEST_BIG_CELL'"
                ).fetchone()
                assert ticket is not None
                ticket_columns = tuple(
                    str(row[1])
                    for row in target.execute("PRAGMA table_info(replay_backfill_tickets)")
                )
                before_ticket = dict(zip(ticket_columns, ticket, strict=True))
                after_ticket = {**before_ticket, "main_hit_count": 2}
                record_change(
                    delta,
                    table_name="replay_backfill_tickets",
                    key={"cell_identity": "G1_TEST_BIG_CELL", "ticket_position": 1},
                    operation="UPDATE",
                    before_row=before_ticket,
                    after_row=after_ticket,
                    reason="synthetic repair-ticket scope",
                )
        delta.commit()
        row_count, counts = validate_delta_schema(delta)
    finally:
        delta.close()
    target_hash = merge._sha256(case.target)
    delta_hash = merge._sha256(delta_path)
    manifest = make_repair_manifest(
        source=delta_path,
        task_id="G1_TEST_REPAIR",
        target_sha256=target_hash,
        source_sha256=delta_hash,
        changed_rows=row_count,
        table_rows=dict(counts),
        target_schema_sha256=schema_hash,
        read_scope_sha256=read_scope,
    )
    (delta_path.parent / "MERGE_PENDING.json").write_text(
        json.dumps(json.loads(json.dumps(manifest)), sort_keys=True, separators=(",", ":")),
        encoding="utf-8",
    )
    return delta_path


def add_other_lottery_write(case: MergeCase, suffix: str) -> tuple[str, str]:
    before_hash = merge._sha256(case.target)
    run_id = f"G1_TEST_539_{suffix}"
    cell_identity = f"G1_TEST_539_CELL_{suffix}"
    with sqlite3.connect(case.target) as connection:
        connection.execute(
            "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells,created_at) "
            "VALUES (?,?,1,'2026-01-02T00:00:00Z')",
            (run_id, '{"lottery_type":"DAILY_539"}'),
        )
        connection.execute(
            "INSERT INTO replay_backfill_cells "
            "(cell_identity,lottery_type,strategy_id,strategy_version,execution_version,"
            "dataset_identity,target_draw_id,target_draw_date,execution_status,result_identity,"
            "payload_json,attempts) VALUES (?,?,?,?,?,?,?,?,?,?,?,1)",
            (
                cell_identity,
                "DAILY_539",
                "test_539_strategy",
                "1",
                "1",
                "test_539_dataset",
                f"539{suffix}",
                "2026-01-02",
                "COMPLETE",
                f"test_539_result_{suffix}",
                "{}",
            ),
        )
        connection.execute(
            "INSERT INTO replay_backfill_run_cells(run_id,cell_identity) VALUES (?,?)",
            (run_id, cell_identity),
        )
    after_hash = merge._sha256(case.target)
    record = {
        "time_utc": f"2026-01-02T00:00:0{suffix}Z",
        "operation": "synthetic_other_lottery_write",
        "target": str(case.target.resolve()),
        "before_sha256": before_hash,
        "after_sha256": after_hash,
    }
    with (case.database_dir / "MERGE_CHANGELOG.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n")
    return before_hash, after_hash


def add_other_big_lotto_execution(case: MergeCase) -> tuple[str, str]:
    before_hash = merge._sha256(case.target)
    run_id = "G1_TEST_BIG_B152"
    cell_identity = "G1_TEST_BIG_B152_CELL"
    with sqlite3.connect(case.target) as connection:
        connection.execute(
            "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells,created_at) "
            "VALUES (?,?,1,'2026-01-02T00:00:00Z')",
            (run_id, '{"lottery_type":"BIG_LOTTO","execution_version":"B152"}'),
        )
        connection.execute(
            "INSERT INTO replay_backfill_cells "
            "(cell_identity,lottery_type,strategy_id,strategy_version,execution_version,"
            "dataset_identity,target_draw_id,target_draw_date,execution_status,result_identity,"
            "payload_json,attempts) VALUES (?,?,?,?,?,?,?,?,?,?,?,1)",
            (
                cell_identity,
                "BIG_LOTTO",
                "test_strategy_b152",
                "1",
                "B152",
                "test_dataset_b152",
                "1000001",
                "2026-01-02",
                "COMPLETE",
                "test_result_b152",
                "{}",
            ),
        )
        connection.execute(
            "INSERT INTO replay_backfill_run_cells(run_id,cell_identity) VALUES (?,?)",
            (run_id, cell_identity),
        )
        connection.execute(
            "INSERT INTO replay_backfill_tickets "
            "(cell_identity,ticket_position,main_numbers_json,special_numbers_json,"
            "main_hit_count,special_hit,prize_tier) VALUES (?,?,?,?,?,?,?)",
            (cell_identity, 1, "[1,2,3,4,5,6]", "[7]", 0, 0, None),
        )
    after_hash = merge._sha256(case.target)
    record = {
        "time_utc": "2026-01-02T00:00:04Z",
        "operation": "synthetic_other_big_lotto_execution_write",
        "target": str(case.target.resolve()),
        "before_sha256": before_hash,
        "after_sha256": after_hash,
    }
    with (case.database_dir / "MERGE_CHANGELOG.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n")
    return before_hash, after_hash


def run_repair_interactive(
    monkeypatch: pytest.MonkeyPatch,
    source: Path,
    answer: str,
) -> int:
    master, slave = os.openpty()
    try:
        with os.fdopen(slave, "r", encoding="utf-8") as terminal, monkeypatch.context() as patch:
            type_answer_when_prompted(patch, master, (answer + "\n").encode())
            patch.setattr(sys, "stdin", terminal)
            return merge.main(["--source", str(source)])
    finally:
        os.close(master)


def master_snapshot(target: Path) -> tuple[tuple[str, str, str, str], ...]:
    with sqlite3.connect(target.as_uri() + "?mode=ro", uri=True) as connection:
        connection.execute("PRAGMA query_only=ON")
        return merge._master_snapshot(connection)


def basic_rows(target: Path) -> dict[str, int]:
    with sqlite3.connect(target.as_uri() + "?mode=ro", uri=True) as connection:
        connection.execute("PRAGMA query_only=ON")
        return merge._basic_table_rows(connection)


def test_non_tty_rejected_before_any_database_access(case: MergeCase) -> None:
    before = case.target.read_bytes()
    completed = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            "from tools import msa_merge; "
            "msa_merge.check_official_tool_version = lambda *args, **kwargs: 0; "
            "raise SystemExit(msa_merge.main())",
            "--source",
            str(case.source),
        ],
        input="y\n",
        text=True,
        capture_output=True,
        check=False,
    )
    assert completed.returncode != 0
    assert "interactive terminal" in completed.stderr
    assert case.target.read_bytes() == before
    assert not (case.database_dir / "backups").exists()


def test_existing_chain_extension_mode_is_exclusive_with_chain_creation() -> None:
    with pytest.raises(SystemExit) as error:
        merge.main(["--extend-existing-chains", "--chain-multi-version-cohorts"])
    assert error.value.code == 2


def test_non_tty_rejection_runs_before_the_freshness_check(
    monkeypatch: pytest.MonkeyPatch, case: MergeCase, capsys: pytest.CaptureFixture[str]
) -> None:
    def stale_checkout(_tool_name: str, _args: Sequence[str] | None = None) -> int:
        raise AssertionError("freshness must not run before the terminal check")

    monkeypatch.setattr(merge, "check_main_freshness", stale_checkout)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    before = case.target.read_bytes()
    assert merge.main(["--source", str(case.source)]) == 1
    assert "interactive terminal" in capsys.readouterr().err
    assert case.target.read_bytes() == before


def test_no_confirmation_no_backup(monkeypatch: pytest.MonkeyPatch, case: MergeCase) -> None:
    before = case.target.read_bytes()
    assert run_interactive(monkeypatch, case, "n") != 0
    assert case.target.read_bytes() == before
    assert case.source.exists() and case.manifest.exists()
    assert not (case.database_dir / "backups").exists()


@pytest.mark.parametrize("answer", ["n", "", "Y"])
def test_non_exact_y_confirmation_keeps_database_hash(
    monkeypatch: pytest.MonkeyPatch, case: MergeCase, answer: str
) -> None:
    before_hash = merge._sha256(case.target)

    assert run_interactive(monkeypatch, case, answer) == 1

    assert merge._sha256(case.target) == before_hash
    assert not (case.database_dir / "backups").exists()
    assert not (case.database_dir / "MERGE_CHANGELOG.jsonl").exists()


def test_repair_delta_repin_after_unrelated_lottery_write_then_apply(
    monkeypatch: pytest.MonkeyPatch,
    case: MergeCase,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = prepare_repair_delta(case)
    manifest_path = source.parent / "MERGE_PENDING.json"
    old_hash = merge._sha256(case.target)
    before, after = add_other_lottery_write(case, "1")
    assert before == old_hash

    result = repin_delta(
        source,
        target_path=case.target,
        changelog_path=case.database_dir / "MERGE_CHANGELOG.jsonl",
    )
    assert result["old_target_sha256"] == old_hash
    assert result["new_target_sha256"] == after
    assert result["merge_changelog_entries_between_baselines"] == 1
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["target_sha256"] == after
    assert manifest["repin_history"][-1]["old_target_sha256"] == old_hash
    assert manifest["repin_history"][-1]["merge_changelog_entries_between_baselines"] == 1

    assert merge.main(["--source", str(source), "--check"]) == 0
    capsys.readouterr()
    assert run_repair_interactive(monkeypatch, source, "y") == 0
    repair_before_hash = after
    repair_record = json.loads(
        (case.database_dir / "MERGE_CHANGELOG.jsonl").read_text(encoding="utf-8").splitlines()[-1]
    )
    assert repair_record["operation"] == "replay_repair_delta"
    assert repair_record["before_sha256"] == repair_before_hash
    assert repair_record["after_sha256"] == merge._sha256(case.target)
    with closing(merge._readonly(case.target)) as connection:
        row = connection.execute(
            "SELECT manifest_json FROM replay_backfill_runs WHERE run_id='G1_TEST_REPAIR'"
        ).fetchone()
    assert row == ('{"state":"after"}',)


def test_repair_delta_repin_allows_new_big_lotto_execution_outside_delta(
    case: MergeCase,
) -> None:
    source = prepare_repair_delta(case)
    before, after = add_other_big_lotto_execution(case)
    assert before != after

    result = repin_delta(
        source,
        target_path=case.target,
        changelog_path=case.database_dir / "MERGE_CHANGELOG.jsonl",
    )

    assert result["old_target_sha256"] == before
    assert result["new_target_sha256"] == after
    assert result["merge_changelog_entries_between_baselines"] == 1


def test_repair_delta_scope_can_reconstruct_preimage_after_candidate_updates(
    case: MergeCase,
) -> None:
    source = prepare_repair_delta(case)
    manifest = json.loads((source.parent / "MERGE_PENDING.json").read_text(encoding="utf-8"))
    candidate = sqlite3.connect(":memory:")
    delta = sqlite3.connect(source)
    try:
        with sqlite3.connect(case.target) as original:
            original.backup(candidate)
        candidate.execute(
            "UPDATE replay_backfill_tickets SET main_hit_count=2 "
            "WHERE cell_identity=? AND ticket_position=1",
            ("G1_TEST_BIG_CELL",),
        )
        candidate.execute(
            "UPDATE replay_backfill_cells SET payload_json=? WHERE cell_identity=?",
            ('{"state":"after"}', "G1_TEST_BIG_CELL"),
        )
        candidate.execute(
            "DELETE FROM replay_backfill_run_cells WHERE cell_identity=?",
            ("G1_TEST_BIG_CELL",),
        )
        _schema, reconstructed_scope = capture_target_baseline(
            candidate,
            repair_delta=delta,
            use_delta_before_images=True,
        )
    finally:
        delta.close()
        candidate.close()

    assert reconstructed_scope == manifest["read_scope_sha256"]


def test_repair_delta_repin_rejects_changed_touched_row_without_manifest_write(
    case: MergeCase,
) -> None:
    source = prepare_repair_delta(case)
    manifest_path = source.parent / "MERGE_PENDING.json"
    manifest_before = manifest_path.read_bytes()
    execute_database(
        case.target,
        [
            (
                "UPDATE replay_backfill_runs SET manifest_json=? WHERE run_id=?",
                ('{"state":"changed"}', "G1_TEST_REPAIR"),
            )
        ],
    )

    with pytest.raises(ValueError, match="target row changed since repair was prepared"):
        repin_delta(
            source,
            target_path=case.target,
            changelog_path=case.database_dir / "MERGE_CHANGELOG.jsonl",
        )
    assert manifest_path.read_bytes() == manifest_before


def test_repair_delta_repin_rejects_changed_big_lotto_tickets_without_manifest_write(
    case: MergeCase,
) -> None:
    source = prepare_repair_delta(case)
    manifest_path = source.parent / "MERGE_PENDING.json"
    manifest_before = manifest_path.read_bytes()
    execute_database(
        case.target,
        [
            (
                "UPDATE replay_backfill_tickets SET main_hit_count=1 "
                "WHERE cell_identity=? AND ticket_position=2",
                ("G1_TEST_BIG_CELL",),
            )
        ],
    )

    with pytest.raises(ValueError, match="read scope replay_backfill_tickets"):
        repin_delta(
            source,
            target_path=case.target,
            changelog_path=case.database_dir / "MERGE_CHANGELOG.jsonl",
        )
    assert manifest_path.read_bytes() == manifest_before


def test_repair_delta_repin_read_scope_stops_at_experiment_selection_end(
    case: MergeCase,
) -> None:
    source = prepare_repair_delta(case, big_lotto_target_draw_id="999999999")
    manifest_path = source.parent / "MERGE_PENDING.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    ticket_scope = manifest["read_scope_sha256"]["replay_backfill_tickets"]
    assert ticket_scope["selection_end"] < 999999999
    before_hash = merge._sha256(case.target)
    with sqlite3.connect(case.target) as connection:
        connection.execute(
            "UPDATE replay_backfill_tickets SET main_hit_count=1 WHERE cell_identity=?",
            ("G1_TEST_BIG_CELL",),
        )
    after_hash = merge._sha256(case.target)
    with (case.database_dir / "MERGE_CHANGELOG.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(
            json.dumps(
                {
                    "time_utc": "2026-01-02T00:00:02Z",
                    "operation": "synthetic_future_big_lotto_write",
                    "target": str(case.target.resolve()),
                    "before_sha256": before_hash,
                    "after_sha256": after_hash,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            + "\n"
        )

    result = repin_delta(
        source,
        target_path=case.target,
        changelog_path=case.database_dir / "MERGE_CHANGELOG.jsonl",
    )
    assert result["new_target_sha256"] == after_hash
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["target_sha256"] == after_hash


def test_read_scope_fingerprints_cover_only_delta_cells_and_count_rows(
    case: MergeCase,
) -> None:
    source = prepare_repair_delta(case)
    manifest = json.loads((source.parent / "MERGE_PENDING.json").read_text(encoding="utf-8"))
    scope = manifest["read_scope_sha256"]
    assert set(scope) == set(READ_SCOPE_TABLES)
    assert scope["replay_backfill_tickets"]["rows"] == 2
    assert scope["replay_backfill_run_cells"]["rows"] == 1


def test_run_cell_scope_lookup_uses_temporary_cell_identity_index(case: MergeCase) -> None:
    with closing(merge._readonly(case.target)) as target:
        index = _prepare_run_cell_scope_index(target, ())
    try:
        plan = index.execute(
            "EXPLAIN QUERY PLAN SELECT run_id,cell_identity FROM scoped_run_cells "
            "INDEXED BY scoped_run_cells_by_cell WHERE cell_identity=? "
            "ORDER BY run_id,cell_identity",
            ("G1_TEST_BIG_CELL",),
        ).fetchall()
        descriptions = [str(row[3]).upper() for row in plan]
        assert any("SEARCH SCOPED_RUN_CELLS USING COVERING INDEX" in item for item in descriptions)
    finally:
        index.close()


def test_repair_delta_repin_rejects_schema_change_without_manifest_write(case: MergeCase) -> None:
    source = prepare_repair_delta(case)
    manifest_path = source.parent / "MERGE_PENDING.json"
    manifest_before = manifest_path.read_bytes()
    execute_database(
        case.target,
        [("CREATE TABLE unrelated_schema_change(id INTEGER PRIMARY KEY)", ())],
    )

    with pytest.raises(ValueError, match="schema:"):
        repin_delta(
            source,
            target_path=case.target,
            changelog_path=case.database_dir / "MERGE_CHANGELOG.jsonl",
        )
    assert manifest_path.read_bytes() == manifest_before


def test_msa_merge_still_rejects_target_write_after_repin(
    case: MergeCase,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = prepare_repair_delta(case)
    add_other_lottery_write(case, "1")
    repin_delta(
        source,
        target_path=case.target,
        changelog_path=case.database_dir / "MERGE_CHANGELOG.jsonl",
    )
    add_other_lottery_write(case, "2")

    assert merge.main(["--source", str(source), "--check"]) == 1
    assert "target SHA-256 differs from the pinned repair base" in capsys.readouterr().err


def test_install_lineage_schema_installs_both_layers_and_preserves_base_data(
    monkeypatch: pytest.MonkeyPatch, case: MergeCase
) -> None:
    before_bytes = case.target.read_bytes()
    before_hash = hashlib.sha256(before_bytes).hexdigest()
    before_rows = basic_rows(case.target)
    before_objects = master_snapshot(case.target)

    assert run_lineage_install_interactive(monkeypatch, "y") == 0

    after_hash = hashlib.sha256(case.target.read_bytes()).hexdigest()
    after_objects = master_snapshot(case.target)
    assert after_hash != before_hash
    assert basic_rows(case.target) == before_rows
    with sqlite3.connect(case.target.as_uri() + "?mode=ro", uri=True) as connection:
        connection.execute("PRAGMA query_only=ON")
        verify_cell_lineage_schema(connection)
        verify_execution_lineage_schema(connection)

    added = set(after_objects) - set(before_objects)
    named_added = {row for row in added if not row[1].startswith("sqlite_")}
    assert {row[0] for row in named_added} == {"table", "index", "trigger"}
    assert sum(row[0] == "table" for row in named_added) == 4
    assert sum(row[0] == "index" for row in named_added) == 8
    assert sum(row[0] == "trigger" for row in named_added) == 9
    assert sum(row[1].startswith("sqlite_autoindex_") for row in added) == 2

    before_non_lineage = {
        (name, digest)
        for _, name, table_name, digest in before_objects
        if not merge._has_lineage_identity(name, table_name)
    }
    after_non_lineage = {
        (name, digest)
        for _, name, table_name, digest in after_objects
        if not merge._has_lineage_identity(name, table_name)
    }
    assert after_non_lineage == before_non_lineage

    backups = list((case.database_dir / "backups").iterdir())
    assert len(backups) == 1
    assert backups[0].read_bytes() == before_bytes
    record = json.loads((case.database_dir / "MERGE_CHANGELOG.jsonl").read_text().splitlines()[0])
    assert record["operation"] == "install_lineage_schema"
    assert record["before_sha256"] == before_hash
    assert record["after_sha256"] == after_hash
    assert record["installed_layers"] == ["cell", "execution"]
    assert record["basic_table_rows_unchanged"] is True
    assert record["non_lineage_objects_unchanged"] is True


def test_install_lineage_schema_only_fills_missing_execution_layer(
    monkeypatch: pytest.MonkeyPatch, case: MergeCase
) -> None:
    install_lineage_direct(case.target, cell=True, execution=False)
    with sqlite3.connect(case.target.as_uri() + "?mode=ro", uri=True) as connection:
        connection.execute("PRAGMA query_only=ON")
        verify_cell_lineage_schema(connection)
    before_objects = master_snapshot(case.target)

    assert run_lineage_install_interactive(monkeypatch, "y") == 0

    after_objects = master_snapshot(case.target)
    added_names = {row[1] for row in set(after_objects) - set(before_objects)}
    assert added_names == {
        "replay_backfill_execution_lineage_schema",
        "replay_backfill_execution_lineage",
        "replay_backfill_execution_lineage_one_activation",
        "replay_backfill_execution_lineage_one_successor",
        "replay_backfill_execution_lineage_one_predecessor",
        "replay_backfill_execution_lineage_by_replacement",
        "replay_backfill_execution_lineage_activation_root_before_insert",
        "replay_backfill_execution_lineage_no_activated_replacement_before_insert",
        "replay_backfill_execution_lineage_immutable_update",
        "replay_backfill_execution_lineage_immutable_delete",
        "sqlite_autoindex_replay_backfill_execution_lineage_1",
    }
    with sqlite3.connect(case.target.as_uri() + "?mode=ro", uri=True) as connection:
        connection.execute("PRAGMA query_only=ON")
        verify_execution_lineage_schema(connection)
    record = json.loads((case.database_dir / "MERGE_CHANGELOG.jsonl").read_text().splitlines()[0])
    assert record["installed_layers"] == ["execution"]


@pytest.mark.parametrize(
    ("state", "expected_status"),
    [("none", "none"), ("cell", "cell"), ("complete", "complete")],
)
def test_lineage_check_is_read_only_for_all_schema_states(
    case: MergeCase,
    capsys: pytest.CaptureFixture[str],
    state: str,
    expected_status: str,
) -> None:
    if state == "cell":
        install_lineage_direct(case.target, cell=True, execution=False)
    elif state == "complete":
        install_lineage_direct(case.target, cell=True, execution=True)
    before = case.target.read_bytes()

    assert merge.main(["--install-lineage-schema", "--check"]) == 0

    output = capsys.readouterr().out
    assert f"Lineage status: {expected_status}" in output
    assert "Target size:" in output and "Free space:" in output
    assert "PASS space:" in output
    if state != "complete":
        assert "0 * 2 + 2 GiB = 2147483648 bytes" in output
    assert "不會改動任何資料列" in output
    if state == "cell":
        assert "Install layers: execution" in output
    if state == "complete":
        assert "已安裝" in output
        assert "只會新增必要的 lineage schema marker rows" not in output
    assert case.target.read_bytes() == before
    assert not (case.database_dir / "backups").exists()
    assert not (case.database_dir / "locks" / f"{case.target.name}.lease.json").exists()


def test_partial_lineage_schema_is_rejected_without_writing(
    case: MergeCase, capsys: pytest.CaptureFixture[str]
) -> None:
    with sqlite3.connect(case.target) as connection:
        connection.execute(
            "CREATE TABLE replay_backfill_lineage_schema(version INTEGER PRIMARY KEY)"
        )
    before = case.target.read_bytes()

    assert merge.main(["--install-lineage-schema", "--check"]) == 1

    assert "unsupported or incomplete replay lineage schema" in capsys.readouterr().err
    assert case.target.read_bytes() == before
    assert not (case.database_dir / "backups").exists()
    assert not (case.database_dir / "locks" / f"{case.target.name}.lease.json").exists()


def test_lineage_install_rejects_non_interactive_stdin_without_writing(
    monkeypatch: pytest.MonkeyPatch, case: MergeCase, capsys: pytest.CaptureFixture[str]
) -> None:
    before = case.target.read_bytes()
    monkeypatch.setattr(sys, "stdin", io.StringIO("y\n"))

    assert merge.main(["--install-lineage-schema"]) == 1

    assert "interactive terminal confirmation is required" in capsys.readouterr().err
    assert case.target.read_bytes() == before
    assert not (case.database_dir / "backups").exists()
    assert not (case.database_dir / "locks" / f"{case.target.name}.lease.json").exists()


def test_lineage_install_cancelled_without_exact_y_has_no_writes(
    monkeypatch: pytest.MonkeyPatch, case: MergeCase, capsys: pytest.CaptureFixture[str]
) -> None:
    before = case.target.read_bytes()

    assert run_lineage_install_interactive(monkeypatch, "yes") == 1

    assert "Cancelled" in capsys.readouterr().out
    assert case.target.read_bytes() == before
    assert not (case.database_dir / "backups").exists()
    assert not (case.database_dir / "locks" / f"{case.target.name}.lease.json").exists()


def test_low_space_refuses_lineage_install_before_backup(
    monkeypatch: pytest.MonkeyPatch, case: MergeCase, capsys: pytest.CaptureFixture[str]
) -> None:
    before = case.target.read_bytes()

    def no_space(_path: str | os.PathLike[str]) -> SimpleNamespace:
        return SimpleNamespace(total=1, used=1, free=0)

    monkeypatch.setattr(merge.shutil, "disk_usage", no_space)

    assert run_lineage_install_interactive(monkeypatch, "y") == 1

    assert "insufficient space for clone-backed lineage installation" in capsys.readouterr().err
    assert case.target.read_bytes() == before
    assert not (case.database_dir / "backups").exists()
    assert not (case.database_dir / "locks" / f"{case.target.name}.lease.json").exists()


def test_execution_install_failure_restores_exact_original_bytes(
    monkeypatch: pytest.MonkeyPatch, case: MergeCase, capsys: pytest.CaptureFixture[str]
) -> None:
    before = case.target.read_bytes()
    before_hash = hashlib.sha256(before).hexdigest()
    original_install = merge.install_execution_lineage_schema

    def install_then_fail(connection: sqlite3.Connection) -> bool:
        original_install(connection)
        raise RuntimeError("injected execution layer failure")

    monkeypatch.setattr(merge, "install_execution_lineage_schema", install_then_fail)

    assert run_lineage_install_interactive(monkeypatch, "y") == 1

    assert "injected execution layer failure" in capsys.readouterr().err
    restored = case.target.read_bytes()
    assert hashlib.sha256(restored).hexdigest() == before_hash
    assert restored == before
    backups = list((case.database_dir / "backups").iterdir())
    assert len(backups) == 1
    assert backups[0].read_bytes() == before
    assert not (case.database_dir / "MERGE_CHANGELOG.jsonl").exists()


def test_official_ranking_snapshot_no_longer_fails_after_lineage_install(
    monkeypatch: pytest.MonkeyPatch, case: MergeCase
) -> None:
    store = SQLiteBackfillStore(case.target, read_only=True)
    with (
        pytest.raises(ValueError, match="cell lineage schema is not fully installed"),
        store.official_ranking_snapshot("BIG_LOTTO"),
    ):
        pass

    assert run_lineage_install_interactive(monkeypatch, "y") == 0

    with store.official_ranking_snapshot("BIG_LOTTO") as (targets, cells, resolutions):
        assert targets == []
        assert list(cells) == []
        assert resolutions == ()


def test_merge_backup_readback_cleanup_and_log(
    monkeypatch: pytest.MonkeyPatch, case: MergeCase
) -> None:
    before = case.target.read_bytes()
    manifest = json.loads(case.manifest.read_text())
    original_readback = merge._readback
    observed: list[bool] = []

    def check_readback(*args: Any) -> None:
        original_readback(*args)
        observed.append(True)

    monkeypatch.setattr(merge, "_readback", check_readback)
    assert run_interactive(monkeypatch, case, "y") == 0
    backups = list((case.database_dir / "backups").iterdir())
    assert len(backups) == 1
    assert backups[0].read_bytes() == before
    assert observed == [True]
    assert not case.source.exists() and not case.manifest.exists()
    lines = (case.database_dir / "MERGE_CHANGELOG.jsonl").read_text().splitlines()
    assert len(lines) == 1
    log = json.loads(lines[0])
    assert log["before_sha256"] == hashlib.sha256(before).hexdigest()
    assert log["after_sha256"] == merge._sha256(case.target)
    assert log["run_ids"] == manifest["run_ids"]
    assert log["counts"]["added_rows"]["replay_backfill_cells"] == 2
    assert (
        SQLiteBackfillStore(case.target, read_only=True).summary(manifest["run_ids"][0])[
            "processed_cells"
        ]
        == 2
    )


def test_owner_status_wrapper_preserves_successful_import_output_and_data(
    monkeypatch: pytest.MonkeyPatch, case: MergeCase, capsys: pytest.CaptureFixture[str]
) -> None:
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> FixedDateTime:
            return cls(2026, 12, 28, 12, 0, 0, tzinfo=tz)

    def table_snapshot(database: Path) -> tuple[tuple[str, tuple[tuple[object, ...], ...]], ...]:
        with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as connection:
            table_names = tuple(
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
                )
            )
            return tuple(
                (
                    name,
                    tuple(connection.execute(f'SELECT * FROM "{name}" ORDER BY rowid')),
                )
                for name in table_names
            )

    def run_wrapped() -> int:
        master, slave = os.openpty()
        try:
            with (
                os.fdopen(slave, "r", encoding="utf-8") as terminal,
                monkeypatch.context() as patch,
            ):
                type_answer_when_prompted(patch, master, b"y\n")
                patch.setattr(sys, "stdin", terminal)
                return merge.main(["--source", str(case.source), "--execute"])
        finally:
            os.close(master)

    def fixed_usage(_path: str | os.PathLike[str]) -> Any:
        return SimpleNamespace(total=10_000_000_000, used=0, free=10_000_000_000)

    monkeypatch.setattr(merge, "datetime", FixedDateTime)
    monkeypatch.setattr(merge.uuid, "uuid4", lambda: merge.uuid.UUID(int=1))
    monkeypatch.setattr(merge.shutil, "disk_usage", fixed_usage)
    initial_target = case.target.read_bytes()
    initial_source = case.source.read_bytes()
    initial_manifest = case.manifest.read_bytes()
    assert run_interactive(monkeypatch, case, "y", "--execute") == 0
    baseline_output = capsys.readouterr().out
    baseline_database_bytes = case.target.read_bytes()
    baseline_changelog_bytes = (
        case.database_dir / "MERGE_CHANGELOG.jsonl"
    ).read_bytes()
    baseline_tables = table_snapshot(case.target)
    baseline_change = json.loads(
        (case.database_dir / "MERGE_CHANGELOG.jsonl").read_text(encoding="utf-8").splitlines()[0]
    )

    case.target.write_bytes(initial_target)
    case.source.write_bytes(initial_source)
    case.manifest.write_bytes(initial_manifest)
    (case.database_dir / "MERGE_CHANGELOG.jsonl").unlink()
    shutil.rmtree(case.database_dir / "backups", ignore_errors=True)

    def no_idle_sleep(_pid: int) -> bool:
        return False

    def no_notification(_message: str) -> None:
        return None

    monkeypatch.setattr(merge, "prevent_idle_sleep", no_idle_sleep)
    monkeypatch.setattr(merge, "send_macos_notification", no_notification)
    monkeypatch.setattr(merge.msa_merge_runtime, "send_macos_notification", no_notification)
    monkeypatch.setattr(merge, "_owner_cli_execution", True)
    assert run_wrapped() == 0
    wrapped_output = capsys.readouterr().out
    wrapped_tables = table_snapshot(case.target)
    wrapped_database_bytes = case.target.read_bytes()
    wrapped_changelog_bytes = (
        case.database_dir / "MERGE_CHANGELOG.jsonl"
    ).read_bytes()
    wrapped_change = json.loads(
        (case.database_dir / "MERGE_CHANGELOG.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()[0]
    )

    assert wrapped_output == baseline_output
    assert wrapped_database_bytes == baseline_database_bytes
    assert wrapped_changelog_bytes == baseline_changelog_bytes
    assert wrapped_tables == baseline_tables
    for key in ("recorded_at", "completed_at", "created_at", "run_uuid"):
        baseline_change.pop(key, None)
        wrapped_change.pop(key, None)
    assert wrapped_change == baseline_change


def test_occupied_lease_rejected_immediately(
    monkeypatch: pytest.MonkeyPatch, case: MergeCase, capsys: pytest.CaptureFixture[str]
) -> None:
    locks = case.database_dir / "locks"
    locks.mkdir()
    (locks / f"{case.target.name}.lease.json").write_text('{"task_id":"other"}')
    before = case.target.read_bytes()
    start = time.monotonic()
    assert run_interactive(monkeypatch, case, "y") != 0
    assert time.monotonic() - start < 2
    assert "WAITING_ON_LEASE" in capsys.readouterr().err
    assert case.target.read_bytes() == before
    assert not (case.database_dir / "backups").exists()


def test_readback_failure_restores_exact_bytes(
    monkeypatch: pytest.MonkeyPatch, case: MergeCase
) -> None:
    before = case.target.read_bytes()
    before_hash = hashlib.sha256(before).hexdigest()
    original_create_backup = merge.create_backup
    backup_artifacts: list[msa_merge_safety.BackupArtifact] = []

    def copy_clone(source: Path, destination: Path) -> None:
        shutil.copyfile(source, destination)

    def force_clone(
        target: Path, backup: Path, *, workload_bytes: int, integrity_evidence: Any = None
    ) -> msa_merge_safety.BackupArtifact:
        artifact = original_create_backup(
            target,
            backup,
            workload_bytes=workload_bytes,
            clonefile=copy_clone,
            integrity_evidence=integrity_evidence,
        )
        backup_artifacts.append(artifact)
        return artifact

    monkeypatch.setattr(merge, "create_backup", force_clone)

    def fail(*args: Any) -> None:
        raise ValueError("injected readback mismatch")

    monkeypatch.setattr(merge, "_readback", fail)
    assert run_interactive(monkeypatch, case, "y") != 0
    assert case.target.read_bytes() == before
    assert hashlib.sha256(case.target.read_bytes()).hexdigest() == before_hash
    assert case.source.exists() and case.manifest.exists()
    assert not (case.database_dir / "MERGE_CHANGELOG.jsonl").exists()
    backups = list((case.database_dir / "backups").iterdir())
    assert len(backups) == 1
    assert backups[0].read_bytes() == before
    assert backup_artifacts[0].kind == "apfs_clone"


def test_no_confirmation_bypass_flag(case: MergeCase) -> None:
    completed = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            "from tools import msa_merge; "
            "msa_merge.check_official_tool_version = lambda *args, **kwargs: 0; "
            "raise SystemExit(msa_merge.main())",
            "--source",
            str(case.source),
            "--yes",
        ],
        input="y\n",
        text=True,
        capture_output=True,
        check=False,
    )
    assert completed.returncode != 0
    assert "unrecognized arguments" in completed.stderr


def test_cli_requires_exactly_one_mode_and_allows_source_preflight(
    case: MergeCase, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as both_modes:
        merge.main(["--source", str(case.source), "--install-lineage-schema"])
    assert both_modes.value.code == 2
    assert "not allowed with argument" in capsys.readouterr().err

    assert merge.main(["--source", str(case.source), "--check"]) == 0
    output = capsys.readouterr().out
    for check in (
        "PASS registry:",
        "PASS manifest:",
        "PASS schema:",
        "PASS manifest contents:",
        "PASS store commit:",
        "PASS cell provenance:",
        "PASS six-column key overlap:",
        "PASS space:",
    ):
        assert check in output
    assert not (case.database_dir / "backups").exists()


def test_source_preflight_requires_every_zero_rank_strategy_name(
    monkeypatch: pytest.MonkeyPatch, case: MergeCase, capsys: pytest.CaptureFixture[str]
) -> None:
    ranks = (
        StageRank(("BIG_LOTTO", "one", "v1"), False, 2, ("缺期",), ("1",)),
        StageRank(("BIG_LOTTO", "two", "v1"), False, 2, ("票數不一致",), ("2",)),
    )
    def fake_rank_inspection(_source: Path) -> tuple[StageRank, ...]:
        return ranks

    monkeypatch.setattr(merge, "_inspect_source_rank", fake_rank_inspection)
    assert merge.main(["--source", str(case.source), "--check"]) == 1
    output = capsys.readouterr().out
    assert "會有全期名次 0/2" in output
    assert "one" in output and "two" in output
    assert "缺期" in output and "票數不一致" in output
    assert merge.main([
        "--source", str(case.source), "--check", "--allow-zero-rank-strategy", "one"
    ]) == 1
    capsys.readouterr()
    assert merge.main([
        "--source", str(case.source), "--check", "--allow-zero-rank-strategy", "one",
        "--allow-zero-rank-strategy", "two",
    ]) == 0
    assert "--allow-zero-rank-strategy" in capsys.readouterr().out


def test_source_preflight_prints_quoted_owner_command_only_after_all_gates(
    monkeypatch: pytest.MonkeyPatch,
    case: MergeCase,
    capsys: pytest.CaptureFixture[str],
) -> None:
    quoted_source = case.source.with_name("stage 'quoted source.sqlite3")
    case.source.replace(quoted_source)
    case.manifest.unlink()
    write_stage_merge_manifest(
        quoted_source,
        case.manifest,
        task_id="G1_TEST",
        store_commit="a" * 40,
    )
    target_before = case.target.read_bytes()

    def unexpected_write(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("source preflight must not call a write path")

    monkeypatch.setattr(merge, "create_backup", unexpected_write)
    monkeypatch.setattr(merge, "_acquire_writer_lock", unexpected_write)
    monkeypatch.setattr(merge, "_import_stage_from_snapshot", unexpected_write)

    assert merge.main(["--source", str(quoted_source), "--check"]) == 0

    output = capsys.readouterr().out
    assert f"Verified stage path: {quoted_source}" in output
    assert "Verified stage SHA-256: " in output
    assert "Verified stage cells: " in output
    assert "Acceptance: SOURCE_PREFLIGHT_PASS_ONLY" in output
    command_prefix = "Owner command (interactive; review it and type y yourself to confirm): "
    command_line = next(line for line in output.splitlines() if line.startswith(command_prefix))
    argv = shlex.split(command_line.removeprefix(command_prefix))
    assert argv == [
        str(case.root / ".venv" / "bin" / "python"),
        str(case.root / "tools" / "msa_merge.py"),
        "--source",
        str(quoted_source),
    ]
    assert "--allow-identical-overlap" not in argv
    assert case.target.read_bytes() == target_before
    assert quoted_source.exists() and case.manifest.exists()
    assert not (case.database_dir / "backups").exists()
    assert not (case.database_dir / "locks" / f"{case.target.name}.lease.json").exists()


def test_source_preflight_withholds_command_if_stage_changes_during_recheck(
    monkeypatch: pytest.MonkeyPatch,
    case: MergeCase,
    capsys: pytest.CaptureFixture[str],
) -> None:
    original_hash = merge.source_database_hash
    hash_calls = 0

    def changed_on_recheck(path: Path) -> str:
        nonlocal hash_calls
        hash_calls += 1
        if hash_calls == 1:
            return original_hash(path)
        return "0" * 64

    monkeypatch.setattr(merge, "source_database_hash", changed_on_recheck)

    assert merge.main(["--source", str(case.source), "--check"]) == 1

    output = capsys.readouterr().out
    assert "FAIL manifest: stage database changed during preflight" in output
    assert "Preflight: blocked" in output
    assert "Owner command" not in output
    assert case.source.exists() and case.manifest.exists()
    assert not (case.database_dir / "backups").exists()
    assert not (case.database_dir / "locks" / f"{case.target.name}.lease.json").exists()


def test_source_preflight_withholds_command_for_control_character_path(
    case: MergeCase, capsys: pytest.CaptureFixture[str]
) -> None:
    unsafe_source = case.source.with_name("stage\nunsafe.sqlite3")
    case.source.replace(unsafe_source)
    case.manifest.unlink()
    write_stage_merge_manifest(
        unsafe_source,
        case.manifest,
        task_id="G1_TEST",
        store_commit="a" * 40,
    )

    assert merge.main(["--source", str(unsafe_source), "--check"]) == 1

    output = capsys.readouterr().out
    assert "FAIL manifest: stage path contains control characters" in output
    assert "Preflight: blocked" in output
    assert "Owner command" not in output
    assert unsafe_source.exists() and case.manifest.exists()
    assert not (case.database_dir / "backups").exists()
    assert not (case.database_dir / "locks" / f"{case.target.name}.lease.json").exists()


def test_source_preflight_reports_overlap_failure_without_writes(
    case: MergeCase, capsys: pytest.CaptureFixture[str]
) -> None:
    replay_cli.import_stage_database(case.source, case.target, manifest_path=case.manifest)
    before = case.target.read_bytes()

    assert merge.main(["--source", str(case.source), "--check"]) == 1

    output = capsys.readouterr().out
    assert "PASS registry:" in output
    assert "FAIL six-column key overlap: stage overlaps target cell keys" in output
    assert "Preflight: blocked" in output
    assert "Owner command" not in output
    assert case.target.read_bytes() == before
    assert case.source.exists() and case.manifest.exists()
    assert not (case.database_dir / "backups").exists()
    assert not (case.database_dir / "locks" / f"{case.target.name}.lease.json").exists()


def test_overlap_query_plan_scans_stage_before_target(case: MergeCase) -> None:
    with closing(merge._readonly(case.target)) as connection:
        connection.execute("ATTACH DATABASE ? AS stage", (case.source.as_uri() + "?mode=ro",))
        predicates = " AND ".join(
            f't."{key}" = s."{key}"' for key in merge._CELL_KEY_COLUMNS
        )
        plan = connection.execute(
            "EXPLAIN QUERY PLAN SELECT COUNT(*) "
            "FROM stage.replay_backfill_cells s "
            f"CROSS JOIN replay_backfill_cells t ON {predicates}"
        ).fetchall()

    details = [str(row[3]) for row in plan]
    stage_scan = next(index for index, detail in enumerate(details) if "SCAN s" in detail)
    target_search = next(index for index, detail in enumerate(details) if "SEARCH t" in detail)
    assert stage_scan < target_search


@pytest.mark.parametrize(
    ("damage", "expected"),
    [
        (
            "missing provenance",
            "FAIL cell provenance: a stage cell is missing source history provenance",
        ),
        ("ticket count", "stage manifest table row counts do not match stage database"),
        ("hash", "stage manifest database hash does not match stage bytes"),
        ("date", "stage manifest provenance/counts do not match stage run"),
        ("duplicate key", "FAIL six-column key overlap: stage overlaps target cell keys"),
        ("strategy list", "stage manifest strategy records do not match stage runs"),
    ],
)
def test_source_preflight_rejects_synthetic_stage_damage(
    case: MergeCase,
    damage: str,
    expected: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    if damage == "missing provenance":
        with sqlite3.connect(case.source) as connection:
            row = connection.execute(
                "SELECT cell_identity,payload_json FROM replay_backfill_cells LIMIT 1"
            ).fetchone()
            assert row is not None
            payload = json.loads(row[1])
            payload.pop("source_history_provenance_status")
            connection.execute(
                "UPDATE replay_backfill_cells SET payload_json=? WHERE cell_identity=?",
                (json.dumps(payload), row[0]),
            )
        case.manifest.unlink()
        write_stage_merge_manifest(
            case.source, case.manifest, task_id="G1_TEST", store_commit="a" * 40
        )
    elif damage == "duplicate key":
        replay_cli.import_stage_database(case.source, case.target, manifest_path=case.manifest)
    else:
        manifest = json.loads(case.manifest.read_text(encoding="utf-8"))
        manifest = json.loads(json.dumps(manifest))
        if damage == "ticket count":
            manifest["table_rows"]["replay_backfill_tickets"] -= 1
        elif damage == "hash":
            manifest["db_sha256"] = "0" * 64
        elif damage == "date":
            manifest["runs"][0]["first_target_draw_date"] = "1900-01-01"
        elif damage == "strategy list":
            manifest["strategies"] = []
        case.manifest.write_text(json.dumps(manifest), encoding="utf-8")

    assert merge.main(["--source", str(case.source), "--check"]) == 1
    assert expected in capsys.readouterr().out


def test_writer_lock_is_held_during_backup_and_api_readback(
    monkeypatch: pytest.MonkeyPatch, case: MergeCase
) -> None:
    original_backup = merge._backup
    original_readback = merge._readback
    checked: list[str] = []

    def backup(*args: Any, **kwargs: Any) -> msa_merge_safety.BackupArtifact:
        with (
            pytest.raises(PermissionError, match="writer lock is held"),
            merge._acquire_writer_lock(case.target),
        ):
            pass
        checked.append("backup")
        return original_backup(*args, **kwargs)

    def readback(*args: Any) -> None:
        with (
            pytest.raises(PermissionError, match="writer lock is held"),
            merge._acquire_writer_lock(case.target),
        ):
            pass
        checked.append("readback")
        return original_readback(*args)

    monkeypatch.setattr(merge, "_backup", backup)
    monkeypatch.setattr(merge, "_readback", readback)
    assert run_interactive(monkeypatch, case, "y") == 0
    assert checked == ["backup", "readback"]


def test_old_cli_rejects_formal_stage_import(
    monkeypatch: pytest.MonkeyPatch, case: MergeCase, capsys: pytest.CaptureFixture[str]
) -> None:
    formal_target = case.database_dir / "formal.sqlite3"
    monkeypatch.setattr(replay_cli, "canonical_project_root", lambda: case.root)

    def resolve_output(*_args: Any, **_kwargs: Any) -> Path:
        return formal_target

    monkeypatch.setattr(replay_cli, "resolve_output_database", resolve_output)
    assert replay_cli.main(["import-stage", "--source", str(case.source)]) != 0
    assert "must use tools/msa_merge.py" in capsys.readouterr().err


def test_overlapping_cells_are_rejected_before_backup(
    monkeypatch: pytest.MonkeyPatch, case: MergeCase
) -> None:
    replay_cli.import_stage_database(case.source, case.target, manifest_path=case.manifest)
    before = case.target.read_bytes()
    assert run_interactive(monkeypatch, case, "y") != 0
    assert case.target.read_bytes() == before
    assert case.source.exists() and case.manifest.exists()
    assert not (case.database_dir / "backups").exists()


def test_identical_overlap_flag_requires_source(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        merge.main(["--install-lineage-schema", "--allow-identical-overlap"])
    assert "applies only to --source merges" in capsys.readouterr().err


def test_source_preflight_identical_overlap_passes_without_writes(
    case: MergeCase, capsys: pytest.CaptureFixture[str]
) -> None:
    replay_cli.import_stage_database(case.source, case.target, manifest_path=case.manifest)
    before = case.target.read_bytes()

    merge.main(["--source", str(case.source), "--check", "--allow-identical-overlap"])

    output = capsys.readouterr().out
    assert "identical overlapping cell keys allowed" in output
    assert "FAIL six-column key overlap" not in output
    assert "--allow-identical-overlap" in output
    assert case.target.read_bytes() == before
    assert case.source.exists() and case.manifest.exists()
    assert not (case.database_dir / "backups").exists()


def test_identical_overlap_merge_adds_only_missing_cells(
    monkeypatch: pytest.MonkeyPatch, case: MergeCase
) -> None:
    replay_cli.import_stage_database(case.source, case.target, manifest_path=case.manifest)
    source_connection = sqlite3.connect(case.source)
    try:
        cell_identity = str(
            source_connection.execute(
                "SELECT cell_identity FROM replay_backfill_cells ORDER BY cell_identity DESC"
            ).fetchone()[0]
        )
    finally:
        source_connection.close()
    execute_database(
        case.target,
        [
            ("DELETE FROM replay_backfill_tickets WHERE cell_identity=?", (cell_identity,)),
            ("DELETE FROM replay_backfill_training WHERE cell_identity=?", (cell_identity,)),
            ("DELETE FROM replay_backfill_run_cells WHERE cell_identity=?", (cell_identity,)),
            ("DELETE FROM replay_backfill_cells WHERE cell_identity=?", (cell_identity,)),
        ],
    )

    assert run_interactive(monkeypatch, case, "y", "--allow-identical-overlap") == 0

    log = json.loads((case.database_dir / "MERGE_CHANGELOG.jsonl").read_text().splitlines()[0])
    assert log["identical_overlap_allowed"] is True
    assert log["counts"]["added_rows"]["replay_backfill_cells"] == 1
    assert log["counts"]["skipped_rows"]["replay_backfill_cells"] == 1
    assert log["counts"]["skipped_rows"]["replay_backfill_runs"] == 1
    assert not case.source.exists() and not case.manifest.exists()
    assert (
        SQLiteBackfillStore(case.target, read_only=True).summary(log["run_ids"][0])[
            "processed_cells"
        ]
        == 2
    )


def test_identical_overlap_refuses_differing_cell_values(
    monkeypatch: pytest.MonkeyPatch, case: MergeCase
) -> None:
    replay_cli.import_stage_database(case.source, case.target, manifest_path=case.manifest)
    execute_database(
        case.target,
        [("UPDATE replay_backfill_cells SET payload_json = payload_json || ' '", ())],
    )
    before = case.target.read_bytes()

    assert run_interactive(monkeypatch, case, "y", "--allow-identical-overlap") != 0

    assert case.target.read_bytes() == before
    assert case.source.exists() and case.manifest.exists()
    assert not (case.database_dir / "backups").exists()


def test_identical_overlap_refuses_mismatched_child_rows(
    monkeypatch: pytest.MonkeyPatch, case: MergeCase
) -> None:
    replay_cli.import_stage_database(case.source, case.target, manifest_path=case.manifest)
    execute_database(
        case.target,
        [
            (
                "DELETE FROM replay_backfill_tickets WHERE rowid = "
                "(SELECT MIN(rowid) FROM replay_backfill_tickets)",
                (),
            )
        ],
    )
    before = case.target.read_bytes()

    assert run_interactive(monkeypatch, case, "y", "--allow-identical-overlap") != 0

    assert case.target.read_bytes() == before
    assert not (case.database_dir / "backups").exists()


@pytest.mark.parametrize(
    ("table", "column", "value"),
    [
        ("replay_backfill_tickets", "main_numbers_json", "[8,9,10,11,12,13]"),
        ("replay_backfill_tickets", "special_numbers_json", "[42]"),
        ("replay_backfill_tickets", "prize_tier", "different-prize"),
        ("replay_backfill_tickets", "main_hit_count", 99),
        ("replay_backfill_training", "training_cutoff", "different-cutoff"),
        ("replay_backfill_training", "input_source_hash", "different-source"),
        ("replay_backfill_training", "model_version", "different-model"),
        ("replay_backfill_training", "training_artifact_id", "different-artifact"),
    ],
)
def test_source_preflight_overlap_rejects_changed_child_values(
    case: MergeCase, capsys: pytest.CaptureFixture[str], table: str, column: str, value: object
) -> None:
    replay_cli.import_stage_database(case.source, case.target, manifest_path=case.manifest)
    with sqlite3.connect(case.target) as connection:
        before_value = connection.execute(
            f'SELECT "{column}" FROM "{table}" ORDER BY rowid LIMIT 1'
        ).fetchone()
        assert before_value is not None and before_value[0] != value
        if column == "training_cutoff":
            assert before_value[0] is None
        connection.execute(
            f'UPDATE "{table}" SET "{column}"=? WHERE rowid=(SELECT MIN(rowid) FROM "{table}")',
            (value,),
        )
    before = case.target.read_bytes()

    assert merge.main(["--source", str(case.source), "--check", "--allow-identical-overlap"]) == 1

    output = capsys.readouterr().out
    assert "FAIL six-column key overlap:" in output
    assert "Owner command" not in output
    assert case.target.read_bytes() == before
    assert not (case.database_dir / "backups").exists()
    assert not (case.database_dir / "locks" / f"{case.target.name}.lease.json").exists()


def test_source_preflight_overlap_accepts_reordered_rows_and_mapped_identities(
    case: MergeCase, capsys: pytest.CaptureFixture[str]
) -> None:
    replay_cli.import_stage_database(case.source, case.target, manifest_path=case.manifest)
    with sqlite3.connect(case.target) as connection:
        for table in ("replay_backfill_tickets", "replay_backfill_training"):
            rows = connection.execute(f'SELECT * FROM "{table}" ORDER BY rowid DESC').fetchall()
            assert len(rows) > 1
            connection.execute(f'DELETE FROM "{table}"')
            placeholders = ",".join("?" for _ in rows[0])
            connection.executemany(f'INSERT INTO "{table}" VALUES ({placeholders})', rows)
        old_identity = connection.execute(
            "SELECT cell_identity FROM replay_backfill_cells ORDER BY cell_identity LIMIT 1"
        ).fetchone()[0]
        new_identity = old_identity + "-mapped"
        for table in (
            "replay_backfill_cells",
            "replay_backfill_run_cells",
            "replay_backfill_tickets",
            "replay_backfill_training",
        ):
            connection.execute(
                f'UPDATE "{table}" SET cell_identity=? WHERE cell_identity=?',
                (new_identity, old_identity),
            )
    before = case.target.read_bytes()

    assert merge.main(["--source", str(case.source), "--check", "--allow-identical-overlap"]) == 0
    assert "identical overlapping cell keys allowed" in capsys.readouterr().out
    assert case.target.read_bytes() == before
    assert not (case.database_dir / "backups").exists()


@pytest.mark.parametrize("table", ["replay_backfill_tickets", "replay_backfill_training"])
@pytest.mark.parametrize("change", ["missing", "extra"])
def test_source_preflight_overlap_rejects_missing_or_extra_child_rows(
    case: MergeCase, capsys: pytest.CaptureFixture[str], table: str, change: str
) -> None:
    extra_training: tuple[Any, ...] | None = None
    if table == "replay_backfill_training" and change == "extra":
        with sqlite3.connect(case.source) as connection:
            extra_training = connection.execute(
                "SELECT * FROM replay_backfill_training ORDER BY rowid LIMIT 1"
            ).fetchone()
            assert extra_training is not None
            connection.execute(
                "DELETE FROM replay_backfill_training WHERE cell_identity=?", (extra_training[0],)
            )
        case.manifest.rename(case.manifest.with_name("original-manifest.json"))
        write_stage_merge_manifest(
            case.source, case.manifest, task_id="G1_TEST", store_commit="a" * 40
        )
    replay_cli.import_stage_database(case.source, case.target, manifest_path=case.manifest)
    with sqlite3.connect(case.target) as connection:
        if change == "missing":
            connection.execute(
                f'DELETE FROM "{table}" WHERE rowid=(SELECT MIN(rowid) FROM "{table}")'
            )
        elif table == "replay_backfill_tickets":
            connection.execute(
                "INSERT INTO replay_backfill_tickets SELECT cell_identity, 999, "
                "main_numbers_json, special_numbers_json, main_hit_count, special_hit, prize_tier "
                "FROM replay_backfill_tickets WHERE rowid=(SELECT MIN(rowid) "
                "FROM replay_backfill_tickets)"
            )
        else:
            assert extra_training is not None
            connection.execute(
                "INSERT INTO replay_backfill_training VALUES (?,?,?,?,?,?,?,?)", extra_training
            )
    before = case.target.read_bytes()
    assert merge.main(["--source", str(case.source), "--check", "--allow-identical-overlap"]) == 1
    output = capsys.readouterr().out
    assert "FAIL six-column key overlap:" in output
    assert "Owner command" not in output
    assert case.target.read_bytes() == before
    assert not (case.database_dir / "backups").exists()


@pytest.mark.parametrize("change", ["content", "same_size_same_mtime", "corrupt_page"])
def test_target_tampered_around_confirmation_is_never_merged_into(
    monkeypatch: pytest.MonkeyPatch,
    case: MergeCase,
    capsys: pytest.CaptureFixture[str],
    change: str,
) -> None:
    original_prepare = merge._prepare_import_target
    tampered: list[bytes] = []

    def tamper(path: Path) -> None:
        before = path.stat()
        if change == "corrupt_page":
            with path.open("r+b") as stream:
                stream.seek(4096)
                stream.write(bytes([0xAA]) * 4096)
        else:
            with sqlite3.connect(path) as connection:
                connection.execute("PRAGMA user_version=7")
        if change == "same_size_same_mtime":
            assert path.stat().st_size == before.st_size
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        tampered.append(path.read_bytes())

    def prepare(path: Path) -> Any:
        if change == "corrupt_page":
            tamper(path)
            return original_prepare(path)
        snapshot = original_prepare(path)
        tamper(path)
        return snapshot

    monkeypatch.setattr(merge, "_prepare_import_target", prepare)

    assert run_interactive(monkeypatch, case, "y") == 1

    error = capsys.readouterr().err
    if change != "corrupt_page":
        assert "target changed after integrity check" in error
    assert case.target.read_bytes() == tampered[0]
    assert case.source.exists() and case.manifest.exists()
    assert not (case.database_dir / "MERGE_CHANGELOG.jsonl").exists()


def test_backup_hash_that_differs_from_the_evidence_under_lock_is_refused(
    monkeypatch: pytest.MonkeyPatch, case: MergeCase, capsys: pytest.CaptureFixture[str]
) -> None:
    original_backup = merge._backup
    tampered: list[bytes] = []

    def tamper_then_backup(*args: Any, **kwargs: Any) -> msa_merge_safety.BackupArtifact:
        with sqlite3.connect(case.target) as connection:
            connection.execute("PRAGMA user_version=7")
        tampered.append(case.target.read_bytes())
        return original_backup(*args, **kwargs)

    monkeypatch.setattr(merge, "_backup", tamper_then_backup)

    assert run_interactive(monkeypatch, case, "y") == 1

    assert "target changed after integrity check" in capsys.readouterr().err
    assert case.target.read_bytes() == tampered[0]
    assert case.source.exists() and case.manifest.exists()
    assert not (case.database_dir / "MERGE_CHANGELOG.jsonl").exists()


def test_pre_confirmation_wait_is_announced_only_when_a_write_is_requested(
    monkeypatch: pytest.MonkeyPatch, case: MergeCase, capsys: pytest.CaptureFixture[str]
) -> None:
    assert merge.main(["--source", str(case.source), "--check"]) == 0
    assert "正在檢查正式庫" not in "".join(capsys.readouterr())

    assert run_interactive(monkeypatch, case, "n") == 1

    captured = capsys.readouterr()
    assert "正在檢查正式庫" in captured.err
    assert "正在檢查正式庫" not in captured.out


_SPACE_GIB = 1024**3


def _space_world(monkeypatch: pytest.MonkeyPatch, case: MergeCase) -> Callable[[], None]:
    """10 GiB free; the returned call adds another task's 9 GiB reservation."""
    free = 10 * _SPACE_GIB

    def disk_usage(_path: object) -> SimpleNamespace:
        return SimpleNamespace(free=free)

    monkeypatch.setattr(merge.shutil, "disk_usage", disk_usage)
    monkeypatch.setattr(msa_space_lease, "_read_available_bytes", lambda: free)
    root = case.root / ".task-data" / "_scratch" / "space-leases"

    def reserve() -> None:
        root.mkdir(parents=True, exist_ok=True)
        (root / "other-task.json").write_text(
            json.dumps(
                {
                    "code": "other-task",
                    "need_gib": 9,
                    "pid": os.getpid(),
                    "created_at": "2000-01-01T00:00:00+00:00",
                    "expires_at": "2999-01-01T00:00:00+00:00",
                }
            )
        )

    return reserve


def _assert_nothing_written(case: MergeCase, before: bytes) -> None:
    assert case.target.read_bytes() == before
    assert not (case.database_dir / "backups").exists()
    leases = case.root / ".task-data" / "_scratch" / "space-leases"
    assert not list(leases.glob("msa-merge-import-*.json"))


def test_check_fails_space_when_another_task_reserved_it(
    monkeypatch: pytest.MonkeyPatch, case: MergeCase, capsys: pytest.CaptureFixture[str]
) -> None:
    reserve = _space_world(monkeypatch, case)
    assert merge.main(["--source", str(case.source), "--check"]) == 0
    assert "PASS space:" in capsys.readouterr().out
    reserve()

    assert merge.main(["--source", str(case.source), "--check"]) == 1

    output = capsys.readouterr().out
    assert "FAIL space: insufficient space" in output
    assert "RESERVED_BY other-task" in output


@pytest.mark.parametrize("moment", ["before-prompt", "after-prompt", "after-lock"])
def test_import_refuses_reserved_space_at_every_gate(
    monkeypatch: pytest.MonkeyPatch,
    case: MergeCase,
    capsys: pytest.CaptureFixture[str],
    moment: str,
) -> None:
    reserve = _space_world(monkeypatch, case)
    before = case.target.read_bytes()
    prompts: list[str] = []
    original_lock = merge._acquire_writer_lock

    def answer(prompt: str = "") -> str:
        prompts.append(prompt)
        if moment == "after-prompt":
            reserve()
        return "y"

    @contextmanager
    def lock_then_reserve(target: Path) -> Generator[None]:
        with original_lock(target):
            if moment == "after-lock":
                reserve()
            yield

    monkeypatch.setattr("builtins.input", answer)
    monkeypatch.setattr(merge, "_acquire_writer_lock", lock_then_reserve)
    run_lease_command = msa_merge_space._run_lease_command  # pyright: ignore[reportPrivateUsage]

    def timeout_wait(root: Path, arguments: list[str]) -> tuple[int, str]:
        if arguments[0] == "wait":
            return 4, "WAIT_TIMEOUT import waited_minutes=60.00"
        return run_lease_command(root, arguments)

    monkeypatch.setattr(msa_merge_space, "_run_lease_command", timeout_wait)
    if moment == "before-prompt":
        reserve()

    assert run_interactive(monkeypatch, case, "y") == 1

    captured = capsys.readouterr()
    assert "other-task" in captured.out + captured.err
    assert bool(prompts) is (moment != "before-prompt")
    _assert_nothing_written(case, before)


@pytest.mark.parametrize("fault", ["measured-requirement", "unreadable-counts"])
def test_import_refuses_when_measured_requirement_does_not_fit_or_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
    case: MergeCase,
    capsys: pytest.CaptureFixture[str],
    fault: str,
) -> None:
    _space_world(monkeypatch, case)
    before = case.target.read_bytes()
    if fault == "measured-requirement":
        monkeypatch.setattr(msa_merge_space, "MARGIN_BYTES", 100 * _SPACE_GIB)
        run_lease_command = msa_merge_space._run_lease_command  # pyright: ignore[reportPrivateUsage]

        def timeout_wait(root: Path, arguments: list[str]) -> tuple[int, str]:
            if arguments[0] == "wait":
                return 4, "WAIT_TIMEOUT import waited_minutes=60.00"
            return run_lease_command(root, arguments)

        monkeypatch.setattr(msa_merge_space, "_run_lease_command", timeout_wait)
    else:

        def unreadable(_source: Path) -> tuple[int, int]:
            raise msa_merge_space.SpaceEstimateError("cannot read the stage counts")

        monkeypatch.setattr(msa_merge_space, "read_stage_counts", unreadable)

    assert merge.main(["--source", str(case.source), "--check"]) == 1
    assert "FAIL space:" in capsys.readouterr().out
    assert run_interactive(monkeypatch, case, "y") == 1
    _assert_nothing_written(case, before)
