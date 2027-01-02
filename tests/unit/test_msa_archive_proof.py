"""Tests for archive-proof-backed deletion in tools/msa_delete.py."""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from tests.msa_tool_version_support import stub_official_tool_version
from tools import msa_delete

_SKIPPED_CACHE_DIRS = frozenset(
    {
        "node_modules",
        ".venv",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".uv-cache",
    }
)


_FIXED_NOW_NS = 1_800_000_000_000_000_000


def _new_calls() -> list[list[str]]:
    return []


@pytest.fixture(autouse=True)
def isolate_git_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setattr(msa_delete.time, "time_ns", lambda: _FIXED_NOW_NS)
    stub_official_tool_version(monkeypatch, msa_delete)


@dataclass
class FakeExternal:
    gh_rows: list[dict[str, str]] | None = None
    crontab_text: str = ""
    lsof_stdout: str = ""
    lsof_stderr: str = ""
    lsof_returncode: int = 1
    calls: list[list[str]] = field(default_factory=_new_calls)

    def run(self, argv: list[str], *, cwd: Path | None = None, timeout: int = 30):
        self.calls.append(argv)
        if Path(argv[0]).name == "lsof":
            return subprocess.CompletedProcess(
                argv,
                self.lsof_returncode,
                self.lsof_stdout,
                self.lsof_stderr,
            )
        if argv[0] == "gh":
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.gh_rows or []), "")
        if argv[0] == "crontab":
            return subprocess.CompletedProcess(argv, 0, self.crontab_text, "")
        return subprocess.run(
            argv,
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )


@dataclass
class Context:
    workspace: Path
    repo: Path
    home: Path
    trash: Path
    log_root: Path
    protected_file: Path
    external: FakeExternal

    def runtime(self) -> msa_delete.Runtime:
        return msa_delete.Runtime(
            repo=self.repo,
            protected_file=self.protected_file,
            home=self.home,
            trash=self.trash,
            log_root=self.log_root,
            main_checkout=self.repo,
            command_runner=self.external.run,
        )


class InteractiveInput(io.StringIO):
    def __init__(
        self,
        text: str,
        *,
        on_read: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(text)
        self._on_read = on_read

    def isatty(self) -> bool:
        return True

    def readline(self, size: int = -1) -> str:
        if self._on_read is not None:
            callback = self._on_read
            self._on_read = None
            callback()
        return super().readline(size)


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _make_context(tmp_path: Path, *, product_source: str = "# synthetic\n") -> Context:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    repo = workspace / "repo"
    repo.mkdir()
    _git(repo, "init", "--initial-branch=main")
    _git(repo, "config", "user.name", "MSA Archive Proof Test")
    _git(repo, "config", "user.email", "archive-proof@example.invalid")
    (repo / "src/lottolab").mkdir(parents=True)
    (repo / "tools").mkdir()
    (repo / "src/lottolab/product.py").write_text(product_source, encoding="utf-8")
    (repo / "tools/msa_delete.py").write_text("# delete tool\n", encoding="utf-8")
    (repo / "tools/msa_archive_proof.py").write_text("# archive proof\n", encoding="utf-8")
    (repo / "tools/msa_main_freshness.py").write_text("# freshness\n", encoding="utf-8")
    (repo / "tools/msa_scratch_clone_guard.py").write_text("# clone guard\n", encoding="utf-8")
    protected_file = repo / "tools/protected_paths.txt"
    protected_file.write_text("# synthetic protected paths\n", encoding="utf-8")

    remote = tmp_path / "origin.git"
    remote.mkdir()
    _git(remote, "init", "--bare", "--initial-branch=main")
    _git(repo, "add", "-f", ".")
    _git(repo, "commit", "-m", "base")
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "--set-upstream", "origin", "main")

    home = tmp_path / "home"
    home.mkdir()
    return Context(
        workspace=workspace,
        repo=repo,
        home=home,
        trash=tmp_path / "trash",
        log_root=tmp_path / "log",
        protected_file=protected_file,
        external=FakeExternal(),
    )


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _age_tree(root: Path, *, hours_ago: int = 72) -> None:
    target_ns = _FIXED_NOW_NS - hours_ago * 60 * 60 * 1_000_000_000
    for current, directories, filenames in os.walk(root, topdown=False, followlinks=False):
        current_path = Path(current)
        for name in filenames:
            os.utime(current_path / name, ns=(target_ns, target_ns), follow_symlinks=False)
        for name in directories:
            os.utime(current_path / name, ns=(target_ns, target_ns), follow_symlinks=False)
    os.utime(root, ns=(target_ns, target_ns), follow_symlinks=False)


def _scan_pack_entries(workspace: Path, items: list[Path]) -> list[list[object]]:
    rows: dict[str, list[object]] = {}
    for item in items:
        for current, directories, filenames in os.walk(item, followlinks=False):
            current_path = Path(current)
            rel_dir = current_path.relative_to(workspace).as_posix()
            dir_stat = current_path.lstat()
            rows[rel_dir] = ["D", stat.S_IMODE(dir_stat.st_mode), 0, ""]
            for d in list(directories):
                child = current_path / d
                if child.is_symlink():
                    link_stat = child.lstat()
                    rel_link = child.relative_to(workspace).as_posix()
                    rows[rel_link] = ["L", stat.S_IMODE(link_stat.st_mode), 0, os.readlink(child)]
                    directories.remove(d)
                elif d in _SKIPPED_CACHE_DIRS and ".git" not in current_path.parts:
                    directories.remove(d)
            for f in filenames:
                child = current_path / f
                info = child.lstat()
                rel_file = child.relative_to(workspace).as_posix()
                mode = stat.S_IMODE(info.st_mode)
                if stat.S_ISLNK(info.st_mode):
                    rows[rel_file] = ["L", mode, 0, os.readlink(child)]
                else:
                    rows[rel_file] = ["F", mode, info.st_size, _sha256_file(child)]
    return [[k, *v] for k, v in sorted(rows.items())]


def _make_pack_proof(
    proof_dir: Path,
    workspace: Path,
    items: list[Path],
    *,
    archive_name: str | None = None,
    archive_bytes: bytes | None = None,
    entries_override: list[list[object]] | None = None,
    entries_count_override: int | None = None,
    done_sha256_override: str | None = None,
) -> tuple[Path, Path, Path]:
    proof_dir.mkdir(parents=True, exist_ok=True)
    name = archive_name or f"archive-{_sha256_bytes(str(items[0]).encode())[:10]}"
    archive_path = proof_dir / f"{name}.tar.zst"
    payload = archive_bytes if archive_bytes is not None else b"synthetic-verified-archive"
    archive_path.write_bytes(payload)

    entries = (
        entries_override if entries_override is not None else _scan_pack_entries(workspace, items)
    )
    hashes_path = proof_dir / f"{name}.hashes.jsonl"
    hashes_path.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in entries),
        encoding="utf-8",
    )

    rec = {
        "archive": archive_path.name,
        "sha256": done_sha256_override or _sha256_bytes(payload),
        "bytes": len(payload),
        "items": [str(item) for item in items],
        "entries": entries_count_override if entries_count_override is not None else len(entries),
        "at": "2027-01-01 00:00:00",
    }
    done_path = proof_dir / "done.jsonl"
    with done_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return done_path, archive_path, hashes_path


def _make_pending_folder(
    context: Context, name: str = "old_pending", *, hours_ago: int = 72
) -> Path:
    target = context.repo / ".task-data/_scratch" / name
    target.mkdir(parents=True)
    (target / "data.txt").write_text("hello world\n", encoding="utf-8")
    (target / "MERGE_PENDING.json").write_text(
        json.dumps({"db_path": str(target / "missing.sqlite3"), "db_sha256": "0" * 64}),
        encoding="utf-8",
    )
    _age_tree(target, hours_ago=hours_ago)
    return target


def _make_holder_folder(
    context: Context,
    name: str = "old_holder",
    *,
    holder_payload: dict[str, object] | None = None,
    hours_ago: int = 72,
) -> Path:
    target = context.repo / ".task-data/_scratch" / name
    target.mkdir(parents=True)
    (target / "clone.sqlite3").write_bytes(b"SQLite format 3\x00")
    payload = holder_payload or {"holder": "legacy-unknown"}
    (target / "clone.sqlite3.holder.json").write_text(
        json.dumps(payload),
        encoding="utf-8",
    )
    _age_tree(target, hours_ago=hours_ago)
    return target


def _make_unborn_git_folder(
    context: Context, name: str = "old_unborn", *, hours_ago: int = 72
) -> Path:
    target = context.repo / ".task-data/_scratch" / name
    nested = target / "empty_repo"
    nested.mkdir(parents=True)
    _git(nested, "init", "--initial-branch=main")
    (nested / "note.txt").write_text("unborn repo file\n", encoding="utf-8")
    _age_tree(target, hours_ago=hours_ago)
    return target


def _run_cli(
    context: Context,
    args: list[str],
    *,
    stdin: io.StringIO | None = None,
) -> tuple[int, str]:
    stdout = io.StringIO()
    rc = msa_delete._main(  # pyright: ignore[reportPrivateUsage]
        args,
        runtime=context.runtime(),
        stdin=stdin or io.StringIO(""),
        stdout=stdout,
    )
    return rc, stdout.getvalue()


def test_without_archive_proof_still_blocks_pending_holder_and_unborn_git(tmp_path: Path) -> None:
    context = _make_context(tmp_path)
    pending = _make_pending_folder(context)
    holder = _make_holder_folder(context)
    unborn = _make_unborn_git_folder(context)

    rc_p, out_p = _run_cli(context, [str(pending)])
    assert rc_p == 1
    assert "擋下" in out_p
    assert "MERGE_PENDING" in out_p

    rc_h, out_h = _run_cli(context, [str(holder)])
    assert rc_h == 1
    assert "擋下" in out_h
    assert "holder" in out_h.lower()

    rc_u, out_u = _run_cli(context, [str(unborn)])
    assert rc_u == 1
    assert "擋下" in out_u
    assert "commit" in out_u.lower()


def test_valid_proof_allows_merge_pending_holder_and_unborn_git_and_prints_proof(
    tmp_path: Path,
) -> None:
    context = _make_context(tmp_path)
    pending = _make_pending_folder(context)
    holder = _make_holder_folder(context)
    unborn = _make_unborn_git_folder(context)

    proof_dir = tmp_path / "proof"
    _done, archive_path, _hashes = _make_pack_proof(
        proof_dir, context.workspace, [pending, holder, unborn]
    )

    for target in (pending, holder, unborn):
        rc, out = _run_cli(context, ["--archive-proof", str(proof_dir), str(target)])
        assert rc == 0, out
        assert "允許" in out
        assert archive_path.name in out


def test_valid_proof_ignores_skipped_cache_dirs_outside_git(tmp_path: Path) -> None:
    context = _make_context(tmp_path)
    target = _make_pending_folder(context, "with_cache")
    cache_dir = target / "__pycache__"
    cache_dir.mkdir()
    (cache_dir / "foo.pyc").write_bytes(b"pyc")
    _age_tree(target, hours_ago=72)

    proof_dir = tmp_path / "proof"
    _make_pack_proof(proof_dir, context.workspace, [target])

    rc, out = _run_cli(context, ["--archive-proof", str(proof_dir), str(target)])
    assert rc == 0, out
    assert "允許" in out


def test_repeatable_archive_proof_and_composite_directory(tmp_path: Path) -> None:
    context = _make_context(tmp_path)
    parent = context.repo / ".task-data/_scratch/20261111"
    child_a = parent / "task_a"
    child_b = parent / "task_b"
    child_a.mkdir(parents=True)
    child_b.mkdir(parents=True)
    (child_a / "a.txt").write_text("a\n", encoding="utf-8")
    (child_a / "MERGE_PENDING.json").write_text("{}", encoding="utf-8")
    (child_b / "b.txt").write_text("b\n", encoding="utf-8")
    _age_tree(parent, hours_ago=72)

    proof1 = tmp_path / "proof1"
    proof2 = tmp_path / "proof2"
    _make_pack_proof(proof1, context.workspace, [child_a])
    _make_pack_proof(proof2, context.workspace, [child_b])

    rc, out = _run_cli(
        context,
        ["--archive-proof", str(proof1), "--archive-proof", str(proof2), str(parent)],
    )
    assert rc == 0, out
    assert "允許" in out

    # Adding an unarchived top-level file must block composite approval.
    (parent / "extra.txt").write_text("extra\n", encoding="utf-8")
    _age_tree(parent, hours_ago=72)
    rc2, out2 = _run_cli(
        context,
        ["--archive-proof", str(proof1), "--archive-proof", str(proof2), str(parent)],
    )
    assert rc2 == 1
    assert "擋下" in out2


def test_missing_file_blocks(tmp_path: Path) -> None:
    context = _make_context(tmp_path)
    target = _make_pending_folder(context)
    proof_dir = tmp_path / "proof"
    _make_pack_proof(proof_dir, context.workspace, [target])
    (target / "data.txt").unlink()

    rc, out = _run_cli(context, ["--archive-proof", str(proof_dir), str(target)])
    assert rc == 1
    assert "擋下" in out


def test_extra_file_blocks(tmp_path: Path) -> None:
    context = _make_context(tmp_path)
    target = _make_pending_folder(context)
    proof_dir = tmp_path / "proof"
    _make_pack_proof(proof_dir, context.workspace, [target])
    (target / "surprise.txt").write_text("x\n", encoding="utf-8")
    _age_tree(target, hours_ago=72)

    rc, out = _run_cli(context, ["--archive-proof", str(proof_dir), str(target)])
    assert rc == 1
    assert "擋下" in out


def test_single_bit_change_blocks(tmp_path: Path) -> None:
    context = _make_context(tmp_path)
    target = _make_pending_folder(context)
    proof_dir = tmp_path / "proof"
    _make_pack_proof(proof_dir, context.workspace, [target])
    data_file = target / "data.txt"
    raw = bytearray(data_file.read_bytes())
    raw[0] ^= 1
    data_file.write_bytes(bytes(raw))
    _age_tree(target, hours_ago=72)

    rc, out = _run_cli(context, ["--archive-proof", str(proof_dir), str(target)])
    assert rc == 1
    assert "擋下" in out


def test_permission_mode_change_blocks(tmp_path: Path) -> None:
    context = _make_context(tmp_path)
    target = _make_pending_folder(context)
    proof_dir = tmp_path / "proof"
    _make_pack_proof(proof_dir, context.workspace, [target])
    os.chmod(target / "data.txt", 0o755)
    _age_tree(target, hours_ago=72)

    rc, out = _run_cli(context, ["--archive-proof", str(proof_dir), str(target)])
    assert rc == 1
    assert "擋下" in out


def test_symlink_target_change_blocks(tmp_path: Path) -> None:
    context = _make_context(tmp_path)
    target = _make_pending_folder(context)
    link = target / "link"
    link.symlink_to("data.txt")
    _age_tree(target, hours_ago=72)

    proof_dir = tmp_path / "proof"
    _make_pack_proof(proof_dir, context.workspace, [target])
    link.unlink()
    link.symlink_to("other.txt")
    _age_tree(target, hours_ago=72)

    rc, out = _run_cli(context, ["--archive-proof", str(proof_dir), str(target)])
    assert rc == 1
    assert "擋下" in out


def test_corrupted_or_missing_archive_blocks(tmp_path: Path) -> None:
    context = _make_context(tmp_path)
    target = _make_pending_folder(context)
    proof_dir = tmp_path / "proof"
    _done, archive_path, _hashes = _make_pack_proof(proof_dir, context.workspace, [target])
    archive_path.write_bytes(b"corrupted-bytes-different!!")

    rc, out = _run_cli(context, ["--archive-proof", str(proof_dir), str(target)])
    assert rc == 1
    assert "擋下" in out

    archive_path.unlink()
    rc2, out2 = _run_cli(context, ["--archive-proof", str(proof_dir), str(target)])
    assert rc2 == 1
    assert "擋下" in out2


def test_archive_inside_target_blocks(tmp_path: Path) -> None:
    context = _make_context(tmp_path)
    target = _make_pending_folder(context)
    proof_dir = target / "nested_proof"
    _make_pack_proof(proof_dir, context.workspace, [target])

    rc, out = _run_cli(context, ["--archive-proof", str(proof_dir), str(target)])
    assert rc == 1
    assert "擋下" in out


def test_malformed_hashes_or_done_jsonl_blocks(tmp_path: Path) -> None:
    context = _make_context(tmp_path)
    target = _make_pending_folder(context)
    proof_dir = tmp_path / "proof"
    _make_pack_proof(proof_dir, context.workspace, [target], entries_count_override=999)

    rc, out = _run_cli(context, ["--archive-proof", str(proof_dir), str(target)])
    assert rc == 1
    assert "擋下" in out

    bad_proof = tmp_path / "bad_proof"
    bad_proof.mkdir()
    (bad_proof / "done.jsonl").write_text("{not json\n", encoding="utf-8")
    rc2, out2 = _run_cli(context, ["--archive-proof", str(bad_proof), str(target)])
    assert rc2 == 1
    assert "擋下" in out2


def test_protected_paths_still_blocked_with_valid_proof(tmp_path: Path) -> None:
    context = _make_context(tmp_path)
    protected = _make_pending_folder(context, "protected_target")
    context.protected_file.write_text(f"{protected}\n", encoding="utf-8")
    proof_dir = tmp_path / "proof"
    _make_pack_proof(proof_dir, context.workspace, [protected])

    rc, out = _run_cli(context, ["--archive-proof", str(proof_dir), str(protected)])
    assert rc == 1
    assert "擋下" in out


def test_bl77_cloud_v2_still_blocked_with_valid_proof(tmp_path: Path) -> None:
    context = _make_context(tmp_path)
    bl77 = _make_pending_folder(context, "bl77-cloud-v2")
    proof_dir = tmp_path / "proof"
    _make_pack_proof(proof_dir, context.workspace, [bl77])

    rc, out = _run_cli(context, ["--archive-proof", str(proof_dir), str(bl77)])
    assert rc == 1
    assert "擋下" in out
    assert "bl77-cloud-v2" in out


def test_active_holder_and_open_lsof_still_blocked_with_valid_proof(tmp_path: Path) -> None:
    context = _make_context(tmp_path)
    active_holder = _make_holder_folder(
        context,
        "active_holder",
        holder_payload={
            "holder": "active-task",
            "created_at": "2027-01-01T00:00:00+00:00",
            "source_path": str(context.repo / "source.sqlite3"),
            "pid": os.getpid(),
            "source_change_counter": 1,
            "source_page_count": 1,
            "source_size_bytes": 1,
        },
    )
    proof_dir = tmp_path / "proof"
    _make_pack_proof(proof_dir, context.workspace, [active_holder])

    rc_h, out_h = _run_cli(context, ["--archive-proof", str(proof_dir), str(active_holder)])
    assert rc_h == 1
    assert "擋下" in out_h
    assert "使用中" in out_h

    pending = _make_pending_folder(context, "open_pending")
    proof_dir2 = tmp_path / "proof2"
    _make_pack_proof(proof_dir2, context.workspace, [pending])
    context.external.lsof_returncode = 0
    context.external.lsof_stdout = f"p1234\nn{pending / 'data.txt'}\n"

    rc_o, out_o = _run_cli(context, ["--archive-proof", str(proof_dir2), str(pending)])
    assert rc_o == 1
    assert "擋下" in out_o
    assert "lsof" in out_o or "使用中" in out_o


def test_recent_48h_file_mtime_and_conversation_cwd_still_blocked(tmp_path: Path) -> None:
    context = _make_context(tmp_path)
    # 36 hours ago: older than 24h, newer than 48h -> MUST be blocked for archive proof!
    unborn = _make_unborn_git_folder(context, "recent_36h_unborn", hours_ago=36)
    proof_dir = tmp_path / "proof"
    _make_pack_proof(proof_dir, context.workspace, [unborn])

    rc, out = _run_cli(context, ["--archive-proof", str(proof_dir), str(unborn)])
    assert rc == 1
    assert "擋下" in out

    # 48h recent conversation cwd pointing to an otherwise valid archived folder.
    conv_target = _make_pending_folder(context, "conv_recent", hours_ago=72)
    sessions = context.home / ".codex/sessions"
    sessions.mkdir(parents=True)
    rollout_file = sessions / "rollout-recent.jsonl"
    rollout_file.write_text(
        json.dumps({"payload": {"cwd": str(conv_target)}}) + "\n",
        encoding="utf-8",
    )
    recent_ns = _FIXED_NOW_NS - 3600 * 1_000_000_000
    os.utime(rollout_file, ns=(recent_ns, recent_ns))
    proof_dir2 = tmp_path / "proof2"
    _make_pack_proof(proof_dir2, context.workspace, [conv_target])

    rc2, out2 = _run_cli(context, ["--archive-proof", str(proof_dir2), str(conv_target)])
    assert rc2 == 1
    assert "擋下" in out2
    assert "48" in out2


def test_change_after_y_blocks_single_and_batch_execute(tmp_path: Path) -> None:
    context = _make_context(tmp_path)
    target = _make_pending_folder(context, "mutated_after_y")
    proof_dir = tmp_path / "proof"
    _make_pack_proof(proof_dir, context.workspace, [target])

    def mutate_target() -> None:
        (target / "data.txt").write_text("changed after y!\n", encoding="utf-8")

    rc, out = _run_cli(
        context,
        ["--execute", "--archive-proof", str(proof_dir), str(target)],
        stdin=InteractiveInput("y\n", on_read=mutate_target),
    )
    assert rc == 1, out
    assert target.exists()
    assert "擋下" in out

    target2 = _make_pending_folder(context, "mutated_after_y_batch")
    proof_dir2 = tmp_path / "proof2"
    _make_pack_proof(proof_dir2, context.workspace, [target2])
    list_file = tmp_path / "targets.list"
    list_file.write_text(f"{target2}\n", encoding="utf-8")

    def mutate_target2() -> None:
        (target2 / "data.txt").write_text("batch changed after y!\n", encoding="utf-8")

    rc2, out2 = _run_cli(
        context,
        ["--execute", "--archive-proof", str(proof_dir2), "--from-list", str(list_file)],
        stdin=InteractiveInput("y\n", on_read=mutate_target2),
    )
    assert rc2 in {0, 1}
    assert target2.exists()
    assert "擋下" in out2
