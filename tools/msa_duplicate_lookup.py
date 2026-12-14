"""Read an existing MSA run guard and locate its matching pull request."""
# ruff: noqa: RUF001 -- Chinese CLI output uses full-width punctuation.

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol, cast
from urllib.parse import urlsplit


class CommandResult(Protocol):
    returncode: int
    stdout: str
    stderr: str


class CommandRunner(Protocol):
    def __call__(
        self, command: Sequence[str], *, cwd: Path | None = None
    ) -> CommandResult: ...


def _subprocess_run(
    command: Sequence[str], *, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(command),
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
        timeout=20,
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, allow_abbrev=False, prog="msa_duplicate_lookup.py"
    )
    parser.add_argument("--guard", required=True, help="absolute path to an existing guard")
    return parser


def _object_dict(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict):
        return None
    source = cast(dict[object, object], value)
    result: dict[str, object] = {}
    for key, item in source.items():
        if not isinstance(key, str):
            return None
        result[key] = item
    return result


def _main_checkout(cwd: Path, runner: CommandRunner) -> Path:
    result = runner(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=cwd
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or "git common directory lookup failed"
        raise ValueError(detail)
    common_dir = Path(result.stdout.strip())
    if not common_dir.is_absolute() or common_dir.name != ".git":
        raise ValueError("git common directory is not a standard .git directory")
    resolved_common = common_dir.resolve(strict=True)
    if not resolved_common.is_dir():
        raise ValueError("git common directory is not a directory")
    return resolved_common.parent


def _valid_guard_location(guard_value: str, main_checkout: Path) -> tuple[Path, str]:
    supplied = Path(guard_value)
    if not supplied.is_absolute() or ".." in supplied.parts:
        raise ValueError("guard path must be absolute and contain no parent traversal")

    scratch = main_checkout / ".task-data" / "_scratch"
    date_dir = supplied.parent
    if date_dir.parent != scratch:
        raise ValueError("guard must be one direct child of a dated run-guard directory")
    match = re.fullmatch(r"run-guard-(\d{8}|\d{4}-\d{2}-\d{2})", date_dir.name)
    if match is None:
        raise ValueError("guard directory has an unsupported date format")
    date_text = match.group(1)
    date_format = "%Y%m%d" if len(date_text) == 8 else "%Y-%m-%d"
    try:
        datetime.strptime(date_text, date_format)
    except ValueError as exc:
        raise ValueError("guard directory contains an invalid date") from exc

    component = supplied.name
    if (
        not component
        or component in {".", ".."}
        or "/" in component
        or "\\" in component
        or "\0" in component
    ):
        raise ValueError("guard must name one path component")
    expected = date_dir / component
    if os.path.normpath(str(supplied)) != str(expected):
        raise ValueError("guard path does not match the required directory layout")

    current = main_checkout
    for part in (".task-data", "_scratch", date_dir.name, component):
        current = current / part
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError as exc:
            raise ValueError(f"guard path component is missing: {current}") from exc
        if os.path.islink(current):
            raise ValueError(f"symlink path component is not allowed: {current}")
        if current == expected:
            if not stat.S_ISDIR(mode):
                raise ValueError("guard target is not a directory")
        elif not stat.S_ISDIR(mode):
            raise ValueError(f"guard parent is not a directory: {current}")

    return expected, date_dir.name


@dataclass(frozen=True)
class GuardMetadata:
    values: dict[str, str | int | None]
    errors: tuple[str, ...]


def _read_owner(guard_dir: Path) -> GuardMetadata:
    owner_path = guard_dir / "owner.json"
    descriptor: int | None = None
    try:
        descriptor = os.open(owner_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            return GuardMetadata({}, ("owner.json is not a regular file",))
        if metadata.st_size > 65_536:
            return GuardMetadata({}, ("owner.json exceeds 64 KiB",))
        with os.fdopen(descriptor, "r", encoding="utf-8") as owner_file:
            descriptor = None
            raw_value: object = json.load(owner_file)
    except FileNotFoundError:
        return GuardMetadata({}, ("owner.json is missing",))
    except OSError as exc:
        return GuardMetadata({}, (f"owner.json cannot be read: {exc}",))
    except (UnicodeError, json.JSONDecodeError) as exc:
        return GuardMetadata({}, (f"owner.json cannot be read: {exc}",))
    finally:
        if descriptor is not None:
            os.close(descriptor)
    raw = _object_dict(raw_value)
    if raw is None:
        return GuardMetadata({}, ("owner.json must contain a JSON object",))

    values: dict[str, str | int | None] = {}
    errors: list[str] = []
    for field in ("code", "created_at", "branch", "pr", "goal"):
        if field not in raw:
            errors.append(f"{field} is missing")
            continue
        value = raw.get(field)
        if field == "pr":
            if value is not None and (
                not isinstance(value, int) or isinstance(value, bool) or value < 1
            ):
                errors.append("pr must be a positive integer or null")
                continue
        elif field in {"branch", "goal"}:
            if value is not None and (not isinstance(value, str) or not value.strip()):
                errors.append(f"{field} must be a non-empty string or null")
                continue
        elif not isinstance(value, str) or not value.strip():
            errors.append(f"{field} must be a non-empty string")
            continue
        values[field] = value

    created_at = values.get("created_at")
    if isinstance(created_at, str):
        try:
            datetime.fromisoformat(created_at)
        except ValueError:
            errors.append("created_at is not ISO-8601")
    return GuardMetadata(values, tuple(errors))


def _guard_identity_error(component: str, metadata: GuardMetadata) -> str | None:
    values = metadata.values
    if component.startswith("branch-"):
        branch = values.get("branch")
        if not isinstance(branch, str) or component != f"branch-{branch.replace('/', '__')}":
            return "guard branch directory does not match owner.json"
    elif component.startswith("goal-"):
        if component.removeprefix("goal-") != values.get("goal"):
            return "guard goal directory does not match owner.json"
    elif component.startswith("pr-"):
        expected = f"pr-{values.get('pr')}"
        if values.get("pr") is None or component != expected:
            return "guard PR directory does not match owner.json"
    elif component != values.get("code"):
        return "guard task directory does not match owner.json"
    return None


def _repo_name(cwd: Path, runner: CommandRunner) -> str:
    result = runner(["git", "remote", "get-url", "origin"], cwd=cwd)
    if result.returncode != 0:
        raise ValueError(result.stderr.strip() or "origin remote is unavailable")
    remote = result.stdout.strip()
    if remote.startswith("git@") and ":" in remote:
        host_path = remote.removeprefix("git@").split(":", 1)
        host, path = host_path
    else:
        parsed = urlsplit(remote)
        host, path = parsed.hostname or "", parsed.path.lstrip("/")
    if not host or not path:
        raise ValueError("origin URL does not identify a repository")
    path = path.removesuffix(".git").strip("/")
    parts = path.split("/")
    if len(parts) != 2 or not all(parts):
        raise ValueError("origin URL must contain owner and repository")
    prefix = "" if host.lower() == "github.com" else f"{host}/"
    return f"{prefix}{parts[0]}/{parts[1]}"


def _check_summary(checks: object) -> str:
    if not isinstance(checks, list):
        return "檢查摘要未知"
    counts: dict[str, int] = {}
    for check_value in cast(list[object], checks):
        check = _object_dict(check_value)
        if check is None:
            return "檢查摘要格式異常"
        conclusion = check.get("conclusion")
        status = check.get("status")
        label = conclusion if isinstance(conclusion, str) and conclusion else status
        if not isinstance(label, str) or not label:
            label = "UNKNOWN"
        counts[label] = counts.get(label, 0) + 1
    if not counts:
        return "沒有檢查項目"
    return ", ".join(f"{name}={counts[name]}" for name in sorted(counts))


def _decode_prs(stdout: str) -> list[dict[str, object]]:
    try:
        payload_value: object = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise ValueError(f"gh returned invalid JSON: {exc}") from exc
    if not isinstance(payload_value, list):
        raise ValueError("gh result is not a PR list")
    payload: list[dict[str, object]] = []
    for item in cast(list[object], payload_value):
        typed = _object_dict(item)
        if typed is None:
            raise ValueError("gh PR item is not an object")
        payload.append(typed)
    return payload


def _head_repo_matches(pr: dict[str, object], repo: str) -> bool:
    return _head_repo_name(pr) == repo.lower()


def _head_repo_name(pr: dict[str, object]) -> str | None:
    head_repo = _object_dict(pr.get("headRepository"))
    if head_repo is None:
        return None
    head_name = head_repo.get("nameWithOwner")
    if isinstance(head_name, str) and head_name:
        return head_name.lower()
    repository_name = head_repo.get("name")
    owner = _object_dict(pr.get("headRepositoryOwner"))
    owner_name = owner.get("login") if owner is not None else None
    if isinstance(owner_name, str) and isinstance(repository_name, str):
        return f"{owner_name}/{repository_name}".lower()
    return None


def _lookup_pr(
    metadata: GuardMetadata, cwd: Path, runner: CommandRunner
) -> tuple[dict[str, object] | None, str]:
    values = metadata.values
    pr_number = values.get("pr")
    branch = values.get("branch")
    if not isinstance(pr_number, int) and not isinstance(branch, str):
        return None, "guard 沒有可查詢的 PR 號或分支"
    try:
        repo = _repo_name(cwd, runner)
    except ValueError as exc:
        return None, f"無法確認 origin repo：{exc}"

    fields = (
        "number,url,state,isDraft,headRefName,headRepository,headRepositoryOwner,statusCheckRollup"
    )
    if isinstance(pr_number, int):
        command = ["gh", "pr", "view", str(pr_number), "--repo", repo, "--json", fields]
        try:
            result = runner(command, cwd=cwd)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return None, f"gh PR 查詢不可用：{exc}"
        if result.returncode != 0:
            return None, f"gh PR 查詢失敗：{result.stderr.strip() or 'unknown error'}"
        try:
            payload_value: object = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            return None, f"gh returned invalid JSON: {exc}"
        payload = _object_dict(payload_value)
        if payload is None:
            return None, "gh PR 結果格式異常"
        pr = payload
    else:
        if not isinstance(branch, str):
            return None, "guard 分支欄位無效"
        command = [
            "gh",
            "pr",
            "list",
            "--state",
            "all",
            "--head",
            branch,
            "--repo",
            repo,
            "--json",
            fields,
        ]
        try:
            result = runner(command, cwd=cwd)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return None, f"gh PR 查詢不可用：{exc}"
        if result.returncode != 0:
            return None, f"gh PR 查詢失敗：{result.stderr.strip() or 'unknown error'}"
        try:
            candidates = _decode_prs(result.stdout)
        except ValueError as exc:
            return None, str(exc)
        matching = [
            candidate
            for candidate in candidates
            if candidate.get("headRefName") == branch
            and _head_repo_matches(candidate, repo)
        ]
        if len(matching) != 1:
            reason = (
                "沒有唯一且來源 repo 相符的 PR"
                if matching
                else "找不到同 repo 的分支 PR"
            )
            return None, reason
        pr = matching[0]

    if isinstance(branch, str) and pr.get("headRefName") != branch:
        return pr, "PR 分支與 guard 不一致"
    head_name = _head_repo_name(pr)
    if head_name is None:
        return pr, "PR head repository identity is unknown"
    if head_name != repo.lower():
        return pr, "PR head repository does not match origin"
    return pr, "查詢成功"


def _next_step(pr: dict[str, object] | None, reason: str) -> str:
    if pr is None:
        return f"無法唯一確認原 PR（{reason}）；沿既有 guard 對應的原任務線定位，不接手。"
    if reason != "查詢成功":
        return f"PR 資料已讀回，但身分配對未知（{reason}）；先沿既有 guard 定位原任務線。"
    state = pr.get("state")
    checks = pr.get("statusCheckRollup")
    if state == "MERGED":
        return "原 PR 已合併；由原任務線核對剩餘驗收，避免重複派工。"
    if state == "OPEN" and isinstance(checks, list) and any(
        (check := _object_dict(item)) is not None
        and check.get("status") in {"QUEUED", "IN_PROGRESS"}
        for item in cast(list[object], checks)
    ):
        return "原 PR 尚有檢查執行中，沿原任務線續看。"
    if state == "OPEN" and isinstance(checks, list) and any(
        (check := _object_dict(item)) is not None
        and check.get("conclusion") not in {"SUCCESS", "SKIPPED", "NEUTRAL"}
        for item in cast(list[object], checks)
    ):
        return "原 PR 有檢查失敗或未知，沿原任務線查看首個錯誤。"
    return "沿原任務線核對 PR 的後續驗收，不接手或釋放名額。"


def run(guard_value: str, cwd: Path, runner: CommandRunner) -> int:
    try:
        main_checkout = _main_checkout(cwd, runner)
        guard_dir, date_dir = _valid_guard_location(guard_value, main_checkout)
    except (OSError, ValueError) as exc:
        print(f"本機 guard 狀態：UNKNOWN（{exc}）")
        print("下一步：先沿可確認的原任務線定位，不接手。")
        return 0

    metadata = _read_owner(guard_dir)
    print(f"Guard：{guard_dir}（{date_dir}）")
    print("本機 owner.json 欄位：")
    for name in ("code", "created_at", "branch", "pr", "goal"):
        print(f"  {name}={metadata.values.get(name, 'UNKNOWN')}")
    if metadata.errors:
        print("本機資料異常：" + "; ".join(metadata.errors))

    identity_error = _guard_identity_error(guard_dir.name, metadata)
    if identity_error is not None:
        print(f"本機 guard 身分：UNKNOWN（{identity_error}）")
        print(f"下一步：{_next_step(None, identity_error)}")
        return 0

    pr, reason = _lookup_pr(metadata, cwd, runner)
    if pr is None:
        print(f"PR 狀態：UNKNOWN（{reason}）")
    else:
        print(f"PR：#{pr.get('number')} {pr.get('url', 'URL UNKNOWN')}")
        print(f"狀態：{pr.get('state', 'UNKNOWN')}，Draft={pr.get('isDraft', 'UNKNOWN')}")
        owner_name = _head_repo_name(pr) or "UNKNOWN"
        print(f"Head：{pr.get('headRefName', 'UNKNOWN')} @ {owner_name}")
        print(f"身分配對：{'MATCH' if reason == '查詢成功' else f'UNKNOWN（{reason}）'}")
        print(f"檢查：{_check_summary(pr.get('statusCheckRollup'))}")
    print(f"下一步：{_next_step(pr, reason)}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return run(args.guard, Path.cwd(), _subprocess_run)
    except (OSError, ValueError) as exc:
        print(f"查詢失敗：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
