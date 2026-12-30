#!/usr/bin/env python3
"""Atomically claim planner topics in shared scratch storage."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import stat
import sys
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from itertools import pairwise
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


def _goal_tokens(value: str) -> set[str]:
    """Tokenize punctuation separated words and adjacent Chinese character pairs."""
    normalized = unicodedata.normalize("NFKC", value).casefold()
    words = set(re.findall(r"[a-z0-9]+", normalized))
    cjk = "".join(re.findall(r"[\u3400-\u9fff]", normalized))
    words.update(cjk[index : index + 2] for index in range(max(0, len(cjk) - 1)))
    return words


def _similar_goal(left: str, right: str) -> bool:
    a, b = _goal_tokens(left), _goal_tokens(right)
    union = a | b
    return len(union) >= 3 and len(a & b) / len(union) >= 0.60


_ANCHOR_STOPWORDS = frozenset({
    "after", "before", "check", "exact", "finish", "finished", "first", "fix", "from",
    "main", "new", "page", "real", "same", "task", "test", "with", "work",
})


def _shared_anchor(left: str, right: str) -> bool:
    def phrases(value: str) -> set[tuple[str, str]]:
        words = re.findall(r"[a-z0-9]+", unicodedata.normalize("NFKC", value).casefold())
        return {
            (a, b)
            for a, b in pairwise(words)
            if len(a) >= 4
            and len(b) >= 4
            and a not in _ANCHOR_STOPWORDS
            and b not in _ANCHOR_STOPWORDS
        }

    # This concrete shared component phrase is useful even when the goals
    # describe opposite changes to the same queue and have low token overlap.
    return ("import", "queue") in phrases(left) & phrases(right)


def _predecessor_mentions(value: str) -> set[str]:
    return {
        norm(match)
        for match in re.findall(
            r"(?:接續|接手|續接)\s*([A-Za-z0-9]+(?:-[A-Za-z0-9]+)?)", value, flags=re.IGNORECASE
        )
    }


def now_text() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive integer") from exc
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def _nonempty_text(value: str) -> str:
    normalized = value.strip()
    if not normalized:
        raise argparse.ArgumentTypeError("must not be empty")
    return normalized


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
        if _similar_goal(goal, str(old["goal"])):
            similar = True
    return None, similar


def _active_registration_records(root: Path) -> tuple[list[dict[str, Any]], list[str]]:
    """Read run guard owners without making a damaged registry a claim outage."""
    roots, uncertain = _recent_guard_roots(root)
    records: list[dict[str, Any]] = []
    warnings: list[str] = []
    if uncertain:
        warnings.append(f"run guard directory unreadable or unsafe: {root}")

    def scan_root(guard_root: Path) -> tuple[list[dict[str, Any]], list[str]]:
        found: list[dict[str, Any]] = []
        root_warnings: list[str] = []
        try:
            with os.scandir(guard_root) as directory_entries:
                entries = list(directory_entries)
        except OSError as exc:
            return found, [f"cannot read run guard directory {guard_root}: {exc}"]
        for entry in entries:
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            directory = Path(entry.path)
            owner_path = directory / "owner.json"
            if (directory / "RELEASED").exists():
                continue
            done_path = directory / "DONE"
            try:
                if done_path.is_file() and not done_path.is_symlink():
                    done: Any = json.loads(done_path.read_text(encoding="utf-8"))
                    if (
                        isinstance(done, dict)
                        and norm(str(cast(dict[str, Any], done).get("code", "")))
                        == norm(directory.name)
                        and cast(dict[str, Any], done).get("outcome")
                        in {"COMPLETED", "PARTIAL", "BLOCKED", "FAILED"}
                    ):
                        continue
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                pass
            try:
                if not owner_path.exists():
                    continue
                if owner_path.is_symlink() or not stat.S_ISREG(owner_path.lstat().st_mode):
                    raise OSError("owner.json is not a regular file")
                loaded_owner: Any = json.loads(owner_path.read_text(encoding="utf-8"))
                if not isinstance(loaded_owner, dict):
                    raise ValueError("owner.json is not an object")
                owner = cast(dict[str, Any], loaded_owner)
                timestamp = owner.get("created_at")
                created = datetime.fromisoformat(timestamp) if isinstance(timestamp, str) else None
                if created is None or created.tzinfo is None:
                    raise ValueError("owner.json has no timezone aware created_at")
                outcome: str | None = None
                if done_path.exists():
                    done: Any = json.loads(done_path.read_text(encoding="utf-8"))
                    done_record = cast(dict[str, Any], done) if isinstance(done, dict) else {}
                    if done_record.get("code") == owner.get("code"):
                        outcome = str(done_record.get("outcome", "UNKNOWN"))
                    else:
                        outcome = "UNKNOWN"
                if outcome in {"COMPLETED", "PARTIAL", "BLOCKED", "FAILED"}:
                    continue
                item: dict[str, Any] = dict(owner)
                item["_status"] = "可接續" if outcome in {"ABORTED", "INTERRUPTED"} else "執行中"
                item["_path"] = str(owner_path)
                found.append(item)
            except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                root_warnings.append(f"cannot read run guard registration {owner_path}: {exc}")
        return found, root_warnings

    if roots:
        with ThreadPoolExecutor(max_workers=min(8, len(roots))) as executor:
            for found, root_warnings in executor.map(scan_root, roots):
                records.extend(found)
                warnings.extend(root_warnings)
    return records, warnings


def _draft_fields(args: argparse.Namespace) -> tuple[list[int], list[str], list[str]]:
    prs = list(args.pr or [])
    continues = list(args.continues or [])
    touches = list(args.touches or [])
    if not args.draft:
        return prs, continues, touches
    draft_path = Path(args.draft)
    if not draft_path.is_absolute() and args.draft_root:
        draft_path = args.draft_root / draft_path
    try:
        text = draft_path.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"WARNING=cannot read draft {draft_path}: {exc}", file=sys.stderr)
        return prs, continues, touches
    if not continues:
        continues.extend(re.findall(r"(?<![\w-])--continue-of\s+([A-Za-z0-9_-]+)", text))
    if not prs:
        prs.extend(int(value) for value in re.findall(r"(?<![\w-])--pr\s+(\d+)", text))
    if not getattr(args, "goal", None):
        goals = re.findall(r"(?<![\w-])--goal\s+([A-Za-z0-9_-]+)", text)
        if goals:
            args.topic = ["|".join((*args.topic[0].split("|", 2)[:2], goals[0]))]
    return prs, continues, touches


def _overlap_fields(
    code: str,
    recipient: str,
    goal: str,
    prs: list[int],
    continues: list[str],
    touches: list[str],
    claims: list[tuple[Path, dict[str, Any]]],
    registrations: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    blocking: list[dict[str, Any]] = []
    touching: list[dict[str, Any]] = []
    now = datetime.now(UTC)
    for _, record in claims:
        old = _active(record, None)
        if old is None:
            continue
        old_time = datetime.fromisoformat(str(old.get("time", "")))
        if now - old_time > timedelta(hours=24):
            continue
        old_pr_value = old.get("pr", [])
        old_prs: list[Any] = (
            cast(list[Any], old_pr_value)
            if isinstance(old_pr_value, list)
            else [old_pr_value]
        )
        same_pr = bool(set(prs) & {int(x) for x in old_prs if str(x).isdigit()})
        same_parent = bool(
            {norm(x) for x in continues}
            & {norm(str(x)) for x in old.get("continues", [])}
        )
        if same_pr or same_parent:
            blocking.append(old)
        if set(touches) & set(old.get("touches", [])):
            touching.append(old)
        old_subject = " ".join(
            (str(old.get("code", "")), str(old.get("recipient", "")), str(old.get("goal", "")))
        )
        new_subject = " ".join((code, recipient, goal))
        same_predecessor = bool(
            _predecessor_mentions(new_subject) & _predecessor_mentions(old_subject)
            or norm(code) in _predecessor_mentions(old_subject)
            or norm(str(old.get("code", ""))) in _predecessor_mentions(new_subject)
        )
        if same_predecessor:
            blocking.append(old)
        if _similar_goal(goal, str(old.get("goal", ""))) or _shared_anchor(
            new_subject, old_subject
        ):
            touching.append(old)
    for old in registrations:
        if norm(str(old.get("code", ""))) == norm(code):
            continue
        same_pr = bool(prs and old.get("pr") in prs)
        same_parent = bool(
            continues
            and norm(str(old.get("continued_from", ""))) in {norm(x) for x in continues}
        )
        if same_pr or same_parent:
            blocking.append({
                "code": old.get("code", "UNKNOWN"), "claimant": "run guard",
                "time": old.get("created_at", "UNKNOWN"), "draft": old.get("_path"),
                "_status": old.get("_status", "執行中"),
            })
        old_subject = " ".join(
            (str(old.get("code", "")), str(old.get("goal_raw", old.get("goal", ""))))
        )
        new_subject = " ".join((code, goal))
        if (
            _predecessor_mentions(new_subject) & _predecessor_mentions(old_subject)
            or norm(code) in _predecessor_mentions(old_subject)
            or norm(str(old.get("code", ""))) in _predecessor_mentions(new_subject)
        ):
            blocking.append({
                "code": old.get("code", "UNKNOWN"), "claimant": "run guard",
                "time": old.get("created_at", "UNKNOWN"), "draft": old.get("_path"),
                "_status": old.get("_status", "執行中"),
            })
        if _similar_goal(goal, str(old.get("goal_raw", old.get("goal", "")))) or _shared_anchor(
            new_subject, old_subject
        ):
            touching.append({
                "code": old.get("code", "UNKNOWN"), "claimant": "run guard",
                "time": old.get("created_at", "UNKNOWN"), "draft": old.get("_path"),
                "_status": old.get("_status", "執行中"),
            })
    def unique(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return list(
            {(str(row.get("code")), str(row.get("time"))): row for row in rows}.values()
        )

    return unique(blocking), unique(touching)


def claim(args: argparse.Namespace) -> int:
    root = args.root
    root.mkdir(parents=True, exist_ok=True)
    prs, continues, touches = _draft_fields(args)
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
            registrations, warnings = _active_registration_records(args.run_guard_root)
            for warning in warnings:
                print(f"WARNING={warning}", file=sys.stderr)
            blocking, overlaps = _overlap_fields(
            code, recipient, goal, prs, continues, touches, records, registrations
            )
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
            if blocking and not args.confirm_distinct:
                for old in blocking:
                    print(
                        f"BLOCKED_FIELD code={old.get('code')} claimant={old.get('claimant')} "
                        f"time={old.get('time')} draft={old.get('draft')} "
                        f"status={old.get('_status', '認領中')}"
                    )
                fcntl.flock(lock, fcntl.LOCK_UN)
                return 4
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
                "pr": prs,
                "continues": continues,
                "touches": touches,
                "confirm_distinct": args.confirm_distinct,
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
                + (
                    f" WARNING=overlap:{','.join(str(x.get('code')) for x in overlaps)}"
                    if overlaps
                    else ""
                )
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


def _recent_guard_roots(root: Path) -> tuple[list[Path], bool]:
    roots, uncertain = _guard_roots(root)
    dated: dict[Path, date] = {}
    for path in roots:
        match = re.fullmatch(r"run-guard-(\d{4})-?(\d{2})-?(\d{2})", path.name)
        if match is None:
            continue
        try:
            dated[path] = date(*(int(value) for value in match.groups()))
        except ValueError:
            uncertain = True
    if not dated:
        return roots, uncertain
    cutoff = max(dated.values()) - timedelta(days=6)
    return [path for path in roots if path not in dated or dated[path] >= cutoff], uncertain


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


# A run-guard code is one ASCII word; the function definition, options such as
# --finish, and Chinese prose after msa_start are not codes.
_START_COMMAND = re.compile(
    r"""(?<![\w-])msa_start\s+["']?(?P<code>[A-Za-z0-9][A-Za-z0-9_-]*)(?![^\s"'`])"""
)


def _draft_code(path: Path | None) -> str | None:
    if path is None:
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    # Treat draft text strictly as data. Drafts explain in prose how to run
    # msa_start before they show the command, so a line that starts with the
    # command wins over a complete command quoted inside a sentence.
    quoted: str | None = None
    for line in text.splitlines():
        if "msa_start" not in line or "--check-only" in line:
            continue
        command = line.strip().strip("`").strip()
        if (match := _START_COMMAND.match(command)) is not None:
            return match.group("code")
        if (
            quoted is None
            and "--goal" in command
            and (match := _START_COMMAND.search(command)) is not None
        ):
            quoted = match.group("code")
    return quoted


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
    registrations, registration_warnings = _active_registration_records(args.run_guard_root)
    registration_by_token: dict[str, list[dict[str, Any]]] = {}
    registration_by_pr: dict[int, list[dict[str, Any]]] = {}
    registration_by_parent: dict[str, list[dict[str, Any]]] = {}
    registration_by_code: dict[str, list[dict[str, Any]]] = {}
    for candidate in registrations:
        candidate_goal = str(candidate.get("goal_raw", candidate.get("goal", "")))
        for token in _goal_tokens(candidate_goal):
            registration_by_token.setdefault(token, []).append(candidate)
        candidate_pr = candidate.get("pr")
        if isinstance(candidate_pr, int):
            registration_by_pr.setdefault(candidate_pr, []).append(candidate)
        parent = candidate.get("continued_from")
        if isinstance(parent, str) and parent:
            registration_by_parent.setdefault(norm(parent), []).append(candidate)
        registration_by_code.setdefault(norm(str(candidate.get("code", ""))), []).append(candidate)
    for warning in registration_warnings:
        print(f"WARNING={warning}", file=sys.stderr)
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
        overlaps: list[str] = []
        for candidate in rows:
            if candidate is e:
                continue
            same_pr = bool(set(e.get("pr", [])) & set(candidate.get("pr", [])))
            same_parent = bool(
                {norm(str(x)) for x in e.get("continues", [])}
                & {norm(str(x)) for x in candidate.get("continues", [])}
            )
            same_touch = bool(set(e.get("touches", [])) & set(candidate.get("touches", [])))
            if (
                same_pr
                or same_parent
                or same_touch
                or _similar_goal(str(e.get("goal", "")), str(candidate.get("goal", "")))
            ):
                overlaps.append(str(candidate.get("code", "")))
        subject = " ".join(
            (str(e.get("code", "")), str(e.get("recipient", "")), str(e.get("goal", "")))
        )
        subject_predecessors = _predecessor_mentions(subject)
        candidates_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        for token in _goal_tokens(str(e.get("goal", ""))):
            for candidate in registration_by_token.get(token, []):
                key = (str(candidate.get("code")), str(candidate.get("created_at")))
                candidates_by_key[key] = candidate
        for candidate_pr in e.get("pr", []):
            for candidate in registration_by_pr.get(candidate_pr, []):
                key = (str(candidate.get("code")), str(candidate.get("created_at")))
                candidates_by_key[key] = candidate
        for parent in e.get("continues", []):
            for candidate in registration_by_parent.get(norm(str(parent)), []):
                key = (str(candidate.get("code")), str(candidate.get("created_at")))
                candidates_by_key[key] = candidate
        for predecessor in subject_predecessors:
            for candidate in registration_by_code.get(predecessor, []):
                key = (str(candidate.get("code")), str(candidate.get("created_at")))
                candidates_by_key[key] = candidate
        current_code = norm(str(e.get("code", "")))
        for candidate in candidates_by_key.values():
            candidate_code = norm(str(candidate.get("code", "")))
            if candidate_code == current_code:
                continue
            other_subject = " ".join(
                (
                    str(candidate.get("code", "")),
                    str(candidate.get("goal_raw", candidate.get("goal", ""))),
                )
            )
            same_pr = bool(e.get("pr") and candidate.get("pr") in e["pr"])
            same_parent = bool(
                e.get("continues")
                and norm(str(candidate.get("continued_from", "")))
                in {norm(str(value)) for value in e["continues"]}
            )
            same_predecessor = bool(
                subject_predecessors & _predecessor_mentions(other_subject)
                or candidate_code in subject_predecessors
                or current_code in _predecessor_mentions(other_subject)
            )
            if (
                same_pr
                or same_parent
                or same_predecessor
                or _similar_goal(
                    str(e.get("goal", "")),
                    str(candidate.get("goal_raw", candidate.get("goal", ""))),
                )
                or _shared_anchor(subject, other_subject)
            ):
                overlaps.append(str(candidate.get("code", "")))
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
                    f"overlap={','.join(overlaps) if overlaps else '-'}",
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
    c.add_argument("--pr", type=_positive_int, action="append")
    c.add_argument("--continues", type=_nonempty_text, action="append")
    c.add_argument("--touches", type=_nonempty_text, action="append")
    c.add_argument("--confirm-distinct", type=_nonempty_text)
    c.add_argument("--goal")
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
