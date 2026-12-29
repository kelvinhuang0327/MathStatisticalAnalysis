"""A mistyped --source must be refused before the queue checks the target database."""

# pyright: reportPrivateUsage=false
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest
from tests.unit.test_msa_import_queue import (
    _prepare,
    synthetic_boundaries,  # noqa: F401  # pyright: ignore[reportUnusedImport]
)
from tools import (
    msa_import_queue as queue,
)
from tools import (
    msa_merge as merge,
)

from lottolab.interfaces.cli import replay_backfill


def _hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _world_with_real_path_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, list[Path], list[Path]]:
    """Return the target, valid sources and a log of whole-database checks."""
    target, sources, _ = _prepare(tmp_path, monkeypatch)
    checked: list[Path] = []
    original = merge._prepare_import_target

    def real_rule(source: Path) -> Path:
        return replay_backfill._resolve_stage_source(
            source, test_only_external_database_root=tmp_path
        )

    def record_check(path: Path) -> object:
        checked.append(path)
        return original(path)

    monkeypatch.setattr(merge, "_resolve_stage_source", real_rule)
    monkeypatch.setattr(merge, "_prepare_import_target", record_check)
    monkeypatch.setattr(queue, "_visible_terminal", lambda: True)
    return target, sources, checked


def _argv(action: str, target: Path, sources: list[Path]) -> list[str]:
    argv = [action, "--clone-target", str(target)]
    for source in sources:
        argv.extend(["--source", str(source)])
    return argv


@pytest.mark.parametrize("action", ["plan", "run"])
def test_relative_source_is_refused_before_target_check(
    action: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target, sources, checked = _world_with_real_path_rule(tmp_path, monkeypatch)
    before = _hash(target)
    monkeypatch.chdir(tmp_path)
    relative = Path(os.path.relpath(sources[0], tmp_path))

    assert queue.main(_argv(action, target, [relative, sources[1]])) == 1

    assert checked == []
    assert _hash(target) == before
    error = capsys.readouterr().err
    assert str(relative) in error
    assert f"請改用完整路徑: {sources[0]}" in error
    assert str(sources[1]) not in error
    if action == "run":
        states = list((tmp_path / "queue-state" / "runs").glob("*/state.json"))
        assert len(states) == 1
        state = json.loads(states[0].read_text(encoding="utf-8"))
        assert state["phase"] == "PREFLIGHT_FAILED"
        assert str(sources[0]) in state["reason"]


def test_every_bad_source_is_listed_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target, sources, checked = _world_with_real_path_rule(tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)
    missing = tmp_path / "missing" / "stage.sqlite3"
    (sources[2].parent / "MERGE_PENDING.json").unlink()

    listed = [Path("nowhere/stage.sqlite3"), missing, sources[2], sources[0], sources[0]]
    assert queue.main(_argv("plan", target, listed)) == 1

    assert checked == []
    error = capsys.readouterr().err
    assert "nowhere/stage.sqlite3: 不是完整路徑, 從目前資料夾也找不到這個檔案" in error
    assert f"{missing}: 找不到檔案" in error
    assert f"{sources[2]}: 旁邊沒有 MERGE_PENDING.json" in error
    assert f"{sources[0]}: 重複列出" in error


def test_full_paths_still_reach_the_target_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target, sources, checked = _world_with_real_path_rule(tmp_path, monkeypatch)
    capsys.readouterr()

    assert queue.main(_argv("plan", target, sources)) == 0

    assert checked == [target]
    output = capsys.readouterr().out
    assert output.count("SOURCE_CHECK_OK") == len(sources)
