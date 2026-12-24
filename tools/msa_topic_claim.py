#!/usr/bin/env python3
"""Atomically claim planner topics in shared scratch storage."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import re
import sys
import unicodedata
from datetime import UTC, datetime, timedelta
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


def execution_statuses(root: Path, codes: set[str]) -> dict[str, str]:
    statuses: dict[str, str] = {}
    for code in codes:
        slug = re.sub(r"\s+", "-", norm(code))
        if root.name.startswith("run-guard-"):
            candidates = root.glob(f"{slug}*/owner.json")
        else:
            candidates = root.glob(f"run-guard-*/{slug}*/owner.json")
        for owner_path in candidates:
            try:
                owner: Any = json.loads(owner_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(owner, dict):
                owner_record = cast(dict[str, Any], owner)
                if norm(str(owner_record.get("code", ""))) == norm(code):
                    statuses[norm(code)] = (
                        "finished" if owner_path.with_name("DONE").is_file() else "registered"
                    )
                    break
    return statuses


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
    statuses = execution_statuses(args.run_guard_root, {str(row["code"]) for row in rows})
    for e in sorted(rows, key=lambda x: (x["time"], x["code"])):
        draft = e.get("draft")
        has_draft = bool(draft and args.draft_root and (args.draft_root / draft).is_file())
        print(
            " | ".join(
                (
                    str(e["code"]),
                    str(e["claimant"]),
                    str(e["time"]),
                    str(e["recipient"]),
                    str(e["goal"]),
                    f"draft={'yes' if has_draft else 'no'}",
                    f"run={statuses.get(norm(str(e['code'])), 'not-registered')}",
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
        header = body.splitlines()[0]
        stamp = re.search(r"2026-\d\d-\d\d \d\d:\d\d", header)
        if stamp and not ("12-24 16:11" <= stamp.group()[5:] <= "12-24 16:16"):
            continue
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
    list_cmd.set_defaults(run=listing)
    i = sub.add_parser("import-preview")
    i.add_argument("readme", type=Path)
    i.set_defaults(run=preview)
    return p


if __name__ == "__main__":
    ns = parser().parse_args()
    raise SystemExit(ns.run(ns))
