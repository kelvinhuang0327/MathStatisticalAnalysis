#!/usr/bin/env python3
"""Atomically claim planner topics in shared scratch storage."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shlex
import stat
import sys
import unicodedata
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, cast

DEFAULT_ROOT = (
    Path("/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis")
    / ".task-data"
    / "_scratch"
    / "planner-claims"
)
RUN_GUARD_ROOT = DEFAULT_ROOT.parent
DUPLICATE = 2
ERROR = 1


def norm(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).casefold()
    return " ".join(re.findall(r"[\w]+", value, flags=re.UNICODE))


def now_text() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _load(path: Path) -> dict[str, Any] | None:
    try:
        parsed: Any = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(parsed, dict):
            return None
        record = cast(dict[str, Any], parsed)
        events: Any = record.get("events")
        if not isinstance(events, list):
            return None
        return record
    except (OSError, json.JSONDecodeError):
        return None


def _active(record: dict[str, Any], draft_root: Path | None) -> dict[str, Any] | None:
    event = next(
        (e for e in reversed(record["events"]) if e.get("action") in {"claim", "release"}), None
    )
    if not event or event.get("action") != "claim":
        return None
    timestamp = event.get("time", "")
    try:
        claimed = datetime.fromisoformat(timestamp)
    except ValueError:
        return None
    draft = event.get("draft")
    has_draft = bool(draft and draft_root and (draft_root / draft).is_file())
    if datetime.now(UTC) - claimed > timedelta(hours=24) and not has_draft:
        return None
    return event


def _records(root: Path) -> list[tuple[Path, dict[str, Any]]]:
    result: list[tuple[Path, dict[str, Any]]] = []
    for path in root.glob("*.json"):
        rec = _load(path)
        if rec is not None:
            result.append((path, rec))
    return result


def _conflict(
    code: str,
    recipient: str,
    goal: str,
    records: list[tuple[Path, dict[str, Any]]],
    draft_root: Path | None,
) -> tuple[dict[str, Any] | None, bool]:
    c, r, g = norm(code), norm(recipient), norm(goal)
    similar = False
    for _, record in records:
        old = _active(record, draft_root)
        if old is None:
            continue
        keys = (norm(str(old["code"])), norm(str(old["recipient"])), norm(str(old["goal"])))
        if c == keys[0] or r == keys[1] or g == keys[2]:
            return old, similar
        a, b = set(g.split()), set(keys[2].split())
        if len(a | b) >= 3 and len(a & b) / len(a | b) >= 0.45:
            similar = True
    return None, similar


def claim(args: argparse.Namespace) -> int:
    root = args.root
    root.mkdir(parents=True, exist_ok=True)
    results: list[str] = []
    failed = False
    with (root / ".lock").open("a+") as lock:
        for item in args.topic:
            fields = item.split("|", 2)
            if len(fields) != 3 or not all(x.strip() for x in fields):
                print(f"INVALID {item!r}: use CODE|RECIPIENT|GOAL", file=sys.stderr)
                failed = True
                continue
            code, recipient, goal = (x.strip() for x in fields)
            fcntl.flock(lock, fcntl.LOCK_EX)
            records = _records(root)
            conflict, similar = _conflict(code, recipient, goal, records, args.draft_root)
            if conflict:
                print(
                    " ".join(
                        (
                            f"BLOCKED code={code} owner={conflict['claimant']}",
                            f"time={conflict['time']} recipient={conflict['recipient']}",
                            f"goal={conflict['goal']}",
                        )
                    )
                )
                failed = True
                fcntl.flock(lock, fcntl.LOCK_UN)
                continue
            key = hashlib.sha256(
                "|".join((norm(code), norm(recipient), norm(goal))).encode()
            ).hexdigest()
            path = root / f"{key}.json"
            prior = _load(path) or {"events": []}
            claimant = args.claimant
            event = {
                "action": "claim",
                "code": code,
                "recipient": recipient,
                "goal": goal,
                "claimant": claimant,
                "time": now_text(),
                "draft": args.draft,
            }
            prior["events"].append(event)
            temp = root / f".{key}.{claimant}.tmp"
            temp.write_text(
                json.dumps(prior, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            temp.replace(path)
            print(
                f"CLAIMED code={code} claimant={claimant} time={event['time']}"
                + (" WARNING=similar-goal" if similar else "")
            )
            results.append(code)
            fcntl.flock(lock, fcntl.LOCK_UN)
    return DUPLICATE if failed else 0


def release(args: argparse.Namespace) -> int:
    root = args.root
    with (root / ".lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        records = _records(root)
        failed = False
        for item in args.topic:
            c = norm(item)
            found = False
            for path, record in records:
                event = _active(record, args.draft_root)
                if event and norm(str(event["code"])) == c:
                    if event["claimant"] != args.claimant:
                        print(f"DENIED code={item} claimant={event['claimant']}")
                        failed = True
                    else:
                        record["events"].append(
                            {
                                "action": "release",
                                "code": item,
                                "claimant": args.claimant,
                                "time": now_text(),
                            }
                        )
                        path.write_text(
                            json.dumps(record, ensure_ascii=False, indent=2) + "\n",
                            encoding="utf-8",
                        )
                        print(f"RELEASED code={item}")
                    found = True
                    break
            if not found:
                print(f"NOT_FOUND code={item}")
                failed = True
        return DUPLICATE if failed else 0


def normalize_goal(value: str) -> str:
    """Match the run guard's NFKC, casefold, and non-alphanumeric normalization."""
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return re.sub(r"[^a-z0-9]+", "-", normalized).strip("-")


def _dated_execution_prefix(value: str) -> str | None:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    match = re.fullmatch(r"(?P<prefix>[a-z0-9]+)_(?P<date>(?:19|20)\d{6})_r\d+", normalized)
    if match is None:
        return None
    try:
        datetime.strptime(match.group("date"), "%Y%m%d")
    except ValueError:
        return None
    return match.group("prefix")


def _code_relation(topic_code: str, directory_code: str) -> str | None:
    if norm(topic_code) == norm(directory_code):
        return "exact"
    topic_short = re.fullmatch(
        r"(?P<base>[a-z0-9]+)(?:-c\d+[a-z]?)?", unicodedata.normalize("NFKC", topic_code).casefold()
    )
    directory_short = re.fullmatch(
        r"[a-z0-9]+", unicodedata.normalize("NFKC", directory_code).casefold()
    )
    directory_prefix = _dated_execution_prefix(directory_code)
    if topic_short is not None and directory_prefix == topic_short.group(0):
        return "dated-alias"
    # Planner codes are deliberately short; run-guard codes carry a readable
    # slug after that stable prefix (and continuation slugs may use another
    # task's prefix).  The separator prevents FWD1 from matching FWD10.
    directory_normalized = unicodedata.normalize("NFKC", directory_code).casefold()
    if topic_short is not None and directory_normalized.startswith(topic_short.group("base") + "-"):
        return "slug-alias"
    topic_prefix = _dated_execution_prefix(topic_code)
    if directory_short is not None and topic_prefix == directory_short.group(0):
        return "dated-alias"
    return None


def _guard_roots(root: Path) -> tuple[list[Path], bool]:
    try:
        if root.is_symlink() or not root.is_dir():
            return [], True
        if root.name.startswith("run-guard-"):
            return [root], False
        found: list[Path] = []
        uncertain = False
        for path in root.iterdir():
            if not path.name.startswith("run-guard-"):
                continue
            if path.is_symlink() or not path.is_dir():
                uncertain = True
            else:
                found.append(path)
        return found, uncertain
    except OSError:
        return [], True


def _candidate_directories(
    root: Path, code: str
) -> tuple[list[tuple[Path, str]], bool]:
    index, uncertain = _guard_entry_index(root)
    normalized = unicodedata.normalize("NFKC", code).casefold()
    keys = {normalized}
    dated_prefix = _dated_execution_prefix(code)
    if dated_prefix is not None:
        keys.add(dated_prefix)
    short = re.fullmatch(r"(?P<base>[a-z0-9]+)(?:-c\d+[a-z]?)?", normalized)
    if short is not None:
        keys.add(short.group("base"))
    candidates: list[tuple[Path, str]] = []
    seen: set[Path] = set()
    for key in keys:
        for path in index.get(key, ()):
            if path in seen:
                continue
            relation = _code_relation(code, path.name)
            if relation is not None:
                candidates.append((path, relation))
                seen.add(path)
    return candidates, uncertain


@lru_cache(maxsize=8)
def _guard_entry_index(root: Path) -> tuple[dict[str, tuple[Path, ...]], bool]:
    guard_roots, uncertain = _guard_roots(root)
    entries: dict[str, list[Path]] = {}
    for guard_root in guard_roots:
        try:
            with os.scandir(guard_root) as scanned:
                for entry in scanned:
                    path = guard_root / entry.name
                    normalized = unicodedata.normalize("NFKC", entry.name).casefold()
                    keys = {normalized}
                    if (dated := _dated_execution_prefix(entry.name)) is not None:
                        keys.add(dated)
                    if (slug := re.match(r"^([a-z0-9]+)-", normalized)) is not None:
                        keys.add(slug.group(1))
                    for key in keys:
                        entries.setdefault(key, []).append(path)
        except OSError:
            uncertain = True
    return {key: tuple(paths) for key, paths in entries.items()}, uncertain


def _owner_goal(owner: dict[str, Any]) -> str | None:
    goals: list[str] = []
    for key in ("goal_normalized", "goal", "goal_raw"):
        if key not in owner or (key == "goal_raw" and owner[key] is None):
            continue
        value = owner[key]
        if not isinstance(value, str) or not normalize_goal(value):
            return None
        goals.append(normalize_goal(value))
    if not goals or len(set(goals)) != 1:
        return None
    return goals[0]


def _read_execution_owner(directory: Path) -> dict[str, Any] | None:
    try:
        if directory.is_symlink() or not directory.is_dir():
            return None
        owner_path = directory / "owner.json"
        if owner_path.is_symlink() or not stat.S_ISREG(owner_path.lstat().st_mode):
            return None
        loaded: Any = json.loads(owner_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return cast(dict[str, Any], loaded) if isinstance(loaded, dict) else None


def _done_status(directory: Path, owner_code: str) -> str:
    marker = directory / "DONE"
    try:
        metadata = marker.lstat()
    except FileNotFoundError:
        return "registered"
    except OSError:
        return "unknown"
    if not stat.S_ISREG(metadata.st_mode):
        return "unknown"
    try:
        loaded: Any = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return "unknown"
    if not isinstance(loaded, dict):
        return "unknown"
    done_record = cast(dict[str, Any], loaded)
    if norm(str(done_record.get("code", ""))) != norm(owner_code):
        return "unknown"
    outcome = done_record.get("outcome")
    outcomes = {
        "COMPLETED": "finished",
        "PARTIAL": "partial",
        "BLOCKED": "blocked",
        "FAILED": "failed",
        "ABORTED": "aborted",
    }
    return outcomes.get(outcome, "unknown") if isinstance(outcome, str) else "unknown"


def _execution_status(
    root: Path, code: str, goal: str, *, draft_resolved: bool = False
) -> tuple[str, str | None, int | None]:
    candidates, uncertain = _candidate_directories(root, code)
    exact = [path for path, relation in candidates if relation == "exact"]
    selected = exact if exact else [path for path, _ in candidates]
    if not exact and len(selected) > 1 and all(
        relation == "slug-alias" for _, relation in candidates
    ):
        owners = [(path, _read_execution_owner(path)) for path in selected]
        goals = [_owner_goal(owner) if owner is not None else None for _, owner in owners]
        if goals and goals[0] is not None and len(set(goals)) == 1:
            def created_key(item: tuple[Path, dict[str, Any] | None]) -> tuple[str, str]:
                path, owner = item
                created = owner.get("created_at", "") if owner else ""
                return (str(created), path.name)

            selected = [max(owners, key=created_key)[0]]
    if uncertain or len(selected) > 1:
        return "unknown", None, None
    if not selected:
        return "not-registered", None, None
    directory = selected[0]
    owner = _read_execution_owner(directory)
    if owner is None:
        return "unknown", directory.name, None
    owner_code = owner.get("code")
    if (
        not isinstance(owner_code, str)
        or norm(owner_code) != norm(directory.name)
        or _code_relation(code, owner_code) is None
    ):
        return "unknown", directory.name, None
    owner_goal = _owner_goal(owner)
    if owner_goal is None:
        return "unknown", directory.name, None
    relation = next((relation for path, relation in candidates if path == directory), "exact")
    if (
        relation in {"slug-alias", "dated-alias"}
        and not draft_resolved
        and owner_goal != normalize_goal(goal)
    ):
        return "unknown", directory.name, None
    status = _done_status(directory, owner_code)
    pull_request = owner.get("pr")
    pr = (
        pull_request
        if isinstance(pull_request, int) and not isinstance(pull_request, bool)
        else None
    )
    return status, directory.name, pr


def execution_statuses(
    root: Path, topics: list[tuple[str, str]]
) -> dict[tuple[str, str], tuple[str, str | None, int | None]]:
    return {
        (norm(code), normalize_goal(goal)): _execution_status(root, code, goal)
        for code, goal in topics
    }


def _draft_for(event: dict[str, Any], draft_root: Path | None) -> Path | None:
    draft = event.get("draft")
    if isinstance(draft, str) and draft:
        path = Path(draft)
        if not path.is_absolute() and draft_root is not None:
            path = draft_root / path
        return path if path.is_file() else None
    if draft_root is None:
        return None
    code = str(event.get("code", ""))
    for directory in _recent_draft_directories(draft_root):
        for suffix in (".txt", ".md"):
            candidate = directory / f"{code}{suffix}"
            if candidate.is_file():
                return candidate
    return None


@lru_cache(maxsize=8)
def _recent_draft_directories(draft_root: Path) -> tuple[Path, ...]:
    return tuple(sorted(draft_root.glob("next-round-20*"), reverse=True)[:2])


def _draft_code(path: Path | None) -> str | None:
    if path is None:
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    # Treat draft text strictly as data. Only parse the first msa_start line.
    for line in text.splitlines():
        if "msa_start" not in line or "--check-only" in line:
            continue
        try:
            words = shlex.split(line.strip().strip("`").strip())
        except ValueError:
            continue
        for index, word in enumerate(words[:-1]):
            if word == "msa_start":
                return words[index + 1]
    return None


def topic_run_status(
    root: Path, event: dict[str, Any], draft_root: Path | None
) -> tuple[str, str | None, int | None]:
    claim_code = str(event.get("code", ""))
    path = _draft_for(event, draft_root)
    execution_code = _draft_code(path) or claim_code
    status, full_code, pr = _execution_status(
        root, execution_code, str(event.get("goal", "")), draft_resolved=path is not None
    )
    # When no exact/unique candidate was found, retain useful prefix candidates
    # in the unknown result rather than implying that nobody registered it.
    if status == "unknown" and full_code is None:
        candidates, _ = _candidate_directories(root, execution_code)
        names = sorted({candidate.name for candidate, _ in candidates})
        full_code = ",".join(names) if names else None
    return status, full_code, pr


def listing(args: argparse.Namespace) -> int:
    rows: list[dict[str, Any]] = []
    for _, record in _records(args.root):
        event = _active(record, args.draft_root)
        if not event:
            continue
        searchable = " ".join(
            str(event.get(k, "")) for k in ("code", "recipient", "goal", "claimant")
        )
        if args.filter and not all(norm(q) in norm(searchable) for q in args.filter):
            continue
        rows.append(event)
    status_labels = {
        "not-registered": "沒登記", "registered": "進行中", "finished": "已完成",
        "partial": "部分完成", "blocked": "卡住", "failed": "中斷",
        "aborted": "中斷", "unknown": "unknown",
    }
    open_only = bool(getattr(args, "open_only", False))
    for e in sorted(rows, key=lambda x: (x["time"], x["code"])):
        draft_path = _draft_for(e, args.draft_root)
        run_status, full_code, pr = topic_run_status(args.run_guard_root, e, args.draft_root)
        if open_only and run_status != "not-registered":
            continue
        draft_value = str(draft_path) if draft_path else "none"
        status_value = status_labels.get(run_status, "unknown")
        if full_code:
            status_value += f" [{full_code}]"
        if pr is not None:
            status_value += f" PR#{pr}"
        print(
            " | ".join(
                (
                    str(e["code"]),
                    str(e["claimant"]),
                    str(e["time"]),
                    str(e["recipient"]),
                    str(e["goal"]),
                    f"draft={'yes' if draft_path else 'no'}",
                    f"run={status_value}",
                    *( [f"draft_path={draft_value}"] if open_only else [] ),
                )
            )
        )
    return 0


def preview(args: argparse.Namespace) -> int:
    text = args.readme.read_text(encoding="utf-8")
    section = re.compile(r"(?m)^#{1,4} [^\n]*認領[^\n]*(?:\n|$)(.*?)(?=^#{1,4} |\Z)", re.S)
    found = 0
    for match in section.finditer(text):
        body = match.group(0)
        for line in body.splitlines()[1:]:
            m = re.match(r"\s*\|\s*([A-Za-z][A-Za-z0-9_-]+)\s*\|\s*([^|]+)\|\s*([^|]+)", line)
            if m:
                print(f"{m.group(1)} | {m.group(2).strip()} | {m.group(3).strip()}")
                found += 1
    print(f"PREVIEW_ROWS={found}")
    return 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    p.add_argument("--draft-root", type=Path)
    p.add_argument("--run-guard-root", type=Path, default=RUN_GUARD_ROOT)
    sub = p.add_subparsers(dest="command", required=True)
    c = sub.add_parser("claim")
    c.add_argument("--claimant", required=True)
    c.add_argument("--draft")
    c.add_argument("topic", nargs="+")
    c.set_defaults(run=claim)
    r = sub.add_parser("release")
    r.add_argument("--claimant", required=True)
    r.add_argument("topic", nargs="+")
    r.set_defaults(run=release)
    list_cmd = sub.add_parser("list")
    list_cmd.add_argument("filter", nargs="*")
    list_cmd.add_argument("--open", dest="open_only", action="store_true")
    list_cmd.set_defaults(run=listing)
    i = sub.add_parser("import-preview")
    i.add_argument("readme", type=Path)
    i.set_defaults(run=preview)
    return p


if __name__ == "__main__":
    ns = parser().parse_args()
    raise SystemExit(ns.run(ns))
