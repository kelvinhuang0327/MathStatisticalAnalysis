# pyright: reportPrivateUsage=false

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Generator, Sequence
from contextlib import contextmanager, nullcontext
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from tools import msa_merge
from tools.msa_merge_lineage_extend import ExtensionPlan


def _retention_output(
    *, delete_count: int = 2, known_bytes: int = 1_500_000_000, unknown_count: int = 1
) -> str:
    return json.dumps(
        {
            "counts": {"DELETE": delete_count},
            "estimated_delete_private_bytes_known": known_bytes,
            "delete_private_bytes_unknown_count": unknown_count,
        }
    )


def _holders_output(
    *,
    candidate_count: int = 3,
    delete_list_path: str = "/scratch/delete-list.txt",
    include_count: bool = True,
) -> str:
    report: dict[str, object] = {
        "delete_list_path": delete_list_path,
        "delete_list": [f"/scratch/clone-{index}" for index in range(candidate_count)],
    }
    if include_count:
        report["delete_candidate_count"] = candidate_count
    return "JSON\n" + json.dumps(report, indent=2) + "\nTABLE\nHOLDERS\n"


def _completed(
    args: Sequence[str], stdout: str, returncode: int = 0
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(list(args), returncode, stdout, "")


def test_success_prints_exact_estimate_and_owner_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(msa_merge, "__file__", str(tmp_path / "tools" / "msa_merge.py"))
    calls: list[tuple[list[str], dict[str, Any]]] = []
    outputs = [
        _retention_output(),
        _holders_output(
            delete_list_path=str(tmp_path / ".msa-holder-delete-list.txt"), include_count=False
        ),
    ]

    def fake_run(args: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((list(args), kwargs))
        return _completed(args, outputs[len(calls) - 1])

    monkeypatch.setattr(msa_merge.subprocess, "run", fake_run)
    msa_merge._post_merge_reclaim_hint(tmp_path)

    output = capsys.readouterr().out
    owner_python = tmp_path / ".venv" / "bin" / "python"
    assert (
        "舊備份可刪 2 份；精確估計私有空間 1500000000 bytes (1.40 GiB)，未知 1 份"  # noqa: RUF001
        in output
    )
    assert "已釋放複本候選 3 個" in output
    assert (
        f"Owner 清理舊備份：{owner_python} -B {tmp_path / 'tools' / 'msa_backup_retention.py'} "  # noqa: RUF001
        "--execute"
    ) in output
    assert (
        f"Owner 清理已釋放複本：{owner_python} -B {tmp_path / 'tools' / 'msa_delete.py'} "  # noqa: RUF001
        f"--execute --from-list {tmp_path / '.msa-holder-delete-list.txt'}"
    ) in output
    assert "兩者可能共用區塊" in output
    assert len(calls) == 2
    assert calls[0][0][:2] == [sys.executable, "-B"]
    assert calls[0][0][-1] == "--json"
    assert calls[1][0][:2] == [sys.executable, "-B"]
    assert calls[1][0][-1] == "holders"
    assert all("--execute" not in args for args, _ in calls)
    assert all(kwargs["timeout"] == 120 for _, kwargs in calls)


def test_zero_candidates_prints_summary_without_owner_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(msa_merge, "__file__", str(tmp_path / "tools" / "msa_merge.py"))
    outputs = [
        _retention_output(delete_count=0, known_bytes=0, unknown_count=0),
        _holders_output(candidate_count=0),
    ]
    call_count = 0

    def fake_run(args: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal call_count
        output = outputs[call_count]
        call_count += 1
        return _completed(args, output)

    monkeypatch.setattr(msa_merge.subprocess, "run", fake_run)
    msa_merge._post_merge_reclaim_hint(tmp_path)

    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "目前沒有可回收的舊備份或已釋放複本"
    assert len(lines) == 2
    assert "共用區塊" in lines[1]
    assert not any("Owner 清理" in line for line in lines)


@pytest.mark.parametrize(
    "failure",
    [
        "timeout",
        "nonzero",
        "invalid-json",
        "missing-field",
        "holder-timeout",
        "holder-nonzero",
        "holder-invalid-json",
        "holder-missing-field",
    ],
)
def test_preview_errors_only_warn_and_return_normally(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: str,
) -> None:
    monkeypatch.setattr(msa_merge, "__file__", str(tmp_path / "tools" / "msa_merge.py"))
    call_count = 0

    def fake_run(args: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal call_count
        call_count += 1
        is_holder_preview = call_count == 2
        if failure == "timeout" and not is_holder_preview:
            raise subprocess.TimeoutExpired(args, timeout=120)
        if failure == "nonzero" and not is_holder_preview:
            return _completed(args, "", returncode=7)
        if failure == "invalid-json" and not is_holder_preview:
            return _completed(args, "not json")
        if failure == "missing-field" and not is_holder_preview:
            return _completed(args, json.dumps({"counts": {"DELETE": 1}}))
        if is_holder_preview:
            if failure == "holder-timeout":
                raise subprocess.TimeoutExpired(args, timeout=120)
            if failure == "holder-nonzero":
                return _completed(args, "", returncode=7)
            if failure == "holder-invalid-json":
                return _completed(args, "JSON\nnot json\nTABLE\n")
            if failure == "holder-missing-field":
                return _completed(args, "JSON\n{}\nTABLE\n")
        return _completed(
            args,
            _retention_output() if not is_holder_preview else _holders_output(),
        )

    monkeypatch.setattr(msa_merge.subprocess, "run", fake_run)
    result = msa_merge._post_merge_reclaim_hint(tmp_path)

    assert result is None
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    assert lines[0].startswith("清理提示警告：")  # noqa: RUF001


def test_reclaim_hint_runs_after_lease_and_writer_lock_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    state = {"lease": False, "lock": False}
    plan = object()

    @contextmanager
    def fake_lease(_path: Path, _task_id: str) -> Generator[None]:
        state["lease"] = True
        events.append("lease-enter")
        try:
            yield
        finally:
            state["lease"] = False
            events.append("lease-exit")

    @contextmanager
    def fake_lock(_target: Path) -> Generator[None]:
        state["lock"] = True
        events.append("lock-enter")
        try:
            yield
        finally:
            state["lock"] = False
            events.append("lock-exit")

    class FakeStore:
        def __init__(self, _target: Path) -> None:
            pass

        @contextmanager
        def _open_connection(self, _target: Path, *, write: bool) -> Generator[object]:
            assert write
            yield object()

    class Tty(StringIO):
        def isatty(self) -> bool:
            return True

    def fake_space_requirement(_workload: int) -> int:
        return 0

    def fake_disk_usage(
        _path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
    ) -> Any:
        return SimpleNamespace(free=1)

    def fake_input(_prompt: str = "") -> str:
        return "y"

    def no_recovery_needed(_target: Path, _lease: Path | None = None) -> None:
        return None

    def fake_backup(_target: Path, _backup: Path, **_kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(original_sha256="before", kind="synthetic")

    def fake_sha256(_path: Path) -> str:
        return "after"

    def fake_append_log(_path: Path, _record: dict[str, Any]) -> None:
        return None

    monkeypatch.setattr(msa_merge, "clone_space_requirement", fake_space_requirement)
    monkeypatch.setattr(msa_merge.shutil, "disk_usage", fake_disk_usage)
    monkeypatch.setattr(msa_merge.sys, "stdin", Tty())
    monkeypatch.setattr("builtins.input", fake_input)
    monkeypatch.setattr(msa_merge, "_interrupt_to_exception", nullcontext)
    monkeypatch.setattr(msa_merge, "_lease", fake_lease)
    monkeypatch.setattr(msa_merge, "_acquire_writer_lock", fake_lock)
    monkeypatch.setattr(msa_merge, "_check_recovery_needed", no_recovery_needed)
    monkeypatch.setattr(msa_merge, "_backup", fake_backup)
    monkeypatch.setattr(msa_merge, "SQLiteBackfillStore", FakeStore)
    monkeypatch.setattr(msa_merge, "_sha256", fake_sha256)
    monkeypatch.setattr(msa_merge, "_append_log", fake_append_log)

    def hint(_root: Path) -> None:
        events.append(f"hint:{state['lease']}:{state['lock']}")

    monkeypatch.setattr(msa_merge, "_post_merge_reclaim_hint", hint)
    status = msa_merge._commit_lineage_plan(
        root=tmp_path,
        target=tmp_path / "target.sqlite3",
        clone_target=tmp_path / "clone.sqlite3",
        registry_sha256=None,
        lease=tmp_path / "lease.json",
        backup_directory=tmp_path,
        backup_path=lambda: tmp_path / "backup.sqlite3",
        plan=plan,
        plan_identity=lambda value: (value,),
        replan=lambda: plan,
        record=lambda _connection: plan,
        task_id="synthetic",
        operation="synthetic",
        confirmation="Continue? [y/N] ",
        notification_message="0 策略; 0 格; 請回終端機輸入 y.",
        plan_changed_error="changed",
        details=lambda _recorded: {},
        summary=lambda _recorded: "synthetic write",
    )

    assert status == 0
    assert events[-3:] == ["lock-exit", "lease-exit", "hint:False:False"]


def test_no_write_path_does_not_call_reclaim_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "clone.sqlite3"
    target.touch()

    class ReadConnection:
        def close(self) -> None:
            pass

    def fake_root() -> Path:
        return tmp_path

    def fake_formal_database() -> Path:
        return tmp_path / "formal.db"

    def fake_database_path(path: Path) -> Path:
        return path

    def fake_scratch_boundary(_target: Path, _root: Path) -> bool:
        return True

    def no_recovery_needed(_target: Path, _lease: Path | None = None) -> None:
        return None

    def fake_readonly(_path: Path) -> ReadConnection:
        return ReadConnection()

    def fake_verify_schema(_connection: Any) -> None:
        return None

    def fake_extension_plan(_connection: Any, _evidence_directory: Path) -> ExtensionPlan:
        return ExtensionPlan(candidates=(), skipped=())

    def fake_print_plan(_plan: ExtensionPlan) -> None:
        return None

    def fail_hint(_root: Path) -> None:
        pytest.fail("hint on no-write path")

    monkeypatch.setattr(msa_merge, "canonical_project_root", fake_root)
    monkeypatch.setattr(msa_merge, "_registered_backfill_database", fake_formal_database)
    monkeypatch.setattr(msa_merge, "validate_database_path", fake_database_path)
    monkeypatch.setattr(msa_merge, "is_project_scratch_database_boundary", fake_scratch_boundary)
    monkeypatch.setattr(msa_merge, "_check_recovery_needed", no_recovery_needed)
    monkeypatch.setattr(msa_merge, "_readonly", fake_readonly)
    monkeypatch.setattr(msa_merge, "verify_execution_lineage_schema", fake_verify_schema)
    monkeypatch.setattr(msa_merge, "plan_existing_chain_extensions", fake_extension_plan)
    monkeypatch.setattr(msa_merge, "_print_extension_plan", fake_print_plan)
    monkeypatch.setattr(msa_merge, "_post_merge_reclaim_hint", fail_hint)

    assert msa_merge._extend_existing_chains(execute=True, clone_target=target) == 0


def test_failed_write_path_does_not_call_reclaim_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Tty(StringIO):
        def isatty(self) -> bool:
            return True

    def fake_space_requirement(_workload: int) -> int:
        return 0

    def fake_disk_usage(
        _path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
    ) -> Any:
        return SimpleNamespace(free=1)

    def fake_input(_prompt: str = "") -> str:
        return "y"

    def no_recovery_needed(_target: Path, _lease: Path | None = None) -> None:
        return None

    def fake_lease(_path: Path, _task_id: str) -> Any:
        return nullcontext()

    def fake_lock(_target: Path) -> Any:
        return nullcontext()

    def fail_replan() -> object:
        raise ValueError("write approval no longer matches")

    def fail_hint(_root: Path) -> None:
        pytest.fail("hint on failed write path")

    monkeypatch.setattr(msa_merge, "clone_space_requirement", fake_space_requirement)
    monkeypatch.setattr(msa_merge.shutil, "disk_usage", fake_disk_usage)
    monkeypatch.setattr(msa_merge.sys, "stdin", Tty())
    monkeypatch.setattr("builtins.input", fake_input)
    monkeypatch.setattr(msa_merge, "_interrupt_to_exception", nullcontext)
    monkeypatch.setattr(msa_merge, "_lease", fake_lease)
    monkeypatch.setattr(msa_merge, "_acquire_writer_lock", fake_lock)
    monkeypatch.setattr(msa_merge, "_check_recovery_needed", no_recovery_needed)
    monkeypatch.setattr(msa_merge, "_post_merge_reclaim_hint", fail_hint)

    with pytest.raises(ValueError, match="write approval"):
        msa_merge._commit_lineage_plan(
            root=tmp_path,
            target=tmp_path / "target.sqlite3",
            clone_target=tmp_path / "clone.sqlite3",
            registry_sha256=None,
            lease=tmp_path / "lease.json",
            backup_directory=tmp_path,
            backup_path=lambda: tmp_path / "backup.sqlite3",
            plan=object(),
            plan_identity=lambda value: (value,),
            replan=fail_replan,
            record=lambda _connection: object(),
            task_id="synthetic",
            operation="synthetic",
            confirmation="Continue? [y/N] ",
            notification_message="0 策略; 0 格; 請回終端機輸入 y.",
            plan_changed_error="changed",
            details=lambda _recorded: {},
            summary=lambda _recorded: "synthetic write",
        )
