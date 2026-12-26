"""Guard generated tracked-file writes against cross-worktree destinations."""

from __future__ import annotations

import subprocess
from pathlib import Path


def _git_root(path: Path) -> Path | None:
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=path,
        capture_output=True,
        text=True,
        check=False,
    )
    return Path(result.stdout.strip()).resolve() if result.returncode == 0 else None


def _main_root(root: Path) -> Path | None:
    result = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return None
    common = Path(result.stdout.strip()).resolve()
    return common.parent.resolve() if common.name == ".git" else None


def write_root_error(
    target: Path, *, allow_main_checkout: bool = False, cwd: Path | None = None
) -> str | None:
    """Return a refusal reason when a writer would target another worktree or main."""
    resolved_target = target.resolve()
    target_repo = _git_root(resolved_target)
    if target_repo is None:
        return None
    current_repo = _git_root((cwd or Path.cwd()).resolve())
    if current_repo is None or current_repo != target_repo:
        return (
            f"refusing tracked-file write: current directory belongs to "
            f"{current_repo or 'no Git worktree'}, but target is {target_repo}"
        )
    main_root = _main_root(target_repo)
    if target_repo == main_root and not allow_main_checkout:
        return (
            f"refusing tracked-file write: target is the primary checkout {target_repo}; "
            "run from a task worktree or pass --allow-main-checkout explicitly"
        )
    return None


def require_safe_write_root(
    target: Path, *, allow_main_checkout: bool = False, cwd: Path | None = None
) -> None:
    reason = write_root_error(target, allow_main_checkout=allow_main_checkout, cwd=cwd)
    if reason is not None:
        raise RuntimeError(reason)
