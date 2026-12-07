"""Tests for the standard-library task receipt validator CLI."""

from __future__ import annotations

import ast
import json
import stat
import subprocess
import sys
from pathlib import Path
from typing import cast

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "validate_task_receipt.py"


def write_receipt(directory: Path, payload: object) -> Path:
    path = directory / "receipt.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def run_cli(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPT), *arguments],
        check=False,
        capture_output=True,
        text=True,
    )


def output_record(result: subprocess.CompletedProcess[str]) -> dict[str, object]:
    lines = result.stdout.splitlines()
    assert len(lines) == 1
    assert result.stderr == ""
    parsed = json.loads(lines[0])
    assert isinstance(parsed, dict)
    record = cast(dict[str, object], parsed)
    assert set(record) == {"valid", "status", "violations"}
    assert isinstance(record["valid"], bool)
    assert record["status"] is None or isinstance(record["status"], str)
    assert isinstance(record["violations"], list)
    return record


@pytest.mark.parametrize(
    "state",
    ["COMPLETED", "IN_PROGRESS", "WAITING_ON_LEASE", "BLOCKED"],
)
def test_accepts_all_lifecycle_states(tmp_path: Path, state: str) -> None:
    payload: dict[str, object] = {"task_lifecycle_state": state}
    if state == "BLOCKED":
        payload.update(
            blocked_category="INPUT",
            current_blocker="TASK-123",
            unblock_condition="Upstream task completes",
        )
    receipt = write_receipt(tmp_path, payload)

    result = run_cli(str(receipt))

    assert result.returncode == 0
    assert output_record(result) == {
        "valid": True,
        "status": state,
        "violations": [],
    }


@pytest.mark.parametrize("category", ["AUTH", "INPUT", "ENV", "TECH", "DATA", "DISK"])
def test_accepts_each_blocked_category(tmp_path: Path, category: str) -> None:
    receipt = write_receipt(
        tmp_path,
        {
            "task_lifecycle_state": "BLOCKED",
            "blocked_category": category,
            "current_blocker": "Missing prerequisite",
            "unblock_condition": "Provide the prerequisite",
        },
    )

    result = run_cli(str(receipt))

    assert result.returncode == 0
    assert output_record(result) == {
        "valid": True,
        "status": "BLOCKED",
        "violations": [],
    }


@pytest.mark.parametrize(
    ("field", "violation"),
    [
        ("blocked_category", "INVALID_BLOCKED_CATEGORY"),
        ("current_blocker", "INVALID_CURRENT_BLOCKER"),
        ("unblock_condition", "INVALID_UNBLOCK_CONDITION"),
    ],
)
def test_rejects_missing_blocked_fields(tmp_path: Path, field: str, violation: str) -> None:
    payload: dict[str, object] = {
        "task_lifecycle_state": "BLOCKED",
        "blocked_category": "TECH",
        "current_blocker": "A concrete blocker",
        "unblock_condition": "A concrete next step",
    }
    del payload[field]
    receipt = write_receipt(tmp_path, payload)

    result = run_cli(str(receipt))

    assert result.returncode == 1
    assert output_record(result) == {
        "valid": False,
        "status": "BLOCKED",
        "violations": [violation],
    }


@pytest.mark.parametrize(
    "category",
    ["auth", "Input", "AUTH ", "", "  ", None, 7, [], "OTHER"],
)
def test_rejects_invalid_blocked_categories(tmp_path: Path, category: object) -> None:
    receipt = write_receipt(
        tmp_path,
        {
            "task_lifecycle_state": "BLOCKED",
            "blocked_category": category,
            "current_blocker": "Missing prerequisite",
            "unblock_condition": "Provide the prerequisite",
        },
    )

    result = run_cli(str(receipt))

    assert result.returncode == 1
    assert output_record(result) == {
        "valid": False,
        "status": "BLOCKED",
        "violations": ["INVALID_BLOCKED_CATEGORY"],
    }


@pytest.mark.parametrize(
    ("field", "violation"),
    [
        ("current_blocker", "INVALID_CURRENT_BLOCKER"),
        ("unblock_condition", "INVALID_UNBLOCK_CONDITION"),
    ],
)
@pytest.mark.parametrize("value", [None, 0, [], "", " \t\n "])
def test_rejects_missing_or_blank_blocked_text(
    tmp_path: Path, field: str, violation: str, value: object
) -> None:
    payload: dict[str, object] = {
        "task_lifecycle_state": "BLOCKED",
        "blocked_category": "TECH",
        "current_blocker": "A concrete blocker",
        "unblock_condition": "A concrete next step",
    }
    payload[field] = value
    receipt = write_receipt(tmp_path, payload)

    result = run_cli(str(receipt))

    assert result.returncode == 1
    assert output_record(result) == {
        "valid": False,
        "status": "BLOCKED",
        "violations": [violation],
    }


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"task_lifecycle_state": None},
        {"task_lifecycle_state": 3},
        {"task_lifecycle_state": []},
        {"task_lifecycle_state": ""},
        {"task_lifecycle_state": " \t "},
        {"task_lifecycle_state": " COMPLETED"},
        {"task_lifecycle_state": "UNKNOWN"},
    ],
)
def test_rejects_missing_non_string_or_unknown_states(
    tmp_path: Path, payload: dict[str, object]
) -> None:
    receipt = write_receipt(tmp_path, payload)

    result = run_cli(str(receipt))

    assert result.returncode == 1
    assert output_record(result) == {
        "valid": False,
        "status": payload.get("task_lifecycle_state")
        if isinstance(payload.get("task_lifecycle_state"), str)
        else None,
        "violations": ["INVALID_TASK_LIFECYCLE_STATE"],
    }


@pytest.mark.parametrize("contents", ["{", "not json", '{"x": 1'])
def test_rejects_malformed_json(tmp_path: Path, contents: str) -> None:
    receipt = tmp_path / "receipt.json"
    receipt.write_text(contents, encoding="utf-8")

    result = run_cli(str(receipt))

    assert result.returncode == 1
    assert output_record(result) == {
        "valid": False,
        "status": None,
        "violations": ["INVALID_JSON"],
    }


@pytest.mark.parametrize("payload", [[], "COMPLETED", None, 42, True])
def test_rejects_non_object_json(tmp_path: Path, payload: object) -> None:
    receipt = write_receipt(tmp_path, payload)

    result = run_cli(str(receipt))

    assert result.returncode == 1
    assert output_record(result) == {
        "valid": False,
        "status": None,
        "violations": ["RECEIPT_NOT_OBJECT"],
    }


def test_rejects_missing_file(tmp_path: Path) -> None:
    result = run_cli(str(tmp_path / "missing.json"))

    assert result.returncode == 1
    assert output_record(result) == {
        "valid": False,
        "status": None,
        "violations": ["RECEIPT_NOT_FOUND"],
    }


@pytest.mark.parametrize("arguments", [(), ("one.json", "two.json"), ("--unknown",)])
def test_rejects_invalid_cli_arguments(arguments: tuple[str, ...]) -> None:
    result = run_cli(*arguments)

    assert result.returncode == 1
    assert result.stdout == (
        '{"valid": false, "status": null, "violations": ["INVALID_CLI_ARGS"]}\n'
    )
    assert result.stderr == ""


def test_validator_imports_only_python_standard_library() -> None:
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    imported_modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported_modules.update(alias.name.split(".", maxsplit=1)[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_modules.add(node.module.split(".", maxsplit=1)[0])

    assert imported_modules
    assert imported_modules <= sys.stdlib_module_names


def test_validator_opens_only_the_supplied_path_and_has_no_scan_or_write_calls() -> None:
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    open_calls = [
        node for node in calls if isinstance(node.func, ast.Attribute) and node.func.attr == "open"
    ]
    forbidden = {
        "scandir",
        "listdir",
        "walk",
        "glob",
        "rglob",
        "iterdir",
        "write_text",
        "write_bytes",
        "mkdir",
        "makedirs",
        "unlink",
        "rmdir",
        "remove",
        "rename",
        "replace",
        "touch",
    }
    called_attributes = {node.func.attr for node in calls if isinstance(node.func, ast.Attribute)}

    assert len(open_calls) == 1
    open_call = open_calls[0]
    assert isinstance(open_call.func, ast.Attribute)
    path_call = open_call.func.value
    assert isinstance(path_call, ast.Call)
    assert isinstance(path_call.func, ast.Name)
    assert path_call.func.id == "Path"
    assert len(path_call.args) == 1
    assert not (called_attributes & forbidden)


def test_does_not_scan_or_write_task_data_directory(tmp_path: Path) -> None:
    receipt = write_receipt(tmp_path, {"task_lifecycle_state": "COMPLETED"})
    task_data = tmp_path / ".task-data"
    task_data.mkdir()
    sentinel = task_data / "sentinel.txt"
    sentinel.write_text("leave unchanged", encoding="utf-8")
    root_entries = {entry.name for entry in tmp_path.iterdir()}
    sentinel_contents = sentinel.read_bytes()
    original_mode = stat.S_IMODE(task_data.stat().st_mode)

    def audit_process() -> subprocess.CompletedProcess[str]:
        bootstrap = r"""
import os
import json
import sys
from pathlib import Path

script = str(Path(sys.argv[1]).resolve())
receipt = str(Path(sys.argv[2]).resolve())
protected = str(Path(sys.argv[3]).resolve())
sys.argv = [script, receipt]

def deny_scan_or_write(event, args):
    if event in {
        "os.listdir",
        "os.scandir",
        "os.walk",
        "os.mkdir",
        "os.remove",
        "os.rmdir",
        "os.rename",
        "os.replace",
        "os.chmod",
        "os.chown",
        "os.link",
        "os.symlink",
        "os.truncate",
        "glob.glob",
        "pathlib.Path.glob",
        "pathlib.Path.rglob",
    }:
        raise RuntimeError("directory scanning is forbidden")
    if event == "open":
        raw_path = args[0]
        if isinstance(raw_path, (str, bytes, os.PathLike)):
            opened_path = os.path.realpath(os.fsdecode(raw_path))
            mode = args[1] if len(args) > 1 else None
            flags = args[2] if len(args) > 2 and isinstance(args[2], int) else 0
            write_flags = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
            if (
                opened_path == protected
                or opened_path.startswith(protected + os.sep)
                or (mode and any(c in mode for c in "wax+"))
                or flags & write_flags
            ):
                raise RuntimeError("protected-directory access or write detected")

sys.addaudithook(deny_scan_or_write)
source = Path(script).read_text(encoding="utf-8")
exec(compile(source, script, "exec"), {"__name__": "__main__", "__file__": script})
"""
        return subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                bootstrap,
                str(SCRIPT),
                str(receipt),
                str(task_data),
            ],
            check=False,
            capture_output=True,
            text=True,
            cwd=tmp_path,
        )

    try:
        task_data.chmod(0o000)
        result = audit_process()
    finally:
        task_data.chmod(original_mode)

    assert result.returncode == 0
    assert result.stdout == '{"valid": true, "status": "COMPLETED", "violations": []}\n'
    assert result.stderr == ""
    assert {entry.name for entry in tmp_path.iterdir()} == root_entries
    assert sentinel.read_bytes() == sentinel_contents
    assert stat.S_IMODE(task_data.stat().st_mode) == original_mode
