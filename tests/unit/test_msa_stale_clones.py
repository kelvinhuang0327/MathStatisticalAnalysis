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
    unknown_paths: set[str] | None = None,
    pr_bodies: list[str] | None = None,
) -> None:
    opened: set[str] = open_paths if open_paths is not None else set()
    unknown: set[str] = unknown_paths if unknown_paths is not None else set()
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
        raise AssertionError(f"unexpected external command: {args}")

    monkeypatch.setattr(sweep.subprocess, "run", fake_run)

    def fake_process_probe(path: Path) -> tuple[bool | None, str | None]:
        if str(path) in opened:
            return True, "413"
        if str(path) in unknown:
            return None, "合成探針結果未知"
        return False, None

    # Test-only injection supplies a complete synthetic no-match result. The
    # production CLI always uses _lsof_status, which cannot infer no-match from rc=1.
    monkeypatch.setattr(sweep, "_lsof_status", fake_process_probe)

    def fake_private_size(path: str | os.PathLike[str]) -> int:
        return Path(path).stat().st_size

    monkeypatch.setattr(sweep, "private_size_for_path", fake_private_size)


@pytest.mark.parametrize(
    ("returncode", "stdout", "stderr", "expected_open", "expected_reason"),
    [
        (1, "", "", None, "退出碼 1"),
        (1, "", "permission warning", None, "退出碼 1"),
        (0, "", "warning", None, "警告"),
        (0, "not-a-pid\n", "", None, "格式無效"),
        (0, "", "", None, "沒有提供"),
        (0, "413\n", "", True, "413"),
    ],
)
def test_lsof_status_requires_evidence_for_process_clear(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    returncode: int,
    stdout: str,
    stderr: str,
    expected_open: bool | None,
    expected_reason: str,
) -> None:
    def fake_run(
        args: list[str], *, capture_output: bool, text: bool, check: bool, timeout: float
    ) -> subprocess.CompletedProcess[str]:
        del capture_output, text, check, timeout
        assert args[0] == "lsof"
        return subprocess.CompletedProcess(args, returncode, stdout, stderr)

    monkeypatch.setattr(sweep.subprocess, "run", fake_run)

    observed_open, detail = sweep._lsof_status(tmp_path / "synthetic.sqlite3")  # pyright: ignore[reportPrivateUsage]

    assert observed_open is expected_open
    assert detail is not None
    assert expected_reason in detail


def test_lsof_status_timeout_and_missing_tool_are_unknown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def timeout_run(
        args: list[str], *, capture_output: bool, text: bool, check: bool, timeout: float
    ) -> subprocess.CompletedProcess[str]:
        del args, capture_output, text, check, timeout
        raise subprocess.TimeoutExpired("lsof", 15)

    monkeypatch.setattr(sweep.subprocess, "run", timeout_run)
    opened, detail = sweep._lsof_status(tmp_path / "synthetic.sqlite3")  # pyright: ignore[reportPrivateUsage]
    assert opened is None
    assert detail is not None and "逾時" in detail

    def missing_run(
        args: list[str], *, capture_output: bool, text: bool, check: bool, timeout: float
    ) -> subprocess.CompletedProcess[str]:
        del args, capture_output, text, check, timeout
        raise FileNotFoundError("lsof")

    monkeypatch.setattr(sweep.subprocess, "run", missing_run)
    opened, detail = sweep._lsof_status(tmp_path / "synthetic.sqlite3")  # pyright: ignore[reportPrivateUsage]
    assert opened is None
    assert detail is not None and "找不到 lsof" in detail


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


def test_unknown_sidecar_keeps_every_version_out_of_candidate_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project, scratch = _project(tmp_path)
    first = scratch / "copy-a" / "formal-clone.sqlite3"
    second = scratch / "copy-b" / "replay-backfill-copy.sqlite3"
    _make_sqlite(first, counter=16, page_count=8)
    _make_sqlite(second, counter=16, page_count=8)
    sidecar = Path(f"{second}-wal")
    sidecar.write_bytes(b"synthetic sidecar")
    os.utime(sidecar, ns=(OLD_NS, OLD_NS))
    _fake_external_commands(monkeypatch, unknown_paths={str(sidecar)})

    out = scratch / "out"
    assert (
        sweep.main(["--project-root", str(project), "--out", str(out), "--min-gib", "0.0000001"])
        == 0
    )

    cli_output = capsys.readouterr().out
    assert "版本組 1 個、可刪 0 份" in cli_output
    candidate_files = list(out.glob("stale_clones_*.txt"))
    assert len(candidate_files) == 1
    candidates = candidate_files[0].read_text(encoding="utf-8")
    assert str(first) not in candidates
    assert str(second) not in candidates
    report = (out / "report.md").read_text(encoding="utf-8")
    assert str(sidecar) in report
    assert "無法確認" in report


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
