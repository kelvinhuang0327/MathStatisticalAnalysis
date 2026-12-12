"""Reject incomplete acceptance titles once a pull request is ready for review."""

from __future__ import annotations

import os

INCOMPLETE_ACCEPTANCE_MARKER = "驗收未完成"


def main() -> int:
    """Allow the incomplete marker on drafts; reject it on ready-for-review PRs."""
    title = os.environ.get("PR_TITLE", "")
    is_draft = os.environ.get("PR_DRAFT", "").casefold() == "true"
    if INCOMPLETE_ACCEPTANCE_MARKER in title and not is_draft:
        print("PR title contains '驗收未完成'; acceptance is not complete.")
        return 1

    if INCOMPLETE_ACCEPTANCE_MARKER in title:
        print("Draft PR title marks acceptance as incomplete.")
        return 0

    print("PR title does not contain '驗收未完成'.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
