from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
CHECK_SCRIPT = REPOSITORY_ROOT / "tools" / "pre_push_check.sh"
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
        "python": "#!/bin/sh\nexit 0\n",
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
    assert "Pyright mode: changed files only." in output
    assert "RUFF_FROM_path" not in output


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
    assert "Pyright mode: changed files only." in output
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
    assert "Pyright mode: changed files only." in output


@pytest.mark.parametrize(
    "changed_path",
    [
        "src/module.py",
        "tests/test_module.py",
        "pyproject.toml",
        "pyrightconfig.json",
    ],
)
def test_pre_push_check_runs_full_project_pyright_for_source_or_config_changes(
    tmp_path: Path, changed_path: str
) -> None:
    repository = _prepare_tool_resolution_repo(tmp_path, changed_path=changed_path)
    env_bin = tmp_path / "fake-tools"
    _write_fake_tools(env_bin, "full_project")
    env = os.environ.copy()
    env["MSA_VENV_BIN"] = str(env_bin)

    result = _run_script(repository, "tools/pre_push_check.sh", env=env)
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "Pyright mode: full project." in output
    assert "PYRIGHT_FROM_full_project --pythonpath" in output
    pyright_invocation = next(
        line for line in output.splitlines() if line.startswith("PYRIGHT_FROM_full_project ")
    )
    assert changed_path not in pyright_invocation
    timing_line = next(
        line for line in output.splitlines() if line.startswith("Pyright completed in ")
    )
    assert timing_line.endswith(" seconds.")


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
    assert "Pyright mode: full project." in output
    pyright_invocation = next(
        line
        for line in output.splitlines()
        if line.startswith("PYRIGHT_FROM_full_project_failure ")
    )
    assert "tests/test_module.py" not in pyright_invocation
    assert "simulated full-project type error" in output
    assert "Pyright failed with exit code 1." in output
    assert "push was blocked" in output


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
    shutil.copy2(PRE_PUSH_HOOK, hooks / "pre-push")

    source_dir = repository / "src"
    source_dir.mkdir()
    modified_source = source_dir / "modified.py"
    modified_source.write_text("def baseline() -> int:\n    return 0\n", encoding="utf-8")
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
    assert "No changed .py files relative to origin/main" in deletion_only.stdout
    assert "Checking " not in deletion_only.stdout
