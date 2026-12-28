from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from tools import msa_duplicate_state as duplicate
from tools import msa_run_guard as guard

NOW = datetime(2026, 12, 28, 10, 45, tzinfo=ZoneInfo("Asia/Taipei"))
CHAT = "11111111-2222-3333-4444-555555555555"
REPOSITORY = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _no_machine_state(monkeypatch: pytest.MonkeyPatch) -> None:  # pyright: ignore[reportUnusedFunction]
    def never(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(guard, "_recent_wake_time", never)
    monkeypatch.setattr(guard, "_matching_worktree", never)


def _age(path: Path, minutes: float) -> None:
    stamp = (NOW - timedelta(minutes=minutes)).timestamp()
    os.utime(path, (stamp, stamp))


def _register(scratch: Path, code: str, *, minutes_ago: float = 120, **extra: object) -> Path:
    folder = scratch / f"run-guard-{NOW:%Y%m%d}" / code
    folder.mkdir(parents=True)
    owner: dict[str, object] = {
        "code": code,
        "created_at": (NOW - timedelta(minutes=minutes_ago)).isoformat(),
        "branch": f"v2/{code}-test-only",
        "goal": f"goal-{code}",
        "conversation_id": f"codex:{CHAT}",
        "output_root_path": str(scratch / f"{code}-out"),
        **extra,
    }
    (folder / "owner.json").write_text(json.dumps(owner), encoding="utf-8")
    return folder


def _continue(
    scratch: Path,
    parent: str,
    code: str,
    *,
    conversation_id: object = f"codex:{CHAT}",
) -> Path:
    folder = _register(
        scratch, code, continued_from=parent, conversation_id=conversation_id
    )
    name = guard._continuation_claim_components(  # pyright: ignore[reportPrivateUsage]
        parent, f"goal-{code}", None, None
    )[0]
    alias = folder.parent / name
    alias.mkdir()
    (alias / "owner.json").write_bytes((folder / "owner.json").read_bytes())
    return folder


def _progress(scratch: Path, code: str, minutes: float) -> None:
    path = scratch / f"{code}-out" / "progress.md"
    path.parent.mkdir(exist_ok=True)
    path.write_text("x\n", encoding="utf-8")
    _age(path, minutes)


def _codex_log(scratch: Path, minutes: float, *events: str) -> None:
    path = scratch / "codex" / "2026" / "12" / "28" / f"rollout-2026-12-28T10-00-00-{CHAT}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(
        "".join(
            json.dumps({"type": "event_msg", "payload": {"type": event}}) + "\n" for event in events
        ),
        encoding="utf-8",
    )
    _age(path, minutes)


def _antigravity_log(scratch: Path, identifier: str, minutes: float, command: str | None) -> Path:
    path = scratch / identifier / ".system_generated" / "logs" / "transcript.jsonl"
    path.parent.mkdir(parents=True)
    records: list[dict[str, object]] = [
        {
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": NOW.isoformat(),
            "content": "msa_start a1",
        }
    ]
    if command is not None:
        records.append(
            {
                "source": "MODEL",
                "type": "GENERIC",
                "status": "DONE",
                "created_at": NOW.isoformat(),
                "content": "private transcript sentinel",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": command}}],
            }
        )
    path.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
    _age(path, minutes)
    return path


def _judge(
    scratch: Path,
    value: str,
    own: str | None = None,
    antigravity: Path | None = None,
) -> duplicate.Verdict:
    return duplicate.judge(
        value,
        current_root=scratch / f"run-guard-{NOW:%Y%m%d}",
        chat_roots=duplicate.ChatRoots(scratch / "codex", scratch / "claude", antigravity),
        now=NOW,
        own_conversation=own,
    )


def _done(folder: Path, **record: object) -> None:
    (folder / "DONE").write_text(json.dumps(record), encoding="utf-8")


def test_completed_task_is_reported_and_never_continued(tmp_path: Path) -> None:
    _done(_register(tmp_path, "a1"), outcome="COMPLETED")

    verdict = _judge(tmp_path, "a1")

    assert (verdict.state, verdict.command) == ("COMPLETED", None)


@pytest.mark.parametrize("outcome", ["PARTIAL", "BLOCKED", "FAILED"])
def test_unfinished_closing_is_continued(tmp_path: Path, outcome: str) -> None:
    _done(_register(tmp_path, "a1"), outcome=outcome, next_step="run K2", next_by="agent")

    verdict = _judge(tmp_path, "a1")

    assert (verdict.state, verdict.next_step) == ("INTERRUPTED", "run K2")
    assert verdict.command is not None and "--continue-of a1" in verdict.command


def test_owner_step_is_named_before_continuing(tmp_path: Path) -> None:
    _done(_register(tmp_path, "a1"), outcome="BLOCKED", next_step="free space", next_by="owner")

    verdict = _judge(tmp_path, "a1")

    assert (verdict.state, verdict.next_step) == ("NEEDS_OWNER", "free space")


def test_open_chat_turn_wins_over_idle_files(tmp_path: Path) -> None:
    # Real case: CIS1's files were 46 minutes old while its chat was still working.
    _register(tmp_path, "a1")
    _progress(tmp_path, "a1", 46)
    _codex_log(tmp_path, 1, "task_started")

    verdict = _judge(tmp_path, "a1")

    assert (verdict.state, verdict.command) == ("IN_PROGRESS", None)


def test_ended_chat_waits_for_the_guard_then_continues(tmp_path: Path) -> None:
    # Real case: HRQ1's chat ended without finishing, and its copies all stopped.
    _register(tmp_path, "a1", minutes_ago=20)
    _codex_log(tmp_path, 18, "task_started", "task_complete")

    verdict = _judge(tmp_path, "a1")

    assert (verdict.state, verdict.retry_minutes) == ("JUST_STOPPED", 12)


def test_chat_between_turns_is_not_taken_over(tmp_path: Path) -> None:
    # Real case: CIS1 ended a turn to wait for its queued job; its files were an hour old.
    _register(tmp_path, "a1")
    _progress(tmp_path, "a1", 59)
    _codex_log(tmp_path, 0, "task_started", "task_complete")

    verdict = _judge(tmp_path, "a1")

    assert (verdict.state, verdict.retry_minutes) == ("JUST_STOPPED", 30)


def test_merged_branch_with_fresh_files_is_still_in_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Real case: BRM2's branch was merged while its acceptance was still writing files.
    def inferred(_path: Path, _owner: dict[str, object]) -> bool:
        return True

    monkeypatch.setattr(guard, "inferred_done_for_status", inferred)
    _register(tmp_path, "a1")
    _progress(tmp_path, "a1", 0)
    _codex_log(tmp_path, 19, "task_started", "task_complete")

    assert _judge(tmp_path, "a1").state == "IN_PROGRESS"


def test_files_newer_than_the_ended_chat_mean_somebody_else_is_working(tmp_path: Path) -> None:
    # Real case: PGC2's chat ended 761 minutes earlier while its files kept changing.
    _register(tmp_path, "a1", minutes_ago=900)
    _progress(tmp_path, "a1", 1)
    _codex_log(tmp_path, 761, "task_started", "task_complete")

    assert _judge(tmp_path, "a1").state == "IN_PROGRESS"


@pytest.mark.parametrize("events", [("task_started", "turn_aborted"), ("task_started",)])
def test_idle_task_is_interrupted(tmp_path: Path, events: tuple[str, ...]) -> None:
    _register(tmp_path, "a1")
    _progress(tmp_path, "a1", 31)
    _codex_log(tmp_path, 31, *events)

    assert _judge(tmp_path, "a1").state == "INTERRUPTED"


def test_recent_files_without_a_readable_chat_count_as_in_progress(tmp_path: Path) -> None:
    _register(tmp_path, "a1")
    _progress(tmp_path, "a1", 5)

    assert _judge(tmp_path, "a1").state == "IN_PROGRESS"


def test_claude_chat_is_read_from_its_own_folder(tmp_path: Path) -> None:
    _register(tmp_path, "a1", conversation_id=f"claude:{CHAT}")
    log = tmp_path / "claude" / "project" / f"{CHAT}.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text("{}\n", encoding="utf-8")
    _age(log, 3)

    assert _judge(tmp_path, "a1").state == "IN_PROGRESS"


@pytest.mark.parametrize("minutes,expected_active", [(0, True), (31, False)])
def test_antigravity_run_command_uses_the_30_minute_idle_limit(
    tmp_path: Path, minutes: float, expected_active: bool
) -> None:
    root = tmp_path / "antigravity"
    _antigravity_log(root, "ag-session-a", minutes, "msa_start a1 --goal test")

    chats = duplicate._antigravity_chats("a1", root, NOW.timestamp())  # pyright: ignore[reportPrivateUsage]

    assert chats is not None
    assert any(item.status == "working" for _, item in chats) is expected_active


def test_antigravity_ignores_task_mentions_and_never_renders_transcript_content(
    tmp_path: Path,
) -> None:
    root = tmp_path / "antigravity"
    path = _antigravity_log(root, "ag-session-a", 0, None)
    chats = duplicate._antigravity_chats("a1", root, NOW.timestamp())  # pyright: ignore[reportPrivateUsage]

    assert chats == ()
    output = duplicate.render(
        duplicate.Verdict("UNKNOWN", "a1", path, ("antigravity=unknown",)), root
    )
    assert "private transcript sentinel" not in output


def test_antigravity_returns_every_matching_session_and_active_wins(tmp_path: Path) -> None:
    root = tmp_path / "antigravity"
    _antigravity_log(root, "ag-session-a", 10, "msa_start a1")
    _antigravity_log(root, "ag-session-b", 0, "msa_start a1 --goal another")

    chats = duplicate._antigravity_chats("a1", root, NOW.timestamp())  # pyright: ignore[reportPrivateUsage]

    assert chats is not None
    assert [identifier for identifier, _ in chats] == ["ag-session-a", "ag-session-b"]
    assert any(item.status == "working" for _, item in chats)


def test_malformed_or_missing_antigravity_source_is_unknown(tmp_path: Path) -> None:
    root = tmp_path / "antigravity"
    assert duplicate._antigravity_chats("a1", root, NOW.timestamp()) is None  # pyright: ignore[reportPrivateUsage]
    path = _antigravity_log(root, "ag-session-a", 0, "msa_start a1")
    path.write_text("{broken\n", encoding="utf-8")
    assert duplicate._antigravity_chats("a1", root, NOW.timestamp()) is None  # pyright: ignore[reportPrivateUsage]


def test_own_registration_is_resumed_without_registering_again(tmp_path: Path) -> None:
    _register(tmp_path, "a1")

    verdict = _judge(tmp_path, "a1", own=f"codex:{CHAT}")

    assert (verdict.state, verdict.command) == ("OWN_TASK", None)


def test_active_continuation_protects_the_stopped_parent(tmp_path: Path) -> None:
    _done(_register(tmp_path, "a1"), outcome="PARTIAL")
    _continue(tmp_path, "a1", "a1-c2")
    _codex_log(tmp_path, 1, "task_started")

    verdict = _judge(tmp_path, "a1")

    assert (verdict.state, verdict.chain) == ("IN_PROGRESS", ("a1", "a1-c2"))


def test_awake_parent_sees_active_antigravity_continuation(tmp_path: Path) -> None:
    _done(_register(tmp_path, "a1"), outcome="PARTIAL")
    _continue(tmp_path, "a1", "a1-c2", conversation_id=None)
    root = tmp_path / "antigravity"
    _antigravity_log(root, "ag-session-child", 0, "msa_start a1-c2 --continue-of a1")

    verdict = _judge(tmp_path, "a1", antigravity=root)

    assert verdict.state == "IN_PROGRESS"
    assert verdict.chain == ("a1", "a1-c2")
    assert "ag-session-child:working:0" in verdict.evidence[1]


def test_stopped_continuation_is_continued_under_the_next_code(tmp_path: Path) -> None:
    _done(_register(tmp_path, "a1"), outcome="PARTIAL")
    _done(_continue(tmp_path, "a1", "a1-c2"), outcome="PARTIAL")

    verdict = _judge(tmp_path, "a1")

    assert verdict.command is not None
    assert verdict.command.startswith("msa_start a1-c3 --continue-of a1-c2 ")


def test_finished_continuation_finishes_the_parent(tmp_path: Path) -> None:
    _done(_register(tmp_path, "a1"), outcome="PARTIAL")
    _done(_continue(tmp_path, "a1", "a1-c2"), outcome="COMPLETED")

    assert _judge(tmp_path, "a1").state == "COMPLETED"


def test_released_task_needs_a_new_code(tmp_path: Path) -> None:
    (_register(tmp_path, "a1") / "RELEASED").write_text("{}", encoding="utf-8")

    verdict = _judge(tmp_path, "a1")

    assert (verdict.state, verdict.command) == ("RELEASED", None)


@pytest.mark.parametrize("working", [True, False])
def test_merged_branch_is_not_reused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, working: bool
) -> None:
    _register(tmp_path, "a1", pr=7)
    _codex_log(tmp_path, 1 if working else 90, "task_started")

    def not_inferred(_path: Path, _owner: dict[str, object]) -> bool:
        return False

    def merge_log(command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
        line = "Merge pull request #7 from someone/v2/a1-test-only\n"
        return subprocess.CompletedProcess(command, 0, line, "")

    monkeypatch.setattr(guard, "inferred_done_for_status", not_inferred)
    monkeypatch.setattr(duplicate.subprocess, "run", merge_log)

    verdict = _judge(tmp_path, "a1")

    if working:
        assert verdict.state == "IN_PROGRESS"
        return
    assert verdict.state == "MERGED"
    assert verdict.command is not None
    assert "--branch v2/a1-c2 " in verdict.command and "--pr" not in verdict.command


def test_unreadable_registration_is_unknown_and_exits_2(tmp_path: Path) -> None:
    folder = _register(tmp_path, "a1")
    (folder / "owner.json").write_text("{", encoding="utf-8")

    assert _judge(tmp_path, "a1").state == "UNKNOWN"


def test_live_heavy_job_is_listed_so_it_is_not_sent_twice(tmp_path: Path) -> None:
    _register(tmp_path, "a1")
    for name, state in (("k2", "queued"), ("k1", "succeeded")):
        job = tmp_path / "heavy-jobs" / "a1" / name / "job.json"
        job.parent.mkdir(parents=True)
        job.write_text(json.dumps({"state": state}), encoding="utf-8")

    verdict = _judge(tmp_path, "a1")

    assert verdict.jobs == ("k2:queued",)
    assert "JOBS=k2:queued" in duplicate.render(verdict, tmp_path)


def test_path_outside_the_guard_folders_is_refused(tmp_path: Path) -> None:
    _register(tmp_path, "a1")

    with pytest.raises(ValueError, match="outside"):
        _judge(tmp_path, str(tmp_path / "elsewhere"))


def test_blocked_registration_can_be_judged_and_continued(tmp_path: Path) -> None:
    """Run the real guard: blocked, judged by path, then continued by the printed command."""
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    environment = {
        "PATH": os.environ["PATH"],
        guard.ROOT_OVERRIDE_ENV: str(scratch / f"run-guard-{NOW:%Y%m%d}"),
        guard.CODEX_SESSIONS_ROOT_ENV: str(tmp_path / "codex"),
        "CLAUDE_CONFIG_DIR": str(tmp_path / "claude"),
    }

    def run(script: str, now: datetime, *words: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-B", str(REPOSITORY / "tools" / script), *words],
            env={**environment, guard.TEST_NOW_OVERRIDE_ENV: now.isoformat()},
            check=False,
            capture_output=True,
            text=True,
        )

    task = ("e2e1", "--goal", "end-to-end", "--branch", "v2/e2e1-test-only")
    output = ("--output-root", str(scratch / "e2e1-out"))
    later = NOW + timedelta(hours=2)
    assert run("msa_run_guard.py", NOW, *task, *output).returncode == 0

    blocked = run("msa_run_guard.py", later, "other", *task[1:], *output)
    printed = next(
        line for line in blocked.stdout.splitlines() if line.startswith("DUPLICATE_RUN=")
    )
    assert blocked.returncode == 3

    judged = run("msa_duplicate_state.py", later, printed)
    assert judged.returncode == 0, judged.stderr
    lines = dict(line.split("=", 1) for line in judged.stdout.splitlines())
    assert (lines["STATE"], lines["TASK"]) == ("INTERRUPTED", "e2e1")

    words = shlex.split(lines["COMMAND"])
    assert words[:4] == ["msa_start", "e2e1-c2", "--continue-of", "e2e1"]
    assert run("msa_run_guard.py", later, *words[1:]).returncode == 0
    again = run("msa_run_guard.py", later, *words[1:])
    assert again.returncode == 3
