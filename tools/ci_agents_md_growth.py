"""Stop a pull request that makes an over-limit AGENTS.md even longer.

AGENTS.md is loaded whole into every conversation. Between 2026-12-09 and 2026-12-29
it grew from 5,423 to 21,838 bytes, because every change added text and nothing
pushed back. This check compares the pull request's merge commit with its first
parent (the current main), so it never judges main itself or a pull request that
leaves AGENTS.md alone.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

RULES_FILE = "AGENTS.md"
LIMIT_BYTES = 15_500


def growth_error(before: int, after: int, limit: int = LIMIT_BYTES) -> str | None:
    """Return why this change is refused, or None when it may go ahead."""
    if after <= limit or after <= before:
        return None
    need = after - max(before, limit)
    return (
        f"{RULES_FILE} 變長了：{before} -> {after} bytes，上限 {limit}。"  # noqa: RUF001
        f"請至少縮短 {need} bytes。"
        "工具用法寫進該工具的 --help 或錯誤訊息；"  # noqa: RUF001
        "只有「不知道就會做錯、程式又擋不住」的規則才寫在這裡。"
        "不可刪掉安全條文來騰空間。"
    )


def _size(repo: Path, revision: str) -> int:
    """Size of the rules file at a revision, or 0 when that revision has none."""
    listing = subprocess.run(
        ["git", "ls-tree", "-l", revision, "--", RULES_FILE],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    return int(listing[3]) if listing else 0


def main(repo: Path | None = None) -> int:
    root = repo if repo is not None else Path.cwd()
    try:
        before, after = _size(root, "HEAD^1"), _size(root, "HEAD")
    except (OSError, subprocess.CalledProcessError, ValueError, IndexError) as exc:
        detail = getattr(exc, "stderr", None) or exc
        # Length is tidiness, not safety: a broken comparison must not block every PR.
        print(f"::warning::cannot compare {RULES_FILE} with main: {str(detail).strip()}")
        return 0
    error = growth_error(before, after)
    if error is not None:
        print(f"::error file={RULES_FILE}::{error}")
        return 1
    print(f"{RULES_FILE}: {before} -> {after} bytes (limit {LIMIT_BYTES}); OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
