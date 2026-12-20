"""Build a read-only, consolidated reclaim plan for local project artifacts."""

# ruff: noqa: RUF001

from __future__ import annotations

import argparse
import json
import os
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
ALL_CATEGORIES = (*WORKTREE_CATEGORIES, *OTHER_CATEGORIES)
ORIGIN_MAIN_REF = "refs/heads/main"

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
    if source_failures:
        failed_sources = ", ".join(
            str(failure.get("source", "unknown")) for failure in source_failures
        )
        commands.append(
            "2. 部分來源失敗（" + failed_sources + "）；數量不完整，請在修復來源後重跑計畫。"
        )
        commands.append("3–6. 暫停使用本次清單；請改用完整重跑後產生的 Owner 指令。")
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
    if salvage_count:
        commands.append(
            "4. 準備 salvage："
            + shlex.join([str(python), str(root / "tools/msa_worktree_salvage.py"), "prepare"])
        )
        commands.append(
            "5. 使用 prepare 印出的 manifest 執行："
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
        commands.append("4–5. SALVAGE_NOW 為 0；無需準備或執行 salvage。")
    commands.append(
        "6. 確認上述步驟完成後清空垃圾桶，再檢查空間："
        + shlex.join(["osascript", "-e", 'tell application "Finder" to empty trash'])
        + f" && df -h {shlex.quote(str(root))}"
    )
    return "\n".join(commands) + "\n"


def build_plan(
    output_dir: Path,
    *,
    runtime: msa_delete.Runtime,
    runner: Runner = _run,
    delete_preview: DecisionFor | None = None,
    protection_snapshot: msa_delete.ProtectionSnapshot | None = None,
    salvage_preview: Callable[[msa_delete.Runtime], JsonObject] = msa_worktree_salvage.preview,
    private_size: PrivateSizeFor = _private_size,
) -> tuple[JsonObject, int]:
    """Collect sources and assemble JSON-safe output; caller owns output writes."""
    root = (runtime.main_checkout or runtime.repo).resolve()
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
            return _object(_parse_json(result.stdout, "msa_backup_retention --json"), "retention")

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

    records: list[tuple[Path, str | None]] = []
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
        sources["salvage"] = {"status": "not_run", "reason": "worktree list unavailable"}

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
    main_data = _object(sources.get("main", {}), "main comparison")
    code = 2 if failures else 0
    plan: JsonObject = {
        "format_version": 1,
        "status": "PARTIAL" if failures else "COMPLETE",
        "exit_code": code,
        "project_root": str(root),
        "observed_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "origin_main": main_data.get("remote_main"),
        "main_checkout": main_data,
        "sources": sources,
        "failures": failures,
        "counts": counts,
        "worktree_total": len(records) if worktree_list_complete else None,
        "worktree_counts": worktree_counts,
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
    )
    (output_dir / "owner_commands.md").write_text(
        "# Owner 指令（預覽估算）\n\n" + commands, encoding="utf-8"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    runtime = msa_delete.default_runtime()
    scratch_root = (runtime.main_checkout or runtime.repo) / ".task-data" / "_scratch"
    try:
        output_dir = validate_output_dir(args.output_dir, scratch_root)
        output_dir.mkdir(exist_ok=False)
        started = time.monotonic()
        print(
            "msa_reclaim_plan: checking main, backups, holders and worktrees",
            file=sys.stderr,
            flush=True,
        )
        plan, code = build_plan(output_dir, runtime=runtime)
        write_outputs(output_dir, plan)
        elapsed = time.monotonic() - started
        print(
            f"msa_reclaim_plan: complete in {elapsed:.1f}s; "
            f"worktrees={plan['worktree_total']} "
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
