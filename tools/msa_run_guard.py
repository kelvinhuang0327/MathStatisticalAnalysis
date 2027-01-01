"""Claim task and target run guards in the shared scratch directory."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, tzinfo
from functools import lru_cache
from pathlib import Path
from typing import NoReturn, cast
from zoneinfo import ZoneInfo

TAIPEI = ZoneInfo("Asia/Taipei")
ROOT_OVERRIDE_ENV = "MSA_RUN_GUARD_ROOT"
TEST_NOW_OVERRIDE_ENV = "MSA_RUN_GUARD_NOW"
TEST_FREE_BYTES_OVERRIDE_ENV = "MSA_RUN_GUARD_FREE_BYTES"
CODEX_SESSIONS_ROOT_ENV = "CODEX_SESSIONS_ROOT"
CODEX_TAIL_STEPS = tuple(mib * 1024 * 1024 for mib in (1, 2, 4, 8))
RESUME_TRIGGERS = frozenset(("resume_interrupted_task", "app_update_resume"))
RESUME_GRACE_MINUTES = 30
RESUME_BLOCKED_EXIT = 4
IMPORT_WAIT_LIMIT = timedelta(hours=6)
OWNER_STOP_PATTERN = re.compile(
    r"(?<!沒有)(?<!沒)(?<!未)(?:owner|擁有者|使用者)(?:明確)?"
    r"(?:要求|指示|下令|叫)(?:我|本任務|本對話)?(?:先)?(?:停止|停下|中止|暫停|停)"
    r"|owner(?:has)?(?:asked|requested|told|instructed)(?:me|us)?(?:to)?(?:stop|halt|pause)",
    re.IGNORECASE,
)
# Steps only the Owner can take. Vague wording such as "needs Owner to look at the
# result" or agent work such as "push" and "merge latest main" must not match.
OWNER_ACTION_PATTERN = re.compile(
    r"輸入\s*y\b|--execute|在終端機|(?:合併|merge)\s*(?:PR\b|#\d)|接上電源|清空垃圾桶|重開機|"
    r"重新啟動\s*Mac|(?:換|切換)網路|登入|(?<!已)(?:授權|核准)|指定接手|決定是否|選擇|"
    r"提供.{0,20}(?:密碼|金鑰|憑證|帳號)|"
    r"(?:owner|請).{0,20}(?:釋出|騰出|清出).{0,20}(?:空間|GiB)|"
    r"\b(?:(?:log|sign)\s+in|authorize|decide\s+whether|choose|type\s+y)\b|"
    r"\bprovide\b.{0,30}(?:password|key|token|credential)|"
    r"\bowner\s+frees?\s+(?:at\s+least\s+)?[\d.]+\s*GiB",
    re.IGNORECASE,
)
LOOKBACK_DAYS = 7
SIMILARITY_THRESHOLD_NUMERATOR = 3
SIMILARITY_THRESHOLD_DENOMINATOR = 5
PARENT_IDLE_MINUTES = 30
OUTPUT_SCAN_MAX_FILES = 50_000
FINISH_OUTCOMES = ("COMPLETED", "PARTIAL", "BLOCKED", "FAILED")
TERMINAL_STATUSES = frozenset((*FINISH_OUTCOMES, "ABORTED"))
TERMINAL_RECORD_NAMES = ("verification.json", "result.json")
ATTEMPT_DETAIL_MAX_CHARS = 300
GIB_BYTES = 1024**3
OWNER_READ_ATTEMPTS = 5
OWNER_READ_RETRY_DELAY_SECONDS = 0.01
LARGE_FILE_BYTES = 100 * 1024**2
LARGE_FILE_SCAN_TIMEOUT_SECONDS = 10.0
LARGE_FILE_SCAN_MAX_ITEMS = 50_000
MERGE_PENDING_NAME = "MERGE_PENDING.json"
LOW_SPACE_BYTES = 3 * GIB_BYTES
BLOCK_REASONS = {
    "DUPLICATE_RUN",
    "IDENTIFIER_ACTIVE",
    "IDENTIFIER_RELEASED",
    "BRANCH",
    "PR",
    "GOAL_EXACT",
    "SIMILAR",
    "OUTPUT_ROOT",
    "CONTINUATION_CONFLICT",
    "CONTINUE_NOT_FOUND",
    "PARENT_ACTIVE",
}
# The shared launcher feeds the origin/main blob on stdin from the primary
# checkout's tools directory, even when no guard file exists there.
if __file__ == "<stdin>":
    _working_directory = Path.cwd()
    _repository_root = (
        _working_directory.parent if _working_directory.name == "tools" else _working_directory
    )
else:
    _repository_root = Path(__file__).resolve().parents[1]
REPOSITORY_ROOT = _repository_root


def _read_free_bytes() -> int | None:
    """Read available bytes for the guard's filesystem without scanning files."""
    if ROOT_OVERRIDE_ENV in os.environ:
        injected = os.environ.get(TEST_FREE_BYTES_OVERRIDE_ENV)
        if injected is not None:
            if injected == "UNKNOWN":
                return None
            try:
                return max(0, int(injected))
            except ValueError:
                return None
    try:
        return shutil.disk_usage(REPOSITORY_ROOT).free
    except OSError:
        return None


def _print_free_space(free_bytes: int | None, *, warn_low_space: bool = True) -> None:
    if free_bytes is None:
        print("FREE_GIB=UNKNOWN")
        return
    print(f"FREE_GIB={free_bytes / GIB_BYTES:.2f}")
    if warn_low_space and free_bytes < LOW_SPACE_BYTES:
        print("WARN=LOW_SPACE 測試與正式庫複本需要 3 GiB\uFF0C請先請 Owner 清空間")


def _print_free_space_delta(start_bytes: object, finish_bytes: int | None) -> None:
    if not isinstance(start_bytes, int) or finish_bytes is None:
        print("FREE_GIB_DELTA=UNKNOWN FREE_BYTES_DELTA=UNKNOWN (全機差值\uff0c不等於本任務用量)")
        return
    delta_bytes = finish_bytes - start_bytes
    print(
        f"FREE_GIB_DELTA={delta_bytes / GIB_BYTES:+.2f} "
        f"FREE_BYTES_DELTA={delta_bytes:+d} "
        "(全機差值\uff0c不等於本任務用量)"
    )


def _recent_wake_time(now: datetime) -> datetime | None:
    """Return the latest macOS wake time when it is valid and not in the future."""
    if sys.platform != "darwin":
        return None
    try:
        result = subprocess.run(
            ["/usr/sbin/sysctl", "-n", "kern.waketime"],
            check=True,
            capture_output=True,
            text=True,
            timeout=2,
        )
        match = re.search(r"\bsec\s*=\s*(\d+)\b", result.stdout)
        if match is None:
            return None
        seconds = int(match.group(1))
        if seconds == 0:
            return None
        wake_time = datetime.fromtimestamp(seconds, tz=now.tzinfo)
    except (OSError, subprocess.SubprocessError, OverflowError, ValueError):
        return None
    return wake_time if wake_time <= now else None


class _GuardArguments(argparse.Namespace):
    identifier: str | None
    pr: int | None
    branch: str | None
    goal: str | None
    distinct_from: list[str] | None
    continue_of: str | None
    output_root: str | None
    release: str | None
    reason: str | None
    finish: str | None
    result: str | None
    review_path: list[str] | None
    outcome: str | None
    finish_for_other: bool
    amend: bool
    next: str | None
    next_by: str | None
    keep: list[str] | None
    attempt_summary: bool
    days: int
    check_only: bool


class _GuardParser(argparse.ArgumentParser):
    """Remember argparse's message so the attempts log can keep it."""

    error_message = "argument parse failed"

    def error(self, message: str) -> NoReturn:
        self.error_message = message
        raise SystemExit(2)


def _positive_integer(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive integer") from exc
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def _single_component(value: str, label: str) -> str:
    if not value or value in {".", ".."} or "\0" in value:
        raise ValueError(f"{label} must be a non-empty path component")
    if os.sep in value or (os.altsep is not None and os.altsep in value):
        raise ValueError(f"{label} must not contain a path separator")
    return value


def _normalize_goal(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return re.sub(r"[^a-z0-9]+", "-", normalized).strip("-")


def _similarity_tokens(value: str) -> set[str]:
    # Keep the common compound "read-only" as one semantic token after
    # punctuation normalization so older branch names can match that target.
    normalized = _normalize_goal(value).replace("read-only", "readonly")
    tokens: set[str] = set()
    for token in normalized.split("-"):
        if not token or token.isdigit() or token == "msa":
            continue
        if re.fullmatch(r"[rv]\d+", token):
            continue
        if re.fullmatch(r"(?:19|20)\d{2}(?:0?[1-9]|1[0-2])(?:0?[1-9]|[12]\d|3[01])", token):
            continue
        tokens.add(token)
    return tokens


def _positive_goal_argument(value: str) -> str:
    normalized = _normalize_goal(value)
    if not normalized:
        raise argparse.ArgumentTypeError("target normalizes to an empty value")
    return value


def _next_step_argument(value: str) -> str:
    normalized = value.strip()
    if not normalized:
        raise argparse.ArgumentTypeError("next step must not be empty")
    if "\n" in value or "\r" in value:
        raise argparse.ArgumentTypeError("next step must be a single line")
    if len(normalized) > 200:
        raise argparse.ArgumentTypeError("next step must be at most 200 characters")
    return normalized


def _keep_argument(value: str) -> str:
    relative, separator, reason = value.partition("=")
    parts = relative.split("/")
    if (
        not separator
        or not relative
        or relative.startswith("/")
        or "\\" in relative
        or any(part in {"", ".", ".."} for part in parts)
    ):
        raise argparse.ArgumentTypeError("--keep must be <relative-path>=<reason>")
    if not reason.strip() or "\n" in reason or "\r" in reason:
        raise argparse.ArgumentTypeError("--keep reason must be a non-empty single line")
    return f"{relative}={reason.strip()}"


def _build_parser() -> _GuardParser:
    parser = _GuardParser(
        prog="msa_run_guard.py",
        description=(
            f"Claim a task code and shared target for the current day. Duplicate "
            f"codes, branches, and targets are checked across the last {LOOKBACK_DAYS} "
            "days. Targets are NFKC and case normalized."
        ),
        allow_abbrev=False,
    )
    parser.add_argument(
        "identifier",
        nargs="?",
        help="unique task code; omit this when using --release",
    )
    parser.add_argument("--pr", type=_positive_integer, help="pull request number")
    parser.add_argument("--branch", help="shared Git branch")
    parser.add_argument(
        "--goal",
        type=_positive_goal_argument,
        help="required shared target unless --pr or --continue-of is supplied",
    )
    parser.add_argument(
        "--distinct-from",
        action="append",
        type=_positive_goal_argument,
        metavar="EXISTING_TARGET",
        help="explicitly declare a similar existing target to be a different task",
    )
    parser.add_argument(
        "--continue-of",
        metavar="CODE",
        help="continue an active code from the last 7 days, claiming only the new identifier",
    )
    parser.add_argument(
        "--output-root",
        metavar="ABSOLUTE_PATH",
        help="claim one new task output directory under shared scratch",
    )
    parser.add_argument(
        "--release",
        metavar="CODE",
        help="release an active code from the last 7 days (use only before work starts)",
    )
    parser.add_argument(
        "--reason",
        help="reason recorded with --release or --finish",
    )
    parser.add_argument("--finish", metavar="CODE", help="record the outcome of an active task")
    parser.add_argument(
        "--finish-for-other",
        action="store_true",
        help="explicitly finish a task registered by another conversation; requires --reason",
    )
    parser.add_argument(
        "--amend",
        action="store_true",
        help="replace a legacy DONE marker when the registration has no conversation ID",
    )
    parser.add_argument(
        "--result",
        help=(
            "PR number (123 or '#123'), this repository's PR URL, or an existing path "
            "under .task-data/_scratch (with --finish)"
        ),
    )
    parser.add_argument(
        "--review-path",
        action="append",
        metavar="PATH",
        help=(
            "record one exact source filename or one absolute path under the main "
            ".task-data/_scratch tree for later review; this never authorizes deletion"
        ),
    )
    parser.add_argument(
        "--outcome",
        choices=FINISH_OUTCOMES,
        help="how the task ended (required for a scratch path; PR results default to COMPLETED)",
    )
    parser.add_argument(
        "--next",
        type=_next_step_argument,
        help="one-line next step (up to 200 characters; use with --finish)",
    )
    parser.add_argument(
        "--next-by",
        choices=("owner", "agent"),
        help="who should take the next step (default: agent; requires --next)",
    )
    parser.add_argument(
        "--keep",
        action="append",
        type=_keep_argument,
        metavar="RELATIVE_PATH=REASON",
        help="keep a large task output file and record why; repeat for multiple files",
    )
    parser.add_argument(
        "--attempt-summary",
        action="store_true",
        help="summarize recent run-guard attempts",
    )
    parser.add_argument("--days", type=_positive_integer, default=7, help="summary lookback days")
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="check conflicts without claiming any guard",
    )
    return parser


def _taipei_now() -> datetime:
    test_now = os.environ.get(TEST_NOW_OVERRIDE_ENV)
    if test_now is not None and ROOT_OVERRIDE_ENV in os.environ:
        try:
            parsed = datetime.fromisoformat(test_now)
        except ValueError as exc:
            raise ValueError(f"{TEST_NOW_OVERRIDE_ENV} must be an ISO-8601 datetime") from exc
        if parsed.tzinfo is None:
            raise ValueError(f"{TEST_NOW_OVERRIDE_ENV} must include a timezone")
        return parsed.astimezone(TAIPEI)
    return datetime.now(TAIPEI)


def _scratch_root(today: datetime) -> Path:
    override = os.environ.get(ROOT_OVERRIDE_ENV)
    if override is not None:
        if not override:
            raise ValueError(f"{ROOT_OVERRIDE_ENV} must not be empty")
        return Path(override).absolute()

    result = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=REPOSITORY_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or "git rev-parse failed"
        raise RuntimeError(detail)
    common_dir = Path(result.stdout.strip()).resolve()
    main_checkout = common_dir.parent
    date_key = today.strftime("%Y%m%d")
    return main_checkout / ".task-data" / "_scratch" / f"run-guard-{date_key}"


def _guard_roots(today: datetime, current_root: Path) -> list[Path]:
    roots = [current_root]
    for days_ago in range(LOOKBACK_DAYS):
        day = today.date() - timedelta(days=days_ago)
        roots.extend(
            (
                current_root.parent / f"run-guard-{day:%Y%m%d}",
                current_root.parent / f"run-guard-{day:%Y-%m-%d}",
            )
        )
    unique_roots: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        if root not in seen:
            unique_roots.append(root)
            seen.add(root)
    return unique_roots


def _output_root_identity(
    value: str, scratch_root: Path
) -> tuple[Path, str, str, tuple[str, ...]]:
    """Return a stable output-root key without requiring the path to be new."""
    supplied = Path(value)
    if not supplied.is_absolute():
        raise ValueError("--output-root must be an absolute path")
    if ".." in supplied.parts:
        raise ValueError("--output-root must not contain '..'")

    candidate = Path(os.path.abspath(os.fspath(supplied)))
    scratch = Path(os.path.abspath(os.fspath(scratch_root)))
    for path in (candidate, *candidate.parents, scratch, *scratch.parents):
        if os.path.lexists(path) and path.is_symlink():
            raise ValueError("--output-root and its existing ancestors must not be symlinks")

    try:
        relative = candidate.relative_to(scratch)
    except ValueError as exc:
        raise ValueError("--output-root must be under the shared scratch root") from exc
    if not relative.parts:
        raise ValueError("--output-root must be a task directory, not the scratch root")
    normalized = unicodedata.normalize("NFKC", relative.as_posix()).casefold()
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    ancestor_components: list[str] = []
    for index in range(1, len(relative.parts)):
        prefix = Path(*relative.parts[:index]).as_posix()
        normalized_prefix = unicodedata.normalize("NFKC", prefix).casefold()
        prefix_digest = hashlib.sha256(normalized_prefix.encode("utf-8")).hexdigest()
        ancestor_components.append(f"output-root-{prefix_digest}")
    return candidate, f"output-root-{digest}", normalized, tuple(ancestor_components)


def _output_root_claim(value: str, scratch_root: Path) -> tuple[str, str, tuple[str, ...]]:
    """Validate a not-yet-created task output directory and return its stable claim key."""
    candidate, component, normalized, ancestor_components = _output_root_identity(
        value, scratch_root
    )
    if os.path.lexists(candidate):
        raise ValueError("--output-root must name a new, non-existent directory")
    if not candidate.parent.is_dir():
        raise ValueError("--output-root parent must already be a directory")
    return component, normalized, ancestor_components


def _conversation_id() -> str | None:
    """Return one supported conversation identifier, without persisting other environment."""
    antigravity_id = os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or os.environ.get(
        "GEMINI_SESSION_ID"
    )
    if antigravity_id and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", antigravity_id):
        return f"antigravity:{antigravity_id}"
    codex_id = os.environ.get("CODEX_THREAD_ID")
    if codex_id:
        return f"codex:{codex_id}"
    claude_id = os.environ.get("CLAUDE_CODE_SESSION_ID")
    if claude_id:
        return f"claude:{claude_id}"
    return None


def _last_turn_start(window: bytes, default_zone: tzinfo | None) -> tuple[datetime, str] | None:
    """Return time and trigger of the newest complete task_started line in ``window``.

    Only the event type, the trigger name and the timestamp are matched; message
    content is never decoded. A line cut off at either edge is skipped.
    """
    end = len(window)
    while (hit := window.rfind(b'"task_started"', 0, end)) >= 0:
        begin = window.rfind(b"\n", 0, hit) + 1
        stop = window.find(b"\n", hit)
        line = window[begin : len(window) if stop < 0 else stop]
        end = begin
        if not line.rstrip().endswith(b"}") or not re.search(
            rb'"type"\s*:\s*"event_msg"', line
        ):
            continue
        if not re.search(rb'"type"\s*:\s*"task_started"', line):
            continue
        timestamp_match = re.search(rb'"timestamp"\s*:\s*"([^"\\]*)"', line)
        trigger_match = re.search(rb'"turn_trigger"\s*:\s*"([^"\\]*)"', line)
        if timestamp_match is None or trigger_match is None:
            continue
        try:
            timestamp = timestamp_match.group(1).decode("ascii")
            trigger = trigger_match.group(1).decode("ascii")
            started_at = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        except (UnicodeDecodeError, ValueError):
            continue
        if started_at.tzinfo is None:
            started_at = started_at.replace(tzinfo=default_zone)
        return started_at, trigger
    return None


def _recent_codex_resume(now: datetime) -> tuple[bool | None, str | None, float | None]:
    """Read this Codex conversation log from its tail for a recent automatic resume.

    The window grows up to 8 MiB until a turn start is visible. ``None`` means the
    record cannot be classified; callers must fail open and warn.
    """
    conversation_id = os.environ.get("CODEX_THREAD_ID")
    if not conversation_id or re.fullmatch(r"[A-Za-z0-9-]{1,128}", conversation_id) is None:
        return None, None, None
    latest: tuple[datetime, str] | None = None
    try:
        sessions_root = Path(
            os.environ.get(CODEX_SESSIONS_ROOT_ENV) or Path.home() / ".codex" / "sessions"
        )
        # A log continued under the same conversation is named <id>_<segment id>.
        # One directory walk: listing dominates the cost when the machine is busy.
        own_log = re.compile(rf"-{conversation_id}(?:_[^.]*)?\.jsonl$")
        candidates = [
            path
            for path in sessions_root.glob(f"*/*/*/rollout-*-{conversation_id}*.jsonl")
            if own_log.search(path.name)
        ]
        if len(candidates) != 1:
            return None, None, None
        with candidates[0].open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            for limit in CODEX_TAIL_STEPS:
                stream.seek(max(0, size - limit))
                latest = _last_turn_start(stream.read(min(size, limit)), now.tzinfo)
                if latest is not None or limit >= size:
                    break
    except (OSError, RuntimeError):
        return None, None, None
    if latest is None:
        return None, None, None
    elapsed = (now.astimezone(latest[0].tzinfo) - latest[0]).total_seconds() / 60
    if elapsed < 0:
        return None, latest[1], elapsed
    return latest[1] in RESUME_TRIGGERS, latest[1], elapsed


def _owner_incomplete_exit(reason: str | None, next_step: str | None, next_by: str) -> bool:
    """Allow an early incomplete finish only for an Owner stop or an Owner-only step."""
    if reason is None or not reason.strip():
        return False
    if OWNER_STOP_PATTERN.search(re.sub(r"\s+", "", reason)):
        return True
    return (
        next_by == "owner"
        and next_step is not None
        and OWNER_ACTION_PATTERN.search(next_step) is not None
    )


def _print_duplicate(path: Path) -> None:
    print(f"DUPLICATE_RUN={path}")
    _print_existing(path)
    print("WARN=不要執行 --finish。由原登記對話處理。")


def _parse_error_duplicate(args: _GuardArguments, argv: list[str]) -> Path | None:
    """Find a registered claim before reporting an unrelated argparse failure."""
    if args.finish is not None or args.release is not None or args.attempt_summary:
        return None
    identifier = args.identifier
    if identifier is None and argv and not argv[0].startswith("-"):
        identifier = argv[0]
    try:
        now = _taipei_now()
        root = _scratch_root(now)
        roots = _guard_roots(now, root)
        _validate_roots(roots)
    except (OSError, RuntimeError, ValueError):
        return None

    if identifier is not None:
        try:
            existing = _identifier_paths(_single_component(identifier, "identifier"), roots)
        except ValueError:
            existing = []
        active = [path for path in existing if not _entry_is_released(path, roots)]
        if active:
            return active[0]
        if existing:
            return existing[0]

    if args.continue_of is not None:
        return None
    components: list[str] = []
    if args.pr is not None:
        components.append(f"pr-{args.pr}")
    if args.branch is not None:
        with contextlib.suppress(ValueError):
            components.append(
                f"branch-{_single_component(args.branch.replace('/', '__'), 'branch')}"
            )
    if args.goal is not None:
        normalized_goal = _normalize_goal(args.goal)
        if normalized_goal:
            components.append(f"goal-{normalized_goal}")
    for component in components:
        for guard_root in roots:
            claim_paths = _component_claim_paths(guard_root / component, roots)
            if claim_paths:
                return claim_paths[0]
    if args.output_root is not None:
        try:
            _, component, _, ancestors = _output_root_identity(args.output_root, root.parent)
        except (OSError, ValueError):
            return None
        for guard_root in roots:
            for output_component in (*ancestors, component):
                claim_paths = _component_claim_paths(guard_root / output_component, roots)
                if claim_paths:
                    return claim_paths[0]
    return None


def _validate_roots(roots: list[Path]) -> None:
    for root in roots:
        if root.is_symlink() or (root.exists() and not root.is_dir()):
            raise ValueError(f"invalid guard directory: {root}")


class _GuardScan:
    """Cache filesystem observations for one guard invocation.

    A task's owner metadata is copied into its identifier directory and each
    target index. The identifier directory is the canonical copy, so this scan
    reads one owner file per registration and resolves indexed claims back to
    that copy. Marker lookups are cached as well; callers that need a fresh
    decision before writing create a new scan.
    """

    _INDEX_PREFIXES = ("branch-", "goal-", "output-root-", "continued-", "pr-")

    def __init__(self, roots: list[Path]) -> None:
        self.roots = roots
        self._owners: dict[Path, dict[str, object] | None] = {}
        self._owner_errors: dict[Path, str | None] = {}
        self._owner_signatures: dict[Path, tuple[int, int, int, int, int]] = {}
        self._markers: dict[Path, bool] = {}
        self._released: dict[Path, bool] = {}
        self._done: dict[Path, bool] = {}
        self._claim_paths: dict[Path, list[Path]] = {}
        self._owner_paths: list[Path] | None = None
        self._path_by_code: dict[str, Path] | None = None
        self._owner_alias_codes: dict[Path, str] = {}

    def _read_owner(self, path: Path) -> dict[str, object] | None:
        owner_path = path / "owner.json"
        if owner_path not in self._owners:
            for attempt in range(OWNER_READ_ATTEMPTS):
                try:
                    loaded: object = json.loads(owner_path.read_text(encoding="utf-8"))
                    metadata = owner_path.stat(follow_symlinks=False)
                    # link() publishes a complete file, but unlinking its temporary
                    # name changes ctime. Never cache that intermediate signature.
                    if metadata.st_nlink > 1:
                        raise OSError("owner metadata still has multiple links")
                except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                    if attempt + 1 < OWNER_READ_ATTEMPTS:
                        time.sleep(OWNER_READ_RETRY_DELAY_SECONDS)
                        continue
                    self._owners[owner_path] = None
                    self._owner_errors[owner_path] = str(exc)
                    break
                if not isinstance(loaded, dict):
                    self._owners[owner_path] = None
                    self._owner_errors[owner_path] = "owner metadata is not an object"
                elif not stat.S_ISREG(metadata.st_mode):
                    self._owners[owner_path] = None
                    self._owner_errors[owner_path] = "owner metadata is not a regular file"
                else:
                    self._owners[owner_path] = cast(dict[str, object], loaded)
                    self._owner_errors[owner_path] = None
                    self._owner_signatures[owner_path] = self._file_signature(metadata)
                break
        return self._owners[owner_path]

    @staticmethod
    def _file_signature(metadata: os.stat_result) -> tuple[int, int, int, int, int]:
        return (
            metadata.st_dev,
            metadata.st_ino,
            metadata.st_size,
            metadata.st_mtime_ns,
            metadata.st_ctime_ns,
        )

    def owner(self, path: Path) -> dict[str, object]:
        alias_code = self._owner_alias_codes.get(path)
        if alias_code is not None:
            found = self.owner_by_code(alias_code)
            return found[1] if found is not None else {}
        owner = self._read_owner(path)
        return owner if owner is not None else {}

    def owner_error(self, path: Path) -> str | None:
        alias_code = self._owner_alias_codes.get(path)
        if alias_code is not None:
            found = self.owner_by_code(alias_code)
            if found is None:
                return "canonical owner metadata is unavailable"
            path = found[0]
        self._read_owner(path)
        return self._owner_errors[path / "owner.json"]

    def register_owner_alias(self, path: Path, code: str) -> None:
        self._owner_alias_codes[path] = code

    def marker_exists(self, path: Path) -> bool:
        if path not in self._markers:
            self._markers[path] = os.path.lexists(path)
        return self._markers[path]

    def _code(self, path: Path) -> str | None:
        code = self.owner(path).get("code")
        if not isinstance(code, str):
            return None
        try:
            return _single_component(code, "owner code")
        except ValueError:
            return None

    def owner_code(self, path: Path) -> str | None:
        return self._code(path)

    def released(self, path: Path) -> bool:
        if path not in self._released:
            released = self.marker_exists(path / "RELEASED")
            if not released:
                code = self._code(path)
                released = code is not None and any(
                    self.marker_exists(root / code / "RELEASED") for root in self.roots
                )
            self._released[path] = released
        return self._released[path]

    def done(self, path: Path) -> bool:
        if path not in self._done:
            explicit = self.marker_exists(path / "DONE")
            if not explicit:
                code = self._code(path)
                explicit = code is not None and any(
                    self.marker_exists(root / code / "DONE") for root in self.roots
                )
            self._done[path] = explicit or _inferred_done(path, self.owner(path))
        return self._done[path]

    def component_claim_paths(self, target: Path) -> list[Path]:
        if target not in self._claim_paths:
            self._claim_paths[target] = _component_claim_paths(target, self.roots, self)
        return self._claim_paths[target]

    def refresh_claim_paths(self) -> None:
        """Discard claim lookups made before entering the registration lock."""
        self._claim_paths.clear()
        # A concurrent mkdir can precede publication by longer than the bounded
        # read retry. Revalidate failed reads under the lock. Keep every valid
        # signature so replacement or disappearance is still a hard conflict.
        for file, error in list(self._owner_errors.items()):
            if error is not None:
                del self._owners[file]
                del self._owner_errors[file]
                self._done.pop(file.parent, None)
                self._released.pop(file.parent, None)

    def output_conflict(self, component: str, ancestors: tuple[str, ...]) -> Path | None:
        for root in self.roots:
            for key in (*ancestors, component):
                claims = self.component_claim_paths(root / key)
                if claims:
                    return claims[0]
        return None

    def owner_paths(self) -> tuple[list[Path], Path | None]:
        """List one canonical owner per task, failing closed on uncertain entries."""
        if self._owner_paths is not None:
            return self._owner_paths, None
        paths: list[Path] = []
        seen: set[str] = set()
        for root in self.roots:
            if not root.is_dir():
                continue
            try:
                entries = sorted(root.iterdir(), key=lambda child: child.name)
            except OSError:
                return [], root
            for entry in entries:
                if entry.is_symlink():
                    return [], entry
                if not entry.is_dir() or entry.name.startswith(self._INDEX_PREFIXES):
                    continue
                owner_file = entry / "owner.json"
                if not os.path.lexists(owner_file):
                    continue
                if owner_file.is_symlink() or not owner_file.is_file():
                    return [], owner_file
                owner = self._read_owner(entry)
                if owner is None:
                    return [], owner_file
                code = owner.get("code")
                if not isinstance(code, str):
                    return [], owner_file
                try:
                    safe_code = _single_component(code, "owner code")
                except ValueError:
                    return [], owner_file
                if safe_code != entry.name:
                    return [], owner_file
                if safe_code in seen:
                    continue
                seen.add(safe_code)
                paths.append(entry)
        self._owner_paths = paths
        self._path_by_code = {
            code: path
            for path in paths
            if isinstance((code := self.owner(path).get("code")), str)
        }
        return paths, None

    def refresh_owner_paths(self) -> tuple[list[Path], Path | None]:
        """Notice new registrations and reject changed owner files without rereading."""
        previous = set(self._owner_paths or [])
        self._owner_paths = None
        self._path_by_code = None
        self.refresh_claim_paths()
        paths, error = self.owner_paths()
        if error is not None:
            return [], error
        current = set(paths)
        for path in previous - current:
            return [], path / "owner.json"
        for path in previous:
            owner_file = path / "owner.json"
            try:
                metadata = owner_file.stat(follow_symlinks=False)
            except OSError:
                return [], owner_file
            signature = self._owner_signatures.get(owner_file)
            if signature is None or self._file_signature(metadata) != signature:
                return [], owner_file
        return paths, None

    def owner_by_code(self, code: str) -> tuple[Path, dict[str, object]] | None:
        _paths, error = self.owner_paths()
        if error is not None:
            return None
        if self._path_by_code is None:
            return None
        path = self._path_by_code.get(code)
        return (path, self.owner(path)) if path is not None else None


def _rollback_empty_directories(paths: list[Path]) -> None:
    for path in reversed(paths):
        with contextlib.suppress(OSError):
            # Never remove contents added by another process or partial metadata.
            os.rmdir(path)


def _write_owner_metadata(directory: Path, owner: dict[str, object]) -> None:
    """Publish a complete owner record without exposing a partial JSON file."""
    owner_path = directory / "owner.json"
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=".owner.json-", suffix=".tmp", dir=directory
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as owner_file:
            json.dump(owner, owner_file, ensure_ascii=False, sort_keys=True)
            owner_file.write("\n")
            owner_file.flush()
            os.fsync(owner_file.fileno())
        # A hard link publishes the finished inode atomically and fails if an
        # unexpected owner.json already exists, preserving the old x-open rule.
        os.link(temporary_path, owner_path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            temporary_path.unlink()


def _print_existing(path: Path) -> None:
    print(f"EXISTS={path}")


def _read_owner(path: Path, scan: _GuardScan | None = None) -> dict[str, object]:
    if scan is not None:
        return scan.owner(path)
    owner_path = path / "owner.json"
    try:
        loaded = json.loads(owner_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(loaded, dict):
        return {}
    return cast(dict[str, object], loaded)


def _owner_code(path: Path, scan: _GuardScan | None = None) -> str | None:
    code = _read_owner(path, scan).get("code")
    if not isinstance(code, str):
        return None
    try:
        return _single_component(code, "owner code")
    except ValueError:
        return None


def _entry_is_released(
    path: Path, roots: list[Path], scan: _GuardScan | None = None
) -> bool:
    if scan is not None:
        return scan.released(path)
    if os.path.lexists(path / "RELEASED"):
        return True
    code = _owner_code(path)
    if code is None:
        return False
    return any(os.path.lexists(root / code / "RELEASED") for root in roots)


def _entry_is_explicitly_done(
    path: Path, roots: list[Path], scan: _GuardScan | None = None
) -> bool:
    if scan is not None:
        if scan.marker_exists(path / "DONE"):
            return True
        code = scan.owner_code(path)
        return code is not None and any(
            scan.marker_exists(root / code / "DONE") for root in roots
        )
    if os.path.lexists(path / "DONE"):
        return True
    code = _owner_code(path)
    if code is None:
        return False
    return any(os.path.lexists(root / code / "DONE") for root in roots)


def _owner_created_epoch(owner: dict[str, object], path: Path) -> float:
    created_at = owner.get("created_at")
    if isinstance(created_at, str):
        parsed = datetime.fromisoformat(created_at)
        if parsed.tzinfo is None:
            raise ValueError(f"owner created_at has no timezone: {path / 'owner.json'}")
        return parsed.timestamp()
    metadata = path.stat()
    return float(getattr(metadata, "st_birthtime", metadata.st_ctime))


@lru_cache(maxsize=4)
def _local_remote_refs(repository: str) -> dict[str, str]:
    result = subprocess.run(
        ["git", "for-each-ref", "--format=%(refname)%00%(objectname)", "refs/remotes/origin"],
        cwd=repository,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return {}
    refs: dict[str, str] = {}
    for line in result.stdout.splitlines():
        name, separator, commit = line.partition("\0")
        if separator:
            refs[name] = commit
    return refs


@lru_cache(maxsize=4)
def _local_main_merges(repository: str) -> tuple[tuple[str, str, int], ...]:
    result = subprocess.run(
        [
            "git",
            "log",
            "--first-parent",
            "--merges",
            "--format=%P%x00%ct",
            "refs/remotes/origin/main",
        ],
        cwd=repository,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return ()
    merges: list[tuple[str, str, int]] = []
    for line in result.stdout.splitlines():
        parents_text, separator, timestamp = line.partition("\0")
        parents = parents_text.split()
        if not separator or len(parents) != 2:
            continue
        try:
            committed_at = int(timestamp)
        except ValueError:
            continue
        if parents[0] != parents[1]:
            merges.append((parents[0], parents[1], committed_at))
    return tuple(merges)


def _inferred_done(path: Path, owner: dict[str, object]) -> bool:
    branch = owner.get("branch")
    if not isinstance(branch, str) or not branch:
        return False
    try:
        created_epoch = _owner_created_epoch(owner, path)
    except (OSError, ValueError, OverflowError):
        return False
    repository = os.fspath(REPOSITORY_ROOT)
    refs = _local_remote_refs(repository)
    tip = refs.get(f"refs/remotes/origin/{branch}")
    if not tip or "refs/remotes/origin/main" not in refs:
        return False
    return any(
        second_parent == tip and committed_at > created_epoch
        for _, second_parent, committed_at in _local_main_merges(repository)
    )


def inferred_done_for_status(path: Path, owner: dict[str, object]) -> bool:
    """Expose the shared merge inference to read-only status tooling."""
    return _inferred_done(path, owner)


def _entry_is_done(
    path: Path, roots: list[Path], scan: _GuardScan | None = None
) -> bool:
    if scan is not None:
        return scan.done(path)
    if _entry_is_explicitly_done(path, roots):
        return True
    return _inferred_done(path, _read_owner(path))


def _component_claim_paths(
    target: Path, roots: list[Path], scan: _GuardScan | None = None
) -> list[Path]:
    """Return active claims at a component path, including released-key reuse."""
    if not os.path.lexists(target):
        return []
    if target.is_symlink() or not target.is_dir():
        return [target]

    claims_root = target / "claims"
    if claims_root.is_symlink() or (os.path.lexists(claims_root) and not claims_root.is_dir()):
        return [claims_root]

    active: list[Path] = []
    has_claims = claims_root.is_dir()
    has_direct_owner = (target / "owner.json").is_file()
    if not _entry_is_released(target, roots, scan) and (has_direct_owner or not has_claims):
        active.append(target)
    if has_claims:
        try:
            children = sorted(claims_root.iterdir(), key=lambda child: child.name)
        except OSError:
            return [claims_root]
        for child in children:
            if (
                child.is_symlink()
                or not child.is_dir()
                or not _entry_is_released(child, roots, scan)
            ):
                active.append(child)
    return active


def _identifier_paths(identifier: str, roots: list[Path]) -> list[Path]:
    return [root / identifier for root in roots if os.path.lexists(root / identifier)]


def _active_identifier_paths(
    identifier: str, roots: list[Path], scan: _GuardScan | None = None
) -> list[Path]:
    return [
        path
        for path in _identifier_paths(identifier, roots)
        if not _entry_is_released(path, roots, scan) and not path.is_symlink() and path.is_dir()
    ]


def _owner_goal_normalized(owner: dict[str, object]) -> str | None:
    normalized = owner.get("goal_normalized")
    if isinstance(normalized, str):
        return _normalize_goal(normalized)
    goal = owner.get("goal")
    return _normalize_goal(goal) if isinstance(goal, str) else None


def _owner_goal_raw(owner: dict[str, object]) -> str | None:
    raw = owner.get("goal_raw")
    if isinstance(raw, str):
        return raw
    goal = owner.get("goal")
    return goal if isinstance(goal, str) else None


def _goal_aliases(
    claim_path: Path, component_path: Path, scan: _GuardScan | None = None
) -> set[str]:
    aliases: set[str] = set()
    if component_path.name.startswith("goal-"):
        directory_goal = component_path.name.removeprefix("goal-")
        normalized_directory_goal = _normalize_goal(directory_goal)
        if normalized_directory_goal:
            aliases.add(normalized_directory_goal)
    owner = _read_owner(claim_path, scan)
    normalized = _owner_goal_normalized(owner)
    if normalized:
        aliases.add(normalized)
    raw = _owner_goal_raw(owner)
    if raw is not None:
        normalized_raw = _normalize_goal(raw)
        if normalized_raw:
            aliases.add(normalized_raw)
    return aliases


def _goal_raw_for_similarity(
    claim_path: Path, component_path: Path, scan: _GuardScan | None = None
) -> str:
    raw = _owner_goal_raw(_read_owner(claim_path, scan))
    if raw is not None:
        return raw
    return component_path.name.removeprefix("goal-")


def _goal_records(
    roots: list[Path], scan: _GuardScan | None = None
) -> list[tuple[Path, Path]]:
    if scan is not None:
        owner_paths, owner_error = scan.owner_paths()
        if owner_error is None:
            grouped: dict[Path, list[tuple[Path, str]]] = {}
            canonical_codes: set[str] = set()
            for owner_path in owner_paths:
                owner = scan.owner(owner_path)
                code = owner.get("code")
                normalized_goal = _owner_goal_normalized(owner)
                if not isinstance(code, str):
                    continue
                canonical_codes.add(code)
                if normalized_goal is None:
                    continue
                component_path = owner_path.parent / f"goal-{normalized_goal}"
                if component_path.is_dir() and not component_path.is_symlink():
                    grouped.setdefault(component_path, []).append((owner_path, code))

            indexed_records: list[tuple[Path, Path]] = []
            indexed_seen: set[tuple[Path, Path]] = set()

            def add_indexed_record(claim_path: Path, component_path: Path) -> None:
                pair = (claim_path, component_path)
                if pair not in indexed_seen and not _entry_is_done(claim_path, roots, scan):
                    indexed_seen.add(pair)
                    indexed_records.append(pair)

            for component_path, owner_rows in grouped.items():
                codes_in_component = {code for _path, code in owner_rows}
                unclaimed: list[tuple[Path, str]] = []
                claims_root = component_path / "claims"
                for owner_path, code in owner_rows:
                    claim_path = claims_root / code
                    if not os.path.lexists(claim_path):
                        unclaimed.append((owner_path, code))
                        continue
                    if (
                        claim_path.is_symlink()
                        or not claim_path.is_dir()
                        or (claim_path / "owner.json").is_symlink()
                        or not (claim_path / "owner.json").is_file()
                    ):
                        for fallback_path in scan.component_claim_paths(component_path):
                            add_indexed_record(fallback_path, component_path)
                        unclaimed = []
                        break
                    scan.register_owner_alias(claim_path, code)
                    if not scan.released(owner_path):
                        add_indexed_record(claim_path, component_path)

                direct_owner_file = component_path / "owner.json"
                if unclaimed and direct_owner_file.is_file() and not direct_owner_file.is_symlink():
                    if len(unclaimed) == 1:
                        owner_path, code = unclaimed[0]
                        scan.register_owner_alias(component_path, code)
                        if not scan.released(owner_path):
                            add_indexed_record(component_path, component_path)
                    else:
                        for fallback_path in scan.component_claim_paths(component_path):
                            add_indexed_record(fallback_path, component_path)
                elif direct_owner_file.is_file() and not direct_owner_file.is_symlink():
                    direct_owner = scan.owner(component_path)
                    direct_code = direct_owner.get("code")
                    if isinstance(direct_code, str) and (
                        direct_code not in canonical_codes
                        or direct_code not in codes_in_component
                    ):
                        if direct_code in canonical_codes:
                            scan.register_owner_alias(component_path, direct_code)
                        add_indexed_record(component_path, component_path)

                if claims_root.is_dir() and not claims_root.is_symlink():
                    try:
                        claim_entries = sorted(
                            claims_root.iterdir(), key=lambda child: child.name
                        )
                    except OSError:
                        claim_entries = []
                    for claim_path in claim_entries:
                        if claim_path.name in codes_in_component:
                            continue
                        if not claim_path.is_dir() or claim_path.is_symlink():
                            for fallback_path in scan.component_claim_paths(component_path):
                                add_indexed_record(fallback_path, component_path)
                            break
                        if not _entry_is_released(claim_path, roots, scan):
                            add_indexed_record(claim_path, component_path)

            # Preserve legacy goal directories that have no canonical owner
            # entry. Older registrations can be represented only by the goal
            # directory itself, so owner-derived groups cannot discover them.
            grouped_components = set(grouped)
            for root in roots:
                if not root.is_dir():
                    continue
                try:
                    component_paths = sorted(root.iterdir(), key=lambda child: child.name)
                except OSError:
                    continue
                for component_path in component_paths:
                    if (
                        not component_path.name.startswith("goal-")
                        or component_path in grouped_components
                    ):
                        continue
                    for claim_path in scan.component_claim_paths(component_path):
                        add_indexed_record(claim_path, component_path)

            root_order = {root: index for index, root in enumerate(roots)}
            indexed_records.sort(
                key=lambda item: (
                    root_order.get(item[1].parent, len(roots)),
                    item[1].name,
                    0 if item[0] == item[1] else 1,
                    item[0].name,
                )
            )
            return indexed_records

    records: list[tuple[Path, Path]] = []
    for root in roots:
        if not root.is_dir():
            continue
        try:
            children = sorted(root.iterdir(), key=lambda child: child.name)
        except OSError:
            continue
        for component_path in children:
            if not component_path.name.startswith("goal-"):
                continue
            claim_paths = (
                scan.component_claim_paths(component_path)
                if scan is not None
                else _component_claim_paths(component_path, roots)
            )
            for claim_path in claim_paths:
                if not _entry_is_done(claim_path, roots, scan):
                    records.append((claim_path, component_path))
    return records


def _legacy_goalless_records(
    roots: list[Path], scan: _GuardScan | None = None
) -> list[tuple[Path, str, set[str]]]:
    """Use an old task code or branch as a similarity proxy when it had no goal."""
    records: list[tuple[Path, str, set[str]]] = []
    for root in roots:
        if not root.is_dir():
            continue
        try:
            children = sorted(root.iterdir(), key=lambda child: child.name)
        except OSError:
            continue
        for path in children:
            if path.name.startswith(("goal-", "branch-", "pr-")):
                continue
            if re.fullmatch(
                r"continued-[0-9a-f]{64}-(?:goal|branch|pr)-[0-9a-f]{64}",
                path.name,
            ) or re.fullmatch(r"output-root-[0-9a-f]{64}", path.name):
                continue
            if (
                path.is_symlink()
                or not path.is_dir()
                or _entry_is_released(path, roots, scan)
                or _entry_is_done(path, roots, scan)
            ):
                continue
            owner = _read_owner(path, scan)
            code = owner.get("code")
            if not isinstance(code, str) or code != path.name or owner.get("goal") is not None:
                continue
            branch = owner.get("branch")
            target = branch if isinstance(branch, str) and branch else code
            aliases = {
                normalized
                for normalized in (_normalize_goal(target), _normalize_goal(code))
                if normalized
            }
            records.append((path, target, aliases))
    return records


def _continuation_lock(parent_code: str, current_root: Path):
    """Serialize sibling checks and claims across compact and legacy date roots."""
    lock_root = current_root.parent / ".run-guard-continuation-locks"
    if lock_root.is_symlink():
        raise ValueError(f"invalid continuation lock directory: {lock_root}")
    with contextlib.suppress(FileExistsError):
        lock_root.mkdir(mode=0o700)
    if lock_root.is_symlink() or not lock_root.is_dir():
        raise ValueError(f"invalid continuation lock directory: {lock_root}")

    digest = hashlib.sha256(parent_code.encode("utf-8")).hexdigest()
    lock_path = lock_root / f"{digest}.lock"
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(lock_path, flags, 0o600)
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise ValueError(f"invalid continuation lock file: {lock_path}")
    return descriptor


def _registration_key_lock(current_root: Path) -> int:
    """Serialize final registration checks and claim creation."""
    current_root.parent.mkdir(parents=True, exist_ok=True)
    lock_path = current_root.parent / ".run-guard-registration-key.lock"
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(lock_path, flags, 0o600)
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise ValueError(f"invalid registration key lock file: {lock_path}")
    return descriptor


def _continuation_claim_components(
    parent_code: str,
    goal: str | None,
    branch_component: str | None,
    pull_request: int | None,
) -> list[str]:
    """Build parent-scoped aliases without creating ordinary goal/branch/PR aliases."""
    parent_digest = hashlib.sha256(parent_code.encode("utf-8")).hexdigest()
    dimensions = (
        ("goal", goal),
        ("branch", branch_component),
        ("pr", str(pull_request) if pull_request is not None else None),
    )
    components: list[str] = []
    for name, value in dimensions:
        if value:
            value_digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
            components.append(f"continued-{parent_digest}-{name}-{value_digest}")
    return components


def _continuation_owner_paths(
    roots: list[Path], scan: _GuardScan | None = None
) -> tuple[list[Path], Path | None]:
    """Find task owners and claim owners; return an uncertain active path if malformed."""
    owners: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        if not root.is_dir():
            continue
        try:
            entries = sorted(root.iterdir(), key=lambda child: child.name)
        except OSError:
            return [], root
        for entry in entries:
            if entry.is_symlink():
                return [], entry
            if not entry.is_dir():
                continue
            owner_file = entry / "owner.json"
            if os.path.lexists(owner_file):
                if owner_file.is_symlink() or not owner_file.is_file():
                    return [], owner_file
                if scan is not None and not scan.owner(entry):
                    return [], owner_file
                if entry not in seen:
                    owners.append(entry)
                    seen.add(entry)
            claims_root = entry / "claims"
            if not os.path.lexists(claims_root):
                continue
            if claims_root.is_symlink() or not claims_root.is_dir():
                return [], claims_root
            try:
                claims = sorted(claims_root.iterdir(), key=lambda child: child.name)
            except OSError:
                return [], claims_root
            for claim in claims:
                claim_owner = claim / "owner.json"
                if claim.is_symlink() or not claim.is_dir():
                    return [], claim
                if claim_owner.is_symlink() or not claim_owner.is_file():
                    return [], claim_owner
                if scan is not None and not scan.owner(claim):
                    return [], claim_owner
                if claim not in seen:
                    owners.append(claim)
                    seen.add(claim)
    return owners, None


def _continuation_conflict(
    parent_code: str,
    goal: str | None,
    branch: str | None,
    pull_request: int | None,
    roots: list[Path],
    scan: _GuardScan | None = None,
) -> Path | None:
    owner_paths, unknown_path = _continuation_owner_paths(roots, scan)
    if unknown_path is not None:
        return unknown_path

    seen_codes: set[str] = set()
    for path in owner_paths:
        if scan is None:
            try:
                loaded_owner = json.loads((path / "owner.json").read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                return path / "owner.json"
            if not isinstance(loaded_owner, dict):
                return path / "owner.json"
            owner = cast(dict[str, object], loaded_owner)
        else:
            owner = scan.owner(path)
            if not owner:
                return path / "owner.json"
        if _entry_is_released(path, roots, scan) or _entry_is_done(path, roots, scan):
            continue
        code = owner.get("code")
        if not isinstance(code, str) or not code:
            return path / "owner.json"
        if code in seen_codes:
            continue
        seen_codes.add(code)

        continued_from = owner.get("continued_from")
        if continued_from is None:
            continue
        if not isinstance(continued_from, str):
            return path
        if continued_from != parent_code:
            continue

        if goal is not None:
            has_goal = "goal_normalized" in owner or "goal" in owner
            if has_goal:
                existing_goal = _owner_goal_normalized(owner)
                if existing_goal is None:
                    return path
                if existing_goal == goal:
                    return path
        if branch is not None and owner.get("branch") is not None:
            existing_branch = owner["branch"]
            if not isinstance(existing_branch, str):
                return path
            try:
                existing_component = _single_component(
                    existing_branch.replace("/", "__"), "owner branch"
                )
            except ValueError:
                return path
            if existing_component == branch.removeprefix("branch-"):
                return path
        if pull_request is not None and owner.get("pr") is not None:
            existing_pr = owner["pr"]
            if isinstance(existing_pr, bool):
                return path
            if isinstance(existing_pr, str) and existing_pr.isdecimal():
                existing_pr = int(existing_pr)
            if not isinstance(existing_pr, int) or existing_pr < 1:
                return path
            if existing_pr == pull_request:
                return path
    return None


def _owner_pr(owner: dict[str, object]) -> tuple[int | None, bool]:
    value = owner.get("pr")
    if value is None:
        return None, False
    if isinstance(value, bool):
        return None, True
    if isinstance(value, str) and value.isdecimal():
        value = int(value)
    if not isinstance(value, int) or value < 1:
        return None, True
    return value, False


def _owner_branch_component(owner: dict[str, object]) -> tuple[str | None, bool]:
    value = owner.get("branch")
    if value is None:
        return None, False
    if not isinstance(value, str) or not value:
        return None, True
    try:
        return _single_component(value.replace("/", "__"), "owner branch"), False
    except ValueError:
        return None, True


def _continuation_lineage(parent_code: str, scan: _GuardScan) -> set[str]:
    """Return the parent and its recorded ancestors, stopping on old missing links."""
    allowed = {parent_code}
    current = parent_code
    while True:
        found = scan.owner_by_code(current)
        if found is None:
            break
        owner = found[1]
        continued_from = owner.get("continued_from")
        if continued_from is None:
            break
        if not isinstance(continued_from, str):
            raise ValueError(f"invalid continued_from in {found[0] / 'owner.json'}")
        try:
            ancestor = _single_component(continued_from, "owner continued_from")
        except ValueError as exc:
            raise ValueError(f"invalid continued_from in {found[0] / 'owner.json'}") from exc
        if ancestor in allowed:
            break
        allowed.add(ancestor)
        current = ancestor
    return allowed


def _shared_key_conflict(
    scan: _GuardScan,
    pull_request: int | None,
    branch_component: str | None,
    *,
    allowed_codes: set[str] | None = None,
) -> tuple[Path, dict[str, object], str] | tuple[Path, None, str] | None:
    """Find a live PR or branch claim, including old continuation records."""
    if pull_request is None and branch_component is None:
        return None
    owner_paths, unknown_path = scan.owner_paths()
    if unknown_path is not None:
        return unknown_path, None, "UNKNOWN"

    owners_by_code: dict[str, tuple[Path, dict[str, object]]] = {}

    def add_owner(path: Path, owner: dict[str, object]) -> Path | None:
        code = owner.get("code")
        if not isinstance(code, str):
            return path / "owner.json"
        try:
            if _single_component(code, "owner code") != code:
                return path / "owner.json"
        except ValueError:
            return path / "owner.json"
        owner_pr, bad_pr = _owner_pr(owner)
        owner_branch, bad_branch = _owner_branch_component(owner)
        if bad_pr or bad_branch:
            return path / "owner.json"
        existing = owners_by_code.get(code)
        if existing is not None:
            existing_pr, existing_bad_pr = _owner_pr(existing[1])
            existing_branch, existing_bad_branch = _owner_branch_component(existing[1])
            if (
                existing_bad_pr
                or existing_bad_branch
                or existing_pr != owner_pr
                or existing_branch != owner_branch
            ):
                return path / "owner.json"
            return None
        owners_by_code[code] = (path, owner)
        return None

    for path in owner_paths:
        owner = scan.owner(path)
        if not owner:
            return path / "owner.json", None, "UNKNOWN"
        malformed_path = add_owner(path, owner)
        if malformed_path is not None:
            return malformed_path, None, "UNKNOWN"

    def add_component_owners(component: str) -> Path | None:
        for root in scan.roots:
            for path in scan.component_claim_paths(root / component):
                owner = scan.owner(path)
                if not owner:
                    return path / "owner.json"
                malformed_path = add_owner(path, owner)
                if malformed_path is not None:
                    return malformed_path
        return None

    initial_components: list[str] = []
    if pull_request is not None:
        initial_components.append(f"pr-{pull_request}")
    if branch_component is not None:
        initial_components.append(f"branch-{branch_component}")
    for component in initial_components:
        malformed = add_component_owners(component)
        if malformed is not None:
            return malformed, None, "UNKNOWN"

    branches_by_pr: dict[int, set[str]] = {}
    prs_by_branch: dict[str, set[int]] = {}
    for path, owner in owners_by_code.values():
        pr, bad_pr = _owner_pr(owner)
        branch, bad_branch = _owner_branch_component(owner)
        if bad_pr or bad_branch:
            return path / "owner.json", None, "UNKNOWN"
        if pr is not None and branch is not None:
            branches_by_pr.setdefault(pr, set()).add(branch)
            prs_by_branch.setdefault(branch, set()).add(pr)

    related_components: set[str] = set()
    if pull_request is not None:
        related_components.update(
            f"branch-{branch}" for branch in branches_by_pr.get(pull_request, set())
        )
    if branch_component is not None:
        related_components.update(
            f"pr-{pr}" for pr in prs_by_branch.get(branch_component, set())
        )
    for component in sorted(related_components):
        if component not in initial_components:
            malformed = add_component_owners(component)
            if malformed is not None:
                return malformed, None, "UNKNOWN"

    records: list[tuple[Path, dict[str, object], str, int | None, str | None]] = []
    branches_by_pr.clear()
    prs_by_branch.clear()
    for path, owner in owners_by_code.values():
        code = owner.get("code")
        if not isinstance(code, str):
            return path / "owner.json", None, "UNKNOWN"
        pr, bad_pr = _owner_pr(owner)
        branch, bad_branch = _owner_branch_component(owner)
        if bad_pr or bad_branch:
            return path / "owner.json", None, "UNKNOWN"
        if pr is not None and branch is not None:
            branches_by_pr.setdefault(pr, set()).add(branch)
            prs_by_branch.setdefault(branch, set()).add(pr)
        if scan.released(path) or scan.done(path):
            continue
        records.append((path, owner, code, pr, branch))

    allowed = allowed_codes or set()
    for path, owner, code, pr, branch in records:
        if code in allowed:
            continue
        if pull_request is not None:
            if pr == pull_request:
                return path, owner, "PR"
            if branch is not None and branch in branches_by_pr.get(pull_request, set()):
                return path, owner, "PR_BRANCH"
        if branch_component is not None:
            if branch == branch_component:
                return path, owner, "BRANCH"
            if pr is not None and pr in prs_by_branch.get(branch_component, set()):
                return path, owner, "BRANCH_PR"
    return None


def _print_live_key_conflict(
    path: Path,
    owner: dict[str, object] | None,
    key: str,
) -> None:
    """Explain a newly discovered PR or branch collision without hiding its owner."""
    owner = owner or {}
    code = owner.get("code")
    conversation = owner.get("conversation_id")
    created = owner.get("created_at")
    fallback_code = path.parent.name if path.name == "owner.json" else path.name
    print(f"LIVE_KEY_CONFLICT={key}")
    print(f"EXISTS={path}")
    print(f"CONFLICT_CODE={code if isinstance(code, str) else fallback_code}")
    print(f"CONFLICT_CONVERSATION={conversation if isinstance(conversation, str) else 'unknown'}")
    print(f"CONFLICT_CREATED_AT={created if isinstance(created, str) else 'unknown'}")
    if owner:
        print("NEXT=與該登記對話協調;等它釋放、結案或合併後再重試;或使用不同的 PR/分支。")
    else:
        print("NEXT=先核對這筆無法讀取的 owner.json;完成前不會放行。")


def _incoming_key_label(
    conflict_kind: str,
    pull_request: int | None,
    branch: str | None,
) -> str:
    value: int | str | None = (
        pull_request if conflict_kind.startswith("PR") else branch
    )
    return f"{conflict_kind}={value}"


def _output_path_for_owner(owner: dict[str, object], current_root: Path) -> Path | None:
    raw_path = owner.get("output_root_path")
    if isinstance(raw_path, str) and raw_path:
        path = Path(raw_path)
        return path if path.is_absolute() else None
    normalized = owner.get("output_root_normalized")
    if isinstance(normalized, str) and normalized:
        return current_root.parent / normalized
    return None


def _changed_at(metadata: os.stat_result, for_record: bool) -> float:
    # A copy or clone keeps its old mtime, so beating a stop record also needs ctime.
    return max(metadata.st_mtime, metadata.st_ctime) if for_record else metadata.st_mtime


def _output_activity(
    path: Path, *, for_record: bool = False, skip: Path | None = None
) -> tuple[float | None, bool]:
    if not os.path.lexists(path):
        return None, False
    if path.is_symlink() or not path.is_dir():
        raise OSError(f"output root is not a regular directory: {path}")
    latest: float | None = None
    count = 0

    def fail_walk(error: OSError) -> None:
        raise error

    for directory, dirnames, filenames in os.walk(
        path, topdown=True, followlinks=False, onerror=fail_walk
    ):
        dirnames[:] = [name for name in dirnames if name != ".git"]
        for name in filenames:
            file_path = Path(directory) / name
            if file_path == skip:
                continue
            count += 1
            if count > OUTPUT_SCAN_MAX_FILES:
                return None, True
            modified = _changed_at(file_path.stat(follow_symlinks=False), for_record)
            latest = modified if latest is None else max(latest, modified)
    return latest, False


def _matching_worktree(branch: str) -> Path | None:
    result = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=REPOSITORY_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise OSError(result.stderr.strip() or "git worktree list failed")
    expected = f"refs/heads/{branch}"
    worktree: str | None = None
    matches: list[Path] = []
    for line in (*result.stdout.splitlines(), ""):
        if line.startswith("worktree "):
            worktree = line.removeprefix("worktree ")
        elif line.startswith("branch ") and line.removeprefix("branch ") == expected:
            if worktree is None:
                raise OSError("git worktree entry has a branch but no path")
            matches.append(Path(worktree))
        elif not line:
            worktree = None
    if len(matches) > 1:
        raise OSError(f"multiple worktrees are checked out at {expected}")
    return matches[0] if matches else None


def _dirty_path_activity(
    file_path: Path, worktree: Path, for_record: bool
) -> float:
    try:
        return _changed_at(file_path.stat(follow_symlinks=False), for_record)
    except FileNotFoundError:
        # A deleted path has no mtime left, so its nearest surviving directory
        # dates the deletion. Tools such as `rsync -a` set a directory's mtime
        # back afterwards, so its ctime counts under both rules.
        directory = file_path.parent
        while directory != worktree and not directory.is_dir():
            directory = directory.parent
        return _changed_at(directory.stat(), for_record=True)


def _worktree_activity(
    branch: str,
    now_epoch: float,
    *,
    for_record: bool = False,
    worktree_path: Path | None = None,
    path_resolved: bool = False,
) -> float | None:
    worktree = worktree_path if path_resolved else _matching_worktree(branch)
    if worktree is None:
        return None
    if not worktree.is_dir():
        raise OSError(f"worktree path is missing: {worktree}")
    gitdir_result = subprocess.run(
        ["git", "rev-parse", "--absolute-git-dir"],
        cwd=worktree,
        check=False,
        capture_output=True,
        text=True,
    )
    if gitdir_result.returncode != 0:
        raise OSError(gitdir_result.stderr.strip() or f"cannot read gitdir for {worktree}")
    gitdir = Path(gitdir_result.stdout.strip())
    times = [
        _changed_at((gitdir / "HEAD").stat(), for_record),
        _changed_at((gitdir / "logs" / "HEAD").stat(), for_record),
    ]
    status_result = subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "status",
            "--porcelain",
            "-z",
            "--untracked-files=all",
        ],
        cwd=worktree,
        check=False,
        capture_output=True,
    )
    if status_result.returncode != 0:
        detail = os.fsdecode(status_result.stderr).strip()
        raise OSError(detail or f"git status failed in {worktree}")
    records = status_result.stdout.split(b"\0")
    staged = False
    index = 0
    while index < len(records):
        record = records[index]
        index += 1
        if not record:
            continue
        if len(record) < 4:
            raise OSError(f"malformed git status output in {worktree}")
        staged = staged or record[:1] not in (b" ", b"?", b"!")
        file_path = worktree / os.fsdecode(record[3:])
        times.append(_dirty_path_activity(file_path, worktree, for_record))
        if b"R" in record[:2] or b"C" in record[:2]:
            if index >= len(records):
                raise OSError(f"incomplete rename status in {worktree}")
            renamed_path = worktree / os.fsdecode(records[index])
            index += 1
            times.append(_dirty_path_activity(renamed_path, worktree, for_record))
    # A plain git status elsewhere can rewrite the index of a clean tree, so its
    # mtime only says something while the index holds staged changes.
    if staged:
        times.append(_changed_at((gitdir / "index").stat(), for_record))
    return max(times)


def _parent_activity(owner_path: Path, current_root: Path, now_epoch: float) -> tuple[float, bool]:
    owner = _read_owner(owner_path)
    if not owner:
        raise OSError(f"owner metadata is unreadable: {owner_path / 'owner.json'}")
    latest = _owner_created_epoch(owner, owner_path)
    output_path = _output_path_for_owner(owner, current_root)
    overflow = False
    if output_path is not None:
        output_time, overflow = _output_activity(output_path)
        if output_time is not None:
            latest = max(latest, output_time)
    branch = owner.get("branch")
    if isinstance(branch, str) and branch:
        worktree_time = _worktree_activity(branch, now_epoch)
        if worktree_time is not None:
            latest = max(latest, worktree_time)
    return latest, overflow


def _parent_idle_block(parent_path: Path, current_root: Path, now: datetime) -> str | None:
    """Return the line explaining why the parent is not idle yet, or None."""
    try:
        latest, overflow = _parent_activity(parent_path, current_root, now.timestamp())
    except (OSError, RuntimeError, ValueError, OverflowError) as exc:
        return f"PARENT_UNKNOWN={parent_path} detail={exc}"
    wake_time = _recent_wake_time(now)
    wake_adjusted = wake_time is not None and wake_time.timestamp() > latest
    effective_latest = max(latest, wake_time.timestamp()) if wake_time is not None else latest
    elapsed = now.timestamp() - effective_latest
    idle_minutes = max(0, int(elapsed // 60))
    if overflow or elapsed < PARENT_IDLE_MINUTES * 60:
        suffix = " scan_limit_exceeded=50000" if overflow else ""
        message = f"PARENT_ACTIVE={parent_path} idle_minutes={idle_minutes}{suffix}"
        if wake_adjusted and wake_time is not None:
            last_activity = datetime.fromtimestamp(latest, tz=now.tzinfo)
            message += (
                "\nPARENT_WAKE_ACTIVITY="
                f"last_activity_at={last_activity.isoformat()} wake_time={wake_time.isoformat()}"
            )
        return message
    return None


def _terminal_record(output_path: Path, parent_code: str) -> tuple[Path, str, float] | None:
    """Return the newest top-level record saying this parent ended, with its mtime."""
    found: tuple[Path, str, float] | None = None
    for name in TERMINAL_RECORD_NAMES:
        record_path = output_path / name
        try:
            metadata = record_path.stat(follow_symlinks=False)
            if not stat.S_ISREG(metadata.st_mode):
                continue
            loaded: object = json.loads(record_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            continue
        if not isinstance(loaded, dict):
            continue
        record = cast(dict[str, object], loaded)
        status = record.get("status")
        if not isinstance(status, str) or status not in TERMINAL_STATUSES:
            continue
        if not any(
            isinstance(code, str) and code.casefold() == parent_code.casefold()
            for code in (record.get("code"), record.get("task_code"))
        ):
            continue
        if found is None or metadata.st_mtime > found[2]:
            found = (record_path, status, metadata.st_mtime)
    return found


def _branch_commit_time(branch: str) -> int | None:
    result = subprocess.run(
        [
            "git",
            "for-each-ref",
            "--format=%(committerdate:unix)",
            f"refs/heads/{branch}",
            f"refs/remotes/origin/{branch}",
        ],
        cwd=REPOSITORY_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise OSError(result.stderr.strip() or "git for-each-ref failed")
    return max((int(value) for value in result.stdout.split()), default=None)


def _parent_stopped_basis(
    parent_path: Path, parent_code: str, current_root: Path, now: datetime
) -> str | None:
    """Describe the record proving the parent stopped, or None on any doubt.

    The record must belong to this parent, and no output file, commit, or
    uncommitted change may be newer than it.
    """
    try:
        owner = _read_owner(parent_path)
        output_path = _output_path_for_owner(owner, current_root)
        if output_path is None or output_path.is_symlink() or not output_path.is_dir():
            return None
        record = _terminal_record(output_path, parent_code)
        if record is None:
            return None
        record_path, status, written = record
        if written < _owner_created_epoch(owner, parent_path):
            return None
        output_time, overflow = _output_activity(output_path, for_record=True, skip=record_path)
        if overflow or (output_time is not None and output_time > written):
            return None
        branch = owner.get("branch")
        if isinstance(branch, str) and branch:
            worktree_time = _worktree_activity(branch, now.timestamp(), for_record=True)
            if worktree_time is not None and worktree_time > written:
                return None
            commit_time = _branch_commit_time(branch)
            if commit_time is not None and commit_time > written:
                return None
        written_at = datetime.fromtimestamp(written, TAIPEI).isoformat(timespec="seconds")
    except (OSError, RuntimeError, ValueError, OverflowError):
        return None
    return f"status={status} evidence={record_path} written={written_at}"


def _create_claims(
    root: Path,
    components: list[str],
    identifier: str,
    owner: dict[str, object],
    *,
    allowed_claim_codes: set[str] | None = None,
    ignore_done_claims: bool = False,
    scan: _GuardScan | None = None,
) -> int:
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"ERROR=cannot create guard root {root}: {exc}", file=sys.stderr)
        return 1

    created: list[Path] = []
    claim_locations: list[Path] = []
    for component in components:
        target = root / component
        try:
            if component != identifier and os.path.lexists(target):
                active_claims = (
                    scan.component_claim_paths(target)
                    if scan is not None
                    else _component_claim_paths(target, [root])
                )
                if ignore_done_claims and scan is not None:
                    active_claims = [
                        claim_path
                        for claim_path in active_claims
                        if not scan.done(claim_path)
                    ]
                if allowed_claim_codes and component.startswith(("pr-", "branch-")):
                    active_claims = [
                        claim_path
                        for claim_path in active_claims
                        if _owner_code(claim_path, scan) not in allowed_claim_codes
                    ]
                if active_claims:
                    _rollback_empty_directories(created)
                    _print_duplicate(active_claims[0])
                    return 3
                claims_root = target / "claims"
                if claims_root.is_symlink():
                    raise FileExistsError(claims_root)
                claims_root.mkdir(exist_ok=True)
                if not os.path.lexists(claims_root):
                    created.append(claims_root)
                claim_location = claims_root / identifier
                os.mkdir(claim_location)
                created.append(claim_location)
                claim_locations.append(claim_location)
            else:
                os.mkdir(target)
                created.append(target)
                claim_locations.append(target)
        except FileExistsError:
            _rollback_empty_directories(created)
            _print_duplicate(target)
            return 3
        except OSError as exc:
            _rollback_empty_directories(created)
            print(f"ERROR=cannot create guard {target}: {exc}", file=sys.stderr)
            return 1

    owner_json = json.loads(json.dumps(owner, ensure_ascii=False))
    for index, directory in enumerate(claim_locations):
        try:
            _write_owner_metadata(directory, owner_json)
        except OSError as exc:
            _rollback_empty_directories(created[index:])
            print(f"ERROR=cannot write owner metadata in {directory}: {exc}", file=sys.stderr)
            return 1
        print(f"CREATED={directory}")
    return 0


def _jaccard_at_least_threshold(left: set[str], right: set[str]) -> bool:
    union = left | right
    if not union:
        return False
    intersection_count = len(left & right)
    return (
        intersection_count * SIMILARITY_THRESHOLD_DENOMINATOR
        >= len(union) * SIMILARITY_THRESHOLD_NUMERATOR
    )


def _release(args: _GuardArguments, roots: list[Path], now: datetime) -> int:
    release_code = args.release
    if release_code is None:
        return 2
    identifier = _single_component(release_code, "release code")
    matches = _identifier_paths(identifier, roots)
    active = [
        path
        for path in matches
        if not path.is_symlink() and path.is_dir() and not _entry_is_released(path, roots)
    ]
    if not active:
        if matches:
            print(f"ALREADY_RELEASED={matches[0]}")
            return 0
        print(f"NOT_FOUND={identifier}")
        return 2

    reason = args.reason or "stopped before work started"
    for path in active:
        marker = path / "RELEASED"
        record = {
            "released_at": now.isoformat(),
            "code": identifier,
            "reason": reason,
        }
        record = json.loads(json.dumps(record, ensure_ascii=False))
        try:
            with marker.open("x", encoding="utf-8") as release_file:
                json.dump(record, release_file, ensure_ascii=False, sort_keys=True)
                release_file.write("\n")
        except FileExistsError:
            print(f"ALREADY_RELEASED={path}")
            continue
        except OSError as exc:
            print(f"ERROR=cannot write release marker in {path}: {exc}", file=sys.stderr)
            return 1
        print(f"RELEASED={path}")
    return 0


def _origin_repository() -> str | None:
    """Return origin's GitHub ``owner/name``, or None when it cannot be determined."""
    result = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=REPOSITORY_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return None
    match = re.fullmatch(
        r"(?:https://(?:[^/@]+@)?|ssh://git@|git@)github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?",
        result.stdout.strip(),
    )
    return match.group(1) if match else None


def _finish_result(value: str, scratch_root: Path) -> str:
    """Normalize --result to a PR number or a resolved path under the shared scratch."""
    number = value.removeprefix("#")
    if number.isdecimal() and int(number) > 0:
        return str(int(number))
    url = re.fullmatch(r"https://github\.com/([^/]+/[^/]+)/pull/([1-9][0-9]*)/?", value)
    if url is not None:
        repository = _origin_repository()
        if repository is not None and url.group(1).casefold() == repository.casefold():
            return url.group(2)
    else:
        # The shared launcher runs from tools/, so the script location and cwd
        # cannot locate scratch; only the guard root's parent can.
        supplied = Path(value)
        candidate = supplied if supplied.is_absolute() else scratch_root.parents[1] / supplied
        try:
            resolved = candidate.resolve(strict=True)
            resolved.relative_to(scratch_root.resolve(strict=True))
        except (OSError, ValueError):
            pass
        else:
            return os.fspath(resolved)
    raise ValueError(
        "--result must be a PR number (123 or '#123'), this repository's PR URL "
        "(https://github.com/<owner>/<repo>/pull/123), or an existing path under "
        f".task-data/_scratch; got {value[:80]!r}"
    )


_REVIEW_SOURCE_SUFFIXES = frozenset(
    {
        ".c",
        ".cc",
        ".cpp",
        ".cs",
        ".css",
        ".go",
        ".h",
        ".hpp",
        ".html",
        ".java",
        ".js",
        ".jsx",
        ".kt",
        ".lua",
        ".mjs",
        ".php",
        ".pl",
        ".py",
        ".pyi",
        ".rb",
        ".rs",
        ".scss",
        ".sh",
        ".sql",
        ".swift",
        ".ts",
        ".tsx",
        ".vue",
    }
)


def _normalize_review_path(value: str, *, scratch_root: Path) -> str:
    """Validate a review-only exact source path or an absolute scratch path."""
    if (
        not value
        or value != value.strip()
        or value.startswith("-")
        or "\\" in value
        or re.search(r"[\x00-\x1f\x7f]", value) is not None
        or any(character in value for character in "*?[]")
    ):
        raise ValueError("review path must be a literal path without controls or glob syntax")

    supplied = Path(value)
    if ".." in supplied.parts or os.path.normpath(value) != value:
        raise ValueError("review path must not contain parent or redundant path components")
    if supplied.is_absolute():
        try:
            relative = supplied.relative_to(scratch_root.absolute())
        except ValueError as exc:
            raise ValueError(
                "absolute review path must be a strict descendant of main .task-data/_scratch"
            ) from exc
        if not relative.parts or any(part in {"", ".", ".."} for part in relative.parts):
            raise ValueError("absolute review path must name one exact scratch item")
        if relative.parts[0].startswith("run-guard-") or any(
            part.casefold() == "ledger" for part in relative.parts
        ):
            raise ValueError("run-guard and ledger internals cannot be review targets")
        return os.fspath(supplied)

    if not supplied.parts or any(part in {"", ".", ".."} for part in supplied.parts):
        raise ValueError("source review path must be a repo-relative exact filename")
    if any(part.casefold() in {"data", ".git", ".task-data"} for part in supplied.parts):
        raise ValueError("data, .git, and .task-data paths cannot be review targets")
    if supplied.suffix.casefold() not in _REVIEW_SOURCE_SUFFIXES:
        raise ValueError("repo-relative review path must name a source file")
    return supplied.as_posix()


def _result_points_to_run_guard(value: str, scratch_root: Path) -> bool:
    """Return whether a path result names a run-guard directory or its contents."""
    number = value.removeprefix("#")
    if number.isdecimal() and int(number) > 0:
        return False
    if re.fullmatch(r"https://github\.com/[^/]+/[^/]+/pull/[1-9][0-9]*/?", value):
        return False
    supplied = Path(value)
    candidate = supplied if supplied.is_absolute() else scratch_root.parents[1] / supplied
    try:
        resolved = candidate.resolve(strict=False)
    except (OSError, RuntimeError):
        return False
    return any(path.name.startswith("run-guard-") for path in (resolved, *resolved.parents))


def _print_outcome_retry_commands(code: str, result: str) -> None:
    command = f"msa_start --finish {shlex.quote(code)} --result {shlex.quote(result)}"
    print("ERROR=--outcome is required when --result is a scratch path", file=sys.stderr)
    print("Choose one complete command:", file=sys.stderr)
    for outcome in FINISH_OUTCOMES:
        print(f"  {command} --outcome {outcome}", file=sys.stderr)


def _done_conversation_id(marker: Path) -> str | None:
    try:
        loaded: object = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if isinstance(loaded, dict):
        conversation_id = cast(dict[str, object], loaded).get("conversation_id")
        if isinstance(conversation_id, str) and conversation_id:
            return conversation_id
    return None


def _write_done_marker(
    marker: Path, record: dict[str, object], now: datetime, *, amend: bool
) -> Path | None:
    """Write DONE, preserving an amended marker before atomically replacing it."""
    payload = (json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    if not amend:
        with marker.open("xb") as done_file:
            done_file.write(payload)
            done_file.flush()
            os.fsync(done_file.fileno())
        return None

    if marker.is_symlink() or not marker.is_file():
        raise OSError(f"existing DONE marker is not a regular file: {marker}")
    timestamp = now.strftime("%Y%m%dT%H%M%S.%f%z")
    previous = marker.with_name(f"DONE.previous-{timestamp}.json")
    suffix = 1
    while os.path.lexists(previous):
        previous = marker.with_name(f"DONE.previous-{timestamp}-{suffix}.json")
        suffix += 1

    original = marker.read_bytes()
    with previous.open("xb") as previous_file:
        previous_file.write(original)
        previous_file.flush()
        os.fsync(previous_file.fileno())

    temporary = marker.with_name(f".DONE.{os.getpid()}.{timestamp}.tmp")
    try:
        with temporary.open("xb") as done_file:
            done_file.write(payload)
            done_file.flush()
            os.fsync(done_file.fileno())
        os.replace(temporary, marker)
    except OSError:
        with contextlib.suppress(OSError):
            temporary.unlink()
        raise
    return previous


def _keep_reasons(values: list[str] | None) -> dict[str, str]:
    reasons: dict[str, str] = {}
    for value in values or []:
        relative, separator, reason = value.partition("=")
        if not separator:
            raise ValueError("invalid --keep value")
        reasons[relative] = reason
    return reasons


def _has_merge_pending(directory: Path) -> bool:
    marker = directory / MERGE_PENDING_NAME
    try:
        metadata = marker.lstat()
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(metadata.st_mode):
        raise OSError(f"{MERGE_PENDING_NAME} is a symlink: {marker}")
    return stat.S_ISREG(metadata.st_mode)


def _scan_large_files(
    output_root: Path,
    *,
    scratch_root: Path,
    keep_reasons: dict[str, str],
    small_file_summary: dict[str, object] | None = None,
) -> list[dict[str, object]]:
    """List large regular files without following links or escaping scratch."""
    root = Path(os.path.abspath(os.fspath(output_root)))
    scratch = Path(os.path.abspath(os.fspath(scratch_root)))
    try:
        root.relative_to(scratch)
    except ValueError as exc:
        raise OSError("task output root is outside shared scratch") from exc
    current = root
    while True:
        if current.is_symlink():
            raise OSError(f"task output path contains a symlink: {current}")
        if current == scratch:
            break
        parent = current.parent
        if parent == current:
            raise OSError("task output root is outside shared scratch")
        current = parent

    started = time.monotonic()
    visited = 0
    found: list[dict[str, object]] = []
    small_groups: dict[tuple[str, str], list[int]] = {}
    pending_directories: list[tuple[Path, bool]] = [(root, False)]

    def check_limits() -> None:
        if time.monotonic() - started >= LARGE_FILE_SCAN_TIMEOUT_SECONDS:
            raise TimeoutError("10-second scan limit reached")

    while pending_directories:
        check_limits()
        directory, inherited_pending = pending_directories.pop()
        pending = inherited_pending or _has_merge_pending(directory)
        child_directories: list[Path] = []
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    check_limits()
                    visited += 1
                    if visited > LARGE_FILE_SCAN_MAX_ITEMS:
                        raise TimeoutError("50,000-item scan limit reached")
                    metadata = entry.stat(follow_symlinks=False)
                    entry_path = Path(entry.path)
                    if stat.S_ISDIR(metadata.st_mode):
                        child_directories.append(entry_path)
                        continue
                    if not stat.S_ISREG(metadata.st_mode):
                        continue
                    relative = entry_path.relative_to(root).as_posix()
                    if "\n" in relative or "\r" in relative:
                        raise OSError("large file path contains a line break")
                    keep_reason = keep_reasons.get(relative)
                    classification = (
                        "WAITING_MERGE"
                        if pending
                        else "RETAINED"
                        if keep_reason is not None
                        else "CLEAR_CANDIDATE"
                    )
                    if metadata.st_size < LARGE_FILE_BYTES:
                        if small_file_summary is not None:
                            parts = entry_path.relative_to(root).parts
                            group = parts[0] if len(parts) > 1 else "."
                            small_class = (
                                "UNREVIEWED"
                                if classification == "CLEAR_CANDIDATE"
                                else classification
                            )
                            totals = small_groups.setdefault((group, small_class), [0, 0])
                            totals[0] += 1
                            totals[1] += metadata.st_size
                        continue
                    found.append(
                        {
                            "relative_path": relative,
                            "bytes": metadata.st_size,
                            "classification": classification,
                            "keep_reason": keep_reason,
                        }
                    )
        except OSError:
            raise
        pending_directories.extend(
            (child, pending) for child in reversed(child_directories)
        )
    found.sort(key=lambda item: str(item["relative_path"]))
    if small_file_summary is not None:
        groups = [
            {
                "directory": directory,
                "classification": classification,
                "files": values[0],
                "logical_bytes": values[1],
            }
            for (directory, classification), values in small_groups.items()
        ]
        groups.sort(
            key=lambda item: (
                -int(item["logical_bytes"]),
                str(item["directory"]),
                str(item["classification"]),
            )
        )
        small_file_summary.update(
            {
                "file_limit_bytes": LARGE_FILE_BYTES,
                "file_count": sum(values[0] for values in small_groups.values()),
                "logical_bytes": sum(values[1] for values in small_groups.values()),
                "groups": groups[:20],
                "remaining_groups": max(0, len(groups) - 20),
            }
        )
    return found


def _write_large_file_metadata(marker: Path, initial_text: str, record: dict[str, object]) -> None:
    """Atomically update the new DONE field if the completion record is unchanged."""
    if marker.is_symlink() or marker.read_text(encoding="utf-8") != initial_text:
        raise OSError("DONE changed while the large-file scan was running")
    mode = stat.S_IMODE(marker.stat(follow_symlinks=False).st_mode)
    descriptor, temporary = tempfile.mkstemp(prefix=".DONE-", suffix=".tmp", dir=marker.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(record, stream, ensure_ascii=False, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, marker)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def _write_owner_delete_list(output_root: Path, candidates: list[dict[str, object]]) -> Path:
    list_path = output_root / "owner-delete-list.txt"
    lines = [str((output_root / str(item["relative_path"])).absolute()) for item in candidates]
    with list_path.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write("\n".join(lines) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    return list_path


def _print_owner_delete_commands(list_path: Path) -> None:
    repository = REPOSITORY_ROOT.resolve()
    python = repository / ".venv" / "bin" / "python"
    tool = repository / "tools" / "msa_delete.py"
    preview = (
        f"cd {shlex.quote(os.fspath(repository))} && "
        + shlex.join(
            [os.fspath(python), "-B", os.fspath(tool), "--from-list", os.fspath(list_path)]
        )
    )
    execute = (
        f"cd {shlex.quote(os.fspath(repository))} && "
        + shlex.join(
            [
                os.fspath(python),
                "-B",
                os.fspath(tool),
                "--execute",
                "--from-list",
                os.fspath(list_path),
            ]
        )
    )
    print("OWNER_DELETE_PREVIEW")
    print(preview)
    print("OWNER_DELETE_EXECUTE (Owner only)")
    print(execute)


def _finish(args: _GuardArguments, roots: list[Path], now: datetime) -> int:
    finish_code = args.finish
    if finish_code is None:
        return _finish_locked(args, roots, now)
    try:
        identifier = _single_component(finish_code, "finish code")
    except ValueError:
        return _finish_locked(args, roots, now)
    active = _active_identifier_paths(identifier, roots)
    if not active:
        return _finish_locked(args, roots, now)
    try:
        owner_file = (active[0] / "owner.json").open("rb")
    except OSError:
        return _finish_locked(args, roots, now)
    with owner_file:
        fcntl.flock(owner_file.fileno(), fcntl.LOCK_EX)
        try:
            return _finish_locked(args, roots, now)
        finally:
            fcntl.flock(owner_file.fileno(), fcntl.LOCK_UN)


def _waiting_for_import(reason: str, next_step: str) -> bool:
    """Match a blocked next action that depends on an import completing."""
    text = f"{reason} {next_step}".casefold()
    import_terms = ("匯入", "import", "merge queue", "msa_import_queue", "ehl2")
    wait_terms = (
        "等", "等待", "匯入完成", "匯入結束", "匯入中斷", "匯入恢復",
        "匯入後才能", "匯入完成後", "等正式庫", "正式庫匯入", "wait for import",
        "waiting for import", "after import", "import completes", "import finishes",
        "持續持有 writer lock", "程序結束後", "仍在執行", "still running",
        "interrupted", "unresolved", "ehl2", "y/n", "source process",
        "程序結束", "程序仍",
    )
    return any(term in text for term in import_terms) and any(term in text for term in wait_terms)


def _owner_import_exception(reason: str, next_step: str) -> bool:
    text = f"{reason} {next_step}".casefold()
    rule_conflict = any(term in text for term in ("規則衝突", "ready 狀態"))
    failure_choice = any(term in text for term in ("匯入失敗", "import failed", "import failure"))
    owner_choice = any(term in text for term in ("owner", "擁有者")) and any(
        term in text for term in ("選擇", "決定", "choose", "decide")
    )
    return rule_conflict or (failure_choice and owner_choice)


def _formal_read_state() -> tuple[str, str]:
    tool = REPOSITORY_ROOT / "tools" / "msa_formal_read_state.py"
    if not tool.is_file():
        return "UNKNOWN", (
            "WARN=msa_formal_read_state.py is unavailable; cannot classify import state."
        )
    try:
        result = subprocess.run(
            [sys.executable, "-B", str(tool)],
            cwd=REPOSITORY_ROOT,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return "UNKNOWN", f"WARN=formal read state check failed: {exc}"
    output = (result.stdout + result.stderr).strip()
    match = re.search(r"(?m)^STATE=(READ_FORMAL|USE_BACKUP|WAIT|UNKNOWN)$", output)
    if match is None:
        return "UNKNOWN", f"WARN=formal read state returned an invalid response: {output[:1200]}"
    return match.group(1), output


def _import_wait_started(path: Path, now: datetime, reason: str) -> datetime:
    """Persist the first observed blocked import wait for the six-hour escape hatch."""
    marker = path / ".waiting-on-import.json"
    try:
        payload: object = json.loads(marker.read_text(encoding="utf-8"))
        reason_hash = hashlib.sha256(reason.encode("utf-8")).hexdigest()
        if (
            isinstance(payload, dict)
            and cast(dict[str, object], payload).get("reason_sha256") == reason_hash
            and isinstance(cast(dict[str, object], payload).get("started_at"), str)
        ):
            started = datetime.fromisoformat(
                cast(str, cast(dict[str, object], payload)["started_at"])
            )
            if started.tzinfo is not None and started <= now:
                return started
    except (OSError, UnicodeError, ValueError):
        pass
    with contextlib.suppress(OSError):
        reason_hash = hashlib.sha256(reason.encode("utf-8")).hexdigest()
        marker.write_text(
            json.dumps({"started_at": now.isoformat(), "reason_sha256": reason_hash}) + "\n",
            encoding="utf-8",
        )
    return now


def _finish_locked(args: _GuardArguments, roots: list[Path], now: datetime) -> int:
    finish_code = args.finish
    if finish_code is None or args.result is None:
        print("ERROR=--finish requires --result", file=sys.stderr)
        return 2
    identifier = _single_component(finish_code, "finish code")
    matches = _identifier_paths(identifier, roots)
    if not matches:
        print(f"NOT_FOUND={identifier}")
        return 2
    active = [
        path
        for path in matches
        if not path.is_symlink() and path.is_dir() and not _entry_is_released(path, roots)
    ]
    if not active:
        print(f"RELEASED={matches[0]}")
        return 2
    path = active[0]
    owner = _read_owner(path)
    registered_conversation = owner.get("conversation_id")
    if not isinstance(registered_conversation, str) or not registered_conversation:
        registered_conversation = None
    current_conversation = _conversation_id()
    if registered_conversation is None:
        print("WARN=LEGACY_OWNER_CONVERSATION_ID_MISSING; finish identity cannot be verified.")
    elif current_conversation != registered_conversation and not args.finish_for_other:
        print(f"DUPLICATE_RUN={path}")
        print(f"REGISTERED_AT={owner.get('created_at', 'UNKNOWN')}")
        print(f"OUTPUT_ROOT={owner.get('output_root_path', 'UNSPECIFIED')}")
        print(f"GUARD_PATH={path}")
        print("WARN=不要執行 --finish。只有原登記對話能結案。")
        print(
            "EXAMPLE=msa_start --finish "
            f"{shlex.quote(identifier)} --result <結果> --finish-for-other --reason '<理由>'"
        )
        return 3

    if args.amend and registered_conversation is not None:
        print(
            "ERROR=--amend is only allowed when the registration has no conversation ID",
            file=sys.stderr,
        )
        return 2

    scratch_root = roots[0].parent
    if _result_points_to_run_guard(args.result, scratch_root):
        print(
            "ERROR=--result cannot point to a run-guard-* directory or its contents; "
            "the occupied folder is not a task result",
            file=sys.stderr,
        )
        return 2
    try:
        result = _finish_result(args.result, scratch_root)
    except ValueError:
        if _entry_is_done(path, roots):
            print(f"ALREADY_DONE={path}")
            return 0
        raise
    review_values = cast(list[str] | None, getattr(args, "review_path", None))
    review_paths = [
        _normalize_review_path(value, scratch_root=scratch_root)
        for value in review_values or []
    ]
    review_paths = list(dict.fromkeys(review_paths))
    if not result.isdecimal() and args.outcome is None:
        _print_outcome_retry_commands(identifier, result)
        return 2
    marker = path / "DONE"
    explicit_done = os.path.lexists(marker)
    inferred_done_before_finish = False
    amend_done = False
    if explicit_done:
        if registered_conversation is None:
            if not args.amend:
                print(f"ALREADY_DONE={path}")
                return 0
            amend_done = True
        elif current_conversation == registered_conversation:
            if _done_conversation_id(marker) == registered_conversation:
                print(f"ALREADY_DONE={path}")
                return 0
            amend_done = True
        else:
            print(f"ALREADY_DONE={path}")
            return 0
    else:
        inferred_done_before_finish = _inferred_done(path, owner)
        inferred_without_explicit_record = (
            inferred_done_before_finish
            and registered_conversation is not None
            and not _entry_is_explicitly_done(path, roots)
        )
        if _entry_is_done(path, roots) and not inferred_without_explicit_record:
            if args.amend:
                print("ERROR=--amend requires an existing DONE marker", file=sys.stderr)
                return 2
            print(f"ALREADY_DONE={path}")
            return 0
    if not explicit_done and args.amend:
        print("ERROR=--amend requires an existing DONE marker", file=sys.stderr)
        return 2

    outcome = args.outcome or "COMPLETED"
    next_by = args.next_by or "agent"
    waiting_import = outcome in {"PARTIAL", "BLOCKED"} and _waiting_for_import(
        args.reason or "", args.next or ""
    )
    owner_import_exception = _owner_import_exception(args.reason or "", args.next or "")
    waiting_import = waiting_import and not owner_import_exception
    explicit_owner_stop = OWNER_STOP_PATTERN.search(re.sub(r"\s+", "", args.reason or ""))
    if waiting_import and not explicit_owner_stop:
        state, detail = _formal_read_state()
        if state in {"READ_FORMAL", "USE_BACKUP"}:
            print(f"INCOMPLETE_FINISH_BLOCKED=import is not blocking read-only work ({state})")
            print(detail)
            print(
                "NEXT=現在可接續讀取正式庫或使用已核對的匯入前備份，完成可獨立步驟後再結案。"  # noqa: RUF001
            )
            print(f"ERROR_CODE={RESUME_BLOCKED_EXIT}")
            return RESUME_BLOCKED_EXIT
        if state in {"WAIT", "UNKNOWN"}:
            first_wait = _import_wait_started(path, now, f"{args.reason or ''}\n{args.next or ''}")
            elapsed = now - first_wait
            if elapsed < IMPORT_WAIT_LIMIT:
                print(f"INCOMPLETE_FINISH_BLOCKED=import state {state}; do independent work first")
                print(f"IMPORT_WAIT_MINUTES={elapsed.total_seconds() / 60:.2f}")
                print(detail)
                print(
                    "NEXT=先處理不依賴正式庫的工作，待匯入狀態釐清或完成後續接。"  # noqa: RUF001
                )
                print(f"ERROR_CODE={RESUME_BLOCKED_EXIT}")
                return RESUME_BLOCKED_EXIT
            print("WARN=IMPORT_WAIT_LIMIT_REACHED; incomplete finish allowed after six hours.")
        else:
            print(f"WARN=FORMAL_READ_STATE_{state}; incomplete finish allowed.")
    elif owner_import_exception:
        print("WARN=OWNER_IMPORT_EXCEPTION; import wait guard bypassed.")
    resume_warning: str | None = None
    if outcome != "COMPLETED" and registered_conversation is not None:
        if registered_conversation.startswith("codex:"):
            is_recent_resume, trigger, elapsed_minutes = _recent_codex_resume(now)
            if is_recent_resume is None:
                resume_warning = "WARN=CODEX_RESUME_STATUS_UNKNOWN; incomplete finish allowed."
            elif (
                is_recent_resume
                and elapsed_minutes is not None
                and elapsed_minutes < RESUME_GRACE_MINUTES
                and not _owner_incomplete_exit(args.reason, args.next, next_by)
            ):
                output_root = _output_path_for_owner(owner, roots[0].parent) or path
                print("INCOMPLETE_FINISH_BLOCKED=recent automatic Codex resume")
                print(f"RESUME_TRIGGER={trigger}")
                print(f"RESUMED_MINUTES_AGO={elapsed_minutes:.2f}")
                print(f"PROGRESS_PATH={output_root / 'progress.md'}")
                print("NEXT=接著做")
                print(
                    "EXIT=只有 Owner 要求停止(--reason 寫明)、或下一步只有 Owner 能做"
                    "(--reason 加 --next-by owner、--next 寫出 Owner 動作)才可現在結案。"
                )
                print(f"ERROR_CODE={RESUME_BLOCKED_EXIT}")
                return RESUME_BLOCKED_EXIT
        else:
            resume_warning = "WARN=CODEX_RESUME_STATUS_UNKNOWN; incomplete finish allowed."
    free_bytes_at_finish = _read_free_bytes()
    record: dict[str, object] = {
        "finished_at": now.isoformat(),
        "code": identifier,
        "result": result,
        "outcome": outcome,
        "reason": args.reason or outcome.lower(),
        "next_step": args.next,
        "next_by": next_by,
        "free_bytes_at_finish": free_bytes_at_finish,
        "large_files": [],
    }
    if waiting_import:
        record["waiting_on"] = "import"
    if inferred_done_before_finish:
        record["pr_merged_before_finish"] = True
    if review_paths:
        record["review_paths"] = review_paths
    if current_conversation is not None:
        record["conversation_id"] = current_conversation
    if args.finish_for_other:
        record["finished_for_other"] = True
    record = json.loads(json.dumps(record, ensure_ascii=False))
    initial_text = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
    try:
        previous_marker = _write_done_marker(marker, record, now, amend=amend_done)
    except FileExistsError:
        print(f"ALREADY_DONE={path}")
        return 0
    except OSError as exc:
        print(f"ERROR=cannot write completion marker in {path}: {exc}", file=sys.stderr)
        return 1
    print(f"FINISHED={path}")
    if resume_warning is not None:
        print(resume_warning)
    if previous_marker is not None:
        print(f"AMENDED_PREVIOUS_DONE={previous_marker}")
    owner = _read_owner(path)
    output_root = _output_path_for_owner(owner, scratch_root) or path
    _release_finished_task_clones(scratch_root, identifier)
    scan_warning: str | None = None
    small_file_summary: dict[str, object] = {}
    try:
        large_files = _scan_large_files(
            output_root,
            scratch_root=scratch_root,
            keep_reasons=_keep_reasons(args.keep),
            small_file_summary=small_file_summary,
        )
    except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
        detail = " ".join(str(exc).split()) or type(exc).__name__
        scan_warning = f"large-file scan failed: {detail}"
    else:
        record["large_files"] = large_files
        record["small_files"] = small_file_summary
        try:
            updated_record = json.loads(json.dumps(record, ensure_ascii=False))
            _write_large_file_metadata(marker, initial_text, updated_record)
        except (OSError, RuntimeError, ValueError) as exc:
            detail = " ".join(str(exc).split()) or type(exc).__name__
            scan_warning = f"large-file metadata update failed: {detail}"
        else:
            print(
                f"SMALL_FILES count={small_file_summary['file_count']} "
                f"logical_bytes={small_file_summary['logical_bytes']} "
                "logical sizes may include shared blocks; not a deletion list"
            )
            for group in cast(list[dict[str, object]], small_file_summary["groups"]):
                print(
                    f"SMALL_FILES_GROUP directory={group['directory']!r} "
                    f"classification={group['classification']} files={group['files']} "
                    f"logical_bytes={group['logical_bytes']}"
                )
            candidates = [
                item for item in large_files if item.get("classification") == "CLEAR_CANDIDATE"
            ]
            if candidates:
                try:
                    list_path = _write_owner_delete_list(output_root, candidates)
                except OSError as exc:
                    detail = " ".join(str(exc).split()) or type(exc).__name__
                    scan_warning = f"owner delete list write failed: {detail}"
                else:
                    _print_owner_delete_commands(list_path)
    owner_branch = _read_owner(path).get("branch")
    completed_without_pr = (
        isinstance(owner_branch, str)
        and owner_branch
        and outcome == "COMPLETED"
        and not result.isdecimal()
    )
    missing_next_step = outcome != "COMPLETED" and args.next is None
    if missing_next_step:
        print(
            "ACTION=NEXT_STEP_MISSING: DONE 已寫入; 重跑 --finish 只會回傳 "
            "ALREADY_DONE, 不能補改此紀錄; 請保留既有 DONE 並由原 Planner/Owner "
            "安排明確的後續任務。未來未完成結案請在首次 --finish 加上 --next 與 --next-by。"
        )
    if scan_warning is not None:
        warnings = [scan_warning]
        if completed_without_pr:
            warnings.append("COMPLETED_WITHOUT_PR")
        if missing_next_step:
            warnings.append("NEXT_STEP_MISSING")
        if free_bytes_at_finish is not None and free_bytes_at_finish < LOW_SPACE_BYTES:
            warnings.append("LOW_SPACE")
        print(f"WARN={'; '.join(warnings)}")
    else:
        if completed_without_pr:
            print("WARN=COMPLETED_WITHOUT_PR")
        if missing_next_step:
            print("WARN=NEXT_STEP_MISSING")
    _print_free_space(free_bytes_at_finish, warn_low_space=scan_warning is None)
    _print_free_space_delta(_read_owner(path).get("free_bytes_at_start"), free_bytes_at_finish)
    return 0


def _release_finished_task_clones(scratch_root: Path, identifier: str) -> None:
    """Attempt release of only clone records owned by this completed task."""
    candidates: list[tuple[Path, str]] = []
    try:
        for current, directories, files in os.walk(scratch_root, followlinks=False):
            current_path = Path(current)
            directories[:] = [
                name for name in directories if not (current_path / name).is_symlink()
            ]
            for name in files:
                if not name.endswith(".holder.json"):
                    continue
                sidecar = current_path / name
                try:
                    record: object = json.loads(sidecar.read_text(encoding="utf-8"))
                except (OSError, UnicodeError, ValueError):
                    continue
                if (
                    isinstance(record, dict)
                    and cast(dict[str, object], record).get("holder") == identifier
                ):
                    candidates.append((Path(str(sidecar)[: -len(".holder.json")]), identifier))
    except OSError as exc:
        print(f"CLONE_RELEASE_SCAN_FAILED={exc}")
        return
    print(f"OWNED_CLONES_PENDING={len(candidates)}")
    for clone, holder in candidates:
        command = (
            f".venv/bin/python -B tools/msa_scratch_clone_guard.py release --clone "
            f"{shlex.quote(str(clone))} --holder {shlex.quote(holder)}"
        )
        print(f"CLONE_RELEASE_COMMAND=cd -P {shlex.quote(str(REPOSITORY_ROOT))} && {command}")
        try:
            if __package__:
                from . import msa_scratch_clone_guard
            else:
                import msa_scratch_clone_guard  # type: ignore[no-redef]
            result = msa_scratch_clone_guard._release_cli(clone, holder, keep=False)  # pyright: ignore[reportPrivateUsage]
            print(f"CLONE_RELEASE_RESULT={clone} exit={result}")
        except Exception as exc:
            detail = " ".join(str(exc).split()) or type(exc).__name__
            print(f"CLONE_RELEASE_FAILED={clone}: {detail}")


def _run_inner(args: _GuardArguments) -> int:
    try:
        now = _taipei_now()
        root = _scratch_root(now)
        roots = _guard_roots(now, root)
        _validate_roots(roots)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"ERROR={exc}", file=sys.stderr)
        return 1

    scan = _GuardScan(roots)

    if args.finish is not None:
        try:
            return _finish(args, roots, now)
        except ValueError as exc:
            print(f"ERROR={exc}", file=sys.stderr)
            return 2

    if args.release is not None:
        try:
            return _release(args, roots, now)
        except ValueError as exc:
            print(f"ERROR={exc}", file=sys.stderr)
            return 2

    try:
        if args.identifier is None:
            print("ERROR=identifier is required unless --release is supplied", file=sys.stderr)
            return 2
        identifier = _single_component(args.identifier, "identifier")
        existing_ids = _identifier_paths(identifier, roots)
        active_ids = [
            path for path in existing_ids if not _entry_is_released(path, roots, scan)
        ]
        if active_ids:
            registered_owner = _read_owner(active_ids[0], scan)
            incoming_goal = _normalize_goal(args.goal) if args.goal is not None else None
            if _owner_goal_normalized(registered_owner) != incoming_goal:
                print(f"ORIGINAL_GOAL={_owner_goal_raw(registered_owner)}")
            _print_duplicate(active_ids[0])
            if _entry_is_done(active_ids[0], roots, scan):
                print(f"DONE={active_ids[0]}")
            return 3
        if existing_ids:
            # The released code path remains an audit record; codes are unique.
            _print_duplicate(existing_ids[0])
            return 3

        if args.continue_of is not None:
            continue_code = _single_component(args.continue_of, "continue-of code")
            parent_paths = _active_identifier_paths(continue_code, roots, scan)
            if not parent_paths:
                print(f"CONTINUE_NOT_FOUND={continue_code}")
                return 2
            parent_path = parent_paths[0]
            if _entry_is_done(parent_path, roots, scan):
                print(f"WARN=PARENT_DONE path={parent_path}")
            elif (blocked := _parent_idle_block(parent_path, root, now)) is not None:
                # Only consulted when the idle rule would block, so idle parents
                # keep the exact output msa_next_round_check.py accepts.
                basis = _parent_stopped_basis(parent_path, continue_code, root, now)
                if basis is None:
                    print(blocked)
                    return 3
                print(f"PARENT_STOPPED={parent_path} {basis}")
        else:
            continue_code = None
        branch_component = (
            f"branch-{_single_component(args.branch.replace('/', '__'), 'branch')}"
            if args.branch is not None
            else None
        )
        goal_normalized = _normalize_goal(args.goal) if args.goal is not None else None
        if args.goal is not None and not goal_normalized:
            print("ERROR=--goal normalizes to an empty value", file=sys.stderr)
            return 2
        distinct_targets = {_normalize_goal(target) for target in (args.distinct_from or [])}
        if any(not target for target in distinct_targets):
            print("ERROR=--distinct-from normalizes to an empty value", file=sys.stderr)
            return 2
        if args.distinct_from and (args.goal is None or continue_code is not None):
            print(
                "ERROR=--distinct-from requires --goal and cannot be used with --continue-of",
                file=sys.stderr,
            )
            return 2
        # Early active-key checks take precedence over later argument
        # validation so a repeated prompt cannot look like a malformed task.
        if continue_code is None:
            early_components: list[str] = []
            if args.pr is not None:
                early_components.append(f"pr-{args.pr}")
            if branch_component is not None:
                early_components.append(branch_component)
            if goal_normalized is not None:
                early_components.append(f"goal-{goal_normalized}")
            for component in early_components:
                for guard_root in roots:
                    claim_paths = scan.component_claim_paths(guard_root / component)
                    if claim_paths:
                        owner = _read_owner(claim_paths[0], scan)
                        if (
                            component.startswith(("pr-", "branch-"))
                            and owner.get("continued_from") is not None
                        ):
                            _print_live_key_conflict(claim_paths[0], owner, component)
                        else:
                            _print_duplicate(claim_paths[0])
                        if component.startswith("goal-") and _entry_is_done(
                            claim_paths[0], roots, scan
                        ):
                            print(f"DONE={claim_paths[0]}")
                        return 3

        output_root_component: str | None = None
        output_root_normalized: str | None = None
        output_root_ancestor_components: tuple[str, ...] = ()
        if args.output_root is not None:
            try:
                (
                    _output_candidate,
                    output_root_component,
                    output_root_normalized,
                    output_root_ancestor_components,
                ) = _output_root_identity(args.output_root, root.parent)
                existing_output = scan.output_conflict(
                    output_root_component, output_root_ancestor_components
                )
                if existing_output is not None:
                    _print_duplicate(existing_output)
                    return 3
                (
                    validated_component,
                    validated_normalized,
                    validated_ancestors,
                ) = _output_root_claim(args.output_root, root.parent)
                if (
                    validated_component != output_root_component
                    or validated_normalized != output_root_normalized
                    or validated_ancestors != output_root_ancestor_components
                ):
                    raise RuntimeError("output-root identity changed during validation")
            except ValueError as exc:
                print(f"ERROR={exc}", file=sys.stderr)
                return 2

        if args.reason is not None and args.release is None and args.finish is None:
            print("ERROR=--reason can only be used with --release or --finish", file=sys.stderr)
            return 2

        continuation_components: list[str] = []
        if continue_code is not None:
            print(f"CONTINUING={_active_identifier_paths(continue_code, roots, scan)[0]}")
            components = [identifier]
            continuation_components = _continuation_claim_components(
                continue_code,
                goal_normalized,
                branch_component,
                args.pr,
            )
            components.extend(continuation_components)
            if args.pr is not None:
                components.append(f"pr-{args.pr}")
            if branch_component is not None:
                components.append(branch_component)
            if args.check_only:
                conflict = _continuation_conflict(
                    continue_code,
                    goal_normalized,
                    args.branch,
                    args.pr,
                    roots,
                    scan,
                )
                if conflict is not None:
                    _print_duplicate(conflict)
                    return 3
            for component in continuation_components:
                for guard_root in roots:
                    claim_paths = [
                        path
                        for path in scan.component_claim_paths(guard_root / component)
                        if not scan.done(path)
                    ]
                    if claim_paths:
                        _print_duplicate(claim_paths[0])
                        return 3
            if args.check_only and (args.pr is not None or branch_component is not None):
                allowed_codes = _continuation_lineage(continue_code, scan)
                key_conflict = _shared_key_conflict(
                    scan,
                    args.pr,
                    branch_component.removeprefix("branch-")
                    if branch_component is not None
                    else None,
                    allowed_codes=allowed_codes,
                )
                if key_conflict is not None:
                    conflict_path, conflict_owner, conflict_kind = key_conflict
                    _print_live_key_conflict(
                        conflict_path,
                        conflict_owner,
                        _incoming_key_label(conflict_kind, args.pr, args.branch),
                    )
                    return 3
        else:
            components = [identifier]
            if args.pr is not None:
                components.append(f"pr-{args.pr}")
            if branch_component is not None:
                components.append(branch_component)
            goal_component = f"goal-{goal_normalized}" if goal_normalized is not None else None
            if goal_component is not None:
                components.append(goal_component)
            components = list(dict.fromkeys(components))

            for component in components:
                for guard_root in roots:
                    target = guard_root / component
                    claim_paths = scan.component_claim_paths(target)
                    if claim_paths:
                        if component == identifier:
                            for existing_id in claim_paths:
                                owner = _read_owner(existing_id, scan)
                                registered_goal = _owner_goal_normalized(owner)
                                if registered_goal != goal_normalized:
                                    print(f"ORIGINAL_GOAL={_owner_goal_raw(owner)}")
                                _print_duplicate(existing_id)
                                if _entry_is_done(existing_id, roots, scan):
                                    print(f"DONE={existing_id}")
                        else:
                            owner = _read_owner(claim_paths[0], scan)
                            if (
                                component.startswith(("pr-", "branch-"))
                                and owner.get("continued_from") is not None
                            ):
                                _print_live_key_conflict(claim_paths[0], owner, component)
                            else:
                                _print_duplicate(claim_paths[0])
                            if component.startswith("goal-") and _entry_is_done(
                                claim_paths[0], roots, scan
                            ):
                                print(f"DONE={claim_paths[0]}")
                        return 3

            if args.check_only and (args.pr is not None or branch_component is not None):
                key_conflict = _shared_key_conflict(
                    scan,
                    args.pr,
                    branch_component.removeprefix("branch-")
                    if branch_component is not None
                    else None,
                )
                if key_conflict is not None:
                    conflict_path, conflict_owner, conflict_kind = key_conflict
                    _print_live_key_conflict(
                        conflict_path,
                        conflict_owner,
                        _incoming_key_label(conflict_kind, args.pr, args.branch),
                    )
                    return 3

            if args.goal is None and args.pr is None:
                print(
                    "ERROR=--goal is required unless --pr or --continue-of is supplied",
                    file=sys.stderr,
                )
                return 2

            if goal_normalized is not None:
                incoming_tokens = _similarity_tokens(goal_normalized)
                for claim_path, component_path in _goal_records(roots, scan):
                    aliases = _goal_aliases(claim_path, component_path, scan)
                    if goal_normalized in aliases:
                        _print_duplicate(claim_path)
                        return 3
                    existing_raw = _goal_raw_for_similarity(claim_path, component_path, scan)
                    existing_tokens = _similarity_tokens(existing_raw)
                    if not _jaccard_at_least_threshold(incoming_tokens, existing_tokens):
                        continue
                    if aliases & distinct_targets:
                        continue
                    print(f"SIMILAR={claim_path}")
                    return 3
                for claim_path, existing_raw, aliases in _legacy_goalless_records(roots, scan):
                    if aliases & distinct_targets:
                        continue
                    existing_tokens = _similarity_tokens(existing_raw)
                    if _jaccard_at_least_threshold(incoming_tokens, existing_tokens):
                        print(f"SIMILAR={claim_path}")
                        return 3

        if output_root_component is not None:
            components.append(output_root_component)

        # A preview is never a reservation. Retain exclusive mkdir and rollback
        # below so two prompts that both passed preview cannot both proceed.
        if args.check_only:
            print(f"CHECK_ONLY={root} (not claimed)")
            _print_free_space(_read_free_bytes())
            return 0

        free_bytes_at_start = _read_free_bytes()
        owner: dict[str, object] = {
            "created_at": now.isoformat(),
            "code": identifier,
            "pr": args.pr,
            "branch": args.branch,
            "goal": goal_normalized,
            "goal_normalized": goal_normalized,
            "goal_raw": args.goal,
            "continued_from": continue_code,
            "pid": os.getpid(),
            "free_bytes_at_start": free_bytes_at_start,
        }
        conversation_id = _conversation_id()
        if conversation_id is not None:
            owner["conversation_id"] = conversation_id
        if output_root_component is not None:
            owner["output_root_key"] = output_root_component.removeprefix("output-root-")
            owner["output_root_normalized"] = output_root_normalized
            owner["output_root_path"] = os.path.abspath(args.output_root or "")
        if continue_code is not None:
            descriptor = _continuation_lock(continue_code, root)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX)
                key_descriptor = _registration_key_lock(root)
                try:
                    fcntl.flock(key_descriptor, fcntl.LOCK_EX)
                    if output_root_component is not None:
                        existing_output = _GuardScan(roots).output_conflict(
                            output_root_component, output_root_ancestor_components
                        )
                        if existing_output is not None:
                            _print_duplicate(existing_output)
                            return 3
                    if args.pr is not None or branch_component is not None:
                        _, scan_error = scan.refresh_owner_paths()
                        if scan_error is not None:
                            _print_live_key_conflict(scan_error, None, "UNKNOWN")
                            return 3
                    else:
                        scan.refresh_claim_paths()

                    conflict = _continuation_conflict(
                        continue_code,
                        goal_normalized,
                        args.branch,
                        args.pr,
                        roots,
                        scan,
                    )
                    if conflict is not None:
                        _print_duplicate(conflict)
                        return 3
                    for component in continuation_components:
                        for guard_root in roots:
                            claim_paths = [
                                path
                                for path in scan.component_claim_paths(guard_root / component)
                                if not scan.done(path)
                            ]
                            if claim_paths:
                                _print_duplicate(claim_paths[0])
                                return 3

                    allowed_codes: set[str] | None = None
                    if args.pr is not None or branch_component is not None:
                        allowed_codes = _continuation_lineage(continue_code, scan)
                        key_conflict = _shared_key_conflict(
                            scan,
                            args.pr,
                            branch_component.removeprefix("branch-")
                            if branch_component is not None
                            else None,
                            allowed_codes=allowed_codes,
                        )
                        if key_conflict is not None:
                            conflict_path, conflict_owner, conflict_kind = key_conflict
                            _print_live_key_conflict(
                                conflict_path,
                                conflict_owner,
                                _incoming_key_label(conflict_kind, args.pr, args.branch),
                            )
                            return 3
                    claim_result = _create_claims(
                        root,
                        components,
                        identifier,
                        owner,
                        allowed_claim_codes=allowed_codes,
                        ignore_done_claims=True,
                        scan=scan,
                    )
                finally:
                    fcntl.flock(key_descriptor, fcntl.LOCK_UN)
                    os.close(key_descriptor)
                if claim_result == 0:
                    _print_free_space(free_bytes_at_start)
                return claim_result
            finally:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
                os.close(descriptor)
        key_descriptor = _registration_key_lock(root)
        try:
            fcntl.flock(key_descriptor, fcntl.LOCK_EX)
            if output_root_component is not None:
                # A competing writer may have finished since the initial scan.
                # Check the actual output claim before consulting cached owners.
                existing_output = _GuardScan(roots).output_conflict(
                    output_root_component, output_root_ancestor_components
                )
                if existing_output is not None:
                    _print_duplicate(existing_output)
                    return 3
            if args.pr is not None or branch_component is not None:
                _, scan_error = scan.refresh_owner_paths()
                if scan_error is not None:
                    _print_live_key_conflict(scan_error, None, "UNKNOWN")
                    return 3
            else:
                scan.refresh_claim_paths()
            if args.pr is not None or branch_component is not None:
                key_conflict = _shared_key_conflict(
                    scan,
                    args.pr,
                    branch_component.removeprefix("branch-")
                    if branch_component is not None
                    else None,
                )
                if key_conflict is not None:
                    conflict_path, conflict_owner, conflict_kind = key_conflict
                    _print_live_key_conflict(
                        conflict_path,
                        conflict_owner,
                        _incoming_key_label(conflict_kind, args.pr, args.branch),
                    )
                    return 3
            claim_result = _create_claims(
                root, components, identifier, owner, scan=scan
            )
        finally:
            fcntl.flock(key_descriptor, fcntl.LOCK_UN)
            os.close(key_descriptor)
        if claim_result == 0:
            _print_free_space(free_bytes_at_start)
        return claim_result
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"ERROR={exc}", file=sys.stderr)
        return 1


def _argument_value(args: argparse.Namespace, name: str):
    return getattr(args, name, None)


def _attempt_mode(args: argparse.Namespace) -> str:
    if _argument_value(args, "attempt_summary"):
        return "check"
    if _argument_value(args, "finish") is not None:
        return "finish"
    if _argument_value(args, "release") is not None:
        return "release"
    return "check" if _argument_value(args, "check_only") else "claim"


def _attempt_root(now: datetime) -> Path:
    return _scratch_root(now)


def _attempt_output_normalized(args: argparse.Namespace, root: Path) -> str | None:
    value = _argument_value(args, "output_root")
    if not isinstance(value, str):
        return None
    try:
        _, _, normalized, _ = _output_root_identity(value, root.parent)
        return normalized
    except (OSError, ValueError):
        return unicodedata.normalize("NFKC", os.path.abspath(value)).casefold()


def _attempt_base(args: argparse.Namespace, now: datetime) -> dict[str, object]:
    mode = _attempt_mode(args)
    code: object = _argument_value(args, "identifier")
    if mode == "release":
        code = _argument_value(args, "release")
    elif mode == "finish":
        code = _argument_value(args, "finish")
    goal = _argument_value(args, "goal")
    try:
        root = _attempt_root(now)
    except (OSError, RuntimeError, ValueError):
        root = REPOSITORY_ROOT / ".task-data" / "_scratch" / "run-guard-unavailable"
    return {
        "ts": now.isoformat(),
        "pid": os.getpid(),
        "code": code if isinstance(code, str) else None,
        "goal_normalized": _normalize_goal(goal) if isinstance(goal, str) else None,
        "branch": _argument_value(args, "branch"),
        "pr": _argument_value(args, "pr"),
        "continue_of": _argument_value(args, "continue_of"),
        "output_root_normalized": _attempt_output_normalized(args, root),
        "check_only": bool(_argument_value(args, "check_only"))
        or bool(_argument_value(args, "attempt_summary")),
        "mode": mode,
    }


def _find_display_path(output: str, prefix: str) -> str | None:
    for line in output.splitlines():
        if line.startswith(prefix):
            return line.removeprefix(prefix).strip()
    return None


def _reason_for_result(
    args: argparse.Namespace, exit_code: int, output: str, errors: str
) -> tuple[str, str | None]:
    mode = _attempt_mode(args)
    duplicate = _find_display_path(output, "DUPLICATE_RUN=")
    if duplicate is not None and mode == "finish":
        return "DUPLICATE_RUN", duplicate
    for marker, reason in (
        ("ALREADY_DONE=", "ALREADY_DONE"),
        ("FINISHED=", "FINISHED"),
        ("PARENT_ACTIVE=", "PARENT_ACTIVE"),
        ("PARENT_UNKNOWN=", "IO_ERROR"),
        ("CONTINUE_NOT_FOUND=", "CONTINUE_NOT_FOUND"),
        ("SIMILAR=", "SIMILAR"),
        ("ALREADY_RELEASED=", "IDENTIFIER_RELEASED"),
    ):
        match = _find_display_path(output, marker)
        if match is not None:
            return reason, match

    if exit_code == 0:
        if mode == "claim":
            return "CLAIMED", _find_display_path(output, "CREATED=")
        if mode == "check":
            return "PREVIEW_OK", _find_display_path(output, "CHECK_ONLY=")
        if mode == "release":
            return "RELEASED", _find_display_path(output, "RELEASED=")
        return "FINISHED", _find_display_path(output, "FINISHED=")
    if exit_code == RESUME_BLOCKED_EXIT:
        return "RESUME_FINISH_BLOCKED", None
    if exit_code == 1:
        return "IO_ERROR", None
    if exit_code == 2:
        return "ARG_ERROR", None

    live_key = _find_display_path(output, "LIVE_KEY_CONFLICT=")
    if live_key is not None:
        dimension = live_key.split("=", 1)[0].casefold()
        matched = _find_display_path(output, "EXISTS=")
        if dimension.startswith("pr"):
            return "PR", matched
        if dimension.startswith("branch"):
            return "BRANCH", matched

    matched = _find_display_path(output, "EXISTS=")
    if "ALREADY_RELEASED=" in output:
        return "IDENTIFIER_RELEASED", _find_display_path(output, "ALREADY_RELEASED=")
    if matched is None:
        return "CONTINUATION_CONFLICT", None
    matched_path = Path(matched)
    if (matched_path / "RELEASED").exists():
        return "IDENTIFIER_RELEASED", matched
    for parent in (matched_path, *matched_path.parents):
        name = parent.name
        if name.startswith("branch-"):
            return "BRANCH", matched
        if name.startswith("pr-"):
            return "PR", matched
        if name.startswith("goal-"):
            return "GOAL_EXACT", matched
        if name.startswith("output-root-"):
            return "OUTPUT_ROOT", matched
        if name.startswith("continued-"):
            return "CONTINUATION_CONFLICT", matched
    if _argument_value(args, "continue_of") is not None:
        return "CONTINUATION_CONFLICT", matched
    if mode == "release":
        return "IDENTIFIER_RELEASED", matched
    return "IDENTIFIER_ACTIVE", matched


def _attempt_detail(exit_code: int, output: str, errors: str) -> str | None:
    if exit_code == 0:
        return None
    if exit_code == 3 and _find_display_path(output, "DUPLICATE_RUN=") is not None:
        existing = _find_display_path(output, "EXISTS=")
        if existing is not None:
            return f"EXISTS={existing}"[:ATTEMPT_DETAIL_MAX_CHARS]
    text = "\n".join(part for part in (errors.strip(), output.strip()) if part)
    return text[:ATTEMPT_DETAIL_MAX_CHARS] or None


def _append_attempt(args: argparse.Namespace, exit_code: int, output: str, errors: str) -> None:
    now = _taipei_now()
    record = _attempt_base(args, now)
    reason, matched = _reason_for_result(args, exit_code, output, errors)
    record.update(
        {
            "exit": exit_code,
            "reason": reason,
            "matched_path": matched,
            "detail": _attempt_detail(exit_code, output, errors),
        }
    )
    try:
        root = _attempt_root(now)
        directory = root.parent / "msa-guard-attempts"
        if not root.parent.is_dir():
            raise OSError(f"attempt log parent does not exist: {root.parent}")
        if directory.is_symlink():
            raise OSError(f"attempt log directory is a symlink: {directory}")
        directory.mkdir(exist_ok=True)
        line = (json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
        descriptor = os.open(
            directory / f"{now:%Y%m%d}.jsonl",
            os.O_WRONLY
            | os.O_CREAT
            | os.O_APPEND
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        try:
            written = os.write(descriptor, line)
            if written != len(line):
                raise OSError(f"short append: wrote {written} of {len(line)} bytes")
        finally:
            os.close(descriptor)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"WARN=attempt log write failed: {exc}", file=sys.stderr)


def _attempt_summary(args: argparse.Namespace) -> int:
    now = _taipei_now()
    try:
        root = _scratch_root(now)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"ERROR={exc}", file=sys.stderr)
        return 1
    days = _argument_value(args, "days") or 7
    reasons: Counter[str] = Counter()
    modes: Counter[str] = Counter()
    blocked = 0
    claimed = 0
    for days_ago in range(days):
        day = now.date() - timedelta(days=days_ago)
        attempt_file = root.parent / "msa-guard-attempts" / f"{day:%Y%m%d}.jsonl"
        try:
            lines = attempt_file.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            continue
        except OSError as exc:
            print(f"ERROR=cannot read attempt log {attempt_file}: {exc}", file=sys.stderr)
            return 1
        for line in lines:
            try:
                loaded: object = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(loaded, dict):
                continue
            record = cast(dict[str, object], loaded)
            reason = record.get("reason")
            mode = record.get("mode")
            if isinstance(reason, str):
                reasons[reason] += 1
                claimed += reason == "CLAIMED"
                blocked += reason in BLOCK_REASONS
            if isinstance(mode, str):
                modes[mode] += 1
    print(f"DAYS={days}")
    for mode, count in sorted(modes.items()):
        print(f"MODE {mode}={count}")
    for reason, count in sorted(reasons.items()):
        print(f"REASON {reason}={count}")
    denominator = claimed + blocked
    rate = blocked / denominator if denominator else 0.0
    print(f"CLAIMED={claimed}")
    print(f"BLOCKED={blocked}")
    print(f"BLOCKED_RATE={blocked}/{denominator}={rate:.1%}")
    return 0


def _run(args: _GuardArguments) -> int:
    if getattr(args, "attempt_summary", False):
        output = io.StringIO()
        errors = io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            exit_code = _attempt_summary(args)
        print(output.getvalue(), end="")
        print(errors.getvalue(), end="", file=sys.stderr)
        _append_attempt(args, exit_code, output.getvalue(), errors.getvalue())
        return exit_code
    output = io.StringIO()
    errors = io.StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        exit_code = _run_inner(args)
    print(output.getvalue(), end="")
    print(errors.getvalue(), end="", file=sys.stderr)
    _append_attempt(args, exit_code, output.getvalue(), errors.getvalue())
    return exit_code


def main() -> NoReturn:
    parser = _build_parser()
    args = _GuardArguments(
        identifier=None,
        pr=None,
        branch=None,
        goal=None,
        distinct_from=None,
        continue_of=None,
        output_root=None,
        release=None,
        reason=None,
        finish=None,
        result=None,
        review_path=None,
        outcome=None,
        finish_for_other=False,
        amend=False,
        next=None,
        next_by=None,
        keep=None,
        attempt_summary=False,
        days=7,
        check_only=False,
    )
    try:
        args = parser.parse_args(namespace=args)
        reservation_options = any(
            value is not None
            for value in (
                args.pr,
                args.branch,
                args.goal,
                args.continue_of,
                args.output_root,
            )
        ) or bool(args.distinct_from)
        if args.next is not None and args.finish is None:
            parser.error("--next can only be used with --finish")
        if args.next_by is not None and args.finish is None:
            parser.error("--next-by can only be used with --finish")
        if args.next_by is not None and args.next is None:
            parser.error("--next-by requires --next")
        if args.outcome is not None and args.finish is None:
            parser.error("--outcome can only be used with --finish")
        if args.review_path and args.finish is None:
            parser.error("--review-path can only be used with --finish")
        if args.finish_for_other and args.finish is None:
            parser.error("--finish-for-other can only be used with --finish")
        if args.amend and args.finish is None:
            parser.error("--amend can only be used with --finish")
        if args.keep and args.finish is None:
            parser.error("--keep can only be used with --finish")
        if args.attempt_summary:
            if args.identifier is not None or args.release is not None or args.finish is not None:
                parser.error("--attempt-summary cannot be combined with task options")
            if (
                reservation_options
                or args.check_only
                or args.reason is not None
                or args.result is not None
            ):
                parser.error("--attempt-summary cannot be combined with task options")
        elif args.finish is not None:
            if args.identifier is not None or args.release is not None:
                parser.error("--finish cannot be combined with an identifier or --release")
            if args.result is None:
                parser.error("--finish requires --result")
            if args.finish_for_other and args.reason is None:
                parser.error("--finish-for-other requires --reason")
            if args.amend and args.reason is None:
                parser.error("--amend requires --reason")
            if args.finish_for_other and args.amend:
                parser.error("--finish-for-other cannot be combined with --amend")
            if reservation_options or args.check_only:
                parser.error("--finish cannot be combined with reservation options")
        elif args.release is not None:
            if args.identifier is not None:
                parser.error("do not provide an identifier together with --release")
            if reservation_options or args.check_only or args.result is not None:
                parser.error("--release cannot be combined with reservation options")
        elif args.identifier is None:
            parser.error("identifier is required unless --release or --finish is supplied")
        elif args.result is not None:
            parser.error("--result can only be used with --finish")
    except SystemExit as exc:
        argv = sys.argv[1:]
        if exc.code == 0:
            args.attempt_summary = True
            args.check_only = True
            _append_attempt(args, 0, "", "")
        else:
            # A parse error may happen before argparse has populated its
            # namespace; recover the primary mode and identifier from argv.
            if "--finish" in argv:
                args.finish = (
                    argv[argv.index("--finish") + 1]
                    if argv.index("--finish") + 1 < len(argv)
                    else None
                )
            if "--release" in argv:
                args.release = (
                    argv[argv.index("--release") + 1]
                    if argv.index("--release") + 1 < len(argv)
                    else None
                )
            if args.identifier is None and argv and not argv[0].startswith("-"):
                args.identifier = argv[0]
            if "--check-only" in argv:
                args.check_only = True
            duplicate_path = _parse_error_duplicate(args, argv)
            if duplicate_path is not None:
                _print_duplicate(duplicate_path)
                _append_attempt(
                    args,
                    3,
                    f"DUPLICATE_RUN={duplicate_path}\nEXISTS={duplicate_path}\n",
                    "",
                )
                raise SystemExit(3) from None
            parser.print_usage(sys.stderr)
            print(f"{parser.prog}: error: {parser.error_message}", file=sys.stderr)
            uses_next_option = any(
                argument in {"--next", "--next-by"}
                or argument.startswith("--next=")
                or argument.startswith("--next-by=")
                for argument in argv
            )
            if not (args.finish is None and uses_next_option):
                _append_attempt(args, int(exc.code or 2), "", parser.error_message)
        raise
    raise SystemExit(_run(args))


if __name__ == "__main__":
    main()
