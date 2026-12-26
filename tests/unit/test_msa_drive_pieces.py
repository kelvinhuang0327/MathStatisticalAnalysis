"""Tests for tools/msa_drive_pieces.py (no network; zstd/zsh tests skip when absent)."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from tools import msa_drive_pieces as mdp

CHUNK = 1000
DB = mdp.DEFAULT_DB_NAME
needs_zstd = pytest.mark.skipif(shutil.which("zstd") is None, reason="zstd not installed")
_ZSH = shutil.which("zsh") or "zsh"
needs_zsh = pytest.mark.skipif(shutil.which("zsh") is None, reason="zsh not installed")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _store_like_chunker(pieces: Path, name: str, data: bytes) -> None:
    """Write ``data`` the way rclone chunker stores it (simplejson meta + .rclone_chunk.NNN)."""
    pieces.mkdir(parents=True, exist_ok=True)
    if len(data) < CHUNK:
        (pieces / name).write_bytes(data)
        return
    chunks = [data[i : i + CHUNK] for i in range(0, len(data), CHUNK)]
    for number, chunk in enumerate(chunks, start=1):
        (pieces / f"{name}.rclone_chunk.{number:03d}").write_bytes(chunk)
    meta: dict[str, object] = {"ver": 1, "size": len(data), "nchunks": len(chunks)}
    meta["md5"] = hashlib.md5(data).hexdigest()
    (pieces / name).write_text(json.dumps(meta, separators=(",", ":")), encoding="utf-8")


def _zst(data: bytes) -> bytes:
    return subprocess.run(["zstd", "-q", "-c"], input=data, capture_output=True, check=True).stdout


def _make_backup(
    tmp_path: Path, raw_parts: list[bytes], compress: bool = True
) -> tuple[Path, Path]:
    pieces = tmp_path / "dl" / "replay"
    sums = tmp_path / "dl" / "SHA256SUMS.txt"
    lines: list[str] = []
    for number, raw in enumerate(raw_parts, start=1):
        name = f"{DB}.part-{number:04d}.zst"
        blob = _zst(raw) if compress else raw
        _store_like_chunker(pieces, name, blob)
        lines.append(f"ZST files/{name} {_sha(blob)}")
    lines.append("RAW something-else-ignored")
    sums.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return pieces, sums


def _raw_parts() -> list[bytes]:
    # Incompressible-ish data so composite parts span several chunks; the last part is small.
    seed = hashlib.sha256(b"seed").digest()
    big = b"".join(hashlib.sha256(seed + i.to_bytes(4, "big")).digest() for i in range(300))
    return [big[:4000], big[4000:9600], b"tail-part"]


# ------------------------------------------------------------------ verify-part


def test_verify_part_composite_and_whole(tmp_path: Path) -> None:
    pieces, sums_path = _make_backup(tmp_path, [b"x" * 3500, b"small"], compress=False)
    sums = mdp.load_sums(sums_path)
    composite = mdp.verify_part(pieces, f"{DB}.part-0001.zst", sums)
    whole = mdp.verify_part(pieces, f"{DB}.part-0002.zst", sums)
    assert composite.ok and "4 chunk(s)" in composite.detail
    assert whole.ok and "whole file" in whole.detail


def test_verify_part_ignores_temporary_chunks(tmp_path: Path) -> None:
    pieces, sums_path = _make_backup(tmp_path, [b"y" * 2500], compress=False)
    name = f"{DB}.part-0001.zst"
    (pieces / f"{name}.rclone_chunk.001_njd5n6").write_bytes(b"leftover from a stopped upload")
    (pieces / f"{name}.rclone_chunk.004_abc123").write_bytes(b"leftover")
    assert mdp.verify_part(pieces, name, mdp.load_sums(sums_path)).ok


def test_verify_part_detects_bad_missing_and_stray(tmp_path: Path) -> None:
    pieces, sums_path = _make_backup(tmp_path, [b"z" * 2500], compress=False)
    sums = mdp.load_sums(sums_path)
    name = f"{DB}.part-0001.zst"
    second = pieces / f"{name}.rclone_chunk.002"
    original = second.read_bytes()

    second.write_bytes(b"Q" + original[1:])
    bad = mdp.verify_part(pieces, name, sums)
    assert not bad.ok and "md5 mismatch" in bad.detail and "sha256 mismatch" in bad.detail

    second.write_bytes(original[:-1])
    short = mdp.verify_part(pieces, name, sums)
    assert not short.ok and "size" in short.detail

    second.unlink()
    missing = mdp.verify_part(pieces, name, sums)
    assert not missing.ok and missing.missing == (second.name,)

    second.write_bytes(original)
    (pieces / f"{name}.rclone_chunk.004").write_bytes(b"extra")
    stray = mdp.verify_part(pieces, name, sums)
    assert not stray.ok and "unexpected chunk" in stray.detail

    assert not mdp.verify_part(pieces, "not-listed.zst", sums).ok


def test_verify_cli_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pieces, sums_path = _make_backup(tmp_path, [b"a" * 1500, b"b" * 10], compress=False)
    args = ["verify-part", "--pieces", str(pieces), "--sums", str(sums_path)]
    assert mdp.main(args) == mdp.EXIT_OK
    assert "SUMMARY ok=2 bad=0" in capsys.readouterr().out
    (pieces / f"{DB}.part-0002.zst").write_bytes(b"c" * 10)
    assert mdp.main(args) == mdp.EXIT_BAD_PART


# ------------------------------------------------------------------ restore


@needs_zstd
def test_restore_rebuilds_and_matches_raw_sha(tmp_path: Path) -> None:
    parts = _raw_parts()
    pieces, sums = _make_backup(tmp_path, parts)
    target = tmp_path / "out" / "replay.sqlite3"
    target.parent.mkdir()
    want = _sha(b"".join(parts))
    assert mdp.restore(pieces, sums, target, want, nparts=3) == mdp.EXIT_OK
    assert target.read_bytes() == b"".join(parts)
    # Running again is a no-op that still checks the whole file.
    assert mdp.restore(pieces, sums, target, want) == mdp.EXIT_OK


@needs_zstd
def test_restore_raw_mismatch_is_non_zero(tmp_path: Path) -> None:
    pieces, sums = _make_backup(tmp_path, _raw_parts())
    target = tmp_path / "replay.sqlite3"
    assert mdp.restore(pieces, sums, target, "0" * 64) == mdp.EXIT_RAW_MISMATCH


@needs_zstd
def test_restore_bad_part_truncates_and_resumes(tmp_path: Path) -> None:
    parts = _raw_parts()
    pieces, sums = _make_backup(tmp_path, parts)
    target = tmp_path / "replay.sqlite3"
    want = _sha(b"".join(parts))
    chunk = pieces / f"{DB}.part-0002.zst.rclone_chunk.002"
    good = chunk.read_bytes()

    chunk.unlink()
    assert mdp.restore(pieces, sums, target, want) == mdp.EXIT_MISSING
    assert target.stat().st_size == len(parts[0])

    chunk.write_bytes(bytes([good[0] ^ 1]) + good[1:])
    assert mdp.restore(pieces, sums, target, want) == mdp.EXIT_BAD_PART
    assert target.stat().st_size == len(parts[0])

    chunk.write_bytes(good)
    assert mdp.restore(pieces, sums, target, want) == mdp.EXIT_OK
    assert _sha(target.read_bytes()) == want


@needs_zstd
def test_restore_resumes_after_interrupted_append(tmp_path: Path) -> None:
    parts = _raw_parts()
    pieces, sums = _make_backup(tmp_path, parts)
    target = tmp_path / "replay.sqlite3"
    want = _sha(b"".join(parts))
    chunk = pieces / f"{DB}.part-0003.zst"
    held = chunk.read_bytes()
    chunk.unlink()
    assert mdp.restore(pieces, sums, target, want) == mdp.EXIT_MISSING
    # Simulate a kill in the middle of decompressing part 3: bytes past the record.
    with target.open("ab") as stream:
        stream.write(b"half-written")
    chunk.write_bytes(held)
    assert mdp.restore(pieces, sums, target, want) == mdp.EXIT_OK
    assert target.read_bytes() == b"".join(parts)


@needs_zstd
def test_restore_zstd_failure_truncates(tmp_path: Path) -> None:
    parts = _raw_parts()
    pieces, sums_path = _make_backup(tmp_path, parts)
    # A part whose listed SHA matches but whose bytes are not zstd.
    name = f"{DB}.part-0002.zst"
    for leftover in pieces.glob(f"{name}*"):
        leftover.unlink()
    _store_like_chunker(pieces, name, b"not zstd at all")
    text = sums_path.read_text(encoding="utf-8")
    text = re.sub(
        rf"ZST files/{re.escape(name)} \S+", f"ZST files/{name} {_sha(b'not zstd at all')}", text
    )
    sums_path.write_text(text, encoding="utf-8")
    target = tmp_path / "replay.sqlite3"
    assert mdp.restore(pieces, sums_path, target, "0" * 64) == mdp.EXIT_BAD_PART
    assert target.stat().st_size == len(parts[0])


@needs_zstd
def test_restore_refuses_unknown_target_and_bad_sums(tmp_path: Path) -> None:
    pieces, sums = _make_backup(tmp_path, _raw_parts())
    target = tmp_path / "existing.sqlite3"
    target.write_bytes(b"someone else's file")
    with pytest.raises(mdp.PiecesError, match="without progress"):
        mdp.restore(pieces, sums, target, "0" * 64)
    assert target.read_bytes() == b"someone else's file"
    with pytest.raises(mdp.PiecesError, match="--nparts"):
        mdp.restore(pieces, sums, tmp_path / "new.sqlite3", "0" * 64, nparts=5)
    gap = tmp_path / "gap.txt"
    gap.write_text(f"ZST files/{DB}.part-0002.zst {'a' * 64}\n", encoding="utf-8")
    with pytest.raises(mdp.PiecesError, match="without gaps"):
        mdp.restore(pieces, gap, tmp_path / "new.sqlite3", "0" * 64)


# ------------------------------------------------------------------ emit-upload


def _plan(root: Path, sha: str = "a" * 64) -> mdp.UploadPlan:
    return mdp.UploadPlan(
        project_root=str(root),
        rclone_remote="msa-gdrive",
        backup_folder="BACKUP test folder",
        dest_folder="BACKUP-pieces",
        expected_db_sha256=sha,
        nparts=2,
        root_folder_id="rootIdForTest_1",
    )


def test_emit_upload_is_paste_safe(tmp_path: Path) -> None:
    script = mdp.render_upload_script(_plan(tmp_path))
    assert not script.startswith("#!") and "\n#!" not in script
    assert re.search(r"!\S", script) is None
    assert "\t" not in script
    for flag in (
        "--retries 20",
        "--low-level-retries 50",
        "--buffer-size 128M",
        "--tpslimit 4",
        "--drive-pacer-min-sleep 200ms",
        "--transfers 3",
        "RCLONE_CONFIG_MSAPIECES_TYPE=chunker",
        "RCLONE_CONFIG_MSAPIECES_CHUNK_SIZE='7M'",
        "caffeinate -i rclone copy",
    ):
        assert flag in script
    # Freshness check comes before any rclone call; COMPLETE.txt is the last upload.
    assert script.index("MERGE_CHANGELOG.jsonl") < script.index("rclone listremotes")
    uploads = [m.start() for m in re.finditer(r"rclone copyto", script)]
    assert script.index('COMPLETE.txt" "${RF[@]}"') >= uploads[-1]


def test_emit_upload_has_no_skip_option(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        mdp.main(["emit-upload", "--help"])
    help_text = capsys.readouterr().out.lower()
    assert "--project-root" in help_text
    assert not any(word in help_text for word in ("skip", "force", "no-check"))


def _cli_args() -> list[str]:
    return [
        *("--project-root", "/srv/project", "--rclone-remote", "msa-gdrive"),
        *("--backup-folder", "B", "--dest-folder", "D"),
        *("--expected-db-sha256", "b" * 64, "--nparts", "3"),
    ]


def test_emit_upload_cli_and_rejections(capsys: pytest.CaptureFixture[str]) -> None:
    assert mdp.main(["emit-upload", *_cli_args()]) == mdp.EXIT_OK
    out = capsys.readouterr().out
    assert "NPARTS=3" in out and "--drive-root-folder-id" not in out
    bad_cases = [
        ["--expected-db-sha256", "XYZ"],
        ["--chunk-size", "12M"],
        ["--backup-folder", "it's"],
        ["--dest-folder", "wow!x"],
        ["--project-root", "relative/path"],
        ["--rclone-remote", "bad remote"],
    ]
    for override in bad_cases:
        args = _cli_args()
        if override[0] in args:
            args[args.index(override[0]) + 1] = override[1]
        else:
            args += override
        assert mdp.main(["emit-upload", *args]) == mdp.EXIT_STATE, override


def _project(tmp_path: Path, last_sha: str) -> Path:
    root = tmp_path / "project"
    databases = root / "data" / "databases"
    databases.mkdir(parents=True)
    lines = [json.dumps({"after_sha256": "c" * 64}), json.dumps({"after_sha256": last_sha}), ""]
    (databases / "MERGE_CHANGELOG.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return root


_SCRIPT_TOOLS = ("grep", "tail", "head", "date", "mkdir", "tee", "wc", "sed", "cat")


def _run_script(tmp_path: Path, script: str) -> subprocess.CompletedProcess[str]:
    # A PATH with only basic tools and no rclone: the runs below stop before any upload.
    tool_bin = tmp_path / "bin"
    tool_bin.mkdir(exist_ok=True)
    for tool in _SCRIPT_TOOLS:
        found = shutil.which(tool)
        if found is None:
            pytest.skip(f"{tool} not installed")
        if not (tool_bin / tool).exists():
            (tool_bin / tool).symlink_to(found)
    env = {"PATH": str(tool_bin), "HOME": str(tmp_path), "LANG": "C.UTF-8"}
    return subprocess.run(
        [_ZSH, "-f", "-c", script], capture_output=True, text=True, env=env, timeout=60
    )


@needs_zsh
def test_generated_script_stops_on_stale_backup(tmp_path: Path) -> None:
    root = _project(tmp_path, "d" * 64)
    result = _run_script(tmp_path, mdp.render_upload_script(_plan(root, sha="a" * 64)))
    assert result.returncode != 0
    assert "STOP 備份已過期" in result.stdout
    assert "MSA_PIECES_RC=12" in result.stdout
    assert "2/7" not in result.stdout


@needs_zsh
def test_generated_script_passes_freshness_then_needs_rclone(tmp_path: Path) -> None:
    root = _project(tmp_path, "a" * 64)
    result = _run_script(tmp_path, mdp.render_upload_script(_plan(root, sha="a" * 64)))
    assert "寫入紀錄最後一筆與備份相符" in result.stdout
    assert "STOP 找不到 rclone" in result.stdout
    assert "MSA_PIECES_RC=10" in result.stdout
    assert (root / mdp.DEFAULT_WORK_DIR / "upload.log").is_file()


@needs_zsh
def test_generated_script_missing_root(tmp_path: Path) -> None:
    result = _run_script(tmp_path, mdp.render_upload_script(_plan(tmp_path / "nope")))
    assert "MSA_PIECES_RC=10" in result.stdout
    assert not (tmp_path / "nope").exists()


def test_parse_size() -> None:
    assert mdp.parse_size("7M") == 7 << 20
    assert mdp.parse_size("512k") == 512 << 10
    with pytest.raises(mdp.PiecesError):
        mdp.parse_size("7MB")
