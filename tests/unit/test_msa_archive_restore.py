from __future__ import annotations

import csv
import hashlib
import io
import json
import tarfile
from pathlib import Path

import pytest
from tools import msa_archive_restore as restore


def _tar_bytes(
    entries: list[tuple[str, bytes | None, str]],
) -> bytes:
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for name, content, kind in entries:
            member = tarfile.TarInfo(name)
            if kind == "dir":
                member.type = tarfile.DIRTYPE
                member.size = 0
                archive.addfile(member)
            elif kind == "file":
                data = content or b""
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
            elif kind == "symlink":
                member.type = tarfile.SYMTYPE
                member.linkname = "outside"
                member.size = 0
                archive.addfile(member)
            elif kind == "fifo":
                member.type = tarfile.FIFOTYPE
                member.size = 0
                archive.addfile(member)
            elif kind == "big-pax":
                member.pax_headers = {
                    "comment": "x" * (restore.MAX_METADATA_BYTES + 32)
                }
                member.size = 0
                archive.addfile(member)
            else:
                raise AssertionError(kind)
    return output.getvalue()


def _write_indexes(
    root: Path,
    archive_name: str,
    archive_bytes: bytes,
    *,
    category: str = "UNIQUE",
    file_count: int | None = None,
    member_count: int | None = None,
    verify_status: str = "PASS",
    original_path: str = "old/task/data",
) -> tuple[Path, Path, restore.CatalogRecord, str]:
    root.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(archive_bytes).hexdigest()
    entries: list[tarfile.TarInfo] = []
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:") as archive:
        entries = archive.getmembers()
    actual_file_count = sum(member.isreg() for member in entries)
    catalog = root / "CATALOG.csv"
    with catalog.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=[
                "original_path",
                "category",
                "archive_filename",
                "sha256",
                "file_count",
                "tar_member_count",
                "verify_status",
            ],
        )
        writer.writeheader()
        writer.writerow(
            {
                "original_path": original_path,
                "category": category,
                "archive_filename": archive_name,
                "sha256": digest,
                "file_count": actual_file_count if file_count is None else file_count,
                "tar_member_count": len(entries) if member_count is None else member_count,
                "verify_status": verify_status,
            }
        )
    sums = root / "SHA256SUMS"
    sums.write_text(f"{digest}  {archive_name}\n", encoding="utf-8")
    record = restore.read_catalog(catalog, archive_name)
    sums_digest = restore.read_sha256sums(sums, archive_name)
    return catalog, sums, record, sums_digest


@pytest.fixture
def scratch_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    scratch = tmp_path / "project" / ".task-data" / "_scratch"
    scratch.mkdir(parents=True)
    monkeypatch.setattr(restore, "SCRATCH_ROOT", scratch)
    return scratch


@pytest.mark.parametrize("category", ["UNIQUE", "REGENERABLE"])
def test_restore_streams_and_preserves_file_bytes(
    tmp_path: Path, scratch_root: Path, category: str
) -> None:
    payload = b"\x00byte exact\xff\n" * 8192
    archive_bytes = _tar_bytes(
        [("folder", None, "dir"), ("folder/data.bin", payload, "file")]
    )
    _, _, record, sums_digest = _write_indexes(
        tmp_path / category, "batch.tar", archive_bytes, category=category
    )
    destination = scratch_root / f"restored-{category.lower()}"

    result = restore.verify_archive(
        io.BytesIO(archive_bytes), record, sums_digest, destination
    )

    assert result["status"] == "PASS"
    assert result["category"] == category
    assert result["file_count"] == 1
    assert result["tar_member_count"] == 2
    assert (destination / "folder" / "data.bin").read_bytes() == payload
    assert not (destination / restore.INCOMPLETE_MARKER).exists()


def test_default_mode_verifies_without_creating_destination(tmp_path: Path) -> None:
    archive_bytes = _tar_bytes([("item.txt", b"verified", "file")])
    _, _, record, sums_digest = _write_indexes(tmp_path, "same.tar", archive_bytes)
    result = restore.verify_archive(io.BytesIO(archive_bytes), record, sums_digest)
    assert result["status"] == "PASS"
    assert result["restore_destination"] is None


def test_cli_reads_local_indexes_and_archive_from_stdin(tmp_path: Path) -> None:
    archive_bytes = _tar_bytes([("item.txt", b"from stdin", "file")])
    catalog, sums, _, _ = _write_indexes(tmp_path, "archive.tar", archive_bytes)
    stdout = io.StringIO()

    exit_code = restore.main(
        [
            "--catalog",
            str(catalog),
            "--checksums",
            str(sums),
            "--archive-filename",
            "archive.tar",
        ],
        stdin=io.BytesIO(archive_bytes),
        stdout=stdout,
    )

    assert exit_code == 0
    assert json.loads(stdout.getvalue())["status"] == "PASS"


def test_pax_long_path_is_supported_with_bounded_metadata(
    tmp_path: Path, scratch_root: Path
) -> None:
    path = f"{'a' * 80}/{'b' * 80}/item.bin"
    payload = b"long path remains exact"
    archive_bytes = _tar_bytes([(path, payload, "file")])
    _, _, record, sums_digest = _write_indexes(tmp_path, "archive.tar", archive_bytes)
    destination = scratch_root / "pax-path"

    restore.verify_archive(io.BytesIO(archive_bytes), record, sums_digest, destination)

    assert (destination / path).read_bytes() == payload


def test_large_file_verification_uses_bounded_source_reads(tmp_path: Path) -> None:
    class ReadSizeGuard(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            requested = restore.CHUNK_SIZE if size is None else size
            assert 0 <= requested <= restore.CHUNK_SIZE
            return super().read(requested)

    archive_bytes = _tar_bytes([("large.bin", b"x" * (2 * restore.CHUNK_SIZE), "file")])
    _, _, record, sums_digest = _write_indexes(tmp_path, "archive.tar", archive_bytes)
    result = restore.verify_archive(ReadSizeGuard(archive_bytes), record, sums_digest)
    assert result["status"] == "PASS"


def test_oversized_pax_metadata_is_rejected(tmp_path: Path) -> None:
    archive_bytes = _tar_bytes([("item", None, "big-pax")])
    _, _, record, sums_digest = _write_indexes(tmp_path, "archive.tar", archive_bytes)
    with pytest.raises(restore.ArchiveRestoreError, match="PAX metadata exceeds"):
        restore.verify_archive(io.BytesIO(archive_bytes), record, sums_digest)


def test_same_archive_filename_is_scoped_to_each_catalog(tmp_path: Path) -> None:
    first = _tar_bytes([("first.txt", b"first", "file")])
    second = _tar_bytes([("second.txt", b"second", "file")])
    _, _, first_record, first_sum = _write_indexes(
        tmp_path / "batch-a", "archive.tar", first, original_path="old/a"
    )
    _, _, second_record, second_sum = _write_indexes(
        tmp_path / "batch-b", "archive.tar", second, category="REGENERABLE", original_path="old/b"
    )
    assert first_record.sha256 != second_record.sha256
    assert restore.verify_archive(io.BytesIO(first), first_record, first_sum)["status"] == "PASS"
    assert restore.verify_archive(io.BytesIO(second), second_record, second_sum)["status"] == "PASS"


def test_sha256_mismatch_fails_even_when_stream_is_valid(tmp_path: Path) -> None:
    archive_bytes = _tar_bytes([("item", b"original", "file")])
    _, _, record, sums_digest = _write_indexes(tmp_path, "archive.tar", archive_bytes)
    changed = _tar_bytes([("item", b"changed", "file")])
    with pytest.raises(restore.ArchiveRestoreError, match="SHA-256"):
        restore.verify_archive(io.BytesIO(changed), record, sums_digest)


@pytest.mark.parametrize(
    ("file_count", "member_count", "message"),
    [(0, 1, "file_count mismatch"), (1, 2, "tar_member_count mismatch")],
)
def test_catalog_count_mismatch_fails(
    tmp_path: Path, file_count: int, member_count: int, message: str
) -> None:
    archive_bytes = _tar_bytes([("item", b"body", "file")])
    _, _, record, sums_digest = _write_indexes(
        tmp_path, "archive.tar", archive_bytes, file_count=file_count, member_count=member_count
    )
    with pytest.raises(restore.ArchiveRestoreError, match=message):
        restore.verify_archive(io.BytesIO(archive_bytes), record, sums_digest)


def test_truncated_stream_fails_full_object_digest(tmp_path: Path) -> None:
    archive_bytes = _tar_bytes([("item", b"body" * 100, "file")])
    _, _, record, sums_digest = _write_indexes(tmp_path, "archive.tar", archive_bytes)
    with pytest.raises(restore.ArchiveRestoreError):
        restore.verify_archive(io.BytesIO(archive_bytes[:-256]), record, sums_digest)


@pytest.mark.parametrize(
    "unsafe_name", ["../escape", "/absolute", "safe/../../escape", "a//b", "./dot"]
)
def test_unsafe_member_path_is_rejected_and_marked(
    tmp_path: Path, scratch_root: Path, unsafe_name: str
) -> None:
    archive_bytes = _tar_bytes([(unsafe_name, b"bad", "file")])
    _, _, record, sums_digest = _write_indexes(tmp_path, "archive.tar", archive_bytes)
    destination = scratch_root / "attempt"
    with pytest.raises(restore.ArchiveRestoreError):
        restore.verify_archive(io.BytesIO(archive_bytes), record, sums_digest, destination)
    marker = json.loads((destination / restore.INCOMPLETE_MARKER).read_text())
    assert marker["status"] == "INCOMPLETE"
    assert not (scratch_root.parent / "escape").exists()


@pytest.mark.parametrize("kind", ["symlink", "fifo"])
def test_unsupported_member_types_are_rejected(
    tmp_path: Path, scratch_root: Path, kind: str
) -> None:
    archive_bytes = _tar_bytes([("item", None, kind)])
    _, _, record, sums_digest = _write_indexes(tmp_path, "archive.tar", archive_bytes)
    destination = scratch_root / f"unsupported-{kind}"
    with pytest.raises(restore.ArchiveRestoreError, match="unsupported tar member type"):
        restore.verify_archive(io.BytesIO(archive_bytes), record, sums_digest, destination)
    assert (destination / restore.INCOMPLETE_MARKER).exists()


def test_duplicate_tar_member_is_rejected(tmp_path: Path, scratch_root: Path) -> None:
    archive_bytes = _tar_bytes(
        [("item", b"first", "file"), ("item", b"second", "file")]
    )
    _, _, record, sums_digest = _write_indexes(tmp_path, "archive.tar", archive_bytes)
    destination = scratch_root / "duplicate"
    with pytest.raises(restore.ArchiveRestoreError, match="duplicate tar member"):
        restore.verify_archive(io.BytesIO(archive_bytes), record, sums_digest, destination)
    assert (destination / restore.INCOMPLETE_MARKER).exists()


def test_catalog_category_status_and_unique_identity_are_required(tmp_path: Path) -> None:
    archive_bytes = _tar_bytes([("item", b"body", "file")])
    for index, (category, verify_status, expected) in enumerate([
        ("CLONE_ONLY", "PASS", "only UNIQUE"),
        ("UNIQUE", "PENDING", "verify_status"),
    ]):
        case_root = tmp_path / f"case-{index}"
        catalog, _, _, _ = _write_indexes(
            case_root,
            "archive.tar",
            archive_bytes,
        )
        fields = ("old/task/data", category, "archive.tar")
        text = catalog.read_text(encoding="utf-8")
        text = text.replace(
            "old/task/data,UNIQUE,archive.tar",
            ",".join(fields),
            1,
        ).replace(
            "PASS\n",
            f"{verify_status}\n",
            1,
        )
        catalog.write_text(text, encoding="utf-8")
        with pytest.raises(restore.ArchiveRestoreError, match=expected):
            restore.read_catalog(catalog, "archive.tar")


def test_duplicate_catalog_archive_row_fails(tmp_path: Path) -> None:
    archive_bytes = _tar_bytes([("item", b"body", "file")])
    catalog, _, _, _ = _write_indexes(tmp_path, "archive.tar", archive_bytes)
    contents = catalog.read_text(encoding="utf-8")
    catalog.write_text(contents + contents.splitlines()[1] + "\n", encoding="utf-8")
    with pytest.raises(restore.ArchiveRestoreError, match="exactly one row"):
        restore.read_catalog(catalog, "archive.tar")


@pytest.mark.parametrize("relative", ["../escape", "folder/B649-copy", "LotteryNew"])
def test_restore_destination_must_be_new_safe_scratch_path(
    tmp_path: Path, scratch_root: Path, relative: str
) -> None:
    destination = Path(relative)
    if not destination.is_absolute():
        destination = scratch_root / destination
    with pytest.raises(restore.ArchiveRestoreError):
        restore.validate_destination(destination, scratch_root)


def test_relative_restore_destination_is_rejected(scratch_root: Path) -> None:
    with pytest.raises(restore.ArchiveRestoreError, match="absolute path"):
        restore.validate_destination(Path("relative"), scratch_root)


def test_outside_or_existing_destination_is_rejected(tmp_path: Path, scratch_root: Path) -> None:
    outside = tmp_path / "outside"
    with pytest.raises(restore.ArchiveRestoreError):
        restore.validate_destination(outside, scratch_root)
    existing = scratch_root / "existing"
    existing.mkdir()
    old = existing / "keep.txt"
    old.write_bytes(b"must remain")
    with pytest.raises(restore.ArchiveRestoreError, match="must be new"):
        restore.validate_destination(existing, scratch_root)
    assert old.read_bytes() == b"must remain"


def test_symlinked_destination_parent_is_rejected(tmp_path: Path, scratch_root: Path) -> None:
    real_parent = scratch_root / "real"
    real_parent.mkdir()
    linked_parent = scratch_root / "linked"
    linked_parent.symlink_to(real_parent, target_is_directory=True)
    with pytest.raises(restore.ArchiveRestoreError, match="real directory"):
        restore.validate_destination(linked_parent / "new", scratch_root)


def test_restore_never_overwrites_existing_file(tmp_path: Path, scratch_root: Path) -> None:
    archive_bytes = _tar_bytes([("item", b"archive", "file")])
    _, _, record, sums_digest = _write_indexes(tmp_path, "archive.tar", archive_bytes)
    destination = scratch_root / "restore"
    destination.mkdir()
    (destination / "item").write_bytes(b"keep")
    with pytest.raises(restore.ArchiveRestoreError, match="must be new"):
        restore.verify_archive(io.BytesIO(archive_bytes), record, sums_digest, destination)
    assert (destination / "item").read_bytes() == b"keep"
