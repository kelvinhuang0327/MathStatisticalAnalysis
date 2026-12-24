"""Run a focused pytest selection on GitHub Actions without local test artifacts."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, cast

WORKFLOW_FILE = "focused-pytest.yml"
FAILURE_PROBE = "tests/unit/test_msa_remote_pytest.py::test_remote_failure_probe"
ALLOWED_FLAGS = {"-x", "-q", "-qq", "-v", "-vv"}
SELECTOR_FLAGS = {"-k", "-m"}
SELECTOR_PATTERN = re.compile(r"[A-Za-z0-9_ ]+\Z")
NODE_PATTERN = re.compile(r"[A-Za-z0-9_.\-=,\[\]]+\Z")
COMMIT_PATTERN = re.compile(r"[0-9a-f]{40}\Z")
REQUEST_PATTERN = re.compile(r"[0-9a-f]{32}\Z")
RUN_ID_PATTERN = re.compile(r"[0-9]+\Z")
NETWORK_MARKERS = (
    "could not resolve host",
    "could not resolve proxy",
    "failed to connect",
    "connection refused",
    "connection reset",
    "network is unreachable",
    "temporary failure in name resolution",
    "operation timed out",
    "i/o timeout",
)

EXIT_USAGE = 64
EXIT_LOCAL_STATE = 65
EXIT_GH_ERROR = 66
EXIT_NETWORK = 69
EXIT_NOT_FOUND = 70
EXIT_CANCELLED = 71
EXIT_TIMEOUT = 72
EXIT_WORKFLOW = 73


class RemotePytestError(Exception):
    """An expected remote-run error with a stable command-line exit code."""

    def __init__(self, exit_code: int, message: str) -> None:
        super().__init__(message)
        self.exit_code = exit_code


@dataclass(frozen=True)
class PytestRequest:
    targets: tuple[str, ...]
    options: tuple[str, ...]


def _reject_unsafe_text(value: str, *, label: str) -> None:
    if any(character in value for character in (";", "`", "$", "(", ")", "\n", "\r", "\t", "\\")):
        raise ValueError(f"{label} contains a shell metacharacter or newline")
    if ".." in value:
        raise ValueError(f"{label} may not contain '..'")


def validate_target(value: str, repo_root: Path) -> str:
    """Accept one relative pytest target whose path resolves beneath tests/."""

    _reject_unsafe_text(value, label="pytest target")
    if not value or value != value.strip():
        raise ValueError("pytest target must not be empty or padded with whitespace")
    if value.startswith("-"):
        raise ValueError("pytest target may not start with an option")

    path_text, separator, node_text = value.partition("::")
    relative_path = PurePosixPath(path_text)
    if relative_path.is_absolute() or not relative_path.parts or relative_path.parts[0] != "tests":
        raise ValueError("pytest target must be a relative path beneath tests/")
    if any(part in ("", ".", "..") for part in relative_path.parts):
        raise ValueError("pytest target contains an invalid path component")
    if separator:
        node_parts = node_text.split("::")
        if not node_text or any(not NODE_PATTERN.fullmatch(part) for part in node_parts):
            raise ValueError("pytest node selector contains unsupported characters")

    tests_root = (repo_root / "tests").resolve(strict=True)
    candidate = (repo_root / Path(*relative_path.parts)).resolve(strict=True)
    if not candidate.is_relative_to(tests_root):
        raise ValueError("pytest target resolves outside tests/")
    if not candidate.is_file() and not candidate.is_dir():
        raise ValueError("pytest target must name a file or directory")
    return value


def validate_options(options: Sequence[str]) -> tuple[str, ...]:
    """Validate only flags supported by run_focused_pytest.sh."""

    validated: list[str] = []
    index = 0
    while index < len(options):
        option = options[index]
        _reject_unsafe_text(option, label="pytest option")
        if option in ALLOWED_FLAGS:
            validated.append(option)
            index += 1
            continue
        if option in SELECTOR_FLAGS:
            if index + 1 >= len(options):
                raise ValueError(f"pytest option {option} requires a condition")
            condition = options[index + 1]
            _reject_unsafe_text(condition, label=f"value for {option}")
            if (
                not condition
                or condition != condition.strip()
                or not SELECTOR_PATTERN.fullmatch(condition)
            ):
                raise ValueError(f"value for {option} contains unsupported characters")
            validated.extend((option, condition))
            index += 2
            continue
        if option.startswith("-"):
            raise ValueError(f"pytest option {option!r} is not allowed")
        raise ValueError(f"unexpected argument {option!r}; expected a supported option")
    return tuple(validated)


def parse_option_text(value: str) -> tuple[str, ...]:
    """Parse the plain workflow input without invoking a shell."""

    _reject_unsafe_text(value, label="pytest options")
    try:
        tokens = shlex.split(value, posix=True)
    except ValueError as exc:
        raise ValueError("pytest options have invalid quoting") from exc
    return validate_options(tokens)


def parse_target_text(value: str, repo_root: Path) -> tuple[str, ...]:
    """Parse one or more space-separated targets without invoking a shell."""

    _reject_unsafe_text(value, label="pytest targets")
    try:
        tokens = shlex.split(value, posix=True)
    except ValueError as exc:
        raise ValueError("pytest targets have invalid quoting") from exc
    if not tokens:
        raise ValueError("at least one pytest target is required")
    return tuple(validate_target(token, repo_root) for token in tokens)


def workflow_request_from_environment(
    environment: Mapping[str, str], repo_root: Path
) -> tuple[PytestRequest, str, str | None]:
    """Revalidate workflow inputs received through environment variables."""

    event_name = environment.get("GITHUB_EVENT_NAME", "")
    github_sha = environment.get("GITHUB_SHA", "")
    if not COMMIT_PATTERN.fullmatch(github_sha):
        raise ValueError("GitHub event commit is not a full commit SHA")

    if event_name == "pull_request":
        target_text = environment.get("MSA_REMOTE_INPUT_TARGET", "")
        options_text = environment.get("MSA_REMOTE_INPUT_OPTIONS", "")
        request_id = None
    elif event_name == "workflow_dispatch":
        commit = environment.get("MSA_REMOTE_INPUT_COMMIT", "")
        if not COMMIT_PATTERN.fullmatch(commit):
            raise ValueError("commit input must be a full 40-character SHA")
        if commit != github_sha:
            raise ValueError("requested commit does not match the workflow checkout")
        target_text = environment.get("MSA_REMOTE_INPUT_TARGET", "")
        options_text = environment.get("MSA_REMOTE_INPUT_OPTIONS", "")
        request_id = environment.get("MSA_REMOTE_INPUT_REQUEST_ID", "")
        if not REQUEST_PATTERN.fullmatch(request_id):
            raise ValueError("request id must be 32 lowercase hexadecimal characters")
    else:
        raise ValueError(f"unsupported GitHub event: {event_name!r}")

    targets = parse_target_text(target_text, repo_root)
    options = parse_option_text(options_text)
    if FAILURE_PROBE in targets and len(targets) != 1:
        raise ValueError("the failure probe must be the only pytest target")
    return PytestRequest(targets, options), github_sha, request_id or None


def _git_result(
    repo_root: Path, arguments: Sequence[str]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            *arguments,
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )


def verify_local_state(
    repo_root: Path,
    git_runner: Callable[[Path, Sequence[str]], subprocess.CompletedProcess[str]] = _git_result,
) -> tuple[str, str]:
    """Require a clean worktree and an origin branch exactly at local HEAD."""

    status = git_runner(repo_root, ["status", "--porcelain=v1", "--untracked-files=all"])
    if status.returncode != 0:
        raise RemotePytestError(EXIT_LOCAL_STATE, "could not read local Git status")
    if status.stdout.strip():
        raise RemotePytestError(EXIT_LOCAL_STATE, "uncommitted or untracked changes are present")

    head_result = git_runner(repo_root, ["rev-parse", "--verify", "HEAD^{commit}"])
    branch_result = git_runner(repo_root, ["branch", "--show-current"])
    if head_result.returncode != 0 or branch_result.returncode != 0:
        raise RemotePytestError(EXIT_LOCAL_STATE, "could not identify local HEAD and branch")
    head = head_result.stdout.strip().lower()
    branch = branch_result.stdout.strip()
    if not COMMIT_PATTERN.fullmatch(head) or not branch or branch.startswith("-"):
        raise RemotePytestError(EXIT_LOCAL_STATE, "a named branch and full local HEAD are required")

    remote_result = git_runner(
        repo_root, ["ls-remote", "--heads", "origin", f"refs/heads/{branch}"]
    )
    if remote_result.returncode != 0:
        remote_error = remote_result.stderr or remote_result.stdout
        if classify_gh_error(remote_error) == EXIT_NETWORK:
            raise RemotePytestError(EXIT_NETWORK, remote_error.strip() or "origin is unreachable")
        raise RemotePytestError(EXIT_LOCAL_STATE, "could not verify the pushed origin branch")
    remote_rows = [line.split() for line in remote_result.stdout.splitlines() if line.strip()]
    remote_head = remote_rows[0][0].lower() if len(remote_rows) == 1 and remote_rows[0] else ""
    if remote_head != head:
        if COMMIT_PATTERN.fullmatch(remote_head):
            ancestor = git_runner(repo_root, ["merge-base", "--is-ancestor", head, remote_head])
            if ancestor.returncode == 0:
                message = "origin branch is newer than local HEAD; refusing to test stale code"
            else:
                message = "origin branch differs from local HEAD; push or reconcile it first"
        else:
            message = "local HEAD has not been pushed to the current origin branch"
        raise RemotePytestError(EXIT_LOCAL_STATE, message)
    return head, branch


def classify_gh_error(message: str) -> int:
    """Return the network-specific code for common gh connection failures."""

    lowered = message.lower()
    if "not found" in lowered or "404" in lowered:
        return EXIT_NOT_FOUND
    return EXIT_NETWORK if any(marker in lowered for marker in NETWORK_MARKERS) else EXIT_GH_ERROR


def find_matching_run(
    runs: Sequence[Mapping[str, Any]], request_id: str, commit: str
) -> Mapping[str, Any] | None:
    for run in runs:
        title = str(run.get("displayTitle", ""))
        if (
            request_id in title
            and str(run.get("headSha", "")).lower() == commit.lower()
            and run.get("event") == "workflow_dispatch"
        ):
            return run
    return None


def wait_for_run(
    fetch_status: Callable[[str], Mapping[str, Any]],
    run_id: str,
    *,
    timeout_seconds: float = 30 * 60,
    poll_seconds: float = 10,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> Mapping[str, Any]:
    deadline = monotonic() + timeout_seconds
    while True:
        run = fetch_status(run_id)
        if run.get("status") == "completed":
            conclusion = run.get("conclusion")
            if conclusion == "cancelled":
                raise RemotePytestError(EXIT_CANCELLED, f"GitHub run {run_id} was cancelled")
            if conclusion == "timed_out":
                raise RemotePytestError(EXIT_TIMEOUT, f"GitHub run {run_id} timed out")
            return run
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise RemotePytestError(EXIT_TIMEOUT, f"timed out waiting for GitHub run {run_id}")
        sleep(min(poll_seconds, remaining))


def _gh(arguments: Sequence[str], *, environment: Mapping[str, str] | None = None) -> str:
    try:
        result = subprocess.run(
            ["gh", *arguments],
            capture_output=True,
            text=True,
            check=False,
            env=None if environment is None else dict(environment),
        )
    except OSError as exc:
        raise RemotePytestError(EXIT_NETWORK, f"could not start GitHub CLI: {exc}") from exc
    if result.returncode != 0:
        details = (result.stderr or result.stdout).strip()
        raise RemotePytestError(classify_gh_error(details), details or "GitHub CLI failed")
    return result.stdout


def _read_json_records(output: str) -> list[Mapping[str, Any]]:
    try:
        value = json.loads(output)
    except json.JSONDecodeError as exc:
        raise RemotePytestError(EXIT_GH_ERROR, "GitHub CLI returned invalid JSON") from exc
    if not isinstance(value, list):
        raise RemotePytestError(EXIT_GH_ERROR, "GitHub CLI returned an unexpected run list")
    rows = cast(list[dict[str, Any]], value)
    return [cast(Mapping[str, Any], row) for row in rows]


def _list_runs(branch: str) -> list[Mapping[str, Any]]:
    output = _gh(
        [
            "run",
            "list",
            "--workflow",
            WORKFLOW_FILE,
            "--branch",
            branch,
            "--event",
            "workflow_dispatch",
            "--limit",
            "100",
            "--json",
            "databaseId,displayTitle,headSha,event,status,conclusion,url,createdAt",
        ]
    )
    return _read_json_records(output)


def find_run_id(
    branch: str,
    request_id: str,
    commit: str,
    *,
    timeout_seconds: float = 120,
    poll_seconds: float = 2,
    list_runs: Callable[[str], list[Mapping[str, Any]]] = _list_runs,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> Mapping[str, Any]:
    deadline = monotonic() + timeout_seconds
    while True:
        match = find_matching_run(list_runs(branch), request_id, commit)
        if match is not None:
            return match
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise RemotePytestError(
                EXIT_NOT_FOUND, f"no GitHub run matched request {request_id} and commit {commit}"
            )
        sleep(min(poll_seconds, remaining))


def _run_status(run_id: str) -> Mapping[str, Any]:
    output = _gh(
        [
            "run",
            "view",
            run_id,
            "--json",
            "status,conclusion,url,displayTitle,event,headSha",
        ]
    )
    try:
        value = json.loads(output)
    except json.JSONDecodeError as exc:
        raise RemotePytestError(
            EXIT_GH_ERROR, "GitHub CLI returned invalid run status JSON"
        ) from exc
    if not isinstance(value, dict):
        raise RemotePytestError(EXIT_GH_ERROR, "GitHub CLI returned an unexpected run status")
    return cast(dict[str, Any], value)


def _log_content_line(line: str) -> str:
    return line.rsplit("\t", maxsplit=1)[-1]


def extract_pytest_log(logs: str) -> str:
    lines = [_log_content_line(line) for line in logs.splitlines()]
    begin = "MSA_REMOTE_PYTEST_OUTPUT_BEGIN"
    end = "MSA_REMOTE_PYTEST_OUTPUT_END"
    collected: list[str] = []
    recording = False
    for line in lines:
        if begin in line:
            recording = True
            continue
        if end in line and recording:
            recording = False
            break
        if recording:
            collected.append(line)
    return "\n".join(collected)


def parse_remote_summary(logs: str) -> Mapping[str, Any] | None:
    for line in logs.splitlines():
        marker = "MSA_REMOTE_SUMMARY_JSON="
        if marker not in line:
            continue
        payload = line.split(marker, maxsplit=1)[1].split("\t", maxsplit=1)[0]
        try:
            value = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return cast(dict[str, Any], value)
    return None


def _write_record(records_dir: Path, record: Mapping[str, Any]) -> Path:
    run_id = str(record.get("run_id", ""))
    request_id = str(record.get("request_id", ""))
    if run_id and RUN_ID_PATTERN.fullmatch(run_id):
        path = records_dir / f"run-{run_id}.json"
    elif request_id and REQUEST_PATTERN.fullmatch(request_id):
        path = records_dir / f"request-{request_id}.json"
    else:
        raise RemotePytestError(EXIT_USAGE, "record has no valid run or request id")
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(path)
    return path


def _load_record(records_dir: Path, identifier: str) -> dict[str, Any]:
    if RUN_ID_PATTERN.fullmatch(identifier):
        path = records_dir / f"run-{identifier}.json"
    elif REQUEST_PATTERN.fullmatch(identifier):
        path = records_dir / f"request-{identifier}.json"
    else:
        raise RemotePytestError(
            EXIT_USAGE, "resume id must be a numeric GitHub run id or request id"
        )
    if not path.is_file():
        if RUN_ID_PATTERN.fullmatch(identifier):
            return {"run_id": identifier, "request_id": None}
        raise RemotePytestError(EXIT_NOT_FOUND, f"no saved request record for {identifier}")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RemotePytestError(EXIT_USAGE, f"could not read record {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise RemotePytestError(EXIT_USAGE, f"record {path} has an invalid shape")
    return cast(dict[str, Any], value)


def _ensure_records_dir(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        raise RemotePytestError(EXIT_USAGE, "--records-dir must be an absolute path")
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RemotePytestError(EXIT_USAGE, f"could not create records directory: {exc}") from exc
    if not path.is_dir():
        raise RemotePytestError(EXIT_USAGE, "--records-dir must name a directory")
    return path.resolve()


def _dispatch_workflow(
    *, commit: str, branch: str, request: PytestRequest, request_id: str
) -> None:
    environment = os.environ.copy()
    environment.update(
        {
            "MSA_REMOTE_INPUT_COMMIT": commit,
            "MSA_REMOTE_INPUT_TARGET": shlex.join(request.targets),
            "MSA_REMOTE_INPUT_OPTIONS": shlex.join(request.options),
            "MSA_REMOTE_INPUT_REQUEST_ID": request_id,
        }
    )
    # The values are carried through the environment and validated again by the workflow.
    revalidated, checked_commit, checked_request = workflow_request_from_environment(
        {**environment, "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_SHA": commit},
        Path(__file__).resolve().parents[1],
    )
    if revalidated != request or checked_commit != commit or checked_request != request_id:
        raise RemotePytestError(EXIT_USAGE, "workflow input changed during validation")
    _gh(
        [
            "workflow",
            "run",
            WORKFLOW_FILE,
            "--ref",
            branch,
            "--field",
            f"commit={environment['MSA_REMOTE_INPUT_COMMIT']}",
            "--field",
            f"target={environment['MSA_REMOTE_INPUT_TARGET']}",
            "--field",
            f"options={environment['MSA_REMOTE_INPUT_OPTIONS']}",
            "--field",
            f"request_id={environment['MSA_REMOTE_INPUT_REQUEST_ID']}",
        ],
        environment=environment,
    )


def _remote_logs(run_id: str) -> str:
    return _gh(["run", "view", run_id, "--log"])


def _print_result(run_id: str, run: Mapping[str, Any], logs: str, started: float) -> int:
    summary = parse_remote_summary(logs)
    pytest_output = extract_pytest_log(logs)
    url = str(run.get("url", ""))
    print(f"GITHUB_RUN_ID={run_id}")
    if url:
        print(f"GITHUB_RUN_URL={url}")
    if summary is None:
        print("REMOTE_SUMMARY=unavailable; workflow did not emit pytest results")
        print("遠端結果只驗證指定測試, 不取代真實資料驗收。")
        if pytest_output:
            print(pytest_output)
        return EXIT_WORKFLOW

    print(
        "MSA_REMOTE_SUMMARY "
        f"collected={summary.get('collected', 0)} "
        f"passed={summary.get('passed', 0)} "
        f"failed={summary.get('failed', 0)} "
        f"skipped={summary.get('skipped', 0)}"
    )
    print(
        "MSA_REMOTE_TIMING "
        f"environment_seconds={summary.get('environment_seconds', 'unknown')} "
        f"pytest_seconds={summary.get('pytest_seconds', 'unknown')} "
        f"total_seconds={round(time.monotonic() - started, 2)}"
    )
    print(f"PYTEST_EXIT_CODE={summary.get('pytest_exit_code', EXIT_WORKFLOW)}")
    print("遠端結果只驗證指定測試, 不取代真實資料驗收。")
    if pytest_output:
        print("失敗測試名稱與訊息及測試輸出:")
        print(pytest_output)
    exit_code = summary.get("pytest_exit_code")
    if isinstance(exit_code, int) and exit_code != 0:
        return exit_code
    if run.get("conclusion") != "success":
        return EXIT_WORKFLOW
    if not summary.get("counts_complete", False):
        return EXIT_WORKFLOW
    return 0


def _wait_and_report(
    record: dict[str, Any], records_dir: Path, started: float
) -> int:
    run_id = str(record.get("run_id", ""))
    request_id = str(record.get("request_id", ""))
    if not RUN_ID_PATTERN.fullmatch(run_id):
        if not REQUEST_PATTERN.fullmatch(request_id):
            raise RemotePytestError(EXIT_USAGE, "record has neither a run id nor request id")
        branch = str(record.get("branch", ""))
        commit = str(record.get("commit", ""))
        match = find_run_id(branch, request_id, commit)
        run_id = str(match.get("databaseId", ""))
        if not RUN_ID_PATTERN.fullmatch(run_id):
            raise RemotePytestError(EXIT_NOT_FOUND, "matched GitHub run has no numeric id")
        record["run_id"] = run_id
        record["url"] = match.get("url", "")
        _write_record(records_dir, record)
    commit = str(record.get("commit", ""))
    if commit:
        print(f"GITHUB_COMMIT_SHA={commit}")
    print(f"GITHUB_RUN_ID={run_id}", flush=True)
    run = wait_for_run(_run_status, run_id)
    record["status"] = run.get("status")
    record["conclusion"] = run.get("conclusion")
    record["url"] = run.get("url", record.get("url", ""))
    logs = _remote_logs(run_id)
    log_path = records_dir / f"run-{run_id}.log"
    log_path.write_text(logs, encoding="utf-8")
    record["log_path"] = str(log_path)
    record["summary"] = parse_remote_summary(logs)
    _write_record(records_dir, record)
    return _print_result(run_id, run, logs, started)


def _parse_cli(arguments: Sequence[str]) -> tuple[Path, str | None, PytestRequest | None]:
    records_dir: str | None = None
    resume: str | None = None
    run_arguments: list[str] = []
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if argument in ("--records-dir", "--resume"):
            if index + 1 >= len(arguments):
                raise RemotePytestError(EXIT_USAGE, f"{argument} requires a value")
            value = arguments[index + 1]
            if argument == "--records-dir":
                if records_dir is not None:
                    raise RemotePytestError(EXIT_USAGE, "--records-dir may be specified once")
                records_dir = value
            else:
                if resume is not None:
                    raise RemotePytestError(EXIT_USAGE, "--resume may be specified once")
                resume = value
            index += 2
            continue
        if argument == "--help":
            print(
                "Usage: msa_remote_pytest.py --records-dir <absolute-path> "
                "[pytest-options] <tests-target> [<tests-target> ...]\n"
                "       msa_remote_pytest.py --records-dir <absolute-path> --resume <run-id>"
            )
            raise SystemExit(0)
        if argument.startswith("--"):
            raise RemotePytestError(EXIT_USAGE, f"unsupported tool option {argument!r}")
        run_arguments.append(argument)
        index += 1

    if records_dir is None:
        raise RemotePytestError(EXIT_USAGE, "--records-dir is required")
    saved_dir = _ensure_records_dir(records_dir)
    if resume is not None:
        if run_arguments:
            raise RemotePytestError(EXIT_USAGE, "--resume cannot be combined with pytest targets")
        return saved_dir, resume, None

    options: list[str] = []
    targets: list[str] = []
    index = 0
    while index < len(run_arguments):
        argument = run_arguments[index]
        if argument in SELECTOR_FLAGS:
            if index + 1 >= len(run_arguments):
                raise RemotePytestError(
                    EXIT_USAGE, f"pytest option {argument} requires a condition"
                )
            options.extend((argument, run_arguments[index + 1]))
            index += 2
        elif argument in ALLOWED_FLAGS:
            options.append(argument)
            index += 1
        elif argument.startswith("-"):
            raise RemotePytestError(EXIT_USAGE, f"pytest option {argument!r} is not allowed")
        else:
            targets.append(argument)
            index += 1
    try:
        validated_options = validate_options(options)
        validated_targets = tuple(
            validate_target(target, Path(__file__).resolve().parents[1]) for target in targets
        )
        if not validated_targets:
            raise ValueError("at least one pytest target is required")
        if FAILURE_PROBE in validated_targets and len(validated_targets) != 1:
            raise ValueError("the failure probe must be the only pytest target")
    except (OSError, ValueError) as exc:
        raise RemotePytestError(EXIT_USAGE, str(exc)) from exc
    return saved_dir, None, PytestRequest(validated_targets, validated_options)


def run_request(records_dir: Path, request: PytestRequest) -> int:
    repo_root = Path(__file__).resolve().parents[1]
    started = time.monotonic()
    commit, branch = verify_local_state(repo_root)
    request_id = uuid.uuid4().hex
    environment = os.environ.copy()
    environment.update(
        {
            "MSA_REMOTE_INPUT_COMMIT": commit,
            "MSA_REMOTE_INPUT_TARGET": shlex.join(request.targets),
            "MSA_REMOTE_INPUT_OPTIONS": shlex.join(request.options),
            "MSA_REMOTE_INPUT_REQUEST_ID": request_id,
        }
    )
    try:
        request, checked_commit, checked_request = workflow_request_from_environment(
            {**environment, "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_SHA": commit},
            repo_root,
        )
    except ValueError as exc:
        raise RemotePytestError(EXIT_USAGE, str(exc)) from exc
    if checked_commit != commit or checked_request != request_id:
        raise RemotePytestError(EXIT_USAGE, "request did not survive workflow input validation")

    record: dict[str, Any] = {
        "schema_version": 1,
        "request_id": request_id,
        "run_id": None,
        "commit": commit,
        "branch": branch,
        "targets": list(request.targets),
        "options": list(request.options),
        "created_at_epoch": time.time(),
        "state": "dispatching",
    }
    _write_record(records_dir, record)
    print(f"REQUEST_ID={request_id}", flush=True)
    _dispatch_workflow(commit=commit, branch=branch, request=request, request_id=request_id)
    record["state"] = "waiting_for_run"
    _write_record(records_dir, record)
    match = find_run_id(branch, request_id, commit)
    run_id = str(match.get("databaseId", ""))
    if not RUN_ID_PATTERN.fullmatch(run_id):
        raise RemotePytestError(EXIT_NOT_FOUND, "matched GitHub run has no numeric id")
    record["run_id"] = run_id
    record["url"] = match.get("url", "")
    record["state"] = "waiting"
    _write_record(records_dir, record)
    return _wait_and_report(record, records_dir, started)


def resume_request(records_dir: Path, identifier: str) -> int:
    record = _load_record(records_dir, identifier)
    started = time.monotonic()
    print("RESUME_MODE=waiting_only; no workflow trigger will be sent", flush=True)
    return _wait_and_report(record, records_dir, started)


def aggregate_counts(output: str) -> dict[str, Any]:
    marker = "MSA_PYTEST_COUNTS_JSON="
    reports: list[Mapping[str, Any]] = []
    for line in output.splitlines():
        if marker not in line:
            continue
        try:
            value = json.loads(line.split(marker, maxsplit=1)[1])
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            reports.append(cast(dict[str, Any], value))
    if not reports:
        return {
            "collected": 0,
            "passed": 0,
            "failed": 0,
            "skipped": 0,
            "counts_complete": False,
        }
    collected = sum(int(row.get("selected") or 0) for row in reports)
    passed = sum(int(row.get("passed") or 0) + int(row.get("xpassed") or 0) for row in reports)
    failed = sum(int(row.get("failed") or 0) + int(row.get("errors") or 0) for row in reports)
    skipped = sum(int(row.get("skipped") or 0) + int(row.get("xfailed") or 0) for row in reports)
    complete = all(row.get("complete") is True for row in reports)
    return {
        "collected": collected,
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "counts_complete": complete and collected == passed + failed + skipped,
    }


def workflow_exit_code(pytest_exit_code: int, counts: Mapping[str, Any]) -> int:
    """Fail a successful pytest run when its collected outcome counts are incomplete."""

    if pytest_exit_code != 0:
        return pytest_exit_code
    return 0 if counts.get("counts_complete") is True else EXIT_WORKFLOW


def _summary_markdown(summary: Mapping[str, Any], commit: str, total_seconds: float) -> str:
    return (
        "### Remote focused pytest\n\n"
        f"Commit: `{commit}`\n\n"
        f"Collected: {summary.get('collected', 0)}; passed: {summary.get('passed', 0)}; "
        f"failed: {summary.get('failed', 0)}; skipped: {summary.get('skipped', 0)}\n\n"
        f"Environment: {summary.get('environment_seconds', 'unknown')} s; "
        f"pytest: {summary.get('pytest_seconds', 'unknown')} s; total: {total_seconds:.2f} s\n\n"
        "Remote results verify only the selected tests and do not replace real-data acceptance.\n"
    )


def workflow_main() -> int:
    repo_root = Path(__file__).resolve().parents[1]
    environment = os.environ.copy()
    try:
        request, commit, _request_id = workflow_request_from_environment(environment, repo_root)
    except (OSError, ValueError) as exc:
        print(f"error: workflow input rejected: {exc}", file=sys.stderr)
        return EXIT_USAGE

    if FAILURE_PROBE in request.targets and len(request.targets) == 1:
        environment["MSA_REMOTE_FAILURE_PROBE"] = "1"
    setup_started = environment.get("MSA_REMOTE_SETUP_STARTED_AT", "")
    try:
        setup_seconds = max(0.0, time.time() - float(setup_started)) if setup_started else 0.0
    except ValueError:
        setup_seconds = 0.0

    pytest_started = time.monotonic()
    command = [
        str(repo_root / "tools" / "run_focused_pytest.sh"),
        *request.options,
        *request.targets,
    ]
    try:
        result = subprocess.run(
            command,
            cwd=repo_root,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        print(f"error: could not run focused pytest: {exc}", file=sys.stderr)
        return EXIT_WORKFLOW
    pytest_seconds = time.monotonic() - pytest_started
    combined = result.stdout + ("\n" if result.stdout and result.stderr else "") + result.stderr
    counts = aggregate_counts(combined)
    summary: dict[str, Any] = {
        **counts,
        "pytest_exit_code": result.returncode,
        "environment_seconds": round(setup_seconds, 2),
        "pytest_seconds": round(pytest_seconds, 2),
    }
    total_seconds = setup_seconds + pytest_seconds

    print("MSA_REMOTE_PYTEST_OUTPUT_BEGIN")
    if combined:
        print(combined, end="" if combined.endswith("\n") else "\n")
    print("MSA_REMOTE_PYTEST_OUTPUT_END")
    print("MSA_REMOTE_SUMMARY_JSON=" + json.dumps(summary, sort_keys=True, separators=(",", ":")))
    print(
        "MSA_REMOTE_SUMMARY "
        f"collected={counts['collected']} passed={counts['passed']} "
        f"failed={counts['failed']} skipped={counts['skipped']}"
    )
    print(
        "MSA_REMOTE_TIMING "
        f"environment_seconds={setup_seconds:.2f} pytest_seconds={pytest_seconds:.2f} "
        f"total_seconds={total_seconds:.2f}"
    )
    print(f"MSA_REMOTE_PYTEST_EXIT_CODE={result.returncode}")
    print("遠端結果只驗證指定測試, 不取代真實資料驗收。")

    summary_path = environment.get("GITHUB_STEP_SUMMARY", "")
    if summary_path:
        try:
            with Path(summary_path).open("a", encoding="utf-8") as stream:
                stream.write(_summary_markdown(summary, commit, total_seconds))
        except OSError as exc:
            print(f"warning: could not write GitHub step summary: {exc}", file=sys.stderr)
    return workflow_exit_code(result.returncode, counts)


def main(arguments: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if arguments is None else arguments)
    if args == ["--workflow"]:
        return workflow_main()
    try:
        records_dir, resume_id, request = _parse_cli(args)
        if resume_id is not None:
            return resume_request(records_dir, resume_id)
        if request is None:
            raise RemotePytestError(EXIT_USAGE, "a pytest target is required")
        return run_request(records_dir, request)
    except RemotePytestError as exc:
        print(f"error: {exc}", file=sys.stderr)
        print("遠端結果只驗證指定測試, 不取代真實資料驗收。", file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:
        print(
            "interrupted; resume with --resume <GitHub run id or request id> "
            "and the same --records-dir"
        )
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
