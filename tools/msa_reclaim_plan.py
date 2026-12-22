"""Build a read-only, consolidated reclaim plan for local project artifacts."""

# ruff: noqa: RUF001

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TypeVar, cast

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import msa_delete, msa_worktree_salvage
from tools.msa_space_snapshot import private_size_for_path

WORKTREE_CATEGORIES = (
    "DELETE_NOW",
    "SALVAGE_NOW",
    "RECENT",
    "DIRTY_NOT_SALVAGEABLE",
    "OPEN_PR",
    "UNPUSHED",
    "IGNORED_ARTIFACTS",
    "LOCKED",
    "PROTECTED",
    "ERROR",
)
OTHER_CATEGORIES = ("BACKUP_DELETE_NOW", "CLONE_DELETE_NOW", "CLONE_UNKNOWN")
SCRATCH_CATEGORIES = (
    "SCRATCH_INFRA",
    "SCRATCH_CLONE",
    "SCRATCH_HAS_DATABASE",
    "SCRATCH_ACTIVE",
    "SCRATCH_REFERENCED",
    "SCRATCH_OPEN",
    "SCRATCH_DELETE_NOW",
    "SCRATCH_UNKNOWN",
)
ALL_CATEGORIES = (*WORKTREE_CATEGORIES, *OTHER_CATEGORIES, *SCRATCH_CATEGORIES)
ORIGIN_MAIN_REF = "refs/heads/main"
SCRATCH_INFRA_NAMES = {
    "space-leases": "tools/msa_space_lease.py stores lease state here",
    "space-snapshots": "tools/msa_space_snapshot.py stores snapshots here",
    "msa_backup_retention_log": "tools/msa_backup_retention.py stores its log here",
    "msa_delete_log": "tools/msa_delete.py stores its log here",
    "msa_compress_log": "tools/msa_compress.py stores its log here",
    "merge_pending_audit": "tools/msa_delete.py stores merge audit state here",
    "worktree-salvage": "reserved by worktree salvage workflows",
    "post-merge-reclaim": "reserved post-merge reclaim state",
    "msa-guard-attempts": "reserved run-guard attempt state",
}
DATABASE_SUFFIXES = (".sqlite3", ".sqlite", ".db", "-wal", "-journal")

Runner = Callable[..., subprocess.CompletedProcess[str]]
DecisionFor = Callable[[Path], msa_delete.Decision]
PrivateSizeFor = Callable[[Path], int | None]
JsonObject = dict[str, object]
_Result = TypeVar("_Result")


def _run(argv: Sequence[str], *, cwd: Path, timeout: int = 180) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            list(argv),
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(list(argv), 127, "", str(exc))


def _require_success(
    runner: Runner, argv: Sequence[str], *, cwd: Path, source: str, timeout: int = 180
) -> subprocess.CompletedProcess[str]:
    result = runner(argv, cwd=cwd, timeout=timeout)
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "no details"
        raise RuntimeError(f"{source} exited {result.returncode}: {detail}")
    return result


def _parse_json(text: str, source: str) -> object:
    try:
        value: object = json.loads(text)
        return json.loads(json.dumps(value, ensure_ascii=False))
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise RuntimeError(f"{source} returned invalid JSON: {exc}") from exc


def _object(value: object, source: str) -> JsonObject:
    if not isinstance(value, dict):
        raise RuntimeError(f"{source} JSON is not an object")
    return cast(JsonObject, value)


def _object_list(value: object) -> list[JsonObject]:
    if not isinstance(value, list):
        return []
    values = cast(list[object], value)
    return [cast(JsonObject, item) for item in values if isinstance(item, dict)]


def _worktree_records(runner: Runner, root: Path) -> list[tuple[Path, str | None]]:
    result = _require_success(
        runner,
        ["git", "-C", str(root), "worktree", "list", "--porcelain", "-z"],
        cwd=root,
        source="git worktree list",
        timeout=60,
    )
    return msa_worktree_salvage.parse_worktree_records(os.fsencode(result.stdout))


def _same_path(left: Path, right: Path) -> bool:
    return os.path.normcase(os.path.normpath(str(left))) == os.path.normcase(
        os.path.normpath(str(right))
    )


def _reason_category(reasons: Sequence[str]) -> str:
    text = " ".join(reasons).casefold()
    if any(token in text for token in ("recent", "近期", "48 hours", "48 小時", "run guard")):
        return "RECENT"
    if "ignored" in text or "忽略" in text:
        return "IGNORED_ARTIFACTS"
    if "open pr" in text or "開啟中的 pr" in text or "開啟中 pr" in text:
        return "OPEN_PR"
    if "unpushed" in text or "未推送" in text:
        return "UNPUSHED"
    if "dirty" in text or "未提交" in text or "uncommitted" in text:
        return "DIRTY_NOT_SALVAGEABLE"
    return "ERROR"


def classify_worktrees(
    records: Sequence[tuple[Path, str | None]],
    *,
    main_checkout: Path,
    protected: msa_delete.ProtectionSnapshot,
    delete_preview: DecisionFor,
    salvage_preview: JsonObject,
    salvage_complete: bool = True,
    private_size: PrivateSizeFor = lambda _path: None,
) -> list[JsonObject]:
    """Return exactly one worktree category for each porcelain record."""
    prepared = msa_delete.prepare_protected_paths(protected)
    candidates = _object_list(salvage_preview.get("candidates", []))
    candidate_paths = {
        os.path.normpath(value)
        for item in candidates
        if isinstance((value := item.get("path")), str)
    }
    kept_reasons = salvage_preview.get("kept", {})
    items: list[JsonObject] = []
    for index, (path, lock_reason) in enumerate(records, start=1):
        if index == 1 or index % 5 == 0:
            print(
                f"msa_reclaim_plan: worktree assessment {index}/{len(records)}",
                file=sys.stderr,
                flush=True,
            )
        reason: str
        decision: msa_delete.Decision | None = None
        if _same_path(path, main_checkout):
            category, reason = "PROTECTED", "primary checkout"
        elif lock_reason is not None:
            category, reason = "LOCKED", f"git worktree lock: {lock_reason or '(no reason)'}"
        else:
            overlap = msa_delete.protected_overlap(path, protected, prepared)
            if overlap is not None:
                category, reason = "PROTECTED", f"protected by {overlap.source}: {overlap.path}"
            elif protected.errors or protected.gh_error:
                category = "ERROR"
                reason = "; ".join([*protected.errors, protected.gh_error or ""])
            else:
                try:
                    decision = delete_preview(path)
                except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                    category, reason = "ERROR", f"msa_delete preview failed: {exc}"
                else:
                    reason = decision.reason
                    if decision.allowed:
                        category = "DELETE_NOW"
                    elif os.path.normpath(str(path)) in candidate_paths:
                        category = "SALVAGE_NOW"
                        reason = "salvage preview candidate; " + reason
                    elif not salvage_complete:
                        category = "ERROR"
                        reason = "salvage preview source failed; " + reason
                    else:
                        raw_kept: object = (
                            cast(JsonObject, kept_reasons).get(str(path), [])
                            if isinstance(kept_reasons, dict)
                            else []
                        )
                        salvage_reasons = (
                            [str(value) for value in cast(list[object], raw_kept)]
                            if isinstance(raw_kept, list)
                            else []
                        )
                        category = _reason_category([reason, *salvage_reasons])
                        if salvage_reasons:
                            reason = "; ".join([reason, *salvage_reasons])

        decision_size = decision.size_bytes if decision is not None else None
        logical_bytes = decision_size
        if category == "SALVAGE_NOW":
            candidate = next(
                (
                    item
                    for item in candidates
                    if isinstance(item.get("path"), str)
                    and _same_path(Path(cast(str, item.get("path"))), path)
                ),
                None,
            )
            if candidate is not None and isinstance(candidate.get("size"), int):
                logical_bytes = candidate["size"]
        private_bytes = private_size(path) if category in {"DELETE_NOW", "SALVAGE_NOW"} else None
        items.append(
            {
                "path": str(path),
                "category": category,
                "reason": reason,
                "logical_bytes": logical_bytes,
                "private_bytes": private_bytes,
                "data_source": (
                    "git worktree list; msa_delete preview; msa_worktree_salvage preview"
                ),
            }
        )
    return items


def _private_size(path: Path) -> int | None:
    try:
        return private_size_for_path(path)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return None


def _clone_task_code(path: str, scratch_root: Path) -> str | None:
    try:
        relative = Path(path).relative_to(scratch_root)
    except ValueError:
        return None
    return relative.parts[0] if relative.parts else None


def _unknown_clones(report: JsonObject, scratch_root: Path) -> list[JsonObject]:
    items: list[JsonObject] = []
    raw_items = report.get("items", [])
    if not isinstance(raw_items, list):
        raise RuntimeError("holders output is missing its items list")
    for value in _object_list(cast(object, raw_items)):
        if value.get("status") != "UNKNOWN":
            continue
        path = value.get("path")
        if not isinstance(path, str):
            raise RuntimeError("UNKNOWN clone has no path")
        raw_errors = value.get("errors", [])
        errors = (
            [str(item) for item in cast(list[object], raw_errors)]
            if isinstance(raw_errors, list)
            else []
        )
        size = value.get("clone_size_bytes")
        items.append(
            {
                "path": path,
                "category": "CLONE_UNKNOWN",
                "reason": "; ".join(errors)
                or "holder status is UNKNOWN; excluded from deletion list",
                "logical_bytes": size if isinstance(size, int) else None,
                "private_bytes": None,
                "data_source": "msa_scratch_clone_guard holders",
                "holder": value.get("holder"),
                "version": value.get("source_version"),
                "task_code": _clone_task_code(path, scratch_root),
            }
        )
    return items


def _scratch_top_dirs(scratch_root: Path) -> list[Path]:
    try:
        with os.scandir(scratch_root) as entries:
            return sorted(
                (Path(entry.path) for entry in entries if entry.is_dir(follow_symlinks=False)),
                key=lambda path: path.name.casefold(),
            )
    except OSError as exc:
        raise RuntimeError(f"cannot enumerate _scratch: {exc}") from exc


def _scratch_metadata(path: Path) -> tuple[float, bool]:
    """Return newest descendant mtime and whether a database name occurs."""
    newest = path.lstat().st_mtime
    has_database = False

    def failed(error: OSError) -> None:
        raise error

    for current, directories, files in os.walk(
        path, topdown=True, followlinks=False, onerror=failed
    ):
        current_path = Path(current)
        directory_info = current_path.lstat()
        newest = max(newest, directory_info.st_mtime)
        for name in (*directories, *files):
            child = current_path / name
            info = child.lstat()
            newest = max(newest, info.st_mtime)
            folded = name.casefold()
            if folded.endswith(DATABASE_SUFFIXES):
                has_database = True
    return newest, has_database


def _scratch_du(runner: Runner, path: Path, root: Path) -> tuple[int | None, str | None]:
    try:
        result = runner(["du", "-sk", str(path)], cwd=root, timeout=20)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, str(exc)
    if result.returncode != 0:
        return (
            None,
            result.stderr.strip() or result.stdout.strip() or f"du exited {result.returncode}",
        )
    fields = result.stdout.split(maxsplit=1)
    if not fields or not fields[0].isdecimal():
        return None, "du returned an invalid size"
    return int(fields[0]) * 1024, None


def _scratch_infra_reasons(root: Path, output_dir: Path) -> dict[str, str]:
    reasons = dict(SCRATCH_INFRA_NAMES)
    try:
        output_name = output_dir.relative_to(root / ".task-data" / "_scratch").parts[0]
        reasons[output_name] = "this msa_reclaim_plan output directory"
    except (ValueError, IndexError):
        pass

    # Pick up other tools that pin an output directory directly below _scratch.
    pattern = re.compile(r"(?:\.task-data/)?_scratch/([A-Za-z0-9_.-]+)")
    tools_root = root / "tools"
    if tools_root.is_dir():
        for source in sorted(tools_root.glob("*.py")):
            try:
                text = source.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for match in pattern.finditer(text):
                name = match.group(1)
                if name not in {"", "_scratch"}:
                    reasons.setdefault(
                        name, f"hard-coded _scratch path in {source.relative_to(root)}"
                    )
    return reasons


def _path_under(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _holder_scratch_names(report: JsonObject, scratch_root: Path) -> set[str]:
    names: set[str] = set()
    for item in _object_list(report.get("items", [])):
        path = item.get("path")
        if not isinstance(path, str):
            continue
        candidate = Path(path)
        if _path_under(candidate, scratch_root) and candidate != scratch_root:
            names.add(candidate.relative_to(scratch_root).parts[0].casefold())
    return names


def _claim_data(
    runner: Runner, root: Path, scratch_root: Path, *, now_epoch: float
) -> tuple[dict[str, list[str]], str | None]:
    """Find recent, unfinished run-guard claims by their normalized output root."""
    owners: list[tuple[Path, JsonObject, float]] = []
    guard_roots = sorted(scratch_root.glob("run-guard-*"))
    try:
        for guard_root in guard_roots:
            if guard_root.is_symlink() or not guard_root.is_dir():
                continue
            for current, directories, files in os.walk(guard_root, topdown=True, followlinks=False):
                current_path = Path(current)
                directories[:] = [
                    name for name in directories if not (current_path / name).is_symlink()
                ]
                if "owner.json" not in files:
                    continue
                owner_path = current_path / "owner.json"
                value = _object(
                    _parse_json(owner_path.read_text(encoding="utf-8"), str(owner_path)),
                    str(owner_path),
                )
                created = value.get("created_at")
                if isinstance(created, str):
                    created_epoch = datetime.fromisoformat(created).timestamp()
                else:
                    created_epoch = owner_path.stat().st_mtime
                owners.append((owner_path, value, created_epoch))
    except (OSError, ValueError, RuntimeError) as exc:
        return {}, f"run-guard owner scan failed: {exc}"

    fresh = [entry for entry in owners if entry[2] >= now_epoch - 7 * 24 * 60 * 60]
    branches = {
        str(owner["branch"])
        for _path, owner, _created in fresh
        if isinstance(owner.get("branch"), str) and owner.get("branch")
    }
    refs: dict[str, str] = {}
    merges: list[tuple[str, str, int]] = []
    if branches:
        ref_result = runner(
            ["git", "for-each-ref", "--format=%(refname)%00%(objectname)", "refs/remotes/origin"],
            cwd=root,
            timeout=60,
        )
        merge_result = runner(
            [
                "git",
                "log",
                "--first-parent",
                "--merges",
                "--format=%P%x00%ct",
                "refs/remotes/origin/main",
            ],
            cwd=root,
            timeout=60,
        )
        if ref_result.returncode == 0:
            for line in ref_result.stdout.splitlines():
                name, separator, commit = line.partition("\0")
                if separator:
                    refs[name] = commit
        if merge_result.returncode == 0:
            for line in merge_result.stdout.splitlines():
                parents_text, separator, timestamp = line.partition("\0")
                parents = parents_text.split()
                if separator and len(parents) == 2:
                    try:
                        merges.append((parents[0], parents[1], int(timestamp)))
                    except ValueError:
                        continue

    done_codes = {
        (guard_root / child.name).name
        for guard_root in guard_roots
        if guard_root.is_dir() and not guard_root.is_symlink()
        for child in guard_root.iterdir()
        if (child / "DONE").exists() and child.is_dir() and not child.is_symlink()
    }
    by_scratch: dict[str, list[str]] = {}
    for owner_path, owner, created_epoch in fresh:
        normalized = owner.get("output_root_normalized")
        if not isinstance(normalized, str) or not normalized:
            continue
        parts = Path(normalized).parts
        if not parts or Path(normalized).is_absolute() or ".." in parts:
            return {}, f"invalid output_root_normalized in {owner_path}"
        code = owner.get("code")
        is_done = (owner_path.parent / "DONE").exists() or (
            isinstance(code, str) and code in done_codes
        )
        branch = owner.get("branch")
        if not is_done and isinstance(branch, str):
            branch_tip = refs.get(f"refs/remotes/origin/{branch}")
            if branch_tip:
                is_done = any(
                    second_parent == branch_tip and committed_at > created_epoch
                    for _first_parent, second_parent, committed_at in merges
                )
        if not is_done:
            label = str(code) if isinstance(code, str) else owner_path.parent.name
            by_scratch.setdefault(parts[0].casefold(), []).append(label)
    return by_scratch, None


def _scratch_references(
    root: Path, scratch_root: Path, names: set[str], *, cutoff_epoch: float
) -> tuple[dict[str, str], str | None]:
    references: dict[str, str] = {}
    try:
        protected_file = root / "tools/protected_paths.txt"
        protected_lines = protected_file.read_text(encoding="utf-8").splitlines()
        for name in names:
            if any(name in line.casefold() for line in protected_lines):
                references[name] = "name or path appears in tools/protected_paths.txt"

        recent_files: list[Path] = []
        next_rounds = sorted(scratch_root.glob("next-round-*"))
        for directory in next_rounds:
            if directory.is_symlink() or not directory.is_dir():
                continue
            for current, directories, files in os.walk(directory, followlinks=False):
                current_path = Path(current)
                directories[:] = [
                    value for value in directories if not (current_path / value).is_symlink()
                ]
                for filename in files:
                    file_path = current_path / filename
                    if file_path.suffix.casefold() not in {
                        ".md",
                        ".txt",
                        ".prompt",
                    } and not file_path.name.casefold().startswith("prompt"):
                        continue
                    if file_path.stat().st_mtime >= cutoff_epoch:
                        recent_files.append(file_path)
        for base_name in ("src", "tools", "config"):
            scan_root = root / base_name
            if not scan_root.is_dir():
                continue
            for current, directories, files in os.walk(scan_root, followlinks=False):
                current_path = Path(current)
                directories[:] = [
                    value for value in directories if not (current_path / value).is_symlink()
                ]
                for filename in files:
                    file_path = current_path / filename
                    if file_path.stat().st_mtime >= cutoff_epoch:
                        recent_files.append(file_path)
        pending = names.difference(references)
        if pending:
            alternatives = "|".join(
                re.escape(name) for name in sorted(pending, key=len, reverse=True)
            )
            match_names = re.compile(alternatives) if alternatives else None
            for source in recent_files:
                content = source.read_text(encoding="utf-8", errors="replace").casefold()
                if match_names is None:
                    continue
                for match in match_names.finditer(content):
                    references.setdefault(
                        match.group(0), f"referenced by recent file {source.relative_to(root)}"
                    )
        return references, None
    except (OSError, ValueError, re.error) as exc:
        return {}, f"scratch reference scan failed: {exc}"


def _scratch_open_paths(
    runner: Runner, root: Path, output_dir: Path
) -> tuple[set[str], str | None]:
    sentinel = output_dir / ".msa-reclaim-lsof-sentinel"
    try:
        with sentinel.open("x", encoding="utf-8"):
            pass
        with sentinel.open("r", encoding="utf-8"):
            result = runner(
                ["lsof", "-nP", "-w", "-F", "pn", "-u", str(os.getuid())],
                cwd=root,
                timeout=60,
            )
    except (OSError, subprocess.SubprocessError) as exc:
        return set(), f"lsof per-user coverage failed: {exc}"
    sentinel_real = os.path.realpath(sentinel)
    fields = [line[1:] for line in result.stdout.splitlines() if line.startswith("n")]
    if result.returncode != 0 or result.stderr or sentinel_real not in fields:
        detail = (
            result.stderr.strip()
            or f"lsof exit={result.returncode}; sentinel visible={sentinel_real in fields}"
        )
        return set(), f"lsof per-user coverage failed: {detail}"
    return {os.path.normpath(value) for value in fields if value}, None


def classify_scratch(
    scratch_root: Path,
    *,
    output_dir: Path,
    root: Path,
    runner: Runner,
    holders_report: JsonObject,
    now_epoch: float,
) -> tuple[list[JsonObject], list[dict[str, str]]]:
    """Classify each top-level scratch directory exactly once, without changing it."""
    paths = _scratch_top_dirs(scratch_root)
    names = {path.name.casefold() for path in paths}
    infra = {
        name.casefold(): reason for name, reason in _scratch_infra_reasons(root, output_dir).items()
    }
    clone_names = _holder_scratch_names(holders_report, scratch_root)
    # Legacy clone directories without holder files are also reserved by clone guard.
    for path in paths:
        try:
            for current, directories, _files in os.walk(path, followlinks=False):
                directories[:] = [
                    name for name in directories if not (Path(current) / name).is_symlink()
                ]
                for name in directories:
                    folded = name.casefold()
                    if folded.startswith(".msa-") and "clone" in folded:
                        clone_names.add(path.name.casefold())
        except OSError:
            continue

    claims, claim_error = _claim_data(runner, root, scratch_root, now_epoch=now_epoch)
    references, reference_error = _scratch_references(
        root, scratch_root, names, cutoff_epoch=now_epoch - 7 * 24 * 60 * 60
    )
    open_paths, lsof_error = _scratch_open_paths(runner, root, output_dir)
    global_failures: list[dict[str, str]] = []
    for source, error in (
        ("scratch_claims", claim_error),
        ("scratch_references", reference_error),
        ("scratch_lsof", lsof_error),
    ):
        if error:
            global_failures.append({"source": source, "error": error})

    items: list[JsonObject] = []
    for path in paths:
        try:
            newest, has_database = _scratch_metadata(path)
        except OSError as exc:
            items.append(
                {
                    "path": str(path),
                    "category": "SCRATCH_UNKNOWN",
                    "reason": f"cannot read directory metadata: {exc}",
                    "logical_bytes": None,
                    "newest_mtime": None,
                    "task_code": None,
                }
            )
            continue
        size, size_error = _scratch_du(runner, path, root)
        task_codes = sorted(claims.get(path.name.casefold(), []))
        reason: str
        category: str
        if size_error is not None:
            category, reason, size = "SCRATCH_UNKNOWN", f"du failed: {size_error}", None
        elif lsof_error is not None:
            category, reason = "SCRATCH_UNKNOWN", lsof_error
        elif claim_error is not None:
            category, reason = "SCRATCH_UNKNOWN", claim_error
        elif reference_error is not None:
            category, reason = "SCRATCH_UNKNOWN", reference_error
        elif path.name.casefold().startswith("run-guard-"):
            category, reason = "SCRATCH_INFRA", "run-guard owner and completion records"
        elif path.name.casefold().startswith("next-round-"):
            category, reason = "SCRATCH_INFRA", "next-round task list is retained infrastructure"
        elif path.name.casefold() in infra:
            category, reason = "SCRATCH_INFRA", infra[path.name.casefold()]
        elif path.name.casefold() in clone_names:
            category, reason = (
                "SCRATCH_CLONE",
                "contains a clone recognized by msa_scratch_clone_guard",
            )
        elif has_database:
            category, reason = (
                "SCRATCH_HAS_DATABASE",
                "contains a SQLite database or WAL/journal sidecar",
            )
        elif task_codes:
            category, reason = "SCRATCH_ACTIVE", "unfinished run-guard claim within the last 7 days"
        elif newest >= now_epoch - 7 * 24 * 60 * 60:
            category, reason = "SCRATCH_ACTIVE", "latest descendant mtime is within the last 7 days"
        elif path.name.casefold() in references:
            category, reason = "SCRATCH_REFERENCED", references[path.name.casefold()]
        elif any(
            value == str(path) or value.startswith(str(path) + os.sep) for value in open_paths
        ):
            category, reason = "SCRATCH_OPEN", "lsof found an open file below this directory"
        else:
            category, reason = (
                "SCRATCH_DELETE_NOW",
                "older than 7 days; no database, claim, reference, or open file",
            )
        items.append(
            {
                "path": str(path),
                "category": category,
                "reason": reason,
                "logical_bytes": size,
                "newest_mtime": datetime.fromtimestamp(newest, UTC).isoformat(timespec="seconds"),
                "task_code": ",".join(task_codes) if task_codes else None,
            }
        )
    return items, global_failures


def _holders_report(stdout: str) -> JsonObject:
    if not stdout.startswith("JSON\n") or "\nTABLE\n" not in stdout:
        raise RuntimeError("holders output did not contain the JSON section")
    payload = stdout[len("JSON\n") :].split("\nTABLE\n", maxsplit=1)[0]
    return _object(_parse_json(payload, "holders"), "holders")


def _main_comparison(runner: Runner, root: Path) -> JsonObject:
    head = _require_success(
        runner, ["git", "rev-parse", "HEAD"], cwd=root, source="checkout HEAD", timeout=30
    ).stdout.strip()
    local_origin = _require_success(
        runner,
        ["git", "rev-parse", "refs/remotes/origin/main"],
        cwd=root,
        source="local origin/main",
        timeout=30,
    ).stdout.strip()
    remote_output = _require_success(
        runner,
        ["git", "ls-remote", "origin", ORIGIN_MAIN_REF],
        cwd=root,
        source="remote main",
        timeout=60,
    ).stdout.strip()
    remote = remote_output.split(maxsplit=1)[0] if remote_output else ""
    if not remote:
        raise RuntimeError("remote main returned no commit")
    return {
        "checkout_head": head,
        "local_origin_main": local_origin,
        "remote_main": remote,
        "matches_remote_main": head == remote,
    }


def _retention_items(report: JsonObject) -> list[JsonObject]:
    rows = report.get("rows")
    if not isinstance(rows, list):
        raise RuntimeError("retention output is missing its rows list")
    items: list[JsonObject] = []
    for value in _object_list(cast(object, rows)):
        if value.get("action") != "DELETE":
            continue
        path = value.get("path")
        if not isinstance(path, str):
            raise RuntimeError("retention DELETE row has no path")
        items.append(
            {
                "path": path,
                "category": "BACKUP_DELETE_NOW",
                "reason": value.get("reason", "retention preview marked DELETE"),
                "logical_bytes": value.get("logical_bytes")
                if isinstance(value.get("logical_bytes"), int)
                else None,
                "private_bytes": value.get("private_bytes")
                if isinstance(value.get("private_bytes"), int)
                else None,
                "data_source": "msa_backup_retention --json",
            }
        )
    return items


def _clone_delete_items(report: JsonObject, private_size: PrivateSizeFor) -> list[JsonObject]:
    rows = report.get("items")
    if not isinstance(rows, list):
        raise RuntimeError("holders output is missing its items list")
    items: list[JsonObject] = []
    for value in _object_list(cast(object, rows)):
        if value.get("delete_candidate") is not True:
            continue
        assets = value.get("delete_assets")
        if not isinstance(assets, list):
            raise RuntimeError("clone deletion candidate has no assets list")
        for asset in cast(list[object], assets):
            if not isinstance(asset, str):
                raise RuntimeError("clone deletion candidate has a non-string path")
            is_clone = asset == value.get("path")
            items.append(
                {
                    "path": asset,
                    "category": "CLONE_DELETE_NOW",
                    "reason": (
                        f"holders preview STATUS={value.get('status')}; "
                        f"holder={value.get('holder')}"
                    ),
                    "logical_bytes": value.get("clone_size_bytes") if is_clone else None,
                    "private_bytes": private_size(Path(asset)),
                    "data_source": "msa_scratch_clone_guard holders delete list",
                    "holder": value.get("holder"),
                    "version": value.get("source_version"),
                }
            )
    return items


def count_categories(items: Sequence[JsonObject], categories: Sequence[str]) -> dict[str, int]:
    found = Counter(str(item.get("category")) for item in items)
    return {category: found.get(category, 0) for category in categories}


def owner_commands(
    *,
    root: Path,
    output_dir: Path,
    main: JsonObject,
    source_statuses: JsonObject,
    source_failures: Sequence[JsonObject],
    backup_count: int | None,
    clone_count: int | None,
    delete_count: int | None,
    salvage_count: int | None,
    scratch_count: int | None = None,
    scratch_only: bool = False,
) -> str:
    python = root / ".venv/bin/python"
    retention_status = source_statuses.get("retention")
    holders_status = source_statuses.get("holders")
    commands: list[str] = [
        "# 所有數字都是預覽估算。執行期間不要合併 PR；需要確認時，y 要在同一分頁輸入。"
    ]
    if main.get("matches_remote_main") is False:
        commands.append(
            "1. 主 checkout 落後遠端 main 時："
            f"cd {shlex.quote(str(root))} && "
            f"{shlex.join([str(python), str(root / 'tools/msa_update_main.py')])}"
        )
    elif main.get("matches_remote_main") is True:
        commands.append("1. 主 checkout 與遠端 main 一致；無需執行 msa_update_main。")
    else:
        commands.append("1. main 比對失敗；不要把狀態當成已同步，請先重新產生計畫。")
    if any(failure.get("source") == "worktree_protection" for failure in source_failures):
        commands.append(
            "2. 保護來源逾時，請稍後重跑；本次 worktree 刪除數量未知，暫停所有刪除步驟。"
        )
        return "\n".join(commands) + "\n"
    if source_failures:
        failed_sources = ", ".join(
            str(failure.get("source", "unknown")) for failure in source_failures
        )
        commands.append(
            "2. 部分來源失敗（" + failed_sources + "）；數量不完整，請在修復來源後重跑計畫。"
        )
        commands.append("3–6. 暫停使用本次清單；請改用完整重跑後產生的 Owner 指令。")
        return "\n".join(commands) + "\n"
    if scratch_only:
        if scratch_count is None:
            commands.append("2. _scratch 刪除數量未知；先修復來源並重跑計畫。")
        elif scratch_count:
            commands.append(
                "2. _scratch 舊任務輸出：執行前會重新預覽；被 msa_delete 擋下的項目會自動略過："
                + shlex.join(
                    [
                        str(python),
                        str(root / "tools/msa_delete.py"),
                        "--execute",
                        "--from-list",
                        str(output_dir / "scratch-delete.txt"),
                    ]
                )
            )
        else:
            commands.append("2. SCRATCH_DELETE_NOW 為 0；無需執行 msa_delete。")
        return "\n".join(commands) + "\n"
    retention_ok = (
        isinstance(retention_status, dict)
        and cast(JsonObject, retention_status).get("status") == "ok"
    )
    holders_ok = (
        isinstance(holders_status, dict) and cast(JsonObject, holders_status).get("status") == "ok"
    )
    if not retention_ok:
        commands.append("2. 備份 retention 來源失敗；數量未知，不能視為 0，請先重跑計畫。")
    elif backup_count:
        commands.append(
            f"2. 舊備份（{backup_count} 項，預覽估算）："
            f"{shlex.join([str(python), str(root / 'tools/msa_backup_retention.py'), '--execute'])}"
        )
    else:
        commands.append("2. 舊備份 DELETE 為 0；無需執行 msa_backup_retention。")
    if delete_count or clone_count:
        combined = output_dir / "delete-all-now.txt"
        clone_warning = (
            "holders 來源失敗；複本數量未知。worktree 清單可個別確認。 " if not holders_ok else ""
        )
        commands.append(
            "3. 已釋放複本與乾淨 worktree："
            + clone_warning
            + f"cat {shlex.quote(str(output_dir / 'worktrees-delete.txt'))} "
            + f"{shlex.quote(str(output_dir / 'clones.txt'))} > {shlex.quote(str(combined))} && "
            + shlex.join(
                [
                    str(python),
                    str(root / "tools/msa_delete.py"),
                    "--execute",
                    "--from-list",
                    str(combined),
                ]
            )
        )
    elif not holders_ok:
        commands.append("3. holders 來源失敗；複本數量未知，不能視為 0，請先重跑計畫。")
    else:
        commands.append("3. DELETE_NOW worktree 與複本為 0；無需執行 msa_delete。")
    if scratch_count is None:
        commands.append("4. _scratch 刪除數量未知；先修復來源並重跑計畫。")
    elif scratch_count:
        commands.append(
            "4. _scratch 舊任務輸出（獨立於 worktree 清單；執行前會重新預覽，被擋項目自動略過）："
            + shlex.join(
                [
                    str(python),
                    str(root / "tools/msa_delete.py"),
                    "--execute",
                    "--from-list",
                    str(output_dir / "scratch-delete.txt"),
                ]
            )
        )
    else:
        commands.append("4. SCRATCH_DELETE_NOW 為 0；無需執行 _scratch msa_delete。")
    if salvage_count:
        commands.append(
            "5. 準備 salvage："
            + shlex.join([str(python), str(root / "tools/msa_worktree_salvage.py"), "prepare"])
        )
        commands.append(
            "6. 使用 prepare 印出的 manifest 執行："
            + shlex.join(
                [
                    str(python),
                    str(root / "tools/msa_worktree_salvage.py"),
                    "--execute",
                    "--salvage",
                    "<prepare 印出的 manifest 絕對路徑>",
                ]
            )
        )
    else:
        commands.append("5–6. SALVAGE_NOW 為 0；無需準備或執行 salvage。")
    commands.append(
        "7. 確認上述步驟完成後清空垃圾桶，再檢查空間："
        + shlex.join(["osascript", "-e", 'tell application "Finder" to empty trash'])
        + f" && df -h {shlex.quote(str(root))}"
    )
    return "\n".join(commands) + "\n"


def build_plan(
    output_dir: Path,
    *,
    runtime: msa_delete.Runtime,
    now_epoch: float | None = None,
    scratch_only: bool = False,
    runner: Runner = _run,
    delete_preview: DecisionFor | None = None,
    protection_snapshot: msa_delete.ProtectionSnapshot | None = None,
    salvage_preview: Callable[[msa_delete.Runtime], JsonObject] = msa_worktree_salvage.preview,
    private_size: PrivateSizeFor = _private_size,
) -> tuple[JsonObject, int]:
    """Collect sources and assemble JSON-safe output; caller owns output writes."""
    root = (runtime.main_checkout or runtime.repo).resolve()
    scratch_root = root / ".task-data" / "_scratch"
    effective_now = time.time() if now_epoch is None else now_epoch
    failures: list[dict[str, str]] = []
    timings: dict[str, float] = {}
    items: list[JsonObject] = []
    sources: dict[str, object] = {}

    def timed(name: str, action: Callable[[], _Result]) -> _Result:
        started = time.monotonic()
        print(f"msa_reclaim_plan: checking {name}", file=sys.stderr, flush=True)
        try:
            return action()
        finally:
            timings[name] = round(time.monotonic() - started, 3)

    try:
        sources["main"] = timed("main", lambda: _main_comparison(runner, root))
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        failures.append({"source": "main", "error": str(exc)})
        sources["main"] = {"matches_remote_main": None}

    retention_report: JsonObject = {}
    if scratch_only:
        sources["retention"] = {"status": "not_run", "reason": "--scratch-only"}
    else:
        try:

            def retention_call() -> JsonObject:
                result = _require_success(
                    runner,
                    [
                        str(root / ".venv/bin/python"),
                        str(root / "tools/msa_backup_retention.py"),
                        "--json",
                    ],
                    cwd=root,
                    source="msa_backup_retention --json",
                    timeout=300,
                )
                return _object(
                    _parse_json(result.stdout, "msa_backup_retention --json"), "retention"
                )

            retention_report = timed("retention", retention_call)
            backup_items = _retention_items(retention_report)
            items.extend(backup_items)
            sources["retention"] = {"status": "ok", "delete_count": len(backup_items)}
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            failures.append({"source": "retention", "error": str(exc)})
            sources["retention"] = {"status": "failed"}

    holders_report: JsonObject = {}
    clones_list = output_dir / "clones.txt"
    try:

        def holders_call() -> JsonObject:
            result = _require_success(
                runner,
                [
                    str(root / ".venv/bin/python"),
                    str(root / "tools/msa_scratch_clone_guard.py"),
                    "holders",
                    "--delete-list",
                    str(clones_list),
                ],
                cwd=root,
                source="msa_scratch_clone_guard holders",
                timeout=600,
            )
            return _holders_report(result.stdout)

        holders_report = timed("holders", holders_call)
        items.extend(_clone_delete_items(holders_report, private_size))
        items.extend(_unknown_clones(holders_report, root / ".task-data/_scratch"))
        raw_delete_list: object = holders_report.get("delete_list", [])
        delete_assets = (
            cast(list[object], raw_delete_list) if isinstance(raw_delete_list, list) else []
        )
        sources["holders"] = {
            "status": "ok",
            "delete_asset_count": len(delete_assets),
            "unknown_count": sum(1 for item in items if item["category"] == "CLONE_UNKNOWN"),
        }
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        failures.append({"source": "holders", "error": str(exc)})
        sources["holders"] = {"status": "failed"}
        holders_report = {}

    scratch_items: list[JsonObject] = []
    scratch_failures: list[dict[str, str]] = []
    try:
        scratch_items, scratch_failures = timed(
            "scratch_inventory",
            lambda: classify_scratch(
                scratch_root,
                output_dir=output_dir,
                root=root,
                runner=runner,
                holders_report=holders_report,
                now_epoch=effective_now,
            ),
        )
        items.extend(scratch_items)
        failures.extend(scratch_failures)
        sources["scratch"] = {
            "status": "failed" if scratch_failures else "ok",
            "listed_count": len(scratch_items),
            "failure_count": len(scratch_failures),
        }
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        failures.append({"source": "scratch_inventory", "error": str(exc)})
        sources["scratch"] = {"status": "failed", "listed_count": 0}

    records: list[tuple[Path, str | None]] = []
    if not scratch_only:
        try:
            records = timed("worktree_list", lambda: _worktree_records(runner, root))
            sources["worktrees"] = {"status": "ok", "listed_count": len(records)}
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            failures.append({"source": "worktree_list", "error": str(exc)})
            sources["worktrees"] = {"status": "failed", "listed_count": 0}

        delete_manager = msa_delete.DeleteManager(runtime)
        delete_manager._batch_cache_enabled = True  # pyright: ignore[reportPrivateUsage]
        protected = protection_snapshot or msa_delete.ProtectionSnapshot()
        if protection_snapshot is None:
            try:
                protected = timed("protection_snapshot", delete_manager._collect_protections)  # pyright: ignore[reportPrivateUsage]
                if protected.errors or protected.gh_error:
                    raise RuntimeError("; ".join([*protected.errors, protected.gh_error or ""]))
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                failures.append({"source": "protection_snapshot", "error": str(exc)})
                protected.errors.append(str(exc))

        salvage_data: JsonObject = {}
        salvage_complete = False
        if records:
            try:
                salvage_data = _object(
                    timed("salvage_preview", lambda: salvage_preview(runtime)), "salvage preview"
                )
                salvage_complete = True
                sources["salvage"] = {"status": "ok"}
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                failures.append({"source": "salvage_preview", "error": str(exc)})
                sources["salvage"] = {"status": "failed"}
        else:
            sources["salvage"] = {"status": "not_run", "reason": "no worktrees listed"}

        def assess(path: Path) -> msa_delete.Decision:
            if protected.errors or protected.gh_error:
                return msa_delete.Decision(
                    False, str(path), path, "none", None, "protection source error"
                )
            return delete_manager.evaluate(str(path))

        worktree_items = timed(
            "worktree_assessment",
            lambda: classify_worktrees(
                records,
                main_checkout=root,
                protected=protected,
                delete_preview=delete_preview or assess,
                salvage_preview=salvage_data,
                salvage_complete=salvage_complete,
                private_size=private_size,
            ),
        )
        items.extend(worktree_items)
        worktree_source = _object(sources.get("worktrees", {}), "worktree source")
        worktree_list_complete = worktree_source.get("status") == "ok"
        calculated_worktree_counts = count_categories(worktree_items, WORKTREE_CATEGORIES)
        worktree_counts: dict[str, int | None] = dict(calculated_worktree_counts)
        if not worktree_list_complete:
            worktree_counts = {category: None for category in WORKTREE_CATEGORIES}
        if worktree_list_complete and sum(calculated_worktree_counts.values()) != len(records):
            failures.append(
                {
                    "source": "worktree_classification",
                    "error": "category counts do not equal the porcelain worktree count",
                }
            )

        if protected.errors or protected.gh_error:
            protection_text = "; ".join([*protected.errors, protected.gh_error or ""])
            affected = sum(
                1
                for item in worktree_items
                if item.get("category") == "ERROR" and protection_text in str(item.get("reason"))
            )
            if worktree_items and affected * 2 > len(worktree_items):
                failures.append(
                    {
                        "source": "worktree_protection",
                        "error": (
                            f"protection source failure affected {affected}/{len(worktree_items)} "
                            f"worktrees: {protection_text}"
                        ),
                    }
                )
                worktree_counts["DELETE_NOW"] = None
    else:
        worktree_items = []
        worktree_list_complete = False
        worktree_counts = {category: None for category in WORKTREE_CATEGORIES}
        sources["worktrees"] = {"status": "not_run", "reason": "--scratch-only"}
        sources["salvage"] = {"status": "not_run", "reason": "--scratch-only"}

    scratch_counts = count_categories(scratch_items, SCRATCH_CATEGORIES)
    scratch_source_complete = (
        not scratch_failures
        and _object(sources.get("scratch", {}), "scratch source").get("status") == "ok"
    )
    scratch_delete_count: int | None = (
        scratch_counts["SCRATCH_DELETE_NOW"] if scratch_source_complete else None
    )
    scratch_sizes: dict[str, int | None] = {}
    for category in SCRATCH_CATEGORIES:
        category_items = [item for item in scratch_items if item.get("category") == category]
        category_sizes = [item.get("logical_bytes") for item in category_items]
        scratch_sizes[category] = (
            None
            if any(not isinstance(value, int) for value in category_sizes)
            else sum(cast(int, value) for value in category_sizes)
        )

    counts: dict[str, int | None] = dict(count_categories(items, ALL_CATEGORIES))
    retention_source = _object(sources.get("retention", {}), "retention source")
    if retention_source.get("status") != "ok":
        counts["BACKUP_DELETE_NOW"] = None
    holders_source = _object(sources.get("holders", {}), "holders source")
    if holders_source.get("status") != "ok":
        counts["CLONE_DELETE_NOW"] = None
        counts["CLONE_UNKNOWN"] = None
    if not worktree_list_complete:
        for category in WORKTREE_CATEGORIES:
            counts[category] = None
    if not scratch_source_complete:
        counts["SCRATCH_DELETE_NOW"] = None
    if any(failure.get("source") == "worktree_protection" for failure in failures):
        counts["DELETE_NOW"] = None
    main_data = _object(sources.get("main", {}), "main comparison")
    code = 2 if failures else 0
    plan: JsonObject = {
        "format_version": 2,
        "status": "PARTIAL" if failures else "COMPLETE",
        "exit_code": code,
        "project_root": str(root),
        "observed_at": datetime.fromtimestamp(effective_now, UTC).isoformat(timespec="seconds"),
        "origin_main": main_data.get("remote_main"),
        "main_checkout": main_data,
        "sources": sources,
        "failures": failures,
        "counts": counts,
        "worktree_total": len(records) if worktree_list_complete else None,
        "worktree_counts": worktree_counts,
        "scratch_total": len(scratch_items) if scratch_source_complete else None,
        "scratch_counts": scratch_counts,
        "scratch_logical_bytes_by_category": scratch_sizes,
        "scratch_delete_count": scratch_delete_count,
        "scratch_only": scratch_only,
        "items": items,
        "timings_seconds": timings,
        "estimates_are_preview_only": True,
    }
    safe_plan = _object(_parse_json(json.dumps(plan, ensure_ascii=False), "plan"), "plan")
    return safe_plan, code


def validate_output_dir(output_dir: Path, scratch_root: Path) -> Path:
    if not output_dir.is_absolute() or ".." in output_dir.parts:
        raise ValueError("--output-dir must be an absolute path without parent traversal")
    if output_dir == scratch_root or not output_dir.is_relative_to(scratch_root):
        raise ValueError("--output-dir must be a new directory below .task-data/_scratch")
    if not output_dir.parent.is_dir():
        raise ValueError("--output-dir parent must already exist")
    current = Path(output_dir.anchor)
    for component in output_dir.parts[1:]:
        current /= component
        if current.exists() or current.is_symlink():
            current.lstat()
            if os.path.islink(current):
                raise ValueError(f"--output-dir path contains a symlink: {current}")
            if current == output_dir:
                raise ValueError("--output-dir already exists")
            if not current.is_dir():
                raise ValueError(f"--output-dir parent is not a directory: {current}")
    return output_dir


def write_outputs(output_dir: Path, plan: JsonObject) -> None:
    if not (output_dir / "clones.txt").exists():
        (output_dir / "clones.txt").write_text("", encoding="utf-8")
    delete_paths = [
        str(item["path"])
        for item in _object_list(plan["items"])
        if item.get("category") == "DELETE_NOW"
    ]
    (output_dir / "worktrees-delete.txt").write_text(
        "".join(f"{path}\n" for path in delete_paths), encoding="utf-8"
    )
    scratch_delete_paths = [
        str(item["path"])
        for item in _object_list(plan["items"])
        if item.get("category") == "SCRATCH_DELETE_NOW"
    ]
    (output_dir / "scratch-delete.txt").write_text(
        "".join(f"{path}\n" for path in scratch_delete_paths), encoding="utf-8"
    )
    (output_dir / "plan.json").write_text(
        json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    counts = cast(dict[str, int | None], plan["counts"])
    commands = owner_commands(
        root=Path(cast(str, plan["project_root"])),
        output_dir=output_dir,
        main=_object(plan["main_checkout"], "main checkout"),
        source_statuses=_object(plan["sources"], "source status"),
        source_failures=_object_list(plan["failures"]),
        backup_count=counts["BACKUP_DELETE_NOW"],
        clone_count=counts["CLONE_DELETE_NOW"],
        delete_count=counts["DELETE_NOW"],
        salvage_count=counts["SALVAGE_NOW"],
        scratch_count=cast(int | None, plan.get("scratch_delete_count")),
        scratch_only=plan.get("scratch_only") is True,
    )
    (output_dir / "owner_commands.md").write_text(
        "# Owner 指令（預覽估算）\n\n" + commands, encoding="utf-8"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--scratch-only", action="store_true")
    args = parser.parse_args(argv)
    runtime = msa_delete.default_runtime()
    scratch_root = (runtime.main_checkout or runtime.repo) / ".task-data" / "_scratch"
    try:
        output_dir = validate_output_dir(args.output_dir, scratch_root)
        output_dir.mkdir(exist_ok=False)
        started = time.monotonic()
        print(
            "msa_reclaim_plan: checking main and _scratch"
            if args.scratch_only
            else "msa_reclaim_plan: checking main, backups, holders, _scratch and worktrees",
            file=sys.stderr,
            flush=True,
        )
        plan, code = build_plan(output_dir, runtime=runtime, scratch_only=args.scratch_only)
        write_outputs(output_dir, plan)
        elapsed = time.monotonic() - started
        print(
            f"msa_reclaim_plan: complete in {elapsed:.1f}s; "
            f"worktrees={plan['worktree_total']} scratch={plan['scratch_total']} "
            f"failures={len(_object_list(plan['failures']))}",
            file=sys.stderr,
            flush=True,
        )
        return code
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        print(f"msa_reclaim_plan: ERROR: {exc}", file=sys.stderr, flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
