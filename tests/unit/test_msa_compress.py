from __future__ import annotations

import errno
import gzip
import hashlib
import io
import itertools
import json
import os
from pathlib import Path
from types import SimpleNamespace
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
    monkeypatch.setenv("MSA_COMPRESS_TRASH", str(tmp_path / "trash"))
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

    assert [(entry.ordinal, entry.path) for entry in parsed] == [("001", Path("/tmp/first.json"))]


def test_preview_does_not_write_any_files(isolated_cli: Path, tmp_path: Path) -> None:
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


def test_preview_does_not_probe_trash(
    isolated_cli: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _large_json(tmp_path / "inputs")
    target_list = _list_file(tmp_path, source)

    def unexpected_probe(*_args: object, **_kwargs: object) -> tuple[int, int]:
        raise AssertionError("preview must not probe Trash")

    monkeypatch.setattr(msa_compress, "_probe_trash_writable", unexpected_probe)
    result = msa_compress.main(["--from-list", str(target_list)], stdout=io.StringIO())

    assert result == 0
    assert source.exists()
    assert not Path(f"{source}.gz").exists()


def test_execute_with_no_eligible_candidates_does_not_probe_or_confirm(
    isolated_cli: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    small_source = tmp_path / "small.json"
    small_source.write_text("{}", encoding="utf-8")
    target_list = _list_file(tmp_path, small_source)

    def unexpected_call(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("empty execution set must not probe or confirm")

    monkeypatch.setattr(msa_compress, "_probe_trash_writable", unexpected_call)
    monkeypatch.setattr(msa_compress, "_confirmation", unexpected_call)
    result = msa_compress.main(["--execute", "--from-list", str(target_list)], stdout=io.StringIO())

    assert result == 0
    assert not Path(f"{small_source}.gz").exists()


@pytest.mark.parametrize(
    ("failure_kind", "expected_errno"),
    [("permission", errno.EACCES), ("readonly", errno.EROFS), ("missing", errno.ENOENT)],
)
def test_trash_preflight_failure_stops_before_confirmation_and_compression(
    isolated_cli: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_kind: str,
    expected_errno: int,
) -> None:
    source = _large_json(tmp_path / "inputs")
    before = hashlib.sha256(source.read_bytes()).hexdigest()
    target_list = _list_file(tmp_path, source)
    trash = tmp_path / "trash"
    if failure_kind != "missing":
        trash.mkdir()
    monkeypatch.setenv("MSA_COMPRESS_TRASH", str(trash))
    original_open = os.open

    def controlled_open(
        path: str | os.PathLike[str],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        if (
            isinstance(path, str)
            and path.startswith(".msa-compress-probe-")
            and failure_kind in {"permission", "readonly"}
        ):
            raise OSError(expected_errno, "synthetic Trash refusal", str(trash))
        if dir_fd is not None:
            return original_open(path, flags, mode, dir_fd=dir_fd)
        return original_open(path, flags, mode)

    def unexpected_call(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("preflight rejection must happen before confirmation/compression")

    monkeypatch.setattr(msa_compress.os, "open", controlled_open)
    monkeypatch.setattr(msa_compress, "_confirmation", unexpected_call)
    monkeypatch.setattr(msa_compress, "_compress_one", unexpected_call)
    output = io.StringIO()

    result = msa_compress.main(
        ["--execute", "--from-list", str(target_list)],
        stdin=FakeInput("y\n"),
        stdout=output,
    )

    assert result == 2
    assert f"errno={expected_errno}" in output.getvalue()
    assert "source_bytes_read=false source_path_mutated=false" in output.getvalue()
    assert hashlib.sha256(source.read_bytes()).hexdigest() == before
    assert not Path(f"{source}.gz").exists()
    records = [
        json.loads(line)
        for line in (isolated_cli / "log" / "msa_compress.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert records[0]["result"] == "FAILED_TRASH_PREFLIGHT"
    assert records[0]["failure_errno"] == expected_errno
    assert records[0]["source_bytes_read"] is False
    assert records[0]["source_path_mutated"] is False
    assert not any(record["result"] == "SUCCEEDED" for record in records)
    if failure_kind == "missing":
        assert not trash.exists()


def test_trash_preflight_rejects_symlink_without_touching_source(
    isolated_cli: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _large_json(tmp_path / "inputs")
    target_list = _list_file(tmp_path, source)
    real_trash = tmp_path / "real-trash"
    real_trash.mkdir()
    trash_link = tmp_path / "trash-link"
    trash_link.symlink_to(real_trash, target_is_directory=True)
    monkeypatch.setenv("MSA_COMPRESS_TRASH", str(trash_link))

    def unexpected_confirmation(_input: TextIO, _output: TextIO) -> bool:
        pytest.fail("confirmation must not run")

    def unexpected_compression(
        _path: Path,
        *,
        trash_root: Path,
        trash_identity: tuple[int, int],
        log_path: Path,
    ) -> tuple[bool, str]:
        del trash_root, trash_identity, log_path
        pytest.fail("compression must not run")

    monkeypatch.setattr(msa_compress, "_confirmation", unexpected_confirmation)
    monkeypatch.setattr(msa_compress, "_compress_one", unexpected_compression)

    result = msa_compress.main(["--execute", "--from-list", str(target_list)], stdout=io.StringIO())

    assert result == 2
    assert source.exists()
    assert not Path(f"{source}.gz").exists()
    assert list(real_trash.iterdir()) == []


def test_trash_preflight_rejects_cross_filesystem_source(
    isolated_cli: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _large_json(tmp_path / "inputs")
    trash = tmp_path / "trash"
    trash.mkdir()
    original_lstat = Path.lstat

    def different_device(path: Path) -> os.stat_result:
        result = original_lstat(path)
        if path == source:
            fields = list(result)
            fields[2] += 1
            return os.stat_result(fields)
        return result

    monkeypatch.setattr(Path, "lstat", different_device)

    with pytest.raises(msa_compress.TrashPreflightError) as captured:
        msa_compress._probe_trash_writable(trash, (source,))  # pyright: ignore[reportPrivateUsage]

    assert captured.value.errno == errno.EXDEV
    assert captured.value.stage == "source-volume-check"
    assert list(trash.iterdir()) == []


def test_probe_residue_with_changed_identity_is_left_untouched(
    isolated_cli: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _large_json(tmp_path / "inputs")
    before = hashlib.sha256(source.read_bytes()).hexdigest()
    target_list = _list_file(tmp_path, source)
    trash = tmp_path / "trash"
    trash.mkdir()
    monkeypatch.setenv("MSA_COMPRESS_TRASH", str(trash))
    original_stat = os.stat

    def changed_probe_identity(
        path: str | os.PathLike[str] | int,
        *,
        dir_fd: int | None = None,
        follow_symlinks: bool = True,
    ) -> os.stat_result:
        result = original_stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
        if isinstance(path, str) and path.startswith(".msa-compress-probe-"):
            fields = list(result)
            fields[1] += 1
            return os.stat_result(fields)
        return result

    monkeypatch.setattr(msa_compress.os, "stat", changed_probe_identity)

    def unexpected_confirmation(_input: TextIO, _output: TextIO) -> bool:
        pytest.fail("probe residue must stop before confirmation")

    def unexpected_compression(
        _path: Path,
        *,
        trash_root: Path,
        trash_identity: tuple[int, int],
        log_path: Path,
    ) -> tuple[bool, str]:
        del trash_root, trash_identity, log_path
        pytest.fail("probe residue must stop before compression")

    monkeypatch.setattr(msa_compress, "_confirmation", unexpected_confirmation)
    monkeypatch.setattr(msa_compress, "_compress_one", unexpected_compression)
    output = io.StringIO()
    result = msa_compress.main(["--execute", "--from-list", str(target_list)], stdout=output)

    assert result == 2
    assert "left untouched" in output.getvalue()
    assert "source_bytes_read=false source_path_mutated=false" in output.getvalue()
    assert source.exists()
    assert hashlib.sha256(source.read_bytes()).hexdigest() == before
    assert not Path(f"{source}.gz").exists()
    leftovers = list(trash.glob(".msa-compress-probe-*"))
    assert leftovers
    assert all(path.is_file() for path in leftovers)
    records = [
        json.loads(line)
        for line in (isolated_cli / "log" / "msa_compress.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert records[0]["result"] == "FAILED_TRASH_PREFLIGHT"
    assert records[0]["failure_stage"] == "probe-create"
    assert records[0]["source_bytes_read"] is False


def test_trash_directory_replacement_after_confirmation_stops_before_compression(
    isolated_cli: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _large_json(tmp_path / "inputs")
    before = hashlib.sha256(source.read_bytes()).hexdigest()
    target_list = _list_file(tmp_path, source)
    trash = tmp_path / "trash"
    trash.mkdir()
    replacement = tmp_path / "replacement-trash"
    replacement.mkdir()
    displaced = tmp_path / "displaced-trash"
    monkeypatch.setenv("MSA_COMPRESS_TRASH", str(trash))
    original_probe = msa_compress._probe_trash_writable  # pyright: ignore[reportPrivateUsage]
    calls = 0

    def replace_between_checks(root: Path, sources: tuple[Path, ...]) -> tuple[int, int]:
        nonlocal calls
        calls += 1
        if calls == 2:
            root.rename(displaced)
            replacement.rename(root)
        return original_probe(root, sources)

    def unexpected_compression(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("replacement Trash must stop before compression")

    monkeypatch.setattr(msa_compress, "_probe_trash_writable", replace_between_checks)
    monkeypatch.setattr(msa_compress, "_compress_one", unexpected_compression)
    output = io.StringIO()

    result = msa_compress.main(
        ["--execute", "--from-list", str(target_list)],
        stdin=FakeInput("y\n"),
        stdout=output,
    )

    assert result == 1
    assert calls == 2
    assert "FAILED_TRASH_PREFLIGHT" in output.getvalue()
    assert "Trash identity differs from initial preflight" in output.getvalue()
    assert source.exists()
    assert hashlib.sha256(source.read_bytes()).hexdigest() == before
    assert not Path(f"{source}.gz").exists()
    assert list(trash.iterdir()) == []
    records = [
        json.loads(line)
        for line in (isolated_cli / "log" / "msa_compress.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert records[0]["result"] == "FAILED_TRASH_PREFLIGHT"
    assert records[0]["source_bytes_read"] is False
    assert records[0]["source_path_mutated"] is False


def test_trash_permission_change_after_confirmation_stops_before_compression(
    isolated_cli: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _large_json(tmp_path / "inputs")
    before = hashlib.sha256(source.read_bytes()).hexdigest()
    target_list = _list_file(tmp_path, source)
    trash = tmp_path / "trash"
    trash.mkdir()
    monkeypatch.setenv("MSA_COMPRESS_TRASH", str(trash))
    original_open = os.open
    trash_opens = 0

    def deny_second_trash_open(
        path: str | os.PathLike[str],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        nonlocal trash_opens
        if Path(path) == trash:
            trash_opens += 1
            if trash_opens == 2:
                raise PermissionError(errno.EACCES, "synthetic permission change", str(trash))
        if dir_fd is not None:
            return original_open(path, flags, mode, dir_fd=dir_fd)
        return original_open(path, flags, mode)

    def unexpected_compression(
        _path: Path,
        *,
        trash_root: Path,
        trash_identity: tuple[int, int],
        log_path: Path,
    ) -> tuple[bool, str]:
        del trash_root, trash_identity, log_path
        raise AssertionError("permission change must stop before compression")

    monkeypatch.setattr(msa_compress.os, "open", deny_second_trash_open)
    monkeypatch.setattr(msa_compress, "_compress_one", unexpected_compression)
    output = io.StringIO()

    result = msa_compress.main(
        ["--execute", "--from-list", str(target_list)],
        stdin=FakeInput("y\n"),
        stdout=output,
    )

    assert result == 1
    assert trash_opens == 2
    assert "stage=trash-open errno=13" in output.getvalue()
    assert "source_bytes_read=false source_path_mutated=false" in output.getvalue()
    assert hashlib.sha256(source.read_bytes()).hexdigest() == before
    assert not Path(f"{source}.gz").exists()
    assert list(trash.iterdir()) == []


def test_first_post_confirmation_compression_failure_stops_remaining_items(
    isolated_cli: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = _large_json(tmp_path / "inputs", "first.json")
    second = _large_json(tmp_path / "inputs", "second.json")
    first_hash = hashlib.sha256(first.read_bytes()).hexdigest()
    second_hash = hashlib.sha256(second.read_bytes()).hexdigest()
    target_list = _list_file(tmp_path, first, second)
    trash = tmp_path / "trash"
    trash.mkdir()
    monkeypatch.setenv("MSA_COMPRESS_TRASH", str(trash))
    attempted: list[Path] = []

    def fail_first(
        path: Path,
        trash_root: Path,
        expected: os.stat_result,
        expected_trash_identity: tuple[int, int],
    ) -> Path:
        del expected, expected_trash_identity
        attempted.append(path)
        if path == second:
            raise AssertionError("second candidate must remain untouched")
        raise PermissionError(errno.EACCES, "synthetic destination refusal", str(trash_root))

    monkeypatch.setattr(msa_compress, "_move_to_trash", fail_first)
    output = io.StringIO()

    result = msa_compress.main(
        ["--execute", "--from-list", str(target_list)],
        stdin=FakeInput("y\n"),
        stdout=output,
    )

    assert result == 1
    assert attempted == [first]
    assert "STOPPED at first compression failure" in output.getvalue()
    assert "remaining_unprocessed=1" in output.getvalue()
    assert (
        "stage=trash-move errno=13 source_bytes_read=true source_path_mutated=false"
        in output.getvalue()
    )
    assert hashlib.sha256(first.read_bytes()).hexdigest() == first_hash
    assert hashlib.sha256(second.read_bytes()).hexdigest() == second_hash
    assert not Path(f"{first}.gz").exists()
    assert not Path(f"{second}.gz").exists()
    assert list(trash.iterdir()) == []
    records = [
        json.loads(line)
        for line in (isolated_cli / "log" / "msa_compress.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert records[0]["result"] == "FAILED"
    assert records[0]["failure_stage"] == "trash-move"
    assert records[0]["failure_errno"] == errno.EACCES
    assert records[0]["source_bytes_read"] is True
    assert records[0]["source_path_mutated"] is False


@pytest.mark.parametrize("confirmation", ["Y\n", " y \n", "y extra\n"])
def test_execute_with_any_non_y_input_cancels_without_writes(
    isolated_cli: Path, tmp_path: Path, confirmation: str
) -> None:
    source = _large_json(tmp_path / "inputs")
    target_list = _list_file(tmp_path, source)
    trash = tmp_path / "trash"
    trash.mkdir()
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
    assert list(trash.iterdir()) == []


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
    trash = tmp_path / "trash"
    trash.mkdir()
    monkeypatch.setenv("MSA_COMPRESS_TRASH", str(trash))

    result = msa_compress.main(
        ["--execute", "--from-list", str(target_list)],
        stdin=FakeInput("y\n"),
        stdout=io.StringIO(),
    )

    assert result == 1
    assert hashlib.sha256(source.read_bytes()).hexdigest() == before
    assert not Path(f"{source}.gz").exists()
    assert list(source.parent.glob(".*.msa-compress.tmp")) == []
    assert list(trash.iterdir()) == []
    records = [
        json.loads(line)
        for line in (isolated_cli / "log" / "msa_compress.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert records[0]["result"] == "FAILED"
    assert records[0]["original_sha256"] == before


def test_existing_gzip_is_skipped(isolated_cli: Path, tmp_path: Path) -> None:
    source = _large_json(tmp_path / "inputs")
    Path(f"{source}.gz").write_bytes(b"leave existing gzip unchanged")

    candidate = msa_compress.classify_path(
        msa_compress.InputPath(source, "001"),
        msa_compress.ProtectionSnapshot((), ()),
        trash_root=tmp_path / "trash",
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
        trash_root=tmp_path / "trash",
    )

    assert not candidate.eligible
    assert candidate.reason_code == "SYMLINK"


def test_file_inside_registered_worktree_is_skipped(isolated_cli: Path, tmp_path: Path) -> None:
    worktree = tmp_path / "linked-worktree"
    source = _large_json(worktree / "artifacts")
    snapshot = msa_compress.ProtectionSnapshot((worktree,), ())

    candidate = msa_compress.classify_path(
        msa_compress.InputPath(source, "001"), snapshot, trash_root=tmp_path / "trash"
    )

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
        trash_root=tmp_path / "trash",
    )

    assert candidate.eligible


def test_file_with_merge_pending_ancestor_is_skipped(isolated_cli: Path, tmp_path: Path) -> None:
    folder = tmp_path / ".task-data" / "run-1" / "nested"
    source = _large_json(folder)
    (tmp_path / ".task-data" / "run-1" / "MERGE_PENDING.json").write_text("{}", encoding="utf-8")

    candidate = msa_compress.classify_path(
        msa_compress.InputPath(source, "001"),
        msa_compress.ProtectionSnapshot((), ()),
        trash_root=tmp_path / "trash",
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
    trash.mkdir()
    collision_target = trash / "artifact.json.msa-compress-collision"
    collision_target.write_bytes(b"preserve existing Trash item")
    uuid_values = iter(["probe-a", "probe-link-a", "probe-b", "probe-link-b", "collision", "fresh"])
    monkeypatch.setattr(
        msa_compress.uuid,
        "uuid4",
        lambda: SimpleNamespace(hex=next(uuid_values)),
    )
    monkeypatch.setenv("MSA_COMPRESS_TRASH", str(trash))
    output = io.StringIO()

    result = msa_compress.main(
        ["--execute", "--from-list", str(target_list)],
        stdin=FakeInput("y\n"),
        stdout=output,
    )

    gzip_path = Path(f"{source}.gz")
    trashed_original = trash / "artifact.json.msa-compress-fresh"
    assert result == 0
    assert not source.exists()
    assert collision_target.read_bytes() == b"preserve existing Trash item"
    assert hashlib.sha256(trashed_original.read_bytes()).hexdigest() == expected_sha256
    with gzip.open(gzip_path, "rb") as decoded:
        assert decoded.read() == expected_bytes
    assert "EXECUTION_SUMMARY succeeded=1 failed=0" in output.getvalue()
    assert "清空垃圾桶後空間才會回來。" in output.getvalue()
    assert list(source.parent.glob(".*.msa-compress.tmp")) == []
    record = json.loads((isolated_cli / "log" / "msa_compress.jsonl").read_text(encoding="utf-8"))
    assert record["path"] == str(source)
    assert record["original_size_bytes"] == len(expected_bytes)
    assert record["original_sha256"] == expected_sha256
    assert record["gz_size_bytes"] == gzip_path.stat().st_size
    assert record["gz_sha256"] == hashlib.sha256(gzip_path.read_bytes()).hexdigest()
    assert record["result"] == "SUCCEEDED"
    assert int.from_bytes(gzip_path.read_bytes()[4:8], byteorder="little") == 0


def _reference_overlap(
    path: Path, protected_paths: tuple[msa_delete.ProtectedPath, ...]
) -> msa_delete.ProtectedPath | None:
    aliases = msa_compress._path_aliases(path)  # pyright: ignore[reportPrivateUsage]
    for protected in protected_paths:
        for item in msa_compress._path_aliases(protected.path):  # pyright: ignore[reportPrivateUsage]
            for candidate in aliases:
                above = candidate == item or candidate in item.parents
                below = item in candidate.parents
                if above or (below and not protected.container):
                    return protected
    return None


def test_protection_lookup_matches_pairwise_comparison(tmp_path: Path) -> None:
    real = tmp_path / "real"
    (real / "child").mkdir(parents=True)
    (tmp_path / "link").symlink_to(real, target_is_directory=True)
    names = ["real", "real/child", "real/child/a.json", "link/child", "box", "box/in", "box2"]
    protected = tuple(
        msa_delete.ProtectedPath(tmp_path / name, f"{name}-{container}", container=container)
        for name in names
        for container in (False, True)
    )
    candidates = [tmp_path, *(tmp_path / name for name in names)]
    candidates += [tmp_path / "link/child/a.json", tmp_path / "box/in/deep.json"]
    candidates += [tmp_path / "other.json", tmp_path / "box3/x.json"]
    for size in (1, 2, 3):
        for chosen in itertools.combinations(protected, size):
            msa_compress._protection_index.cache_clear()  # pyright: ignore[reportPrivateUsage]
            for candidate in candidates:
                found = msa_compress._overlaps_protection(  # pyright: ignore[reportPrivateUsage]
                    candidate, chosen
                )
                assert found == _reference_overlap(candidate, chosen)


@pytest.mark.parametrize(
    ("size_bytes", "eligible"), [(1024 * 1024 - 1, False), (1024 * 1024, True)]
)
def test_minimum_size_is_one_mebibyte(isolated_cli: Path, size_bytes: int, eligible: bool) -> None:
    source = isolated_cli / "small.json"
    with source.open("wb") as handle:
        handle.truncate(size_bytes)

    candidate = msa_compress.classify_path(
        msa_compress.InputPath(source, ""), msa_compress.ProtectionSnapshot((), ())
    )

    assert candidate.eligible is eligible
    assert candidate.reason_code == (None if eligible else "BELOW_MINIMUM_SIZE")
