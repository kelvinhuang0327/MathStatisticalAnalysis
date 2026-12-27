"""Move a formal DB backup through Drive in pieces under 10 MB, then verify and restore it.

The Drive connector used by cloud tasks cannot download files of 10 MB or more,
while the formal DB backup is stored as large zstd parts. This tool has three
subcommands:

``emit-upload``
    Print a zsh script for the Owner's Mac. It first checks that the last
    ``after_sha256`` in ``data/databases/MERGE_CHANGELOG.jsonl`` equals the backup
    SHA (a backup older than the latest formal write is refused, with no way to
    skip the check), then copies the backup parts into an rclone ``chunker``
    remote (7 MiB chunks by default), uploads the registry files and a manifest,
    and uploads ``COMPLETE.txt`` last. The script can be stopped and pasted again.
    It contains no ``#!`` line and no ``!`` followed by a non-space character, so
    zsh history expansion cannot change it when pasted into a terminal.

``verify-part``
    Check one or all downloaded parts against the chunker metadata (size, md5)
    and the SHA-256 listed in ``SHA256SUMS`` (lines ``ZST files/<name> <sha>``).

``restore``
    Append every verified part, decompressed with ``zstd -dc``, to a target file,
    record progress so an interrupted restore resumes, and compare the SHA-256 of
    the whole raw file at the end. A bad part truncates the target back to the
    last good part and exits non-zero.

Only the Drive pieces folder and the local ``--pieces``/``--target`` paths are
written. The formal DB is never opened.
"""

# ruff: noqa: RUF001

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, cast

DEFAULT_CHUNK_SIZE = "7M"
DEFAULT_DB_NAME = "replay-backfill.sqlite3"
DEFAULT_ALSO = ("lottolab.db.zst",)
DEFAULT_SUMS_NAME = "SHA256SUMS.txt"
DEFAULT_WORK_DIR = ".task-data/_scratch/dbpieces"
REGISTRY_FILES = ("database-locations.json", "REGISTRY_CHANGELOG.jsonl", "MERGE_CHANGELOG.jsonl")
CHUNK_INFIX = ".rclone_chunk."
_CHUNK_RE = re.compile(r"^(?P<base>.+)\.rclone_chunk\.(?P<num>\d{3,})(?P<tmp>_[0-9a-z]+)?$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_SIZE_RE = re.compile(r"^(\d+)([KMG]?)$")
_META_MAX_BYTES = 4096
_BLOCK = 1 << 22

EXIT_OK = 0
EXIT_MISSING = 2
EXIT_BAD_PART = 3
EXIT_RAW_MISMATCH = 4
EXIT_STATE = 5


class PiecesError(Exception):
    """A usage or state problem that stops the command before it writes."""


# ---------------------------------------------------------------- emit-upload


def _zsh_quote(value: str, what: str) -> str:
    """Single-quote a value for zsh, refusing characters that would need escapes."""
    if not value:
        raise PiecesError(f"{what} is empty")
    for bad in ("'", "!", "\n", "\r", "\0"):
        if bad in value:
            raise PiecesError(f"{what} must not contain {bad!r}")
    return f"'{value}'"


def parse_size(text: str) -> int:
    """Parse an rclone size such as ``7M`` (binary units) into bytes."""
    match = _SIZE_RE.match(text.strip().upper())
    if not match:
        raise PiecesError(f"bad chunk size {text!r}; use for example 7M")
    number, unit = int(match.group(1)), match.group(2)
    size = number * {"": 1, "K": 1 << 10, "M": 1 << 20, "G": 1 << 30}[unit]
    if size <= 0:
        raise PiecesError("chunk size must be positive")
    return size


@dataclass(frozen=True)
class UploadPlan:
    project_root: str
    rclone_remote: str
    backup_folder: str
    dest_folder: str
    expected_db_sha256: str
    nparts: int
    chunk_size: str = DEFAULT_CHUNK_SIZE
    root_folder_id: str | None = None
    db_name: str = DEFAULT_DB_NAME
    also: tuple[str, ...] = DEFAULT_ALSO
    sums_name: str = DEFAULT_SUMS_NAME
    work_dir: str = DEFAULT_WORK_DIR


def _validate_plan(plan: UploadPlan) -> None:
    if not _SHA_RE.match(plan.expected_db_sha256):
        raise PiecesError("--expected-db-sha256 must be 64 lower-case hex digits")
    if plan.nparts < 1:
        raise PiecesError("--nparts must be at least 1")
    if parse_size(plan.chunk_size) >= 10 * (1 << 20):
        raise PiecesError("--chunk-size must stay below 10M (Drive connector limit)")
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$", plan.rclone_remote):
        raise PiecesError("--rclone-remote must be a plain rclone remote name")
    if plan.root_folder_id is not None and not re.match(r"^[A-Za-z0-9_-]+$", plan.root_folder_id):
        raise PiecesError("--root-folder-id has unexpected characters")
    if not plan.project_root.startswith("/"):
        raise PiecesError("--project-root must be an absolute path")
    if plan.work_dir.startswith("/") or ".." in Path(plan.work_dir).parts:
        raise PiecesError("--work-dir must be relative to the project root")
    for name in (*plan.also, plan.db_name, plan.sums_name):
        if "/" in name or "*" in name:
            raise PiecesError(f"file name {name!r} must not contain / or *")


def render_upload_script(plan: UploadPlan) -> str:
    """Return the zsh upload script for ``plan``; raises PiecesError on bad input."""
    _validate_plan(plan)
    q = _zsh_quote
    root = q(plan.project_root, "--project-root")
    work = q(plan.work_dir, "--work-dir")
    includes = " ".join(
        f"--include {q(name, 'file name')}" for name in (f"{plan.db_name}.part-*.zst", *plan.also)
    )
    rid_flag = (
        f"--drive-root-folder-id {q(plan.root_folder_id, '--root-folder-id')} "
        if plan.root_folder_id
        else ""
    )
    registry = " ".join(REGISTRY_FILES)
    lines = [
        "setopt interactive_comments",
        "msa_pieces_upload() (",
        "  set -u",
        f"  ROOT={root}",
        f"  REMOTE={q(plan.rclone_remote, '--rclone-remote')}",
        f"  BACKUP={q(plan.backup_folder, '--backup-folder')}",
        f"  DEST={q(plan.dest_folder, '--dest-folder')}",
        f"  WANT_SHA={q(plan.expected_db_sha256, '--expected-db-sha256')}",
        f"  NPARTS={plan.nparts}",
        f"  SUMS={q(plan.sums_name, '--sums-name')}",
        f"  PART_GLOB={q(plan.db_name + '.part-*.zst', '--db-name')}",
        f'  WORK="$ROOT"/{work}',
        "  say() { print -r -- \"[$(date '+%H:%M:%S')] $*\"; }",
        '  stop() { say "STOP $1"; exit "${2:-11}"; }',
        '  cd "$ROOT" || stop "找不到專案資料夾 $ROOT" 10',
        '  mkdir -p "$WORK" || stop "無法建立 $WORK" 10',
        '  say "1/7 檢查備份是否仍是最新的正式庫"',
        "  CL=data/databases/MERGE_CHANGELOG.jsonl",
        '  [[ -f "$CL" && ! -L "$CL" ]] || stop "找不到 $CL" 12',
        "  last=$(grep -v '^[[:space:]]*$' \"$CL\" | tail -n 1"
        ' | grep -o \'"after_sha256": *"[0-9a-f]\\{64\\}"\''
        " | grep -o '[0-9a-f]\\{64\\}' | tail -n 1)",
        '  [[ "$last" == "$WANT_SHA" ]] || stop "備份已過期：最後一筆寫入'
        ' ${last:-無} 不是備份的 ${WANT_SHA[1,12]}，不上傳" 12',
        '  say "寫入紀錄最後一筆與備份相符 ${WANT_SHA[1,12]}"',
        '  say "2/7 檢查工具與 Drive"',
        '  command -v rclone >/dev/null || stop "找不到 rclone" 10',
        '  command -v caffeinate >/dev/null || stop "找不到 caffeinate" 10',
        '  say "$(rclone version 2>/dev/null | head -n 1)"',
        '  rclone listremotes 2>/dev/null | grep -qx "$REMOTE:"'
        ' || stop "rclone 沒有名為 $REMOTE 的遠端" 10',
        "  export RCLONE_CONFIG_MSAPIECES_TYPE=chunker",
        '  export RCLONE_CONFIG_MSAPIECES_REMOTE="$REMOTE:$DEST"',
        f"  export RCLONE_CONFIG_MSAPIECES_CHUNK_SIZE={q(plan.chunk_size, '--chunk-size')}",
        "  export RCLONE_CONFIG_MSAPIECES_HASH_TYPE=md5",
        "  export RCLONE_CONFIG_MSAPIECES_NAME_FORMAT='*.rclone_chunk.###'",
        "  export RCLONE_CONFIG_MSAPIECES_START_FROM=1",
        "  export RCLONE_CONFIG_MSAPIECES_META_FORMAT=simplejson",
        f"  RF=({rid_flag}--retries 20 --retries-sleep 30s --low-level-retries 50"
        " --contimeout 60s --timeout 5m --transfers 3 --checkers 4 --buffer-size 128M"
        " --tpslimit 4 --drive-pacer-min-sleep 200ms"
        " --stats 1m --stats-one-line --stats-log-level NOTICE)",
        f"  INC=({includes})",
        '  n=$(rclone lsf "$REMOTE:$BACKUP/files" "${RF[@]}" --files-only'
        ' --include "$PART_GLOB" 2>"$WORK/lsf.err" | wc -l)',
        "  n=$(( n + 0 ))",
        '  [[ $n -eq $NPARTS ]] || stop "Drive 備份應有 $NPARTS 段，看到 $n 段'
        '（$(tail -n 1 "$WORK/lsf.err" 2>/dev/null)）" 10',
        f"  for f in {registry}; do",
        '    [[ -f "data/databases/$f" && ! -L "data/databases/$f" ]]'
        ' || stop "找不到 data/databases/$f" 10',
        "  done",
        '  say "檢查通過：rclone、$REMOTE、Drive 備份 $n 段"',
        '  say "3/7 建立 Drive 資料夾 $DEST（未分享）"',
        '  rclone mkdir "$REMOTE:$DEST" "${RF[@]}" || stop "無法建立 Drive 資料夾" 13',
        '  say "4/7 切塊上傳（每塊 $RCLONE_CONFIG_MSAPIECES_CHUNK_SIZE，可中斷後重貼接續）"',
        "  ok=0",
        "  for try in 1 2 3 4 5; do",
        '    caffeinate -i rclone copy "$REMOTE:$BACKUP/files" msapieces:replay'
        ' "${RF[@]}" --checksum "${INC[@]}" &&'
        ' rclone check "$REMOTE:$BACKUP/files" msapieces:replay "${RF[@]}"'
        ' --size-only --one-way "${INC[@]}" 2>"$WORK/check.err" && { ok=1; break; }',
        '    say "第 $try 次未完成，60 秒後重試"; sleep 60',
        "  done",
        '  [[ $ok -eq 1 ]] || stop "切塊上傳 5 次都沒有完成，重新貼上同一段指令即可接續" 14',
        '  say "5/7 上傳 $SUMS 與登記檔（只讀）"',
        '  rclone copyto "$REMOTE:$BACKUP/$SUMS" "$REMOTE:$DEST/$SUMS" "${RF[@]}"'
        ' || stop "複製 $SUMS 失敗" 15',
        '  : > "$WORK/EXTRAS.sha256"',
        f"  for f in {registry}; do",
        '    rclone copyto "data/databases/$f" "$REMOTE:$DEST/extras/$f" "${RF[@]}"'
        ' || stop "上傳 $f 失敗" 15',
        "    shasum -a 256 \"data/databases/$f\" | sed 's#data/databases/#extras/#'"
        ' >> "$WORK/EXTRAS.sha256" || stop "計算 $f 雜湊失敗" 15',
        "  done",
        '  rclone copyto "$WORK/EXTRAS.sha256" "$REMOTE:$DEST/EXTRAS.sha256" "${RF[@]}"'
        ' || stop "上傳 EXTRAS 失敗" 15',
        '  say "6/7 寫清單"',
        '  rclone lsjson "$REMOTE:$DEST" "${RF[@]}" -R --hash --files-only'
        ' > "$WORK/MANIFEST.json" || stop "列清單失敗" 16',
        '  rclone copyto "$WORK/MANIFEST.json" "$REMOTE:$DEST/MANIFEST.json" "${RF[@]}"'
        ' || stop "上傳清單失敗" 16',
        '  say "7/7 上傳完成標記"',
        "  print -r -- \"COMPLETE $(date -u '+%Y-%m-%dT%H:%M:%SZ') parts=$NPARTS"
        ' db_sha256=$WANT_SHA" > "$WORK/COMPLETE.txt"',
        '  rclone copyto "$WORK/COMPLETE.txt" "$REMOTE:$DEST/COMPLETE.txt" "${RF[@]}"'
        ' || stop "上傳完成標記失敗" 16',
        '  say "ALL DONE 全部完成"',
        ")",
        f"if [[ -d {root} ]]; then",
        f"  mkdir -p {root}/{work}",
        f"  msa_pieces_upload 2>&1 | tee -a {root}/{work}/upload.log",
        "  rc=${pipestatus[1]}",
        "else",
        f'  print -r -- "STOP 找不到專案資料夾 "{root}',
        "  rc=10",
        "fi",
        'print -r -- "MSA_PIECES_RC=$rc"',
        "(( rc == 0 ))",
        "",
    ]
    script = "\n".join(lines)
    check_paste_safe(script)
    return script


def check_paste_safe(script: str) -> None:
    """Refuse output that zsh would alter or misread when pasted interactively."""
    if script.startswith("#!") or "\n#!" in script:
        raise PiecesError("script must not contain a #! line")
    if re.search(r"!\S", script):
        raise PiecesError("script must not contain ! followed by a non-space character")
    if "\t" in script:
        raise PiecesError("script must not contain tabs (zsh completion on paste)")


# ---------------------------------------------------------------- verify-part


@dataclass(frozen=True)
class PartLayout:
    name: str
    files: tuple[Path, ...]
    size: int
    md5: str | None
    composite: bool


def load_sums(path: Path) -> dict[str, str]:
    """Read ``ZST files/<name> <sha>`` lines into ``{name: sha}``."""
    sums: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        fields = line.split()
        if len(fields) == 3 and fields[0] == "ZST" and _SHA_RE.match(fields[2]):
            sums[fields[1].removeprefix("files/")] = fields[2]
    return sums


def _read_meta(path: Path) -> dict[str, Any] | None:
    if path.stat().st_size > _META_MAX_BYTES:
        return None
    try:
        loaded: object = json.loads(path.read_bytes())
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(loaded, dict):
        return None
    meta = cast(dict[str, Any], loaded)
    if not isinstance(meta.get("nchunks"), int) or not isinstance(meta.get("size"), int):
        return None
    return meta


def part_layout(pieces: Path, name: str) -> PartLayout:
    """Describe how ``name`` is stored in ``pieces``; raises FileNotFoundError if absent."""
    main = pieces / name
    if not main.is_file():
        raise FileNotFoundError(name)
    meta = _read_meta(main)
    if meta is None:
        return PartLayout(name, (main,), main.stat().st_size, None, False)
    nchunks = int(meta["nchunks"])
    files = tuple(pieces / f"{name}{CHUNK_INFIX}{i:03d}" for i in range(1, nchunks + 1))
    md5 = meta.get("md5")
    return PartLayout(name, files, int(meta["size"]), md5 if isinstance(md5, str) else None, True)


def stray_chunks(pieces: Path, layout: PartLayout) -> list[str]:
    """Final chunk files of this part beyond ``nchunks`` (temporary ``_xxxx`` ones ignored)."""
    if not layout.composite:
        return []
    expected = {f.name for f in layout.files}
    stray: list[str] = []
    for entry in pieces.glob(f"{glob_escape(layout.name)}{CHUNK_INFIX}*"):
        match = _CHUNK_RE.match(entry.name)
        if (
            match
            and not match.group("tmp")
            and match.group("base") == layout.name
            and entry.name not in expected
        ):
            stray.append(entry.name)
    return sorted(stray)


def glob_escape(text: str) -> str:
    return re.sub(r"([*?\[])", r"[\1]", text)


@dataclass(frozen=True)
class PartCheck:
    name: str
    ok: bool
    detail: str
    missing: tuple[str, ...] = ()


def verify_part(pieces: Path, name: str, sums: dict[str, str]) -> PartCheck:
    """Check size, chunker md5 and listed SHA-256 of one part without writing anything."""
    want_sha = sums.get(name)
    if want_sha is None:
        return PartCheck(name, False, "not listed in SHA256SUMS")
    try:
        layout = part_layout(pieces, name)
    except FileNotFoundError:
        return PartCheck(name, False, "missing", (name,))
    missing = tuple(f.name for f in layout.files if not f.is_file())
    if missing:
        return PartCheck(name, False, f"missing {len(missing)} chunk(s)", missing)
    stray = stray_chunks(pieces, layout)
    if stray:
        return PartCheck(name, False, f"unexpected chunk(s) {stray[:3]}")
    sha, md5, got = hashlib.sha256(), hashlib.md5(), 0
    for file in layout.files:
        with file.open("rb") as stream:
            for block in iter(partial(stream.read, _BLOCK), b""):
                sha.update(block)
                md5.update(block)
                got += len(block)
    problems: list[str] = []
    if got != layout.size:
        problems.append(f"size {got} != {layout.size}")
    if layout.md5 is not None and md5.hexdigest() != layout.md5:
        problems.append("md5 mismatch")
    if sha.hexdigest() != want_sha:
        problems.append("sha256 mismatch")
    if problems:
        return PartCheck(name, False, "; ".join(problems))
    kind = f"{len(layout.files)} chunk(s)" if layout.composite else "whole file"
    return PartCheck(name, True, f"{kind} size={got} sha256={want_sha[:12]}")


def part_names(sums: dict[str, str], db_name: str) -> list[str]:
    pattern = re.compile(rf"^{re.escape(db_name)}\.part-(\d{{4,}})\.zst$")
    numbered = [(int(m.group(1)), n) for n in sums if (m := pattern.match(n))]
    return [name for _, name in sorted(numbered)]


def _expected_parts(sums: dict[str, str], db_name: str, nparts: int | None) -> list[str]:
    names = part_names(sums, db_name)
    want = [f"{db_name}.part-{i:04d}.zst" for i in range(1, len(names) + 1)]
    if names != want:
        raise PiecesError("SHA256SUMS part numbers are not 1..N without gaps")
    if not names:
        raise PiecesError(f"SHA256SUMS lists no {db_name}.part-*.zst")
    if nparts is not None and nparts != len(names):
        raise PiecesError(f"--nparts {nparts} but SHA256SUMS lists {len(names)} parts")
    return names


# ---------------------------------------------------------------- restore


def _hash_prefix(path: Path, length: int, hasher: Any) -> None:
    remaining = length
    with path.open("rb") as stream:
        while remaining:
            block = stream.read(min(_BLOCK, remaining))
            if not block:
                raise PiecesError(f"{path} is shorter than the recorded {length} bytes")
            hasher.update(block)
            remaining -= len(block)


def _write_progress(path: Path, progress: dict[str, Any]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(progress, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _load_progress(target: Path, want_raw: str) -> tuple[Path, dict[str, Any]]:
    prog_path = target.with_name(target.name + ".progress.json")
    if prog_path.exists():
        loaded = json.loads(prog_path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise PiecesError(f"{prog_path} is not a JSON object")
        progress = cast(dict[str, Any], loaded)
        if progress.get("want_raw") != want_raw:
            raise PiecesError(f"{prog_path} belongs to another restore (want_raw differs)")
        if not target.exists():
            if int(progress["bytes"]) == 0 and not progress["done"]:
                return prog_path, progress
            raise PiecesError(f"{prog_path} exists but {target} does not; remove both to restart")
        size = target.stat().st_size
        recorded = int(progress["bytes"])
        if size < recorded:
            raise PiecesError(f"{target} has {size} bytes, fewer than the recorded {recorded}")
        if size > recorded:
            print(f"TRUNCATE {target.name} {size} -> {recorded} (unfinished part)", flush=True)
            os.truncate(target, recorded)
        return prog_path, progress
    if target.exists():
        raise PiecesError(f"{target} exists without progress record; refusing to append")
    return prog_path, {"want_raw": want_raw, "done": [], "bytes": 0}


def _append_decompressed(layout: PartLayout, target: Path) -> int:
    """Run ``zstd -dc`` over the part's bytes, appending to ``target``; return its exit code."""
    with target.open("ab") as out:
        proc = subprocess.Popen(["zstd", "-q", "-dc"], stdin=subprocess.PIPE, stdout=out)
        stdin = proc.stdin
        assert stdin is not None
        with contextlib.suppress(BrokenPipeError):
            for file in layout.files:
                with file.open("rb") as stream:
                    for block in iter(partial(stream.read, _BLOCK), b""):
                        stdin.write(block)
        with contextlib.suppress(BrokenPipeError):
            stdin.close()
        return proc.wait()


def restore(
    pieces: Path,
    sums_path: Path,
    target: Path,
    want_raw: str,
    db_name: str = DEFAULT_DB_NAME,
    nparts: int | None = None,
) -> int:
    """Rebuild ``target``; returns an EXIT_* code and prints one line per part."""
    if not _SHA_RE.match(want_raw):
        raise PiecesError("--want-raw must be 64 lower-case hex digits")
    if shutil.which("zstd") is None:
        raise PiecesError("zstd is not installed")
    sums = load_sums(sums_path)
    names = _expected_parts(sums, db_name, nparts)
    prog_path, progress = _load_progress(target, want_raw)
    done = cast(list[str], progress["done"])
    if done != names[: len(done)]:
        raise PiecesError(f"{prog_path} lists parts out of order; remove it and the target")
    raw = hashlib.sha256()
    if progress["bytes"]:
        _hash_prefix(target, int(progress["bytes"]), raw)
    for name in names[len(done) :]:
        check = verify_part(pieces, name, sums)
        if not check.ok:
            if target.exists():
                os.truncate(target, int(progress["bytes"]))
            print(f"BAD {name}: {check.detail}", flush=True)
            return EXIT_MISSING if check.missing else EXIT_BAD_PART
        layout = part_layout(pieces, name)
        start = int(progress["bytes"])
        if not target.exists():
            _write_progress(prog_path, progress)
            target.touch()
        rc = _append_decompressed(layout, target)
        if rc != 0:
            os.truncate(target, start)
            print(f"BAD {name}: zstd exit {rc}", flush=True)
            return EXIT_BAD_PART
        end = target.stat().st_size
        with target.open("rb") as stream:
            stream.seek(start)
            for block in iter(partial(stream.read, _BLOCK), b""):
                raw.update(block)
        done.append(name)
        progress["bytes"] = end
        _write_progress(prog_path, progress)
        print(f"OK {name} {check.detail} raw+={end - start}", flush=True)
    final = raw.hexdigest()
    verdict = "MATCH" if final == want_raw else "MISMATCH"
    print(f"RAW {final} {verdict} bytes={progress['bytes']}", flush=True)
    return EXIT_OK if final == want_raw else EXIT_RAW_MISMATCH


# ---------------------------------------------------------------- CLI


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    sub = parser.add_subparsers(dest="command", required=True)

    up = sub.add_parser("emit-upload", help="print the zsh upload script for the Mac")
    up.add_argument("--project-root", required=True)
    up.add_argument("--rclone-remote", required=True)
    up.add_argument("--root-folder-id")
    up.add_argument("--backup-folder", required=True, help="Drive folder holding files/")
    up.add_argument("--dest-folder", required=True)
    up.add_argument("--expected-db-sha256", required=True)
    up.add_argument("--nparts", type=int, required=True)
    up.add_argument("--chunk-size", default=DEFAULT_CHUNK_SIZE)
    up.add_argument("--db-name", default=DEFAULT_DB_NAME)
    up.add_argument("--also", action="append", help="extra file in files/ (default lottolab)")
    up.add_argument("--sums-name", default=DEFAULT_SUMS_NAME)
    up.add_argument("--work-dir", default=DEFAULT_WORK_DIR)

    vp = sub.add_parser("verify-part", help="verify downloaded parts")
    vp.add_argument("--pieces", type=Path, required=True)
    vp.add_argument("--sums", type=Path, required=True)
    vp.add_argument("--name", action="append", help="part file name (default: all parts)")
    vp.add_argument("--db-name", default=DEFAULT_DB_NAME)

    rp = sub.add_parser("restore", help="rebuild the raw DB from verified parts")
    rp.add_argument("--pieces", type=Path, required=True)
    rp.add_argument("--sums", type=Path, required=True)
    rp.add_argument("--target", type=Path, required=True)
    rp.add_argument("--want-raw", required=True)
    rp.add_argument("--db-name", default=DEFAULT_DB_NAME)
    rp.add_argument("--nparts", type=int)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "emit-upload":
            plan = UploadPlan(
                project_root=args.project_root,
                rclone_remote=args.rclone_remote,
                backup_folder=args.backup_folder,
                dest_folder=args.dest_folder,
                expected_db_sha256=args.expected_db_sha256,
                nparts=args.nparts,
                chunk_size=args.chunk_size,
                root_folder_id=args.root_folder_id,
                db_name=args.db_name,
                also=tuple(args.also) if args.also else DEFAULT_ALSO,
                sums_name=args.sums_name,
                work_dir=args.work_dir,
            )
            sys.stdout.write(render_upload_script(plan))
            return EXIT_OK
        if args.command == "verify-part":
            sums = load_sums(args.sums)
            names = args.name or _expected_parts(sums, args.db_name, None)
            bad = 0
            for name in names:
                check = verify_part(args.pieces, name, sums)
                print(f"{'OK' if check.ok else 'BAD'} {name}: {check.detail}", flush=True)
                bad += 0 if check.ok else 1
            print(f"SUMMARY ok={len(names) - bad} bad={bad}")
            return EXIT_OK if bad == 0 else EXIT_BAD_PART
        return restore(
            args.pieces, args.sums, args.target, args.want_raw, args.db_name, args.nparts
        )
    except PiecesError as error:
        print(f"ERROR {error}", file=sys.stderr)
        return EXIT_STATE


if __name__ == "__main__":
    sys.exit(main())
