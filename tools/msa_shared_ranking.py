#!/usr/bin/env python3
"""Shared, selection-bounded official-ranking snapshots."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, cast

# Enabled after the strict Power Lotto RECENT_50 selection-bound trial passed.
SELECTION_SAFE_ENABLED = True
MAX_SHARED_BYTES = 500 * 1024**2
PROOF_RESERVE_BYTES = 2 * 1024**2


def stable_file_digest(path: Path) -> str:
    """Hash one stable regular file; reject changes observed while it is read."""
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"not a regular, non-symlink file: {path}")
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        digest = hashlib.sha256()
        while block := stream.read(1024 * 1024):
            digest.update(block)
        after = os.fstat(stream.fileno())
    current = path.stat()

    def identity(value: os.stat_result) -> tuple[int, int, int, int, int]:
        return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)

    if identity(before) != identity(after) or identity(after) != identity(current):
        raise ValueError(f"file changed while hashing: {path}")
    return digest.hexdigest()


def canonical_json(value: Any) -> bytes:
    normalized: Any = json.loads(json.dumps(value, allow_nan=False))
    return json.dumps(normalized, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def source_paths(root: Path) -> set[str]:
    """Enumerate inputs without opening their contents."""
    roots = (root / "src/lottolab", root / "config")
    selected: set[str] = set()
    for directory in roots:
        if not directory.is_dir() or directory.is_symlink():
            raise ValueError(f"missing or symlinked source directory: {directory}")
        for item in directory.rglob("*"):
            if item.is_symlink():
                raise ValueError("symlinked ranking input")
            if item.is_file():
                selected.add(item.relative_to(root).as_posix())
    selected.update(
        {"tools/msa_ranking_acceptance.py", "tests/fixtures/legacy/p600b/strategy_catalog.json"}
    )
    return selected


def source_path_key(name: str) -> str:
    """Keep source filenames, including any future-period identifiers, out of results."""
    return hashlib.sha256(name.encode("utf-8")).hexdigest()


def display_input_name(name: str) -> str:
    import re

    return re.sub(r"(?<!\d)\d{9}(?!\d)", "[redacted]", name)


def ranking_sources(root: Path) -> dict[str, str]:
    """Identify tracked inputs from Git and filesystem metadata, without reading data files."""
    import re
    import stat
    import subprocess

    root = root.resolve(strict=True)
    selected = source_paths(root)
    command = [
        "git",
        "--no-optional-locks",
        "-c",
        "core.fsmonitor=false",
        "ls-files",
        "--stage",
        "--debug",
        "-z",
        "--",
        "src/lottolab",
        "config",
        "tools/msa_ranking_acceptance.py",
        "tests/fixtures/legacy/p600b/strategy_catalog.json",
    ]
    output = subprocess.run(command, cwd=root, check=True, capture_output=True).stdout
    pattern = re.compile(
        rb"(\d{6}) ([0-9a-f]{40,64}) ([0-3])\t([^\x00]+)\x00"
        rb"  ctime: (\d+):(\d+)\n  mtime: (\d+):(\d+)\n"
        rb"  dev: (\d+)\tino: (\d+)\n  uid: (\d+)\tgid: (\d+)\n"
        rb"  size: (\d+)\tflags: ([0-9a-f]+)\n"
    )
    result: dict[str, str] = {}
    cross_volume: dict[str, str] = {}
    offset = 0
    while offset < len(output):
        match = pattern.match(output, offset)
        if match is None:
            raise ValueError("cannot parse Git index metadata")
        mode, oid, stage, raw_name = match.group(1, 2, 3, 4)
        name = raw_name.decode("utf-8")
        if name in result or stage != b"0" or mode not in {b"100644", b"100755"}:
            raise ValueError(f"unusable Git index entry: {display_input_name(name)}")
        if int(match.group(14), 16) != 0:
            raise ValueError(f"Git index flags are not verifiable: {display_input_name(name)}")
        path = root / name
        if path.is_symlink():
            raise ValueError(f"symlinked ranking input: {display_input_name(name)}")
        st = path.stat()
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"non-regular ranking input: {display_input_name(name)}")
        ctime = int(match.group(5)) * 1_000_000_000 + int(match.group(6))
        mtime = int(match.group(7)) * 1_000_000_000 + int(match.group(8))
        if (
            st.st_ctime_ns != ctime
            or st.st_mtime_ns != mtime
            or st.st_ino & 0xFFFFFFFF != int(match.group(10))
            or st.st_size & 0xFFFFFFFF != int(match.group(13))
        ):
            raise ValueError(
                f"Git index cannot establish unchanged input: {display_input_name(name)}"
            )
        if st.st_dev & 0xFFFFFFFF != int(match.group(9)):
            if "\n" in name:
                raise ValueError("newline in a cross-volume ranking input path")
            cross_volume[name] = oid.decode("ascii")
        result[name] = oid.decode("ascii")
        offset = match.end()
    if cross_volume:
        verified = subprocess.run(
            ["git", "hash-object", "--stdin-paths"],
            cwd=root,
            check=True,
            capture_output=True,
            input=("\n".join(cross_volume) + "\n").encode("utf-8"),
        ).stdout.splitlines()
        if len(verified) != len(cross_volume):
            raise ValueError("Git could not verify all cross-volume ranking inputs")
        for (name, expected), actual in zip(cross_volume.items(), verified, strict=True):
            if actual.decode("ascii") != expected:
                raise ValueError(
                    f"Git index cannot establish unchanged input: {display_input_name(name)}"
                )
    if set(result) != selected:
        raise ValueError("some ranking inputs are not tracked by Git")
    hashed = {source_path_key(name): oid for name, oid in result.items()}
    if len(hashed) != len(result) or not committed_program(root, hashed, "HEAD"):
        raise ValueError("Git index differs from the committed ranking inputs")
    return hashed


def changed_inputs(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """List changed, added and removed inputs without hiding missing files."""
    return sorted(key for key in before.keys() | after.keys() if before.get(key) != after.get(key))


def source_file_identity(path: Path) -> dict[str, int | str]:
    """Identify a source without opening the formal database for reading."""
    resolved = path.resolve(strict=True)
    if path.is_symlink() or not resolved.is_file():
        raise ValueError(f"database must be a regular, non-symlink file: {path}")
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(f"{resolved}{suffix}")
        if sidecar.exists() or sidecar.is_symlink():
            raise ValueError(f"database has a SQLite sidecar: {sidecar}")
    stat = resolved.stat()
    return {
        "path": str(resolved),
        "device": stat.st_dev,
        "inode": stat.st_ino,
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "ctime_ns": stat.st_ctime_ns,
    }


def cache_database_digest(path: Path) -> str:
    """Read an exact-expectation SQLite cache through a read-only URI."""
    import sqlite3
    from contextlib import closing

    before = source_file_identity(path)
    uri = path.resolve(strict=True).as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            data = connection.serialize()
    except sqlite3.Error as exc:
        raise ValueError(f"cannot read expectation cache: {exc}") from exc
    if source_file_identity(path) != before:
        raise ValueError(f"expectation cache changed while reading: {path}")
    return hashlib.sha256(data).hexdigest()


def evidence_key(value: dict[str, Any]) -> str:
    """Name a request from its entire normalized evidence record."""
    return hashlib.sha256(canonical_json(value)).hexdigest()


def request_evidence(
    root: Path,
    database: Path,
    expectation_cache: Path,
    lotteries: tuple[str, ...],
    windows: tuple[str, ...],
    bounds: dict[str, int],
) -> dict[str, Any]:
    """Record request inputs for subsequent validation."""
    if not lotteries or not windows or set(bounds) != set(lotteries):
        raise ValueError("a selection bound is required for every lottery")
    if len(lotteries) != len(set(lotteries)) or len(windows) != len(set(windows)):
        raise ValueError("duplicate lottery or window")
    if any(type(bound) is not int or bound <= 0 for bound in bounds.values()):
        raise ValueError("selection bounds must be positive integers")
    return {
        "version": 1,
        "requires_environment": True,
        "program": ranking_sources(root),
        "engine_source_sha256": stable_file_digest(root / "tools/msa_shared_ranking.py"),
        "database": source_file_identity(database),
        "exact_expectation_path": str(expectation_cache.resolve(strict=True)),
        "exact_expectation_identity": source_file_identity(expectation_cache),
        "exact_expectation_sha256": cache_database_digest(expectation_cache),
        "lotteries": sorted(lotteries),
        "windows": sorted(windows),
        "bounds": bounds,
        "mode": "experiment",
    }


def snapshot_identity(path: Path) -> dict[str, int]:
    """Describe a regular snapshot without opening or decoding its contents."""
    import stat

    metadata = path.lstat()
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
        raise ValueError("snapshot must be a single-link regular file")
    return {
        "device": metadata.st_dev,
        "inode": metadata.st_ino,
        "size": metadata.st_size,
        "mtime_ns": metadata.st_mtime_ns,
        "ctime_ns": metadata.st_ctime_ns,
    }


def bounded_row(value: Any, bound: int) -> bool:
    """Reject any draw identifiers outside the selection window, including nested fields."""
    draw_fields = {
        "draw",
        "draw_id",
        "draw_number",
        "target",
        "target_draw_id",
        "target_ids",
        "period",
        "period_id",
        "first_target",
        "last_target",
        "first_evaluated_draw",
        "last_evaluated_draw",
    }
    if isinstance(value, dict):
        values = cast(dict[str, Any], value)
        for key, child in values.items():
            if key.lower() in draw_fields:
                parts: list[Any] = cast(list[Any], child) if isinstance(child, list) else [child]
                for part in parts:
                    if part is None:
                        continue
                    if isinstance(part, bool) or not isinstance(part, (str, int)):
                        return False
                    text = str(part)
                    if not text.isascii() or not text.isdigit() or not 0 < int(text) <= bound:
                        return False
            elif not bounded_row(child, bound):
                return False
    elif isinstance(value, list):
        return all(bounded_row(item, bound) for item in cast(list[Any], value))
    return True


def environment_changes(provenance: dict[str, Any], expected: dict[str, Any]) -> list[str]:
    """Check recorded runtime and loaded program metadata without reading file contents."""
    import sys

    if expected.get("requires_environment") is not True:
        return []
    changes: list[str] = []
    if provenance.get("runtime") != [sys.implementation.name, sys.version]:
        changes.append("Python runtime")
    dependencies: Any = provenance.get("external_dependencies")
    if not isinstance(dependencies, dict) or not dependencies:
        raise ValueError("missing external program evidence")
    for raw_path, identity in cast(dict[str, Any], dependencies).items():
        if not isinstance(identity, list) or len(cast(list[Any], identity)) != 5:
            raise ValueError("invalid external program evidence")
        file = Path(raw_path)
        if not file.is_absolute() or file.is_symlink():
            raise ValueError("invalid external program path")
        try:
            metadata = file.stat()
        except FileNotFoundError:
            changes.append(display_input_name(raw_path))
            continue
        actual = [
            metadata.st_dev,
            metadata.st_ino,
            metadata.st_size,
            metadata.st_mtime_ns,
            metadata.st_ctime_ns,
        ]
        if actual != identity:
            changes.append(display_input_name(raw_path))
    return changes


def verify_snapshot(
    snapshot_path: Path,
    proof: dict[str, Any],
    expected: dict[str, Any],
    *,
    check_environment: bool = True,
) -> bool:
    """Reject incomplete, changed, differently scoped or unbounded snapshots."""
    try:
        if (
            proof.get("version") != 1
            or proof.get("selection_safe") is not True
            or proof.get("evidence") != expected
        ):
            return False
        before = snapshot_identity(snapshot_path)
        if before != proof.get("snapshot_identity"):
            return False
        raw = snapshot_path.read_bytes()
        if snapshot_identity(snapshot_path) != before:
            return False
        if proof.get("sha256") != hashlib.sha256(raw).hexdigest():
            return False
        parsed: Any = json.loads(raw)
        if not isinstance(parsed, dict):
            return False
        parsed = cast(dict[str, Any], parsed)
        provenance: Any = parsed.get("provenance")
        rankings: Any = parsed.get("rankings")
        if not isinstance(provenance, dict) or not isinstance(rankings, dict):
            return False
        provenance = cast(dict[str, Any], provenance)
        rankings = cast(dict[str, Any], rankings)
        if provenance.get("mode") != "experiment":
            return False
        if provenance.get("boundary_isolation") != "selection_end_only":
            return False
        if provenance.get("bounds") != expected["bounds"]:
            return False
        if check_environment and environment_changes(provenance, expected):
            return False
        requested = {
            f"{lottery}/{window}"
            for lottery in expected["lotteries"]
            for window in expected["windows"]
        }
        if set(rankings) != requested:
            return False
        observed: Any = provenance.get("max_observed_draw_ids")
        fingerprints: Any = provenance.get("fingerprints")
        if not isinstance(observed, dict) or set(cast(dict[str, Any], observed)) != requested:
            return False
        if (
            not isinstance(fingerprints, dict)
            or set(cast(dict[str, Any], fingerprints)) != requested
        ):
            return False
        observed = cast(dict[str, Any], observed)
        fingerprints = cast(dict[str, Any], fingerprints)
        for name in requested:
            lottery = name.split("/", 1)[0]
            draw = observed[name]
            if draw is not None and (
                not isinstance(draw, str)
                or not draw.isascii()
                or not draw.isdigit()
                or not 0 < int(draw) <= expected["bounds"][lottery]
            ):
                return False
            if not isinstance(rankings[name], list):
                return False
            if not bounded_row(rankings[name], expected["bounds"][lottery]):
                return False
            digest = fingerprints[name]
            if not isinstance(digest, str) or len(digest) != 64:
                return False
            int(digest, 16)
        return True
    except (OSError, ValueError, TypeError, KeyError):
        return False


def compare_git_inputs(
    root: Path, source_revision: str, target_revision: str, program: dict[str, str]
) -> list[str]:
    """Report changed ranking inputs, including new configuration and strategy data."""
    import subprocess

    output = (
        subprocess.run(
            [
                "git",
                "diff",
                "--name-status",
                "-z",
                "--no-renames",
                "--no-ext-diff",
                "--no-textconv",
                source_revision,
                target_revision,
                "--",
            ],
            cwd=root,
            check=True,
            capture_output=True,
        )
        .stdout.decode("utf-8")
        .split("\0")
    )
    if output[-1] == "":
        output.pop()
    if len(output) % 2:
        raise ValueError("cannot parse changed paths")
    changes: list[str] = []
    for state, name in zip(output[::2], output[1::2], strict=True):
        if (
            source_path_key(name) in program
            or name.startswith(("config/", "src/lottolab/strategies/", "data/"))
            or (state in {"A", "D"} and name.startswith("src/lottolab/"))
        ):
            changes.append(display_input_name(name))
    if not committed_program(root, program, target_revision) and not changes:
        raise ValueError("target revision cannot verify all ranking inputs")
    return sorted(changes)


def proof_authentic(proof: dict[str, Any], key: bytes) -> bool:
    """Check the tool-generated authentication tag over every proof field."""
    import hmac

    tag = proof.get("tag")
    if not isinstance(tag, str) or len(key) != 32:
        return False
    unsigned = {name: value for name, value in proof.items() if name != "tag"}
    calculated = hmac.digest(key, canonical_json(unsigned), "sha256").hex()
    return hmac.compare_digest(tag, calculated)


def check_snapshot(
    root: Path,
    snapshot_path: Path,
    shared_root: Path,
    target_revision: str,
    database: Path,
    expectation_cache: Path,
    registry: Path,
) -> tuple[int, list[str]]:
    """Check an authenticated snapshot, without reading the formal database."""
    import subprocess

    if not SELECTION_SAFE_ENABLED:
        return 2, ["無法判斷: 尚未證明來源符合挑選期界"]

    try:
        key_path = shared_root / ".authentication-key"
        proof_path = Path(f"{snapshot_path}.proof.json")
        if key_path.is_symlink() or proof_path.is_symlink() or snapshot_path.is_symlink():
            return 2, ["無法判斷: 檔案是符號連結"]
        if not snapshot_path.resolve(strict=True).is_relative_to(shared_root.resolve(strict=True)):
            return 2, ["無法判斷: 不是受管共用結果"]
        key = key_path.read_bytes()
        value: Any = json.loads(proof_path.read_bytes())
        if not isinstance(value, dict):
            return 2, ["無法判斷: 缺少有效的產生紀錄"]
        proof = cast(dict[str, Any], value)
        evidence: Any = proof.get("evidence")
        if not isinstance(evidence, dict) or not proof_authentic(proof, key):
            return 2, ["無法判斷: 產生紀錄或驗證碼無效"]
        evidence = cast(dict[str, Any], evidence)
        if not verify_snapshot(snapshot_path, proof, evidence, check_environment=False):
            return 2, ["無法判斷: 排行結果或範圍驗證失敗"]
        raw_snapshot = snapshot_path.read_bytes()
        if snapshot_identity(snapshot_path) != proof.get("snapshot_identity") or hashlib.sha256(
            raw_snapshot
        ).hexdigest() != proof.get("sha256"):
            return 2, ["無法判斷: 排行結果在檢查期間改變"]
        snapshot_data: Any = json.loads(raw_snapshot)
        if not isinstance(snapshot_data, dict):
            return 2, ["無法判斷: 排行資料格式錯誤"]
        recorded: Any = cast(dict[str, Any], snapshot_data).get("provenance")
        if not isinstance(recorded, dict):
            return 2, ["無法判斷: 缺少來源紀錄"]
        runtime_changes = environment_changes(cast(dict[str, Any], recorded), evidence)
        revision = proof.get("revision")
        if not isinstance(revision, str) or proof.get("committed_inputs") is not True:
            return 2, ["無法判斷: 缺少可核對的程式版本"]
        source_program: Any = proof.get("relevant_program")
        if not isinstance(source_program, dict) or not source_program:
            return 2, ["無法判斷: 缺少排行程式來源"]
        source_program = cast(dict[str, str], source_program)
        changes = compare_git_inputs(root, revision, target_revision, source_program)
        changes.extend(runtime_changes)
        engine = root / "tools/msa_shared_ranking.py"
        if stable_file_digest(engine) != evidence.get("engine_source_sha256"):
            changes.append("tools/msa_shared_ranking.py")
        if source_file_identity(database) != evidence.get("database"):
            changes.append("正式庫身分或 SQLite 側檔")
        cache_path = str(expectation_cache.resolve(strict=True))
        if cache_path != evidence.get("exact_expectation_path"):
            changes.append("精確期望快取路徑")
        if source_file_identity(expectation_cache) != evidence.get("exact_expectation_identity"):
            changes.append("精確期望快取身分")
        if cache_database_digest(expectation_cache) != evidence.get("exact_expectation_sha256"):
            changes.append("精確期望快取內容")
        if source_file_identity(registry) != evidence.get(
            "database_registry_identity"
        ) or stable_file_digest(registry) != evidence.get("database_registry_sha256"):
            changes.append("資料庫登記設定")
        if changes:
            return 3, ["已失效", *sorted(set(changes))]
        return 0, ["仍有效"]
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        return 2, [f"無法判斷: {exc}"]


def committed_program(root: Path, sources: dict[str, str], revision: str = "HEAD") -> bool:
    """Compare hashed paths and Git tree object IDs without opening data blobs."""
    import subprocess

    if not sources:
        return False
    result = subprocess.run(
        [
            "git",
            "ls-tree",
            "-r",
            "-z",
            "--full-tree",
            revision,
            "--",
            "src/lottolab",
            "config",
            "tools/msa_ranking_acceptance.py",
            "tests/fixtures/legacy/p600b/strategy_catalog.json",
        ],
        cwd=root,
        check=False,
        capture_output=True,
    )
    if result.returncode:
        return False
    found: dict[str, str] = {}
    try:
        for entry in result.stdout.split(b"\0"):
            if not entry:
                continue
            header, raw_name = entry.split(b"\t", 1)
            mode, kind, oid = header.split(b" ")
            key = source_path_key(raw_name.decode("utf-8"))
            if mode not in {b"100644", b"100755"} or kind != b"blob" or key in found:
                return False
            found[key] = oid.decode("ascii")
    except (UnicodeDecodeError, ValueError):
        return False
    return all(found.get(key) == oid for key, oid in sources.items())


def bounded_inputs(
    root: Path, lotteries: tuple[str, ...], windows: tuple[str, ...]
) -> tuple[dict[str, Any], Path, Path, Path]:
    """Resolve registered inputs and selection-only bounds for one request."""
    import lottolab
    from lottolab.application.holdout.promotion import selection_upper_bound
    from lottolab.infrastructure.persistence.project_database_paths import (
        canonical_project_root,
        project_database_environment,
    )

    if not Path(lottolab.__file__).resolve().is_relative_to((root / "src").resolve()):
        raise ValueError("lottolab is not loaded from the requested worktree")
    main_root = canonical_project_root()
    registered = project_database_environment({})
    database = Path(registered["LOTTOLAB_REPLAY_BACKFILL_DB"])
    cache_name = os.environ.get("LOTTOLAB_EXACT_EXPECTATION_CACHE_DB")
    if not cache_name:
        raise ValueError("LOTTOLAB_EXACT_EXPECTATION_CACHE_DB must be explicitly configured")
    cache = Path(cache_name)
    unsupported = sorted(
        name
        for name in os.environ
        if name.startswith("LOTTOLAB_") and name != "LOTTOLAB_EXACT_EXPECTATION_CACHE_DB"
    )
    if unsupported:
        raise ValueError(f"unverified LOTTOLAB environment variables: {unsupported}")
    bounds = {
        lottery: selection_upper_bound(lottery)
        for lottery in lotteries
    }
    evidence = request_evidence(root, database, cache, lotteries, windows, bounds)
    registry = main_root / "data/databases/database-locations.json"
    evidence["database_registry_sha256"] = stable_file_digest(registry)
    evidence["database_registry_identity"] = source_file_identity(registry)
    return evidence, database, cache, main_root


def frozen_inputs_match_main(root: Path, program: dict[str, str]) -> bool:
    """Never trust modified inputs that establish the selection-only read boundary."""
    fixed = {
        "src/lottolab/application/holdout/promotion.py",
        "src/lottolab/application/selection_ledger_replay.py",
        "src/lottolab/application/native_source_replay.py",
        "src/lottolab/infrastructure/persistence/replay_backfill_store.py",
        "src/lottolab/infrastructure/persistence/replay_official_ranking_reads.py",
        "src/lottolab/infrastructure/persistence/replay_backfill_lineage.py",
        "src/lottolab/domain/biglotto_full_strategy_catalog.py",
        "src/lottolab/strategies/data/biglotto_full_strategy_catalog_v1.json",
        "src/lottolab/strategies/data/l8a1_native_source_manifest_v1.json",
    }
    paths = source_paths(root)
    fixed.update(name for name in paths if name.startswith("config/"))
    fixed.update(
        name
        for name in paths
        if name.startswith(
            (
                "src/lottolab/strategies/data/l8a1_selection_",
                "src/lottolab/strategies/data/l8a10_selection_",
            )
        )
    )
    keys = {source_path_key(name) for name in fixed}
    if not keys.issubset(program):
        return False
    return committed_program(root, {key: program[key] for key in keys}, "origin/main")


def observe_sources(
    root: Path, sources: dict[str, str]
) -> dict[str, tuple[int, int, int, int, int]]:
    """Capture source metadata to detect changes that are later reverted."""
    result: dict[str, tuple[int, int, int, int, int]] = {}
    for name in sorted(source_paths(root)):
        if source_path_key(name) not in sources:
            raise ValueError("source enumeration changed")
        item = root / name
        if item.is_symlink():
            raise ValueError(f"source is a symlink: {display_input_name(name)}")
        st = item.stat()
        result[name] = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    if len(result) != len(sources):
        raise ValueError("source enumeration changed")
    return result


def shared_usage_bytes(shared: Path) -> int:
    """Count all entries in shared storage without following links."""
    import stat

    total = 0
    for item in shared.rglob("*"):
        metadata = item.lstat()
        if stat.S_ISLNK(metadata.st_mode) or not (
            stat.S_ISREG(metadata.st_mode) or stat.S_ISDIR(metadata.st_mode)
        ):
            raise ValueError(f"unexpected shared ranking entry: {item}")
        total += metadata.st_size
    return total


def snapshot_launcher() -> str:
    """Load the driver with bounded inventory and guarded snapshot writes."""
    return "\n".join(
        (
            "import hashlib, importlib.util, os, re, shutil, stat, sys",
            "from pathlib import Path",
            "from urllib.parse import unquote, urlsplit",
            "if os.environ.pop('MSA_RANKING_CHILD_HANDSHAKE', '') == '1':",
            "    if sys.stdin.buffer.read(1) != b'1': sys.exit('parent did not authorize start')",
            "main = Path(sys.argv.pop(1)); budget = int(sys.argv.pop(1))",
            "p = sys.argv.pop(1); w = sys.argv.pop(1)",
            "root = Path(w).resolve().parents[1]; data = root / 'src/lottolab/strategies/data'",
            "selection_arg = '--selection-bounds'",
            "selection_bounds = (Path(sys.argv[sys.argv.index(selection_arg) + 1]).resolve()",
            "                    if selection_arg in sys.argv else None)",
            "cache = Path(os.environ['LOTTOLAB_EXACT_EXPECTATION_CACHE_DB']).resolve()",
            "os.environ['LOTTOLAB_OFFICIAL_RANKING_SUMMARY_DISABLE'] = '1'",
            "git_binary = shutil.which('git')",
            "if not git_binary: raise ValueError('git executable is unavailable')",
            "git_binary = Path(git_binary).resolve()",
            "scratch = main / '.task-data/_scratch'",
            "registry = main / 'data/databases/database-locations.json'",
            "clone = Path(sys.argv[sys.argv.index('--db') + 1]).resolve()",
            "out = Path(sys.argv[sys.argv.index('--out') + 1]).resolve()",
            "if not clone.is_relative_to(scratch) or not out.is_relative_to(scratch):",
            "    raise ValueError('snapshot paths are outside scratch')",
            "scratch_allowed = {clone, out, Path(str(clone) + '.holder.json'),",
            "                   Path(str(clone) + '.writer.lock')}",
            "blocked = []; opened = set(); external = {}; unresolved = set()",
            "def capture_external(path, required=False):",
            "    if path.is_relative_to(root) or path.is_relative_to(scratch): return",
            "    if path in {cache, registry, Path(p).resolve()}: return",
            "    suffixes = {'.py', '.pyc', '.so', '.dylib', '.pyd',",
            "                '.json', '.gz', '.csv', '.sqlite3', '.db'}",
            "    if path.suffix.lower() not in suffixes and not required: return",
            "    try: info = path.stat()",
            "    except OSError:",
            "        if required: unresolved.add(str(path))",
            "        return",
            "    if stat.S_ISREG(info.st_mode):",
            "        external.setdefault(str(path), [info.st_dev, info.st_ino, info.st_size,",
            "                                       info.st_mtime_ns, info.st_ctime_ns])",
            "for loaded in tuple(sys.modules.values()):",
            "    name = getattr(loaded, '__file__', None)",
            "    if isinstance(name, str): capture_external(Path(name).resolve(), True)",
            "capture_external(Path(sys.executable).resolve(), True)",
            "capture_external(git_binary, True)",
            "def reject(name):",
            "    blocked.append(name)",
            "    safe = re.sub(r'(?<!\\d)\\d{9}(?!\\d)', '[hidden]', name)",
            "    raise PermissionError('selection-isolation blocked input: ' + safe)",
            "def guard(event, args):",
            "    if event in {'os.fork', 'os.posix_spawn'}: reject('unverified child process')",
            "    if not args: return",
            "    if event == 'subprocess.Popen':",
            "        executable, argv = args[0], args[1]",
            "        if not isinstance(executable, str) or not isinstance(argv, (list, tuple)):",
            "            reject('unverified child process')",
            "        resolved = Path(shutil.which(executable) or executable).resolve()",
            "        command = list(argv)",
            "        allowed = command[1:] == ['rev-parse', 'HEAD']",
            "        allowed = allowed or (len(command) == 5 and",
            "            command[1:4] == ['check-ignore', '-q', '--'])",
            "        if resolved != git_binary or not allowed: reject('unverified child process')",
            "    if event == 'import' and len(args) > 1 and isinstance(args[1], str):",
            "        capture_external(Path(args[1]).resolve())",
            "    if event == 'sqlite3.connect':",
            "        value = args[0]",
            "        if not isinstance(value, str) or not value.startswith('file:'):",
            "            reject('non-read-only database'); return",
            "        uri = urlsplit(value); path = Path(unquote(uri.path)).resolve()",
            "        if uri.query != 'mode=ro' or path not in {cache, clone}:",
            "            reject('unapproved database'); return",
            "    if event != 'open' or not isinstance(args[0], (str, bytes)): return",
            "    path = Path(os.fsdecode(args[0])).resolve()",
            "    capture_external(path)",
            "    if path.is_relative_to(root) and path.is_file():",
            "        relative = path.relative_to(root).as_posix()",
            "        wanted = relative.startswith(('src/lottolab/', 'config/'))",
            "        fixture_name = 'tests/fixtures/legacy/p600b/strategy_catalog.json'",
            "        wanted = wanted or relative == fixture_name",
            "        if wanted: opened.add(hashlib.sha256(relative.encode()).hexdigest())",
            "    mode = args[1] if len(args) > 1 else None",
            "    flags = args[2] if len(args) > 2 else 0",
            "    writing = (isinstance(mode, str) and any(c in mode for c in 'wax+'))",
            "    writing = writing or (isinstance(flags, int) and bool(flags & ",
            "        (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)))",
            "    if writing and path not in {out, Path(os.devnull)}:",
            "        reject('unapproved write')",
            "    if path.is_relative_to(data):",
            "        name = path.name",
            "        allowed = name in {'__init__.py', 'biglotto_full_strategy_catalog_v1.json',",
            "                           'l8a1_native_source_manifest_v1.json'}",
            "        allowed = allowed or name.startswith(('l8a1_selection_', 'l8a10_selection_'))",
            "        absent_bytecode = (path.parent.name == '__pycache__' and",
            "                           name.startswith('__init__.') and name.endswith('.pyc')",
            "                           and not path.exists())",
            "        allowed = allowed or absent_bytecode",
            "        if not allowed: reject(name)",
            "        return",
            "    if path.is_relative_to(main / 'data'):",
            "        if path not in {registry, cache}: reject('unapproved project data')",
            "        return",
            "    if path.is_relative_to(scratch):",
            "        if path not in scratch_allowed: reject('unapproved scratch data')",
            "        return",
            "    suffixes = {'.json', '.gz', '.csv', '.db', '.sqlite3'}",
            "    if path.is_relative_to(root) and path.suffix.lower() in suffixes:",
            "        config = root / 'config'",
            "        allowed_config = {selection_bounds.name if selection_bounds else None,",
            "                          'holdout_legacy_strategies.json',",
            "                          'ranking_coverage_exclusions.json',",
            "                          'strategy_source_parity.json'}",
            "        fixture = root / 'tests/fixtures/legacy/p600b/strategy_catalog.json'",
            "        config_ok = path.parent == config and path.name in allowed_config",
            "        if path != fixture and not config_ok: reject('unapproved worktree data')",
            "        return",
            "    external_data = {'.json', '.jsonl', '.gz', '.csv',",
            "                     '.tsv', '.db', '.sqlite', '.sqlite3'}",
            "    libraries = (Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve())",
            "    in_library = any(path.is_relative_to(p) for p in libraries)",
            "    if path.suffix.lower() in external_data and not in_library:",
            "        reject('unapproved external data')",
            "sys.addaudithook(guard)",
            "import lottolab.application.replay_strategy_inventory as inventory",
            "stable = set()",
            "def safe_evidence(_catalog): return ({}, {}, {}, 0, 0, (), None)",
            "def capture(items, _payload):",
            "    stable.update((lottery.value, strategy, version or '')",
            "                  for lottery, strategy, version in items)",
            "    return (0, 0)",
            "inventory._historical_evidence = safe_evidence",
            "inventory._add_exact_native_artifact = capture",
            "safe_inventory = inventory.load_replay_strategy_inventory()",
            "for item in safe_inventory.items:",
            "    if item.lottery_type.value != 'BIG_LOTTO':",
            "        stable.add((item.lottery_type.value, item.strategy_id,",
            "                    item.strategy_version or ''))",
            "if blocked:",
            "    names = [re.sub(r'(?<!\\d)\\d{9}(?!\\d)', '[hidden]', n) for n in blocked]",
            "    message = 'selection-isolation blocked packaged evidence: '",
            "    raise ValueError(message + ', '.join(names))",
            "spec = importlib.util.spec_from_file_location('msa_ranking_acceptance', p)",
            "module = importlib.util.module_from_spec(spec)",
            "sys.modules[spec.name] = module; spec.loader.exec_module(module); module.__file__ = w",
            "import lottolab.application.replay_official_ranking as ranking",
            "import lottolab.infrastructure.persistence.replay_backfill_lineage as lineage",
            "from lottolab.application.holdout.promotion import selection_upper_bound",
            "original_lineage = lineage.resolve_execution_lineage_groups",
            "lotteries = [sys.argv[i + 1] for i, value in enumerate(sys.argv[:-1])",
            "             if value == '--lottery']",
            "bounds = {lottery: selection_upper_bound(lottery) for lottery in lotteries}",
            "def bounded_lineage(connection):",
            "    versions = {}",
            "    for lottery, bound in bounds.items():",
            "        rows = connection.execute(",
            "            'SELECT lottery_type,strategy_id,strategy_version,execution_version '",
            "            'FROM replay_backfill_cells WHERE lottery_type=? '",
            "            \"AND target_draw_id<>'' AND target_draw_id NOT GLOB '*[^0-9]*' \"",
            "            'AND CAST(target_draw_id AS INTEGER)<=?', (lottery, bound))",
            "        for lottery_type, strategy_id, strategy_version, version in rows:",
            "            key = (lottery_type, strategy_id, strategy_version)",
            "            versions.setdefault(key, set()).add(version)",
            "    result = []",
            "    for item in original_lineage(connection):",
            "        selected = versions.get(item.cohort_key)",
            "        if selected is None: continue",
            "        if tuple(sorted(selected)) != item.observed_execution_versions:",
            "            raise ValueError('execution lineage depends on post-selection records')",
            "        result.append(item)",
            "    return tuple(result)",
            "lineage.resolve_execution_lineage_groups = bounded_lineage",
            "counts = {'persistent_hits': 0, 'persistent_misses': 0}",
            "persistent = ranking._persistent_exact_expectation",
            "def counted(*args, **kwargs):",
            "    value = persistent(*args, **kwargs)",
            "    counts['persistent_hits' if value is not None else 'persistent_misses'] += 1",
            "    return value",
            "ranking._persistent_exact_expectation = counted",
            "strict = module.take_strict_snapshot",
            "def safe_strict(*args, **kwargs):",
            "    result = strict(*args, **kwargs)",
            "    for name, rows in result['rankings'].items():",
            "        lottery = name.split('/', 1)[0]",
            "        for row in rows:",
            "            version = row.get('strategy_version') or ''",
            "            identity = (lottery, row['strategy_id'], version)",
            "            if identity not in stable:",
            "                raise ValueError('display name has unverified source')",
            "    if blocked: raise ValueError('selection-isolation blocked packaged evidence')",
            "    for loaded in tuple(sys.modules.values()):",
            "        name = getattr(loaded, '__file__', None)",
            "        if isinstance(name, str): capture_external(Path(name).resolve(), True)",
            "    if unresolved: raise ValueError('unverifiable external program')",
            "    for path, expected in external.items():",
            "        info = Path(path).stat()",
            "        actual = [info.st_dev, info.st_ino, info.st_size,",
            "                  info.st_mtime_ns, info.st_ctime_ns]",
            "        if actual != expected:",
            "            raise ValueError('external program changed during calculation')",
            "    result['provenance']['runtime'] = [sys.implementation.name, sys.version]",
            "    result['provenance']['external_dependencies'] = external",
            "    result['provenance']['opened_path_keys'] = sorted(opened)",
            "    print('expectation_cache', counts, 'geometry_lru',",
            "          ranking._geometry_probability.cache_info(), file=sys.stderr)",
            "    return result",
            "module.take_strict_snapshot = safe_strict",
            "class CheckedPath(type(Path())):",
            "    def write_text(self, data, *args, **kwargs):",
            "        size = len(data.encode(kwargs.get('encoding') or 'utf-8'))",
            "        if size > budget or shutil.disk_usage(main).free - size < 3 * 1024**3:",
            "            raise OSError('snapshot write exceeds shared or disk reserve limit')",
            "        return super().write_text(data, *args, **kwargs)",
            "module.Path = CheckedPath",
            "sys.exit(module.main())",
        )
    )


def snapshot_scope_arguments(
    selection_bounds: Path, lotteries: tuple[str, ...], windows: tuple[str, ...]
) -> list[str]:
    """Pass the exact selection boundary and requested ranking scope to the driver."""
    arguments = ["--selection-bounds", str(selection_bounds)]
    for lottery in lotteries:
        arguments += ["--lottery", lottery]
    for window in windows:
        arguments += ["--window", window]
    return arguments


class CalculationBusy(Exception):
    """Another guarded process is still calculating this exact request."""


class CalculationInterrupted(Exception):
    """The calculation child was terminated by a signal."""

    def __init__(self, signal_number: int) -> None:
        self.signal_number = signal_number
        super().__init__(f"calculation terminated by signal {signal_number}")


def require_successful_child(returncode: int, command: list[str]) -> None:
    import subprocess

    if returncode < 0:
        raise CalculationInterrupted(-returncode)
    if returncode != 0:
        raise subprocess.CalledProcessError(returncode, command)


def _calculation_lock_fd(shared: Path, key: str) -> int:
    if shared.is_symlink() or len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
        raise ValueError("invalid calculation lock")
    return os.open(
        shared / f".calculation-{key}.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
    )


def calculation_busy(shared: Path, key: str) -> bool:
    import fcntl

    fd = _calculation_lock_fd(shared, key)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False
    finally:
        os.close(fd)


def calculate_snapshot(
    root: Path,
    lotteries: tuple[str, ...],
    windows: tuple[str, ...],
    holder: str,
    request: dict[str, Any],
    work_name: str,
) -> Path:
    """Keep one request locked even if its parent dies while the child runs."""
    import fcntl
    import shutil

    from lottolab.infrastructure.persistence.project_database_paths import canonical_project_root

    if not SELECTION_SAFE_ENABLED:
        raise ValueError("ranking calculation is not yet selection-bound")
    main_root = canonical_project_root()
    shared = main_root / ".task-data/_scratch/shared-ranking"
    if shutil.disk_usage(main_root).free < 3 * 1024**3 or shared.is_symlink():
        raise OSError("shared directory or disk reserve is unavailable")
    shared.mkdir(parents=True, exist_ok=True)
    fd = _calculation_lock_fd(shared, evidence_key(request))
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise CalculationBusy("another guarded calculation is still active") from exc
        return _calculate_snapshot_locked(root, lotteries, windows, holder, request, work_name, fd)
    finally:
        os.close(fd)


def _calculate_snapshot_locked(
    root: Path,
    lotteries: tuple[str, ...],
    windows: tuple[str, ...],
    holder: str,
    request: dict[str, Any],
    work_name: str,
    lock_fd: int,
) -> Path:
    """Calculate a strict snapshot on a guarded clone and verify both endpoints."""
    import re
    import shutil
    import subprocess
    import sys

    from lottolab.application.holdout.promotion import BOUNDARIES
    from lottolab.infrastructure.persistence.project_database_paths import canonical_project_root

    if not SELECTION_SAFE_ENABLED:
        raise ValueError("ranking calculation is not yet selection-bound")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", work_name):
        raise ValueError("invalid worker name")
    main_root = canonical_project_root()
    if shutil.disk_usage(main_root).free < 3 * 1024**3:
        raise OSError("less than 3 GiB of free disk space")
    pending = main_root / ".task-data/_scratch/shared-ranking-pending"
    if pending.is_symlink():
        raise ValueError("pending ranking directory is a symlink")
    pending.mkdir(parents=True, exist_ok=True)
    marker = pending / f"{work_name}.child.json"
    if marker.exists() or marker.is_symlink():
        raise ValueError("worker process record already exists")
    _write_control(marker, {"pid": None, "worker_pid": os.getpid()})
    current, database, _, input_root = bounded_inputs(root, lotteries, windows)
    if input_root != main_root:
        raise ValueError("canonical project root changed")
    if current != request:
        raise ValueError("ranking inputs changed before calculation")
    sources = cast(dict[str, str], current["program"])
    if not frozen_inputs_match_main(root, sources):
        raise ValueError("selection-only source inputs do not match origin/main")
    observed = observe_sources(root, sources)
    revision = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=root, check=True, capture_output=True, text=True
    ).stdout.strip()
    if not committed_program(root, sources, revision):
        raise ValueError("ranking program inputs do not match the committed tree")
    main_driver = main_root / "tools/msa_ranking_acceptance.py"
    worktree_driver = root / "tools/msa_ranking_acceptance.py"
    main_driver_identity = source_file_identity(main_driver)
    if stable_file_digest(main_driver) != stable_file_digest(worktree_driver):
        raise ValueError("main ranking acceptance tool differs from the worktree")
    shared = main_root / ".task-data/_scratch/shared-ranking"
    if shutil.disk_usage(main_root).free < 3 * 1024**3:
        raise OSError("less than 3 GiB of free disk space")
    if shared.is_symlink():
        raise ValueError("shared ranking directory is a symlink")
    shared.mkdir(parents=True, exist_ok=True)
    clone = pending / f"{work_name}.sqlite3"
    stage = pending / work_name
    stage.mkdir(exist_ok=False)
    output = stage / "snapshot.json"
    budget = MAX_SHARED_BYTES - PROOF_RESERVE_BYTES
    if budget <= 0:
        raise ValueError("shared ranking capacity is exhausted")
    status = subprocess.run(
        [sys.executable, "-B", str(main_root / "tools/msa_merge.py"), "--status"],
        cwd=main_root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    if not ("程序: 已結束" in status or "目前沒有匯入狀態" in status):
        raise ValueError("merge status is active or cannot be determined")
    guard = main_root / "tools/msa_scratch_clone_guard.py"
    subprocess.run(
        [
            sys.executable,
            "-B",
            str(guard),
            "clone",
            "--source",
            str(database),
            "--dest",
            str(clone),
            "--holder",
            holder,
            "--purpose",
            "shared ranking",
        ],
        cwd=main_root,
        check=True,
    )
    try:
        launcher = snapshot_launcher()
        command = [
            sys.executable,
            "-B",
            "-c",
            launcher,
            str(main_root),
            str(budget),
            str(main_driver),
            str(worktree_driver),
            "snapshot",
            "--db",
            str(clone),
            "--out",
            str(output),
            "--strict",
            "--require-expectation-cache",
        ]
        command += snapshot_scope_arguments(BOUNDARIES, lotteries, windows)
        child_env = {**os.environ, "MSA_RANKING_CHILD_HANDSHAKE": "1"}
        child = subprocess.Popen(
            command, cwd=root, stdin=subprocess.PIPE, env=child_env, pass_fds=(lock_fd,)
        )
        try:
            _write_control(marker, {"pid": child.pid, "worker_pid": os.getpid()})
            if child.stdin is None:
                raise ValueError("ranking child handshake is unavailable")
            child.stdin.write(b"1")
            child.stdin.close()
            require_successful_child(child.wait(), command)
        except BaseException:
            if child.poll() is None:
                child.terminate()
                child.wait()
            raise
        after, _, _, _ = bounded_inputs(root, lotteries, windows)
        after_sources = cast(dict[str, str], after["program"])
        after_observed = observe_sources(root, after_sources)
        changed = sorted(
            name
            for name in observed.keys() | after_observed.keys()
            if observed.get(name) != after_observed.get(name)
        )
        if current != after or changed:
            changed = [display_input_name(name) for name in changed]
            if current.get("engine_source_sha256") != after.get("engine_source_sha256"):
                changed.append("tools/msa_shared_ranking.py")
            if current.get("database") != after.get("database"):
                changed.append("formal database")
            if current.get("exact_expectation_sha256") != after.get("exact_expectation_sha256"):
                changed.append("exact expectation cache")
            if current.get("database_registry_identity") != after.get("database_registry_identity"):
                changed.append("database registry")
            raise ValueError(f"inputs changed during calculation: {sorted(set(changed))}")
        if source_file_identity(main_driver) != main_driver_identity or stable_file_digest(
            main_driver
        ) != stable_file_digest(worktree_driver):
            raise ValueError("main ranking acceptance tool changed during calculation")
        if not frozen_inputs_match_main(root, after_sources):
            raise ValueError("selection-only source inputs changed during calculation")
        if not committed_program(root, cast(dict[str, str], after["program"]), revision):
            raise ValueError("ranking program inputs changed during calculation")
        proof: dict[str, Any] = {
            "version": 1,
            "evidence": current,
            "sha256": stable_file_digest(output),
            "snapshot_identity": snapshot_identity(output),
            "selection_safe": True,
            "revision": revision,
            "committed_inputs": True,
        }
        if not verify_snapshot(output, proof, current):
            raise ValueError("calculated snapshot failed validation")
        decoded: Any = json.loads(output.read_bytes())
        if not isinstance(decoded, dict):
            raise ValueError("invalid snapshot object")
        provenance: Any = cast(dict[str, Any], decoded).get("provenance")
        if not isinstance(provenance, dict):
            raise ValueError("invalid snapshot provenance")
        trace: Any = cast(dict[str, Any], provenance).get("opened_path_keys")
        if not isinstance(trace, list) or not all(
            isinstance(item, str) for item in cast(list[Any], trace)
        ):
            raise ValueError("snapshot lacks verified program trace")
        mandatory = {
            source_path_key(name)
            for name in source_paths(root)
            if name.startswith(("config/", "src/lottolab/strategies/"))
            or name
            in {
                "tools/msa_ranking_acceptance.py",
                "tests/fixtures/legacy/p600b/strategy_catalog.json",
            }
        }
        relevant_keys = set(cast(list[str], trace)) | mandatory
        if not relevant_keys.issubset(sources):
            raise ValueError("snapshot program trace is outside tracked inputs")
        relevant = {key: sources[key] for key in sorted(relevant_keys)}
        return publish_snapshot(shared, output, current, revision, relevant)
    finally:
        subprocess.run(
            [
                sys.executable,
                "-B",
                str(guard),
                "release",
                "--clone",
                str(clone),
                "--holder",
                holder,
            ],
            cwd=main_root,
            check=False,
        )


def publish_snapshot(
    shared: Path,
    output: Path,
    evidence: dict[str, Any],
    revision: str,
    relevant: dict[str, str] | None = None,
) -> Path:
    """Publish one bounded snapshot, evicting only authenticated old results."""
    import fcntl
    import hmac
    import secrets
    import shutil
    import time

    scratch = shared.parent
    if (
        shared.is_symlink()
        or output.is_symlink()
        or output.parent.is_symlink()
        or not output.resolve(strict=True).is_relative_to(scratch.resolve(strict=True))
        or output.parent == shared
        or output.name != "snapshot.json"
    ):
        raise ValueError("snapshot staging path is invalid")
    staged_identity = snapshot_identity(output)
    proof: dict[str, Any] = {
        "version": 1,
        "evidence": evidence,
        "sha256": stable_file_digest(output),
        "snapshot_identity": staged_identity,
        "selection_safe": True,
        "revision": revision,
        "committed_inputs": True,
        "relevant_program": relevant if relevant is not None else evidence.get("program", {}),
        "published_ns": time.time_ns(),
    }
    if not verify_snapshot(output, proof, evidence):
        raise ValueError("snapshot failed validation before publication")
    if shutil.disk_usage(shared).free < 3 * 1024**3 + PROOF_RESERVE_BYTES:
        raise OSError("less than 3 GiB of free disk space")
    with (shared / ".publish.lock").open("a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        key_path = shared / ".authentication-key"
        if key_path.is_symlink():
            raise ValueError("authentication key is a symlink")
        if not key_path.exists():
            if any(shared.glob("*/snapshot.json.proof.json")):
                raise ValueError("authentication key is missing for existing results")
            fd = os.open(key_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "wb") as key_file:
                key_file.write(secrets.token_bytes(32))
        key = key_path.read_bytes()
        if len(key) != 32:
            raise ValueError("invalid authentication key")
        records: list[tuple[int, bytes, Path, Path, dict[str, Any], dict[str, int]]] = []
        snapshots = set(shared.glob("*/snapshot.json"))
        for proof_path in shared.glob("*/snapshot.json.proof.json"):
            proof_stat = snapshot_identity(proof_path)
            parsed: Any = json.loads(proof_path.read_bytes())
            if not isinstance(parsed, dict):
                raise ValueError(f"invalid existing proof: {proof_path}")
            parsed = cast(dict[str, Any], parsed)
            if not proof_authentic(parsed, key):
                raise ValueError(f"unauthenticated existing proof: {proof_path}")
            saved: Any = parsed.get("evidence")
            published = parsed.get("published_ns")
            if not isinstance(saved, dict) or type(published) is not int:
                raise ValueError(f"invalid existing evidence: {proof_path}")
            saved = cast(dict[str, Any], saved)
            snapshot = Path(str(proof_path).removesuffix(".proof.json"))
            if snapshot not in snapshots or not verify_snapshot(snapshot, parsed, saved):
                raise ValueError(f"existing snapshot cannot be verified: {snapshot}")
            if snapshot_identity(proof_path) != proof_stat:
                raise ValueError(f"existing proof changed while reading: {proof_path}")
            records.append(
                (
                    published,
                    canonical_json(saved["database"]),
                    snapshot,
                    proof_path,
                    parsed,
                    proof_stat,
                )
            )
            snapshots.remove(snapshot)
        if snapshots:
            raise ValueError("unverified shared snapshots require owner review")
        incoming = canonical_json(evidence["database"])
        proof["published_ns"] = max(
            time.time_ns(), max((entry[0] for entry in records), default=0) + 1
        )
        versions: dict[bytes, int] = {incoming: proof["published_ns"]}
        for published, version, *_ in records:
            versions[version] = max(versions.get(version, 0), published)
        keep_versions = {
            version
            for version, _ in sorted(versions.items(), key=lambda item: item[1], reverse=True)[:2]
        }
        target_dir = shared / output.parent.name
        target = target_dir / output.name
        if target_dir.exists() or target_dir.is_symlink():
            raise ValueError("published snapshot directory already exists")
        needed = int(staged_identity["size"]) + PROOF_RESERVE_BYTES
        candidates = sorted(records, key=lambda item: (item[1] in keep_versions, item[0]))
        removable = sum(item[2].stat().st_size + item[3].stat().st_size for item in candidates)
        if (
            needed > MAX_SHARED_BYTES
            or shared_usage_bytes(shared) - removable + needed > MAX_SHARED_BYTES
        ):
            raise ValueError("shared ranking capacity is occupied by unverified files")
        for _when, version, snapshot, proof_path, saved_proof, proof_stat in candidates:
            must_evict = (
                version not in keep_versions
                or shared_usage_bytes(shared) + needed > MAX_SHARED_BYTES
            )
            if not must_evict:
                continue
            if (
                snapshot_identity(snapshot) != saved_proof.get("snapshot_identity")
                or snapshot_identity(proof_path) != proof_stat
            ):
                raise ValueError("eviction candidate changed after validation")
            os.unlink(snapshot)
            os.unlink(proof_path)
        if shared_usage_bytes(shared) + needed > MAX_SHARED_BYTES:
            raise ValueError("shared ranking capacity is occupied by unverified files")
        if snapshot_identity(output) != staged_identity:
            raise ValueError("staged snapshot changed before publication")
        proof["tag"] = hmac.digest(key, canonical_json(proof), "sha256").hex()
        proof_path = Path(f"{output}.proof.json")
        fd = os.open(proof_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(canonical_json(proof) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        if set(output.parent.iterdir()) != {output, proof_path}:
            raise ValueError("staging directory has unexpected entries")
        if snapshot_identity(output) != staged_identity:
            raise ValueError("staged snapshot changed before publication")
        os.rename(output.parent, target_dir)
    return target


def worktree_sources_clean(root: Path) -> bool:
    """Reject untracked or changed inputs using Git index metadata only."""
    import subprocess

    try:
        ranking_sources(root)
        return True
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def find_cached_snapshot(
    root: Path,
    shared_root: Path,
    database: Path,
    cache: Path,
    registry: Path,
    lotteries: tuple[str, ...],
    windows: tuple[str, ...],
) -> Path | None:
    """Reuse only a signed snapshot matching a clean checkout and exact scope."""
    if not shared_root.is_dir():
        return None
    current_program = ranking_sources(root)
    target = resolved_commit(root, "HEAD")
    for proof_path in sorted(shared_root.glob("*/snapshot.json.proof.json")):
        try:
            proof: Any = json.loads(proof_path.read_bytes())
            if not isinstance(proof, dict):
                continue
            proof = cast(dict[str, Any], proof)
            evidence: Any = proof.get("evidence")
            if not isinstance(evidence, dict):
                continue
            evidence = cast(dict[str, Any], evidence)
            original: Any = evidence.get("program")
            relevant: Any = proof.get("relevant_program")
            if not isinstance(original, dict) or not isinstance(relevant, dict):
                continue
            original = cast(dict[str, str], original)
            relevant = cast(dict[str, str], relevant)
            if (
                stable_file_digest(root / "tools/msa_shared_ranking.py")
                != evidence.get("engine_source_sha256")
                or set(original) != set(current_program)
                or any(current_program.get(key) != value for key, value in relevant.items())
                or evidence.get("lotteries") != sorted(lotteries)
                or evidence.get("windows") != sorted(windows)
            ):
                continue
            snapshot = Path(str(proof_path).removesuffix(".proof.json"))
            code, _ = check_snapshot(root, snapshot, shared_root, target, database, cache, registry)
            if code == 0 and ranking_sources(root) == current_program:
                return snapshot
        except (OSError, ValueError, TypeError):
            continue
    return None


def resolved_commit(root: Path, name: str) -> str:
    import subprocess

    if name.startswith("-"):
        raise ValueError("invalid revision")
    return subprocess.run(
        ["git", "rev-parse", "--verify", f"{name}^{{commit}}"],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _write_control(path: Path, value: dict[str, Any]) -> None:
    """Replace a control record atomically; callers hold the shared lock."""
    import uuid

    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(canonical_json(value) + b"\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def _job_status(main_root: Path, task_id: str, name: str) -> dict[str, Any] | None:
    import subprocess
    import sys

    command = [
        sys.executable,
        "-B",
        str(main_root / "tools/msa_heavy_submit.py"),
        "status",
        "--task-id",
        task_id,
        "--name",
        name,
    ]
    result = subprocess.run(command, cwd=main_root, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        return {"state": "not_found"} if result.stderr.strip() == "job not found" else None
    try:
        value: Any = json.loads(result.stdout)
    except ValueError:
        return None
    return cast(dict[str, Any], value) if isinstance(value, dict) else None


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def release_abandoned_clone(main_root: Path, task_id: str, name: str) -> bool:
    """Wait for the recorded child, then release only this worker's guarded clone."""
    import subprocess
    import sys

    pending = main_root / ".task-data/_scratch/shared-ranking-pending"
    marker = pending / f"{name}.child.json"
    if marker.is_symlink():
        raise ValueError("child process record is a symlink")
    if marker.exists():
        record: Any = json.loads(marker.read_bytes())
        if not isinstance(record, dict):
            raise ValueError("invalid child process record")
        for key in ("worker_pid", "pid"):
            pid: Any = cast(dict[str, Any], record).get(key)
            if key == "pid" and pid is None:
                continue
            if type(pid) is not int or pid <= 0:
                raise ValueError("invalid child process identifier")
            if _alive(pid):
                return False
    clone = pending / f"{name}.sqlite3"
    if not clone.exists() and not clone.is_symlink():
        return True
    command = [
        sys.executable,
        "-B",
        str(main_root / "tools/msa_scratch_clone_guard.py"),
        "release",
        "--clone",
        str(clone),
        "--holder",
        task_id,
    ]
    result = subprocess.run(command, cwd=main_root, capture_output=True, text=True, check=False)
    if result.returncode or "KEPT" in result.stdout:
        print(result.stdout, result.stderr, file=sys.stderr)
        return False
    return not clone.exists() and not clone.is_symlink()


def get_snapshot(
    root: Path,
    lotteries: tuple[str, ...],
    windows: tuple[str, ...],
    task_id: str,
) -> Path:
    """Join one globally scheduled worker without consuming a heavy slot while waiting."""
    import fcntl
    import re
    import shutil
    import subprocess
    import sys
    import time
    import uuid

    if not SELECTION_SAFE_ENABLED:
        raise ValueError("shared ranking is not yet selection-bound")

    import lottolab
    from lottolab.infrastructure.persistence.project_database_paths import (
        canonical_project_root,
        project_database_environment,
    )

    if not Path(lottolab.__file__).resolve().is_relative_to((root / "src").resolve()):
        raise ValueError("lottolab is not loaded from the requested worktree")
    os.environ["PYTHONPATH"] = str(root / "src")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", task_id):
        raise ValueError("invalid task identifier")
    if any(
        name.startswith("LOTTOLAB_") and name != "LOTTOLAB_EXACT_EXPECTATION_CACHE_DB"
        for name in os.environ
    ):
        raise ValueError("unverified LOTTOLAB environment variables")
    main_root = canonical_project_root()
    registered = project_database_environment({})
    database = Path(registered["LOTTOLAB_REPLAY_BACKFILL_DB"])
    cache = Path(
        os.environ.get("LOTTOLAB_EXACT_EXPECTATION_CACHE_DB")
        or registered["LOTTOLAB_EXACT_EXPECTATION_CACHE_DB"]
    )
    os.environ["LOTTOLAB_EXACT_EXPECTATION_CACHE_DB"] = str(cache)
    registry = main_root / "data/databases/database-locations.json"
    shared = main_root / ".task-data/_scratch/shared-ranking"
    cached = find_cached_snapshot(root, shared, database, cache, registry, lotteries, windows)
    if cached is not None:
        return cached
    if shutil.disk_usage(main_root).free < 3 * 1024**3:
        raise OSError("less than 3 GiB of free disk space")
    shared.mkdir(parents=True, exist_ok=True)
    control = shared / ".active.json"
    lock_path = shared / ".get.lock"
    while True:
        cached = find_cached_snapshot(root, shared, database, cache, registry, lotteries, windows)
        if cached is not None:
            return cached
        with lock_path.open("a+b") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            cached = find_cached_snapshot(
                root, shared, database, cache, registry, lotteries, windows
            )
            if cached is not None:
                return cached
            if control.is_symlink():
                raise ValueError("active job record is a symlink")
            active: Any = json.loads(control.read_bytes()) if control.exists() else {}
            if not isinstance(active, dict):
                raise ValueError("invalid active job record")
            active = cast(dict[str, Any], active)
            active_task, active_name = active.get("task_id"), active.get("name")
            wait = False
            interrupted = False
            state: dict[str, Any] | None = None
            if isinstance(active_task, str) and isinstance(active_name, str):
                state = _job_status(main_root, active_task, active_name)
                if state is None:
                    raise ValueError("cannot determine active job status; refusing duplicate")
                if state.get("state") == "not_found":
                    submitter = active.get("submitter_pid")
                    if type(submitter) is int and submitter > 0 and _alive(submitter):
                        wait = True
                    else:
                        label = f"gui/{os.getuid()}/com.msa.heavyjob.{active_task}.{active_name}"
                        query = subprocess.run(
                            ["/bin/launchctl", "print", label], capture_output=True, check=False
                        )
                        if query.returncode == 0:
                            wait = True
                        elif query.returncode != 113:
                            raise ValueError("cannot determine launchd job status")
                        else:
                            interrupted = True
                            wait = not release_abandoned_clone(main_root, active_task, active_name)
                elif state.get("state") not in {"succeeded", "failed", "stopped", "disappeared"}:
                    wait = True
                elif state.get("state") in {"stopped", "disappeared", "failed"}:
                    code = state.get("exit_code")
                    interrupted = state.get("state") != "failed" or (
                        type(code) is int and (code == 75 or code < 0 or 128 < code <= 192)
                    )
                    pid = state.get("pid")
                    if interrupted and type(pid) is int and pid > 0 and _alive(pid):
                        wait = True
                    elif interrupted:
                        wait = not release_abandoned_clone(main_root, active_task, active_name)
            if not wait:
                if shutil.disk_usage(main_root).free < 3 * 1024**3 + 2 * 1024**2:
                    raise OSError("less than 3 GiB of free disk space")
                evidence, _, _, _ = bounded_inputs(root, lotteries, windows)
                revision = resolved_commit(root, "HEAD")
                own_script = root / "tools/msa_shared_ranking.py"
                own_hash = stable_file_digest(own_script)
                import subprocess as _subprocess

                blob = _subprocess.run(
                    ["git", "show", f"{revision}:tools/msa_shared_ranking.py"],
                    cwd=root,
                    check=True,
                    capture_output=True,
                ).stdout
                if hashlib.sha256(blob).hexdigest() != own_hash:
                    raise ValueError("commit the shared ranking tool before submitting work")
                key = evidence_key(evidence)
                if calculation_busy(shared, key):
                    time.sleep(2)
                    continue
                if (
                    isinstance(active_task, str)
                    and isinstance(active_name, str)
                    and state is not None
                    and active.get("key") == key
                    and state.get("state") in {"succeeded", "failed"}
                    and not interrupted
                ):
                    raise ValueError(
                        "shared calculation did not yield a valid result: "
                        f"{active_task}/{active_name}"
                    )
                name = f"ranking-{key[:16]}-{uuid.uuid4().hex[:8]}"
                request_path = shared / f"{name}.request.json"
                _write_control(request_path, evidence)
                record = {
                    "task_id": task_id,
                    "name": name,
                    "submitter_pid": os.getpid(),
                    "key": key,
                }
                _write_control(control, record)
                launcher = (
                    "import subprocess,sys; from pathlib import Path; "
                    "r=Path(sys.argv.pop(1)); v=sys.argv.pop(1); "
                    "f=str(r/'tools/msa_shared_ranking.py'); "
                    "s=subprocess.check_output(['git','show',"
                    "v+':tools/msa_shared_ranking.py'],cwd=r); "
                    "n={'__name__':'__main__','__file__':f}; exec(compile(s,f,'exec'),n)"
                )
                command = [
                    sys.executable,
                    "-B",
                    str(main_root / "tools/msa_heavy_submit.py"),
                    "submit",
                    "--task-id",
                    task_id,
                    "--name",
                    name,
                    "--min-free-gib",
                    "3",
                    "--env",
                    "LOTTOLAB_EXACT_EXPECTATION_CACHE_DB",
                    "--",
                    sys.executable,
                    "-B",
                    "-c",
                    launcher,
                    str(root),
                    revision,
                    "_worker",
                    "--request",
                    str(request_path),
                    "--task-id",
                    task_id,
                    "--work-name",
                    name,
                ]
                subprocess.run(command, cwd=root, check=True, stdout=subprocess.DEVNULL)
        time.sleep(2)


def main() -> int:
    import argparse
    import re
    import subprocess
    import sys

    from lottolab.infrastructure.persistence.project_database_paths import (
        canonical_project_root,
        project_database_environment,
    )

    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="check an existing shared ranking snapshot")
    check.add_argument("snapshot", type=Path)
    check.add_argument("--commit", default="origin/main")
    get = commands.add_parser("get", help="reuse or schedule a strict ranking snapshot")
    get.add_argument(
        "--lottery", action="append", choices=("BIG_LOTTO", "POWER_LOTTO", "DAILY_539")
    )
    get.add_argument(
        "--window", action="append", choices=("FULL", "RECENT_750", "RECENT_300", "RECENT_50")
    )
    get.add_argument("--task-id", required=True)
    worker = commands.add_parser("_worker", help=argparse.SUPPRESS)
    worker.add_argument("--request", type=Path, required=True)
    worker.add_argument("--task-id", required=True)
    worker.add_argument("--work-name", required=True)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    try:
        main_root = canonical_project_root()
        registered = project_database_environment({})
        if args.command == "get":
            lotteries = tuple(args.lottery or ("BIG_LOTTO", "POWER_LOTTO", "DAILY_539"))
            windows = tuple(args.window or ("FULL",))
            if len(set(lotteries)) != len(lotteries) or len(set(windows)) != len(windows):
                raise ValueError("duplicate lottery or window")
            print(get_snapshot(root, lotteries, windows, args.task_id))
            return 0
        if args.command == "_worker":
            if os.environ.get("MSA_HEAVY_SLOT_HELD") != "1":
                raise ValueError("worker requires an allocated heavy slot")
            shared = main_root / ".task-data/_scratch/shared-ranking"
            if (
                args.request.is_symlink()
                or not args.request.resolve(strict=True).is_relative_to(shared.resolve(strict=True))
                or not re.fullmatch(r"[A-Za-z0-9_-]+", args.work_name)
            ):
                raise ValueError("invalid worker request")
            request: Any = json.loads(args.request.read_bytes())
            if not isinstance(request, dict):
                raise ValueError("invalid worker evidence")
            request = cast(dict[str, Any], request)
            lotteries = tuple(cast(list[str], request["lotteries"]))
            windows = tuple(cast(list[str], request["windows"]))
            print(
                calculate_snapshot(root, lotteries, windows, args.task_id, request, args.work_name)
            )
            return 0
        database = Path(registered["LOTTOLAB_REPLAY_BACKFILL_DB"])
        cache = Path(
            os.environ.get("LOTTOLAB_EXACT_EXPECTATION_CACHE_DB")
            or registered["LOTTOLAB_EXACT_EXPECTATION_CACHE_DB"]
        )
        target = resolved_commit(root, args.commit)
        code, lines = check_snapshot(
            root,
            args.snapshot,
            main_root / ".task-data/_scratch/shared-ranking",
            target,
            database,
            cache,
            main_root / "data/databases/database-locations.json",
        )
        for line in lines:
            print(line)
        return code
    except CalculationBusy as exc:
        print(f"等待既有計算: {exc}", file=sys.stderr)
        return 75
    except CalculationInterrupted as exc:
        print(f"計算中斷: {exc}", file=sys.stderr)
        return min(255, 128 + exc.signal_number)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        print(f"無法判斷: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
