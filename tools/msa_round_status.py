#!/usr/bin/env python3
"""Read-only status report for next-round task prompts and their local artifacts."""

from __future__ import annotations

import argparse
import json
import re
import shlex
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, cast

_START = re.compile(r"(?<![\w./-])msa_start[ \t]+")
_DATE_DIR = re.compile(r"(?:\d{8}|\d{4}-\d{2}-\d{2})")
_CODE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")
_STATUS_LINE = re.compile(r"\bSTATUS\s*[:\uFF1A]\s*(.*)", re.IGNORECASE)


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
        "--pr": "pr",
        "--continue-of": "continued_from",
    }
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token == "--check-only" or token.startswith("--check-only\uFF08"):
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


def parse_formal_invocations(prompt_text: str) -> list[dict[str, Any]]:
    """Return actual (non-check-only) msa_start calls found in the prompt."""
    invocations: list[dict[str, Any]] = []
    for line_number, line in enumerate(prompt_text.splitlines(), start=1):
        matches = list(_START.finditer(line))
        for match in matches:
            command = _command_text(line, match.end())
            invocation = _parse_invocation(command, line_number)
            if not invocation["check_only"]:
                invocations.append(invocation)
    return invocations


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
        if code_dir.is_symlink() or not code_dir.is_dir() or not owner_path.exists():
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
            owner = json.loads(owner_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            records.append({"path": str(owner_path), "owner": None, "error": str(exc)})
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
        payload: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"cannot read result.json: {exc}"
    if not isinstance(payload, dict) or "status" not in payload:
        return None, "result.json has no top-level status field"
    payload_object = cast(dict[str, Any], payload)
    value: Any = payload_object["status"]
    if isinstance(value, (str, int, float, bool)):
        return str(value), None
    return None, "result.json status field is not scalar"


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


def _gh_record(
    invocation: dict[str, Any], project_root: Path, check_gh: bool
) -> dict[str, Any]:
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
    prs = gh.get("prs", [])
    if len(prs) > 1:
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
    if owners:
        return "CLAIMED_NO_OUTPUT", reasons
    return "UNCLAIMED", reasons


def analyze_prompt(prompt_path: Path, scratch_root: Path, check_gh: bool = False) -> dict[str, Any]:
    """Analyze one prompt and all exact-code matches below the scratch root."""
    try:
        text = prompt_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise ValueError(f"cannot read prompt {prompt_path}: {exc}") from exc
    invocations = parse_formal_invocations(text)
    project_root = scratch_root.parent.parent
    for invocation in invocations:
        code = invocation.get("code")
        if isinstance(code, str) and _CODE.fullmatch(code):
            owners = _owner_records(scratch_root, code)
            outputs = _output_folders(scratch_root, code)
        else:
            owners = []
            outputs = []
        gh = _gh_record(invocation, project_root, check_gh)
        invocation["owners"] = owners
        invocation["output_folders"] = outputs
        invocation["gh"] = gh
        invocation["status"], invocation["reasons"] = _status_for(invocation, owners, outputs, gh)
    reasons: list[str] = []
    if len(invocations) > 1:
        status_value = "AMBIGUOUS"
        reasons.append(f"multiple formal msa_start calls found ({len(invocations)})")
    elif invocations:
        status_value = invocations[0]["status"]
        reasons.extend(invocations[0]["reasons"])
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
        "| Prompt | Code | Goal | Branch | PR requested | Continue of | Status | Owners | "
        "Outputs / status | GH PRs | Reasons |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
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
            owners,
            outputs,
            gh_results,
            result["reasons"],
        ]
        rows.append("| " + " | ".join(_markdown_cell(value) for value in values) + " |")
    return "\n".join(rows) + "\n"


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
    parser.add_argument("--out", type=Path, help="write the report beneath .task-data/_scratch")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        prompts, scratch_root = _collect_inputs(args.inputs)
        results = [analyze_prompt(prompt, scratch_root, check_gh=args.gh) for prompt in prompts]
        # Normalize the payload before rendering or writing JSON-derived values.
        results = json.loads(json.dumps(results, ensure_ascii=False, allow_nan=False))
        content = (
            json.dumps(results, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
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
