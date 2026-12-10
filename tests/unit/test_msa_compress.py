from __future__ import annotations

import gzip
import hashlib
import io
import json
from pathlib import Path
from typing import TextIO

import pytest
from tools import msa_compress, msa_delete


class FakeInput(io.StringIO):
    def isatty(self) -> bool:
        return True


def _not_tracked(_path: Path) -> tuple[bool, None]:
    return False, None


def _ignore_df(_output: TextIO) -> None:
    return None


def _bad_verification(_path: Path) -> tuple[int, str]:
    return 1, "0" * 64


@pytest.fixture
def isolated_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(
        msa_compress,
        "_load_protection_snapshot",
        lambda: msa_compress.ProtectionSnapshot((), ()),
    )
    monkeypatch.setattr(msa_compress, "_is_tracked_by_git", _not_tracked)
    monkeypatch.setattr(msa_compress, "_record_df", _ignore_df)
    monkeypatch.setattr(msa_compress, "LOG_PATH", tmp_path / "log" / "msa_compress.jsonl")
    return tmp_path


def _large_json(directory: Path, name: str = "artifact.json") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    with path.open("wb") as handle:
        handle.truncate(msa_compress.MINIMUM_SIZE_BYTES)
    return path


def _list_file(tmp_path: Path, *paths: Path) -> Path:
    target_list = tmp_path / "paths.txt"
    target_list.write_text("".join(f"{path}\n" for path in paths), encoding="utf-8")
    return target_list


def test_read_packet_parses_ordinal_and_absolute_path(tmp_path: Path) -> None:
    packet = tmp_path / "packet.md"
    manifest_row = f"001\t/tmp/first.json\t10485760\t{'a' * 64}\tCREATE_NEW_GZ"
    packet.write_text(
        f"## 2. Fixed source manifest\n\n```text\n{manifest_row}\n```\n## 3. Next\n",
        encoding="utf-8",
    )

    parsed = msa_compress.read_packet(packet)

    assert [(entry.ordinal, entry.path) for entry in parsed] == [
        ("001", Path("/tmp/first.json"))
    ]


def test_preview_does_not_write_any_files(
    isolated_cli: Path, tmp_path: Path
) -> None:
    source = _large_json(tmp_path / "inputs")
    target_list = _list_file(tmp_path, source)
    original_size = source.stat().st_size
    original_mtime = source.stat().st_mtime_ns
    output = io.StringIO()

    result = msa_compress.main(["--from-list", str(target_list)], stdout=output)

    assert result == 0
    assert "ELIGIBLE" in output.getvalue()
    assert "eligible_count=1" in output.getvalue()
    assert source.stat().st_size == original_size
    assert source.stat().st_mtime_ns == original_mtime
    assert not Path(f"{source}.gz").exists()
    assert not (isolated_cli / "log").exists()
    assert list(source.parent.glob("*.msa-compress.tmp")) == []


@pytest.mark.parametrize("confirmation", ["Y\n", " y \n", "y extra\n"])
def test_execute_with_any_non_y_input_cancels_without_writes(
    isolated_cli: Path, tmp_path: Path, confirmation: str
) -> None:
    source = _large_json(tmp_path / "inputs")
    target_list = _list_file(tmp_path, source)
    before = hashlib.sha256(source.read_bytes()).hexdigest()
    output = io.StringIO()

    result = msa_compress.main(
        ["--execute", "--from-list", str(target_list)],
        stdin=FakeInput(confirmation),
        stdout=output,
    )

    assert result == 1
    assert "已取消" in output.getvalue()
    assert hashlib.sha256(source.read_bytes()).hexdigest() == before
    assert not Path(f"{source}.gz").exists()
    assert not (isolated_cli / "log").exists()
    assert not (tmp_path / "trash").exists()


def test_verification_mismatch_preserves_source_and_removes_temporary_file(
    isolated_cli: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _large_json(tmp_path / "inputs")
    target_list = _list_file(tmp_path, source)
    before = hashlib.sha256(source.read_bytes()).hexdigest()
    monkeypatch.setattr(
        msa_compress,
        "_verify_gzip",
        _bad_verification,
    )
    monkeypatch.setenv("MSA_COMPRESS_TRASH", str(tmp_path / "trash"))

    result = msa_compress.main(
        ["--execute", "--from-list", str(target_list)],
        stdin=FakeInput("y\n"),
        stdout=io.StringIO(),
    )

    assert result == 1
    assert hashlib.sha256(source.read_bytes()).hexdigest() == before
    assert not Path(f"{source}.gz").exists()
    assert list(source.parent.glob(".*.msa-compress.tmp")) == []
    assert not (tmp_path / "trash").exists()
    records = [
        json.loads(line)
        for line in (isolated_cli / "log" / "msa_compress.jsonl").read_text(
            encoding="utf-8"
        ).splitlines()
    ]
    assert records[0]["result"] == "FAILED"
    assert records[0]["original_sha256"] == before


def test_existing_gzip_is_skipped(isolated_cli: Path, tmp_path: Path) -> None:
    source = _large_json(tmp_path / "inputs")
    Path(f"{source}.gz").write_bytes(b"leave existing gzip unchanged")

    candidate = msa_compress.classify_path(
        msa_compress.InputPath(source, "001"),
        msa_compress.ProtectionSnapshot((), ()),
    )

    assert not candidate.eligible
    assert candidate.reason_code == "GZIP_EXISTS"


def test_symbolic_link_is_skipped(isolated_cli: Path, tmp_path: Path) -> None:
    original = _large_json(tmp_path / "inputs", "real.json")
    link = original.with_name("link.json")
    link.symlink_to(original)

    candidate = msa_compress.classify_path(
        msa_compress.InputPath(link, "001"),
        msa_compress.ProtectionSnapshot((), ()),
    )

    assert not candidate.eligible
    assert candidate.reason_code == "SYMLINK"


def test_file_inside_registered_worktree_is_skipped(
    isolated_cli: Path, tmp_path: Path
) -> None:
    worktree = tmp_path / "linked-worktree"
    source = _large_json(worktree / "artifacts")
    snapshot = msa_compress.ProtectionSnapshot((worktree,), ())

    candidate = msa_compress.classify_path(msa_compress.InputPath(source, "001"), snapshot)

    assert not candidate.eligible
    assert candidate.reason_code == "REGISTERED_WORKTREE"


def test_child_of_g2_container_protection_remains_eligible(
    isolated_cli: Path, tmp_path: Path
) -> None:
    container = tmp_path / ".task-data"
    source = _large_json(container / "task-1")
    protected_container = msa_delete.ProtectedPath(
        path=container,
        source="synthetic task-data container",
        container=True,
    )

    candidate = msa_compress.classify_path(
        msa_compress.InputPath(source, "001"),
        msa_compress.ProtectionSnapshot((), (protected_container,)),
    )

    assert candidate.eligible


def test_file_with_merge_pending_ancestor_is_skipped(
    isolated_cli: Path, tmp_path: Path
) -> None:
    folder = tmp_path / ".task-data" / "run-1" / "nested"
    source = _large_json(folder)
    (tmp_path / ".task-data" / "run-1" / "MERGE_PENDING.json").write_text(
        "{}", encoding="utf-8"
    )

    candidate = msa_compress.classify_path(
        msa_compress.InputPath(source, "001"),
        msa_compress.ProtectionSnapshot((), ()),
    )

    assert not candidate.eligible
    assert candidate.reason_code == "MERGE_PENDING_ANCESTOR"


def test_success_creates_verified_gzip_and_moves_original_to_trash(
    isolated_cli: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _large_json(tmp_path / "inputs")
    expected_bytes = source.read_bytes()
    expected_sha256 = hashlib.sha256(expected_bytes).hexdigest()
    target_list = _list_file(tmp_path, source)
    trash = tmp_path / "trash"
    monkeypatch.setenv("MSA_COMPRESS_TRASH", str(trash))
    output = io.StringIO()

    result = msa_compress.main(
        ["--execute", "--from-list", str(target_list)],
        stdin=FakeInput("y\n"),
        stdout=output,
    )

    gzip_path = Path(f"{source}.gz")
    trashed_original = next(trash.iterdir())
    assert result == 0
    assert not source.exists()
    assert hashlib.sha256(trashed_original.read_bytes()).hexdigest() == expected_sha256
    with gzip.open(gzip_path, "rb") as decoded:
        assert decoded.read() == expected_bytes
    assert "EXECUTION_SUMMARY succeeded=1 failed=0" in output.getvalue()
    assert "清空垃圾桶後空間才會回來。" in output.getvalue()
    assert list(source.parent.glob(".*.msa-compress.tmp")) == []
    record = json.loads(
        (isolated_cli / "log" / "msa_compress.jsonl").read_text(encoding="utf-8")
    )
    assert record["path"] == str(source)
    assert record["original_size_bytes"] == len(expected_bytes)
    assert record["original_sha256"] == expected_sha256
    assert record["gz_size_bytes"] == gzip_path.stat().st_size
    assert record["gz_sha256"] == hashlib.sha256(gzip_path.read_bytes()).hexdigest()
    assert record["result"] == "SUCCEEDED"
    assert int.from_bytes(gzip_path.read_bytes()[4:8], byteorder="little") == 0
