"""Focused behavior tests for the repository pytest helper."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
HELPER = REPO_ROOT / "tools" / "run_focused_pytest.sh"
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
REQUIRED_PYTHON = Path(sys.executable)


def _run_helper(
    *arguments: str,
    tmpdir: Path | None,
    extra_environment: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    environment = {
        **os.environ,
        "MSA_PYTHON_EXECUTABLE": sys.executable,
        **(extra_environment or {}),
    }
    if tmpdir is None:
        environment.pop("TMPDIR", None)
    else:
        environment["TMPDIR"] = str(tmpdir)
    if "PYTEST_ADDOPTS" not in (extra_environment or {}):
        environment.pop("PYTEST_ADDOPTS", None)
    return subprocess.run(
        [str(HELPER), *arguments],
        cwd=REPO_ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )


def _reported_basetemp(stdout: str) -> Path:
    prefix = "MSA_PYTEST_BASETEMP="
    matches = [line.removeprefix(prefix) for line in stdout.splitlines() if line.startswith(prefix)]
    assert len(matches) == 1, stdout
    return Path(matches[0])


def _reported_repo_root(stdout: str) -> Path:
    prefix = "MSA_PYTEST_REPO_ROOT="
    matches = [line.removeprefix(prefix) for line in stdout.splitlines() if line.startswith(prefix)]
    assert len(matches) == 1, stdout
    return Path(matches[0])


def _require_tmp_path_outside_system_temp_roots(tmp_path: Path) -> None:
    resolved = tmp_path.resolve()
    for root in (Path("/tmp").resolve(), Path("/var/tmp").resolve()):
        try:
            resolved.relative_to(root)
        except ValueError:
            continue
        pytest.skip(
            "這個測試需要位於 /tmp 與 /var/tmp 之外的 pytest tmp_path（預設 macOS 暫存區）"  # noqa: RUF001
        )


def test_rejects_pytest_addopts_before_test_execution_or_temp_creation(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    probe = tmp_path / "test_addopts_probe.py"
    probe.write_text(
        "def test_first_fails():\n    assert False\n\ndef test_second_passes():\n    assert True\n",
        encoding="utf-8",
    )

    result = _run_helper(
        str(probe),
        tmpdir=scratch,
        extra_environment={"PYTEST_ADDOPTS": "-x"},
    )

    output = result.stdout + result.stderr
    assert result.returncode == 64
    assert "PYTEST_ADDOPTS is not accepted" in output
    assert "MSA_PYTEST_BASETEMP=" not in result.stdout
    assert list(scratch.iterdir()) == []
    assert "2 items" not in output


def test_rejects_non_system_tmpdir_symlink_before_mktemp(tmp_path: Path) -> None:
    _require_tmp_path_outside_system_temp_roots(tmp_path)
    fake_system_root = tmp_path / "synthetic-system-temp"
    fake_system_root.mkdir()
    non_system_data = tmp_path / "synthetic-external-data"
    non_system_data.mkdir()
    sentinel = non_system_data / "keep.txt"
    sentinel.write_text("preserve\n", encoding="utf-8")
    unsafe_tmpdir = tmp_path / "custom-tmpdir-link"
    unsafe_tmpdir.symlink_to(non_system_data, target_is_directory=True)
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_mktemp_log = tmp_path / "fake-mktemp-args.txt"

    fake_uname = fake_bin / "uname"
    fake_uname.write_text("#!/bin/sh\nprintf 'Darwin\\n'\n", encoding="utf-8")
    fake_uname.chmod(0o755)
    fake_getconf = fake_bin / "getconf"
    fake_getconf.write_text(
        "#!/bin/sh\n"
        'test "$1" = DARWIN_USER_TEMP_DIR || exit 2\n'
        "printf '%s\\n' \"$FAKE_SYSTEM_TEMP_ROOT\"\n",
        encoding="utf-8",
    )
    fake_getconf.chmod(0o755)
    fake_mktemp = fake_bin / "mktemp"
    fake_mktemp.write_text(
        '#!/bin/sh\nprintf \'%s\\n\' "$@" > "$FAKE_MKTEMP_LOG"\nexit 1\n',
        encoding="utf-8",
    )
    fake_mktemp.chmod(0o755)

    result = _run_helper(
        "tests/unit/test_run_focused_pytest.py",
        tmpdir=unsafe_tmpdir,
        extra_environment={
            "FAKE_SYSTEM_TEMP_ROOT": str(fake_system_root),
            "FAKE_MKTEMP_LOG": str(fake_mktemp_log),
            "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
        },
    )

    assert result.returncode == 73
    assert "TMPDIR must resolve beneath an operating-system temp root" in result.stderr
    assert "MSA_PYTEST_BASETEMP=" not in result.stdout
    assert not fake_mktemp_log.exists()
    assert sentinel.read_text(encoding="utf-8") == "preserve\n"
    assert list(non_system_data.iterdir()) == [sentinel]


def _fake_linux_temp_commands(tmp_path: Path) -> tuple[Path, Path]:
    fake_bin = tmp_path / "fake-linux-bin"
    fake_bin.mkdir()
    fake_uname = fake_bin / "uname"
    fake_uname.write_text("#!/bin/sh\nprintf 'Linux\\n'\n", encoding="utf-8")
    fake_uname.chmod(0o755)
    fake_mktemp_log = tmp_path / "fake-linux-mktemp-args.txt"
    fake_mktemp = fake_bin / "mktemp"
    fake_mktemp.write_text(
        '#!/bin/sh\nprintf \'%s\\n\' "$@" > "$FAKE_MKTEMP_LOG"\nexit 1\n',
        encoding="utf-8",
    )
    fake_mktemp.chmod(0o755)
    return fake_bin, fake_mktemp_log


def test_linux_system_tmp_root_reaches_mktemp_without_writing_root(tmp_path: Path) -> None:
    fake_bin, fake_mktemp_log = _fake_linux_temp_commands(tmp_path)
    isolated_cleanup_root = tmp_path / "isolated-cleanup-root"
    isolated_cleanup_root.mkdir()
    cleanup_script = tmp_path / "focused-cleanup-script.py"
    fake_python = tmp_path / "python-wrapper"
    fake_python.write_text(
        "#!/bin/sh\n"
        'if [ "$2" = "-" ]; then\n'
        '  cat > "$FAKE_CLEANUP_SCRIPT"\n'
        f'  exec "{REQUIRED_PYTHON}" -B - "{isolated_cleanup_root}" "$4" '
        '< "$FAKE_CLEANUP_SCRIPT"\n'
        "fi\n"
        f'exec "{REQUIRED_PYTHON}" "$@"\n',
        encoding="utf-8",
    )
    fake_python.chmod(0o755)

    result = _run_helper(
        "tests/unit/test_run_focused_pytest.py",
        tmpdir=Path("/tmp"),
        extra_environment={
            "FAKE_MKTEMP_LOG": str(fake_mktemp_log),
            "FAKE_CLEANUP_SCRIPT": str(cleanup_script),
            "MSA_PYTHON_EXECUTABLE": str(fake_python),
            "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
        },
    )

    assert result.returncode == 70
    assert fake_mktemp_log.is_file()
    assert f"{Path('/tmp').resolve()}/msa-pytest.XXXXXX" in fake_mktemp_log.read_text(
        encoding="utf-8"
    )
    assert "MSA_PYTEST_BASETEMP=" not in result.stdout


def test_linux_rejects_external_tmpdir_and_preserves_sentinel(tmp_path: Path) -> None:
    _require_tmp_path_outside_system_temp_roots(tmp_path)
    fake_bin, fake_mktemp_log = _fake_linux_temp_commands(tmp_path)
    external_data = tmp_path / "linux-external-data"
    external_data.mkdir()
    sentinel = external_data / "keep.txt"
    sentinel.write_text("preserve\n", encoding="utf-8")

    result = _run_helper(
        "tests/unit/test_run_focused_pytest.py",
        tmpdir=external_data,
        extra_environment={
            "FAKE_MKTEMP_LOG": str(fake_mktemp_log),
            "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
        },
    )

    assert result.returncode == 73
    assert "TMPDIR must resolve beneath an operating-system temp root" in result.stderr
    assert "MSA_PYTEST_BASETEMP=" not in result.stdout
    assert not fake_mktemp_log.exists()
    assert sentinel.read_text(encoding="utf-8") == "preserve\n"
    assert list(external_data.iterdir()) == [sentinel]


def _fake_git_for_registered_worktree(tmp_path: Path) -> Path:
    fake_bin = tmp_path / "fake-git-bin"
    fake_bin.mkdir()
    fake_git = fake_bin / "git"
    fake_git.write_text(
        "#!/bin/sh\nprintf 'worktree %s\\000HEAD abc\\000branch refs/heads/main\\000' "
        '"$FAKE_WORKTREE_PATH"\n',
        encoding="utf-8",
    )
    fake_git.chmod(0o755)
    return fake_bin


def test_requires_at_least_one_focused_target(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    result = _run_helper(tmpdir=scratch)

    assert result.returncode == 64
    assert "Usage:" in result.stderr
    assert list(scratch.iterdir()) == []


def test_unset_tmpdir_uses_the_default_system_temp_root(tmp_path: Path) -> None:
    probe = tmp_path / "test_default_tmpdir_probe.py"
    probe.write_text("def test_probe_passes():\n    assert True\n", encoding="utf-8")

    result = _run_helper(str(probe), tmpdir=None)

    assert result.returncode == 0, result.stdout + result.stderr
    basetemp = _reported_basetemp(result.stdout).resolve()
    assert not basetemp.exists()
    assert basetemp.is_relative_to(Path("/tmp").resolve())


@pytest.mark.parametrize(
    ("arguments", "rejected_argument"),
    [
        (("--basetemp={caller_data}",), "--basetemp={caller_data}"),
        (("--basetemp", "{caller_data}"), "--basetemp"),
        (("-p", "no:cacheprovider"), "-p"),
        (("-pno:cacheprovider",), "-pno:cacheprovider"),
        (("-o", "addopts="), "-o"),
        (("-c", "/dev/null"), "-c"),
        (("--rootdir=/",), "--rootdir=/"),
        (("--confcutdir=/",), "--confcutdir=/"),
        (("--cache-clear",), "--cache-clear"),
        (("-xq",), "-xq"),
        (("-kfoo",), "-kfoo"),
        (("--",), "--"),
    ],
)
def test_rejects_options_before_they_can_override_safety_settings(
    tmp_path: Path,
    arguments: tuple[str, ...],
    rejected_argument: str,
) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    caller_data = tmp_path / "caller-data"
    caller_data.mkdir()
    sentinel = caller_data / "keep.txt"
    sentinel.write_text("caller-owned\n", encoding="utf-8")
    probe = tmp_path / "test_option_rejection_probe.py"
    probe.write_text("def test_probe_passes():\n    assert True\n", encoding="utf-8")
    resolved_arguments = tuple(argument.format(caller_data=caller_data) for argument in arguments)
    resolved_rejected_argument = rejected_argument.format(caller_data=caller_data)

    result = _run_helper(
        *resolved_arguments,
        str(probe),
        tmpdir=scratch,
    )

    assert result.returncode == 64
    assert "pytest options are not accepted" in result.stderr
    assert resolved_rejected_argument in result.stderr
    assert sentinel.read_text(encoding="utf-8") == "caller-owned\n"
    assert list(scratch.iterdir()) == []
    assert list(caller_data.iterdir()) == [sentinel]


@pytest.mark.parametrize("arguments", [("-q",), ("-k", "foo")])
def test_rejects_options_without_a_focused_target(
    tmp_path: Path, arguments: tuple[str, ...]
) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    result = _run_helper(*arguments, tmpdir=scratch)

    assert result.returncode == 64
    assert "Usage:" in result.stderr
    assert "-k <condition>" in result.stderr
    assert "MSA_PYTEST_BASETEMP=" not in result.stdout
    assert list(scratch.iterdir()) == []


@pytest.mark.parametrize("option", ["-k", "-m"])
def test_rejects_filter_option_without_a_condition(tmp_path: Path, option: str) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    result = _run_helper(option, tmpdir=scratch)

    assert result.returncode == 64
    assert f"pytest option {option} requires a condition value" in result.stderr
    assert "Usage:" in result.stderr
    assert "MSA_PYTEST_BASETEMP=" not in result.stdout
    assert list(scratch.iterdir()) == []


def test_allows_safe_short_options_with_a_probe_target(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    probe = tmp_path / "test_safe_options_probe.py"
    probe.write_text("def test_probe_passes():\n    assert True\n", encoding="utf-8")

    result = _run_helper("-q", "-x", "-v", str(probe), tmpdir=scratch)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "MSA_PYTEST_BASETEMP=" in result.stdout
    assert _reported_repo_root(result.stdout) == REPO_ROOT.resolve()


def test_expected_repo_root_accepts_the_repository_and_symlink_alias(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    alias = tmp_path / "repository alias"
    alias.symlink_to(REPO_ROOT, target_is_directory=True)
    probe = tmp_path / "test_expected_repo_root_probe.py"
    probe.write_text(
        "import os\n"
        "def test_expected_root_is_not_forwarded_to_nested_tests():\n"
        "    assert 'MSA_PYTEST_EXPECTED_ROOT' not in os.environ\n",
        encoding="utf-8",
    )

    result = _run_helper(
        str(probe),
        tmpdir=scratch,
        extra_environment={"MSA_PYTEST_EXPECTED_ROOT": str(alias)},
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert _reported_repo_root(result.stdout) == REPO_ROOT.resolve()
    assert "MSA_PYTEST_BASETEMP=" in result.stdout


@pytest.mark.parametrize(
    "expected_root_kind",
    ["empty", "relative", "missing", "different"],
)
def test_invalid_expected_repo_root_fails_before_cleanup_or_temp_creation(
    tmp_path: Path, expected_root_kind: str
) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    sentinel = scratch / "keep.txt"
    sentinel.write_text("caller-owned\n", encoding="utf-8")
    missing = tmp_path / "missing repository"
    different = tmp_path / "other repository"
    different.mkdir()
    expected_roots = {
        "empty": "",
        "relative": "relative-repository",
        "missing": str(missing),
        "different": str(different),
    }
    interpreter = tmp_path / "recording-python"
    interpreter.write_text(
        "#!/bin/sh\nprintf 'called\\n' >> \"$PYTEST_PYTHON_CALL_LOG\"\nexit 0\n",
        encoding="utf-8",
    )
    interpreter.chmod(0o755)
    call_log = tmp_path / "python-calls.txt"
    probe = tmp_path / "test_expected_repo_root_rejection_probe.py"
    probe.write_text("def test_probe():\n    assert True\n", encoding="utf-8")

    result = _run_helper(
        str(probe),
        tmpdir=scratch,
        extra_environment={
            "MSA_PYTEST_EXPECTED_ROOT": expected_roots[expected_root_kind],
            "MSA_PYTHON_EXECUTABLE": str(interpreter),
            "PYTEST_PYTHON_CALL_LOG": str(call_log),
        },
    )

    assert result.returncode == 73, result.stdout + result.stderr
    assert "MSA_PYTEST_REPO_ROOT=" not in result.stdout
    assert "MSA_PYTEST_BASETEMP=" not in result.stdout
    assert not call_log.exists()
    assert sentinel.read_text(encoding="utf-8") == "caller-owned\n"
    assert list(scratch.iterdir()) == [sentinel]


def test_full_suite_partition_covers_each_certificate_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.syspath_prepend(str(REPO_ROOT / "tools"))  # pyright: ignore[reportUnknownMemberType]
    spec = importlib.util.spec_from_file_location(
        "focused_pytest_dispatch", REPO_ROOT / "tools/run_focused_pytest_dispatch.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    partition = cast(Callable[[list[str]], tuple[list[str], list[list[str]]]], module.partition)
    certificates = cast(tuple[str, ...], module.CERTIFICATE_FILES)

    options, groups = partition(["tests", "-q"])
    assert options == ["-q"]
    assert groups[:-1] == [[certificate] for certificate in certificates]
    assert groups[-1] == ["tests", *(f"--ignore={certificate}" for certificate in certificates)]


def test_k_condition_selects_only_the_named_probe_test(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    probe = tmp_path / "test_k_filter_probe.py"
    probe.write_text(
        "def test_selected_by_k_condition():\n    assert True\n\n"
        "def test_excluded_by_k_condition():\n    assert False\n",
        encoding="utf-8",
    )

    result = _run_helper("-k", "selected_by_k_condition", str(probe), tmpdir=scratch)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout
    assert "1 deselected" in result.stdout


def test_m_condition_selects_only_the_matching_probe_test(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    probe = tmp_path / "test_m_filter_probe.py"
    probe.write_text(
        "import pytest\n\n"
        "@pytest.mark.slow\n"
        "def test_excluded_by_marker():\n    assert False\n\n"
        "def test_unmarked_selected():\n    assert True\n",
        encoding="utf-8",
    )

    result = _run_helper("-m", "not slow", str(probe), tmpdir=scratch)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout
    assert "1 deselected" in result.stdout


def test_k_condition_starting_with_dash_is_passed_through(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    probe = tmp_path / "test_dash_k_condition_probe.py"
    probe.write_text("def test_probe_passes():\n    assert True\n", encoding="utf-8")

    result = _run_helper("-k", "-not-a-valid-test-name", str(probe), tmpdir=scratch)

    assert result.returncode != 64
    assert "MSA_PYTEST_BASETEMP=" in result.stdout


def test_requires_an_absolute_interpreter_override(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    result = _run_helper(
        "tests/unit/test_run_focused_pytest.py",
        tmpdir=scratch,
        extra_environment={"MSA_PYTHON_EXECUTABLE": "python"},
    )

    assert result.returncode == 64
    assert "must be an absolute interpreter path" in result.stderr
    assert list(scratch.iterdir()) == []


def test_rejects_missing_interpreter_override(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    missing = tmp_path / "missing-python"

    result = _run_helper(
        "tests/unit/test_run_focused_pytest.py",
        tmpdir=scratch,
        extra_environment={"MSA_PYTHON_EXECUTABLE": str(missing)},
    )

    assert result.returncode == 70
    assert str(missing) in result.stderr
    assert list(scratch.iterdir()) == []


def test_rejects_interpreter_that_fails_python_313_check(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    incompatible = tmp_path / "incompatible-python"
    incompatible.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    incompatible.chmod(0o755)

    result = _run_helper(
        "tests/unit/test_run_focused_pytest.py",
        tmpdir=scratch,
        extra_environment={"MSA_PYTHON_EXECUTABLE": str(incompatible)},
    )

    assert result.returncode == 70
    assert "required Python 3.13 interpreter is unavailable" in result.stderr
    assert list(scratch.iterdir()) == []


def test_rejects_tmpdir_inside_repository_without_creating_basetemp() -> None:
    repository_data = REPO_ROOT / ".task-data"
    unsafe_tmpdir = repository_data if repository_data.is_dir() else REPO_ROOT

    result = _run_helper(
        "tests/unit/test_run_focused_pytest.py",
        tmpdir=unsafe_tmpdir,
    )

    assert result.returncode == 73
    assert "TMPDIR must resolve outside the repository" in result.stderr
    assert "MSA_PYTEST_BASETEMP=" not in result.stdout


def test_rejects_tmpdir_at_shared_main_checkout(tmp_path: Path) -> None:
    registered_worktree = tmp_path / "registered-main-checkout"
    registered_worktree.mkdir()
    fake_bin = _fake_git_for_registered_worktree(tmp_path)

    result = _run_helper(
        "tests/unit/test_run_focused_pytest.py",
        tmpdir=registered_worktree,
        extra_environment={
            "FAKE_WORKTREE_PATH": str(registered_worktree),
            "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
        },
    )

    assert result.returncode == 73
    assert "TMPDIR must resolve outside every registered worktree" in result.stderr
    assert "MSA_PYTEST_BASETEMP=" not in result.stdout


def test_resolves_tmpdir_symlink_before_worktree_boundary_check(tmp_path: Path) -> None:
    registered_worktree = tmp_path / "registered-main-checkout"
    registered_worktree.mkdir()
    symlink_tmpdir = tmp_path / "linked-main-checkout"
    symlink_tmpdir.symlink_to(registered_worktree, target_is_directory=True)
    fake_bin = _fake_git_for_registered_worktree(tmp_path)

    result = _run_helper(
        "tests/unit/test_run_focused_pytest.py",
        tmpdir=symlink_tmpdir,
        extra_environment={
            "FAKE_WORKTREE_PATH": str(registered_worktree),
            "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
        },
    )

    assert result.returncode == 73
    assert "TMPDIR must resolve outside every registered worktree" in result.stderr
    assert "MSA_PYTEST_BASETEMP=" not in result.stdout


def test_checks_final_nul_terminated_worktree_record_inside_pipeline(tmp_path: Path) -> None:
    registered_worktree = tmp_path / "registered-worktree"
    registered_worktree.mkdir()
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_git = fake_bin / "git"
    fake_git.write_text(
        "#!/bin/sh\nprintf 'worktree %s\\000HEAD abc\\000branch refs/heads/test\\000' "
        '"$FAKE_WORKTREE_PATH"\n',
        encoding="utf-8",
    )
    fake_git.chmod(0o755)

    result = _run_helper(
        "tests/unit/test_run_focused_pytest.py",
        tmpdir=registered_worktree,
        extra_environment={
            "FAKE_WORKTREE_PATH": str(registered_worktree),
            "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
        },
    )

    assert result.returncode == 73
    assert "TMPDIR must resolve outside every registered worktree" in result.stderr
    assert "MSA_PYTEST_BASETEMP=" not in result.stdout
    assert list(registered_worktree.iterdir()) == []


def test_ci_job_interpreter_reaches_independent_contract_and_suite_steps(
    tmp_path: Path,
) -> None:
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    backend_match = re.search(
        r"(?ms)^  backend:\n(?P<job>.*?)(?=^  [a-zA-Z0-9_-]+:\n|\Z)",
        workflow,
    )
    assert backend_match is not None
    backend_job = backend_match.group("job")
    env_match = re.search(
        r"(?ms)^    env:\n(?P<env>(?:^      [^\n]*\n)+)",
        backend_job,
    )
    assert env_match is not None
    assert "UV_PROJECT_ENVIRONMENT: ${{ github.workspace }}/.venv" in env_match.group("env")
    assert "MSA_PYTHON_EXECUTABLE: ${{ github.workspace }}/.venv/bin/python" in env_match.group(
        "env"
    )

    sync_index = backend_job.index("- run: uv sync --frozen --extra research --python 3.13.8")
    contract_index = backend_job.index("- name: Test focused pytest launcher contract")
    suite_index = backend_job.index('uv run pytest "${remaining_args[@]}"')
    assert sync_index < contract_index < suite_index

    probe = tmp_path / "test_actions_step_environment.py"
    probe.write_text(
        "import os\n"
        "import sys\n"
        "\n"
        "def test_job_python_pin():\n"
        "    assert os.path.isabs(os.environ['MSA_PYTHON_EXECUTABLE'])\n"
        "    assert os.path.samefile(sys.executable, os.environ['MSA_PYTHON_EXECUTABLE'])\n"
        "    assert sys.version_info[:2] == (3, 13)\n",
        encoding="utf-8",
    )

    inherited_environment = dict(os.environ)
    inherited_environment.pop("MSA_PYTHON_EXECUTABLE", None)
    local_uv_equivalent = str(REQUIRED_PYTHON)
    for step_name in ("contract", "remaining suite"):
        step_tmp = tmp_path / f"{step_name.replace(' ', '-')}-tmp"
        step_tmp.mkdir()
        # GitHub Actions starts a fresh shell per run step; construct each env anew.
        step_environment = {
            **inherited_environment,
            "MSA_PYTHON_EXECUTABLE": local_uv_equivalent,
            "TMPDIR": str(step_tmp),
        }
        result = subprocess.run(
            [str(HELPER), str(probe)],
            cwd=REPO_ROOT,
            env=step_environment,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"{step_name}: {result.stdout}{result.stderr}"


def test_rejects_task_data_path_without_modifying_existing_contents(tmp_path: Path) -> None:
    task_data = tmp_path / ".task-data"
    task_data.mkdir()
    sentinel = task_data / "existing-receipt.txt"
    sentinel.write_text("keep this receipt\n", encoding="utf-8")

    result = _run_helper(
        "tests/unit/test_run_focused_pytest.py",
        tmpdir=task_data,
    )

    assert result.returncode == 73
    assert "TMPDIR must not resolve into a .task-data path" in result.stderr
    assert "MSA_PYTEST_BASETEMP=" not in result.stdout
    assert sentinel.read_text(encoding="utf-8") == "keep this receipt\n"
    assert list(task_data.iterdir()) == [sentinel]


def test_runs_multiple_targets_with_required_environment_and_receipt_path(
    tmp_path: Path,
) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    sentinel = scratch / "caller-owned.txt"
    sentinel.write_text("preserve me\n", encoding="utf-8")
    observation = tmp_path / "observation.json"
    probe = tmp_path / "test_helper_probe.py"
    probe.write_text(
        """
import json
import os
import sys
from pathlib import Path

import lottolab


def test_environment(pytestconfig):
    observation = {
        "basetemp": str(pytestconfig.option.basetemp),
        "cacheprovider_loaded": pytestconfig.pluginmanager.hasplugin("cacheprovider"),
        "executable": sys.executable,
        "python_version": list(sys.version_info[:2]),
        "lottolab_file": lottolab.__file__,
        "pythonpath": os.environ.get("PYTHONPATH"),
        "dont_write_bytecode": os.environ.get("PYTHONDONTWRITEBYTECODE"),
        "cwd": str(Path.cwd()),
    }
    Path(os.environ["FOCUSED_PYTEST_OBSERVATION"]).write_text(json.dumps(observation))


def test_second_target():
    assert True
""".lstrip(),
        encoding="utf-8",
    )

    result = _run_helper(
        f"{probe}::test_environment",
        f"{probe}::test_second_target",
        tmpdir=scratch,
        extra_environment={
            "FOCUSED_PYTEST_OBSERVATION": str(observation),
            "MSA_PYTHON_EXECUTABLE": str(REQUIRED_PYTHON),
        },
    )

    assert result.returncode == 0, result.stdout + result.stderr
    reported_basetemp = _reported_basetemp(result.stdout)
    observed = cast(dict[str, Any], json.loads(observation.read_text(encoding="utf-8")))
    assert reported_basetemp.parent == scratch
    assert reported_basetemp.name.startswith("msa-pytest.")
    assert not reported_basetemp.exists()
    assert observed["basetemp"] == str(reported_basetemp)
    assert observed["cacheprovider_loaded"] is False
    assert Path(observed["executable"]).samefile(REQUIRED_PYTHON)
    assert observed["python_version"] == [3, 13]
    assert observed["pythonpath"] == str(REPO_ROOT / "src")
    assert observed["dont_write_bytecode"] == "1"
    assert Path(observed["lottolab_file"]).is_relative_to(REPO_ROOT / "src")
    assert Path(observed["cwd"]) == REPO_ROOT
    assert sentinel.read_text(encoding="utf-8") == "preserve me\n"


def test_preserves_pytest_failure_status(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    probe = tmp_path / "test_failing_probe.py"
    probe.write_text("def test_failure():\n    assert False\n", encoding="utf-8")

    result = _run_helper(str(probe), tmpdir=scratch)

    assert result.returncode == 1
    basetemp = _reported_basetemp(result.stdout)
    assert basetemp.is_dir()
    assert f"MSA_PYTEST_BASETEMP_KEPT={basetemp}" in result.stdout.splitlines()


def _load_dispatch_module(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.syspath_prepend(str(REPO_ROOT / "tools"))  # pyright: ignore[reportUnknownMemberType]
    spec = importlib.util.spec_from_file_location(
        "focused_pytest_dispatch_cleanup", REPO_ROOT / "tools/run_focused_pytest_dispatch.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_removes_basetemp_when_every_group_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _load_dispatch_module(monkeypatch)
    cleanup = cast(Callable[..., bool], module._finish_basetemp)
    validated_root = tmp_path / "validated-system-temp"
    validated_root.mkdir()
    basetemp = validated_root / "msa-pytest.this-run"
    (basetemp / "nested").mkdir(parents=True)
    monkeypatch.setenv("MSA_PYTEST_CREATED_BASETEMP", str(basetemp))

    removed = cleanup(
        str(basetemp),
        str(validated_root),
        all_groups_returned_zero=True,
        keep_requested=False,
    )

    assert removed is True
    assert not basetemp.exists()
    assert capsys.readouterr().out == ""


def test_keeps_basetemp_and_reports_it_when_a_group_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _load_dispatch_module(monkeypatch)
    cleanup = cast(Callable[..., bool], module._finish_basetemp)
    validated_root = tmp_path / "validated-system-temp"
    validated_root.mkdir()
    basetemp = validated_root / "msa-pytest.this-run"
    basetemp.mkdir()
    monkeypatch.setenv("MSA_PYTEST_CREATED_BASETEMP", str(basetemp))

    removed = cleanup(
        str(basetemp),
        str(validated_root),
        all_groups_returned_zero=False,
        keep_requested=False,
    )

    assert removed is False
    assert basetemp.is_dir()
    assert capsys.readouterr().out.splitlines()[-1] == f"MSA_PYTEST_BASETEMP_KEPT={basetemp}"


def test_keep_basetemp_environment_preserves_successful_run(
    tmp_path: Path,
) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    probe = tmp_path / "test_keep_basetemp_probe.py"
    probe.write_text("def test_probe_passes():\n    assert True\n", encoding="utf-8")

    result = _run_helper(
        str(probe),
        tmpdir=scratch,
        extra_environment={"MSA_PYTEST_KEEP_BASETEMP": "1"},
    )

    assert result.returncode == 0, result.stdout + result.stderr
    basetemp = _reported_basetemp(result.stdout)
    assert basetemp.is_dir()
    assert result.stdout.splitlines()[-1] == f"MSA_PYTEST_BASETEMP_KEPT={basetemp}"
    assert "MSA_PYTEST_BASETEMP_CLEANUP_SKIPPED=MSA_PYTEST_KEEP_BASETEMP=1" in result.stdout


def _counts_record(stdout: str) -> dict[str, Any]:
    prefix = "MSA_PYTEST_COUNTS_JSON="
    records = [line.removeprefix(prefix) for line in stdout.splitlines() if line.startswith(prefix)]
    assert len(records) == 1, stdout
    value = json.loads(records[0])
    assert isinstance(value, dict)
    return cast(dict[str, Any], value)


def test_isolated_pytest_process_emits_actual_outcome_counts(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    probe = tmp_path / "test_counts_probe.py"
    probe.write_text(
        "import pytest\n\n"
        "def test_passes():\n    assert True\n\n"
        "@pytest.mark.skip(reason='synthetic')\n"
        "def test_skips():\n    assert False\n\n"
        "@pytest.mark.xfail(reason='synthetic')\n"
        "def test_xfails():\n    assert False\n\n"
        "@pytest.mark.xfail(reason='synthetic')\n"
        "def test_xpasses():\n    assert True\n",
        encoding="utf-8",
    )

    result = _run_helper(
        str(probe),
        tmpdir=scratch,
        extra_environment={"MSA_PYTEST_GROUP_KEY": "focused-test-group"},
    )

    assert result.returncode == 0, result.stdout + result.stderr
    basetemp = _reported_basetemp(result.stdout)
    record = _counts_record(result.stdout)
    assert record["certificate_group"] is False
    assert record["collected"] == 4
    assert record["collected_node_count"] == 4
    assert re.fullmatch(r"[0-9a-f]{64}", cast(str, record["collected_node_ids_sha256"]))
    assert record["group_key"] == "focused-test-group"
    assert record["collection_errors"] == 0
    assert record["complete"] is True
    assert record["completed"] == 4
    assert record["count_unit"] == (
        "unique pytest item per outcome; collection errors count once per collector"
    )
    assert record["errors"] == 0
    assert record["exit_code"] == 0
    assert record["failed"] == 0
    assert record["group_count"] == 1
    assert record["group_index"] == 0
    assert record["incomplete_reasons"] == []
    assert record["passed"] == 1
    assert record["schema_version"] == 1
    assert record["selected"] == 4
    assert record["skipped"] == 1
    assert record["source"] == "pytest_hooks"
    assert record["started"] == 4
    assert record["xfailed"] == 1
    assert record["xpassed"] == 1
    assert not basetemp.exists()
    record_line = next(
        line for line in result.stdout.splitlines() if line.startswith("MSA_PYTEST_COUNTS_JSON=")
    )
    assert "test_counts_probe.py" not in record_line
    assert "test_passes" not in record_line


def test_counts_report_setup_and_teardown_errors_as_items(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    probe = tmp_path / "test_counts_errors_probe.py"
    probe.write_text(
        "import pytest\n\n"
        "@pytest.fixture\n"
        "def setup_error():\n    raise RuntimeError('synthetic setup error')\n\n"
        "def test_setup_error(setup_error):\n    assert setup_error is None\n\n"
        "@pytest.fixture\n"
        "def teardown_error():\n    yield\n    raise RuntimeError('synthetic teardown error')\n\n"
        "def test_teardown_error(teardown_error):\n    assert teardown_error is None\n",
        encoding="utf-8",
    )

    result = _run_helper(str(probe), tmpdir=scratch)
    record = _counts_record(result.stdout)

    assert result.returncode == 1
    assert record["collected"] == 2
    assert record["selected"] == 2
    assert record["completed"] == 2
    assert record["errors"] == 2
    assert record["collection_errors"] == 0
    assert record["complete"] is True


def test_early_stop_does_not_claim_unrun_items_completed(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    probe = tmp_path / "test_counts_early_stop_probe.py"
    probe.write_text(
        "def test_a_fails():\n    assert False\n\n"
        "def test_b_not_run():\n    assert True\n\n"
        "def test_c_not_run():\n    assert True\n",
        encoding="utf-8",
    )

    result = _run_helper("-x", str(probe), tmpdir=scratch)
    record = _counts_record(result.stdout)

    assert result.returncode == 1
    assert record["selected"] == 3
    assert record["started"] == 1
    assert record["completed"] == 1
    assert record["failed"] == 1
    assert record["passed"] == 0
    assert record["complete"] is False
    assert "selected_tests_did_not_all_finish" in record["incomplete_reasons"]


def test_no_matching_tests_is_exit_five_with_zero_selected(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    probe = tmp_path / "test_counts_filter_probe.py"
    probe.write_text("def test_present():\n    assert True\n", encoding="utf-8")

    result = _run_helper("-k", "no_name_matches_this", str(probe), tmpdir=scratch)
    record = _counts_record(result.stdout)

    assert result.returncode == 5
    assert record["collected"] == 1
    assert record["selected"] == 0
    assert record["completed"] == 0
    assert record["passed"] == 0
    assert record["complete"] is False
    assert "pytest_selected_no_tests" in record["incomplete_reasons"]


def test_collection_failure_is_distinct_from_empty_collection(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    probe = tmp_path / "test_counts_collection_probe.py"
    probe.write_text("def test_broken(:\n    assert True\n", encoding="utf-8")

    result = _run_helper(str(probe), tmpdir=scratch)
    record = _counts_record(result.stdout)

    assert result.returncode == 2
    assert record["selected"] is None or record["selected"] == 0
    assert record["collection_errors"] == 1
    assert record["errors"] == 1
    assert record["complete"] is False


def test_process_metadata_distinguishes_certificate_groups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_dispatch_module(monkeypatch)
    environment = cast(Callable[[int, list[list[str]]], dict[str, str]], module._group_environment)
    certificate = "tests/unit/test_b649_three_max_profiles_shared_certificate_r2.py"
    groups = [[certificate], ["tests/unit/test_helper_probe.py"]]

    certificate_environment = environment(0, groups)
    regular_environment = environment(1, groups)

    assert certificate_environment == {
        "MSA_PYTEST_GROUP_INDEX": "0",
        "MSA_PYTEST_GROUP_COUNT": "2",
        "MSA_PYTEST_GROUP_CERTIFICATE": "1",
    }
    assert regular_environment == {
        "MSA_PYTEST_GROUP_INDEX": "1",
        "MSA_PYTEST_GROUP_COUNT": "2",
        "MSA_PYTEST_GROUP_CERTIFICATE": "0",
    }


def test_heavy_slot_gate_selects_architecture_full_suite_and_more_than_twenty_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_dispatch_module(monkeypatch)
    should_use_slot = cast(Callable[..., bool], module._should_use_heavy_slot)
    synthetic_suite = tmp_path / "synthetic-suite"
    synthetic_suite.mkdir()
    files = [synthetic_suite / f"test_{index}.py" for index in range(21)]
    for file in files:
        file.write_text("def test_probe():\n    assert True\n", encoding="utf-8")

    assert should_use_slot([str(files[0])], {}) is False
    assert should_use_slot([str(synthetic_suite)], {}) is True
    assert should_use_slot(["tests/architecture/test_dependency_rules.py::test_probe"], {}) is True
    assert should_use_slot(["tests"], {}) is True


@pytest.mark.parametrize(
    "environment",
    [
        {"CI": "true"},
        {"CI": "1"},
        {"MSA_HEAVY_SLOT_HELD": "1"},
        {"MSA_HEAVY_SLOT_ATTEMPTED": "1"},
    ],
)
def test_heavy_slot_gate_is_disabled_in_ci_or_inside_an_existing_slot(
    monkeypatch: pytest.MonkeyPatch, environment: dict[str, str]
) -> None:
    module = _load_dispatch_module(monkeypatch)
    should_use_slot = cast(Callable[..., bool], module._should_use_heavy_slot)

    assert should_use_slot(["tests"], environment) is False


@pytest.mark.parametrize(
    "unsafe_target", ["wrong-prefix", "outside-root", "different-created-path"]
)
def test_rejects_unsafe_basetemp_path_without_removing_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    unsafe_target: str,
) -> None:
    module = _load_dispatch_module(monkeypatch)
    cleanup = cast(Callable[..., bool], module._finish_basetemp)
    validated_root = tmp_path / "validated-system-temp"
    validated_root.mkdir()
    if unsafe_target == "wrong-prefix":
        basetemp = validated_root / "not-a-pytest-temp"
    elif unsafe_target == "different-created-path":
        basetemp = validated_root / "msa-pytest.not-this-run"
    else:
        basetemp = tmp_path / "msa-pytest.outside"
    basetemp.mkdir()
    created_basetemp = (
        validated_root / "msa-pytest.actual-run"
        if unsafe_target == "different-created-path"
        else basetemp
    )
    monkeypatch.setenv("MSA_PYTEST_CREATED_BASETEMP", str(created_basetemp))

    removed = cleanup(
        str(basetemp),
        str(validated_root),
        all_groups_returned_zero=True,
        keep_requested=False,
    )

    assert removed is False
    assert basetemp.is_dir()
    output = capsys.readouterr().out.splitlines()
    assert output[0].startswith("MSA_PYTEST_BASETEMP_CLEANUP_SKIPPED=")
    assert output[-1] == f"MSA_PYTEST_BASETEMP_KEPT={basetemp}"
