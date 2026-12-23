from __future__ import annotations

import hashlib
import json
import os
import subprocess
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
        process_probe=_trusted_clear,
        worktrees=[],
        worktree_inventory_known=True,
    )


def _trusted_clear(_directory: Path) -> tuple[list[int], str]:
    return [], msa_scratch_audit.TRUSTED_NO_ACTIVE_PROCESSES


def _unknown_process(_directory: Path) -> tuple[None, str]:
    return None, "empty_result_unverified"


def _which_lsof(_name: str) -> str:
    return "/usr/sbin/lsof"


def _which_missing(_name: str) -> None:
    return None


def _install_lsof_result(
    monkeypatch: pytest.MonkeyPatch,
    *,
    stdout: str,
    stderr: str,
    returncode: int,
) -> None:
    monkeypatch.setattr(
        msa_scratch_audit.shutil,
        "which",
        _which_lsof,
    )

    def fake_run(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(["lsof"], returncode, stdout=stdout, stderr=stderr)

    monkeypatch.setattr(msa_scratch_audit.subprocess, "run", fake_run)


def test_process_probe_does_not_treat_empty_lsof_output_as_clear(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _install_lsof_result(monkeypatch, stdout="", stderr="", returncode=1)

    pids, status = msa_scratch_audit.probe_active_processes(tmp_path)

    assert pids is None
    assert status == "lsof_nonzero"


def test_process_probe_empty_success_is_unverified_and_pid_is_held(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _install_lsof_result(monkeypatch, stdout="", stderr="", returncode=0)
    assert msa_scratch_audit.probe_active_processes(tmp_path) == (
        None,
        "empty_result_unverified",
    )

    _install_lsof_result(monkeypatch, stdout="42\n", stderr="", returncode=0)
    assert msa_scratch_audit.probe_active_processes(tmp_path) == ([42], "active_pid_observed")


@pytest.mark.parametrize(
    ("stdout", "stderr", "expected_status"),
    [
        ("not-a-pid\n", "", "lsof_parse_incomplete"),
        ("", "warning: partial result\n", "lsof_warning"),
    ],
)
def test_process_probe_rejects_malformed_or_warning_output(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    stdout: str,
    stderr: str,
    expected_status: str,
) -> None:
    _install_lsof_result(monkeypatch, stdout=stdout, stderr=stderr, returncode=0)

    pids, status = msa_scratch_audit.probe_active_processes(tmp_path)

    assert pids is None
    assert status == expected_status


def test_process_probe_timeout_and_missing_tool_are_unknown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        msa_scratch_audit.shutil,
        "which",
        _which_lsof,
    )

    def timeout(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired("lsof", 5, output="42\n")

    monkeypatch.setattr(msa_scratch_audit.subprocess, "run", timeout)
    assert msa_scratch_audit.probe_active_processes(tmp_path) == ([42], "lsof_timeout")

    monkeypatch.setattr(msa_scratch_audit.shutil, "which", _which_missing)
    assert msa_scratch_audit.probe_active_processes(tmp_path) == (None, "lsof_unavailable")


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
    unknown = scratch / "unknown"
    clean = scratch / "clean"
    _sparse_file(active / "db.sqlite3", 2048)
    _sparse_file(unmerged / "db.sqlite3", 2048)
    _sparse_file(dirty / "db.sqlite3", 2048)
    _sparse_file(unknown / "db.sqlite3", 2048)
    _sparse_file(clean / "db.sqlite3", 2048)

    report = msa_scratch_audit.inspect_scratch(
        scratch,
        database,
        1024,
        process_probe=lambda directory: (
            ([42], "active_pid_observed")
            if directory == active.resolve()
            else _trusted_clear(directory)
        ),
        worktrees=[
            msa_scratch_audit.WorktreeState(unmerged.resolve(), "deadbeef", False),
            msa_scratch_audit.WorktreeState(dirty.resolve(), "deadbeef", True, False),
            msa_scratch_audit.WorktreeState(unknown.resolve(), "deadbeef", None, None),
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
    assert statuses["unknown"] == ([], "unknown", False)
    assert statuses["clean"] == ([], "unassociated", True)
    assert report["cleanup_candidates"] == [str(clean.resolve())]
    unknown_reasons = next(
        item["cleanup_exclusion_reasons"]
        for item in report["oversized_subdirectories"]
        if item["name"] == "unknown"
    )
    assert "worktree_status_unknown" in unknown_reasons


def test_unknown_process_result_never_becomes_a_candidate(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    database = tmp_path / "formal.sqlite3"
    database.touch()
    _sparse_file(scratch / "unknown-process" / "db.sqlite3", 2048)

    report = msa_scratch_audit.inspect_scratch(
        scratch,
        database,
        1024,
        process_probe=_unknown_process,
        worktrees=[],
        worktree_inventory_known=True,
    )

    item = report["oversized_subdirectories"][0]
    assert item["cleanup_candidate"] is False
    assert item["cleanup_exclusion_reasons"] == ["process_status_unknown"]
    assert report["cleanup_candidates"] == []


def test_dangerous_manifest_directory_exports_no_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    scratch = tmp_path / "scratch"
    fake_project = tmp_path / "project"
    fake_main = tmp_path / "main"
    database = fake_main / "data" / "databases" / "replay-backfill.sqlite3"
    database.parent.mkdir(parents=True)
    database.touch()
    pending = scratch / "pending" / "nested" / "MERGE_PENDING.json"
    pending.parent.mkdir(parents=True)
    pending.write_text("{}", encoding="utf-8")
    _sparse_file(scratch / "pending" / "large.bin", 2048)

    def fake_roots() -> tuple[Path, Path]:
        return fake_project, fake_main

    monkeypatch.setattr(msa_scratch_audit, "discover_project_roots", fake_roots)
    monkeypatch.setattr(
        msa_scratch_audit,
        "probe_active_processes",
        _trusted_clear,
    )

    def no_worktrees(
        _root: Path, **_kwargs: Any
    ) -> tuple[list[msa_scratch_audit.WorktreeState], bool]:
        return [], True

    monkeypatch.setattr(msa_scratch_audit, "collect_worktrees", no_worktrees)
    candidate_list = tmp_path / "dangerous-candidates.txt"

    exit_code = msa_scratch_audit.main(
        [
            "--scratch-root",
            str(scratch),
            "--threshold-mb",
            "0.001",
            "--format",
            "json",
            "--write-list",
            str(candidate_list),
        ]
    )

    report = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert report["merge_pending_manifest_count"] == 1
    assert report["oversized_subdirectory_count"] == 1
    assert report["cleanup_candidate_count"] == 0
    assert report["cleanup_candidates"] == []
    assert candidate_list.read_text(encoding="utf-8") == ""
    text_exit = msa_scratch_audit.main(
        ["--scratch-root", str(scratch), "--threshold-mb", "0.001", "--format", "text"]
    )
    text_report = capsys.readouterr().out
    assert text_exit == 0
    assert "cleanup_candidates: 0" in text_report
    assert "merge_pending_manifests: 1" in text_report


def test_nested_manifest_and_symlink_exclude_entire_top_level_directory(
    tmp_path: Path,
) -> None:
    scratch = tmp_path / "scratch"
    database = tmp_path / "formal.sqlite3"
    database.touch()
    pending = scratch / "pending" / "nested" / "MERGE_PENDING.json"
    pending.parent.mkdir(parents=True)
    pending.write_text("{}", encoding="utf-8")
    _sparse_file(scratch / "pending" / "large.bin", 2048)
    target = tmp_path / "outside-manifest.json"
    target.write_text("{}", encoding="utf-8")
    symlink = scratch / "linked" / "nested" / "MERGE_PENDING.json"
    symlink.parent.mkdir(parents=True)
    symlink.symlink_to(target)
    _sparse_file(symlink.parent.parent / "large.bin", 2048)

    report = msa_scratch_audit.inspect_scratch(
        scratch,
        database,
        1024,
        process_probe=_trusted_clear,
        worktrees=[],
        worktree_inventory_known=True,
    )

    by_name = {item["name"]: item for item in report["oversized_subdirectories"]}
    assert report["merge_pending_manifest_count"] == 2
    assert report["merge_pending_top_level_directory_count"] == 2
    assert by_name["pending"]["cleanup_candidate"] is False
    assert "merge_pending_manifest" in by_name["pending"]["cleanup_exclusion_reasons"]
    assert by_name["linked"]["cleanup_candidate"] is False
    assert by_name["linked"]["scan_complete"] is False
    assert "scan_incomplete" in by_name["linked"]["cleanup_exclusion_reasons"]
    assert "merge_pending_manifest" in by_name["linked"]["cleanup_exclusion_reasons"]
    assert report["cleanup_candidates"] == []
    assert report["manifest_scan_complete"] is False


def test_unreadable_manifest_directory_is_recorded_and_excluded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch = tmp_path / "scratch"
    database = tmp_path / "formal.sqlite3"
    database.touch()
    blocked_manifest = scratch / "blocked" / "MERGE_PENDING.json"
    blocked_manifest.mkdir(parents=True)
    _sparse_file(scratch / "blocked" / "large.bin", 2048)
    real_scandir = msa_scratch_audit.os.scandir

    def inaccessible_manifest(path: str | bytes | os.PathLike[str]) -> Any:
        if Path(os.fsdecode(path)) == blocked_manifest:
            raise PermissionError("synthetic unreadable manifest directory")
        return real_scandir(path)

    monkeypatch.setattr(msa_scratch_audit.os, "scandir", inaccessible_manifest)
    report = msa_scratch_audit.inspect_scratch(
        scratch,
        database,
        1024,
        process_probe=_trusted_clear,
        worktrees=[],
        worktree_inventory_known=True,
    )

    item = report["oversized_subdirectories"][0]
    assert report["merge_pending_manifest_count"] == 1
    assert report["manifest_scan_complete"] is False
    assert item["scan_complete"] is False
    assert item["cleanup_candidate"] is False
    assert "merge_pending_manifest" in item["cleanup_exclusion_reasons"]
    assert "scan_incomplete" in item["cleanup_exclusion_reasons"]
    assert report["cleanup_candidates"] == []


@pytest.mark.parametrize("nested", [False, True])
def test_json_cli_reports_sizes_and_leaves_scratch_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    nested: bool,
) -> None:
    scratch = tmp_path / "scratch"
    fake_project = tmp_path / "project"
    fake_main = tmp_path / "main"
    db = fake_main / "data" / "databases" / "replay-backfill.sqlite3"
    db.parent.mkdir(parents=True)
    _sparse_file(db, 100)
    _sparse_file(scratch / "experiment-json" / "snapshot.db", 1049)
    child = scratch / "experiment-json" / "nested"
    child.mkdir()
    before = _snapshot(scratch)

    def fake_roots() -> tuple[Path, Path]:
        return fake_project, fake_main

    monkeypatch.setattr(msa_scratch_audit, "discover_project_roots", fake_roots)

    def no_active_processes(_directory: Path) -> tuple[list[int], str]:
        return [], msa_scratch_audit.TRUSTED_NO_ACTIVE_PROCESSES

    def synthetic_worktrees(
        _root: Path, **_kwargs: Any
    ) -> tuple[list[msa_scratch_audit.WorktreeState], bool]:
        trees = [msa_scratch_audit.WorktreeState(scratch.resolve(), "parent", True)]
        if nested:
            trees.append(msa_scratch_audit.WorktreeState(child.resolve(), "child", True))
        return trees, True

    monkeypatch.setattr(msa_scratch_audit, "probe_active_processes", no_active_processes)
    monkeypatch.setattr(msa_scratch_audit, "collect_worktrees", synthetic_worktrees)

    candidate_list = tmp_path / "candidate-list.txt"
    exit_code = msa_scratch_audit.main(
        [
            "--scratch-root",
            str(scratch),
            "--threshold-mb",
            "0.001",
            "--format",
            "json",
            "--write-list",
            str(candidate_list),
        ]
    )

    output = capsys.readouterr().out
    report = json.loads(output)
    assert exit_code == 0
    assert report["disk_free_bytes"] > 0
    assert report["merge_required_bytes"] == 200
    assert report["shortfall_bytes"] == 0
    assert report["oversized_subdirectory_count"] == 1
    assert report["cleanup_candidate_count"] == int(not nested)
    assert report["merge_pending_manifest_count"] == 0
    assert report["manifest_scan_complete"] is True
    assert candidate_list.read_text(encoding="utf-8").splitlines() == report["cleanup_candidates"]
    text_exit = msa_scratch_audit.main(
        ["--scratch-root", str(scratch), "--threshold-mb", "0.001", "--format", "text"]
    )
    text_report = capsys.readouterr().out
    assert text_exit == 0
    assert f"cleanup_candidates: {report['cleanup_candidate_count']}" in text_report
    assert f"merge_pending_manifests: {report['merge_pending_manifest_count']}" in text_report
    assert _snapshot(scratch) == before


def test_subdirectory_timeout_is_partial_and_json_compatible(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    database = tmp_path / "formal.sqlite3"
    database.touch()
    _sparse_file(scratch / "slow-directory" / "large.db", 2048)

    report = msa_scratch_audit.inspect_scratch(
        scratch,
        database,
        1024,
        process_probe=_trusted_clear,
        worktrees=[],
        worktree_inventory_known=True,
        directory_budget_seconds=0.0,
    )
    parsed = json.loads(json.dumps(report))

    assert parsed["status"] == "PARTIAL"
    assert parsed["partial_subdirectory_count"] == 1
    partial = parsed["partial_subdirectories"][0]
    assert partial == {
        "path": str((scratch / "slow-directory").resolve()),
        "name": "slow-directory",
        "status": "PARTIAL",
        "reason": "subdirectory_time_limit_exceeded",
        "files_scanned": 0,
        "observed_bytes_lower_bound": 0,
    }
    oversized = parsed["oversized_subdirectories"][0]
    assert oversized["scan_status"] == "PARTIAL"
    assert oversized["partial_reason"] == partial["reason"]
    assert oversized["total_bytes_is_lower_bound"] is True
    assert oversized["cleanup_candidate"] is False
    assert "scan_incomplete" in oversized["cleanup_exclusion_reasons"]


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


@pytest.mark.parametrize(
    ("merged", "clean"), [(True, True), (True, False), (False, True), (None, None)]
)
def test_strict_descendant_blocks_parent_for_any_worktree_state(
    tmp_path: Path, merged: bool | None, clean: bool | None
) -> None:
    root = tmp_path.resolve() / "scratch"
    independent = root / "experiment"
    protected = root / "experiment-longer"
    nested = protected / "some" / "levels" / "child"
    _sparse_file(independent / "blob", 12)
    _sparse_file(nested / "blob", 12)
    (protected / "second").mkdir()
    tree = msa_scratch_audit.WorktreeState

    report = msa_scratch_audit.inspect_scratch(
        root,
        tmp_path / "synthetic.db",
        10,
        worktrees=[
            tree(root, "outer", True),
            tree(independent, "self", True),
            tree(nested, "child", merged, clean),
            tree(protected / "second", "other", merged, clean),
        ],
        process_probe=_trusted_clear,
    )

    by_name = {row["name"]: row for row in report["oversized_subdirectories"]}
    assert by_name[protected.name]["cleanup_exclusion_reasons"] == ["contains_registered_worktree"]
    assert report["cleanup_candidates"] == [str(independent)]


@pytest.mark.parametrize("record", ["missing-head", "relative", "unresolvable", "incomplete"])
def test_incomplete_git_inventory_withholds_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record: str
) -> None:
    scratch = tmp_path / "scratch"
    child = scratch / "parent" / "child"
    _sparse_file(child / "blob", 12)
    listing = {
        "missing-head": f"worktree {child}\0detached\0\0",
        "relative": "worktree ambiguous\0HEAD abc\0\0",
        "unresolvable": f"worktree {child / 'absent'}\0HEAD abc\0\0",
        "incomplete": f"worktree {child}\0HEAD abc",
    }[record]

    def fake_git(
        _root: Path, *args: str, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        del timeout
        if args == ("worktree", "list", "--porcelain", "-z"):
            return subprocess.CompletedProcess(args, 0, listing)
        assert args == ("rev-parse", "--verify", "origin/main^{commit}")
        return subprocess.CompletedProcess(args, 0, "abc")

    monkeypatch.setattr(msa_scratch_audit, "_git_output", fake_git)
    report = msa_scratch_audit.inspect_scratch(
        scratch, tmp_path / "fake.db", 10, project_root=tmp_path, process_probe=_trusted_clear
    )
    assert report["worktree_inventory_known"] is False
    assert report["cleanup_candidates"] == []
    reasons = report["oversized_subdirectories"][0]["cleanup_exclusion_reasons"]
    assert "worktree_status_unknown" in reasons
    if record == "missing-head":
        assert "contains_registered_worktree" in reasons
