"""Local CLI hooks for dispatching expensive commands through the shared slot."""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

_HELD_ENVIRONMENT_VARIABLE = "MSA_HEAVY_SLOT_HELD"
_ATTEMPTED_ENVIRONMENT_VARIABLE = "MSA_HEAVY_SLOT_ATTEMPTED"


def _ci_enabled(environment: Mapping[str, str]) -> bool:
    return environment.get("CI", "").strip().casefold() not in ("", "0", "false", "no", "off")


def maybe_exec_under_slot(label: str, command: Sequence[str]) -> int | None:
    """Exec ``command`` through the no-timeout local slot unless already nested."""

    # Help only parses and prints command documentation. It must stay responsive
    # even when every slot is occupied, while the underlying work still queues.
    if any(argument in {"-h", "--help"} for argument in command[1:]):
        return None

    environment = os.environ
    if (
        _ci_enabled(environment)
        or _HELD_ENVIRONMENT_VARIABLE in environment
        or _ATTEMPTED_ENVIRONMENT_VARIABLE in environment
        or "PYTEST_CURRENT_TEST" in environment
        or "pytest" in sys.modules
    ):
        return None
    repository_root = Path(__file__).resolve().parents[4]
    slot_tool = repository_root / "tools" / "msa_heavy_slot.py"
    slot_command = [
        sys.executable,
        "-B",
        str(slot_tool),
        "run",
        "--label",
        label,
        "--wait-forever",
        "--",
        *command,
    ]
    try:
        os.execvpe(sys.executable, slot_command, environment.copy())
    except OSError as exc:
        print(
            f"WARNING: could not start heavy-slot wrapper: {exc}; refusing to start heavy work",
            file=sys.stderr,
            flush=True,
        )
        return 75
    return 0
