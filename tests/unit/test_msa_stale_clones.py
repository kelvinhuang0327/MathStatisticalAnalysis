from __future__ import annotations

import json
import os
import sqlite3
import struct
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from tools import msa_delete
from tools import msa_stale_clones as sweep

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
OLD_NS = int((NOW - timedelta(hours=8)).timestamp() * 1_000_000_000)
RECENT_NS = int((NOW - timedelta(hours=1)).timestamp() * 1_000_000_000)


def _project(tmp_path: Path) -> tuple[Path, Path]:
    project = tmp_path / "project"
    scratch = project / ".task-data" / "_scratch"
    scratch.mkdir(parents=True)
    changelog = project / "data" / "databases" / "MERGE_CHANGELOG.jsonl"
    changelog.parent.mkdir(parents=True)
    changelog.write_text("", encoding="utf-8")
    return project, scratch


def _make_sqlite(path: Path, *, counter: int = 7, page_count: int = 3) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE sample (value TEXT NOT NULL)")
        connection.execute("INSERT INTO sample VALUES ('synthetic')")
    with path.open("r+b") as handle:
        header = bytearray(handle.read(32))
        struct.pack_into(">I", header, 24, counter)
        struct.pack_into(">I", header, 28, page_count)
        handle.seek(0)
        handle.write(header)
        handle.seek(255)
        handle.write(b"\0")
        handle.truncate(256)
    os.utime(path, ns=(OLD_NS, OLD_NS))


def _fake_external_commands(
    monkeypatch: pytest.MonkeyPatch,
    *,
    open_paths: set[str] | None = None,
    pr_bodies: list[str] | None = None,
) -> None:
    opened: set[str] = open_paths if open_paths is not None else set()
    bodies = pr_bodies or []

    def fake_run(
        args: list[str],
        *,
        capture_output: bool,
        text: bool,
        check: bool,
        timeout: float,
    ) -> subprocess.CompletedProcess[str]:
        del capture_output, text, check, timeout
        if args[0] == "gh":
            rows = [{"number": index + 1, "body": body} for index, body in enumerate(bodies)]
            return subprocess.CompletedProcess(args, 0, json.dumps(rows), "")
        if args[0] == "lsof":
            if args[-1] in opened:
                return subprocess.CompletedProcess(args, 0, "413\n", "")
            return subprocess.CompletedProcess(args, 1, "", "")
        raise AssertionError(f"unexpected external command: {args}")

    monkeypatch.setattr(sweep.subprocess, "run", fake_run)
    def fake_private_size(path: str | os.PathLike[str]) -> int:
        return Path(path).stat().st_size

    monkeypatch.setattr(sweep, "private_size_for_path", fake_private_size)


def _run(
    project: Path,
    out: Path,
    *,
    now: datetime = NOW,
) -> sweep.ScanSummary:
    return sweep.scan_and_write(project, out, min_bytes=100, now=now)


def test_non_sqlite_large_file_is_not_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, scratch = _project(tmp_path)
    candidate_dir = scratch / "old-run"
    candidate_dir.mkdir()
    not_database = candidate_dir / "formal-clone.sqlite3"
    not_database.write_bytes(b"not a SQLite database" + bytes(256))
    os.utime(not_database, ns=(OLD_NS, OLD_NS))
    _fake_external_commands(monkeypatch)

    summary = _run(project, scratch / "out")

    assert summary.group_count == 0
    assert summary.deletable_clone_count == 0
    assert summary.list_path.read_text(encoding="utf-8").splitlines()[-1].startswith("#")


@pytest.mark.parametrize(
    "retention",
    [
        "lsof",
        "recent-folder",
        "changelog",
        "merge-pending",
        "open-pr",
        "next-round",
        "non-official",
    ],
)
def test_each_file_and_review_retention_condition_is_reported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    retention: str,
) -> None:
    project, scratch = _project(tmp_path)
    clone_dir_name = "working-copy" if retention != "non-official" else "simulation"
    clone_dir = scratch / clone_dir_name
    clone_dir.mkdir()
    database_name = "formal-clone.sqlite3" if retention != "non-official" else "sim.sqlite3"
    database = clone_dir / database_name
    _make_sqlite(database)
    open_paths: set[str] = set()
    if retention == "lsof":
        open_paths.add(str(database))
    pr_bodies: list[str] = []
    if retention == "open-pr":
        pr_bodies.append(f"Investigate {clone_dir_name}")
    _fake_external_commands(monkeypatch, open_paths=open_paths, pr_bodies=pr_bodies)

    if retention == "recent-folder":
        recent_file = clone_dir / "recent-note.txt"
        recent_file.write_text("active", encoding="utf-8")
        os.utime(recent_file, ns=(RECENT_NS, RECENT_NS))
    elif retention == "changelog":
        (project / "data" / "databases" / "MERGE_CHANGELOG.jsonl").write_text(
            json.dumps({"source": str(database)}) + "\n",
            encoding="utf-8",
        )
    elif retention == "merge-pending":
        (clone_dir / "MERGE_PENDING.json").write_text("{}\n", encoding="utf-8")
    elif retention == "next-round":
        prompt_dir = scratch / "next-round-20261214"
        prompt_dir.mkdir()
        prompt = prompt_dir / "prompt.txt"
        prompt.write_text(f"Use {clone_dir_name} later", encoding="utf-8")
        os.utime(prompt, ns=(RECENT_NS, RECENT_NS))

    summary = _run(project, scratch / "out")

    assert summary.clone_count == 1
    assert summary.deletable_clone_count == 0
    report = summary.report_path.read_text(encoding="utf-8")
    reason_fragment = {
        "lsof": "lsof 顯示有程序開啟",
        "recent-folder": "6 小時內有檔案改動",
        "changelog": "MERGE_CHANGELOG.jsonl 的 source 欄",
        "merge-pending": "待合併資料庫標記",
        "open-pr": "開放 PR 說明",
        "next-round": "next-round prompt",
        "non-official": "不是可辨識的正式",
    }[retention]
    assert reason_fragment in report
    assert str(database) not in summary.list_path.read_text(encoding="utf-8")


def test_all_versions_are_listed_only_when_the_whole_group_is_deletable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, scratch = _project(tmp_path)
    first = scratch / "copy-a" / "formal-clone.sqlite3"
    second = scratch / "copy-b" / "replay-backfill-copy.sqlite3"
    _make_sqlite(first, counter=12, page_count=5)
    _make_sqlite(second, counter=12, page_count=5)
    _fake_external_commands(monkeypatch, open_paths={str(second)})

    summary = _run(project, scratch / "out")

    assert summary.group_count == 1
    assert summary.clone_count == 2
    assert summary.deletable_clone_count == 0
    text = summary.list_path.read_text(encoding="utf-8")
    assert str(first) not in text
    assert str(second) not in text
    assert "整組不列" in summary.report_path.read_text(encoding="utf-8")


def test_list_contains_absolute_database_and_sidecar_paths_accepted_by_msa_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, scratch = _project(tmp_path)
    first = scratch / "copy-a" / "formal-clone.sqlite3"
    second = scratch / "copy-b" / "replay-backfill-copy.sqlite3"
    _make_sqlite(first, counter=18, page_count=9)
    _make_sqlite(second, counter=18, page_count=9)
    wal = Path(f"{second}-wal")
    shm = Path(f"{second}-shm")
    wal.write_bytes(b"sidecar")
    shm.write_bytes(b"shared memory")
    os.utime(wal, ns=(OLD_NS, OLD_NS))
    os.utime(shm, ns=(OLD_NS, OLD_NS))
    _fake_external_commands(monkeypatch)

    summary = _run(project, scratch / "out")

    assert summary.group_count == 1
    assert summary.deletable_clone_count == 2
    targets, _ = msa_delete._read_target_list(  # pyright: ignore[reportPrivateUsage]
        summary.list_path
    )
    assert targets == [str(first), str(second), str(wal), str(shm)]
    assert all(Path(target).is_absolute() for target in targets)
    assert summary.list_path.name.startswith("stale_clones_")
    report = summary.report_path.read_text(encoding="utf-8")
    assert "同組全刪才會釋出共用頁面" in report
    assert "mtime" in report


def test_candidates_under_data_are_retained(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, _ = _project(tmp_path)
    database = project / "data" / "databases" / "replay-backfill.sqlite3"
    _make_sqlite(database)
    _fake_external_commands(monkeypatch)
    clone = sweep.Clone(
        database,
        7,
        3,
        [sweep.Component(database, 256, OLD_NS, 256)],
    )

    sweep._add_retention_reasons(  # pyright: ignore[reportPrivateUsage]
        clone,
        project_root=project,
        scratch_root=project,
        sources=set(),
        pr_bodies=[],
        prompt_texts=[],
        global_reasons=[],
        now_ns=int(NOW.timestamp() * 1_000_000_000),
        folder_activity={},
    )

    assert "位於 data/ 底下" in clone.reasons
