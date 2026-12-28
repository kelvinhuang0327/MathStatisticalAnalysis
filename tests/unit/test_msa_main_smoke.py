from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Any

import pytest
from tools import msa_main_smoke as smoke  # pyright: ignore[reportMissingTypeStubs]


def _git(root: Path, *args: str) -> str:
    environment = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
    }
    result = subprocess.run(
        ["git", *args],
        cwd=root,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _config() -> dict[str, Any]:
    keys = list(smoke.CHECKS)
    return {
        "schema_version": 1,
        "limits": {
            "seconds": 600,
            "read_bytes": 20_000_000_000,
            "minimum_free_bytes": 1,
            "full_percent": 99.9,
            "disk_saturated_mbps": 1500,
            "disk_samples": 2,
            "output_bytes": 100_000,
            "item_seconds": {key: 30 for key in keys},
            "item_read_bytes": {key: 1_000_000 for key in keys},
        },
        "thresholds": {
            "hard_read_bytes": {key: 1_000_000 for key in keys},
            "read": {"ratio": 1.5, "minimum_delta_bytes": 10},
            "cpu": {"ratio": 1.5, "minimum_delta_seconds": 5},
            "elapsed": {"ratio": 2.5, "minimum_delta_seconds": 30},
        },
        "rationale": {},
    }


def _repo(root: Path) -> Path:
    root.mkdir()
    _git(root, "init", "-b", "main")
    (root / "tools").mkdir()
    (root / "src" / "lottolab").mkdir(parents=True)
    (root / "config").mkdir()
    (root / ".task-data" / "_scratch").mkdir(parents=True)
    (root / "src" / "lottolab" / "__init__.py").write_text("", encoding="utf-8")
    (root / "src" / "lottolab" / "engine.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "tools" / "msa_progress.py").write_text(
        "from lottolab import engine\n", encoding="utf-8"
    )
    for name in (
        "msa_merge.py",
        "msa_stage_rerun_check.py",
        "msa_stage_rank_preview.py",
        "msa_ranking_acceptance.py",
        "msa_main_smoke.py",
        "msa_import_dependents.py",
    ):
        (root / "tools" / name).write_text("VALUE = 1\n", encoding="utf-8")
    (root / "config" / "msa_main_smoke.json").write_text(
        json.dumps(_config()), encoding="utf-8"
    )
    _git(root, "add", "-A")
    _git(
        root,
        "-c",
        "user.name=Smoke Test",
        "-c",
        "user.email=smoke@example.invalid",
        "commit",
        "-m",
        "initial",
    )
    return root


def _outcome(
    *,
    read_bytes: int = 100,
    cpu_seconds: float = 1.0,
    elapsed_seconds: float = 1.0,
    exit_code: int | None = 0,
    timed_out: bool = False,
    read_limit_hit: bool = False,
    output_limit_hit: bool = False,
    stop_reason: str | None = None,
    error: str | None = None,
) -> smoke.CommandOutcome:
    return smoke.CommandOutcome(
        started_at="2026-12-28T00:00:00+00:00",
        elapsed_seconds=elapsed_seconds,
        read_bytes=read_bytes,
        cpu_seconds=cpu_seconds,
        exit_code=exit_code,
        timed_out=timed_out,
        read_limit_hit=read_limit_hit,
        output_limit_hit=output_limit_hit,
        stop_reason=stop_reason,
        error=error,
    )


def _baseline(summary: object | None = None) -> dict[str, object]:
    return {
        "summary": {"rankings": ["one", "two"]} if summary is None else summary,
        "exit_code": 0,
        "read_bytes": 100,
        "cpu_seconds": 1.0,
        "elapsed_seconds": 1.0,
    }


def test_missing_baseline_never_reports_normal() -> None:
    status, detail, differences = smoke.classify(
        "msa_progress",
        _outcome(),
        {"summary": "same"},
        None,
        _config()["thresholds"],
    )

    assert status == smoke.STATUS_UNKNOWN
    assert "沒有" in detail
    assert differences == []


def test_cli_accepts_explicit_main_checkout_root() -> None:
    args = smoke.build_parser().parse_args(
        ["--repo-root", "/tmp/main-checkout", "--only", "msa_progress"]
    )

    assert args.repo_root == Path("/tmp/main-checkout")


def test_cli_accepts_managed_clone_task_code() -> None:
    args = smoke.build_parser().parse_args(["--task-code", "pmc1-c3"])

    assert args.task_code == "pmc1-c3"


def test_merge_status_command_maps_to_official_merge_tool(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path / "repo")
    command = smoke._command(  # pyright: ignore[reportPrivateUsage]
        "msa_merge_status",
        repo,
        stage_db=None,
        ranking_db=None,
        snapshot_path=repo / "snapshot.json",
        tool_ref=_git(repo, "rev-parse", "HEAD"),
    )

    assert command is not None
    assert command[-2:] == ["tools/msa_merge.py", "--status"]


def test_ranking_acceptance_uses_bounded_power_lotto_window(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    command = smoke._command(  # pyright: ignore[reportPrivateUsage]
        "msa_ranking_acceptance",
        repo,
        stage_db=None,
        ranking_db=repo / "ranking.sqlite3",
        snapshot_path=repo / "snapshot.json",
        tool_ref=None,
    )

    assert command is not None
    assert command[command.index("--lottery") + 1] == "POWER_LOTTO"
    assert command[command.index("--window") + 1] == "RECENT_50"


@pytest.mark.parametrize(
    ("current", "expected"),
    [
        ({"rankings": ["one"]}, smoke.STATUS_DIFFERENT),
        ({"rankings": ["one", "two"]}, smoke.STATUS_DIFFERENT),
    ],
    ids=["missing-strategy", "same-output-before-exit-change"],
)
def test_output_and_exit_changes_are_reported(
    current: object, expected: str
) -> None:
    prior = _baseline()
    exit_code = 1 if current == {"rankings": ["one", "two"]} else 0
    status, _detail, differences = smoke.classify(
        "msa_progress",
        _outcome(exit_code=exit_code),
        current,
        prior,
        _config()["thresholds"],
    )

    assert status == expected
    if current == {"rankings": ["one"]}:
        assert any("rankings" in item["field"] for item in differences)


def test_changed_database_input_is_not_reported_as_normal_or_tool_regression() -> None:
    prior = _baseline()
    prior["input_fingerprint"] = {"db": {"size": 100, "mtime_ns": 10}}
    status, detail, differences = smoke.classify(
        "msa_progress",
        _outcome(),
        {"rankings": ["one", "two"]},
        prior,
        _config()["thresholds"],
        {"db": {"size": 100, "mtime_ns": 11}},
    )

    assert status == smoke.STATUS_INPUT_CHANGED
    assert "指紋已變" in detail
    assert differences == []


def test_changed_tool_output_with_same_database_is_still_detected() -> None:
    prior = _baseline()
    prior["input_fingerprint"] = {"db": {"size": 100, "mtime_ns": 10}}
    status, detail, differences = smoke.classify(
        "msa_progress",
        _outcome(),
        {"rankings": ["one", "different"]},
        prior,
        _config()["thresholds"],
        {"db": {"size": 100, "mtime_ns": 10}},
    )

    assert status == smoke.STATUS_DIFFERENT
    assert "輸出有" in detail
    assert any(item["field"].startswith("rankings") for item in differences)


def test_crash_cannot_be_normal() -> None:
    status, _detail, _differences = smoke.classify(
        "msa_progress",
        _outcome(exit_code=-9),
        {"rankings": ["one", "two"]},
        _baseline(),
        _config()["thresholds"],
    )

    assert status == smoke.STATUS_UNKNOWN


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        (_outcome(read_bytes=500, read_limit_hit=True), smoke.STATUS_READ),
        (_outcome(timed_out=True), smoke.STATUS_SLOW),
        (
            smoke.CommandOutcome(
                started_at="now",
                elapsed_seconds=1,
                read_bytes=None,
                cpu_seconds=None,
                exit_code=None,
                stop_reason="meter",
                error="meter unavailable",
            ),
            smoke.STATUS_UNKNOWN,
        ),
        (_outcome(stop_reason="正式庫匯入租約存在"), smoke.STATUS_DEFERRED),
        (_outcome(stop_reason="可用空間 10 bytes, 低於 20 bytes"), smoke.STATUS_DEFERRED),
    ],
    ids=["read-cap", "time-cap", "unknown-meter", "active-import", "low-space"],
)
def test_stops_and_unknown_inputs_never_report_normal(
    outcome: smoke.CommandOutcome, expected: str
) -> None:
    status, _detail, _differences = smoke.classify(
        "msa_progress",
        outcome,
        {"rankings": ["one", "two"]},
        _baseline(),
        _config()["thresholds"],
    )

    assert status == expected


def test_read_volume_and_cpu_thresholds_take_priority_over_output_diff() -> None:
    status, detail, _differences = smoke.classify(
        "msa_progress",
        _outcome(read_bytes=2_000_000_000),
        {"rankings": ["one"]},
        _baseline(),
        _config()["thresholds"],
    )

    assert status == smoke.STATUS_READ
    assert "讀取" in detail


def test_timed_out_read_regression_is_reported_as_read_too_much() -> None:
    status, detail, _differences = smoke.classify(
        "msa_progress",
        _outcome(read_bytes=8_855_486_464, timed_out=True),
        {"rankings": ["one"]},
        _baseline(),
        _config()["thresholds"],
    )

    assert status == smoke.STATUS_READ
    assert "到達時間上限前" in detail


def test_timed_out_run_without_read_regression_stays_slow() -> None:
    status, detail, _differences = smoke.classify(
        "msa_progress",
        _outcome(read_bytes=100, timed_out=True),
        {"rankings": ["one"]},
        _baseline(),
        _config()["thresholds"],
    )

    assert status == smoke.STATUS_SLOW
    assert "時間上限" in detail


def test_normalizer_removes_only_transient_fields() -> None:
    result = smoke._normalize_value(  # pyright: ignore[reportPrivateUsage]
        {
            "main_commit": "abc",
            "elapsed_seconds": 4,
            "timestamp": "now",
            "rankings": [{"strategy_id": "keep", "rate": 0.2}],
        }
    )

    assert result == {"rankings": [{"strategy_id": "keep", "rate": 0.2}]}


def test_preflight_defers_import_and_low_space(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config()
    lease = tmp_path / smoke.LEASE_RELATIVE_PATH
    lease.parent.mkdir(parents=True)
    lease.write_text("{}", encoding="utf-8")
    assert (
        smoke._preflight_blocker(tmp_path, config)  # pyright: ignore[reportPrivateUsage]
        == "正式庫匯入租約存在"
    )
    lease.unlink()

    def fake_disk_usage(_path: str | Path) -> Any:
        return SimpleNamespace(total=100, free=0, used=100)

    monkeypatch.setattr(
        smoke.shutil,
        "disk_usage",
        fake_disk_usage,
    )
    assert "低於" in (
        smoke._preflight_blocker(tmp_path, config)  # pyright: ignore[reportPrivateUsage]
        or ""
    )


def test_worktree_state_can_live_in_its_main_checkout_scratch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path / "main")
    worktree = tmp_path / "worktree"
    _git(repo, "worktree", "add", "--detach", str(worktree), "HEAD")
    state_dir = repo / ".task-data" / "_scratch" / "task-state"

    def no_blocker(*_args: object) -> None:
        return None

    monkeypatch.setattr(
        smoke, "_preflight_blocker", no_blocker
    )  # pyright: ignore[reportPrivateUsage]
    result = smoke.run_smoke(
        worktree,
        state_dir=state_dir,
        selected=("msa_stage_rerun_check",),
    )

    assert result["overall"] == smoke.STATUS_UNKNOWN
    assert (state_dir / "runs").is_dir()


def test_dependency_map_attributes_a_merge_to_its_imported_tool(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path / "repo")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-b", "change-engine")
    (repo / "src" / "lottolab" / "engine.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(
        repo,
        "-c",
        "user.name=Smoke Test",
        "-c",
        "user.email=smoke@example.invalid",
        "commit",
        "-m",
        "change imported engine",
    )
    _git(repo, "checkout", "main")
    _git(
        repo,
        "-c",
        "user.name=Smoke Test",
        "-c",
        "user.email=smoke@example.invalid",
        "merge",
        "--no-ff",
        "change-engine",
        "-m",
        "Merge pull request #1206 from fixture/change-engine",
    )
    head = _git(repo, "rev-parse", "HEAD")

    impact = smoke.dependency_impact(
        repo,
        base,
        head,
        cache_dir=repo / ".task-data" / "_scratch" / "cache",
    )

    assert impact.by_check["msa_progress"] == ("1206",)
    assert impact.by_check["msa_merge_status"] == ()
    assert impact.changed_checks == ("msa_progress",)


def test_dependency_map_attributes_merge_tool_changes_to_merge_status(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path / "repo")
    merge_tool = repo / "tools" / "msa_merge.py"
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-b", "change-merge-tool")
    merge_tool.write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "add", "tools/msa_merge.py")
    _git(
        repo,
        "-c",
        "user.name=Smoke Test",
        "-c",
        "user.email=smoke@example.invalid",
        "commit",
        "-m",
        "change merge tool",
    )
    _git(repo, "checkout", "main")
    _git(
        repo,
        "-c",
        "user.name=Smoke Test",
        "-c",
        "user.email=smoke@example.invalid",
        "merge",
        "--no-ff",
        "change-merge-tool",
        "-m",
        "Merge pull request #1272 from fixture/change-merge-tool",
    )

    impact = smoke.dependency_impact(
        repo,
        base,
        _git(repo, "rev-parse", "HEAD"),
        cache_dir=repo / ".task-data" / "_scratch" / "cache",
    )

    assert impact.by_check["msa_merge_status"] == ("1272",)
    assert impact.changed_checks == ("msa_merge_status",)


def test_historical_runner_loads_namespace_packages_from_git(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path / "repo")
    namespace = repo / "src" / "lottolab" / "research"
    namespace.mkdir()
    (namespace / "candidate.py").write_text("VALUE = 7\n", encoding="utf-8")
    (repo / "tools" / "helper.py").write_text("VALUE = 9\n", encoding="utf-8")
    (repo / "tools" / "msa_progress.py").write_text(
        "from lottolab.research import candidate\n"
        "from tools import helper\n"
        "print(candidate.VALUE + helper.VALUE)\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(
        repo,
        "-c",
        "user.name=Smoke Test",
        "-c",
        "user.email=smoke@example.invalid",
        "commit",
        "-m",
        "add namespace package",
    )
    revision = _git(repo, "rev-parse", "HEAD")
    command = smoke._command(  # pyright: ignore[reportPrivateUsage]
        "msa_progress",
        repo,
        stage_db=None,
        ranking_db=None,
        snapshot_path=repo / "snapshot.json",
        tool_ref=revision,
    )
    assert command is not None
    result = subprocess.run(
        command,
        cwd=repo,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert "16" in result.stdout


def test_historical_runner_does_not_import_modules_added_after_revision(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path / "repo")
    descriptors = repo / "src" / "lottolab" / "application" / "strategy_descriptors"
    descriptors.mkdir(parents=True)
    (descriptors / "__init__.py").write_text(
        "import importlib\n"
        "import pkgutil\n"
        "for module in pkgutil.iter_modules(__path__):\n"
        "    if not module.name.startswith('_'):\n"
        "        importlib.import_module(f'{__name__}.{module.name}')\n",
        encoding="utf-8",
    )
    (descriptors / "historical.py").write_text("VALUE = 7\n", encoding="utf-8")
    (descriptors / "manifest.json").write_text('{"value": 5}\n', encoding="utf-8")
    (repo / "tools" / "msa_progress.py").write_text(
        "from importlib.resources import files\n"
        "from lottolab.application.strategy_descriptors import historical\n"
        "manifest = files('lottolab.application.strategy_descriptors').joinpath('manifest.json')\n"
        "print(historical.VALUE, manifest.read_text(encoding='utf-8'))\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(
        repo,
        "-c",
        "user.name=Smoke Test",
        "-c",
        "user.email=smoke@example.invalid",
        "commit",
        "-m",
        "add historical descriptor package",
    )
    revision = _git(repo, "rev-parse", "HEAD")
    (descriptors / "added_after_revision.py").write_text(
        "raise RuntimeError('current-only module was imported')\n",
        encoding="utf-8",
    )
    command = smoke._command(  # pyright: ignore[reportPrivateUsage]
        "msa_progress",
        repo,
        stage_db=None,
        ranking_db=None,
        snapshot_path=repo / "snapshot.json",
        tool_ref=revision,
    )
    assert command is not None
    result = subprocess.run(
        command,
        cwd=repo,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == '7 {"value": 5}'


def test_five_merges_without_tool_dependencies_are_skipped_under_thirty_seconds(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path / "repo")
    base = _git(repo, "rev-parse", "HEAD")
    for index in range(5):
        branch = f"fixture-{index}"
        _git(repo, "checkout", "-b", branch)
        (repo / "README.md").write_text(f"unrelated {index}\n", encoding="utf-8")
        _git(repo, "add", "README.md")
        _git(
            repo,
            "-c",
            "user.name=Smoke Test",
            "-c",
            "user.email=smoke@example.invalid",
            "commit",
            "-m",
            f"unrelated {index}",
        )
        _git(repo, "checkout", "main")
        _git(
            repo,
            "-c",
            "user.name=Smoke Test",
            "-c",
            "user.email=smoke@example.invalid",
            "merge",
            "--no-ff",
            branch,
            "-m",
            f"Merge pull request #{2000 + index} from fixture/unrelated-{index}",
        )
    head = _git(repo, "rev-parse", "HEAD")
    started = time.monotonic()

    impact = smoke.dependency_impact(
        repo,
        base,
        head,
        cache_dir=repo / ".task-data" / "_scratch" / "cache",
    )

    assert time.monotonic() - started < 30
    assert all(not prs for prs in impact.by_check.values())
    assert impact.changed_checks == ()


def test_same_commit_three_runs_are_normal_and_skip_unchanged_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path / "repo")
    stage_db = repo / ".task-data" / "_scratch" / "stage.sqlite3"
    ranking_db = repo / ".task-data" / "_scratch" / "ranking.sqlite3"
    stage_db.write_bytes(b"stage")
    ranking_db.write_bytes(b"ranking")
    state_dir = repo / ".task-data" / "_scratch" / "state"
    started = time.monotonic()
    def no_blocker(*_args: object) -> None:
        return None

    monkeypatch.setattr(
        smoke, "_preflight_blocker", no_blocker
    )  # pyright: ignore[reportPrivateUsage]
    calls: list[str] = []

    def fake_command(check: str, *_args: object, **_kwargs: object) -> list[str]:
        calls.append(check)
        return ["fake", check]

    def fake_run(
        command: Sequence[str],
        *,
        stdout_path: Path,
        stderr_path: Path,
        **_kwargs: object,
    ) -> smoke.CommandOutcome:
        check = command[1] if len(command) > 1 else ""
        output = "程序: 已結束\n" if check == "msa_merge_status" else '{"value":1}'
        stdout_path.write_text(output, encoding="utf-8")
        stderr_path.write_text("", encoding="utf-8")
        return _outcome(read_bytes=100, cpu_seconds=1, elapsed_seconds=1)

    monkeypatch.setattr(smoke, "_command", fake_command)
    monkeypatch.setattr(smoke, "run_command", fake_run)
    first = smoke.run_smoke(
        repo,
        state_dir=state_dir,
        stage_db=stage_db,
        ranking_db=ranking_db,
        force=True,
        accept_note="fixture baseline accepted",
    )
    assert first["overall"] == smoke.STATUS_UNKNOWN

    results = [
        smoke.run_smoke(
            repo,
            state_dir=state_dir,
            stage_db=stage_db,
            ranking_db=ranking_db,
        )
        for _ in range(3)
    ]

    assert all(item["overall"] == smoke.STATUS_NORMAL for item in results)
    assert all(
        all(check["status"] == smoke.STATUS_NORMAL for check in item["checks"])
        for item in results
    )
    assert time.monotonic() - started < 30
    assert calls.count("msa_merge_status") == 4
    assert len(calls) == 8

    for index in range(5):
        branch = f"fixture-unrelated-{index}"
        _git(repo, "checkout", "-b", branch)
        (repo / "README.md").write_text(f"unrelated {index}\n", encoding="utf-8")
        _git(repo, "add", "README.md")
        _git(
            repo,
            "-c",
            "user.name=Smoke Test",
            "-c",
            "user.email=smoke@example.invalid",
            "commit",
            "-m",
            f"unrelated {index}",
        )
        _git(repo, "checkout", "main")
        _git(
            repo,
            "-c",
            "user.name=Smoke Test",
            "-c",
            "user.email=smoke@example.invalid",
            "merge",
            "--no-ff",
            branch,
            "-m",
            f"Merge pull request #{2100 + index} from fixture/unrelated-{index}",
        )

    unrelated_merge_started = time.monotonic()
    after_unrelated_merges = [
        smoke.run_smoke(
            repo,
            state_dir=state_dir,
            stage_db=stage_db,
            ranking_db=ranking_db,
        )
        for _ in range(3)
    ]
    assert time.monotonic() - unrelated_merge_started < 30
    assert all(item["overall"] == smoke.STATUS_NORMAL for item in after_unrelated_merges)
    assert all(
        all(
            check["status"] == smoke.STATUS_NORMAL
            and (check.get("skipped") is True or check["check"] == "msa_merge_status")
            for check in item["checks"]
        )
        for item in after_unrelated_merges
    )
    assert calls.count("msa_merge_status") == 7
    assert len(calls) == 11


def test_interruption_kills_the_child_process_group(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    pid_path = tmp_path / "child.pid"
    source = (
        "import pathlib, subprocess, sys, time; "
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
        f"pathlib.Path({str(pid_path)!r}).write_text(str(child.pid)); "
        "time.sleep(30)"
    )
    group_reads = 0

    def interrupt_on_second_poll(group_id: int) -> set[int] | None:
        nonlocal group_reads
        group_reads += 1
        if group_reads == 2:
            raise KeyboardInterrupt
        if group_reads == 1:
            deadline = time.monotonic() + 20
            while not pid_path.exists() and time.monotonic() < deadline:
                Event().wait(0.05)
            assert pid_path.exists()
        return smoke._process_group_pids(group_id)  # pyright: ignore[reportPrivateUsage]

    outcome = smoke.run_command(
        [sys.executable, "-c", source],
        repo_root=repo,
        config=_config(),
        stdout_path=tmp_path / "stdout",
        stderr_path=tmp_path / "stderr",
        max_seconds=30.0,
        max_read_bytes=1_000_000,
        max_output_bytes=100_000,
        usage_reader=lambda _pid: smoke.ProcessUsage(0, 0),
        process_group_reader=interrupt_on_second_poll,
    )

    assert outcome.stop_reason == "interrupted"
    child_pid = int(pid_path.read_text(encoding="utf-8"))
    state = subprocess.run(
        ["ps", "-p", str(child_pid), "-o", "stat="],
        check=False,
        capture_output=True,
        text=True,
    )
    assert state.returncode != 0 or state.stdout.strip().startswith("Z")
