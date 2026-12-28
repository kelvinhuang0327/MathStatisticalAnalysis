"""A released, unmodified formal clone beside an unrelated pending marker."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tests.msa_tool_version_support import stub_official_tool_version
from tests.unit.test_msa_delete import Context, FakeInput, _context
from tools import msa_delete

_guard = msa_delete.msa_scratch_clone_guard
_EXCEPTION_NOTE = "標記指向另一個檔"


@pytest.fixture(autouse=True)
def isolate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    stub_official_tool_version(monkeypatch, msa_delete)
    _set_lsof(monkeypatch, opened=None)


def _set_lsof(monkeypatch: pytest.MonkeyPatch, *, opened: Path | None) -> None:
    def fake(paths: Sequence[Path], _output_dir: Path) -> dict[Path, tuple[bool, str]]:
        return {path: (path == opened, "4242") for path in paths}

    monkeypatch.setattr(_guard, "lsof_status", fake)


@dataclass
class Fixture:
    context: Context
    folder: Path
    clone: Path
    stage: Path
    marker: Path

    def write_marker(self, stage: Path, *, extra: str = "") -> None:
        self.marker.write_text(
            json.dumps(
                {
                    "db_path": str(stage),
                    "db_sha256": hashlib.sha256(stage.read_bytes()).hexdigest(),
                    "note": extra,
                }
            ),
            encoding="utf-8",
        )

    def holder(self) -> Path:
        return Path(f"{self.clone}.holder.json")

    def edit_holder(self, **changes: object) -> None:
        record = json.loads(self.holder().read_text(encoding="utf-8"))
        record.update(changes)
        self.holder().write_text(json.dumps(record), encoding="utf-8")


def _fixture(tmp_path: Path, *, released: bool = True) -> Fixture:
    context = _context(tmp_path)
    formal = context.repo / "data/databases/replay-backfill.sqlite3"
    formal.parent.mkdir(parents=True)
    with closing(sqlite3.connect(formal)) as connection, connection:
        connection.execute("CREATE TABLE cell (value TEXT)")
    folder = context.repo / ".task-data/_scratch/acceptance-task"
    folder.mkdir(parents=True)
    clone = folder / "replay-backfill-acceptance.sqlite3"
    shutil.copy2(formal, clone)  # like clonefile, keeps the source mtime
    lock = Path(f"{clone}.writer.lock")
    lock.touch()
    record = _guard._holder_record(formal, "finished-task", None)
    record["pid"] = 2_000_000_000
    record["writer_lock_identity"] = {
        "device": lock.stat().st_dev,
        "inode": lock.stat().st_ino,
    }
    if released:
        record["released_at"] = datetime.now(UTC).isoformat()
    Path(f"{clone}.holder.json").write_text(json.dumps(record), encoding="utf-8")
    stage = folder / "full-stage.sqlite3"
    stage.write_bytes(b"cells that are not in the formal database yet")
    fixture = Fixture(context, folder, clone, stage, folder / "MERGE_PENDING.json")
    fixture.write_marker(stage)
    return fixture


@pytest.mark.parametrize("released", [True, False], ids=["released", "orphan"])
def test_released_clone_is_allowed_and_everything_else_stays_blocked(
    tmp_path: Path, released: bool
) -> None:
    fixture = _fixture(tmp_path, released=released)
    manager = fixture.context.manager()

    decision = manager.evaluate(str(fixture.clone))

    assert decision.allowed, decision.reason
    assert _EXCEPTION_NOTE in decision.reason
    other = fixture.folder / "notes.txt"
    other.write_text("x", encoding="utf-8")
    for target in (
        fixture.stage,
        fixture.marker,
        fixture.folder,
        other,
        fixture.holder(),
        Path(f"{fixture.clone}.writer.lock"),
    ):
        blocked = manager.evaluate(str(target))
        assert not blocked.allowed, target
        assert "含待合併暫存庫" in blocked.reason


def _marker_points_at_clone(fixture: Fixture) -> None:
    fixture.write_marker(fixture.clone)


def _marker_corrupt(fixture: Fixture) -> None:
    fixture.marker.write_text("{not json", encoding="utf-8")


def _marker_without_db_path(fixture: Fixture) -> None:
    fixture.marker.write_text(json.dumps({"db_sha256": "0" * 64}), encoding="utf-8")


def _marker_via_symlinked_folder(fixture: Fixture) -> None:
    alias = fixture.folder.parent / "alias"
    alias.symlink_to(fixture.folder, target_is_directory=True)
    fixture.write_marker(alias / fixture.clone.name)


def _marker_points_at_symlink(fixture: Fixture) -> None:
    fixture.stage.unlink()
    fixture.stage.symlink_to(fixture.clone)
    fixture.write_marker(fixture.stage)


def _second_marker_above_points_at_clone(fixture: Fixture) -> None:
    fixture.marker.rename(fixture.folder.parent / "unused")
    (fixture.folder.parent / "MERGE_PENDING.json").write_text(
        json.dumps(
            {
                "db_path": str(fixture.clone),
                "db_sha256": hashlib.sha256(fixture.clone.read_bytes()).hexdigest(),
            }
        ),
        encoding="utf-8",
    )
    fixture.write_marker(fixture.stage)


def _clone_hard_linked(fixture: Fixture) -> None:
    os.link(fixture.clone, fixture.folder / "second-name.sqlite3")


def _clone_replaced_by_symlink(fixture: Fixture) -> None:
    moved = fixture.folder / "moved.sqlite3"
    fixture.clone.rename(moved)
    fixture.clone.symlink_to(moved)


def _clone_one_byte_changed(fixture: Fixture) -> None:
    content = bytearray(fixture.clone.read_bytes())
    content[-1] ^= 1
    fixture.clone.write_bytes(bytes(content))
    later = fixture.clone.stat().st_mtime + 3600
    os.utime(fixture.clone, (later, later))


def _header_differs(fixture: Fixture) -> None:
    fixture.edit_holder(source_change_counter=999)


def _holder_still_active(fixture: Fixture) -> None:
    record = json.loads(fixture.holder().read_text(encoding="utf-8"))
    del record["released_at"]
    record["pid"] = os.getpid()
    fixture.holder().write_text(json.dumps(record), encoding="utf-8")


def _holder_missing(fixture: Fixture) -> None:
    fixture.holder().rename(fixture.folder / "kept.json")


def _source_not_formal(fixture: Fixture) -> None:
    fixture.edit_holder(source_path=str(fixture.context.repo / "other.sqlite3"))


def _sidecar_journal(fixture: Fixture) -> None:
    Path(f"{fixture.clone}-wal").write_bytes(b"")


def _writer_lock_missing(fixture: Fixture) -> None:
    Path(f"{fixture.clone}.writer.lock").unlink()


@pytest.mark.parametrize(
    "spoil",
    [
        _marker_points_at_clone,
        _marker_corrupt,
        _marker_without_db_path,
        _marker_via_symlinked_folder,
        _marker_points_at_symlink,
        _second_marker_above_points_at_clone,
        _clone_hard_linked,
        _clone_replaced_by_symlink,
        _clone_one_byte_changed,
        _header_differs,
        _holder_still_active,
        _holder_missing,
        _source_not_formal,
        _sidecar_journal,
        _writer_lock_missing,
    ],
)
def test_any_doubt_keeps_the_clone_blocked(tmp_path: Path, spoil: object) -> None:
    fixture = _fixture(tmp_path)
    assert callable(spoil)
    spoil(fixture)

    decision = fixture.context.manager().evaluate(str(fixture.clone))

    assert not decision.allowed, decision.reason


def test_open_clone_is_blocked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fixture = _fixture(tmp_path)
    _set_lsof(monkeypatch, opened=fixture.clone)

    decision = fixture.context.manager().evaluate(str(fixture.clone))

    assert not decision.allowed
    assert "is open in process" in decision.reason


def test_files_only_preview_keeps_blocking(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)

    decision = fixture.context.manager().evaluate(str(fixture.clone), files_only_preview=True)

    assert not decision.allowed


def test_batch_execute_moves_only_the_clone(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    targets = tmp_path / "targets.list"
    targets.write_text(f"{fixture.clone}\n{fixture.stage}\n", encoding="utf-8")
    output = io.StringIO()

    status = msa_delete._main(
        ["--execute", "--from-list", str(targets)],
        runtime=fixture.context.runtime(),
        stdin=FakeInput("y\n", interactive=True),
        stdout=output,
    )

    assert status == 0, output.getvalue()
    assert not fixture.clone.exists()
    assert fixture.stage.exists() and fixture.marker.exists()


@pytest.mark.parametrize("change", ["marker", "clone"])
def test_change_after_preview_is_refused_at_confirmation(tmp_path: Path, change: str) -> None:
    fixture = _fixture(tmp_path)
    manager = fixture.context.manager()

    class ChangingInput(FakeInput):
        def readline(self, size: int = -1) -> str:  # type: ignore[override]
            if change == "marker":
                fixture.write_marker(fixture.stage, extra="rewritten")
            else:
                os.chmod(fixture.clone, 0o400)
            return super().readline(size)

    output = io.StringIO()
    status = manager.run(
        str(fixture.clone),
        execute=True,
        stdin=ChangingInput("y\n", interactive=True),
        stdout=output,
    )

    assert status != 0, output.getvalue()
    assert fixture.clone.exists()


def test_change_just_before_the_move_is_refused(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    manager = fixture.context.manager()
    decision = manager.evaluate(str(fixture.clone))
    assert decision.allowed, decision.reason
    fixture.write_marker(fixture.stage, extra="rewritten")

    with pytest.raises(OSError, match="執行前失效"):
        manager.execute_action(decision)

    assert fixture.clone.exists()
