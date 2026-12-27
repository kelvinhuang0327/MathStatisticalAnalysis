#!/usr/bin/env python3
"""Shared, selection-bounded official-ranking snapshots."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, cast

# Disabled until every ranking input is proven selection-bound.
SELECTION_SAFE_ENABLED = False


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


def ranking_sources(root: Path) -> dict[str, str]:
    """Fingerprint the ranking import closure and the executable snapshot driver."""
    if not SELECTION_SAFE_ENABLED:
        raise ValueError("ranking source inventory is not yet selection-bound")
    from lottolab.infrastructure.persistence.official_ranking_result_cache import (
        ranking_program_files,
    )

    root = root.resolve(strict=True)
    selected = set(ranking_program_files(root))
    selected.add(root / "tools" / "msa_ranking_acceptance.py")
    selected.add(root / "tests/fixtures/legacy/p600b/strategy_catalog.json")
    result: dict[str, str] = {}
    for item in sorted(selected):
        relative = item.relative_to(root).as_posix()
        result[relative] = stable_file_digest(item)
    return result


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
        "program": ranking_sources(root),
        "database": source_file_identity(database),
        "exact_expectation_path": str(expectation_cache.resolve(strict=True)),
        "exact_expectation_identity": source_file_identity(expectation_cache),
        "exact_expectation_sha256": cache_database_digest(expectation_cache),
        "lotteries": sorted(lotteries),
        "windows": sorted(windows),
        "bounds": bounds,
        "mode": "experiment",
    }


def verify_snapshot(snapshot_path: Path, proof: dict[str, Any], expected: dict[str, Any]) -> bool:
    """Reject incomplete, changed, differently scoped or unbounded snapshots."""
    try:
        if proof.get("version") != 1 or proof.get("evidence") != expected:
            return False
        raw = snapshot_path.read_bytes()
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
            name in program
            or name.startswith(("config/", "src/lottolab/strategies/", "data/"))
            or (state in {"A", "D"} and name.startswith("src/lottolab/"))
        ):
            changes.append(name)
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
        if not verify_snapshot(snapshot_path, proof, evidence):
            return 2, ["無法判斷: 排行結果或範圍驗證失敗"]
        revision = proof.get("revision")
        if not isinstance(revision, str) or proof.get("committed_inputs") is not True:
            return 2, ["無法判斷: 缺少可核對的程式版本"]
        source_program: Any = evidence.get("program")
        if not isinstance(source_program, dict) or not source_program:
            return 2, ["無法判斷: 缺少排行程式來源"]
        source_program = cast(dict[str, str], source_program)
        changes = compare_git_inputs(root, revision, target_revision, source_program)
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
    """Compare each current source digest with bytes in the specified Git tree."""
    import subprocess
    import tarfile

    if not sources:
        return False
    found: dict[str, str] = {}
    command = ["git", "archive", "--format=tar", revision, "--", *sorted(sources)]
    try:
        with subprocess.Popen(
            command, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        ) as proc:
            if proc.stdout is None:
                return False
            with tarfile.open(fileobj=proc.stdout, mode="r|*") as archive:
                for member in archive:
                    if member.isdir():
                        continue
                    stream = archive.extractfile(member) if member.isfile() else None
                    if stream is None or member.name not in sources or member.name in found:
                        return False
                    digest = hashlib.sha256()
                    with stream:
                        while chunk := stream.read(1024 * 1024):
                            digest.update(chunk)
                    found[member.name] = digest.hexdigest()
            return proc.wait() == 0 and found == sources
    except (OSError, ValueError, tarfile.TarError, subprocess.SubprocessError):
        return False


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
        lottery: selection_upper_bound(lottery, path=root / "config/holdout_boundaries.json")
        for lottery in lotteries
    }
    evidence = request_evidence(root, database, cache, lotteries, windows, bounds)
    registry = main_root / "data/databases/database-locations.json"
    evidence["database_registry_sha256"] = stable_file_digest(registry)
    evidence["database_registry_identity"] = source_file_identity(registry)
    return evidence, database, cache, main_root


def observe_sources(
    root: Path, sources: dict[str, str]
) -> dict[str, tuple[int, int, int, int, int]]:
    """Capture source metadata to detect changes that are later reverted."""
    result: dict[str, tuple[int, int, int, int, int]] = {}
    for name in sorted(sources):
        item = root / name
        if item.is_symlink():
            raise ValueError(f"source is a symlink: {name}")
        stat = item.stat()
        result[name] = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    return result


def shared_usage_bytes(shared: Path) -> int:
    """Count shared records and snapshots; guarded SQLite clones are temporary inputs."""
    total = 0
    for item in shared.iterdir():
        if item.is_symlink() or not item.is_file():
            raise ValueError(f"unexpected shared ranking entry: {item}")
        clone_suffixes = (".sqlite3", ".sqlite3.holder.json", ".sqlite3.writer.lock")
        if not item.name.endswith(clone_suffixes):
            total += item.stat().st_size
    return total


def snapshot_launcher() -> str:
    """Load the official driver while guarding its final snapshot write."""
    return "\n".join(
        (
            "import importlib.util, shutil, sys",
            "from pathlib import Path",
            "main = Path(sys.argv.pop(1)); budget = int(sys.argv.pop(1))",
            "p = sys.argv.pop(1); w = sys.argv.pop(1)",
            "spec = importlib.util.spec_from_file_location('msa_ranking_acceptance', p)",
            "module = importlib.util.module_from_spec(spec)",
            "sys.modules[spec.name] = module; spec.loader.exec_module(module); module.__file__ = w",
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


def calculate_snapshot(
    root: Path,
    lotteries: tuple[str, ...],
    windows: tuple[str, ...],
    holder: str,
    request: dict[str, Any],
    work_name: str,
) -> Path:
    """Calculate a strict snapshot on a guarded clone and verify both endpoints."""
    import shutil
    import subprocess
    import sys

    if not SELECTION_SAFE_ENABLED:
        raise ValueError("ranking calculation is not yet selection-bound")
    current, database, _, main_root = bounded_inputs(root, lotteries, windows)
    if current != request:
        raise ValueError("ranking inputs changed before calculation")
    sources = cast(dict[str, str], current["program"])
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
    clone = shared / f"{work_name}.sqlite3"
    output = shared / f"{work_name}.snapshot.json"
    if output.exists() or output.is_symlink():
        raise ValueError("snapshot output already exists")
    budget = 500 * 1024**2 - shared_usage_bytes(shared) - 2 * 1024**2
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
        for lottery in lotteries:
            command += ["--lottery", lottery]
        for window in windows:
            command += ["--window", window]
        subprocess.run(command, cwd=root, check=True)
        after, _, _, _ = bounded_inputs(root, lotteries, windows)
        after_sources = cast(dict[str, str], after["program"])
        after_observed = observe_sources(root, after_sources)
        changed = sorted(
            name
            for name in observed.keys() | after_observed.keys()
            if observed.get(name) != after_observed.get(name)
        )
        if current != after or changed:
            changed.extend(changed_inputs(sources, after_sources))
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
        if not committed_program(root, cast(dict[str, str], after["program"]), revision):
            raise ValueError("ranking program inputs changed during calculation")
        proof: dict[str, Any] = {
            "version": 1,
            "evidence": current,
            "sha256": stable_file_digest(output),
            "revision": revision,
            "committed_inputs": True,
        }
        if not verify_snapshot(output, proof, current):
            raise ValueError("calculated snapshot failed validation")
        return publish_snapshot(shared, output, current, revision)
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


def publish_snapshot(shared: Path, output: Path, evidence: dict[str, Any], revision: str) -> Path:
    """Authenticate and publish a verified snapshot without deleting files."""
    import fcntl
    import hmac
    import secrets
    import time

    if output.parent != shared or output.is_symlink():
        raise ValueError("snapshot is outside the shared directory")
    proof: dict[str, Any] = {
        "version": 1,
        "evidence": evidence,
        "sha256": stable_file_digest(output),
        "revision": revision,
        "committed_inputs": True,
        "published_ns": time.time_ns(),
    }
    if not verify_snapshot(output, proof, evidence):
        raise ValueError("snapshot failed validation before publication")
    import shutil

    if shutil.disk_usage(shared).free < 3 * 1024**3 + 2 * 1024**2:
        raise OSError("less than 3 GiB of free disk space")
    with (shared / ".publish.lock").open("a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        key_path = shared / ".authentication-key"
        if key_path.is_symlink():
            raise ValueError("authentication key is a symlink")
        if not key_path.exists():
            if any(shared.glob("*.proof.json")):
                raise ValueError("authentication key is missing for existing results")
            fd = os.open(key_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "wb") as key_file:
                key_file.write(secrets.token_bytes(32))
        key = key_path.read_bytes()
        if len(key) != 32:
            raise ValueError("invalid authentication key")
        database_versions: set[bytes] = set()
        total = 0
        for other_proof in shared.glob("*.proof.json"):
            if other_proof.is_symlink():
                raise ValueError(f"unexpected proof symlink: {other_proof}")
            parsed: Any = json.loads(other_proof.read_bytes())
            if not isinstance(parsed, dict):
                raise ValueError(f"invalid existing proof: {other_proof}")
            parsed = cast(dict[str, Any], parsed)
            if not proof_authentic(parsed, key):
                raise ValueError(f"unauthenticated existing proof: {other_proof}")
            saved: Any = parsed.get("evidence")
            if not isinstance(saved, dict) or "database" not in saved:
                raise ValueError(f"invalid existing evidence: {other_proof}")
            saved = cast(dict[str, Any], saved)
            database_versions.add(canonical_json(saved["database"]))
        for item in shared.glob("*.snapshot.json"):
            if item.is_symlink() or not item.is_file():
                raise ValueError(f"invalid shared snapshot: {item}")
            total += item.stat().st_size
        database_versions.add(canonical_json(evidence["database"]))
        total = max(total, shared_usage_bytes(shared))
        if len(database_versions) > 2 or total + 2 * 1024**2 > 500 * 1024**2:
            raise ValueError(
                "shared ranking capacity exceeded; existing files require owner review"
            )
        proof["tag"] = hmac.digest(key, canonical_json(proof), "sha256").hex()
        proof_path = Path(f"{output}.proof.json")
        fd = os.open(proof_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(canonical_json(proof) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
    return output


def worktree_sources_clean(root: Path) -> bool:
    """Fail closed on worktree changes, ignored inputs and Git index shortcuts."""
    import subprocess

    paths = [
        "src/lottolab",
        "config",
        "tests/fixtures/legacy/p600b/strategy_catalog.json",
        "tools/msa_ranking_acceptance.py",
    ]
    status = subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "status",
            "--porcelain",
            "-z",
            "--untracked-files=all",
            "--",
            *paths,
        ],
        cwd=root,
        check=True,
        capture_output=True,
    ).stdout
    if status:
        return False
    ignored = subprocess.run(
        [
            "git",
            "ls-files",
            "-z",
            "--others",
            "--ignored",
            "--exclude-standard",
            "--",
            "src/lottolab",
            "config",
        ],
        cwd=root,
        check=True,
        capture_output=True,
    ).stdout
    if ignored:
        return False
    indexed = subprocess.run(
        ["git", "ls-files", "-v", "-z", "--", *paths],
        cwd=root,
        check=True,
        capture_output=True,
    ).stdout.split(b"\0")
    return bool(indexed) and all(item.startswith(b"H ") for item in indexed if item)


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
    if not shared_root.is_dir() or not worktree_sources_clean(root):
        return None
    target = resolved_commit(root, "HEAD")
    for proof_path in sorted(shared_root.glob("*.snapshot.json.proof.json")):
        try:
            proof: Any = json.loads(proof_path.read_bytes())
            if not isinstance(proof, dict):
                continue
            proof = cast(dict[str, Any], proof)
            evidence: Any = proof.get("evidence")
            if not isinstance(evidence, dict):
                continue
            evidence = cast(dict[str, Any], evidence)
            if evidence.get("lotteries") != sorted(lotteries) or evidence.get("windows") != sorted(
                windows
            ):
                continue
            snapshot = Path(str(proof_path).removesuffix(".proof.json"))
            code, _ = check_snapshot(root, snapshot, shared_root, target, database, cache, registry)
            if code == 0 and worktree_sources_clean(root):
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
                elif state.get("state") not in {"succeeded", "failed", "stopped", "disappeared"}:
                    wait = True
            if not wait:
                if shutil.disk_usage(main_root).free < 3 * 1024**3 + 2 * 1024**2:
                    raise OSError("less than 3 GiB of free disk space")
                evidence, _, _, _ = bounded_inputs(root, lotteries, windows)
                revision = resolved_commit(root, "HEAD")
                own_script = root / "tools/msa_shared_ranking.py"
                own_hash = stable_file_digest(own_script)
                if not committed_program(root, {"tools/msa_shared_ranking.py": own_hash}, revision):
                    raise ValueError("commit the shared ranking tool before submitting work")
                key = evidence_key(evidence)
                if (
                    isinstance(active_task, str)
                    and isinstance(active_name, str)
                    and state is not None
                    and active.get("key") == key
                    and state.get("state") in {"succeeded", "failed"}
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
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        print(f"無法判斷: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
