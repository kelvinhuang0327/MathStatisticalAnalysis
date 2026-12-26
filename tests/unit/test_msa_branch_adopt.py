from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
import tools.msa_branch_adopt as adopt
from tools.msa_branch_adopt import Repo

SCRIPT = str(Path(adopt.__file__).resolve())


def git(repo: Path, *args: str, check: bool = True) -> str:
    result = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=False)
    if check:
        assert result.returncode == 0, result.stderr + result.stdout
    return result.stdout.strip()


def commit(repo: Path, name: str, content: str, message: str | None = None) -> str:
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(content, encoding="utf-8")
    git(repo, "add", "-f", name)
    git(repo, "commit", "-qm", message or name)
    return git(repo, "rev-parse", "HEAD")


class World:
    """A bare origin, the task checkout `work`, and `other` acting as GitHub."""

    def __init__(self, root: Path) -> None:
        self.origin = root / "origin.git"
        self.work = root / "work"
        self.other = root / "other"
        git(root, "init", "-q", "--bare", "-b", "main", str(self.origin))
        git(root, "clone", "-q", str(self.origin), str(self.work))
        for name in (".gitattributes", "shared.txt"):
            content = "zz.txt filter=boom\n" if name == ".gitattributes" else "base\n"
            (self.work / name).write_text(content, encoding="utf-8")
        commit(self.work, "zz.txt", "base\n")
        git(self.work, "add", ".")
        git(self.work, "commit", "-qm", "base")
        git(self.work, "push", "-q", "origin", "HEAD:main")
        git(self.work, "checkout", "-qb", "task")
        commit(self.work, "task.txt", "task\n")
        git(self.work, "push", "-q", "origin", "task")
        git(root, "clone", "-q", str(self.origin), str(self.other))
        git(self.other, "checkout", "-q", "task")

    def advance_main(self, name: str = "main.txt", content: str = "main\n") -> str:
        git(self.other, "checkout", "-q", "main")
        oid = commit(self.other, name, content)
        git(self.other, "push", "-q", "origin", "main")
        git(self.other, "checkout", "-q", "task")
        git(self.work, "fetch", "-q", "origin")
        return oid

    def update_branch(self) -> str:
        """What GitHub's "Update branch" button does."""
        git(self.other, "merge", "-q", "--no-ff", "-m", "update branch", "origin/main")
        return self.push()

    def push(self) -> str:
        git(self.other, "push", "-qf", "origin", "task")
        return git(self.other, "rev-parse", "HEAD")

    def head(self) -> str:
        return git(self.work, "rev-parse", "HEAD")

    def state(self) -> tuple[str, str, str, dict[str, bytes]]:
        files = {
            str(p.relative_to(self.work)): p.read_bytes()
            for p in self.work.rglob("*")
            if p.is_file() and ".git" not in p.relative_to(self.work).parts
        }
        return (
            self.head(),
            git(self.work, "ls-files", "-s"),
            git(self.work, "status", "--porcelain", "--untracked-files=all"),
            files,
        )


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "global-gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "Test Author")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "author@example.invalid")
    built = World(tmp_path)
    monkeypatch.chdir(built.work)
    return built


def run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str]:
    capsys.readouterr()
    code = adopt.main(list(args))
    return code, capsys.readouterr().out


def next_command(out: str) -> str:
    last = out.strip().splitlines()[-1]
    assert last.startswith("NEXT: ")
    return last.removeprefix("NEXT: ")


def assert_adopted(world: World, local: str, remote: str) -> None:
    for oid in (local, remote):
        git(world.work, "merge-base", "--is-ancestor", oid, "HEAD")
    assert git(world.work, "status", "--porcelain", "--untracked-files=all") == ""
    assert not (Repo(world.work).marker_path).exists()


def test_preview_then_fast_forward(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    world.advance_main()
    remote = world.update_branch()
    before = world.state()
    code, out = run(capsys)
    assert code == adopt.READY
    assert world.state() == before
    applied = subprocess.run(
        next_command(out), shell=True, capture_output=True, text=True, check=False, cwd="/"
    )
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert world.head() == remote
    code, out = run(capsys)
    assert code == adopt.SYNCED
    pushed = subprocess.run(
        next_command(out), shell=True, capture_output=True, text=True, check=False, cwd="/"
    )
    assert pushed.returncode == 0, pushed.stderr


def test_two_consecutive_main_merges_with_local_commit(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.advance_main()
    world.update_branch()
    world.advance_main("main2.txt")
    remote = world.update_branch()
    local = commit(world.work, "local.txt", "local\n")
    code, out = run(capsys, "--apply")
    assert code == adopt.ADOPTED, out
    assert out.count("MAIN_MERGE") == 2
    assert_adopted(world, local, remote)
    with Repo(world.work).scratch_objects() as env:
        tree, conflicts = Repo(world.work).merge_tree(local, remote, env)
    assert not conflicts
    assert git(world.work, "rev-parse", "HEAD^{tree}") == tree


def _side(world: World, name: str, base: str = "main") -> str:
    git(world.other, "checkout", "-qb", name, base)
    oid = commit(world.other, f"{name}.txt", "side\n")
    git(world.other, "checkout", "-q", "task")
    return oid


def _ordinary(world: World) -> str:
    commit(world.other, "ordinary.txt", "x\n")
    return "ordinary.txt"


def _other_branch(world: World) -> str:
    git(world.other, "merge", "-q", "--no-ff", "-m", "m", _side(world, "side", "origin/main"))
    return "side.txt"


def _smuggled_change(world: World) -> str:
    world.advance_main()
    git(world.other, "fetch", "-q", "origin")
    git(world.other, "merge", "-q", "--no-ff", "--no-commit", "origin/main")
    (world.other / "extra.txt").write_text("extra\n", encoding="utf-8")
    git(world.other, "add", "extra.txt")
    git(world.other, "commit", "-qm", "merge")
    return "extra.txt"


def _spoofed_author(world: World) -> str:
    (world.other / "spoof.txt").write_text("x\n", encoding="utf-8")
    git(world.other, "add", "spoof.txt")
    git(
        world.other,
        "commit",
        "-qm",
        "Merge branch 'main' into task",
        "--author=GitHub <noreply@github.com>",
    )
    return "spoof.txt"


def _rewritten(world: World) -> str:
    git(world.other, "reset", "-q", "--hard", "HEAD~1")
    commit(world.other, "rewritten.txt", "x\n")
    return "rewritten.txt"


def _squash(world: World) -> str:
    world.advance_main()
    git(world.other, "fetch", "-q", "origin")
    git(world.other, "merge", "-q", "--squash", "origin/main")
    git(world.other, "commit", "-qm", "squashed main")
    return "main.txt"


def _second_parent_not_in_main(world: World) -> str:
    git(world.other, "checkout", "-q", "main")
    commit(world.other, "unpushed-main.txt", "x\n")
    git(world.other, "checkout", "-q", "task")
    git(world.other, "merge", "-q", "--no-ff", "-m", "merge main", "main")
    return "unpushed-main.txt"


def _resolved_conflict(world: World) -> str:
    world.advance_main("shared.txt", "main value\n")
    commit(world.other, "shared.txt", "task value\n")
    git(world.other, "push", "-q", "origin", "task")
    git(world.work, "pull", "-q", "--ff-only", "origin", "task")
    git(world.other, "fetch", "-q", "origin")
    git(world.other, "merge", "--no-ff", "origin/main", check=False)
    commit(world.other, "shared.txt", "resolved\n")
    return "shared.txt"


def _octopus(world: World) -> str:
    one = _side(world, "one", "origin/main")
    two = _side(world, "two", "origin/main")
    git(world.other, "merge", "-q", "--no-ff", "-m", "octopus", one, two)
    return "one.txt"


def _commit_between_merges(world: World) -> str:
    world.advance_main()
    git(world.other, "fetch", "-q", "origin")
    world.update_branch()
    commit(world.other, "between.txt", "x\n")
    world.advance_main("main2.txt")
    git(world.other, "fetch", "-q", "origin")
    world.update_branch()
    return "between.txt"


@pytest.mark.parametrize(
    "shape",
    [
        _ordinary,
        _other_branch,
        _smuggled_change,
        _spoofed_author,
        _rewritten,
        _squash,
        _second_parent_not_in_main,
        _resolved_conflict,
        _octopus,
        _commit_between_merges,
    ],
)
def test_other_commits_are_rejected_without_changes(
    world: World, capsys: pytest.CaptureFixture[str], shape: Callable[[World], str]
) -> None:
    named = shape(world)
    world.push()
    before = world.state()
    for args in ((), ("--apply",)):
        code, out = run(capsys, *args)
        assert code == adopt.OTHER_COMMITS, out
        assert "REJECTED" in out
        assert named in out
        assert world.state() == before


def test_commit_reached_only_through_second_parent_is_checked(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    side = _side(world, "hidden", "task")
    git(world.other, "merge", "-q", "--no-ff", "-m", "m", side)
    world.push()
    code, out = run(capsys)
    assert code == adopt.OTHER_COMMITS
    assert f"REJECTED {side}" in out


@pytest.mark.parametrize("dirt", ["modified", "untracked", "ignored"])
def test_dirty_tree_is_refused(
    world: World, capsys: pytest.CaptureFixture[str], dirt: str
) -> None:
    world.advance_main()
    world.update_branch()
    if dirt == "modified":
        (world.work / "task.txt").write_text("mine\n", encoding="utf-8")
    else:
        (world.work / "main.txt").write_text("mine\n", encoding="utf-8")
    if dirt == "ignored":
        (world.work / ".git" / "info" / "exclude").write_text("main.txt\n", encoding="utf-8")
    before = world.state()
    code, out = run(capsys, "--apply")
    assert code == adopt.DIRTY, out
    assert world.state() == before


def test_conflict_changes_nothing(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    world.advance_main("shared.txt", "main value\n")
    git(world.other, "fetch", "-q", "origin")
    world.update_branch()
    commit(world.work, "shared.txt", "local value\n")
    before = world.state()
    code, out = run(capsys, "--apply")
    assert code == adopt.CONFLICT, out
    assert "shared.txt" in out
    assert world.state() == before
    assert not (world.work / ".git" / "MERGE_HEAD").exists()


def test_missing_remote_branch(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    code, _ = run(capsys, "--remote", "nope")
    assert code == adopt.REMOTE_MISSING


def test_foreign_merge_head_is_left_alone(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.advance_main()
    world.update_branch()
    git(world.work, "merge", "--no-commit", "--no-ff", "origin/main")
    before = world.state()
    heads = (world.work / ".git" / "MERGE_HEAD").read_bytes()
    code, out = run(capsys, "--apply")
    assert code == adopt.FOREIGN_OPERATION, out
    # Even next to our own marker, a merge of another commit is not ours.
    marker = world.work / ".git" / adopt.MARKER_NAME
    record = {"head": world.head(), "remote": world.head(), "mode": "merge"}
    marker.write_text(json.dumps({**record, "pid": 0, "git_pid": 0}), encoding="ascii")
    code, out = run(capsys, "--apply")
    assert code == adopt.FOREIGN_OPERATION, out
    assert world.state() == before
    assert (world.work / ".git" / "MERGE_HEAD").read_bytes() == heads


def _arm(world: World, tmp: Path, *, hook: str = "", tool_too: bool = True) -> Path:
    """Make git be SIGKILLed once, mid-checkout or before commit, with or without the tool."""
    flag = tmp / "armed"
    flag.write_text("x", encoding="ascii")
    # $PPID of the filter shell and of the hook is git; its parent is the tool.
    victims = "$(ps -o ppid= -p $PPID) $PPID" if tool_too else "$PPID"
    quoted = shlex.quote(str(flag))
    boom = f"if [ -e {quoted} ]; then rm {quoted}; kill -9 {victims}; fi"
    if hook:
        path = world.work / ".git" / "hooks" / hook
        path.write_text(f"#!/bin/sh\n{boom}\n", encoding="utf-8")
        path.chmod(0o755)
    else:
        git(world.work, "config", "filter.boom.clean", "cat")
        git(world.work, "config", "filter.boom.smudge", f"{boom}; cat")
    return flag


def _killed_apply(world: World, expected: int = -9) -> None:
    result = subprocess.run(
        [sys.executable, "-B", SCRIPT, "--apply"],
        cwd=world.work,
        capture_output=True,
        env=os.environ.copy(),
        check=False,
    )
    assert result.returncode == expected, result.stdout


def _prepare(world: World, *, local_commit: bool) -> tuple[str, str]:
    """Remote changes several files; zz.txt is checked out last."""
    world.advance_main("a-new.txt")
    world.advance_main("shared.txt", "from main\n")
    world.advance_main("zz.txt", "from main\n")
    git(world.other, "fetch", "-q", "origin")
    remote = world.update_branch()
    local = commit(world.work, "local.txt", "local\n") if local_commit else world.head()
    return local, remote


@pytest.mark.parametrize(
    ("local_commit", "hook"),
    [(False, ""), (True, ""), (True, "pre-merge-commit"), (True, "commit-msg")],
    ids=["mid-fast-forward", "mid-merge-checkout", "mid-merge-index", "mid-merge-commit"],
)
def test_forced_termination_recovers_on_next_run(
    world: World,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    local_commit: bool,
    hook: str,
) -> None:
    local, remote = _prepare(world, local_commit=local_commit)
    flag = _arm(world, tmp_path, hook=hook)
    _killed_apply(world)
    assert not flag.exists()
    assert world.head() == local
    assert (world.work / "a-new.txt").exists()
    assert (world.work / ".git" / "MERGE_HEAD").exists() == (hook == "commit-msg")
    code, out = run(capsys)
    assert code == adopt.INTERRUPTED, out
    code, out = run(capsys, "--apply")
    assert code == adopt.ADOPTED, out
    assert "RECOVERED" in out
    assert_adopted(world, local, remote)


def test_killed_git_alone_is_reported_and_recovered(
    world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    local, remote = _prepare(world, local_commit=False)
    _arm(world, tmp_path, tool_too=False)
    _killed_apply(world, adopt.INTERRUPTED)
    code, out = run(capsys, "--apply")
    assert code == adopt.ADOPTED, out
    assert_adopted(world, local, remote)


def test_recovery_keeps_an_edit_made_after_the_interruption(
    world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _prepare(world, local_commit=False)
    _arm(world, tmp_path)
    _killed_apply(world)
    (world.work / "shared.txt").write_text("edited by hand\n", encoding="utf-8")
    code, out = run(capsys, "--apply")
    assert code == adopt.DIRTY, out
    assert (world.work / "shared.txt").read_text(encoding="utf-8") == "edited by hand\n"


def test_pinned_audit_is_preview_only(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    local = world.head()
    main = world.advance_main()
    git(world.other, "fetch", "-q", "origin")
    remote = world.update_branch()
    git(world.work, "fetch", "-q", "origin")
    code, out = run(
        capsys, "--remote-oid", remote, "--local-head", local, "--main-oid", main
    )
    assert code == adopt.READY, out
    with pytest.raises(SystemExit) as raised:
        adopt.main(["--remote-oid", remote, "--apply"])
    assert raised.value.code == adopt.USAGE


def test_exit_codes_are_distinct_and_documented(capsys: pytest.CaptureFixture[str]) -> None:
    codes = [
        adopt.SYNCED,
        adopt.READY,
        adopt.OTHER_COMMITS,
        adopt.DIRTY,
        adopt.CONFLICT,
        adopt.REMOTE_MISSING,
        adopt.ERROR,
        adopt.INTERRUPTED,
        adopt.FOREIGN_OPERATION,
        adopt.BUSY,
        adopt.USAGE,
    ]
    assert len(set(codes)) == len(codes)
    assert adopt.ADOPTED == adopt.SYNCED == 0
    with pytest.raises(SystemExit):
        adopt.main(["--help"])
    assert "exit codes:" in capsys.readouterr().out
