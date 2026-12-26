"""Coverage for bounded cleanup of focused-pytest temporary folders."""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load_cleanup_module(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.syspath_prepend(str(ROOT / "tools"))  # pyright: ignore[reportUnknownMemberType]
    spec = importlib.util.spec_from_file_location(
        "msa_pytest_temp_cleanup_test", ROOT / "tools/msa_pytest_temp_cleanup.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _set_usage(
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    *,
    open_paths: tuple[str, ...] = (),
    command_lines: tuple[str, ...] = (),
    error: str | None = None,
) -> None:
    usage_type = module.ProcessUsage

    def probe(_root: Path, _deadline: float | None) -> Any:
        return usage_type(open_paths, command_lines, error)

    monkeypatch.setattr(
        module,
        "_probe_process_usage",
        probe,
    )


def _stale_file(folder: Path, *, now: float, name: str = "failure.txt") -> Path:
    folder.mkdir(parents=True)
    path = folder / name
    path.write_text("retained pytest output\n", encoding="utf-8")
    os.utime(path, (now - 25 * 60 * 60, now - 25 * 60 * 60))
    return path


def test_preview_lists_stale_candidate_without_deleting_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_cleanup_module(monkeypatch)
    _set_usage(monkeypatch, module)
    root = tmp_path / "temp-root"
    root.mkdir()
    folder = root / "msa-pytest.A1b2C3"
    _stale_file(folder, now=time.time())

    inspect = module.inspect_temp_folders
    result = inspect(root, preview=True, budget_seconds=None)

    assert len(result.candidates) == 1
    assert result.candidates[0].will_remove is True
    assert result.candidates[0].size_bytes == len("retained pytest output\n")
    assert result.removed == ()
    assert folder.is_dir()


@pytest.mark.parametrize(
    ("case", "expected_reason"),
    [
        ("bad-name", "名稱不符合"),
        ("symlink", "符號連結"),
        ("recent-file", "最近 24 小時"),
        ("open-file", "lsof 發現"),
        ("command-line", "指令列使用"),
        ("merge-pending", "MERGE_PENDING.json"),
        ("worktree", "工作樹標記"),
        ("lsof-unavailable", "找不到 lsof"),
    ],
)
def test_each_uncertain_or_recent_candidate_is_retained(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    expected_reason: str,
) -> None:
    module = _load_cleanup_module(monkeypatch)
    now = time.time()
    root = tmp_path / "temp-root"
    root.mkdir()
    folder_name = "msa-pytest.A1b2C3"
    if case == "bad-name":
        folder_name = "msa-pytest.not-six"
    folder = root / folder_name

    if case == "symlink":
        target = root / "symlink-target"
        target.mkdir()
        folder.symlink_to(target, target_is_directory=True)
    else:
        file_path = _stale_file(folder, now=now)
        if case == "recent-file":
            os.utime(file_path, (now - 60, now - 60))
        elif case == "merge-pending":
            (folder / "MERGE_PENDING.json").write_text("{}\n", encoding="utf-8")
        elif case == "worktree":
            (folder / ".git").write_text("gitdir: /test/worktree\n", encoding="utf-8")
        elif case == "open-file":
            _set_usage(monkeypatch, module, open_paths=(str(file_path).upper(),))
        elif case == "command-line":
            _set_usage(
                monkeypatch,
                module,
                command_lines=(f"pytest {folder.name.swapcase()}::test",),
            )
        elif case == "lsof-unavailable":
            which = shutil.which

            def fake_which(name: str) -> str | None:
                return None if name == "lsof" else which(name)

            monkeypatch.setattr(
                module.shutil,
                "which",
                fake_which,
            )
    if case not in {"open-file", "command-line", "lsof-unavailable"}:
        _set_usage(monkeypatch, module)

    inspect = module.inspect_temp_folders
    result = inspect(root, preview=False, now=now)

    candidate = next(row for row in result.candidates if row.path == folder)
    assert candidate.will_remove is False
    assert expected_reason in candidate.reason
    assert folder.exists() or folder.is_symlink()
    assert result.removed == ()


def test_only_first_level_candidates_are_considered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_cleanup_module(monkeypatch)
    _set_usage(monkeypatch, module)
    root = tmp_path / "temp-root"
    nested_root = root / "nested"
    nested_root.mkdir(parents=True)
    nested = nested_root / "msa-pytest.A1b2C3"
    _stale_file(nested, now=time.time())

    inspect = module.inspect_temp_folders
    result = inspect(root, preview=False)

    assert result.candidates == ()
    assert nested.is_dir()


def test_folder_owned_by_another_user_is_retained(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_cleanup_module(monkeypatch)
    root = tmp_path / "temp-root"
    root.mkdir()
    folder = root / "msa-pytest.A1b2C3"
    _stale_file(folder, now=time.time())
    actual_uid = os.getuid()

    def another_user_uid() -> int:
        return actual_uid + 1

    monkeypatch.setattr(module.os, "getuid", another_user_uid)
    _set_usage(monkeypatch, module)

    inspect = module.inspect_temp_folders
    result = inspect(root, preview=False)

    assert result.candidates[0].will_remove is False
    assert "擁有者不是目前使用者" in result.candidates[0].reason
    assert folder.is_dir()


def test_old_failed_folder_and_empty_folder_are_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_cleanup_module(monkeypatch)
    _set_usage(monkeypatch, module)
    root = tmp_path / "temp-root"
    root.mkdir()
    old_folder = root / "msa-pytest.Old123"
    empty_folder = root / "msa-pytest.Empty1"
    recent_folder = root / "msa-pytest.New123"
    old_file = _stale_file(old_folder, now=time.time())
    empty_folder.mkdir()
    recent_file = recent_folder / "failure.txt"
    recent_folder.mkdir()
    recent_file.write_text("test failed recently\n", encoding="utf-8")

    inspect = module.inspect_temp_folders
    result = inspect(root, preview=False)

    assert old_file.parent in result.removed
    assert empty_folder in result.removed
    assert not old_folder.exists()
    assert not empty_folder.exists()
    assert recent_folder.is_dir()
    assert recent_file.is_file()


def test_permission_failure_keeps_folder_and_cleanup_returns_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_cleanup_module(monkeypatch)
    root = tmp_path / "temp-root"
    root.mkdir()
    folder = root / "msa-pytest.A1b2C3"
    _stale_file(folder, now=time.time())
    _set_usage(monkeypatch, module)
    monkeypatch.setenv("TMPDIR", str(root))

    def denied_unlink(_path: Path, missing_ok: bool = False) -> None:
        del missing_ok
        raise PermissionError("synthetic permission denial")

    monkeypatch.setattr(module.Path, "unlink", denied_unlink)
    main = module.main
    exit_code = main(["--cleanup", "--tmp-root", str(root)])

    assert exit_code == 0
    assert folder.is_dir()
    assert (folder / "failure.txt").is_file()


def test_three_hundred_fake_folders_are_processed_within_five_seconds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_cleanup_module(monkeypatch)
    _set_usage(monkeypatch, module)
    root = tmp_path / "temp-root"
    root.mkdir()
    alphabet = "0123456789abcdefghijklmnopqrstuvwxyz"
    for index in range(300):
        suffix = "".join(
            alphabet[(index // (len(alphabet) ** power)) % len(alphabet)]
            for power in range(6)
        )
        (root / f"msa-pytest.{suffix}").mkdir()

    started = time.monotonic()
    result = module.cleanup_temp_folders(root, budget_seconds=5.0)
    elapsed = time.monotonic() - started

    assert len(result.removed) == 300
    assert result.timed_out is False
    assert elapsed < 5.0


def test_cleanup_failure_does_not_change_test_exit_code(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.syspath_prepend(str(ROOT / "tools"))  # pyright: ignore[reportUnknownMemberType]
    spec = importlib.util.spec_from_file_location(
        "msa_pytest_temp_cleanup_dispatch_test", ROOT / "tools/run_focused_pytest_dispatch.py"
    )
    assert spec is not None and spec.loader is not None
    dispatch = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = dispatch
    spec.loader.exec_module(dispatch)

    def denied_cleanup(_root: Path, *, budget_seconds: float) -> Any:
        del budget_seconds
        raise PermissionError("synthetic cleanup interruption")

    def skip_heavy_slot(_targets: list[str]) -> bool:
        return False

    def finish_successfully(*_args: object, **_kwargs: object) -> bool:
        return True

    def run_test_successfully(
        command: Sequence[str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[Sequence[str]]:
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(dispatch, "cleanup_temp_folders", denied_cleanup)
    monkeypatch.setattr(dispatch, "_should_use_heavy_slot", skip_heavy_slot)
    monkeypatch.setattr(dispatch, "_finish_basetemp", finish_successfully)
    monkeypatch.setattr(
        dispatch.subprocess,
        "run",
        cast(Any, run_test_successfully),
    )
    monkeypatch.setattr(
        dispatch.sys,
        "argv",
        ["run_focused_pytest_dispatch.py", "/tmp/msa-pytest.A1b2C3", "/tmp", "fake-test.py"],
    )

    assert dispatch.main() == 0
    assert "WARNING: focused-pytest temp cleanup failed" in capsys.readouterr().err


def test_unset_tmpdir_does_not_scan_the_real_default_root(
    tmp_path: Path,
) -> None:
    probe = tmp_path / "test_default_tmpdir_probe.py"
    probe.write_text("def test_probe_passes():\n    assert True\n", encoding="utf-8")
    isolated_root = tmp_path / "isolated-cleanup-root"
    isolated_root.mkdir()
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_mktemp = fake_bin / "mktemp"
    fake_mktemp.write_text(
        "#!/bin/sh\n"
        f'candidate="{isolated_root}/msa-pytest.A1b2C3"\n'
        'mkdir "$candidate" || exit 1\n'
        'printf "%s\\n" "$candidate"\n',
        encoding="utf-8",
    )
    fake_mktemp.chmod(0o755)
    fake_python = tmp_path / "python-wrapper"
    fake_python.write_text(
        "#!/bin/sh\n"
        'if [ "$2" = "tools/run_focused_pytest_dispatch.py" ]; then\n'
        '  candidate=$3\n'
        '  shift 4\n'
        f'  exec "{sys.executable}" -B tools/run_focused_pytest_dispatch.py '
        f'"$candidate" "{isolated_root}" "$@"\n'
        "fi\n"
        f'exec "{sys.executable}" "$@"\n',
        encoding="utf-8",
    )
    fake_python.chmod(0o755)

    environment = {
        **os.environ,
        "MSA_PYTHON_EXECUTABLE": str(fake_python),
        "PYTEST_ADDOPTS": "",
        "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
    }
    environment.pop("TMPDIR", None)
    completed = subprocess.run(
        [str(ROOT / "tools/run_focused_pytest.sh"), str(probe)],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
    basetemp = next(
        Path(line.partition("=")[2])
        for line in completed.stdout.splitlines()
        if line.startswith("MSA_PYTEST_BASETEMP=")
    )
    assert basetemp.parent == isolated_root
    assert not basetemp.exists()
    assert list(isolated_root.iterdir()) == []
