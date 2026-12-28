"""Reject incomplete acceptance titles once a pull request is ready for review."""

from __future__ import annotations

import os
import re
import unicodedata

INCOMPLETE_ACCEPTANCE_MARKER = "驗收未完成"
ACCEPTANCE_STATUS_PREFIX = "驗收狀態"
_STATUS_TOKEN = re.compile(
    r"(?P<item>K[1-9][0-9]{0,2})=(?P<status>[A-Z][A-Z_]*)"
    r"(?P<optional>\(非必過\))?"
)


def _acceptance_status_errors(body: str) -> tuple[bool, list[str]]:
    """Return whether a status line exists and any issues it contains."""
    lines = [
        (line_number, unicodedata.normalize("NFKC", line).strip())
        for line_number, line in enumerate(body.splitlines(), start=1)
    ]
    status_lines = [
        (line_number, line.split(":", maxsplit=1)[1].strip())
        for line_number, line in lines
        if re.match(rf"^{re.escape(ACCEPTANCE_STATUS_PREFIX)}\s*:", line)
    ]
    if not status_lines:
        return False, []

    errors: list[str] = []
    if len(status_lines) != 1:
        line_numbers = ", ".join(str(line_number) for line_number, _ in status_lines)
        return True, [f"multiple 驗收狀態 lines at lines {line_numbers}"]

    line_number, value = status_lines[0]
    tokens = value.split()
    if not tokens:
        return True, [f"empty 驗收狀態 line at line {line_number}"]

    items: list[tuple[str, str, bool]] = []
    invalid_positions: list[str] = []
    for position, token in enumerate(tokens, start=1):
        match = _STATUS_TOKEN.fullmatch(token)
        if match is None:
            invalid_positions.append(str(position))
            continue
        items.append(
            (
                match.group("item"),
                match.group("status"),
                match.group("optional") is not None,
            )
        )
    if invalid_positions:
        errors.append(
            f"invalid token position(s) {', '.join(invalid_positions)} "
            f"on 驗收狀態 line {line_number}"
        )
    if not items:
        return True, errors or [f"no acceptance items on line {line_number}"]

    counts: dict[str, int] = {}
    for item, _, _ in items:
        counts[item] = counts.get(item, 0) + 1
    duplicates = sorted(item for item, count in counts.items() if count > 1)
    if duplicates:
        errors.append(f"duplicate item(s): {', '.join(duplicates)}")

    item_numbers = sorted({int(item[1:]) for item, _, _ in items})
    expected_numbers = list(range(1, item_numbers[-1] + 1))
    missing = sorted(set(expected_numbers) - set(item_numbers))
    if missing:
        errors.append("missing item(s): " + ", ".join(f"K{number}" for number in missing))

    required_items = [(item, status) for item, status, optional in items if not optional]
    if not required_items:
        errors.append("at least one required item is needed")
    failing = sorted({item for item, status in required_items if status != "PASS"})
    if failing:
        errors.append("required item(s) not PASS: " + ", ".join(failing))

    return True, errors


def main() -> int:
    """Check the title marker and an optional structured acceptance status line."""
    title = os.environ.get("PR_TITLE", "")
    is_draft = os.environ.get("PR_DRAFT", "").casefold() == "true"
    body = os.environ.get("PR_BODY", "")
    exit_code = 0

    if INCOMPLETE_ACCEPTANCE_MARKER in title and not is_draft:
        print("PR title contains '驗收未完成'; acceptance is not complete.")
        exit_code = 1
    elif INCOMPLETE_ACCEPTANCE_MARKER in title:
        print("Draft PR title marks acceptance as incomplete.")
    else:
        print("PR title does not contain '驗收未完成'.")

    has_status_line, status_errors = _acceptance_status_errors(body)
    if not has_status_line:
        print("Reminder: PR body has no structured 驗收狀態 line; existing PRs remain unaffected.")
    elif status_errors and is_draft:
        print("Draft PR acceptance status is pending: " + "; ".join(status_errors) + ".")
    elif status_errors:
        print("Acceptance status failed: " + "; ".join(status_errors) + ".")
        exit_code = 1
    else:
        print("Acceptance status line passes.")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
