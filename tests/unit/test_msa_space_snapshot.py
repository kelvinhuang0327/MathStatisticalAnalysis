from __future__ import annotations

import json
import os
import plistlib
import random
import struct
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import pytest
import tools.msa_space_snapshot as msa_space_snapshot
from tools.msa_space_snapshot import (
    calculate_set_reclaim,
    capture_volume_snapshot,
    compare_snapshots,
    compare_volume_snapshots,
    default_roots,
    format_diff,
    parse_apfs_volume_snapshot,
    parse_swapusage,
    private_size_for_path,
    pytest_temp_roots,
    read_file_physical_extents,
    scan_root,
)


def _require_apfs(path: Path) -> None:
    if sys.platform != "darwin":
        pytest.skip("getattrlist private-size check requires macOS APFS")

    volume_path = Path("/System/Volumes/Data")
    query_path = path.resolve()
    if os.stat(query_path).st_dev == os.stat(volume_path).st_dev:
        query_path = volume_path
    try:
        result = subprocess.run(
            ["diskutil", "info", "-plist", str(query_path)],
            check=True,
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        pytest.skip(f"cannot identify tmp_path filesystem with diskutil: {exc}")

    details = plistlib.loads(result.stdout)
    filesystem_type = str(details.get("FilesystemType", "")).casefold()
    if filesystem_type != "apfs":
        pytest.skip(f"tmp_path filesystem is {filesystem_type or 'unknown'}, not APFS")


def test_private_size_and_clone_are_apfs_aware(tmp_path: Path) -> None:
    _require_apfs(tmp_path)
    source = tmp_path / "private-size.bin"
    clone = tmp_path / "private-size-clone.bin"
    source.write_bytes(os.urandom(10 * 1024 * 1024))

    assert private_size_for_path(source) == 10_485_760

    try:
        subprocess.run(
            ["cp", "-c", str(source), str(clone)],
            check=True,
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        pytest.skip(f"APFS clone operation is unavailable for tmp_path: {exc}")

    assert private_size_for_path(source) == 0
    assert private_size_for_path(clone) == 0


def _item(path: str, private_bytes: int, *, is_root: bool) -> dict[str, Any]:
    return {
        "path": path,
        "kind": "directory" if is_root else "file",
        "is_root": is_root,
        "private_bytes": private_bytes,
        "logical_bytes": private_bytes,
        "errors": 0,
    }


def _snapshot(
    captured_at: str,
    available_bytes: int,
    roots: list[tuple[str, int, list[tuple[str, int]]]],
    *,
    swap: dict[str, int] | None = None,
) -> dict[str, Any]:
    snapshot: dict[str, Any] = {
        "captured_at": captured_at,
        "data_volume_available_bytes": available_bytes,
        "roots": [
            {
                "path": root_path,
                "errors": 0,
                "items": [
                    _item(root_path, root_size, is_root=True),
                    *[
                        _item(item_path, item_size, is_root=False)
                        for item_path, item_size in child_items
                    ],
                ],
            }
            for root_path, root_size, child_items in roots
        ],
    }
    if swap is not None:
        snapshot["swap"] = swap
    return snapshot


def _scratch_attribution_snapshot(
    captured_at: str,
    *,
    private_bytes: int | None,
    logical_bytes: int | None,
    children: list[dict[str, Any]],
    available_bytes: int | None = 1000,
    root_errors: int = 0,
    extra_roots: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    root_path = "/tmp/scratch"
    root_item = {
        "path": root_path,
        "kind": "directory",
        "is_root": True,
        "private_bytes": private_bytes,
        "logical_bytes": logical_bytes,
        "errors": root_errors,
    }
    return {
        "schema_version": 2,
        "captured_at": captured_at,
        "data_volume_available_bytes": available_bytes,
        "roots": [
            {
                "path": root_path,
                "errors": root_errors,
                "items": [root_item, *children],
            },
            *(extra_roots or []),
        ],
    }


def _scratch_child(path: str, private_bytes: int | None, logical_bytes: int) -> dict[str, Any]:
    return {
        "path": path,
        "kind": "directory",
        "is_root": False,
        "private_bytes": private_bytes,
        "logical_bytes": logical_bytes,
        "errors": 0,
    }


def _scratch_plan(*items: dict[str, Any]) -> dict[str, Any]:
    return {
        "format_version": 2,
        "status": "COMPLETE",
        "observed_at": "2026-12-29T08:31:09+00:00",
        "estimates_are_preview_only": True,
        "items": list(items),
    }


def test_scratch_attribution_separates_private_logical_volume_and_merge_pending() -> None:
    root = "/tmp/scratch"
    before = _scratch_attribution_snapshot(
        "2026-12-15T09:16:26+08:00",
        private_bytes=500,
        logical_bytes=5000,
        available_bytes=10_000,
        children=[
            _scratch_child(f"{root}/pending", 400, 4000),
            _scratch_child(f"{root}/clone", 100, 1000),
        ],
    )
    after = _scratch_attribution_snapshot(
        "2026-12-28T19:46:50+08:00",
        private_bytes=650,
        logical_bytes=6900,
        available_bytes=9000,
        children=[
            _scratch_child(f"{root}/pending", 300, 4200),
            _scratch_child(f"{root}/clone", 100, 2000),
            _scratch_child(f"{root}/new-stage", 250, 700),
        ],
    )
    plan = _scratch_plan(
        {
            "path": f"{root}/pending",
            "category": "SCRATCH_REFERENCED",
            "reason": "MERGE_PENDING retained",
            "logical_bytes": 4000,
        },
        {
            "path": f"{root}/clone",
            "category": "SCRATCH_CLONE",
            "reason": "clone source retained",
            "logical_bytes": 1000,
        },
        {
            "path": f"{root}/new-stage",
            "category": "SCRATCH_ACTIVE",
            "reason": "active work retained",
            "logical_bytes": 700,
        },
    )

    result = msa_space_snapshot.attribute_scratch_delta(before, after, plan, root_path=root)

    assert result["status"] == "COMPLETE"
    assert result["root_private_delta_bytes"] == 150
    assert result["root_logical_delta_bytes"] == 1900
    assert result["available_space_delta_bytes"] == -1000
    assert result["known_path_private_delta_bytes"] == result["root_private_delta_bytes"]
    assert result["root_reconciliation_status"] == "PASS"
    assert result["unclassified_private_delta_bytes"] == 0
    assert result["duplicate_plan_rows"] == 0
    reasons = {(row["category"], row["reason"]): row for row in result["reason_totals"]}
    merge_pending = reasons[("SCRATCH_REFERENCED", "MERGE_PENDING retained")]
    assert merge_pending["path_count"] == 1
    assert merge_pending["private_delta_bytes"] == -100
    assert reasons[("SCRATCH_CLONE", "clone source retained")]["private_delta_bytes"] == 0
    assert reasons[("SCRATCH_ACTIVE", "active work retained")]["private_delta_bytes"] == 250
    assert (
        result["classified_private_delta_bytes"] + result["unclassified_private_delta_bytes"]
        == result["known_path_private_delta_bytes"]
    )
    assert result["cleanup_permission"] is False


def test_scratch_attribution_ignores_overlapping_parent_and_deduplicates_identical_paths() -> None:
    root = "/tmp/scratch"
    parent_root = {
        "path": "/tmp",
        "errors": 0,
        "items": [
            {
                "path": "/tmp",
                "kind": "directory",
                "is_root": True,
                "private_bytes": 999,
                "logical_bytes": 999,
                "errors": 0,
            },
            _scratch_child(root, 999, 999),
        ],
    }
    child_before = _scratch_child(f"{root}/item", 100, 100)
    child_after = _scratch_child(f"{root}/item", 150, 150)
    before = _scratch_attribution_snapshot(
        "2026-12-15T09:16:26+08:00",
        private_bytes=100,
        logical_bytes=100,
        children=[child_before, dict(child_before)],
        extra_roots=[parent_root],
    )
    after = _scratch_attribution_snapshot(
        "2026-12-28T19:46:50+08:00",
        private_bytes=150,
        logical_bytes=150,
        children=[child_after],
        extra_roots=[parent_root],
    )
    plan = _scratch_plan(
        {
            "path": f"{root}/item",
            "category": "SCRATCH_ACTIVE",
            "reason": "retained",
            "logical_bytes": 150,
        }
    )

    result = msa_space_snapshot.attribute_scratch_delta(before, after, plan, root_path=root)

    assert result["status"] == "COMPLETE"
    assert result["comparable_path_count"] == 1
    assert result["root_private_delta_bytes"] == 50
    assert result["known_path_private_delta_bytes"] == 50


def test_scratch_attribution_keeps_missing_private_bytes_unknown() -> None:
    root = "/tmp/scratch"
    before = _scratch_attribution_snapshot(
        "2026-12-15T09:16:26+08:00",
        private_bytes=100,
        logical_bytes=100,
        children=[_scratch_child(f"{root}/item", 100, 100)],
    )
    after = _scratch_attribution_snapshot(
        "2026-12-28T19:46:50+08:00",
        private_bytes=None,
        logical_bytes=150,
        root_errors=1,
        children=[_scratch_child(f"{root}/item", None, 150)],
    )

    result = msa_space_snapshot.attribute_scratch_delta(
        before, after, _scratch_plan(), root_path=root
    )

    assert result["status"] == "UNKNOWN"
    assert any("read errors" in error for error in result["errors"])
    assert result.get("root_private_delta_bytes") is None


def test_scratch_attribution_rejects_bad_time_or_schema_without_zero_filling() -> None:
    root = "/tmp/scratch"
    earlier = _scratch_attribution_snapshot(
        "2026-12-15T09:16:26+08:00",
        private_bytes=10,
        logical_bytes=10,
        children=[_scratch_child(f"{root}/item", 10, 10)],
    )
    later = _scratch_attribution_snapshot(
        "2026-12-28T19:46:50+08:00",
        private_bytes=20,
        logical_bytes=20,
        children=[_scratch_child(f"{root}/item", 20, 20)],
    )
    plan = _scratch_plan()

    reversed_result = msa_space_snapshot.attribute_scratch_delta(
        later, earlier, plan, root_path=root
    )
    incompatible = dict(later, schema_version=99)
    schema_result = msa_space_snapshot.attribute_scratch_delta(
        earlier, incompatible, plan, root_path=root
    )

    assert reversed_result["status"] == "UNKNOWN"
    assert any("not later" in error for error in reversed_result["errors"])
    assert schema_result["status"] == "UNKNOWN"
    assert any("unsupported" in error for error in schema_result["errors"])


def test_scratch_attribution_conflicting_plan_reasons_are_unknown() -> None:
    root = "/tmp/scratch"
    before = _scratch_attribution_snapshot(
        "2026-12-15T09:16:26+08:00",
        private_bytes=10,
        logical_bytes=10,
        children=[_scratch_child(f"{root}/item", 10, 10)],
    )
    after = _scratch_attribution_snapshot(
        "2026-12-28T19:46:50+08:00",
        private_bytes=30,
        logical_bytes=30,
        children=[_scratch_child(f"{root}/item", 30, 30)],
    )
    plan = _scratch_plan(
        {"path": f"{root}/item", "category": "SCRATCH_ACTIVE", "reason": "active"},
        {
            "path": f"{root}/item",
            "category": "SCRATCH_REFERENCED",
            "reason": "referenced",
        },
    )

    result = msa_space_snapshot.attribute_scratch_delta(before, after, plan, root_path=root)

    assert result["status"] == "PARTIAL"
    assert result["root_reconciliation_status"] == "PASS"
    assert result["unknown_reason_count"] == 1
    assert result["unclassified_private_delta_bytes"] == 20
    assert result["duplicate_plan_rows"] == 1
    assert result["known_path_private_delta_bytes"] == (
        result["classified_private_delta_bytes"] + result["unclassified_private_delta_bytes"]
    )
    assert (
        sum(row["private_delta_bytes"] for row in result["reason_totals"])
        == result["classified_private_delta_bytes"]
    )


def test_scratch_attribution_cli_reports_malformed_json_unknown(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    snapshots = tmp_path / "snapshots.jsonl"
    snapshots.write_text('{"schema_version":2\n', encoding="utf-8")
    plan = tmp_path / "plan.json"
    plan.write_text("{}", encoding="utf-8")

    exit_code = msa_space_snapshot.main(
        [
            "scratch-attribution",
            "--file",
            str(snapshots),
            "--plan",
            str(plan),
            "--before-at",
            "2026-12-15T09:16:26+08:00",
            "--after-at",
            "2026-12-28T19:46:50+08:00",
            "--root",
            "/tmp/scratch",
            "--json",
        ]
    )

    assert exit_code == 2
    assert json.loads(capsys.readouterr().out)["status"] == "UNKNOWN"


def test_scratch_attribution_without_plan_preserves_unknown_reason_and_private_delta() -> None:
    root = "/tmp/scratch"
    before = _scratch_attribution_snapshot(
        "2026-12-15T09:16:26+08:00",
        private_bytes=100,
        logical_bytes=100,
        children=[_scratch_child(f"{root}/item", 100, 100)],
    )
    after = _scratch_attribution_snapshot(
        "2026-12-28T19:46:50+08:00",
        private_bytes=150,
        logical_bytes=150,
        children=[_scratch_child(f"{root}/item", 150, 150)],
    )

    result = msa_space_snapshot.attribute_scratch_delta(before, after, None, root_path=root)

    assert result["status"] == "PARTIAL"
    assert result["plan_provided"] is False
    assert result["plan_status"] == "NOT_PROVIDED"
    assert result["plan_is_preview_only"] is None
    assert result["unknown_reason_count"] == 1
    assert result["unclassified_private_delta_bytes"] == 50
    assert result["cleanup_permission"] is False


def test_scratch_attribution_top_n_is_stable_and_reports_omitted_delta() -> None:
    result = {
        "status": "PARTIAL",
        "reason_totals": [
            {
                "category": "SCRATCH_ACTIVE",
                "reason": "small",
                "path_count": 1,
                "private_delta_bytes": 5,
            },
            {
                "category": "SCRATCH_REFERENCED",
                "reason": "large shrink",
                "path_count": 1,
                "private_delta_bytes": -30,
            },
            {
                "category": "SCRATCH_CLONE",
                "reason": "medium growth",
                "path_count": 1,
                "private_delta_bytes": 20,
            },
        ],
        "path_growth_totals": [
            {"relative_path": "small", "change": "grown", "private_delta_bytes": 5},
            {"relative_path": "large", "change": "added", "private_delta_bytes": 20},
            {"relative_path": "medium", "change": "grown", "private_delta_bytes": 10},
            {"relative_path": "shrink", "change": "shrunk", "private_delta_bytes": -100},
        ],
    }

    limited = msa_space_snapshot.limit_scratch_attribution(result, 2)

    assert [row["reason"] for row in limited["reason_totals"]] == [
        "large shrink",
        "medium growth",
    ]
    assert limited["reason_totals_total_count"] == 3
    assert limited["reason_totals_displayed_count"] == 2
    assert limited["reason_totals_omitted_count"] == 1
    assert limited["reason_totals_omitted_private_delta_bytes"] == 5
    growth_paths = [row["relative_path"] for row in limited["path_growth_top"]]
    assert growth_paths == ["large", "medium"]
    assert limited["path_growth_candidate_count"] == 3
    assert limited["path_growth_total_private_delta_bytes"] == 35
    assert limited["path_growth_omitted_count"] == 1
    assert limited["path_growth_omitted_private_delta_bytes"] == 5


def test_growth_top_n_keeps_positive_path_when_shrink_is_larger() -> None:
    root = "/tmp/scratch"
    before = _scratch_attribution_snapshot(
        "2026-12-15T09:16:26+08:00",
        private_bytes=101,
        logical_bytes=101,
        children=[
            _scratch_child(f"{root}/shrink", 100, 100),
            _scratch_child(f"{root}/grow", 1, 1),
        ],
    )
    after = _scratch_attribution_snapshot(
        "2026-12-28T19:46:50+08:00",
        private_bytes=12,
        logical_bytes=12,
        children=[
            _scratch_child(f"{root}/shrink", 1, 1),
            _scratch_child(f"{root}/grow", 11, 11),
        ],
    )

    result = msa_space_snapshot.attribute_scratch_delta(before, after, None, root_path=root)
    limited = msa_space_snapshot.limit_scratch_attribution(result, 1)

    assert result["root_private_delta_bytes"] == -89
    assert result["path_change_counts"]["shrunk"] == 1
    assert result["path_change_counts"]["grown"] == 1
    assert [row["relative_path"] for row in limited["path_growth_top"]] == ["grow"]
    assert limited["path_growth_top"][0]["private_delta_bytes"] == 10
    assert limited["path_growth_total_private_delta_bytes"] == 10


def test_scratch_attribution_cli_accepts_missing_plan_and_limits_json_rows(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = "/tmp/scratch"
    before = _scratch_attribution_snapshot(
        "2026-12-15T09:16:26+08:00",
        private_bytes=100,
        logical_bytes=100,
        children=[_scratch_child(f"{root}/item", 100, 100)],
    )
    after = _scratch_attribution_snapshot(
        "2026-12-28T19:46:50+08:00",
        private_bytes=150,
        logical_bytes=150,
        children=[_scratch_child(f"{root}/item", 150, 150)],
    )
    snapshots = tmp_path / "snapshots.jsonl"
    snapshots.write_text(
        "\n".join(json.dumps(record) for record in (before, after)) + "\n",
        encoding="utf-8",
    )

    exit_code = msa_space_snapshot.main(
        [
            "scratch-attribution",
            "--file",
            str(snapshots),
            "--before-at",
            before["captured_at"],
            "--after-at",
            after["captured_at"],
            "--root",
            root,
            "--limit",
            "0",
            "--json",
        ]
    )

    output = json.loads(capsys.readouterr().out)
    assert exit_code == 2
    assert output["status"] == "PARTIAL"
    assert output["plan_status"] == "NOT_PROVIDED"
    assert output["reason_totals"] == []
    assert output["reason_totals_total_count"] == 0
    assert output["reason_totals_omitted_count"] == 0
    assert output["path_growth_top"] == []
    assert output["path_growth_candidate_count"] == 1
    assert output["path_growth_total_private_delta_bytes"] == 50
    assert output["path_growth_omitted_count"] == 1
    assert output["path_growth_omitted_private_delta_bytes"] == 50
    assert output["unclassified_private_delta_bytes"] == 50


def _reference_flatten_items(
    snapshot: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    candidates: dict[str, list[dict[str, Any]]] = {}
    for root in snapshot.get("roots", []):
        for item in root.get("items", []):
            candidates.setdefault(item["path"], []).append(item)
    flattened: dict[str, dict[str, Any]] = {}
    for path, items in candidates.items():
        flattened[path] = next((item for item in items if item.get("is_root")), items[0])
    return flattened


def _reference_is_descendant(path: str, ancestor: str) -> bool:
    prefix = ancestor.rstrip(os.sep) + os.sep
    return path != ancestor and path.startswith(prefix)


def _reference_known_absence(snapshot: dict[str, Any], path: str) -> bool:
    covering_roots = [
        root
        for root in snapshot.get("roots", [])
        if path == root.get("path") or _reference_is_descendant(path, root.get("path", ""))
    ]
    if not covering_roots:
        return False
    nearest_root = max(covering_roots, key=lambda root: len(root.get("path", "")))
    return nearest_root.get("errors", 1) == 0


def _reference_swap_delta(
    before: dict[str, Any], after: dict[str, Any], field: str
) -> tuple[int | None, int | None, int | None, bool]:
    values: list[int | None] = []
    missing_values: list[bool] = []
    for snapshot in (before, after):
        swap = snapshot.get("swap")
        if not isinstance(swap, dict) or field not in swap:
            values.append(None)
            missing_values.append(True)
            continue
        swap_values = cast(dict[str, object], swap)
        value = swap_values[field]
        if type(value) is not int or value < 0:
            values.append(None)
            missing_values.append(False)
            continue
        values.append(value)
        missing_values.append(False)
    old_value, new_value = values
    delta = new_value - old_value if old_value is not None and new_value is not None else None
    return old_value, new_value, delta, any(missing_values)


def _reference_compare_snapshots(
    before: dict[str, Any], after: dict[str, Any], *, limit: int = 30
) -> dict[str, Any]:
    """Original compare implementation retained as a JSON-equivalence oracle."""
    before_items = _reference_flatten_items(before)
    after_items = _reference_flatten_items(after)
    all_paths = set(before_items) | set(after_items)
    rows: list[dict[str, Any]] = []

    for path in all_paths:
        old_item = before_items.get(path)
        new_item = after_items.get(path)
        old_value = (
            (0 if _reference_known_absence(before, path) else None)
            if old_item is None
            else old_item.get("private_bytes")
        )
        new_value = (
            (0 if _reference_known_absence(after, path) else None)
            if new_item is None
            else new_item.get("private_bytes")
        )
        delta = None if old_value is None or new_value is None else int(new_value) - int(old_value)
        rows.append(
            {
                "path": path,
                "before_private_bytes": old_value,
                "after_private_bytes": new_value,
                "delta_private_bytes": delta,
            }
        )

    rows.sort(
        key=lambda row: (
            row["delta_private_bytes"] is None,
            -abs(row["delta_private_bytes"] or 0),
            row["path"],
        )
    )
    leaf_paths = [
        path
        for path in all_paths
        if not any(_reference_is_descendant(other, path) for other in all_paths)
    ]
    known_leaf_rows = [
        row for row in rows if row["path"] in leaf_paths and row["delta_private_bytes"] is not None
    ]
    private_delta_total = sum(int(row["delta_private_bytes"]) for row in known_leaf_rows)
    available_before = before.get("data_volume_available_bytes")
    available_after = after.get("data_volume_available_bytes")
    if available_before is None or available_after is None:
        available_decrease = None
        unattributed = None
    else:
        available_decrease = int(available_before) - int(available_after)
        unattributed = available_decrease - private_delta_total

    (
        swap_total_before,
        swap_total_after,
        swap_total_delta,
        swap_total_missing,
    ) = _reference_swap_delta(before, after, "total_bytes")
    swap_used_before, swap_used_after, swap_used_delta, swap_used_missing = _reference_swap_delta(
        before, after, "used_bytes"
    )
    swap_vm_root_included = any(
        root.get("path") == "/System/Volumes/VM"
        for snapshot in (before, after)
        for root in snapshot.get("roots", [])
    )
    if unattributed is None:
        unattributed_after_swap = None
        swap_adjustment = None
    elif swap_vm_root_included:
        unattributed_after_swap = unattributed
        swap_adjustment = 0
    elif swap_total_delta is None:
        unattributed_after_swap = None
        swap_adjustment = None
    else:
        swap_adjustment = swap_total_delta
        unattributed_after_swap = unattributed - swap_adjustment

    displayed_rows = [
        row for row in rows if row["delta_private_bytes"] is None or row["delta_private_bytes"] != 0
    ]
    return {
        "before_captured_at": before.get("captured_at"),
        "after_captured_at": after.get("captured_at"),
        "available_before_bytes": available_before,
        "available_after_bytes": available_after,
        "available_decrease_bytes": available_decrease,
        "private_delta_total_bytes": private_delta_total,
        "unattributed_bytes": unattributed,
        "swap_total_before_bytes": swap_total_before,
        "swap_total_after_bytes": swap_total_after,
        "swap_total_delta_bytes": swap_total_delta,
        "swap_total_field_missing": swap_total_missing,
        "swap_used_before_bytes": swap_used_before,
        "swap_used_after_bytes": swap_used_after,
        "swap_used_delta_bytes": swap_used_delta,
        "swap_used_field_missing": swap_used_missing,
        "swap_vm_root_included": swap_vm_root_included,
        "swap_adjustment_bytes": swap_adjustment,
        "unattributed_after_swap_bytes": unattributed_after_swap,
        "unknown_item_count": sum(1 for row in rows if row["delta_private_bytes"] is None),
        "items": displayed_rows[:limit],
    }


def test_diff_leaf_index_matches_original_json_for_path_edge_cases() -> None:
    before = _snapshot(
        "before",
        10_000,
        [
            (
                "/",
                900,
                [
                    ("/a", 100),
                    ("/a/", 5),
                    ("/a2", 200),
                    ("/a-", 300),
                    ("/a/b", 40),
                    ("/a/b/c", 20),
                    ("/a/deleted", 50),
                    ("/a/read-error", 0),
                    ("/a/unknown", 10),
                ],
            ),
            ("/broken", 25, [("/broken/missing", 5)]),
        ],
    )
    after = _snapshot(
        "after",
        9_000,
        [
            (
                "/",
                950,
                [
                    ("/a", 90),
                    ("/a/", 8),
                    ("/a2", 250),
                    ("/a-", 300),
                    ("/a/b", 35),
                    ("/a/b/c", 30),
                    ("/a/new", 70),
                    ("/a/read-error", 0),
                    ("/a/unknown", 10),
                ],
            ),
            ("/broken", 25, []),
        ],
    )
    before["roots"][1]["errors"] = 1
    after["roots"][1]["errors"] = 1
    before_item = next(
        item for item in before["roots"][0]["items"] if item["path"] == "/a/read-error"
    )
    before_item["private_bytes"] = None
    before_item["errors"] = 1
    after_item = next(
        item for item in after["roots"][0]["items"] if item["path"] == "/a/read-error"
    )
    after_item["private_bytes"] = None
    after_item["errors"] = 1
    unknown_item = next(item for item in after["roots"][0]["items"] if item["path"] == "/a/unknown")
    unknown_item["private_bytes"] = None

    expected = _reference_compare_snapshots(before, after, limit=5)
    actual = compare_snapshots(before, after, limit=5)

    assert json.loads(json.dumps(actual)) == json.loads(json.dumps(expected))
    rows = {row["path"]: row for row in actual["items"]}
    assert rows["/a/deleted"]["delta_private_bytes"] == -50
    assert rows["/a/new"]["delta_private_bytes"] == 70


def test_diff_leaf_index_matches_original_when_vm_root_is_scanned() -> None:
    before = _snapshot(
        "before",
        1_000,
        [("/System/Volumes/VM", 200, [("/System/Volumes/VM/swapfile0", 200)])],
        swap={"total_bytes": 200, "used_bytes": 100},
    )
    after = _snapshot(
        "after",
        900,
        [("/System/Volumes/VM", 300, [("/System/Volumes/VM/swapfile0", 300)])],
        swap={"total_bytes": 300, "used_bytes": 150},
    )

    expected = _reference_compare_snapshots(before, after)
    actual = compare_snapshots(before, after)

    assert json.loads(json.dumps(actual)) == json.loads(json.dumps(expected))
    assert actual["swap_adjustment_bytes"] == 0
    assert actual["unattributed_after_swap_bytes"] == 0


def _scanned_items(snapshot: dict[str, object]) -> list[dict[str, Any]]:
    return cast(list[dict[str, Any]], snapshot["items"])


def test_diff_sorts_items_and_uses_non_overlapping_totals() -> None:
    before = _snapshot(
        "2026-12-12T09:00:00+08:00",
        1_000,
        [
            ("/a", 100, [("/a/one", 40), ("/a/two", 60)]),
            ("/b", 200, [("/b/x", 200)]),
        ],
    )
    after = _snapshot(
        "2026-12-12T09:15:00+08:00",
        900,
        [
            ("/a", 90, [("/a/one", 70), ("/a/two", 20), ("/a/new", 11)]),
            ("/b", 230, [("/b/x", 230)]),
        ],
    )

    result = compare_snapshots(before, after)

    assert [row["path"] for row in result["items"]] == [
        "/a/two",
        "/a/one",
        "/b",
        "/b/x",
        "/a/new",
        "/a",
    ]
    new_item = next(row for row in result["items"] if row["path"] == "/a/new")
    assert new_item["delta_private_bytes"] == 11
    assert result["available_decrease_bytes"] == 100
    # The parent rows /a and /b summarize children, so they are not counted again.
    assert result["private_delta_total_bytes"] == 31
    assert result["unattributed_bytes"] == 69


@pytest.mark.parametrize(
    ("sample", "total_bytes", "used_bytes"),
    [
        (
            "vm.swapusage: total = 2048.00M used = 512.00M free = 1536.00M",
            2 * 1024**3,
            512 * 1024**2,
        ),
        (
            "vm.swapusage: total = 5.00G used = 1.25G free = 3.75G",
            5 * 1024**3,
            1280 * 1024**2,
        ),
        (
            "vm.swapusage: total = 3.50G used = 0.50G free = 3.00G (encrypted)",
            3584 * 1024**2,
            512 * 1024**2,
        ),
    ],
)
def test_parse_swapusage_in_binary_bytes(sample: str, total_bytes: int, used_bytes: int) -> None:
    assert parse_swapusage(sample) == (total_bytes, used_bytes)


def test_default_roots_include_requested_paths_without_host_home_reads(
    tmp_path: Path,
) -> None:
    home = tmp_path / "fake-home"
    temp_root = tmp_path / "fake-temp"

    roots = default_roots(home=home, temp_root=str(temp_root))

    for path in (
        "/System/Volumes/VM",
        str(home / "Library/Caches"),
        str(temp_root),
        str(home / ".claude"),
        str(home / "Library/Application Support/Claude"),
        str(home / "Library/Logs"),
        "/private/var/vm",
    ):
        assert path in roots
    assert str(home / "Library/Containers") not in roots
    assert str(home / "Library/Group Containers") not in roots


def test_default_roots_derives_sibling_worktree_root_from_main_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    main_checkout = tmp_path / "MathStatisticalAnalysis"
    monkeypatch.setattr(msa_space_snapshot, "MAIN_CHECKOUT", main_checkout)

    roots = default_roots(home=tmp_path / "fake-home", temp_root=str(tmp_path / "temp"))

    assert str(main_checkout.parent / ".task-worktrees") in roots


def test_default_reclaim_keep_roots_cover_project_and_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    main_checkout = tmp_path / "MathStatisticalAnalysis"
    monkeypatch.setattr(msa_space_snapshot, "MAIN_CHECKOUT", main_checkout)

    roots = msa_space_snapshot.default_reclaim_keep_roots()

    assert roots == [
        main_checkout / "data/databases",
        main_checkout / ".task-data",
        main_checkout / ".task-worktrees",
        main_checkout / ".worktrees",
        tmp_path / ".task-data",
        tmp_path / ".task-worktrees",
    ]


def test_pytest_temp_roots_only_lists_direct_children_and_skips_symlinks(
    tmp_path: Path,
) -> None:
    temp_root = tmp_path / "temp"
    temp_root.mkdir()
    matching_root = temp_root / "msa-pytest.one"
    matching_root.mkdir()
    (matching_root / "nested").mkdir()
    (temp_root / "other").mkdir()
    (temp_root / "msa-pytest.link").symlink_to(matching_root, target_is_directory=True)

    roots, _elapsed, errors = pytest_temp_roots(str(temp_root))

    assert roots == [str(matching_root)]
    assert errors == 0


def test_scan_root_skips_group_containers_and_does_not_follow_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    group_containers = tmp_path / "Library" / "Group Containers"
    secret = group_containers / "private"
    secret.mkdir(parents=True)
    (secret / "contents").write_bytes(b"must not be read")
    skipped = scan_root(group_containers)
    assert skipped["skipped_containers"] == 1
    assert _scanned_items(skipped)[0]["kind"] == "excluded"

    root = tmp_path / "cache"
    root.mkdir()
    target = tmp_path / "outside"
    target.mkdir()
    (target / "secret").write_bytes(b"must not be read")
    (root / "linked").symlink_to(target, target_is_directory=True)
    measured_paths: list[str] = []

    def measure(path: str | Path) -> int:
        measured_paths.append(str(path))
        return 0

    monkeypatch.setattr(msa_space_snapshot, "private_size_for_path", measure)
    snapshot = scan_root(root)

    assert snapshot["skipped_symlinks"] == 1
    assert measured_paths == []
    assert all("outside" not in item["path"] for item in _scanned_items(snapshot))


def test_scan_root_records_unreadable_entries_and_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "logs"
    root.mkdir()
    blocked = root / "blocked"
    blocked.mkdir()
    real_scandir = msa_space_snapshot.os.scandir

    def scandir(path: str | Path) -> Any:
        if Path(path) == blocked:
            raise PermissionError("blocked fixture")
        return real_scandir(path)

    monkeypatch.setattr(msa_space_snapshot.os, "scandir", scandir)

    snapshot = scan_root(root)

    assert snapshot["errors"] == 1
    assert _scanned_items(snapshot)[0]["errors"] == 1
    assert _scanned_items(snapshot)[1]["errors"] == 1


def test_diff_subtracts_swap_total_when_vm_root_is_not_scanned() -> None:
    before = _snapshot(
        "before",
        1_000,
        [("/a", 100, [("/a/file", 100)])],
        swap={"total_bytes": 10, "used_bytes": 4},
    )
    after = _snapshot(
        "after",
        900,
        [("/a", 110, [("/a/file", 110)])],
        swap={"total_bytes": 50, "used_bytes": 16},
    )

    result = compare_snapshots(before, after)

    assert result["available_decrease_bytes"] == 100
    assert result["private_delta_total_bytes"] == 10
    assert result["unattributed_bytes"] == 90
    assert result["swap_total_delta_bytes"] == 40
    assert result["swap_used_delta_bytes"] == 12
    assert result["swap_adjustment_bytes"] == 40
    assert result["unattributed_after_swap_bytes"] == 50


def _extent_file(path: Path, size: int = 100) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


def _inode_extent_reader(
    paths_and_extents: list[tuple[Path, list[tuple[int, int]]]],
) -> Any:
    extents_by_inode = {path.stat().st_ino: extents for path, extents in paths_and_extents}

    def read(file_descriptor: int, _file_size: int) -> list[tuple[int, int]]:
        inode = os.fstat(file_descriptor).st_ino
        return extents_by_inode[inode]

    return read


def _no_snapshots() -> tuple[int, None]:
    return 0, None


def _two_snapshots() -> tuple[int, None]:
    return 2, None


def test_set_reclaim_reports_zero_when_all_target_extents_are_kept(
    tmp_path: Path,
) -> None:
    target = _extent_file(tmp_path / "targets" / "clone.db")
    keeper = _extent_file(tmp_path / "keepers" / "kept.db")
    result = calculate_set_reclaim(
        [str(target)],
        [str(keeper.parent)],
        min_keeper_mib=0,
        extent_reader=_inode_extent_reader([(target, [(1_000, 100)]), (keeper, [(1_000, 100)])]),
        snapshot_counter=_no_snapshots,
    )

    assert result["status"] == "COMPLETE"
    assert result["target_extent_union_bytes"] == 100
    assert result["target_shared_with_keep_bytes"] == 100
    assert result["exact_reclaim_bytes"] == 0
    assert result["targets"][0]["unique_bytes"] == 100
    assert result["targets"][0]["shared_with_keep_bytes"] == 100


def test_set_reclaim_subtracts_only_partial_keeper_overlap(tmp_path: Path) -> None:
    target = _extent_file(tmp_path / "targets" / "clone.db")
    keeper = _extent_file(tmp_path / "keepers" / "kept.db")
    result = calculate_set_reclaim(
        [str(target)],
        [str(keeper.parent)],
        min_keeper_mib=0,
        extent_reader=_inode_extent_reader([(target, [(1_000, 100)]), (keeper, [(1_050, 100)])]),
        snapshot_counter=_two_snapshots,
    )

    assert result["target_extent_union_bytes"] == 100
    assert result["target_shared_with_keep_bytes"] == 50
    assert result["exact_reclaim_bytes"] == 50
    assert result["targets"][0]["shared_with_keep_bytes"] == 50
    assert result["snapshot_note"] == "快照仍會釘住區塊，實收可能較少"  # noqa: RUF001


@pytest.mark.parametrize("target_uses_alias", [False, True])
def test_set_reclaim_excludes_same_directory_entry_through_parent_alias(
    tmp_path: Path, target_uses_alias: bool
) -> None:
    target = _extent_file(tmp_path / "targets" / "shared.db")
    alias_parent = tmp_path / "target-alias"
    alias_parent.symlink_to(target.parent, target_is_directory=True)
    alias_entry = alias_parent / target.name
    target_path = alias_entry if target_uses_alias else target
    keeper_path = target if target_uses_alias else alias_entry
    reader = _inode_extent_reader([(target, [(1_100, 100)])])
    snapshot_calls: list[None] = []

    def count_snapshots() -> tuple[int, None]:
        snapshot_calls.append(None)
        return 2, None

    result = calculate_set_reclaim(
        [str(target_path)],
        [str(keeper_path)],
        min_keeper_mib=0,
        extent_reader=reader,
        snapshot_counter=count_snapshots,
    )
    same_string_result = calculate_set_reclaim(
        [str(target)],
        [str(target)],
        min_keeper_mib=0,
        extent_reader=reader,
        snapshot_counter=count_snapshots,
    )

    assert result["status"] == "COMPLETE"
    assert result["target_file_count"] == 1
    assert result["keeper_file_count"] == 0
    assert result["target_extent_union_bytes"] == 100
    assert result["target_shared_with_keep_bytes"] == 0
    assert result["exact_reclaim_bytes"] == 100
    assert result["snapshot_note"] == "快照仍會釘住區塊，實收可能較少"  # noqa: RUF001
    assert {
        key: result[key]
        for key in (
            "status",
            "target_file_count",
            "keeper_file_count",
            "target_extent_union_bytes",
            "target_shared_with_keep_bytes",
            "exact_reclaim_bytes",
        )
    } == {
        key: same_string_result[key]
        for key in (
            "status",
            "target_file_count",
            "keeper_file_count",
            "target_extent_union_bytes",
            "target_shared_with_keep_bytes",
            "exact_reclaim_bytes",
        )
    }
    assert snapshot_calls == [None, None]


def test_set_reclaim_keeps_distinct_same_basename_file_with_shared_extents(
    tmp_path: Path,
) -> None:
    target = _extent_file(tmp_path / "targets" / "shared.db")
    keeper = _extent_file(tmp_path / "keepers" / "shared.db")

    result = calculate_set_reclaim(
        [str(target)],
        [str(keeper)],
        min_keeper_mib=0,
        extent_reader=_inode_extent_reader([(target, [(1_200, 100)]), (keeper, [(1_200, 100)])]),
        snapshot_counter=_no_snapshots,
    )

    assert result["status"] == "COMPLETE"
    assert result["keeper_file_count"] == 1
    assert result["target_shared_with_keep_bytes"] == 100
    assert result["exact_reclaim_bytes"] == 0


def test_set_reclaim_keeps_different_hardlink_directory_entry_as_keeper(
    tmp_path: Path,
) -> None:
    target = _extent_file(tmp_path / "targets" / "shared.db")
    keeper = tmp_path / "keepers" / target.name
    keeper.parent.mkdir(parents=True)
    os.link(target, keeper)

    result = calculate_set_reclaim(
        [str(target)],
        [str(keeper)],
        min_keeper_mib=0,
        extent_reader=_inode_extent_reader([(target, [(1_300, 100)])]),
        snapshot_counter=_no_snapshots,
    )

    assert result["status"] == "PARTIAL"
    assert result["unknown_target_count"] == 1
    assert result["keeper_file_count"] == 1
    assert result["exact_reclaim_bytes"] is None


def test_set_reclaim_rejects_parent_alias_switch_during_extent_read(tmp_path: Path) -> None:
    target = _extent_file(tmp_path / "first-parent" / "shared.db")
    replacement = _extent_file(tmp_path / "second-parent" / "shared.db")
    alias_parent = tmp_path / "target-alias"
    alias_parent.symlink_to(target.parent, target_is_directory=True)
    target_path = alias_parent / target.name
    reader = _inode_extent_reader([(target, [(1_400, 100)])])

    def switching_reader(file_descriptor: int, file_size: int) -> list[tuple[int, int]]:
        extents = reader(file_descriptor, file_size)
        alias_parent.unlink()
        alias_parent.symlink_to(replacement.parent, target_is_directory=True)
        return extents

    result = calculate_set_reclaim(
        [str(target_path)],
        [],
        min_keeper_mib=0,
        extent_reader=switching_reader,
        snapshot_counter=_two_snapshots,
    )

    assert result["status"] == "PARTIAL"
    assert result["unknown_target_count"] == 1
    assert result["exact_reclaim_bytes"] is None


def test_set_reclaim_rejects_excluded_keeper_alias_switch_during_scan(tmp_path: Path) -> None:
    target = _extent_file(tmp_path / "first-parent" / "shared.db")
    replacement = _extent_file(tmp_path / "second-parent" / "shared.db")
    alias_parent = tmp_path / "keeper-alias"
    alias_parent.symlink_to(target.parent, target_is_directory=True)
    keeper_alias_path = alias_parent / target.name
    reader = _inode_extent_reader([(target, [(1_500, 100)])])

    def switching_reader(file_descriptor: int, file_size: int) -> list[tuple[int, int]]:
        extents = reader(file_descriptor, file_size)
        alias_parent.unlink()
        alias_parent.symlink_to(replacement.parent, target_is_directory=True)
        return extents

    result = calculate_set_reclaim(
        [str(target)],
        [str(keeper_alias_path)],
        min_keeper_mib=0,
        extent_reader=switching_reader,
        snapshot_counter=_no_snapshots,
    )

    assert result["status"] == "PARTIAL"
    assert result["exact_reclaim_bytes"] is None
    assert result["keeper_file_count"] == 0
    assert any(issue["path"] == str(keeper_alias_path) for issue in result["scan_issues"])


def test_set_reclaim_unions_targets_that_share_blocks(tmp_path: Path) -> None:
    target_one = _extent_file(tmp_path / "targets" / "one.db")
    target_two = _extent_file(tmp_path / "targets" / "two.db")
    result = calculate_set_reclaim(
        [str(target_one), str(target_two)],
        [],
        min_keeper_mib=0,
        extent_reader=_inode_extent_reader(
            [(target_one, [(2_000, 100)]), (target_two, [(2_050, 100)])]
        ),
        snapshot_counter=_no_snapshots,
    )

    assert result["target_extent_union_bytes"] == 150
    assert result["target_shared_with_keep_bytes"] == 0
    assert result["exact_reclaim_bytes"] == 150
    assert [row["unique_bytes"] for row in result["targets"]] == [50, 50]


def test_set_reclaim_counts_all_target_hardlinks_once_and_deduplicates_paths(
    tmp_path: Path,
) -> None:
    first = _extent_file(tmp_path / "targets" / "first.db")
    second = first.parent / "second.db"
    os.link(first, second)

    result = calculate_set_reclaim(
        [str(first), str(second), str(first)],
        [],
        min_keeper_mib=0,
        extent_reader=_inode_extent_reader([(first, [(4_000, 100)]), (second, [(4_000, 100)])]),
        snapshot_counter=_no_snapshots,
    )

    assert result["status"] == "COMPLETE"
    assert result["target_file_count"] == 2
    assert result["target_extent_union_bytes"] == 100
    assert result["exact_reclaim_bytes"] == 100


def test_set_reclaim_rejects_alias_paths_when_target_inode_has_external_link(
    tmp_path: Path,
) -> None:
    target = _extent_file(tmp_path / "targets" / "shared.db")
    alias_parent = tmp_path / "target-alias"
    alias_parent.symlink_to(target.parent, target_is_directory=True)
    external_parent = tmp_path / "outside"
    external_parent.mkdir()
    os.link(target, external_parent / "shared.db")

    result = calculate_set_reclaim(
        [str(target), str(alias_parent / target.name)],
        [],
        min_keeper_mib=0,
        extent_reader=_inode_extent_reader([(target, [(4_100, 100)])]),
        snapshot_counter=_no_snapshots,
    )

    assert result["status"] == "PARTIAL"
    assert result["exact_reclaim_bytes"] is None
    assert result["unknown_target_count"] == 2
    assert all(
        "hard links outside target set" in row["reason"] for row in result["unknown_targets"]
    )


@pytest.mark.parametrize(
    "mutation",
    ["same-size-write", "replacement", "deletion", "symlink", "link-count", "unverifiable"],
)
def test_set_reclaim_rejects_file_changes_during_extent_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    target = _extent_file(tmp_path / "targets" / "changing.db")
    outside = _extent_file(tmp_path / "outside" / "other.db")
    allow_lstat_failure = False
    original_lstat = os.lstat

    if mutation == "unverifiable":

        def fail_post_read_lstat(path: str | os.PathLike[str]) -> os.stat_result:
            if allow_lstat_failure:
                raise OSError("synthetic post-read stat failure")
            return original_lstat(path)

        monkeypatch.setattr(msa_space_snapshot.os, "lstat", fail_post_read_lstat)

    def mutating_reader(file_descriptor: int, file_size: int) -> list[tuple[int, int]]:
        nonlocal allow_lstat_failure
        extents = _inode_extent_reader([(target, [(4_200, 100)])])(file_descriptor, file_size)
        if mutation == "same-size-write":
            target.write_bytes(b"y" * file_size)
        elif mutation == "replacement":
            replacement = _extent_file(tmp_path / "replacement.db", file_size)
            os.replace(replacement, target)
        elif mutation == "deletion":
            target.unlink()
        elif mutation == "symlink":
            target.unlink()
            target.symlink_to(outside)
        elif mutation == "link-count":
            os.link(target, outside.parent / "external-link.db")
        elif mutation == "unverifiable":
            allow_lstat_failure = True
        return extents

    result = calculate_set_reclaim(
        [str(target)],
        [],
        min_keeper_mib=0,
        extent_reader=mutating_reader,
        snapshot_counter=_no_snapshots,
    )

    assert result["status"] == "PARTIAL"
    assert result["exact_reclaim_bytes"] is None
    assert result["unknown_target_count"] == 1


def test_set_reclaim_rejects_directory_changes_after_enumeration(tmp_path: Path) -> None:
    target = _extent_file(tmp_path / "targets" / "stable.db")

    def reader_with_new_child(file_descriptor: int, file_size: int) -> list[tuple[int, int]]:
        extents = _inode_extent_reader([(target, [(4_300, 100)])])(file_descriptor, file_size)
        _extent_file(target.parent / "appeared-after-enumeration.db")
        return extents

    result = calculate_set_reclaim(
        [str(target.parent)],
        [],
        min_keeper_mib=0,
        extent_reader=reader_with_new_child,
        snapshot_counter=_no_snapshots,
    )

    assert result["status"] == "PARTIAL"
    assert result["exact_reclaim_bytes"] is None
    assert result["scan_issues"]


def test_set_reclaim_rejects_keeper_changes_during_extent_read(tmp_path: Path) -> None:
    target = _extent_file(tmp_path / "targets" / "target.db")
    keeper = _extent_file(tmp_path / "keepers" / "keeper.db")
    reader = _inode_extent_reader([(target, [(4_400, 100)]), (keeper, [(4_500, 100)])])

    def mutating_keeper_reader(file_descriptor: int, file_size: int) -> list[tuple[int, int]]:
        if os.fstat(file_descriptor).st_ino == keeper.stat().st_ino:
            keeper.write_bytes(b"z" * file_size)
        return reader(file_descriptor, file_size)

    result = calculate_set_reclaim(
        [str(target)],
        [str(keeper.parent)],
        min_keeper_mib=0,
        extent_reader=mutating_keeper_reader,
        snapshot_counter=_no_snapshots,
    )

    assert result["status"] == "PARTIAL"
    assert result["exact_reclaim_bytes"] is None
    assert result["unknown_keeper_count"] == 1


def test_target_extent_sweep_matches_byte_set_oracle_for_120_cases() -> None:
    rng = random.Random(20261219)
    snapshot_private = cast(Any, msa_space_snapshot)
    for case_index in range(120):
        files: dict[str, Any] = {}
        keeper_files: dict[str, Any] = {}
        expected_by_path: dict[str, set[tuple[int, int]]] = {}
        expected_keepers_by_device: dict[int, set[tuple[int, int]]] = {}
        for file_index in range(rng.randint(1, 8)):
            path = f"/synthetic/case-{case_index}/target-{file_index}"
            device = rng.choice((11, 22))
            raw_ranges = [
                (start := rng.randint(0, 25), start + rng.randint(1, 8))
                for _ in range(rng.randint(0, 6))
            ]
            ranges = snapshot_private._merge_physical_ranges(raw_ranges)
            files[path] = snapshot_private._ReclaimFile(
                path=path,
                device=device,
                inode=file_index,
                size_bytes=0,
                file_flags=0,
                extents=ranges,
            )
            expected_by_path[path] = {
                (device, byte_offset) for start, end in ranges for byte_offset in range(start, end)
            }

        for file_index in range(rng.randint(1, 4)):
            path = f"/synthetic/case-{case_index}/keeper-{file_index}"
            device = rng.choice((11, 22))
            raw_ranges = [
                (start := rng.randint(0, 25), start + rng.randint(1, 8))
                for _ in range(rng.randint(0, 6))
            ]
            ranges = snapshot_private._merge_physical_ranges(raw_ranges)
            keeper_files[path] = snapshot_private._ReclaimFile(
                path=path,
                device=device,
                inode=10_000 + file_index,
                size_bytes=0,
                file_flags=0,
                extents=ranges,
            )
            expected_keepers_by_device.setdefault(device, set()).update(
                (device, byte_offset) for start, end in ranges for byte_offset in range(start, end)
            )

        actual_ranges, actual_unique = snapshot_private._target_ranges_and_unique_bytes(files)
        keeper_ranges = snapshot_private._ranges_by_device(keeper_files)
        keeper_indexes = {
            device: snapshot_private._range_length_index(ranges)
            for device, ranges in keeper_ranges.items()
        }
        expected_union: set[tuple[int, int]] = set()
        for expected_bytes in expected_by_path.values():
            expected_union.update(expected_bytes)
        actual_union_bytes = sum(
            snapshot_private._range_bytes(ranges) for ranges in actual_ranges.values()
        )
        assert actual_union_bytes == len(expected_union), f"case {case_index} union"

        expected_unique_total = 0
        for path, own_bytes in expected_by_path.items():
            device = files[path].device
            other_bytes: set[tuple[int, int]] = set()
            for other_path, bytes_for_path in expected_by_path.items():
                if other_path != path and files[other_path].device == device:
                    other_bytes.update(bytes_for_path)
            expected_unique = len(own_bytes - other_bytes)
            expected_unique_total += expected_unique
            assert actual_unique[path] == expected_unique, f"case {case_index} {path}"
            expected_shared = len(own_bytes & expected_keepers_by_device.get(device, set()))
            actual_shared = snapshot_private._intersection_bytes_with_range_index(
                files[path].extents or [], keeper_indexes.get(device)
            )
            assert actual_shared == expected_shared, f"case {case_index} {path} keeper overlap"
        assert sum(actual_unique.values()) == expected_unique_total, f"case {case_index} total"
        expected_total_shared = len(
            expected_union & set().union(*expected_keepers_by_device.values())
        )
        actual_total_shared = sum(
            snapshot_private._intersection_bytes_with_range_index(
                actual_ranges.get(device, []), keeper_indexes.get(device)
            )
            for device in actual_ranges
        )
        assert actual_total_shared == expected_total_shared, (
            f"case {case_index} total keeper overlap"
        )


def test_target_extent_sweep_handles_aliases_boundaries_and_devices() -> None:
    snapshot_private = cast(Any, msa_space_snapshot)
    paths_and_ranges: dict[str, tuple[int, list[tuple[int, int]]]] = {
        "/synthetic/overlap": (11, [(0, 5), (4, 10)]),
        "/synthetic/alias": (11, [(0, 10)]),
        "/synthetic/adjacent": (11, [(10, 14)]),
        "/synthetic/other-device": (22, [(0, 10)]),
        "/synthetic/zero": (22, []),
    }
    files = {
        path: snapshot_private._ReclaimFile(
            path=path,
            device=device,
            inode=index,
            size_bytes=0,
            file_flags=0,
            extents=snapshot_private._merge_physical_ranges(ranges),
        )
        for index, (path, (device, ranges)) in enumerate(paths_and_ranges.items())
    }

    target_ranges, unique_bytes = snapshot_private._target_ranges_and_unique_bytes(files)
    keeper_index = snapshot_private._range_length_index([(3, 6), (8, 12)])

    assert target_ranges == {11: [(0, 14)], 22: [(0, 10)]}
    assert unique_bytes == {
        "/synthetic/overlap": 0,
        "/synthetic/alias": 0,
        "/synthetic/adjacent": 4,
        "/synthetic/other-device": 10,
        "/synthetic/zero": 0,
    }
    assert snapshot_private._intersection_bytes_with_range_index([(0, 10)], keeper_index) == 5


def test_read_file_physical_extents_skips_negative_offsets_and_hole_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fcntl_module = msa_space_snapshot.fcntl
    if fcntl_module is None:
        pytest.skip("Python fcntl module is unavailable")
    responses = [(-1, 10), (500, 10), (900, 10)]
    requested_offsets: list[int] = []

    def fake_fcntl(_file_descriptor: int, command: int, request: bytes) -> bytes:
        assert command == 65
        _flags, _length, offset = struct.unpack("=Iqq", request)
        requested_offsets.append(offset)
        physical_offset, length = responses[len(requested_offsets) - 1]
        flags = 1 if offset == 20 else 0
        return struct.pack("=Iqq", flags, length, physical_offset)

    monkeypatch.setattr(fcntl_module, "fcntl", fake_fcntl)

    extents = read_file_physical_extents(123, 30)

    assert requested_offsets == [0, 10, 20]
    assert extents == [(500, 10)]


def test_set_reclaim_marks_extent_failures_unknown_and_partial(
    tmp_path: Path,
) -> None:
    target = _extent_file(tmp_path / "targets" / "clone.db")

    def failed_reader(_file_descriptor: int, _file_size: int) -> list[tuple[int, int]]:
        raise OSError("synthetic fcntl failure")

    result = calculate_set_reclaim(
        [str(target)],
        [],
        extent_reader=failed_reader,
        snapshot_counter=_no_snapshots,
    )

    assert result["status"] == "PARTIAL"
    assert result["exact_reclaim_bytes"] is None
    assert result["unknown_target_count"] == 1
    assert result["unknown_targets"][0]["reason"] == (
        "extent lookup failed: synthetic fcntl failure"
    )


def test_set_reclaim_marks_compressed_target_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _extent_file(tmp_path / "targets" / "compressed.db")

    def always_compressed(_file_flags: int) -> bool:
        return True

    monkeypatch.setattr(msa_space_snapshot, "is_compressed_file", always_compressed)
    result = calculate_set_reclaim(
        [str(target)],
        [],
        extent_reader=_inode_extent_reader([]),
        snapshot_counter=_no_snapshots,
    )

    assert result["status"] == "PARTIAL"
    assert result["exact_reclaim_bytes"] is None
    assert result["unknown_target_count"] == 1
    assert result["unknown_targets"][0]["reason"] == "compressed file (UF_COMPRESSED)"


def test_set_reclaim_expands_directories_without_following_symlinks(
    tmp_path: Path,
) -> None:
    target_root = tmp_path / "targets"
    target = _extent_file(target_root / "nested" / "target.db")
    outside = _extent_file(tmp_path / "outside" / "not-a-target.db")
    (target_root / "linked.db").symlink_to(outside)

    result = calculate_set_reclaim(
        [str(target_root), str(tmp_path / "missing.db")],
        [],
        extent_reader=_inode_extent_reader([(target, [(3_000, 100)])]),
        snapshot_counter=_no_snapshots,
    )

    assert result["target_file_count"] == 1
    assert result["skipped_symlink_count"] == 1
    assert result["missing_count"] == 1
    assert result["targets"][0]["path"] == str(target)
    assert str(outside) not in {row["path"] for row in result["targets"]}


def test_set_reclaim_reports_unsupported_without_numbers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target_list = tmp_path / "targets.txt"
    target_list.write_text("/synthetic/target.db\n", encoding="utf-8")
    monkeypatch.setattr(msa_space_snapshot.sys, "platform", "linux")

    exit_code = msa_space_snapshot.main(["set-reclaim", "--from-list", str(target_list), "--json"])

    output = json.loads(capsys.readouterr().out)
    assert exit_code != 0
    assert output["status"] == "UNSUPPORTED"
    assert "exact_reclaim_bytes" not in output
    assert "target_extent_union_bytes" not in output


def test_read_file_physical_extents_on_local_apfs_file(tmp_path: Path) -> None:
    _require_apfs(tmp_path)
    if msa_space_snapshot.fcntl is None:
        pytest.skip("Python fcntl module is unavailable")
    source = tmp_path / "extent-probe.bin"
    source.write_bytes(os.urandom(1024 * 1024))
    file_descriptor = os.open(source, os.O_RDONLY)
    try:
        extents = read_file_physical_extents(file_descriptor, source.stat().st_size)
    finally:
        os.close(file_descriptor)

    assert extents
    assert sum(length for _offset, length in extents) == source.stat().st_size


def test_diff_does_not_subtract_swap_twice_when_vm_root_is_scanned() -> None:
    before = _snapshot(
        "before",
        1_000,
        [("/System/Volumes/VM", 200, [("/System/Volumes/VM/swapfile0", 200)])],
        swap={"total_bytes": 200, "used_bytes": 100},
    )
    after = _snapshot(
        "after",
        900,
        [("/System/Volumes/VM", 300, [("/System/Volumes/VM/swapfile0", 300)])],
        swap={"total_bytes": 300, "used_bytes": 150},
    )

    result = compare_snapshots(before, after)

    assert result["unattributed_bytes"] == 0
    assert result["swap_total_delta_bytes"] == 100
    assert result["swap_vm_root_included"] is True
    assert result["swap_adjustment_bytes"] == 0
    assert result["unattributed_after_swap_bytes"] == 0
    assert "避免重複扣除" in format_diff(result)


def test_diff_of_old_snapshots_marks_missing_swap_fields() -> None:
    before = _snapshot("before", 1_000, [("/a", 100, [])])
    after = _snapshot("after", 900, [("/a", 100, [])])

    result = compare_snapshots(before, after)
    rendered = format_diff(result)

    assert result["unattributed_bytes"] == 100
    assert result["swap_total_delta_bytes"] is None
    assert result["unattributed_after_swap_bytes"] is None
    assert "swap 合計變化 (total_bytes): 舊快照無此欄" in rendered
    assert "扣除 swap 後的未歸因量: 舊快照無此欄" in rendered


def _volume_snapshot(
    container_free: int,
    data_used: int,
    vm_used: int,
    *,
    other_used: int = 10_000,
    swap_used: int = 100,
    container_id: str = "disk-test",
) -> dict[str, object]:
    return {
        "schema_version": 1,
        "captured_at": "2026-12-27T00:00:00+08:00",
        "status": "COMPLETE",
        "container_id": container_id,
        "container_free_bytes": container_free,
        "data_volume_device": "disk-test-data",
        "data_volume_available_bytes": container_free,
        "volumes": [
            {"device": "disk-test-data", "roles": ["Data"], "used_bytes": data_used},
            {"device": "disk-test-vm", "roles": ["VM"], "used_bytes": vm_used},
            {"device": "disk-test-other", "roles": ["Preboot"], "used_bytes": other_used},
        ],
        "swap": {"total_bytes": 2048, "used_bytes": swap_used},
        "swap_vm_volume_included": True,
        "errors": [],
    }


def test_volume_delta_attributes_container_data_and_vm_bytes() -> None:
    before = _volume_snapshot(2_366_914_560, 457_998_622_720, 8_598_491_136)
    after = _volume_snapshot(
        3_592_052_736,
        457_851_330_560,
        7_520_649_216,
        other_used=5_904,
        swap_used=50,
    )

    result = compare_volume_snapshots(before, after)

    assert result["status"] == "COMPLETE"
    assert result["container_free_delta_bytes"] == 1_225_138_176
    assert result["data_used_release_bytes"] == 147_292_160
    assert result["vm_used_release_bytes"] == 1_077_841_920
    assert result["other_volume_used_release_bytes"] == 4_096
    assert result["volume_used_release_total_bytes"] == 1_225_138_176
    assert result["unattributed_residual_bytes"] == 0
    assert result["swap_used_delta_bytes"] == -50


def test_volume_delta_reports_exact_four_kib_residual_when_other_volume_unchanged() -> None:
    before = _volume_snapshot(2_366_914_560, 457_998_622_720, 8_598_491_136)
    after = _volume_snapshot(3_592_052_736, 457_851_330_560, 7_520_649_216)

    result = compare_volume_snapshots(before, after)

    assert result["container_free_delta_bytes"] == 1_225_138_176
    assert result["volume_used_release_total_bytes"] == 1_225_134_080
    assert result["unattributed_residual_bytes"] == 4_096


def test_volume_delta_second_observed_interval_matches_exactly() -> None:
    before = _volume_snapshot(3_316_330_496, 458_127_048_704, 7_520_649_216)
    after = _volume_snapshot(9_157_582_848, 453_360_091_136, 6_446_354_432)

    result = compare_volume_snapshots(before, after)

    assert result["container_free_delta_bytes"] == 5_841_252_352
    assert result["data_used_release_bytes"] == 4_766_957_568
    assert result["vm_used_release_bytes"] == 1_074_294_784
    assert result["other_volume_used_release_bytes"] == 0
    assert result["unattributed_residual_bytes"] == 0


def test_volume_delta_does_not_attribute_swap_to_volume_release() -> None:
    before = _volume_snapshot(1_000_000, 2_000_000, 3_000_000, swap_used=200)
    after = _volume_snapshot(1_000_000, 2_000_000, 3_000_000, swap_used=100)

    result = compare_volume_snapshots(before, after)

    assert result["container_free_delta_bytes"] == 0
    assert result["vm_used_release_bytes"] == 0
    assert result["swap_used_delta_bytes"] == -100
    assert result["unattributed_residual_bytes"] == 0
    assert result["swap_is_separate_from_volume_equation"] is True


def test_volume_delta_fails_closed_for_changed_container_or_missing_fields() -> None:
    before = _volume_snapshot(1000, 2000, 3000)
    other_container = _volume_snapshot(1200, 2000, 2800, container_id="other")
    missing_vm = _volume_snapshot(1200, 2000, 2800)
    records = cast(list[dict[str, object]], missing_vm["volumes"])
    missing_vm["volumes"] = [records[0]]

    old_snapshot: dict[str, object] = {
        "schema_version": 1,
        "status": "COMPLETE",
        "captured_at": "2026-12-26T10:00:00+08:00",
        "roots": [],
    }

    assert compare_volume_snapshots(before, other_container)["status"] == "UNKNOWN"
    assert compare_volume_snapshots(before, missing_vm)["status"] == "UNKNOWN"
    assert compare_volume_snapshots(old_snapshot, before)["status"] == "UNKNOWN"
    assert compare_volume_snapshots({}, before)["unattributed_residual_bytes"] is None


def test_volume_delta_fails_closed_for_changed_device_set_or_roles() -> None:
    before = _volume_snapshot(1000, 2000, 3000)
    changed_device = _volume_snapshot(1200, 1900, 2900)
    changed_records = cast(list[dict[str, object]], changed_device["volumes"])
    changed_records[2]["device"] = "disk-test-replacement"
    changed_role = _volume_snapshot(1200, 1900, 2900)
    role_records = cast(list[dict[str, object]], changed_role["volumes"])
    role_records[2]["roles"] = ["System"]

    assert compare_volume_snapshots(before, changed_device)["status"] == "UNKNOWN"
    assert compare_volume_snapshots(before, changed_role)["status"] == "UNKNOWN"


def test_volume_delta_rejects_invalid_saved_counters_and_identity() -> None:
    cases: list[tuple[str, dict[str, object], dict[str, object]]] = []

    before = _volume_snapshot(1000, 2000, 3000)
    after = _volume_snapshot(1200, 1900, 2900)
    cast(list[dict[str, object]], after["volumes"])[0]["used_bytes"] = -1
    cases.append(("negative volume use", before, after))

    before = _volume_snapshot(1000, 2000, 3000)
    after = _volume_snapshot(1200, 1900, 2900)
    cast(list[dict[str, object]], after["volumes"])[0]["used_bytes"] = True
    cases.append(("boolean volume use", before, after))

    before = _volume_snapshot(1000, 2000, 3000)
    after = _volume_snapshot(1200, 1900, 2900)
    after["data_volume_device"] = "disk-test-vm"
    cases.append(("Data identity names the VM device", before, after))

    before = _volume_snapshot(1000, 2000, 3000)
    after = _volume_snapshot(1200, 1900, 2900)
    after.pop("captured_at")
    cases.append(("missing timestamp", before, after))

    before = _volume_snapshot(1000, 2000, 3000)
    after = _volume_snapshot(1200, 1900, 2900)
    before["captured_at"] = "2026-12-27T01:00:00+08:00"
    after["captured_at"] = "2026-12-27T00:59:00+08:00"
    cases.append(("reverse timestamp", before, after))

    before = _volume_snapshot(1000, 2000, 3000)
    after = _volume_snapshot(1200, 1900, 2900)
    after.pop("data_volume_available_bytes")
    cases.append(("missing df counter", before, after))

    before = _volume_snapshot(1000, 2000, 3000)
    after = _volume_snapshot(1200, 1900, 2900)
    after.pop("swap")
    cases.append(("missing swap counter", before, after))

    for label, earlier, later in cases:
        result = compare_volume_snapshots(earlier, later)
        assert result["status"] != "COMPLETE", label
        assert result["data_used_release_bytes"] is None, label
        assert result["unattributed_residual_bytes"] is None, label


def test_parse_apfs_volume_snapshot_requires_matching_data_container() -> None:
    info = {
        "FilesystemType": "apfs",
        "APFSContainerReference": "disk3",
        "DeviceIdentifier": "disk3s5",
    }
    apfs = {
        "Containers": [
            {
                "ContainerReference": "disk3",
                "CapacityFree": 8192,
                "Volumes": [
                    {"DeviceIdentifier": "disk3s5", "Roles": ["Data"], "CapacityInUse": 4096},
                    {"DeviceIdentifier": "disk3s6", "Roles": ["VM"], "CapacityInUse": 2048},
                ],
            }
        ]
    }
    result = parse_apfs_volume_snapshot(
        info,
        apfs,
        data_available_bytes=8192,
        swap_text="total = 1G used = 512M",
        captured_at="2026-12-27T00:00:00+08:00",
    )

    assert result["status"] == "COMPLETE"
    assert result["container_free_bytes"] == 8192
    assert result["swap_vm_volume_included"] is True
    assert result["swap"] == {"total_bytes": 1024**3, "used_bytes": 512 * 1024**2}


def test_data_and_vm_roles_must_have_distinct_volume_identity() -> None:
    parsed = parse_apfs_volume_snapshot(
        {
            "FilesystemType": "apfs",
            "APFSContainerReference": "disk3",
            "DeviceIdentifier": "disk3s5",
        },
        {
            "Containers": [
                {
                    "ContainerReference": "disk3",
                    "CapacityFree": 100,
                    "Volumes": [
                        {
                            "DeviceIdentifier": "disk3s5",
                            "Roles": ["Data", "VM"],
                            "CapacityInUse": 300,
                        }
                    ],
                }
            ]
        },
        data_available_bytes=100,
        swap_text="total = 1G used = 512M",
        captured_at="2026-12-27T00:00:00+08:00",
    )

    assert parsed["status"] == "UNKNOWN"
    assert any("distinct volumes" in error for error in cast(list[str], parsed["errors"]))

    def overlapping_snapshot(
        free_bytes: int, used_bytes: int, captured_at: str
    ) -> dict[str, object]:
        return {
            "schema_version": 1,
            "captured_at": captured_at,
            "status": "COMPLETE",
            "container_id": "disk3",
            "container_free_bytes": free_bytes,
            "data_volume_device": "disk3s5",
            "data_volume_available_bytes": free_bytes,
            "volumes": [{"device": "disk3s5", "roles": ["Data", "VM"], "used_bytes": used_bytes}],
            "swap": {"total_bytes": 1024, "used_bytes": 512},
            "swap_vm_volume_included": True,
            "errors": [],
        }

    comparison = compare_volume_snapshots(
        overlapping_snapshot(100, 300, "2026-12-27T00:00:00+08:00"),
        overlapping_snapshot(200, 200, "2026-12-27T00:01:00+08:00"),
    )

    assert comparison["status"] == "UNKNOWN"
    assert comparison["data_used_release_bytes"] is None
    assert comparison["vm_used_release_bytes"] is None
    assert comparison["other_volume_used_release_bytes"] is None
    assert comparison["unattributed_residual_bytes"] is None
    assert any("distinct volumes" in error for error in cast(list[str], comparison["errors"]))


def test_parse_apfs_volume_snapshot_rejects_non_apfs_filesystem() -> None:
    result = parse_apfs_volume_snapshot(
        {
            "FilesystemType": "hfs",
            "APFSContainerReference": "disk3",
            "DeviceIdentifier": "disk3s5",
        },
        {"Containers": []},
        data_available_bytes=8192,
        swap_text="total = 1G used = 512M",
        captured_at="now",
    )

    assert result["status"] == "UNKNOWN"
    assert result["container_id"] is None
    assert result["container_free_bytes"] is None
    errors = cast(list[str], result["errors"])
    assert any("not APFS" in error for error in errors)


def test_capture_volume_snapshot_does_not_walk_directories(monkeypatch: pytest.MonkeyPatch) -> None:
    info = {
        "FilesystemType": "apfs",
        "APFSContainerReference": "disk3",
        "DeviceIdentifier": "disk3s5",
    }
    apfs = {
        "Containers": [
            {
                "ContainerReference": "disk3",
                "CapacityFree": 8192,
                "Volumes": [
                    {"DeviceIdentifier": "disk3s5", "Roles": ["Data"], "CapacityInUse": 4096},
                    {"DeviceIdentifier": "disk3s6", "Roles": ["VM"], "CapacityInUse": 2048},
                ],
            }
        ]
    }

    def fake_command(command: list[str], timeout: float) -> subprocess.CompletedProcess[bytes]:
        del timeout
        if command[:3] == ["diskutil", "info", "-plist"]:
            output = plistlib.dumps(info)
        elif command[:4] == ["diskutil", "apfs", "list", "-plist"]:
            output = plistlib.dumps(apfs)
        elif command == ["sysctl", "vm.swapusage"]:
            output = b"total = 1G used = 512M"
        else:
            raise AssertionError(f"unexpected system query {command}")
        return subprocess.CompletedProcess(command, 0, output, b"")

    def fail_walk(*_args: object, **_kwargs: object) -> dict[str, object]:
        raise AssertionError("volume-only capture must not walk directory trees")

    monkeypatch.setattr(msa_space_snapshot, "_volume_command", fake_command)
    monkeypatch.setattr(msa_space_snapshot, "_read_available_bytes", lambda: 8192)
    monkeypatch.setattr(msa_space_snapshot, "scan_root", fail_walk)

    result = capture_volume_snapshot()

    assert result["status"] == "COMPLETE"


def test_capture_volume_snapshot_fails_closed_on_diskutil_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def failed_command(command: list[str], timeout: float) -> subprocess.CompletedProcess[bytes]:
        if command[:2] == ["diskutil", "info"]:
            raise subprocess.CalledProcessError(1, command, stderr=b"simulated diskutil failure")
        if command[:3] == ["diskutil", "apfs", "list"]:
            raise subprocess.CalledProcessError(1, command, stderr=b"simulated diskutil failure")
        if command == ["sysctl", "vm.swapusage"]:
            return subprocess.CompletedProcess(command, 0, b"total = 1G used = 512M", b"")
        raise AssertionError(f"unexpected system query {command}")

    monkeypatch.setattr(msa_space_snapshot, "_volume_command", failed_command)
    monkeypatch.setattr(msa_space_snapshot, "_read_available_bytes", lambda: 8192)

    result = capture_volume_snapshot()

    assert result["status"] == "UNKNOWN"
    assert result["container_id"] is None
    errors = cast(list[str], result["errors"])
    assert any("non-zero exit status" in error for error in errors)


def test_capture_volume_snapshot_fails_closed_on_system_query_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def timeout_command(command: list[str], timeout: float) -> subprocess.CompletedProcess[bytes]:
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(msa_space_snapshot, "_volume_command", timeout_command)
    monkeypatch.setattr(msa_space_snapshot, "_read_available_bytes", lambda: 8192)

    result = capture_volume_snapshot()

    assert result["status"] == "UNKNOWN"
    assert result["container_id"] is None
    errors = cast(list[str], result["errors"])
    timeout_errors = [error for error in errors if "timed out" in error]
    assert len(timeout_errors) == 3
