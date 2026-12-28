from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from tools.msa_job_inputs_check import JobInputChecker

ENTRY = "src/pkg/entry.py"
ENTRY_SOURCE = '''
from pathlib import Path
import importlib
from .helper import value

def run():
    import pkg.lazy
    dynamic = importlib.import_module("pkg.dynamic")
    config = (Path(__file__).parent / "config.json").read_text()
    fixture = (Path(__file__).parents[2] / "tests/fixtures/sample.json").read_text()
    return value + pkg.lazy.VALUE + dynamic.VALUE + config + fixture
'''


def _run_git(repository: Path, *args: str) -> str:
    environment = os.environ.copy()
    environment["GIT_CONFIG_GLOBAL"] = os.devnull
    environment["GIT_CONFIG_NOSYSTEM"] = "1"
    result = subprocess.run(
        ["git", "-C", str(repository), *args],
        check=False,
        capture_output=True,
        text=True,
        env=environment,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _write(repository: Path, relative: str, content: str) -> None:
    target = repository / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def _repository(tmp_path: Path) -> tuple[Path, str]:
    repository = tmp_path / "repo"
    repository.mkdir()
    _run_git(repository, "init", "-b", "main")
    _write(repository, "src/pkg/__init__.py", "")
    _write(repository, ENTRY, ENTRY_SOURCE)
    _write(repository, "src/pkg/helper.py", "value = 1\n")
    _write(repository, "src/pkg/lazy.py", "VALUE = 2\n")
    _write(repository, "src/pkg/dynamic.py", "VALUE = 3\n")
    _write(repository, "src/pkg/config.json", '{"value": 4}\n')
    _write(repository, "tests/fixtures/sample.json", '{"value": 5}\n')
    _write(repository, "docs/guide.md", "guide\n")
    _write(repository, "tools/unrelated.py", "value = 'unrelated'\n")
    _write(repository, "tests/unit/test_unrelated.py", "def test_unrelated(): pass\n")
    _run_git(repository, "add", ".")
    _run_git(
        repository,
        "-c",
        "user.name=INP1 test",
        "-c",
        "user.email=inp1@example.invalid",
        "commit",
        "-m",
        "base",
    )
    return repository, _run_git(repository, "rev-parse", "HEAD")


def _commit(repository: Path, message: str) -> str:
    _run_git(repository, "add", "-A")
    _run_git(
        repository,
        "-c",
        "user.name=INP1 test",
        "-c",
        "user.email=inp1@example.invalid",
        "commit",
        "-m",
        message,
    )
    return _run_git(repository, "rev-parse", "HEAD")


@pytest.mark.parametrize(
    "mutation",
    [
        "dependency",
        "function_local_import",
        "config",
        "fixture",
        "delete_module",
        "rename_module",
        "package_shadow",
        "dynamic_string_module",
    ],
)
def test_relevant_code_and_data_changes_are_not_unaffected(
    tmp_path: Path, mutation: str
) -> None:
    repository, base = _repository(tmp_path)
    if mutation == "dependency":
        _write(repository, "src/pkg/helper.py", "value = 101\n")
    elif mutation == "function_local_import":
        _write(repository, "src/pkg/lazy.py", "VALUE = 202\n")
    elif mutation == "config":
        _write(repository, "src/pkg/config.json", '{"value": 404}\n')
    elif mutation == "fixture":
        _write(repository, "tests/fixtures/sample.json", '{"value": 505}\n')
    elif mutation == "delete_module":
        (repository / "src/pkg/helper.py").unlink()
    elif mutation == "rename_module":
        (repository / "src/pkg/helper.py").rename(repository / "src/pkg/renamed.py")
    elif mutation == "package_shadow":
        _write(repository, "src/pkg/feature.py", "VALUE = 'module'\n")
        _write(repository, ENTRY, ENTRY_SOURCE + "import pkg.feature\n")
        base = _commit(repository, "add imported module")
        _write(repository, "src/pkg/feature/__init__.py", "VALUE = 'package'\n")
    elif mutation == "dynamic_string_module":
        _write(repository, "src/pkg/dynamic.py", "VALUE = 303\n")
    compared = _commit(repository, mutation)

    result = JobInputChecker(repository).check(base, compared, [ENTRY])

    assert result.status == "AFFECTED"
    assert result.exit_code == 3
    assert result.changed_inputs


@pytest.mark.parametrize(
    "path", ["docs/guide.md", "tools/unrelated.py", "tests/unit/test_unrelated.py"]
)
def test_docs_unrelated_tools_and_unrelated_tests_do_not_affect_job(
    tmp_path: Path, path: str
) -> None:
    repository, base = _repository(tmp_path)
    _write(repository, path, "changed outside the job closure\n")
    compared = _commit(repository, "unrelated file")

    result = JobInputChecker(repository).check(base, compared, [ENTRY])

    assert result.status == "UNAFFECTED"
    assert result.exit_code == 0


def test_explicit_input_outside_scoped_project_roots_is_checked(tmp_path: Path) -> None:
    repository, base = _repository(tmp_path)
    _write(repository, "docs/guide.md", "changed explicit input\n")
    compared = _commit(repository, "change explicit input")

    result = JobInputChecker(repository).check(
        base, compared, [ENTRY], extra_inputs=["docs/guide.md"]
    )

    assert result.status == "AFFECTED"
    assert result.exit_code == 3
    assert result.changed_inputs == ("docs/guide.md",)


def test_nonliteral_dynamic_import_is_unknown(tmp_path: Path) -> None:
    repository, _base = _repository(tmp_path)
    _write(
        repository,
        ENTRY,
        "import importlib\nmodule_name = resolve_module_name()\n"
        "def run(): return importlib.import_module(module_name)\n",
    )
    compared = _commit(repository, "add unresolved dynamic import")

    result = JobInputChecker(repository).check(compared, compared, [ENTRY])

    assert result.status == "UNKNOWN"
    assert result.exit_code == 2
    assert any("unresolved dynamic module" in reason for reason in result.unknown_reasons)


def test_stage_rerun_gate_accepts_unchanged_inputs_and_rejects_changed_inputs(
    tmp_path: Path,
) -> None:
    from tools.msa_stage_rerun_check import check_stage_tool_inputs

    repository = tmp_path / "stage-repo"
    repository.mkdir()
    _run_git(repository, "init", "-b", "main")
    _write(
        repository,
        "tools/msa_stage_rerun_check.py",
        "from tools.msa_job_inputs_check import JobInputChecker\n",
    )
    _write(repository, "tools/msa_job_inputs_check.py", "class JobInputChecker: pass\n")
    _run_git(repository, "add", ".")
    _run_git(
        repository,
        "-c",
        "user.name=INP1 test",
        "-c",
        "user.email=inp1@example.invalid",
        "commit",
        "-m",
        "base",
    )
    base = _run_git(repository, "rev-parse", "HEAD")
    _write(repository, "docs/guide.md", "unrelated change\n")
    unrelated = _commit(repository, "unrelated change")

    unaffected = check_stage_tool_inputs(repository, base, unrelated)

    assert unaffected.status == "UNAFFECTED"
    assert unaffected.exit_code == 0

    _write(repository, "tools/msa_job_inputs_check.py", "class JobInputChecker: pass  # changed\n")
    changed = _commit(repository, "change checker dependency")
    affected = check_stage_tool_inputs(repository, base, changed)

    assert affected.status == "AFFECTED"
    assert affected.exit_code == 3
