from __future__ import annotations

import os
import runpy
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
CHECK_SCRIPT = REPOSITORY_ROOT / "tools" / "pre_push_check.sh"
IMPORT_ANALYZER = REPOSITORY_ROOT / "tools" / "msa_import_dependents.py"
PRE_PUSH_HOOK = REPOSITORY_ROOT / ".githooks" / "pre-push"


def _git(repository: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", *arguments],
        cwd=repository,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"git {arguments!r} failed: {result.stderr}"
    return result.stdout.strip()


def _run_script(
    repository: Path,
    relative_script: str,
    *,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    child_env = os.environ.copy() if env is None else env.copy()
    if env is None:
        child_env["MSA_VENV_BIN"] = str(Path(sys.executable).parent)
    return subprocess.run(
        [str(repository / relative_script)],
        cwd=repository,
        capture_output=True,
        text=True,
        check=False,
        env=child_env,
    )


def _commit(repository: Path, message: str) -> None:
    _git(repository, "add", "-A")
    _git(repository, "commit", "-m", message)


def _copy_local_path_scanner(repository: Path) -> None:
    scanner = repository / "tests" / "architecture" / "test_tests_have_no_local_paths.py"
    scanner.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(REPOSITORY_ROOT / "tests" / "architecture" / scanner.name, scanner)


def _prepare_tool_resolution_repo(root: Path, changed_path: str = "tools/helper.py") -> Path:
    repository = root / "tool-resolution-repo"
    repository.mkdir()
    _git(repository, "init")
    _git(repository, "checkout", "-b", "main")
    _git(repository, "config", "user.name", "Pre-push test")
    _git(repository, "config", "user.email", "pre-push@example.invalid")
    _git(repository, "config", "core.excludesFile", "/dev/null")

    tools = repository / "tools"
    tools.mkdir()
    shutil.copy2(CHECK_SCRIPT, tools / "pre_push_check.sh")
    shutil.copy2(IMPORT_ANALYZER, tools / "msa_import_dependents.py")
    _copy_local_path_scanner(repository)
    source_dir = repository / "src"
    source_dir.mkdir()
    source = source_dir / "module.py"
    source.write_text("def value() -> int:\n    return 0\n", encoding="utf-8")
    _commit(repository, "baseline")
    _git(repository, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(repository, "checkout", "-b", "feature/tool-resolution")
    changed_file = repository / changed_path
    changed_file.parent.mkdir(parents=True, exist_ok=True)
    if changed_file.suffix == ".py":
        changed_contents = "def changed() -> int:\n    return 1\n"
    elif changed_file.name == "pyproject.toml":
        changed_contents = "[tool.pyright]\n"
    else:
        changed_contents = "{}\n"
    changed_file.write_text(changed_contents, encoding="utf-8")
    _commit(repository, "change Python source")
    return repository


def _write_fake_tools(directory: Path, label: str) -> None:
    directory.mkdir(parents=True)
    scripts = {
        "ruff": (
            "#!/bin/sh\n"
            f"printf 'RUFF_FROM_{label} %s\\n' \"$*\"\n"
        ),
        "pyright": (
            "#!/bin/sh\n"
            f"printf 'PYRIGHT_FROM_{label} %s\\n' \"$*\"\n"
        ),
        "python": (
            "#!/bin/sh\n"
            'if [ "$1" = "-" ]; then\n'
            f"    exec {shlex.quote(sys.executable)} \"$@\"\n"
            "fi\n"
            'if [ "${1##*/}" = "msa_import_dependents.py" ]; then\n'
            f"    exec {shlex.quote(sys.executable)} \"$@\"\n"
            "fi\n"
            "exit 0\n"
        ),
    }
    for name, content in scripts.items():
        tool_path = directory / name
        tool_path.write_text(content, encoding="utf-8")
        tool_path.chmod(0o755)


def _environment_without_msa_venv(path: str) -> dict[str, str]:
    env = os.environ.copy()
    env.pop("MSA_VENV_BIN", None)
    env["PATH"] = path
    return env


def test_pre_push_check_uses_msa_venv_bin_before_other_locations(tmp_path: Path) -> None:
    repository = _prepare_tool_resolution_repo(tmp_path)
    env_bin = tmp_path / "msa-venv-bin"
    decoy_bin = tmp_path / "path-bin"
    _write_fake_tools(env_bin, "msa_venv")
    _write_fake_tools(decoy_bin, "path")
    env = os.environ.copy()
    env["MSA_VENV_BIN"] = str(env_bin)
    env["PATH"] = f"{decoy_bin}{os.pathsep}{env['PATH']}"

    result = _run_script(repository, "tools/pre_push_check.sh", env=env)
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "RUFF_FROM_msa_venv" in output
    assert "RUFF_FROM_msa_venv check --no-cache tools/helper.py" in output
    assert "PYRIGHT_FROM_msa_venv --pythonpath" in output
    assert f"{env_bin / 'python'} tools/helper.py" in output
    assert "Pyright mode: affected files." in output
    assert "RUFF_FROM_path" not in output
    assert "Checking local-path rules in committed test file(s):" not in output


def test_pre_push_check_uses_git_common_dir_venv_before_path(tmp_path: Path) -> None:
    repository = _prepare_tool_resolution_repo(tmp_path)
    project_bin = repository / ".venv" / "bin"
    path_bin = tmp_path / "path-bin"
    _write_fake_tools(project_bin, "project_venv")
    _write_fake_tools(path_bin, "path")
    env = _environment_without_msa_venv(f"{path_bin}{os.pathsep}{os.environ['PATH']}")

    result = _run_script(repository, "tools/pre_push_check.sh", env=env)
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "RUFF_FROM_project_venv" in output
    assert "RUFF_FROM_project_venv check --no-cache tools/helper.py" in output
    assert "PYRIGHT_FROM_project_venv --pythonpath" in output
    assert f"{project_bin / 'python'} tools/helper.py" in output
    assert "Pyright mode: affected files." in output
    assert "RUFF_FROM_path" not in output


def test_pre_push_check_uses_path_when_venv_locations_are_missing(tmp_path: Path) -> None:
    repository = _prepare_tool_resolution_repo(tmp_path)
    path_bin = tmp_path / "path-bin"
    _write_fake_tools(path_bin, "path")
    env = _environment_without_msa_venv(f"{path_bin}{os.pathsep}{os.environ['PATH']}")

    result = _run_script(repository, "tools/pre_push_check.sh", env=env)
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "RUFF_FROM_path" in output
    assert "RUFF_FROM_path check --no-cache tools/helper.py" in output
    assert "PYRIGHT_FROM_path --pythonpath" in output
    assert f"{path_bin / 'python'} tools/helper.py" in output
    assert "Pyright mode: affected files." in output


@pytest.mark.parametrize(
    ("changed_path", "expected_mode"),
    [
        ("src/module.py", "affected files"),
        ("tests/test_module.py", "affected files"),
        ("pyproject.toml", "full project"),
        ("pyrightconfig.json", "full project"),
    ],
)
def test_pre_push_check_runs_full_project_pyright_for_source_or_config_changes(
    tmp_path: Path, changed_path: str, expected_mode: str
) -> None:
    repository = _prepare_tool_resolution_repo(tmp_path, changed_path=changed_path)
    env_bin = tmp_path / "fake-tools"
    _write_fake_tools(env_bin, "full_project")
    env = os.environ.copy()
    env["MSA_VENV_BIN"] = str(env_bin)

    result = _run_script(repository, "tools/pre_push_check.sh", env=env)
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert f"Pyright mode: {expected_mode}." in output
    assert "PYRIGHT_FROM_full_project --pythonpath" in output
    pyright_invocation = next(
        line for line in output.splitlines() if line.startswith("PYRIGHT_FROM_full_project ")
    )
    if expected_mode == "full project":
        assert changed_path not in pyright_invocation
    else:
        assert changed_path in pyright_invocation
    timing_line = next(
        line for line in output.splitlines() if line.startswith("Pyright completed in ")
    )
    assert "CPU " in timing_line and timing_line.endswith(" seconds).")


def test_pre_push_check_blocks_push_when_full_project_pyright_fails(
    tmp_path: Path,
) -> None:
    repository = _prepare_tool_resolution_repo(tmp_path, changed_path="tests/test_module.py")
    env_bin = tmp_path / "fake-tools"
    _write_fake_tools(env_bin, "full_project_failure")
    pyright = env_bin / "pyright"
    pyright.write_text(
        "#!/bin/sh\n"
        "printf 'PYRIGHT_FROM_full_project_failure %s\\n' \"$*\"\n"
        "printf 'simulated full-project type error\\n' >&2\n"
        "exit 1\n",
        encoding="utf-8",
    )
    pyright.chmod(0o755)
    env = os.environ.copy()
    env["MSA_VENV_BIN"] = str(env_bin)

    result = _run_script(repository, "tools/pre_push_check.sh", env=env)
    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert "Pyright mode: affected files." in output
    pyright_invocation = next(
        line
        for line in output.splitlines()
        if line.startswith("PYRIGHT_FROM_full_project_failure ")
    )
    assert "tests/test_module.py" in pyright_invocation
    assert "simulated full-project type error" in output
    assert "Pyright failed with exit code 1." in output
    assert "push was blocked" in output


@pytest.mark.parametrize("changed_path", ["src/types.pyi", "src/module.py"])
def test_pre_push_check_runs_full_project_for_stub_changes_and_import_parse_errors(
    tmp_path: Path, changed_path: str
) -> None:
    repository = _prepare_tool_resolution_repo(tmp_path, changed_path=changed_path)
    if changed_path.endswith("module.py"):
        module = repository / changed_path
        module.write_text("def broken(:\n", encoding="utf-8")
        _commit(repository, "make changed module unparsable")
    env_bin = tmp_path / "fake-tools"
    _write_fake_tools(env_bin, "full_fallback")
    env = os.environ.copy()
    env["MSA_VENV_BIN"] = str(env_bin)

    result = _run_script(repository, "tools/pre_push_check.sh", env=env)
    output = result.stdout + result.stderr

    assert result.returncode == 0, output
    assert "Pyright mode: full project." in output
    if changed_path.endswith("module.py"):
        assert "import-dependency analysis failed" in output


def test_pre_push_check_runs_full_project_for_renamed_python_files(tmp_path: Path) -> None:
    repository = _prepare_tool_resolution_repo(tmp_path, changed_path="src/module.py")
    _git(repository, "mv", "src/module.py", "src/renamed.py")
    _commit(repository, "rename Python module")
    env_bin = tmp_path / "fake-tools"
    _write_fake_tools(env_bin, "renamed_module")
    env = os.environ.copy()
    env["MSA_VENV_BIN"] = str(env_bin)

    result = _run_script(repository, "tools/pre_push_check.sh", env=env)
    output = result.stdout + result.stderr

    assert result.returncode == 0, output
    assert "Pyright mode: full project." in output


def test_pre_push_check_runs_full_project_when_dependency_tool_fails(tmp_path: Path) -> None:
    repository = _prepare_tool_resolution_repo(tmp_path, changed_path="src/module.py")
    env_bin = tmp_path / "fake-tools"
    _write_fake_tools(env_bin, "analysis_failure")
    python = env_bin / "python"
    python.write_text(
        "#!/bin/sh\n"
        'if [ "${1##*/}" = "msa_import_dependents.py" ]; then\n'
        "    printf 'simulated dependency analyzer failure\\n' >&2\n"
        "    exit 17\n"
        "fi\n"
        f"exec {shlex.quote(sys.executable)} \"$@\"\n",
        encoding="utf-8",
    )
    python.chmod(0o755)
    env = os.environ.copy()
    env["MSA_VENV_BIN"] = str(env_bin)

    result = _run_script(repository, "tools/pre_push_check.sh", env=env)
    output = result.stdout + result.stderr

    assert result.returncode == 0, output
    assert "simulated dependency analyzer failure" in output
    assert "import-dependency analysis failed (exit code 17)" in output
    assert "Pyright mode: full project." in output
    assert "PYRIGHT_FROM_analysis_failure --pythonpath" in output


def test_pre_push_check_limits_concurrent_pyright_and_releases_dead_holder(
    tmp_path: Path,
) -> None:
    repository = _prepare_tool_resolution_repo(tmp_path)
    env_bin = tmp_path / "fake-tools"
    _write_fake_tools(env_bin, "concurrent")
    pyright = env_bin / "pyright"
    pyright.write_text("#!/bin/sh\nsleep 0.3\n", encoding="utf-8")
    pyright.chmod(0o755)
    env = os.environ.copy()
    env["MSA_VENV_BIN"] = str(env_bin)

    processes = [
        subprocess.Popen(
            [str(repository / "tools" / "pre_push_check.sh")],
            cwd=repository,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        for _ in range(3)
    ]
    outputs = [process.communicate(timeout=60)[0] for process in processes]
    assert all(process.returncode == 0 for process in processes), outputs
    assert sum("Waiting for an available Pyright slot" in output for output in outputs) == 1

    marker = tmp_path / "pyright-started"
    pyright.write_text(
        "#!/bin/sh\n"
        f"touch {shlex.quote(str(marker))}\n"
        "sleep 15\n",
        encoding="utf-8",
    )
    pyright.chmod(0o755)
    holder = subprocess.Popen(
        [str(repository / "tools" / "pre_push_check.sh")],
        cwd=repository,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    for _ in range(400):
        if marker.exists():
            break
        time.sleep(0.05)
    assert marker.exists(), "the lock holder never started Pyright"
    os.killpg(holder.pid, signal.SIGKILL)
    holder.wait(timeout=10)

    pyright.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    recovery = _run_script(repository, "tools/pre_push_check.sh", env=env)
    assert recovery.returncode == 0, recovery.stdout + recovery.stderr
    assert "Waiting for an available Pyright slot" not in recovery.stdout


def test_pre_push_check_reports_all_missing_tool_locations(tmp_path: Path) -> None:
    repository = _prepare_tool_resolution_repo(tmp_path)
    minimal_path = tmp_path / "minimal-path"
    minimal_path.mkdir()
    for command in ("bash", "git", "dirname"):
        executable = shutil.which(command)
        assert executable is not None
        (minimal_path / command).symlink_to(executable)
    env = _environment_without_msa_venv(str(minimal_path))
    missing_venv = tmp_path / "missing-msa-venv"
    env["MSA_VENV_BIN"] = str(missing_venv)

    result = _run_script(repository, "tools/pre_push_check.sh", env=env)
    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert "ERROR: could not find required pre-push tool(s): ruff pyright python" in output
    assert (
        f"MSA_VENV_BIN ({missing_venv}): missing executable(s): ruff pyright python"
        in output
    )
    assert "Git common directory parent .venv/bin" in output
    assert "PATH (command -v): missing executable(s): ruff pyright python" in output


@pytest.mark.parametrize("marker_kind", ["absolute_path", "home_api"])
def test_pre_push_check_scans_committed_test_blob_even_when_worktree_is_fixed(
    tmp_path: Path, marker_kind: str
) -> None:
    repository = _prepare_tool_resolution_repo(
        tmp_path, changed_path="tests/unit/test_ag13_local_path.py"
    )
    changed_test = repository / "tests" / "unit" / "test_ag13_local_path.py"
    if marker_kind == "absolute_path":
        local_path = "/" + "Users" + "/" + "kelvin" + "/Library/Cache"
        committed_contents = f"LOCAL_ROOT = {local_path!r}\n"
        worktree_contents = "LOCAL_ROOT = tmp_path\n"
    else:
        home_call = "Path" + "." + "home" + "(" + ")"
        committed_contents = f"from pathlib import Path\nHOME = {home_call}\n"
        worktree_contents = "from pathlib import Path\nHOME = Path('.')\n"

    changed_test.write_text(committed_contents, encoding="utf-8")
    _commit(repository, "commit local-path test regression")
    changed_test.write_text(worktree_contents, encoding="utf-8")

    env_bin = tmp_path / "fake-tools"
    _write_fake_tools(env_bin, "must_not_run")
    env = os.environ.copy()
    env["MSA_VENV_BIN"] = str(env_bin)
    result = _run_script(repository, "tools/pre_push_check.sh", env=env)
    output = result.stdout + result.stderr

    assert result.returncode == 1, output
    assert "tests/unit/test_ag13_local_path.py" in output
    assert "build paths under tmp_path or pytest.skip" in output
    assert "RUFF_FROM_must_not_run" not in output
    assert "PYRIGHT_FROM_must_not_run" not in output


@pytest.mark.parametrize("change_mode", ["modified", "renamed"])
def test_pre_push_check_detects_modified_and_renamed_test_files(
    tmp_path: Path, change_mode: str
) -> None:
    source_path = "tests/unit/test_changed_path.py"
    repository = _prepare_tool_resolution_repo(tmp_path, changed_path=source_path)
    _git(repository, "update-ref", "refs/remotes/origin/main", "HEAD")
    changed_test = repository / source_path
    local_path = "/" + "Users" + "/" + "kelvin" + "/Library/Cache"
    expected_path = source_path
    if change_mode == "renamed":
        renamed_path = "tests/unit/test_renamed_path.py"
        _git(repository, "mv", source_path, renamed_path)
        changed_test = repository / renamed_path
        expected_path = renamed_path
    changed_test.write_text(f"LOCAL_ROOT = {local_path!r}\n", encoding="utf-8")
    _commit(repository, f"{change_mode} test file with local path")

    env_bin = tmp_path / "fake-tools"
    _write_fake_tools(env_bin, "changed_path")
    env = os.environ.copy()
    env["MSA_VENV_BIN"] = str(env_bin)
    result = _run_script(repository, "tools/pre_push_check.sh", env=env)
    output = result.stdout + result.stderr

    assert result.returncode == 1, output
    assert expected_path in output


def test_pre_push_check_ignores_uncommitted_unrelated_test_work(tmp_path: Path) -> None:
    repository = _prepare_tool_resolution_repo(
        tmp_path, changed_path="tests/unit/test_committed_clean.py"
    )
    changed_test = repository / "tests" / "unit" / "test_committed_clean.py"
    changed_test.write_text("VALUE = 1\n", encoding="utf-8")
    _commit(repository, "commit clean test")

    unrelated_wip = repository / "tests" / "unit" / "test_uncommitted_wip.py"
    unrelated_wip.write_text(
        "from pathlib import Path\nHOME = Path" + "." + "home" + "()\n",
        encoding="utf-8",
    )
    env_bin = tmp_path / "fake-tools"
    _write_fake_tools(env_bin, "clean_committed_test")
    env = os.environ.copy()
    env["MSA_VENV_BIN"] = str(env_bin)

    result = _run_script(repository, "tools/pre_push_check.sh", env=env)
    output = result.stdout + result.stderr

    assert result.returncode == 0, output
    assert "Local-path architecture check passed for 1 committed test file(s)." in output
    assert "tests/unit/test_uncommitted_wip.py" not in output
    assert "Reminder: uncommitted .py changes are not part of the push" in output
    assert "Pyright mode: full project." in output


def test_pre_push_check_runs_full_project_for_only_uncommitted_python_changes(
    tmp_path: Path,
) -> None:
    repository = _prepare_tool_resolution_repo(tmp_path)
    _git(repository, "update-ref", "refs/remotes/origin/main", "HEAD")
    uncommitted = repository / "src" / "uncommitted.py"
    uncommitted.write_text("VALUE = 1\n", encoding="utf-8")
    env_bin = tmp_path / "fake-tools"
    _write_fake_tools(env_bin, "uncommitted_only")
    env = os.environ.copy()
    env["MSA_VENV_BIN"] = str(env_bin)

    result = _run_script(repository, "tools/pre_push_check.sh", env=env)
    output = result.stdout + result.stderr

    assert result.returncode == 0, output
    assert "Reminder: uncommitted .py changes are not part of the push" in output
    assert "No committed file changes relative to origin/main." not in output
    assert "Pyright mode: full project." in output
    assert "PYRIGHT_FROM_uncommitted_only --pythonpath" in output


def test_pre_push_check_keeps_architecture_frozen_file_allowlist_effective(
    tmp_path: Path,
) -> None:
    scanner_path = REPOSITORY_ROOT / "tests" / "architecture" / "test_tests_have_no_local_paths.py"
    frozen_file = sorted(runpy.run_path(str(scanner_path))["FROZEN_LOCAL_PATH_FILES"])[0]
    repository = _prepare_tool_resolution_repo(tmp_path, changed_path=frozen_file)
    frozen_test = repository / frozen_file
    local_path = "/" + "Users" + "/" + "kelvin" + "/Library/Cache"
    frozen_test.write_text(f"LOCAL_ROOT = {local_path!r}\n", encoding="utf-8")
    _commit(repository, "change frozen architecture test")
    env_bin = tmp_path / "fake-tools"
    _write_fake_tools(env_bin, "frozen_test")
    env = os.environ.copy()
    env["MSA_VENV_BIN"] = str(env_bin)

    result = _run_script(repository, "tools/pre_push_check.sh", env=env)
    output = result.stdout + result.stderr

    assert result.returncode == 0, output
    assert "Local-path architecture check passed for 1 committed test file(s)." in output


def test_pre_push_check_reports_missing_committed_architecture_scanner(
    tmp_path: Path,
) -> None:
    repository = _prepare_tool_resolution_repo(
        tmp_path, changed_path="tests/unit/test_scanner_failure.py"
    )
    changed_test = repository / "tests" / "unit" / "test_scanner_failure.py"
    changed_test.write_text("VALUE = 1\n", encoding="utf-8")
    _commit(repository, "commit test change")
    _git(repository, "rm", "tests/architecture/test_tests_have_no_local_paths.py")
    _commit(repository, "remove required scanner")
    env_bin = tmp_path / "fake-tools"
    _write_fake_tools(env_bin, "missing_scanner")
    env = os.environ.copy()
    env["MSA_VENV_BIN"] = str(env_bin)

    result = _run_script(repository, "tools/pre_push_check.sh", env=env)
    output = result.stdout + result.stderr

    assert result.returncode == 2
    assert (
        "could not read committed file "
        "tests/architecture/test_tests_have_no_local_paths.py"
    ) in output
    assert "fatal:" in output


def test_pre_push_check_reports_changed_file_list_failure(tmp_path: Path) -> None:
    repository = _prepare_tool_resolution_repo(
        tmp_path, changed_path="tests/unit/test_changed_file_list.py"
    )
    real_git = shutil.which("git")
    assert real_git is not None
    fake_bin = tmp_path / "fake-git"
    fake_bin.mkdir()
    fake_git = fake_bin / "git"
    fake_git.write_text(
        "#!/bin/sh\n"
        "seen_diff=0\n"
        "for argument in \"$@\"; do\n"
        "    if [ \"$argument\" = diff ]; then seen_diff=1; fi\n"
        "    if [ \"$seen_diff\" -eq 1 ] && [ \"$argument\" = --name-status ]; then\n"
        "        printf 'simulated changed-file listing failure\\n' >&2\n"
        "        exit 7\n"
        "    fi\n"
        "done\n"
        f"exec {real_git} \"$@\"\n",
        encoding="utf-8",
    )
    fake_git.chmod(0o755)
    env = os.environ.copy()
    env["MSA_VENV_BIN"] = str(Path(sys.executable).parent)
    env["PATH"] = f"{fake_bin}{os.pathsep}{env['PATH']}"

    result = _run_script(repository, "tools/pre_push_check.sh", env=env)
    output = result.stdout + result.stderr

    assert result.returncode == 2
    assert "simulated changed-file listing failure" in output
    assert "could not list changed files relative to origin/main (exit code 7)" in output


def test_pre_push_check_hints_pure_data_delivery_for_empty_branch_diff(
    tmp_path: Path,
) -> None:
    repository = _prepare_tool_resolution_repo(tmp_path)
    _git(repository, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(repository, "commit", "--allow-empty", "-m", "empty delivery commit")

    result = _run_script(repository, "tools/pre_push_check.sh")
    output = result.stdout + result.stderr

    assert result.returncode == 0, output
    assert "No committed file changes relative to origin/main." in output
    assert "If this is a pure-data task, do not open a PR or push an empty commit." in output
    assert (
        "Deliver the task-local _scratch database and verification results to the Owner."
        in output
    )
    assert "tools/msa_merge.py --source <scratch DB>" in output
    assert "This local hint does not block empty PRs created by other clients." in output
    assert "Checking " not in output
    assert "Pyright mode:" not in output


def test_pre_push_check_reports_total_diff_query_failure(tmp_path: Path) -> None:
    repository = _prepare_tool_resolution_repo(tmp_path)
    real_git = shutil.which("git")
    assert real_git is not None
    fake_bin = tmp_path / "fake-git"
    fake_bin.mkdir()
    fake_git = fake_bin / "git"
    fake_git.write_text(
        "#!/bin/sh\n"
        "previous=\n"
        "for argument in \"$@\"; do\n"
        "    if [ \"$previous\" = diff ] && [ \"$argument\" = --quiet ]; then\n"
        "        printf 'simulated git diff failure\\n' >&2\n"
        "        exit 2\n"
        "    fi\n"
        "    previous=$argument\n"
        "done\n"
        f"exec {real_git} \"$@\"\n",
        encoding="utf-8",
    )
    fake_git.chmod(0o755)
    env = os.environ.copy()
    env["MSA_VENV_BIN"] = str(Path(sys.executable).parent)
    env["PATH"] = f"{fake_bin}{os.pathsep}{env['PATH']}"

    result = _run_script(repository, "tools/pre_push_check.sh", env=env)
    output = result.stdout + result.stderr

    assert result.returncode == 2
    assert "simulated git diff failure" in output
    assert "ERROR: could not compare the branch with origin/main." in output


def test_pre_push_check_rejects_type_errors_then_passes_fixed_and_ignores_deletions(
    tmp_path: Path,
) -> None:
    repository = tmp_path / "pre-push-repo"
    repository.mkdir()
    _git(repository, "init")
    _git(repository, "checkout", "-b", "main")
    _git(repository, "config", "user.name", "Pre-push test")
    _git(repository, "config", "user.email", "pre-push@example.invalid")
    _git(repository, "config", "core.excludesFile", "/dev/null")

    tools = repository / "tools"
    hooks = repository / ".githooks"
    tools.mkdir()
    hooks.mkdir()
    shutil.copy2(CHECK_SCRIPT, tools / "pre_push_check.sh")
    shutil.copy2(IMPORT_ANALYZER, tools / "msa_import_dependents.py")
    shutil.copy2(PRE_PUSH_HOOK, hooks / "pre-push")
    _copy_local_path_scanner(repository)

    source_dir = repository / "src"
    source_dir.mkdir()
    modified_source = source_dir / "modified.py"
    modified_source.write_text("def baseline() -> int:\n    return 0\n", encoding="utf-8")
    (repository / ".gitignore").write_text(".task-data/\n", encoding="utf-8")
    (repository / "README.md").write_text("baseline\n", encoding="utf-8")
    _commit(repository, "baseline")
    _git(repository, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(repository, "checkout", "-b", "feature/type-error")

    modified_source.write_text("def baseline() -> int:\n    return 1\n", encoding="utf-8")
    source = source_dir / "type_error.py"
    source.write_text('def total() -> int:\n    return "not an integer"\n', encoding="utf-8")
    _commit(repository, "add type error")

    failed = _run_script(repository, ".githooks/pre-push")
    diagnostics = failed.stdout + failed.stderr
    assert failed.returncode != 0
    assert "src/modified.py" in failed.stdout
    assert "src/type_error.py:2:" in diagnostics
    assert "error:" in diagnostics
    assert "push was blocked" in diagnostics

    source.write_text("def total() -> int:\n    return 1\n", encoding="utf-8")
    _commit(repository, "fix type error")
    fixed = _run_script(repository, "tools/pre_push_check.sh")
    assert fixed.returncode == 0, fixed.stdout + fixed.stderr
    assert "src/modified.py" in fixed.stdout
    assert "src/type_error.py" in fixed.stdout
    assert "Pre-push checks passed" in fixed.stdout
    assert "0 errors" in fixed.stdout

    _git(repository, "update-ref", "refs/remotes/origin/main", "HEAD")
    (repository / "README.md").write_text("documentation only\n", encoding="utf-8")
    _commit(repository, "change documentation")
    documentation_only = _run_script(repository, "tools/pre_push_check.sh")
    assert documentation_only.returncode == 0, (
        documentation_only.stdout + documentation_only.stderr
    )
    assert "No committed file changes relative to origin/main." not in documentation_only.stdout
    assert "No changed .py files relative to origin/main" in documentation_only.stdout
    assert "Checking " not in documentation_only.stdout
    assert "Pyright mode:" not in documentation_only.stdout

    _git(repository, "update-ref", "refs/remotes/origin/main", "HEAD")
    modified_source.unlink()
    _commit(repository, "delete Python file")
    deletion_only = _run_script(repository, "tools/pre_push_check.sh")
    assert deletion_only.returncode == 0, deletion_only.stdout + deletion_only.stderr
    assert "No committed file changes relative to origin/main." not in deletion_only.stdout
    assert "Pyright mode: full project." in deletion_only.stdout
    assert "Checking " not in deletion_only.stdout


@pytest.mark.parametrize(
    "import_tool",
    [
        "tools/msa_import_queue.py",
        "tools/msa_merge.py",
        "tools/msa_merge_space.py",
        "tools/msa_backup_retention.py",
        "tools/msa_space_lease.py",
        "tools/msa_scratch_clone_guard.py",
        "tools/msa_main_freshness.py",
    ],
)
def test_pre_push_check_triggers_rehearsal_for_import_tools(
    tmp_path: Path, import_tool: str
) -> None:
    repository = _prepare_tool_resolution_repo(tmp_path, changed_path=import_tool)
    rehearsal_script = repository / "tools" / "msa_import_rehearsal.py"
    rehearsal_script.write_text("# stub rehearsal tool\n", encoding="utf-8")
    env_bin = tmp_path / "fake-tools"
    _write_fake_tools(env_bin, "rehearsal")
    (env_bin / "python").write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "-B" ] && [ "${2##*/}" = "msa_import_rehearsal.py" ]; then\n'
        '    printf \'REHEARSAL_CALLED %s\\n\' "$*"\n'
        "    exit 0\n"
        "fi\n"
        'if [ "$1" = "-" ] || [ "${1##*/}" = "msa_import_dependents.py" ]; then\n'
        f"    exec {shlex.quote(sys.executable)} \"$@\"\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    (env_bin / "python").chmod(0o755)
    env = os.environ.copy()
    env["MSA_VENV_BIN"] = str(env_bin)

    result = _run_script(repository, "tools/pre_push_check.sh", env=env)
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "REHEARSAL_CALLED -B" in output
    assert "--commit HEAD --scenario happy-path" in output


def test_pre_push_check_blocks_push_when_rehearsal_fails(tmp_path: Path) -> None:
    repository = _prepare_tool_resolution_repo(tmp_path, changed_path="tools/msa_import_queue.py")
    (repository / "tools" / "msa_import_rehearsal.py").write_text("# stub\n", encoding="utf-8")
    env_bin = tmp_path / "fake-tools"
    _write_fake_tools(env_bin, "rehearsal_fail")
    (env_bin / "python").write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "-B" ] && [ "${2##*/}" = "msa_import_rehearsal.py" ]; then\n'
        '    printf \'REHEARSAL_FAILED\\n\' >&2\n'
        "    exit 1\n"
        "fi\n"
        'if [ "$1" = "-" ] || [ "${1##*/}" = "msa_import_dependents.py" ]; then\n'
        f"    exec {shlex.quote(sys.executable)} \"$@\"\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    (env_bin / "python").chmod(0o755)
    env = os.environ.copy()
    env["MSA_VENV_BIN"] = str(env_bin)

    result = _run_script(repository, "tools/pre_push_check.sh", env=env)
    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    assert "REHEARSAL_FAILED" in output
    assert "Import queue rehearsal failed; push was blocked." in output


def test_pre_push_check_skips_rehearsal_for_unrelated_files(tmp_path: Path) -> None:
    repository = _prepare_tool_resolution_repo(tmp_path, changed_path="tools/helper.py")
    (repository / "tools" / "msa_import_rehearsal.py").write_text("# stub\n", encoding="utf-8")
    env_bin = tmp_path / "fake-tools"
    _write_fake_tools(env_bin, "no_rehearsal")
    (env_bin / "python").write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "-B" ] && [ "${2##*/}" = "msa_import_rehearsal.py" ]; then\n'
        '    printf \'REHEARSAL_SHOULD_NOT_RUN\\n\' >&2\n'
        "    exit 99\n"
        "fi\n"
        'if [ "$1" = "-" ] || [ "${1##*/}" = "msa_import_dependents.py" ]; then\n'
        f"    exec {shlex.quote(sys.executable)} \"$@\"\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    (env_bin / "python").chmod(0o755)
    env = os.environ.copy()
    env["MSA_VENV_BIN"] = str(env_bin)

    result = _run_script(repository, "tools/pre_push_check.sh", env=env)
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "REHEARSAL_SHOULD_NOT_RUN" not in output
    assert "Import tool(s) changed" not in output
