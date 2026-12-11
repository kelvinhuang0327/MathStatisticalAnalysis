"""Locate the owner's workspace for evidence-backed tests without a laptop path.

Some tests read checksum-pinned evidence that only exists in the owner's
workspace (the directory holding ``.task-data`` and ``.runs`` next to the
repository checkout) and skip everywhere else. They used to spell the laptop
path out, which breaks on any other machine. This helper finds the workspace
from the checkout's own location instead:

* ``MSA_OWNER_WORKSPACE`` wins when set;
* otherwise the nearest parent directory of the checkout that holds
  ``.task-data`` (works for the main checkout and for worktrees under it);
* otherwise a path that does not exist, so the evidence tests skip.
"""

from __future__ import annotations

import os
from pathlib import Path

OWNER_WORKSPACE_ENV = "MSA_OWNER_WORKSPACE"
REPO_ROOT = Path(__file__).resolve().parents[2]


def owner_workspace(repo_root: Path = REPO_ROOT) -> Path:
    configured = os.environ.get(OWNER_WORKSPACE_ENV)
    if configured:
        return Path(configured)
    for parent in repo_root.parents:
        if (parent / ".task-data").is_dir():
            return parent
    return repo_root.parent / ".owner-workspace-not-found"
