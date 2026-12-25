from __future__ import annotations

import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from tools import msa_merge, msa_stage_rank_preview

from lottolab.interfaces.cli import replay_backfill


def _dispatch_spy(calls: list[tuple[str, list[str]]]) -> Callable[[str, list[str]], int]:
    def dispatch(label: str, command: list[str]) -> int:
        calls.append((label, command))
        return 73

    return dispatch


def _freshness_spy(
    calls: list[tuple[str, list[str] | None]],
) -> Callable[[str, list[str] | None], int]:
    def check(tool: str, argv: list[str] | None) -> int:
        calls.append((tool, argv))
        return 73

    return check


@pytest.mark.parametrize(
    ("module", "arguments", "expected_label"),
    [
        (
            msa_merge,
            ["tools/msa_merge.py", "--check", "--source", "missing-stage.sqlite3"],
            "msa-merge-check",
        ),
        (
            msa_stage_rank_preview,
            ["tools/msa_stage_rank_preview.py", "stage.sqlite3", "--json"],
            "stage-rank-preview",
        ),
        (
            replay_backfill,
            [
                "replay_backfill.py",
                "--lottery-type",
                "BIG_LOTTO",
                "--all-strategies",
                "--all-draws",
            ],
            "replay-backfill",
        ),
    ],
)
def test_each_heavy_entry_dispatches_through_shared_slot(
    module: Any,
    arguments: list[str],
    expected_label: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(module, "maybe_exec_under_slot", _dispatch_spy(calls))
    monkeypatch.setattr(sys, "argv", arguments)

    assert module.main() == 73
    assert len(calls) == 1
    label, command = calls[0]
    assert label == expected_label
    assert command


def test_owner_import_path_reaches_freshness_check_without_queueing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import subprocess

    from tools import msa_heavy_slot

    calls: list[tuple[str, list[str]]] = []
    freshness_calls: list[tuple[str, list[str] | None]] = []
    lock_directory = tmp_path / "locks"
    environment = os.environ.copy()
    environment.update(
        {
            "MSA_HEAVY_SLOT_DIR": str(lock_directory),
            "MSA_HEAVY_SLOT_COUNT": "1",
            "MSA_HEAVY_SLOT_TESTING": "1",
            "MSA_HEAVY_SLOT_TEST_POWER_STATE": "ac",
            "MSA_HEAVY_SLOT_GUARD_ROOT": str(tmp_path / "guard"),
        }
    )
    for key in ("CI", "PYTEST_CURRENT_TEST", "MSA_HEAVY_SLOT_HELD", "MSA_HEAVY_SLOT_ATTEMPTED"):
        environment.pop(key, None)
    slot_tool = Path(msa_heavy_slot.__file__).resolve()
    holder = subprocess.Popen(
        [
            sys.executable,
            "-B",
            str(slot_tool),
            "run",
            "--label",
            "synthetic-owner",
            "--wait-forever",
            "--",
            sys.executable,
            "-B",
            "-c",
            "import sys; print('SLOT_OWNER_READY', flush=True); sys.stdin.readline()",
        ],
        env=environment,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    class InteractiveInput:
        @staticmethod
        def isatty() -> bool:
            return True

    monkeypatch.setattr(msa_merge, "maybe_exec_under_slot", _dispatch_spy(calls))
    monkeypatch.setattr(
        msa_merge,
        "check_main_freshness",
        _freshness_spy(freshness_calls),
    )
    monkeypatch.setattr(msa_merge.sys, "argv", ["tools/msa_merge.py", "--source", "stage.sqlite3"])
    monkeypatch.setattr(msa_merge.sys, "stdin", InteractiveInput())
    assert holder.stdout is not None
    assert holder.stdout.readline().rstrip() == "SLOT_OWNER_READY"
    assert "MSA_HEAVY_SLOT_ACTIVE=1" in msa_heavy_slot.status_lines(
        directory=lock_directory, capacity=1
    )
    started = time.monotonic()

    try:
        assert msa_merge.main() == 73
        assert time.monotonic() - started < 5
        assert calls == []
        assert freshness_calls == [("msa_merge", None)]
    finally:
        assert holder.stdin is not None
        holder.stdin.write("continue\n")
        holder.stdin.flush()
        assert holder.wait(timeout=5) == 0


def test_owner_activation_path_does_not_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, list[str]]] = []
    freshness_calls: list[tuple[str, list[str] | None]] = []

    class InteractiveInput:
        @staticmethod
        def isatty() -> bool:
            return True

    monkeypatch.setattr(msa_merge, "maybe_exec_under_slot", _dispatch_spy(calls))
    monkeypatch.setattr(
        msa_merge,
        "check_main_freshness",
        _freshness_spy(freshness_calls),
    )
    monkeypatch.setattr(
        msa_merge.sys,
        "argv",
        ["tools/msa_merge.py", "--activate-single-version-cohorts", "--execute"],
    )
    monkeypatch.setattr(msa_merge.sys, "stdin", InteractiveInput())

    assert msa_merge.main() == 73
    assert calls == []
    assert freshness_calls == [("msa_merge", None)]


def test_continued_labels_are_rejected_and_corrupt_guard_data_fails_open(
    tmp_path: Path,
) -> None:
    from tools import msa_heavy_slot

    root = tmp_path / "guard"
    source = root / "run-guard-20261223" / "tka1-takeover-real-acceptance" / "owner.json"
    continuation = root / "run-guard-20261224" / "tka2-lineage-takeover-finish" / "owner.json"
    source.parent.mkdir(parents=True)
    continuation.parent.mkdir(parents=True)
    source.write_text('{"code":"tka1-takeover-real-acceptance"}', encoding="utf-8")
    continuation.write_text(
        '{"code":"tka2-lineage-takeover-finish",'
        '"continued_from":"tka1-takeover-real-acceptance",'
        '"created_at":"2026-12-24T08:00:00+08:00"}',
        encoding="utf-8",
    )
    output: list[str] = []

    assert (
        msa_heavy_slot.continued_by(
            "TKA1", scratch_root=root, emit=output.append
        )
        == "tka2-lineage-takeover-finish"
    )
    assert (
        msa_heavy_slot.continued_by("unowned-label", scratch_root=root, emit=output.append)
        is None
    )
    assert output == []

    continuation.write_text("{damaged", encoding="utf-8")
    assert msa_heavy_slot.continued_by(
        "TKA1", scratch_root=root, emit=output.append
    ) is None
    assert len(output) == 1
    assert "unreadable" in output[0]
    assert "allowing label=TKA1" in output[0]


def test_old_task_label_is_rejected_before_command_start(tmp_path: Path) -> None:
    import json
    import os
    import subprocess

    from tools import msa_heavy_slot

    root = tmp_path / "guard"
    parent = root / "run-guard-20261223" / "tka1-takeover-real-acceptance"
    child = root / "run-guard-20261224" / "tka2-lineage-takeover-finish"
    parent.mkdir(parents=True)
    child.mkdir(parents=True)
    (parent / "owner.json").write_text(
        json.dumps({"code": "tka1-takeover-real-acceptance"}), encoding="utf-8"
    )
    (child / "owner.json").write_text(
        json.dumps(
            {
                "code": "tka2-lineage-takeover-finish",
                "continued_from": "tka1-takeover-real-acceptance",
                "created_at": "2026-12-24T08:00:00+08:00",
            }
        ),
        encoding="utf-8",
    )
    environment = os.environ.copy()
    environment.update(
        {
            "MSA_HEAVY_SLOT_GUARD_ROOT": str(root),
            "MSA_HEAVY_SLOT_DIR": str(tmp_path / "locks"),
            "MSA_HEAVY_SLOT_TESTING": "1",
            "MSA_HEAVY_SLOT_TEST_POWER_STATE": "ac",
        }
    )
    environment.pop("CI", None)
    environment.pop("MSA_HEAVY_SLOT_HELD", None)
    environment.pop("MSA_HEAVY_SLOT_ATTEMPTED", None)
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            str(Path(msa_heavy_slot.__file__).resolve()),
            "run",
            "--label",
            "TKA1",
            "--wait-forever",
            "--",
            sys.executable,
            "-B",
            "-c",
            "raise SystemExit('old task ran')",
        ],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 75
    assert "continued_by=tka2-lineage-takeover-finish" in result.stderr
    assert "old task ran" not in result.stderr


def test_unavailable_guard_root_fails_open_with_warning(tmp_path: Path) -> None:
    from tools import msa_heavy_slot

    output: list[str] = []
    assert (
        msa_heavy_slot.continued_by(
            "known-label", scratch_root=tmp_path / "missing-guard-root", emit=output.append
        )
        is None
    )
    assert len(output) == 1
    assert "task guard data unavailable" in output[0]
    assert "allowing label=known-label" in output[0]
