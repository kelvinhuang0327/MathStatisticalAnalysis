"""Fail CI when a pull request title says acceptance is incomplete."""

from __future__ import annotations

import os

INCOMPLETE_ACCEPTANCE_MARKER = "驗收未完成"


def main() -> int:
    """Return a failing status when the title contains the incomplete marker."""
    title = os.environ.get("PR_TITLE", "")
    if INCOMPLETE_ACCEPTANCE_MARKER in title:
        print("PR title contains '驗收未完成'; acceptance is not complete.")
        return 1

    print("PR title does not contain '驗收未完成'.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
