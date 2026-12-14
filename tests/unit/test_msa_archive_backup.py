from __future__ import annotations

import fcntl
import gzip
import hashlib
import io
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest
from tools import msa_archive_backup as archive_tool


class TTYInput(io.StringIO):
    def isatty(self) -> bool:
        return True


class TTYOutput(io.StringIO):
    def isatty(self) -> bool:
        return True


def _fixture_dirs(tmp_path: Path) -> tuple[Path, Path, bytes]:
    backups = tmp_path / "data" / "databases" / "backups"
    backups.mkdir(parents=True)
    (backups / archive_tool.LOCK_NAME).touch()
    trash = tmp_path / "Trash"
    trash.mkdir()
    payload = (b"replay-backup-payload\x00" * 4096) + b"end"
    (backups / archive_tool.ARCHIVE_INDEX_NAME).write_text(
        json.dumps(
            {
                "index_version": 1,
                "updated_at": "2026-11-30T13:06:24+08:00",
                "scope": "test fixture",
                "lifecycle": {},
                "entries": [],
                "notes": [],
            }
        ),
        encoding="utf-8",
    )
    (backups / "sample.sqlite3").write_bytes(payload)
    return backups, trash, payload


def _execute(
    backups: Path,
    trash: Path,
    *,
    answer: str = "y",
    free_bytes: int | None = None,
) -> tuple[int, TTYOutput]:
    output = TTYOutput()
    return_code = archive_tool.execute_archive(
        Path("sample.sqlite3"),
        backups,
        trash,
        confirm=lambda _prompt: answer,
        output=output,
        available_bytes=(lambda _path: int(free_bytes)) if free_bytes is not None else None,
    )
    return return_code, output


def _file_state(root: Path) -> dict[str, tuple[int, bytes]]:
    return {
        path.name: (path.stat().st_size, path.read_bytes())
        for path in sorted(root.iterdir())
        if path.is_file()
    }


def _preview_fixture(tmp_path: Path, candidates: dict[str, int]) -> Path:
    backups = tmp_path / "data" / "databases" / "backups"
    backups.mkdir(parents=True)
    (backups / archive_tool.ARCHIVE_INDEX_NAME).write_text(
        json.dumps({"entries": []}), encoding="utf-8"
    )
    for name, logical_bytes in candidates.items():
        (backups / name).write_bytes(b"x" * logical_bytes)
    return backups


def _add_preview_ratio_sample(
    backups: Path, *, original_bytes: int, archive_bytes: int
) -> None:
    archive_name = "ratio-sample.sqlite3.gz"
    (backups / archive_name).write_bytes(b"g" * archive_bytes)
    index_path = backups / archive_tool.ARCHIVE_INDEX_NAME
    index = json.loads(index_path.read_text("utf-8"))
    index["entries"].append(
        {
            "original_path": "data/databases/backups/ratio-sample.sqlite3",
            "original_bytes": original_bytes,
            "archive_path": f"data/databases/backups/{archive_name}",
            "archive_bytes": archive_bytes,
        }
    )
    index_path.write_text(json.dumps(index), encoding="utf-8")


def test_y_archives_verifies_indexes_sidecar_and_moves_source_to_trash(
    tmp_path: Path,
) -> None:
    backups, trash, payload = _fixture_dirs(tmp_path)

    return_code, output = _execute(backups, trash)

    assert return_code == 0
    archive = backups / "sample.sqlite3.gz"
    sidecar = backups / "sample.sqlite3.original.sha256"
    with gzip.open(archive, "rb") as compressed:
        restored = compressed.read()
    original_sha256 = hashlib.sha256(payload).hexdigest()
    assert hashlib.sha256(restored).hexdigest() == original_sha256
    index = json.loads((backups / archive_tool.ARCHIVE_INDEX_NAME).read_text("utf-8"))
    entry = index["entries"][-1]
    metadata = json.loads(sidecar.read_text("utf-8"))
    assert entry["original_sha256"] == original_sha256
    assert entry["archive_sha256"] == hashlib.sha256(archive.read_bytes()).hexdigest()
    assert entry["original_bytes"] == len(payload)
    assert entry["archive_bytes"] == archive.stat().st_size
    assert entry["archived_at"]
    assert entry["source_removed_at"]
    assert entry["df_before"]
    assert entry["df_after"]
    assert metadata["original_sha256"] == original_sha256
    assert metadata["archive_sha256"] == entry["archive_sha256"]
    assert metadata["original_bytes"] == len(payload)
    assert metadata["archive_bytes"] == archive.stat().st_size
    assert metadata["archived_at"] == entry["archived_at"]
    assert metadata["source_removed_at"] == entry["source_removed_at"]
    assert not (backups / "sample.sqlite3").exists()
    assert next(iter(trash.iterdir())).read_bytes() == payload
    assert "Original moved to Trash:" in output.getvalue()
    assert "empty Trash to reclaim" in output.getvalue()


def test_non_y_input_leaves_all_files_unchanged(tmp_path: Path) -> None:
    backups, trash, _ = _fixture_dirs(tmp_path)
    before = _file_state(backups)

    return_code, output = _execute(backups, trash, answer="yes")

    assert return_code == 1
    assert _file_state(backups) == before
    assert list(trash.iterdir()) == []
    assert "no files were changed" in output.getvalue()


def test_noninteractive_execute_is_rejected_without_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backups, trash, _ = _fixture_dirs(tmp_path)
    before = _file_state(backups)
    monkeypatch.setattr(archive_tool, "BACKUP_DIR", backups)
    monkeypatch.setattr(sys, "stdin", io.StringIO("y\n"))
    monkeypatch.setattr(sys, "stdout", io.StringIO())

    return_code = archive_tool.main(["--execute", "sample.sqlite3"])

    assert return_code == 1
    assert _file_state(backups) == before
    assert list(trash.iterdir()) == []


def test_existing_gzip_destination_is_rejected_without_changes(tmp_path: Path) -> None:
    backups, trash, _ = _fixture_dirs(tmp_path)
    (backups / "sample.sqlite3.gz").write_bytes(b"existing archive")
    before = _file_state(backups)

    return_code, _ = _execute(backups, trash)

    assert return_code == 1
    assert _file_state(backups) == before
    assert list(trash.iterdir()) == []


def test_decompressed_sha_mismatch_rolls_back_new_gzip_and_keeps_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backups, trash, payload = _fixture_dirs(tmp_path)
    original = backups / "sample.sqlite3"
    original_bytes = original.read_bytes()
    index_path = backups / archive_tool.ARCHIVE_INDEX_NAME
    index_before = index_path.read_bytes()

    def wrong_decompressed_sha(_path: Path) -> str:
        return "0" * 64

    monkeypatch.setattr(
        archive_tool,
        "_sha256_gzip_contents",
        wrong_decompressed_sha,
    )

    return_code, _ = _execute(backups, trash)

    assert return_code == 1
    assert original.read_bytes() == original_bytes == payload
    assert index_path.read_bytes() == index_before
    assert not (backups / "sample.sqlite3.gz").exists()
    assert not (backups / "sample.sqlite3.original.sha256").exists()
    assert list(trash.iterdir()) == []


@pytest.mark.parametrize("source_kind", ["outside", "symlink"])
def test_outside_or_symlink_source_is_rejected(tmp_path: Path, source_kind: str) -> None:
    backups, trash, _ = _fixture_dirs(tmp_path)
    outside = tmp_path / "outside.sqlite3"
    outside.write_bytes(b"outside")
    source = outside
    if source_kind == "symlink":
        source = backups / "linked.sqlite3"
        source.symlink_to(outside)
    before = _file_state(backups)

    return_code = archive_tool.execute_archive(
        source,
        backups,
        trash,
        confirm=lambda _prompt: "y",
        output=TTYOutput(),
    )

    assert return_code == 1
    assert _file_state(backups) == before
    assert outside.read_bytes() == b"outside"
    assert list(trash.iterdir()) == []


def test_insufficient_space_is_rejected_without_changes(tmp_path: Path) -> None:
    backups, trash, _ = _fixture_dirs(tmp_path)
    before = _file_state(backups)
    source_size = (backups / "sample.sqlite3").stat().st_size

    return_code, output = _execute(
        backups,
        trash,
        free_bytes=source_size // 2 - 1,
    )

    assert return_code == 1
    assert _file_state(backups) == before
    assert list(trash.iterdir()) == []
    assert "insufficient free space" in output.getvalue()


def test_preview_distinguishes_logical_savings_from_shared_private_space(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backups = _preview_fixture(tmp_path, {"source.sqlite3": 1000})
    _add_preview_ratio_sample(backups, original_bytes=1000, archive_bytes=162)

    def all_shared(_path: Path) -> int:
        return 0

    monkeypatch.setattr(archive_tool, "private_size_for_path", all_shared)
    before = _file_state(backups)

    return_code = archive_tool.preview(backups)

    output = capsys.readouterr().out
    legacy_logical_release_claim = 1000 - int(1000 * 0.162)
    assert legacy_logical_release_claim == 838
    assert return_code == 0
    assert "Estimated logical savings for eligible candidates:" in output
    assert "838 bytes" in output
    assert "Estimated new .gz output: approximately 162.00 B (162 bytes)." in output
    assert "0.00 B (0 bytes) across 1 known file(s)" in output
    assert "Current candidate APFS private bytes minus estimated new .gz bytes:" in output
    assert "-162 bytes" in output
    assert "Estimated space released" not in output
    assert "APFS shared-block release timing cannot be predicted" in output
    assert _file_state(backups) == before
    assert not (backups / "source.sqlite3.gz").exists()


@pytest.mark.parametrize(
    ("private_sizes", "expected_private", "expected_net"),
    [
        ({"first.sqlite3": 0, "second.sqlite3": 25}, 25, -35),
        ({"first.sqlite3": 100, "second.sqlite3": 200}, 300, 240),
    ],
    ids=["partially-shared", "fully-private"],
)
def test_preview_sums_injected_private_sizes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    private_sizes: dict[str, int],
    expected_private: int,
    expected_net: int,
) -> None:
    backups = _preview_fixture(
        tmp_path, {"first.sqlite3": 100, "second.sqlite3": 200}
    )
    _add_preview_ratio_sample(backups, original_bytes=1000, archive_bytes=200)
    def injected_private_size(path: Path) -> int:
        return private_sizes[path.name]

    monkeypatch.setattr(archive_tool, "private_size_for_path", injected_private_size)
    before = _file_state(backups)

    return_code = archive_tool.preview(backups)

    output = capsys.readouterr().out
    assert return_code == 0
    assert f"({expected_private} bytes) across 2 known file(s)" in output
    assert "2 known, 0 unknown of 2 eligible candidate(s)" in output
    assert "Estimated new .gz output: approximately 60.00 B (60 bytes)." in output
    assert f"({expected_net} bytes)" in output
    assert _file_state(backups) == before
    assert not (backups / "first.sqlite3.gz").exists()
    assert not (backups / "second.sqlite3.gz").exists()


@pytest.mark.parametrize(
    ("failure", "failure_name"),
    [
        (OSError("private size is not supported"), "OSError"),
        (PermissionError("private size is not readable"), "PermissionError"),
    ],
    ids=["unsupported-apfs", "permission-error"],
)
def test_preview_keeps_private_size_failures_unknown(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    failure: OSError,
    failure_name: str,
) -> None:
    backups = _preview_fixture(
        tmp_path, {"shared.sqlite3": 100, "unreadable.sqlite3": 200}
    )
    _add_preview_ratio_sample(backups, original_bytes=1000, archive_bytes=200)

    def injected_private_size(path: Path) -> int:
        if path.name == "unreadable.sqlite3":
            raise failure
        return 0

    monkeypatch.setattr(archive_tool, "private_size_for_path", injected_private_size)
    before = _file_state(backups)

    return_code = archive_tool.preview(backups)

    output = capsys.readouterr().out
    assert return_code == 0
    assert "0.00 B (0 bytes) across 1 known file(s)" in output
    assert "1 known, 1 unknown of 2 eligible candidate(s)" in output
    assert (
        "failures were left unknown, not treated as zero or replaced with logical bytes"
        in output
    )
    assert f"{failure_name}: 1" in output
    assert "Current candidate APFS private bytes minus estimated new .gz bytes:" not in output
    assert _file_state(backups) == before
    assert not (backups / "shared.sqlite3.gz").exists()
    assert not (backups / "unreadable.sqlite3.gz").exists()


def test_preview_reports_gzip_estimates_unavailable_without_ratio_samples(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backups = _preview_fixture(tmp_path, {"shared.sqlite3": 300})

    def all_shared(_path: Path) -> int:
        return 0

    monkeypatch.setattr(archive_tool, "private_size_for_path", all_shared)
    before = _file_state(backups)

    return_code = archive_tool.preview(backups)

    output = capsys.readouterr().out
    assert return_code == 0
    assert "0.00 B (0 bytes) across 1 known file(s)" in output
    assert "no existing gzip/original size ratio is available" in output
    assert "Estimated new .gz output and pre-write free-space requirement are unavailable" in output
    assert "Current candidate APFS private bytes minus estimated new .gz bytes:" not in output
    assert _file_state(backups) == before
    assert not (backups / "shared.sqlite3.gz").exists()


def test_preview_excludes_candidates_with_existing_gzip_from_private_totals(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backups = _preview_fixture(
        tmp_path, {"archived.sqlite3": 1000, "new.sqlite3": 100}
    )
    (backups / "archived.sqlite3.gz").write_bytes(b"g" * 200)
    queried: list[str] = []

    def injected_private_size(path: Path) -> int:
        queried.append(path.name)
        return 0

    monkeypatch.setattr(archive_tool, "private_size_for_path", injected_private_size)
    before = _file_state(backups)

    return_code = archive_tool.preview(backups)

    output = capsys.readouterr().out
    assert return_code == 0
    assert queried == ["new.sqlite3"]
    assert "1 known, 0 unknown of 1 eligible candidate(s)" in output
    assert "Estimated new .gz output: approximately 20.00 B (20 bytes)." in output
    assert "archived.sqlite3 |" in output
    assert _file_state(backups) == before
    assert not (backups / "new.sqlite3.gz").exists()


def _relative_path(name: str) -> str:
    return f"data/databases/backups/{name}"


def _missing_record(backups: Path, name: str = "missing.sqlite3") -> dict[str, object]:
    archive = backups / f"{name}.gz"
    archive.write_bytes(b"gzip fixture bytes")
    record: dict[str, object] = {
        "format_version": 1,
        "original_path": _relative_path(name),
        "archive_path": _relative_path(archive.name),
        "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        "original_bytes": 42,
    }
    (backups / f"{name}.original.sha256").write_text(json.dumps(record), encoding="utf-8")
    return record


def test_lock_contention_changes_nothing(tmp_path: Path) -> None:
    backups, trash, _ = _fixture_dirs(tmp_path)
    before = _file_state(backups)
    with (backups / archive_tool.LOCK_NAME).open("r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        code, output = _execute(backups, trash)
        assert code == 1
        assert "另一個封存正在執行" in output.getvalue()
        assert _file_state(backups) == before
        assert list(trash.iterdir()) == []


def test_index_updates_retain_other_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backups, trash, _ = _fixture_dirs(tmp_path)
    index_path = backups / archive_tool.ARCHIVE_INDEX_NAME
    other = {"original_path": _relative_path("other.sqlite3")}
    write_name = "_atomic_write"
    write = cast(Callable[[Path, bytes], None], getattr(archive_tool, write_name))
    added = False

    def concurrent_write(path: Path, payload: bytes) -> None:
        nonlocal added
        if path.name == "sample.sqlite3.original.sha256" and not added:
            index = json.loads(index_path.read_text("utf-8"))
            index["entries"].append(other)
            index_path.write_text(json.dumps(index), encoding="utf-8")
            added = True
        write(path, payload)

    monkeypatch.setattr(archive_tool, "_atomic_write", concurrent_write)
    code, _ = _execute(backups, trash)
    assert code == 0
    paths = {
        entry["original_path"] for entry in json.loads(index_path.read_text("utf-8"))["entries"]
    }
    assert paths == {other["original_path"], _relative_path("sample.sqlite3")}


def test_rollback_preserves_other_archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backups, trash, _ = _fixture_dirs(tmp_path)
    index_path = backups / archive_tool.ARCHIVE_INDEX_NAME
    other = {"original_path": _relative_path("other.sqlite3")}
    write_name = "_atomic_write"
    write = cast(Callable[[Path, bytes], None], getattr(archive_tool, write_name))

    def fail_after_other_write(path: Path, payload: bytes) -> None:
        if path.name == "sample.sqlite3.original.sha256":
            index = json.loads(index_path.read_text("utf-8"))
            index["entries"].append(other)
            index_path.write_text(json.dumps(index), encoding="utf-8")
            raise OSError("simulated failure")
        write(path, payload)

    monkeypatch.setattr(archive_tool, "_atomic_write", fail_after_other_write)
    code, _ = _execute(backups, trash)
    assert code == 1
    assert json.loads(index_path.read_text("utf-8"))["entries"] == [other]
    assert (backups / "sample.sqlite3").exists()


def test_repair_preview_read_only(tmp_path: Path) -> None:
    backups, _, _ = _fixture_dirs(tmp_path)
    record = _missing_record(backups)
    before = _file_state(backups)
    output = TTYOutput()
    assert (
        archive_tool.repair_index(backups, execute=False, confirm=lambda _: "y", output=output) == 0
    )
    assert _file_state(backups) == before
    assert f"SHA-256 matches: {record['archive_sha256']}" in output.getvalue()
    assert "Repairable entries: 1" in output.getvalue()


@pytest.mark.parametrize("answer, expected", [("y", 0), ("yes", 1), ("Y", 1)])
def test_repair_confirmation(tmp_path: Path, answer: str, expected: int) -> None:
    backups, _, _ = _fixture_dirs(tmp_path)
    record = _missing_record(backups)
    index_path = backups / archive_tool.ARCHIVE_INDEX_NAME
    original = index_path.read_bytes()
    output = TTYOutput()
    code = archive_tool.repair_index(backups, execute=True, confirm=lambda _: answer, output=output)
    assert code == expected
    backups_of_index = list(backups.glob("ARCHIVE_INDEX.json.backup-*"))
    if answer == "y":
        assert json.loads(index_path.read_text("utf-8"))["entries"] == [record]
        assert len(backups_of_index) == 1
        assert backups_of_index[0].read_bytes() == original
    else:
        assert index_path.read_bytes() == original
        assert not backups_of_index


def test_repair_noninteractive_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backups, _, _ = _fixture_dirs(tmp_path)
    _missing_record(backups)
    before = _file_state(backups)
    monkeypatch.setattr(archive_tool, "BACKUP_DIR", backups)
    monkeypatch.setattr(sys, "stdin", io.StringIO("y\n"))
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    assert archive_tool.main(["--repair-index", "--execute"]) == 1
    assert _file_state(backups) == before


def test_repair_wrong_hash_is_skipped(tmp_path: Path) -> None:
    backups, _, _ = _fixture_dirs(tmp_path)
    _missing_record(backups)
    (backups / "missing.sqlite3.gz").write_bytes(b"changed")
    before = _file_state(backups)
    output = TTYOutput()
    assert (
        archive_tool.repair_index(backups, execute=True, confirm=lambda _: "y", output=output) == 0
    )
    assert _file_state(backups) == before
    assert "SHA-256 mismatch" in output.getvalue()
    assert "Repairable entries: 0" in output.getvalue()


def test_repair_uses_same_lock(tmp_path: Path) -> None:
    backups, _, _ = _fixture_dirs(tmp_path)
    _missing_record(backups)
    before = _file_state(backups)
    output = TTYOutput()
    with (backups / archive_tool.LOCK_NAME).open("r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert (
            archive_tool.repair_index(backups, execute=True, confirm=lambda _: "y", output=output)
            == 1
        )
    assert "另一個封存正在執行" in output.getvalue()
    assert _file_state(backups) == before


def test_repair_cli_interactive_y(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backups, _, _ = _fixture_dirs(tmp_path)
    record = _missing_record(backups)
    monkeypatch.setattr(archive_tool, "BACKUP_DIR", backups)
    monkeypatch.setattr(sys, "stdin", TTYInput("y\n"))
    monkeypatch.setattr(sys, "stdout", TTYOutput())
    assert archive_tool.main(["--repair-index", "--execute"]) == 0
    index = json.loads((backups / archive_tool.ARCHIVE_INDEX_NAME).read_text("utf-8"))
    assert index["entries"] == [record]
