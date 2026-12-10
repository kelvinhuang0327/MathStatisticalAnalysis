"""Sample-driven tests for the project Claude Code and Codex PreToolUse guard."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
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
