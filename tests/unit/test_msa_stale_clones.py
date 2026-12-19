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
    output_dir: Path,
    *,
    open_paths: set[str] | None = None,
    unknown_paths: set[str] | None = None,
    pr_bodies: list[str] | None = None,
    pr_result: subprocess.CompletedProcess[str] | None = None,
) -> sweep.LsofExecutor:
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
            assert args == [
                "gh",
                "pr",
                "list",
                "--state",
                "open",
                "--json",
                "number,headRefName,title,body",
                "--limit",
                "1000",
            ]
            if pr_result is not None:
                return subprocess.CompletedProcess(
                    args, pr_result.returncode, pr_result.stdout, pr_result.stderr
                )
            rows = [
                {
                    "number": index + 1,
                    "headRefName": f"synthetic-branch-{index + 1}",
                    "title": f"Synthetic pull request {index + 1}",
                    "body": body,
                }
                for index, body in enumerate(bodies)
            ]
            return subprocess.CompletedProcess(args, 0, json.dumps(rows), "")
        raise AssertionError(f"unexpected external command: {args}")

    monkeypatch.setattr(sweep.subprocess, "run", fake_run)

    def fake_lsof(
        args: list[str],
        *,
        capture_output: bool,
        text: bool,
        check: bool,
        timeout: float,
    ) -> subprocess.CompletedProcess[str]:
        del capture_output, text, check, timeout
        assert args == ["lsof", "-nP", "-w", "-F", "pn", "-u", str(os.getuid())]
        if unknown:
            return subprocess.CompletedProcess(args, 1, "", "")
        output = _valid_lsof_output(output_dir, opened_paths=opened)
        return subprocess.CompletedProcess(args, 0, output, "")

    def fake_private_size(path: str | os.PathLike[str]) -> int:
        return Path(path).stat().st_size

    monkeypatch.setattr(sweep, "private_size_for_path", fake_private_size)
    return fake_lsof


def _valid_lsof_output(
    output_dir: Path,
    *,
    opened_paths: set[str] | None = None,
    include_sentinel: bool = True,
) -> str:
    output = ""
    if include_sentinel:
        sentinels = list(output_dir.glob(".msa-lsof-sentinel-*"))
        assert len(sentinels) == 1
        output += f"p{os.getpid()}\nf3\nn{sentinels[0].resolve()}\n"
    for name in sorted(opened_paths or set()):
        output += f"p413\nf4\nn{Path(name).resolve()}\n"
    return output


@pytest.mark.parametrize(
    ("case", "expected_open", "expected_reason"),
    [
        ("success", False, ""),
        ("empty-name", False, ""),
        ("target-open", True, "413"),
        ("sentinel-missing", None, "哨兵"),
        ("exit-one", None, "非零退出碼"),
        ("stderr", None, "stderr"),
        ("malformed", None, "格式無效"),
    ],
)
def test_lsof_status_requires_evidence_for_process_clear(
    tmp_path: Path,
    case: str,
    expected_open: bool | None,
    expected_reason: str,
) -> None:
    target = tmp_path / "synthetic.sqlite3"
    target.write_bytes(b"candidate")
    output_dir = tmp_path / "out"
    output_dir.mkdir()

    def fake_run(
        args: list[str], *, capture_output: bool, text: bool, check: bool, timeout: float
    ) -> subprocess.CompletedProcess[str]:
        del capture_output, text, check, timeout
        assert args == ["lsof", "-nP", "-w", "-F", "pn", "-u", str(os.getuid())]
        if case == "exit-one":
            return subprocess.CompletedProcess(args, 1, "", "")
        if case == "stderr":
            return subprocess.CompletedProcess(args, 0, _valid_lsof_output(output_dir), "warning")
        if case == "malformed":
            return subprocess.CompletedProcess(args, 0, "xinvalid\n", "")
        if case == "sentinel-missing":
            return subprocess.CompletedProcess(
                args,
                0,
                f"p{os.getpid()}\nn{target.resolve()}\n",
                "",
            )
        output = _valid_lsof_output(
            output_dir,
            opened_paths={str(target)} if case == "target-open" else set(),
        )
        if case == "empty-name":
            output += "p414\nf5\nn\n"
        return subprocess.CompletedProcess(args, 0, output, "")

    observed_open, detail = sweep._lsof_status(  # pyright: ignore[reportPrivateUsage]
        [target], output_dir, executor=fake_run
    )[target]

    assert observed_open is expected_open
    if expected_reason:
        assert detail is not None and expected_reason in detail
    else:
        assert detail is None


def test_shared_lsof_status_entry_point_keeps_sentinel_visible_during_observation(
    tmp_path: Path,
) -> None:
    target = tmp_path / "synthetic.sqlite3"
    target.write_bytes(b"candidate")
    output_dir = tmp_path / "out"
    output_dir.mkdir()
    calls: list[list[str]] = []

    def fake_run(
        args: list[str], *, capture_output: bool, text: bool, check: bool, timeout: float
    ) -> subprocess.CompletedProcess[str]:
        del capture_output, text, check, timeout
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, _valid_lsof_output(output_dir), "")

    observed = sweep.lsof_status([target], output_dir, executor=fake_run)

    assert len(calls) == 1
    assert observed == {target: (False, None)}
    assert list(output_dir.glob(".msa-lsof-sentinel-*")) == []


def test_lsof_status_can_match_open_paths_beneath_a_directory(tmp_path: Path) -> None:
    target = tmp_path / "worktree"
    target.mkdir()
    opened_file = target / "nested" / "source.py"
    output_dir = tmp_path / "out"
    output_dir.mkdir()

    def fake_run(
        args: list[str], *, capture_output: bool, text: bool, check: bool, timeout: float
    ) -> subprocess.CompletedProcess[str]:
        del capture_output, text, check, timeout
        output = _valid_lsof_output(output_dir, opened_paths={str(opened_file)})
        return subprocess.CompletedProcess(args, 0, output, "")

    observed = sweep.lsof_status([target], output_dir, executor=fake_run, match_descendants=True)

    assert observed == {target: (True, "413")}


def test_lsof_status_timeout_and_missing_tool_are_unknown(
    tmp_path: Path,
) -> None:
    target = tmp_path / "synthetic.sqlite3"
    target.write_bytes(b"candidate")
    output_dir = tmp_path / "out"
    output_dir.mkdir()

    def timeout_run(
        args: list[str], *, capture_output: bool, text: bool, check: bool, timeout: float
    ) -> subprocess.CompletedProcess[str]:
        del args, capture_output, text, check, timeout
        raise subprocess.TimeoutExpired("lsof", 15)

    opened, detail = sweep._lsof_status(  # pyright: ignore[reportPrivateUsage]
        [target], output_dir, executor=timeout_run
    )[target]
    assert opened is None
    assert detail is not None and "逾時" in detail

    def missing_run(
        args: list[str], *, capture_output: bool, text: bool, check: bool, timeout: float
    ) -> subprocess.CompletedProcess[str]:
        del args, capture_output, text, check, timeout
        raise FileNotFoundError("lsof")

    opened, detail = sweep._lsof_status(  # pyright: ignore[reportPrivateUsage]
        [target], output_dir, executor=missing_run
    )[target]
    assert opened is None
    assert detail is not None and "找不到 lsof" in detail


def test_lsof_marks_scan_unknown_if_target_disappears_during_query(tmp_path: Path) -> None:
    target = tmp_path / "synthetic.sqlite3"
    target.write_bytes(b"candidate")
    output_dir = tmp_path / "out"
    output_dir.mkdir()

    def remove_target(
        args: list[str], *, capture_output: bool, text: bool, check: bool, timeout: float
    ) -> subprocess.CompletedProcess[str]:
        del capture_output, text, check, timeout
        target.unlink()
        return subprocess.CompletedProcess(args, 0, _valid_lsof_output(output_dir), "")

    opened, detail = sweep._lsof_status(  # pyright: ignore[reportPrivateUsage]
        [target], output_dir, executor=remove_target
    )[target]
    assert opened is None
    assert detail is not None and "查詢期間消失" in detail


def test_lsof_removes_sentinel_when_executor_raises(tmp_path: Path) -> None:
    target = tmp_path / "synthetic.sqlite3"
    target.write_bytes(b"candidate")
    output_dir = tmp_path / "out"
    output_dir.mkdir()

    def fail(
        args: list[str], *, capture_output: bool, text: bool, check: bool, timeout: float
    ) -> subprocess.CompletedProcess[str]:
        del args, capture_output, text, check, timeout
        raise RuntimeError("synthetic executor failure")

    with pytest.raises(RuntimeError, match="synthetic executor failure"):
        sweep._lsof_status(  # pyright: ignore[reportPrivateUsage]
            [target], output_dir, executor=fail
        )
    assert list(output_dir.glob(".msa-lsof-sentinel-*")) == []


def test_lsof_lists_all_targets_once_and_matches_open_wal(tmp_path: Path) -> None:
    first = tmp_path / "first.sqlite3"
    second = tmp_path / "second.sqlite3"
    wal = Path(f"{second}-wal")
    first.write_bytes(b"candidate")
    second.write_bytes(b"candidate")
    wal.write_bytes(b"wal")
    output_dir = tmp_path / "out"
    output_dir.mkdir()
    components = [
        sweep.Component(first, 9, OLD_NS, 9),
        sweep.Component(second, 9, OLD_NS, 9),
        sweep.Component(wal, 3, OLD_NS, 3),
    ]
    calls: list[list[str]] = []

    def mixed_run(
        args: list[str], *, capture_output: bool, text: bool, check: bool, timeout: float
    ) -> subprocess.CompletedProcess[str]:
        del capture_output, text, check, timeout
        assert args == ["lsof", "-nP", "-w", "-F", "pn", "-u", str(os.getuid())]
        calls.append(args)
        output = _valid_lsof_output(output_dir, opened_paths={str(wal)})
        return subprocess.CompletedProcess(args, 0, output, "")

    sweep._check_lsof_components(  # pyright: ignore[reportPrivateUsage]
        components, output_dir, executor=mixed_run
    )
    assert len(calls) == 1
    assert components[0].lsof_opened is False
    assert components[1].lsof_opened is False
    assert components[2].lsof_opened is True
    assert components[2].lsof_detail == "413"
    assert list(output_dir.glob(".msa-lsof-sentinel-*")) == []


def _run(
    project: Path,
    out: Path,
    *,
    now: datetime = NOW,
    lsof_executor: sweep.LsofExecutor,
) -> sweep.ScanSummary:
    return sweep.scan_and_write(project, out, min_bytes=100, now=now, lsof_executor=lsof_executor)


def test_non_sqlite_large_file_is_not_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, scratch = _project(tmp_path)
    candidate_dir = scratch / "old-run"
    candidate_dir.mkdir()
    not_database = candidate_dir / "formal-clone.sqlite3"
    not_database.write_bytes(b"not a SQLite database" + bytes(256))
    os.utime(not_database, ns=(OLD_NS, OLD_NS))
    lsof_executor = _fake_external_commands(monkeypatch, scratch / "out")

    summary = _run(project, scratch / "out", lsof_executor=lsof_executor)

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
    output_dir = scratch / "out"
    lsof_executor = _fake_external_commands(
        monkeypatch, output_dir, open_paths=open_paths, pr_bodies=pr_bodies
    )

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

    summary = _run(project, output_dir, lsof_executor=lsof_executor)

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


@pytest.mark.parametrize("field_name", ["headRefName", "title", "body"])
def test_open_pr_reference_matching_ignores_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field_name: str
) -> None:
    project, scratch = _project(tmp_path)
    database = scratch / "working-copy" / "formal-clone.sqlite3"
    _make_sqlite(database)
    output_dir = scratch / "out"
    reference = {
        "number": 1,
        "headRefName": "unrelated-branch",
        "title": "Unrelated pull request",
        "body": "Unrelated description",
    }
    reference[field_name] = "Investigate WORKING-COPY"
    lsof_executor = _fake_external_commands(
        monkeypatch,
        output_dir,
        pr_result=subprocess.CompletedProcess([], 0, json.dumps([reference]), ""),
    )

    summary = _run(project, output_dir, lsof_executor=lsof_executor)

    assert summary.deletable_clone_count == 0
    assert "開放 PR 說明" in summary.report_path.read_text(encoding="utf-8")
    assert str(database) not in summary.list_path.read_text(encoding="utf-8")


def test_open_pr_query_at_limit_is_incomplete_and_retains_clones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, scratch = _project(tmp_path)
    database = scratch / "working-copy" / "formal-clone.sqlite3"
    _make_sqlite(database)
    output_dir = scratch / "out"
    rows = [
        {
            "number": index + 1,
            "headRefName": f"branch-{index + 1}",
            "title": f"Pull request {index + 1}",
            "body": "No clone reference",
        }
        for index in range(1000)
    ]
    lsof_executor = _fake_external_commands(
        monkeypatch,
        output_dir,
        pr_result=subprocess.CompletedProcess([], 0, json.dumps(rows), ""),
    )

    summary = _run(project, output_dir, lsof_executor=lsof_executor)

    report = summary.report_path.read_text(encoding="utf-8")
    assert summary.deletable_clone_count == 0
    assert "達上限 1000 筆" in report
    assert "結果可能截斷" in report
    assert str(database) not in summary.list_path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("rows", "reason"),
    [
        ([{"number": 1, "headRefName": "branch", "title": "title"}], "body"),
        (
            [{"number": 1, "headRefName": "branch", "title": 7, "body": "body"}],
            "title",
        ),
        (
            [{"number": 1, "headRefName": "branch", "title": "title", "body": None}],
            "body",
        ),
        (
            [{"number": 1, "headRefName": 42, "title": "title", "body": "body"}],
            "headRefName",
        ),
        ([{"number": "1", "headRefName": "branch", "title": "title", "body": "body"}], "number"),
    ],
)
def test_open_pr_required_fields_must_be_complete_strings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rows: list[dict[str, object]],
    reason: str,
) -> None:
    project, scratch = _project(tmp_path)
    database = scratch / "working-copy" / "formal-clone.sqlite3"
    _make_sqlite(database)
    output_dir = scratch / "out"
    lsof_executor = _fake_external_commands(
        monkeypatch,
        output_dir,
        pr_result=subprocess.CompletedProcess([], 0, json.dumps(rows), ""),
    )

    summary = _run(project, output_dir, lsof_executor=lsof_executor)

    report = summary.report_path.read_text(encoding="utf-8")
    assert summary.deletable_clone_count == 0
    assert reason in report
    assert "引用覆蓋不完整" in report
    assert str(database) not in summary.list_path.read_text(encoding="utf-8")


def test_invalid_open_pr_json_retains_clones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, scratch = _project(tmp_path)
    database = scratch / "working-copy" / "formal-clone.sqlite3"
    _make_sqlite(database)
    output_dir = scratch / "out"
    lsof_executor = _fake_external_commands(
        monkeypatch,
        output_dir,
        pr_result=subprocess.CompletedProcess([], 0, "{not-json", ""),
    )

    summary = _run(project, output_dir, lsof_executor=lsof_executor)

    report = summary.report_path.read_text(encoding="utf-8")
    assert summary.deletable_clone_count == 0
    assert "開放 PR 回傳 JSON 無效" in report
    assert str(database) not in summary.list_path.read_text(encoding="utf-8")


def test_failed_open_pr_query_retains_clones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, scratch = _project(tmp_path)
    database = scratch / "working-copy" / "formal-clone.sqlite3"
    _make_sqlite(database)
    output_dir = scratch / "out"
    lsof_executor = _fake_external_commands(
        monkeypatch,
        output_dir,
        pr_result=subprocess.CompletedProcess([], 1, "", "synthetic gh failure"),
    )

    summary = _run(project, output_dir, lsof_executor=lsof_executor)

    report = summary.report_path.read_text(encoding="utf-8")
    assert summary.deletable_clone_count == 0
    assert "無法查詢開放 PR" in report
    assert "引用覆蓋不完整" in report
    assert str(database) not in summary.list_path.read_text(encoding="utf-8")


def test_complete_open_pr_listing_without_reference_allows_classification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, scratch = _project(tmp_path)
    database = scratch / "working-copy" / "formal-clone.sqlite3"
    _make_sqlite(database)
    output_dir = scratch / "out"
    lsof_executor = _fake_external_commands(
        monkeypatch, output_dir, pr_bodies=["Unrelated maintenance task"]
    )

    summary = _run(project, output_dir, lsof_executor=lsof_executor)

    assert summary.deletable_clone_count == 1
    assert str(database) in summary.list_path.read_text(encoding="utf-8")


def test_all_versions_are_listed_only_when_the_whole_group_is_deletable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, scratch = _project(tmp_path)
    first = scratch / "copy-a" / "formal-clone.sqlite3"
    second = scratch / "copy-b" / "replay-backfill-copy.sqlite3"
    _make_sqlite(first, counter=12, page_count=5)
    _make_sqlite(second, counter=12, page_count=5)
    wal = Path(f"{second}-wal")
    wal.write_bytes(b"open wal")
    os.utime(wal, ns=(OLD_NS, OLD_NS))
    output_dir = scratch / "out"
    lsof_executor = _fake_external_commands(monkeypatch, output_dir, open_paths={str(wal)})

    summary = _run(project, output_dir, lsof_executor=lsof_executor)

    assert summary.group_count == 1
    assert summary.clone_count == 2
    assert summary.deletable_clone_count == 0
    text = summary.list_path.read_text(encoding="utf-8")
    assert str(first) not in text
    assert str(second) not in text
    report = summary.report_path.read_text(encoding="utf-8")
    assert "整組不列" in report
    assert f"lsof 顯示有程序開啟 {wal}" in report


def test_unknown_sidecar_keeps_every_version_out_of_candidate_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, scratch = _project(tmp_path)
    first = scratch / "copy-a" / "formal-clone.sqlite3"
    second = scratch / "copy-b" / "replay-backfill-copy.sqlite3"
    _make_sqlite(first, counter=16, page_count=8)
    _make_sqlite(second, counter=16, page_count=8)
    sidecar = Path(f"{second}-wal")
    sidecar.write_bytes(b"synthetic sidecar")
    os.utime(sidecar, ns=(OLD_NS, OLD_NS))
    output_dir = scratch / "out"
    lsof_executor = _fake_external_commands(monkeypatch, output_dir, unknown_paths={str(sidecar)})

    summary = _run(project, output_dir, lsof_executor=lsof_executor)
    assert summary.group_count == 1
    assert summary.deletable_clone_count == 0
    candidates = summary.list_path.read_text(encoding="utf-8")
    assert str(first) not in candidates
    assert str(second) not in candidates
    report = summary.report_path.read_text(encoding="utf-8")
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
    output_dir = scratch / "out"
    lsof_executor = _fake_external_commands(monkeypatch, output_dir)

    summary = _run(project, output_dir, lsof_executor=lsof_executor)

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
    assert "本使用者可見程序中未見開啟" in report
    assert "msa_delete 執行時會再查一次" in report
    assert "mtime" in report


def test_candidates_under_data_are_retained(
    tmp_path: Path,
) -> None:
    project, _ = _project(tmp_path)
    database = project / "data" / "databases" / "replay-backfill.sqlite3"
    _make_sqlite(database)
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
