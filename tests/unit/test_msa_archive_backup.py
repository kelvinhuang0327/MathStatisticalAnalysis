from __future__ import annotations

import gzip
import hashlib
import io
import json
import sys
from pathlib import Path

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
def test_outside_or_symlink_source_is_rejected(
    tmp_path: Path, source_kind: str
) -> None:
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


def test_preview_lists_only_first_level_and_estimates_using_index_ratio(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    backups, _trash, _payload = _fixture_dirs(tmp_path)
    index_path = backups / archive_tool.ARCHIVE_INDEX_NAME
    index = json.loads(index_path.read_text("utf-8"))
    index["entries"].append(
        {
            "original_path": "data/databases/backups/older.sqlite3",
            "original_bytes": 1000,
            "archive_path": "data/databases/backups/older.sqlite3.gz",
            "archive_bytes": 200,
        }
    )
    index_path.write_text(json.dumps(index), encoding="utf-8")
    (backups / "older.sqlite3.gz").write_bytes(b"existing gzip")
    (backups / "_quarantine_old").mkdir()
    (backups / "_quarantine_old" / "hidden.sqlite3").write_bytes(b"hidden")

    return_code = archive_tool.preview(backups)

    output = capsys.readouterr().out
    assert return_code == 0
    assert "sample.sqlite3 |" in output
    assert "hidden.sqlite3" not in output
    assert "Estimated space released" in output
    assert "estimated gzip/original ratio 20.0%" in output
