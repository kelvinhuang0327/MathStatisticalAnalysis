#!/usr/bin/env python3
"""Validate a task receipt's lifecycle state without modifying the filesystem."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import cast

VALID_STATES = frozenset({"COMPLETED", "IN_PROGRESS", "WAITING_ON_LEASE", "BLOCKED"})
BLOCKED_CATEGORIES = frozenset({"AUTH", "INPUT", "ENV", "TECH", "DATA", "DISK"})


def _result(valid: bool, status: str | None, violations: list[str]) -> dict[str, object]:
    return {"valid": valid, "status": status, "violations": violations}


def _validate_receipt(path: str) -> dict[str, object]:
    try:
        with Path(path).open("r", encoding="utf-8") as receipt_file:
            receipt = json.load(receipt_file)
    except FileNotFoundError:
        return _result(False, None, ["RECEIPT_NOT_FOUND"])
    except (OSError, RecursionError):
        return _result(False, None, ["RECEIPT_READ_ERROR"])
    except (json.JSONDecodeError, UnicodeError):
        return _result(False, None, ["INVALID_JSON"])

    if not isinstance(receipt, dict):
        return _result(False, None, ["RECEIPT_NOT_OBJECT"])
    receipt = cast(dict[str, object], receipt)

    state = receipt.get("task_lifecycle_state")
    status = state if isinstance(state, str) else None
    if status not in VALID_STATES:
        return _result(False, status, ["INVALID_TASK_LIFECYCLE_STATE"])

    if status != "BLOCKED":
        return _result(True, status, [])

    violations: list[str] = []
    category = receipt.get("blocked_category")
    if not isinstance(category, str) or category not in BLOCKED_CATEGORIES:
        violations.append("INVALID_BLOCKED_CATEGORY")

    blocker = receipt.get("current_blocker")
    if not isinstance(blocker, str) or not blocker.strip():
        violations.append("INVALID_CURRENT_BLOCKER")

    condition = receipt.get("unblock_condition")
    if not isinstance(condition, str) or not condition.strip():
        violations.append("INVALID_UNBLOCK_CONDITION")

    return _result(not violations, status, violations)


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if len(arguments) != 1 or arguments[0].startswith("-"):
        result = _result(False, None, ["INVALID_CLI_ARGS"])
    else:
        result = _validate_receipt(arguments[0])

    sys.stdout.write(json.dumps(result) + "\n")
    return 0 if result["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
