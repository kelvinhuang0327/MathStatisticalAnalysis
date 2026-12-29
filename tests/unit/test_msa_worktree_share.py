from __future__ import annotations

import hashlib
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from tools import msa_worktree_share as share


def _candidate(tmp_path: Path) -> share.Candidate:
    main = tmp_path / "main"
    worktree = tmp_path / "worktree"
    main.mkdir()
    worktree.mkdir()
    source = main / "tracked.txt"
    destination = worktree / "tracked.txt"
    source.write_bytes(b"same bytes\n")
    destination.write_bytes(b"same bytes\n")
    os.chmod(destination, 0o640)
    timestamp = 1_700_000_000_123_456_789
    os.utime(destination, ns=(timestamp, timestamp))
    return share.Candidate(
        destination,
        source,
        stat.S_IMODE(destination.stat().st_mode),
        destination.stat().st_mtime_ns,
        destination.stat().st_size,
        hashlib.sha256(destination.read_bytes()).hexdigest(),
    )


def _copy_clone(source: Path, destination: Path) -> Path:
    return Path(shutil.copyfile(source, destination))


def _always_open(_path: Path) -> bool:
    return True


def test_replace_candidate_preserves_bytes_mode_and_mtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    candidate = _candidate(tmp_path)
    monkeypatch.setattr(share.msa_worktree_new, "_clonefile", _copy_clone)

    assert share.replace_candidate(candidate)
    assert candidate.path.read_bytes() == b"same bytes\n"
    assert stat.S_IMODE(candidate.path.stat().st_mode) == candidate.mode
    assert candidate.path.stat().st_mtime_ns == candidate.mtime_ns
    assert not list(candidate.path.parent.glob(f"{share.TEMP_PREFIX}*"))


def test_destination_changed_after_clone_is_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    candidate = _candidate(tmp_path)
    monkeypatch.setattr(share.msa_worktree_new, "_clonefile", _copy_clone)

    def change_destination() -> None:
        candidate.path.write_bytes(b"new destination data")

    assert not share.replace_candidate(candidate, before_replace=change_destination)
    assert candidate.path.read_bytes() == b"new destination data"
    assert not list(candidate.path.parent.glob(f"{share.TEMP_PREFIX}*"))


def test_source_changed_after_clone_preserves_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    candidate = _candidate(tmp_path)
    monkeypatch.setattr(share.msa_worktree_new, "_clonefile", _copy_clone)

    def change_source() -> None:
        candidate.main_path.write_bytes(b"new source data")

    assert not share.replace_candidate(candidate, before_replace=change_source)
    assert candidate.path.read_bytes() == b"same bytes\n"
    assert not list(candidate.path.parent.glob(f"{share.TEMP_PREFIX}*"))


def test_open_file_is_not_replaced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    candidate = _candidate(tmp_path)
    monkeypatch.setattr(share, "_is_open", _always_open)
    monkeypatch.setattr(share.msa_worktree_new, "_clonefile", _copy_clone)

    assert not share.replace_candidate(candidate)
    assert candidate.path.read_bytes() == b"same bytes\n"


def test_content_mismatch_is_not_a_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "tree"
    main = tmp_path / "main"
    root.mkdir()
    main.mkdir()
    (root / "tracked.txt").write_text("A")
    (main / "tracked.txt").write_text("B")
    monkeypatch.setattr(share, "MAIN_CHECKOUT", main)

    assert share._candidate_for(root, b"tracked.txt", set(), set()) is None  # pyright: ignore[reportPrivateUsage]


def test_non_regular_or_dirty_paths_are_not_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "tree"
    main = tmp_path / "main"
    root.mkdir()
    main.mkdir()
    regular = root / "tracked.txt"
    source = main / "tracked.txt"
    regular.write_text("same")
    source.write_text("same")
    monkeypatch.setattr(share, "MAIN_CHECKOUT", main)
    link = root / "link.txt"
    link.symlink_to(regular)

    assert share._candidate_for(root, b"untracked.txt", set(), set()) is None  # pyright: ignore[reportPrivateUsage]
    assert share._candidate_for(root, b"link.txt", set(), set()) is None  # pyright: ignore[reportPrivateUsage]
    assert share._candidate_for(root, b"tracked.txt", {b"tracked.txt"}, set()) is None  # pyright: ignore[reportPrivateUsage]


def test_cleanup_interrupted_temp_files(tmp_path: Path) -> None:
    root = tmp_path / "tree"
    root.mkdir()
    stale = root / f"{share.TEMP_PREFIX}stale"
    stale.write_bytes(b"partial")

    assert share._cleanup_interrupted_temps(root) == 1  # pyright: ignore[reportPrivateUsage]
    assert not stale.exists()


def test_forced_interruption_leaves_temp_that_rerun_cleans(tmp_path: Path) -> None:
    candidate = _candidate(tmp_path)
    program = """
import os
import sys
from pathlib import Path
from tools import msa_worktree_share as share
candidate = share.Candidate(
    Path(sys.argv[1]), Path(sys.argv[2]), 0o640, 1700000000123456789, 11, sys.argv[3]
)
def interrupt(_source: Path, destination: Path) -> None:
    destination.write_bytes(b'partial clone')
    os._exit(17)
share.msa_worktree_new._clonefile = interrupt
share.replace_candidate(candidate, check_open=False)
"""
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            program,
            str(candidate.path),
            str(candidate.main_path),
            candidate.sha256,
        ],
        capture_output=True,
        cwd=Path(__file__).resolve().parents[2],
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join([str(Path(__file__).resolve().parents[2]), *sys.path]),
        },
        check=False,
    )

    assert result.returncode == 17
    assert candidate.path.read_bytes() == b"same bytes\n"
    assert len(list(candidate.path.parent.glob(f"{share.TEMP_PREFIX}*"))) == 1
    assert share._cleanup_interrupted_temps(candidate.path.parent) == 1  # pyright: ignore[reportPrivateUsage]
    assert not list(candidate.path.parent.glob(f"{share.TEMP_PREFIX}*"))
