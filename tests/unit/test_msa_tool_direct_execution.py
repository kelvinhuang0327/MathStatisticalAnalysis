from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
AGENTS_TOOL_PATTERN = re.compile(r"tools/(msa_[A-Za-z0-9_]+\.py)")


def _agents_cli_tools() -> list[str]:
    agents = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
    return sorted(set(AGENTS_TOOL_PATTERN.findall(agents)))


@pytest.mark.parametrize("tool_name", _agents_cli_tools())
def test_agents_tools_start_directly_from_outside_project(
    tool_name: str, tmp_path: Path
) -> None:
    tool_path = REPO_ROOT / "tools" / tool_name
    assert tool_path.is_file(), f"AGENTS.md refers to missing tool: {tool_name}"

    outside = tmp_path / "outside-project"
    outside.mkdir()
    assert REPO_ROOT not in outside.parents

    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    completed = subprocess.run(
        [sys.executable, "-B", str(tool_path), "--help"],
        cwd=outside,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert completed.returncode == 0, (
        f"{tool_name} --help exited {completed.returncode} from {outside}\n"
        f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
    )
