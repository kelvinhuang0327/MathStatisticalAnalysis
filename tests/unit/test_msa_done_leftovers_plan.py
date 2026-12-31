# Traditional Chinese test fixtures match msa_delete.py preview output verbatim.
# ruff: noqa: RUF001

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import pytest
from tools import msa_done_leftovers_plan as mod

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False) + "\n", encoding="utf-8")


def _make_task(
    scratch: Path,
    task_code: str,
    *,
    run_guard_dir: str = "run-guard-20261226",
    finished_at: datetime | None = None,
    large_files: object = None,
    small_files: object = None,
    output_root: Path | str | None = None,
    write_owner: bool = True,
) -> tuple[Path, Path]:
    task_dir = scratch / run_guard_dir / task_code
    task_dir.mkdir(parents=True, exist_ok=True)
    out_dir = scratch / f"{task_code}-20261226"
    out_dir.mkdir(parents=True, exist_ok=True)
    owner_target = os.fspath(out_dir) if output_root is None else os.fspath(output_root)
    if write_owner:
        _write_json(
            task_dir / "owner.json",
            {
                "code": task_code,
                "output_root_path": owner_target,
            },
        )
    done_payload: dict[str, object] = {
        "code": task_code,
        "finished_at": (finished_at or NOW - timedelta(hours=2)).isoformat(),
        "outcome": "COMPLETED",
        "large_files": [] if large_files is None else large_files,
    }
    if small_files is not None:
        done_payload["small_files"] = small_files
    _write_json(task_dir / "DONE", done_payload)
    return task_dir, out_dir


def test_small_snapshots_are_reported_as_historical_and_never_create_delete_candidates(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    scratch = repo / ".task-data" / "_scratch"
    output = tmp_path / "out"
    _make_task(
        scratch,
        "small-task",
        small_files={
            "file_limit_bytes": 100 * 1024**2,
            "file_count": 4,
            "logical_bytes": 120 * 1024**2,
            "remaining_groups": 0,
            "groups": [
                {
                    "directory": "parts",
                    "classification": "UNREVIEWED",
                    "files": 3,
                    "logical_bytes": 90 * 1024**2,
                },
                {
                    "directory": "pending",
                    "classification": "WAITING_MERGE",
                    "files": 1,
                    "logical_bytes": 30 * 1024**2,
                },
            ],
        },
    )
    _make_task(scratch, "old-format")
    calls: list[list[str]] = []

    plan = mod.build_plan(
        repo_root=repo,
        scratch_root=scratch,
        output_dir=output,
        preview_runner=_make_fake_preview({}, calls),
        now=NOW,
    )

    snapshots = cast(dict[str, object], plan["small_file_snapshots"])
    records = cast(list[dict[str, object]], snapshots["records"])
    assert len(records) == 1
    assert records[0]["task_code"] == "small-task"
    assert records[0]["logical_bytes"] == 120 * 1024**2
    assert snapshots["missing_count"] == 1
    assert snapshots["invalid_count"] == 0
    assert plan["items"] == []
    assert calls == []
    assert (output / "owner-delete.txt").read_text(encoding="utf-8") == ""
    rendered = mod._format_text_report(plan)  # pyright: ignore[reportPrivateUsage]
    assert "small-task" in rendered
    assert "WAITING_MERGE" in rendered
    assert "可能過期、重疊或共用區塊" in rendered
    assert "不代表可回收空間" in rendered


@pytest.mark.parametrize(
    "invalid",
    [
        {"file_count": True},
        {
            "file_limit_bytes": 100,
            "file_count": 1,
            "logical_bytes": 1,
            "remaining_groups": 0,
            "groups": [
                {"directory": "../bad", "classification": "UNREVIEWED",
                 "files": 1, "logical_bytes": 1}
            ],
        },
        {
            "file_limit_bytes": 100,
            "file_count": 2,
            "logical_bytes": 1,
            "remaining_groups": 0,
            "groups": [
                {"directory": "parts", "classification": "UNREVIEWED",
                 "files": 1, "logical_bytes": 1}
            ],
        },
        {
            "file_limit_bytes": 100,
            "file_count": 0,
            "logical_bytes": 1,
            "remaining_groups": 1,
            "groups": [],
        },
    ],
)
def test_invalid_small_snapshots_are_not_treated_as_evidence(
    tmp_path: Path, invalid: object
) -> None:
    repo = tmp_path / "repo"
    scratch = repo / ".task-data" / "_scratch"
    output = tmp_path / "out"
    _make_task(scratch, "bad-small", small_files=invalid)

    plan = mod.build_plan(repo_root=repo, scratch_root=scratch, output_dir=output, now=NOW)

    snapshots = cast(dict[str, object], plan["small_file_snapshots"])
    assert snapshots["invalid_count"] == 1
    assert snapshots["records"] == []
    assert (output / "owner-delete.txt").read_text(encoding="utf-8") == ""


def _preview_stdout_for(decisions: dict[str, tuple[bool, str]]) -> str:
    blocks: list[str] = [f"批次預覽：{len(decisions)} 個唯一項目"]
    allowed_count = 0
    blocked_count = 0
    for index, (target, (allowed, reason)) in enumerate(decisions.items(), start=1):
        if allowed:
            allowed_count += 1
        else:
            blocked_count += 1
        blocks.extend(
            [
                f"[{index}/{len(decisions)}] 目標：{target}",
                "邏輯大小：1.00 MiB",
                "APFS 私有大小（刪除後至少可回收）：512.00 KiB",
                "動作：移到 Trash",
                f"安全判斷：{'允許' if allowed else '擋下'}；{reason}",
                "結果：預覽，尚未改動目標" if allowed else "結果：擋下，未改動目標",
                "紀錄位置：/tmp/fake-log.jsonl",
            ]
        )
    blocks.append(
        f"批次摘要：總數 {len(decisions)}，允許 {allowed_count}，擋下 {blocked_count}，"
        "邏輯大小合計 1.00 MiB，APFS 私有大小合計 512.00 KiB"
    )
    return "\n".join(blocks) + "\n"


def _make_fake_preview(
    verdicts: dict[str, tuple[bool, str]],
    recorded_calls: list[list[str]],
    *,
    returncode: int = 0,
    stderr: str = "",
) -> mod.PreviewRunner:
    def runner(
        argv: Sequence[str],
        *,
        cwd: Path,
        timeout: int = 300,
    ) -> subprocess.CompletedProcess[str]:
        del cwd, timeout
        call = list(argv)
        recorded_calls.append(call)
        assert "--execute" not in call
        assert "--force" not in call
        list_index = call.index("--from-list") + 1
        listed = [
            line.strip()
            for line in Path(call[list_index]).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        selected = {path: verdicts.get(path, (True, "安全檢查通過")) for path in listed}
        return subprocess.CompletedProcess(call, returncode, _preview_stdout_for(selected), stderr)

    return runner


def _items_by_classification(plan: dict[str, object]) -> dict[str, list[dict[str, object]]]:
    grouped: dict[str, list[dict[str, object]]] = {}
    for item in cast(list[dict[str, object]], plan["items"]):
        cls = str(item["classification"])
        grouped.setdefault(cls, []).append(item)
    return grouped


def test_allows_valid_clear_candidate_and_excludes_waiting_and_keep(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    scratch = repo / ".task-data" / "_scratch"
    output_dir = tmp_path / "out"
    fake_python = tmp_path / "python"
    fake_delete = repo / "tools" / "msa_delete.py"
    fake_delete.parent.mkdir(parents=True)
    fake_delete.write_text("# stub\n", encoding="utf-8")

    _, task_out = _make_task(
        scratch,
        "t-ok",
        large_files=[
            {"relative_path": "a.bin", "bytes": 1000, "classification": "CLEAR_CANDIDATE"},
            {"relative_path": "b.bin", "bytes": 2000, "classification": "WAITING_MERGE"},
            {"relative_path": "c.bin", "bytes": 3000, "classification": "KEEP"},
            {"relative_path": "d.bin", "bytes": 4000, "classification": "RETAINED"},
        ],
    )
    target = task_out / "a.bin"
    target.write_bytes(b"x" * 1000)
    (task_out / "b.bin").write_bytes(b"y" * 2000)
    (task_out / "c.bin").write_bytes(b"z" * 3000)
    (task_out / "d.bin").write_bytes(b"w" * 4000)

    calls: list[list[str]] = []
    plan = mod.build_plan(
        repo_root=repo,
        scratch_root=scratch,
        output_dir=output_dir,
        python_executable=fake_python,
        msa_delete_script=fake_delete,
        private_size_fn=lambda _: 512,
        preview_runner=_make_fake_preview({}, calls),
        now=NOW,
    )

    assert len(calls) == 1
    assert "--from-list" in calls[0]
    summary = cast(dict[str, object], plan["summary"])
    assert summary["allowed_count"] == 1
    assert summary["clear_candidate_total"] == 1
    assert summary["excluded_by_classification"] == {
        "KEEP": 1,
        "RETAINED": 1,
        "WAITING_MERGE": 1,
    }
    allowed_sizes = cast(dict[str, object], summary["allowed_sizes"])
    assert allowed_sizes["logical_bytes"] == 1000
    assert allowed_sizes["private_bytes_total"] == 512
    assert allowed_sizes["private_bytes_complete"] is True

    delete_list = (output_dir / "owner-delete.txt").read_text(encoding="utf-8")
    assert delete_list == f"{target}\n"
    cmd_text = (output_dir / "owner-command.txt").read_text(encoding="utf-8").strip()
    assert "--execute" in cmd_text
    assert "--from-list" in cmd_text
    assert "--force" not in cmd_text
    assert os.fspath(output_dir / "owner-delete.txt") in cmd_text
    assert target.exists()


def test_rejects_path_traversal_absolute_and_symlinks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    scratch = repo / ".task-data" / "_scratch"
    output_dir = tmp_path / "out"
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"secret")

    _, task_out = _make_task(
        scratch,
        "t-bad-paths",
        large_files=[
            {"relative_path": "../escape.bin", "bytes": 100, "classification": "CLEAR_CANDIDATE"},
            {"relative_path": "/abs/file.bin", "bytes": 100, "classification": "CLEAR_CANDIDATE"},
            {"relative_path": "sub\\win.bin", "bytes": 100, "classification": "CLEAR_CANDIDATE"},
            {"relative_path": "link.bin", "bytes": 100, "classification": "CLEAR_CANDIDATE"},
            {
                "relative_path": "dirlink/real.bin",
                "bytes": 100,
                "classification": "CLEAR_CANDIDATE",
            },
            {"relative_path": "bad//seg.bin", "bytes": 100, "classification": "CLEAR_CANDIDATE"},
        ],
    )
    (task_out / "link.bin").symlink_to(outside)
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    (real_dir / "real.bin").write_bytes(b"nope")
    (task_out / "dirlink").symlink_to(real_dir)

    _make_task(
        scratch,
        "t-bad-owner-root",
        output_root=tmp_path,
        large_files=[
            {"relative_path": "outside.bin", "bytes": 100, "classification": "CLEAR_CANDIDATE"},
        ],
    )

    calls: list[list[str]] = []
    plan = mod.build_plan(
        repo_root=repo,
        scratch_root=scratch,
        output_dir=output_dir,
        private_size_fn=lambda _: 10,
        preview_runner=_make_fake_preview({}, calls),
        now=NOW,
    )

    assert calls == []
    grouped = _items_by_classification(plan)
    assert len(grouped.get("SKIP_INVALID", [])) == 7
    assert grouped.get("ALLOW", []) == []
    assert (output_dir / "owner-delete.txt").read_text(encoding="utf-8") == ""
    assert (output_dir / "owner-command.txt").read_text(encoding="utf-8") == ""
    assert plan["owner_command"] is None


def test_rejects_duplicate_json_keys_and_corrupt_metadata(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    scratch = repo / ".task-data" / "_scratch"
    output_dir = tmp_path / "out"

    dup_done_dir = scratch / "run-guard-20261226" / "t-dup-done"
    dup_done_dir.mkdir(parents=True)
    (dup_done_dir / "DONE").write_text(
        '{"code":"t-dup-done","code":"evil","large_files":[]}\n',
        encoding="utf-8",
    )

    corrupt_done_dir = scratch / "run-guard-20261226" / "t-corrupt-done"
    corrupt_done_dir.mkdir(parents=True)
    (corrupt_done_dir / "DONE").write_text("{not-json\n", encoding="utf-8")

    dup_owner_dir, dup_owner_out = _make_task(
        scratch,
        "t-dup-owner",
        write_owner=False,
        large_files=[
            {"relative_path": "x.bin", "bytes": 123, "classification": "CLEAR_CANDIDATE"},
        ],
    )
    (dup_owner_out / "x.bin").write_bytes(b"x" * 123)
    (dup_owner_dir / "owner.json").write_text(
        f'{{"output_root_path":"{dup_owner_out}","output_root_path":"{tmp_path}"}}\n',
        encoding="utf-8",
    )

    calls: list[list[str]] = []
    plan = mod.build_plan(
        repo_root=repo,
        scratch_root=scratch,
        output_dir=output_dir,
        private_size_fn=lambda _: 123,
        preview_runner=_make_fake_preview({}, calls),
        now=NOW,
    )

    assert calls == []
    grouped = _items_by_classification(plan)
    invalid = grouped.get("SKIP_INVALID", [])
    assert len(invalid) == 3
    reasons = [str(item["reason"]) for item in invalid]
    assert any("duplicate JSON key" in r for r in reasons)
    assert any("invalid_json" in r for r in reasons)
    assert (output_dir / "owner-delete.txt").read_text(encoding="utf-8") == ""


def test_skips_missing_files_and_separates_apfs_clones(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    scratch = repo / ".task-data" / "_scratch"
    output_dir = tmp_path / "out"

    _, missing_out = _make_task(
        scratch,
        "t-missing",
        large_files=[
            {"relative_path": "gone.sqlite3", "bytes": 500, "classification": "CLEAR_CANDIDATE"},
        ],
    )
    assert not (missing_out / "gone.sqlite3").exists()

    _, clone_out = _make_task(
        scratch,
        "t-clone",
        large_files=[
            {"relative_path": "c1.sqlite3", "bytes": 500, "classification": "CLEAR_CANDIDATE"},
            {"relative_path": "c2.sqlite3", "bytes": 600, "classification": "CLEAR_CANDIDATE"},
            {"relative_path": "normal.bin", "bytes": 700, "classification": "CLEAR_CANDIDATE"},
        ],
    )
    c1 = clone_out / "c1.sqlite3"
    c1.write_bytes(b"a" * 500)
    Path(f"{c1}.holder.json").write_text("{}", encoding="utf-8")

    c2 = clone_out / "c2.sqlite3"
    c2.write_bytes(b"b" * 600)
    clone_list = tmp_path / "clones.txt"
    clone_list.write_text(f"{c2}\n", encoding="utf-8")

    normal = clone_out / "normal.bin"
    normal.write_bytes(b"c" * 700)

    def fake_private(path: Path) -> int:
        if path == c1:
            return 0
        if path == c2:
            raise OSError("getattrlist unsupported")
        return 700

    calls: list[list[str]] = []
    plan = mod.build_plan(
        repo_root=repo,
        scratch_root=scratch,
        output_dir=output_dir,
        clone_list_paths=[clone_list],
        private_size_fn=fake_private,
        preview_runner=_make_fake_preview({}, calls),
        now=NOW,
    )

    assert len(calls) == 1
    grouped = _items_by_classification(plan)
    assert len(grouped["SKIP_MISSING"]) == 1
    clones = grouped["CLONE_USE_GROUP_TOOL"]
    assert len(clones) == 2
    assert all("msa_clone_group_reclaim.py" in str(item["reminder"]) for item in clones)
    c2_item = next(item for item in clones if item["path"] == os.fspath(c2))
    assert c2_item["private_bytes"] is None
    assert c2_item["private_size_status"] == "UNKNOWN"

    summary = cast(dict[str, object], plan["summary"])
    clone_sizes = cast(dict[str, object], summary["clone_sizes"])
    assert clone_sizes["private_bytes_unknown_count"] == 1
    assert clone_sizes["private_bytes_total"] is None
    assert "UNKNOWN" in str(clone_sizes["private_bytes_display"])

    assert (output_dir / "owner-delete.txt").read_text(encoding="utf-8") == f"{normal}\n"


def test_filters_msa_delete_blocked_and_handles_preview_failure(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    scratch = repo / ".task-data" / "_scratch"
    output_dir = tmp_path / "out"

    _, task_out = _make_task(
        scratch,
        "t-preview",
        large_files=[
            {"relative_path": "ok.bin", "bytes": 100, "classification": "CLEAR_CANDIDATE"},
            {"relative_path": "deny.bin", "bytes": 200, "classification": "CLEAR_CANDIDATE"},
        ],
    )
    ok_file = task_out / "ok.bin"
    deny_file = task_out / "deny.bin"
    ok_file.write_bytes(b"1" * 100)
    deny_file.write_bytes(b"2" * 200)

    calls: list[list[str]] = []
    plan = mod.build_plan(
        repo_root=repo,
        scratch_root=scratch,
        output_dir=output_dir,
        private_size_fn=lambda p: 100 if p == ok_file else 200,
        preview_runner=_make_fake_preview(
            {os.fspath(deny_file): (False, "仍在 24 小時內使用")},
            calls,
        ),
        now=NOW,
    )

    grouped = _items_by_classification(plan)
    assert [item["path"] for item in grouped["ALLOW"]] == [os.fspath(ok_file)]
    assert [item["path"] for item in grouped["BLOCKED_BY_MSA_DELETE"]] == [os.fspath(deny_file)]
    assert (output_dir / "owner-delete.txt").read_text(encoding="utf-8") == f"{ok_file}\n"

    fail_out = tmp_path / "out-fail"
    fail_plan = mod.build_plan(
        repo_root=repo,
        scratch_root=scratch,
        output_dir=fail_out,
        private_size_fn=lambda _: 100,
        preview_runner=_make_fake_preview({}, [], returncode=2, stderr="preview crashed"),
        now=NOW,
    )
    fail_summary = cast(dict[str, object], fail_plan["summary"])
    assert fail_summary["allowed_count"] == 0
    assert fail_summary["blocked_by_msa_delete_count"] == 2
    assert (fail_out / "owner-delete.txt").read_text(encoding="utf-8") == ""
    assert (fail_out / "owner-command.txt").read_text(encoding="utf-8") == ""


def test_zero_candidates_writes_no_command_and_respects_days_window(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    scratch = repo / ".task-data" / "_scratch"
    output_dir = tmp_path / "out"

    _, old_out = _make_task(
        scratch,
        "t-old",
        run_guard_dir="run-guard-20261201",
        finished_at=NOW - timedelta(days=20),
        large_files=[
            {"relative_path": "old.bin", "bytes": 999, "classification": "CLEAR_CANDIDATE"},
        ],
    )
    (old_out / "old.bin").write_bytes(b"o" * 999)

    calls: list[list[str]] = []
    plan = mod.build_plan(
        repo_root=repo,
        scratch_root=scratch,
        output_dir=output_dir,
        days=14,
        private_size_fn=lambda _: 999,
        preview_runner=_make_fake_preview({}, calls),
        now=NOW,
    )

    assert calls == []
    summary = cast(dict[str, object], plan["summary"])
    assert summary["done_files_skipped_old"] == 1
    assert summary["clear_candidate_total"] == 0
    assert summary["allowed_count"] == 0
    assert plan["owner_command"] is None
    assert (output_dir / "owner-delete.txt").read_text(encoding="utf-8") == ""
    assert (output_dir / "owner-command.txt").read_text(encoding="utf-8") == ""
    assert (output_dir / "plan.json").is_file()


def test_unknown_private_size_is_not_zero_and_deduplicates_paths(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    scratch = repo / ".task-data" / "_scratch"
    output_dir = tmp_path / "out"

    _, shared_out = _make_task(
        scratch,
        "t-first",
        large_files=[
            {"relative_path": "shared.bin", "bytes": 400, "classification": "CLEAR_CANDIDATE"},
        ],
    )
    shared = shared_out / "shared.bin"
    shared.write_bytes(b"s" * 400)

    _make_task(
        scratch,
        "t-second",
        output_root=shared_out,
        large_files=[
            {"relative_path": "shared.bin", "bytes": 400, "classification": "CLEAR_CANDIDATE"},
        ],
    )

    plan = mod.build_plan(
        repo_root=repo,
        scratch_root=scratch,
        output_dir=output_dir,
        private_size_fn=lambda _: (_ for _ in ()).throw(OSError("no apfs")),
        preview_runner=_make_fake_preview({}, []),
        now=NOW,
    )

    grouped = _items_by_classification(plan)
    assert len(grouped["ALLOW"]) == 1
    assert len(grouped["SKIP_DUPLICATE"]) == 1
    allowed = grouped["ALLOW"][0]
    assert allowed["private_bytes"] is None
    assert allowed["private_size_status"] == "UNKNOWN"
    summary = cast(dict[str, object], plan["summary"])
    allowed_sizes = cast(dict[str, object], summary["allowed_sizes"])
    assert allowed_sizes["private_bytes_total"] is None
    assert allowed_sizes["private_bytes_complete"] is False
    assert allowed_sizes["private_bytes_unknown_count"] == 1
    assert "UNKNOWN" in str(allowed_sizes["private_bytes_display"])


def test_cli_json_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "repo"
    scratch = repo / ".task-data" / "_scratch"
    output_dir = tmp_path / "out"
    scratch.mkdir(parents=True)

    rc = mod.main(
        [
            "--repo-root",
            os.fspath(repo),
            "--scratch-root",
            os.fspath(scratch),
            "--output-dir",
            os.fspath(output_dir),
            "--days",
            "14",
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == 1
    assert payload["summary"]["allowed_count"] == 0
    assert (output_dir / "plan.json").is_file()
    assert (output_dir / "owner-delete.txt").is_file()
    assert (output_dir / "owner-command.txt").is_file()
