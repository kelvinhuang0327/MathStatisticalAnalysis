# ruff: noqa: RUF001

from __future__ import annotations

import fcntl
import hashlib
import io
import json
import os
import sqlite3
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from dataclasses import replace as dataclass_replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from tests.msa_tool_version_support import stub_official_tool_version
from tools import msa_backup_retention, msa_delete
from tools.msa_backup_retention import (
    Plan,
    Row,
    Runtime,
    make_lsof_coverage_probe,
)

ROOT = Path(__file__).resolve().parents[2]
GIB = 1024**3


@pytest.fixture(autouse=True)
def allow_synthetic_cli_version_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_official_tool_version(monkeypatch, msa_backup_retention)
    stub_official_tool_version(monkeypatch, msa_delete)


def timed_name(stamp: str, fill: str) -> str:
    return f"replay-backfill.sqlite3.{stamp}.{fill * 32}.sqlite3"


T1 = timed_name("20261212T130851Z", "1")
T2 = timed_name("20261212T144057Z", "2")
T3 = timed_name("20261213T065318Z", "3")
T4 = timed_name("20261213T120000Z", "4")


class TtyInput(io.StringIO):
    def isatty(self) -> bool:
        return True


class HookedTtyInput(TtyInput):
    """A terminal whose answer arrives after something else changed on disk."""

    def __init__(self, text: str, before_answer: Callable[[], None]) -> None:
        super().__init__(text)
        self._before_answer = before_answer

    def readline(self, size: int = -1, /) -> str:
        self._before_answer()
        return super().readline(size)


@dataclass
class Env:
    root: Path
    open_paths: set[str] = field(default_factory=lambda: set[str]())
    freshness_results: list[int] = field(default_factory=lambda: [0])
    free_values: list[int] = field(default_factory=lambda: [3 * GIB, 5 * GIB])
    lock_reason: str | None = None

    def __post_init__(self) -> None:
        self.backups.mkdir(parents=True)

    @property
    def backups(self) -> Path:
        return self.root / "data" / "databases" / "backups"

    @property
    def changelog(self) -> Path:
        return self.root / "data" / "databases" / "MERGE_CHANGELOG.jsonl"

    @property
    def log(self) -> Path:
        return self.root / ".task-data/_scratch/msa_backup_retention_log/backup_retention.jsonl"

    def add_row(self, backup: Path | str, kind: str | None, time_utc: str | None) -> None:
        record: dict[str, object] = {"backup": str(backup), "task_id": "t"}
        if kind is not None:
            record["backup_kind"] = kind
        if time_utc is not None:
            record["time_utc"] = time_utc
        with self.changelog.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record) + "\n")

    def add_backup(
        self, name: str, time_utc: str, kind: str = "apfs_clone", data: bytes = b"db"
    ) -> Path:
        path = self.backups / name
        path.write_bytes(data)
        self.add_row(path, kind, time_utc)
        return path

    def runtime(self) -> Runtime:
        freshness_calls = iter(self.freshness_results)
        last = [self.freshness_results[-1]]

        def freshness(_args: Sequence[str]) -> int:
            result = next(freshness_calls, last[0])
            last[0] = result
            return result

        free_calls = iter(self.free_values)

        def free_bytes(_path: Path) -> int:
            return next(free_calls, 0)

        def open_check(path: Path) -> str | None:
            return "lsof 顯示仍被開啟，不處理" if str(path) in self.open_paths else None

        return Runtime(
            root=self.root,
            private_size=lambda path: 4096 + len(path.name),
            open_check=open_check,
            freshness=freshness,
            free_bytes=free_bytes,
            now=lambda: datetime(2026, 12, 13, 15, 0, tzinfo=UTC),
            lock_check=lambda _root: self.lock_reason,
        )

    def plan(self, keep: int = 1) -> Plan:
        return msa_backup_retention.build_plan(self.runtime(), keep)

    def log_events(self) -> list[str]:
        if not self.log.exists():
            return []
        return [
            str(json.loads(line)["event"])
            for line in self.log.read_text(encoding="utf-8").splitlines()
        ]


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(root=tmp_path / "project")


def by_name(plan: Plan) -> dict[str, Row]:
    return {row.path.name: row for row in plan.rows}


def three_backups(env: Env) -> dict[str, Path]:
    # Written out of order on purpose: "newest" must come from the changelog time.
    return {
        T3: env.add_backup(T3, "2026-12-13T07:04:25+00:00"),
        T1: env.add_backup(T1, "2026-12-12T13:14:39+00:00"),
        T2: env.add_backup(T2, "2026-12-12T14:49:54+00:00"),
    }


def sqlite_header(counter: int, pages: int = 42) -> bytes:
    header = bytearray(100)
    header[:16] = b"SQLite format 3\x00"
    header[24:28] = counter.to_bytes(4, "big")
    header[28:32] = pages.to_bytes(4, "big")
    return bytes(header)


def orphan_setup(env: Env) -> Path:
    env.add_backup(T3, "2026-12-13T07:04:25+00:00", data=sqlite_header(166))
    orphan = env.backups / T1
    orphan.write_bytes(sqlite_header(163, 123))
    return orphan


def identical_sqlite_orphan_setup(env: Env) -> tuple[Path, Path]:
    source = env.root / "source.sqlite3"
    connection = sqlite3.connect(source)
    connection.execute("CREATE TABLE sample (value TEXT NOT NULL)")
    connection.execute("INSERT INTO sample VALUES ('same backup bytes')")
    connection.commit()
    connection.close()
    data = bytearray(source.read_bytes())
    data[24:28] = (166).to_bytes(4, "big")
    kept = env.add_backup(T3, "2026-12-13T07:04:25+00:00", data=bytes(data))
    orphan = env.backups / T1
    orphan.write_bytes(data)
    return orphan, kept


def formal_identical_orphan_setup(env: Env) -> tuple[Path, Path, Path]:
    source = env.root / "formal-source.sqlite3"
    connection = sqlite3.connect(source)
    connection.execute("CREATE TABLE sample (value TEXT NOT NULL)")
    connection.execute("INSERT INTO sample VALUES ('same formal bytes')")
    connection.commit()
    connection.close()
    data = source.read_bytes()
    formal = env.root / "data/databases/replay-backfill.sqlite3"
    formal.parent.mkdir(parents=True, exist_ok=True)
    formal.write_bytes(data)
    stamp = "20261229T112304Z"
    orphan = env.backups / f"replay-backfill.sqlite3.{stamp}.{'a' * 32}.sqlite3"
    orphan.write_bytes(data)
    kept = env.backups / f"replay-backfill.sqlite3.{stamp}.{'b' * 32}.sqlite3"
    kept.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    env.add_row(kept, "apfs_clone", "2026-12-29T11:23:04+00:00")
    with env.changelog.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"after_sha256": digest}) + "\n")
    return orphan, kept, formal


def test_later_interrupted_backup_identical_to_formal_is_deletable(env: Env) -> None:
    orphan, kept, _formal = formal_identical_orphan_setup(env)

    row = by_name(env.plan())[orphan.name]

    assert row.action == "DELETE"
    assert row.retained_path == kept
    assert row.content_sha256 == hashlib.sha256(orphan.read_bytes()).hexdigest()


def test_formal_sha256_is_computed_once_for_multiple_later_orphans(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    orphan, _kept, formal = formal_identical_orphan_setup(env)
    second = env.backups / f"replay-backfill.sqlite3.20261229T112304Z.{'c' * 32}.sqlite3"
    second.write_bytes(orphan.read_bytes())
    real_hash = msa_backup_retention._sha256_file  # pyright: ignore[reportPrivateUsage]
    formal_hashes: list[Path] = []

    def count_formal_hash(path: Path) -> str:
        if path == formal:
            formal_hashes.append(path)
        return real_hash(path)

    monkeypatch.setattr(msa_backup_retention, "_sha256_file", count_formal_hash)
    rows = by_name(env.plan())

    assert rows[orphan.name].action == "DELETE"
    assert rows[second.name].action == "DELETE"
    assert formal_hashes == [formal]


@pytest.mark.parametrize(
    "case", ["different", "hash", "changelog", "retained", "wal", "open", "lock", "batch"]
)
def test_later_interrupted_backup_is_kept_when_any_safety_proof_fails(
    env: Env, case: str
) -> None:
    orphan, kept, _formal = formal_identical_orphan_setup(env)
    expected: str
    if case == "different":
        orphan.write_bytes(orphan.read_bytes() + b"x")
        expected = "大小、檔頭變更計數或頁數不同"
    elif case == "hash":
        changed = bytearray(orphan.read_bytes())
        changed[-1] ^= 1
        orphan.write_bytes(changed)
        expected = "候選 SHA-256 不等於正式庫 SHA-256"
    elif case == "changelog":
        with env.changelog.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"after_sha256": "0" * 64}) + "\n")
        expected = "不等於 MERGE_CHANGELOG 最後一筆"
    elif case == "retained":
        kept.unlink()
        expected = "沒有可比較的 changelog 保留備份"
    elif case == "wal":
        Path(f"{orphan}-wal").write_bytes(b"wal")
        expected = "旁檔 -wal"
    elif case == "open":
        env.open_paths.add(str(orphan))
        expected = "lsof"
    elif case == "lock":
        env.lock_reason = "writer.lock 被持有"
        expected = "writer.lock 被持有"
    else:
        marker = env.backups / ".replay-backfill.sqlite3.pending-batch-check.json"
        marker.write_text(json.dumps({"batch_backup_path": str(kept)}), encoding="utf-8")
        expected = "未完成的匯入批次"

    row = by_name(env.plan())[orphan.name]
    assert row.action == "SKIP"
    assert expected in row.reason


@pytest.mark.parametrize("changed", ["candidate", "formal"])
def test_later_interrupted_backup_is_kept_if_identity_changes_during_hash(
    env: Env, monkeypatch: pytest.MonkeyPatch, changed: str
) -> None:
    orphan, _kept, formal = formal_identical_orphan_setup(env)
    real_hash = msa_backup_retention._sha256_file  # pyright: ignore[reportPrivateUsage]
    changed_once = False

    def mutate(path: Path) -> str:
        nonlocal changed_once
        digest = real_hash(path)
        if path == (orphan if changed == "candidate" else formal) and not changed_once:
            changed_once = True
            path.write_bytes(path.read_bytes() + b"z")
        return digest

    monkeypatch.setattr(msa_backup_retention, "_sha256_file", mutate)
    row = by_name(env.plan())[orphan.name]
    assert row.action == "SKIP"
    assert "身分已改變" in row.reason


def test_equal_counter_and_pages_are_deletable_only_when_full_sha256_matches(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    orphan, kept = identical_sqlite_orphan_setup(env)
    real_hash = msa_backup_retention._sha256_file  # pyright: ignore[reportPrivateUsage]
    hashes: list[Path] = []

    def record_hash(path: Path) -> str:
        hashes.append(path)
        return real_hash(path)

    monkeypatch.setattr(msa_backup_retention, "_sha256_file", record_hash)
    row = by_name(env.plan())[orphan.name]
    digest = real_hash(orphan)

    assert row.action == "DELETE"
    assert row.change_counter == 166
    assert row.page_count is not None
    assert row.reason == f"內容和保留備份完全相同；SHA-256 {digest}"
    assert row.content_sha256 == digest
    assert row.retained_path == kept
    assert row.retained_sha256 == digest
    assert hashes == [orphan, kept]


def test_equal_counter_and_pages_with_one_byte_difference_are_not_deletable(env: Env) -> None:
    orphan, _kept = identical_sqlite_orphan_setup(env)
    data = bytearray(orphan.read_bytes())
    data[-1] ^= 1
    orphan.write_bytes(data)

    row = by_name(env.plan())[orphan.name]

    assert row.action == "SKIP"
    assert "完整 SHA-256 不同" in row.reason
    assert not env.plan().deletions


@pytest.mark.parametrize("case", ["greater_counter", "different_pages", "open"])
def test_equal_header_hashing_is_skipped_when_counter_pages_or_open_check_disallow_it(
    env: Env, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    if case == "open":
        orphan, _kept = identical_sqlite_orphan_setup(env)
    else:
        orphan = orphan_setup(env)
    if case == "greater_counter":
        orphan.write_bytes(sqlite_header(167, 42))
    elif case == "different_pages":
        orphan.write_bytes(sqlite_header(166, 123))
    elif case == "open":
        env.open_paths.add(str(orphan))

    def unexpected_hash(_path: Path) -> str:
        pytest.fail("SHA-256 must not run for a blocked or unequal-header backup")

    monkeypatch.setattr(msa_backup_retention, "_sha256_file", unexpected_hash)
    row = by_name(env.plan())[orphan.name]

    assert row.action == "SKIP"


def test_preview_without_equal_header_orphan_never_hashes_backups(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    three_backups(env)

    def unexpected_hash(_path: Path) -> str:
        pytest.fail("ordinary changelog backups do not need full-file SHA-256")

    monkeypatch.setattr(msa_backup_retention, "_sha256_file", unexpected_hash)
    plan = env.plan()

    assert len(plan.kept) == 1
    assert len(plan.deletions) == 2


def test_equal_duplicate_candidate_replaced_after_confirmation_cancels_batch(env: Env) -> None:
    orphan, _kept = identical_sqlite_orphan_setup(env)

    def replace_candidate() -> None:
        changed = bytearray(orphan.read_bytes())
        changed[-1] ^= 1
        orphan.write_bytes(changed)

    code, output = run_main(env, ["--execute"], HookedTtyInput("y\n", replace_candidate))

    assert code == 1
    assert "候選清單與預覽不同" in output
    assert orphan.exists()


def test_equal_duplicate_candidate_cancels_when_retained_backup_disappears_after_preview(
    env: Env,
) -> None:
    orphan, kept = identical_sqlite_orphan_setup(env)

    code, output = run_main(
        env,
        ["--execute"],
        HookedTtyInput("y\n", lambda: kept.unlink()),
    )

    assert code == 1
    assert "候選清單與預覽不同" in output
    assert orphan.exists()
    assert not kept.exists()


def test_equal_duplicate_execute_leaves_retained_backup_readonly_openable(env: Env) -> None:
    orphan, kept = identical_sqlite_orphan_setup(env)

    code, output = run_main(env, ["--execute"], TtyInput("y\n"))

    connection = sqlite3.connect(f"{kept.as_uri()}?mode=ro", uri=True)
    try:
        connection.execute("PRAGMA schema_version").fetchone()
    finally:
        connection.close()
    assert code == 0
    assert "完成：刪除 1 份" in output
    assert not orphan.exists()
    assert kept.exists()


def test_interrupted_merge_backup_is_separate_deletion_candidate(env: Env) -> None:
    orphan = orphan_setup(env)
    code, text = run_main(env, [])
    row = by_name(env.plan())[orphan.name]
    assert code == 0
    assert row.action == "DELETE"
    assert "中斷的 merge 留下的未登記備份" in row.reason
    assert "檔頭變更計數 163；頁數 123" in text
    assert "[中斷 merge 的未登記備份]" in text


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("name", "檔名不符合"),
        ("later", "時間不早於"),
        ("counter", "變更計數不小於"),
        ("header", "SQLite 檔頭"),
        ("wal", "旁檔 -wal"),
        ("journal", "旁檔 -journal"),
        ("shm", "旁檔 -shm"),
        ("open", "lsof"),
        ("lock", "writer.lock 被持有"),
        ("lease", "lease 存在"),
    ],
)
def test_interrupted_merge_backup_safety_checks(env: Env, case: str, reason: str) -> None:
    orphan = orphan_setup(env)
    if case == "name":
        orphan.rename(env.backups / (T1 + ".extra"))
        orphan = env.backups / (T1 + ".extra")
    elif case == "later":
        orphan.rename(env.backups / T4)
        orphan = env.backups / T4
    elif case == "counter":
        orphan.write_bytes(sqlite_header(167))
    elif case == "header":
        orphan.write_bytes(b"invalid")
    elif case in {"wal", "journal", "shm"}:
        Path(f"{orphan}-{case}").write_bytes(b"sidecar")
    elif case == "open":
        env.open_paths.add(str(orphan))
    elif case == "lock":
        env.lock_reason = "writer.lock 被持有"
    elif case == "lease":
        env.lock_reason = "msa_merge lease 存在"
    row = by_name(env.plan())[orphan.name]
    assert row.action == "SKIP"
    assert reason in row.reason


def test_merge_lock_and_lease_detection_uses_only_temporary_files(env: Env) -> None:
    locks = env.root / "data/databases/locks"
    locks.mkdir()
    lock = locks / "replay-backfill.sqlite3.writer.lock"
    lock.touch()
    check = msa_backup_retention._merge_lock_reason  # pyright: ignore[reportPrivateUsage]
    assert check(env.root) is None
    with lock.open("rb") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert "writer.lock 被持有" in (check(env.root) or "")
    (locks / "replay-backfill.sqlite3.lease.json").touch()
    assert "lease 存在" in (check(env.root) or "")


def test_orphan_rechecked_after_confirmation(env: Env) -> None:
    orphan = orphan_setup(env)
    stdin = HookedTtyInput("y\n", lambda: setattr(env, "lock_reason", "writer.lock 被持有"))
    code, output = run_main(env, ["--execute"], stdin)
    assert code == 1
    assert "候選清單與預覽不同" in output
    assert orphan.exists()


def test_listed_non_clone_and_unlisted_symlink_never_become_orphans(env: Env) -> None:
    orphan = orphan_setup(env)
    env.add_row(orphan, "full_copy", "2026-12-12T13:14:39+00:00")
    link = env.backups / T2
    link.symlink_to(orphan)
    rows = by_name(env.plan())
    assert rows[orphan.name].action == "SKIP"
    assert "full_copy" in rows[orphan.name].reason
    assert rows[link.name].action == "SKIP"
    assert "符號連結" in rows[link.name].reason


def test_orphan_requires_a_valid_retained_header(env: Env) -> None:
    orphan = orphan_setup(env)
    (env.backups / T3).write_bytes(b"invalid")
    row = by_name(env.plan())[orphan.name]
    assert row.action == "SKIP"
    assert "SQLite 檔頭" in row.reason


def test_relative_changelog_reference_is_not_treated_as_unlisted(env: Env) -> None:
    orphan = orphan_setup(env)
    env.add_row(orphan.relative_to(env.root), "full_copy", "2026-12-12T13:14:39+00:00")
    assert not env.plan().deletions


def snapshot(directory: Path) -> dict[str, tuple[int, int]]:
    result: dict[str, tuple[int, int]] = {}
    for path in sorted(directory.rglob("*")):
        info = path.lstat()
        result[str(path)] = (info.st_size, info.st_mtime_ns)
    return result


def run_main(env: Env, argv: Sequence[str], stdin: io.StringIO | None = None) -> tuple[int, str]:
    output = io.StringIO()
    code = msa_backup_retention.main(
        list(argv), runtime=env.runtime(), stdin=stdin or io.StringIO(), stdout=output
    )
    return code, output.getvalue()


def test_keep_one_keeps_only_newest_backup(env: Env) -> None:
    three_backups(env)

    rows = by_name(env.plan(keep=1))

    assert rows[T3].action == "KEEP"
    assert rows[T1].action == "DELETE"
    assert rows[T2].action == "DELETE"
    assert rows[T1].logical_bytes == 2
    assert rows[T1].private_bytes == 4096 + len(T1)
    assert rows[T1].changelog_time_utc == "2026-12-12T13:14:39+00:00"


def test_keep_two_keeps_the_two_newest(env: Env) -> None:
    three_backups(env)

    rows = by_name(env.plan(keep=2))

    assert {name: row.action for name, row in rows.items()} == {
        T3: "KEEP",
        T2: "KEEP",
        T1: "DELETE",
    }


def test_keep_below_one_is_rejected_and_deletes_nothing(env: Env) -> None:
    paths = three_backups(env)

    code, text = run_main(env, ["--keep", "0"])

    assert code == 1
    assert "--keep 必須是 1 以上" in text
    assert all(path.exists() for path in paths.values())


def test_gz_sha256_index_quarantine_and_unlisted_files_are_never_candidates(env: Env) -> None:
    newest = env.add_backup(T3, "2026-12-13T07:04:25+00:00")
    gz = env.backups / "20261119-x-preimport-replay-backfill.sqlite3.gz"
    gz.write_bytes(b"gz")
    # Even a changelog row that claims a gz file is an apfs_clone must not make it deletable.
    env.add_row(gz, "apfs_clone", "2026-01-01T00:00:00+00:00")
    sha = env.backups / "20261119-x-preimport.sqlite3.original.sha256"
    sha.write_text("abc\n", encoding="utf-8")
    index = env.backups / "ARCHIVE_INDEX.json"
    index.write_text("{}", encoding="utf-8")
    quarantine = env.backups / "_quarantine_20261201"
    quarantine.mkdir()
    (quarantine / "x.sqlite3").write_bytes(b"q")
    hashed = env.backups / ("a" * 64 + ".sqlite3")
    hashed.write_bytes(b"hash-named")

    plan = env.plan(keep=1)
    rows = by_name(plan)

    assert plan.deletions == ()
    assert rows[newest.name].action == "KEEP"
    assert ".gz" in rows[gz.name].reason
    assert ".sha256" in rows[sha.name].reason
    assert "ARCHIVE_INDEX" in rows[index.name].reason
    assert "_quarantine_" in rows[quarantine.name].reason
    assert "不在 MERGE_CHANGELOG.jsonl" in rows[hashed.name].reason
    assert all(rows[name].action == "SKIP" for name in rows if name != newest.name)


def test_full_copy_and_open_files_are_never_candidates(env: Env) -> None:
    oldest = env.add_backup(T1, "2026-12-12T13:14:39+00:00")
    opened = env.add_backup(T2, "2026-12-12T14:49:54+00:00")
    middle = env.add_backup(T3, "2026-12-13T07:04:25+00:00")
    full_copy = env.add_backup(T4, "2026-12-13T12:00:00+00:00", kind="full_copy")
    env.open_paths.add(str(opened))

    rows = by_name(env.plan(keep=1))

    assert rows[full_copy.name].action == "SKIP"
    assert "full_copy" in rows[full_copy.name].reason
    assert rows[opened.name].action == "SKIP"
    assert "lsof" in rows[opened.name].reason
    # Only the two quiet clones are ranked: newest of those is kept, the older is deletable.
    assert rows[middle.name].action == "KEEP"
    assert rows[oldest.name].action == "DELETE"


def test_symlink_is_never_a_candidate(env: Env, tmp_path: Path) -> None:
    outside = tmp_path / "outside-secret.sqlite3"
    outside.write_bytes(b"do not delete")
    older = env.add_backup(T1, "2026-12-12T13:14:39+00:00")
    link = env.backups / T3
    link.symlink_to(outside)
    env.add_row(link, "apfs_clone", "2026-12-13T07:04:25+00:00")

    plan = env.plan(keep=1)
    rows = by_name(plan)

    assert rows[link.name].action == "SKIP"
    assert "符號連結" in rows[link.name].reason
    assert rows[older.name].action == "KEEP"
    assert plan.deletions == ()

    code, _text = run_main(env, ["--execute"], TtyInput("y\n"))

    assert code == 0
    assert link.is_symlink()
    assert outside.read_bytes() == b"do not delete"


def test_changelog_rows_outside_backups_missing_files_and_odd_names_are_skipped(
    env: Env, tmp_path: Path
) -> None:
    kept = env.add_backup(T3, "2026-12-13T07:04:25+00:00")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    foreign = elsewhere / T1
    foreign.write_bytes(b"foreign")
    env.add_row(foreign, "apfs_clone", "2026-12-12T13:14:39+00:00")
    nested = env.backups / "sub"
    nested.mkdir()
    nested_file = nested / T2
    nested_file.write_bytes(b"nested")
    env.add_row(nested_file, "apfs_clone", "2026-12-12T14:49:54+00:00")
    missing = env.backups / T4
    env.add_row(missing, "apfs_clone", "2026-12-13T12:00:00+00:00")
    odd = env.backups / "replay-backfill.sqlite3.bak"
    odd.write_bytes(b"odd")
    env.add_row(odd, "apfs_clone", "2026-12-12T10:00:00+00:00")

    rows = {str(row.path): row for row in env.plan(keep=1).rows}

    assert rows[str(foreign)].action == "SKIP"
    assert "不直接位於" in rows[str(foreign)].reason
    assert rows[str(nested_file)].action == "SKIP"
    assert "不直接位於" in rows[str(nested_file)].reason
    assert rows[str(missing)].action == "SKIP"
    assert "已不存在" in rows[str(missing)].reason
    assert rows[str(odd)].action == "SKIP"
    assert "檔名不符合" in rows[str(odd)].reason
    assert rows[str(kept)].action == "KEEP"
    assert foreign.exists()


def test_both_msa_merge_backup_name_formats_are_candidates(env: Env) -> None:
    activation = env.backups / f"replay-backfill.sqlite3.{'a' * 32}.pre-explicit-activation.sqlite3"
    activation.write_bytes(b"old")
    env.add_row(activation, "apfs_clone", "2026-12-12T08:00:00+00:00")
    env.add_backup(T1, "2026-12-12T13:14:39+00:00")

    rows = by_name(env.plan(keep=1))

    assert rows[activation.name].action == "DELETE"
    assert rows[T1].action == "KEEP"


def test_unreadable_changelog_line_stops_everything(env: Env) -> None:
    paths = three_backups(env)
    with env.changelog.open("a", encoding="utf-8") as stream:
        stream.write("{not json\n")

    code, text = run_main(env, ["--execute"], TtyInput("y\n"))

    assert code == 1
    assert "第 4 行不是合法 JSON" in text
    assert all(path.exists() for path in paths.values())


def test_preview_changes_nothing_and_writes_no_log(env: Env) -> None:
    three_backups(env)
    before_backups = snapshot(env.backups)
    before_changelog = env.changelog.read_bytes()

    code, text = run_main(env, [])

    assert code == 0
    assert "只預覽，沒有刪除任何東西" in text
    assert "預估可回收私有大小" in text
    assert "備份私有大小合計接近 0" in text
    assert "tools/msa_clone_group_reclaim.py" in text
    assert snapshot(env.backups) == before_backups
    assert env.changelog.read_bytes() == before_changelog
    assert not env.log.exists()


@pytest.mark.parametrize("answer", ["n\n", "\n", "Y\n", "yes\n", ""])
def test_execute_without_lowercase_y_deletes_nothing(env: Env, answer: str) -> None:
    paths = three_backups(env)

    code, text = run_main(env, ["--execute"], TtyInput(answer))

    assert code == 1
    assert "刪除後無法復原" in text
    assert "沒有刪除任何檔案" in text
    assert all(path.exists() for path in paths.values())
    assert env.log_events() == ["CONFIRMATION_DECLINED"]


def test_execute_cancels_whole_batch_when_the_list_changed_after_preview(env: Env) -> None:
    paths = three_backups(env)

    def a_merge_happens_meanwhile() -> None:
        env.add_backup(T4, "2026-12-13T12:00:00+00:00")

    code, text = run_main(env, ["--execute"], HookedTtyInput("y\n", a_merge_happens_meanwhile))

    assert code == 1
    assert "候選清單與預覽不同" in text
    assert "整批取消" in text
    assert all(path.exists() for path in paths.values())
    assert env.log_events() == ["PLAN_CHANGED"]


def test_execute_cancels_when_a_candidate_is_replaced_after_preview(env: Env) -> None:
    paths = three_backups(env)

    def file_replaced() -> None:
        paths[T1].unlink()
        paths[T1].write_bytes(b"a different, longer file")

    code, text = run_main(env, ["--execute"], HookedTtyInput("y\n", file_replaced))

    assert code == 1
    assert "整批取消" in text
    assert all(path.exists() for path in paths.values())


def test_execute_refuses_when_stdin_is_not_a_terminal(env: Env) -> None:
    paths = three_backups(env)

    code, text = run_main(env, ["--execute"], io.StringIO("y\n"))

    assert code == 1
    assert "stdin 不是互動終端" in text
    assert all(path.exists() for path in paths.values())
    assert env.log_events() == []


def test_execute_stops_when_main_checkout_is_outdated(env: Env) -> None:
    paths = three_backups(env)
    env.freshness_results = [2]

    code, _text = run_main(env, ["--execute"], TtyInput("y\n"))

    assert code == 2
    assert all(path.exists() for path in paths.values())
    assert env.log_events() == []


def test_execute_stops_when_main_becomes_outdated_after_confirmation(env: Env) -> None:
    paths = three_backups(env)
    env.freshness_results = [0, 2]

    code, text = run_main(env, ["--execute"], TtyInput("y\n"))

    assert code == 2
    assert "重新 freshness 檢查未通過" in text
    assert all(path.exists() for path in paths.values())
    assert env.log_events() == ["FRESHNESS_FAILED"]


def test_execute_deletes_only_the_older_clones_and_logs_each_file(env: Env) -> None:
    paths = three_backups(env)
    gz = env.backups / "x-preimport.sqlite3.gz"
    gz.write_bytes(b"gz")
    hashed = env.backups / ("b" * 64 + ".sqlite3")
    hashed.write_bytes(b"hash-named")

    code, text = run_main(env, ["--execute"], TtyInput("y\n"))

    assert code == 0
    assert not paths[T1].exists()
    assert not paths[T2].exists()
    assert paths[T3].exists()
    assert gz.exists()
    assert hashed.exists()
    assert "完成：刪除 2 份" in text
    assert "執行前可用空間 3.00 GiB；執行後 5.00 GiB" in text
    records = [json.loads(line) for line in env.log.read_text(encoding="utf-8").splitlines()]
    assert [record["event"] for record in records] == [
        "EXECUTE_STARTED",
        "FILE_DELETED",
        "FILE_DELETED",
        "EXECUTE_FINISHED",
    ]
    assert {record["path"] for record in records if record["event"] == "FILE_DELETED"} == {
        str(paths[T1]),
        str(paths[T2]),
    }
    finished = records[-1]
    assert finished["free_bytes_before"] == 3 * GIB
    assert finished["free_bytes_after"] == 5 * GIB
    assert finished["failure"] is None


def test_execute_with_nothing_to_delete_does_not_prompt(env: Env) -> None:
    only = env.add_backup(T3, "2026-12-13T07:04:25+00:00")

    code, text = run_main(env, ["--execute"], TtyInput(""))

    assert code == 0
    assert "沒有可刪的備份" in text
    assert only.exists()


def test_execute_aborts_before_deleting_when_the_log_cannot_be_written(env: Env) -> None:
    paths = three_backups(env)
    blocker = env.root / ".task-data"
    blocker.write_text("a file where the log directory must go", encoding="utf-8")

    code, text = run_main(env, ["--execute"], TtyInput("y\n"))

    assert code == 1
    assert msa_backup_retention.TOOL_NAME in text
    assert all(path.exists() for path in paths.values())


def test_missing_backups_directory_is_reported(env: Env) -> None:
    env.backups.rmdir()

    code, text = run_main(env, [])

    assert code == 1
    assert "備份資料夾不存在" in text


@dataclass(frozen=True)
class FakeProcess:
    returncode: int
    stdout: str = ""
    stderr: str = ""


STDOUT_VERSION = FakeProcess(0, stdout="lsof version 4.91\n")
MACOS_LSOF_VERSION = (
    "lsof version information:\n"
    "    revision: 4.91\n"
    "    latest revision: ftp://lsof.itap.purdue.edu/pub/tools/unix/lsof/\n"
    "    latest FAQ: ftp://lsof.itap.purdue.edu/pub/tools/unix/lsof/FAQ\n"
    "    latest man page: ftp://lsof.itap.purdue.edu/pub/tools/unix/lsof/lsof_man\n"
    "    configuration info: libproc-based\n"
    "    Anyone can list all files.\n"
    "    /dev warnings are disabled.\n"
    "    Kernel ID check is disabled.\n"
)


def patch_lsof(
    monkeypatch: pytest.MonkeyPatch,
    *,
    found: bool,
    result: FakeProcess | Exception | Callable[[], FakeProcess],
    version: FakeProcess | Exception = STDOUT_VERSION,
) -> list[Sequence[str]]:
    calls: list[Sequence[str]] = []

    def fake_which(_name: str) -> str | None:
        return "/fake/lsof" if found else None

    monkeypatch.setattr(msa_backup_retention.shutil, "which", fake_which)

    def fake_run(command: Sequence[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        is_version = command[-1:] == ["-v"]
        assert kwargs["timeout"] == (15 if is_version else 60)
        response = version if is_version else result
        if isinstance(response, Exception):
            raise response
        if callable(response):
            response = response()
        return subprocess.CompletedProcess(
            args=list(command),
            returncode=response.returncode,
            stdout=response.stdout,
            stderr=response.stderr,
        )

    monkeypatch.setattr(msa_backup_retention.subprocess, "run", fake_run)
    return calls


def patch_per_user_lsof(
    monkeypatch: pytest.MonkeyPatch,
    output_dir: Path,
    listing: Callable[[Path], FakeProcess | Exception],
    *,
    version: FakeProcess | None = None,
) -> list[Sequence[str]]:
    calls: list[Sequence[str]] = []

    def fake_which(_name: str) -> str:
        return "/fake/lsof"

    monkeypatch.setattr(msa_backup_retention.shutil, "which", fake_which)

    def fake_run(command: Sequence[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        if command[-1:] == ["-v"]:
            response = version or FakeProcess(0, stderr=MACOS_LSOF_VERSION)
            assert kwargs["timeout"] == 15
        elif "-F0pcfn" in command:
            response = FakeProcess(1)
            assert kwargs["timeout"] == 60
        else:
            sentinels = list(output_dir.glob(".msa-backup-retention-sentinel-*"))
            assert len(sentinels) == 1
            response = listing(sentinels[0].resolve())
            assert kwargs["timeout"] == 15
        if isinstance(response, Exception):
            raise response
        return subprocess.CompletedProcess(
            args=list(command),
            returncode=response.returncode,
            stdout=response.stdout,
            stderr=response.stderr,
        )

    monkeypatch.setattr(msa_backup_retention.subprocess, "run", fake_run)
    return calls


def test_macos_lsof_version_and_per_user_sentinel_prove_clear_status(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    target = tmp_path / "backup.sqlite3"
    target.write_bytes(b"synthetic")
    assert len(MACOS_LSOF_VERSION.encode()) == 392
    output_dir = tmp_path / ".task-data/_scratch/msa_backup_retention_log"

    def listing(sentinel: Path) -> FakeProcess:
        return FakeProcess(
            0,
            stdout=f"p{os.getpid()}\nn{sentinel}\np123\nn/private/other.db\n",
        )

    calls = patch_per_user_lsof(
        monkeypatch,
        output_dir,
        listing,
    )
    check = msa_backup_retention._lsof_open_reason  # pyright: ignore[reportPrivateUsage]
    probe = make_lsof_coverage_probe(output_dir)
    reason = check(target, coverage_probe=probe)
    assert calls == [
        ["/fake/lsof", "-v"],
        ["/fake/lsof", "-nP", "-F0pcfn", "--", str(target.resolve())],
        ["/fake/lsof", "-nP", "-w", "-F", "pn", "-u", str(os.getuid())],
    ]
    assert reason is None
    assert list(output_dir.iterdir()) == []


@pytest.mark.parametrize(
    "version",
    [
        FakeProcess(0),
        FakeProcess(1, stderr=MACOS_LSOF_VERSION),
        subprocess.TimeoutExpired("lsof -v", 15),
        FakeProcess(0, stdout="lsof version 4.91\n", stderr=MACOS_LSOF_VERSION),
        FakeProcess(0, stdout="lsof version 4.91\nlsof version 4.91\n"),
        FakeProcess(0, stdout="lsof version 4.91\nwarning\n"),
        FakeProcess(0, stdout="lsof version 4.\n"),
        FakeProcess(0, stdout="lsof version 4." + "9" * 4096 + "\n"),
        FakeProcess(0, stderr=MACOS_LSOF_VERSION + "lsof: WARNING: partial access\n"),
        FakeProcess(0, stderr=MACOS_LSOF_VERSION + "    unknown field\n"),
        FakeProcess(0, stderr=MACOS_LSOF_VERSION.replace("    revision: 4.91\n", "")),
        FakeProcess(0, stderr=MACOS_LSOF_VERSION.replace("4.91", "4.91\n    revision: 4.91")),
        FakeProcess(0, stderr=MACOS_LSOF_VERSION.replace("4.91", "4.91\n    revision: 4.92")),
        FakeProcess(0, stderr=MACOS_LSOF_VERSION[:-1]),
        # Even a prefix ending on a clean line boundary is incomplete.
        *[
            FakeProcess(0, stderr=MACOS_LSOF_VERSION[:i])
            for i in range(1, len(MACOS_LSOF_VERSION))
            if MACOS_LSOF_VERSION[i - 1] == "\n"
        ],
    ],
)
def test_lsof_invalid_version_stops_before_query(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, version: FakeProcess | Exception
) -> None:
    target = tmp_path / "backup.sqlite3"
    target.write_bytes(b"synthetic")
    calls = patch_lsof(monkeypatch, found=True, result=FakeProcess(1), version=version)
    check = msa_backup_retention._lsof_open_reason  # pyright: ignore[reportPrivateUsage]
    assert "版本" in (check(target) or "")
    assert calls == [["/fake/lsof", "-v"]]


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("warning", "stderr"),
        ("rc1_empty", "UNKNOWN"),
        ("rc0_no_probe", "UNKNOWN"),
        ("alias", "仍被開啟"),
        ("replacement", "被替換"),
        ("truncated", "截斷"),
    ],
)
def test_macos_version_does_not_clear_unsafe_backup(
    env: Env, monkeypatch: pytest.MonkeyPatch, case: str, reason: str
) -> None:
    target = env.add_backup(T1, "2026-12-12T13:14:39+00:00")
    newest = env.add_backup(T3, "2026-12-13T07:04:25+00:00")
    alias = env.root / "alias.sqlite3"
    if case == "alias":
        os.link(target, alias)

    def query() -> FakeProcess:
        if case == "replacement":
            target.rename(env.root / "original")
            target.write_bytes(b"replacement")
        if case == "alias":
            return FakeProcess(0, stdout=f"p123\0f3r\0n{alias}\0")
        if case == "warning":
            return FakeProcess(0, stderr="lsof: warning")
        if case == "truncated":
            return FakeProcess(0, stdout="p123\0f3r\0n")
        return FakeProcess(0 if case == "rc0_no_probe" else 1)

    calls = patch_lsof(
        monkeypatch, found=True, result=query, version=FakeProcess(0, stderr=MACOS_LSOF_VERSION)
    )
    check = msa_backup_retention._lsof_open_reason  # pyright: ignore[reportPrivateUsage]
    unlinks: list[Path] = []
    monkeypatch.setattr(msa_backup_retention.os, "unlink", unlinks.append)

    def open_check(path: Path) -> str | None:
        return check(path) if path == target else None

    runtime = dataclass_replace(env.runtime(), open_check=open_check)
    plan = msa_backup_retention.build_plan(runtime, keep=1)
    rows = by_name(plan)
    assert calls[-1] == ["/fake/lsof", "-nP", "-F0pcfn", "--", str(target.resolve())]
    assert rows[T1].action == "SKIP" and reason in rows[T1].reason
    assert rows[T3].action == "KEEP"
    assert not plan.deletions and not unlinks
    assert target.exists() and newest.exists()


def test_lsof_check_treats_open_unknown_and_failed_as_not_deletable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    target = tmp_path / "backup.sqlite3"
    target.write_bytes(b"synthetic")
    check = msa_backup_retention._lsof_open_reason  # pyright: ignore[reportPrivateUsage]

    calls = patch_lsof(monkeypatch, found=True, result=FakeProcess(1))
    assert "UNKNOWN" in (check(target) or "")
    assert calls == [
        ["/fake/lsof", "-v"],
        ["/fake/lsof", "-nP", "-F0pcfn", "--", str(target)],
    ]

    alias = tmp_path / "backup-alias.sqlite3"
    os.link(target, alias)
    open_output = f"p123\0f3r\0n{alias}\0"
    patch_lsof(monkeypatch, found=True, result=FakeProcess(0, stdout=open_output))
    assert "仍被開啟" in (check(target) or "")

    patch_lsof(
        monkeypatch,
        found=True,
        result=FakeProcess(0, stdout=open_output, stderr="lsof: warning"),
    )
    assert "stderr" in (check(target) or "")

    patch_lsof(monkeypatch, found=True, result=FakeProcess(2))
    assert "結束碼 2" in (check(target) or "")

    patch_lsof(monkeypatch, found=False, result=FakeProcess(1))
    assert "找不到 lsof" in (check(target) or "")

    patch_lsof(monkeypatch, found=True, result=subprocess.TimeoutExpired("lsof", 60))
    assert "無法執行" in (check(target) or "")


@pytest.mark.parametrize(
    "response",
    [STDOUT_VERSION, FakeProcess(0, stderr=MACOS_LSOF_VERSION)],
)
def test_lsof_clear_requires_complete_exact_scope_coverage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, response: FakeProcess
) -> None:
    target = tmp_path / "backup.sqlite3"
    target.write_bytes(b"synthetic")
    output_dir = tmp_path / ".task-data/_scratch/msa_backup_retention_log"

    def complete_listing(sentinel: Path) -> FakeProcess:
        return FakeProcess(0, stdout=f"p{os.getpid()}\nn{sentinel}\n")

    calls = patch_per_user_lsof(monkeypatch, output_dir, complete_listing, version=response)
    check = msa_backup_retention._lsof_open_reason  # pyright: ignore[reportPrivateUsage]
    probe = make_lsof_coverage_probe(output_dir)
    assert check(target, coverage_probe=probe) is None
    assert calls[-1] == ["/fake/lsof", "-nP", "-w", "-F", "pn", "-u", str(os.getuid())]

    patch_per_user_lsof(
        monkeypatch,
        output_dir,
        lambda _sentinel: FakeProcess(0, stdout="p123\nn/private/other.db\n"),
        version=response,
    )
    assert "UNKNOWN" in (check(target, coverage_probe=probe) or "")


def test_per_user_sentinel_keeps_latest_and_compares_older_and_orphan_backups(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    older = env.add_backup(T1, "2026-12-12T13:14:39+00:00", data=sqlite_header(160))
    newest = env.add_backup(T3, "2026-12-13T07:04:25+00:00", data=sqlite_header(166))
    orphan = env.backups / T2
    orphan.write_bytes(sqlite_header(163, 123))
    output_dir = env.root / ".task-data/_scratch/msa_backup_retention_log"
    calls = patch_per_user_lsof(
        monkeypatch,
        output_dir,
        lambda sentinel: FakeProcess(0, stdout=f"p{os.getpid()}\nn{sentinel}\n"),
    )
    check = msa_backup_retention._lsof_open_reason  # pyright: ignore[reportPrivateUsage]
    probe = make_lsof_coverage_probe(output_dir)

    def open_check(path: Path) -> str | None:
        return check(path, coverage_probe=probe)

    runtime = dataclass_replace(env.runtime(), open_check=open_check)

    plan = msa_backup_retention.build_plan(runtime, keep=1)
    rows = by_name(plan)

    assert rows[newest.name].action == "KEEP"
    assert rows[older.name].action == "DELETE"
    assert rows[orphan.name].action == "DELETE"
    assert rows[orphan.name].change_counter == 163
    assert rows[orphan.name].page_count == 123
    assert calls.count(["/fake/lsof", "-nP", "-w", "-F", "pn", "-u", str(os.getuid())]) == 3
    assert list(output_dir.iterdir()) == []


def test_per_user_lsof_blocks_target_open_by_same_user_process(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = env.add_backup(T1, "2026-12-12T13:14:39+00:00")
    output_dir = env.root / ".task-data/_scratch/msa_backup_retention_log"

    def listing(sentinel: Path) -> FakeProcess:
        return FakeProcess(
            0,
            stdout=f"p{os.getpid()}\nn{sentinel}\np4242\nn{target.resolve()}\n",
        )

    patch_per_user_lsof(monkeypatch, output_dir, listing)
    check = msa_backup_retention._lsof_open_reason  # pyright: ignore[reportPrivateUsage]
    probe = make_lsof_coverage_probe(output_dir)

    assert "仍被開啟" in (check(target, coverage_probe=probe) or "")
    assert list(output_dir.iterdir()) == []


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("sentinel_missing", "UNKNOWN"),
        ("truncated", "UNKNOWN"),
        ("timeout", "UNKNOWN"),
        ("stderr_warning", "UNKNOWN"),
    ],
)
def test_per_user_lsof_fail_closed_never_calls_delete(
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    reason: str,
) -> None:
    backups = three_backups(env)
    output_dir = env.root / ".task-data/_scratch/msa_backup_retention_log"

    def listing(sentinel: Path) -> FakeProcess | Exception:
        if case == "sentinel_missing":
            return FakeProcess(0, stdout="p4242\nn/private/other.db\n")
        if case == "truncated":
            return FakeProcess(0, stdout=f"p{os.getpid()}\nn{sentinel}")
        if case == "timeout":
            return subprocess.TimeoutExpired("lsof per-user listing", 15)
        return FakeProcess(
            0,
            stdout=f"p{os.getpid()}\nn{sentinel}\n",
            stderr="lsof: WARNING: partial access",
        )

    patch_per_user_lsof(monkeypatch, output_dir, listing)
    check = msa_backup_retention._lsof_open_reason  # pyright: ignore[reportPrivateUsage]
    probe = make_lsof_coverage_probe(output_dir)

    def open_check(path: Path) -> str | None:
        return check(path, coverage_probe=probe)

    runtime = dataclass_replace(env.runtime(), open_check=open_check)
    real_unlink = os.unlink
    deletion_calls: list[Path] = []

    def mock_unlink(path: str | os.PathLike[str], *, dir_fd: int | None = None) -> None:
        candidate = Path(path)
        if candidate.parent == env.backups:
            deletion_calls.append(candidate)
            return
        real_unlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(msa_backup_retention.os, "unlink", mock_unlink)
    output = io.StringIO()
    code = msa_backup_retention.main(
        ["--execute"], runtime=runtime, stdin=TtyInput("y\n"), stdout=output
    )

    assert code == 0
    assert reason in output.getvalue()
    assert deletion_calls == []
    assert all(path.exists() for path in backups.values())


def test_lsof_rejects_truncated_output_version_failure_and_replacement(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    target = tmp_path / "backup.sqlite3"
    target.write_bytes(b"synthetic")
    check = msa_backup_retention._lsof_open_reason  # pyright: ignore[reportPrivateUsage]

    patch_lsof(monkeypatch, found=True, result=FakeProcess(0, stdout="p123\0f3r\0n" + str(target)))
    assert "截斷" in (check(target) or "")

    def failed_version(
        command: Sequence[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=list(command), returncode=1, stdout="", stderr="")

    def fake_which(_name: str) -> str:
        return "/fake/lsof"

    monkeypatch.setattr(msa_backup_retention.shutil, "which", fake_which)
    monkeypatch.setattr(msa_backup_retention.subprocess, "run", failed_version)
    assert "版本" in (check(target) or "")

    calls: list[Sequence[str]] = []

    def replace_during_query(
        command: Sequence[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        if command[-1:] == ["-v"]:
            return subprocess.CompletedProcess(
                args=list(command), returncode=0, stdout="lsof version 4.91\n", stderr=""
            )
        target.rename(target.with_name(target.name + ".replaced"))
        target.write_bytes(b"replacement")
        return subprocess.CompletedProcess(args=list(command), returncode=1, stdout="", stderr="")

    monkeypatch.setattr(msa_backup_retention.subprocess, "run", replace_during_query)
    assert "被替換" in (check(target) or "")


def test_both_backup_sources_skip_unknown_open_status(env: Env) -> None:
    listed = env.add_backup(T2, "2026-12-12T14:49:54+00:00")
    orphan = orphan_setup(env)
    runtime = env.runtime()

    def open_check(path: Path) -> str | None:
        return "占用狀態 UNKNOWN" if path in {listed, orphan} else None

    runtime = dataclass_replace(runtime, open_check=open_check)

    rows = by_name(msa_backup_retention.build_plan(runtime, keep=1))

    assert rows[listed.name].action == "SKIP"
    assert "UNKNOWN" in rows[listed.name].reason
    assert rows[orphan.name].action == "SKIP"
    assert "UNKNOWN" in rows[orphan.name].reason


def test_atomic_exchange_backup_is_kept_when_it_is_the_only_backup(env: Env) -> None:
    backup = env.add_backup(
        T1, "2026-12-12T13:14:39+00:00", kind="atomic_exchange"
    )

    row = by_name(env.plan())[backup.name]

    assert row.action == "KEEP"


def test_atomic_exchange_backup_retention_keeps_newest_and_lists_older(env: Env) -> None:
    older = env.add_backup(
        T1, "2026-12-12T13:14:39+00:00", kind="atomic_exchange", data=b"old"
    )
    newer = env.add_backup(
        T2, "2026-12-13T07:04:25+00:00", kind="atomic_exchange", data=b"new"
    )

    rows = by_name(env.plan())

    assert rows[newer.name].action == "KEEP"
    assert rows[older.name].action == "DELETE"

    output = io.StringIO()
    code = msa_backup_retention.main(
        ["--execute"], runtime=env.runtime(), stdin=TtyInput("y\n"), stdout=output
    )

    assert code == 0
    assert not older.exists()
    assert newer.is_file()


def test_open_atomic_exchange_backup_is_never_deleted(env: Env) -> None:
    backup = env.add_backup(
        T1, "2026-12-12T13:14:39+00:00", kind="atomic_exchange"
    )
    env.open_paths.add(str(backup))

    row = by_name(env.plan())[backup.name]
    output = io.StringIO()
    code = msa_backup_retention.main(
        ["--execute"], runtime=env.runtime(), stdin=TtyInput("y\n"), stdout=output
    )

    assert code == 0
    assert row.action == "SKIP"
    assert "仍被開啟" in row.reason
    assert backup.is_file()


def test_execute_reports_open_pid_and_does_not_unlink_backup(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    older = env.add_backup(T1, "2026-12-12T13:14:39+00:00")
    env.add_backup(T3, "2026-12-13T07:04:25+00:00")
    output_record = f"p123\0\ncworker\0\nf3r\0\nn{older}\0\n"
    patch_lsof(monkeypatch, found=True, result=FakeProcess(0, stdout=output_record))
    runtime = dataclass_replace(
        env.runtime(), open_check=msa_backup_retention._lsof_open_reason  # pyright: ignore[reportPrivateUsage]
    )
    unlinks: list[Path] = []
    monkeypatch.setattr(msa_backup_retention.os, "unlink", unlinks.append)
    output = io.StringIO()

    code = msa_backup_retention.main(
        ["--execute"], runtime=runtime, stdin=TtyInput("y\n"), stdout=output
    )

    assert code == 0
    assert older.exists()
    assert unlinks == []
    assert "PID 123（worker）" in output.getvalue()
    assert "等它結束後重跑" in output.getvalue()


@pytest.mark.parametrize(
    "case",
    [
        "truncated",
        "missing_pid",
        "missing_fd",
        "filename_newline",
        "extra_newline",
        "stderr",
        "unknown_field",
    ],
)
def test_execute_never_unlinks_backup_when_lsof_is_incomplete(
    env: Env, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    older = env.add_backup(T1, "2026-12-12T13:14:39+00:00")
    env.add_backup(T3, "2026-12-13T07:04:25+00:00")
    valid = f"p123\0\ncworker\0\nf3r\0\nn{older}\0\n"
    outputs = {
        "truncated": valid[:-2],
        "missing_pid": f"cworker\0\nf3r\0\nn{older}\0\n",
        "missing_fd": f"p123\0\ncworker\0\nn{older}\0\n",
        "filename_newline": f"p123\0\ncworker\0\nf3r\0\nn{older}\ncontinued\0\n",
        "extra_newline": f"p123\0\ncworker\0\nf3r\0\nn{older}\0\n\n",
        "stderr": valid,
        "unknown_field": f"p123\0\nxunknown\0\nf3r\0\nn{older}\0\n",
    }
    patch_lsof(
        monkeypatch,
        found=True,
        result=FakeProcess(
            0,
            stdout=outputs[case],
            stderr="lsof: warning" if case == "stderr" else "",
        ),
    )
    runtime = dataclass_replace(
        env.runtime(), open_check=msa_backup_retention._lsof_open_reason  # pyright: ignore[reportPrivateUsage]
    )
    unlinks: list[Path] = []
    monkeypatch.setattr(msa_backup_retention.os, "unlink", unlinks.append)

    code = msa_backup_retention.main(
        ["--execute"], runtime=runtime, stdin=TtyInput("y\n"), stdout=io.StringIO()
    )

    assert code == 0
    assert older.exists()
    assert unlinks == []


def test_execute_rechecks_open_state_and_identity_before_unlink(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = three_backups(env)
    runtime = env.runtime()
    open_calls = 0

    def becomes_unknown(_path: Path) -> str | None:
        nonlocal open_calls
        open_calls += 1
        return "占用狀態 UNKNOWN" if open_calls == 7 else None

    runtime = dataclass_replace(runtime, open_check=becomes_unknown)
    unlinks: list[Path] = []

    def record_unlink(path: Path) -> None:
        unlinks.append(path)

    monkeypatch.setattr(msa_backup_retention.os, "unlink", record_unlink)

    output = io.StringIO()
    code = msa_backup_retention.main(
        ["--execute"], runtime=runtime, stdin=TtyInput("y\n"), stdout=output
    )

    assert code == 1
    assert "占用狀態不安全" in output.getvalue()
    assert unlinks == []
    assert all(path.exists() for path in paths.values())


def test_execute_stops_if_candidate_changes_during_last_open_check(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = three_backups(env)
    runtime = env.runtime()
    open_calls = 0

    def replace_before_unlink(path: Path) -> str | None:
        nonlocal open_calls
        open_calls += 1
        if open_calls == 7:
            paths[T1].rename(paths[T1].with_name(paths[T1].name + ".replaced"))
            paths[T1].write_bytes(b"replacement")
        return None

    runtime = dataclass_replace(runtime, open_check=replace_before_unlink)
    unlinks: list[Path] = []

    def record_unlink(path: Path) -> None:
        unlinks.append(path)

    monkeypatch.setattr(msa_backup_retention.os, "unlink", record_unlink)

    output = io.StringIO()
    code = msa_backup_retention.main(
        ["--execute"], runtime=runtime, stdin=TtyInput("y\n"), stdout=output
    )

    assert code == 1
    assert "身分或內容狀態改變" in output.getvalue()
    assert unlinks == []
    assert all(path.exists() for path in paths.values())


def test_merge_prints_retention_hint_after_a_successful_merge() -> None:
    source = (ROOT / "tools" / "msa_merge.py").read_text(encoding="utf-8")
    hint = "舊的寫入前備份可用 tools/msa_backup_retention.py 預覽（只留最新 1 份）"

    assert source.count(hint) == 1
    assert source.index("Merged successfully; backup:") < source.index(hint)
    assert os.path.exists(ROOT / "tools" / "msa_backup_retention.py")


def test_json_preview_exact_bytes_and_tied_changelog_times(env: Env) -> None:
    stamp = "2026-12-13T12:00:00+00:00"
    names = [T1, T2, T3, T4, timed_name("20261213T130000Z", "5")]
    private_sizes = dict(zip(names, [0, 24576, 257698037, 257698038, None], strict=True))
    for name in names:
        env.add_backup(name, stamp, data=b"")
    # The later line for the same path wins the tie and keeps T1.
    env.add_row(env.backups / T1, "apfs_clone", stamp)
    env.add_row(env.backups / "absent", "full_copy", stamp)
    measured: list[str] = []

    def measure(path: Path) -> int:
        measured.append(path.name)
        value = private_sizes[path.name]
        if value is None:
            raise OSError("unavailable")
        return value

    runtime = dataclass_replace(env.runtime(), private_size=measure)
    output = io.StringIO()
    assert msa_backup_retention.main(["--json"], runtime=runtime, stdout=output) == 0
    report = json.loads(output.getvalue())
    rows = {Path(row["path"]).name: row for row in report["rows"]}
    assert sorted(measured) == sorted(names)
    assert report["preview_only"] is True
    assert report["physical_reclaimed_bytes"] is None
    assert report["counts"] == {"KEEP": 1, "SKIP": 1, "DELETE": 4}
    assert report["estimated_delete_private_bytes_known"] == 24576 + 257698037 + 257698038
    assert report["delete_private_bytes_unknown_count"] == 1
    for name, size in private_sizes.items():
        assert rows[name]["logical_bytes"] == 0
        assert rows[name]["private_bytes"] == size
        assert rows[name]["action"] == ("KEEP" if name == T1 else "DELETE")
    assert rows["absent"]["logical_bytes"] is None
    assert rows["absent"]["private_bytes"] is None
    assert not env.log.exists()
    output = io.StringIO()
    assert msa_backup_retention.main([], runtime=runtime, stdout=output) == 0
    assert output.getvalue().count("APFS 私有大小 0.24 GiB") == 2


@pytest.mark.parametrize("key", ["backup", "backup_kind", "time_utc"])
def test_duplicate_field_rejects_preview_without_printing_values(
    env: Env, key: str, capsys: pytest.CaptureFixture[str]
) -> None:
    three_backups(env)
    with env.changelog.open("a", encoding="utf-8") as stream:
        stream.write(f'{{"{key}":"redacted-one","{key}":"redacted-two"}}\n')
    code, text = run_main(env, ["--json"])
    assert code == 1 and text == ""
    diagnostic = capsys.readouterr().err
    assert "第 4 行含重複 JSON 欄位" in diagnostic
    assert "redacted" not in diagnostic
    assert not env.log.exists()


def test_json_rejects_execute_before_runtime(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected(*_args: object, **_kwargs: object) -> None:
        pytest.fail("unexpected execute call")

    monkeypatch.setattr(msa_backup_retention, "_execute", unexpected)
    with pytest.raises(SystemExit) as exc:
        run_main(env, ["--json", "--execute"], TtyInput("y\n"))
    assert exc.value.code == 2
    assert not env.log.exists()


def test_json_reports_freshness_warning_separately(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    def warn(_args: Sequence[str]) -> int:
        print("synthetic freshness warning")
        return 0

    runtime = dataclass_replace(env.runtime(), freshness=warn)
    output = io.StringIO()
    assert msa_backup_retention.main(["--json"], runtime=runtime, stdout=output) == 1
    assert output.getvalue() == ""
    assert "synthetic freshness warning" in capsys.readouterr().err
