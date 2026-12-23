from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import socket
import stat
import subprocess
import sys
import tarfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from tools import msa_salvage_rehearsal as rehearsal
from tools.msa_salvage_rehearsal import (
    RehearsalError,
    load_saved_input,
    replay_indexes,
    sha256,
    verify_untracked_archive,
)


def _run_git(repo: Path, *args: str, env: dict[str, str] | None = None) -> bytes:
    command_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(repo.parent),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "user.name",
        "GIT_CONFIG_VALUE_0": "Synthetic",
        "GIT_CONFIG_KEY_1": "user.email",
        "GIT_CONFIG_VALUE_1": "synthetic@example.invalid",
    }
    if env:
        command_env.update(env)
    completed = subprocess.run(
        ["git", "-C", str(repo), *args],
        env=command_env,
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(f"synthetic git command failed: {args[0]}")
    return completed.stdout


def _make_repo(tmp_path: Path, *, changed: bool = True) -> tuple[Path, str, str, dict[str, bytes]]:
    repo = tmp_path / "source"
    repo.mkdir()
    _run_git(repo, "init", "--quiet")
    _run_git(repo, "config", "user.name", "Synthetic")
    _run_git(repo, "config", "user.email", "synthetic@example.invalid")
    (repo / "text.txt").write_bytes(b"original\n")
    (repo / "binary.bin").write_bytes(b"\x00old\xff")
    (repo / "remove.txt").write_bytes(b"remove me\n")
    _run_git(repo, "add", "text.txt", "binary.bin", "remove.txt")
    _run_git(repo, "commit", "--quiet", "-m", "base")
    head = _run_git(repo, "rev-parse", "HEAD").decode().strip()
    if changed:
        (repo / "text.txt").write_bytes(b"staged\n")
        (repo / "binary.bin").write_bytes(b"\x00staged\xff")
        (repo / "remove.txt").unlink()
        _run_git(repo, "add", "text.txt", "binary.bin", "remove.txt")
        (repo / "text.txt").write_bytes(b"staged then worktree\n")
        (repo / "binary.bin").write_bytes(b"\x00worktree\xff")
    index_state = _run_git(repo, "ls-files", "--stage", "-z")
    index_sha = sha256(index_state)
    patches = {
        "index.patch": _run_git(repo, "diff", "--binary", "--cached", "HEAD"),
        "unstaged.patch": _run_git(repo, "diff", "--binary"),
        "tracked.patch": _run_git(repo, "diff", "--binary", "HEAD"),
    }
    return repo, head, index_sha, patches


def _objects(repo: Path) -> Path:
    object_path = _run_git(
        repo, "rev-parse", "--path-format=absolute", "--git-path", "objects"
    ).decode()
    return Path(object_path.strip())


def test_staged_unstaged_binary_and_deletion_replay_to_same_final_index(tmp_path: Path) -> None:
    repo, head, index_sha, patches = _make_repo(tmp_path)
    before_index = _run_git(repo, "ls-files", "--stage", "-z")
    before_refs = _run_git(repo, "show-ref")

    result = replay_indexes(_objects(repo), head, index_sha, patches, tmp_path / "isolated")

    assert result["status"] == "PASS"
    assert result["snapshot_index_sha256"] == index_sha
    assert result["final_indexes_equal"] is True
    assert result["replayed_index_sha256"] == result["tracked_index_sha256"]
    assert result["index_patch"] == "APPLIED"
    assert result["unstaged_patch"] == "APPLIED"
    assert result["tracked_patch"] == "APPLIED"
    assert _run_git(repo, "ls-files", "--stage", "-z") == before_index
    assert _run_git(repo, "show-ref") == before_refs


def test_empty_patches_are_explicit_noops(tmp_path: Path) -> None:
    repo, head, index_sha, patches = _make_repo(tmp_path, changed=False)
    assert patches == {"index.patch": b"", "unstaged.patch": b"", "tracked.patch": b""}

    result = replay_indexes(_objects(repo), head, index_sha, patches, tmp_path / "isolated")

    assert result["status"] == "PASS"
    assert result["index_patch"] == "NOOP_EMPTY"
    assert result["unstaged_patch"] == "NOOP_EMPTY"
    assert result["tracked_patch"] == "NOOP_EMPTY"


def test_wrong_patch_order_is_rejected_before_saved_index_gate(tmp_path: Path) -> None:
    repo, head, index_sha, patches = _make_repo(tmp_path)
    reversed_patches = {
        "index.patch": patches["unstaged.patch"],
        "unstaged.patch": patches["index.patch"],
        "tracked.patch": patches["tracked.patch"],
    }

    with pytest.raises(RehearsalError, match="GIT_APPLY_FAILED"):
        replay_indexes(_objects(repo), head, index_sha, reversed_patches, tmp_path / "isolated")


def test_missing_source_object_holds_without_fetch(tmp_path: Path) -> None:
    repo, _, index_sha, patches = _make_repo(tmp_path)

    with pytest.raises(RehearsalError, match="GIT_CAT_FILE_FAILED"):
        replay_indexes(
            _objects(repo),
            "0" * 40,
            index_sha,
            patches,
            tmp_path / "isolated",
        )


def test_path_escape_patch_is_rejected_in_private_index(tmp_path: Path) -> None:
    repo, head, index_sha, patches = _make_repo(tmp_path)
    escape = (
        b"diff --git a/../escape b/../escape\n"
        b"new file mode 100644\n"
        b"--- /dev/null\n"
        b"+++ b/../escape\n"
        b"@@ -0,0 +1 @@\n"
        b"+outside\n"
    )
    patches["tracked.patch"] = escape

    with pytest.raises(RehearsalError, match="GIT_APPLY_FAILED"):
        replay_indexes(_objects(repo), head, index_sha, patches, tmp_path / "isolated")


def _make_saved_row(
    tmp_path: Path,
) -> tuple[dict[str, str], dict[str, str], list[dict[str, Any]], Path]:
    root = tmp_path / "saved"
    directory = root / "batch-test" / "tree-test"
    directory.mkdir(parents=True)
    source = "/synthetic/source/worktree"
    key = hashlib.sha256(source.encode()).hexdigest()
    head = "a" * 40
    patch_contents = {
        "index.patch": b"",
        "unstaged.patch": b"",
        "tracked.patch": b"",
        "untracked.tar.gz": b"unused",
        "verify.index": b"unused",
    }
    meta: dict[str, Any] = {
        "path": source,
        "snapshot": {"head": head, "index_sha256": "b" * 64},
        "artifacts": {},
    }
    for name, content in patch_contents.items():
        (directory / name).write_bytes(content)
        meta["artifacts"][name] = sha256(content)
    meta_bytes = json.dumps(meta, sort_keys=True).encode()
    (directory / "meta.json").write_bytes(meta_bytes)
    meta_sha = sha256(meta_bytes)
    saved_bytes = len(meta_bytes) + sum(map(len, patch_contents.values()))
    base = {
        "source_row": "1",
        "source_key_sha256": key,
        "head": head,
        "local_status": "COMMIT",
        "bundle_status": "NONE",
        "classification": "LOCAL_BASE",
        "reason": "",
        "historical_removed": "True",
    }
    restore = {
        "source_row": "1",
        "source_key_sha256": key,
        "meta_sha256": meta_sha,
        "head": head,
        "artifact_count": str(len(patch_contents)),
        "verified_bytes_including_meta": str(saved_bytes),
        "pinned_log_match_count": "1",
        "pinned_removed_event": "True",
        "validation_status": "BYTES_VERIFIED",
        "issue_codes": "",
        "restore_status": "NOT_RUN",
        "next_step": "RESTORE_REVIEW_PRIORITY",
    }
    candidate = {
        "path": source,
        "directory": str(directory),
        "meta_sha256": meta_sha,
        "saved_bytes": saved_bytes,
    }
    return base, restore, [candidate], root


def test_join_requires_source_row_path_hash_head_and_meta_hash(tmp_path: Path) -> None:
    base, restore, candidates, root = _make_saved_row(tmp_path)

    loaded = load_saved_input(base, restore, candidates, root)

    assert loaded.source_row == "1"
    assert loaded.head == base["head"]
    assert set(loaded.patches) == {"index.patch", "unstaged.patch", "tracked.patch"}
    candidates[0]["meta_sha256"] = "0" * 64
    with pytest.raises(RehearsalError, match="MANIFEST_IDENTITY_AMBIGUOUS"):
        load_saved_input(base, restore, candidates, root)


def test_changed_patch_hash_holds(tmp_path: Path) -> None:
    base, restore, candidates, root = _make_saved_row(tmp_path)
    directory = Path(candidates[0]["directory"])
    (directory / "tracked.patch").write_bytes(b"changed")

    with pytest.raises(RehearsalError, match="PATCH_HASH_MISMATCH"):
        load_saved_input(base, restore, candidates, root)


def test_saved_size_mismatch_holds(tmp_path: Path) -> None:
    base, restore, candidates, root = _make_saved_row(tmp_path)
    candidates[0]["saved_bytes"] = int(candidates[0]["saved_bytes"]) + 1

    with pytest.raises(RehearsalError, match="SAVED_SIZE_MISMATCH"):
        load_saved_input(base, restore, candidates, root)


def test_symlinked_saved_directory_is_rejected(tmp_path: Path) -> None:
    base, restore, candidates, root = _make_saved_row(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    link = root / "batch-test" / "tree-link"
    link.symlink_to(outside, target_is_directory=True)
    candidates[0]["directory"] = str(link)

    with pytest.raises(RehearsalError, match="MANIFEST_IDENTITY_AMBIGUOUS"):
        load_saved_input(base, restore, candidates, root)


def test_same_head_different_source_keys_do_not_share_masked_identity() -> None:
    key_a = hashlib.sha256(b"source-a").hexdigest()
    key_b = hashlib.sha256(b"source-b").hexdigest()
    head = "c" * 40
    meta = "d" * 64
    token_a = sha256(f"{key_a}:{head}:{meta}".encode("ascii"))[:20]
    token_b = sha256(f"{key_b}:{head}:{meta}".encode("ascii"))[:20]

    assert token_a != token_b


def test_untracked_payload_is_not_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base, restore, candidates, root = _make_saved_row(tmp_path)
    archive = Path(candidates[0]["directory"]) / "untracked.tar.gz"
    original_read_bytes = Path.read_bytes

    def guarded_read_bytes(path: Path) -> bytes:
        if path == archive:
            raise AssertionError("untracked archive must not be opened")
        return original_read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", guarded_read_bytes)
    loaded = load_saved_input(base, restore, candidates, root)

    assert set(loaded.patches) == {"index.patch", "unstaged.patch", "tracked.patch"}


def _write_synthetic_tar(path: Path, entries: list[dict[str, Any]]) -> None:
    with tarfile.open(path, mode="w:gz") as archive:
        for entry in entries:
            member = tarfile.TarInfo(entry["name"])
            member.mode = entry.get("mode", 0o644)
            kind = entry.get("kind", "file")
            if kind == "file":
                payload = entry.get("data", b"")
                member.size = len(payload)
                archive.addfile(member, io.BytesIO(payload))
            elif kind == "symlink":
                member.type = tarfile.SYMTYPE
                member.linkname = entry["linkname"]
                member.size = 0
                archive.addfile(member)
            elif kind == "hardlink":
                member.type = tarfile.LNKTYPE
                member.linkname = entry.get("linkname", "target")
                member.size = 0
                archive.addfile(member)
            elif kind == "device":
                member.type = tarfile.CHRTYPE
                member.devmajor = 1
                member.devminor = 3
                member.size = 0
                archive.addfile(member)
            else:
                raise AssertionError("unknown synthetic member kind")


def _make_archive_fixture(
    tmp_path: Path,
    entries: list[dict[str, Any]],
    *,
    expected_files: dict[str, dict[str, Any]] | None = None,
    untracked: list[str] | None = None,
) -> tuple[Path, str, Path]:
    archive_path = tmp_path / "untracked.tar.gz"
    _write_synthetic_tar(archive_path, entries)
    if expected_files is None:
        expected_files = {}
        for entry in entries:
            if entry["kind"] == "file":
                expected_files[entry["name"]] = {
                    "kind": "file",
                    "mode": stat.S_IMODE(entry.get("mode", 0o644)),
                    "sha256": sha256(entry.get("data", b"")),
                }
            elif entry["kind"] == "symlink":
                expected_files[entry["name"]] = {
                    "kind": "symlink",
                    "sha256": sha256(os.fsencode(entry["linkname"])),
                }
    if untracked is None:
        untracked = [entry["name"] for entry in entries]
    meta = {
        "snapshot": {"head": "a" * 40, "untracked": untracked, "files": expected_files},
        "artifacts": {"untracked.tar.gz": sha256(archive_path.read_bytes())},
    }
    meta_bytes = (json.dumps(meta, sort_keys=True, separators=(",", ":")) + "\n").encode()
    meta_path = tmp_path / "meta.json"
    meta_path.write_bytes(meta_bytes)
    return meta_path, sha256(meta_bytes), archive_path


def _replace_fixture_archive(
    fixture: tuple[Path, str, Path], archive_bytes: bytes
) -> tuple[Path, str, Path]:
    meta_path, _, archive_path = fixture
    archive_path.write_bytes(archive_bytes)
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["artifacts"]["untracked.tar.gz"] = sha256(archive_bytes)
    meta_bytes = (json.dumps(meta, sort_keys=True, separators=(",", ":")) + "\n").encode()
    meta_path.write_bytes(meta_bytes)
    return meta_path, sha256(meta_bytes), archive_path


def _verify_fixture(fixture: tuple[Path, str, Path]) -> dict[str, Any]:
    meta_path, meta_sha, archive_path = fixture
    return verify_untracked_archive(meta_path, meta_sha, archive_path)


def _run_verification_cli(
    fixture: tuple[Path, str, Path], output: Path
) -> subprocess.CompletedProcess[str]:
    meta_path, meta_sha, archive_path = fixture
    repo = Path(__file__).parents[2]
    script = repo / "tools" / "msa_salvage_rehearsal.py"
    environment = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(output.parent),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": str(repo / "src"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
    }
    return subprocess.run(
        [
            sys.executable,
            str(script),
            "verify-untracked",
            "--meta",
            str(meta_path),
            "--meta-sha256",
            meta_sha,
            "--archive",
            str(archive_path),
            "--output",
            str(output),
        ],
        cwd=repo,
        env=environment,
        capture_output=True,
        check=False,
        text=True,
    )


def test_untracked_archive_verifies_empty_tar_in_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def reject_network(*args: object, **kwargs: object) -> None:
        raise AssertionError("verifier must not access the network")

    monkeypatch.setattr(socket, "socket", reject_network)
    monkeypatch.setattr(socket, "create_connection", reject_network)
    result = _verify_fixture(_make_archive_fixture(tmp_path, []))

    assert result["status"] == "PASS"
    assert result["expected_files"] == result["archive_members"] == 0
    assert result["extraction"] == "NOT_PERFORMED"
    assert result["stream_complete"] is True
    assert not (tmp_path / "restore").exists()


def test_untracked_archive_rejects_nonzero_tail_buffered_after_tar_end(tmp_path: Path) -> None:
    fixture = _make_archive_fixture(tmp_path, [])
    _, _, archive_path = fixture
    payload = gzip.decompress(archive_path.read_bytes())
    fixture = _replace_fixture_archive(fixture, gzip.compress(payload + b"\x01", mtime=0))

    result = _verify_fixture(fixture)

    assert result["status"] == "HOLD"
    assert "TRAILING_ARCHIVE_DATA" in result["reason_codes"]
    assert result["stream_complete"] is True


def test_untracked_archive_rejects_nonzero_tail_after_multiple_zero_blocks(
    tmp_path: Path,
) -> None:
    fixture = _make_archive_fixture(tmp_path, [])
    _, _, archive_path = fixture
    payload = gzip.decompress(archive_path.read_bytes())
    fixture = _replace_fixture_archive(
        fixture, gzip.compress(payload + (b"\x00" * (20 * 1024)) + b"tail", mtime=0)
    )

    result = _verify_fixture(fixture)

    assert result["status"] == "HOLD"
    assert "TRAILING_ARCHIVE_DATA" in result["reason_codes"]
    assert result["stream_complete"] is True


def test_untracked_archive_rejects_concatenated_gzip_tar_payload(tmp_path: Path) -> None:
    fixture = _make_archive_fixture(tmp_path, [{"kind": "file", "name": "first", "data": b"a"}])
    _, _, archive_path = fixture
    first_tar = gzip.decompress(archive_path.read_bytes())
    second = tmp_path / "second.tar.gz"
    _write_synthetic_tar(second, [{"kind": "file", "name": "second", "data": b"b"}])
    second_tar = gzip.decompress(second.read_bytes())
    fixture = _replace_fixture_archive(
        fixture, gzip.compress(first_tar, mtime=0) + gzip.compress(second_tar, mtime=0)
    )

    result = _verify_fixture(fixture)

    assert result["status"] == "HOLD"
    assert "TRAILING_ARCHIVE_DATA" in result["reason_codes"]
    assert result["stream_complete"] is True


def test_untracked_archive_rejects_missing_tar_terminator_in_valid_gzip(tmp_path: Path) -> None:
    fixture = _make_archive_fixture(tmp_path, [{"kind": "file", "name": "first", "data": b"a"}])
    _, _, archive_path = fixture
    payload = gzip.decompress(archive_path.read_bytes())
    fixture = _replace_fixture_archive(fixture, gzip.compress(payload[:1024], mtime=0))

    result = _verify_fixture(fixture)

    assert result["status"] == "HOLD"
    assert "ARCHIVE_TERMINATOR_MISSING" in result["reason_codes"]
    assert result["stream_complete"] is False


def test_untracked_archive_rejects_bad_gzip_crc(tmp_path: Path) -> None:
    fixture = _make_archive_fixture(tmp_path, [{"kind": "file", "name": "first", "data": b"a"}])
    _, _, archive_path = fixture
    corrupted = bytearray(archive_path.read_bytes())
    corrupted[-8] ^= 1
    fixture = _replace_fixture_archive(fixture, bytes(corrupted))

    result = _verify_fixture(fixture)

    assert result["status"] == "HOLD"
    assert "ARCHIVE_STREAM_INVALID" in result["reason_codes"]
    assert result["stream_complete"] is False


def test_untracked_archive_accepts_zero_padding_and_pax_long_path(tmp_path: Path) -> None:
    name = "segment/" + ("long-name-" * 12) + "file.txt"
    fixture = _make_archive_fixture(
        tmp_path,
        [
            {"kind": "file", "name": name, "data": b"ok"},
            {"kind": "file", "name": "full-zero-block.bin", "data": b"\x00" * 512},
        ],
    )
    _, _, archive_path = fixture
    payload = gzip.decompress(archive_path.read_bytes())
    fixture = _replace_fixture_archive(
        fixture, gzip.compress(payload + (b"\x00" * (20 * 1024)), mtime=0)
    )

    result = _verify_fixture(fixture)

    assert result["status"] == "PASS"
    assert result["archive_members"] == 2
    assert result["matched_files"] == 2
    assert result["stream_complete"] is True


def test_untracked_archive_verifies_binary_and_executable_mode(tmp_path: Path) -> None:
    fixture = _make_archive_fixture(
        tmp_path,
        [
            {"kind": "file", "name": "binary.bin", "data": b"\x00\xffpayload"},
            {"kind": "file", "name": "bin/run", "data": b"#!/bin/sh\n", "mode": 0o755},
        ],
    )

    result = _verify_fixture(fixture)

    assert result["status"] == "PASS"
    assert result["matched_files"] == 2
    assert result["content_mismatches"] == result["mode_mismatches"] == 0


def test_untracked_archive_verifies_unicode_and_safe_relative_symlink(tmp_path: Path) -> None:
    fixture = _make_archive_fixture(
        tmp_path,
        [
            {"kind": "file", "name": "資料/內容.bin", "data": b"value"},
            {"kind": "symlink", "name": "links/current", "linkname": "../資料/內容.bin"},
        ],
    )

    result = _verify_fixture(fixture)

    assert result["status"] == "PASS"
    assert result["matched_files"] == 2
    assert result["type_mismatches"] == 0


def test_untracked_archive_reports_symlink_text_mismatch(tmp_path: Path) -> None:
    fixture = _make_archive_fixture(
        tmp_path,
        [{"kind": "symlink", "name": "link", "linkname": "target"}],
        expected_files={"link": {"kind": "symlink", "sha256": sha256(b"other")}},
    )

    result = _verify_fixture(fixture)

    assert result["status"] == "HOLD"
    assert result["symlink_mismatches"] == 1
    assert "SYMLINK_TEXT_MISMATCH" in result["reason_codes"]


def test_untracked_archive_rejects_escaping_symlink(tmp_path: Path) -> None:
    result = _verify_fixture(
        _make_archive_fixture(
            tmp_path, [{"kind": "symlink", "name": "link", "linkname": "../../outside"}]
        )
    )

    assert result["status"] == "HOLD"
    assert "UNSAFE_SYMLINK_TARGET" in result["reason_codes"]


def test_untracked_archive_rejects_symlink_chain_without_target_context(tmp_path: Path) -> None:
    fixture = _make_archive_fixture(
        tmp_path,
        [
            {"kind": "symlink", "name": "dir", "linkname": "safe"},
            {"kind": "symlink", "name": "link", "linkname": "dir/file"},
        ],
    )

    result = _verify_fixture(fixture)

    assert result["status"] == "HOLD"
    assert "SYMLINK_CHAIN_UNVERIFIED" in result["reason_codes"]


def test_untracked_archive_rejects_duplicate_member_name(tmp_path: Path) -> None:
    result = _verify_fixture(
        _make_archive_fixture(
            tmp_path,
            [
                {"kind": "file", "name": "same", "data": b"one"},
                {"kind": "file", "name": "same", "data": b"two"},
            ],
            untracked=["same"],
        )
    )

    assert result["status"] == "HOLD"
    assert result["duplicates"] == 1
    assert "DUPLICATE_ARCHIVE_PATH" in result["reason_codes"]


@pytest.mark.parametrize("member_kind", ["hardlink", "device"])
def test_untracked_archive_rejects_hardlinks_and_devices(tmp_path: Path, member_kind: str) -> None:
    result = _verify_fixture(
        _make_archive_fixture(
            tmp_path,
            [{"kind": member_kind, "name": "special"}],
            expected_files={},
            untracked=[],
        )
    )

    assert result["status"] == "HOLD"
    assert result["type_mismatches"] == 1
    assert "UNSUPPORTED_MEMBER_TYPE" in result["reason_codes"]


def test_untracked_archive_reports_missing_and_extra_members(tmp_path: Path) -> None:
    expected = {"missing": {"kind": "file", "mode": 0o644, "sha256": "b" * 64}}
    fixture = _make_archive_fixture(
        tmp_path,
        [{"kind": "file", "name": "extra", "data": b"x"}],
        expected_files=expected,
        untracked=["missing"],
    )

    result = _verify_fixture(fixture)

    assert result["status"] == "HOLD"
    assert result["missing"] == 1
    assert result["extra"] == 1
    assert {"EXPECTED_MEMBER_MISSING", "UNEXPECTED_MEMBER"}.issubset(result["reason_codes"])


def test_untracked_archive_reports_content_and_mode_mismatch(tmp_path: Path) -> None:
    expected = {
        "file": {"kind": "file", "mode": 0o600, "sha256": "b" * 64},
    }
    result = _verify_fixture(
        _make_archive_fixture(
            tmp_path,
            [{"kind": "file", "name": "file", "data": b"actual", "mode": 0o644}],
            expected_files=expected,
        )
    )

    assert result["status"] == "HOLD"
    assert result["content_mismatches"] == result["mode_mismatches"] == 1
    assert {"CONTENT_HASH_MISMATCH", "MODE_MISMATCH"}.issubset(result["reason_codes"])


@pytest.mark.parametrize(
    "names",
    [
        ["../escape"],
        [".git/config"],
        ["Readme", "README"],
        ["folder", "folder/child"],
        ["café.txt", "cafe\u0301.txt"],
    ],
)
def test_untracked_archive_rejects_unsafe_and_colliding_destinations(
    tmp_path: Path, names: list[str]
) -> None:
    entries = [{"kind": "file", "name": name, "data": b"x"} for name in names]
    fixture = _make_archive_fixture(tmp_path, entries)

    result = _verify_fixture(fixture)

    assert result["status"] == "HOLD"
    assert result["reason_codes"]
    assert not (tmp_path / "restore").exists()


def test_untracked_archive_detects_collision_with_tracked_snapshot_path(tmp_path: Path) -> None:
    fixture = _make_archive_fixture(
        tmp_path,
        [{"kind": "file", "name": "tracked", "data": b"x"}],
        expected_files={
            "tracked": {"kind": "file", "mode": 0o644, "sha256": sha256(b"x")},
            "TRACKED": {"kind": "file", "mode": 0o644, "sha256": sha256(b"other")},
        },
        untracked=["tracked"],
    )
    result = _verify_fixture(fixture)

    assert result["status"] == "HOLD"
    assert "SNAPSHOT_PATH_CONFLICT" in result["reason_codes"]


def test_untracked_archive_rejects_archive_hash_mismatch_without_parsing(tmp_path: Path) -> None:
    fixture = _make_archive_fixture(tmp_path, [{"kind": "file", "name": "x", "data": b"x"}])
    meta_path, meta_sha, archive_path = fixture
    with archive_path.open("ab") as stream:
        stream.write(b"tamper")

    result = verify_untracked_archive(meta_path, meta_sha, archive_path)

    assert result["status"] == "HOLD"
    assert result["archive_sha256_match"] is False
    assert result["stream_complete"] is False
    assert "ARCHIVE_HASH_MISMATCH" in result["reason_codes"]


def test_untracked_archive_rejects_metadata_hash_mismatch_without_parsing(tmp_path: Path) -> None:
    fixture = _make_archive_fixture(tmp_path, [])
    meta_path, meta_sha, archive_path = fixture

    result = verify_untracked_archive(meta_path, "0" * 64, archive_path)

    assert meta_sha != "0" * 64
    assert result["status"] == "HOLD"
    assert result["metadata_sha256_match"] is False
    assert "META_HASH_MISMATCH" in result["reason_codes"]


def test_untracked_archive_rejects_truncated_gzip_stream(tmp_path: Path) -> None:
    fixture = _make_archive_fixture(tmp_path, [{"kind": "file", "name": "x", "data": b"x"}])
    meta_path, _, archive_path = fixture
    archive_bytes = archive_path.read_bytes()[:-8]
    archive_path.write_bytes(archive_bytes)
    meta = json.loads(meta_path.read_text())
    meta["artifacts"]["untracked.tar.gz"] = sha256(archive_bytes)
    meta_bytes = json.dumps(meta).encode()
    meta_path.write_bytes(meta_bytes)

    result = verify_untracked_archive(meta_path, sha256(meta_bytes), archive_path)

    assert result["status"] == "HOLD"
    assert result["stream_complete"] is False
    assert "ARCHIVE_STREAM_INVALID" in result["reason_codes"]


def test_untracked_archive_obeys_expansion_and_file_count_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tools.msa_salvage_rehearsal as rehearsal

    fixture = _make_archive_fixture(tmp_path, [{"kind": "file", "name": "x", "data": b"12345"}])
    monkeypatch.setattr(rehearsal, "MAX_ARCHIVE_EXPANDED_BYTES", 10)
    result = _verify_fixture(fixture)
    assert result["status"] == "HOLD"
    assert "EXPANDED_SIZE_LIMIT" in result["reason_codes"]

    monkeypatch.setattr(rehearsal, "MAX_ARCHIVE_EXPANDED_BYTES", 256 * 1024 * 1024)
    monkeypatch.setattr(rehearsal, "MAX_ARCHIVE_FILES", 0)
    result = _verify_fixture(fixture)
    assert result["status"] == "HOLD"
    assert "FILE_COUNT_LIMIT" in result["reason_codes"]


def test_untracked_archive_rejects_existing_cli_output_without_overwrite(
    tmp_path: Path,
) -> None:
    fixture = _make_archive_fixture(tmp_path, [])
    output = tmp_path / "result.json"
    output.write_text("keep-this\n")

    result = _run_verification_cli(fixture, output)

    assert result.returncode == 2
    assert output.read_text() == "keep-this\n"
    assert "OUTPUT_ALREADY_EXISTS" in result.stdout


def test_untracked_archive_cli_returns_masked_summary(
    tmp_path: Path,
) -> None:
    fixture = _make_archive_fixture(
        tmp_path,
        [{"kind": "file", "name": "private/name", "data": b"secret-bytes"}],
    )
    output = tmp_path / "verification.json"

    result = _run_verification_cli(fixture, output)

    assert result.returncode == 0
    assert "STATUS=PASS" in result.stdout
    assert "private/name" not in result.stdout
    assert "secret-bytes" not in result.stdout
    details = json.loads(output.read_text())
    assert details["status"] == "PASS"
    assert details["extraction"] == "NOT_PERFORMED"
    assert "private/name" not in output.read_text()
    assert not (tmp_path / "private").exists()


def _main_cli_setup(tmp_path: Path) -> tuple[dict[str, Path], Path, Path, list[str]]:
    paths = {
        "base_csv": tmp_path / "base.csv",
        "restore_csv": tmp_path / "restore.csv",
        "manifest": tmp_path / "manifest.json",
    }
    for name, path in paths.items():
        path.write_text(f"{name}\n", encoding="utf-8")
    output_root = tmp_path / "output-root"
    output_root.mkdir()
    output = tmp_path / "rehearsal.json"
    arguments = [
        "--base-csv",
        str(paths["base_csv"]),
        "--restore-csv",
        str(paths["restore_csv"]),
        "--manifest",
        str(paths["manifest"]),
        "--saved-root",
        str(tmp_path / "saved"),
        "--source-objects",
        str(tmp_path / "objects"),
        "--output-root",
        str(output_root),
        "--output",
        str(output),
    ]
    return paths, output_root, output, arguments


def _input_hashes(paths: dict[str, Path]) -> dict[str, str]:
    return {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in paths.items()}


def _stub_rehearse(
    calls: list[dict[str, str]],
) -> Callable[[Path, Path, Path, Path, Path, Path, dict[str, str] | None], dict[str, object]]:
    def run(
        _base_csv: Path,
        _restore_csv: Path,
        _manifest: Path,
        _saved_root: Path,
        _source_objects: Path,
        _output_root: Path,
        expected_input_sha256: dict[str, str] | None = None,
    ) -> dict[str, object]:
        selected = expected_input_sha256 or {}
        calls.append(selected)
        return {
            "status": "COMPLETED",
            "pass_count": 6,
            "hold_count": 0,
            "input_sha256": selected,
        }

    return run


def test_main_cli_accepts_all_expected_hashes_and_records_selected_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    paths, _output_root, output, arguments = _main_cli_setup(tmp_path)
    expected = _input_hashes(paths)
    calls: list[dict[str, str]] = []
    monkeypatch.setattr(rehearsal, "rehearse", _stub_rehearse(calls))
    for name, flag in (
        ("base_csv", "--expected-base-csv-sha256"),
        ("restore_csv", "--expected-restore-csv-sha256"),
        ("manifest", "--expected-manifest-sha256"),
    ):
        arguments.extend([flag, expected[name]])

    assert rehearsal.main(arguments) == 0

    result = json.loads(output.read_text(encoding="utf-8"))
    assert calls == [expected]
    assert result["input_sha256"] == expected
    expected_output = f"INPUT_SHA256={json.dumps(expected, sort_keys=True, separators=(',', ':'))}"
    assert expected_output in capsys.readouterr().out


def test_main_cli_uses_current_pinned_hashes_when_expected_hashes_are_omitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths, _output_root, output, arguments = _main_cli_setup(tmp_path)
    expected = _input_hashes(paths)
    calls: list[dict[str, str]] = []
    monkeypatch.setattr(rehearsal, "EXPECTED_INPUT_SHA256", expected)
    monkeypatch.setattr(rehearsal, "rehearse", _stub_rehearse(calls))

    assert rehearsal.main(arguments) == 0

    assert calls == [expected]
    assert json.loads(output.read_text(encoding="utf-8"))["input_sha256"] == expected


def test_main_cli_rejects_partial_expected_hashes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    paths, _output_root, _output, arguments = _main_cli_setup(tmp_path)
    arguments.extend(["--expected-base-csv-sha256", _input_hashes(paths)["base_csv"]])

    assert rehearsal.main(arguments) == 2
    assert "ERROR=EXPECTED_HASHES_INCOMPLETE" in capsys.readouterr().out


def test_main_cli_rejects_malformed_expected_hashes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _paths, _output_root, _output, arguments = _main_cli_setup(tmp_path)
    arguments.extend(
        [
            "--expected-base-csv-sha256",
            "not-a-sha256",
            "--expected-restore-csv-sha256",
            "a" * 64,
            "--expected-manifest-sha256",
            "b" * 64,
        ]
    )

    assert rehearsal.main(arguments) == 2
    assert "ERROR=EXPECTED_HASH_FORMAT_INVALID" in capsys.readouterr().out


def test_main_cli_rejects_input_content_that_does_not_match_supplied_hashes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    paths, _output_root, _output, arguments = _main_cli_setup(tmp_path)
    expected = _input_hashes(paths)
    paths["base_csv"].write_text("changed after hash selection\n", encoding="utf-8")
    for name, flag in (
        ("base_csv", "--expected-base-csv-sha256"),
        ("restore_csv", "--expected-restore-csv-sha256"),
        ("manifest", "--expected-manifest-sha256"),
    ):
        arguments.extend([flag, expected[name]])

    assert rehearsal.main(arguments) == 2
    assert "ERROR=BASE_CSV_HASH_MISMATCH" in capsys.readouterr().out


@pytest.mark.parametrize(
    "entries",
    [
        [{"kind": "file", "name": "A"}, {"kind": "file", "name": "a/b"}],
        [{"kind": "file", "name": "a/b"}, {"kind": "file", "name": "A"}],
        [{"kind": "file", "name": "café"}, {"kind": "file", "name": "cafe\u0301/b"}],
        [{"kind": "file", "name": "cafe\u0301/b"}, {"kind": "file", "name": "café"}],
        [{"kind": "symlink", "name": "self", "linkname": "self"}],
        [{"kind": "symlink", "name": "self", "linkname": "SELF"}],
        [{"kind": "symlink", "name": "link", "linkname": ".git/config"}],
        [{"kind": "symlink", "name": "link", "linkname": ".GiT/../safe"}],
        [
            {"kind": "symlink", "name": "Dir", "linkname": "target"},
            {"kind": "symlink", "name": "link", "linkname": "dir/file"},
        ],
        [
            {"kind": "file", "name": "café/file"},
            {"kind": "symlink", "name": "link", "linkname": "cafe\u0301/file"},
        ],
    ],
)
def test_ambiguous_destinations_hold_and_cli_masks(
    tmp_path: Path, entries: list[dict[str, Any]]
) -> None:
    entries = [
        {**entry, "data": b"private-payload-marker"} if entry["kind"] == "file" else entry
        for entry in entries
    ]
    fixture = _make_archive_fixture(tmp_path, entries)
    output = tmp_path / "result.json"
    result = _verify_fixture(fixture)
    assert result["metadata_sha256_match"] is True
    assert result["status"] == "HOLD"
    cli = _run_verification_cli(fixture, output)
    assert cli.returncode != 0
    report = output.read_text()
    assert json.loads(report)["status"] == "HOLD"
    assert "private-payload-marker" not in cli.stdout + cli.stderr + report
    for entry in entries:
        assert json.dumps(entry["name"]) not in report
        if len(entry["name"]) > 3:
            assert entry["name"] not in cli.stdout + cli.stderr
        assert not (tmp_path / entry["name"]).exists()


def test_normalized_tracked_parent_conflict(tmp_path: Path) -> None:
    fixture = _make_archive_fixture(
        tmp_path,
        [{"kind": "file", "name": "a/b", "data": b"x"}],
        expected_files={
            "A": {"kind": "file", "mode": 0o644, "sha256": sha256(b"t")},
            "a/b": {"kind": "file", "mode": 0o644, "sha256": sha256(b"x")},
        },
        untracked=["a/b"],
    )
    result = _verify_fixture(fixture)
    assert result["metadata_sha256_match"] is True
    assert result["status"] == "HOLD"
    assert "SNAPSHOT_TRACKED_CONFLICT" in result["reason_codes"]


def test_same_prefix_siblings_and_empty_file_are_safe(tmp_path: Path) -> None:
    fixture = _make_archive_fixture(
        tmp_path,
        [
            {"kind": "file", "name": "ab", "data": b""},
            {"kind": "file", "name": "a/b", "data": b"data"},
            {"kind": "symlink", "name": "link", "linkname": "a/b"},
        ],
    )
    assert _verify_fixture(fixture)["status"] == "PASS"


def test_archive_only_normalized_parent_collision_is_rejected(tmp_path: Path) -> None:
    fixture = _make_archive_fixture(
        tmp_path,
        [{"kind": "file", "name": "A"}, {"kind": "file", "name": "a/b"}],
        expected_files={"A": {"kind": "file", "mode": 0o644, "sha256": sha256(b"")}},
        untracked=["A"],
    )
    result = _verify_fixture(fixture)
    assert result["metadata_sha256_match"] is True
    assert result["archive_sha256_match"] is True
    assert result["status"] == "HOLD"
    assert "DESTINATION_PATH_CONFLICT" in result["reason_codes"]


def test_deep_paths_obey_expansion_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import tools.msa_salvage_rehearsal as rehearsal

    name = "/".join(["x"] * 90)
    fixture = _make_archive_fixture(tmp_path, [{"kind": "file", "name": name}])
    monkeypatch.setattr(rehearsal, "MAX_META_BYTES", 2048)
    result = _verify_fixture(fixture)
    assert result["metadata_sha256_match"] is True
    assert result["status"] == "HOLD"
    assert "SNAPSHOT_PATH_CONFLICT" in result["reason_codes"]
