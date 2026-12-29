# pyright: reportPrivateUsage=false

from __future__ import annotations

import hashlib
import io
import json
import os
import pty
import shutil
import sqlite3
import sys
import threading
import time
from collections.abc import Generator, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from types import SimpleNamespace
from typing import Any, TextIO

import pytest
import tools.msa_merge as merge_module
import tools.msa_merge_runtime as msa_merge_runtime
from tests.msa_tool_version_support import stub_official_tool_version
from tests.support.terminal_answers import type_answer_when_prompted
from tools import msa_merge_space, msa_space_lease

from lottolab.application.holdout.promotion import DrawReadMode
from lottolab.application.strategy_source_parity import load_strategy_source_parity
from lottolab.infrastructure.persistence import replay_backfill_store
from lottolab.infrastructure.persistence.replay_backfill_lineage import (
    ExecutionLineageDecision,
    install_cell_lineage_schema,
    install_execution_lineage_schema,
    record_execution_lineage_decision,
)
from lottolab.infrastructure.persistence.replay_backfill_store import (
    SCHEMA_CHECKSUM,
    SCHEMA_SQL,
    SCHEMA_VERSION,
)
from lottolab.infrastructure.persistence.replay_stage_manifest import build_stage_merge_manifest
from lottolab.interfaces.cli.replay_backfill import write_stage_merge_manifest

FLAG = "--and-activate-single-version-cohorts"


def _ignore_idle_sleep(_pid: int) -> None:
    return None


def _ignore_notification(_message: str) -> None:
    return None


@pytest.fixture(autouse=True)
def allow_synthetic_cli_version_checks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stub_official_tool_version(monkeypatch, merge_module)
    monkeypatch.setattr(msa_space_lease, "_ALLOWED_PATH_ROOTS", (tmp_path,))


class _Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _create_database(path: Path, *, lineage: bool) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_schema(version,checksum) VALUES(?,?)",
            (SCHEMA_VERSION, SCHEMA_CHECKSUM),
        )
        if lineage:
            connection.commit()
            connection.execute("BEGIN IMMEDIATE")
            assert install_cell_lineage_schema(connection)
            connection.commit()
            connection.execute("BEGIN IMMEDIATE")
            assert install_execution_lineage_schema(connection)


def _seed_target_run(
    path: Path,
    *,
    run_id: str,
    strategy_id: str,
    execution_version: str,
) -> None:
    lottery_type = "DAILY_539"
    strategy_version = "v1"
    dataset_identity = f"dataset:{run_id}"
    target_draw_id = "115000002"
    manifest = {
        "run_id": run_id,
        "lottery_type": lottery_type,
        "execution_version": execution_version,
        "target_draw_ids": [target_draw_id],
        "expected_cells": 1,
        "strategies": [
            {
                "strategy_id": strategy_id,
                "strategy_version": strategy_version,
                "execution_version": execution_version,
            }
        ],
    }
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(
            "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells) "
            "VALUES(?,?,1)",
            (run_id, json.dumps(manifest, separators=(",", ":"))),
        )
        connection.execute(
            "INSERT INTO replay_backfill_targets VALUES(?,?,?,?,?,?,?)",
            (
                run_id,
                lottery_type,
                target_draw_id,
                "2026-01-02",
                "[1,2,3,4,5,6]",
                "[7]",
                dataset_identity,
            ),
        )
        connection.execute(
            "INSERT INTO replay_backfill_sources VALUES(?,?,?,?,?,?)",
            (run_id, dataset_identity, "synthetic", "synthetic://outside", "c" * 64, 0),
        )
        connection.execute(
            "INSERT INTO replay_backfill_strategy_inventory VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                run_id,
                lottery_type,
                strategy_id,
                strategy_version,
                "Outside Stage Strategy",
                "ONLINE",
                "REBUILDABLE",
                "NATIVE_REPLAY",
                1,
                1,
                "UNKNOWN",
                "synthetic",
            ),
        )
        connection.execute(
            "INSERT INTO replay_backfill_cells VALUES(?,?,?,?,?,?,?,?,?,?,?,1)",
            (
                f"cell:{run_id}",
                lottery_type,
                strategy_id,
                strategy_version,
                execution_version,
                dataset_identity,
                target_draw_id,
                "2026-01-02",
                "COMPLETE",
                f"result:{run_id}",
                json.dumps({"source_history_provenance_status": "VERIFIED"}),
            ),
        )
        connection.execute(
            "INSERT INTO replay_backfill_run_cells VALUES(?,?)",
            (run_id, f"cell:{run_id}"),
        )


def _stage(
    path: Path, *, strategies: tuple[str, ...] = ("atomic-strategy",), with_ticket: bool = True
) -> Path:
    path.parent.mkdir(parents=True)
    source_hash = "a" * 64
    run_id = "atomic-run"
    lottery_type = "DAILY_539"
    strategy_version = "v1"
    execution_version = "exec-1"
    dataset_identity = "dataset:atomic"
    target_draw_id = "115000001"
    run_manifest = {
        "run_id": run_id,
        "lottery_type": lottery_type,
        "dataset_identity": dataset_identity,
        "source_hash": source_hash,
        "execution_version": execution_version,
        "rule": "RULE_N",
        "rule_boundary_exclusive": "114000001",
        "scorer_sha256": "a" * 64,
        "prize_rule_version": "synthetic-v1",
        "target_draw_ids": [target_draw_id],
        "targets": [
            {
                "draw_number": target_draw_id,
                "draw_date": "2026-01-01",
                "source_identity": dataset_identity,
            }
        ],
        "expected_cells": len(strategies),
        "strategies": [
            {
                "strategy_id": strategy_id,
                "strategy_version": strategy_version,
                "strategy_name": strategy_id,
                "execution_version": execution_version,
            }
            for strategy_id in strategies
        ],
    }
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_schema(version,checksum) VALUES(?,?)",
            (SCHEMA_VERSION, SCHEMA_CHECKSUM),
        )
        connection.execute(
            "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells) VALUES(?,?,?)",
            (run_id, json.dumps(run_manifest, separators=(",", ":")), len(strategies)),
        )
        connection.execute(
            "INSERT INTO replay_backfill_targets VALUES(?,?,?,?,?,?,?)",
            (
                run_id,
                lottery_type,
                target_draw_id,
                "2026-01-01",
                "[1,2,3,4,5]",
                "[]",
                dataset_identity,
            ),
        )
        connection.execute(
            "INSERT INTO replay_backfill_sources VALUES(?,?,?,?,?,?)",
            (run_id, dataset_identity, "synthetic", "synthetic://atomic", source_hash, 0),
        )
        for strategy_id in strategies:
            connection.execute(
                "INSERT INTO replay_backfill_strategy_inventory VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    lottery_type,
                    strategy_id,
                    strategy_version,
                    strategy_id,
                    "ONLINE",
                    "REBUILDABLE",
                    "NATIVE_REPLAY",
                    1,
                    1,
                    "UNKNOWN",
                    "synthetic",
                ),
            )
            cell_identity = f"cell:{run_id}:{strategy_id}"
            connection.execute(
                "INSERT INTO replay_backfill_cells VALUES(?,?,?,?,?,?,?,?,?,?,?,1)",
                (
                    cell_identity,
                    lottery_type,
                    strategy_id,
                    strategy_version,
                    execution_version,
                    dataset_identity,
                    target_draw_id,
                    "2026-01-01",
                    "COMPLETE",
                    f"result:{run_id}:{strategy_id}",
                    json.dumps({
                        "source_history_provenance_status": "VERIFIED",
                        "expected_native_ticket_count": 1,
                        "predicted_tickets": [{"ticket_position": 1,
                                               "main_numbers": [1, 2, 3, 4, 5],
                                               "special_number": None}],
                        "winning_numbers": {"main_numbers": [1, 2, 3, 4, 5],
                                            "special_number": None},
                    }),
                ),
            )
            connection.execute(
                "INSERT INTO replay_backfill_run_cells VALUES(?,?)",
                (run_id, cell_identity),
            )
            if with_ticket:
                connection.execute(
                    "INSERT INTO replay_backfill_tickets VALUES(?,?,?,?,?,?,?)",
                    (cell_identity, 1, "[1,2,3,4,5]", "[]", 5, 0, None),
                )
    with sqlite3.connect(path) as connection:
        manifest = build_stage_merge_manifest(
            connection,
            task_id="atomic-test",
            db_path=str(path),
            db_sha256=merge_module.source_database_hash(path),
            store_commit="a" * 40,
            created_at="2026-12-16T00:00:00Z",
            code_inventory=set(),
        )
    (path.parent / "MERGE_PENDING.json").write_text(
        json.dumps(manifest, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8"
    )
    return path


def _world(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, with_ticket: bool = True
) -> tuple[Path, Path]:
    scratch = tmp_path / ".task-data" / "_scratch" / "atomic"
    scratch.mkdir(parents=True)
    # The lease CLI validates every registered output path. Keep this synthetic
    # test world inside its own temporary root without relying on the real repo.
    monkeypatch.setattr(
        msa_space_lease,
        "_ALLOWED_PATH_ROOTS",
        (*msa_space_lease._ALLOWED_PATH_ROOTS, tmp_path),
    )
    target = scratch / "target.sqlite3"
    _create_database(target, lineage=True)
    source = _stage(tmp_path / "stage" / "stage.sqlite3", with_ticket=with_ticket)
    formal = tmp_path / "data" / "databases" / "formal.sqlite3"

    def freshness(
        _name: str,
        _argv: Sequence[str] | None = None,
        *,
        repo_path: Path | None = None,
        stdout: TextIO | None = None,
        stderr: TextIO | None = None,
    ) -> int:
        del _name, _argv, repo_path, stdout, stderr
        return 0

    def project_root() -> Path:
        return tmp_path

    def registered_database() -> Path:
        return formal

    def resolve_stage(path: Path) -> Path:
        return path

    def verify_commit(_commit: str) -> None:
        return None

    def registry(_root: Path) -> SimpleNamespace:
        return SimpleNamespace(status="OK", registry_sha256="registry")

    def write_ready(_path: Path) -> None:
        return None

    def scratch_boundary(_path: Path, _root: Path) -> bool:
        return True

    def selection_end(_lottery: str, _mode: DrawReadMode) -> int:
        return 115000102

    def no_space_requirement(_size: int) -> int:
        return 0

    def synthetic_clone(source_path: Path, destination: Path) -> None:
        shutil.copyfile(source_path, destination)

    original_create_backup = merge_module.create_backup

    def synthetic_backup(
        current: Path,
        backup: Path,
        *,
        workload_bytes: int,
        preserve_failed: bool = False,
        require_clone: bool = False,
        integrity_evidence: merge_module.IntegrityEvidence | None = None,
    ) -> merge_module.BackupArtifact:
        return original_create_backup(
            current,
            backup,
            workload_bytes=workload_bytes,
            clonefile=synthetic_clone,
            preserve_failed=preserve_failed,
            require_clone=require_clone,
            integrity_evidence=integrity_evidence,
        )

    monkeypatch.setattr(merge_module, "check_main_freshness", freshness)
    monkeypatch.setattr(merge_module, "canonical_project_root", project_root)
    monkeypatch.setattr(merge_module, "_registered_backfill_database", registered_database)
    monkeypatch.setattr(merge_module, "_resolve_stage_source", resolve_stage)
    monkeypatch.setattr(merge_module, "_verify_store_commit", verify_commit)
    monkeypatch.setattr(merge_module, "verify_registry", registry)
    monkeypatch.setattr(merge_module, "require_project_database_write_ready", write_ready)
    monkeypatch.setattr(merge_module, "is_project_scratch_database_boundary", scratch_boundary)
    monkeypatch.setattr(merge_module, "draw_upper_bound", selection_end)
    monkeypatch.setattr(merge_module, "clone_space_requirement", no_space_requirement)
    monkeypatch.setattr(merge_module, "_clonefile", synthetic_clone)
    monkeypatch.setattr(merge_module, "create_backup", synthetic_backup)
    monkeypatch.setattr(
        replay_backfill_store,
        "require_project_database_write_ready",
        write_ready,
    )
    return target, source


@pytest.mark.parametrize("mode", ["general", "activate"])
def test_execute_import_notifies_repeats_and_stops_after_owner_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    target, source = _world(tmp_path, monkeypatch)
    monkeypatch.setattr(merge_module, "_registered_backfill_database", lambda: target)
    monkeypatch.setattr(merge_module, "_owner_cli_execution", True)
    monkeypatch.setattr(merge_module, "prevent_idle_sleep", _ignore_idle_sleep)

    @contextmanager
    def no_signal_handlers() -> Generator[None]:
        yield

    monkeypatch.setattr(merge_module, "_interrupt_to_exception", no_signal_handlers)
    monkeypatch.setattr(msa_merge_runtime, "CONFIRMATION_REMINDER_SECONDS", 0.3)
    monkeypatch.setattr(msa_merge_runtime, "CONFIRMATION_REMINDER_LIMIT", 1)
    notification_log = tmp_path / "notifications.log"
    notification_code = 'printf "%s\\n" "$2" >> "$1"'

    def fake_notification_command(message: str) -> list[str]:
        return [
            "/bin/sh",
            "-c",
            notification_code,
            "fake-notifier",
            str(notification_log),
            message,
        ]

    monkeypatch.setattr(
        msa_merge_runtime,
        "_notification_command",
        fake_notification_command,
    )
    mode_args = ["--and-activate-single-version-cohorts"] if mode == "activate" else []
    terminal_master, terminal_slave = pty.openpty()
    terminal_input = os.fdopen(terminal_slave, "r", encoding="utf-8")
    input_ready = threading.Event()
    real_input = input

    def tracked_input(prompt: str = "") -> str:
        input_ready.set()
        return real_input(prompt)

    monkeypatch.setattr("builtins.input", tracked_input)
    monkeypatch.setattr("sys.stdin", terminal_input)
    result: list[int] = []
    worker = threading.Thread(
        target=lambda: result.append(
            merge_module.main(["--source", str(source), *mode_args, "--execute"])
        ),
        daemon=True,
    )

    def notification_count() -> int:
        if not notification_log.exists():
            return 0
        return len(notification_log.read_text(encoding="utf-8").splitlines())

    try:
        worker.start()
        deadline = time.monotonic() + 5
        while notification_count() < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert notification_count() == 1
        deadline = time.monotonic() + 5
        while notification_count() < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert notification_count() == 2
        assert input_ready.wait(timeout=5)
        time.sleep(0.02)
        os.write(terminal_master, b"y\n")
        worker.join(timeout=10)
        assert not worker.is_alive()
        assert result == [0]
        deadline = time.monotonic() + 2
        while notification_count() < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert notification_count() == 3
        time.sleep(0.08)
        assert notification_count() == 3
    finally:
        if worker.is_alive():
            with suppress(OSError):
                os.write(terminal_master, b"n\n")
            worker.join(timeout=2)
        terminal_input.close()
        os.close(terminal_master)


def _merge_table_rows(database: Path) -> dict[str, tuple[tuple[object, ...], ...]]:
    result: dict[str, tuple[tuple[object, ...], ...]] = {}
    with sqlite3.connect(database) as connection:
        for table in sorted(merge_module._MERGE_TABLES):
            columns = tuple(
                str(row[1]) for row in connection.execute(f'PRAGMA table_info("{table}")')
            )
            order_by = ",".join(f'"{column}"' for column in columns)
            rows = connection.execute(f'SELECT * FROM "{table}" ORDER BY {order_by}').fetchall()
            result[table] = tuple(tuple(row) for row in rows)
    return result


def _run_interactive_import(
    monkeypatch: pytest.MonkeyPatch, target: Path, source: Path
) -> int:
    terminal_master, terminal_slave = pty.openpty()
    type_answer_when_prompted(monkeypatch, terminal_master, b"y\n")
    with os.fdopen(terminal_slave, "r", encoding="utf-8") as terminal:
        try:
            with monkeypatch.context() as patch:
                patch.setattr("sys.stdin", terminal)
                patch.setattr(merge_module, "_registered_backfill_database", lambda: target)
                return merge_module.main(["--source", str(source), "--execute"])
        finally:
            os.close(terminal_master)


@pytest.mark.parametrize("notification_failure", ["missing", "exit-one", "hang"])
def test_notification_failures_leave_import_rows_unchanged_and_fast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, notification_failure: str
) -> None:
    target, source = _world(tmp_path, monkeypatch)
    baseline_target = tmp_path / "baseline-target.sqlite3"
    shutil.copyfile(target, baseline_target)
    baseline_source = tmp_path / "baseline-stage" / "stage.sqlite3"
    baseline_source.parent.mkdir()
    shutil.copyfile(source, baseline_source)
    write_stage_merge_manifest(
        baseline_source,
        baseline_source.parent / "MERGE_PENDING.json",
        task_id="atomic-test",
        store_commit="a" * 40,
    )
    monkeypatch.setattr(merge_module, "_owner_cli_execution", True)
    monkeypatch.setattr(merge_module, "prevent_idle_sleep", _ignore_idle_sleep)

    @contextmanager
    def no_signal_handlers() -> Generator[None]:
        yield

    monkeypatch.setattr(merge_module, "_interrupt_to_exception", no_signal_handlers)
    real_notifier = msa_merge_runtime.send_macos_notification
    monkeypatch.setattr(msa_merge_runtime, "send_macos_notification", _ignore_notification)
    monkeypatch.setattr(merge_module, "send_macos_notification", _ignore_notification)
    baseline_started = time.monotonic()
    assert _run_interactive_import(monkeypatch, baseline_target, baseline_source) == 0
    baseline_elapsed = time.monotonic() - baseline_started
    baseline_rows = _merge_table_rows(baseline_target)

    monkeypatch.setattr(msa_merge_runtime, "send_macos_notification", real_notifier)
    monkeypatch.setattr(merge_module, "send_macos_notification", real_notifier)
    if notification_failure == "missing":
        command = [str(tmp_path / "missing-notification-command")]
    elif notification_failure == "exit-one":
        command = ["/bin/sh", "-c", "exit 1"]
    else:
        command = [sys.executable, "-c", "import time; time.sleep(60)"]

    def failing_notification_command(_message: str) -> list[str]:
        return command

    monkeypatch.setattr(msa_merge_runtime, "_notification_command", failing_notification_command)
    started = time.monotonic()
    assert _run_interactive_import(monkeypatch, target, source) == 0
    elapsed = time.monotonic() - started
    assert _merge_table_rows(target) == baseline_rows
    assert elapsed < baseline_elapsed + 5


def test_flag_requires_source_and_rejects_other_modes(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        merge_module.main([FLAG])
    with pytest.raises(SystemExit):
        merge_module.main(
            ["--source", str(tmp_path / "stage.sqlite3"), FLAG, "--activate-single-version-cohorts"]
        )


def test_preview_is_read_only_and_shows_import_activation_and_hold_estimates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target, source = _world(tmp_path, monkeypatch, with_ticket=False)

    def rankable_fixture(_source: Path) -> tuple[merge_module.StageRank, ...]:
        return (merge_module.StageRank(("DAILY_539", "atomic-strategy", "v1"), True, 1, (), ()),)

    monkeypatch.setattr(merge_module, "_inspect_source_rank", rankable_fixture)
    target_before = target.read_bytes()
    files_before = sorted(
        path.relative_to(tmp_path) for path in tmp_path.rglob("*") if path.is_file()
    )

    assert merge_module.main(["--source", str(source), FLAG, "--clone-target", str(target)]) == 0

    output = capsys.readouterr().out
    assert "Predicted import counts:" in output
    assert '"added_total": 6' in output
    assert "Predicted post-import activation plan:" in output
    assert "ACTIVATE DAILY_539|atomic-strategy|v1|exec-1" in output
    assert "Multi-version cohorts (not activated): 0" in output
    assert "WOULD_HOLD total: 0 cohorts, 0 execution versions" in output
    assert "Preview only; no database or evidence files were written." in output
    assert target.read_bytes() == target_before
    assert (
        sorted(path.relative_to(tmp_path) for path in tmp_path.rglob("*") if path.is_file())
        == files_before
    )


def test_atomic_preview_uses_apfs_clone_path_without_memory_database(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target, source = _world(tmp_path, monkeypatch)
    target.chmod(0o444)
    clone_paths: list[Path] = []
    memory_connections: list[object] = []
    preview_journal_modes: list[str] = []
    original_clone = merge_module._clonefile
    original_connect = sqlite3.connect

    def track_clone(source_path: Path, destination: Path) -> None:
        clone_paths.append(destination)
        original_clone(source_path, destination)

    class TrackingConnection(sqlite3.Connection):
        def execute(self, sql: str, *execute_args: Any) -> sqlite3.Cursor:
            result = super().execute(sql, *execute_args)
            if sql.strip().upper() == "PRAGMA JOURNAL_MODE=OFF":
                preview_journal_modes.append(str(result.fetchone()[0]))
            return result

    def track_connect(database: str | Path, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        if database == ":memory:":
            memory_connections.append(database)
        if ".atomic-preview-" in str(database):
            kwargs["factory"] = TrackingConnection
        return original_connect(database, *args, **kwargs)

    monkeypatch.setattr(merge_module, "_clonefile", track_clone)
    monkeypatch.setattr(sqlite3, "connect", track_connect)

    assert merge_module.main(["--source", str(source), FLAG, "--clone-target", str(target)]) == 0

    assert not memory_connections
    assert preview_journal_modes == ["off"]
    assert len(clone_paths) == 1
    assert clone_paths[0].parent == target.parent
    assert not clone_paths[0].exists()
    assert target.stat().st_mode & 0o777 == 0o444
    assert "Preview only; no database or evidence files were written." in capsys.readouterr().out


def test_atomic_preview_cleans_clone_when_import_simulation_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, source = _world(tmp_path, monkeypatch)

    def fail_copy(*_args: object, **_kwargs: object) -> tuple[int, int]:
        raise RuntimeError("synthetic import failure")

    monkeypatch.setattr(merge_module, "_copy_stage_rows", fail_copy)
    with pytest.raises(RuntimeError, match="synthetic import failure"):
        merge_module._preview_atomic_import(
            source,
            target,
            target.parent / "lineage-evidence",
            selection_bounds={"DAILY_539": 115000102},
            stage_run_ids={"atomic-run"},
        )

    assert not list(target.parent.glob(f".{target.name}.atomic-preview-*.sqlite3*"))


def test_atomic_preview_refuses_to_fallback_when_clonefile_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, source = _world(tmp_path, monkeypatch)

    def unavailable(_source: Path, _destination: Path) -> None:
        raise OSError("synthetic clonefile unavailable")

    monkeypatch.setattr(merge_module, "_clonefile", unavailable)
    with pytest.raises(OSError, match="synthetic clonefile unavailable"):
        merge_module._preview_atomic_import(
            source,
            target,
            target.parent / "lineage-evidence",
            selection_bounds={"DAILY_539": 115000102},
            stage_run_ids={"atomic-run"},
        )

    assert not list(target.parent.glob(f".{target.name}.atomic-preview-*.sqlite3*"))


def test_atomic_activation_execute_only_records_stage_run_and_reports_outside_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target, source = _world(tmp_path, monkeypatch)
    _seed_target_run(
        target,
        run_id="outside-run",
        strategy_id="outside-strategy",
        execution_version="outside-exec",
    )
    monkeypatch.setattr("sys.stdin", _Terminal("y\n"))
    monkeypatch.setattr("builtins.input", lambda _prompt="": "y")

    assert merge_module.main(
        ["--source", str(source), FLAG, "--execute", "--clone-target", str(target)]
    ) == 0

    output = capsys.readouterr().out
    assert "ACTIVATE DAILY_539|atomic-strategy|v1|exec-1|run=atomic-run|" in output
    assert "PENDING_OUTSIDE_STAGE DAILY_539|outside-strategy|v1|run=outside-run" in output
    with sqlite3.connect(target) as connection:
        recorded = connection.execute(
            "SELECT lottery_type,strategy_id,strategy_version,execution_version "
            "FROM replay_backfill_execution_lineage"
        ).fetchall()
    assert recorded == [("DAILY_539", "atomic-strategy", "v1", "exec-1")]


def test_promoted_preview_imports_once_and_keeps_verified_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tools import msa_merge_safety

    target, source = _world(tmp_path, monkeypatch)
    before = _sha256(target)
    copies: list[Path] = []
    confirmations: list[str] = []
    original_copy = merge_module._copy_stage_rows

    def count_copy(*args: Any, **kwargs: Any) -> tuple[int, int]:
        copies.append(target)
        return original_copy(*args, **kwargs)

    def skip_sync(_path: Path) -> None:
        pass

    def exchange(first: Path, second: Path) -> None:
        temporary = tmp_path / "exchange-temporary"
        first.replace(temporary)
        second.replace(first)
        temporary.replace(second)

    def rename_exclusive(first: Path, second: Path) -> None:
        assert not second.exists()
        first.rename(second)

    def confirm(prompt: str, **_kwargs: object) -> str:
        confirmations.append(prompt)
        return "y"

    monkeypatch.setattr(merge_module, "_copy_stage_rows", count_copy)
    monkeypatch.setattr(msa_merge_safety, "sync_file_for_replacement", skip_sync)
    monkeypatch.setattr(msa_merge_safety, "sync_directory", skip_sync)
    monkeypatch.setattr(msa_merge_safety, "_exchange_files", exchange)
    monkeypatch.setattr(msa_merge_safety, "_rename_exclusive", rename_exclusive)
    monkeypatch.setattr(merge_module, "confirm_owner_write", confirm)
    monkeypatch.setattr("sys.stdin", _Terminal("y\n"))
    monkeypatch.setattr("builtins.input", lambda _prompt="": "y")

    assert merge_module.main(
        [
            "--source", str(source), FLAG, "--promote-preview", "--execute",
            "--clone-target", str(target),
        ]
    ) == 0
    assert len(copies) == len(merge_module._MERGE_TABLES)
    assert confirmations == ["Continue? [y/N] "]
    record = json.loads((target.parent / "clone-merge-changelog.jsonl").read_text())
    assert record["before_sha256"] == before
    assert record["after_sha256"] == _sha256(target)
    assert _sha256(Path(record["backup"])) == before
    with sqlite3.connect(target) as connection:
        assert connection.execute("PRAGMA quick_check").fetchall() == [("ok",)]
        assert connection.execute(
            "SELECT decision_type FROM replay_backfill_execution_lineage"
        ).fetchall() == [("ACTIVATE",)]


def test_promoted_preview_applies_source_parity_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from tools import msa_merge_safety

    target, _ = _world(tmp_path, monkeypatch)
    source = _stage(
        tmp_path / "stage-mixed" / "stage.sqlite3",
        strategies=("safe-strategy", "different-strategy"),
    )
    registry_path = tmp_path / "strategy_source_parity.json"
    registry_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "entries": [
                    {
                        "lottery_type": "DAILY_539",
                        "strategy_id": "different-strategy",
                        "strategy_version": "v1",
                        "conclusion": "DIFFERENT",
                        "compared_periods": 40,
                        "different_periods": 3,
                        "reason": "audit found source behavior differences",
                        "evidence_path": ".task-data/_scratch/parity/report.csv",
                        "repaired_strategy_id": "different-strategy__source_v1",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        merge_module,
        "load_strategy_source_parity",
        lambda: load_strategy_source_parity(registry_path),
    )

    def skip_sync(_path: Path) -> None:
        pass

    def exchange(first: Path, second: Path) -> None:
        temporary = tmp_path / "exchange-temporary"
        first.replace(temporary)
        second.replace(first)
        temporary.replace(second)

    def rename_exclusive(first: Path, second: Path) -> None:
        assert not second.exists()
        first.rename(second)

    monkeypatch.setattr(msa_merge_safety, "sync_file_for_replacement", skip_sync)
    monkeypatch.setattr(msa_merge_safety, "sync_directory", skip_sync)
    monkeypatch.setattr(msa_merge_safety, "_exchange_files", exchange)
    monkeypatch.setattr(msa_merge_safety, "_rename_exclusive", rename_exclusive)
    monkeypatch.setattr("sys.stdin", _Terminal("y\n"))
    monkeypatch.setattr("builtins.input", lambda _prompt="": "y")

    assert merge_module.main(
        ["--source", str(source), FLAG, "--promote-preview", "--execute",
         "--clone-target", str(target)]
    ) == 0
    output = capsys.readouterr().out
    assert "SKIPPED_SOURCE_PARITY DAILY_539|different-strategy|v1|DIFFERENT" in output
    with sqlite3.connect(target) as connection:
        assert connection.execute(
            "SELECT strategy_id FROM replay_backfill_execution_lineage"
        ).fetchall() == [("safe-strategy",)]
    record = json.loads(
        (target.parent / "clone-merge-changelog.jsonl").read_text(encoding="utf-8").splitlines()[-1]
    )
    assert record["source_parity_skipped"] == ["DAILY_539|different-strategy|v1"]
    assert record["source_parity_allowed"] == []


@pytest.mark.parametrize("changed", ["target", "source", "manifest", "registry"])
def test_promoted_preview_rejects_inputs_changed_at_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: str
) -> None:
    target, source = _world(tmp_path, monkeypatch)
    registry_changed = False
    old_registry = merge_module.verify_registry

    def registry(root: Path) -> Any:
        if registry_changed:
            return SimpleNamespace(status="OK", registry_sha256="changed")
        return old_registry(root)

    def confirm(_prompt: str, **_kwargs: object) -> str:
        nonlocal registry_changed
        if changed in ("target", "source"):
            with sqlite3.connect(target if changed == "target" else source) as connection:
                connection.execute("PRAGMA user_version=7")
        elif changed == "manifest":
            with (source.parent / "MERGE_PENDING.json").open("a", encoding="utf-8") as stream:
                stream.write(" ")
        else:
            registry_changed = True
        return "y"

    monkeypatch.setattr(merge_module, "verify_registry", registry)
    monkeypatch.setattr(merge_module, "confirm_owner_write", confirm)
    monkeypatch.setattr("sys.stdin", _Terminal("y\n"))
    before = _sha256(target)
    assert merge_module.main(
        [
            "--source", str(source), FLAG, "--promote-preview", "--execute",
            "--clone-target", str(target),
        ]
    ) == 1
    if changed != "target":
        assert _sha256(target) == before
    assert not (target.parent / "clone-merge-changelog.jsonl").exists()
    with sqlite3.connect(target) as connection:
        assert connection.execute("SELECT COUNT(*) FROM replay_backfill_cells").fetchone() == (0,)


@pytest.mark.parametrize("changed", ["target", "source", "manifest", "registry"])
def test_promoted_preview_rechecks_inputs_after_writer_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    changed: str,
) -> None:
    target, source = _world(tmp_path, monkeypatch)
    before = _sha256(target)
    registry_changed = False
    changed_target: list[str] = []
    original_registry = merge_module.verify_registry
    original_lock = merge_module._acquire_writer_lock

    def registry(root: Path) -> Any:
        if registry_changed:
            return SimpleNamespace(status="OK", registry_sha256="changed")
        return original_registry(root)

    def accept_confirmation(_prompt: str, **_kwargs: object) -> str:
        return "y"

    @contextmanager
    def mutate_after_lock(path: Path) -> Generator[None]:
        nonlocal registry_changed
        with original_lock(path):
            if changed == "target":
                with sqlite3.connect(target) as connection:
                    connection.execute("PRAGMA user_version=7")
                changed_target.append(_sha256(target))
            elif changed == "source":
                with sqlite3.connect(source) as connection:
                    connection.execute("PRAGMA user_version=7")
            elif changed == "manifest":
                with (source.parent / "MERGE_PENDING.json").open("a", encoding="utf-8") as stream:
                    stream.write(" ")
            else:
                registry_changed = True
            yield

    monkeypatch.setattr(merge_module, "verify_registry", registry)
    monkeypatch.setattr(merge_module, "_acquire_writer_lock", mutate_after_lock)
    monkeypatch.setattr(merge_module, "confirm_owner_write", accept_confirmation)
    monkeypatch.setattr("sys.stdin", _Terminal("y\n"))

    assert merge_module.main(
        [
            "--source", str(source), FLAG, "--promote-preview", "--execute",
            "--clone-target", str(target),
        ]
    ) == 1

    assert "changed after confirmation" in capsys.readouterr().err
    assert not (target.parent / "clone-merge-changelog.jsonl").exists()
    assert _sha256(target) == (changed_target[0] if changed == "target" else before)


def test_recovery_check_reports_old_target_with_interrupted_backup_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target, _source = _world(tmp_path, monkeypatch)
    backup = target.parent / f"{target.name}.test.sqlite3"
    os.link(target, backup)
    before = _sha256(target)
    marker = target.parent / f".{target.name}.promote-recovery.json"
    marker.write_text(json.dumps({
        "target": str(target), "backup": str(backup),
        "preview": str(target.parent / f".{target.name}.atomic-preview-test.sqlite3"),
        "before_sha256": before, "after_sha256": "b" * 64,
    }), encoding="utf-8")
    assert merge_module.main(["--recover-check", "--clone-target", str(target)]) == 0
    output = capsys.readouterr().out
    assert "target is the old database" in output
    assert "Next:" in output
    assert "--recover-preview-promotion" in output


@pytest.mark.parametrize("recorded", [False, True])
def test_recover_promotion_restores_or_finishes_backup_after_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recorded: bool
) -> None:
    target, _source = _world(tmp_path, monkeypatch)
    preview = target.parent / f".{target.name}.atomic-preview-{'a' * 32}.sqlite3"
    backup = target.parent / f"{target.name}.test.sqlite3"
    shutil.copyfile(target, preview)
    before = _sha256(preview)
    with sqlite3.connect(target) as connection:
        connection.execute("PRAGMA user_version=7")
    after = _sha256(target)
    marker = merge_module._promotion_recovery_marker(target)
    marker.write_text(json.dumps({
        "target": str(target), "preview": str(preview), "backup": str(backup),
        "before_sha256": before, "after_sha256": after,
    }), encoding="utf-8")
    log = target.parent / "clone-merge-changelog.jsonl"
    if recorded:
        log.write_text(json.dumps({
            "target": str(target), "before_sha256": before, "after_sha256": after,
        }) + "\n", encoding="utf-8")

    def exchange(first: Path, second: Path) -> None:
        temporary = tmp_path / "exchange-temporary"
        first.replace(temporary)
        second.replace(first)
        temporary.replace(second)

    def rename_exclusive(first: Path, second: Path) -> None:
        assert not second.exists()
        first.rename(second)

    def skip_sync(_path: Path) -> None:
        pass

    monkeypatch.setattr(merge_module, "_exchange_files", exchange)
    monkeypatch.setattr(merge_module, "_rename_exclusive", rename_exclusive)
    monkeypatch.setattr(merge_module, "sync_directory", skip_sync)
    monkeypatch.setattr("sys.stdin", _Terminal("y\n"))
    monkeypatch.setattr("builtins.input", lambda _prompt="": "y")
    command = ["--recover-preview-promotion", "--clone-target", str(target)]
    assert merge_module.main(command) == 0
    assert _sha256(target) == after
    assert merge_module.main([*command, "--execute"]) == 0
    assert _sha256(target) == (after if recorded else before)
    assert _sha256(backup if recorded else preview) == (before if recorded else after)
    assert marker.exists()
def test_atomic_import_skips_different_strategy_but_activates_same_strategy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target, _ = _world(tmp_path, monkeypatch)
    source = _stage(
        tmp_path / "stage-mixed" / "stage.sqlite3",
        strategies=("safe-strategy", "different-strategy"),
    )
    registry_path = tmp_path / "strategy_source_parity.json"
    registry_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "entries": [
                    {
                        "lottery_type": "DAILY_539",
                        "strategy_id": "safe-strategy",
                        "strategy_version": "v1",
                        "conclusion": "SAME",
                        "compared_periods": 40,
                        "different_periods": 0,
                        "reason": "audit found identical source behavior",
                        "evidence_path": ".task-data/_scratch/parity/report.csv",
                    },
                    {
                        "lottery_type": "DAILY_539",
                        "strategy_id": "different-strategy",
                        "strategy_version": "v1",
                        "conclusion": "DIFFERENT",
                        "compared_periods": 40,
                        "different_periods": 3,
                        "reason": "audit found source behavior differences",
                        "evidence_path": ".task-data/_scratch/parity/report.csv",
                        "repaired_strategy_id": "different-strategy__source_v1",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        merge_module,
        "load_strategy_source_parity",
        lambda: load_strategy_source_parity(registry_path),
    )
    before = target.read_bytes()

    assert merge_module.main(["--source", str(source), FLAG, "--clone-target", str(target)]) == 0
    preview = capsys.readouterr().out
    assert "ACTIVATE DAILY_539|safe-strategy|v1|exec-1" in preview
    assert "ACTIVATE DAILY_539|different-strategy|v1|exec-1" not in preview
    assert "SKIPPED_SOURCE_PARITY DAILY_539|different-strategy|v1|DIFFERENT" in preview
    assert target.read_bytes() == before

    monkeypatch.setattr("sys.stdin", _Terminal("y\n"))
    monkeypatch.setattr("builtins.input", lambda _prompt="": "y")
    assert merge_module.main(
        ["--source", str(source), FLAG, "--execute", "--clone-target", str(target)]
    ) == 0

    with sqlite3.connect(target) as connection:
        assert connection.execute("SELECT COUNT(*) FROM replay_backfill_cells").fetchone() == (2,)
        assert connection.execute(
            "SELECT strategy_id FROM replay_backfill_execution_lineage"
        ).fetchall() == [("safe-strategy",)]
    record = json.loads(
        (target.parent / "clone-merge-changelog.jsonl").read_text(encoding="utf-8").splitlines()[-1]
    )
    assert record["source_parity_skipped"] == ["DAILY_539|different-strategy|v1"]
    assert record["source_parity_allowed"] == []


def test_activated_cohort_would_hold_gate_is_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target, source = _world(tmp_path, monkeypatch)
    with sqlite3.connect(target) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("BEGIN IMMEDIATE")
        record_execution_lineage_decision(
            connection,
            ExecutionLineageDecision(
                decision_id="prior-activation",
                decision_type="ACTIVATE",
                lottery_type="DAILY_539",
                strategy_id="atomic-strategy",
                strategy_version="v1",
                execution_version="exec-old",
                replacement_execution_version=None,
                decision_actor="test",
                decision_basis="synthetic prior decision",
                source_locator="synthetic://prior",
                source_sha256="b" * 64,
            ),
        )
    before_bytes = target.read_bytes()

    assert merge_module.main(["--source", str(source), FLAG, "--clone-target", str(target)]) == 1
    blocked_output = capsys.readouterr()
    assert "WOULD_HOLD DAILY_539|atomic-strategy|v1|exec-1" in blocked_output.out
    assert "refusing to merge: 1 cohorts" in blocked_output.err
    assert target.read_bytes() == before_bytes

    assert merge_module.main(
        [
            "--source",
            str(source),
            FLAG,
            "--accept-activated-holds",
            "--allow-zero-rank-strategy",
            "atomic-strategy",
            "--clone-target",
            str(target),
        ]
    ) == 0
    accepted_output = capsys.readouterr().out
    assert "--accept-activated-holds: these 1 cohorts will be held" in accepted_output
    assert "Preview only; no database or evidence files were written." in accepted_output
    assert target.read_bytes() == before_bytes


def test_execute_uses_one_confirmation_backup_and_changelog_for_import_and_activation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, source = _world(tmp_path, monkeypatch)
    before_hash = _sha256(target)
    original_backup = merge_module._backup
    backup_calls: list[Path] = []
    lease_calls: list[Path] = []
    lock_calls: list[Path] = []
    original_lease = merge_module._lease
    original_lock = merge_module._acquire_writer_lock

    def count_backup(
        current: Path,
        backup: Path,
        *,
        workload_bytes: int = 0,
        preserve_failed: bool = False,
        require_clone: bool = False,
        integrity_evidence: merge_module.IntegrityEvidence | None = None,
    ) -> merge_module.BackupArtifact:
        backup_calls.append(backup)
        return original_backup(
            current,
            backup,
            workload_bytes=workload_bytes,
            preserve_failed=preserve_failed,
            require_clone=require_clone,
            integrity_evidence=integrity_evidence,
        )

    @contextmanager
    def count_lease(path: Path, task_id: str) -> Generator[None]:
        lease_calls.append(path)
        with original_lease(path, task_id):
            yield

    @contextmanager
    def count_lock(path: Path) -> Generator[None]:
        lock_calls.append(path)
        with original_lock(path):
            yield

    monkeypatch.setattr(merge_module, "_backup", count_backup)
    monkeypatch.setattr(merge_module, "_lease", count_lease)
    monkeypatch.setattr(merge_module, "_acquire_writer_lock", count_lock)
    terminal_master, terminal_slave = pty.openpty()
    terminal_input = os.fdopen(terminal_slave, "r", encoding="utf-8")
    type_answer_when_prompted(monkeypatch, terminal_master, b"y\n")
    monkeypatch.setattr("sys.stdin", terminal_input)
    try:
        assert merge_module.main(
            ["--source", str(source), FLAG, "--execute", "--clone-target", str(target)]
        ) == 0
    finally:
        terminal_input.close()
        os.close(terminal_master)

    assert len(backup_calls) == 1
    assert len(lease_calls) == 1
    assert len(lock_calls) == 1
    assert not lease_calls[0].exists()
    assert backup_calls[0].is_file()
    after_hash = _sha256(target)
    assert after_hash != before_hash
    changelog = target.parent / "clone-merge-changelog.jsonl"
    records = [json.loads(line) for line in changelog.read_text(encoding="utf-8").splitlines()]
    assert len(records) == 1
    record = records[0]
    assert record["operation"] == "merge_and_activate_single_version_cohorts"
    assert record["before_sha256"] == before_hash
    assert record["after_sha256"] == after_hash
    assert record["added_rows"]["replay_backfill_cells"] == 1
    assert record["activated_cohorts"] == 1
    assert record["multi_version_cohorts_not_activated"] == 0
    with sqlite3.connect(target) as connection:
        assert connection.execute("SELECT COUNT(*) FROM replay_backfill_cells").fetchone() == (1,)
        assert connection.execute(
            "SELECT decision_type FROM replay_backfill_execution_lineage"
        ).fetchall() == [("ACTIVATE",)]


def test_activation_failure_restores_the_original_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, source = _world(tmp_path, monkeypatch)
    before_bytes = target.read_bytes()
    monkeypatch.setattr("sys.stdin", _Terminal("y\n"))
    monkeypatch.setattr("builtins.input", lambda _prompt="": "y")

    def fail_activation(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("injected activation failure")

    monkeypatch.setattr(merge_module, "record_single_version_activations", fail_activation)
    assert merge_module.main(
        ["--source", str(source), FLAG, "--execute", "--clone-target", str(target)]
    ) == 1

    assert target.read_bytes() == before_bytes
    assert not (target.parent / f"{target.name}.lease.json").exists()
    with sqlite3.connect(target) as connection:
        assert connection.execute("SELECT COUNT(*) FROM replay_backfill_cells").fetchone() == (0,)
        assert connection.execute(
            "SELECT COUNT(*) FROM replay_backfill_execution_lineage"
        ).fetchone() == (0,)
    assert not (target.parent / "clone-merge-changelog.jsonl").exists()
    assert len(list(target.parent.glob("*.sqlite3"))) == 2


def _after_preparation(
    monkeypatch: pytest.MonkeyPatch, change: Any
) -> None:
    """Run ``change`` on the target right after its pre-confirmation checks."""
    original = merge_module._prepare_import_target

    def prepare_then_change(
        target: Path, *, check_foreign_keys: bool = False
    ) -> Any:
        snapshot = original(target, check_foreign_keys=check_foreign_keys)
        change(target)
        return snapshot

    monkeypatch.setattr(merge_module, "_prepare_import_target", prepare_then_change)


def test_target_changed_after_its_check_is_refused_without_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target, source = _world(tmp_path, monkeypatch)
    changed: list[str] = []

    def change(path: Path) -> None:
        with sqlite3.connect(path) as connection:
            connection.execute("PRAGMA user_version=7")
        changed.append(_sha256(path))

    _after_preparation(monkeypatch, change)
    monkeypatch.setattr("sys.stdin", _Terminal("y\n"))
    monkeypatch.setattr("builtins.input", lambda _prompt="": "y")

    assert merge_module.main(
        ["--source", str(source), FLAG, "--execute", "--clone-target", str(target)]
    ) == 1

    assert "target, stage or manifest changed while waiting for space" in (
        capsys.readouterr().err
    )
    assert _sha256(target) == changed[0]
    assert not (target.parent / "clone-merge-changelog.jsonl").exists()


def test_post_write_foreign_key_violation_restores_the_original_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target, source = _world(tmp_path, monkeypatch)
    before_bytes = target.read_bytes()
    original_readback = merge_module._readback

    def readback_then_orphan(*args: Any, **kwargs: Any) -> None:
        original_readback(*args, **kwargs)
        with sqlite3.connect(target) as connection:
            connection.execute("PRAGMA foreign_keys=OFF")
            connection.execute("CREATE TABLE orphan_parent (id INTEGER PRIMARY KEY)")
            connection.execute("CREATE TABLE orphan (id INTEGER REFERENCES orphan_parent(id))")
            connection.execute("INSERT INTO orphan VALUES (404)")

    monkeypatch.setattr(merge_module, "_readback", readback_then_orphan)
    monkeypatch.setattr("sys.stdin", _Terminal("y\n"))
    monkeypatch.setattr("builtins.input", lambda _prompt="": "y")

    assert merge_module.main(
        ["--source", str(source), FLAG, "--execute", "--clone-target", str(target)]
    ) == 1

    assert "foreign-key violations" in capsys.readouterr().err
    assert target.read_bytes() == before_bytes
    assert not (target.parent / "clone-merge-changelog.jsonl").exists()


def test_promoted_preview_refuses_a_target_changed_after_its_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target, source = _world(tmp_path, monkeypatch)
    changed: list[str] = []
    confirmation_calls: list[str] = []

    def change(path: Path) -> None:
        with sqlite3.connect(path) as connection:
            connection.execute("PRAGMA user_version=7")
        changed.append(_sha256(path))

    def confirm(prompt: str, **_kwargs: object) -> str:
        confirmation_calls.append(prompt)
        return "y"

    _after_preparation(monkeypatch, change)
    monkeypatch.setattr(merge_module, "confirm_owner_write", confirm)
    monkeypatch.setattr("sys.stdin", _Terminal("y\n"))

    assert merge_module.main(
        [
            "--source", str(source), FLAG, "--promote-preview", "--execute",
            "--clone-target", str(target),
        ]
    ) == 1

    assert "target changed during preview" in capsys.readouterr().err
    assert confirmation_calls == []
    assert _sha256(target) == changed[0]
    assert not (target.parent / "clone-merge-changelog.jsonl").exists()


def test_promoted_preview_foreign_key_violation_is_never_promoted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target, source = _world(tmp_path, monkeypatch)
    before_bytes = target.read_bytes()
    original_readback = merge_module._readback
    previews: list[Path] = []

    def readback_then_orphan(*args: Any, **kwargs: Any) -> None:
        original_readback(*args, **kwargs)
        previews.append(args[1])
        if len(previews) == 1:  # leave the pre-confirmation preview intact
            return
        with sqlite3.connect(args[1]) as connection:
            connection.execute("PRAGMA foreign_keys=OFF")
            connection.execute("CREATE TABLE orphan_parent (id INTEGER PRIMARY KEY)")
            connection.execute("CREATE TABLE orphan (id INTEGER REFERENCES orphan_parent(id))")
            connection.execute("INSERT INTO orphan VALUES (404)")

    def confirm(_prompt: str, **_kwargs: object) -> str:
        return "y"

    monkeypatch.setattr(merge_module, "_readback", readback_then_orphan)
    monkeypatch.setattr(merge_module, "confirm_owner_write", confirm)
    monkeypatch.setattr("sys.stdin", _Terminal("y\n"))

    assert merge_module.main(
        [
            "--source", str(source), FLAG, "--promote-preview", "--execute",
            "--clone-target", str(target),
        ]
    ) == 1

    assert len(previews) == 2
    assert "foreign-key violations" in capsys.readouterr().err
    assert target.read_bytes() == before_bytes
    assert not (target.parent / "clone-merge-changelog.jsonl").exists()


def test_preconfirmation_foreign_key_violation_is_rejected_before_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target, source = _world(tmp_path, monkeypatch)
    with sqlite3.connect(target) as connection:
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute("CREATE TABLE preflight_parent (id INTEGER PRIMARY KEY)")
        connection.execute(
            "CREATE TABLE preflight_child (parent_id INTEGER REFERENCES preflight_parent(id))"
        )
        connection.execute("INSERT INTO preflight_child VALUES (404)")
    before_bytes = target.read_bytes()
    confirmation_calls: list[str] = []

    def confirm(prompt: str, **_kwargs: object) -> str:
        confirmation_calls.append(prompt)
        return "y"

    monkeypatch.setattr(merge_module, "confirm_owner_write", confirm)

    assert merge_module.main(
        [
            "--source", str(source), FLAG, "--promote-preview", "--execute",
            "--clone-target", str(target),
        ]
    ) == 1

    assert "foreign-key violations before confirmation" in capsys.readouterr().err
    assert confirmation_calls == []
    assert target.read_bytes() == before_bytes


def test_combined_path_refuses_a_backup_that_differs_from_the_checked_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target, source = _world(tmp_path, monkeypatch)
    original_backup = merge_module._backup
    changed: list[str] = []

    def tamper_then_backup(*args: Any, **kwargs: Any) -> Any:
        with sqlite3.connect(target) as connection:
            connection.execute("PRAGMA user_version=7")
        changed.append(_sha256(target))
        return original_backup(*args, **kwargs)

    monkeypatch.setattr(merge_module, "_backup", tamper_then_backup)
    monkeypatch.setattr("sys.stdin", _Terminal("y\n"))
    monkeypatch.setattr("builtins.input", lambda _prompt="": "y")

    assert merge_module.main(
        ["--source", str(source), FLAG, "--execute", "--clone-target", str(target)]
    ) == 1

    assert "backup does not match the approved target snapshot" in capsys.readouterr().err
    assert _sha256(target) == changed[0]
    assert not (target.parent / "clone-merge-changelog.jsonl").exists()


def test_combined_path_announces_its_wait_only_with_execute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target, source = _world(tmp_path, monkeypatch)
    arguments = ["--source", str(source), FLAG, "--clone-target", str(target)]
    assert merge_module.main(arguments) == 0
    assert "正在檢查正式庫" not in "".join(capsys.readouterr())

    monkeypatch.setattr("sys.stdin", _Terminal("n\n"))
    monkeypatch.setattr("builtins.input", lambda _prompt="": "n")
    assert merge_module.main([*arguments, "--execute"]) == 1

    assert "正在檢查正式庫" in capsys.readouterr().err


@pytest.mark.parametrize("obstacle", ["other-lease", "hot-journal", "writer-lock"])
def test_external_recovery_obstacles_block_before_write_and_keep_hash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    obstacle: str,
) -> None:
    target, source = _world(tmp_path, monkeypatch)
    before_hash = _sha256(target)
    lease = target.parent / f"{target.name}.lease.json"
    journal = Path(f"{target}-journal")
    if obstacle == "other-lease":
        lease.write_text('{"task_id":"other-owner"}', encoding="utf-8")
    elif obstacle == "hot-journal":
        journal.write_bytes(b"other-owner journal")

    monkeypatch.setattr("sys.stdin", _Terminal("y\n"))
    monkeypatch.setattr("builtins.input", lambda _prompt="": "y")

    if obstacle == "writer-lock":
        with merge_module._acquire_writer_lock(target):
            assert merge_module.main(
                ["--source", str(source), FLAG, "--execute", "--clone-target", str(target)]
            ) == 1
    else:
        assert merge_module.main(
            ["--source", str(source), FLAG, "--execute", "--clone-target", str(target)]
        ) == 1

    assert _sha256(target) == before_hash
    if obstacle == "other-lease":
        assert lease.read_text(encoding="utf-8") == '{"task_id":"other-owner"}'
    if obstacle == "hot-journal":
        assert journal.read_bytes() == b"other-owner journal"


@pytest.mark.parametrize(
    "moment",
    ["before-preview", "before-prompt", "after-prompt", "after-lock", "after-locked-preview"],
)
def test_atomic_import_refuses_reserved_space_at_every_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    moment: str,
) -> None:
    target, source = _world(tmp_path, monkeypatch)
    free = 10 * 1024**3

    def disk_usage(_path: object) -> SimpleNamespace:
        return SimpleNamespace(free=free)

    monkeypatch.setattr(merge_module.shutil, "disk_usage", disk_usage)
    monkeypatch.setattr(msa_space_lease, "_read_available_bytes", lambda: free)
    leases = tmp_path / ".task-data" / "_scratch" / "space-leases"
    before = target.read_bytes()
    previews: list[str] = []
    prompts: list[str] = []
    original_preview = merge_module._preview_atomic_import
    original_lock = merge_module._acquire_writer_lock

    def reserve() -> None:
        leases.mkdir(parents=True, exist_ok=True)
        (leases / "other-task.json").write_text(
            json.dumps(
                {
                    "code": "other-task",
                    "need_gib": 9.5,
                    "pid": os.getpid(),
                    "created_at": "2000-01-01T00:00:00+00:00",
                    "expires_at": "2999-01-01T00:00:00+00:00",
                }
            )
        )

    def preview(*args: Any, **kwargs: Any) -> Any:
        result = original_preview(*args, **kwargs)
        previews.append("done")
        if (moment, len(previews)) in {("before-prompt", 1), ("after-locked-preview", 2)}:
            reserve()
        return result

    def answer(prompt: str = "") -> str:
        prompts.append(prompt)
        if moment == "after-prompt":
            reserve()
        return "y"

    @contextmanager
    def lock_then_reserve(path: Path) -> Generator[None]:
        with original_lock(path):
            if moment == "after-lock":
                reserve()
            yield

    monkeypatch.setattr(merge_module, "_preview_atomic_import", preview)
    monkeypatch.setattr(merge_module, "_acquire_writer_lock", lock_then_reserve)
    monkeypatch.setattr("builtins.input", answer)
    monkeypatch.setattr(sys, "stdin", _Terminal())
    run_lease_command = msa_merge_space._run_lease_command

    def timeout_wait(root: Path, arguments: list[str]) -> tuple[int, str]:
        if arguments[0] == "wait":
            return 4, "WAIT_TIMEOUT import waited_minutes=60.00"
        return run_lease_command(root, arguments)

    monkeypatch.setattr(msa_merge_space, "_run_lease_command", timeout_wait)
    monkeypatch.setattr(msa_space_lease, "_ALLOWED_PATH_ROOTS", (tmp_path,))
    if moment == "before-preview":
        reserve()

    status = merge_module.main(
        ["--source", str(source), FLAG, "--clone-target", str(target), "--execute"]
    )

    assert status == 1
    captured = capsys.readouterr()
    assert "other-task" in captured.out + captured.err
    if moment in {"after-lock", "after-locked-preview"}:
        assert "不等待或重試" in captured.err
        assert "SPACE_WAIT" not in captured.out
    assert len(previews) == {
        "before-preview": 0,
        "before-prompt": 1,
        "after-prompt": 1,
        "after-lock": 1,
        "after-locked-preview": 2,
    }[moment]
    assert bool(prompts) is (moment not in {"before-preview", "before-prompt"})
    assert target.read_bytes() == before
    assert not list(leases.glob("msa-merge-import-*.json"))
    assert not list(target.parent.glob(f"{target.name}.2*.sqlite3"))


def test_later_lease_is_blocked_during_preview_and_owner_prompt_is_reached(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target, source = _world(tmp_path, monkeypatch)
    before = target.read_bytes()
    free = 3 * 1024**3
    estimate = msa_merge_space.estimate_space(0, 0, 0, floor_bytes=2 * 1024**3)
    lease_root = tmp_path / ".task-data" / "_scratch" / "space-leases"
    later_status: list[int] = []
    later_wait_status: list[int] = []
    waiter_threads: list[threading.Thread] = []
    preview_calls: list[Path | None] = []
    prompts: list[str] = []
    tried_later = False
    original_copy = merge_module._copy_stage_rows

    def fixed_estimate(
        _source: Path, _target: Path, *, floor_bytes: int, promote_preview: bool = False
    ) -> msa_merge_space.SpaceEstimate:
        del floor_bytes, promote_preview
        return estimate

    def fake_disk_usage(_path: str | os.PathLike[str]) -> Any:
        return SimpleNamespace(free=free)

    def no_version_check(*_args: object) -> int:
        return 0

    monkeypatch.setattr(merge_module, "estimate_stage", fixed_estimate)
    monkeypatch.setattr(
        merge_module.shutil,
        "disk_usage",
        fake_disk_usage,
    )
    monkeypatch.setattr(msa_space_lease, "_read_available_bytes", lambda: free)
    monkeypatch.setattr(msa_space_lease, "_ALLOWED_PATH_ROOTS", (tmp_path,))
    monkeypatch.setattr(msa_space_lease, "check_official_tool_version", no_version_check)
    monkeypatch.setenv("MSA_SPACE_LEASE_ROOT", str(lease_root))

    def copy_rows(*args: Any, **kwargs: Any) -> tuple[int, int]:
        nonlocal tried_later
        if not tried_later:
            tried_later = True
            own_leases = list(lease_root.glob("msa-merge-import-*.json"))
            assert len(own_leases) == 1
            lease = json.loads(own_leases[0].read_text(encoding="utf-8"))
            preview_path = Path(lease["paths"][0])
            assert preview_path.is_file()
            later_status.append(
                msa_space_lease.main(
                    [
                        "acquire",
                        "--code",
                        "later-task",
                        "--need-gib",
                        "2",
                        "--pid",
                        str(os.getpid()),
                        "--max-heavy",
                        "1000000",
                    ]
                )
            )

            def wait_for_capacity() -> None:
                later_wait_status.append(
                    msa_space_lease.main(
                        [
                            "wait",
                            "--code",
                            "later-task",
                            "--need-gib",
                            "2",
                            "--floor-gib",
                            "1",
                            "--max-minutes",
                            "0.25",
                            "--poll-seconds",
                            "0.01",
                            "--report-seconds",
                            "1",
                        ]
                    )
                )

            waiter = threading.Thread(target=wait_for_capacity, daemon=True)
            waiter_threads.append(waiter)
            waiter.start()
        return original_copy(*args, **kwargs)

    def stop_at_prompt(*args: Any, **_kwargs: object) -> str:
        prompts.append(str(args[0]) if args else "")
        return "n"

    def count_preview(*args: Any, **kwargs: Any) -> Any:
        preview_calls.append(kwargs.get("preview_path"))
        return original_preview(*args, **kwargs)

    original_preview = merge_module._preview_atomic_import
    monkeypatch.setattr(merge_module, "_copy_stage_rows", copy_rows)
    monkeypatch.setattr(merge_module, "_preview_atomic_import", count_preview)
    monkeypatch.setattr(merge_module, "confirm_owner_write", stop_at_prompt)
    monkeypatch.setattr(sys, "stdin", _Terminal())

    result = merge_module.main(
        ["--source", str(source), FLAG, "--clone-target", str(target), "--execute"]
    )
    for waiter in waiter_threads:
        waiter.join(timeout=20)
        assert not waiter.is_alive()

    output = capsys.readouterr().out
    assert result == 1
    assert later_status == [4]
    assert later_wait_status == [0]
    assert "WAIT_COMMAND=tools/msa_space_lease.py wait --code later-task" in output
    assert len(preview_calls) == 1
    assert len(prompts) == 1
    assert target.read_bytes() == before
    assert not list(lease_root.glob("msa-merge-import-*.json"))
    assert (lease_root / "later-task.json").exists()
    assert msa_space_lease.main(["release", "--code", "later-task"]) == 0


def test_space_recovery_reaches_prompt_without_repeating_preview(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target, source = _world(tmp_path, monkeypatch)
    before = target.read_bytes()
    free = {"bytes": 5 * 1024**3}
    estimate = msa_merge_space.estimate_space(0, 0, 0, floor_bytes=4 * 1024**3)
    lease_root = tmp_path / ".task-data" / "_scratch" / "space-leases"
    preview_calls: list[Path | None] = []
    prompts: list[str] = []
    original_preview = merge_module._preview_atomic_import
    original_lease_command = msa_merge_space._run_lease_command
    wait_calls: list[list[str]] = []

    def fixed_estimate(
        _source: Path, _target: Path, *, floor_bytes: int, promote_preview: bool = False
    ) -> msa_merge_space.SpaceEstimate:
        del floor_bytes, promote_preview
        return estimate

    def fake_disk_usage(_path: str | os.PathLike[str]) -> Any:
        return SimpleNamespace(free=free["bytes"])

    def no_version_check(*_args: object) -> int:
        return 0

    def skip_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(merge_module, "estimate_stage", fixed_estimate)
    monkeypatch.setattr(
        merge_module.shutil,
        "disk_usage",
        fake_disk_usage,
    )
    monkeypatch.setattr(msa_space_lease, "_read_available_bytes", lambda: free["bytes"])
    monkeypatch.setattr(msa_space_lease, "_ALLOWED_PATH_ROOTS", (tmp_path,))
    monkeypatch.setattr(msa_space_lease, "check_official_tool_version", no_version_check)
    monkeypatch.setattr(msa_space_lease.time, "sleep", skip_sleep)
    monkeypatch.setenv("MSA_SPACE_LEASE_ROOT", str(lease_root))

    def recover_space(root: Path, arguments: list[str]) -> tuple[int, str]:
        if arguments[0] == "wait":
            wait_calls.append(arguments)
            free["bytes"] = 5 * 1024**3
        return original_lease_command(root, arguments)

    def reduce_space_after_preview(*args: Any, **kwargs: Any) -> Any:
        preview_calls.append(kwargs.get("preview_path"))
        result = original_preview(*args, **kwargs)
        free["bytes"] = 3 * 1024**3
        return result

    def stop_at_prompt(*args: Any, **_kwargs: object) -> str:
        prompts.append(str(args[0]) if args else "")
        return "n"

    monkeypatch.setattr(msa_merge_space, "_run_lease_command", recover_space)
    monkeypatch.setattr(merge_module, "_preview_atomic_import", reduce_space_after_preview)
    monkeypatch.setattr(merge_module, "confirm_owner_write", stop_at_prompt)
    monkeypatch.setattr(sys, "stdin", _Terminal())

    result = merge_module.main(
        ["--source", str(source), FLAG, "--clone-target", str(target), "--execute"]
    )

    output = capsys.readouterr().out
    assert result == 1
    assert len(preview_calls) == 1
    assert len(wait_calls) == 1
    assert wait_calls[0][wait_calls[0].index("--max-minutes") + 1] == "60"
    assert wait_calls[0][wait_calls[0].index("--poll-seconds") + 1] == "60"
    assert wait_calls[0][wait_calls[0].index("--report-seconds") + 1] == "60"
    assert "short 1073741824 bytes" in output
    assert len(prompts) == 1
    assert target.read_bytes() == before
    assert not list(lease_root.glob("msa-merge-import-*.json"))


def test_wait_timeout_after_preview_stops_before_prompt_and_releases_lease(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target, source = _world(tmp_path, monkeypatch)
    before = target.read_bytes()
    free = {"bytes": 5 * 1024**3}
    estimate = msa_merge_space.estimate_space(0, 0, 0, floor_bytes=4 * 1024**3)
    lease_root = tmp_path / ".task-data" / "_scratch" / "space-leases"
    preview_calls = 0
    prompts: list[str] = []
    original_preview = merge_module._preview_atomic_import
    original_lease_command = msa_merge_space._run_lease_command

    def fixed_estimate(
        _source: Path, _target: Path, *, floor_bytes: int, promote_preview: bool = False
    ) -> msa_merge_space.SpaceEstimate:
        del floor_bytes, promote_preview
        return estimate

    def fake_disk_usage(_path: str | os.PathLike[str]) -> Any:
        return SimpleNamespace(free=free["bytes"])

    def no_version_check(*_args: object) -> int:
        return 0

    monkeypatch.setattr(merge_module, "estimate_stage", fixed_estimate)
    monkeypatch.setattr(
        merge_module.shutil,
        "disk_usage",
        fake_disk_usage,
    )
    monkeypatch.setattr(msa_space_lease, "_read_available_bytes", lambda: free["bytes"])
    monkeypatch.setattr(msa_space_lease, "_ALLOWED_PATH_ROOTS", (tmp_path,))
    monkeypatch.setattr(msa_space_lease, "check_official_tool_version", no_version_check)
    monkeypatch.setenv("MSA_SPACE_LEASE_ROOT", str(lease_root))

    def timeout_wait(root: Path, arguments: list[str]) -> tuple[int, str]:
        if arguments[0] == "wait":
            return 4, "WAIT_TIMEOUT import waited_minutes=60.00"
        return original_lease_command(root, arguments)

    def reduce_space_after_preview(*args: Any, **kwargs: Any) -> Any:
        nonlocal preview_calls
        preview_calls += 1
        result = original_preview(*args, **kwargs)
        free["bytes"] = 3 * 1024**3
        return result

    def stop_at_prompt(*args: Any, **_kwargs: object) -> str:
        prompts.append(str(args[0]) if args else "")
        return "n"

    monkeypatch.setattr(msa_merge_space, "_run_lease_command", timeout_wait)
    monkeypatch.setattr(merge_module, "_preview_atomic_import", reduce_space_after_preview)
    monkeypatch.setattr(merge_module, "confirm_owner_write", stop_at_prompt)
    monkeypatch.setattr(sys, "stdin", _Terminal())

    result = merge_module.main(
        ["--source", str(source), FLAG, "--clone-target", str(target), "--execute"]
    )

    captured = capsys.readouterr()
    assert result == 1
    assert preview_calls == 1
    assert not prompts
    assert "預覽已通過，只差空間" in captured.err  # noqa: RUF001
    assert target.read_bytes() == before
    assert not list(lease_root.glob("msa-merge-import-*.json"))
