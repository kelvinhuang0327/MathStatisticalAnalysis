from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from tools import msa_queue_explain as diagnose

from lottolab.interfaces.cli.memory_status import MemoryStatus


def make_job(tmp_path: Path, **changes: Any) -> Path:
    directory = tmp_path / ".task-data" / "_scratch" / "heavy-jobs" / "task1" / "job1"
    directory.mkdir(parents=True)
    record: dict[str, Any] = {
        "task_id": "task1",
        "name": "job1",
        "state": "queued",
        "pid": 42,
        "pid_start": "expected",
        "conditions": {"files": ["example"]},
        "condition_poll_seconds": 5,
    }
    record.update(changes)
    (directory / "job.json").write_text(json.dumps(record), encoding="utf-8")
    return directory


def write_condition(directory: Path, **changes: Any) -> None:
    value: dict[str, Any] = {
        "checked_at": 995,
        "missing": ["upstream is not successfully finished"],
        "satisfied": False,
        "impossible": False,
    }
    value.update(changes)
    (directory / "condition-state.json").write_text(json.dumps(value), encoding="utf-8")


@pytest.fixture
def observables(monkeypatch: pytest.MonkeyPatch) -> None:
    def match_process(_record: dict[str, Any]) -> str:
        return "程序識別相符"

    monkeypatch.setattr(diagnose, "process_evidence", match_process)
    monkeypatch.setattr(
        diagnose,
        "power_observation",
        lambda: {
            "source": "battery",
            "battery_percent": 39,
        },
    )
    monkeypatch.setattr(diagnose, "read_memory_status", lambda: MemoryStatus(percentage=13))


def test_fresh_conditions_and_resources_are_observations_only(
    tmp_path: Path,
    observables: None,
) -> None:
    directory = make_job(tmp_path)
    write_condition(directory)
    before = {path.name: path.read_bytes() for path in directory.iterdir()}
    result = diagnose.collect(tmp_path, "task1", "job1", now=1000)
    assert result["recorded_state"] == "queued"
    assert result["process_evidence"] == "程序識別相符"
    assert result["condition_snapshot"]["status"] == "recent"
    assert result["condition_snapshot"]["age_seconds"] == 5
    assert result["condition_snapshot"]["missing"] == ["upstream is not successfully finished"]
    assert result["power_observation"] == {"source": "battery", "battery_percent": 39}
    assert result["memory_observation"]["available_percent"] == 13
    assert result["disk_observation"]["reservation_adjusted"] is False
    assert "不一定是目前等待原因" in result["notice"]
    assert {path.name: path.read_bytes() for path in directory.iterdir()} == before


def test_stale_and_completed_condition_snapshots_never_claim_current_wait(
    tmp_path: Path,
    observables: None,
) -> None:
    directory = make_job(tmp_path)
    write_condition(directory, checked_at=100)
    assert (
        diagnose.collect(tmp_path, "task1", "job1", now=1000)["condition_snapshot"]["status"]
        == "stale"
    )
    job = json.loads((directory / "job.json").read_text(encoding="utf-8"))
    job["state"] = "succeeded"
    (directory / "job.json").write_text(json.dumps(job), encoding="utf-8")
    result = diagnose.collect(tmp_path, "task1", "job1", now=1000)
    assert result["condition_snapshot"]["status"] == "historical"
    assert "未檢查" in result["process_evidence"]


@pytest.mark.parametrize("checked_at", [None, True, 1006, -1])
def test_invalid_condition_timestamp_is_unknown(
    tmp_path: Path,
    observables: None,
    checked_at: object,
) -> None:
    directory = make_job(tmp_path)
    write_condition(directory, checked_at=checked_at)
    assert (
        diagnose.collect(tmp_path, "task1", "job1", now=1000)["condition_snapshot"]["status"]
        == "unknown"
    )


def test_missing_or_malformed_conditions_are_not_inferred(
    tmp_path: Path,
    observables: None,
) -> None:
    directory = make_job(tmp_path)
    assert (
        diagnose.collect(tmp_path, "task1", "job1", now=1000)["condition_snapshot"]["status"]
        == "unknown"
    )
    write_condition(directory, missing=["valid", 7])
    assert (
        diagnose.collect(tmp_path, "task1", "job1", now=1000)["condition_snapshot"]["status"]
        == "unknown"
    )
    write_condition(directory, satisfied=True)
    assert (
        diagnose.collect(tmp_path, "task1", "job1", now=1000)["condition_snapshot"]["status"]
        == "unknown"
    )
    job = json.loads((directory / "job.json").read_text(encoding="utf-8"))
    job.pop("conditions")
    (directory / "job.json").write_text(json.dumps(job), encoding="utf-8")
    assert (
        diagnose.collect(tmp_path, "task1", "job1", now=1000)["condition_snapshot"]["status"]
        == "not_configured"
    )


def test_identity_and_path_traversal_fail_closed(tmp_path: Path, observables: None) -> None:
    directory = make_job(tmp_path, task_id="different")
    with pytest.raises(ValueError, match="身分不符"):
        diagnose.collect(tmp_path, "task1", "job1", now=1000)
    with pytest.raises(ValueError, match="格式錯誤"):
        diagnose.collect(tmp_path, "../task1", "job1", now=1000)
    (directory / "job.json").unlink()
    external = tmp_path / "external.json"
    external.write_text("{}", encoding="utf-8")
    (directory / "job.json").symlink_to(external)
    with pytest.raises(OSError):
        diagnose.collect(tmp_path, "task1", "job1", now=1000)


def test_oversized_or_nonregular_record_is_rejected(tmp_path: Path) -> None:
    directory = make_job(tmp_path)
    record = directory / "job.json"
    record.write_text(" " * (diagnose.MAX_RECORD_BYTES + 1), encoding="utf-8")
    with pytest.raises(ValueError, match="過大"):
        diagnose.read_record(record)
    record.unlink()
    record.mkdir()
    with pytest.raises(ValueError, match="一般檔案"):
        diagnose.read_record(record)


def test_cli_reports_unknown_without_fabricating_percent(
    tmp_path: Path,
    observables: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    make_job(tmp_path, conditions=None)

    def main_root(_root: Path) -> Path:
        return tmp_path

    monkeypatch.setattr(diagnose, "project_main_root", main_root)
    monkeypatch.setattr(diagnose, "read_memory_status", lambda: MemoryStatus(reason="unavailable"))
    assert diagnose.main(["--task-id", "task1", "--name", "job1"]) == 0
    output = capsys.readouterr().out
    assert "未設定前置條件" in output
    assert "可用記憶體觀測: 未知" in output
    assert "未知%" not in output


def test_process_identity_does_not_assume_reused_or_missing_pid_is_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def mismatched(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], 0, "different\n", "")

    def missing(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], 1, "", "")

    monkeypatch.setattr(diagnose.subprocess, "run", mismatched)
    assert "不符" in diagnose.process_evidence({"pid": 123, "pid_start": "expected"})
    assert "缺少" in diagnose.process_evidence({"pid": True, "pid_start": "expected"})
    monkeypatch.setattr(diagnose.subprocess, "run", missing)
    assert "無法核實" in diagnose.process_evidence({"pid": 123, "pid_start": "expected"})


def test_power_unreadable_and_unparseable_are_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    def battery_unknown(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], 0, "Now drawing from 'Battery Power'\n", "")

    def ac_power(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], 0, "Now drawing from 'AC Power'\n", "")

    def low_battery(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            [], 0, "Now drawing from 'Battery Power'\n -InternalBattery-0: 39%; discharging\n", ""
        )

    monkeypatch.setattr(diagnose.sys, "platform", "darwin")
    monkeypatch.setattr(diagnose.subprocess, "run", battery_unknown)
    assert diagnose.power_observation()["source"] == "unknown"
    monkeypatch.setattr(diagnose.subprocess, "run", ac_power)
    assert diagnose.power_observation()["source"] == "ac"
    monkeypatch.setattr(diagnose.subprocess, "run", low_battery)
    assert diagnose.power_observation() == {"source": "battery", "battery_percent": 39}
