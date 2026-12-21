"""Validate the machine-readable header at the start of a task summary."""

from __future__ import annotations

import json
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Final

FIELDS: Final[tuple[str, ...]] = (
    "STATUS",
    "repo",
    "code",
    "revision",
    "observed_at",
    "CHANGED",
    "VERIFIED",
    "NOT RUN",
    "NEXT",
)
STATUS_VALUES: Final[frozenset[str]] = frozenset(
    {"REPORTED", "PASS", "PARTIAL", "BLOCKED", "FAILED", "UNKNOWN"}
)
FIELD_PATTERNS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = tuple(
    (
        field,
        re.compile(
            rf"^[ \t]*{r'NEXT(?:[ \t]+STEP)?' if field == 'NEXT' else re.escape(field)}"
            rf"[ \t]*[:\uFF1A][ \t]*(.*?)[ \t]*$",
            re.IGNORECASE,
        ),
    )
    for field in FIELDS
)
BULLETED_FIELD = re.compile(
    r"^[ \t]*(?:[-*+•]|\d+[.)])[ \t]+"
    r"(?P<field>STATUS|repo|code|revision|observed_at|CHANGED|VERIFIED|NOT[ \t]+RUN|"
    r"NEXT(?:[ \t]+STEP)?)[ \t]*[:\uFF1A]",
    re.IGNORECASE,
)
REVISION = re.compile(r"[0-9a-fA-F]{7,40}\Z")


def _field_key(label: str) -> str:
    normalized = " ".join(label.upper().split())
    return "NEXT" if normalized == "NEXT STEP" else normalized


def _timestamp_is_valid(value: str) -> bool:
    if not value or "T" not in value.upper():
        return False
    timestamp = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(timestamp)
    except ValueError:
        return False
    return parsed.tzinfo is not None and parsed.utcoffset() is not None


def _header_lines(text: str) -> list[str]:
    lines: list[str] = []
    for line in text.splitlines():
        if not line.strip():
            break
        lines.append(line)
    return lines


def _validate(text: str) -> tuple[dict[str, object], int]:
    values: dict[str, list[str]] = {field: [] for field in FIELDS}
    violations: list[dict[str, str]] = []

    if not text.strip():
        return (
            {
                "ok": False,
                "missing_fields": list(FIELDS),
                "violations": [{"field": "file", "reason": "empty"}],
            },
            1,
        )

    for line in _header_lines(text):
        matched = False
        for field, pattern in FIELD_PATTERNS:
            match = pattern.fullmatch(line)
            if match is not None:
                values[field].append(match.group(1).strip())
                matched = True
                break
        if not matched:
            bullet_match = BULLETED_FIELD.match(line)
            if bullet_match is not None:
                violations.append(
                    {"field": _field_key(bullet_match.group("field")), "reason": "bullet_prefix"}
                )

    missing_fields = [field for field in FIELDS if not values[field]]
    for field in FIELDS:
        if len(values[field]) > 1:
            violations.append({"field": field, "reason": "duplicate"})
        elif values[field] and not values[field][0]:
            violations.append({"field": field, "reason": "empty_value"})

    status = values["STATUS"][0] if values["STATUS"] else ""
    status_parts = status.split(maxsplit=1)
    status_token = status_parts[0].upper() if status_parts else ""
    status_reason = status_parts[1].strip() if len(status_parts) == 2 else ""
    if status and status_token not in STATUS_VALUES:
        violations.append({"field": "STATUS", "reason": "unsupported_status"})
    if status_token in {"BLOCKED", "FAILED"} and not status_reason:
        violations.append({"field": "STATUS", "reason": "missing_reason"})
    if status_token in {"BLOCKED", "FAILED"} and (not values["NEXT"] or not values["NEXT"][0]):
        violations.append({"field": "NEXT", "reason": "required_for_status"})

    if values["revision"] and not REVISION.fullmatch(values["revision"][0]):
        violations.append({"field": "revision", "reason": "invalid_git_sha"})
    if values["observed_at"] and not _timestamp_is_valid(values["observed_at"][0]):
        violations.append({"field": "observed_at", "reason": "invalid_iso8601_timestamp"})

    diagnostic: dict[str, object] = {
        "ok": not missing_fields and not violations,
        "missing_fields": missing_fields,
        "violations": violations,
    }
    return diagnostic, 0 if diagnostic["ok"] else 1


def _emit(diagnostic: dict[str, object], exit_code: int) -> int:
    print(json.dumps(diagnostic, ensure_ascii=False, separators=(",", ":")))
    return exit_code


def _read_summary(path_text: str) -> tuple[str | None, str | None]:
    try:
        path = Path(path_text)
        if path.is_symlink():
            return None, "symlink"
        if not path.is_file():
            return None, "not_a_regular_file"
        return path.read_text(encoding="utf-8-sig"), None
    except (OSError, UnicodeError, ValueError):
        return None, "unreadable"


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if len(arguments) != 1 or arguments[0] in {"-h", "--help"}:
        return _emit(
            {
                "ok": False,
                "missing_fields": [],
                "violations": [{"field": "arguments", "reason": "expected_one_summary_path"}],
            },
            2,
        )

    text, error = _read_summary(arguments[0])
    if error is not None:
        return _emit(
            {
                "ok": False,
                "missing_fields": [],
                "violations": [{"field": "file", "reason": error}],
            },
            2,
        )
    assert text is not None
    diagnostic, exit_code = _validate(text)
    return _emit(diagnostic, exit_code)


if __name__ == "__main__":
    raise SystemExit(main())
