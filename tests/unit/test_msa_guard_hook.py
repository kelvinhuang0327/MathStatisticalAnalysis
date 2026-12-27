"""Sample-driven tests for the project Claude Code and Codex PreToolUse guard."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
HOOK_PATH = REPO_ROOT / ".claude" / "hooks" / "msa_guard.py"
SPEC = importlib.util.spec_from_file_location("msa_guard", HOOK_PATH)
assert SPEC is not None and SPEC.loader is not None
GUARD: Any = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(GUARD)

WORKTREE = "/Users/kelvin/VibeCoding-WorkSpace/.task-worktrees/example"
PROJECT = "/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis"
ROOTS = [PROJECT, WORKTREE]


def _sample(
    command: str,
    cwd: str = WORKTREE,
    tool_name: str = "Bash",
    current_branch: str | None = None,
) -> str:
    payload: dict[str, Any] = {
        "hook_event_name": "PreToolUse",
        "tool_name": tool_name,
        "tool_input": {"command": command},
        "cwd": cwd,
    }
    if current_branch is not None:
        payload["current_branch"] = current_branch
    return json.dumps(payload)


BLOCKED_SAMPLES: list[str] = [
    _sample("rm -rf data"),
    _sample("rm data/databases/lottolab.db"),
    _sample("rmdir .task-data"),
    _sample("mv .task-data/result.json /tmp/result.json"),
    _sample("trash " + PROJECT + "/data/backups"),
    _sample("rm -rf " + WORKTREE),
    _sample("mv " + WORKTREE + " /tmp/old-worktree"),
    _sample("git worktree remove " + WORKTREE),
    _sample("git -C " + WORKTREE + " worktree remove --force " + WORKTREE),
    _sample("git worktree prune --verbose"),
    _sample("git clean"),
    _sample("git clean -xfd"),
    _sample("git branch -D stale-branch"),
    _sample("git push origin main", current_branch="topic"),
    _sample("git push origin HEAD:refs/heads/main", current_branch="topic"),
    _sample("git push --force origin topic", current_branch="topic"),
    _sample("git push -f origin topic", current_branch="topic"),
    _sample("git push origin", current_branch="main"),
    _sample("gh pr merge 42"),
    _sample("gh pr merge --auto --squash 42"),
    _sample("python3 -c \"import sqlite3; sqlite3.connect('data/databases/lottolab.db')\""),
    _sample('ROOT="$PWD"; rm -rf "$ROOT/.task-data"'),
    _sample("sqlite3 data/databases/lottolab.db 'select 1'"),
    _sample("python3 /tmp/query_db.py " + PROJECT + "/data/databases/lottolab.db"),
    _sample("python3 /tmp/msa_fake.py data/databases/lottolab.db"),
    _sample("git status && rm -rf data"),
    _sample("find . -exec rm -rf .task-data \\;"),
]

ALLOWED_SAMPLES: list[str] = [
    _sample("git status"),
    _sample("git diff --stat"),
    _sample("git diff -- data/databases/lottolab.db"),
    _sample(
        'python3 -c "import sqlite3; '
        "sqlite3.connect('file:data/databases/lottolab.db?mode=ro', uri=True)\""
    ),
    _sample("sqlite3 'file:data/databases/lottolab.db?mode=ro' 'select 1'"),
    _sample("python3 tools/msa_merge.py --source data/databases/temporary.db"),
    _sample("python3 tools/msa_sync_draws.py --execute"),
    _sample("python3 tools/msa_sync_draws.py --target data/databases/lottolab.db"),
    _sample("git push origin codex/task-branch", current_branch="codex/task-branch"),
    _sample("git worktree list --porcelain"),
    _sample("rm -rf /tmp/msa-guard-test"),
    _sample("mv report.txt /tmp/report.txt"),
    _sample("trash /tmp/old-report.txt"),
    _sample(
        'python3 -c "import sqlite3; '
        "sqlite3.connect('file:data/databases/lottolab.db?cache=shared&mode=ro', uri=True)\""
    ),
    _sample("PYTHONPATH=src python3 tools/msa_promote.py --help"),
    _sample("echo 'rm -rf data'"),
    _sample("git status && git diff"),
    _sample("rm -rf output/cache", cwd=WORKTREE),
    _sample("python3 -c \"print('data/databases/lottolab.db')\""),
    _sample("git status --short --branch"),
    _sample("python3 unrelated.py", cwd=WORKTREE),
    _sample("git push origin HEAD:codex/task-branch", current_branch="codex/task-branch"),
]


@pytest.mark.parametrize("sample_json", BLOCKED_SAMPLES)
def test_blocked_json_samples_are_rejected(sample_json: str) -> None:
    payload: Any = json.loads(sample_json)
    command = payload["tool_input"]["command"]
    reason = GUARD.check_command(command, payload["cwd"], ROOTS, payload.get("current_branch"))
    assert reason is not None


@pytest.mark.parametrize("sample_json", ALLOWED_SAMPLES)
def test_allowed_json_samples_pass(sample_json: str) -> None:
    payload: Any = json.loads(sample_json)
    command = payload["tool_input"]["command"]
    reason = GUARD.check_command(command, payload["cwd"], ROOTS, payload.get("current_branch"))
    assert reason is None


def test_at_least_twenty_json_samples_cover_both_decisions() -> None:
    assert len(BLOCKED_SAMPLES) + len(ALLOWED_SAMPLES) >= 20
    assert all(isinstance(json.loads(sample), dict) for sample in BLOCKED_SAMPLES + ALLOWED_SAMPLES)


def test_non_bash_hook_payload_is_ignored() -> None:
    payload = {"tool_name": "Read", "tool_input": {"command": "rm -rf data"}}
    assert GUARD.evaluate_payload(payload) is None


def test_hook_reads_stdin_and_exits_two_with_official_command_guidance(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(_sample("rm -rf .task-data")))
    assert GUARD.main() == 2
    assert "tools/msa_delete.py" in capsys.readouterr().err


def test_hook_evaluation_errors_fail_closed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(_sample("git status")))

    def fail_evaluation(*args: Any, **kwargs: Any) -> str | None:
        raise RuntimeError("unexpected policy failure")

    monkeypatch.setattr(GUARD, "evaluate_payload", fail_evaluation)
    assert GUARD.main() == 2
    assert "hook evaluation failed" in capsys.readouterr().err


def test_hook_allows_git_status_and_diff_payloads(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(_sample("git status && git diff")))
    assert GUARD.main() == 0
    assert capsys.readouterr().err == ""


def test_block_reasons_name_the_official_data_cleanup_command() -> None:
    reason = GUARD.check_command("rm -rf .task-data", WORKTREE, ROOTS, "topic")
    assert reason is not None
    assert "tools/msa_delete.py" in reason
    assert "Owner" in reason


def test_database_block_recommends_read_only_uri() -> None:
    reason = GUARD.check_command(
        "sqlite3 data/databases/lottolab.db 'select 1'", WORKTREE, ROOTS, "topic"
    )
    assert reason is not None
    assert "mode=ro" in reason


def test_project_settings_register_a_fail_closed_bash_pretooluse_hook() -> None:
    settings_path = REPO_ROOT / ".claude" / "settings.json"
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    registrations = settings["hooks"]["PreToolUse"]
    bash_registration = next(item for item in registrations if item["matcher"] == "Bash")
    handler = bash_registration["hooks"][0]
    assert handler["type"] == "command"
    assert handler["onFailure"] == "block"
    assert "msa_guard.py" in handler["command"]


def test_codex_project_hooks_register_shared_bash_pretooluse_guard() -> None:
    hooks_path = REPO_ROOT / ".codex" / "hooks.json"
    hooks = json.loads(hooks_path.read_text(encoding="utf-8"))
    registrations = hooks["hooks"]["PreToolUse"]
    bash_registration = next(item for item in registrations if item["matcher"] == "Bash")
    handler = bash_registration["hooks"][0]
    assert handler["type"] == "command"
    assert handler["timeout"] == 10
    assert "git rev-parse --show-toplevel" in handler["command"]
    assert ".claude/hooks/msa_guard.py" in handler["command"]


RunFake = Callable[..., "subprocess.CompletedProcess[str]"]


@pytest.fixture
def fake_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """A main checkout plus one linked worktree, written as plain Git metadata files."""
    for name in ("CLAUDE_PROJECT_DIR", "GIT_DIR", "GIT_COMMON_DIR"):
        monkeypatch.delenv(name, raising=False)
    main = (tmp_path / "main").resolve()
    linked = (tmp_path / "linked").resolve()
    entry = main / ".git" / "worktrees" / "linked"
    entry.mkdir(parents=True)
    linked.mkdir()
    (main / ".git" / "HEAD").write_text("ref: refs/heads/topic\n", encoding="utf-8")
    (entry / "HEAD").write_text("ref: refs/heads/linked\n", encoding="utf-8")
    (entry / "commondir").write_text("../..\n", encoding="utf-8")
    (entry / "gitdir").write_text(f"{linked / '.git'}\n", encoding="utf-8")
    (linked / ".git").write_text(f"gitdir: {entry}\n", encoding="utf-8")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(main))
    return main, linked


def _time_out(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
    raise subprocess.TimeoutExpired(cmd="git", timeout=2)


def _git_answers(answers: dict[str, tuple[int, str]]) -> RunFake:
    """Fake `subprocess.run` keyed by Git subcommand; unlisted subcommands time out."""

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        subcommand = command[3]
        if subcommand not in answers:
            return _time_out()
        returncode, stdout = answers[subcommand]
        return subprocess.CompletedProcess(command, returncode, stdout, "")

    return run


def test_worktree_lookup_timeout_still_blocks_deleting_another_worktree(
    fake_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    main, linked = fake_repo
    monkeypatch.setattr(subprocess, "run", _time_out)
    assert GUARD.check_command(f"rm -rf {linked}", str(main)) is not None


@pytest.mark.parametrize(
    "command",
    ["git push", "git push origin", "git push origin HEAD", "git push -u origin HEAD"],
)
def test_branch_lookup_timeout_blocks_push_with_retry_message(
    command: str, fake_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    main, _ = fake_repo
    monkeypatch.setattr(subprocess, "run", _time_out)
    reason = GUARD.check_command(command, str(main))
    assert reason is not None
    assert "temporary" in reason
    assert "retry" in reason


def test_failed_branch_lookup_is_not_treated_as_detached_head(
    fake_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    main, _ = fake_repo
    monkeypatch.setattr(subprocess, "run", _git_answers({"branch": (128, "")}))
    reason = GUARD.check_command("git push", str(main))
    assert reason is not None
    assert "retry" in reason


def test_detached_head_is_a_known_answer_and_allows_bare_push(
    fake_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    main, _ = fake_repo
    monkeypatch.setattr(subprocess, "run", _git_answers({"branch": (0, "")}))
    assert GUARD.check_command("git push", str(main)) is None


def test_upstream_lookup_timeout_blocks_bare_push(
    fake_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    main, _ = fake_repo
    monkeypatch.setattr(subprocess, "run", _git_answers({"branch": (0, "topic\n")}))
    reason = GUARD.check_command("git push", str(main))
    assert reason is not None
    assert "retry" in reason


@pytest.mark.parametrize(
    ("upstream", "blocked"),
    [("", False), ("refs/remotes/origin/topic\n", False), ("refs/remotes/origin/main\n", True)],
)
def test_bare_push_is_decided_by_the_upstream_branch(
    upstream: str,
    blocked: bool,
    fake_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    main, _ = fake_repo
    monkeypatch.setattr(
        subprocess,
        "run",
        _git_answers({"branch": (0, "topic\n"), "for-each-ref": (0, upstream)}),
    )
    assert (GUARD.check_command("git push", str(main)) is not None) is blocked


@pytest.mark.parametrize(
    "command",
    [
        "ls -la",
        "cat AGENTS.md",
        "grep -rn pattern src | head -20",
        "sed -n 1,20p AGENTS.md",
        "ls | xargs grep -l pattern",
        "git status --short",
        "git push -u origin v2/task-branch",
        "git push --force origin topic",
        "git push origin main",
        "git worktree remove somewhere",
        "gh pr view 1",
        "sqlite3 data/databases/lottolab.db 'select 1'",
        "rm --help",
    ],
)
def test_commands_that_need_no_repository_facts_never_look_them_up(
    command: str, fake_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    main, _ = fake_repo
    calls: list[str] = []

    def record(*args: Any, **kwargs: Any) -> Any:
        calls.append(repr(args))
        raise AssertionError("unexpected repository lookup")

    monkeypatch.setattr(subprocess, "run", record)
    monkeypatch.setattr(GUARD, "_worktree_roots", record)
    GUARD.check_command(command, str(main))
    assert calls == []


def test_deletion_check_does_not_start_git(
    fake_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    main, _ = fake_repo
    calls: list[str] = []

    def record(*args: Any, **kwargs: Any) -> Any:
        calls.append(repr(args))
        raise AssertionError("unexpected git call")

    monkeypatch.setattr(subprocess, "run", record)
    assert GUARD.check_command("rm -rf scratch/cache", str(main)) is None
    assert calls == []


@pytest.mark.parametrize("recorded", [None, "", "not-a-worktree-path\n", "/a/.git\n/b/.git\n"])
def test_damaged_worktree_registration_blocks_deletion(
    recorded: str | None, fake_repo: tuple[Path, Path]
) -> None:
    main, _ = fake_repo
    gitdir = main / ".git" / "worktrees" / "linked" / "gitdir"
    if recorded is None:
        gitdir.unlink()
    else:
        gitdir.write_text(recorded, encoding="utf-8")
    reason = GUARD.check_command("rm -rf scratch/cache", str(main))
    assert reason is not None
    assert "retry" in reason


def test_damaged_registration_exits_two_through_the_hook_entry_point(
    fake_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    main, _ = fake_repo
    (main / ".git" / "worktrees" / "linked" / "gitdir").unlink()
    monkeypatch.setattr(sys, "stdin", io.StringIO(_sample("rm -rf scratch", cwd=str(main))))
    assert GUARD.main() == 2
    assert "retry" in capsys.readouterr().err


@pytest.mark.parametrize("raw", [b"{not json", b"\xff\xfe\x00", b"[" * 100_000])
def test_unreadable_hook_input_exits_two(raw: bytes) -> None:
    result = subprocess.run(
        [sys.executable, str(HOOK_PATH)], input=raw, capture_output=True, check=False, timeout=60
    )
    assert result.returncode == 2
    assert b"hook input was unreadable" in result.stderr


def test_cwd_outside_any_repository_still_protects_the_project_worktrees(
    fake_repo: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    main, linked = fake_repo
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(main))
    assert GUARD.check_command(f"rm -rf {linked}", str(outside)) is not None
    assert GUARD.check_command("rm -rf cache", str(outside)) is None


def test_cwd_outside_any_repository_stays_a_protected_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("CLAUDE_PROJECT_DIR", "GIT_DIR", "GIT_COMMON_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(subprocess, "run", _time_out)
    assert GUARD.check_command("rm -rf data", str(tmp_path)) is not None


def test_no_readable_repository_at_all_blocks_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path / "not-a-repository"))
    monkeypatch.delenv("GIT_DIR", raising=False)
    monkeypatch.delenv("GIT_COMMON_DIR", raising=False)
    reason = GUARD.check_command("rm -rf cache", str(tmp_path))
    assert reason is not None
    assert "retry" in reason


def test_registry_reading_matches_git_worktree_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in ("CLAUDE_PROJECT_DIR", "GIT_DIR", "GIT_COMMON_DIR"):
        monkeypatch.delenv(name, raising=False)
    main = tmp_path / "main"
    main.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(main), "-c", "user.name=t", "-c", "user.email=t@t", *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-m", "seed")
    git("worktree", "add", "-q", "-b", "one", str(tmp_path / "linked one"))
    git("worktree", "add", "-q", "--detach", str(tmp_path / "detached"))
    git("worktree", "add", "-q", "--detach", str(tmp_path / "gone"))
    (tmp_path / "gone" / ".git").unlink()
    (tmp_path / "gone").rmdir()
    expected = [
        Path(line[len("worktree ") :]).resolve()
        for line in git("worktree", "list", "--porcelain").splitlines()
        if line.startswith("worktree ")
    ]
    assert len(expected) == 4
    for cwd in (main, tmp_path / "linked one", tmp_path / "detached"):
        assert sorted(GUARD._worktree_roots(cwd.resolve())) == sorted(expected)


@pytest.fixture
def other_repo(tmp_path: Path) -> Path:
    """A Git repository that has nothing to do with the project."""
    other = (tmp_path / "other").resolve()
    (other / ".git").mkdir(parents=True)
    (other / ".git" / "HEAD").write_text("ref: refs/heads/topic\n", encoding="utf-8")
    return other


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf {main}",
        "rm -rf {main}/data",
        "rm -rf {main}/.task-data",
        "rm -rf {linked}",
        "mv {main} /tmp/moved-main",
        "mv {main}/data /tmp/moved-data",
        "mv {linked} /tmp/moved-worktree",
    ],
)
def test_cwd_in_another_repository_still_protects_project_worktrees(
    command: str,
    fake_repo: tuple[Path, Path],
    other_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    main, linked = fake_repo
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(main))
    rendered = command.format(main=main, linked=linked)
    assert GUARD.check_command(rendered, str(other_repo)) is not None


def test_cwd_in_another_repository_protects_the_checkout_that_holds_the_guard(
    fake_repo: tuple[Path, Path], other_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    main, _ = fake_repo
    for name in ("CLAUDE_PROJECT_DIR", "GIT_DIR", "GIT_COMMON_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(GUARD, "__file__", str(main / ".claude/hooks/msa_guard.py"))
    assert GUARD.check_command(f"rm -rf {main / 'data'}", str(other_repo)) is not None


def test_unreadable_project_repository_blocks_deletion_from_another_repository(
    tmp_path: Path, other_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("GIT_DIR", "GIT_COMMON_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path / "not-a-repository"))
    reason = GUARD.check_command("rm -rf cache", str(other_repo))
    assert reason is not None
    assert "retry" in reason


@pytest.mark.parametrize("inside", [0, 1])
def test_project_registry_is_read_once_from_inside_the_project(
    inside: int, fake_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    main, _ = fake_repo
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(main))
    read = GUARD._registered_worktrees
    calls: list[Path] = []

    def record(common_dir: Path) -> list[Path]:
        calls.append(common_dir)
        return read(common_dir)

    monkeypatch.setattr(GUARD, "_registered_worktrees", record)
    assert GUARD.check_command("rm -rf cache", str(fake_repo[inside])) is None
    assert len(calls) == 1
