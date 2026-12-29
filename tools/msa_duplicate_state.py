#!/usr/bin/env python3
"""Tell a blocked registration whether the task is finished, being worked on, or interrupted.

``msa_start`` exits 3 when a task is already registered. That alone does not say
whether anybody is still working on it. This read-only tool looks at the finish
record, the output folder, the worktree and the owner's chat log, follows any
continuation, and prints one state plus the command that continues unfinished work.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Literal, cast

if __package__:
    from . import msa_run_guard as guard
else:
    import msa_run_guard as guard  # type: ignore[no-redef]

State = Literal[
    "IN_PROGRESS",
    "JUST_STOPPED",
    "UNKNOWN",
    "OWN_TASK",
    "NEEDS_OWNER",
    "INTERRUPTED",
    "MERGED",
    "RELEASED",
    "COMPLETED",
]
# When a task was continued more than once, the most cautious answer wins.
STATE_ORDER: tuple[State, ...] = (
    "OWN_TASK",
    "IN_PROGRESS",
    "UNKNOWN",
    "JUST_STOPPED",
    "NEEDS_OWNER",
    "INTERRUPTED",
    "MERGED",
    "COMPLETED",
    "RELEASED",
)
CONTINUABLE = frozenset(("JUST_STOPPED", "NEEDS_OWNER", "INTERRUPTED", "MERGED"))
ACTIONS: dict[State, str] = {
    "COMPLETED": "已完成。回報既有結果後結束。不要重做。",
    "IN_PROGRESS": "有其他對話正在做。不要重做。不要改它的檔案。回報 TASK 與 EVIDENCE 後結束。",
    "JUST_STOPPED": "剛停下。等 RETRY_AFTER_MINUTES 分鐘後再執行一次本工具。不要直接結束。",
    "INTERRUPTED": "中斷了。沒有人在做。執行 COMMAND 登記接續。"
    "先讀 PROGRESS 與 git 狀態。保留既有 WIP。從停下的地方做完。",
    "NEEDS_OWNER": "停在需要 Owner 的步驟。先查 NEXT 的條件是否已成立。"
    "已成立就執行 COMMAND 接續。未成立就回報 NEXT 後結束。",
    "MERGED": "分支已合併進 main。沒有結案紀錄。逐項核對原驗收。全部通過就回報完成。"
    "有缺就執行 COMMAND 在新分支補完。",
    "OWN_TASK": "這是你自己的登記。不要重跑 msa_start。讀 PROGRESS 與 git 狀態後接著做。",
    "RELEASED": "登記已釋放。沒有人在做。換一個新代號重新登記。不加 --continue-of。",
    "UNKNOWN": "證據讀不到或互相矛盾。不能判定。保留輸出回報。不要接手。",
}
HANDOVER_MINUTES = 2
CHAT_TAIL_BYTES = (1024 * 1024, 8 * 1024 * 1024)
TURN_EVENT = re.compile(
    rb'"type"\s*:\s*"event_msg"\s*,\s*"payload"\s*:\s*\{\s*"type"\s*:\s*'
    rb'"(task_started|task_complete|turn_aborted)"'
)
LIVE_JOB_STATES = frozenset(("queued", "running", "waiting_resources"))
CONTINUATION_SUFFIX = re.compile(r"-c(\d+)$")


@dataclass(frozen=True, slots=True)
class ChatRoots:
    codex_sessions: Path
    claude_projects: Path
    antigravity_brain: Path | None = None


@dataclass(frozen=True, slots=True)
class Chat:
    status: Literal["working", "ended", "silent", "unknown"]
    idle_minutes: int | None = None

    def describe(self) -> str:
        if self.idle_minutes is None:
            return f"chat={self.status}"
        return f"chat={self.status} chat_idle_minutes={self.idle_minutes}"


@dataclass(frozen=True, slots=True)
class Verdict:
    state: State
    code: str
    path: Path
    evidence: tuple[str, ...]
    owner: dict[str, object] = field(default_factory=dict[str, object])
    next_step: str | None = None
    retry_minutes: int | None = None
    merged: bool = False
    chain: tuple[str, ...] = ()
    command: str | None = None
    jobs: tuple[str, ...] = ()


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _read_object(path: Path) -> dict[str, object] | None:
    try:
        loaded: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    return cast(dict[str, object], loaded) if isinstance(loaded, dict) else None


def resolve_code(value: str, roots: list[Path]) -> str:
    """Accept a task code or the path printed as DUPLICATE_RUN, SIMILAR or PARENT_ACTIVE."""
    raw = re.sub(r"^[A-Z_]+=", "", value.strip()).split(" idle_minutes=")[0]
    if "/" not in raw:
        return guard._single_component(raw, "code")  # pyright: ignore[reportPrivateUsage]
    path = Path(os.path.abspath(raw))
    if not any(root in path.parents for root in roots):
        raise ValueError(f"path is outside the recent run-guard folders: {path}")
    candidates = [path]
    if not (path / "owner.json").is_file():
        candidates = guard._component_claim_paths(  # pyright: ignore[reportPrivateUsage]
            path, roots
        )
    codes = {
        code
        for candidate in candidates
        if (code := guard._owner_code(candidate))  # pyright: ignore[reportPrivateUsage]
        is not None
    }
    if len(codes) != 1:
        raise ValueError(f"path does not name exactly one task: {path} codes={sorted(codes)}")
    return codes.pop()


def _codex_chat(log: Path, now: float) -> Chat:
    with log.open("rb") as stream:
        size = stream.seek(0, os.SEEK_END)
        event: bytes | None = None
        for limit in CHAT_TAIL_BYTES:
            stream.seek(max(0, size - limit))
            found = TURN_EVENT.findall(stream.read(limit))
            if found:
                event = cast(bytes, found[-1])
                break
            if limit >= size:
                break
    idle = max(0, int((now - log.stat().st_mtime) // 60))
    if event in (b"task_complete", b"turn_aborted"):
        return Chat("ended", idle)
    return Chat("working" if idle < guard.PARENT_IDLE_MINUTES else "silent", idle)


def chat_state(conversation_id: object, roots: ChatRoots, now: float) -> Chat:
    """Classify the owner's chat from its log. Message content is never read."""
    kind, _, identifier = (_text(conversation_id) or "").partition(":")
    if re.fullmatch(r"[A-Za-z0-9-]{8,128}", identifier) is None:
        return Chat("unknown")
    try:
        if kind == "codex":
            logs = list(roots.codex_sessions.glob(f"*/*/*/rollout-*-{identifier}*.jsonl"))
        elif kind == "claude":
            logs = list(roots.claude_projects.glob(f"*/{identifier}.jsonl"))
        elif kind == "antigravity" and roots.antigravity_brain is not None:
            log = (
                roots.antigravity_brain
                / identifier
                / ".system_generated"
                / "logs"
                / "transcript.jsonl"
            )
            logs = [log] if log.is_file() else []
        else:
            return Chat("unknown")
        if not logs:
            return Chat("unknown")
        newest = max(logs, key=lambda path: path.stat().st_mtime)
        if kind == "codex":
            return _codex_chat(newest, now)
        idle = max(0, int((now - newest.stat().st_mtime) // 60))
    except OSError:
        return Chat("unknown")
    return Chat("working" if idle < guard.PARENT_IDLE_MINUTES else "silent", idle)


def _antigravity_chats(
    code: str, root: Path | None, now: float
) -> tuple[tuple[str, Chat], ...] | None:
    """Find Antigravity sessions that actually ran this task's msa_start command.

    Transcript message, planning, and response text is intentionally never read.
    Only run_command tool arguments are inspected, after an mtime prefilter.
    ``None`` means the source was unavailable or could not be read reliably.
    """
    if root is None or not root.is_dir():
        return None
    cutoff = now - guard.PARENT_IDLE_MINUTES * 60
    matched: list[tuple[str, Chat]] = []
    try:
        for log in root.glob("*/.system_generated/logs/transcript.jsonl"):
            try:
                modified = log.stat().st_mtime
            except OSError:
                return None
            if modified < cutoff:
                continue
            identifier = log.parents[2].name
            if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", identifier) is None:
                continue
            found = False
            valid_record = False
            malformed = False
            with log.open("r", encoding="utf-8") as stream:
                for line in stream:
                    try:
                        record: object = json.loads(line)
                    except (ValueError, RecursionError):
                        malformed = True
                        continue
                    valid_record = True
                    if not isinstance(record, dict):
                        malformed = True
                        continue
                    record_object = cast(dict[str, object], record)
                    if not all(
                        isinstance(record_object.get(key), str)
                        for key in ("source", "type", "status")
                    ):
                        malformed = True
                        continue
                    if record_object.get("source") != "MODEL":
                        continue
                    calls = record_object.get("tool_calls")
                    if not isinstance(calls, list):
                        continue
                    for raw_call in cast(list[object], calls):
                        if not isinstance(raw_call, dict):
                            continue
                        call = cast(dict[str, object], raw_call)
                        if call.get("name") != "run_command":
                            continue
                        args = call.get("args")
                        command = (
                            cast(dict[str, object], args).get("CommandLine")
                            if isinstance(args, dict)
                            else None
                        )
                        if not isinstance(command, str):
                            continue
                        if re.search(
                            rf"(?<![A-Za-z0-9_-])msa_start\s+{re.escape(code)}(?=\s|$)",
                            command,
                        ):
                            found = True
                            break
                    if found:
                        break
            if malformed or not valid_record:
                return None
            if found:
                idle = max(0, int((now - modified) // 60))
                status: Literal["working", "silent"] = (
                    "working" if idle < guard.PARENT_IDLE_MINUTES else "silent"
                )
                matched.append((identifier, Chat(status, idle)))
    except (OSError, UnicodeError):
        return None
    return tuple(sorted(matched))


def _live_jobs(code: str, scratch_root: Path) -> tuple[str, ...]:
    found: list[str] = []
    for record_path in sorted((scratch_root / "heavy-jobs" / code).glob("*/job.json")):
        record = _read_object(record_path)
        if record is not None and record.get("state") in LIVE_JOB_STATES:
            found.append(f"{record_path.parent.name}:{record['state']}")
    return tuple(found)


def _branch_merged(owner: dict[str, object], path: Path) -> bool:
    """Look for this branch's pull request merge on main after the task was registered.

    The guard compares the remote branch tip, which is stale or gone once GitHub
    updated and merged the branch, so the merge subject is checked as well.
    """
    if guard.inferred_done_for_status(path, owner):
        return True
    branch = _text(owner.get("branch"))
    if branch is None:
        return False
    created = guard._owner_created_epoch(owner, path)  # pyright: ignore[reportPrivateUsage]
    result = subprocess.run(
        [
            "git",
            "log",
            "--first-parent",
            "--merges",
            f"--since=@{int(created)}",
            "--format=%s",
            "refs/remotes/origin/main",
        ],
        cwd=guard.REPOSITORY_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    subject = re.compile(rf"Merge pull request #\d+ from [^/\s]+/{re.escape(branch)}")
    return result.returncode == 0 and any(
        subject.fullmatch(line) for line in result.stdout.splitlines()
    )


def classify(
    code: str,
    roots: list[Path],
    chat_roots: ChatRoots,
    now: datetime,
    own_conversation: str | None,
) -> Verdict:
    """Classify one registration without following continuations."""
    paths = guard._identifier_paths(code, roots)  # pyright: ignore[reportPrivateUsage]
    if not paths:
        return Verdict("UNKNOWN", code, roots[0] / code, ("registration not found",))
    path = paths[0]
    owner = _read_object(path / "owner.json")
    if owner is None or owner.get("code") != code:
        return Verdict("UNKNOWN", code, path, ("owner.json is unreadable or names another task",))
    base = Verdict("UNKNOWN", code, path, (), owner, jobs=_live_jobs(code, roots[0].parent))
    if guard._entry_is_released(path, roots):  # pyright: ignore[reportPrivateUsage]
        return replace(base, state="RELEASED", evidence=("RELEASED marker",))

    try:
        merged = _branch_merged(owner, path)
    except (OSError, ValueError, OverflowError) as exc:
        return replace(base, evidence=(f"merge state cannot be read: {exc}",))
    base = replace(base, merged=merged)
    if guard._entry_is_explicitly_done(path, roots):  # pyright: ignore[reportPrivateUsage]
        done = _read_object(path / "DONE")
        if done is None:
            return replace(base, evidence=("DONE marker is unreadable",))
        outcome = _text(done.get("outcome"))
        evidence = (f"outcome={outcome} finished_at={done.get('finished_at')}",)
        base = replace(base, evidence=evidence, next_step=_text(done.get("next_step")))
        if outcome in (None, "COMPLETED"):
            return replace(base, state="COMPLETED")
        waits_for_owner = done.get("next_by") == "owner"
        return replace(base, state="NEEDS_OWNER" if waits_for_owner else "INTERRUPTED")
    if own_conversation is not None and owner.get("conversation_id") == own_conversation:
        return replace(base, state="OWN_TASK", evidence=("same conversation",))
    conversation_id = owner.get("conversation_id")
    normalized_conversation_id = _text(conversation_id)
    use_antigravity = normalized_conversation_id is None or normalized_conversation_id.startswith(
        "antigravity:"
    )
    chats = (
        _antigravity_chats(code, chat_roots.antigravity_brain, now.timestamp())
        if use_antigravity
        else None
    )
    if chats:
        chat = (
            Chat("working")
            if any(item.status == "working" for _, item in chats)
            else chats[0][1]
        )
        chat_detail = "antigravity=" + ",".join(
            f"{identifier}:{item.status}:"
            f"{item.idle_minutes if item.idle_minutes is not None else 'unknown'}"
            for identifier, item in chats
        )
    elif chats == () and use_antigravity:
        chat = Chat("unknown")
        chat_detail = "antigravity=unknown"
    else:
        chat = chat_state(conversation_id, chat_roots, now.timestamp())
        chat_detail = chat.describe()
    try:
        blocked = guard._parent_idle_block(  # pyright: ignore[reportPrivateUsage]
            path, roots[0], now
        )
        latest, _ = guard._parent_activity(  # pyright: ignore[reportPrivateUsage]
            path, roots[0], now.timestamp()
        )
    except (OSError, RuntimeError, ValueError, OverflowError) as exc:
        return replace(base, evidence=(f"activity cannot be read: {exc}", chat_detail))
    if blocked is not None and blocked.startswith("PARENT_UNKNOWN="):
        return replace(base, evidence=(blocked, chat_detail))
    idle = max(0, int((now.timestamp() - latest) // 60))
    base = replace(base, evidence=(f"files_idle_minutes={idle}", chat_detail))
    if chat.status == "working":
        return replace(base, state="IN_PROGRESS")
    waits: list[int] = []
    if blocked is not None:
        basis = guard._parent_stopped_basis(  # pyright: ignore[reportPrivateUsage]
            path, code, roots[0], now
        )
        if basis is not None:
            return replace(base, state="INTERRUPTED", evidence=(*base.evidence, basis))
        if chat.idle_minutes is None or idle + HANDOVER_MINUTES < chat.idle_minutes:
            # Files newer than the owner's last turn mean somebody else is writing them.
            return replace(base, state="IN_PROGRESS")
        printed = re.search(r"idle_minutes=(\d+)", blocked)
        waits.append(guard.PARENT_IDLE_MINUTES - (int(printed.group(1)) if printed else 0))
    if chat.idle_minutes is not None and chat.idle_minutes < guard.PARENT_IDLE_MINUTES:
        # A chat that only waits for a job or CI ends its turn and comes back.
        waits.append(guard.PARENT_IDLE_MINUTES - chat.idle_minutes)
    if waits:
        return replace(base, state="JUST_STOPPED", retry_minutes=max(1, *waits))
    return replace(base, state="MERGED" if merged else "INTERRUPTED")


def _continuation_codes(
    parent: str, listings: dict[Path, list[str]], roots: list[Path]
) -> list[str]:
    """Return unreleased tasks that continued ``parent``.

    The guard names those claims after the parent's digest, so only matching
    folders are opened instead of every registration of the last week.
    """
    digest = hashlib.sha256(parent.encode("utf-8")).hexdigest()
    codes: list[str] = []
    for root, names in listings.items():
        for name in names:
            if not name.startswith(f"continued-{digest}-"):
                continue
            for claim in guard._component_claim_paths(  # pyright: ignore[reportPrivateUsage]
                root / name, roots
            ):
                code = guard._owner_code(claim)  # pyright: ignore[reportPrivateUsage]
                if code is None:
                    raise RuntimeError(f"continuation record is unreadable: {claim}")
                if code not in codes:
                    codes.append(code)
    return codes


def _continue_command(verdict: Verdict, roots: list[Path], now: datetime) -> str | None:
    if verdict.state not in CONTINUABLE:
        return None
    stem = CONTINUATION_SUFFIX.sub("", verdict.code)
    number = 2
    while guard._identifier_paths(  # pyright: ignore[reportPrivateUsage]
        f"{stem}-c{number}", roots
    ):
        number += 1
    new_code = f"{stem}-c{number}"
    owner = verdict.owner
    words = ["msa_start", new_code, "--continue-of", verdict.code]
    pull_request = owner.get("pr")
    if verdict.merged:
        words += ["--branch", f"v2/{new_code}"]
    else:
        if isinstance(pull_request, int) and not isinstance(pull_request, bool):
            words += ["--pr", str(pull_request)]
        if (branch := _text(owner.get("branch"))) is not None:
            words += ["--branch", branch]
    goal = _text(owner.get("goal_raw")) or _text(owner.get("goal"))
    if goal is not None:
        words += ["--goal", goal]
    words += ["--output-root", os.fspath(roots[0].parent / f"{new_code}-{now:%Y%m%d}")]
    return shlex.join(words)


def judge(
    value: str,
    *,
    current_root: Path,
    chat_roots: ChatRoots,
    now: datetime,
    own_conversation: str | None = None,
) -> Verdict:
    """Follow continuations from ``value`` and return the state that decides what to do."""
    roots = guard._guard_roots(now, current_root)  # pyright: ignore[reportPrivateUsage]
    guard._validate_roots(roots)  # pyright: ignore[reportPrivateUsage]
    start = resolve_code(value, roots)
    listings = {root: os.listdir(root) for root in roots if root.is_dir()}
    leaves: list[tuple[str, ...]] = []
    pending: list[tuple[str, ...]] = [(start,)]
    while pending:
        chain = pending.pop()
        following = [
            code for code in _continuation_codes(chain[-1], listings, roots) if code not in chain
        ]
        if following:
            pending.extend((*chain, code) for code in following)
        else:
            leaves.append(chain)
    verdicts = [
        replace(classify(chain[-1], roots, chat_roots, now, own_conversation), chain=chain)
        for chain in leaves
    ]
    verdict = min(verdicts, key=lambda item: STATE_ORDER.index(item.state))
    return replace(verdict, command=_continue_command(verdict, roots, now))


def render(verdict: Verdict, scratch_root: Path) -> str:
    lines = [f"STATE={verdict.state}", f"DO={ACTIONS[verdict.state]}", f"TASK={verdict.code}"]
    if len(verdict.chain) > 1:
        lines.append(f"CONTINUED={' -> '.join(verdict.chain)}")
    lines.append(f"EVIDENCE={' '.join(verdict.evidence)}")
    if verdict.next_step is not None:
        lines.append(f"NEXT={' '.join(verdict.next_step.split())}")
    if verdict.retry_minutes is not None:
        lines.append(f"RETRY_AFTER_MINUTES={verdict.retry_minutes}")
    if verdict.owner:
        for label, key in (("OWNER", "conversation_id"), ("BRANCH", "branch")):
            if (value := _text(verdict.owner.get(key))) is not None:
                lines.append(f"{label}={value}")
        output = guard._output_path_for_owner(  # pyright: ignore[reportPrivateUsage]
            verdict.owner, scratch_root / "run-guard"
        )
        if output is not None:
            progress = output / "progress.md"
            lines.append(f"PROGRESS={progress if progress.is_file() else 'none'} OUTPUT={output}")
    if verdict.jobs:
        lines.append(f"JOBS={' '.join(verdict.jobs)} (用 msa_heavy_submit.py 接續。不要重送)")
    if verdict.command is not None:
        lines.append(f"COMMAND={verdict.command}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task", help="task code, or the path msa_start printed when it exited 3")
    args = parser.parse_args(argv)
    try:
        now = guard._taipei_now()  # pyright: ignore[reportPrivateUsage]
        current_root = guard._scratch_root(now)  # pyright: ignore[reportPrivateUsage]
        chat_roots = ChatRoots(
            Path(
                os.environ.get(guard.CODEX_SESSIONS_ROOT_ENV) or Path.home() / ".codex" / "sessions"
            ),
            Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects",
            Path(
                os.environ.get("ANTIGRAVITY_BRAIN_ROOT")
                or Path.home() / ".gemini" / "antigravity" / "brain"
            ),
        )
        verdict = judge(
            cast(str, args.task),
            current_root=current_root,
            chat_roots=chat_roots,
            now=now,
            own_conversation=guard._conversation_id(),  # pyright: ignore[reportPrivateUsage]
        )
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"ERROR={exc}", file=sys.stderr)
        return 2
    print(render(verdict, current_root.parent))
    return 2 if verdict.state == "UNKNOWN" else 0


if __name__ == "__main__":
    raise SystemExit(main())
