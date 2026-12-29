from __future__ import annotations

import importlib.util
import io
import os
import shlex
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType
from typing import TextIO

import pytest
from tools import msa_main_freshness, msa_update_main

ROOT = Path(__file__).resolve().parents[2]
UPDATE_MAIN_SOURCE = ROOT / "tools" / "msa_update_main.py"
READ_ONLY_PREFLIGHT_PREFIX = (
    "After the update completes, rerun the read-only source preflight with: "
)


@pytest.fixture(autouse=True)
def isolate_git_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.delenv("GIT_CONFIG_COUNT", raising=False)
    monkeypatch.delenv("GIT_CONFIG_PARAMETERS", raising=False)


def git(*args: str, cwd: Path) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


def git_status(cwd: Path) -> str:
    return git(
        "--no-optional-locks",
        "-c",
        "core.fsmonitor=false",
        "status",
        "--porcelain",
        cwd=cwd,
    )


def init_repo(tmp_path: Path) -> tuple[Path, Path]:
    origin = tmp_path / "origin.git"
    primary = tmp_path / "primary"
    primary.mkdir()
    git("init", "--bare", "-b", "main", str(origin), cwd=tmp_path)
    git("init", "-b", "main", str(primary), cwd=tmp_path)
    tools_dir = primary / "tools"
    tools_dir.mkdir()
    shutil.copyfile(UPDATE_MAIN_SOURCE, tools_dir / "msa_update_main.py")
    (primary / "tracked.txt").write_text("base\n", encoding="utf-8")
    git("add", ".", cwd=primary)
    git(
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.invalid",
        "commit",
        "-m",
        "base",
        cwd=primary,
    )
    git("remote", "add", "origin", str(origin), cwd=primary)
    git("push", "-u", "origin", "HEAD:refs/heads/main", cwd=primary)
    git("fetch", "origin", cwd=primary)
    return primary, origin


def advance_origin(tmp_path: Path, origin: Path, filename: str = "remote.txt") -> str:
    clone = tmp_path / f"remote-writer-{Path(filename).name}"
    git("clone", str(origin), str(clone), cwd=tmp_path)
    target = clone / filename
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("from origin\n", encoding="utf-8")
    git("add", filename, cwd=clone)
    git(
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.invalid",
        "commit",
        "-m",
        "advance origin",
        cwd=clone,
    )
    git("push", "origin", "HEAD:refs/heads/main", cwd=clone)
    return git("rev-parse", "HEAD", cwd=clone)


def add_merge_runtime_data(primary: Path) -> None:
    (primary / "config" / "strategy_parameter_sources.json").write_text("{}\n", encoding="utf-8")
    data = primary / "src" / "lottolab" / "strategies" / "data"
    data.mkdir(parents=True)
    (data / "__init__.py").write_text("", encoding="utf-8")
    (data / "biglotto_full_strategy_catalog_v1.json").write_text("{}\n", encoding="utf-8")


def init_merge_dependency_repo(tmp_path: Path) -> tuple[Path, Path]:
    primary, origin = init_repo(tmp_path)
    (primary / "tools" / "msa_merge.py").write_text(
        "from tools.helper import check\n", encoding="utf-8"
    )
    (primary / "tools" / "msa_main_freshness.py").write_text("pass\n", encoding="utf-8")
    (primary / "tools" / "helper.py").write_text("def check(): return None\n", encoding="utf-8")
    config = primary / "config" / "strategy_source_parity.json"
    config.parent.mkdir(parents=True)
    config.write_text('{"schema_version":1,"entries":[]}\n', encoding="utf-8")
    (config.parent / "holdout_boundaries.json").write_text("{}\n", encoding="utf-8")
    add_merge_runtime_data(primary)
    git(
        "add",
        "tools/msa_merge.py",
        "tools/msa_main_freshness.py",
        "tools/helper.py",
        "config",
        "src",
        cwd=primary,
    )
    git(
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.invalid",
        "commit",
        "-m",
        "add synthetic merge dependencies",
        cwd=primary,
    )
    git("push", "origin", "HEAD:refs/heads/main", cwd=primary)
    git("fetch", "origin", cwd=primary)
    return primary, origin


def update_script(repo: Path) -> Path:
    return repo / "tools" / "msa_update_main.py"


def init_tool_version_repo(
    tmp_path: Path, *, changed_files: dict[str, str]
) -> tuple[Path, Path]:
    primary, _origin = init_repo(tmp_path)
    (primary / "tools" / "msa_merge.py").write_text(
        "from .msa_main_freshness import VERSION\n", encoding="utf-8"
    )
    (primary / "tools" / "msa_main_freshness.py").write_text(
        "VERSION = 'old'\n", encoding="utf-8"
    )
    git("add", "tools/msa_merge.py", "tools/msa_main_freshness.py", cwd=primary)
    git(
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.invalid",
        "commit",
        "-m",
        "old official tools",
        cwd=primary,
    )
    git("update-ref", "refs/remotes/origin/main", "HEAD", cwd=primary)

    old_worktree = tmp_path / "old-worktree"
    git("worktree", "add", "-b", "old-tool", str(old_worktree), "HEAD", cwd=primary)
    for filename, contents in changed_files.items():
        target = primary / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(contents, encoding="utf-8")
    if changed_files:
        git("add", "--", *changed_files, cwd=primary)
        git(
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.invalid",
            "commit",
            "-m",
            "update official tools",
            cwd=primary,
        )
        git("update-ref", "refs/remotes/origin/main", "HEAD", cwd=primary)
    return primary, old_worktree


def allow_cli_call(*_args: object, **_kwargs: object) -> int:
    return 0


def refuse_cli_call(*_args: object, **_kwargs: object) -> int:
    return 2


def run_update(script: Path, *, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(script)], cwd=cwd, capture_output=True, text=True, check=False
    )


def run_update_with_args(
    script: Path,
    *,
    cwd: Path,
    args: Sequence[str],
    fake_git_dir: Path,
    git_calls: Path,
) -> subprocess.CompletedProcess[str]:
    fake_git_dir.mkdir()
    fake_git = fake_git_dir / "git"
    fake_git.write_text(
        '#!/bin/sh\nprintf "called\\n" >> "$MSA_TEST_GIT_LOG"\n', encoding="utf-8"
    )
    fake_git.chmod(0o755)
    env = os.environ.copy()
    env["PATH"] = f"{fake_git_dir}{os.pathsep}{env.get('PATH', '')}"
    env["MSA_TEST_GIT_LOG"] = str(git_calls)
    return subprocess.run(
        [sys.executable, str(script), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def load_update_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("msa_update_main_candidate", UPDATE_MAIN_SOURCE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_main_checkout_behind_refuses_write(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    primary, origin = init_repo(tmp_path)
    advance_origin(tmp_path, origin)
    git("fetch", "origin", cwd=primary)

    result = msa_main_freshness.check_main_freshness(
        "msa_delete", ["--execute"], repo_path=primary
    )

    captured = capsys.readouterr()
    assert result == 2
    assert "ahead by 1 commit" in captured.err
    assert "tools/msa_update_main.py" in captured.err
    assert READ_ONLY_PREFLIGHT_PREFIX not in captured.err


def test_latest_main_checkout_allows_merge_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    primary, _origin = init_repo(tmp_path)

    result = msa_main_freshness.check_main_freshness(
        "msa_merge", ["--source", str(tmp_path / "stage.sqlite3")], repo_path=primary
    )

    captured = capsys.readouterr()
    assert result == 0
    assert captured.out == ""
    assert captured.err == ""


def test_stale_source_merge_suggests_shell_safe_read_only_preflight(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    primary, origin = init_repo(tmp_path)
    advance_origin(tmp_path, origin)
    git("fetch", "origin", cwd=primary)
    simulated_main_checkout = tmp_path / "main checkout" / "owner's main"
    simulated_main_checkout.mkdir(parents=True)
    simulated_python = simulated_main_checkout / ".venv" / "bin" / "python"
    simulated_python.parent.mkdir(parents=True)
    simulated_python.touch()
    monkeypatch.setattr(
        msa_main_freshness, "MAIN_CHECKOUT", str(simulated_main_checkout)
    )
    monkeypatch.setattr(msa_main_freshness, "MAIN_PYTHON", str(simulated_python))
    source = tmp_path / "scratch area" / "owner's stage.sqlite3"

    result = msa_main_freshness.check_main_freshness(
        "msa_merge", ["--source", str(source)], repo_path=primary
    )

    captured = capsys.readouterr()
    assert result == 2
    assert "tools/msa_update_main.py" in captured.err
    preflight_line = next(
        line for line in captured.err.splitlines() if line.startswith(READ_ONLY_PREFLIGHT_PREFIX)
    )
    command_args = shlex.split(preflight_line.removeprefix(READ_ONLY_PREFLIGHT_PREFIX))
    assert command_args == [
        "cd",
        str(simulated_main_checkout),
        "&&",
        str(simulated_python),
        "tools/msa_merge.py",
        f"--source={source}",
        "--check",
    ]
    assert "--execute" not in command_args
    assert " y" not in preflight_line


def test_source_preflight_only_keeps_explicit_overlap_option(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    primary, origin = init_repo(tmp_path)
    advance_origin(tmp_path, origin)
    git("fetch", "origin", cwd=primary)
    source = tmp_path / "stage.sqlite3"

    plain_result = msa_main_freshness.check_main_freshness(
        "msa_merge", ["--source", str(source)], repo_path=primary
    )
    plain_output = capsys.readouterr()
    plain_line = next(
        line
        for line in plain_output.err.splitlines()
        if line.startswith(READ_ONLY_PREFLIGHT_PREFIX)
    )
    plain_args = shlex.split(plain_line.removeprefix(READ_ONLY_PREFLIGHT_PREFIX))
    assert plain_result == 2
    assert "--allow-identical-overlap" not in plain_args

    overlap_result = msa_main_freshness.check_main_freshness(
        "msa_merge",
        ["--allow-identical-overlap", "--source", str(source)],
        repo_path=primary,
    )
    overlap_output = capsys.readouterr()
    overlap_line = next(
        line
        for line in overlap_output.err.splitlines()
        if line.startswith(READ_ONLY_PREFLIGHT_PREFIX)
    )
    overlap_args = shlex.split(overlap_line.removeprefix(READ_ONLY_PREFLIGHT_PREFIX))
    assert overlap_result == 2
    assert overlap_args[-1] == "--allow-identical-overlap"
    assert "--execute" not in overlap_args


@pytest.mark.parametrize(
    "args",
    [
        ["--source", "/tmp/stage.sqlite3", "--check"],
        ["--check", "--source=/tmp/stage.sqlite3"],
        ["--source", "/tmp/stage.sqlite3", "--take-over-lineage", "--check"],
        ["--allow-identical-overlap", "--source=/tmp/stage.sqlite3", "--check"],
        ["--source", "/tmp/stage.sqlite3", "--accept-activated-holds", "--check"],
    ],
)
def test_stale_read_only_source_preflight_runs_and_reports_dependency_status(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], args: list[str]
) -> None:
    primary, origin = init_repo(tmp_path)
    (primary / "tools" / "msa_merge.py").write_text(
        "from tools.helper import check\n", encoding="utf-8"
    )
    (primary / "tools" / "msa_main_freshness.py").write_text("pass\n", encoding="utf-8")
    (primary / "tools" / "helper.py").write_text("def check(): ...\n", encoding="utf-8")
    config = primary / "config" / "strategy_source_parity.json"
    config.parent.mkdir(parents=True)
    config.write_text('{"schema_version":1,"entries":[]}\n', encoding="utf-8")
    (config.parent / "holdout_boundaries.json").write_text("{}\n", encoding="utf-8")
    add_merge_runtime_data(primary)
    git("add", ".", cwd=primary)
    git(
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.invalid",
        "commit",
        "-m",
        "merge tool",
        cwd=primary,
    )
    git("push", "origin", "HEAD:refs/heads/main", cwd=primary)
    git("fetch", "origin", cwd=primary)
    advance_origin(tmp_path, origin)
    git("fetch", "origin", cwd=primary)

    result = msa_main_freshness.check_main_freshness("msa_merge", args, repo_path=primary)

    captured = capsys.readouterr()
    assert result == 0
    assert "readonly check: origin/main ahead by 1 commit(s)" in captured.out
    assert "msa_merge dependency files: 沒變" in captured.out
    assert "cannot be used as an intake basis" not in captured.out
    assert "refusing write" not in captured.err


def test_stale_main_allows_merge_when_only_unrelated_files_changed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    primary, origin = init_merge_dependency_repo(tmp_path)
    advance_origin(tmp_path, origin, filename="README.md")

    result = msa_main_freshness.check_main_freshness(
        "msa_merge", ["--source", str(tmp_path / "stage.sqlite3")], repo_path=primary
    )

    captured = capsys.readouterr()
    assert result == 0
    assert "main 落後 1 個提交" in captured.out
    assert "相依檔 8 個; 沒變" in captured.out
    assert captured.err == ""


@pytest.mark.parametrize("dependency", [
    "tools/helper.py",
    "config/strategy_source_parity.json",
    "config/strategy_parameter_sources.json",
    "src/lottolab/strategies/data/__init__.py",
    "src/lottolab/strategies/data/biglotto_full_strategy_catalog_v1.json",
])
def test_stale_main_still_refuses_when_a_merge_dependency_changed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], dependency: str
) -> None:
    primary, origin = init_merge_dependency_repo(tmp_path)
    advance_origin(tmp_path, origin, filename=dependency)
    git("fetch", "origin", cwd=primary)

    result = msa_main_freshness.check_main_freshness(
        "msa_merge", ["--source", str(tmp_path / "stage.sqlite3")], repo_path=primary
    )

    captured = capsys.readouterr()
    assert result == 2
    assert "refusing write because the main checkout is outdated" in captured.err
    assert "相依檔" not in captured.out


def test_stale_main_refuses_merge_with_uncommitted_tracked_changes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    primary, origin = init_merge_dependency_repo(tmp_path)
    advance_origin(tmp_path, origin, filename="README.md")
    git("fetch", "origin", cwd=primary)
    (primary / "tracked.txt").write_text("locally changed\n", encoding="utf-8")

    result = msa_main_freshness.check_main_freshness(
        "msa_merge", ["--source", str(tmp_path / "stage.sqlite3")], repo_path=primary
    )

    assert result == 2
    assert "refusing write because the main checkout is outdated" in capsys.readouterr().err


def test_stale_main_refuses_merge_when_local_checkout_has_extra_commit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    primary, origin = init_merge_dependency_repo(tmp_path)
    advance_origin(tmp_path, origin, filename="README.md")
    git("fetch", "origin", cwd=primary)
    (primary / "local-only.txt").write_text("local commit\n", encoding="utf-8")
    git("add", "local-only.txt", cwd=primary)
    git(
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.invalid",
        "commit",
        "-m",
        "local-only commit",
        cwd=primary,
    )

    result = msa_main_freshness.check_main_freshness(
        "msa_merge", ["--source", str(tmp_path / "stage.sqlite3")], repo_path=primary
    )

    assert result == 2
    assert "local ahead by 1" in capsys.readouterr().err


def test_stale_main_refuses_merge_when_fetch_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    primary, origin = init_merge_dependency_repo(tmp_path)
    advance_origin(tmp_path, origin, filename="README.md")
    git("fetch", "origin", cwd=primary)
    original_git = msa_main_freshness._git  # pyright: ignore[reportPrivateUsage]

    def fail_fetch(args: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        if args == ["fetch", "origin"]:
            return subprocess.CompletedProcess(["git", *args], 1, "", "offline")
        return original_git(args, cwd)

    monkeypatch.setattr(msa_main_freshness, "_git", fail_fetch)  # pyright: ignore[reportPrivateUsage]
    result = msa_main_freshness.check_main_freshness(
        "msa_merge", ["--source", str(tmp_path / "stage.sqlite3")], repo_path=primary
    )

    captured = capsys.readouterr()
    assert result == 2
    assert "git fetch origin failed" in captured.err
    assert "refusing write because the main checkout is outdated" in captured.err


def test_stale_main_refuses_merge_when_dependency_python_has_syntax_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    primary, origin = init_merge_dependency_repo(tmp_path)
    writer = tmp_path / "remote-writer-syntax"
    git("clone", str(origin), str(writer), cwd=tmp_path)
    (writer / "tools" / "helper.py").write_text("def broken(:\n", encoding="utf-8")
    git("add", "tools/helper.py", cwd=writer)
    git(
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.invalid",
        "commit",
        "-m",
        "break dependency syntax",
        cwd=writer,
    )
    git("push", "origin", "HEAD:refs/heads/main", cwd=writer)
    git("fetch", "origin", cwd=primary)

    result = msa_main_freshness.check_main_freshness(
        "msa_merge", ["--source", str(tmp_path / "stage.sqlite3")], repo_path=primary
    )

    assert result == 2
    assert "refusing write because the main checkout is outdated" in capsys.readouterr().err


def test_untracked_file_does_not_block_unrelated_stale_merge(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    primary, origin = init_merge_dependency_repo(tmp_path)
    advance_origin(tmp_path, origin, filename="README.md")
    (primary / "local-untracked.txt").write_text("keep\n", encoding="utf-8")

    result = msa_main_freshness.check_main_freshness(
        "msa_merge", ["--source", str(tmp_path / "stage.sqlite3")], repo_path=primary
    )

    assert result == 0
    assert "沒變" in capsys.readouterr().out


def test_dependency_since_cli_reports_changed_files_and_exit_codes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    primary, origin = init_merge_dependency_repo(tmp_path)
    base = git("rev-parse", "HEAD", cwd=primary)
    advance_origin(tmp_path, origin, filename="README.md")
    git("fetch", "origin", cwd=primary)

    unchanged = msa_main_freshness.main(["--since", base], repo_path=primary)
    unchanged_output = capsys.readouterr()
    assert unchanged == 0
    assert "狀態: 沒變" in unchanged_output.out

    writer = tmp_path / "remote-writer-config"
    git("clone", str(origin), str(writer), cwd=tmp_path)
    (writer / "config" / "strategy_source_parity.json").write_text(
        '{"schema_version":1,"entries":[{}]}\n', encoding="utf-8"
    )
    git("add", "config/strategy_source_parity.json", cwd=writer)
    git(
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.invalid",
        "commit",
        "-m",
        "change dependency data",
        cwd=writer,
    )
    git("push", "origin", "HEAD:refs/heads/main", cwd=writer)
    git("fetch", "origin", cwd=primary)

    changed = msa_main_freshness.main(["--since", base], repo_path=primary)
    changed_output = capsys.readouterr()
    assert changed == 3
    assert "狀態: 有變" in changed_output.out
    assert "config/strategy_source_parity.json" in changed_output.out

    unknown = msa_main_freshness.main(["--since", "not-a-commit"], repo_path=primary)
    unknown_output = capsys.readouterr()
    assert unknown == 2
    assert "cannot determine" in unknown_output.err


@pytest.mark.parametrize("failure", ["unreadable", "syntax"])
def test_dependency_scan_failure_is_reported_as_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    (tmp_path / "tools").mkdir()
    merge_path = tmp_path / "tools" / "msa_merge.py"
    (tmp_path / "tools" / "msa_main_freshness.py").write_text("pass\n", encoding="utf-8")
    merge_path.write_text("pass\n", encoding="utf-8")
    original_read_text = Path.read_text

    def read_text(path: Path, *args: object, **kwargs: object) -> str:
        if path == merge_path:
            if failure == "unreadable":
                raise OSError("unreadable test dependency")
            return "def broken(:\n"
        return original_read_text(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", read_text)
    assert msa_main_freshness.merge_dependency_change_status(tmp_path) == "無法判斷"


def test_dependency_git_failure_is_reported_as_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "msa_merge.py").write_text("pass\n", encoding="utf-8")
    (tools / "msa_main_freshness.py").write_text("pass\n", encoding="utf-8")
    config = tmp_path / "config" / "strategy_source_parity.json"
    config.parent.mkdir()
    config.write_text('{"schema_version":1,"entries":[]}\n', encoding="utf-8")
    (config.parent / "holdout_boundaries.json").write_text("{}\n", encoding="utf-8")
    def failed_git(
        _args: Sequence[str], _cwd: Path
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], 1, "", "git failed")

    monkeypatch.setattr(msa_main_freshness, "_git", failed_git)
    assert msa_main_freshness.merge_dependency_change_status(tmp_path) == "無法判斷"


@pytest.mark.parametrize(
    "args",
    [
        ["--source", "/tmp/stage.sqlite3"],
        ["--source", "/tmp/stage.sqlite3", "--and-activate-single-version-cohorts"],
        ["--source", "/tmp/stage.sqlite3", "--and-activate-single-version-cohorts", "--check"],
        ["--activate-run", "run-1", "--lottery-type", "BIG_LOTTO"],
        ["--install-lineage-schema"],
        ["--clear-stale-lease", "--execute"],
        ["--clean-stale-previews", "--execute"],
        ["--source", "/tmp/stage.sqlite3", "--check", "--and-activate-single-version-cohorts"],
    ],
)
def test_stale_merge_write_combinations_are_rejected_before_database_access(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], args: list[str]
) -> None:
    primary, origin = init_repo(tmp_path)
    advance_origin(tmp_path, origin)
    git("fetch", "origin", cwd=primary)
    opened: list[str] = []

    def record_database_open(*_args: object, **_kwargs: object) -> None:
        opened.append("opened")

    from tools import msa_merge

    original_connect = msa_merge.sqlite3.connect
    msa_merge.sqlite3.connect = record_database_open  # type: ignore[assignment]
    try:
        result = msa_main_freshness.check_main_freshness("msa_merge", args, repo_path=primary)
    finally:
        msa_merge.sqlite3.connect = original_connect

    captured = capsys.readouterr()
    assert result == 2
    assert "refusing write because the main checkout is outdated" in captured.err
    assert opened == []


@pytest.mark.parametrize("extra_args", [["--unknown-option"], ["--clone-target"]])
def test_stale_source_merge_with_unhandled_arguments_keeps_original_hint_only(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    extra_args: list[str],
) -> None:
    primary, origin = init_repo(tmp_path)
    advance_origin(tmp_path, origin)
    git("fetch", "origin", cwd=primary)

    args = ["--source", str(tmp_path / "stage.sqlite3"), *extra_args]
    if extra_args == ["--clone-target"]:
        args.append(str(tmp_path / "clone.sqlite3"))
    result = msa_main_freshness.check_main_freshness("msa_merge", args, repo_path=primary)

    captured = capsys.readouterr()
    assert result == 2
    assert "tools/msa_update_main.py" in captured.err
    assert READ_ONLY_PREFLIGHT_PREFIX not in captured.err


def test_stale_source_merge_with_newline_path_does_not_print_runnable_hint(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    primary, origin = init_repo(tmp_path)
    advance_origin(tmp_path, origin)
    git("fetch", "origin", cwd=primary)
    source = str(tmp_path / "stage\n--execute.sqlite3")

    result = msa_main_freshness.check_main_freshness(
        "msa_merge", ["--source", source], repo_path=primary
    )

    captured = capsys.readouterr()
    assert result == 2
    assert "tools/msa_update_main.py" in captured.err
    assert READ_ONLY_PREFLIGHT_PREFIX not in captured.err
    assert source not in captured.err


def test_stale_source_merge_with_relative_or_traversal_path_has_no_runnable_hint(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    primary, origin = init_repo(tmp_path)
    advance_origin(tmp_path, origin)
    git("fetch", "origin", cwd=primary)
    unsafe_sources = ("stage.sqlite3", str(tmp_path / ".." / "stage.sqlite3"))

    for source in unsafe_sources:
        result = msa_main_freshness.check_main_freshness(
            "msa_merge", ["--source", source], repo_path=primary
        )

        captured = capsys.readouterr()
        assert result == 2
        assert "tools/msa_update_main.py" in captured.err
        assert READ_ONLY_PREFLIGHT_PREFIX not in captured.err


def test_official_write_entrypoints_stop_on_stale_primary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tools import msa_delete, msa_merge, msa_promote

    primary, origin = init_repo(tmp_path)
    advance_origin(tmp_path, origin)
    git("fetch", "origin", cwd=primary)
    (primary / "tools/msa_delete.py").write_text("# synthetic delete tool\n", encoding="utf-8")
    protected_file = primary / "tools/protected_paths.txt"
    protected_file.write_text("# synthetic protections\n", encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    runtime = msa_delete.Runtime(
        repo=primary,
        protected_file=protected_file,
        home=home,
        trash=home / ".Trash",
        log_root=tmp_path / "log",
        main_checkout=primary,
    )

    def check_temp_checkout(
        tool_name: str,
        args: Sequence[str] | None = None,
        *,
        repo_path: Path | None = None,
        stdout: TextIO | None = None,
        stderr: TextIO | None = None,
    ) -> int:
        return msa_main_freshness.check_main_freshness(
            tool_name,
            args,
            repo_path=repo_path or primary,
            stdout=stdout,
            stderr=stderr,
        )

    for module in (msa_delete, msa_merge, msa_promote):
        monkeypatch.setattr(module, "check_main_freshness", check_temp_checkout)
    # Argument and terminal checks run first, so present valid arguments and an
    # interactive terminal to reach the freshness gate of each write path.
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "msa_promote",
            "--strategy",
            "unused",
            "--registration-date",
            "2026-12-09",
            "--source",
            "/unused/source.json",
            "--tickets",
            "/unused/tickets.jsonl",
        ],
    )

    assert msa_delete.main(["--execute", "/unused/target"], runtime=runtime) == 2
    assert msa_merge.main(["--source", "/unused/stage.sqlite3"]) == 2
    assert msa_promote.main() == 2


def test_main_checkout_preview_only_warns(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    primary, origin = init_repo(tmp_path)
    advance_origin(tmp_path, origin)
    git("fetch", "origin", cwd=primary)

    result = msa_main_freshness.check_main_freshness("msa_delete", [], repo_path=primary)

    captured = capsys.readouterr()
    assert result == 0
    assert "does not contain origin/main" in captured.out


def test_backup_retention_execute_is_refused_on_an_outdated_main_checkout(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    primary, origin = init_repo(tmp_path)
    advance_origin(tmp_path, origin)
    git("fetch", "origin", cwd=primary)

    preview = msa_main_freshness.check_main_freshness(
        "msa_backup_retention", [], repo_path=primary
    )
    execute = msa_main_freshness.check_main_freshness(
        "msa_backup_retention", ["--execute"], repo_path=primary
    )

    captured = capsys.readouterr()
    assert preview == 0
    assert execute == 2
    assert "refusing write because the main checkout is outdated" in captured.err


def test_fetch_failure_warns_and_uses_local_ref_timestamp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    primary, origin = init_repo(tmp_path)
    advance_origin(tmp_path, origin)
    git("fetch", "origin", cwd=primary)
    original_git = msa_main_freshness._git  # pyright: ignore[reportPrivateUsage]

    def fail_fetch(
        args: Sequence[str], cwd: Path
    ) -> subprocess.CompletedProcess[str]:
        if args == ["fetch", "origin"]:
            return subprocess.CompletedProcess(["git", *args], 1, "", "offline")
        return original_git(args, cwd)

    monkeypatch.setattr(msa_main_freshness, "_git", fail_fetch)  # pyright: ignore[reportPrivateUsage]

    result = msa_main_freshness.check_main_freshness(
        "msa_delete", ["--execute"], repo_path=primary
    )

    captured = capsys.readouterr()
    assert result == 2
    assert "git fetch origin failed" in captured.err
    assert "time:" in captured.err
    assert "refusing write" in captured.err


def test_stale_worktree_only_warns_for_write(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    primary, origin = init_repo(tmp_path)
    linked = tmp_path / "linked"
    git("worktree", "add", "-b", "task", str(linked), "HEAD", cwd=primary)
    advance_origin(tmp_path, origin)
    git("fetch", "origin", cwd=primary)

    result = msa_main_freshness.check_main_freshness(
        "msa_delete", ["--execute"], repo_path=linked
    )

    captured = capsys.readouterr()
    assert result == 0
    assert "this worktree does not contain origin/main" in captured.err
    assert "refusing write" not in captured.err


def test_dirty_primary_checkout_is_not_changed(tmp_path: Path) -> None:
    primary, origin = init_repo(tmp_path)
    advance_origin(tmp_path, origin)
    dirty_file = primary / "untracked.txt"
    dirty_file.write_text("keep me\n", encoding="utf-8")
    before_head = git("rev-parse", "HEAD", cwd=primary)
    before_ref = git("rev-parse", "refs/remotes/origin/main", cwd=primary)
    before_status = git_status(primary)

    result = run_update(update_script(primary), cwd=primary)

    assert result.returncode != 0
    assert "modified or untracked" in result.stderr
    assert git("rev-parse", "HEAD", cwd=primary) == before_head
    assert git("rev-parse", "refs/remotes/origin/main", cwd=primary) == before_ref
    assert git_status(primary) == before_status
    assert dirty_file.read_text(encoding="utf-8") == "keep me\n"


def test_cli_help_prints_usage_without_running_git(tmp_path: Path) -> None:
    git_calls = tmp_path / "git-calls.txt"
    result = run_update_with_args(
        UPDATE_MAIN_SOURCE,
        cwd=tmp_path,
        args=["--help"],
        fake_git_dir=tmp_path / "fake-bin",
        git_calls=git_calls,
    )

    assert result.returncode == 0
    assert "usage:" in result.stdout.lower()
    assert not git_calls.exists()

    short_git_calls = tmp_path / "short-git-calls.txt"
    short_result = run_update_with_args(
        UPDATE_MAIN_SOURCE,
        cwd=tmp_path,
        args=["-h"],
        fake_git_dir=tmp_path / "fake-bin-short",
        git_calls=short_git_calls,
    )

    assert short_result.returncode == 0
    assert "usage:" in short_result.stdout.lower()
    assert not short_git_calls.exists()


def test_cli_unknown_argument_errors_without_running_git(tmp_path: Path) -> None:
    git_calls = tmp_path / "git-calls.txt"
    result = run_update_with_args(
        UPDATE_MAIN_SOURCE,
        cwd=tmp_path,
        args=["--unknown-option"],
        fake_git_dir=tmp_path / "fake-bin",
        git_calls=git_calls,
    )

    assert result.returncode == 2
    assert "error:" in result.stderr.lower()
    assert "usage:" in result.stderr.lower()
    assert not git_calls.exists()


def test_noninteractive_terminal_refuses_when_process_is_using_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary, origin = init_repo(tmp_path)
    head_before = git("rev-parse", "HEAD", cwd=primary)
    status_before = git_status(primary)
    advance_origin(tmp_path, origin)
    module = load_update_module()
    def find_primary(_script: Path | None = None) -> Path:
        return primary

    def busy_processes(_root: Path) -> list[msa_update_main.ProcessAssessment]:
        return [
            msa_update_main.ProcessAssessment(
                123, "python", "在用主 checkout 的程式", "synthetic user"
            )
        ]

    monkeypatch.setattr(module, "find_main_checkout", find_primary)
    monkeypatch.setattr(module, "inspect_processes", busy_processes)
    input_stream = io.StringIO()
    output_stream = io.StringIO()
    error_stream = io.StringIO()
    monkeypatch.setattr(sys, "stderr", error_stream)

    result = module.main(stdin=input_stream, stdout=output_stream)

    assert result != 0
    assert "interactive terminal is required" in error_stream.getvalue()
    assert "pid=123" in output_stream.getvalue()
    assert git("rev-parse", "HEAD", cwd=primary) == head_before
    assert git_status(primary) == status_before


def test_unrelated_process_allows_fast_forward_and_real_user_preserves_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary, seed = init_repo(tmp_path)
    advance_origin(tmp_path, seed, filename="tools/updated.py")
    git("fetch", "origin", cwd=primary)
    module = load_update_module()
    unrelated = msa_update_main.ProcessAssessment(
        456,
        "python",
        "只用到虛擬環境或資料夾路徑",
        "script in another worktree; PYTHONPATH points there",
        ("/synthetic/worktree/tools/worker.py",),
    )

    def unrelated_snapshot(_root: Path) -> list[msa_update_main.ProcessAssessment]:
        return [unrelated]

    monkeypatch.setattr(module, "inspect_processes", unrelated_snapshot)
    output = io.StringIO()
    result = module.main(
        script_path=primary / "tools" / "msa_update_main.py",
        stdin=io.StringIO(),
        stdout=output,
    )

    assert result == 0
    assert "真的在用 0 個、無關 1 個、不明 0 個" in output.getvalue()
    assert git("rev-parse", "HEAD", cwd=primary) == git("rev-parse", "origin/main", cwd=primary)
    assert (primary / "tools" / "updated.py").read_text(encoding="utf-8") == "from origin\n"

    advance_origin(tmp_path, seed, filename="src/lottolab/changed.py")
    git("fetch", "origin", cwd=primary)
    user = msa_update_main.ProcessAssessment(789, "python", "在用主 checkout 的程式", "main script")

    def real_user_snapshot(_root: Path) -> list[msa_update_main.ProcessAssessment]:
        return [user]

    monkeypatch.setattr(module, "inspect_processes", real_user_snapshot)
    head_before = git("rev-parse", "HEAD", cwd=primary)
    before_status = git_status(primary)
    before_files = {
        path.relative_to(primary): path.read_bytes()
        for path in primary.rglob("*")
        if path.is_file() and ".git" not in path.parts
    }
    result = module.main(
        script_path=primary / "tools" / "msa_update_main.py",
        stdin=io.StringIO(),
        stdout=io.StringIO(),
    )
    after_files = {
        path.relative_to(primary): path.read_bytes()
        for path in primary.rglob("*")
        if path.is_file() and ".git" not in path.parts
    }

    assert result != 0
    assert git("rev-parse", "HEAD", cwd=primary) == head_before
    assert git_status(primary) == before_status
    assert after_files == before_files


def test_process_listing_joins_ps_columns_by_pid_and_keeps_process_types(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_update_module()
    main_checkout = tmp_path / "main checkout"
    main_checkout.mkdir()
    homebrew_python = (
        "/opt/homebrew/Cellar/python@3.13/3.13.2/Frameworks/"
        "Python.framework/Versions/3.13/bin/python3.13"
    )
    own_pid = os.getpid()
    comm_output = "\n".join(
        (
            f"{own_pid} pytest",
            "101 /opt/homebrew/Ce",
            "102 Code Helper (Renderer)",
            "103 /usr/local/bin/pytest",
            "104 /usr/local/bin/uvicorn",
            "105 /usr/bin/ruby",
        )
    )
    args_output = "\n".join(
        (
            f"{own_pid} pytest -q tests/unit/test_msa_main_fresh.py",
            "102 /Applications/Visual Studio Code.app/Code Helper (Renderer) --type=renderer",
            f"104 /usr/local/bin/uvicorn --app-dir '{main_checkout}' app:app",
            f"101 {homebrew_python} -c import_time {main_checkout}",
            f"105 /usr/bin/ruby -e inspect {main_checkout}",
            f"103 /usr/local/bin/pytest -q {main_checkout}/tests",
        )
    )
    ps_calls: list[tuple[str, ...]] = []

    def fake_run(args: Sequence[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        ps_calls.append(tuple(args))
        assert cwd == main_checkout
        if args == ["ps", "-axo", "pid=,comm="]:
            return subprocess.CompletedProcess(args, 0, comm_output, "")
        if args == ["ps", "-axo", "pid=,args="]:
            return subprocess.CompletedProcess(args, 0, args_output, "")
        if args == ["ps", "-axo", "pid=,etime="]:
            return subprocess.CompletedProcess(
                args,
                0,
                "\n".join(
                    f"{pid} 00:10" for pid in (own_pid, 101, 102, 103, 104, 105)
                ),
                "",
            )
        if args[:3] == ["ps", "eww", "-p"]:
            return subprocess.CompletedProcess(
                args,
                0,
                "\n".join(f"{pid} PYTHONPATH=" for pid in (101, 102, 103, 104, 105)),
                "",
            )
        if args[:5] == ["lsof", "-a", "-d", "cwd", "-Fn"]:
            return subprocess.CompletedProcess(
                args,
                0,
                "\n".join(
                    f"p{pid}\nn{main_checkout if pid in {101, 103, 104, 105} else tmp_path}"
                    for pid in (101, 102, 103, 104, 105)
                ),
                "",
            )
        raise AssertionError(f"unexpected command: {args}")

    monkeypatch.setattr(module, "_run", fake_run)

    processes = module.list_relevant_processes(main_checkout)

    assert len(ps_calls) == 5
    assert {"pid=101", "pid=103", "pid=104"} == {
        process.split(maxsplit=1)[0] for process in processes
    }
    assert "type=python" in next(process for process in processes if process.startswith("pid=101"))
    assert "type=pytest" in next(process for process in processes if process.startswith("pid=103"))
    assert "type=uvicorn" in next(process for process in processes if process.startswith("pid=104"))
    assert not any(process.startswith("pid=102") for process in processes)
    assert not any(process.startswith("pid=105") for process in processes)


def test_process_listing_preserves_ps_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = load_update_module()

    def fail_ps(args: Sequence[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 1, "", "ps denied")

    monkeypatch.setattr(module, "_run", fail_ps)

    with pytest.raises(OSError, match="ps denied"):
        module.list_relevant_processes(tmp_path)


def test_diverged_checkout_is_untouched(tmp_path: Path) -> None:
    primary, origin = init_repo(tmp_path)
    (primary / "local.txt").write_text("local branch\n", encoding="utf-8")
    git("add", "local.txt", cwd=primary)
    git(
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.invalid",
        "commit",
        "-m",
        "local only",
        cwd=primary,
    )
    local_head = git("rev-parse", "HEAD", cwd=primary)
    advance_origin(tmp_path, origin)
    git("fetch", "origin", cwd=primary)
    origin_head = git("rev-parse", "refs/remotes/origin/main", cwd=primary)
    before_status = git_status(primary)
    before_files = {path.name: path.read_bytes() for path in primary.iterdir() if path.is_file()}

    result = run_update(update_script(primary), cwd=primary)

    assert result.returncode != 0
    assert "not an ancestor" in result.stderr
    assert git("rev-parse", "HEAD", cwd=primary) == local_head
    assert git("rev-parse", "refs/remotes/origin/main", cwd=primary) == origin_head
    assert git_status(primary) == before_status
    after_files = {path.name: path.read_bytes() for path in primary.iterdir() if path.is_file()}
    assert after_files == before_files


def test_running_from_linked_worktree_updates_primary_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary, origin = init_repo(tmp_path)
    linked = tmp_path / "linked"
    git("worktree", "add", "-b", "task", str(linked), "HEAD", cwd=primary)
    primary_head = git("rev-parse", "HEAD", cwd=primary)
    remote_head = advance_origin(tmp_path, origin)
    module = load_update_module()

    def no_active_processes(_root: Path) -> list[msa_update_main.ProcessAssessment]:
        return []

    monkeypatch.setattr(module, "inspect_processes", no_active_processes)
    output = io.StringIO()
    result = module.main(script_path=update_script(linked), stdin=io.StringIO(), stdout=output)

    assert result == 0
    assert "Fast-forward complete" in output.getvalue()
    assert "changed_files=1" in output.getvalue()
    assert git("rev-parse", "HEAD", cwd=primary) == remote_head
    assert git("rev-parse", "HEAD", cwd=linked) == primary_head
    assert git_status(primary) == ""


@pytest.mark.parametrize(
    "changed_files",
    [
        {"tools/msa_merge.py": "from .msa_main_freshness import VERSION\n# fixed\n"},
        {"tools/msa_main_freshness.py": "VERSION = 'fixed'\n"},
    ],
    ids=("tool", "dependency"),
)
def test_old_tool_worktree_is_refused_with_full_main_checkout_command(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    changed_files: dict[str, str],
) -> None:
    monkeypatch.setattr(msa_main_freshness, "TOOL_VERSION_GIT_TIMEOUT_SECONDS", 5.0)
    git_calls: list[tuple[tuple[str, ...], Path]] = []
    real_version_git = msa_main_freshness._version_git  # pyright: ignore[reportPrivateUsage]

    def record_version_git(args: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        git_calls.append((tuple(args), cwd))
        return real_version_git(args, cwd)

    monkeypatch.setattr(msa_main_freshness, "_version_git", record_version_git)
    primary, old_worktree = init_tool_version_repo(tmp_path, changed_files=changed_files)
    args = ["--source", str(tmp_path / "stage data.sqlite3"), "--check"]

    result = msa_main_freshness.check_official_tool_version(
        "msa_merge",
        args,
        tool_path=old_worktree / "tools" / "msa_merge.py",
        main_checkout=primary,
    )

    captured = capsys.readouterr()
    assert result == 2
    assert "msa_merge or one of its tools/msa_* dependencies differs from origin/main" in (
        captured.err
    )
    command = next(line for line in captured.err.splitlines() if line.startswith("Run the main"))
    command_args = shlex.split(command.partition(": ")[2])
    assert command_args == [
        "cd",
        str(primary),
        "&&",
        str(primary / ".venv" / "bin" / "python"),
        "tools/msa_merge.py",
        "--source",
        str(tmp_path / "stage data.sqlite3"),
        "--check",
    ]
    assert git_calls == [
        (
            (
                "diff",
                "--quiet",
                "--merge-base",
                "--no-ext-diff",
                "HEAD",
                msa_main_freshness.ORIGIN_MAIN,
                "--",
                *msa_main_freshness.OFFICIAL_TOOL_PATHS["msa_merge"],
            ),
            old_worktree,
        )
    ]


def test_unrelated_msa_tool_change_does_not_block_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(msa_main_freshness, "TOOL_VERSION_GIT_TIMEOUT_SECONDS", 5.0)
    primary, old_worktree = init_tool_version_repo(
        tmp_path, changed_files={"tools/msa_unrelated.py": "VALUE = 1\n"}
    )

    result = msa_main_freshness.check_official_tool_version(
        "msa_merge",
        ["--clean-stale-previews"],
        tool_path=old_worktree / "tools" / "msa_merge.py",
        main_checkout=primary,
    )

    captured = capsys.readouterr()
    assert result == 0
    assert captured.out == ""
    assert captured.err == ""


def test_clean_stale_preview_checks_only_its_direct_tool_dependencies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary, worktree = init_tool_version_repo(tmp_path, changed_files={})
    calls: list[tuple[tuple[str, ...], Path]] = []
    real_version_git = msa_main_freshness._version_git  # pyright: ignore[reportPrivateUsage]

    def record_version_git(args: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        calls.append((tuple(args), cwd))
        return real_version_git(args, cwd)

    monkeypatch.setattr(msa_main_freshness, "_version_git", record_version_git)
    result = msa_main_freshness.check_official_tool_version(
        "msa_merge",
        ["--clean-stale-previews"],
        tool_path=worktree / "tools" / "msa_merge.py",
        main_checkout=primary,
    )

    assert result == 0
    assert calls == [
        (
            (
                "diff",
                "--quiet",
                "--merge-base",
                "--no-ext-diff",
                "HEAD",
                msa_main_freshness.ORIGIN_MAIN,
                "--",
                "tools/msa_merge.py",
                "tools/msa_main_freshness.py",
            ),
            worktree,
        )
    ]


def test_stale_clean_stale_preview_continues_without_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    primary, worktree = init_tool_version_repo(
        tmp_path,
        changed_files={"tools/msa_merge.py": "from .msa_main_freshness import VERSION\n# newer\n"},
    )

    result = msa_main_freshness.check_official_tool_version(
        "msa_merge",
        ["--clean-stale-previews"],
        tool_path=worktree / "tools" / "msa_merge.py",
        main_checkout=primary,
    )

    captured = capsys.readouterr()
    assert result == 0
    assert captured.out == ""
    assert captured.err == ""


def test_main_and_updated_worktree_allow_local_tool_edits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(msa_main_freshness, "TOOL_VERSION_GIT_TIMEOUT_SECONDS", 5.0)
    primary, updated_worktree = init_tool_version_repo(
        tmp_path,
        changed_files={
            "tools/msa_merge.py": (
                "from .msa_main_freshness import VERSION\n"
                "# updated\n"
            )
        },
    )
    main_result = msa_main_freshness.check_official_tool_version(
        "msa_merge",
        ["--clean-stale-previews"],
        tool_path=primary / "tools" / "msa_merge.py",
        main_checkout=primary,
    )
    git("merge", "--ff-only", git("rev-parse", "HEAD", cwd=primary), cwd=updated_worktree)
    (updated_worktree / "tools" / "msa_merge.py").write_text(
        "from .msa_main_freshness import VERSION\n# local worktree edit\n", encoding="utf-8"
    )

    updated_result = msa_main_freshness.check_official_tool_version(
        "msa_merge",
        ["--clean-stale-previews"],
        tool_path=updated_worktree / "tools" / "msa_merge.py",
        main_checkout=primary,
    )

    captured = capsys.readouterr()
    assert main_result == 0
    assert updated_result == 0
    assert captured.out == ""
    assert captured.err == ""


@pytest.mark.parametrize("failure", ["git", "timeout"])
def test_tool_version_check_fails_closed_for_writes_and_warns_for_previews(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    def fail_git(
        args: Sequence[str], cwd: Path
    ) -> subprocess.CompletedProcess[str]:
        if failure == "timeout":
            raise subprocess.TimeoutExpired(["git", *args], 0.35)
        raise OSError("synthetic git failure")

    monkeypatch.setattr(msa_main_freshness, "_version_git", fail_git)
    tool_path = tmp_path / "linked" / "tools" / "msa_merge.py"
    main_checkout = tmp_path / "main-checkout"
    write_stdout = io.StringIO()
    write_stderr = io.StringIO()
    preview_stdout = io.StringIO()
    preview_stderr = io.StringIO()

    write_result = msa_main_freshness.check_official_tool_version(
        "msa_merge",
        ["--source=stage.sqlite3"],
        tool_path=tool_path,
        main_checkout=main_checkout,
        stdout=write_stdout,
        stderr=write_stderr,
    )
    preview_result = msa_main_freshness.check_official_tool_version(
        "msa_merge",
        ["--clean-stale-previews"],
        tool_path=tool_path,
        main_checkout=main_checkout,
        stdout=preview_stdout,
        stderr=preview_stderr,
    )

    assert write_result == 2
    assert "Refusing write" in write_stderr.getvalue()
    assert preview_result == 0
    assert "Continuing read-only action" in preview_stdout.getvalue()
    assert preview_stderr.getvalue() == ""


@pytest.mark.parametrize(
    ("tool_name", "action"),
    [
        ("msa_backfill_resume", ["--run"]),
        ("msa_merge_marker_retire", ["--execute"]),
    ],
)
def test_new_official_write_entrypoints_fail_closed_when_version_is_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tool_name: str,
    action: list[str],
) -> None:
    def fail_git(
        args: Sequence[str], cwd: Path
    ) -> subprocess.CompletedProcess[str]:
        raise OSError("synthetic git failure")

    monkeypatch.setattr(msa_main_freshness, "_version_git", fail_git)
    linked_tool = tmp_path / "linked" / "tools" / f"{tool_name}.py"
    result = msa_main_freshness.check_official_tool_version(
        tool_name,
        action,
        tool_path=linked_tool,
        main_checkout=tmp_path / "main",
    )

    captured = capsys.readouterr()
    assert result == 2
    assert "Refusing write" in captured.err
    assert any(
        path.endswith("msa_main_freshness.py")
        for path in msa_main_freshness.OFFICIAL_TOOL_PATHS[tool_name]
    )


@pytest.mark.parametrize(
    ("tool_name", "write_args", "readonly_args"),
    [
        (
            "msa_independent_recount",
            ["--output-dir", "report", "--reference-snapshot", "reference.json"],
            ["--help"],
        ),
        (
            "msa_independent_recount_reference",
            ["--output-json", "reference.json", "--database", "stage.sqlite3"],
            ["--help"],
        ),
        ("msa_sync_draws", ["--official", "--execute"], ["--official"]),
        ("msa_weekly_cycle", ["--write"], []),
        ("msa_worktree_salvage", ["prepare"], ["preview"]),
        ("msa_worktree_salvage", ["--execute", "--salvage", "manifest.json"], ["preview"]),
        (
            "msa_worktree_salvage",
            ["restore", "--salvage", "manifest", "--to", "target"],
            ["preview"],
        ),
        ("msa_worktree_share_blocks", ["--execute"], []),
    ],
)
@pytest.mark.parametrize("failure", ["git", "timeout"])
def test_added_tool_writes_fail_closed_and_readonly_actions_warn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tool_name: str,
    write_args: list[str],
    readonly_args: list[str],
    failure: str,
) -> None:
    def fail_git(
        args: Sequence[str], cwd: Path
    ) -> subprocess.CompletedProcess[str]:
        if failure == "timeout":
            raise subprocess.TimeoutExpired(["git", *args], 0.35)
        raise OSError("synthetic git failure")

    monkeypatch.setattr(msa_main_freshness, "_version_git", fail_git)
    tool_path = tmp_path / "linked" / "tools" / f"{tool_name}.py"
    main_checkout = tmp_path / "main-checkout"

    write_result = msa_main_freshness.check_official_tool_version(
        tool_name,
        write_args,
        tool_path=tool_path,
        main_checkout=main_checkout,
    )
    write_output = capsys.readouterr()
    readonly_result = msa_main_freshness.check_official_tool_version(
        tool_name,
        readonly_args,
        tool_path=tool_path,
        main_checkout=main_checkout,
    )
    readonly_output = capsys.readouterr()

    assert write_result == 2
    assert "Refusing write" in write_output.err
    assert readonly_result == 0
    assert "Continuing read-only action" in readonly_output.out
    assert readonly_output.err == ""


def test_added_tool_entrypoints_check_before_writing_or_preparing_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tools import (
        msa_independent_recount,
        msa_independent_recount_reference,
        msa_sync_draws,
        msa_weekly_cycle,
        msa_worktree_salvage,
        msa_worktree_share_blocks,
    )

    modules = (
        msa_independent_recount,
        msa_independent_recount_reference,
        msa_weekly_cycle,
        msa_worktree_salvage,
        msa_worktree_share_blocks,
    )
    for module in modules:
        monkeypatch.setattr(
            module.msa_main_freshness,
            "check_official_tool_version",
            refuse_cli_call,
        )

    output_dir = tmp_path / "recount-output"
    assert (
        msa_independent_recount.main(
            [
                "--database",
                str(tmp_path / "stage.sqlite3"),
                "--output-dir",
                str(output_dir),
                "--reference-snapshot",
                str(tmp_path / "reference.json"),
            ]
        )
        == 2
    )
    assert not output_dir.exists()
    assert (
        msa_independent_recount_reference.main(
            [
                "--database",
                str(tmp_path / "stage.sqlite3"),
                "--output-json",
                str(tmp_path / "reference.json"),
            ]
        )
        == 2
    )
    assert not (tmp_path / "reference.json").exists()
    assert (
        msa_worktree_salvage.main(
            ["--execute", "--salvage", str(tmp_path / "manifest.json")]
        )
        == 2
    )
    assert msa_worktree_share_blocks._main(["--execute"]) == 2  # pyright: ignore[reportPrivateUsage]

    monkeypatch.setattr(msa_sync_draws, "check_official_tool_version", refuse_cli_call)
    monkeypatch.setattr(sys, "argv", ["msa_sync_draws.py", "--official", "--execute"])
    assert msa_sync_draws.main() == 2
    assert msa_weekly_cycle.main(["--write"]) == 2


def test_merge_check_blocks_before_source_preflight_and_old_behavior_reaches_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from tools import msa_merge

    monkeypatch.setattr(msa_main_freshness, "TOOL_VERSION_GIT_TIMEOUT_SECONDS", 5.0)
    primary, old_worktree = init_tool_version_repo(
        tmp_path,
        changed_files={"tools/msa_merge.py": "from .msa_main_freshness import VERSION\n# fixed\n"},
    )
    original_check = msa_main_freshness.check_official_tool_version
    preflight_calls: list[str] = []

    def synthetic_worktree_check(
        tool_name: str, args: Sequence[str] | None = None, **kwargs: object
    ) -> int:
        del kwargs
        return original_check(
            tool_name,
            args,
            tool_path=old_worktree / "tools" / "msa_merge.py",
            main_checkout=primary,
        )

    def record_source_preflight(*_args: object, **_kwargs: object) -> int:
        preflight_calls.append("database preflight")
        return 0

    monkeypatch.setattr(msa_merge, "check_official_tool_version", synthetic_worktree_check)
    monkeypatch.setattr(msa_merge, "check_main_freshness", allow_cli_call)
    monkeypatch.setattr(msa_merge, "_run_source_preflight", record_source_preflight)
    args = ["--source", str(tmp_path / "stage.sqlite3"), "--check"]

    guarded_result = msa_merge.main(args)
    guarded_output = capsys.readouterr()

    assert guarded_result == 2
    assert preflight_calls == []
    assert "msa tool version refusal" in guarded_output.err

    # The pre-fix behavior had no version check: the same command reached its
    # source/database preflight instead of refusing the old worktree.
    monkeypatch.setattr(msa_merge, "check_official_tool_version", allow_cli_call)
    unguarded_result = msa_merge.main(args)

    assert unguarded_result == 0
    assert preflight_calls == ["database preflight"]


def test_merge_check_with_activation_is_still_a_write_action(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from tools import msa_merge

    monkeypatch.setattr(msa_main_freshness, "TOOL_VERSION_GIT_TIMEOUT_SECONDS", 5.0)
    primary, old_worktree = init_tool_version_repo(
        tmp_path,
        changed_files={
            "tools/msa_merge.py": "from .msa_main_freshness import VERSION\n# fixed\n"
        },
    )
    preflight_calls: list[str] = []

    def synthetic_worktree_check(
        tool_name: str, args: Sequence[str] | None = None, **kwargs: object
    ) -> int:
        del kwargs
        return msa_main_freshness.check_official_tool_version(
            tool_name,
            args,
            tool_path=old_worktree / "tools" / "msa_merge.py",
            main_checkout=primary,
        )

    def record_source_preflight(*_args: object, **_kwargs: object) -> int:
        preflight_calls.append("database preflight")
        return 0

    monkeypatch.setattr(msa_merge, "check_official_tool_version", synthetic_worktree_check)
    monkeypatch.setattr(msa_merge, "check_main_freshness", allow_cli_call)
    monkeypatch.setattr(msa_merge, "_run_source_preflight", record_source_preflight)
    args = [
        "--source",
        str(tmp_path / "stage.sqlite3"),
        "--check",
        "--and-activate-single-version-cohorts",
    ]

    result = msa_merge.main(args)
    output = capsys.readouterr()

    assert result == 2
    assert preflight_calls == []
    assert "msa tool version refusal" in output.err
    assert f"cd {primary}" in output.err


def test_cleanup_preview_is_version_checked_before_scanning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tools import msa_merge

    scanned: list[bool] = []

    def record_cleanup(*, execute: bool, clone_target: Path | None) -> int:
        del execute, clone_target
        scanned.append(True)
        return 0

    monkeypatch.setattr(msa_merge, "check_official_tool_version", refuse_cli_call)
    monkeypatch.setattr(
        msa_merge,
        "_clean_stale_previews",
        record_cleanup,
    )

    result = msa_merge.main(["--clean-stale-previews"])

    assert result == 2
    assert scanned == []


def test_other_official_tools_check_version_before_runtime_setup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tools import msa_backup_retention, msa_delete, msa_promote

    for module in (msa_backup_retention, msa_delete, msa_promote):
        monkeypatch.setattr(module, "check_official_tool_version", refuse_cli_call)

    assert msa_delete.main(["--execute", "/unused/target"]) == 2
    assert msa_backup_retention.main([]) == 2
    assert msa_promote.main() == 2


def test_space_lease_write_actions_are_classified_before_read_only_actions() -> None:
    assert msa_main_freshness._version_check_is_write_action(  # pyright: ignore[reportPrivateUsage]
        "msa_space_lease", ["release", "--code", "task"]
    )
    assert msa_main_freshness._version_check_is_write_action(  # pyright: ignore[reportPrivateUsage]
        "msa_space_lease", ["acquire", "--code", "task", "--need-gib", "1"]
    )
    assert not msa_main_freshness._version_check_is_write_action(  # pyright: ignore[reportPrivateUsage]
        "msa_space_lease", ["preview", "--code", "task", "--need-gib", "1"]
    )
