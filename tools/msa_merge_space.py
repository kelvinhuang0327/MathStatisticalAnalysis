"""Disk space that importing a replay stage needs, from measured APFS peaks (ISP2).

The previous gate, ``stage * 2 + 2 GiB``, was about half of the real write peak.
The write of an import costs three things on an APFS clone-backed target:

* growth: the database file grows by about the stage size;
* rewrite: existing pages change and stop being shared with the backup clone;
* journal: the rollback journal holds one more copy of every rewritten page.

The preview runs on a disposable clone with the journal off, so it needs growth
plus rewrite only. The journal size is inferred from the rewrite, not measured.
"""

from __future__ import annotations

import io
import math
import os
import sqlite3
import sys
import time
from collections.abc import Callable, Generator, Sequence
from contextlib import closing, contextmanager, redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

from tools import msa_space_lease
from tools.msa_merge_safety import GIB

# Additive rewrite estimate per 1,000 units, fitted to the three measured
# APFS private-size peaks from 2026-12-24. Slightly rounded-up coefficients
# keep all three measured peaks covered: D127 5.25, L8G5 1.80, UNI5 4.65 GiB.
REWRITE_GIB_PER_1000_CELLS = 0.0156
REWRITE_GIB_PER_1000_TICKETS = 0.00130
MARGIN_BYTES = GIB
# The space lease also limits how many heavy tasks run at once. An import is
# gated on space only, so that limit is set out of the way.
_NO_SLOT_LIMIT = 1_000_000
_LEASE_ROOT_ENV = "MSA_SPACE_LEASE_ROOT"


class SpaceEstimateError(ValueError):
    """The requirement cannot be computed, so the import is refused."""


class _LiveOutput:
    """Write lease wait progress directly to the caller's output stream."""

    def __init__(self, destination: TextIO) -> None:
        self._destination = destination

    def write(self, value: str) -> int:
        written = self._destination.write(value)
        self._destination.flush()
        return written

    def flush(self) -> None:
        self._destination.flush()


@dataclass(frozen=True)
class SpaceEstimate:
    stage_bytes: int
    cells: int
    tickets: int
    floor_bytes: int
    growth_bytes: int
    rewrite_bytes: int
    promote_preview: bool = False

    @property
    def journal_bytes(self) -> int:
        return 0 if self.promote_preview else self.rewrite_bytes

    @property
    def preview_peak_bytes(self) -> int:
        return self.growth_bytes + self.rewrite_bytes

    @property
    def write_peak_bytes(self) -> int:
        return self.preview_peak_bytes + self.journal_bytes

    @property
    def required_bytes(self) -> int:
        measured = max(self.preview_peak_bytes, self.write_peak_bytes) + MARGIN_BYTES
        return max(measured, self.floor_bytes)


def estimate_space(
    stage_bytes: int,
    cells: int,
    tickets: int,
    *,
    floor_bytes: int,
    target_bytes: int | None = None,
    promote_preview: bool = False,
) -> SpaceEstimate:
    """``floor_bytes`` is the previous formula; the result is never below it."""
    if min(stage_bytes, cells, tickets, floor_bytes) < 0:
        raise SpaceEstimateError("space estimate inputs must not be negative")
    rewrite = math.ceil(
        (
            cells * REWRITE_GIB_PER_1000_CELLS
            + tickets * REWRITE_GIB_PER_1000_TICKETS
        )
        * GIB
        / 1000
    )
    if target_bytes is not None:
        rewrite = min(rewrite, target_bytes)  # no more old pages than the target has
    return SpaceEstimate(
        stage_bytes, cells, tickets, floor_bytes, stage_bytes, rewrite, promote_preview
    )


def read_stage_counts(source: Path) -> tuple[int, int]:
    """Cell and ticket counts of a stage database, or refuse."""
    try:
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as connection:
            cells = connection.execute("SELECT COUNT(*) FROM replay_backfill_cells").fetchone()
            tickets = connection.execute("SELECT COUNT(*) FROM replay_backfill_tickets").fetchone()
        return int(cells[0]), int(tickets[0])
    except (OSError, sqlite3.Error, TypeError, ValueError) as exc:
        raise SpaceEstimateError(
            f"cannot read the stage cell and ticket counts, refusing to import: {exc}"
        ) from exc


def estimate_stage(
    source: Path, target: Path, *, floor_bytes: int, promote_preview: bool = False
) -> SpaceEstimate:
    cells, tickets = read_stage_counts(source)
    return estimate_space(
        source.stat().st_size,
        cells,
        tickets,
        floor_bytes=floor_bytes,
        target_bytes=target.stat().st_size,
        promote_preview=promote_preview,
    )


def lease_root(project_root: Path) -> Path:
    override = os.environ.get(_LEASE_ROOT_ENV)
    if override:
        return Path(override)
    return project_root / ".task-data" / "_scratch" / "space-leases"


def reserved_by_others(
    root: Path, available_bytes: int, *, own_code: str | None = None
) -> tuple[int, list[str]]:
    """Unused reservations of other tasks, and one line for each of them."""
    try:
        leases = [lease for lease in _read_lease_snapshot(root) if lease["code"] != own_code]
        now = msa_space_lease._now_taipei()  # pyright: ignore[reportPrivateUsage]
        states = msa_space_lease._lease_states(leases, now, root)  # pyright: ignore[reportPrivateUsage]
        active = [lease for lease, state in states if state.counted]
        decision = msa_space_lease._reservation_decision(  # pyright: ignore[reportPrivateUsage]
            active, available_bytes, 0, _NO_SLOT_LIMIT
        )
        if decision.reserved_bytes is None:
            raise ValueError("reservation total overflowed")
    except (OSError, ValueError, RuntimeError, OverflowError) as exc:
        raise SpaceEstimateError(
            f"cannot read other space reservations, refusing to import: {exc}"
        ) from exc
    holders = [
        f"RESERVED_BY {lease['code']} need_gib={lease['need_gib']} expires_at={lease['expires_at']}"
        for lease in active
    ]
    return decision.reserved_bytes, holders


def _own_used_bytes(root: Path, own_code: str | None) -> int:
    if own_code is None:
        return 0
    try:
        own = next(
            (lease for lease in _read_lease_snapshot(root) if lease["code"] == own_code),
            None,
        )
        return msa_space_lease._lease_used_bytes(own) if own is not None else 0  # pyright: ignore[reportPrivateUsage]
    except (OSError, ValueError, RuntimeError, OverflowError) as exc:
        raise SpaceEstimateError(
            f"cannot read this import's used-space paths, refusing to import: {exc}"
        ) from exc


def _read_lease_snapshot(root: Path) -> list[msa_space_lease.Lease]:
    """Read without taking the lease lock; another task may write between reads."""
    for _ in range(4):
        try:
            return msa_space_lease._read_preview_snapshot(root)  # pyright: ignore[reportPrivateUsage]
        except RuntimeError:  # the directory changed while it was being read
            time.sleep(0.05)
    return msa_space_lease._read_preview_snapshot(root)  # pyright: ignore[reportPrivateUsage]


def _gib(value: int) -> str:
    return f"{value / GIB:.2f} GiB"


def require_space(
    estimate: SpaceEstimate,
    available_bytes: int,
    root: Path,
    *,
    label: str,
    own_code: str | None = None,
) -> str:
    """Return the report line, or raise when the measured peak does not fit."""
    reserved, holders = reserved_by_others(root, available_bytes, own_code=own_code)
    own_used = _own_used_bytes(root, own_code)
    remaining_required = max(0, estimate.required_bytes - own_used)
    short = max(0, remaining_required - (available_bytes - reserved))
    report = (
        f"Space estimate: cells {estimate.cells}, tickets {estimate.tickets}; "
        f"growth {_gib(estimate.growth_bytes)}; rewrite {_gib(estimate.rewrite_bytes)}; "
        f"journal {_gib(estimate.journal_bytes)} (inferred); margin {_gib(MARGIN_BYTES)}; "
        f"preview peak {_gib(estimate.preview_peak_bytes)}; "
        f"write peak {_gib(estimate.write_peak_bytes)}; "
        f"required {estimate.required_bytes} bytes ({_gib(estimate.required_bytes)}); "
        + (
            f"already used by this import {own_used} bytes; remaining requirement "
            f"{remaining_required} bytes; "
            if own_code is not None
            else ""
        )
        +
        f"available {available_bytes} bytes; reserved by others {reserved} bytes; "
        f"short {short} bytes ({_gib(short)})"
    )
    if short:
        raise SpaceEstimateError("\n".join([f"insufficient space for {label}: {report}", *holders]))
    return report


def _run_lease_command(root: Path, argv: list[str]) -> tuple[int, str]:
    previous = os.environ.get(_LEASE_ROOT_ENV)
    os.environ[_LEASE_ROOT_ENV] = str(root)
    output = io.StringIO()
    try:
        destination = _LiveOutput(sys.stdout) if argv and argv[0] == "wait" else output
        with redirect_stdout(destination):  # type: ignore[arg-type]
            code = msa_space_lease.main(argv)
    finally:
        if previous is None:
            del os.environ[_LEASE_ROOT_ENV]
        else:
            os.environ[_LEASE_ROOT_ENV] = previous
    return code, output.getvalue().strip()


def _lease_need_gib(estimate: SpaceEstimate) -> float:
    return math.ceil(estimate.required_bytes / GIB * 1000) / 1000


def _wait_command(
    estimate: SpaceEstimate,
    root: Path,
    code: str,
    paths: Sequence[Path],
) -> tuple[int, str]:
    arguments = [
        "wait",
        "--code",
        code,
        "--need-gib",
        str(_lease_need_gib(estimate)),
        "--floor-gib",
        "4",
        "--max-minutes",
        "60",
        "--poll-seconds",
        "60",
        "--report-seconds",
        "60",
    ]
    for path in paths:
        arguments.extend(("--path", str(path)))
    return _run_lease_command(root, arguments)


def ensure_import_space(
    estimate: SpaceEstimate,
    root: Path,
    *,
    label: str,
    own_code: str,
    available_bytes: Callable[[], int],
    preview_passed: bool,
    paths: Sequence[Path] = (),
    wait_if_insufficient: bool = True,
) -> str:
    """Wait for capacity when allowed; otherwise fail closed on a shortfall."""
    try:
        return require_space(
            estimate,
            available_bytes(),
            root,
            label=label,
            own_code=own_code,
        )
    except SpaceEstimateError as exc:
        if not str(exc).startswith("insufficient space for "):
            raise
        if not wait_if_insufficient:
            prefix = "預覽已通過，只差空間；" if preview_passed else "預覽尚未完成；"  # noqa: RUF001
            raise SpaceEstimateError(
                f"{prefix}容量重新檢查不足，停止匯入，不等待或重試：{exc}"  # noqa: RUF001
            ) from exc
        print(f"SPACE_WAIT {exc}", flush=True)
    status, output = _wait_command(estimate, root, own_code, paths)
    if output:
        print(output, flush=True)
    if status != 0:
        prefix = "預覽已通過，只差空間；" if preview_passed else "預覽尚未完成；"  # noqa: RUF001
        detail = output or f"wait exited with status {status}"
        raise SpaceEstimateError(f"{prefix}等待空間逾時或中止：{detail}")  # noqa: RUF001
    return require_space(
        estimate,
        available_bytes(),
        root,
        label=label,
        own_code=own_code,
    )


@contextmanager
def import_space_lease(
    estimate: SpaceEstimate,
    root: Path,
    *,
    paths: Sequence[Path] = (),
    wait_on_capacity: bool = False,
) -> Generator[str]:
    """Reserve the requirement for the write; yield the lease code.

    The lease carries this process id, so it stops counting if the process is
    killed. It is released on success, failure and interrupt.
    """
    code = f"msa-merge-import-{os.getpid()}"
    need_gib = _lease_need_gib(estimate)
    arguments = [
        "acquire",
        "--code",
        code,
        "--need-gib",
        str(need_gib),
        "--pid",
        str(os.getpid()),
        "--max-heavy",
        str(_NO_SLOT_LIMIT),
    ]
    for path in paths:
        arguments.extend(("--path", str(path)))
    status, output = _run_lease_command(root, arguments)
    acquired = status == 0
    try:
        if status == 4 and wait_on_capacity:
            if output:
                print(output, flush=True)
            wait_status, wait_output = _wait_command(estimate, root, code, paths)
            if wait_output:
                print(wait_output, flush=True)
            if wait_status != 0:
                raise SpaceEstimateError(
                    f"cannot reserve {need_gib} GiB for the import; preview has not started: "
                    f"{wait_output or f'wait exited with status {wait_status}'}"
                )
            acquired = True
        elif status != 0:
            raise SpaceEstimateError(f"cannot reserve {need_gib} GiB for the import:\n{output}")
        elif output:
            print(output, flush=True)
        yield code
    finally:
        if acquired:
            print(_run_lease_command(root, ["release", "--code", code])[1])


def completion_note(estimate: SpaceEstimate, backup: Path) -> str:
    return (
        f"Space kept after import: about {_gib(estimate.preview_peak_bytes)} "
        f"(growth {_gib(estimate.growth_bytes)}, which stays, plus "
        f"{_gib(estimate.rewrite_bytes)} of old pages held by the backup). "
        f"Retiring {backup} releases about {_gib(estimate.rewrite_bytes)} "
        "(tools/msa_backup_retention.py; other clones sharing those pages also hold them)."
    )
