from __future__ import annotations

import builtins
import datetime as dt
import io
import os
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import IO, Any
from zoneinfo import ZoneInfo

import pytest
from tools import msa_codex_archive_manifest as manifest

TAIPEI = ZoneInfo("Asia/Taipei")
AS_OF = dt.datetime(2026, 12, 14, 12, 0, tzinfo=TAIPEI)


@pytest.fixture
def roots(tmp_path: Path) -> tuple[Path, Path, Path]:
    project = tmp_path / "project"
    sessions = project / "sessions"
    archived = project / "archived_sessions"
    scratch = project / ".task-data" / "_scratch"
    sessions.mkdir(parents=True)
    archived.mkdir()
    scratch.mkdir(parents=True)
    return sessions, archived, scratch


def _file(
    root: Path,
    relative: str,
    *,
    days_old: int,
    seconds_old: int = 0,
    size: int = 8,
) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    timestamp = (AS_OF - dt.timedelta(days=days_old, seconds=seconds_old)).timestamp()
    os.utime(path, (timestamp, timestamp))
    return path


def _lsof_result(
    args: list[str],
    *,
    returncode: int = 1,
    stdout: str = "",
    stderr: str = "",
    returned_args: list[str] | str | None = None,
) -> subprocess.CompletedProcess[str]:
    actual_args = args if returned_args is None else returned_args
    return subprocess.CompletedProcess(actual_args, returncode, stdout, stderr)


def _runner_for(
    *,
    returncode: int = 1,
    stdout: str = "",
    stderr: str = "",
    returned_args: list[str] | str | None = None,
) -> manifest.CommandRunner:
    def runner(
        args: list[str],
        *,
        capture_output: bool,
        text: bool,
        check: bool,
        timeout: float,
    ) -> subprocess.CompletedProcess[str]:
        assert capture_output and text and not check and timeout > 0
        return _lsof_result(
            args,
            returncode=returncode,
            stdout=stdout,
            stderr=stderr,
            returned_args=returned_args,
        )

    return runner


def _complete_lsof_probe(root: Path, *, returncode: int = 1) -> manifest.LsofCoverageProbe:
    def probe(
        executable: str,
        scope: Path,
        argv: Sequence[str],
        result: subprocess.CompletedProcess[str],
    ) -> manifest.LsofCoverageEvidence:
        assert executable == "/usr/bin/lsof"
        assert scope == root
        assert argv == result.args
        assert result.returncode == returncode and result.stderr == ""
        if returncode == 1:
            assert result.stdout == ""
        else:
            assert result.stdout
        return manifest.LsofCoverageEvidence(
            tool_path=executable,
            scope_path=str(scope),
            query_argv=tuple(argv),
            query_return_code=result.returncode,
            output_complete=True,
            all_processes_visible=True,
            recursive_scope_verified=True,
            permission_errors_absent=True,
        )

    return probe


def _create(
    sessions: Path,
    archived: Path,
    scratch: Path,
    output: Path,
    *,
    runner: manifest.CommandRunner | None = None,
    coverage_probe: manifest.LsofCoverageProbe | None = None,
    private_size: manifest.PrivateSizeMeasurer | None = None,
) -> manifest.ManifestData:
    return manifest.create_manifest(
        sessions,
        archived,
        AS_OF,
        output,
        scratch_root=scratch,
        command_runner=runner if runner is not None else _runner_for(),
        lsof_locator=lambda name: "/usr/bin/lsof" if name == "lsof" else None,
        coverage_probe=coverage_probe,
        private_size_measurer=(
            private_size if private_size is not None else lambda path: Path(path).stat().st_size
        ),
    )


def _block_input_opens(
    monkeypatch: pytest.MonkeyPatch, roots_to_block: tuple[Path, ...]
) -> list[Path]:
    attempted: list[Path] = []

    def guard(path: int | str | os.PathLike[str]) -> None:
        if isinstance(path, int):
            return
        candidate = Path(path)
        if any(candidate == root or root in candidate.parents for root in roots_to_block):
            attempted.append(candidate)
            raise AssertionError(f"input content was opened: {candidate}")

    original_builtin_open = builtins.open
    original_io_open = io.open

    def checked_builtin_open(
        path: int | str | os.PathLike[str],
        mode: str = "r",
        buffering: int = -1,
        encoding: str | None = None,
        errors: str | None = None,
        newline: str | None = None,
        closefd: bool = True,
        opener: Callable[[str, int], int] | None = None,
    ) -> IO[Any]:
        if not isinstance(path, int):
            guard(path)
        return original_builtin_open(
            path, mode, buffering, encoding, errors, newline, closefd, opener
        )

    def checked_io_open(
        path: int | str | os.PathLike[str],
        mode: str = "r",
        buffering: int = -1,
        encoding: str | None = None,
        errors: str | None = None,
        newline: str | None = None,
        closefd: bool = True,
        opener: Callable[[str, int], int] | None = None,
    ) -> IO[Any]:
        if not isinstance(path, int):
            guard(path)
        return original_io_open(path, mode, buffering, encoding, errors, newline, closefd, opener)

    monkeypatch.setattr(builtins, "open", checked_builtin_open)
    monkeypatch.setattr(io, "open", checked_io_open)
    return attempted


def test_manifest_boundaries_matches_and_sorted_lists_without_input_reads(
    roots: tuple[Path, Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions, archived, scratch = roots
    uuid = "123e4567-e89b-12d3-a456-426614174000"
    _file(sessions, "session-b.jsonl", days_old=2)
    _file(sessions, "session-" + uuid + ".jsonl", days_old=3)
    _file(sessions, "session-unknown.txt", days_old=4)

    older_90 = _file(archived, "a.jsonl", days_old=90, seconds_old=1)
    open_candidate = _file(archived, "nested/open.jsonl", days_old=95)
    exactly_90 = _file(archived, "session-b.jsonl.zst", days_old=90)
    older_60 = _file(archived, "session-" + uuid + ".jsonl", days_old=60, seconds_old=1)
    exactly_60 = _file(archived, "at-60.jsonl", days_old=60)
    older_30 = _file(archived, "at-30-minus.jsonl", days_old=30, seconds_old=1)
    exactly_30 = _file(archived, "at-30.jsonl", days_old=30)
    _file(archived, "recent-unknown-name.bin", days_old=1)

    calls: list[Path] = []
    original_scandir = os.scandir

    def counting_scandir(path: str | os.PathLike[str]):
        calls.append(Path(path))
        return original_scandir(path)

    monkeypatch.setattr(manifest.os, "scandir", counting_scandir)
    attempted = _block_input_opens(monkeypatch, (sessions, archived))
    output = scratch / "manifest"
    open_output = str(open_candidate)
    data = _create(
        sessions,
        archived,
        scratch,
        output,
        runner=_runner_for(returncode=0, stdout=f"p42\nn{open_output}\n"),
        coverage_probe=_complete_lsof_probe(archived, returncode=0),
    )

    assert attempted == []
    assert calls.count(sessions) == 1
    assert calls.count(archived) == 1
    assert calls.count(archived / "nested") == 1
    assert len(calls) == 3

    options = data["options"]
    assert [options[str(days)]["candidate_count"] for days in (90, 60, 30)] == [2, 4, 6]
    assert [options[str(days)]["open_count"] for days in (90, 60, 30)] == [1, 1, 1]
    assert [options[str(days)]["preview_eligible_count"] for days in (90, 60, 30)] == [1, 3, 5]
    assert [options[str(days)]["incremental_candidate_count"] for days in (90, 60, 30)] == [2, 2, 2]
    assert [options[str(days)]["incremental_preview_count"] for days in (90, 60, 30)] == [1, 2, 2]

    lists = {
        days: (output / f"archived_before_{days}_days.txt").read_text(encoding="utf-8").splitlines()
        for days in (90, 60, 30)
    }
    assert lists[90] == [str(older_90)]
    assert lists[60] == sorted([str(older_90), str(exactly_90), str(older_60)])
    assert lists[30] == sorted(
        [str(older_90), str(exactly_90), str(older_60), str(exactly_60), str(older_30)]
    )
    assert all(paths == sorted(set(paths)) for paths in lists.values())
    assert set(lists[90]) <= set(lists[60]) <= set(lists[30])
    assert str(open_candidate) not in lists[30]
    assert str(exactly_90) not in lists[90]
    assert str(exactly_60) not in lists[60]
    assert str(exactly_30) not in lists[30]

    matches = data["name_matches"]
    assert len(matches["same_basename"]) == 1
    assert len(matches["same_jsonl_name_ignoring_zst"]) == 2
    assert len(matches["same_filename_uuid"]) == 1
    unknown = matches["unknown_names"]
    assert str(sessions / "session-unknown.txt") in unknown["sessions"]
    assert (output / "owner_options.md").is_file()
    assert (output / "manifest.json").is_file()
    report = (output / "owner_options.md").read_text(encoding="utf-8")
    assert "60-90 天 (B-A)" in report
    assert "30-60 天 (C-B)" in report


def test_monthly_totals_and_largest_twenty_use_metadata_only(
    roots: tuple[Path, Path, Path],
) -> None:
    sessions, archived, scratch = roots
    for index in range(25):
        _file(sessions, f"entry-{index:02}.bin", days_old=2, size=index + 1)
    output = scratch / "largest-twenty"
    data = _create(sessions, archived, scratch, output)

    assert data["timezone"] == "Asia/Taipei"
    assert data["sessions"]["file_count"] == 25
    monthly = data["sessions"]["monthly"]["2026-12"]
    assert monthly["count"] == 25
    assert monthly["logical_bytes"] == 325
    assert monthly["allocated_bytes"] >= 0
    largest = data["largest_files"]
    assert len(largest) == 20
    assert [row["path"] for row in largest] == [
        str(sessions / f"entry-{index:02}.bin") for index in range(24, 4, -1)
    ]


@pytest.mark.parametrize(
    ("days_old", "seconds_old", "expected"),
    [
        (90, 0, [False, True, True]),
        (60, 0, [False, False, True]),
        (30, 0, [False, False, False]),
        (90, 1, [True, True, True]),
        (60, 1, [False, True, True]),
        (30, 1, [False, False, True]),
    ],
)
def test_strict_age_boundary_membership(
    roots: tuple[Path, Path, Path],
    days_old: int,
    seconds_old: int,
    expected: list[bool],
) -> None:
    sessions, archived, scratch = roots
    candidate = _file(archived, "boundary.jsonl", days_old=days_old, seconds_old=seconds_old)
    output = scratch / f"boundary-{days_old}-{seconds_old}"
    _create(
        sessions,
        archived,
        scratch,
        output,
        coverage_probe=_complete_lsof_probe(archived),
    )
    actual = [
        str(candidate)
        in (output / f"archived_before_{days}_days.txt").read_text(encoding="utf-8").splitlines()
        for days in (90, 60, 30)
    ]
    assert actual == expected


def test_private_size_failure_stays_unknown_and_known_sum_is_reported(
    roots: tuple[Path, Path, Path],
) -> None:
    sessions, archived, scratch = roots
    known = _file(archived, "known.jsonl", days_old=91, size=13)
    unknown = _file(archived, "unknown.jsonl", days_old=92, size=17)

    def measure(path: str | os.PathLike[str]) -> int:
        if Path(path) == unknown:
            raise OSError("synthetic APFS measurement failure")
        return 101

    output = scratch / "unknown-size"
    data = _create(
        sessions,
        archived,
        scratch,
        output,
        coverage_probe=_complete_lsof_probe(archived),
        private_size=measure,
    )
    options = data["options"]
    age_90 = options["90"]
    assert age_90["candidate_private_known_sum_bytes"] == 101
    assert age_90["candidate_private_total_bytes"] is None
    assert age_90["candidate_private_unknown_count"] == 1
    assert age_90["preview_private_total_bytes"] is None
    assert age_90["preview_private_unknown_count"] == 1
    assert (output / "archived_before_90_days.txt").read_text(
        encoding="utf-8"
    ).splitlines() == sorted([str(known), str(unknown)])


@pytest.mark.parametrize(
    ("status", "returncode", "stdout", "stderr", "returned_args"),
    [
        ("clear", 1, "", "", None),
        ("unknown", 0, "", "", None),
        ("unknown", 0, "p12\n", "", None),
        ("unknown", 0, "p12\nnrelative\n", "", None),
        ("unknown", 0, "p12\nn/elsewhere/file\n", "", None),
        ("unknown", 0, "p12\nn/archived/file\n", "lsof warning", None),
        ("unknown", 0, "p12\nn{root}/file\np13\n", "", None),
        ("unknown", 0, "p12\nn{root}/file\n", "", None),
        ("unknown", 1, "", "", ["/usr/bin/lsof", "-nP", "-Fpn", "+D", "/elsewhere"]),
        ("occupied", 0, "p12\nn/archived/file\n", "", None),
    ],
)
def test_lsof_result_coverage_and_three_states(
    tmp_path: Path,
    status: str,
    returncode: int,
    stdout: str,
    stderr: str,
    returned_args: list[str] | None,
) -> None:
    archived = tmp_path / "archived_sessions"
    archived.mkdir()
    result = manifest.assess_lsof(
        archived,
        command_runner=_runner_for(
            returncode=returncode,
            stdout=(
                f"p12\nn{archived / 'file'}\n"
                if status == "occupied"
                else stdout.replace("{root}", str(archived))
            ),
            stderr=stderr,
            returned_args=returned_args,
        ),
        lsof_locator=lambda _name: "/usr/bin/lsof",
        coverage_probe=(
            _complete_lsof_probe(archived, returncode=returncode)
            if status in {"clear", "occupied"}
            else None
        ),
    )
    assert result.status == status
    if status == "occupied":
        assert result.open_paths == frozenset({str(archived / "file")})


def test_lsof_missing_tool_and_timeout_are_unknown(tmp_path: Path) -> None:
    archived = tmp_path / "archived_sessions"
    archived.mkdir()
    missing = manifest.assess_lsof(archived, lsof_locator=lambda _name: None)
    assert missing.status == "unknown"

    def timeout(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired("lsof", 1)

    timed_out = manifest.assess_lsof(
        archived,
        command_runner=timeout,
        lsof_locator=lambda _name: "/usr/bin/lsof",
    )
    assert timed_out.status == "unknown"
    assert timed_out.reason == "lsof timed out"


def test_empty_lsof_result_requires_complete_injected_evidence(
    tmp_path: Path,
) -> None:
    archived = tmp_path / "archived_sessions"
    archived.mkdir()
    runner = _runner_for()

    def locator(_name: str) -> str:
        return "/usr/bin/lsof"

    without_evidence = manifest.assess_lsof(
        archived,
        command_runner=runner,
        lsof_locator=locator,
    )
    assert without_evidence.status == "unknown"
    assert "lacks independent" in str(without_evidence.reason)

    complete_probe = _complete_lsof_probe(archived)
    confirmed_clear = manifest.assess_lsof(
        archived,
        command_runner=runner,
        lsof_locator=locator,
        coverage_probe=complete_probe,
    )
    assert confirmed_clear.status == "clear"


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("tool_path", "/different/lsof"),
        ("scope_path", "/different/archived_sessions"),
        ("query_argv", ("/usr/bin/lsof", "-nP", "-Fpn", "+D", "/different")),
        ("query_return_code", 0),
        ("output_complete", False),
        ("all_processes_visible", False),
        ("recursive_scope_verified", False),
        ("permission_errors_absent", False),
    ],
)
def test_incomplete_or_out_of_scope_coverage_evidence_stays_unknown(
    tmp_path: Path,
    field: str,
    replacement: object,
) -> None:
    archived = tmp_path / "archived_sessions"
    archived.mkdir()
    complete_probe = _complete_lsof_probe(archived)

    def incomplete_probe(
        executable: str,
        scope: Path,
        argv: Sequence[str],
        result: subprocess.CompletedProcess[str],
    ) -> manifest.LsofCoverageEvidence:
        evidence = complete_probe(executable, scope, argv, result)
        if evidence is None:
            raise AssertionError("synthetic complete probe returned no evidence")
        return replace(evidence, **{field: replacement})

    assessment = manifest.assess_lsof(
        archived,
        command_runner=_runner_for(),
        lsof_locator=lambda _name: "/usr/bin/lsof",
        coverage_probe=incomplete_probe,
    )
    assert assessment.status == "unknown"
    assert "missing, incomplete, or out of scope" in str(assessment.reason)


def test_unknown_lsof_keeps_candidates_but_writes_no_path_lists(
    roots: tuple[Path, Path, Path],
) -> None:
    sessions, archived, scratch = roots
    _file(archived, "old.jsonl", days_old=91)
    output = scratch / "lsof-unknown"
    data = _create(
        sessions,
        archived,
        scratch,
        output,
        runner=_runner_for(returncode=0, stdout="partial"),
    )
    options = data["options"]
    assert options["90"]["candidate_count"] == 1
    assert options["90"]["preview_eligible_count"] is None
    assert data["preview_lists_written"] is False
    assert not list(output.glob("archived_before_*_days.txt"))


def test_visible_open_match_without_complete_coverage_writes_no_lists(
    roots: tuple[Path, Path, Path],
) -> None:
    sessions, archived, scratch = roots
    candidate = _file(archived, "open-visible.jsonl", days_old=91)
    output = scratch / "partial-occupied-lsof"
    data = _create(
        sessions,
        archived,
        scratch,
        output,
        runner=_runner_for(returncode=0, stdout=f"p12\nn{candidate}\n"),
    )
    assert data["lsof"]["status"] == "unknown"
    assert data["lsof"]["open_paths"] == [str(candidate)]
    assert data["options"]["90"]["candidate_count"] == 1
    assert data["options"]["90"]["preview_eligible_count"] is None
    assert data["preview_lists_written"] is False
    assert not list(output.glob("archived_before_*_days.txt"))


def test_newline_symlink_and_scan_mutation_block_preview_lists(
    roots: tuple[Path, Path, Path],
    tmp_path: Path,
) -> None:
    sessions, archived, scratch = roots
    _file(archived, "unsafe\nname.jsonl", days_old=91)
    target = _file(tmp_path, "target.bin", days_old=1)
    (archived / "link.jsonl").symlink_to(target)
    output = scratch / "unsafe-names"
    data = _create(sessions, archived, scratch, output)
    assert data["scan_errors"]
    assert data["preview_lists_written"] is False
    assert not list(output.glob("archived_before_*_days.txt"))

    clean_archived = tmp_path / "clean-project" / "archived_sessions"
    clean_sessions = tmp_path / "clean-project" / "sessions"
    clean_scratch = tmp_path / "clean-project" / ".task-data" / "_scratch"
    clean_archived.mkdir(parents=True)
    clean_sessions.mkdir()
    clean_scratch.mkdir(parents=True)
    changed = _file(clean_archived, "changed.jsonl", days_old=91)

    def mutate_after_scan(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        os.utime(changed, None)
        return _lsof_result(args)

    changed_output = clean_scratch / "changed"
    changed_data = manifest.create_manifest(
        clean_sessions,
        clean_archived,
        AS_OF,
        changed_output,
        scratch_root=clean_scratch,
        command_runner=mutate_after_scan,
        lsof_locator=lambda _name: "/usr/bin/lsof",
        private_size_measurer=lambda _path: 1,
    )
    assert changed_data["scan_errors"]
    assert changed_data["preview_lists_written"] is False
    assert not list(changed_output.glob("archived_before_*_days.txt"))


def test_paths_must_be_exact_safe_roots_and_output_must_be_new(
    roots: tuple[Path, Path, Path],
    tmp_path: Path,
) -> None:
    sessions, archived, scratch = roots
    as_of = AS_OF
    with pytest.raises(manifest.ManifestError, match="named exactly"):
        manifest.create_manifest(
            sessions.parent,
            archived,
            as_of,
            scratch / "bad-root",
            scratch_root=scratch,
        )
    with pytest.raises(manifest.ManifestError, match="below the scratch root"):
        manifest.create_manifest(
            sessions,
            archived,
            as_of,
            tmp_path / "outside",
            scratch_root=scratch,
        )
    existing = scratch / "existing"
    existing.mkdir()
    with pytest.raises(manifest.ManifestError, match="already exists"):
        manifest.create_manifest(
            sessions,
            archived,
            as_of,
            existing,
            scratch_root=scratch,
        )

    symlink_project = tmp_path / "symlink-project"
    symlink_project.mkdir()
    symlink_root = symlink_project / "sessions"
    symlink_root.symlink_to(sessions, target_is_directory=True)
    symlink_archived = symlink_project / "archived_sessions"
    symlink_archived.mkdir()
    symlink_scratch = symlink_project / ".task-data" / "_scratch"
    symlink_scratch.mkdir(parents=True)
    with pytest.raises(manifest.ManifestError, match="symlink path component"):
        manifest.create_manifest(
            symlink_root,
            symlink_archived,
            as_of,
            symlink_scratch / "symlink-root",
            scratch_root=symlink_scratch,
        )

    worktree_parent = tmp_path / "worktrees"
    worktree_sessions = worktree_parent / "sessions"
    worktree_archived = worktree_parent / "archived_sessions"
    worktree_sessions.mkdir(parents=True)
    worktree_archived.mkdir()
    with pytest.raises(manifest.ManifestError, match="worktrees are outside"):
        manifest.create_manifest(
            worktree_sessions,
            worktree_archived,
            as_of,
            scratch / "worktrees-root",
            scratch_root=scratch,
        )


def test_naive_baseline_is_rejected(roots: tuple[Path, Path, Path]) -> None:
    sessions, archived, scratch = roots
    with pytest.raises(manifest.ManifestError, match="timezone"):
        manifest.create_manifest(
            sessions,
            archived,
            dt.datetime(2026, 12, 14, 12),
            scratch / "naive-time",
            scratch_root=scratch,
        )
