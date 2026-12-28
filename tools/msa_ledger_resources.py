# ruff: noqa: RUF001 -- Traditional Chinese status reasons are user-facing.
"""Match reclaim previews to task-declared paths without authorizing deletion."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, cast

_CLEAR_CATEGORIES = frozenset(
    {"DELETE_NOW", "BACKUP_DELETE_NOW", "CLONE_DELETE_NOW", "SCRATCH_DELETE_NOW"}
)
_SAVE_CATEGORIES = frozenset({"SALVAGE_NOW", "UNPUSHED", "DIRTY_NOT_SALVAGEABLE"})

_REASON_DETAILS: dict[str, tuple[str, tuple[str, ...]]] = {
    "盤點路徑重複，先釐清兩筆資料": (
        "DUPLICATE_INVENTORY_PATH",
        ("兩筆來源盤點列及各自的精確路徑", "去重後的單一資源對帳證據"),
    ),
    "交接帳本與防重資料受保護": (
        "POLICY_PROTECTED_PATH",
        ("無可解除證據；此類路徑受現行政策保護",),
    ),
    "多個任務宣告同一路徑": (
        "MULTIPLE_TASK_PATH_OWNERS",
        ("所有宣告該路徑的 TASK_ID 與原始宣告來源", "唯一責任線對精確路徑的對帳結果"),
    ),
    "子路徑或父路徑也有宣告，需一併核對": (
        "NESTED_DECLARED_PATHS",
        ("父子路徑的完整宣告清單", "證明資源邊界不重疊的精確路徑對帳"),
    ),
    "路徑與宣告項目重疊，需精確相符": (
        "DECLARED_PATH_OVERLAP",
        ("所有相關 TASK_ID 的原始路徑宣告", "精確路徑與資源邊界的對帳證據"),
    ),
    "工作樹須另外核對本機變更與遠端狀態": (
        "WORKTREE_REVIEW_REQUIRED",
        ("worktree 的 HEAD、Git 狀態及遠端分支讀回", "原責任線對未提交或未推送變更的保存處置"),
    ),
    "找不到唯一精確的任務暫存路徑": (
        "TASK_PATH_UNRESOLVED",
        ("原始 Packet 或收據中的精確路徑", "可唯一連結該路徑與 TASK_ID 的來源證據"),
    ),
    "回收盤點來源未確認": (
        "INVENTORY_SOURCE_UNVERIFIED",
        ("盤點來源的固定身份與 SHA-256", "可追溯的來源取得時間及完整性證據"),
    ),
    "無法判斷盤點類別": (
        "INVENTORY_CATEGORY_UNKNOWN",
        ("原始盤點列的類別欄位", "該類別在現行清理規則中的明確映射"),
    ),
    "移除前須先保存任務變更": (
        "SAVE_BEFORE_CLEANUP",
        ("保存產物的路徑與 SHA-256", "讀回或等價完整性核對結果"),
    ),
    "回收盤點未列為可清理": (
        "CATEGORY_NOT_CLEARABLE",
        ("現行規則明列的可清理類別證據；未列明前不得清理",),
    ),
    "任務紀錄有身份衝突": (
        "TASK_RECORD_IDENTITY_CONFLICT",
        ("互相衝突的原始任務紀錄與 locator", "由原責任線確認的唯一身份對帳"),
    ),
    "任務鏈未完成或仍有待辦": (
        "TASK_CHAIN_INCOMPLETE",
        ("任務鏈每個成員的終局收據", "確認沒有未完成 next_step 或在途工作"),
    ),
    "路徑精確且任務完成；仍須 Owner 確認": (
        "OWNER_CONFIRMATION_REQUIRED",
        ("Owner 對精確路徑與指定動作的直接確認",),
    ),
    "已宣告暫存路徑不在回收盤點中": (
        "DECLARED_PATH_NOT_IN_INVENTORY",
        ("含精確路徑及類別的原始盤點列", "該盤點列與任務宣告路徑的對帳"),
    ),
    "原始碼需透過 PR 審查": (
        "CODE_REVIEW_REQUIRED",
        ("涵蓋該原始碼路徑的 PR 與對應審查結果",),
    ),
}


def _reason_details(reason: str, status: str) -> tuple[str, list[str]]:
    details = _REASON_DETAILS.get(reason)
    if details is None:
        code = "UNCLASSIFIED_HOLD_REASON" if status == "HOLD" else "UNCLASSIFIED_RESOURCE_REASON"
        return code, ["原始盤點列、精確路徑、任務身份與可追溯的解鎖證據"]
    return details[0], list(details[1])


def _object(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict):
        return None
    return cast(dict[str, object], value)


def _objects(value: object) -> list[object] | None:
    if not isinstance(value, list):
        return None
    return cast(list[object], value)


def _scratch_path(value: object, scratch_root: Path) -> str | None:
    if not isinstance(value, str) or not value or "\x00" in value:
        return None
    raw = Path(value)
    if not raw.is_absolute() or ".." in raw.parts:
        return None
    path = Path(os.path.abspath(raw))
    root = Path(os.path.abspath(scratch_root))
    try:
        path.relative_to(root)
    except ValueError:
        return None
    return str(path)


def _complete(chain: dict[str, Any]) -> bool:
    members = _objects(chain.get("members"))
    if not members:
        return False
    for raw_member in members:
        member = _object(raw_member)
        if member is None or member.get("record_issue"):
            return False
        done = _object(member.get("done"))
        if done is None or done.get("outcome") != "COMPLETED":
            return False
        next_step = done.get("next_step")
        if next_step is not None and not isinstance(next_step, str):
            return False
        if (
            isinstance(next_step, str)
            and next_step.strip()
            and next_step.strip().casefold() not in {"none", "無", "無下一步", "completed"}
        ):
            return False
    return chain.get("status") == "COMPLETED"


def _resource_paths(chain: dict[str, Any], scratch_root: Path) -> tuple[set[str], set[str]]:
    scratch: set[str] = set()
    reviews: set[str] = set()
    members = _objects(chain.get("members"))
    if members is None:
        return scratch, reviews
    for raw_member in members:
        member = _object(raw_member)
        if member is None:
            continue
        owner_obj = _object(member.get("owner")) or {}
        done_obj = _object(member.get("done")) or {}
        for value in (owner_obj.get("output_root_path"), done_obj.get("result")):
            path = _scratch_path(value, scratch_root)
            if path is not None:
                scratch.add(path)
        review_paths = _objects(done_obj.get("review_paths"))
        if review_paths is not None:
            for value in review_paths:
                if not isinstance(value, str) or not value or "\x00" in value:
                    continue
                path = Path(value)
                if ".." in path.parts:
                    continue
                if path.is_absolute():
                    scratch_path = _scratch_path(value, scratch_root)
                    if scratch_path is not None:
                        scratch.add(scratch_path)
                elif path.parts and path.parts[0].casefold() not in {".git", "data", ".task-data"}:
                    reviews.add(path.as_posix())
    return scratch, reviews


def _size(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def build_resources(
    chains: list[dict[str, Any]],
    items: list[dict[str, Any]],
    *,
    scratch_root: Path,
    trusted: bool,
    worktrees: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Return conservative associations; results can never execute deletion."""
    owners: dict[str, dict[str, dict[str, object]]] = {}
    branch_codes: dict[str, set[str]] = {}
    code_reviews: list[dict[str, Any]] = []
    for chain in chains:
        raw_code: object = chain.get("code")
        code = raw_code if isinstance(raw_code, str) else "UNKNOWN"
        chain_obj = cast(dict[str, object], chain)
        branch = chain.get("branch")
        if isinstance(branch, str) and branch:
            branch_codes.setdefault(branch, set()).add(code)
        scratch_paths, review_paths = _resource_paths(chain, scratch_root)
        for path in scratch_paths:
            owners.setdefault(path, {})[code] = chain_obj
        for path in review_paths:
            code_reviews.append(
                {
                    "code": code,
                    "path": path,
                    "status": "CODE_REVIEW",
                    "reason": "原始碼需透過 PR 審查",
                    "reason_code": "CODE_REVIEW_REQUIRED",
                    "required_release_evidence": list(_REASON_DETAILS["原始碼需透過 PR 審查"][1]),
                    "logical_bytes": None,
                    "private_bytes": None,
                }
            )

    normalized_items = [_scratch_path(item.get("path"), scratch_root) for item in items]
    item_counts: dict[str, int] = {}
    for path in normalized_items:
        if path is not None:
            item_counts[path] = item_counts.get(path, 0) + 1

    scratch_base = Path(os.path.abspath(scratch_root))
    declared_descendants: dict[str, set[tuple[str, str]]] = {}
    for declared, task_map in owners.items():
        for ancestor in Path(declared).parents:
            if ancestor == scratch_base or scratch_base not in ancestor.parents:
                continue
            for code in task_map:
                declared_descendants.setdefault(str(ancestor), set()).add((declared, code))

    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    protected_ledger = str(Path(os.path.abspath(scratch_root)) / "ledger")
    protected_scratch = str(Path(os.path.abspath(scratch_root)))
    for item, path in zip(items, normalized_items, strict=True):
        raw_path = item.get("path")
        category = item.get("category")
        matched = list(owners.get(path, {}).items()) if path is not None else []
        if path is None:
            related: list[tuple[str, str]] = []
        else:
            candidate = Path(path)
            related = [
                (str(ancestor), code)
                for ancestor in candidate.parents
                if str(ancestor) in owners
                for code in owners[str(ancestor)]
            ]
            related.extend(
                (declared, code)
                for declared, code in declared_descendants.get(path, set())
                if declared != path
            )

        code = matched[0][0] if len(matched) == 1 else "UNKNOWN"
        if path is not None and item_counts[path] > 1:
            status, reason = "HOLD", "盤點路徑重複，先釐清兩筆資料"
        elif (
            path is not None
            and (
                path in {protected_scratch, protected_ledger}
                or Path(protected_ledger) in Path(path).parents
            )
        ) or (path is not None and any(part.startswith("run-guard-") for part in Path(path).parts)):
            status, reason = "HOLD", "交接帳本與防重資料受保護"
        elif len(matched) > 1:
            status, reason = "HOLD", "多個任務宣告同一路徑"
        elif matched and related:
            status, reason = "HOLD", "子路徑或父路徑也有宣告，需一併核對"
        elif not matched and related:
            owners_for_path = {owner_code for _, owner_code in related}
            code = next(iter(owners_for_path)) if len(owners_for_path) == 1 else "UNKNOWN"
            status, reason = "HOLD", "路徑與宣告項目重疊，需精確相符"
        elif path is None and isinstance(raw_path, str) and raw_path in (worktrees or {}):
            # Branch identity links a worktree to the task, never to a deletion decision.
            codes = branch_codes.get((worktrees or {})[raw_path], set())
            code = next(iter(codes)) if len(codes) == 1 else "UNKNOWN"
            status, reason = "HOLD", "工作樹須另外核對本機變更與遠端狀態"
            if trusted and isinstance(category, str) and category in _SAVE_CATEGORIES:
                status, reason = "SAVE_FIRST", "工作樹須先保存，禁止直接移除"
        elif not matched:
            status, reason = "HOLD", "找不到唯一精確的任務暫存路徑"
        else:
            code, chain = matched[0]
            if not trusted:
                status, reason = "HOLD", "回收盤點來源未確認"
            elif not isinstance(category, str):
                status, reason = "HOLD", "無法判斷盤點類別"
            elif category in _SAVE_CATEGORIES:
                status, reason = "SAVE_FIRST", "移除前須先保存任務變更"
            elif category not in _CLEAR_CATEGORIES:
                status, reason = "HOLD", "回收盤點未列為可清理"
            elif _has_record_issue(chain):
                status, reason = "HOLD", "任務紀錄有身份衝突"
            elif not _complete(chain):
                status, reason = "HOLD", "任務鏈未完成或仍有待辦"
            else:
                status, reason = "PREVIEW_ONLY", "路徑精確且任務完成；仍須 Owner 確認"

        reason_code, required_release_evidence = _reason_details(reason, status)
        rows.append(
            {
                "code": code,
                "path": path or (raw_path if isinstance(raw_path, str) else "UNKNOWN"),
                "status": status,
                "category": category,
                "reason": reason,
                "reason_code": reason_code,
                "required_release_evidence": required_release_evidence,
                "logical_bytes": _size(item.get("logical_bytes")),
                "private_bytes": _size(item.get("private_bytes")),
            }
        )
        if path is not None:
            seen.add(path)

    for path, task_map in owners.items():
        if path in seen:
            continue
        for code in sorted(task_map):
            # A missing row proves a missing path only when the inventory is
            # trusted.  When the source is stale or otherwise unverified, the
            # safe conclusion is that reconciliation cannot be completed.
            reason = "已宣告暫存路徑不在回收盤點中" if trusted else "回收盤點來源未確認"
            rows.append(
                {
                    "code": code,
                    "path": path,
                    "status": "HOLD",
                    "reason": reason,
                    "reason_code": _reason_details(reason, "HOLD")[0],
                    "required_release_evidence": _reason_details(reason, "HOLD")[1],
                    "logical_bytes": None,
                    "private_bytes": None,
                }
            )
    rows.extend(code_reviews)
    rows.sort(key=lambda row: (str(row["code"]), str(row["path"]), str(row["status"])))
    return rows


def _has_record_issue(chain: dict[str, object]) -> bool:
    members = _objects(chain.get("members"))
    return members is None or any(
        (member := _object(raw_member)) is None or bool(member.get("record_issue"))
        for raw_member in members
    )
