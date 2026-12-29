#!/usr/bin/env python3
"""Rehearse tools/msa_import_queue.py end-to-end inside a disposable mini project.

The mini project lives outside the main checkout and .task-worktrees so that
every formal path rule, space-lease validation, backup signature check, and
freshness check executes identically to production without touching real data.
"""

from __future__ import annotations

import argparse
import ctypes
import errno
import hashlib
import io
import json
import os
import pty
import re
import select
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import cast

GIB = 1024**3
MIB = 1024**2
MAX_SANDBOX_BYTES = GIB // 2  # 0.5 GiB
HAPPY_PATH_MAX_SECONDS = 180.0
HAPPY_PATH_MAX_RSS_BYTES = GIB
RELATIVE_PATH_MAX_SECONDS = 5.0
QUEUE_PROMPT = b"Import the listed files? [y/N] "
MERGE_PROMPT = b"[y/N] "
ALL_SCENARIOS = (
    "happy-path",
    "interrupt-before-first",
    "interrupt-after-first",
    "main-unrelated-advance",
    "main-tool-change",
    "relative-path",
)
# Only wall-clock timestamp columns are normalized when comparing queue vs single imports.
_TIMESTAMP_COLUMNS = frozenset({"recorded_at", "source_timestamp", "created_at", "updated_at"})
_ARCHIVE_PATHS = (".gitignore", "pyproject.toml", "src", "tools", "config")
_INITIAL_BACKUP_NAME = (
    "replay-backfill.sqlite3.20260101T000000Z.00000000000000000000000000000000.sqlite3"
)
_BATCH_MARKER_REL = Path(
    ".task-data/_scratch/msa-merge-batch-integrity/.replay-backfill.sqlite3.pending-batch-check.json"
)
_CLEAN_ENV_DROP = (
    "PYTHONPATH",
    "MSA_SPACE_LEASE_ROOT",
    "PYTEST_CURRENT_TEST",
    "MSA_OFFICIAL_TOOL_VERSION_CHECK",
    "LOTTOLAB_DATABASE_CONFIG",
    "LOTTOLAB_REPLAY_BACKFILL_DB",
    "GIT_DIR",
    "GIT_COMMON_DIR",
    "GIT_WORK_TREE",
)


class RehearsalSafetyError(ValueError):
    """Raised before writing any byte when rehearsal paths violate isolation."""


@dataclass(frozen=True)
class PtyResult:
    returncode: int
    output: str
    elapsed_seconds: float
    peak_rss_bytes: int
    prompt_count: int
    answered_count: int
    after_first_write_fired: bool


@dataclass(frozen=True)
class ScenarioResult:
    scenario: str
    status: str  # "PASS" or "FAIL"
    elapsed_seconds: float
    peak_rss_bytes: int
    reason: str
    sandbox_bytes: int = 0
    space_reading: str = "real"


@dataclass(frozen=True)
class MiniProject:
    sandbox_root: Path
    mini_root: Path
    origin_git: Path
    db_path: Path
    backup_dir: Path
    initial_backup_path: Path
    stage_paths: tuple[Path, ...]
    base_commit: str
    initial_db_bytes: bytes
    initial_merge_changelog: bytes
    stage_snapshots: tuple[tuple[bytes, bytes], ...]  # (stage.sqlite3, MERGE_PENDING.json)


def _is_same_or_inside(candidate: Path, root: Path) -> bool:
    return candidate == root or candidate.is_relative_to(root)


def _has_symlink_component(start: Path, target: Path) -> bool:
    """Return True if any existing component from start (inclusive) down to target is a symlink."""
    if os.path.lexists(start) and start.is_symlink():
        return True
    try:
        relative = target.relative_to(start)
    except ValueError:
        return os.path.lexists(target) and target.is_symlink()
    current = start
    for part in relative.parts:
        current = current / part
        if os.path.lexists(current) and current.is_symlink():
            return True
    return False


def _canonical_main_root(source_repo: Path) -> Path:
    result = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=source_repo,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RehearsalSafetyError(
            f"cannot resolve git common dir for {source_repo}: {result.stderr.strip()}"
        )
    common_dir = Path(result.stdout.strip()).resolve(strict=True)
    if common_dir.name != ".git":
        raise RehearsalSafetyError(f"unexpected git common dir: {common_dir}")
    return common_dir.parent.resolve(strict=True)


def default_forbidden_roots(source_repo: Path) -> tuple[Path, ...]:
    main_root = _canonical_main_root(source_repo)
    return (main_root, (main_root.parent / ".task-worktrees").resolve(strict=False))


def validate_rehearsal_paths(
    *,
    mini_root: Path,
    db_path: Path,
    sandbox_root: Path,
    forbidden_roots: Sequence[Path],
) -> None:
    """Refuse any path that points into, sits inside, or symlinks into forbidden roots."""
    resolved_forbidden = tuple(root.resolve(strict=False) for root in forbidden_roots)
    for label, path in (
        ("sandbox_root", sandbox_root),
        ("mini_root", mini_root),
        ("db_path", db_path),
    ):
        if not path.is_absolute():
            raise RehearsalSafetyError(f"{label} must be an absolute path: {path}")
        if ".." in path.parts:
            raise RehearsalSafetyError(f"{label} must not contain '..': {path}")

    if os.path.lexists(sandbox_root) and sandbox_root.is_symlink():
        raise RehearsalSafetyError(f"sandbox_root must not be a symlink: {sandbox_root}")
    sandbox_resolved = sandbox_root.resolve(strict=False)
    for forbidden in resolved_forbidden:
        if _is_same_or_inside(sandbox_resolved, forbidden):
            raise RehearsalSafetyError(
                f"sandbox_root {sandbox_resolved} is inside forbidden root {forbidden}"
            )

    if _has_symlink_component(sandbox_root, mini_root):
        raise RehearsalSafetyError(f"mini_root contains a symlink component: {mini_root}")
    mini_resolved = mini_root.resolve(strict=False)
    if not mini_resolved.is_relative_to(sandbox_resolved) or mini_resolved == sandbox_resolved:
        raise RehearsalSafetyError(
            f"mini_root {mini_resolved} must be strictly inside sandbox_root {sandbox_resolved}"
        )
    for forbidden in resolved_forbidden:
        if _is_same_or_inside(mini_resolved, forbidden):
            raise RehearsalSafetyError(
                f"mini_root {mini_resolved} is inside forbidden root {forbidden}"
            )

    if _has_symlink_component(mini_root, db_path):
        raise RehearsalSafetyError(f"db_path contains a symlink component: {db_path}")
    db_resolved = db_path.resolve(strict=False)
    expected_db_dir = (mini_root / "data" / "databases").resolve(strict=False)
    if not db_resolved.is_relative_to(expected_db_dir):
        raise RehearsalSafetyError(
            f"db_path {db_resolved} must stay inside {expected_db_dir}"
        )
    for forbidden in resolved_forbidden:
        if _is_same_or_inside(db_resolved, forbidden):
            raise RehearsalSafetyError(
                f"db_path {db_resolved} points inside forbidden root {forbidden}"
            )


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _clonefile(source: Path, destination: Path) -> None:
    if sys.platform != "darwin":
        raise OSError(errno.ENOTSUP, "APFS clonefile is only available on macOS")
    library = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    clonefile = library.clonefile
    clonefile.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int)
    clonefile.restype = ctypes.c_int
    if clonefile(os.fsencode(source), os.fsencode(destination), 0) != 0:
        err = ctypes.get_errno() or errno.EIO
        raise OSError(err, os.strerror(err), str(destination))


def _directory_bytes(root: Path) -> int:
    total = 0
    for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
        for name in filenames:
            path = Path(dirpath) / name
            try:
                info = path.lstat()
            except OSError:
                continue
            total += info.st_size
    return total


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    command = ["git", *args]
    result = subprocess.run(
        command,
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def _clean_env() -> dict[str, str]:
    env = os.environ.copy()
    for key in _CLEAN_ENV_DROP:
        env.pop(key, None)
    return env


def _export_archive(source_repo: Path, commit: str, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        ["git", "-C", str(source_repo), "archive", "--format=tar", commit, "--", *_ARCHIVE_PATHS],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git archive {commit} failed: {detail}")
    with tarfile.open(fileobj=io.BytesIO(result.stdout), mode="r:") as archive:
        archive.extractall(destination, filter="data")


def _apply_patches(mini_root: Path, patches: Sequence[Path]) -> None:
    for patch_path in patches:
        if not patch_path.is_file():
            raise FileNotFoundError(f"overlay patch not found: {patch_path}")
        check = subprocess.run(
            ["git", "apply", "--check", str(patch_path)],
            cwd=mini_root,
            capture_output=True,
            text=True,
            check=False,
        )
        if check.returncode != 0:
            raise RuntimeError(
                f"overlay patch {patch_path} failed --check: {check.stderr.strip()}"
            )
        applied = subprocess.run(
            ["git", "apply", str(patch_path)],
            cwd=mini_root,
            capture_output=True,
            text=True,
            check=False,
        )
        if applied.returncode != 0:
            raise RuntimeError(f"overlay patch {patch_path} failed: {applied.stderr.strip()}")


def _seed_databases_via_mini_code(
    mini_root: Path, base_commit: str
) -> tuple[Path, tuple[Path, ...]]:
    """Seed formal DB and 3 stage DBs using the candidate commit's own schema code."""
    script = r"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path

mini_root = Path(sys.argv[1])
base_commit = sys.argv[2]
sys.path.insert(0, str(mini_root / "src"))

from lottolab.infrastructure.persistence.replay_backfill_lineage import (
    install_cell_lineage_schema,
    install_execution_lineage_schema,
)
from lottolab.infrastructure.persistence.replay_backfill_store import (
    SCHEMA_CHECKSUM,
    SCHEMA_SQL,
    SCHEMA_VERSION,
)
from lottolab.infrastructure.persistence.replay_stage_manifest import build_stage_merge_manifest

def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()

def init_schema(path: Path, *, lineage: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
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
            if not install_cell_lineage_schema(connection):
                raise RuntimeError("failed to install cell lineage schema")
            connection.commit()
            connection.execute("BEGIN IMMEDIATE")
            if not install_execution_lineage_schema(connection):
                raise RuntimeError("failed to install execution lineage schema")
            connection.commit()

db_path = mini_root / "data" / "databases" / "replay-backfill.sqlite3"
init_schema(db_path, lineage=True)

# Seed one baseline run in the formal DB.
lottery_type = "DAILY_539"
base_run = "rehearsal-baseline"
base_strategy = "rehearsal-baseline-strategy"
base_dataset = f"dataset:{base_run}"
base_draw = "115000002"
base_manifest = {
    "run_id": base_run,
    "lottery_type": lottery_type,
    "execution_version": "exec-1",
    "target_draw_ids": [base_draw],
    "expected_cells": 1,
    "strategies": [
        {
            "strategy_id": base_strategy,
            "strategy_version": "v1",
            "execution_version": "exec-1",
        }
    ],
}
with sqlite3.connect(db_path) as connection:
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute(
        "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells) VALUES(?,?,1)",
        (base_run, json.dumps(base_manifest, separators=(",", ":"))),
    )
    connection.execute(
        "INSERT INTO replay_backfill_targets VALUES(?,?,?,?,?,?,?)",
        (base_run, lottery_type, base_draw, "2026-01-02", "[1,2,3,4,5]", "[6]", base_dataset),
    )
    connection.execute(
        "INSERT INTO replay_backfill_sources VALUES(?,?,?,?,?,?)",
        (base_run, base_dataset, "synthetic", "synthetic://baseline", "c" * 64, 0),
    )
    connection.execute(
        "INSERT INTO replay_backfill_strategy_inventory VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            base_run, lottery_type, base_strategy, "v1", "Baseline Strategy",
            "ONLINE", "REBUILDABLE", "NATIVE_REPLAY", 1, 1, "UNKNOWN", "synthetic",
        ),
    )
    connection.execute(
        "INSERT INTO replay_backfill_cells VALUES(?,?,?,?,?,?,?,?,?,?,?,1)",
        (
            f"cell:{base_run}", lottery_type, base_strategy, "v1", "exec-1",
            base_dataset, base_draw, "2026-01-02", "COMPLETE", f"result:{base_run}",
            json.dumps({"source_history_provenance_status": "VERIFIED"}),
        ),
    )
    connection.execute(
        "INSERT INTO replay_backfill_run_cells VALUES(?,?)",
        (base_run, f"cell:{base_run}"),
    )
    connection.commit()
os.chmod(db_path, 0o600)

# Seed 3 small stage databases (20 draws x 5 tickets = 100 tickets each, < 100 KB each)
# so interrupt-after-first reliably catches the window after item 1 is written.
stage_paths: list[str] = []
for index in range(3):
    stage_dir = mini_root / ".task-data" / "_scratch" / f"rehearsal-stage-{index}"
    stage_path = stage_dir / "stage.sqlite3"
    init_schema(stage_path, lineage=False)
    run_id = f"rehearsal-run-{index}"
    strategy_id = f"rehearsal-strategy-{index}"
    dataset_identity = f"dataset:rehearsal-{index}"
    source_hash = chr(ord("a") + index) * 64
    draw_ids = [str(115000001 + offset) for offset in range(20)]
    manifest_obj = {
        "run_id": run_id,
        "lottery_type": lottery_type,
        "dataset_identity": dataset_identity,
        "source_hash": source_hash,
        "execution_version": "exec-1",
        "target_draw_ids": draw_ids,
        "targets": [
            {
                "draw_number": draw_id,
                "draw_date": f"2026-01-{offset + 1:02d}",
                "source_identity": dataset_identity,
            }
            for offset, draw_id in enumerate(draw_ids)
        ],
        "expected_cells": len(draw_ids),
        "strategies": [
            {
                "strategy_id": strategy_id,
                "strategy_version": "v1",
                "strategy_name": strategy_id,
                "execution_version": "exec-1",
            }
        ],
    }
    with sqlite3.connect(stage_path) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(
            "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells) VALUES(?,?,?)",
            (run_id, json.dumps(manifest_obj, separators=(",", ":")), len(draw_ids)),
        )
        connection.execute(
            "INSERT INTO replay_backfill_sources VALUES(?,?,?,?,?,?)",
            (
                run_id,
                dataset_identity,
                "synthetic",
                f"synthetic://rehearsal-{index}",
                source_hash,
                0,
            ),
        )
        connection.execute(
            "INSERT INTO replay_backfill_strategy_inventory VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                run_id, lottery_type, strategy_id, "v1", strategy_id,
                "ONLINE", "REBUILDABLE", "NATIVE_REPLAY", 1, 1, "UNKNOWN", "synthetic",
            ),
        )
        for offset, draw_id in enumerate(draw_ids):
            draw_date = f"2026-01-{offset + 1:02d}"
            cell_id = f"cell:{run_id}:{offset:02d}"
            connection.execute(
                "INSERT INTO replay_backfill_targets VALUES(?,?,?,?,?,?,?)",
                (run_id, lottery_type, draw_id, draw_date, "[1,2,3,4,5]", "[6]", dataset_identity),
            )
            connection.execute(
                "INSERT INTO replay_backfill_cells VALUES(?,?,?,?,?,?,?,?,?,?,?,1)",
                (
                    cell_id, lottery_type, strategy_id, "v1", "exec-1",
                    dataset_identity, draw_id, draw_date, "COMPLETE",
                    f"result:{run_id}:{offset:02d}",
                    json.dumps({"source_history_provenance_status": "VERIFIED"}),
                ),
            )
            connection.execute(
                "INSERT INTO replay_backfill_run_cells VALUES(?,?)",
                (run_id, cell_id),
            )
            for ticket_no in range(1, 6):
                connection.execute(
                    "INSERT INTO replay_backfill_tickets VALUES(?,?,?,?,?,?,NULL)",
                    (cell_id, ticket_no, "[1,2,3,4,5]", "[]", 5, 0),
                )
        connection.commit()
        manifest = build_stage_merge_manifest(
            connection,
            task_id=f"rehearsal-{index}",
            db_path=str(stage_path),
            db_sha256=file_sha256(stage_path),
            store_commit=base_commit,
            created_at="2026-01-01T00:00:00Z",
            code_inventory=set(),
        )
    (stage_dir / "MERGE_PENDING.json").write_text(
        json.dumps(manifest, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8"
    )
    os.chmod(stage_path, 0o600)
    stage_paths.append(str(stage_path))

print(json.dumps({"db_path": str(db_path), "stage_paths": stage_paths}))
"""
    result = subprocess.run(
        [
            str(mini_root / ".venv" / "bin" / "python"),
            "-B",
            "-c",
            script,
            str(mini_root),
            base_commit,
        ],
        cwd=mini_root,
        capture_output=True,
        text=True,
        check=False,
        env=_clean_env(),
    )
    if result.returncode != 0:
        raise RuntimeError(
            "failed to seed mini project databases:\n"
            f"stdout: {result.stdout}\nstderr: {result.stderr}"
        )
    parsed = cast(dict[str, object], json.loads(result.stdout))
    db_path = Path(str(parsed["db_path"]))
    raw_stages = cast(list[str], parsed["stage_paths"])
    return db_path, tuple(Path(path) for path in raw_stages)


def build_mini_project(
    *,
    source_repo: Path,
    commit: str,
    sandbox_root: Path,
    name: str,
    overlay_patches: Sequence[Path],
    venv_root: Path,
    forbidden_roots: Sequence[Path],
) -> MiniProject:
    mini_root = sandbox_root / name
    db_path = mini_root / "data" / "databases" / "replay-backfill.sqlite3"
    validate_rehearsal_paths(
        mini_root=mini_root,
        db_path=db_path,
        sandbox_root=sandbox_root,
        forbidden_roots=forbidden_roots,
    )
    if mini_root.exists():
        raise FileExistsError(f"mini_root already exists: {mini_root}")
    _export_archive(source_repo, commit, mini_root)
    if overlay_patches:
        _apply_patches(mini_root, overlay_patches)

    _git(mini_root, "init", "-b", "main")
    _git(mini_root, "config", "user.name", "IRH1 Rehearsal")
    _git(mini_root, "config", "user.email", "rehearsal@example.invalid")
    _git(mini_root, "add", "-A")
    _git(mini_root, "commit", "-m", "rehearsal base")

    origin_git = sandbox_root / f"{name}-origin.git"
    origin_git.mkdir(parents=True, exist_ok=False)
    _git(origin_git, "init", "--bare", "-b", "main")
    _git(mini_root, "remote", "add", "origin", str(origin_git))
    _git(mini_root, "push", "-u", "origin", "main")
    _git(mini_root, "fetch", "origin")
    base_commit = _git(mini_root, "rev-parse", "HEAD")

    (mini_root / ".venv").symlink_to(venv_root)
    seeded_db, stage_paths = _seed_databases_via_mini_code(mini_root, base_commit)
    validate_rehearsal_paths(
        mini_root=mini_root,
        db_path=seeded_db,
        sandbox_root=sandbox_root,
        forbidden_roots=forbidden_roots,
    )

    db_dir = mini_root / "data" / "databases"
    registry_path = db_dir / "database-locations.json"
    registry_bytes = (
        json.dumps(
            {
                "version": 1,
                "read_databases": {"LOTTOLAB_REPLAY_BACKFILL_DB": "replay-backfill.sqlite3"},
                "writable_databases": ["replay-backfill.sqlite3"],
            },
            indent=2,
        )
        + "\n"
    ).encode("utf-8")
    registry_path.write_bytes(registry_bytes)
    registry_changelog = {
        "before_sha256": "0" * 64,
        "after_sha256": _sha256_bytes(registry_bytes),
        "task_id": "rehearsal-init",
        "operation": "init",
        "status": "RECORDED",
        "file": "database-locations.json",
        "time_utc": "2026-01-01T00:00:00+00:00",
    }
    (db_dir / "REGISTRY_CHANGELOG.jsonl").write_text(
        json.dumps(registry_changelog, sort_keys=True) + "\n", encoding="utf-8"
    )

    # Seed one real APFS-cloned pre-existing backup so QBS1 (PR 1310) is exercised.
    backup_dir = db_dir / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    initial_backup_path = backup_dir / _INITIAL_BACKUP_NAME
    _clonefile(seeded_db, initial_backup_path)
    os.chmod(initial_backup_path, 0o600)
    merge_changelog_path = db_dir / "MERGE_CHANGELOG.jsonl"
    merge_changelog_bytes = (
        json.dumps(
            {
                "backup": str(initial_backup_path),
                "backup_kind": "apfs_clone",
                "time_utc": "2026-01-01T00:00:00+00:00",
            },
            sort_keys=True,
        )
        + "\n"
    ).encode("utf-8")
    merge_changelog_path.write_bytes(merge_changelog_bytes)
    (mini_root / ".task-data" / "_scratch" / "msa_backup_retention_log").mkdir(
        parents=True, exist_ok=True
    )

    total_bytes = _directory_bytes(sandbox_root)
    if total_bytes > MAX_SANDBOX_BYTES:
        raise RuntimeError(
            f"rehearsal sandbox exceeded 0.5 GiB limit: {total_bytes / MIB:.1f} MiB"
        )

    stage_snapshots = tuple(
        (stage.read_bytes(), (stage.parent / "MERGE_PENDING.json").read_bytes())
        for stage in stage_paths
    )
    return MiniProject(
        sandbox_root=sandbox_root,
        mini_root=mini_root,
        origin_git=origin_git,
        db_path=seeded_db,
        backup_dir=backup_dir,
        initial_backup_path=initial_backup_path,
        stage_paths=stage_paths,
        base_commit=base_commit,
        initial_db_bytes=seeded_db.read_bytes(),
        initial_merge_changelog=merge_changelog_bytes,
        stage_snapshots=stage_snapshots,
    )


def _create_origin_commit(
    project: MiniProject,
    *,
    relative_path: str,
    append_text: str,
    message: str,
) -> str:
    """Create a commit object in origin.git without advancing refs/heads/main."""
    clone_dir = project.sandbox_root / f"origin-prep-{time.monotonic_ns()}"
    try:
        _git(project.sandbox_root, "clone", str(project.origin_git), str(clone_dir))
        _git(clone_dir, "config", "user.name", "IRH1 Origin")
        _git(clone_dir, "config", "user.email", "origin@example.invalid")
        target = clone_dir / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        existing = target.read_text(encoding="utf-8") if target.exists() else ""
        target.write_text(existing + append_text, encoding="utf-8")
        _git(clone_dir, "add", relative_path)
        _git(clone_dir, "commit", "-m", message)
        sha = _git(clone_dir, "rev-parse", "HEAD")
        _git(clone_dir, "push", "origin", f"{sha}:refs/heads/rehearsal-staged-{sha[:8]}")
        return sha
    finally:
        shutil.rmtree(clone_dir, ignore_errors=True)


def _read_pending_written_count(mini_root: Path) -> int:
    marker = mini_root / _BATCH_MARKER_REL
    if not marker.is_file():
        return 0
    try:
        data = cast(dict[str, object], json.loads(marker.read_text(encoding="utf-8")))
        written = data.get("written_items")
        return len(cast(list[object], written)) if isinstance(written, list) else 0
    except (OSError, json.JSONDecodeError, ValueError):
        return 0


def run_in_pty(
    command: Sequence[str],
    *,
    mini_root: Path,
    db_path: Path,
    sandbox_root: Path,
    forbidden_roots: Sequence[Path],
    prompt: bytes = QUEUE_PROMPT,
    answer: bytes = b"y\n",
    max_answers: int = 1,
    timeout_seconds: float = 180.0,
    on_prompt: Callable[[subprocess.Popen[bytes]], None] | None = None,
    on_after_first_write: Callable[[subprocess.Popen[bytes]], None] | None = None,
    test_free_space_bytes: int | None = None,
) -> PtyResult:
    """Run one command inside a PTY, answering only the explicit prompt."""
    validate_rehearsal_paths(
        mini_root=mini_root,
        db_path=db_path,
        sandbox_root=sandbox_root,
        forbidden_roots=forbidden_roots,
    )
    master, slave = pty.openpty()
    started = time.perf_counter()
    output_chunks: list[bytes] = []
    prompt_count = 0
    answered_count = 0
    fired_after_first = False
    peak_rss_bytes = 0
    proc: subprocess.Popen[bytes] | None = None
    try:
        env = _clean_env()
        if test_free_space_bytes is not None:
            env = test_space_environment(mini_root, test_free_space_bytes)
        proc = subprocess.Popen(
            list(command),
            stdin=slave,
            stdout=slave,
            stderr=slave,
            cwd=mini_root,
            env=env,
            start_new_session=True,
            close_fds=True,
        )
        os.close(slave)
        slave = -1
        while True:
            if time.perf_counter() - started > timeout_seconds:
                with suppress_os_error():
                    os.killpg(proc.pid, signal.SIGKILL)
                break
            if (
                on_after_first_write is not None
                and not fired_after_first
                and answered_count > 0
                and _read_pending_written_count(mini_root) >= 1
            ):
                fired_after_first = True
                on_after_first_write(proc)
            ready, _, _ = select.select([master], [], [], 0.005)
            if ready:
                try:
                    chunk = os.read(master, 8192)
                except OSError:
                    chunk = b""
                if not chunk:
                    break
                output_chunks.append(chunk)
                combined = b"".join(output_chunks)
                seen_prompts = combined.count(prompt)
                if seen_prompts > prompt_count:
                    prompt_count = seen_prompts
                    if on_prompt is not None and prompt_count == 1:
                        on_prompt(proc)
                    elif answered_count < max_answers:
                        os.write(master, answer)
                        answered_count += 1
                    else:
                        os.write(master, b"n\n")
            elif proc.poll() is not None:
                # Drain any trailing PTY bytes before closing.
                while select.select([master], [], [], 0.01)[0]:
                    try:
                        tail = os.read(master, 8192)
                    except OSError:
                        break
                    if not tail:
                        break
                    output_chunks.append(tail)
                break
        if proc.returncode is None:
            _pid, raw_status, rusage = os.wait4(proc.pid, 0)
            returncode = os.waitstatus_to_exitcode(raw_status)
            rss = int(rusage.ru_maxrss)
            peak_rss_bytes = rss if sys.platform == "darwin" else rss * 1024
        else:
            returncode = proc.returncode
    finally:
        if slave >= 0:
            os.close(slave)
        os.close(master)
    elapsed = time.perf_counter() - started
    return PtyResult(
        returncode=returncode,
        output=b"".join(output_chunks).decode("utf-8", errors="replace"),
        elapsed_seconds=elapsed,
        peak_rss_bytes=peak_rss_bytes,
        prompt_count=prompt_count,
        answered_count=answered_count,
        after_first_write_fired=fired_after_first,
    )


def test_space_environment(mini_root: Path, free_bytes: int) -> dict[str, str]:
    """Override disk free-space reads only below this disposable mini project."""
    if free_bytes <= 0:
        raise ValueError("test free-space bytes must be positive")
    root = mini_root.resolve(strict=True)
    shim_dir = mini_root / ".task-data" / "_scratch" / "rehearsal-space-control"
    shim_dir.mkdir(parents=True, exist_ok=True)
    sitecustomize = shim_dir / "sitecustomize.py"
    sitecustomize.write_text(
        "from pathlib import Path\n"
        "import shutil\n"
        f"_MINI_ROOT = Path({str(root)!r})\n"
        f"_TEST_FREE_BYTES = {free_bytes}\n"
        "_REAL_DISK_USAGE = shutil.disk_usage\n"
        "def _rehearsal_disk_usage(path):\n"
        "    result = _REAL_DISK_USAGE(path)\n"
        "    try:\n"
        "        resolved = Path(path).resolve(strict=False)\n"
        "        local = resolved == _MINI_ROOT or resolved.is_relative_to(_MINI_ROOT)\n"
        "    except (OSError, RuntimeError):\n"
        "        local = False\n"
        "    if not local:\n"
        "        return result\n"
        "    return type(result)(result.total, result.used, _TEST_FREE_BYTES)\n"
        "shutil.disk_usage = _rehearsal_disk_usage\n",
        encoding="utf-8",
    )
    env = _clean_env()
    env["PYTHONPATH"] = str(shim_dir)
    return env


class suppress_os_error:
    def __enter__(self) -> None:
        return None

    def __exit__(self, exc_type: object, _exc: object, _tb: object) -> bool:
        return exc_type is not None and isinstance(exc_type, type) and issubclass(exc_type, OSError)


def dump_normalized_tables(db_path: Path) -> dict[str, list[tuple[object, ...]]]:
    """Read all non-SQLite-internal tables, normalizing only timestamp columns."""
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as connection:
        connection.execute("PRAGMA query_only=ON")
        tables = [
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
                "ORDER BY name"
            ).fetchall()
        ]
        result: dict[str, list[tuple[object, ...]]] = {}
        for table in tables:
            columns = [
                str(col[1])
                for col in connection.execute(f'PRAGMA table_info("{table}")').fetchall()
            ]
            ts_indices = {i for i, col in enumerate(columns) if col in _TIMESTAMP_COLUMNS}
            rows: list[tuple[object, ...]] = []
            for row in connection.execute(f'SELECT * FROM "{table}"').fetchall():
                normalized = tuple(
                    "<TIMESTAMP>" if i in ts_indices and val is not None else val
                    for i, val in enumerate(row)
                )
                rows.append(normalized)
            result[table] = sorted(rows, key=repr)
        return result


def _strategies_in_db(db_path: Path) -> set[str]:
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as connection:
        connection.execute("PRAGMA query_only=ON")
        return {
            str(row[0])
            for row in connection.execute(
                "SELECT DISTINCT strategy_id FROM replay_backfill_execution_lineage "
                "WHERE decision_type='ACTIVATE'"
            ).fetchall()
        }


def _check_integrity(db_path: Path) -> tuple[bool, str]:
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as connection:
        integrity = connection.execute("PRAGMA integrity_check").fetchall()
        fk = connection.execute("PRAGMA foreign_key_check").fetchall()
    if integrity != [("ok",)]:
        return False, f"integrity_check failed: {integrity}"
    if fk:
        return False, f"foreign_key_check failed: {fk}"
    return True, "ok"


def _tail_reason(text: str, limit: int = 240) -> str:
    compact = " | ".join(line.strip() for line in text.splitlines() if line.strip())
    if len(compact) <= limit:
        return compact
    return compact[-limit:]


def _queue_command(project: MiniProject, sources: Sequence[Path]) -> list[str]:
    command = [
        str(project.mini_root / ".venv" / "bin" / "python"),
        "-B",
        "tools/msa_import_queue.py",
        "run",
    ]
    for source in sources:
        command.extend(["--source", str(source)])
    return command


def _reset_project_for_single_imports(project: MiniProject) -> None:
    project.db_path.write_bytes(project.initial_db_bytes)
    os.chmod(project.db_path, 0o600)
    for suffix in ("-wal", "-shm", "-journal"):
        Path(f"{project.db_path}{suffix}").unlink(missing_ok=True)
    for entry in project.backup_dir.iterdir():
        if entry.is_file() or entry.is_symlink():
            entry.unlink()
    _clonefile(project.db_path, project.initial_backup_path)
    os.chmod(project.initial_backup_path, 0o600)
    (project.db_path.parent / "MERGE_CHANGELOG.jsonl").write_bytes(project.initial_merge_changelog)
    (project.mini_root / _BATCH_MARKER_REL).unlink(missing_ok=True)
    for stage_path, (stage_bytes, manifest_bytes) in zip(
        project.stage_paths, project.stage_snapshots, strict=True
    ):
        stage_path.parent.mkdir(parents=True, exist_ok=True)
        stage_path.write_bytes(stage_bytes)
        os.chmod(stage_path, 0o600)
        (stage_path.parent / "MERGE_PENDING.json").write_bytes(manifest_bytes)


def _run_happy_path(
    project: MiniProject,
    forbidden_roots: Sequence[Path],
    test_free_space_bytes: int | None = None,
) -> ScenarioResult:
    started = time.perf_counter()
    # 1. Direct msa_merge CLI startup check (catches MST1 without PYTHONPATH).
    smoke = subprocess.run(
        [str(project.mini_root / ".venv" / "bin" / "python"), "-B", "tools/msa_merge.py", "--help"],
        cwd=project.mini_root,
        capture_output=True,
        text=True,
        check=False,
        env=_clean_env(),
    )
    if smoke.returncode != 0:
        return ScenarioResult(
            "happy-path",
            "FAIL",
            time.perf_counter() - started,
            0,
            f"direct tools/msa_merge.py --help failed (rc={smoke.returncode}): "
            f"{_tail_reason(smoke.stderr or smoke.stdout)}",
        )

    # 2. Run Owner's exact queue command with a single 'y'.
    run = run_in_pty(
        _queue_command(project, project.stage_paths),
        mini_root=project.mini_root,
        db_path=project.db_path,
        sandbox_root=project.sandbox_root,
        forbidden_roots=forbidden_roots,
        prompt=QUEUE_PROMPT,
        answer=b"y\n",
        max_answers=1,
        test_free_space_bytes=test_free_space_bytes,
    )
    if run.returncode != 0:
        return ScenarioResult(
            "happy-path",
            "FAIL",
            run.elapsed_seconds,
            run.peak_rss_bytes,
            f"queue exited {run.returncode}: {_tail_reason(run.output)}",
        )
    if run.prompt_count != 1 or run.answered_count != 1:
        return ScenarioResult(
            "happy-path",
            "FAIL",
            run.elapsed_seconds,
            run.peak_rss_bytes,
            f"expected 1 confirmation prompt/answer, got {run.prompt_count}/{run.answered_count}",
        )
    if "BATCH_INTEGRITY_OK" not in run.output:
        return ScenarioResult(
            "happy-path",
            "FAIL",
            run.elapsed_seconds,
            run.peak_rss_bytes,
            "missing BATCH_INTEGRITY_OK in queue output",
        )
    latest_path = project.mini_root / ".task-data" / "_scratch" / "msa-import-queue" / "latest.json"
    if not latest_path.is_file():
        return ScenarioResult(
            "happy-path", "FAIL", run.elapsed_seconds, run.peak_rss_bytes, "latest.json missing"
        )
    latest = cast(dict[str, object], json.loads(latest_path.read_text(encoding="utf-8")))
    items = cast(list[dict[str, object]], latest.get("items", []))
    if latest.get("phase") != "COMPLETED" or not all(item.get("state") == "完成" for item in items):
        return ScenarioResult(
            "happy-path",
            "FAIL",
            run.elapsed_seconds,
            run.peak_rss_bytes,
            f"unexpected latest.json phase={latest.get('phase')} items={items}",
        )
    if (project.mini_root / _BATCH_MARKER_REL).exists():
        return ScenarioResult(
            "happy-path",
            "FAIL",
            run.elapsed_seconds,
            run.peak_rss_bytes,
            "pending batch check marker left behind",
        )
    for stage in project.stage_paths:
        if stage.exists() or (stage.parent / "MERGE_PENDING.json").exists():
            return ScenarioResult(
                "happy-path",
                "FAIL",
                run.elapsed_seconds,
                run.peak_rss_bytes,
                f"source or manifest not cleaned up: {stage}",
            )
    backups = sorted(project.backup_dir.glob("*.sqlite3"))
    if len(backups) != 1 or backups[0] == project.initial_backup_path:
        return ScenarioResult(
            "happy-path",
            "FAIL",
            run.elapsed_seconds,
            run.peak_rss_bytes,
            f"expected 1 new retained backup, got {[b.name for b in backups]}",
        )
    expected_strategies = {f"rehearsal-strategy-{i}" for i in range(3)}
    active = _strategies_in_db(project.db_path)
    if not expected_strategies.issubset(active):
        return ScenarioResult(
            "happy-path",
            "FAIL",
            run.elapsed_seconds,
            run.peak_rss_bytes,
            f"missing activated strategies: {sorted(expected_strategies - active)}",
        )

    # 3. Compare table-by-table against 3 sequential direct msa_merge.py runs.
    queue_tables = dump_normalized_tables(project.db_path)
    _reset_project_for_single_imports(project)
    max_rss = run.peak_rss_bytes
    for stage in project.stage_paths:
        single = run_in_pty(
            [
                str(project.mini_root / ".venv" / "bin" / "python"),
                "-B",
                "tools/msa_merge.py",
                "--source",
                str(stage),
                "--and-activate-single-version-cohorts",
                "--execute",
            ],
            mini_root=project.mini_root,
            db_path=project.db_path,
            sandbox_root=project.sandbox_root,
            forbidden_roots=forbidden_roots,
            prompt=MERGE_PROMPT,
            answer=b"y\n",
            max_answers=1,
        )
        max_rss = max(max_rss, single.peak_rss_bytes)
        if single.returncode != 0:
            return ScenarioResult(
                "happy-path",
                "FAIL",
                time.perf_counter() - started,
                max_rss,
                f"baseline single msa_merge.py failed for {stage.parent.name}: "
                f"{_tail_reason(single.output)}",
            )
    single_tables = dump_normalized_tables(project.db_path)
    if queue_tables != single_tables:
        differing = sorted(
            table
            for table in set(queue_tables) | set(single_tables)
            if queue_tables.get(table) != single_tables.get(table)
        )
        return ScenarioResult(
            "happy-path",
            "FAIL",
            time.perf_counter() - started,
            max_rss,
            f"table mismatch vs 3x single imports: {differing}",
        )
    if run.elapsed_seconds >= HAPPY_PATH_MAX_SECONDS:
        return ScenarioResult(
            "happy-path",
            "FAIL",
            run.elapsed_seconds,
            max_rss,
            f"queue exceeded {HAPPY_PATH_MAX_SECONDS:.0f}s budget: {run.elapsed_seconds:.2f}s",
        )
    if max_rss >= HAPPY_PATH_MAX_RSS_BYTES:
        return ScenarioResult(
            "happy-path",
            "FAIL",
            run.elapsed_seconds,
            max_rss,
            f"peak RSS exceeded 1 GiB budget: {max_rss / MIB:.1f} MiB",
        )
    return ScenarioResult(
        "happy-path",
        "PASS",
        run.elapsed_seconds,
        max_rss,
        f"3 sources imported (1x y, {len(queue_tables)} tables match 3x single, "
        f"{run.elapsed_seconds:.2f}s, {max_rss / MIB:.1f} MiB)",
    )


def _run_interrupt_before_first(
    project: MiniProject, forbidden_roots: Sequence[Path]
) -> ScenarioResult:
    before_sha = _sha256_file(project.db_path)
    first = run_in_pty(
        _queue_command(project, project.stage_paths),
        mini_root=project.mini_root,
        db_path=project.db_path,
        sandbox_root=project.sandbox_root,
        forbidden_roots=forbidden_roots,
        on_prompt=lambda proc: os.killpg(proc.pid, signal.SIGINT),
    )
    after_interrupt_sha = _sha256_file(project.db_path)
    if first.returncode == 0 or after_interrupt_sha != before_sha:
        return ScenarioResult(
            "interrupt-before-first",
            "FAIL",
            first.elapsed_seconds,
            first.peak_rss_bytes,
            f"expected non-zero exit with unchanged DB, got rc={first.returncode} "
            f"sha_changed={after_interrupt_sha != before_sha}",
        )
    retry = run_in_pty(
        _queue_command(project, project.stage_paths),
        mini_root=project.mini_root,
        db_path=project.db_path,
        sandbox_root=project.sandbox_root,
        forbidden_roots=forbidden_roots,
    )
    total_elapsed = first.elapsed_seconds + retry.elapsed_seconds
    peak_rss = max(first.peak_rss_bytes, retry.peak_rss_bytes)
    if retry.returncode != 0:
        return ScenarioResult(
            "interrupt-before-first",
            "FAIL",
            total_elapsed,
            peak_rss,
            f"rerun after pre-write SIGINT failed (rc={retry.returncode}): "
            f"{_tail_reason(retry.output)}",
        )
    return ScenarioResult(
        "interrupt-before-first",
        "PASS",
        total_elapsed,
        peak_rss,
        "DB unchanged after SIGINT before first write; rerun succeeded",
    )


def _run_interrupt_after_first(
    project: MiniProject, forbidden_roots: Sequence[Path]
) -> ScenarioResult:
    first = run_in_pty(
        _queue_command(project, project.stage_paths),
        mini_root=project.mini_root,
        db_path=project.db_path,
        sandbox_root=project.sandbox_root,
        forbidden_roots=forbidden_roots,
        on_after_first_write=lambda proc: os.killpg(proc.pid, signal.SIGINT),
    )
    total_elapsed = first.elapsed_seconds
    peak_rss = first.peak_rss_bytes
    if not first.after_first_write_fired:
        return ScenarioResult(
            "interrupt-after-first",
            "FAIL",
            total_elapsed,
            peak_rss,
            "missed window after first write before queue finished",
        )
    remaining = [p for p in project.stage_paths if p.is_file()]
    if not remaining:
        return ScenarioResult(
            "interrupt-after-first",
            "FAIL",
            total_elapsed,
            peak_rss,
            "all 3 sources were removed despite SIGINT after item 1",
        )
    # Try resuming directly with remaining sources; run any printed recovery command first.
    recovery_note = "resumed directly"
    if len(remaining) >= 2:
        retry = run_in_pty(
            _queue_command(project, remaining),
            mini_root=project.mini_root,
            db_path=project.db_path,
            sandbox_root=project.sandbox_root,
            forbidden_roots=forbidden_roots,
        )
        total_elapsed += retry.elapsed_seconds
        peak_rss = max(peak_rss, retry.peak_rss_bytes)
        if retry.returncode != 0:
            match = re.search(
                r"(cd [^\n]+complete-batch-check[^\n]*)", retry.output
            )
            if not match:
                return ScenarioResult(
                    "interrupt-after-first",
                    "FAIL",
                    total_elapsed,
                    peak_rss,
                    f"rerun blocked without recovery command: {_tail_reason(retry.output)}",
                )
            rec_cmd = match.group(1)
            rec_parts = shlex.split(rec_cmd)
            if "&&" in rec_parts:
                rec_parts = rec_parts[rec_parts.index("&&") + 1 :]
            rec_res = run_in_pty(
                rec_parts,
                mini_root=project.mini_root,
                db_path=project.db_path,
                sandbox_root=project.sandbox_root,
                forbidden_roots=forbidden_roots,
            )
            total_elapsed += rec_res.elapsed_seconds
            peak_rss = max(peak_rss, rec_res.peak_rss_bytes)
            if rec_res.returncode != 0:
                return ScenarioResult(
                    "interrupt-after-first",
                    "FAIL",
                    total_elapsed,
                    peak_rss,
                    f"printed recovery command failed: {_tail_reason(rec_res.output)}",
                )
            recovery_note = "executed printed complete-batch-check recovery command"
            final = run_in_pty(
                _queue_command(project, remaining),
                mini_root=project.mini_root,
                db_path=project.db_path,
                sandbox_root=project.sandbox_root,
                forbidden_roots=forbidden_roots,
            )
            total_elapsed += final.elapsed_seconds
            peak_rss = max(peak_rss, final.peak_rss_bytes)
            if final.returncode != 0:
                return ScenarioResult(
                    "interrupt-after-first",
                    "FAIL",
                    total_elapsed,
                    peak_rss,
                    f"rerun after recovery failed: {_tail_reason(final.output)}",
                )
    ok, msg = _check_integrity(project.db_path)
    if not ok:
        return ScenarioResult("interrupt-after-first", "FAIL", total_elapsed, peak_rss, msg)
    return ScenarioResult(
        "interrupt-after-first",
        "PASS",
        total_elapsed,
        peak_rss,
        f"interrupted with {len(remaining)} remaining; {recovery_note}; integrity ok",
    )


def _run_main_unrelated_advance(
    project: MiniProject, forbidden_roots: Sequence[Path]
) -> ScenarioResult:
    new_sha = _create_origin_commit(
        project,
        relative_path="rehearsal_unrelated.txt",
        append_text="unrelated advance\n",
        message="unrelated main advance",
    )

    def advance_origin(_proc: subprocess.Popen[bytes]) -> None:
        _git(project.origin_git, "update-ref", "refs/heads/main", new_sha)

    run = run_in_pty(
        _queue_command(project, project.stage_paths),
        mini_root=project.mini_root,
        db_path=project.db_path,
        sandbox_root=project.sandbox_root,
        forbidden_roots=forbidden_roots,
        on_after_first_write=advance_origin,
    )
    if not run.after_first_write_fired:
        return ScenarioResult(
            "main-unrelated-advance",
            "FAIL",
            run.elapsed_seconds,
            run.peak_rss_bytes,
            "missed window after first write to advance origin/main",
        )
    if run.returncode != 0:
        return ScenarioResult(
            "main-unrelated-advance",
            "FAIL",
            run.elapsed_seconds,
            run.peak_rss_bytes,
            f"queue failed after unrelated main advance (rc={run.returncode}): "
            f"{_tail_reason(run.output)}",
        )
    seen_origin = _git(project.mini_root, "rev-parse", "refs/remotes/origin/main")
    if seen_origin != new_sha:
        return ScenarioResult(
            "main-unrelated-advance",
            "FAIL",
            run.elapsed_seconds,
            run.peak_rss_bytes,
            f"origin/main was not fetched during queue "
            f"(expected {new_sha[:8]}, got {seen_origin[:8]})",
        )
    return ScenarioResult(
        "main-unrelated-advance",
        "PASS",
        run.elapsed_seconds,
        run.peak_rss_bytes,
        f"queue ignored unrelated main advance ({new_sha[:8]}) and imported all 3",
    )


def _run_main_tool_change(
    project: MiniProject, forbidden_roots: Sequence[Path]
) -> ScenarioResult:
    new_sha = _create_origin_commit(
        project,
        relative_path="tools/msa_merge.py",
        append_text="\n# rehearsal tool change\n",
        message="change import tool",
    )

    def advance_origin(_proc: subprocess.Popen[bytes]) -> None:
        _git(project.origin_git, "update-ref", "refs/heads/main", new_sha)

    run = run_in_pty(
        _queue_command(project, project.stage_paths),
        mini_root=project.mini_root,
        db_path=project.db_path,
        sandbox_root=project.sandbox_root,
        forbidden_roots=forbidden_roots,
        on_after_first_write=advance_origin,
    )
    if not run.after_first_write_fired:
        return ScenarioResult(
            "main-tool-change",
            "FAIL",
            run.elapsed_seconds,
            run.peak_rss_bytes,
            "missed window after first write to advance origin/main",
        )
    if run.returncode == 0:
        return ScenarioResult(
            "main-tool-change",
            "FAIL",
            run.elapsed_seconds,
            run.peak_rss_bytes,
            "queue did not stop when main modified tools/msa_merge.py",
        )
    active = _strategies_in_db(project.db_path)
    imported_rehearsal = sorted(s for s in active if s.startswith("rehearsal-strategy-"))
    if len(imported_rehearsal) != 1:
        return ScenarioResult(
            "main-tool-change",
            "FAIL",
            run.elapsed_seconds,
            run.peak_rss_bytes,
            f"expected 1 strategy imported before stop, got {imported_rehearsal}",
        )
    return ScenarioResult(
        "main-tool-change",
        "PASS",
        run.elapsed_seconds,
        run.peak_rss_bytes,
        f"stopped after 1st import when tools/msa_merge.py changed ({new_sha[:8]})",
    )


def _run_relative_path(
    project: MiniProject, forbidden_roots: Sequence[Path]
) -> ScenarioResult:
    before_sha = _sha256_file(project.db_path)
    rel_sources = [
        Path(".task-data/_scratch/rehearsal-stage-0/stage.sqlite3"),
        Path(".task-data/_scratch/rehearsal-stage-1/stage.sqlite3"),
    ]
    run = run_in_pty(
        _queue_command(project, rel_sources),
        mini_root=project.mini_root,
        db_path=project.db_path,
        sandbox_root=project.sandbox_root,
        forbidden_roots=forbidden_roots,
    )
    after_sha = _sha256_file(project.db_path)
    if run.returncode == 0:
        return ScenarioResult(
            "relative-path",
            "FAIL",
            run.elapsed_seconds,
            run.peak_rss_bytes,
            "relative source path was unexpectedly accepted",
        )
    if run.elapsed_seconds >= RELATIVE_PATH_MAX_SECONDS:
        return ScenarioResult(
            "relative-path",
            "FAIL",
            run.elapsed_seconds,
            run.peak_rss_bytes,
            f"rejection took {run.elapsed_seconds:.2f}s (>= {RELATIVE_PATH_MAX_SECONDS:.0f}s)",
        )
    if "不是完整路徑" not in run.output:
        return ScenarioResult(
            "relative-path",
            "FAIL",
            run.elapsed_seconds,
            run.peak_rss_bytes,
            f"missing relative-path message: {_tail_reason(run.output)}",
        )
    if after_sha != before_sha:
        return ScenarioResult(
            "relative-path",
            "FAIL",
            run.elapsed_seconds,
            run.peak_rss_bytes,
            "target DB changed despite relative-path rejection",
        )
    return ScenarioResult(
        "relative-path",
        "PASS",
        run.elapsed_seconds,
        run.peak_rss_bytes,
        f"rejected in {run.elapsed_seconds:.2f}s with unchanged DB",
    )


def format_report(
    *,
    commit: str,
    sandbox_root: Path,
    results: Sequence[ScenarioResult],
) -> str:
    overall = "PASS" if results and all(r.status == "PASS" for r in results) else "FAIL"
    total_seconds = sum(r.elapsed_seconds for r in results)
    peak_mib = max((r.peak_rss_bytes for r in results), default=0) / MIB
    sandbox_mib = max((r.sandbox_bytes for r in results), default=0) / MIB
    lines = [
        f"commit={commit} sandbox={sandbox_root} "
        f"total_seconds={total_seconds:.2f} peak_rss_mib={peak_mib:.1f} "
        f"sandbox_mib={sandbox_mib:.1f}",
        "scenario | status | seconds | peak_rss_mib | sandbox_mib | space_reading | reason",
    ]
    for res in results:
        lines.append(
            f"{res.scenario} | {res.status} | {res.elapsed_seconds:.2f} | "
            f"{res.peak_rss_bytes / MIB:.1f} | {res.sandbox_bytes / MIB:.1f} | "
            f"{res.space_reading} | {res.reason}"
        )
    lines.append(overall)
    return "\n".join(lines) + "\n"


def _run_scenario(
    name: str,
    *,
    source_repo: Path,
    commit: str,
    sandbox_root: Path,
    overlay_patches: Sequence[Path],
    venv_root: Path,
    forbidden_roots: Sequence[Path],
    test_free_space_bytes: int | None = None,
) -> ScenarioResult:
    project = build_mini_project(
        source_repo=source_repo,
        commit=commit,
        sandbox_root=sandbox_root,
        name=name,
        overlay_patches=overlay_patches,
        venv_root=venv_root,
        forbidden_roots=forbidden_roots,
    )
    if name == "happy-path":
        return _run_happy_path(project, forbidden_roots, test_free_space_bytes)
    if name == "interrupt-before-first":
        return _run_interrupt_before_first(project, forbidden_roots)
    if name == "interrupt-after-first":
        return _run_interrupt_after_first(project, forbidden_roots)
    if name == "main-unrelated-advance":
        return _run_main_unrelated_advance(project, forbidden_roots)
    if name == "main-tool-change":
        return _run_main_tool_change(project, forbidden_roots)
    if name == "relative-path":
        return _run_relative_path(project, forbidden_roots)
    raise ValueError(f"unknown scenario: {name}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--commit", default="HEAD", help="commit to rehearse (default: HEAD)")
    parser.add_argument(
        "--source-repo",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="git repository containing --commit",
    )
    parser.add_argument(
        "--scenario",
        action="append",
        choices=(*ALL_SCENARIOS, "all"),
        default=[],
        help="scenario to run (repeatable; default: all)",
    )
    parser.add_argument(
        "--overlay-patch",
        action="append",
        type=Path,
        default=[],
        help="optional patch applied inside the disposable mini project",
    )
    parser.add_argument("--sandbox-root", type=Path, help="explicit disposable sandbox directory")
    parser.add_argument("--mini-root", type=Path, help="explicit mini project path (safety check)")
    parser.add_argument("--json-out", type=Path, help="write structured results JSON to path")
    parser.add_argument(
        "--test-available-space-gib",
        type=float,
        help="simulate free space only under the disposable happy-path mini project",
    )
    parser.add_argument("--keep-work-dir", action="store_true", help="keep disposable sandbox dir")
    args = parser.parse_args(argv)

    source_repo = args.source_repo.resolve()
    forbidden_roots = default_forbidden_roots(source_repo)
    # On macOS, resolving sys.executable follows the venv's python symlink into
    # the base interpreter and loses the venv's bin/python entry point.
    venv_root = Path(sys.prefix)
    scenarios = (
        list(ALL_SCENARIOS)
        if not args.scenario or "all" in args.scenario
        else list(dict.fromkeys(args.scenario))
    )
    if args.test_available_space_gib is not None and args.test_available_space_gib <= 0:
        parser.error("--test-available-space-gib must be positive")
    if args.test_available_space_gib is not None and "happy-path" not in scenarios:
        parser.error("--test-available-space-gib requires the happy-path scenario")

    owns_sandbox = False
    if args.sandbox_root is not None:
        sandbox_root = args.sandbox_root
    else:
        sandbox_root = Path(tempfile.mkdtemp(prefix="msa-import-rehearsal-")).resolve()
        owns_sandbox = True

    try:
        # Validate target paths before writing a single byte.
        check_mini = args.mini_root if args.mini_root is not None else sandbox_root / scenarios[0]
        check_db = check_mini / "data" / "databases" / "replay-backfill.sqlite3"
        validate_rehearsal_paths(
            mini_root=check_mini,
            db_path=check_db,
            sandbox_root=sandbox_root,
            forbidden_roots=forbidden_roots,
        )
        resolved_commit = _git(source_repo, "rev-parse", f"{args.commit}^{{commit}}")
        results: list[ScenarioResult] = []
        for scenario in scenarios:
            try:
                res = _run_scenario(
                    scenario,
                    source_repo=source_repo,
                    commit=resolved_commit,
                    sandbox_root=sandbox_root,
                    overlay_patches=[p.resolve() for p in args.overlay_patch],
                    venv_root=venv_root,
                    forbidden_roots=forbidden_roots,
                    test_free_space_bytes=(
                        int(args.test_available_space_gib * GIB)
                        if scenario == "happy-path" and args.test_available_space_gib is not None
                        else None
                    ),
                )
                res = replace(
                    res,
                    sandbox_bytes=_directory_bytes(sandbox_root / scenario),
                    space_reading=(
                        f"test-only:{args.test_available_space_gib:g}GiB"
                        if scenario == "happy-path" and args.test_available_space_gib is not None
                        else "real"
                    ),
                )
            except RehearsalSafetyError:
                raise
            except Exception as exc:
                res = ScenarioResult(
                    scenario,
                    "FAIL",
                    0.0,
                    0,
                    f"{type(exc).__name__}: {exc}",
                )
            finally:
                if owns_sandbox and not args.keep_work_dir:
                    shutil.rmtree(sandbox_root / scenario, ignore_errors=True)
                    shutil.rmtree(sandbox_root / f"{scenario}-origin.git", ignore_errors=True)
            results.append(res)
        report = format_report(
            commit=resolved_commit,
            sandbox_root=sandbox_root,
            results=results,
        )
        print(report, end="")
        if args.json_out is not None:
            args.json_out.parent.mkdir(parents=True, exist_ok=True)
            args.json_out.write_text(
                json.dumps(
                    {
                        "commit": resolved_commit,
                        "sandbox_root": str(sandbox_root),
                        "overall": "PASS" if all(r.status == "PASS" for r in results) else "FAIL",
                        "results": [asdict(r) for r in results],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
        return 0 if all(r.status == "PASS" for r in results) else 1
    except RehearsalSafetyError as exc:
        print(f"msa_import_rehearsal: SAFETY REFUSAL: {exc}", file=sys.stderr)
        print("FAIL")
        return 2
    finally:
        if owns_sandbox and not args.keep_work_dir:
            shutil.rmtree(sandbox_root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
