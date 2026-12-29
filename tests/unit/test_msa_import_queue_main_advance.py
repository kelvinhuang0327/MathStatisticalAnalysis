"""Merges to main stop an import only when import or backup code changed."""

# pyright: reportPrivateUsage=false
from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from tests.unit.test_msa_import_queue import (
    _hash,
    _prepare,
    _tty_stdin,
    synthetic_boundaries,  # noqa: F401  # pyright: ignore[reportUnusedImport]
)
from tests.unit.test_msa_main_fresh import advance_origin, git, init_repo
from tools import msa_backup_retention, msa_main_freshness
from tools import msa_import_queue as queue
from tools import msa_merge as merge

QUEUE = "msa_import_queue"
RETENTION = "msa_backup_retention"
UNRELATED = "src/lottolab/strategies/unrelated.py"


@pytest.fixture(autouse=True)
def isolate_git_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)


def _import_repo(tmp_path: Path) -> tuple[Path, Path]:
    primary, origin = init_repo(tmp_path)
    files = {
        "tools/msa_import_queue.py": (
            "from tools import msa_backup_retention, msa_merge\n"
        ),
        "tools/msa_merge.py": "import importlib\nfrom tools import merge_helper\n",
        "tools/merge_helper.py": "VALUE = 1\n",
        "tools/msa_backup_retention.py": "from tools import retention_helper\n",
        "tools/retention_helper.py": "VALUE = 1\n",
        "tools/msa_main_freshness.py": "VALUE = 1\n",
        "config/holdout_boundaries.json": "{}\n",
        "config/strategy_source_parity.json": "{}\n",
        "config/strategy_parameter_sources.json": "{}\n",
        "src/lottolab/strategies/data/__init__.py": "",
        "src/lottolab/strategies/data/biglotto_full_strategy_catalog_v1.json": "{}\n",
    }
    for name, content in files.items():
        path = primary / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    git("add", ".", cwd=primary)
    git(
        "-c", "user.name=t", "-c", "user.email=t@example.invalid",
        "commit", "-m", "add synthetic import tools", cwd=primary,
    )
    git("push", "origin", "HEAD:refs/heads/main", cwd=primary)
    git("fetch", "origin", cwd=primary)
    return primary, origin


def _freshness(tool: str, repo: Path) -> int:
    return msa_main_freshness.check_main_freshness(tool, ["--execute"], repo_path=repo)


@pytest.mark.parametrize(
    ("changed", "queue_code", "retention_code"),
    [
        (UNRELATED, 0, 0),
        ("tools/msa_import_queue.py", 2, 0),
        ("tools/msa_merge.py", 2, 0),
        ("tools/merge_helper.py", 2, 0),
        ("config/holdout_boundaries.json", 2, 0),
        ("tools/msa_backup_retention.py", 2, 2),
        ("tools/retention_helper.py", 2, 2),
        ("tools/msa_main_freshness.py", 2, 2),
    ],
)
def test_outdated_checkout_is_judged_by_each_tools_own_code(
    tmp_path: Path, changed: str, queue_code: int, retention_code: int
) -> None:
    primary, origin = _import_repo(tmp_path)
    advance_origin(tmp_path, origin, changed)

    assert _freshness(QUEUE, primary) == queue_code
    assert _freshness(RETENTION, primary) == retention_code


@pytest.mark.parametrize("problem", ["fetch", "local_edit", "local_commit"])
def test_unprovable_checkout_is_still_refused(tmp_path: Path, problem: str) -> None:
    primary, origin = _import_repo(tmp_path)
    advance_origin(tmp_path, origin, UNRELATED)
    git("fetch", "origin", cwd=primary)
    if problem == "fetch":
        git("remote", "set-url", "origin", str(tmp_path / "missing.git"), cwd=primary)
    else:
        (primary / "tracked.txt").write_text("edited\n", encoding="utf-8")
        if problem == "local_commit":
            git(
                "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                "commit", "-am", "local", cwd=primary,
            )

    assert _freshness(QUEUE, primary) == 2
    assert _freshness(RETENTION, primary) == 2


def test_real_tools_have_a_provable_dependency_list() -> None:
    root = str(Path(__file__).resolve().parents[2])
    queue_files = msa_main_freshness.tool_dependency_paths(root, QUEUE)
    retention_files = msa_main_freshness.tool_dependency_paths(root, RETENTION)
    merge_files = msa_main_freshness.tool_dependency_paths(root, "msa_merge")

    assert queue_files is not None
    assert retention_files is not None
    assert merge_files is not None
    assert "tools/msa_import_queue.py" in queue_files
    assert merge_files <= queue_files
    assert retention_files <= queue_files
    assert "tools/msa_backup_retention.py" in retention_files


@pytest.mark.parametrize("dependency", ["tools/merge_helper.py", "tools/retention_helper.py"])
def test_stale_import_queue_lists_the_changed_dependency(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], dependency: str
) -> None:
    primary, origin = _import_repo(tmp_path)
    advance_origin(tmp_path, origin, dependency)

    assert _freshness(QUEUE, primary) == 2
    captured = capsys.readouterr()
    assert dependency in captured.err


def _formal_queue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    freshness: Callable[[str], int],
    *,
    initial_backups: int = 0,
) -> tuple[Path, list[Path], list[queue.Item]]:
    """A formal-mode queue whose freshness answers come from the test."""
    target, sources, _ = _prepare(tmp_path, monkeypatch)
    formal = tmp_path / "data" / "databases" / "replay-backfill.sqlite3"
    backups = formal.parent / "backups"
    backups.mkdir(parents=True, exist_ok=True)
    formal.write_bytes(target.read_bytes())
    (formal.parent / "MERGE_CHANGELOG.jsonl").touch()
    backups = formal.parent / "backups"
    backups.mkdir(parents=True, exist_ok=True)
    for index in range(initial_backups):
        backup = backups / (
            f"{formal.name}.20261228T00000{index}Z.{index + 1:032x}.sqlite3"
        )
        backup.write_bytes(formal.read_bytes())
        with (formal.parent / "MERGE_CHANGELOG.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(
                json.dumps(
                    {
                        "backup": str(backup),
                        "backup_kind": "apfs_clone",
                        "task_id": f"initial-backup-{index}",
                        "time_utc": f"2026-12-28T00:00:0{index}+00:00",
                    }
                )
                + "\n"
            )
    clone_runtime = queue._retention_runtime(target, target)

    def answer(tool: str, *_args: object, **_kwargs: object) -> int:
        return freshness(tool)

    def runtime(_target: Path, _clone: Path | None) -> msa_backup_retention.Runtime:
        def no_open(_path: Path) -> str | None:
            return None

        def free_bytes(_path: Path) -> int:
            return 100 * 1024**3

        def retention_freshness(_args: Sequence[str]) -> int:
            return freshness(RETENTION)

        return replace(
            clone_runtime,
            root=tmp_path,
            open_check=no_open,
            free_bytes=free_bytes,
            freshness=retention_freshness,
            backups_override=backups,
            changelog_override=formal.parent / "MERGE_CHANGELOG.jsonl",
            log_override=tmp_path / "retention.jsonl",
        )

    monkeypatch.setattr(merge, "_registered_backfill_database", lambda: formal)
    monkeypatch.setattr(merge, "check_main_freshness", answer)
    monkeypatch.setattr(msa_backup_retention, "check_main_freshness", answer)
    monkeypatch.setattr(queue, "_retention_runtime", runtime)
    monkeypatch.setattr(queue, "_visible_terminal", lambda: True)
    items, errors = queue._plan(sources, formal, clone_target=None)
    assert not errors
    return formal, sources, items


def test_import_code_change_before_confirmation_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    answers = {QUEUE: 0}
    formal, sources, items = _formal_queue(
        tmp_path, monkeypatch, lambda tool: answers.get(tool, 0)
    )
    before = _hash(formal)

    def main_moves_while_waiting(_prompt: str, *, notification_message: str) -> str:
        del notification_message
        answers[QUEUE] = 2
        return "y"

    monkeypatch.setattr(queue, "confirm_owner_write", main_moves_while_waiting)
    with _tty_stdin(monkeypatch):
        assert queue._run(items, formal, None) == 2

    assert _hash(formal) == before
    assert all(source.is_file() for source in sources)
    assert not os.path.lexists(merge._batch_integrity_marker(formal))
    snapshot = queue._status_snapshot()
    assert "沒有寫入任何資料" in str(snapshot["reason"])
    assert "沒有寫入任何資料" in capsys.readouterr().err


@pytest.mark.parametrize("initial_backups", [0, 1, 2])
def test_import_code_change_after_first_write_stops_remaining_and_checks_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, initial_backups: int
) -> None:
    answers = {QUEUE: 0}
    formal, sources, items = _formal_queue(
        tmp_path, monkeypatch, lambda tool: answers.get(tool, 0), initial_backups=initial_backups
    )
    real_merge = merge._merge_and_activate_single_version_cohorts

    def main_moves_after_first_write(*args: Any, **kwargs: Any) -> int:
        code = real_merge(*args, **kwargs)
        answers[QUEUE] = 2
        return code

    def approve(_prompt: str, *, notification_message: str) -> str:
        del notification_message
        return "y"

    monkeypatch.setattr(
        merge, "_merge_and_activate_single_version_cohorts", main_moves_after_first_write
    )
    monkeypatch.setattr(queue, "confirm_owner_write", approve)
    with _tty_stdin(monkeypatch):
        assert queue._run(items, formal, None) == 1
    assert not sources[0].exists()
    assert all(source.is_file() for source in sources[1:])
    assert not os.path.lexists(merge._batch_integrity_marker(formal))
    with sqlite3.connect(formal) as connection:
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)


@pytest.mark.parametrize("initial_backups", [0, 1, 2])
def test_unrelated_main_advance_after_first_write_completes_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, initial_backups: int
) -> None:
    answers = {QUEUE: 0}
    formal, sources, items = _formal_queue(
        tmp_path, monkeypatch, lambda tool: answers.get(tool, 0), initial_backups=initial_backups
    )
    real_merge = merge._merge_and_activate_single_version_cohorts

    def unrelated_main_moves(*args: Any, **kwargs: Any) -> int:
        code = real_merge(*args, **kwargs)
        answers["unrelated-main-advance"] = 1
        return code

    monkeypatch.setattr(merge, "_merge_and_activate_single_version_cohorts", unrelated_main_moves)
    def approve(_prompt: str, *, notification_message: str) -> str:
        del notification_message
        return "y"

    monkeypatch.setattr(queue, "confirm_owner_write", approve)
    with _tty_stdin(monkeypatch):
        assert queue._run(items, formal, None) == 0
    assert not any(source.exists() for source in sources)
    assert not os.path.lexists(merge._batch_integrity_marker(formal))


def test_backup_code_change_during_writes_still_stops_the_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    formal, sources, items = _formal_queue(
        tmp_path, monkeypatch, lambda tool: 2 if tool == RETENTION else 0
    )
    # An older backup exists, so the first cleanup has something to delete.
    def approve(_prompt: str, *, notification_message: str) -> str:
        del notification_message
        return "y"

    monkeypatch.setattr(queue, "confirm_owner_write", approve)
    monkeypatch.setattr(queue, "_formal_freshness", lambda: 0, raising=False)
    with _tty_stdin(monkeypatch):
        assert queue._run(items, formal, None) == 1
    assert any(source.is_file() for source in sources)


def test_outdated_queue_code_is_refused_at_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    formal, sources, _ = _formal_queue(
        tmp_path, monkeypatch, lambda tool: 2 if tool == QUEUE else 0
    )
    before = _hash(formal)
    monkeypatch.setattr(merge, "canonical_project_root", lambda: Path(queue.__file__).parents[1])
    argv = ["run"]
    for source in sources:
        argv.extend(["--source", str(source)])

    assert queue.main(argv) == 2
    assert _hash(formal) == before
    assert all(source.is_file() for source in sources)
    assert "official freshness check returned 2" in str(queue._status_snapshot()["reason"])
