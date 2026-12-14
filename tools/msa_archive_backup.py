#!/usr/bin/env python3
"""Preview or archive one formal replay-backfill SQLite backup as gzip."""

from __future__ import annotations

import argparse
import fcntl
import gzip
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from datetime import datetime
from importlib import import_module
from pathlib import Path
from statistics import median
from typing import IO, Any, cast

if __package__:
    from tools.msa_space_snapshot import private_size_for_path
else:
    private_size_for_path = cast(
        Callable[[str | os.PathLike[str]], int],
        import_module("msa_space_snapshot").private_size_for_path,
    )

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKUP_DIR = PROJECT_ROOT / "data" / "databases" / "backups"
ARCHIVE_INDEX_NAME = "ARCHIVE_INDEX.json"
LOCK_NAME = ".archive-index.lock"
CHUNK_SIZE = 1024 * 1024


class ArchiveError(Exception):
    """A preflight, verification, or archive operation failed."""


def _timestamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _human_bytes(value: int) -> str:
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    amount = float(value)
    for unit in units:
        if amount < 1024 or unit == units[-1]:
            return f"{amount:.2f} {unit}"
        amount /= 1024
    return f"{value} B"


def _sha256_stream(stream: IO[bytes]) -> str:
    digest = hashlib.sha256()
    for block in iter(lambda: stream.read(CHUNK_SIZE), b""):
        digest.update(block)
    return digest.hexdigest()


def _sha256_file(path: Path) -> str:
    with path.open("rb") as source:
        return _sha256_stream(source)


def _sha256_gzip_contents(path: Path) -> str:
    process = subprocess.Popen(
        ["gzip", "-dc", str(path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    if process.stdout is None:
        process.kill()
        raise ArchiveError("could not open gzip decompression stream")
    try:
        digest = _sha256_stream(process.stdout)
        return_code = process.wait()
    except BaseException:
        process.kill()
        process.wait()
        raise
    if return_code != 0:
        raise ArchiveError(f"gzip -dc exited with status {return_code}")
    return digest


def _gzip_test(path: Path) -> None:
    result = subprocess.run(
        ["gzip", "-t", str(path)],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    if result.returncode != 0:
        details = result.stderr.strip() or f"exit status {result.returncode}"
        raise ArchiveError(f"gzip -t failed: {details}")


def _compress(source: Path, archive: Path) -> None:
    archive_created = False
    try:
        with source.open("rb") as original, archive.open("xb") as output:
            archive_created = True
            source_stat = os.fstat(original.fileno())
            with gzip.GzipFile(
                filename=source.name,
                mode="wb",
                fileobj=output,
                mtime=0,
            ) as compressed:
                shutil.copyfileobj(original, compressed, length=CHUNK_SIZE)
            output.flush()
            os.fsync(output.fileno())
            after_stat = os.fstat(original.fileno())
    except BaseException:
        if archive_created:
            archive.unlink(missing_ok=True)
        raise
    if _stat_identity(source_stat) != _stat_identity(after_stat):
        archive.unlink(missing_ok=True)
        raise ArchiveError("source file changed while it was being compressed")


def _stat_identity(value: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        value.st_dev,
        value.st_ino,
        value.st_size,
        value.st_mtime_ns,
        value.st_mode,
    )


def _df_snapshot(path: Path) -> str:
    result = subprocess.run(
        ["df", "-Pk", str(path)],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _load_index(index_path: Path) -> tuple[dict[str, Any], bytes]:
    if index_path.is_symlink() or not index_path.is_file():
        raise ArchiveError(f"archive index is missing or not a regular file: {index_path}")
    original = index_path.read_bytes()
    try:
        index: Any = json.loads(original)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ArchiveError(f"invalid archive index JSON: {exc}") from exc
    if not isinstance(index, dict):
        raise ArchiveError("archive index must be an object with an entries list")
    typed_index = cast(dict[str, Any], index)
    if not isinstance(typed_index.get("entries"), list):
        raise ArchiveError("archive index must be an object with an entries list")
    return typed_index, original


@contextmanager
def _archive_lock(backup_dir: Path) -> Generator[None]:
    # Never unlink the lock: another process may already have its inode open.
    fd = os.open(backup_dir / LOCK_NAME, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ArchiveError("另一個封存正在執行") from exc
        yield
    finally:
        os.close(fd)


def _update_entry(index_path: Path, original_path: str, entry: dict[str, Any] | None) -> None:
    index, _ = _load_index(index_path)
    entries = cast(list[Any], index["entries"])
    entries[:] = [
        item
        for item in entries
        if not isinstance(item, dict)
        or cast(dict[str, Any], item).get("original_path") != original_path
    ]
    if entry is not None:
        entries.append(entry)
    index["updated_at"] = _timestamp()
    _atomic_write(index_path, _json_bytes(index))


def _atomic_write(path: Path, payload: bytes) -> None:
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
        if path.exists():
            os.chmod(temporary, stat.S_IMODE(path.stat().st_mode))
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _json_bytes(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _relative_path(name: str) -> str:
    return f"data/databases/backups/{name}"


def _trash_destination(source: Path, trash_dir: Path) -> Path:
    if trash_dir.is_symlink() or not trash_dir.is_dir():
        raise ArchiveError(f"existing user Trash directory is required: {trash_dir}")
    if source.stat().st_dev != trash_dir.stat().st_dev:
        raise ArchiveError("backup directory and user Trash are on different filesystems")
    destination = trash_dir / source.name
    if destination.exists() or destination.is_symlink():
        stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
        destination = trash_dir / f"{source.name}.archived-{stamp}"
        counter = 1
        while destination.exists() or destination.is_symlink():
            destination = trash_dir / f"{source.name}.archived-{stamp}-{counter}"
            counter += 1
    return destination


def _resolve_source(value: str, backup_dir: Path) -> Path:
    root = backup_dir.resolve(strict=True)
    provided = Path(value).expanduser()
    candidate = provided if provided.is_absolute() else root / provided
    if candidate.is_symlink():
        raise ArchiveError("symbolic-link source files are not allowed")
    if candidate.parent.resolve(strict=True) != root:
        raise ArchiveError("source must be a first-level file in data/databases/backups")
    if candidate.suffix != ".sqlite3" or not candidate.is_file():
        raise ArchiveError("source must be an existing regular .sqlite3 file")
    if candidate.name.startswith("_quarantine_"):
        raise ArchiveError("quarantine files are not eligible for archival")
    return candidate


def _indexed_original(index: dict[str, Any], original_path: str) -> bool:
    entries = cast(list[Any], index["entries"])
    for entry in entries:
        if isinstance(entry, dict):
            record = cast(dict[str, Any], entry)
            if record.get("original_path") == original_path:
                return True
    return False


def _existing_ratio_samples(backup_dir: Path, index: dict[str, Any]) -> list[float]:
    ratios: list[float] = []
    entries = cast(list[Any], index["entries"])
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        record = cast(dict[str, Any], entry)
        original_bytes = record.get("original_bytes")
        archive_bytes = record.get("archive_bytes")
        archive_name = Path(str(record.get("archive_path", ""))).name
        archive_path = backup_dir / archive_name
        if (
            isinstance(original_bytes, int)
            and isinstance(archive_bytes, int)
            and original_bytes > 0
            and archive_bytes >= 0
            and archive_path.is_file()
            and not archive_path.is_symlink()
        ):
            ratios.append(archive_bytes / original_bytes)

    for original in backup_dir.iterdir():
        if original.suffix != ".sqlite3" or not original.is_file() or original.is_symlink():
            continue
        archive = original.with_name(original.name + ".gz")
        if archive.is_file() and not archive.is_symlink() and original.stat().st_size > 0:
            ratios.append(archive.stat().st_size / original.stat().st_size)
    return ratios


def preview(backup_dir: Path) -> int:
    if not backup_dir.is_dir():
        print(f"ERROR: backup directory does not exist: {backup_dir}", file=sys.stderr)
        return 1
    index_path = backup_dir / ARCHIVE_INDEX_NAME
    try:
        index, _ = _load_index(index_path)
        candidates = sorted(
            (
                item
                for item in backup_dir.iterdir()
                if item.name.endswith(".sqlite3")
                and not item.name.startswith("_quarantine_")
                and (item.is_file() or item.is_symlink())
            ),
            key=lambda item: item.name,
        )
        print(f"Backup directory: {backup_dir}")
        print("Uncompressed first-level .sqlite3 files:")
        if not candidates:
            print("  (none)")
        for item in candidates:
            metadata = item.lstat()
            modified = (
                datetime.fromtimestamp(metadata.st_mtime).astimezone().isoformat(timespec="seconds")
            )
            archive_exists = (backup_dir / f"{item.name}.gz").exists()
            sidecar_exists = (backup_dir / f"{item.name}.original.sha256").exists()
            recorded = _indexed_original(index, _relative_path(item.name))
            kind = "SYMLINK" if stat.S_ISLNK(metadata.st_mode) else "file"
            print(
                f"  {item.name} | {_human_bytes(metadata.st_size)} ({metadata.st_size} bytes)"
                f" | modified {modified} | {kind}"
                f" | .gz exists: {'yes' if archive_exists else 'no'}"
                f" | .original.sha256 exists: {'yes' if sidecar_exists else 'no'}"
                f" | ARCHIVE_INDEX record: {'yes' if recorded else 'no'}"
            )

        free_bytes = shutil.disk_usage(backup_dir).free
        print(f"Current available space: {_human_bytes(free_bytes)} ({free_bytes} bytes)")
        ratios = _existing_ratio_samples(backup_dir, index)
        eligible_candidates = [
            item
            for item in candidates
            if not item.is_symlink()
            and not (backup_dir / f"{item.name}.gz").exists()
            and not (backup_dir / f"{item.name}.original.sha256").exists()
            and not _indexed_original(index, _relative_path(item.name))
        ]
        eligible_sizes = [item.stat().st_size for item in eligible_candidates]
        private_bytes = 0
        known_private_count = 0
        unknown_private_count = 0
        private_size_failures: dict[str, int] = {}
        for item in eligible_candidates:
            try:
                current_private_bytes = private_size_for_path(item)
            except (OSError, ValueError) as exc:
                unknown_private_count += 1
                failure_name = type(exc).__name__
                private_size_failures[failure_name] = (
                    private_size_failures.get(failure_name, 0) + 1
                )
                continue
            private_bytes += current_private_bytes
            known_private_count += 1

        if not eligible_candidates:
            print("Eligible unarchived candidates: 0")
            print("Current candidate APFS private amount: not applicable (no eligible candidates).")
        elif known_private_count:
            print(
                "Current candidate APFS private subtotal: "
                f"{_human_bytes(private_bytes)} ({private_bytes} bytes) across "
                f"{known_private_count} known file(s)."
            )
        else:
            print("Current candidate APFS private amount: unavailable (no known file sizes).")
        print(
            "APFS private sizes: "
            f"{known_private_count} known, {unknown_private_count} unknown of "
            f"{len(eligible_candidates)} eligible candidate(s)."
        )
        if private_size_failures:
            failure_summary = ", ".join(
                f"{name}: {count}" for name, count in sorted(private_size_failures.items())
            )
            print(
                "APFS private-size query failures were left unknown, not treated as zero or "
                f"replaced with logical bytes ({failure_summary})."
            )

        if ratios:
            ratio = median(ratios)
            estimated_gzip_bytes = sum(int(size * ratio) for size in eligible_sizes)
            logical_savings = sum(
                max(0, size - int(size * ratio)) for size in eligible_sizes
            )
            print(
                "Estimated logical savings for eligible candidates: "
                f"approximately {_human_bytes(logical_savings)} ({logical_savings} bytes); "
                f"estimated gzip/original ratio {ratio:.1%}."
            )
            print(
                "Estimated new .gz output: "
                f"approximately {_human_bytes(estimated_gzip_bytes)} "
                f"({estimated_gzip_bytes} bytes)."
            )
            print(
                "Estimated free space needed before moving originals to Trash: "
                f"approximately {_human_bytes(estimated_gzip_bytes)} "
                f"({estimated_gzip_bytes} bytes) for new .gz files; sidecars and the index "
                "need additional space."
            )
            if unknown_private_count == 0:
                net_private_estimate = private_bytes - estimated_gzip_bytes
                print(
                    "Current candidate APFS private bytes minus estimated new .gz bytes: "
                    f"{_human_bytes(net_private_estimate)} ({net_private_estimate} bytes)."
                )
        else:
            print(
                "Estimated logical savings: unavailable; "
                "no existing gzip/original size ratio is available."
            )
            print(
                "Estimated new .gz output and pre-write free-space requirement are "
                "unavailable; no existing gzip/original size ratio is available."
            )
        print(
            "APFS shared-block release timing cannot be predicted; use df to check actual "
            "available-space changes."
        )
        return 0
    except (OSError, ArchiveError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


def _metadata(
    *,
    source: Path,
    archive: Path,
    sidecar: Path,
    original_bytes: int,
    archive_bytes: int,
    original_sha256: str,
    archive_sha256: str,
    archived_at: str,
    source_removed_at: str | None,
    trash_path: Path,
    df_before: str,
    df_after: str | None,
) -> dict[str, Any]:
    source_path = _relative_path(source.name)
    archive_path = _relative_path(archive.name)
    restore_command = f"gzip -dc {archive_path} > <new-destination.sqlite3>"
    return {
        "format_version": 1,
        "original_path": source_path,
        "original_bytes": original_bytes,
        "original_sha256": original_sha256,
        "original_sha256_record": _relative_path(sidecar.name),
        "archive_path": archive_path,
        "archive_bytes": archive_bytes,
        "archive_sha256": archive_sha256,
        "archived_at": archived_at,
        "source_removed_at": source_removed_at,
        "trash_path": str(trash_path),
        "df_before": df_before,
        "df_after": df_after,
        "restore_command": restore_command,
    }


def _execute_archive_locked(
    source: Path,
    backup_dir: Path,
    trash_dir: Path,
    *,
    confirm: Callable[[str], str],
    output: IO[str],
    available_bytes: Callable[[Path], int] | None = None,
) -> int:
    """Archive one backup; injected streams and space probe keep tests isolated."""
    try:
        source = _resolve_source(str(source), backup_dir)
        archive = source.with_name(source.name + ".gz")
        sidecar = source.with_name(source.name + ".original.sha256")
        index_path = backup_dir / ARCHIVE_INDEX_NAME
        index, _ = _load_index(index_path)
        original_relative_path = _relative_path(source.name)
        if archive.exists() or archive.is_symlink():
            raise ArchiveError(f"refusing to overwrite existing archive: {archive}")
        if sidecar.exists() or sidecar.is_symlink():
            raise ArchiveError(f"refusing to overwrite existing sidecar: {sidecar}")
        if _indexed_original(index, original_relative_path):
            raise ArchiveError("ARCHIVE_INDEX.json already contains this original backup")

        print("Confirm all three archival conditions:", file=output)
        print("1. The formal import completed and API readback passed.", file=output)
        print("2. This backup is not the recovery source for an incomplete batch.", file=output)
        print("3. No in-progress task references this backup.", file=output)
        if confirm("Type exactly y to confirm all three conditions: ") != "y":
            print("Cancelled; no files were changed.", file=output)
            return 1

        archive_created = False
        sidecar_created = False
        index_updated = False
        source_moved = False
        trash_path: Path | None = None
        try:
            df_before = _df_snapshot(backup_dir)
            print(f"df before:\n{df_before}", file=output)
            size = source.stat().st_size
            free_bytes = (
                available_bytes(backup_dir)
                if available_bytes is not None
                else shutil.disk_usage(backup_dir).free
            )
            required_bytes = size // 2
            if free_bytes < required_bytes:
                raise ArchiveError(
                    f"insufficient free space: {_human_bytes(free_bytes)} available; "
                    f"at least half the source size ({_human_bytes(required_bytes)}) is required"
                )

            source_before = source.stat()
            original_sha256 = _sha256_file(source)
            if _stat_identity(source_before) != _stat_identity(source.stat()):
                raise ArchiveError("source file changed while its SHA-256 was being read")
            _compress(source, archive)
            archive_created = True
            _gzip_test(archive)
            decompressed_sha256 = _sha256_gzip_contents(archive)
            if decompressed_sha256 != original_sha256:
                raise ArchiveError(
                    "decompressed SHA-256 does not match the original; archive was rolled back"
                )
            if _stat_identity(source_before) != _stat_identity(source.stat()):
                raise ArchiveError("source file changed before archival could be committed")
            archive_sha256 = _sha256_file(archive)
            archive_bytes = archive.stat().st_size
            original_bytes = source_before.st_size
            trash_path = _trash_destination(source, trash_dir)
            archived_at = _timestamp()
            initial_metadata = _metadata(
                source=source,
                archive=archive,
                sidecar=sidecar,
                original_bytes=original_bytes,
                archive_bytes=archive_bytes,
                original_sha256=original_sha256,
                archive_sha256=archive_sha256,
                archived_at=archived_at,
                source_removed_at=None,
                trash_path=trash_path,
                df_before=df_before,
                df_after=None,
            )
            entry = {
                **initial_metadata,
                "archive_sha256_status": "COMPUTED_AND_RECORDED",
                "decompressed_sha256": decompressed_sha256,
                "decompressed_sha256_matches_original": True,
                "gzip_test": "PASS",
                "status": "COMPRESSED_AND_VERIFIED_AFTER_OWNER_CONFIRMATION",
            }
            with sidecar.open("xb") as sidecar_file:
                sidecar_created = True
                sidecar_file.write(_json_bytes(initial_metadata))
                sidecar_file.flush()
                os.fsync(sidecar_file.fileno())
            index_updated = True
            _update_entry(index_path, original_relative_path, entry)
            if _stat_identity(source_before) != _stat_identity(source.stat()):
                raise ArchiveError("source file changed before it could be moved to Trash")
            os.rename(source, trash_path)
            source_moved = True
            source_removed_at = _timestamp()
            df_after = _df_snapshot(backup_dir)
            final_metadata = _metadata(
                source=source,
                archive=archive,
                sidecar=sidecar,
                original_bytes=original_bytes,
                archive_bytes=archive_bytes,
                original_sha256=original_sha256,
                archive_sha256=archive_sha256,
                archived_at=archived_at,
                source_removed_at=source_removed_at,
                trash_path=trash_path,
                df_before=df_before,
                df_after=df_after,
            )
            entry.update(final_metadata)
            entry["archive_sha256_status"] = "COMPUTED_AND_RECORDED"
            entry["decompressed_sha256"] = decompressed_sha256
            entry["decompressed_sha256_matches_original"] = True
            entry["gzip_test"] = "PASS"
            entry["status"] = "COMPRESSED_AND_VERIFIED_AFTER_OWNER_CONFIRMATION"
            _atomic_write(sidecar, _json_bytes(final_metadata))
            _update_entry(index_path, original_relative_path, entry)
            print(f"Original SHA-256: {original_sha256}", file=output)
            print(f"Gzip SHA-256: {archive_sha256}", file=output)
            print(f"Verified gzip: {archive}", file=output)
            print(f"Original moved to Trash: {trash_path}", file=output)
            print(f"df after:\n{df_after}", file=output)
            print(
                "The original remains recoverable in Trash; empty Trash to reclaim its space. "
                f"Restore with: gzip -dc {archive} > <new-destination.sqlite3>",
                file=output,
            )
            return 0
        except BaseException as cause:
            rollback_errors: list[str] = []
            if (
                source_moved
                and trash_path is not None
                and trash_path.exists()
                and not source.exists()
            ):
                try:
                    os.rename(trash_path, source)
                except OSError as exc:
                    rollback_errors.append(f"could not restore original from Trash: {exc}")
            if index_updated:
                try:
                    _update_entry(index_path, original_relative_path, None)
                except OSError as exc:
                    rollback_errors.append(f"could not restore ARCHIVE_INDEX.json: {exc}")
            if sidecar_created:
                try:
                    sidecar.unlink(missing_ok=True)
                except OSError as exc:
                    rollback_errors.append(f"could not remove new sidecar: {exc}")
            if archive_created:
                try:
                    archive.unlink(missing_ok=True)
                except OSError as exc:
                    rollback_errors.append(f"could not remove new gzip archive: {exc}")
            if rollback_errors:
                raise ArchiveError(
                    f"archive failed ({cause}); rollback also failed: {'; '.join(rollback_errors)}"
                ) from cause
            raise
    except Exception as exc:
        print(f"ERROR: {exc}", file=output)
        return 1


def execute_archive(
    source: Path,
    backup_dir: Path,
    trash_dir: Path,
    *,
    confirm: Callable[[str], str],
    output: IO[str],
    available_bytes: Callable[[Path], int] | None = None,
) -> int:
    try:
        with _archive_lock(backup_dir):
            return _execute_archive_locked(
                source,
                backup_dir,
                trash_dir,
                confirm=confirm,
                output=output,
                available_bytes=available_bytes,
            )
    except (OSError, ArchiveError) as exc:
        print(f"ERROR: {exc}", file=output)
        return 1


def _repair_candidates(backup_dir: Path, output: IO[str]) -> list[dict[str, Any]]:
    index, _ = _load_index(backup_dir / ARCHIVE_INDEX_NAME)
    candidates: list[dict[str, Any]] = []
    for sidecar in sorted(backup_dir.glob("*.sqlite3.original.sha256")):
        original_name = sidecar.name.removesuffix(".original.sha256")
        original_path = _relative_path(original_name)
        archive = backup_dir / (original_name + ".gz")
        if _indexed_original(index, original_path) or not archive.is_file() or archive.is_symlink():
            continue
        try:
            if sidecar.is_symlink() or not sidecar.is_file():
                raise ArchiveError("sidecar is not a regular file")
            record: Any = json.loads(sidecar.read_bytes())
            if not isinstance(record, dict):
                raise ArchiveError("sidecar is not a JSON object")
            metadata = cast(dict[str, Any], record)
            if metadata.get("original_path") != original_path or metadata.get(
                "archive_path"
            ) != _relative_path(archive.name):
                raise ArchiveError("sidecar paths do not match the archive")
            actual_hash = _sha256_file(archive)
            if actual_hash != metadata.get("archive_sha256"):
                raise ArchiveError(f"SHA-256 mismatch (actual {actual_hash})")
            print(f"  {original_name} | SHA-256 matches: {actual_hash}", file=output)
            candidates.append(metadata)
        except (OSError, ValueError, ArchiveError) as exc:
            print(f"  {original_name} | SKIPPED: {exc}", file=output)
    print(f"Repairable entries: {len(candidates)}", file=output)
    return candidates


def repair_index(
    backup_dir: Path, *, execute: bool, confirm: Callable[[str], str], output: IO[str]
) -> int:
    try:
        if not execute:
            _repair_candidates(backup_dir, output)
            return 0
        with _archive_lock(backup_dir):
            candidates = _repair_candidates(backup_dir, output)
            if not candidates:
                return 0
            if confirm("Type exactly y to repair the archive index: ") != "y":
                print("Cancelled; no index changes.", file=output)
                return 1
            index_path = backup_dir / ARCHIVE_INDEX_NAME
            index, original = _load_index(index_path)
            backup_path = (
                backup_dir
                / f"{ARCHIVE_INDEX_NAME}.backup-{datetime.now().strftime('%Y%m%dT%H%M%S%f')}"
            )
            with backup_path.open("xb") as backup:
                backup.write(original)
                backup.flush()
                os.fsync(backup.fileno())
            entries = cast(list[Any], index["entries"])
            for entry in candidates:
                if not _indexed_original(index, str(entry["original_path"])):
                    entries.append(entry)
            index["updated_at"] = _timestamp()
            _atomic_write(index_path, _json_bytes(index))
            print(f"Index backup: {backup_path}", file=output)
            print(f"Repaired entries: {len(candidates)}", file=output)
            return 0
    except (OSError, ArchiveError) as exc:
        print(f"ERROR: {exc}", file=output)
        return 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--execute",
        metavar="FILE",
        nargs="?",
        const="",
        help="archive one first-level .sqlite3 backup after interactive confirmation",
    )
    parser.add_argument(
        "--backup-dir",
        type=Path,
        help="preview-only alternate backup directory (for read-only validation)",
    )
    parser.add_argument(
        "--repair-index", action="store_true", help="preview or repair missing index records"
    )
    args = parser.parse_args(argv)
    if args.repair_index:
        if args.execute not in (None, ""):
            parser.error("--repair-index --execute does not take a file")
        if args.execute is not None:
            if args.backup_dir is not None:
                print("ERROR: --backup-dir is permitted only for preview.", file=sys.stderr)
                return 1
            if not sys.stdin.isatty() or not sys.stdout.isatty():
                print("ERROR: --execute requires an interactive terminal.", file=sys.stderr)
                return 1
        return repair_index(
            args.backup_dir or BACKUP_DIR,
            execute=args.execute is not None,
            confirm=input,
            output=sys.stdout,
        )
    if args.execute == "":
        parser.error("--execute requires FILE unless --repair-index is used")
    if args.execute is None:
        return preview(args.backup_dir or BACKUP_DIR)
    if args.backup_dir is not None:
        print("ERROR: --backup-dir is permitted only for preview.", file=sys.stderr)
        return 1
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("ERROR: --execute requires an interactive terminal.", file=sys.stderr)
        return 1
    return execute_archive(
        Path(args.execute),
        BACKUP_DIR,
        Path.home() / ".Trash",
        confirm=input,
        output=sys.stdout,
    )


if __name__ == "__main__":
    raise SystemExit(main())
