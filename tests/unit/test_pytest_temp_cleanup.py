"""Coverage for bounded cleanup of focused-pytest temporary folders."""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
FIXED_NOW = 1_700_000_000.0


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
    _stale_file(folder, now=FIXED_NOW)

    inspect = module.inspect_temp_folders
    result = inspect(root, preview=True, now=FIXED_NOW, budget_seconds=None)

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
    now = FIXED_NOW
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
    _stale_file(nested, now=FIXED_NOW)

    inspect = module.inspect_temp_folders
    result = inspect(root, preview=False, now=FIXED_NOW)

    assert result.candidates == ()
    assert nested.is_dir()


def test_folder_owned_by_another_user_is_retained(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_cleanup_module(monkeypatch)
    root = tmp_path / "temp-root"
    root.mkdir()
    folder = root / "msa-pytest.A1b2C3"
    _stale_file(folder, now=FIXED_NOW)
    actual_uid = os.getuid()

    def another_user_uid() -> int:
        return actual_uid + 1

    monkeypatch.setattr(module.os, "getuid", another_user_uid)
    _set_usage(monkeypatch, module)

    inspect = module.inspect_temp_folders
    result = inspect(root, preview=False, now=FIXED_NOW)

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
    old_file = _stale_file(old_folder, now=FIXED_NOW)
    empty_folder.mkdir()
    recent_file = recent_folder / "failure.txt"
    recent_folder.mkdir()
    recent_file.write_text("test failed recently\n", encoding="utf-8")

    inspect = module.inspect_temp_folders
    result = inspect(root, preview=False, now=FIXED_NOW)

    assert old_file.parent in result.removed
    assert empty_folder in result.removed
    assert not old_folder.exists()
    assert not empty_folder.exists()
    assert recent_folder.is_dir()
    assert recent_file.is_file()


def test_empty_folder_is_removed_before_slow_nonempty_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_cleanup_module(monkeypatch)
    _set_usage(monkeypatch, module)
    root = tmp_path / "temp-root"
    root.mkdir()
    nonempty = root / "msa-pytest.A00000"
    _stale_file(nonempty, now=FIXED_NOW)
    empty = root / "msa-pytest.Z99999"
    empty.mkdir()
    original_assess = module._assess_candidate

    def slow_assess(*args: Any, **kwargs: Any) -> Any:
        time.sleep(0.6)
        return original_assess(*args, **kwargs)

    monkeypatch.setattr(module, "_assess_candidate", slow_assess)
    result = module.inspect_temp_folders(
        root, preview=False, now=FIXED_NOW, budget_seconds=0.5
    )

    assert empty in result.removed
    assert not empty.exists()
    assert nonempty.is_dir()
    assert result.timed_out is True


def test_permission_failure_keeps_folder_and_cleanup_returns_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_cleanup_module(monkeypatch)
    root = tmp_path / "temp-root"
    root.mkdir()
    folder = root / "msa-pytest.A1b2C3"
    _stale_file(folder, now=FIXED_NOW)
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
    tmp_path: Path,
) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    stale_folder = scratch / "msa-pytest.A1b2C3"
    _stale_file(stale_folder, now=FIXED_NOW)
    probe = tmp_path / "test_cleanup_failure_probe.py"
    probe.write_text("def test_probe_passes():\n    assert True\n", encoding="utf-8")
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_lsof = fake_bin / "lsof"
    fake_lsof.write_text(
        "#!/bin/sh\nprintf 'synthetic lsof failure\\n' >&2\nexit 76\n",
        encoding="utf-8",
    )
    fake_lsof.chmod(0o755)

    completed = subprocess.run(
        [str(ROOT / "tools/run_focused_pytest.sh"), str(probe)],
        cwd=ROOT,
        env={
            **os.environ,
            "MSA_PYTHON_EXECUTABLE": sys.executable,
            "TMPDIR": str(scratch),
            "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
            "PYTEST_ADDOPTS": "",
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert stale_folder.is_dir()
    assert "MSA_PYTEST_BASETEMP=" in completed.stdout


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
    cleanup_script = tmp_path / "focused-cleanup-script.py"
    fake_python = tmp_path / "python-wrapper"
    fake_python.write_text(
        "#!/bin/sh\n"
        'if [ "$2" = "-" ]; then\n'
        '  cat > "$FAKE_CLEANUP_SCRIPT"\n'
        f'  exec "{sys.executable}" -B - "{isolated_root}" "$4" '
        '< "$FAKE_CLEANUP_SCRIPT"\n'
        "fi\n"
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
        "FAKE_CLEANUP_SCRIPT": str(cleanup_script),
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
