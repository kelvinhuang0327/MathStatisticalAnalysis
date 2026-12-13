from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from tools import msa_scratch_audit


def _sparse_file(path: Path, size: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as output:
        output.truncate(size)


def _snapshot(root: Path) -> list[tuple[str, int, int, bool, str | None]]:
    result: list[tuple[str, int, int, bool, str | None]] = []
    for path in sorted(root.rglob("*")):
        stat_result = path.lstat()
        is_symlink = path.is_symlink()
        content_sha256 = (
            hashlib.sha256(path.read_bytes()).hexdigest()
            if not is_symlink and path.is_file()
            else None
        )
        result.append(
            (
                path.relative_to(root).as_posix(),
                stat_result.st_size,
                stat_result.st_mtime_ns,
                is_symlink,
                content_sha256,
            )
        )
    return result


def _inspect(root: Path, db: Path, threshold: int) -> dict[str, Any]:
    return msa_scratch_audit.inspect_scratch(
        root,
        db,
        threshold,
        process_probe=lambda _directory: ([], "checked"),
        worktrees=[],
        worktree_inventory_known=True,
    )


def test_finds_over_threshold_directory_and_sqlite_files(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    database = tmp_path / "formal.sqlite3"
    database.touch()
    _sparse_file(scratch / "experiment-a" / "replay-backfill.sqlite3", 1025)
    _sparse_file(scratch / "experiment-a" / "notes.bin", 10)

    raw_report = _inspect(scratch, database, 1024)
    report = json.loads(json.dumps(raw_report))

    assert report["oversized_file_count"] == 1
    assert report["oversized_subdirectory_count"] == 1
    directory = report["oversized_subdirectories"][0]
    assert directory["name"] == "experiment-a"
    assert directory["total_bytes"] == 1035
    assert directory["maximum_file"]["name"] == "replay-backfill.sqlite3"
    assert directory["maximum_file"]["size_bytes"] == 1025
    assert directory["suspected_sqlite"] is True
    assert report["oversized_files"][0]["suspected_sqlite"] is True


def test_files_at_or_below_threshold_are_not_reported(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    database = tmp_path / "formal.sqlite3"
    database.touch()
    _sparse_file(scratch / "experiment-exact" / "exact.db", 1024)
    _sparse_file(scratch / "experiment-small" / "small.txt", 10)

    report = _inspect(scratch, database, 1024)

    assert report["oversized_file_count"] == 0
    assert report["oversized_subdirectory_count"] == 0
    assert report["cleanup_candidates"] == []


def test_cleanup_candidates_exclude_active_and_unmerged_worktrees(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    database = tmp_path / "formal.sqlite3"
    database.touch()
    active = scratch / "active"
    unmerged = scratch / "unmerged"
    dirty = scratch / "dirty"
    clean = scratch / "clean"
    _sparse_file(active / "db.sqlite3", 2048)
    _sparse_file(unmerged / "db.sqlite3", 2048)
    _sparse_file(dirty / "db.sqlite3", 2048)
    _sparse_file(clean / "db.sqlite3", 2048)

    report = msa_scratch_audit.inspect_scratch(
        scratch,
        database,
        1024,
        process_probe=lambda directory: (
            ([42], "checked") if directory == active.resolve() else ([], "checked")
        ),
        worktrees=[
            msa_scratch_audit.WorktreeState(unmerged.resolve(), "deadbeef", False),
            msa_scratch_audit.WorktreeState(dirty.resolve(), "deadbeef", True, False),
        ],
        worktree_inventory_known=True,
    )

    statuses = {
        item["name"]: (item["active_pids"], item["worktree_status"], item["cleanup_candidate"])
        for item in report["oversized_subdirectories"]
    }
    assert statuses["active"] == ([42], "unassociated", False)
    assert statuses["unmerged"] == ([], "unmerged", False)
    assert statuses["dirty"] == ([], "dirty", False)
    assert statuses["clean"] == ([], "unassociated", True)
    assert report["cleanup_candidates"] == [str(clean.resolve())]


def test_json_cli_reports_sizes_and_leaves_scratch_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    scratch = tmp_path / "scratch"
    fake_project = tmp_path / "project"
    fake_main = tmp_path / "main"
    db = fake_main / "data" / "databases" / "replay-backfill.sqlite3"
    db.parent.mkdir(parents=True)
    _sparse_file(db, 100)
    _sparse_file(scratch / "experiment-json" / "snapshot.db", 1049)
    before = _snapshot(scratch)
    monkeypatch.setattr(
        msa_scratch_audit, "discover_project_roots", lambda: (fake_project, fake_main)
    )

    def no_active_processes(_directory: Path) -> tuple[list[int], str]:
        return [], "checked"

    def no_worktrees(_root: Path) -> tuple[list[msa_scratch_audit.WorktreeState], bool]:
        return [], True

    monkeypatch.setattr(msa_scratch_audit, "probe_active_processes", no_active_processes)
    monkeypatch.setattr(msa_scratch_audit, "collect_worktrees", no_worktrees)

    exit_code = msa_scratch_audit.main(
        [
            "--scratch-root",
            str(scratch),
            "--threshold-mb",
            "0.001",
            "--format",
            "json",
        ]
    )

    output = capsys.readouterr().out
    report = json.loads(output)
    assert exit_code == 0
    assert report["disk_free_bytes"] > 0
    assert report["merge_required_bytes"] == 200
    assert report["shortfall_bytes"] == 0
    assert report["oversized_subdirectory_count"] == 1
    assert report["cleanup_candidate_count"] == 1
    assert _snapshot(scratch) == before


def test_check_code_copies_flags_shutil_copy2_and_honors_backup_whitelist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tools = tmp_path / "tools"
    _sparse_file(tools / "unsafe_copy.py", 0)
    (tools / "unsafe_copy.py").write_text(
        "import shutil\nfrom shutil import copy as copy_file\n"
        'shutil.copy2("source", "replay-backfill.sqlite3")\n'
        'copy_file("lottolab.db", "scratch-copy.db")\n',
        encoding="utf-8",
    )
    (tools / "msa_archive_backup.py").write_text(
        'import shutil\nshutil.copy2("source", "lottolab.db")\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(msa_scratch_audit, "PROJECT_ROOT", tmp_path)

    exit_code = msa_scratch_audit.main(["--check-code-copies", "--format", "json"])

    output = capsys.readouterr().out
    report = json.loads(output)
    assert exit_code == 1
    assert report["violations"] == [
        {
            "path": "tools/unsafe_copy.py",
            "line": 3,
            "copy_function": "shutil.copy2",
            "database": "replay-backfill.sqlite3",
        },
        {
            "path": "tools/unsafe_copy.py",
            "line": 4,
            "copy_function": "shutil.copy",
            "database": "lottolab.db",
        },
    ]
    assert report["files_scanned"] == 1


def test_check_code_copies_clean_call_is_not_flagged(tmp_path: Path) -> None:
    source = tmp_path / "tools" / "safe_copy.py"
    source.parent.mkdir()
    source.write_text(
        'import shutil\nshutil.copy2("source.db", "scratch-copy.db")\n',
        encoding="utf-8",
    )

    violations, errors, scanned = msa_scratch_audit.scan_code_copies(tmp_path)

    assert violations == []
    assert errors == []
    assert scanned == 1


@pytest.mark.parametrize(
    ("source", "kind"),
    [
        ('import shutil as s\ns.copyfile("lottolab.db", "copy.db")', "shutil.copyfile"),
        ('from shutil import copy2 as cp\np = "_scratch/copy.db"\ncp("src", p)', "shutil.copy2"),
        (
            'import subprocess\np = "_scratch/copy.db"\nsubprocess.run(["cp", "-c", "src", p])',
            "subprocess.cp",
        ),
        (
            'import subprocess\nsubprocess.run(["sqlite3", "src", ".backup _scratch/copy.db"])',
            "subprocess.sqlite3.backup",
        ),
        (
            "from subprocess import run as launch\n"
            'launch(["cp", "replay-backfill.sqlite3", "out.db"])',
            "subprocess.cp",
        ),
        (
            'import sqlite3\np = "_scratch/copy.db"\n'
            "with sqlite3.connect(p) as dst:\n    src.backup(dst)",
            "sqlite3.backup",
        ),
    ],
)
def test_check_code_copies_detects_common_copy_patterns(
    tmp_path: Path, source: str, kind: str
) -> None:
    tool = tmp_path / "tools" / "copy.py"
    tool.parent.mkdir()
    tool.write_text(source, encoding="utf-8")
    violations, errors, _ = msa_scratch_audit.scan_code_copies(tmp_path)
    assert errors == []
    assert [item["copy_function"] for item in violations] == [kind]


def test_check_code_copies_accepts_guard_context_and_unrelated_commands(tmp_path: Path) -> None:
    tool = tmp_path / "tools" / "safe.py"
    tool.parent.mkdir()
    tool.write_text(
        "from tools.msa_scratch_clone_guard import TemporaryScratchDbClone\n"
        "import subprocess\n"
        'with TemporaryScratchDbClone("lottolab.db", "_scratch/job") as clone:\n'
        "    print(clone)\n"
        'subprocess.run(["echo", "_scratch/job"])\n',
        encoding="utf-8",
    )
    violations, errors, _ = msa_scratch_audit.scan_code_copies(tmp_path)
    assert violations == []
    assert errors == []


def test_importing_guard_alone_does_not_exempt_unsafe_copy(tmp_path: Path) -> None:
    tool = tmp_path / "tools" / "unsafe.py"
    tool.parent.mkdir()
    tool.write_text(
        "from tools.msa_scratch_clone_guard import assert_clone_headroom\n"
        'import shutil\nshutil.copy("lottolab.db", "_scratch/out.db")\n',
        encoding="utf-8",
    )
    violations, errors, _ = msa_scratch_audit.scan_code_copies(tmp_path)
    assert errors == []
    assert len(violations) == 1


def test_real_tools_and_lottolab_scan_has_no_unprotected_named_copies() -> None:
    exit_code = msa_scratch_audit.main(["--check-code-copies", "--format", "json"])

    assert exit_code == 0
