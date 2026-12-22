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
import unicodedata
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Protocol, cast
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

_LOOKBACK_DAYS = 7
_MAX_OWNER_BYTES = 65_536
_TAIPEI = ZoneInfo("Asia/Taipei")
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_COMPONENT_PREFIXES = ("branch-", "goal-", "pr-")


class _DuplicateJsonKey(ValueError):
    pass


class _NonStandardJsonConstant(ValueError):
    pass


class CommandResult(Protocol):
    returncode: int
    stdout: str
    stderr: str


class CommandRunner(Protocol):
    def __call__(self, command: Sequence[str], *, cwd: Path | None = None) -> CommandResult: ...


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
    parser.add_argument(
        "--continuations",
        action="store_true",
        help="show the bounded local continuation chain without querying GitHub",
    )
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


def _strict_object_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateJsonKey
        result[key] = value
    return result


def _reject_json_constant(value: str) -> object:
    del value
    raise _NonStandardJsonConstant


def _strict_json_loads(value: str) -> object:
    return json.loads(
        value,
        object_pairs_hook=_strict_object_pairs,
        parse_constant=_reject_json_constant,
    )


def _read_json_object_at(
    directory_fd: int, filename: str
) -> tuple[dict[str, object] | None, str | None, bool]:
    """Read one bounded JSON object without following or trusting a replaced file."""
    if not _NOFOLLOW:
        return None, f"{filename} cannot be opened safely", True
    try:
        descriptor = os.open(
            filename,
            os.O_RDONLY | _NOFOLLOW | getattr(os, "O_NONBLOCK", 0),
            dir_fd=directory_fd,
        )
    except FileNotFoundError:
        return None, None, False
    except OSError:
        return None, f"{filename} cannot be opened safely", True

    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode):
            return None, f"{filename} is not a regular file", True
        if before.st_size > _MAX_OWNER_BYTES:
            return None, f"{filename} exceeds 64 KiB", True
        chunks: list[bytes] = []
        total = 0
        while total <= _MAX_OWNER_BYTES:
            chunk = os.read(descriptor, min(8192, _MAX_OWNER_BYTES + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        after = os.fstat(descriptor)
        linked = os.stat(filename, dir_fd=directory_fd, follow_symlinks=False)
        before_id = (
            before.st_dev,
            before.st_ino,
            before.st_size,
            before.st_mtime_ns,
            before.st_ctime_ns,
        )
        after_id = (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
        )
        if (
            total > _MAX_OWNER_BYTES
            or total != after.st_size
            or before_id != after_id
            or (linked.st_dev, linked.st_ino) != (after.st_dev, after.st_ino)
            or not stat.S_ISREG(linked.st_mode)
        ):
            return None, f"{filename} changed while it was being read", True
    except OSError:
        return None, f"{filename} cannot be read safely", True
    finally:
        os.close(descriptor)

    try:
        text = b"".join(chunks).decode("utf-8")
    except UnicodeDecodeError:
        return None, f"{filename} is not valid UTF-8", True
    try:
        payload = _strict_json_loads(text)
    except _DuplicateJsonKey:
        return None, f"{filename} contains duplicate JSON keys", True
    except _NonStandardJsonConstant:
        return None, f"{filename} contains non-standard JSON constants", True
    except (ValueError, RecursionError):
        return None, f"{filename} is invalid JSON", True
    parsed = _object_dict(payload)
    if parsed is None:
        return None, f"{filename} must be a JSON object", True
    return parsed, None, True


def _main_checkout(cwd: Path, runner: CommandRunner) -> Path:
    result = runner(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=cwd)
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
    raw: dict[str, object] | None = None


@dataclass
class ContinuationNode:
    code: str
    root_name: str
    created_at: str | None
    branch: str | None
    pr: int | None
    continued_from: str | None
    parent_reason: str | None
    goal_normalized: str | None
    released: bool | None
    path: Path
    issues: list[str]
    completion_status: str = "UNKNOWN"
    parent: ContinuationNode | None = None
    children: list[ContinuationNode] = dataclass_field(
        default_factory=lambda: list[ContinuationNode]()
    )


@dataclass(frozen=True)
class ContinuationScan:
    nodes: tuple[ContinuationNode, ...]
    errors: tuple[str, ...]
    start: datetime
    end: datetime


def _normalize_goal(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return re.sub(r"[^a-z0-9]+", "-", normalized).strip("-")


def _safe_component(value: str) -> bool:
    return (
        bool(value)
        and value not in {".", ".."}
        and not any(char in value for char in ("/", "\\", "\0"))
    )


def _guard_root_names(now: datetime) -> tuple[str, ...]:
    today = now.astimezone(ZoneInfo("Asia/Taipei")).date()
    names = [f"run-guard-{today:%Y%m%d}"]
    for offset in range(7):
        day = today - timedelta(days=offset)
        names.extend((f"run-guard-{day:%Y%m%d}", f"run-guard-{day:%Y-%m-%d}"))
    return tuple(dict.fromkeys(names))


def _guard_root_date(name: str) -> datetime | None:
    match = re.fullmatch(r"run-guard-(\d{8}|\d{4}-\d{2}-\d{2})", name)
    if match is None:
        return None
    value = match.group(1)
    fmt = "%Y%m%d" if len(value) == 8 else "%Y-%m-%d"
    try:
        return datetime.strptime(value, fmt)
    except ValueError:
        return None


def _secure_dir(parent_fd: int, name: str) -> int:
    if not _safe_component(name) or not _NOFOLLOW or not _DIRECTORY:
        raise OSError(f"cannot safely open guard directory: {name}")
    return os.open(name, os.O_RDONLY | _DIRECTORY | _NOFOLLOW, dir_fd=parent_fd)


def _read_owner_at(directory_fd: int) -> tuple[dict[str, object] | None, str | None]:
    owner, error, exists = _read_json_object_at(directory_fd, "owner.json")
    if not exists:
        return None, "owner.json is missing"
    return owner, error


def _valid_timestamp(value: object) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return False
    return parsed.tzinfo is not None


def _local_git(
    main_checkout: Path, arguments: Sequence[str]
) -> subprocess.CompletedProcess[str] | None:
    environment = os.environ.copy()
    for name in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE"):
        environment.pop(name, None)
    environment["GIT_CONFIG_GLOBAL"] = "/dev/null"
    environment["GIT_CONFIG_NOSYSTEM"] = "1"
    try:
        return subprocess.run(
            ["git", *arguments],
            cwd=main_checkout,
            check=False,
            capture_output=True,
            text=True,
            timeout=20,
            env=environment,
        )
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None


@lru_cache(maxsize=8)
def _local_origin_refs(main_checkout: str) -> tuple[tuple[str, str], ...] | None:
    result = _local_git(
        Path(main_checkout),
        ["for-each-ref", "--format=%(refname)%00%(objectname)", "refs/remotes/origin"],
    )
    if result is None or result.returncode != 0:
        return None
    refs: list[tuple[str, str]] = []
    for line in result.stdout.splitlines():
        ref, separator, commit = line.partition("\0")
        if separator and ref and commit:
            refs.append((ref, commit))
    return tuple(refs)


@lru_cache(maxsize=8)
def _local_main_merges(main_checkout: str) -> tuple[tuple[str, str, int], ...] | None:
    result = _local_git(
        Path(main_checkout),
        [
            "log",
            "--first-parent",
            "--merges",
            "--format=%P%x00%ct",
            "refs/remotes/origin/main",
        ],
    )
    if result is None or result.returncode != 0:
        return None
    merges: list[tuple[str, str, int]] = []
    for line in result.stdout.splitlines():
        parents_text, separator, timestamp_text = line.partition("\0")
        parents = parents_text.split()
        if not separator or len(parents) != 2:
            continue
        try:
            committed_at = int(timestamp_text)
        except ValueError:
            continue
        merges.append((parents[0], parents[1], committed_at))
    return tuple(merges)


@lru_cache(maxsize=128)
def _local_unique_commit_count(main_checkout: str, first: str, second: str) -> int | None:
    result = _local_git(Path(main_checkout), ["rev-list", "--count", f"{first}..{second}"])
    if result is None or result.returncode != 0:
        return None
    try:
        return int(result.stdout.strip())
    except ValueError:
        return None


def _infer_merged_done(owner: dict[str, object], main_checkout: Path) -> bool | None:
    created_at = owner.get("created_at")
    if not _valid_timestamp(created_at):
        return None
    try:
        created_epoch = datetime.fromisoformat(cast(str, created_at)).timestamp()
    except (ValueError, OverflowError):
        return None
    branch = owner.get("branch")
    if branch is None:
        return False
    if not isinstance(branch, str) or not branch.strip():
        return None

    refs = _local_origin_refs(str(main_checkout))
    if refs is None:
        return None
    refs_by_name = dict(refs)
    branch_tip = refs_by_name.get(f"refs/remotes/origin/{branch}")
    if branch_tip is None or "refs/remotes/origin/main" not in refs_by_name:
        return False

    merges = _local_main_merges(str(main_checkout))
    if merges is None:
        return None
    for first_parent, second_parent, committed_at in merges:
        if second_parent != branch_tip or committed_at <= created_epoch:
            continue
        unique_commits = _local_unique_commit_count(str(main_checkout), first_parent, second_parent)
        if unique_commits is None:
            return None
        if unique_commits > 0:
            return True
    return False


def _completion_status_at(
    directory_fd: int, owner: dict[str, object], main_checkout: Path
) -> tuple[str, tuple[str, ...]]:
    code = owner.get("code")
    release_record, release_error, release_exists = _read_json_object_at(directory_fd, "RELEASED")
    done_record, done_error, done_exists = _read_json_object_at(directory_fd, "DONE")
    issues = tuple(error for error in (release_error, done_error) if error is not None)
    if issues:
        return "UNKNOWN", issues

    released = False
    if release_exists:
        if (
            release_record is None
            or release_record.get("code") != code
            or not _valid_timestamp(release_record.get("released_at"))
            or not isinstance(release_record.get("reason"), str)
            or not cast(str, release_record.get("reason")).strip()
        ):
            return "UNKNOWN", ("RELEASED marker is invalid",)
        released = True

    result: str | None = None
    if done_exists:
        if (
            done_record is None
            or done_record.get("code") != code
            or not _valid_timestamp(done_record.get("finished_at"))
            or not isinstance(done_record.get("result"), str)
            or not cast(str, done_record.get("result")).strip()
            or not isinstance(done_record.get("reason"), str)
            or not cast(str, done_record.get("reason")).strip()
        ):
            return "UNKNOWN", ("DONE marker is invalid",)
        result = cast(str, done_record["result"])

    if released and result is not None:
        return "UNKNOWN", ("RELEASED and DONE markers conflict",)
    if result is not None:
        display_result = result if result.isdecimal() else json.dumps(result, ensure_ascii=False)
        return f"DONE(explicit, result={display_result})", ()
    if released:
        return "RELEASED", ()

    inferred = _infer_merged_done(owner, main_checkout)
    if inferred is None:
        return "UNKNOWN", ("local merge status is unavailable",)
    if inferred:
        return "DONE(inferred_merged)", ()
    return "ACTIVE", ()


def _owner_node(
    owner: dict[str, object], code: str, root_name: str, path: Path
) -> ContinuationNode:
    issues: list[str] = []
    created_value = owner.get("created_at")
    created_at: str | None = None
    if isinstance(created_value, str) and created_value.strip():
        try:
            parsed = datetime.fromisoformat(created_value)
            if parsed.tzinfo is None:
                raise ValueError("timezone missing")
            created_at = created_value
        except ValueError:
            issues.append("created_at is invalid")
    else:
        issues.append("created_at is missing")

    branch_value = owner.get("branch")
    branch: str | None = None
    if "branch" not in owner:
        issues.append("branch is missing")
    elif branch_value is not None:
        if isinstance(branch_value, str) and branch_value.strip():
            branch = branch_value
        else:
            issues.append("branch is invalid")

    pr_value = owner.get("pr")
    pr: int | None = None
    if "pr" not in owner:
        issues.append("pr is missing")
    elif pr_value is not None:
        if isinstance(pr_value, int) and not isinstance(pr_value, bool) and pr_value > 0:
            pr = pr_value
        else:
            issues.append("pr is invalid")

    parent_reason: str | None = None
    continued_value: str | None = None
    if "continued_from" not in owner:
        parent_reason = "continued_from is missing"
        issues.append(parent_reason)
    elif owner["continued_from"] is not None:
        value = owner["continued_from"]
        if isinstance(value, str) and _safe_component(value):
            continued_value = value
        else:
            parent_reason = "continued_from is invalid"
            issues.append(parent_reason)

    goal_value = owner.get("goal_normalized")
    goal_raw = owner.get("goal_raw")
    if goal_value is None:
        goal_value = owner.get("goal")
    if goal_value is None and isinstance(goal_raw, str):
        goal_value = goal_raw
    goal_normalized: str | None = None
    if isinstance(goal_value, str):
        goal_normalized = _normalize_goal(goal_value)
        if not goal_normalized:
            issues.append("goal normalization value is empty")
    elif goal_value is not None:
        issues.append("goal normalization value is invalid")
    if (
        isinstance(owner.get("goal_normalized"), str)
        and isinstance(goal_raw, str)
        and _normalize_goal(cast(str, owner["goal_normalized"])) != _normalize_goal(goal_raw)
    ):
        issues.append("goal_normalized conflicts with goal_raw")

    return ContinuationNode(
        code=code,
        root_name=root_name,
        created_at=created_at,
        branch=branch,
        pr=pr,
        continued_from=continued_value,
        parent_reason=parent_reason,
        goal_normalized=goal_normalized,
        released=None,
        path=path,
        issues=issues,
    )


def _node_signature(node: ContinuationNode) -> tuple[object, ...]:
    return (
        node.code,
        node.created_at,
        node.branch,
        node.pr,
        node.continued_from,
        node.goal_normalized,
    )


def _scan_continuations(main_checkout: Path, now: datetime) -> ContinuationScan:
    taipei = ZoneInfo("Asia/Taipei")
    local_now = now.astimezone(taipei)
    today = local_now.date()
    root_names = _guard_root_names(local_now)
    scratch_path = main_checkout / ".task-data" / "_scratch"
    errors: list[str] = []
    records: list[tuple[ContinuationNode, bool]] = []
    completion_by_code: dict[str, set[str]] = defaultdict(set)
    direct_codes: set[tuple[str, str]] = set()
    root_uncertain = False
    repo_fd: int | None = None
    task_data_fd: int | None = None
    scratch_fd: int | None = None
    try:
        repo_fd = os.open(main_checkout, os.O_RDONLY | _DIRECTORY | _NOFOLLOW)
        task_data_fd = _secure_dir(repo_fd, ".task-data")
        scratch_fd = _secure_dir(task_data_fd, "_scratch")
        scratch_before = sorted(os.listdir(scratch_fd))
        for name in scratch_before:
            if name.startswith("run-guard-") and _guard_root_date(name) is None:
                errors.append(f"unsupported guard directory format: {scratch_path / name}")

        for root_name in root_names:
            root_path = scratch_path / root_name
            try:
                root_fd = _secure_dir(scratch_fd, root_name)
            except FileNotFoundError:
                continue
            except OSError as exc:
                errors.append(f"guard directory cannot be opened safely: {root_path} ({exc})")
                root_uncertain = True
                continue
            try:
                root_stat = os.fstat(root_fd)
                before = sorted(os.listdir(root_fd))
                for name in before:
                    path = root_path / name
                    if not _safe_component(name):
                        errors.append(f"invalid guard entry name: {path}")
                        continue
                    is_component = name.startswith(_COMPONENT_PREFIXES)
                    try:
                        entry_fd = _secure_dir(root_fd, name)
                    except OSError as exc:
                        errors.append(f"guard entry cannot be opened safely: {path} ({exc})")
                        continue
                    entry_stat = os.fstat(entry_fd)
                    owner, owner_error = _read_owner_at(entry_fd)
                    owner_code = owner.get("code") if owner is not None else None
                    is_direct = not is_component or owner_code == name
                    if is_direct:
                        direct_codes.add((root_name, name))
                    if owner_error is not None:
                        if not (is_component and owner_error == "owner.json is missing"):
                            errors.append(f"{owner_error}: {path / 'owner.json'}")
                    elif owner is not None:
                        if not isinstance(owner_code, str) or not _safe_component(owner_code):
                            errors.append(f"owner code is invalid: {path / 'owner.json'}")
                        elif is_direct and owner_code != name:
                            errors.append(
                                f"owner code does not match directory: {path / 'owner.json'}"
                            )
                        else:
                            node = _owner_node(owner, owner_code, root_name, path)
                            node.completion_status, completion_issues = _completion_status_at(
                                entry_fd, owner, main_checkout
                            )
                            node.issues.extend(completion_issues)
                            errors.extend(f"{issue}: {path}" for issue in completion_issues)
                            if is_direct:
                                completion_by_code[owner_code].add(node.completion_status)
                            records.append((node, is_direct))
                    if is_component:
                        claims_fd: int | None = None
                        try:
                            claims_fd = _secure_dir(entry_fd, "claims")
                        except FileNotFoundError:
                            if owner_error == "owner.json is missing":
                                errors.append(f"component directory has no owner or claims: {path}")
                        except OSError as exc:
                            errors.append(
                                "claims directory cannot be opened safely: "
                                f"{path / 'claims'} ({exc})"
                            )
                        if claims_fd is not None:
                            try:
                                claims_stat = os.fstat(claims_fd)
                                claims_before = sorted(os.listdir(claims_fd))
                                for claim_name in claims_before:
                                    claim_path = path / "claims" / claim_name
                                    try:
                                        claim_fd = _secure_dir(claims_fd, claim_name)
                                    except OSError as exc:
                                        errors.append(
                                            "claim entry cannot be opened safely: "
                                            f"{claim_path} ({exc})"
                                        )
                                        continue
                                    claim_identity: tuple[int, int] | None = None
                                    try:
                                        claim_stat = os.fstat(claim_fd)
                                        claim_identity = (claim_stat.st_dev, claim_stat.st_ino)
                                        claim_owner, claim_error = _read_owner_at(claim_fd)
                                        if claim_error is not None or claim_owner is None:
                                            errors.append(
                                                f"{claim_error or 'owner.json is unavailable'}: "
                                                f"{claim_path / 'owner.json'}"
                                            )
                                            continue
                                        claim_code = claim_owner.get("code")
                                        if (
                                            not isinstance(claim_code, str)
                                            or claim_code != claim_name
                                        ):
                                            errors.append(
                                                "claim code does not match directory: "
                                                f"{claim_path / 'owner.json'}"
                                            )
                                            continue
                                        claim_node = _owner_node(
                                            claim_owner, claim_code, root_name, claim_path
                                        )
                                        claim_node.completion_status, completion_issues = (
                                            _completion_status_at(
                                                claim_fd, claim_owner, main_checkout
                                            )
                                        )
                                        claim_node.issues.extend(completion_issues)
                                        errors.extend(
                                            f"{issue}: {claim_path}" for issue in completion_issues
                                        )
                                        records.append((claim_node, False))
                                    finally:
                                        try:
                                            linked_claim = os.stat(
                                                claim_name,
                                                dir_fd=claims_fd,
                                                follow_symlinks=False,
                                            )
                                        except OSError as exc:
                                            errors.append(
                                                "claim entry changed while scanning: "
                                                f"{claim_path} ({exc})"
                                            )
                                        else:
                                            if (
                                                claim_identity is None
                                                or (
                                                    linked_claim.st_dev,
                                                    linked_claim.st_ino,
                                                )
                                                != claim_identity
                                            ):
                                                errors.append(
                                                    "claim entry was replaced while scanning: "
                                                    f"{claim_path}"
                                                )
                                        os.close(claim_fd)
                                if sorted(os.listdir(claims_fd)) != claims_before:
                                    errors.append(
                                        "claims directory changed while scanning: "
                                        f"{path / 'claims'}"
                                    )
                                linked_claims = os.stat(
                                    "claims", dir_fd=entry_fd, follow_symlinks=False
                                )
                                if (linked_claims.st_dev, linked_claims.st_ino) != (
                                    claims_stat.st_dev,
                                    claims_stat.st_ino,
                                ):
                                    errors.append(
                                        "claims directory was replaced while scanning: "
                                        f"{path / 'claims'}"
                                    )
                            except OSError as exc:
                                errors.append(
                                    "claims directory could not be fully scanned: "
                                    f"{path / 'claims'} ({exc})"
                                )
                            finally:
                                os.close(claims_fd)
                    try:
                        linked = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
                        if (linked.st_dev, linked.st_ino) != (entry_stat.st_dev, entry_stat.st_ino):
                            errors.append(f"guard entry was replaced while scanning: {path}")
                    except OSError as exc:
                        errors.append(f"guard entry changed while scanning: {path} ({exc})")
                    finally:
                        os.close(entry_fd)
                after = sorted(os.listdir(root_fd))
                if before != after:
                    errors.append(f"guard directory changed while scanning: {root_path}")
                linked_root = os.stat(root_name, dir_fd=scratch_fd, follow_symlinks=False)
                if (linked_root.st_dev, linked_root.st_ino) != (root_stat.st_dev, root_stat.st_ino):
                    errors.append(f"guard directory was replaced while scanning: {root_path}")
            except OSError as exc:
                errors.append(f"guard directory could not be fully scanned: {root_path} ({exc})")
                root_uncertain = True
            finally:
                os.close(root_fd)

        if sorted(os.listdir(scratch_fd)) != scratch_before:
            errors.append(f"scratch guard roots changed while scanning: {scratch_path}")
            root_uncertain = True
        scratch_stat = os.fstat(scratch_fd)
        task_stat = os.fstat(task_data_fd)
        linked_scratch = os.stat("_scratch", dir_fd=task_data_fd, follow_symlinks=False)
        linked_task = os.stat(".task-data", dir_fd=repo_fd, follow_symlinks=False)
        if (linked_scratch.st_dev, linked_scratch.st_ino) != (
            scratch_stat.st_dev,
            scratch_stat.st_ino,
        ) or (linked_task.st_dev, linked_task.st_ino) != (task_stat.st_dev, task_stat.st_ino):
            errors.append(f"scratch guard root was replaced while scanning: {scratch_path}")
            root_uncertain = True
    except OSError as exc:
        errors.append(f"guard root cannot be scanned safely: {scratch_path} ({exc})")
        root_uncertain = True
    finally:
        for descriptor in (scratch_fd, task_data_fd, repo_fd):
            if descriptor is not None:
                os.close(descriptor)

    # Multiple owner.json copies under branch/goal/PR indexes describe one code.
    unique: dict[tuple[str, str, str], ContinuationNode] = {}
    canonical: dict[tuple[str, str, str], bool] = {}
    for node, is_direct in records:
        key_time = node.created_at if node.created_at is not None else str(node.path)
        key = (node.root_name, node.code, key_time)
        prior = unique.get(key)
        if prior is None:
            unique[key] = node
            canonical[key] = is_direct
        elif _node_signature(prior) != _node_signature(node):
            errors.append(f"conflicting owner copies for code {node.code}")
            prior.issues.append("owner copies disagree")
        elif is_direct and not canonical[key]:
            prior.path = node.path
            canonical[key] = True

    nodes = list(unique.values())
    by_code: dict[str, list[ContinuationNode]] = defaultdict(list)
    for node in nodes:
        by_code[node.code].append(node)
        if node.parent_reason in {"continued_from is missing", "continued_from is invalid"}:
            errors.append(f"{node.parent_reason}: {node.path / 'owner.json'}")
        if (node.root_name, node.code) not in direct_codes:
            node.issues.append("canonical code directory is missing")
            errors.append(f"canonical code directory is missing for {node.code}")
    for code, matches in by_code.items():
        if len(matches) > 1:
            errors.append(f"code has multiple guard paths in the 7-day window: {code}")
            for node in matches:
                node.issues.append("same code appears on multiple guard paths in the 7-day window")

    for node in nodes:
        if node.continued_from is None:
            continue
        parents = by_code.get(node.continued_from, [])
        if len(parents) == 1:
            node.parent = parents[0]
            parents[0].children.append(node)
        elif not parents:
            node.parent_reason = f"parent {node.continued_from} not found within the 7-day window"
            node.issues.append(node.parent_reason)
            errors.append(node.parent_reason)
        else:
            node.parent_reason = f"parent {node.continued_from} has multiple matching paths"
            node.issues.append(node.parent_reason)
            errors.append(node.parent_reason)

    state_done: set[Path] = set()
    for start_node in nodes:
        trail: list[ContinuationNode] = []
        positions: dict[Path, int] = {}
        current: ContinuationNode | None = start_node
        while current is not None and current.path not in state_done:
            if current.path in positions:
                for cycle_node in trail[positions[current.path] :]:
                    cycle_node.issues.append("continuation cycle detected")
                errors.append("continuation cycle detected")
                break
            positions[current.path] = len(trail)
            trail.append(current)
            current = current.parent
        state_done.update(node.path for node in trail)

    for code, matches in by_code.items():
        completion_states = completion_by_code.get(code, set())
        completion_state = (
            "UNKNOWN"
            if root_uncertain or len(completion_states) > 1
            else next(iter(completion_states), matches[0].completion_status)
        )
        if len(completion_states) > 1:
            errors.append(f"conflicting completion state copies for code {code}")
        for node in matches:
            node.completion_status = completion_state
            node.released = (
                True
                if completion_state == "RELEASED"
                else False
                if completion_state != "UNKNOWN"
                else None
            )
            node.children.sort(
                key=lambda child: (
                    child.created_at or "",
                    child.code,
                    child.branch or "",
                    str(child.path),
                )
            )
    nodes.sort(
        key=lambda node: (
            node.created_at or "",
            node.code,
            node.branch or "",
            str(node.path),
        )
    )
    start = datetime.combine(today - timedelta(days=6), datetime.min.time(), tzinfo=taipei)
    end = datetime.combine(today, datetime.max.time(), tzinfo=taipei)
    return ContinuationScan(tuple(nodes), tuple(sorted(set(errors))), start, end)


def _format_node(node: ContinuationNode) -> str:
    branch = node.branch if node.branch is not None else "none"
    pr = f"#{node.pr}" if node.pr is not None else "none"
    target = node.goal_normalized if node.goal_normalized is not None else "none"
    released = "yes" if node.released is True else "no" if node.released is False else "UNKNOWN"
    created = node.created_at if node.created_at is not None else "UNKNOWN"
    return (
        f"{node.code} @ {created}; branch={branch}; PR={pr}; target={target}; "
        f"released={released}; completion={node.completion_status}; source={node.path}"
    )


def _error_summary(errors: tuple[str, ...]) -> tuple[str, ...]:
    counts: dict[str, int] = {}
    for error in errors:
        if error.startswith("continued_from is missing"):
            label = "continued_from is missing"
        elif error.startswith("owner.json is missing"):
            label = "owner.json is missing"
        elif error.startswith("owner.json exceeds 64 KiB"):
            label = "owner.json exceeds 64 KiB"
        elif "multiple guard paths" in error:
            label = "duplicate code paths"
        elif "cannot be opened safely" in error or "not a regular file" in error:
            label = "guard entry cannot be opened safely"
        elif "changed while scanning" in error or "replaced while scanning" in error:
            label = "guard data changed while scanning"
        else:
            label = "other invalid or incomplete records"
        counts[label] = counts.get(label, 0) + 1
    return tuple(f"{label}={counts[label]}" for label in sorted(counts))


def _report_continuations(
    guard_dir: Path, main_checkout: Path, now: datetime | None = None
) -> tuple[ContinuationScan, dict[str, object] | None, tuple[str, ...]]:
    local_now = now or datetime.now(ZoneInfo("Asia/Taipei"))
    scan = _scan_continuations(main_checkout, local_now)
    if guard_dir.parent.name not in _guard_root_names(local_now):
        return scan, None, (f"guard is outside the last 7 Taipei calendar days: {guard_dir}",)
    repo_fd: int | None = None
    task_fd: int | None = None
    scratch_fd: int | None = None
    root_fd: int | None = None
    guard_fd: int | None = None
    owner: dict[str, object] | None = None
    error: str | None = None
    try:
        repo_fd = os.open(main_checkout, os.O_RDONLY | _DIRECTORY | _NOFOLLOW)
        task_fd = _secure_dir(repo_fd, ".task-data")
        scratch_fd = _secure_dir(task_fd, "_scratch")
        root_fd = _secure_dir(scratch_fd, guard_dir.parent.name)
        guard_fd = _secure_dir(root_fd, guard_dir.name)
        owner, error = _read_owner_at(guard_fd)
    except OSError as exc:
        error = f"guard cannot be read safely: {exc}"
    finally:
        for descriptor in (guard_fd, root_fd, scratch_fd, task_fd, repo_fd):
            if descriptor is not None:
                os.close(descriptor)
    reasons = list(scan.errors)
    if error is not None:
        reasons.append(f"{error}: {guard_dir / 'owner.json'}")
    if owner is None:
        return scan, None, tuple(sorted(set(reasons)))
    code = owner.get("code")
    if not isinstance(code, str) or not _safe_component(code):
        reasons.append(f"selected owner code is invalid: {guard_dir / 'owner.json'}")
        return scan, owner, tuple(sorted(set(reasons)))
    matches = [
        node for node in scan.nodes if node.code == code and node.root_name == guard_dir.parent.name
    ]
    if len(matches) != 1:
        reasons.append(f"selected guard does not map to one node: {guard_dir / 'owner.json'}")
        return scan, owner, tuple(sorted(set(reasons)))
    selected = matches[0]
    check = _owner_node(owner, code, guard_dir.parent.name, guard_dir)
    if _node_signature(selected) != _node_signature(check):
        reasons.append(f"selected owner changed while scanning: {guard_dir / 'owner.json'}")
    values: dict[str, str | int | None] = {
        "code": selected.code,
        "branch": selected.branch,
        "pr": selected.pr,
        "goal": selected.goal_normalized,
    }
    identity_error = _guard_identity_error(guard_dir.name, GuardMetadata(values, ()))
    if identity_error is not None:
        reasons.append(f"{identity_error}: {guard_dir / 'owner.json'}")
    reasons.extend(f"{issue}: {guard_dir / 'owner.json'}" for issue in check.issues)
    return scan, owner, tuple(sorted(set(reasons)))


def _print_continuation_report(
    scan: ContinuationScan,
    guard_dir: Path,
    owner: dict[str, object] | None,
    reasons: tuple[str, ...],
) -> None:
    all_reasons = [reason for reason in reasons if reason not in set(scan.errors)]
    code = owner.get("code") if owner is not None else None
    anchor = next(
        (
            node
            for node in scan.nodes
            if isinstance(code, str)
            and node.code == code
            and node.root_name == guard_dir.parent.name
        ),
        None,
    )
    if anchor is None:
        all_reasons.append("selected guard does not map to one continuation node")

    by_path = {node.path: node for node in scan.nodes}
    family_root = anchor
    related_paths: set[Path] = set()
    cycle = False
    if anchor is not None:
        current: ContinuationNode | None = anchor
        seen: set[Path] = set()
        while current is not None and current.path not in seen:
            seen.add(current.path)
            related_paths.add(current.path)
            family_root = current
            current = current.parent
        if current is not None:
            cycle = True
            all_reasons.append("continuation cycle detected")
        pending = [family_root] if family_root is not None else [anchor]
        expanded: set[Path] = set()
        while pending:
            node = pending.pop()
            if node.path in expanded:
                continue
            expanded.add(node.path)
            related_paths.add(node.path)
            pending.extend(reversed(node.children))
    ordered = sorted(
        (by_path[path] for path in related_paths),
        key=lambda node: (node.created_at or "", node.code, node.branch or "", str(node.path)),
    )
    for node in ordered:
        all_reasons.extend(f"{issue}: {node.path / 'owner.json'}" for issue in node.issues)

    print(f"接手鏈（本機唯讀；臺北日期 {scan.start:%Y-%m-%d} 至 {scan.end:%Y-%m-%d}，7 日）：")
    print(f"起點：{_format_node(anchor)}" if anchor else f"起點：UNKNOWN；source={guard_dir}")
    if anchor and anchor.parent:
        print(f"起點父節點：{_format_node(anchor.parent)}")
    elif anchor and anchor.parent_reason:
        print(f"起點父節點：UNKNOWN（{anchor.parent_reason}）")
    elif anchor:
        print("起點父節點：無（owner 明確記錄 continued_from=null）")
    print("父子關係：")
    if ordered:
        for node in ordered:
            parent = (
                node.parent.code
                if node.parent
                else (f"UNKNOWN（{node.parent_reason}）" if node.parent_reason else "無")
            )
            print(f"  父={parent} -> 子={_format_node(node)}")
    else:
        print("  UNKNOWN（沒有可確認的節點）")
    branches = [node for node in ordered if len(node.children) > 1]
    print("分支：")
    for node in branches:
        print(f"  {node.code} -> {', '.join(child.code for child in node.children)}")
    if not branches:
        print("  無已確認的多子節點分歧")
    leaves = [node for node in ordered if not node.children]
    print("葉節點（僅表示本次可讀範圍內沒有已讀到的子節點）：")
    for node in leaves:
        print(f"  {_format_node(node)}")
    if not leaves:
        print("  UNKNOWN")

    scan_summary = _error_summary(scan.errors)
    unique_reasons = sorted(set(all_reasons))
    state = (
        "UNKNOWN" if scan.errors or unique_reasons or cycle else "DIVERGED" if branches else "KNOWN"
    )
    print(f"資料狀態：{state}")
    if scan_summary:
        print("掃描缺口（只列彙總；不完整記錄不視為沒有接手者）：")
        for item in scan_summary:
            print(f"  {item}")
    if unique_reasons:
        print("原因：")
        for reason in unique_reasons:
            print(f"  {reason}")
    print("未查 GitHub；不以 PR 缺席推斷 BLOCKED，也不以 PID 或葉節點推斷執行狀態。")


def _read_owner(guard_dir: Path) -> GuardMetadata:
    descriptor: int | None = None
    try:
        descriptor = os.open(
            guard_dir, os.O_RDONLY | _DIRECTORY | _NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
        )
        raw, owner_error = _read_owner_at(descriptor)
    except OSError:
        return GuardMetadata({}, ("owner.json cannot be read safely",))
    finally:
        if descriptor is not None:
            os.close(descriptor)
    if raw is None:
        return GuardMetadata({}, (owner_error or "owner.json is unavailable",))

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
    if isinstance(created_at, str) and not _valid_timestamp(created_at):
        errors.append("created_at is not timezone-aware ISO-8601")
    return GuardMetadata(values, tuple(errors), raw)


def _guard_completion_status(guard_dir: Path, metadata: GuardMetadata, main_checkout: Path) -> str:
    if metadata.raw is None:
        return "UNKNOWN"
    try:
        descriptor = os.open(
            guard_dir, os.O_RDONLY | _DIRECTORY | _NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
        )
    except OSError:
        return "UNKNOWN"
    try:
        current, error = _read_owner_at(descriptor)
        if error is not None or current is None or current != metadata.raw:
            return "UNKNOWN"
        status, issues = _completion_status_at(descriptor, current, main_checkout)
        return status if not issues else "UNKNOWN"
    finally:
        os.close(descriptor)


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
        payload_value: object = _strict_json_loads(stdout)
    except _DuplicateJsonKey as exc:
        raise ValueError("gh returned JSON with duplicate keys") from exc
    except _NonStandardJsonConstant as exc:
        raise ValueError("gh returned JSON with non-standard constants") from exc
    except (ValueError, RecursionError) as exc:
        raise ValueError("gh returned invalid JSON") from exc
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
            payload_value: object = _strict_json_loads(result.stdout)
        except _DuplicateJsonKey:
            return None, "gh returned JSON with duplicate keys"
        except _NonStandardJsonConstant:
            return None, "gh returned JSON with non-standard constants"
        except (ValueError, RecursionError):
            return None, "gh returned invalid JSON"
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
            if candidate.get("headRefName") == branch and _head_repo_matches(candidate, repo)
        ]
        if len(matching) != 1:
            reason = "沒有唯一且來源 repo 相符的 PR" if matching else "找不到同 repo 的分支 PR"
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
    if (
        state == "OPEN"
        and isinstance(checks, list)
        and any(
            (check := _object_dict(item)) is not None
            and check.get("status") in {"QUEUED", "IN_PROGRESS"}
            for item in cast(list[object], checks)
        )
    ):
        return "原 PR 尚有檢查執行中，沿原任務線續看。"
    if (
        state == "OPEN"
        and isinstance(checks, list)
        and any(
            (check := _object_dict(item)) is not None
            and check.get("conclusion") not in {"SUCCESS", "SKIPPED", "NEUTRAL"}
            for item in cast(list[object], checks)
        )
    ):
        return "原 PR 有檢查失敗或未知，沿原任務線查看首個錯誤。"
    return "沿原任務線核對 PR 的後續驗收，不接手或釋放名額。"


def run(
    guard_value: str,
    cwd: Path,
    runner: CommandRunner,
    *,
    continuations: bool = False,
    now: datetime | None = None,
) -> int:
    try:
        main_checkout = _main_checkout(cwd, runner)
        guard_dir, date_dir = _valid_guard_location(guard_value, main_checkout)
    except (OSError, ValueError) as exc:
        print(f"本機 guard 狀態：UNKNOWN（{exc}）")
        print("下一步：先沿可確認的原任務線定位，不接手。")
        return 0

    print(f"Guard：{guard_dir}（{date_dir}）")
    if continuations:
        scan, owner, reasons = _report_continuations(guard_dir, main_checkout, now)
        _print_continuation_report(scan, guard_dir, owner, reasons)
        return 0

    metadata = _read_owner(guard_dir)
    print("本機 owner.json 欄位：")
    for name in ("code", "created_at", "branch", "pr", "goal"):
        print(f"  {name}={metadata.values.get(name, 'UNKNOWN')}")
    if metadata.errors:
        print("本機資料異常：" + "; ".join(metadata.errors))
    print(f"本機完成狀態：{_guard_completion_status(guard_dir, metadata, main_checkout)}")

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
        return run(
            args.guard,
            Path.cwd(),
            _subprocess_run,
            continuations=args.continuations,
        )
    except (OSError, ValueError) as exc:
        print(f"查詢失敗：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
