#!/usr/bin/env python3
"""Safely adopt remote branch commits that only merge origin/main.

Preview is the default; --apply fast-forwards or creates one merge commit after
validation passes. This command never pushes and never changes pull request
settings. Every remote commit that is neither in local history nor in
origin/main must be a two-parent merge of origin/main whose tree equals the
recomputed clean merge. Messages, authors and signatures are not evidence.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Generator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Final, NoReturn, cast

SYNCED: Final = 0
ADOPTED: Final = 0
READY: Final = 2
OTHER_COMMITS: Final = 3
DIRTY: Final = 4
CONFLICT: Final = 5
REMOTE_MISSING: Final = 6
ERROR: Final = 7
INTERRUPTED: Final = 8
FOREIGN_OPERATION: Final = 9
BUSY: Final = 10
USAGE: Final = 64

EXIT_HELP: Final = f"""exit codes:
  {SYNCED:2d}  SYNCED (local already contains the remote) or ADOPTED (--apply succeeded)
  {READY:2d}  READY: preview passed, run again with --apply
  {OTHER_COMMITS:2d}  OTHER_COMMITS: a remote commit is not a clean merge of origin/main
  {DIRTY:2d}  DIRTY: working tree or index has changes (or a file would be overwritten)
  {CONFLICT:2d}  CONFLICT: local commits and the remote do not merge cleanly
  {REMOTE_MISSING:2d}  REMOTE_MISSING: the branch does not exist on origin
  {ERROR:2d}  ERROR: Git or file system failure
  {INTERRUPTED:2d}  INTERRUPTED: an earlier --apply was cut off; --apply restores it
  {FOREIGN_OPERATION:2d}  FOREIGN_OPERATION: a merge/rebase/pick not started by this tool
  {BUSY:2d}  BUSY: another --apply of this tool is still running
  {USAGE:2d}  usage error
"""

MARKER_NAME: Final = "msa-branch-adopt-in-progress"
_FOREIGN_STATES: Final = ("CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply")


class GitFailure(RuntimeError):
    pass


class Stop(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class CommitCheck:
    oid: str
    valid: bool
    paths: tuple[str, ...]
    reason: str


@dataclass(frozen=True)
class Marker:
    head: str
    remote: str
    mode: str
    pid: int
    git_pid: int


Entry = tuple[str, str]  # mode, blob oid


class Repo:
    def __init__(self, cwd: Path) -> None:
        self.cwd = cwd
        self.env = os.environ.copy()
        for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"):
            self.env.pop(key, None)
        self.env["GIT_OPTIONAL_LOCKS"] = "0"
        self.env["GIT_NO_REPLACE_OBJECTS"] = "1"
        self.git = "git"
        # The macOS /usr/bin/git shim doubles the start-up time of every call.
        direct = Path(self.text("--exec-path")) / "git"
        if direct.exists():
            self.git = str(direct)
        top, git_dir, common = self.text(
            "rev-parse",
            "--path-format=absolute",
            "--show-toplevel",
            "--git-dir",
            "--git-common-dir",
        ).splitlines()
        self.cwd, self.git_dir, self.common_dir = Path(top), Path(git_dir), Path(common)
        self.marker_path = self.git_dir / MARKER_NAME

    def command(self, *args: str) -> list[str]:
        return [self.git, "-c", "core.fsmonitor=false", "-c", "core.quotepath=false", *args]

    def raw(
        self, *args: str, env: dict[str, str] | None = None, stdin: bytes | None = None
    ) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            self.command(*args),
            cwd=self.cwd,
            env=env or self.env,
            input=stdin,
            capture_output=True,
            check=False,
        )

    def text(self, *args: str, env: dict[str, str] | None = None) -> str:
        p = self.raw(*args, env=env)
        if p.returncode:
            detail = os.fsdecode(p.stderr or p.stdout).strip()
            raise GitFailure(detail or f"git {' '.join(args)}: {p.returncode}")
        return os.fsdecode(p.stdout).strip()

    def names(self, *args: str, env: dict[str, str] | None = None) -> list[str]:
        p = self.raw(*args, env=env)
        if p.returncode:
            raise GitFailure(os.fsdecode(p.stderr).strip() or f"git {' '.join(args)} failed")
        return [os.fsdecode(item) for item in p.stdout.split(b"\0") if item]

    def succeeds(self, *args: str) -> bool:
        return self.raw(*args).returncode == 0

    def is_ancestor(self, older: str, newer: str) -> bool:
        if older == newer:
            return True
        p = self.raw("merge-base", "--is-ancestor", older, newer)
        if p.returncode not in (0, 1):
            raise GitFailure(os.fsdecode(p.stderr).strip() or "merge-base failed")
        return p.returncode == 0

    def resolve(self, ref: str) -> str:
        return self.text("rev-parse", "--verify", f"{ref}^{{commit}}")

    def parents(self, oid: str) -> list[str]:
        return self.text("rev-list", "--parents", "-n", "1", oid).split()[1:]

    def status_paths(self) -> list[str]:
        rows = self.names(
            "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all"
        )
        return [row[3:] for row in rows]

    @contextmanager
    def scratch_objects(self) -> Generator[dict[str, str]]:
        """Environment whose new Git objects go to a throwaway directory."""
        with tempfile.TemporaryDirectory(prefix="msa-branch-adopt-") as tmp:
            env = self.env.copy()
            env["GIT_OBJECT_DIRECTORY"] = tmp
            env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = str(self.common_dir / "objects")
            yield env

    def merge_tree(self, first: str, second: str, env: dict[str, str]) -> tuple[str, list[str]]:
        """Return (tree oid, conflicted paths) of the clean three-way merge."""
        p = self.raw(
            "merge-tree",
            "--write-tree",
            "--name-only",
            "--no-messages",
            "-z",
            first,
            second,
            env=env,
        )
        if p.returncode not in (0, 1):
            raise GitFailure(os.fsdecode(p.stderr).strip() or "merge-tree failed")
        items = [os.fsdecode(item) for item in p.stdout.split(b"\0") if item]
        return items[0], items[1:]

    def changed(self, old: str, new: str, env: dict[str, str]) -> list[str]:
        return self.names("diff-tree", "-r", "--no-renames", "--name-only", "-z", old, new, env=env)

    def validate_merge(self, oid: str, main: str, known: Sequence[str]) -> CommitCheck:
        """Check one remote-only commit; `known` are trusted tips of local history."""
        actual, _, parent_text = self.text("log", "-1", "--format=%T:%P", oid).partition(":")
        parents = parent_text.split()
        if len(parents) != 2:
            paths = self.names(
                "diff-tree", "--no-commit-id", "--root", "--name-only", "-r", "-z", oid
            )
            if len(parents) > 2:
                paths = self.names("diff", "--name-only", "-z", parents[0], oid)
            return CommitCheck(oid, False, tuple(paths), "not exactly two parents")
        first, second = parents
        reason = ""
        # Newest tip first: a chain of "Update branch" merges matches immediately.
        if not any(self.is_ancestor(first, tip) for tip in reversed(known)):
            reason = "first parent is not in local history"
        elif not self.is_ancestor(second, main):
            reason = "second parent is not in origin/main"
        if reason:
            brought = tuple(self.names("diff", "--name-only", "-z", first, oid))
            return CommitCheck(oid, False, brought, reason)
        with self.scratch_objects() as env:
            expected, conflicts = self.merge_tree(first, second, env)
            if conflicts:
                return CommitCheck(oid, False, tuple(conflicts), "parents have a merge conflict")
            if expected != actual:
                paths = tuple(self.changed(expected, actual, env))
                return CommitCheck(oid, False, paths, "tree differs from the clean merge")
        return CommitCheck(oid, True, (), "valid clean merge of main")

    def validate_remote(self, head: str, remote: str, main: str) -> list[CommitCheck]:
        """Validate every commit of `remote` found neither in `head` nor in `main`."""
        oids = self.text(
            "rev-list", "--topo-order", "--reverse", remote, f"^{head}", f"^{main}"
        ).split()
        known = [head]
        checks: list[CommitCheck] = []
        for oid in oids:
            check = self.validate_merge(oid, main, known)
            checks.append(check)
            if check.valid:
                known.append(oid)
        return checks

    def plan(self, head: str, remote: str) -> tuple[str, list[str], list[str]]:
        """Return (mode, conflicted paths, ignored files that would be overwritten)."""
        mode = "fast-forward" if self.is_ancestor(head, remote) else "merge"
        with self.scratch_objects() as env:
            if mode == "merge":
                tree, conflicts = self.merge_tree(head, remote, env)
                if conflicts:
                    return mode, conflicts, []
            else:
                tree = remote
            added = self.names(
                "diff-tree",
                "-r",
                "--no-renames",
                "--diff-filter=A",
                "--name-only",
                "-z",
                head,
                tree,
                env=env,
            )
        tracked = set(self.names("ls-files", "-z"))
        blocked: set[str] = set()
        for name in added:
            parts = Path(name).parts
            for depth in range(1, len(parts) + 1):
                prefix = "/".join(parts[:depth])
                path = self.cwd / prefix
                if not os.path.lexists(path):
                    break
                is_dir = path.is_dir() and not path.is_symlink()
                if prefix not in tracked and (not is_dir or depth == len(parts)):
                    # A directory holding only tracked files may turn into a file.
                    if not is_dir or self.names("ls-files", "-z", "-o", "--", prefix):
                        blocked.add(prefix)
                    break
        return mode, [], sorted(blocked)

    # -- marker and recovery -------------------------------------------------

    def write_marker(self, marker: Marker, *, create: bool) -> None:
        data = json.dumps(marker.__dict__)
        if create:
            try:
                with self.marker_path.open("x", encoding="ascii") as handle:
                    handle.write(data)
            except FileExistsError as exc:
                raise Stop(BUSY, "another --apply created the marker first") from exc
            return
        temp = self.marker_path.with_name(MARKER_NAME + ".tmp")
        temp.write_text(data, encoding="ascii")
        temp.replace(self.marker_path)

    def read_marker(self) -> Marker | None:
        try:
            text = self.marker_path.read_text(encoding="ascii")
        except FileNotFoundError:
            return None
        try:
            data = cast("dict[str, object]", json.loads(text))
            return Marker(
                str(data["head"]),
                str(data["remote"]),
                str(data["mode"]),
                int(str(data["pid"])),
                int(str(data["git_pid"])),
            )
        except (ValueError, KeyError, TypeError) as exc:
            raise Stop(
                FOREIGN_OPERATION, f"unreadable marker, left untouched: {self.marker_path}"
            ) from exc

    def merge_heads(self) -> list[str]:
        path = self.git_dir / "MERGE_HEAD"
        return path.read_text(encoding="ascii").split() if path.exists() else []

    def check_foreign(self, marker: Marker | None) -> None:
        heads = self.merge_heads()
        if heads and (marker is None or heads != [marker.remote]):
            raise Stop(
                FOREIGN_OPERATION,
                f"MERGE_HEAD {' '.join(heads)} was not started by this tool; nothing changed",
            )
        for name in _FOREIGN_STATES:
            if (self.git_dir / name).exists():
                raise Stop(FOREIGN_OPERATION, f"{name} exists; finish or abort it first")

    def clear_stale_locks(self, marker: Marker) -> None:
        """Remove lock files left by our own killed git process, and nothing else."""
        locks = [self.git_dir / f"{name}.lock" for name in ("index", "HEAD", "ORIG_HEAD")]
        ref = self.raw("symbolic-ref", "-q", "HEAD")
        if ref.returncode == 0:
            locks.append(self.common_dir / f"{os.fsdecode(ref.stdout).strip()}.lock")
        since = self.marker_path.stat().st_mtime - 60
        for lock in locks:
            if not lock.exists():
                continue
            holder = subprocess.run(
                ["lsof", "-t", "--", str(lock)], capture_output=True, check=False
            )
            if holder.stdout.strip() or lock.stat().st_mtime < since:
                raise Stop(BUSY, f"lock is held by someone else, left untouched: {lock}")
            lock.unlink()

    def entries(self, tree: str, paths: Sequence[str], env: dict[str, str]) -> dict[str, Entry]:
        wanted = set(paths)
        found: dict[str, Entry] = {}
        for row in self.names("ls-tree", "-r", "-z", "--full-tree", tree, env=env):
            meta, name = row.split("\t", 1)
            if name in wanted:
                mode, _, oid = meta.split()
                found[name] = (mode, oid)
        return found

    def index_entries(self, paths: Sequence[str]) -> dict[str, Entry]:
        wanted = set(paths)
        found: dict[str, Entry] = {}
        for row in self.names("ls-files", "-s", "-z"):
            meta, name = row.split("\t", 1)
            if name in wanted:
                mode, oid, stage = meta.split()
                found[name] = (mode, oid) if stage == "0" else ("unmerged", oid)
        return found

    def written_by_git(
        self, name: str, candidates: Sequence[Entry], env: dict[str, str]
    ) -> bool:
        """True when the file is absent or is a (possibly truncated) known version."""
        path = self.cwd / name
        if path.is_symlink():
            actual = os.fsencode(os.readlink(path))
        elif not os.path.lexists(path) or path.is_dir():
            return True
        else:
            actual = path.read_bytes()
        for mode, oid in candidates:
            args = ("blob", oid) if mode == "120000" else ("--filters", f"--path={name}", oid)
            p = self.raw("cat-file", *args, env=env)
            if p.returncode:
                raise GitFailure(os.fsdecode(p.stderr).strip() or f"cannot read blob {oid}")
            if p.stdout.startswith(actual):
                return True
        return False

    def restore_checkout(self, marker: Marker) -> None:
        """Undo a partly written checkout, only if every change is provably ours."""
        with self.scratch_objects() as env:
            if marker.mode == "merge":
                tree, conflicts = self.merge_tree(marker.head, marker.remote, env)
                if conflicts:
                    raise GitFailure("recorded merge no longer applies cleanly")
            else:
                tree = self.text("rev-parse", f"{marker.remote}^{{tree}}")
            paths = self.changed(marker.head, tree, env)
            old = self.entries(marker.head, paths, env)
            new = self.entries(tree, paths, env)
            index = self.index_entries(paths)
            unsafe = set(self.status_paths()) - set(paths)
            for name in paths:
                candidates = [e for e in (old.get(name), new.get(name)) if e is not None]
                staged = index.get(name)
                if (staged is not None and staged not in candidates) or not self.written_by_git(
                    name, candidates, env
                ):
                    unsafe.add(name)
            if unsafe:
                raise Stop(
                    DIRTY,
                    "changes made after the interruption, nothing restored: "
                    + ", ".join(sorted(unsafe)),
                )
        added = [name for name in paths if name not in old]
        for name in added:
            path = self.cwd / name
            if path.is_symlink() or path.is_file():
                path.unlink()
                for parent in path.parents:
                    if parent == self.cwd:
                        break
                    try:
                        parent.rmdir()
                    except OSError:
                        break
        for args, names in (
            (("update-index", "--force-remove", "-z", "--stdin"), added),
            (
                (
                    "--literal-pathspecs",
                    "checkout",
                    marker.head,
                    "--pathspec-from-file=-",
                    "--pathspec-file-nul",
                ),
                [name for name in paths if name in old],
            ),
        ):
            if not names:
                continue
            stdin = b"".join(os.fsencode(name) + b"\0" for name in names)
            p = self.raw(*args, stdin=stdin)
            if p.returncode:
                raise GitFailure(os.fsdecode(p.stderr).strip() or "restore failed")

    def recover(self, marker: Marker) -> None:
        for pid in (marker.pid, marker.git_pid):
            if pid and pid != os.getpid() and _alive(pid):
                raise Stop(BUSY, f"process {pid} of an earlier --apply is still running")
        self.clear_stale_locks(marker)
        head = self.resolve("HEAD")
        done = (head == marker.remote and marker.mode == "fast-forward") or (
            marker.mode == "merge" and self.parents(head) == [marker.head, marker.remote]
        )
        if done:
            if self.merge_heads():
                self.text("merge", "--quit")
        elif head != marker.head:
            raise Stop(
                FOREIGN_OPERATION,
                f"HEAD moved after the interruption ({head}); inspect {self.marker_path}",
            )
        elif self.merge_heads():
            self.text("merge", "--abort")
        else:
            self.restore_checkout(marker)
        self.marker_path.unlink()

    # -- apply ----------------------------------------------------------------

    def apply(self, head: str, remote: str, mode: str, branch: str) -> None:
        marker = Marker(head, remote, mode, os.getpid(), 0)
        self.write_marker(marker, create=True)
        if mode == "fast-forward":
            args = ["merge", "--ff-only", "--no-autostash", remote]
        else:
            message = f"Merge remote main update of {branch}"
            args = ["merge", "--no-ff", "--no-autostash", "--no-edit", "-m", message, remote]
        with tempfile.TemporaryFile() as log:
            process = subprocess.Popen(
                self.command(*args), cwd=self.cwd, env=self.env, stdout=log, stderr=log
            )
            self.write_marker(
                Marker(head, remote, mode, os.getpid(), process.pid), create=False
            )
            code = process.wait()
            log.seek(0)
            output = os.fsdecode(log.read()).strip()
        if code < 0:
            raise Stop(INTERRUPTED, f"git merge was killed by signal {-code}")
        if code:
            if self.merge_heads() == [remote]:
                self.text("merge", "--abort")
            if self.resolve("HEAD") != head or self.status_paths():
                raise Stop(INTERRUPTED, f"git merge failed part way: {output}")
            self.marker_path.unlink()
            raise Stop(ERROR, f"git merge failed, nothing changed: {output}")
        self.marker_path.unlink()


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _remote_oid(repo: Repo, branch: str) -> str | None:
    rows = repo.text("ls-remote", "origin", f"refs/heads/{branch}").splitlines()
    return rows[0].split()[0] if rows else None


def _fetch(repo: Repo, refspec: str) -> None:
    repo.text("fetch", "--no-tags", "--no-write-fetch-head", "origin", refspec)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(USAGE, f"{self.prog}: error: {message}\n")


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(
        description=__doc__,
        epilog=EXIT_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--remote", help="remote branch name; defaults to current branch")
    parser.add_argument("--apply", action="store_true", help="apply a validated update")
    audit = parser.add_argument_group("read-only audit of pinned commits (preview only)")
    audit.add_argument("--remote-oid", help="pinned remote commit instead of the remote branch")
    audit.add_argument("--local-head", help="pinned local commit instead of HEAD")
    audit.add_argument("--main-oid", help="pinned main commit instead of origin/main")
    return parser


def _run(repo: Repo, args: argparse.Namespace, branch: str) -> int:
    pinned = bool(args.remote_oid or args.local_head or args.main_oid)
    if not pinned:
        marker = repo.read_marker()
        repo.check_foreign(marker)
        if marker is not None:
            if not args.apply:
                print("INTERRUPTED: an earlier --apply did not finish")
                return INTERRUPTED
            repo.recover(marker)
            print(f"RECOVERED: interrupted update of {marker.head} is cleaned up")
    if args.local_head is None and (dirty := repo.status_paths()):
        print("DIRTY: working tree or index has changes: " + ", ".join(dirty[:20]))
        return DIRTY
    if args.remote_oid:
        if not repo.succeeds("cat-file", "-e", f"{args.remote_oid}^{{commit}}"):
            _fetch(repo, args.remote_oid)
        remote = repo.resolve(args.remote_oid)
    else:
        found = _remote_oid(repo, branch)
        if found is None:
            print(f"REMOTE_MISSING: origin/{branch}")
            return REMOTE_MISSING
        remote = found
        if not repo.succeeds("cat-file", "-e", f"{remote}^{{commit}}"):
            _fetch(repo, f"refs/heads/{branch}")
    head = repo.resolve(args.local_head or "HEAD")
    if repo.is_ancestor(remote, head):
        print(f"SYNCED: {head} already contains remote {remote}")
        return SYNCED
    if not pinned:
        _fetch(repo, "+refs/heads/main:refs/remotes/origin/main")
    main = repo.resolve(args.main_oid or "refs/remotes/origin/main")
    checks = repo.validate_remote(head, remote, main)
    for check in checks:
        print(f"{'MAIN_MERGE' if check.valid else 'REJECTED'} {check.oid}: {check.reason}")
        if not check.valid:
            print("  files: " + (", ".join(check.paths) or "(none)"))
    if not all(check.valid for check in checks):
        print("OTHER_COMMITS: nothing changed")
        return OTHER_COMMITS
    mode, conflicts, blocked = repo.plan(head, remote)
    if conflicts:
        print("CONFLICT: nothing changed; files: " + ", ".join(conflicts))
        return CONFLICT
    if blocked and args.local_head is None:
        print("DIRTY: ignored or untracked files would be overwritten: " + ", ".join(blocked))
        return DIRTY
    if not args.apply:
        print(f"READY: {len(checks)} validated main merge(s); mode={mode}; remote={remote}")
        return READY
    repo.apply(head, remote, mode, branch)
    print(f"ADOPTED: {remote} by {mode}; HEAD={repo.resolve('HEAD')}")
    return ADOPTED


def _next(repo: Repo, code: int, args: argparse.Namespace, branch: str) -> str:
    cd = f"cd {shlex.quote(str(repo.cwd))} && "
    script = shlex.join([sys.executable, "-B", str(Path(__file__).resolve()), "--remote", branch])
    if args.remote_oid or args.local_head or args.main_oid:
        return cd + script
    if code == SYNCED:
        return cd + shlex.join(["git", "push", "origin", f"HEAD:refs/heads/{branch}"])
    if code in (READY, INTERRUPTED):
        return cd + script + " --apply"
    if code in (DIRTY, CONFLICT, FOREIGN_OPERATION):
        return cd + "git -c core.fsmonitor=false status"
    return cd + script


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.apply and (args.remote_oid or args.local_head or args.main_oid):
        parser.error("--remote-oid, --local-head and --main-oid are preview only")
    try:
        repo = Repo(Path.cwd())
        branch: str = args.remote or repo.text("branch", "--show-current")
        if not branch:
            parser.error("detached HEAD requires --remote")
        if not repo.succeeds("check-ref-format", f"refs/heads/{branch}"):
            parser.error(f"invalid branch name: {branch}")
    except (GitFailure, OSError) as exc:
        print(f"ERROR: {exc}")
        print(f"NEXT: cd {shlex.quote(str(Path.cwd()))} && git status")
        return ERROR
    try:
        code = _run(repo, args, branch)
    except Stop as stop:
        print(f"{_label(stop.code)}: {stop}")
        code = stop.code
    except (GitFailure, OSError) as exc:
        print(f"ERROR: {exc}")
        code = INTERRUPTED if args.apply and repo.marker_path.exists() else ERROR
    with suppress(BrokenPipeError):
        print(f"NEXT: {_next(repo, code, args, branch)}")
    return code


def _label(code: int) -> str:
    return {
        DIRTY: "DIRTY",
        ERROR: "ERROR",
        INTERRUPTED: "INTERRUPTED",
        FOREIGN_OPERATION: "FOREIGN_OPERATION",
        BUSY: "BUSY",
    }[code]


if __name__ == "__main__":
    raise SystemExit(main())
