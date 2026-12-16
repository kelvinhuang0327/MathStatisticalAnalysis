#!/usr/bin/env python3
"""Preserve dirty worktrees before an owner-confirmed removal."""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import fcntl
import hashlib
import json
import os
import secrets
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import msa_delete

GIB = 1024**3
MAX_BATCH_BYTES = GIB - 1024 * 1024
TAIPEI = dt.timezone(dt.timedelta(hours=8))
MAIN = msa_delete.CANONICAL_REPO
SCRATCH = MAIN / ".task-data/_scratch"
SALVAGE_ROOT = SCRATCH / "worktree-salvage"
LOG_ROOT = SCRATCH / "msa_worktree_salvage_log"


def git(repo: Path, *args: str, env: dict[str, str] | None = None) -> bytes:
    result = subprocess.run(
        ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(repo), *args],
        capture_output=True,
        env=env,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(
            f"git {args[0]} failed: {result.stderr.decode(errors='replace').strip()}"
        )
    return result.stdout


def git_ok(repo: Path, *args: str) -> bool:
    result = subprocess.run(
        ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(repo), *args],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if result.returncode not in (0, 1):
        raise RuntimeError(f"git {args[0]} failed: {result.returncode}")
    return result.returncode == 0


def names(data: bytes) -> list[str]:
    return [os.fsdecode(item) for item in data.split(b"\0") if item]


def sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def metadata_for_file(repo: Path, name: str) -> dict[str, object]:
    relative = Path(name)
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        raise ValueError("unsafe Git filename")
    current = repo
    for part in relative.parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"symlink parent: {name}")
    target = repo / relative
    try:
        info = target.lstat()
    except FileNotFoundError:
        return {"kind": "missing"}
    if stat.S_ISLNK(info.st_mode):
        return {
            "kind": "symlink",
            "sha256": hashlib.sha256(os.fsencode(os.readlink(target))).hexdigest(),
        }
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"non-regular file: {name}")
    return {"kind": "file", "mode": stat.S_IMODE(info.st_mode), "sha256": sha(target)}


def snapshot(repo: Path) -> dict[str, Any]:
    head = git(repo, "rev-parse", "HEAD").decode().strip()
    flags = git(repo, "ls-files", "-v", "-z").split(b"\0")
    if any(entry and not entry.startswith(b"H ") for entry in flags):
        raise ValueError("unsupported index flags")
    stage = git(repo, "ls-files", "--stage", "-z")
    status = git(repo, "status", "--porcelain=v2", "-z", "--untracked-files=no")
    if any(record.startswith((b"1 .A ", b"2 .A ")) for record in status.split(b"\0")):
        raise ValueError("intent-to-add index entries are unsupported")
    if any(entry.startswith(b"160000 ") for entry in stage.split(b"\0")):
        raise ValueError("submodules are not supported")
    branch = (
        git(repo, "symbolic-ref", "--quiet", "--short", "HEAD").decode().strip()
        if git_ok(repo, "symbolic-ref", "--quiet", "HEAD")
        else None
    )
    changed = set(
        names(git(repo, "diff", "--no-ext-diff", "--no-textconv", "--name-only", "-z", "HEAD"))
    )
    changed.update(
        names(
            git(
                repo,
                "diff",
                "--cached",
                "--no-ext-diff",
                "--no-textconv",
                "--name-only",
                "-z",
                "HEAD",
            )
        )
    )
    changed.update(names(git(repo, "diff", "--no-ext-diff", "--no-textconv", "--name-only", "-z")))
    untracked = names(git(repo, "ls-files", "--others", "--exclude-standard", "-z"))
    for name in untracked:
        target = repo / name
        if target.is_symlink():
            link = Path(os.readlink(target))
            if link.is_absolute() or not (target.parent / link).resolve().is_relative_to(
                repo.resolve()
            ):
                raise ValueError(f"untracked symlink leaves worktree: {name}")
    changed.update(untracked)
    if git(repo, "ls-files", "--unmerged", "-z"):
        raise ValueError("unmerged index")
    files = {name: metadata_for_file(repo, name) for name in sorted(changed)}
    index = hashlib.sha256(stage).hexdigest()
    return {
        "head": head,
        "branch": branch,
        "files": files,
        "index_sha256": index,
        "untracked": untracked,
    }


def recent_file(repo: Path) -> bool:
    cutoff = time.time() - 48 * 3600

    def onerror(error: OSError) -> None:
        raise error

    for root, dirs, files in os.walk(repo, followlinks=False, onerror=onerror):
        dirs[:] = [name for name in dirs if name != ".git"]
        for name in files:
            if name != ".git" and (Path(root) / name).lstat().st_mtime >= cutoff:
                return True
    return False


LsofRunner = Callable[..., subprocess.CompletedProcess[bytes]]


def _path_is_within(path_value: bytes, root: Path) -> bool | None:
    try:
        name = Path(os.fsdecode(path_value))
        if not name.is_absolute():
            return False
        resolved = name.resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return None
    return resolved == root or root in resolved.parents


def _parse_lsof_fields(
    output: bytes, *, repo: Path, sentinel: Path, own_pid: int
) -> tuple[bool, bool, bool]:
    """Return target-open, sentinel-visible, and structurally-complete flags."""
    if not output or not output.endswith(b"\0"):
        return False, False, False

    fields = output[:-1].split(b"\0")
    current_pid: int | None = None
    current_fd = False
    current_fd_named = False
    process_named = False
    target_open = False
    sentinel_visible = False

    for field in fields:
        if len(field) < 2:
            return target_open, sentinel_visible, False
        code, value = field[:1], field[1:]
        if code == b"p":
            if current_pid is not None and (
                not process_named or (current_fd and not current_fd_named)
            ):
                return target_open, sentinel_visible, False
            if not value.isdigit() or int(value) < 1:
                return target_open, sentinel_visible, False
            current_pid = int(value)
            current_fd = False
            current_fd_named = False
            process_named = False
        elif code == b"f":
            if current_pid is None or not value:
                return target_open, sentinel_visible, False
            if current_fd and not current_fd_named:
                return target_open, sentinel_visible, False
            current_fd = True
            current_fd_named = False
        elif code == b"n":
            if current_pid is None or not current_fd:
                return target_open, sentinel_visible, False
            current_fd_named = True
            process_named = True
            within = _path_is_within(value, repo)
            if within is None:
                return target_open, sentinel_visible, False
            if within:
                target_open = True
            try:
                named_path = Path(os.fsdecode(value)).resolve(strict=False)
            except (OSError, RuntimeError, ValueError):
                return target_open, sentinel_visible, False
            if current_pid == own_pid and named_path == sentinel:
                sentinel_visible = True
        else:
            return target_open, sentinel_visible, False

    if current_pid is None or not process_named or (current_fd and not current_fd_named):
        return target_open, sentinel_visible, False
    return target_open, sentinel_visible, True


def is_open(
    repo: Path,
    *,
    runner: LsofRunner | None = None,
    sentinel_directory: Path | None = None,
) -> bool:
    """Return True for a detected open handle, False only for verified clear, else raise.

    A no-match result requires a complete, warning-free all-process listing with
    a visible positive-control sentinel and effective root privileges. Partial
    process visibility cannot authorize preserving/removing a dirty worktree.
    """
    lsof = shutil.which("lsof")
    if lsof is None:
        raise RuntimeError("cannot verify open files: lsof is unavailable")
    if os.geteuid() != 0:
        raise RuntimeError("cannot verify all-process visibility without root privileges")

    try:
        if repo.is_symlink():
            raise RuntimeError("worktree path is a symlink")
        root = repo.resolve(strict=True)
        info = root.stat()
    except OSError as exc:
        raise RuntimeError("cannot resolve worktree for process check") from exc
    if not root.is_dir() or not stat.S_ISDIR(info.st_mode):
        raise RuntimeError("worktree path is not a stable directory")

    directory = sentinel_directory or Path(tempfile.gettempdir())
    sentinel_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w+b", prefix=".msa-salvage-sentinel-", dir=directory, delete=False
        ) as sentinel_file:
            sentinel_path = Path(sentinel_file.name).resolve(strict=True)
            call = runner or subprocess.run
            result = call(
                [lsof, "-nP", "-F0pfn"],
                capture_output=True,
                check=False,
                timeout=120,
            )
        target_open, sentinel_visible, complete = _parse_lsof_fields(
            result.stdout, repo=root, sentinel=sentinel_path, own_pid=os.getpid()
        )
        if target_open:
            return True
        if result.returncode != 0 or result.stderr:
            raise RuntimeError("lsof returned an error or warning; process state is unknown")
        if not complete:
            raise RuntimeError("lsof output is malformed or incomplete; process state is unknown")
        if not sentinel_visible:
            raise RuntimeError(
                "lsof positive-control sentinel is missing; process state is unknown"
            )
        return False
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("lsof failed; process state is unknown") from exc
    finally:
        if sentinel_path is not None:
            sentinel_path.unlink(missing_ok=True)


def du_size(repo: Path) -> int:
    result = subprocess.run(["du", "-sk", str(repo)], capture_output=True, check=False)
    if result.returncode != 0:
        raise RuntimeError("du failed")
    fields = result.stdout.split(maxsplit=1)
    if not fields:
        raise RuntimeError("du returned no size")
    return int(fields[0]) * 1024


def busy_branches(root: Path) -> set[str]:
    branches: set[str] = set()
    now = dt.datetime.now(TAIPEI).date()
    for offset in (0, 1):
        day = now - dt.timedelta(days=offset)
        for dirname in (f"run-guard-{day:%Y%m%d}", f"run-guard-{day:%Y-%m-%d}"):
            directory = root / dirname
            if not directory.exists():
                continue
            for owner in directory.glob("*/owner.json"):
                value: object = json.loads(owner.read_text(encoding="utf-8"))
                if not isinstance(value, dict):
                    raise ValueError(f"invalid guard: {owner}")
                branch: object = cast(dict[str, object], value).get("branch")
                if isinstance(branch, str):
                    branches.add(branch)
    return branches


class ReviewManager(msa_delete.DeleteManager):
    """Reuse all deletion protections while separately checking saved Git state."""

    def __init__(self, runtime: msa_delete.Runtime, protections: msa_delete.ProtectionSnapshot):
        super().__init__(runtime)
        self.protections = protections
        self.current: list[msa_delete.Worktree] = []

    def _collect_protections(self, target: Path | None = None) -> msa_delete.ProtectionSnapshot:
        return dataclasses.replace(
            self.protections,
            worktrees=[dataclasses.replace(w, dirty=False, unpushed=False) for w in self.current],
        )


class ProtectionDiscovery(msa_delete.DeleteManager):
    """Load shared protections without inspecting any actual worktree contents."""

    def _worktree_states(self, target: Path) -> list[msa_delete.Worktree]:
        return [msa_delete.Worktree(target, "", None, False, False)]


def worktrees(repo: Path) -> list[Path]:
    result: list[Path] = []
    for item in git(repo, "worktree", "list", "--porcelain", "-z").split(b"\0"):
        if item.startswith(b"worktree "):
            result.append(Path(os.fsdecode(item[9:])))
    return result


def candidate_roots(runtime: msa_delete.Runtime) -> tuple[Path, ...]:
    source = runtime.main_checkout or runtime.repo
    return (
        runtime.home / ".codex/worktrees",
        source.parent / ".task-worktrees",
        source / ".task-worktrees",
        source / ".worktrees",
    )


def assess_worktree(
    runtime: msa_delete.Runtime,
    tree: Path,
    *,
    source: Path,
    trees: list[Path],
    aliases: dict[Path, set[Path]],
    protections: msa_delete.ProtectionSnapshot,
    protected_paths: list[tuple[msa_delete.ProtectedPath, set[Path]]],
    busy: set[str],
    roots: tuple[Path, ...],
    original: msa_delete.DeleteManager,
    reviewer: ReviewManager,
) -> tuple[dict[str, Any] | None, list[str] | None]:
    """Assess one worktree, returning its candidate or its retention reasons."""
    if tree == source or not any(tree.is_relative_to(root) for root in roots):
        return None, None
    if tree not in trees or tree not in aliases:
        return None, ["worktree unavailable"]

    protected = msa_delete.protected_overlap(tree, protections, protected_paths)
    if protected is not None:
        return None, [f"msa_delete: protected: {protected.source}"]

    tree_aliases = aliases[tree]
    if any(
        msa_delete._paths_overlap(left, right)  # pyright: ignore[reportPrivateUsage]
        for other in trees
        if other != source and other != tree
        for left in tree_aliases
        for right in aliases[other]
    ):
        return None, ["overlaps another registered worktree"]

    if not tree.is_dir():
        return None, ["worktree unavailable"]

    states = original._worktree_states(tree)  # pyright: ignore[reportPrivateUsage]
    state = next((item for item in states if item.path == tree), None)
    if state is None or state.state_error:
        raise RuntimeError("cannot determine worktree state")
    not_main = not git_ok(tree, "merge-base", "--is-ancestor", "HEAD", "origin/main")
    if not (state.dirty or state.unpushed or not_main):
        return None, None

    # A recent file is sufficient to retain the whole worktree. Check before
    # invoking the more expensive full recent-use assessment.
    if recent_file(tree):
        return None, ["file modified within 48 hours"]

    reviewer.current = states
    reasons: list[str] = []
    decision = reviewer.evaluate(str(tree))
    if not decision.allowed:
        reasons.append(f"msa_delete: {decision.reason}")
    if state.branch in busy:
        reasons.append("recent run guard")
    if is_open(tree):
        reasons.append("open files")
    untracked = names(git(tree, "ls-files", "--others", "--exclude-standard", "-z"))
    total = 0
    for name in untracked:
        target = tree / name
        info = target.lstat()
        if stat.S_ISREG(info.st_mode):
            total += info.st_size
            if info.st_size > 50 * 1024**2:
                reasons.append("untracked file over 50 MiB")
    if total > 200 * 1024**2:
        reasons.append("untracked files over 200 MiB")
    ignored = names(
        git(
            tree,
            "ls-files",
            "--others",
            "--ignored",
            "--exclude-standard",
            "-z",
        )
    )
    if reasons:
        return None, sorted(set(reasons))

    snap = snapshot(tree)
    size = du_size(tree)
    if size >= GIB:
        return None, ["worktree exceeds 1 GiB; not saved"]
    return (
        {"path": str(tree), "snapshot": snap, "size": size, "ignored_count": len(ignored)},
        None,
    )


def preview(runtime: msa_delete.Runtime) -> dict[str, Any]:
    source = runtime.main_checkout or runtime.repo
    original = msa_delete.DeleteManager(runtime)
    trees = worktrees(source)
    if not trees:
        raise RuntimeError("no worktrees")
    # This established check obtains protected paths, open PRs and errors.
    first = next((tree for tree in trees if tree != source), None)
    if first is None:
        raise RuntimeError("no secondary worktrees to inspect")
    protections = ProtectionDiscovery(runtime)._collect_protections(first)  # pyright: ignore[reportPrivateUsage]
    if protections.errors or protections.gh_error:
        raise RuntimeError(f"protection checks failed: {protections.errors} {protections.gh_error}")
    protected_paths = msa_delete.prepare_protected_paths(protections)
    reviewer = ReviewManager(runtime, protections)
    busy = busy_branches((runtime.main_checkout or runtime.repo) / ".task-data/_scratch")
    kept: dict[str, list[str]] = {}
    candidates: list[dict[str, Any]] = []
    secondary = [tree for tree in trees if tree != source]
    aliases = {tree: msa_delete._path_aliases(tree) for tree in secondary}  # pyright: ignore[reportPrivateUsage]
    roots = candidate_roots(runtime)
    for index, tree in enumerate(trees, start=1):
        if index == 1 or index % 5 == 0:
            print(f"preview progress {index}/{len(trees)}", file=sys.stderr, flush=True)
        try:
            candidate, reasons = assess_worktree(
                runtime,
                tree,
                source=source,
                trees=trees,
                aliases=aliases,
                protections=protections,
                protected_paths=protected_paths,
                busy=busy,
                roots=roots,
                original=original,
                reviewer=reviewer,
            )
            if reasons:
                kept[str(tree)] = reasons
            if candidate is not None:
                candidates.append(candidate)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            kept[str(tree)] = [f"check failed: {exc}"]
    return {
        "observed_at": dt.datetime.now(TAIPEI).isoformat(),
        "candidates": candidates,
        "kept": kept,
    }


class Budget:
    def __init__(self, limit: int = MAX_BATCH_BYTES):
        self.limit = limit
        self.total = 0

    def add(self, amount: int) -> None:
        if self.total + amount > self.limit:
            raise RuntimeError("1 GiB save limit reached; no further data written")
        self.total += amount


class BudgetWriter:
    def __init__(self, target: Path, budget: Budget):
        self.file = target.open("xb")
        self.budget = budget

    def write(self, data: bytes) -> int:
        self.budget.add(len(data))
        return self.file.write(data)

    def flush(self) -> None:
        self.file.flush()

    def tell(self) -> int:
        return self.file.tell()

    def close(self) -> None:
        self.file.close()


def stream_git(repo: Path, args: list[str], target: Path, budget: Budget) -> None:
    writer = BudgetWriter(target, budget)
    command = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(repo), *args]
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        assert process.stdout is not None
        while chunk := process.stdout.read(1024 * 1024):
            writer.write(chunk)
        if process.wait() != 0:
            raise RuntimeError(f"git {args[0]} failed")
    except BaseException:
        process.kill()
        process.wait()
        raise
    finally:
        if process.stdout is not None:
            process.stdout.close()
        writer.close()


def write_json(target: Path, value: object, budget: Budget) -> None:
    data = (json.dumps(value, ensure_ascii=True, sort_keys=True, indent=2) + "\n").encode()
    writer = BudgetWriter(target, budget)
    try:
        writer.write(data)
    finally:
        writer.close()


def prepare_one(item: dict[str, Any], directory: Path, budget: Budget) -> dict[str, Any]:
    tree = Path(item["path"])
    before = snapshot(tree)
    if before != item["snapshot"]:
        raise RuntimeError(f"changed since preview: {tree}")
    directory.mkdir()
    main_head = git(tree, "rev-parse", "origin/main").decode().strip()
    merge_base = git(tree, "merge-base", "HEAD", "origin/main").decode().strip()
    upstream_result = subprocess.run(
        [
            "git",
            "-C",
            str(tree),
            "rev-parse",
            "--abbrev-ref",
            "--symbolic-full-name",
            "@{upstream}",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    upstream = upstream_result.stdout.decode().strip() if upstream_result.returncode == 0 else None
    bundle = not git_ok(tree, "merge-base", "--is-ancestor", "HEAD", "origin/main")
    if bundle:
        stream_git(
            tree,
            ["bundle", "create", "-", "HEAD", "^origin/main"],
            directory / "commits.bundle",
            budget,
        )
        git(tree, "bundle", "verify", str(directory / "commits.bundle"))
    diff_args = ["diff", "--binary", "--no-ext-diff", "--no-textconv", "--no-renames"]
    stream_git(tree, [*diff_args, "HEAD"], directory / "tracked.patch", budget)
    stream_git(tree, [*diff_args, "--cached", "HEAD"], directory / "index.patch", budget)
    stream_git(tree, diff_args, directory / "unstaged.patch", budget)
    temporary_index = directory / "verify.index"
    env = os.environ.copy()
    env["GIT_INDEX_FILE"] = str(temporary_index)
    estimated_index_limit = 2 * len(git(tree, "ls-files", "--stage", "-z")) + 8192
    if budget.total + estimated_index_limit > budget.limit:
        raise RuntimeError("1 GiB save limit reached before index verification")
    git(tree, "read-tree", "HEAD", env=env)
    for filename in ("tracked.patch",):
        patch = directory / filename
        if patch.stat().st_size:
            git(tree, "apply", "--cached", "--check", "--binary", str(patch), env=env)
    # Independently verify that both index and worktree patches can be replayed in order.
    for filename in ("index.patch", "unstaged.patch"):
        patch = directory / filename
        if patch.stat().st_size:
            git(tree, "apply", "--cached", "--check", "--binary", str(patch), env=env)
            git(tree, "apply", "--cached", "--binary", str(patch), env=env)
        if filename == "index.patch":
            restored_index = hashlib.sha256(
                git(tree, "ls-files", "--stage", "-z", env=env)
            ).hexdigest()
            if restored_index != before["index_sha256"]:
                raise RuntimeError("index patch does not preserve the original index")
    budget.add(temporary_index.stat().st_size)
    writer = BudgetWriter(directory / "untracked.tar.gz", budget)
    try:
        with tarfile.open(fileobj=cast(Any, writer), mode="w|gz", dereference=False) as archive:
            for name in before["untracked"]:
                archive.add(tree / name, arcname=name, recursive=False)
    finally:
        writer.close()
    if snapshot(tree) != before:
        raise RuntimeError(f"changed during save: {tree}")
    artifacts = {entry.name: sha(entry) for entry in sorted(directory.iterdir()) if entry.is_file()}
    meta: dict[str, Any] = {
        "format": 1,
        "path": str(tree),
        "snapshot": before,
        "upstream": upstream,
        "merge_base": merge_base,
        "origin_main": main_head,
        "du_bytes": item["size"],
        "ignored_count": item["ignored_count"],
        "created_at": dt.datetime.now(TAIPEI).isoformat(),
        "artifacts": artifacts,
    }
    write_json(directory / "meta.json", meta, budget)
    return {
        "path": str(tree),
        "directory": str(directory),
        "meta_sha256": sha(directory / "meta.json"),
    }


def prepare(runtime: msa_delete.Runtime, root: Path) -> dict[str, Any]:
    assessment = preview(runtime)
    if root.is_symlink():
        raise RuntimeError("salvage root must not be a symlink")
    root.mkdir(parents=True, exist_ok=True)
    batch_id = (
        dt.datetime.now(TAIPEI).strftime("%H%M%S") + "-" + secrets.token_hex(4).replace("b", "g")
    )
    manifest_path = root / f"manifest-{batch_id}.json"
    prepared: list[dict[str, Any]] = []
    saved_bytes = 0
    reusable: dict[str, list[tuple[Path, dict[str, Any]]]] = {}
    for meta_path in sorted(root.glob("batch-*/tree-*/meta.json")):
        directory = meta_path.parent
        if directory.is_symlink() or directory.parent.is_symlink():
            continue
        try:
            meta = read_meta(directory)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            continue
        saved_path = meta.get("path")
        if isinstance(saved_path, str):
            reusable.setdefault(saved_path, []).append((directory, meta))
    for index, item in enumerate(assessment["candidates"], start=1):
        identifier = hashlib.sha256(os.fsencode(item["path"])).hexdigest()[:16].replace("b", "g")
        main_head = git(Path(item["path"]), "rev-parse", "origin/main").decode().strip()
        record: dict[str, Any] | None = None
        for directory, meta in reusable.get(item["path"], []):
            try:
                artifacts = meta.get("artifacts")
                if (
                    meta.get("path") != item["path"]
                    or meta.get("snapshot") != item["snapshot"]
                    or meta.get("du_bytes") != item["size"]
                    or meta.get("origin_main") != main_head
                    or not isinstance(artifacts, dict)
                    or not {"tracked.patch", "index.patch", "unstaged.patch", "untracked.tar.gz"}
                    <= artifacts.keys()
                ):
                    continue
                byte_count = (directory / "meta.json").stat().st_size + sum(
                    (directory / name).stat().st_size for name in cast(dict[str, str], artifacts)
                )
                record = {
                    "path": item["path"],
                    "directory": str(directory),
                    "meta_sha256": sha(directory / "meta.json"),
                    "saved_bytes": byte_count,
                }
                break
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                continue
        if record is not None:
            prepared.append(record)
            saved_bytes += record["saved_bytes"]
            continue
        batch_root = root / f"batch-{index:03d}-{batch_id}"
        batch_root.mkdir()
        budget = Budget()
        record = prepare_one(item, batch_root / f"tree-{identifier}", budget)
        record["saved_bytes"] = budget.total
        prepared.append(record)
        saved_bytes += budget.total
    manifest = {
        "format": 1,
        "manifest": str(manifest_path),
        "created_at": dt.datetime.now(TAIPEI).isoformat(),
        "candidates": prepared,
        "kept": assessment["kept"],
        "saved_bytes": saved_bytes,
    }
    write_json(manifest_path, manifest, Budget())
    return manifest


def read_meta(directory: Path) -> dict[str, Any]:
    if directory.is_symlink() or (directory / "meta.json").is_symlink():
        raise RuntimeError("salvage metadata must not be a symlink")
    meta: dict[str, Any] = json.loads((directory / "meta.json").read_text(encoding="utf-8"))
    if meta.get("format") != 1 or not isinstance(meta.get("artifacts"), dict):
        raise RuntimeError("invalid metadata")
    for name, expected in meta["artifacts"].items():
        if not isinstance(name, str) or Path(name).name != name or not isinstance(expected, str):
            raise RuntimeError("invalid artifact entry")
        artifact = directory / name
        if artifact.is_symlink() or sha(artifact) != expected:
            raise RuntimeError(f"artifact hash mismatch: {artifact}")
    return meta


@dataclasses.dataclass(frozen=True)
class BatchAssessment:
    executable: list[dict[str, Any]]
    skipped: list[dict[str, Any]]
    new_candidates: list[dict[str, Any]]
    executable_bytes: int
    skipped_bytes: int
    skipped_unknown_sizes: int
    new_candidate_bytes: int


def _safe_saved_directory(root: Path, row: dict[str, Any]) -> Path | None:
    value = row.get("directory")
    if not isinstance(value, str):
        return None
    directory = Path(value)
    try:
        resolved_root = root.resolve()
        resolved_directory = directory.resolve()
        if (
            directory.is_symlink()
            or not directory.is_dir()
            or resolved_directory == resolved_root
            or not resolved_directory.is_relative_to(resolved_root)
        ):
            return None
    except (OSError, RuntimeError):
        return None
    return directory


def _recorded_size(directory: Path | None) -> int | None:
    if directory is None:
        return None
    meta_path = directory / "meta.json"
    try:
        info = meta_path.lstat()
        if not stat.S_ISREG(info.st_mode):
            return None
        raw: object = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    size = cast(dict[str, Any], raw).get("du_bytes")
    return size if isinstance(size, int) and size >= 0 else None


def _json_roundtrip(value: Any) -> Any:
    return json.loads(json.dumps(value))


def assess_batch(runtime: msa_delete.Runtime, manifest_path: Path) -> BatchAssessment:
    """Read a salvage manifest and classify eligible, stale, and newly found rows."""
    if manifest_path.is_dir():
        manifest_path = manifest_path / "manifest.json"
    root = manifest_path.parent
    manifest_value: object = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest_value, dict):
        raise RuntimeError("invalid manifest")
    manifest = cast(dict[str, Any], manifest_value)
    candidate_value: Any = manifest.get("candidates")
    if manifest.get("format") != 1 or not isinstance(candidate_value, list):
        raise RuntimeError("invalid manifest")
    prepared: list[dict[str, Any]] = []
    for row_value in cast(list[object], candidate_value):
        if not isinstance(row_value, dict):
            raise RuntimeError("invalid manifest candidate")
        row = cast(dict[str, Any], row_value)
        if not isinstance(row.get("path"), str):
            raise RuntimeError("invalid manifest candidate")
        prepared.append(row)
    prepared_paths = [row["path"] for row in prepared]
    if len(prepared_paths) != len(set(prepared_paths)):
        raise RuntimeError("duplicate candidate path in manifest")

    assessed = preview(runtime)
    current: dict[str, dict[str, Any]] = {}
    current_rows = cast(list[dict[str, Any]], assessed["candidates"])
    for item in current_rows:
        path_value = item.get("path")
        if isinstance(path_value, str):
            current[path_value] = item
    executable: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    executable_bytes = 0
    skipped_bytes = 0
    skipped_unknown_sizes = 0

    def skip(row: dict[str, Any], reason: str, size: int | None) -> None:
        nonlocal skipped_bytes, skipped_unknown_sizes
        skipped.append({"path": row["path"], "reason": reason, "estimated_bytes": size})
        if size is None:
            skipped_unknown_sizes += 1
        else:
            skipped_bytes += size

    for row in prepared:
        path = row["path"]
        directory = _safe_saved_directory(root, row)
        item = current.get(path)
        if item is None:
            skip(row, "不再是候選", _recorded_size(directory))
            continue
        candidate_size = item.get("size")
        estimated_size = (
            candidate_size
            if isinstance(candidate_size, int) and candidate_size >= 0
            else _recorded_size(directory)
        )
        if directory is None:
            skip(row, "狀態已改變: 保存目錄不合法", estimated_size)
            continue
        meta_path = directory / "meta.json"
        try:
            meta_info = meta_path.lstat()
            if not stat.S_ISREG(meta_info.st_mode) or sha(meta_path) != row.get("meta_sha256"):
                skip(row, "狀態已改變: meta 雜湊不符", estimated_size)
                continue
            raw_meta: object = json.loads(meta_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            skip(row, "狀態已改變: meta 遺失", estimated_size)
            continue
        except (OSError, ValueError):
            skip(row, "狀態已改變: meta 無法讀取", estimated_size)
            continue

        if not isinstance(raw_meta, dict):
            skip(row, "狀態已改變: meta 格式不符", estimated_size)
            continue
        meta_value = cast(dict[str, Any], raw_meta)
        artifacts_value = meta_value.get("artifacts")
        required = {"tracked.patch", "index.patch", "unstaged.patch", "untracked.tar.gz"}
        if not isinstance(artifacts_value, dict):
            skip(row, "成品遺失: 必要 patch 不完整", estimated_size)
            continue
        artifacts = cast(dict[str, Any], artifacts_value)
        if not required <= set(artifacts):
            skip(row, "成品遺失: 必要 patch 不完整", estimated_size)
            continue
        missing_artifact = False
        for name in artifacts:
            if Path(name).name != name:
                skip(row, "狀態已改變: 成品路徑不合法", estimated_size)
                missing_artifact = False
                break
            artifact = directory / name
            try:
                artifact_info = artifact.lstat()
            except FileNotFoundError:
                missing_artifact = True
                break
            except OSError:
                skip(row, "狀態已改變: 成品無法讀取", estimated_size)
                missing_artifact = False
                break
            if not stat.S_ISREG(artifact_info.st_mode):
                skip(row, "狀態已改變: 成品類型不合法", estimated_size)
                missing_artifact = False
                break
        else:
            try:
                meta = read_meta(directory)
            except FileNotFoundError:
                skip(row, "成品遺失", estimated_size)
                continue
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                skip(row, "狀態已改變: 成品雜湊不符", estimated_size)
                continue
            if meta.get("path") != path or _json_roundtrip(meta.get("snapshot")) != _json_roundtrip(
                item.get("snapshot")
            ):
                skip(row, "狀態已改變: worktree snapshot 不符", estimated_size)
                continue
            if estimated_size is None:
                recorded_size = meta.get("du_bytes")
                if not isinstance(recorded_size, int) or recorded_size < 0:
                    skip(row, "狀態已改變: meta 大小不符", None)
                    continue
                estimated_size = recorded_size
            executable.append(row)
            executable_bytes += estimated_size
            continue
        if missing_artifact:
            skip(row, "成品遺失", estimated_size)

    prepared_set = set(prepared_paths)
    new_candidates: list[dict[str, Any]] = [
        item for path, item in current.items() if path not in prepared_set
    ]
    new_candidate_bytes = 0
    for item in new_candidates:
        size = item.get("size")
        if isinstance(size, int) and size >= 0:
            new_candidate_bytes += size
    return BatchAssessment(
        executable=executable,
        skipped=skipped,
        new_candidates=new_candidates,
        executable_bytes=executable_bytes,
        skipped_bytes=skipped_bytes,
        skipped_unknown_sizes=skipped_unknown_sizes,
        new_candidate_bytes=new_candidate_bytes,
    )


def verify_batch(
    runtime: msa_delete.Runtime, manifest_path: Path
) -> tuple[list[dict[str, Any]], int]:
    """Compatibility wrapper returning only the rows that remain executable."""
    assessment = assess_batch(runtime, manifest_path)
    return assessment.executable, assessment.executable_bytes


def print_batch_assessment(assessment: BatchAssessment, phase: str) -> None:
    print(
        f"{phase}: 可執行 {len(assessment.executable)} 個 / "
        f"{assessment.executable_bytes / GIB:.3f} GiB; "
        f"跳過 {len(assessment.skipped)} 個 / {assessment.skipped_bytes / GIB:.3f} GiB "
        f"({assessment.skipped_unknown_sizes} 個大小未知); "
        f"新候選 {len(assessment.new_candidates)} 個 / "
        f"{assessment.new_candidate_bytes / GIB:.3f} GiB (需重新 prepare)"
    )
    for row in assessment.skipped:
        size = row["estimated_bytes"]
        size_text = "大小未知" if size is None else f"{size / GIB:.3f} GiB"
        print(f"跳過: {row['path']}; {row['reason']}; {size_text}")
    for row in assessment.new_candidates:
        size = row.get("size")
        size_text = "大小未知" if not isinstance(size, int) else f"{size / GIB:.3f} GiB"
        print(f"需重新 prepare: {row['path']}; {size_text}")


def restore(repo: Path, directory: Path, destination: Path) -> None:
    meta = read_meta(directory)
    if destination.exists() or destination.is_symlink():
        raise RuntimeError("restore destination already exists")
    head = meta["snapshot"]["head"]
    bundle = directory / "commits.bundle"
    if "commits.bundle" in meta["artifacts"]:
        git(repo, "bundle", "verify", str(bundle))
        existing = subprocess.run(
            ["git", "-C", str(repo), "cat-file", "-e", f"{head}^{{commit}}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if existing.returncode != 0:
            git(repo, "bundle", "unbundle", str(bundle))
    git(repo, "worktree", "add", "--detach", str(destination), head)
    index_patch = directory / "index.patch"
    if index_patch.stat().st_size:
        git(destination, "apply", "--index", "--binary", str(index_patch))
    unstaged_patch = directory / "unstaged.patch"
    if unstaged_patch.stat().st_size:
        git(destination, "apply", "--binary", str(unstaged_patch))
    with tarfile.open(directory / "untracked.tar.gz", mode="r:gz") as archive:
        for member in archive.getmembers():
            relative = Path(member.name)
            if relative.is_absolute() or ".." in relative.parts or not relative.parts:
                raise RuntimeError("unsafe archive path")
            if not (member.isfile() or member.issym()):
                raise RuntimeError("unsupported archive entry")
            parent = destination
            for part in relative.parts[:-1]:
                parent = parent / part
                if parent.is_symlink():
                    raise RuntimeError("archive traverses a symlink")
            if os.path.lexists(destination / relative):
                raise RuntimeError("archive would overwrite an existing path")
        # Fully validate all paths and links before extracting.
        archive.extractall(destination, filter="data")
    for name, info in meta["snapshot"]["files"].items():
        if info["kind"] == "file":
            os.chmod(destination / name, info["mode"])
    after = snapshot(destination)
    if (
        after["head"] != head
        or after["files"] != meta["snapshot"]["files"]
        or after["index_sha256"] != meta["snapshot"]["index_sha256"]
    ):
        raise RuntimeError("restore verification failed")


def main_is_current(repo: Path) -> None:
    head = git(repo, "rev-parse", "HEAD").decode().strip()
    local = git(repo, "rev-parse", "refs/remotes/origin/main").decode().strip()
    remote = git(repo, "ls-remote", "--exit-code", "origin", "refs/heads/main").decode().split()
    if not remote or head != local or head != remote[0]:
        raise RuntimeError("main checkout is not current with remote origin/main")


def execute(runtime: msa_delete.Runtime, manifest_path: Path) -> int:
    LOG_ROOT.mkdir(parents=True, exist_ok=True)
    if LOG_ROOT.is_symlink() or not LOG_ROOT.is_dir():
        raise RuntimeError("log root must be a real directory")
    fd = os.open(
        LOG_ROOT / "execute.lock", os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600
    )
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("another execute is running", file=sys.stderr)
            return 3
        if not sys.stdin.isatty():
            raise RuntimeError("owner confirmation requires an interactive terminal")
        source = runtime.main_checkout or runtime.repo
        main_is_current(source)
        before = assess_batch(runtime, manifest_path)
        print_batch_assessment(before, "確認前核對")
        prepared = before.executable
        if not prepared:
            print("沒有可執行項目, 未移除")
            return 1
        save_size = sum(
            p.stat().st_size
            for row in prepared
            for p in Path(row["directory"]).iterdir()
            if p.is_file() and not p.is_symlink()
        )
        if manifest_path.is_file():
            save_size += manifest_path.stat().st_size
        deadline = dt.datetime.now(TAIPEI) + dt.timedelta(minutes=30)
        print(
            f"確認前可執行 {len(prepared)} 個, 預估回收 "
            f"{before.executable_bytes / GIB:.3f} GiB, "
            f"保存 {save_size / 1024**2:.2f} MiB"
        )
        print(f"期限 (台北): {deadline.isoformat(timespec='seconds')}; 輸入 y 才移除:", flush=True)
        answer = msa_delete._read_confirmation(sys.stdin)  # pyright: ignore[reportPrivateUsage]
        if answer is None or answer.strip() != "y" or dt.datetime.now(TAIPEI) > deadline:
            print("未確認, 未移除")
            return 1
        main_is_current(source)
        after = assess_batch(runtime, manifest_path)
        print_batch_assessment(after, "確認後核對")
        after_rows = [_json_roundtrip(row) for row in after.executable]
        verified = [_json_roundtrip(row) for row in prepared if _json_roundtrip(row) in after_rows]
        print(f"兩次核對皆可執行 {len(verified)} 個, 僅處理交集")
        if not verified:
            print("確認後沒有仍可執行的交集, 未移除")
            return 1
        # Recheck each source and artifact immediately before removal; fail closed.
        for row in verified:
            directory = Path(row["directory"])
            if sha(directory / "meta.json") != row["meta_sha256"]:
                raise RuntimeError("metadata changed")
            meta = read_meta(directory)
            tree = Path(row["path"])
            if snapshot(tree) != meta["snapshot"]:
                raise RuntimeError("worktree changed before removal")
            trees = worktrees(source)
            first = next((item for item in trees if item != source), None)
            if first is None:
                raise RuntimeError("worktree protection changed before removal")
            protections = ProtectionDiscovery(runtime)._collect_protections(first)  # pyright: ignore[reportPrivateUsage]
            if protections.errors or protections.gh_error:
                raise RuntimeError(
                    f"protection checks failed: {protections.errors} {protections.gh_error}"
                )
            protected_paths = msa_delete.prepare_protected_paths(protections)
            busy = busy_branches(source / ".task-data/_scratch")
            secondary = [item for item in trees if item != source]
            aliases = {
                item: msa_delete._path_aliases(item)  # pyright: ignore[reportPrivateUsage]
                for item in secondary
            }
            reviewer = ReviewManager(runtime, protections)
            try:
                candidate, _reasons = assess_worktree(
                    runtime,
                    tree,
                    source=source,
                    trees=trees,
                    aliases=aliases,
                    protections=protections,
                    protected_paths=protected_paths,
                    busy=busy,
                    roots=candidate_roots(runtime),
                    original=msa_delete.DeleteManager(runtime),
                    reviewer=reviewer,
                )
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                raise RuntimeError("worktree protection changed before removal") from exc
            if candidate is None:
                raise RuntimeError("worktree protection changed before removal")
            git(source, "worktree", "remove", "--force", str(tree))
            record = {
                "timestamp": dt.datetime.now(TAIPEI).isoformat(),
                "path": str(tree),
                "head": meta["snapshot"]["head"],
                "salvage": str(directory),
                "result": "removed",
            }
            log = LOG_ROOT / "salvage.jsonl"
            log_fd = os.open(
                log, os.O_CREAT | os.O_APPEND | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600
            )
            with os.fdopen(log_fd, "a", encoding="utf-8") as output:
                output.write(json.dumps(record, ensure_ascii=True) + "\n")
                output.flush()
                os.fsync(output.fileno())
        git(source, "worktree", "prune")
        return 0
    finally:
        os.close(fd)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command", choices=["preview", "prepare", "restore"], nargs="?", default="preview"
    )
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--salvage", type=Path)
    parser.add_argument("--to", type=Path)
    args = parser.parse_args(argv)
    runtime = msa_delete.default_runtime()
    try:
        if args.execute:
            if args.command != "preview" or args.salvage is None or args.to is not None:
                parser.error("--execute requires --salvage MANIFEST and no subcommand")
            manifest_path = args.salvage.resolve()
            if not manifest_path.is_relative_to(SALVAGE_ROOT.resolve()):
                raise RuntimeError("salvage manifest must be inside the salvage scratch root")
            return execute(runtime, manifest_path)
        if args.command == "restore":
            if args.salvage is None or args.to is None:
                parser.error("restore requires --salvage and --to")
            salvage_path = args.salvage.resolve()
            destination = args.to.resolve()
            if not salvage_path.is_relative_to(SALVAGE_ROOT.resolve()):
                raise RuntimeError("salvage directory must be inside the salvage scratch root")
            if not destination.is_relative_to(SCRATCH.resolve()):
                raise RuntimeError("restore destination must be inside the project scratch root")
            relative = destination.relative_to(SCRATCH.resolve())
            if any("b649" in part.lower() or part == "LotteryNew" for part in relative.parts):
                raise RuntimeError("restore destination contains a prohibited directory name")
            restore(runtime.main_checkout or runtime.repo, salvage_path, destination)
            print("restore verified")
        elif args.command == "prepare":
            if args.salvage is not None or args.to is not None:
                parser.error("prepare does not accept --salvage or --to")
            root = SALVAGE_ROOT / dt.datetime.now(TAIPEI).strftime("%Y%m%d")
            if SALVAGE_ROOT.is_symlink() or root.is_symlink():
                raise RuntimeError("salvage root must not contain symlinks")
            print(json.dumps(prepare(runtime, root), ensure_ascii=True, indent=2))
        else:
            if args.salvage is not None or args.to is not None:
                parser.error("preview does not accept --salvage or --to")
            print(json.dumps(preview(runtime), ensure_ascii=True, indent=2))
        return 0
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
