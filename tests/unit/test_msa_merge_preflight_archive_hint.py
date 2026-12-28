# pyright: reportPrivateUsage=false
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from tools.msa_merge_preflight import _archived_source_restore_command


def test_missing_archived_source_reports_restore_command(tmp_path: Path) -> None:
    source = tmp_path / "stage.sqlite3"
    archive = Path(f"{source}.zst")
    metadata = Path(f"{source}.archived.json")
    marker = source.parent / "MERGE_PENDING.json"
    archive.write_bytes(b"verified compressed archive")
    command = f"python -B tools/msa_stage_archive.py restore --from-list {archive}"
    marker.write_text(json.dumps({"db_sha256": "a" * 64}), encoding="utf-8")
    metadata.write_text(
        json.dumps(
            {
                "original_path": str(source),
                "archive_path": str(archive),
                "original_sha256": "a" * 64,
                "archive_size": archive.stat().st_size,
                "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
                "restore_command": command,
            }
        ),
        encoding="utf-8",
    )

    assert _archived_source_restore_command(source) == command


def test_archive_hint_is_omitted_when_marker_hash_disagrees(tmp_path: Path) -> None:
    source = tmp_path / "stage.sqlite3"
    archive = Path(f"{source}.zst")
    metadata = Path(f"{source}.archived.json")
    archive.write_bytes(b"verified compressed archive")
    command = f"python -B tools/msa_stage_archive.py restore --from-list {archive}"
    metadata.write_text(
        json.dumps(
            {
                "original_path": str(source),
                "archive_path": str(archive),
                "original_sha256": "a" * 64,
                "archive_size": archive.stat().st_size,
                "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
                "restore_command": command,
            }
        ),
        encoding="utf-8",
    )
    (source.parent / "MERGE_PENDING.json").write_text(
        json.dumps({"db_sha256": "b" * 64}), encoding="utf-8"
    )

    assert _archived_source_restore_command(source) is None


def test_archive_hint_is_omitted_when_original_exists(tmp_path: Path) -> None:
    source = tmp_path / "stage.sqlite3"
    source.write_bytes(b"still here")

    assert _archived_source_restore_command(source) is None


def test_archive_hint_is_omitted_for_unpinned_archive(tmp_path: Path) -> None:
    source = tmp_path / "stage.sqlite3"
    archive = Path(f"{source}.zst")
    metadata = Path(f"{source}.archived.json")
    archive.write_bytes(b"not enough proof")
    metadata.write_text("{}\n", encoding="utf-8")

    assert _archived_source_restore_command(source) is None
