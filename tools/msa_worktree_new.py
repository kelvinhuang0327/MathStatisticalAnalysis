"""Create a task worktree, sharing unchanged files with APFS clonefile."""

from __future__ import annotations

import argparse
import ctypes
import errno
import os
import shlex
import stat
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter

CANONICAL_REPO = Path("/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis")
DELETE_TOOL = CANONICAL_REPO / "tools/msa_delete.py"
PYTHON = CANONICAL_REPO / ".venv/bin/python"
GitArg = str | bytes
CloneFile = Callable[[Path, Path], None]


class WorktreeCreationError(RuntimeError):
    """Raised when a new worktree cannot be completed and verified."""


@dataclass(frozen=True)
class TreeEntry:
    path: bytes
    mode: str
    object_type: str
    object_id: str


@dataclass(frozen=True)
class CreationResult:
    path: Path
    base_commit: str
    branch: str | None
    cloned_files: int
    checked_out_files: int
    fallback: bool
    phase_timings: tuple[tuple[str, float], ...] = ()
    full_file_reads: int = 0


def _clean_git_environment() -> dict[str, str]:
    env = os.environ.copy()
    for variable in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        env.pop(variable, None)
    return env


def _run_git(
    cwd: Path,
    args: Sequence[GitArg],
    *,
    input_bytes: bytes | None = None,
    check: bool = True,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[bytes]:
    command: list[GitArg] = ["git", "-c", "core.fsmonitor=false", *args]
    try:
        result = subprocess.run(
            command,
            cwd=cwd,
            input=input_bytes,
            capture_output=True,
            check=False,
            env=_clean_git_environment(),
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WorktreeCreationError(f"Git command failed to start or timed out: {exc}") from exc
    if check and result.returncode != 0:
        detail = result.stderr.decode(errors="replace").strip()
        raise WorktreeCreationError(
            f"Git command exited {result.returncode}: {' '.join(os.fsdecode(a) for a in command)}"
            + (f"\n{detail}" if detail else "")
        )
    return result


def _single_component(name: str) -> str:
    if (
        not name
        or name in {".", ".."}
        or "/" in name
        or "\\" in name
        or "\0" in name
        or "B649" in name.upper()
    ):
        raise WorktreeCreationError("name must be one path component and must not contain B649")
    return name


def _parse_tree(raw: bytes) -> list[TreeEntry]:
    entries: list[TreeEntry] = []
    for record in raw.split(b"\0"):
        if not record:
            continue
        try:
            metadata, path = record.split(b"\t", 1)
            mode, object_type, object_id = metadata.decode("ascii").split(" ")
        except (UnicodeDecodeError, ValueError) as exc:
            raise WorktreeCreationError("Git returned a malformed tree entry") from exc
        if not path or path.startswith(b"/") or b"\0" in path:
            raise WorktreeCreationError("Git returned an unsafe tree path")
        if any(part in {b"", b".", b".."} for part in path.split(b"/")):
            raise WorktreeCreationError("Git returned a path that escapes the worktree")
        entries.append(TreeEntry(path, mode, object_type, object_id))
    return entries


def _git_mode_matches(path: Path, git_mode: str) -> bool:
    try:
        file_stat = path.lstat()
    except FileNotFoundError:
        return False
    if git_mode == "120000":
        return stat.S_ISLNK(file_stat.st_mode)
    if git_mode not in {"100644", "100755"} or not stat.S_ISREG(file_stat.st_mode):
        return False
    return bool(file_stat.st_mode & 0o111) == (git_mode == "100755")


def _clone_candidates(main_checkout: Path, entries: Sequence[TreeEntry]) -> list[TreeEntry]:
    """Pick regular files whose source mode matches the target Git mode."""
    candidates: list[TreeEntry] = []
    for entry in entries:
        if entry.object_type != "blob" or entry.mode not in {"100644", "100755"}:
            continue
        source = main_checkout / os.fsdecode(entry.path)
        try:
            source_stat = source.lstat()
        except FileNotFoundError:
            continue
        if (
            stat.S_ISREG(source_stat.st_mode)
            and _git_mode_matches(source, entry.mode)
        ):
            candidates.append(entry)
    return candidates


def _source_fingerprint(path: Path) -> tuple[int, int, int, int, int, int] | None:
    try:
        source_stat = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(source_stat.st_mode):
        return None
    return (
        source_stat.st_dev,
        source_stat.st_ino,
        source_stat.st_size,
        source_stat.st_mtime_ns,
        source_stat.st_ctime_ns,
        stat.S_IMODE(source_stat.st_mode),
    )


def _snapshot_sources(
    main_checkout: Path,
    entries: Sequence[TreeEntry],
) -> dict[bytes, tuple[int, int, int, int, int, int] | None]:
    """Remember candidate metadata so changes during clonefile are repaired from Git."""
    return {
        entry.path: _source_fingerprint(main_checkout / os.fsdecode(entry.path))
        for entry in entries
    }


def parse_nul_paths(output: bytes) -> list[bytes]:
    if output and not output.endswith(b"\0"):
        raise WorktreeCreationError("Git returned a malformed NUL-delimited path list")
    return [path for path in output.split(b"\0") if path]


def _register_cloned_paths(repo: Path, paths: Sequence[bytes]) -> None:
    if paths:
        _run_git(
            repo,
            ["update-index", "-z", "--stdin"],
            input_bytes=b"\0".join(paths) + b"\0",
        )


def _reset_index_entries(repo: Path, entries: Sequence[TreeEntry]) -> None:
    if not entries:
        return
    records = b"".join(
        entry.mode.encode("ascii")
        + b" "
        + entry.object_id.encode("ascii")
        + b"\t"
        + entry.path
        + b"\0"
        for entry in entries
    )
    _run_git(repo, ["update-index", "-z", "--index-info"], input_bytes=records)


def _verify_and_repair_clones(
    repo: Path,
    base_commit: str,
    tree: Sequence[TreeEntry],
    clone_paths: Sequence[bytes],
    changed_sources: set[bytes],
) -> list[bytes]:
    """Register cloned files once, compare the index with the target, and restore failures."""
    candidate_paths = set(clone_paths)
    repair_paths = set(changed_sources)
    registered_paths = sorted(candidate_paths - repair_paths)
    _register_cloned_paths(repo, registered_paths)

    diff_result = _run_git(
        repo,
        ["diff-index", "--cached", "--name-only", "-z", base_commit, "--"],
    )
    mismatched_paths = set(parse_nul_paths(diff_result.stdout))
    unexpected_paths = mismatched_paths - candidate_paths
    if unexpected_paths:
        raise WorktreeCreationError("staged clone paths did not match their source candidates")
    repair_paths.update(mismatched_paths)

    entries_by_path = {entry.path: entry for entry in tree}
    missing_entries = repair_paths - entries_by_path.keys()
    if missing_entries:
        raise WorktreeCreationError("clone verification returned a path outside the target tree")
    repair_entries = [entries_by_path[path] for path in sorted(repair_paths)]
    _reset_index_entries(repo, repair_entries)
    _checkout_paths(repo, [entry.path for entry in repair_entries])
    return sorted(repair_paths)


def _clonefile(source: Path, destination: Path) -> None:
    try:
        function = ctypes.CDLL(None, use_errno=True).clonefile
    except (AttributeError, OSError) as exc:
        raise OSError(errno.ENOTSUP, "clonefile is unavailable on this platform") from exc
    function.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
    function.restype = ctypes.c_int
    if function(os.fsencode(source), os.fsencode(destination), 0) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(destination))


def _checkout_paths(repo: Path, paths: Sequence[bytes]) -> None:
    if not paths:
        return
    _run_git(
        repo,
        ["checkout-index", "--force", "--index", "-z", "--stdin"],
        input_bytes=b"\0".join(paths) + b"\0",
    )


def _checkout_everything(repo: Path) -> None:
    _run_git(repo, ["checkout-index", "--all", "--force", "--index"])


def _print_residual(target: Path) -> None:
    quoted_path = shlex.quote(str(target))
    print(f"RESIDUAL_PATH={target}", file=sys.stderr)
    print(
        "msa_delete preview: "
        f"{shlex.quote(str(PYTHON))} -B {shlex.quote(str(DELETE_TOOL))} {quoted_path}",
        file=sys.stderr,
    )


def _remote_branch_exists(repo: Path, branch: str) -> bool:
    remotes = _run_git(repo, ["remote"]).stdout.decode().splitlines()
    if "origin" not in remotes:
        return False
    result = _run_git(
        repo,
        ["ls-remote", "--heads", "origin", f"refs/heads/{branch}"],
        check=False,
        timeout=15,
    )
    if result.returncode != 0:
        detail = result.stderr.decode(errors="replace").strip()
        raise WorktreeCreationError(
            "could not confirm whether the branch exists on origin"
            + (f": {detail}" if detail else "")
        )
    return bool(result.stdout.strip())


def create_worktree(
    *,
    repo: Path,
    main_checkout: Path,
    worktree_root: Path,
    name: str,
    base: str = "origin/main",
    branch: str | None = None,
    detach: bool = False,
    clone_file: CloneFile | None = None,
    timings: bool = False,
) -> CreationResult:
    """Create and content-verify one task worktree without changing the source checkout."""
    phase_timings: list[tuple[str, float]] = []
    safe_name = _single_component(name)
    if detach == (branch is not None):
        raise WorktreeCreationError("choose exactly one of --branch or --detach")
    repo = repo.resolve()
    main_checkout = main_checkout.resolve()
    worktree_root.mkdir(parents=True, exist_ok=True)
    root = worktree_root.resolve()
    target = root / safe_name
    if target.parent.resolve() != root:
        raise WorktreeCreationError("target must be a direct child of the task worktree root")
    if os.path.lexists(target):
        raise WorktreeCreationError(f"target already exists: {target}")

    phase_started = perf_counter()
    base_name = base.strip()
    if not base_name or base_name.startswith("-") or "\0" in base_name:
        raise WorktreeCreationError("base must name a Git commit or ref")
    base_commit = _run_git(repo, ["rev-parse", "--verify", f"{base_name}^{{commit}}"])
    base_commit_text = base_commit.stdout.decode().strip()
    if branch is not None:
        checked_branch = _run_git(repo, ["check-ref-format", "--branch", branch], check=False)
        if checked_branch.returncode != 0:
            raise WorktreeCreationError(f"invalid branch name: {branch}")
        local_ref = _run_git(
            repo, ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], check=False
        )
        if local_ref.returncode == 0 or _remote_branch_exists(repo, branch):
            raise WorktreeCreationError(f"branch already exists: {branch}")
        if local_ref.returncode not in {0, 1}:
            raise WorktreeCreationError(f"could not check local branch: {branch}")
    phase_timings.append(("branch_query", perf_counter() - phase_started))

    phase_started = perf_counter()
    add_args: list[GitArg] = ["worktree", "add", "--no-checkout"]
    if detach:
        add_args.append("--detach")
    else:
        assert branch is not None
        add_args.extend(["-b", branch])
    add_args.extend([str(target), base_commit_text])
    worktree_attempted = False
    try:
        worktree_attempted = True
        _run_git(repo, add_args)
        _run_git(target, ["read-tree", base_commit_text])
        tree = _parse_tree(
            _run_git(target, ["ls-tree", "-r", "-z", "--full-tree", base_commit_text]).stdout
        )
        phase_timings.append(("index", perf_counter() - phase_started))
        cloneable = _clone_candidates(main_checkout, tree)
        cloneable_paths = {entry.path for entry in cloneable}
        source_snapshots = _snapshot_sources(main_checkout, cloneable)
        clone_fn = clone_file or _clonefile
        fallback = False
        phase_started = perf_counter()
        try:
            for entry in cloneable:
                source = main_checkout / os.fsdecode(entry.path)
                destination = target / os.fsdecode(entry.path)
                destination.parent.mkdir(parents=True, exist_ok=True)
                clone_fn(source, destination)
                expected_mode = 0o755 if entry.mode == "100755" else 0o644
                destination.chmod(expected_mode)
        except OSError as exc:
            fallback = True
            print(
                f"WARN: clonefile failed ({exc}); falling back to a standard Git checkout.",
                file=sys.stderr,
            )
            _checkout_everything(target)
            cloneable_paths.clear()
            changed_sources: set[bytes] = set()
        else:
            changed_sources = {
                path
                for path, original in source_snapshots.items()
                if _source_fingerprint(main_checkout / os.fsdecode(path)) != original
            }
        phase_timings.append(("clone", perf_counter() - phase_started))

        phase_started = perf_counter()
        if not fallback:
            _checkout_paths(
                target,
                [
                    entry.path
                    for entry in tree
                    if entry.path not in cloneable_paths and entry.mode != "160000"
                ],
            )
        phase_timings.append(("supplement", perf_counter() - phase_started))

        gitlinks = [entry for entry in tree if entry.mode == "160000"]
        if gitlinks:
            _run_git(target, ["submodule", "update", "--init", "--recursive"])

        actual_head = _run_git(target, ["rev-parse", "HEAD"]).stdout.decode().strip()
        if actual_head != base_commit_text:
            raise WorktreeCreationError(
                f"HEAD mismatch: expected {base_commit_text}, got {actual_head}"
            )
        phase_started = perf_counter()
        full_file_reads = len(cloneable_paths - changed_sources)
        mismatches = _verify_and_repair_clones(
            target,
            base_commit_text,
            tree,
            sorted(cloneable_paths),
            changed_sources,
        )
        cloneable_paths.difference_update(mismatches)
        phase_timings.append(("verification", perf_counter() - phase_started))
        phase_started = perf_counter()
        status = _run_git(
            target,
            [
                "--no-optional-locks",
                "-c",
                "core.fsmonitor=false",
                "status",
                "--porcelain=v1",
                "--untracked-files=all",
            ],
        ).stdout
        phase_timings.append(("final_status", perf_counter() - phase_started))
        if status:
            raise WorktreeCreationError(
                "new worktree is not clean:\n" + status.decode(errors="replace")[:3000]
            )
        for entry in gitlinks:
            submodule_path = target / os.fsdecode(entry.path)
            actual_commit = _run_git(submodule_path, ["rev-parse", "HEAD"]).stdout.decode().strip()
            if actual_commit != entry.object_id:
                raise WorktreeCreationError(
                    f"submodule commit mismatch at {os.fsdecode(entry.path)}"
                )
        return CreationResult(
            target,
            base_commit_text,
            branch,
            len(cloneable_paths),
            len(tree) - len(cloneable_paths),
            fallback,
            tuple(phase_timings) if timings else (),
            full_file_reads,
        )
    except Exception as exc:
        if worktree_attempted and os.path.lexists(target):
            _print_residual(target)
        if isinstance(exc, WorktreeCreationError):
            raise
        raise WorktreeCreationError(str(exc)) from exc


def _main_checkout(repo: Path) -> Path:
    common_dir = Path(
        _run_git(repo, ["rev-parse", "--path-format=absolute", "--git-common-dir"])
        .stdout.decode()
        .strip()
    ).resolve()
    if common_dir.name != ".git":
        raise WorktreeCreationError(f"unexpected Git common directory: {common_dir}")
    main_checkout = common_dir.parent
    if main_checkout != CANONICAL_REPO:
        raise WorktreeCreationError(f"refusing an unexpected main checkout: {main_checkout}")
    return main_checkout


def _task_worktree_root(main_checkout: Path) -> Path:
    """Return the folder that holds every task worktree.

    Keep it derived. msa_delete protects each absolute path written in tools/, so
    a literal here would make every worktree in the folder undeletable.
    """
    return main_checkout.parent / ".task-worktrees"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Create one task worktree with APFS clonefile when source blobs match."
    )
    parser.add_argument("name", help="one name under the task worktree root")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--branch", help="new local branch name")
    mode.add_argument("--detach", action="store_true", help="create a detached worktree")
    parser.add_argument(
        "--base",
        default="origin/main",
        help="base ref or commit (default: origin/main)",
    )
    parser.add_argument("--timings", action="store_true", help="print per-phase creation timings")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    command_started = perf_counter()
    repo = Path(__file__).resolve().parents[1]
    try:
        main_checkout = _main_checkout(repo)
        result = create_worktree(
            repo=repo,
            main_checkout=main_checkout,
            worktree_root=_task_worktree_root(main_checkout),
            name=args.name,
            base=args.base,
            branch=args.branch,
            detach=args.detach,
            timings=args.timings,
        )
    except WorktreeCreationError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(
        f"CREATED={result.path} BASE={result.base_commit} "
        f"CLONED_FILES={result.cloned_files} CHECKED_OUT_FILES={result.checked_out_files} "
        f"FALLBACK={'yes' if result.fallback else 'no'}"
    )
    try:
        if __package__:
            from .msa_delete import measure_private_size
        else:
            sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
            from tools.msa_delete import measure_private_size

        private_bytes = measure_private_size(result.path).bytes
    except (ImportError, OSError, RuntimeError):
        private_bytes = None
    elapsed = perf_counter() - command_started
    private_text = "unknown" if private_bytes is None else str(private_bytes)
    print(
        f"WORKTREE_FILES shared={result.cloned_files} written={result.checked_out_files} "
        f"private_bytes={private_text} seconds={elapsed:.3f}"
    )
    if args.timings:
        for phase, phase_seconds in result.phase_timings:
            read_count = (
                f" FULL_FILE_READS={result.full_file_reads}" if phase == "verification" else ""
            )
            print(f"TIMING phase={phase} seconds={phase_seconds:.6f}{read_count}")
        print(f"TIMING phase=total seconds={elapsed:.6f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
