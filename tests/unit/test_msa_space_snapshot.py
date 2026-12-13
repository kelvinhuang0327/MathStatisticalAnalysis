from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import pytest
import tools.msa_space_snapshot as msa_space_snapshot
from tools.msa_space_snapshot import (
    compare_snapshots,
    default_roots,
    format_diff,
    parse_swapusage,
    private_size_for_path,
    pytest_temp_roots,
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
def test_parse_swapusage_in_binary_bytes(
    sample: str, total_bytes: int, used_bytes: int
) -> None:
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
