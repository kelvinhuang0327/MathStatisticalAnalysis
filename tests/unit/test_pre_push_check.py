from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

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


def _run_script(repository: Path, relative_script: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(repository / relative_script)],
        cwd=repository,
        capture_output=True,
        text=True,
        check=False,
    )


def _commit(repository: Path, message: str) -> None:
    _git(repository, "add", "-A")
    _git(repository, "commit", "-m", message)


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
    modified_source.unlink()
    (repository / "README.md").write_text("documentation only\n", encoding="utf-8")
    _commit(repository, "change documentation")
    no_python_changes = _run_script(repository, "tools/pre_push_check.sh")
    assert no_python_changes.returncode == 0, no_python_changes.stdout + no_python_changes.stderr
    assert "No changed .py files relative to origin/main" in no_python_changes.stdout
    assert "Checking " not in no_python_changes.stdout
