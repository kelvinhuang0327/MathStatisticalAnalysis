"""Local CLI hooks for dispatching expensive commands through the shared slot."""

from __future__ import annotations

import os
import sys
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path

_HELD_ENVIRONMENT_VARIABLE = "MSA_HEAVY_SLOT_HELD"
_ATTEMPTED_ENVIRONMENT_VARIABLE = "MSA_HEAVY_SLOT_ATTEMPTED"
_REQUIRE_FREE_GIB_VARIABLE = "MSA_HEAVY_SLOT_REQUIRE_FREE_GIB"
_SPACE_FAILURE_CODE_VARIABLE = "MSA_HEAVY_SLOT_SPACE_FAILURE_CODE"


def _ci_enabled(environment: Mapping[str, str]) -> bool:
    return environment.get("CI", "").strip().casefold() not in ("", "0", "false", "no", "off")


@contextmanager
def require_space_before_queue(
    minimum_gib: float, failure_code: int
) -> Generator[None]:
    """Attach one preflight and wait-time free-space requirement to the next dispatch."""
    previous_minimum = os.environ.get(_REQUIRE_FREE_GIB_VARIABLE)
    previous_failure = os.environ.get(_SPACE_FAILURE_CODE_VARIABLE)
    os.environ[_REQUIRE_FREE_GIB_VARIABLE] = str(minimum_gib)
    os.environ[_SPACE_FAILURE_CODE_VARIABLE] = str(failure_code)
    try:
        yield
    finally:
        if previous_minimum is None:
            os.environ.pop(_REQUIRE_FREE_GIB_VARIABLE, None)
        else:
            os.environ[_REQUIRE_FREE_GIB_VARIABLE] = previous_minimum
        if previous_failure is None:
            os.environ.pop(_SPACE_FAILURE_CODE_VARIABLE, None)
        else:
            os.environ[_SPACE_FAILURE_CODE_VARIABLE] = previous_failure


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
    raw_minimum = environment.get(_REQUIRE_FREE_GIB_VARIABLE)
    raw_failure_code = environment.get(_SPACE_FAILURE_CODE_VARIABLE, "75")
    minimum_gib: float | None = None
    failure_code = 75
    try:
        if raw_minimum is not None:
            minimum_gib = float(raw_minimum)
            failure_code = int(raw_failure_code)
            if minimum_gib < 0 or failure_code < 0:
                raise ValueError("space preflight values must be non-negative")
    except ValueError as exc:
        print(f"invalid heavy-slot space precondition: {exc}", file=sys.stderr)
        return 64
    if minimum_gib is not None:
        if str(repository_root) not in sys.path:
            sys.path.insert(0, str(repository_root))
        from tools.msa_heavy_conditions import ConditionChecker, project_main_root

        main_root = project_main_root(repository_root)
        checker = ConditionChecker(
            {"free_gib": minimum_gib},
            project_root=repository_root,
            jobs_root=main_root / ".task-data" / "_scratch" / "heavy-jobs",
            cwd=Path.cwd(),
            environment=environment,
            task_id=label,
        )
        result = checker.check(force_space=True)
        if not result.satisfied:
            print(
                f"SPACE_PRECHECK_FAILED label={label}: " + "; ".join(result.missing),
                file=sys.stderr,
                flush=True,
            )
            return failure_code
    slot_tool = repository_root / "tools" / "msa_heavy_slot.py"
    slot_command = [
        sys.executable,
        "-B",
        str(slot_tool),
        "run",
        "--label",
        label,
        "--wait-forever",
    ]
    if minimum_gib is not None:
        slot_command.extend(["--require-free-gib", str(minimum_gib)])
    slot_command.extend(["--", *command])
    slot_environment = environment.copy()
    slot_environment.pop(_REQUIRE_FREE_GIB_VARIABLE, None)
    slot_environment.pop(_SPACE_FAILURE_CODE_VARIABLE, None)
    try:
        os.execvpe(sys.executable, slot_command, slot_environment)
    except OSError as exc:
        print(
            f"WARNING: could not start heavy-slot wrapper: {exc}; refusing to start heavy work",
            file=sys.stderr,
            flush=True,
        )
        return 75
    return 0
