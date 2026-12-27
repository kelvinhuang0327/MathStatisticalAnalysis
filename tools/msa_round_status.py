#!/usr/bin/env python3
"""Read-only status report for next-round task prompts and their local artifacts."""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import unicodedata
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, cast


def _inferred_done(path: Path, owner: dict[str, object]) -> bool:
    """Use the run guard's single source of truth for merged-branch inference."""
    module_name = f"{__package__}.msa_run_guard" if __package__ else "msa_run_guard"
    guard = importlib.import_module(module_name)
    checker = cast(
        Callable[[Path, dict[str, object]], bool], guard.inferred_done_for_status
    )
    return checker(path, owner)


_START = re.compile(r"(?<![\w./-])msa_start[ \t]+")
_START_OPTIONS = ("--goal", "--branch", "--output-root", "--pr", "--continue-of", "--check-only")
_DATE_DIR = re.compile(r"(?:\d{8}|\d{4}-\d{2}-\d{2})")
_CODE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")
_SHA256 = re.compile(r"[0-9a-fA-F]{64}\Z")
_STATUS_LINE = re.compile(r"\bSTATUS\s*[:\uFF1A]\s*(.*)", re.IGNORECASE)
_MAX_EVIDENCE_BYTES = 1024 * 1024


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject repeated keys instead of silently accepting the last value."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _valid_date(value: str) -> bool:
    fmt = "%Y%m%d" if len(value) == 8 else "%Y-%m-%d"
    try:
        datetime.strptime(value, fmt)
    except ValueError:
        return False
    return True


def find_scratch_root(path: Path) -> Path:
    """Find the .task-data/_scratch containing an input prompt."""
    resolved = path.resolve(strict=True)
    for candidate in (resolved, *resolved.parents):
        if candidate.name == "_scratch" and candidate.parent.name == ".task-data":
            return candidate
    raise ValueError(f"input is not beneath .task-data/_scratch: {path}")


def _command_text(line: str, start: int) -> str:
    """Read one command without interpreting or executing its shell syntax."""
    quote: str | None = None
    escaped = False
    end = len(line)
    index = start
    while index < len(line):
        char = line[index]
        if escaped:
            escaped = False
        elif char == "\\" and quote != "'":
            escaped = True
        elif quote is not None:
            if char == quote:
                quote = None
        elif char in {"'", '"'}:
            quote = char
        elif char in {";", "|"} or (
            char == "&" and index + 1 < len(line) and line[index + 1] == "&"
        ):
            end = index
            break
        index += 1
    command = line[start:end].strip()
    if command.endswith("\\"):
        command = command[:-1].rstrip()
    return command


def _parse_invocation(command: str, line_number: int) -> dict[str, Any]:
    result: dict[str, Any] = {
        "line": line_number,
        "code": None,
        "goal": None,
        "branch": None,
        "output_root": None,
        "pr": None,
        "continued_from": None,
        "check_only": False,
        "parse_errors": [],
    }
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError as exc:
        result["parse_errors"].append(f"cannot parse msa_start arguments: {exc}")
        return result
    if not tokens:
        result["parse_errors"].append("msa_start has no arguments")
        return result
    result["code"] = tokens[0]
    positions = {
        "--goal": "goal",
        "--branch": "branch",
        "--output-root": "output_root",
        "--pr": "pr",
        "--continue-of": "continued_from",
    }
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token == "--check-only" or token.startswith("--check-only\uff08"):
            result["check_only"] = True
            index += 1
            continue
        matched = False
        for option, field in positions.items():
            if token == option:
                if index + 1 >= len(tokens) or tokens[index + 1].startswith("--"):
                    result["parse_errors"].append(f"{option} has no value")
                    index += 1
                else:
                    value = tokens[index + 1]
                    if result[field] is not None and result[field] != value:
                        result["parse_errors"].append(f"multiple conflicting {option} values")
                    elif field == "pr" and value.isdecimal():
                        result[field] = int(value)
                    else:
                        result[field] = value
                    index += 2
                matched = True
                break
            if token.startswith(option + "="):
                value = token[len(option) + 1 :]
                if not value:
                    result["parse_errors"].append(f"{option} has no value")
                elif result[field] is not None and result[field] != value:
                    result["parse_errors"].append(f"multiple conflicting {option} values")
                elif field == "pr" and value.isdecimal():
                    result[field] = int(value)
                else:
                    result[field] = value
                index += 1
                matched = True
                break
        if not matched:
            index += 1
    return result


def _parse_invocations(prompt_text: str) -> list[dict[str, Any]]:
    """Parse msa_start argument lists without interpreting or executing shell syntax."""
    invocations: list[dict[str, Any]] = []
    for line_number, line in enumerate(prompt_text.splitlines(), start=1):
        matches = list(_START.finditer(line))
        for match in matches:
            prefix = line[: match.start()].rstrip()
            if prefix and not prefix.endswith((";", "|", "&&", "||")):
                continue
            command = _command_text(line, match.end())
            try:
                tokens = shlex.split(command, posix=True)
            except ValueError:
                continue
            if len(tokens) < 2 or not any(
                tokens[1] == option or tokens[1].startswith(option + "=")
                for option in _START_OPTIONS
            ):
                continue
            invocation = _parse_invocation(command, line_number)
            code = invocation.get("code")
            # Management forms such as `msa_start --finish CODE` have no
            # task code at the first position and are not starts.
            if isinstance(code, str) and _CODE.fullmatch(code):
                invocations.append(invocation)
    return invocations


def parse_formal_invocations(prompt_text: str) -> list[dict[str, Any]]:
    """Return actual (non-check-only) msa_start calls found in the prompt."""
    return [item for item in _parse_invocations(prompt_text) if not item["check_only"]]


def parse_preview_invocations(prompt_text: str) -> list[dict[str, Any]]:
    """Return check-only calls, which are not claims by themselves."""
    return [item for item in _parse_invocations(prompt_text) if item["check_only"]]


def _normalize_goal(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return re.sub(r"[^a-z0-9]+", "-", normalized).strip("-")


def _date_folder(name: str) -> bool:
    return bool(_DATE_DIR.fullmatch(name)) and _valid_date(name)


def _owner_records(scratch_root: Path, code: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    try:
        guard_dirs = sorted(scratch_root.iterdir(), key=lambda item: item.name)
    except OSError as exc:
        return [{"path": str(scratch_root), "owner": None, "error": str(exc)}]
    for guard_dir in guard_dirs:
        if (
            not guard_dir.name.startswith("run-guard-")
            or not _date_folder(guard_dir.name.removeprefix("run-guard-"))
            or guard_dir.is_symlink()
            or not guard_dir.is_dir()
        ):
            continue
        code_dir = guard_dir / code
        owner_path = code_dir / "owner.json"
        if code_dir.is_symlink() or not code_dir.is_dir():
            continue
        if not owner_path.exists() and not owner_path.is_symlink():
            continue
        if owner_path.is_symlink() or not owner_path.is_file():
            records.append(
                {
                    "path": str(owner_path),
                    "owner": None,
                    "error": "owner.json is not a regular file",
                }
            )
            continue
        try:
            owner = json.loads(
                owner_path.read_bytes().decode("utf-8"), object_pairs_hook=_unique_json_object
            )
        except (OSError, UnicodeError, ValueError):
            records.append(
                {
                    "path": str(owner_path),
                    "owner": None,
                    "error": "owner.json is unreadable or invalid",
                }
            )
            continue
        if not isinstance(owner, dict):
            records.append(
                {"path": str(owner_path), "owner": None, "error": "owner.json is not an object"}
            )
            continue
        owner_object = cast(dict[str, Any], owner)
        record: dict[str, Any] = {"path": str(owner_path), "owner": owner_object}
        if owner_object.get("code") != code:
            record["error"] = "owner.json code does not match its directory"
        records.append(record)
    return records


def _completion_record(scratch_root: Path, code: str) -> dict[str, Any]:
    """Read the single run-guard DONE marker for a code without changing it."""
    try:
        guard_dirs = sorted(scratch_root.iterdir(), key=lambda item: item.name)
    except OSError as exc:
        return {
            "status": "UNKNOWN",
            "code": code,
            "finished_at": None,
            "outcome": None,
            "reason": None,
            "result": None,
            "path": None,
            "error": f"cannot scan run-guard records: {exc}",
        }
    done_paths: list[Path] = []
    for guard_dir in guard_dirs:
        if (
            not guard_dir.name.startswith("run-guard-")
            or not _date_folder(guard_dir.name.removeprefix("run-guard-"))
            or guard_dir.is_symlink()
            or not guard_dir.is_dir()
        ):
            continue
        task_dir = guard_dir / code
        if task_dir.is_symlink():
            return {
                "status": "UNKNOWN",
                "code": code,
                "finished_at": None,
                "outcome": None,
                "reason": None,
                "result": None,
                "path": str(task_dir / "DONE"),
                "error": "task directory is a symlink",
            }
        if not task_dir.is_dir():
            continue
        marker = task_dir / "DONE"
        try:
            marker.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            return {
                "status": "UNKNOWN",
                "code": code,
                "finished_at": None,
                "outcome": None,
                "reason": None,
                "result": None,
                "path": str(marker),
                "error": f"cannot inspect DONE record: {exc}",
            }
        done_paths.append(marker)
    if not done_paths:
        inferred = False
        inferred_owner_path: Path | None = None
        for guard_dir in guard_dirs:
            if (
                not guard_dir.name.startswith("run-guard-")
                or not _date_folder(guard_dir.name.removeprefix("run-guard-"))
                or guard_dir.is_symlink()
                or not guard_dir.is_dir()
            ):
                continue
            task_dir = guard_dir / code
            if task_dir.is_symlink() or not task_dir.is_dir():
                continue
            owner_path = task_dir / "owner.json"
            if not owner_path.is_file() or owner_path.is_symlink():
                continue
            try:
                owner = json.loads(
                    owner_path.read_text(encoding="utf-8"), object_pairs_hook=_unique_json_object
                )
            except (OSError, UnicodeError, ValueError):
                continue
            if isinstance(owner, dict) and _inferred_done(
                task_dir, cast(dict[str, object], owner)
            ):
                inferred = True
                inferred_owner_path = owner_path
                break
        return {
            "status": "MERGED_NO_DONE" if inferred else "NOT_FINISHED",
            "code": code,
            "finished_at": None,
            "outcome": None,
            "reason": "PR 已合併\uFF0C沒有結案紀錄" if inferred else "尚未結案 找不到 DONE 記錄",
            "result": None,
            "path": str(inferred_owner_path.parent / "DONE") if inferred_owner_path else None,
            "error": None,
        }
    if len(done_paths) != 1:
        return {
            "status": "UNKNOWN",
            "code": code,
            "finished_at": None,
            "outcome": None,
            "reason": None,
            "result": None,
            "path": None,
            "error": f"multiple DONE records found ({len(done_paths)})",
        }
    marker = done_paths[0]
    if marker.is_symlink() or not marker.is_file():
        error = "DONE is not a regular file"
    else:
        try:
            raw_record: Any = json.loads(
                marker.read_bytes().decode("utf-8"), object_pairs_hook=_unique_json_object
            )
        except (OSError, UnicodeError, ValueError):
            error = "DONE is unreadable or invalid"
        else:
            if not isinstance(raw_record, dict):
                error = "DONE is not an object"
            else:
                record = cast(dict[str, Any], raw_record)
                required = ("code", "finished_at", "outcome", "reason", "result")
                if any(not isinstance(record.get(field), str) for field in required):
                    error = "DONE is missing required string fields"
                elif record["code"] != code:
                    error = "DONE code does not match its directory"
                else:
                    return {
                        "status": "DONE",
                        "code": code,
                        "finished_at": record["finished_at"],
                        "outcome": record["outcome"],
                        "reason": record["reason"],
                        "result": record["result"],
                        "path": str(marker),
                        "error": None,
                    }
    return {
        "status": "UNKNOWN",
        "code": code,
        "finished_at": None,
        "outcome": None,
        "reason": None,
        "result": None,
        "path": str(marker),
        "error": error,
    }


def _output_root_identity(value: Any, scratch_root: Path) -> tuple[str, str] | None:
    """Return the run-guard's lexical output-root identity without claiming it."""
    if not isinstance(value, str) or not value:
        return None
    supplied = Path(value)
    if not supplied.is_absolute() or ".." in supplied.parts:
        return None
    scratch = Path(os.path.abspath(os.fspath(scratch_root)))
    candidate = Path(os.path.abspath(os.fspath(supplied)))
    try:
        relative = candidate.relative_to(scratch)
    except ValueError:
        return None
    if not relative.parts:
        return None
    normalized = unicodedata.normalize("NFKC", relative.as_posix()).casefold()
    key = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return normalized, key


def _owner_matches(
    owner_record: dict[str, Any], invocation: dict[str, Any], scratch_root: Path
) -> bool:
    raw_owner = owner_record.get("owner")
    if not isinstance(raw_owner, dict) or "error" in owner_record:
        return False
    owner = cast(dict[str, Any], raw_owner)
    code = invocation.get("code")
    goal = invocation.get("goal")
    branch = invocation.get("branch")
    if not isinstance(code, str) or not isinstance(goal, str):
        return False
    if branch is None:
        output_root = invocation.get("output_root")
        identity = _output_root_identity(output_root, scratch_root)
        if identity is None:
            return False
        normalized, key = identity
        owner_key = owner.get("output_root_key")
        owner_normalized = owner.get("output_root_normalized")
        if (
            "branch" not in owner
            or owner.get("branch") is not None
            or not isinstance(owner_key, str)
            or not isinstance(owner_normalized, str)
            or not _SHA256.fullmatch(owner_key)
            or hashlib.sha256(owner_normalized.encode("utf-8")).hexdigest() != owner_key
        ):
            return False
        owner_goal = owner.get("goal_normalized")
        return (
            owner.get("code") == code
            and isinstance(owner_goal, str)
            and _normalize_goal(owner_goal) == _normalize_goal(goal)
            and "continued_from" in owner
            and owner.get("continued_from") == invocation.get("continued_from")
            and owner_normalized == normalized
            and owner_key == key
        )
    if not isinstance(branch, str):
        return False
    owner_goal = owner.get("goal_normalized")
    if not isinstance(owner_goal, str):
        owner_goal = owner.get("goal")
    if not isinstance(owner_goal, str):
        owner_goal = owner.get("goal_raw")
    output_root_matches = True
    if invocation.get("output_root") is not None:
        identity = _output_root_identity(invocation.get("output_root"), scratch_root)
        if identity is None:
            return False
        normalized, key = identity
        output_root_matches = (
            owner.get("output_root_normalized") == normalized
            and owner.get("output_root_key") == key
        )
    elif "output_root_normalized" in owner or "output_root_key" in owner:
        output_root_matches = False
    return (
        owner.get("code") == code
        and isinstance(owner_goal, str)
        and _normalize_goal(owner_goal) == _normalize_goal(goal)
        and owner.get("branch") == branch
        and "continued_from" in owner
        and owner.get("continued_from") == invocation.get("continued_from")
        and output_root_matches
    )


def _claim_evidence(
    invocation: dict[str, Any], owners: list[dict[str, Any]], scratch_root: Path
) -> dict[str, Any]:
    if invocation.get("parse_errors"):
        return {
            "status": "AMBIGUOUS",
            "basis": [],
            "reasons": ["msa_start arguments are conflicting or incomplete"],
        }
    if any("error" in owner for owner in owners):
        return {
            "status": "UNKNOWN",
            "basis": [],
            "reasons": ["owner record is missing, unreadable, or inconsistent"],
        }
    if len(owners) > 1:
        return {
            "status": "AMBIGUOUS",
            "basis": [item["path"] for item in owners],
            "reasons": [f"multiple owner records found ({len(owners)})"],
        }
    branch = invocation.get("branch")
    code = invocation.get("code")
    goal = invocation.get("goal")
    if (
        invocation.get("check_only") is True
        and branch is None
        and invocation.get("output_root") is None
        and invocation.get("pr") is None
        and invocation.get("continued_from") is None
        and isinstance(code, str)
        and _CODE.fullmatch(code)
        and isinstance(goal, str)
        and bool(goal.strip())
    ):
        if owners:
            return {
                "status": "UNKNOWN",
                "basis": [],
                "reasons": ["check-only invocation has no claim target to match the owner record"],
            }
        return {
            "status": "UNCLAIMED",
            "basis": [],
            "reasons": [
                "no owner record for check-only preview; UNCLAIMED does not authorize re-dispatch"
            ],
        }
    if branch is None:
        identity = _output_root_identity(invocation.get("output_root"), scratch_root)
        if identity is None:
            return {
                "status": "UNKNOWN",
                "basis": [],
                "reasons": [
                    "data-task claim requires a valid absolute --output-root under shared scratch"
                ],
            }
        if not owners:
            return {
                "status": "UNCLAIMED",
                "basis": [],
                "reasons": [
                    "no exact data-task owner match; UNCLAIMED does not authorize re-dispatch"
                ],
            }
        owner_record = owners[0]
        owner = owner_record.get("owner")
        if not isinstance(owner, dict):
            return {"status": "UNKNOWN", "basis": [], "reasons": ["owner record is incomplete"]}
        owner_object = cast(dict[str, Any], owner)
        required = (
            "code",
            "goal_normalized",
            "branch",
            "continued_from",
            "output_root_normalized",
            "output_root_key",
        )
        missing = [field for field in required if field not in owner_object]
        if missing:
            return {
                "status": "UNKNOWN",
                "basis": [],
                "reasons": [f"owner record is missing required fields: {', '.join(missing)}"],
            }
        owner_normalized = owner_object.get("output_root_normalized")
        owner_key = owner_object.get("output_root_key")
        if (
            owner_object.get("branch") is not None
            or not isinstance(owner_object.get("code"), str)
            or not isinstance(owner_object.get("goal_normalized"), str)
            or not owner_object.get("goal_normalized")
            or not (
                owner_object.get("continued_from") is None
                or isinstance(owner_object.get("continued_from"), str)
            )
            or not isinstance(owner_normalized, str)
            or not isinstance(owner_key, str)
            or not _SHA256.fullmatch(owner_key)
            or hashlib.sha256(owner_normalized.encode("utf-8")).hexdigest() != owner_key
        ):
            return {
                "status": "UNKNOWN",
                "basis": [],
                "reasons": ["owner data-task claim fields are malformed or inconsistent"],
            }
    matching = [owner for owner in owners if _owner_matches(owner, invocation, scratch_root)]
    if matching:
        return {
            "status": "CLAIMED",
            "basis": [matching[0]["path"]],
            "reasons": ["one exact owner record matches the task identity and claim target"],
        }
    reason = "no exact matching owner record"
    if owners:
        reason = "owner record differs; this does not authorize re-dispatch"
    return {"status": "UNCLAIMED", "basis": [], "reasons": [reason]}


def _summary_status(path: Path) -> tuple[str | None, str | None, str | None]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        return None, "summary.md", str(exc)
    for line in lines:
        match = _STATUS_LINE.search(line)
        if match:
            value = match.group(1).strip().strip("*` ")
            return value or None, "summary.md", None if value else "first STATUS line is empty"
    return None, "summary.md", "summary.md contains no STATUS line"


def _result_status(path: Path) -> tuple[str | None, str | None]:
    try:
        payload: Any = json.loads(
            path.read_bytes().decode("utf-8"), object_pairs_hook=_unique_json_object
        )
    except (OSError, UnicodeError, ValueError):
        return None, "result.json is unreadable or invalid"
    if not isinstance(payload, dict) or "status" not in payload:
        return None, "result.json has no top-level status field"
    payload_object = cast(dict[str, Any], payload)
    value: Any = payload_object["status"]
    if isinstance(value, (str, int, float, bool)):
        return str(value), None
    return None, "result.json status field is not scalar"


def _check_exit(check: dict[str, Any], *, require_errors: bool = False) -> bool | None:
    exit_values = [check[key] for key in ("exit", "final_exit") if key in check]
    if not exit_values or any(type(value) is not int for value in exit_values):
        exit_value: int | None = None
    elif len(set(exit_values)) != 1:
        exit_value = None
    else:
        exit_value = cast(int, exit_values[0])
    if any(type(value) is int and value != 0 for value in exit_values):
        return False
    invalid_count = False
    for key in ("passed", "failed", "skipped", "errors"):
        if key not in check:
            continue
        value = check[key]
        if type(value) is not int or value < 0:
            invalid_count = True
            continue
        if key in {"failed", "errors"} and value > 0:
            return False
    if invalid_count:
        return None
    if "passed" in check and check["passed"] == 0:
        return None
    if require_errors:
        errors = check.get("errors")
        if type(errors) is not int or errors < 0:
            return None
        if errors != 0:
            return False
    if exit_value == 0:
        return True
    return None


def _acceptance_status(payload: dict[str, Any]) -> tuple[str, list[str]]:
    acceptance = payload.get("acceptance")
    if not isinstance(acceptance, dict) or not acceptance:
        return "UNKNOWN", ["verification.json has no acceptance object"]

    entries = cast(dict[str, Any], acceptance)
    categories: dict[str, dict[str, Any]] = {}
    categories_required = (
        "focused_pytest",
        "pyright",
        "ruff_check",
        "ruff_format_check",
        "git_diff_check",
    )
    for category in categories_required:
        candidates: list[tuple[str, dict[str, Any]]] = []
        for key, value in entries.items():
            matches = (
                key.startswith("focused_pytest")
                if category == "focused_pytest"
                else key == category
            )
            if matches and isinstance(value, dict):
                candidates.append((key, cast(dict[str, Any], value)))
        if not candidates:
            continue
        final_candidates = [
            item
            for item in candidates
            if item[0] == f"{category}_final" or item[0].startswith(f"{category}_final_")
        ]
        if len(final_candidates) == 1:
            categories[category] = final_candidates[0][1]
        elif len(final_candidates) > 1 or len(candidates) > 1:
            categories[category] = {}
        else:
            categories[category] = candidates[0][1]

    reasons: list[str] = []
    if not categories:
        return "UNKNOWN", ["acceptance object has no recognized check fields"]
    results: list[bool | None] = []
    for category in categories_required:
        check = categories.get(category)
        if check is None:
            reasons.append(f"acceptance is missing {category}")
            results.append(None)
            continue
        check_result = _check_exit(check, require_errors=category == "pyright")
        if category == "focused_pytest" and not {"passed", "failed"}.issubset(check):
            passed = False if check_result is False else None
        else:
            passed = check_result
        results.append(passed)
        if passed is False:
            reasons.append(f"acceptance check failed: {category}")
        elif passed is None:
            reasons.append(f"acceptance check is incomplete: {category}")
    if False in results:
        return "FAIL", reasons
    if None in results:
        return "UNKNOWN", reasons
    return "PASS", ["all required acceptance fields report success"]


def _diagnostic_gaps(record: dict[str, Any], code: str) -> dict[str, Any]:
    """Describe named local evidence gaps without changing acceptance verdicts."""
    identity_fields = [field for field in ("task_code", "task_id") if field in record]
    identity_conflicts: list[str] = []
    identity_missing: list[str] = []
    if not identity_fields:
        identity_missing = ["task_code or task_id"]
    else:
        for field in identity_fields:
            value = record[field]
            if not isinstance(value, str) or _normalize_goal(value) != _normalize_goal(code):
                identity_conflicts.append(field)

    prompt_hash = record.get("prompt_sha256")
    prompt_hash_missing: list[str] = []
    prompt_hash_conflicts: list[str] = []
    if not isinstance(prompt_hash, str) or not _SHA256.fullmatch(prompt_hash):
        prompt_hash_missing = ["prompt_sha256"]

    acceptance = record.get("acceptance")
    acceptance_record: dict[str, Any] = (
        cast(dict[str, Any], acceptance) if isinstance(acceptance, dict) else {}
    )
    missing_fields: list[str] = []
    conflicting_fields: list[str] = []

    focused_candidates: list[tuple[str, dict[str, Any]]] = []
    for key, value in acceptance_record.items():
        if key.startswith("focused_pytest") and isinstance(value, dict):
            focused_candidates.append((key, cast(dict[str, Any], value)))
    focused_finals: list[tuple[str, dict[str, Any]]] = [
        item
        for item in focused_candidates
        if item[0] == "focused_pytest_final" or item[0].startswith("focused_pytest_final_")
    ]
    selected: tuple[str, dict[str, Any]] | None = None
    if len(focused_finals) == 1:
        selected = focused_finals[0]
    elif len(focused_finals) > 1 or len(focused_candidates) > 1:
        conflicting_fields.extend(f"acceptance.{key}" for key, _ in focused_candidates)
    elif focused_candidates:
        selected = focused_candidates[0]

    if selected is None:
        prefix = "acceptance.focused_pytest_final"
        missing_fields.extend(
            f"{prefix}.{field}" for field in ("exit", "passed", "failed", "skipped")
        )
        selected_name = None
        focused_exit_conflicts: list[str] = []
    else:
        selected_name, focused_check = selected
        prefix = f"acceptance.{selected_name}"
        for field in ("exit", "passed", "failed", "skipped"):
            if field not in focused_check or type(focused_check[field]) is not int:
                missing_fields.append(f"{prefix}.{field}")
        exits = [focused_check[key] for key in ("exit", "final_exit") if key in focused_check]
        focused_exit_conflicts = []
        if len(exits) > 1 and (
            any(type(value) is not int for value in exits) or len(set(exits)) != 1
        ):
            focused_exit_conflicts = [f"{prefix}.exit", f"{prefix}.final_exit"]
            conflicting_fields.extend(focused_exit_conflicts)

    for category, fields in (
        ("pyright", ("exit", "errors")),
        ("ruff_check", ("exit",)),
        ("ruff_format_check", ("exit",)),
        ("git_diff_check", ("exit",)),
    ):
        raw_check = acceptance_record.get(category)
        if not isinstance(raw_check, dict):
            missing_fields.append(f"acceptance.{category}")
            continue
        check = cast(dict[str, Any], raw_check)
        for field in fields:
            if field not in check or type(check[field]) is not int:
                missing_fields.append(f"acceptance.{category}.{field}")

    if isinstance(prompt_hash, str) and _SHA256.fullmatch(prompt_hash):
        # The caller adds the expected digest comparison, where the original bytes are available.
        prompt_hash_status = "PRESENT"
    else:
        prompt_hash_status = "MISSING_OR_INVALID"
    if identity_conflicts:
        identity_status = "CONFLICT"
    elif identity_missing:
        identity_status = "MISSING"
    else:
        identity_status = "PRESENT"
    return {
        "task_identity": {
            "status": identity_status,
            "missing_fields": identity_missing,
            "conflicting_fields": identity_conflicts,
        },
        "prompt_sha256": {
            "status": prompt_hash_status,
            "missing_fields": prompt_hash_missing,
            "conflicting_fields": prompt_hash_conflicts,
        },
        "focused_pytest": {
            "selected_field": selected_name,
            "missing_fields": [
                field for field in missing_fields if field.startswith("acceptance.focused_pytest")
            ],
            "conflicting_fields": focused_exit_conflicts
            or [
                field
                for field in conflicting_fields
                if field.startswith("acceptance.focused_pytest")
            ],
            "skipped_recorded": bool(
                selected is not None
                and type(selected[1].get("skipped")) is int
                and selected[1]["skipped"] >= 0
            ),
        },
        "acceptance": {
            "missing_fields": missing_fields,
            "conflicting_fields": conflicting_fields,
        },
    }


def _verification_evidence(
    path: Path,
    code: str,
    prompt_bytes: bytes,
    content: bytes | None = None,
    include_diagnostic_gaps: bool = False,
) -> dict[str, Any]:
    evidence: dict[str, Any] = {
        "source": str(path),
        "evidence_status": "UNKNOWN",
        "artifact_status": "PRESENT",
        "basis": ["verification.json"],
        "reasons": [],
    }
    if path.is_symlink() or not path.is_file():
        evidence["reasons"] = ["verification.json is not a regular file"]
        return evidence
    try:
        if content is None:
            if path.stat().st_size > _MAX_EVIDENCE_BYTES:
                evidence["reasons"] = ["verification.json exceeds the 1 MiB size limit"]
                return evidence
            raw = path.read_bytes()
        else:
            raw = content
        payload: Any = json.loads(raw, object_pairs_hook=_unique_json_object)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        evidence["reasons"] = [f"verification.json cannot be read: {exc}"]
        return evidence
    if not isinstance(payload, dict):
        evidence["reasons"] = ["verification.json is not a JSON object"]
        return evidence
    record = cast(dict[str, Any], payload)
    if include_diagnostic_gaps:
        gaps = _diagnostic_gaps(record, code)
        recorded_hash = record.get("prompt_sha256")
        if (
            isinstance(recorded_hash, str)
            and _SHA256.fullmatch(recorded_hash)
            and recorded_hash.lower() != hashlib.sha256(prompt_bytes).hexdigest()
        ):
            gaps["prompt_sha256"]["status"] = "CONFLICT"
            gaps["prompt_sha256"]["conflicting_fields"] = ["prompt_sha256"]
        evidence["diagnostic_gaps"] = gaps

    identities = [record[key] for key in ("task_code", "task_id") if key in record]
    if not identities:
        evidence["reasons"].append("verification.json is missing task_code and task_id")
        identity_status = "UNKNOWN"
    elif any(not isinstance(value, str) for value in identities):
        evidence["reasons"].append("verification task identity has an invalid type")
        identity_status = "UNKNOWN"
    elif any(_normalize_goal(value) != _normalize_goal(code) for value in identities):
        evidence["reasons"].append("verification task identity conflicts with the prompt code")
        identity_status = "AMBIGUOUS"
    else:
        identity_status = "PASS"

    prompt_hash = record.get("prompt_sha256")
    if not isinstance(prompt_hash, str) or not _SHA256.fullmatch(prompt_hash):
        evidence["reasons"].append("verification.json is missing a usable prompt_sha256")
        hash_status = "UNKNOWN"
    elif prompt_hash.lower() != hashlib.sha256(prompt_bytes).hexdigest():
        evidence["reasons"].append("verification prompt_sha256 does not match this prompt")
        hash_status = "AMBIGUOUS"
    else:
        hash_status = "PASS"

    acceptance_status, acceptance_reasons = _acceptance_status(record)
    evidence["reasons"].extend(acceptance_reasons)
    evidence["acceptance_status"] = acceptance_status
    if "status" in record and isinstance(record["status"], str):
        evidence["artifact_status"] = record["status"]
    if "task_code" in record:
        evidence["task_code"] = record["task_code"]
    if "task_id" in record:
        evidence["task_id"] = record["task_id"]
    if identity_status == "AMBIGUOUS" or hash_status == "AMBIGUOUS":
        evidence["evidence_status"] = "AMBIGUOUS"
    elif identity_status == "UNKNOWN" or hash_status == "UNKNOWN" or acceptance_status == "UNKNOWN":
        evidence["evidence_status"] = "UNKNOWN"
    else:
        evidence["evidence_status"] = acceptance_status
    return evidence


def _read_bound_file(path: Path, scratch_root: Path) -> bytes:
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError(f"evidence path must be absolute and normalized: {path}")
    scratch = scratch_root.resolve(strict=True)
    candidate = Path(os.path.abspath(path))
    if not candidate.is_relative_to(scratch):
        raise ValueError(f"evidence path must be beneath {scratch}")
    if scratch.is_symlink():
        raise ValueError(".task-data/_scratch must not be a symlink")
    current = scratch
    relative = candidate.relative_to(scratch)
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"evidence path contains a symlink: {current}")
    try:
        metadata = current.stat(follow_symlinks=False)
    except OSError as exc:
        raise ValueError(f"cannot stat evidence file {path}: {exc}") from exc
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError(f"evidence path must be a regular file: {path}")
    if metadata.st_size > _MAX_EVIDENCE_BYTES:
        raise ValueError(f"evidence file exceeds the 1 MiB size limit: {path}")
    try:
        content = current.read_bytes()
    except OSError as exc:
        raise ValueError(f"cannot read evidence file {path}: {exc}") from exc
    if len(content) > _MAX_EVIDENCE_BYTES:
        raise ValueError(f"evidence file exceeds the 1 MiB size limit: {path}")
    return content


def parse_evidence_bindings(
    raw_paths: list[str], raw_hashes: list[str], scratch_root: Path
) -> dict[str, dict[str, Any]]:
    paths: dict[str, Path] = {}
    hashes: dict[str, str] = {}
    for raw in raw_paths:
        code, separator, value = raw.partition("=")
        if not separator or not _CODE.fullmatch(code) or not value:
            raise ValueError("--evidence must use CODE=VALUE syntax")
        if code in paths:
            raise ValueError(f"duplicate --evidence key: {code}")
        path = Path(value)
        if not path.is_absolute():
            raise ValueError(f"--evidence path must be absolute: {value}")
        paths[code] = path
    for raw in raw_hashes:
        code, separator, value = raw.partition("=")
        if not separator or not _CODE.fullmatch(code) or not value:
            raise ValueError("--evidence-sha256 must use CODE=VALUE syntax")
        if code in hashes:
            raise ValueError(f"duplicate --evidence-sha256 key: {code}")
        if not _SHA256.fullmatch(value):
            raise ValueError(f"--evidence-sha256 must be a 64-digit SHA-256: {code}")
        hashes[code] = value.lower()
    if paths.keys() != hashes.keys():
        missing_hash = sorted(paths.keys() - hashes.keys())
        missing_path = sorted(hashes.keys() - paths.keys())
        raise ValueError(
            "evidence path/hash keys differ; "
            f"missing hashes={missing_hash}, missing paths={missing_path}"
        )
    bindings: dict[str, dict[str, Any]] = {}
    for code, path in paths.items():
        content = _read_bound_file(path, scratch_root)
        digest = hashlib.sha256(content).hexdigest()
        expected = hashes[code]
        if digest != expected:
            raise ValueError(
                f"evidence SHA-256 drift for {code}: expected {expected}, got {digest}"
            )
        bindings[code] = {"path": path, "sha256": digest, "content": content}
    return bindings


def _explicit_evidence(
    binding: dict[str, Any],
    code: str,
    prompt_bytes: bytes,
    include_diagnostic_gaps: bool = False,
) -> dict[str, Any]:
    path = cast(Path, binding["path"])
    content = cast(bytes, binding["content"])
    digest = cast(str, binding["sha256"])
    try:
        payload: Any = json.loads(content, object_pairs_hook=_unique_json_object)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        payload = None
    if isinstance(payload, dict):
        record = cast(dict[str, Any], payload)
        if any(key in record for key in ("task_code", "task_id", "prompt_sha256", "acceptance")):
            evidence = _verification_evidence(
                path,
                code,
                prompt_bytes,
                content=content,
                include_diagnostic_gaps=include_diagnostic_gaps,
            )
            evidence["external_sha256"] = digest
            evidence["basis"].append("external SHA-256 matches")
            return evidence
    artifact_status = "PRESENT"
    if isinstance(payload, dict):
        raw_status = cast(dict[str, Any], payload).get("status")
        if isinstance(raw_status, str):
            artifact_status = raw_status
    return {
        "source": str(path),
        "evidence_status": "UNKNOWN",
        "artifact_status": artifact_status,
        "external_sha256": digest,
        "basis": ["explicit code-to-path binding", "external SHA-256 matches"],
        "reasons": [
            "artifact is present, but it has no matching task identity, "
            "prompt hash, and acceptance record"
        ],
    }


def _aggregate_evidence(items: list[dict[str, Any]]) -> tuple[str, list[str]]:
    if not items:
        return "UNKNOWN", ["no local output or explicit evidence was found"]
    statuses = [item.get("evidence_status") for item in items]
    reasons = [reason for item in items for reason in item.get("reasons", [])]
    if len(items) > 1:
        return "AMBIGUOUS", [f"multiple evidence items found ({len(items)})", *reasons]
    if statuses[0] in {"PASS", "FAIL", "UNKNOWN", "AMBIGUOUS"}:
        return cast(str, statuses[0]), reasons
    return "UNKNOWN", [*reasons, "evidence status is not recognized"]


def _output_folders(scratch_root: Path, code: str) -> list[dict[str, Any]]:
    folders: list[dict[str, Any]] = []
    try:
        children = sorted(scratch_root.iterdir(), key=lambda item: item.name)
    except OSError as exc:
        return [{"path": str(scratch_root), "status": None, "error": str(exc)}]
    pattern = re.compile(rf"{re.escape(code)}-(\d{{8}})\Z")
    for child in children:
        match = pattern.fullmatch(child.name)
        if match is None or not _valid_date(match.group(1)):
            continue
        if child.is_symlink() or not child.is_dir():
            continue
        output: dict[str, Any] = {"path": str(child), "status": None, "status_source": None}
        summary = child / "summary.md"
        result_json = child / "result.json"
        summary_error: str | None = None
        if summary.is_file() and not summary.is_symlink():
            value, source, summary_error = _summary_status(summary)
            if value is not None:
                output["status"] = value
                output["status_source"] = source
            else:
                output["error"] = summary_error
        if output["status"] is None and result_json.is_file() and not result_json.is_symlink():
            value, error = _result_status(result_json)
            output["status"] = value
            output["status_source"] = "result.json" if value is not None else None
            if error is not None:
                output["error"] = error
        if output["status"] is None and "error" not in output:
            output["error"] = "no summary.md STATUS line or result.json status field"
        folders.append(output)
    return folders


def _output_evidence(
    scratch_root: Path,
    code: str,
    outputs: list[dict[str, Any]],
    prompt_bytes: bytes,
    include_diagnostic_gaps: bool = False,
) -> list[dict[str, Any]]:
    evidence: list[dict[str, Any]] = []
    for output in outputs:
        output_dir = Path(cast(str, output["path"]))
        verification = output_dir / "verification.json"
        if verification.exists() or verification.is_symlink():
            evidence.append(
                _verification_evidence(
                    verification,
                    code,
                    prompt_bytes,
                    include_diagnostic_gaps=include_diagnostic_gaps,
                )
            )
        else:
            basis = ["output directory exists"]
            if output.get("status_source") is not None:
                basis.append(cast(str, output["status_source"]))
            evidence.append(
                {
                    "source": str(output_dir),
                    "evidence_status": "UNKNOWN",
                    "artifact_status": output.get("status") or "PRESENT",
                    "basis": basis,
                    "reasons": [
                        "legacy summary.md/result.json remains the output status; "
                        "no verification.json acceptance was validated"
                    ],
                }
            )
    return evidence


def _gh_record(invocation: dict[str, Any], project_root: Path, check_gh: bool) -> dict[str, Any]:
    if not check_gh:
        return {"status": "NOT_CHECKED", "prs": []}
    pr = invocation.get("pr")
    branch = invocation.get("branch")
    if pr is not None:
        if not isinstance(pr, int) or pr < 1:
            return {"status": "UNKNOWN", "prs": [], "error": f"invalid --pr value: {pr}"}
        args = ["gh", "pr", "view", str(pr), "--json", "number,state,isDraft,headRefName"]
        is_list = False
    elif isinstance(branch, str) and branch:
        args = [
            "gh",
            "pr",
            "list",
            "--head",
            branch,
            "--state",
            "all",
            "--json",
            "number,state,isDraft,headRefName",
            "--limit",
            "100",
        ]
        is_list = True
    else:
        return {"status": "NOT_QUERYABLE", "prs": [], "error": "no --pr or --branch in formal call"}
    try:
        completed = subprocess.run(
            args,
            cwd=project_root,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"status": "UNKNOWN", "prs": [], "error": str(exc)}
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        return {
            "status": "UNKNOWN",
            "prs": [],
            "error": detail[:400] or f"gh exited with {completed.returncode}",
        }
    try:
        payload: Any = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        return {"status": "UNKNOWN", "prs": [], "error": f"gh returned invalid JSON: {exc}"}
    raw_prs = payload if is_list else [payload]
    if not isinstance(raw_prs, list):
        return {"status": "UNKNOWN", "prs": [], "error": "gh response is not a PR list"}
    prs: list[dict[str, Any]] = []
    for raw in cast(list[Any], raw_prs):
        if not isinstance(raw, dict):
            return {"status": "UNKNOWN", "prs": [], "error": "gh returned a malformed PR record"}
        raw_pr: dict[str, Any] = cast(dict[str, Any], raw)
        number = raw_pr.get("number")
        state = raw_pr.get("state")
        draft = raw_pr.get("isDraft")
        head = raw_pr.get("headRefName")
        if (
            not isinstance(number, int)
            or state not in {"OPEN", "MERGED", "CLOSED"}
            or not isinstance(draft, bool)
            or not isinstance(head, str)
        ):
            return {"status": "UNKNOWN", "prs": [], "error": "gh returned incomplete PR fields"}
        prs.append({"number": number, "state": state, "is_draft": draft, "branch": head})
    return {"status": "FOUND" if prs else "NOT_FOUND", "prs": prs}


def _status_for(
    invocation: dict[str, Any],
    owners: list[dict[str, Any]],
    outputs: list[dict[str, Any]],
    gh: dict[str, Any],
    claim_status: str,
) -> tuple[str, list[str]]:
    reasons = list(invocation.get("parse_errors", []))
    ambiguous = bool(reasons)
    code = invocation.get("code")
    if not isinstance(code, str) or not _CODE.fullmatch(code):
        reasons.append("formal msa_start has an invalid or missing code")
        ambiguous = True
    if any("error" in owner for owner in owners):
        reasons.append("at least one matching owner.json could not be read consistently")
        ambiguous = True
    if any("error" in output for output in outputs):
        reasons.append("at least one output has no readable status field")
    if gh.get("status") == "UNKNOWN":
        reasons.append(f"gh lookup failed: {gh.get('error')}")
        ambiguous = True
    if len(owners) > 1:
        reasons.append(f"multiple owner.json records found ({len(owners)})")
        ambiguous = True
    if len(outputs) > 1:
        reasons.append(f"multiple output folders found ({len(outputs)})")
        ambiguous = True
    completion = invocation.get("completion")
    completion_record = cast(dict[str, Any], completion) if isinstance(completion, dict) else {}
    if completion_record.get("status") == "MERGED_NO_DONE":
        return "PR_MERGED_NO_DONE", ["PR 已合併\uFF0C沒有結案紀錄"]
    prs = gh.get("prs", [])
    if len(prs) > 1:
        completion = invocation.get("completion")
        completion_record = cast(dict[str, Any], completion) if isinstance(completion, dict) else {}
        result = completion_record.get("result")
        completion_is_done = completion_record.get("status") == "DONE"
        result_number = result.removeprefix("#") if isinstance(result, str) else ""
        branch = invocation.get("branch")
        selected_prs = [
            pr
            for pr in prs
            if completion_is_done
            and result_number.isdecimal()
            and str(pr.get("number")) == result_number
            and (not isinstance(branch, str) or pr.get("branch") == branch)
        ]
        if len(selected_prs) == 1:
            prs = selected_prs
            gh["selected_pr"] = selected_prs[0]
            gh["selection_basis"] = "DONE.result"
        else:
            reasons.append(f"multiple matching PRs found ({len(prs)})")
            ambiguous = True
    if prs and invocation.get("branch") and prs[0].get("branch") != invocation["branch"]:
        reasons.append("PR head branch does not match the prompt branch")
        ambiguous = True
    if ambiguous:
        return "AMBIGUOUS", reasons
    if prs:
        if prs[0]["state"] == "OPEN":
            return "PR_OPEN", reasons
        if prs[0]["state"] == "MERGED":
            return "PR_MERGED", reasons
    if outputs:
        return "OUTPUT_PRESENT", reasons
    if claim_status == "CLAIMED":
        return "CLAIMED_NO_OUTPUT", reasons
    if claim_status == "UNKNOWN":
        return "UNKNOWN", [*reasons, "claim evidence is incomplete"]
    return "UNCLAIMED", reasons


def analyze_prompt(
    prompt_path: Path,
    scratch_root: Path,
    check_gh: bool = False,
    evidence_bindings: dict[str, dict[str, Any]] | None = None,
    include_diagnostic_gaps: bool = False,
) -> dict[str, Any]:
    """Analyze one prompt and all exact-code matches below the scratch root."""
    try:
        prompt_bytes = prompt_path.read_bytes()
    except OSError as exc:
        raise ValueError(f"cannot read prompt {prompt_path}: {exc}") from exc
    text = prompt_bytes.decode("utf-8", errors="replace")
    invocations = parse_formal_invocations(text)
    previews = parse_preview_invocations(text)
    project_root = scratch_root.parent.parent
    discovery_invocations = invocations if invocations else previews
    evidence_items: list[dict[str, Any]] = []
    for invocation in invocations:
        code = invocation.get("code")
        if isinstance(code, str) and _CODE.fullmatch(code):
            owners = _owner_records(scratch_root, code)
            outputs = _output_folders(scratch_root, code)
            output_evidence = _output_evidence(
                scratch_root, code, outputs, prompt_bytes, include_diagnostic_gaps
            )
        else:
            owners = []
            outputs = []
            output_evidence = []
        gh = _gh_record(invocation, project_root, check_gh)
        claim = _claim_evidence(invocation, owners, scratch_root)
        invocation["owners"] = owners
        invocation["output_folders"] = outputs
        if isinstance(code, str):
            invocation["completion"] = _completion_record(scratch_root, code)
        else:
            invocation["completion"] = {
                "status": "UNKNOWN",
                "code": None,
                "finished_at": None,
                "outcome": None,
                "reason": None,
                "result": None,
                "path": None,
                "error": "task code is invalid",
            }
        invocation["gh"] = gh
        invocation["status"], invocation["reasons"] = _status_for(
            invocation, owners, outputs, gh, claim["status"]
        )
        invocation["claim"] = claim
        invocation["evidence"] = output_evidence
        invocation["evidence_status"], invocation["evidence_reasons"] = _aggregate_evidence(
            output_evidence
        )
        evidence_items.extend(output_evidence)

    if not invocations:
        for preview in previews:
            code = preview.get("code")
            if isinstance(code, str) and _CODE.fullmatch(code):
                owners = _owner_records(scratch_root, code)
                outputs = _output_folders(scratch_root, code)
                output_evidence = _output_evidence(
                    scratch_root, code, outputs, prompt_bytes, include_diagnostic_gaps
                )
            else:
                owners = []
                output_evidence = []
            preview["owners"] = owners
            preview["claim"] = _claim_evidence(preview, owners, scratch_root)
            preview["evidence"] = output_evidence
            preview["evidence_status"], preview["evidence_reasons"] = _aggregate_evidence(
                output_evidence
            )
            evidence_items.extend(output_evidence)

    if len(invocations) > 1:
        claim_status = "AMBIGUOUS"
        claim_basis: list[str] = []
        claim_reasons = [f"multiple formal msa_start calls found ({len(invocations)})"]
    elif invocations:
        claim = invocations[0]["claim"]
        claim_status = claim["status"]
        claim_basis = claim["basis"]
        claim_reasons = claim["reasons"]
    elif len(previews) > 1:
        claim_status = "AMBIGUOUS"
        claim_basis = []
        claim_reasons = [
            f"multiple check-only calls found ({len(previews)}); preview is not a claim"
        ]
    elif previews:
        preview = previews[0]
        code = preview.get("code")
        identity_complete = (
            isinstance(code, str)
            and bool(_CODE.fullmatch(code))
            and isinstance(preview.get("goal"), str)
            and (
                isinstance(preview.get("branch"), str)
                or (preview.get("branch") is None and isinstance(preview.get("output_root"), str))
            )
            and preview.get("check_only") is True
        )
        claim = preview["claim"]
        if identity_complete:
            claim_status = claim["status"]
            claim_basis = claim["basis"]
            claim_reasons = claim["reasons"]
        else:
            claim_status = claim["status"]
            claim_basis = []
            claim_reasons = ["check-only invocation lacks a complete unique claim identity"]
            claim_reasons.extend(claim["reasons"])
    else:
        claim_status = "UNCLAIMED"
        claim_basis = []
        claim_reasons = ["no formal invocation or complete check-only claim candidate found"]

    explicit_evidence: dict[str, Any] | None = None
    code_candidates = [item.get("code") for item in discovery_invocations]
    code_candidates = [code for code in code_candidates if isinstance(code, str)]
    if evidence_bindings and len(set(code_candidates)) == 1:
        code = code_candidates[0]
        binding = evidence_bindings.get(code)
        if binding is not None:
            explicit_evidence = _explicit_evidence(
                binding, code, prompt_bytes, include_diagnostic_gaps
            )
            evidence_items.append(explicit_evidence)
    elif evidence_bindings and len(set(code_candidates)) > 1:
        evidence_items.append(
            {
                "evidence_status": "AMBIGUOUS",
                "basis": [],
                "reasons": [
                    "prompt has multiple codes; explicit evidence cannot be bound uniquely"
                ],
            }
        )
    evidence_status, evidence_reasons = _aggregate_evidence(evidence_items)
    reasons: list[str] = []
    if len(invocations) > 1:
        status_value = "AMBIGUOUS"
        reasons.append(f"multiple formal msa_start calls found ({len(invocations)})")
    elif invocations:
        status_value = invocations[0]["status"]
        reasons.extend(invocations[0]["reasons"])
    elif previews and claim_status == "CLAIMED":
        status_value = "OUTPUT_PRESENT" if evidence_items else "CLAIMED_NO_OUTPUT"
        reasons.append("matching owner record confirms the unique check-only task identity")
    elif previews and claim_status == "AMBIGUOUS":
        status_value = "AMBIGUOUS"
        reasons.extend(claim_reasons)
    elif explicit_evidence is not None:
        status_value = "OUTPUT_PRESENT"
        reasons.append("explicitly bound artifact exists; execution acceptance remains separate")
    else:
        status_value = "UNCLAIMED"
        reasons.append("no formal msa_start call found; check-only calls are excluded")
    try:
        prompt_label = str(prompt_path.resolve().relative_to(scratch_root.resolve()))
    except ValueError:
        prompt_label = str(prompt_path)
    return {
        "prompt": prompt_label,
        "status": status_value,
        "reasons": reasons,
        "invocations": invocations,
        "preview_invocations": previews,
        "claim_status": claim_status,
        "claim_basis": claim_basis,
        "claim_reasons": claim_reasons,
        "evidence_status": evidence_status,
        "evidence": evidence_items,
        "evidence_reasons": evidence_reasons,
    }


def _markdown_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value).replace("|", "\\|").replace("\r", " ").replace("\n", "<br>")


def _field_values(invocations: list[dict[str, Any]], key: str) -> Any:
    values = [invocation.get(key) for invocation in invocations]
    if not values:
        return ""
    return values[0] if len(values) == 1 else values


def render_markdown(results: list[dict[str, Any]]) -> str:
    rows = [
        "| Prompt | Code | Goal | Branch | PR requested | Continue of | Status | Claim | "
        "Evidence | Owners | Outputs / status | Completion | GH PRs | Reasons |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for result in results:
        invocations = result["invocations"]
        owners = [
            {
                "code": invocation.get("code"),
                "path": owner.get("path"),
                "owner": owner.get("owner"),
                "error": owner.get("error"),
            }
            for invocation in invocations
            for owner in invocation["owners"]
        ]
        outputs = [
            {
                "code": invocation.get("code"),
                "path": item.get("path"),
                "status": item.get("status"),
                "error": item.get("error"),
            }
            for invocation in invocations
            for item in invocation["output_folders"]
        ]
        gh_results = [
            {
                "code": invocation.get("code"),
                "check": invocation["gh"].get("status"),
                "prs": invocation["gh"].get("prs", []),
                "selected_pr": invocation["gh"].get("selected_pr"),
                "selection_basis": invocation["gh"].get("selection_basis"),
                "error": invocation["gh"].get("error"),
            }
            for invocation in invocations
        ]
        values = [
            result["prompt"],
            _field_values(invocations, "code"),
            _field_values(invocations, "goal"),
            _field_values(invocations, "branch"),
            _field_values(invocations, "pr"),
            _field_values(invocations, "continued_from"),
            result["status"],
            result.get("claim_status"),
            {
                "status": result.get("evidence_status"),
                "items": result.get("evidence", []),
            },
            owners,
            outputs,
            [invocation.get("completion") for invocation in invocations],
            gh_results,
            result["reasons"],
        ]
        rows.append("| " + " | ".join(_markdown_cell(value) for value in values) + " |")
    return "\n".join(rows) + "\n"


def _compact_result(result: dict[str, Any]) -> dict[str, Any]:
    invocations = result["invocations"] or result.get("preview_invocations", [])
    codes = [item.get("code") for item in invocations if item.get("code") is not None]
    code: Any = codes[0] if len(codes) == 1 else codes or None
    evidence = [
        {
            "status": item.get("evidence_status"),
            "artifact_status": item.get("artifact_status"),
            **({"diagnostic_gaps": item["diagnostic_gaps"]} if "diagnostic_gaps" in item else {}),
        }
        for item in result.get("evidence", [])
    ]
    reasons = list(result.get("claim_reasons", []))
    reasons.extend(result.get("evidence_reasons", []))
    return {
        "code": code,
        "claim": result.get("claim_status"),
        "evidence": {"status": result.get("evidence_status"), "items": evidence},
        "completion": (
            invocations[0].get("completion")
            if len(invocations) == 1
            else [item.get("completion") for item in invocations]
            if invocations
            else None
        ),
        "reason": reasons,
    }


def _collect_inputs(raw_paths: list[str]) -> tuple[list[Path], Path]:
    paths: list[Path] = []
    scratch_roots: set[Path] = set()
    for raw in raw_paths:
        path = Path(raw).resolve(strict=True)
        scratch_roots.add(find_scratch_root(path))
        if path.is_dir():
            files = sorted(path.glob("*.txt"), key=lambda item: item.name)
            if not files:
                raise ValueError(f"directory contains no .txt prompts: {path}")
            paths.extend(files)
        elif path.is_file() and path.suffix.lower() == ".txt":
            paths.append(path)
        else:
            raise ValueError(f"input must be a directory or .txt file: {path}")
    if len(scratch_roots) != 1:
        raise ValueError("all inputs must be under the same .task-data/_scratch directory")
    return paths, next(iter(scratch_roots))


def write_output(path: Path, scratch_root: Path, content: str) -> Path:
    output = path.expanduser().resolve(strict=False)
    scratch = scratch_root.resolve(strict=True)
    if output == scratch or not output.is_relative_to(scratch):
        raise ValueError(f"--out must resolve beneath {scratch}")
    output.parent.mkdir(parents=True, exist_ok=True)
    resolved_parent = output.parent.resolve(strict=True)
    if not resolved_parent.is_relative_to(scratch):
        raise ValueError(f"--out parent must resolve beneath {scratch}")
    output.write_text(content, encoding="utf-8")
    return output


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", nargs="+", help="next-round folder or explicit .txt prompt(s)")
    parser.add_argument("--gh", action="store_true", help="look up PRs with gh")
    parser.add_argument("--json", action="store_true", help="print JSON instead of Markdown")
    parser.add_argument(
        "--compact",
        action="store_true",
        help="print only code, claim, evidence, and reason as JSON",
    )
    parser.add_argument(
        "--diagnostic-gaps",
        action="store_true",
        help="include named local verification gaps in JSON output (requires --json or --compact)",
    )
    parser.add_argument(
        "--evidence",
        action="append",
        default=[],
        metavar="CODE=PATH",
        help="bind one code to an absolute file beneath .task-data/_scratch",
    )
    parser.add_argument(
        "--evidence-sha256",
        action="append",
        default=[],
        metavar="CODE=SHA256",
        help="pin the SHA-256 for the matching --evidence binding",
    )
    parser.add_argument("--out", type=Path, help="write the report beneath .task-data/_scratch")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.diagnostic_gaps and not (args.json or args.compact):
        parser.error("--diagnostic-gaps requires --json or --compact")
    try:
        prompts, scratch_root = _collect_inputs(args.inputs)
        evidence_bindings = parse_evidence_bindings(
            args.evidence, args.evidence_sha256, scratch_root
        )
        results = [
            analyze_prompt(
                prompt,
                scratch_root,
                check_gh=args.gh,
                evidence_bindings=evidence_bindings,
                include_diagnostic_gaps=args.diagnostic_gaps,
            )
            for prompt in prompts
        ]
        # Normalize the payload before rendering or writing JSON-derived values.
        results = json.loads(json.dumps(results, ensure_ascii=False, allow_nan=False))
        content = (
            json.dumps(
                [_compact_result(item) for item in results],
                ensure_ascii=False,
                indent=2,
                allow_nan=False,
            )
            + "\n"
            if args.compact
            else json.dumps(results, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
            if args.json
            else render_markdown(results)
        )
        if args.out is not None:
            output = write_output(args.out, scratch_root, content)
            print(f"WROTE={output}")
        else:
            sys.stdout.write(content)
    except (OSError, ValueError, TypeError) as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
