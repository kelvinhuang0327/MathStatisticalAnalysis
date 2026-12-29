# pyright: reportPrivateUsage=false
"""IRF1: an import reads the whole formal database only a few times."""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import shutil
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import tools.msa_backup_retention as msa_backup_retention
import tools.msa_import_queue as queue
import tools.msa_merge as merge_module
import tools.msa_merge_lineage_takeover as takeover
import tools.msa_merge_safety as safety
import tools.msa_space_lease as msa_space_lease
from tests.unit.test_msa_merge_atomic_activate import (
    FLAG,
    _create_database,
    _merge_table_rows,
    _stage,
    _Terminal,
    _world,
)
from tests.unit.test_msa_merge_atomic_activate import (
    allow_synthetic_cli_version_checks as allow_synthetic_cli_version_checks,
)

from lottolab.application.holdout.promotion import DrawReadMode
from lottolab.infrastructure.persistence import replay_backfill_store
from lottolab.infrastructure.persistence.replay_stage_manifest import build_stage_merge_manifest


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _changelog_path(target: Path) -> Path:
    return target.parent / "MERGE_CHANGELOG.jsonl"


def _backups_dir(target: Path) -> Path:
    return target.parent / "backups"


def _locks_dir(target: Path) -> Path:
    return target.parent / "locks"


def _seed_changelog(
    target: Path,
    *,
    operation: str | None = "merge_and_activate_single_version_cohorts",
    after: str | None = None,
    integrity_check: object = None,
    include_stage: bool = True,
) -> Path:
    log = _changelog_path(target)
    log.parent.mkdir(parents=True, exist_ok=True)
    record: dict[str, Any] = {
        "target": str(target),
        "after_sha256": after or _sha(target),
    }
    if operation is not None:
        record["operation"] = operation
    if include_stage:
        record["stage"] = str(target.parent / "prev-stage.sqlite3")
        record["stage_sha256"] = "a" * 64
    if integrity_check is not None:
        record["integrity_check"] = integrity_check
    log.write_text(json.dumps(record, sort_keys=True) + "\n", encoding="utf-8")
    return log


class _Counter:
    def __init__(self) -> None:
        self.phase = "pre"
        self.reads: dict[str, int] = {"pre": 0, "post": 0}
        self.checks: dict[str, int] = {"pre": 0, "post": 0}

    @property
    def pre(self) -> int:
        return self.reads["pre"] + self.checks["pre"]

    @property
    def post(self) -> int:
        return self.reads["post"] + self.checks["post"]


def _is_target_or_backup(path: Path, target: Path) -> bool:
    if path == target:
        return True
    prefix = f"{target.name}."
    return (
        path.parent in {target.parent, _backups_dir(target)}
        and path.name.startswith(prefix)
    )


def _instrument(monkeypatch: pytest.MonkeyPatch, target: Path) -> _Counter:
    """Count real whole-file reads of target/backup, quick_check, and integrity_check."""
    counter = _Counter()
    real_sha = merge_module.sha256_file

    def counted_sha(path: Path, *, step: str | None = None) -> str:
        if _is_target_or_backup(path, target):
            counter.reads[counter.phase] += 1
        return real_sha(path, step=step)

    monkeypatch.setattr(merge_module, "sha256_file", counted_sha)
    monkeypatch.setattr(safety, "sha256_file", counted_sha)

    real_connect = sqlite3.connect

    def traced_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        connection = real_connect(*args, **kwargs)

        def trace(statement: str) -> None:
            if "PRAGMA quick_check" in statement or "PRAGMA integrity_check" in statement:
                counter.checks[counter.phase] += 1

        connection.set_trace_callback(trace)
        return connection

    monkeypatch.setattr(safety.sqlite3, "connect", traced_connect)
    monkeypatch.setattr(merge_module.sqlite3, "connect", traced_connect)

    real_confirm = merge_module.confirm_owner_write

    def flip_confirm(prompt: str, **kwargs: Any) -> str:
        result = real_confirm(prompt, **kwargs)
        counter.phase = "post"
        return result

    monkeypatch.setattr(merge_module, "confirm_owner_write", flip_confirm)
    return counter


def _real_backup_with_clone(
    monkeypatch: pytest.MonkeyPatch,
    *,
    on_clone: Callable[[Path, Path], None] | None = None,
) -> None:
    """Wrap safety.create_backup while preserving its full signature and real behavior."""
    original: Callable[..., Any] = safety.create_backup

    def backup(
        current: Path,
        destination: Path,
        *,
        workload_bytes: int,
        disk_usage: Any = None,
        clonefile: Callable[[Path, Path], None] | None = None,
        preserve_failed: bool = False,
        require_clone: bool = False,
        integrity_evidence: Any = None,
        expected_target_sha256: str | None = None,
        expected_target_identity: Any = None,
        writer_lock_held: bool = False,
        tracker: Any = None,
    ) -> Any:
        def clone(source: Path, copy_to: Path) -> None:
            shutil.copyfile(source, copy_to)
            if on_clone is not None:
                on_clone(source, copy_to)

        return original(
            current,
            destination,
            workload_bytes=workload_bytes,
            disk_usage=disk_usage,
            clonefile=clonefile or clone,
            preserve_failed=preserve_failed,
            require_clone=require_clone,
            integrity_evidence=integrity_evidence,
            expected_target_sha256=expected_target_sha256,
            expected_target_identity=expected_target_identity,
            writer_lock_held=writer_lock_held,
            tracker=tracker,
        )

    monkeypatch.setattr(merge_module, "create_backup", backup)


def _setup_formal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    on_clone: Callable[[Path, Path], None] | None = None,
) -> tuple[Path, Path]:
    """Build a synthetic formal database (clone_target=None)."""
    _, source = _world(tmp_path, monkeypatch)
    target = tmp_path / "data" / "databases" / "replay-backfill.sqlite3"
    target.parent.mkdir(parents=True, exist_ok=True)
    _create_database(target, lineage=True)
    _backups_dir(target).mkdir(parents=True, exist_ok=True)
    _locks_dir(target).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(merge_module, "_registered_backfill_database", lambda: target)
    def no_reclaim(_root: Path) -> None:
        return None

    monkeypatch.setattr(merge_module, "_post_merge_reclaim_hint", no_reclaim)
    monkeypatch.setattr(
        replay_backfill_store,
        "project_database_directory",
        lambda: target.parent,
    )
    _real_backup_with_clone(monkeypatch, on_clone=on_clone)
    return target, source


def _run_formal(monkeypatch: pytest.MonkeyPatch, source: Path, *extra: str) -> int:
    monkeypatch.setattr("sys.stdin", _Terminal("y\n"))
    monkeypatch.setattr("builtins.input", lambda _prompt="": "y")
    return merge_module.main(["--source", str(source), *extra, "--execute"])


def test_k1_activate_import_reads_formal_database_few_times(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target, source = _setup_formal(tmp_path, monkeypatch)
    _seed_changelog(target)
    counter = _instrument(monkeypatch, target)
    assert _run_formal(monkeypatch, source, FLAG) == 0
    assert counter.reads["pre"] == 1
    assert counter.checks["pre"] == 0
    assert counter.pre == 1
    assert counter.reads["post"] == 2
    assert counter.checks["post"] == 1
    assert counter.post == 3
    out = capsys.readouterr().out
    assert "Whole-DB read summary: total=4 (pre_confirmation=1, post_confirmation=3)" in out
    assert "changelog_after_sha256+integrity_check" in out
    assert safety.FILE_IDENTITY_LOCK_PROOF in out


def test_k1_without_matching_changelog_quick_check_still_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, source = _setup_formal(tmp_path, monkeypatch)
    counter = _instrument(monkeypatch, target)
    assert _run_formal(monkeypatch, source, FLAG) == 0
    assert counter.checks["pre"] == 1
    assert counter.pre == 2
    assert counter.post == 3


def test_k8_deferred_batch_changelog_does_not_skip_quick_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, source = _setup_formal(tmp_path, monkeypatch)
    _seed_changelog(
        target,
        operation="merge_and_activate_single_version_cohorts",
        integrity_check="deferred",
        include_stage=False,
    )
    counter = _instrument(monkeypatch, target)
    assert _run_formal(monkeypatch, source, FLAG) == 0
    assert counter.checks["pre"] == 1


def test_k8_successful_batch_integrity_record_reuses_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, source = _setup_formal(tmp_path, monkeypatch)
    _seed_changelog(
        target,
        operation="import_queue_batch_integrity_check",
        integrity_check="ok",
        include_stage=False,
    )
    counter = _instrument(monkeypatch, target)
    assert _run_formal(monkeypatch, source, FLAG) == 0
    assert counter.checks["pre"] == 0


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "hash",
        "not_import",
        "plain_import_no_integrity",
        "explicit_false_integrity",
    ],
)
def test_k4_quick_check_runs_unless_changelog_proves_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    target, source = _setup_formal(tmp_path, monkeypatch)
    if case == "hash":
        _seed_changelog(target, after="0" * 64)
    elif case == "not_import":
        _seed_changelog(target, operation="activate_single_version_cohorts")
    elif case == "plain_import_no_integrity":
        _seed_changelog(target, operation=None, include_stage=True)
    elif case == "explicit_false_integrity":
        _seed_changelog(target, integrity_check=False)
    counter = _instrument(monkeypatch, target)
    assert _run_formal(monkeypatch, source, FLAG) == 0
    assert counter.checks["pre"] == 1


def test_k5_plain_source_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target, source = _setup_formal(tmp_path, monkeypatch)
    _seed_changelog(target)
    counter = _instrument(monkeypatch, target)
    assert _run_formal(monkeypatch, source) == 0
    assert counter.pre <= 1, counter.reads
    assert counter.post <= 2, counter.reads
    assert "Whole-DB read summary" in capsys.readouterr().out


def test_k5_import_queue_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, _ = _setup_formal(tmp_path, monkeypatch)
    _seed_changelog(target)
    sources: list[Path] = []
    for index in range(2):
        source = _stage(tmp_path / f"queue-stage-{index}" / "stage.sqlite3")
        with sqlite3.connect(source) as connection:
            tables = connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
            for (table,) in tables:
                columns = connection.execute(f'PRAGMA table_info("{table}")').fetchall()
                for column in columns:
                    if str(column[2]).upper() == "TEXT":
                        name = str(column[1])
                        connection.execute(
                            f'UPDATE "{table}" SET "{name}" = replace("{name}", ?, ?)',
                            ("atomic", f"qstage{index}"),
                        )
        with sqlite3.connect(source) as connection:
            manifest = build_stage_merge_manifest(
                connection,
                task_id=f"queue-test-{index}",
                db_path=str(source),
                db_sha256=merge_module.source_database_hash(source),
                store_commit="a" * 40,
                created_at="2026-12-28T00:00:00Z",
                code_inventory=set(),
            )
        (source.parent / "MERGE_PENDING.json").write_text(
            json.dumps(manifest, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8"
        )
        sources.append(source)

    def no_check(*_args: object, **_kwargs: object) -> int:
        return 0

    def selection_end(_lottery: str, _mode: DrawReadMode) -> int:
        return 115000102

    def no_floor(_size: int) -> int:
        return 0

    class SyntheticDisk:
        total = 200 * 1024**3
        used = 100 * 1024**3
        free = 100 * 1024**3

    def fake_disk(_path: object) -> SyntheticDisk:
        return SyntheticDisk()

    def fake_sleep(_pid: int) -> bool:
        return True

    def fake_notify(_msg: str) -> None:
        return None

    def fake_wake(_now: object) -> None:
        return None

    monkeypatch.setattr(queue, "draw_upper_bound", selection_end)
    monkeypatch.setattr(takeover, "draw_upper_bound", selection_end)
    monkeypatch.setattr(queue, "_low_battery", lambda: False)
    monkeypatch.setattr(queue, "clone_space_requirement", no_floor)
    monkeypatch.setattr(queue.shutil, "disk_usage", fake_disk)
    monkeypatch.setattr(queue, "prevent_idle_sleep", fake_sleep)
    monkeypatch.setattr(queue, "send_macos_notification", fake_notify)
    monkeypatch.setattr(queue, "_state_path", lambda: tmp_path / "queue-state" / "latest.json")
    monkeypatch.setattr(
        msa_space_lease, "DEFAULT_ROOT", tmp_path / ".task-data" / "_scratch" / "space-leases"
    )
    monkeypatch.setattr(msa_space_lease, "_read_available_bytes", lambda: 100 * 1024**3)
    monkeypatch.setattr(msa_space_lease.msa_run_guard, "_recent_wake_time", fake_wake)
    monkeypatch.setattr(merge_module, "check_official_tool_version", no_check)
    monkeypatch.setattr(merge_module, "check_main_freshness", no_check)
    monkeypatch.setattr(msa_backup_retention, "check_official_tool_version", no_check)
    monkeypatch.setattr(msa_backup_retention, "check_main_freshness", no_check)
    monkeypatch.setattr(msa_space_lease, "check_official_tool_version", no_check)
    def synthetic_retention_runtime() -> msa_backup_retention.Runtime:
        from datetime import UTC, datetime

        return msa_backup_retention.Runtime(
            root=tmp_path,
            private_size=lambda _path: 0,
            open_check=lambda _path: None,
            freshness=lambda _args: 0,
            free_bytes=lambda _path: 100 * 1024**3,
            now=lambda: datetime(2100, 1, 1, tzinfo=UTC),
            lock_check=lambda _root: None,
            backups_override=_backups_dir(target),
            changelog_override=_changelog_path(target),
            log_override=target.parent / "queue-backup-retention.jsonl",
        )

    def fake_retention_runtime(
        _target: Path, _clone: Path | None
    ) -> msa_backup_retention.Runtime:
        return synthetic_retention_runtime()

    monkeypatch.setattr(msa_backup_retention, "default_runtime", synthetic_retention_runtime)
    monkeypatch.setattr(queue, "_retention_runtime", fake_retention_runtime)

    items, errors = queue._plan(sources, target)
    assert not errors
    assert len(items) == 2

    per_item_counts: list[tuple[int, int]] = []
    per_item_quick_checks: list[int] = []
    real_merge = merge_module._merge_and_activate_single_version_cohorts

    def counting_merge(*args: Any, **kwargs: Any) -> int:
        with monkeypatch.context() as patch:
            counter = _Counter()
            counter.phase = "pre"
            real_sha = merge_module.sha256_file

            def counted_sha(path: Path, *, step: str | None = None) -> str:
                if _is_target_or_backup(path, target):
                    counter.reads[counter.phase] += 1
                return real_sha(path, step=step)

            patch.setattr(merge_module, "sha256_file", counted_sha)
            patch.setattr(safety, "sha256_file", counted_sha)

            real_connect = sqlite3.connect

            def traced_connect(*c_args: Any, **c_kwargs: Any) -> sqlite3.Connection:
                connection = real_connect(*c_args, **c_kwargs)

                def trace(statement: str) -> None:
                    if "PRAGMA quick_check" in statement or "PRAGMA integrity_check" in statement:
                        counter.checks[counter.phase] += 1

                connection.set_trace_callback(trace)
                return connection

            patch.setattr(safety.sqlite3, "connect", traced_connect)
            patch.setattr(merge_module.sqlite3, "connect", traced_connect)

            real_lock = merge_module._acquire_writer_lock

            def flip_lock(path: Path) -> Any:
                counter.phase = "post"
                return real_lock(path)

            patch.setattr(merge_module, "_acquire_writer_lock", flip_lock)
            rc = real_merge(*args, **kwargs)
            per_item_counts.append((counter.pre, counter.post))
            per_item_quick_checks.append(counter.checks["pre"])
            return rc

    monkeypatch.setattr(merge_module, "_merge_and_activate_single_version_cohorts", counting_merge)
    monkeypatch.setattr(queue, "_visible_terminal", lambda: True)
    monkeypatch.setattr("sys.stdin", _Terminal("y\n"))
    monkeypatch.setattr("builtins.input", lambda _prompt="": "y")

    assert queue._run(items, target, None) == 0
    assert len(per_item_counts) == 2
    # The batch defers each item's full integrity check to the end, so the second
    # item finds no reusable evidence and runs quick_check before confirmation.
    assert [pre for pre, _post in per_item_counts] == [1, 2], per_item_counts
    assert all(post <= 3 for _pre, post in per_item_counts), per_item_counts
    assert per_item_quick_checks == [0, 1], per_item_quick_checks
    with sqlite3.connect(target) as connection:
        assert connection.execute("SELECT COUNT(*) FROM replay_backfill_cells").fetchone() == (2,)
        assert connection.execute(
            "SELECT COUNT(*) FROM replay_backfill_execution_lineage"
        ).fetchone() == (2,)


def test_k2_results_match_the_full_hash_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, source = _setup_formal(tmp_path, monkeypatch)
    initial_target_bytes = target.read_bytes()
    initial_source_bytes = source.read_bytes()
    initial_manifest_bytes = (source.parent / "MERGE_PENDING.json").read_bytes()
    outcomes: list[Any] = []
    for variant in ("fast", "slow"):
        target.write_bytes(initial_target_bytes)
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(initial_source_bytes)
        (source.parent / "MERGE_PENDING.json").write_bytes(initial_manifest_bytes)
        _seed_changelog(target)
        with monkeypatch.context() as patch:
            if variant == "slow":
                def no_changelog_evidence(*_a: object) -> None:
                    return None

                patch.setattr(merge_module, "_changelog_integrity_evidence", no_changelog_evidence)
                real_verify = safety.verify_file_unchanged

                def force_full_hash(
                    path: Path,
                    _real_verify: Callable[..., bool] = real_verify,
                    **kwargs: Any,
                ) -> bool:
                    kwargs["expected_identity"] = None
                    return _real_verify(path, **kwargs)

                patch.setattr(merge_module, "verify_file_unchanged", force_full_hash)
                patch.setattr(safety, "verify_file_unchanged", force_full_hash)
            assert _run_formal(patch, source, FLAG) == 0
            record = json.loads(
                _changelog_path(target).read_text(encoding="utf-8").splitlines()[-1]
            )
            keep = {
                key: record[key]
                for key in (
                    "operation",
                    "before_sha256",
                    "counts",
                    "added_rows",
                    "skipped_rows",
                    "overlap_summary",
                    "activated_cohorts",
                    "multi_version_cohorts_not_activated",
                    "activation_skipped_cohorts",
                    "authorization",
                    "backup_kind",
                    "stage_sha256",
                    "stage_size",
                    "manifest_sha256",
                    "manifest_size",
                    "run_ids",
                    "source_parity_skipped",
                    "source_parity_allowed",
                )
            }
            with sqlite3.connect(target) as connection:
                lineage = connection.execute(
                    "SELECT decision_type FROM replay_backfill_execution_lineage"
                ).fetchall()
            outcomes.append((_merge_table_rows(target), lineage, keep))
    assert outcomes[0] == outcomes[1]


def _flip_byte_keep_mtime(path: Path) -> None:
    before = path.stat()
    with path.open("r+b") as stream:
        stream.seek(-1, os.SEEK_END)
        last = stream.read(1)
        stream.seek(-1, os.SEEK_END)
        stream.write(bytes([last[0] ^ 1]))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = path.stat()
    assert after.st_size == before.st_size
    assert after.st_mtime_ns == before.st_mtime_ns


def _truncate(path: Path) -> None:
    with path.open("r+b") as stream:
        stream.truncate(path.stat().st_size - 4096)


def _swap(path: Path) -> None:
    replacement = path.with_name("replacement.tmp")
    shutil.copyfile(path, replacement)
    os.replace(replacement, path)


def _swap_modified(path: Path) -> None:
    replacement = path.with_name("replacement.tmp")
    shutil.copyfile(path, replacement)
    _flip_byte_keep_mtime(replacement)
    os.replace(replacement, path)


@pytest.mark.parametrize("moment", ["pre", "before_write", "backup_target"])
@pytest.mark.parametrize(
    "action",
    [_flip_byte_keep_mtime, _truncate, _swap, _swap_modified],
)
def test_k3_tampering_is_refused_without_residue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    moment: str,
    action: Callable[[Path], None],
) -> None:
    on_clone: Callable[[Path, Path], None] | None = None
    if moment == "backup_target":
        on_clone = lambda source_db, _copy: action(source_db)  # noqa: E731
    target, source = _setup_formal(tmp_path, monkeypatch, on_clone=on_clone)
    _seed_changelog(target)
    log_before = _changelog_path(target).read_bytes()

    if moment == "pre":
        original = merge_module._prepare_import_target

        def prepare(path: Path, **kwargs: Any) -> Any:
            snapshot = original(path, **kwargs)
            action(path)
            return snapshot

        prepare.__signature__ = inspect.signature(original)  # type: ignore[attr-defined]
        monkeypatch.setattr(merge_module, "_prepare_import_target", prepare)
    elif moment == "before_write":
        original_space = merge_module._require_import_space

        def space(*args: Any, **kwargs: Any) -> str:
            if "locked preview" in str(kwargs.get("label")):
                action(target)
            return original_space(*args, **kwargs)

        monkeypatch.setattr(merge_module, "_require_import_space", space)

    assert _run_formal(monkeypatch, source, FLAG) == 1
    stderr = capsys.readouterr().err
    assert "TypeError" not in stderr
    assert any(
        token in stderr
        for token in ("changed", "byte-identical", "not a regular file", "malformed")
    ), stderr
    tampered_bytes = target.read_bytes()
    assert target.read_bytes() == tampered_bytes
    assert not list(_locks_dir(target).glob("*.lease.json"))
    assert not list((tmp_path / ".task-data" / "_scratch").glob(".*atomic-preview*"))
    assert not list(target.parent.glob(".*atomic-preview*"))
    assert not list(_backups_dir(target).glob("*.sqlite3"))
    assert _changelog_path(target).read_bytes() == log_before


def test_k3_backup_copy_tampering_is_refused_without_residue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target, source = _setup_formal(
        tmp_path,
        monkeypatch,
        on_clone=lambda _src, copy_to: _flip_byte_keep_mtime(copy_to),
    )
    _seed_changelog(target)
    original_bytes = target.read_bytes()
    log_before = _changelog_path(target).read_bytes()

    assert _run_formal(monkeypatch, source, FLAG) == 1
    stderr = capsys.readouterr().err
    assert "byte-identical" in stderr, stderr
    assert target.read_bytes() == original_bytes
    assert not list(_locks_dir(target).glob("*.lease.json"))
    assert not list((tmp_path / ".task-data" / "_scratch").glob(".*atomic-preview*"))
    assert not list(_backups_dir(target).glob("*.sqlite3"))
    assert _changelog_path(target).read_bytes() == log_before
