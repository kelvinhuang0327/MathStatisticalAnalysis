"""Offline rehearsal of saved Git index and tracked-file patches.

The source object store is read through Git alternates. All temporary indexes,
new Git objects, and outputs belong to the caller's private output directory.
Index rehearsal never checks out files or reads untracked archive payloads.
The separate archive verifier hashes payloads in memory without extracting them.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import time
import unicodedata
import zlib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, cast

BASE_FIELDS = {
    "source_row",
    "source_key_sha256",
    "head",
    "local_status",
    "bundle_status",
    "classification",
    "reason",
    "historical_removed",
}
RESTORE_FIELDS = {
    "source_row",
    "source_key_sha256",
    "meta_sha256",
    "head",
    "artifact_count",
    "verified_bytes_including_meta",
    "pinned_log_match_count",
    "pinned_removed_event",
    "validation_status",
    "issue_codes",
    "restore_status",
    "next_step",
}
PATCH_NAMES = ("index.patch", "unstaged.patch", "tracked.patch")
EXPECTED_INPUT_SHA256 = {
    "base_csv": "f25f9c68eedc9297d659c9c6d024d2a48c933d0f0a79d41cb09f027a8c439ce9",
    "restore_csv": "d74b2d8cac55fa4d1f1470b7a21d9030a3e46e168cc4ab79927a8ce3f5103fcc",
    "manifest": "448ffa2011a0a9d76044513c89ea3dc2ed8cd4a5fa52e5da9e9e9e58dcf337b1",
}
BASIS_SCRIPT_SHA256 = "9e3b4ff1a90d99dbe93e1fa9a37d91b1c6628d51f1125fc2152141a4a7031270"
MAX_META_BYTES = 4 * 1024 * 1024
MAX_ARCHIVE_BYTES = 256 * 1024 * 1024
MAX_ARCHIVE_EXPANDED_BYTES = 256 * 1024 * 1024
MAX_ARCHIVE_PAYLOAD_BYTES = 200 * 1024 * 1024
MAX_ARCHIVE_FILE_BYTES = 50 * 1024 * 1024
MAX_ARCHIVE_FILES = 4096


class RehearsalError(RuntimeError):
    """A bounded, non-sensitive rehearsal failure."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class SavedInput:
    source_row: str
    key: str
    head: str
    meta_sha256: str
    directory: Path
    snapshot_index_sha256: str
    patches: dict[str, bytes]


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_identity(info: os.stat_result) -> tuple[int, int, int, int, int, int]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _open_regular_nofollow(path: Path) -> tuple[int, os.stat_result]:
    absolute_path = Path(os.path.abspath(path))
    if _contains_symlink(absolute_path):
        raise RehearsalError("INPUT_PATH_SYMLINK")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(absolute_path, flags)
    info = os.fstat(descriptor)
    if not stat.S_ISREG(info.st_mode):
        os.close(descriptor)
        raise RehearsalError("INPUT_NOT_REGULAR_FILE")
    return descriptor, info


def _read_meta(path: Path) -> tuple[bytes, tuple[int, int, int, int, int, int]]:
    descriptor, before = _open_regular_nofollow(path)
    try:
        if before.st_size > MAX_META_BYTES:
            raise RehearsalError("META_SIZE_LIMIT")
        with os.fdopen(descriptor, "rb", closefd=False) as source:
            data = source.read(MAX_META_BYTES + 1)
        after = os.fstat(descriptor)
        if _file_identity(before) != _file_identity(after):
            raise RehearsalError("META_CHANGED_DURING_READ")
        if len(data) > MAX_META_BYTES:
            raise RehearsalError("META_SIZE_LIMIT")
        return data, _file_identity(after)
    finally:
        os.close(descriptor)


def _normalized_name(name: str) -> str:
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", name).casefold())


def _safe_archive_name(name: str) -> bool:
    if (
        not name
        or name.startswith("/")
        or "\\" in name
        or "\x00" in name
        or any(0xD800 <= ord(char) <= 0xDFFF for char in name)
    ):
        return False
    parts = name.split("/")
    if any(part in {"", ".", ".."} for part in parts) or ":" in parts[0]:
        return False
    return all(part.casefold() != ".git" for part in parts)


def _safe_relative_link(member_name: str, link_name: str) -> bool:
    if (
        not link_name
        or link_name.startswith("/")
        or "\\" in link_name
        or "\x00" in link_name
        or any(0xD800 <= ord(char) <= 0xDFFF for char in link_name)
    ):
        return False
    parts = list(PurePosixPath(member_name).parent.parts)
    if parts == ["."]:
        parts = []
    for part in link_name.split("/"):
        if part in {"", "."}:
            continue
        if part == "..":
            if not parts:
                return False
            parts.pop()
        else:
            if ":" in part or _normalized_name(part) == ".git":
                return False
            parts.append(part)
    return True


def _path_conflicts(names: list[str]) -> bool:
    normalized: dict[str, str] = {}
    exact = {_normalized_name(name) for name in names}
    budget = 0
    for name in names:
        if not _safe_archive_name(name):
            return True
        key = _normalized_name(name)
        previous = normalized.get(key)
        if previous is not None and previous != name:
            return True
        normalized[key] = name
        parts = name.split("/")
        for index in range(1, len(parts)):
            parent = "/".join(parts[:index])
            budget += len(parent)
            if budget > MAX_META_BYTES or _normalized_name(parent) in exact:
                return True
    return False


def _namespace_prefixes(names: list[str]) -> dict[str, set[str]] | None:
    """Build bounded textual prefixes; never inspect a filesystem target."""
    prefixes: dict[str, set[str]] = {}
    budget = 0
    for name in names:
        parts = name.split("/")
        for index in range(1, len(parts) + 1):
            prefix = "/".join(parts[:index])
            budget += len(prefix)
            if budget > MAX_META_BYTES:
                return None
            prefixes.setdefault(_normalized_name(prefix), set()).add(prefix)
    return prefixes


class _LimitedReader:
    """Count decompressed tar bytes and stop before an archive bomb expands unboundedly."""

    def __init__(self, source: gzip.GzipFile, limit: int):
        self.source = source
        self.limit = limit
        self.total = 0

    def read(self, size: int = -1) -> bytes:
        remaining = self.limit - self.total
        if size < 0 or size > remaining + 1:
            size = remaining + 1
        data = self.source.read(size)
        self.total += len(data)
        if self.total > self.limit:
            raise RehearsalError("EXPANDED_SIZE_LIMIT")
        return data


def _empty_archive_summary(reason: str) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "status": "HOLD",
        "metadata_sha256_match": False,
        "archive_sha256_match": None,
        "expected_files": 0,
        "archive_members": 0,
        "matched_files": 0,
        "missing": 0,
        "extra": 0,
        "duplicates": 0,
        "path_conflicts": 0,
        "content_mismatches": 0,
        "mode_mismatches": 0,
        "type_mismatches": 0,
        "symlink_mismatches": 0,
        "decompressed_bytes": 0,
        "stream_complete": False,
        "extraction": "NOT_PERFORMED",
        "identifiers": "MASKED",
        "reason_codes": [reason],
    }


def verify_untracked_archive(
    meta_path: Path, expected_meta_sha256: str, archive_path: Path
) -> dict[str, Any]:
    """Verify an untracked tar.gz against pinned metadata without extracting it."""
    if len(expected_meta_sha256) != 64 or any(
        char not in "0123456789abcdef" for char in expected_meta_sha256
    ):
        return _empty_archive_summary("EXTERNAL_META_HASH_INVALID")
    try:
        meta_bytes, meta_identity = _read_meta(meta_path)
    except (OSError, RehearsalError):
        return _empty_archive_summary("META_READ_FAILED")
    if sha256(meta_bytes) != expected_meta_sha256:
        return _empty_archive_summary("META_HASH_MISMATCH")
    try:
        meta: object = json.loads(meta_bytes, object_pairs_hook=_unique_json_pairs)
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return _empty_archive_summary("META_JSON_INVALID")
    if not isinstance(meta, dict):
        return _empty_archive_summary("META_SHAPE_INVALID")
    meta = cast(dict[str, Any], json.loads(json.dumps(meta)))
    snapshot_value = meta.get("snapshot")
    artifacts_value = meta.get("artifacts")
    if not isinstance(snapshot_value, dict) or not isinstance(artifacts_value, dict):
        return _empty_archive_summary("META_SHAPE_INVALID")
    snapshot = cast(dict[str, Any], snapshot_value)
    artifacts = cast(dict[str, Any], artifacts_value)
    expected_archive_hash = artifacts.get("untracked.tar.gz")
    if (
        not isinstance(expected_archive_hash, str)
        or len(expected_archive_hash) != 64
        or any(char not in "0123456789abcdef" for char in expected_archive_hash)
    ):
        return _empty_archive_summary("ARCHIVE_HASH_NOT_DECLARED")
    untracked_value = snapshot.get("untracked")
    files_value = snapshot.get("files")
    if not isinstance(untracked_value, list) or not isinstance(files_value, dict):
        return _empty_archive_summary("SNAPSHOT_SHAPE_INVALID")
    raw_untracked = cast(list[object], untracked_value)
    raw_files = cast(dict[object, object], files_value)
    if any(not isinstance(name, str) for name in raw_untracked) or any(
        not isinstance(name, str) or not isinstance(info, dict) for name, info in raw_files.items()
    ):
        return _empty_archive_summary("SNAPSHOT_SHAPE_INVALID")
    expected_names = cast(list[str], raw_untracked)
    files = cast(dict[str, dict[str, Any]], raw_files)
    reasons: set[str] = set()
    if len(expected_names) != len(set(expected_names)):
        reasons.add("SNAPSHOT_DUPLICATE_PATH")
    declared_names = list(files)
    if _path_conflicts(declared_names):
        reasons.add("SNAPSHOT_PATH_CONFLICT")
    tracked_names = set(files) - set(expected_names)
    normalized_tracked = {_normalized_name(name) for name in tracked_names}
    if any(_normalized_name(name) in normalized_tracked for name in expected_names):
        reasons.add("SNAPSHOT_TRACKED_CONFLICT")
    for expected_name in expected_names:
        normalized_expected = _normalized_name(expected_name)
        if any(
            normalized_expected.startswith(f"{tracked_name}/")
            or tracked_name.startswith(f"{normalized_expected}/")
            for tracked_name in normalized_tracked
        ):
            reasons.add("SNAPSHOT_TRACKED_CONFLICT")
    if any(name not in files for name in expected_names):
        reasons.add("SNAPSHOT_METADATA_MISSING")
    if any(files.get(name, {}).get("kind") not in {"file", "symlink"} for name in expected_names):
        reasons.add("SNAPSHOT_TYPE_INVALID")
    if len(expected_names) > MAX_ARCHIVE_FILES:
        reasons.add("FILE_COUNT_LIMIT")
    if reasons:
        summary = _empty_archive_summary(sorted(reasons)[0])
        summary["metadata_sha256_match"] = True
        summary["expected_files"] = len(expected_names)
        summary["duplicates"] = max(0, len(expected_names) - len(set(expected_names)))
        summary["path_conflicts"] = int("SNAPSHOT_PATH_CONFLICT" in reasons)
        summary["reason_codes"] = sorted(reasons)
        return summary

    try:
        descriptor, before = _open_regular_nofollow(archive_path)
    except OSError:
        return _empty_archive_summary("ARCHIVE_READ_FAILED")
    except RehearsalError as exc:
        return _empty_archive_summary(exc.code)
    if before.st_size > MAX_ARCHIVE_BYTES:
        os.close(descriptor)
        summary = _empty_archive_summary("COMPRESSED_SIZE_LIMIT")
        summary["metadata_sha256_match"] = True
        summary["expected_files"] = len(expected_names)
        return summary
    archive_file = os.fdopen(descriptor, "rb", closefd=True)
    try:
        digest = hashlib.sha256()
        compressed_bytes = 0
        while chunk := archive_file.read(1024 * 1024):
            compressed_bytes += len(chunk)
            if compressed_bytes > MAX_ARCHIVE_BYTES:
                summary = _empty_archive_summary("COMPRESSED_SIZE_LIMIT")
                summary["metadata_sha256_match"] = True
                summary["expected_files"] = len(expected_names)
                return summary
            digest.update(chunk)
        archive_hash_matches = digest.hexdigest() == expected_archive_hash
        summary: dict[str, Any] = {
            "schema_version": 1,
            "status": "HOLD",
            "metadata_sha256_match": True,
            "archive_sha256_match": archive_hash_matches,
            "expected_files": len(expected_names),
            "archive_members": 0,
            "matched_files": 0,
            "missing": 0,
            "extra": 0,
            "duplicates": 0,
            "path_conflicts": 0,
            "content_mismatches": 0,
            "mode_mismatches": 0,
            "type_mismatches": 0,
            "symlink_mismatches": 0,
            "decompressed_bytes": 0,
            "stream_complete": False,
            "extraction": "NOT_PERFORMED",
            "identifiers": "MASKED",
            "reason_codes": [],
        }
        if not archive_hash_matches:
            summary["reason_codes"] = ["ARCHIVE_HASH_MISMATCH"]
            return summary

        expected_set = set(expected_names)
        seen: dict[str, dict[str, Any]] = {}
        normalized_seen: dict[str, str] = {}
        actual_symlinks: dict[str, str] = {}
        total_payload_bytes = 0
        archive_file.seek(0)
        gzip_stream = gzip.GzipFile(fileobj=archive_file, mode="rb")
        limited = _LimitedReader(gzip_stream, MAX_ARCHIVE_EXPANDED_BYTES)
        trailing_nonzero = False
        try:
            with tarfile.open(fileobj=cast(Any, limited), mode="r|") as archive:
                for member in archive:
                    summary["archive_members"] += 1
                    if summary["archive_members"] > MAX_ARCHIVE_FILES:
                        raise RehearsalError("FILE_COUNT_LIMIT")
                    name = member.name
                    if not _safe_archive_name(name):
                        reasons.add("UNSAFE_ARCHIVE_PATH")
                        summary["type_mismatches"] += 1
                        continue
                    if name in seen:
                        summary["duplicates"] += 1
                        reasons.add("DUPLICATE_ARCHIVE_PATH")
                        continue
                    normalized = _normalized_name(name)
                    prior = normalized_seen.get(normalized)
                    if prior is not None and prior != name:
                        reasons.add("NORMALIZED_PATH_COLLISION")
                    normalized_seen[normalized] = name
                    if name not in expected_set:
                        summary["extra"] += 1
                    declared = files.get(name)
                    if member.type == tarfile.SYMTYPE:
                        if member.size != 0 or not _safe_relative_link(name, member.linkname):
                            reasons.add("UNSAFE_SYMLINK_TARGET")
                            summary["type_mismatches"] += 1
                            seen[name] = {"kind": "invalid"}
                            continue
                        actual_symlinks[name] = member.linkname
                        seen[name] = {
                            "kind": "symlink",
                            "sha256": sha256(os.fsencode(member.linkname)),
                        }
                        if not isinstance(declared, dict) or declared.get("kind") != "symlink":
                            summary["type_mismatches"] += 1
                            reasons.add("TYPE_MISMATCH")
                        elif declared.get("sha256") != seen[name]["sha256"]:
                            summary["symlink_mismatches"] += 1
                            reasons.add("SYMLINK_TEXT_MISMATCH")
                        continue
                    if member.type != tarfile.REGTYPE:
                        reasons.add("UNSUPPORTED_MEMBER_TYPE")
                        summary["type_mismatches"] += 1
                        seen[name] = {"kind": "unsupported"}
                        continue
                    if member.size < 0 or member.size > MAX_ARCHIVE_FILE_BYTES:
                        raise RehearsalError("SINGLE_FILE_SIZE_LIMIT")
                    total_payload_bytes += member.size
                    if total_payload_bytes > MAX_ARCHIVE_PAYLOAD_BYTES:
                        raise RehearsalError("PAYLOAD_SIZE_LIMIT")
                    file_stream = archive.extractfile(member)
                    if file_stream is None:
                        reasons.add("MEMBER_DATA_UNAVAILABLE")
                        seen[name] = {"kind": "invalid"}
                        continue
                    content_digest = hashlib.sha256()
                    read_bytes = 0
                    with file_stream:
                        while chunk := file_stream.read(1024 * 1024):
                            read_bytes += len(chunk)
                            if read_bytes > MAX_ARCHIVE_FILE_BYTES:
                                raise RehearsalError("SINGLE_FILE_SIZE_LIMIT")
                            content_digest.update(chunk)
                    if read_bytes != member.size:
                        reasons.add("TRUNCATED_MEMBER")
                    actual = {
                        "kind": "file",
                        "mode": stat.S_IMODE(member.mode),
                        "sha256": content_digest.hexdigest(),
                    }
                    seen[name] = actual
                    if not isinstance(declared, dict) or declared.get("kind") != "file":
                        summary["type_mismatches"] += 1
                        reasons.add("TYPE_MISMATCH")
                    else:
                        expected_mode = declared.get("mode")
                        if (
                            not isinstance(expected_mode, int)
                            or isinstance(expected_mode, bool)
                            or actual["mode"] != expected_mode
                        ):
                            summary["mode_mismatches"] += 1
                            reasons.add("MODE_MISMATCH")
                        if declared.get("sha256") != actual["sha256"]:
                            summary["content_mismatches"] += 1
                            reasons.add("CONTENT_HASH_MISMATCH")

            prefixes = _namespace_prefixes(list(files) + list(seen))
            if prefixes is None:
                reasons.add("PATH_EXPANSION_LIMIT")
            symlink_keys = {_normalized_name(name) for name in actual_symlinks}
            link_budget = 0
            for name, link_name in actual_symlinks.items():
                parent = PurePosixPath(name).parent
                target_parts = list(parent.parts) if parent.parts != (".",) else []
                for part in link_name.split("/"):
                    if part in {"", "."}:
                        continue
                    if part == "..":
                        if target_parts:
                            target_parts.pop()
                    else:
                        target_parts.append(part)
                    prefix = "/".join(target_parts)
                    link_budget += len(prefix)
                    if link_budget > MAX_META_BYTES:
                        reasons.add("PATH_EXPANSION_LIMIT")
                        break
                    key = _normalized_name(prefix)
                    if key in symlink_keys:
                        reasons.add("SYMLINK_CHAIN_UNVERIFIED")
                    if prefixes is not None and key in prefixes and prefix not in prefixes[key]:
                        reasons.add("SYMLINK_ALIAS_UNVERIFIED")
            summary["missing"] = len(expected_set - set(seen))
            if summary["missing"]:
                reasons.add("EXPECTED_MEMBER_MISSING")
            if summary["extra"]:
                reasons.add("UNEXPECTED_MEMBER")
            expected_namespaces = list(expected_names) + [
                name for name in files if name not in expected_set
            ]
            if _path_conflicts(expected_namespaces) or _path_conflicts(list(seen)):
                reasons.add("DESTINATION_PATH_CONFLICT")
                summary["path_conflicts"] += 1
            for name in expected_names:
                actual = seen.get(name)
                declared = files[name]
                if actual == declared:
                    summary["matched_files"] += 1
                elif (
                    actual is not None
                    and actual.get("kind") == "symlink"
                    and declared.get("kind") == "symlink"
                    and actual.get("sha256") == declared.get("sha256")
                ):
                    # Saved symlink identity consists only of the target-text digest.
                    summary["matched_files"] += 1
            # tarfile's stream reader can prefetch bytes beyond the terminator;
            # inspect its buffer before draining the underlying limited reader.
            stream_buffer = getattr(archive.fileobj, "buf", None)
            stream_position = archive.fileobj.tell()
            if (
                not isinstance(stream_buffer, bytes)
                or stream_position != archive.offset + tarfile.BLOCKSIZE
                or len(stream_buffer) < tarfile.BLOCKSIZE
                or any(stream_buffer[: tarfile.BLOCKSIZE])
            ):
                raise RehearsalError("ARCHIVE_TERMINATOR_MISSING")
            trailing_nonzero = any(stream_buffer[tarfile.BLOCKSIZE :])
            while chunk := limited.read(64 * 1024):
                trailing_nonzero = trailing_nonzero or any(chunk)
            summary["decompressed_bytes"] = limited.total
            summary["stream_complete"] = True
            if trailing_nonzero:
                reasons.add("TRAILING_ARCHIVE_DATA")
        except RehearsalError as exc:
            reasons.add(exc.code)
        except (OSError, EOFError, gzip.BadGzipFile, tarfile.TarError, zlib.error):
            reasons.add("ARCHIVE_STREAM_INVALID")
        finally:
            gzip_stream.close()
        after = os.fstat(archive_file.fileno())
        if _file_identity(before) != _file_identity(after):
            reasons.add("ARCHIVE_CHANGED_DURING_READ")
        if _file_identity(after) != meta_identity and meta_path == archive_path:
            reasons.add("INPUT_PATH_COLLISION")
        summary["decompressed_bytes"] = limited.total
        summary["reason_codes"] = sorted(reasons)
        summary["status"] = (
            "PASS"
            if summary["stream_complete"]
            and not reasons
            and summary["matched_files"] == len(expected_names)
            else "HOLD"
        )
        return json.loads(json.dumps(summary))
    finally:
        archive_file.close()


def _unique_json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _contains_symlink(path: Path) -> bool:
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current = current / part
        if current.is_symlink():
            return True
    return False


def _safe_path(path: Path, root: Path) -> bool:
    """Reject symlinks and paths that escape root without opening file data."""
    try:
        lexical_root = Path(os.path.abspath(root))
        lexical_path = Path(os.path.abspath(path))
        if (
            _contains_symlink(lexical_root)
            or not lexical_path.is_relative_to(lexical_root)
            or _contains_symlink(lexical_path)
        ):
            return False
        resolved_root = lexical_root.resolve(strict=True)
        resolved_path = lexical_path.resolve(strict=True)
        return resolved_path.is_relative_to(resolved_root)
    except (OSError, RuntimeError):
        return False


def _read_csv(path: Path, required: set[str]) -> list[dict[str, str]]:
    try:
        with path.open("r", encoding="utf-8", newline="") as stream:
            reader = csv.DictReader(stream)
            if reader.fieldnames is None or set(reader.fieldnames) != required:
                raise RehearsalError("CSV_HEADER_MISMATCH")
            rows = list(reader)
    except (OSError, UnicodeError, csv.Error) as exc:
        raise RehearsalError("CSV_READ_FAILED") from exc
    if any(None in row for row in rows):
        raise RehearsalError("CSV_ROW_SHAPE_INVALID")
    return rows


def _unique_by_source_row(rows: list[dict[str, str]]) -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    for row in rows:
        source_row = row.get("source_row", "")
        if not source_row or source_row in result:
            raise RehearsalError("DUPLICATE_SOURCE_ROW")
        result[source_row] = row
    return result


def _manifest_candidates(path: Path) -> list[dict[str, Any]]:
    try:
        raw: object = json.loads(path.read_bytes())
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RehearsalError("MANIFEST_READ_FAILED") from exc
    if not isinstance(raw, dict):
        raise RehearsalError("MANIFEST_SHAPE_INVALID")
    manifest = cast(dict[str, Any], raw)
    candidates = manifest.get("candidates")
    if not isinstance(candidates, list):
        raise RehearsalError("MANIFEST_SHAPE_INVALID")
    candidate_values = cast(list[object], candidates)
    if not all(isinstance(item, dict) for item in candidate_values):
        raise RehearsalError("MANIFEST_SHAPE_INVALID")
    return cast(list[dict[str, Any]], candidate_values)


def _source_path_objects(source_objects: Path) -> Path:
    if source_objects.is_symlink() or not source_objects.is_dir():
        raise RehearsalError("SOURCE_OBJECTS_UNAVAILABLE")
    return source_objects.resolve(strict=True)


def _git_env(home: Path, source_objects: Path) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_ALLOW_PROTOCOL": "none",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_PROTOCOL_FROM_USER": "0",
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "core.hooksPath",
        "GIT_CONFIG_VALUE_0": os.devnull,
        "GIT_CONFIG_KEY_1": "protocol.allow",
        "GIT_CONFIG_VALUE_1": "never",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(source_objects),
    }


def _git(
    git_dir: Path,
    env: dict[str, str],
    args: list[str],
    *,
    input_bytes: bytes | None = None,
    index_file: Path | None = None,
) -> bytes:
    command_env = dict(env)
    if index_file is not None:
        command_env["GIT_INDEX_FILE"] = str(index_file)
    completed = subprocess.run(
        ["git", "--no-optional-locks", "--no-replace-objects", f"--git-dir={git_dir}", *args],
        cwd=git_dir.parent,
        env=command_env,
        input=input_bytes,
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        raise RehearsalError(f"GIT_{args[0].upper().replace('-', '_')}_FAILED")
    return completed.stdout


def _apply_patch(
    git_dir: Path,
    env: dict[str, str],
    index_file: Path,
    patch: bytes,
) -> str:
    if not patch:
        return "NOOP_EMPTY"
    command = ["apply", "--cached", "--check", "--binary", "-"]
    _git(git_dir, env, command, input_bytes=patch, index_file=index_file)
    _git(
        git_dir,
        env,
        ["apply", "--cached", "--binary", "-"],
        input_bytes=patch,
        index_file=index_file,
    )
    return "APPLIED"


def replay_indexes(
    source_objects: Path,
    head: str,
    snapshot_index_sha256: str,
    patches: dict[str, bytes],
    private_root: Path,
) -> dict[str, Any]:
    """Replay both saved representations using only private indexes and objects."""
    if set(patches) != set(PATCH_NAMES):
        raise RehearsalError("PATCH_SET_INVALID")
    if len(head) != 40 or any(char not in "0123456789abcdef" for char in head):
        raise RehearsalError("HEAD_FORMAT_INVALID")
    if len(snapshot_index_sha256) != 64:
        raise RehearsalError("INDEX_SHA_FORMAT_INVALID")
    source_objects = _source_path_objects(source_objects)
    private_root.mkdir(mode=0o700, parents=False, exist_ok=False)
    os.chmod(private_root, 0o700)
    private_git = private_root / "repo.git"
    home = private_root / "home"
    home.mkdir(mode=0o700)
    env = _git_env(home, source_objects)
    initialized = subprocess.run(
        [
            "git",
            "init",
            "--bare",
            "--quiet",
            "--template=/dev/null",
            "--object-format=sha1",
            str(private_git),
        ],
        cwd=private_root,
        env=env,
        capture_output=True,
        check=False,
    )
    if initialized.returncode != 0:
        raise RehearsalError("PRIVATE_REPOSITORY_INIT_FAILED")
    if private_git.is_symlink() or not private_git.is_dir():
        raise RehearsalError("PRIVATE_REPOSITORY_INVALID")
    os.chmod(private_git, 0o700)
    alternates = private_git / "objects/info/alternates"
    alternates.write_text(f"{source_objects}\n", encoding="utf-8")
    os.chmod(alternates, 0o600)
    _git(private_git, env, ["cat-file", "-e", f"{head}^{{commit}}"])

    index_a = private_root / "index-a"
    index_b = private_root / "index-b"
    _git(private_git, env, ["read-tree", head], index_file=index_a)
    first_patch = _apply_patch(private_git, env, index_a, patches["index.patch"])
    after_index_patch = _git(private_git, env, ["ls-files", "--stage", "-z"], index_file=index_a)
    after_index_sha = sha256(after_index_patch)
    if after_index_sha != snapshot_index_sha256:
        raise RehearsalError("SAVED_INDEX_MISMATCH")
    second_patch = _apply_patch(private_git, env, index_a, patches["unstaged.patch"])
    final_a = _git(private_git, env, ["ls-files", "--stage", "-z"], index_file=index_a)

    _git(private_git, env, ["read-tree", head], index_file=index_b)
    tracked_patch = _apply_patch(private_git, env, index_b, patches["tracked.patch"])
    final_b = _git(private_git, env, ["ls-files", "--stage", "-z"], index_file=index_b)
    final_a_sha = sha256(final_a)
    final_b_sha = sha256(final_b)
    if final_a != final_b:
        raise RehearsalError("FINAL_INDEX_MISMATCH")
    return {
        "status": "PASS",
        "index_patch": first_patch,
        "unstaged_patch": second_patch,
        "tracked_patch": tracked_patch,
        "snapshot_index_sha256": after_index_sha,
        "replayed_index_sha256": final_a_sha,
        "tracked_index_sha256": final_b_sha,
        "final_indexes_equal": True,
    }


def load_saved_input(
    base: dict[str, str],
    restore: dict[str, str],
    candidates: list[dict[str, Any]],
    saved_root: Path,
) -> SavedInput:
    source_row = base["source_row"]
    key = base["source_key_sha256"]
    if restore["source_key_sha256"] != key:
        raise RehearsalError("SOURCE_KEY_MISMATCH")
    if restore["validation_status"] != "BYTES_VERIFIED":
        raise RehearsalError("SAVED_BYTES_NOT_VERIFIED")
    if restore["pinned_removed_event"] != "True":
        raise RehearsalError("REMOVAL_EVENT_NOT_PINNED")
    if restore["head"] != base["head"]:
        raise RehearsalError("CSV_HEAD_MISMATCH")
    if base["classification"] != "LOCAL_BASE" or base["local_status"] != "COMMIT":
        raise RehearsalError("LOCAL_BASE_NOT_VERIFIED")

    matches: list[tuple[dict[str, Any], Path]] = []
    for candidate in candidates:
        original_path = candidate.get("path")
        meta_sha = candidate.get("meta_sha256")
        if not isinstance(original_path, str) or not isinstance(meta_sha, str):
            continue
        path_key = sha256(original_path.encode("utf-8"))
        if path_key != key or meta_sha != restore["meta_sha256"]:
            continue
        directory_value = candidate.get("directory")
        if not isinstance(directory_value, str):
            continue
        directory = Path(directory_value)
        if not directory.is_absolute():
            directory = saved_root / directory
        if not _safe_path(directory, saved_root):
            continue
        relative = directory.resolve(strict=True).relative_to(saved_root.resolve(strict=True))
        if (
            len(relative.parts) != 2
            or not relative.parts[0].startswith("batch-")
            or not relative.parts[1].startswith("tree-")
        ):
            continue
        matches.append((candidate, directory))
    if len(matches) != 1:
        raise RehearsalError("MANIFEST_IDENTITY_AMBIGUOUS")
    candidate, directory = matches[0]
    meta_path = directory / "meta.json"
    if not _safe_path(meta_path, saved_root):
        raise RehearsalError("META_PATH_UNSAFE")
    meta_bytes = meta_path.read_bytes()
    if sha256(meta_bytes) != candidate["meta_sha256"]:
        raise RehearsalError("META_HASH_MISMATCH")
    try:
        meta_value: object = json.loads(meta_bytes)
    except json.JSONDecodeError as exc:
        raise RehearsalError("META_JSON_INVALID") from exc
    if not isinstance(meta_value, dict):
        raise RehearsalError("META_SHAPE_INVALID")
    meta = cast(dict[str, Any], meta_value)
    snapshot_value = meta.get("snapshot")
    artifact_value = meta.get("artifacts")
    if not isinstance(snapshot_value, dict) or not isinstance(artifact_value, dict):
        raise RehearsalError("META_SHAPE_INVALID")
    snapshot = cast(dict[str, Any], snapshot_value)
    artifact_hashes = cast(dict[str, Any], artifact_value)
    if meta.get("path") != candidate["path"]:
        raise RehearsalError("META_PATH_IDENTITY_MISMATCH")
    if sha256(meta["path"].encode("utf-8")) != key:
        raise RehearsalError("META_SOURCE_KEY_MISMATCH")
    if snapshot.get("head") != base["head"]:
        raise RehearsalError("META_HEAD_MISMATCH")
    if len(artifact_hashes) != int(restore["artifact_count"]):
        raise RehearsalError("ARTIFACT_COUNT_MISMATCH")
    try:
        declared_bytes = int(candidate["saved_bytes"])
        verified_bytes = int(restore["verified_bytes_including_meta"])
    except (KeyError, TypeError, ValueError) as exc:
        raise RehearsalError("SAVED_SIZE_METADATA_INVALID") from exc
    if declared_bytes != verified_bytes:
        raise RehearsalError("SAVED_SIZE_MISMATCH")
    if any(name not in artifact_hashes for name in PATCH_NAMES):
        raise RehearsalError("PATCH_ARTIFACT_MISSING")

    patches: dict[str, bytes] = {}
    for name in PATCH_NAMES:
        artifact = directory / name
        if not _safe_path(artifact, saved_root):
            raise RehearsalError("PATCH_PATH_UNSAFE")
        if not artifact.is_file():
            raise RehearsalError("PATCH_NOT_FILE")
        raw = artifact.read_bytes()
        expected = artifact_hashes.get(name)
        if not isinstance(expected, str) or sha256(raw) != expected:
            raise RehearsalError("PATCH_HASH_MISMATCH")
        patches[name] = raw
    index_sha = snapshot.get("index_sha256")
    if not isinstance(index_sha, str):
        raise RehearsalError("SNAPSHOT_INDEX_HASH_MISSING")
    return SavedInput(
        source_row=source_row,
        key=key,
        head=base["head"],
        meta_sha256=restore["meta_sha256"],
        directory=directory,
        snapshot_index_sha256=index_sha,
        patches=patches,
    )


def rehearse(
    base_csv: Path,
    restore_csv: Path,
    manifest_path: Path,
    saved_root: Path,
    source_objects: Path,
    output_root: Path,
    expected_input_sha256: dict[str, str] | None = None,
) -> dict[str, Any]:
    started_at = time.time()
    available_at_start = shutil.disk_usage(output_root).free
    base_rows = _unique_by_source_row(_read_csv(base_csv, BASE_FIELDS))
    restore_rows = _unique_by_source_row(_read_csv(restore_csv, RESTORE_FIELDS))
    candidates = _manifest_candidates(manifest_path)
    if len(base_rows) != 110 or len(restore_rows) != 110 or len(candidates) != 110:
        raise RehearsalError("INPUT_ROW_COUNT_MISMATCH")
    if set(base_rows) != set(restore_rows):
        raise RehearsalError("INPUT_SOURCE_ROWS_MISMATCH")
    selected = [
        row
        for row in base_rows.values()
        if row["historical_removed"] == "True"
        and row["classification"] == "LOCAL_BASE"
        and row["local_status"] == "COMMIT"
    ]
    if len(selected) != 6:
        raise RehearsalError("SELECTED_ROW_COUNT_MISMATCH")
    results: list[dict[str, Any]] = []
    for base in selected:
        restore = restore_rows[base["source_row"]]
        key_token = sha256(
            f"{base['source_key_sha256']}:{base['head']}:{restore['meta_sha256']}".encode("ascii")
        )[:20]
        entry: dict[str, Any] = {
            "key_sha256": key_token,
            "source_row": int(base["source_row"]),
            "status": "HOLD",
            "reason_code": "NOT_STARTED",
            "index_patch": "NOT_RUN",
            "unstaged_patch": "NOT_RUN",
            "tracked_patch": "NOT_RUN",
            "snapshot_index_sha256": None,
            "replayed_index_sha256": None,
            "tracked_index_sha256": None,
            "final_indexes_equal": False,
        }
        try:
            saved = load_saved_input(base, restore, candidates, saved_root)
            outcome = replay_indexes(
                source_objects,
                saved.head,
                saved.snapshot_index_sha256,
                saved.patches,
                output_root / key_token,
            )
            entry.update(outcome)
            entry["snapshot_index_sha256"] = outcome["snapshot_index_sha256"]
            entry["replayed_index_sha256"] = outcome["replayed_index_sha256"]
            entry["tracked_index_sha256"] = outcome["tracked_index_sha256"]
            entry["reason_code"] = "NONE"
        except RehearsalError as exc:
            entry["reason_code"] = exc.code
        except (OSError, ValueError, subprocess.SubprocessError):
            entry["reason_code"] = "IO_OR_PROCESS_FAILURE"
        results.append(entry)
    passed = sum(result["status"] == "PASS" for result in results)
    held = len(results) - passed
    available_at_end = shutil.disk_usage(output_root).free
    payload: dict[str, Any] = {
        "schema_version": 1,
        "status": "COMPLETED" if held == 0 else "PARTIAL_HOLD",
        "basis_script_sha256": BASIS_SCRIPT_SHA256,
        "input_sha256": expected_input_sha256 or EXPECTED_INPUT_SHA256,
        "source_rows": 110,
        "selected_rows": len(selected),
        "pass_count": passed,
        "hold_count": held,
        "available_bytes_at_start": available_at_start,
        "available_bytes_at_end": available_at_end,
        "elapsed_seconds": round(time.time() - started_at, 3),
        "rows": results,
        "untracked_restore": "NOT_RUN",
        "worktree_restore": "NOT_RUN",
        "network": "NOT_RUN",
        "limitations": [
            "Isolated index rehearsal only; no real worktree restoration was performed.",
            "Untracked archive content and bundle content were not read or imported.",
            "A PASS does not establish full restoration, production use, or cleanup eligibility.",
        ],
    }
    return json.loads(json.dumps(payload))


def _write_verify_output(path: Path, result: dict[str, Any], inputs: tuple[Path, ...]) -> bool:
    absolute_output = Path(os.path.abspath(path))
    if any(absolute_output == Path(os.path.abspath(item)) for item in inputs):
        print("ERROR=OUTPUT_INPUT_COLLISION")
        return False
    parent = absolute_output.parent
    if not parent.is_dir() or _contains_symlink(parent):
        print("ERROR=OUTPUT_PARENT_INVALID")
        return False
    if absolute_output.exists() or absolute_output.is_symlink():
        print("ERROR=OUTPUT_ALREADY_EXISTS")
        return False
    serialized = (
        json.dumps(json.loads(json.dumps(result)), ensure_ascii=False, indent=2) + "\n"
    ).encode("utf-8")
    try:
        with absolute_output.open("xb") as stream:
            stream.write(serialized)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError:
        print("ERROR=OUTPUT_ALREADY_EXISTS")
        return False
    except OSError:
        print("ERROR=OUTPUT_WRITE_FAILED")
        return False
    return True


def _verify_untracked_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="Verify a saved untracked archive without extracting it"
    )
    parser.add_argument("--meta", required=True, type=Path)
    parser.add_argument("--meta-sha256", required=True)
    parser.add_argument("--archive", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    result = verify_untracked_archive(args.meta, args.meta_sha256, args.archive)
    if not _write_verify_output(args.output, result, (args.meta, args.archive)):
        return 2
    print(
        f"STATUS={result['status']} EXPECTED={result['expected_files']} "
        f"SEEN={result['archive_members']} MATCHED={result['matched_files']} "
        f"REASONS={','.join(result['reason_codes']) or 'NONE'}"
    )
    return 0 if result["status"] == "PASS" else 2


def _main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0] == "verify-untracked":
        return _verify_untracked_cli(arguments[1:])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-csv", required=True, type=Path)
    parser.add_argument("--restore-csv", required=True, type=Path)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--saved-root", required=True, type=Path)
    parser.add_argument("--source-objects", required=True, type=Path)
    parser.add_argument("--output-root", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--expected-base-csv-sha256")
    parser.add_argument("--expected-restore-csv-sha256")
    parser.add_argument("--expected-manifest-sha256")
    args = parser.parse_args(arguments)
    expected_arguments = {
        "base_csv": args.expected_base_csv_sha256,
        "restore_csv": args.expected_restore_csv_sha256,
        "manifest": args.expected_manifest_sha256,
    }
    provided = [value is not None for value in expected_arguments.values()]
    if any(provided) and not all(provided):
        print("ERROR=EXPECTED_HASHES_INCOMPLETE")
        return 2
    if all(provided):
        if any(
            len(value) != 64
            or any(character not in "0123456789abcdefABCDEF" for character in value)
            for value in expected_arguments.values()
            if value is not None
        ):
            print("ERROR=EXPECTED_HASH_FORMAT_INVALID")
            return 2
        expected_hashes = {
            name: cast(str, value).lower() for name, value in expected_arguments.items()
        }
    else:
        expected_hashes = EXPECTED_INPUT_SHA256
    if _contains_symlink(Path(os.path.abspath(args.output_root))) or not args.output_root.is_dir():
        print("ERROR=OUTPUT_ROOT_INVALID")
        return 2
    expected_output = Path(os.path.abspath(args.output_root.parent / "rehearsal.json"))
    if Path(os.path.abspath(args.output)) != expected_output:
        print("ERROR=OUTPUT_PATH_INVALID")
        return 2
    input_paths = {
        "base_csv": args.base_csv,
        "restore_csv": args.restore_csv,
        "manifest": args.manifest,
    }
    for name, path in input_paths.items():
        try:
            actual = sha256(path.read_bytes())
        except OSError:
            print(f"ERROR={name.upper()}_UNREADABLE")
            return 2
        if actual != expected_hashes[name]:
            print(f"ERROR={name.upper()}_HASH_MISMATCH")
            return 2
    result = rehearse(
        args.base_csv,
        args.restore_csv,
        args.manifest,
        args.saved_root,
        args.source_objects,
        args.output_root,
        expected_hashes,
    )
    if args.output.exists() or args.output.is_symlink():
        print("ERROR=OUTPUT_ALREADY_EXISTS")
        return 2
    serialized = (json.dumps(result, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    try:
        with args.output.open("xb") as stream:
            stream.write(serialized)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError:
        print("ERROR=OUTPUT_ALREADY_EXISTS")
        return 2
    print(
        f"STATUS={result['status']} PASS={result['pass_count']} HOLD={result['hold_count']} "
        f"OUTPUT_SHA256={sha256(serialized)}"
    )
    print(f"INPUT_SHA256={json.dumps(expected_hashes, sort_keys=True, separators=(',', ':'))}")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Run the selected rehearsal command."""
    return _main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
