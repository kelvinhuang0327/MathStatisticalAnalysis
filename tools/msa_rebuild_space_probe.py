"""Offline phase measurements for a rebuild, with no database or content reads.

At stable boundaries call sample_phase with the same absolute file paths in trusted
directories. Keep the first sample as the clone baseline. For example::

    files = [("delta", delta), ("clone", clone), ("temp", spill)]
    start = sample_phase("prepared", 1, files)
    end = sample_phase("committed", 2, files)
    print(summarize([start, end], final_delta=True).to_json())

D is the delta file length (final only when explicitly confirmed). G is the
nonnegative increase in clone private bytes. J counts extra observed private bytes
once. D+G+J is a planning measure, not free-space loss or a launch decision.
"""

from __future__ import annotations

import json
import stat
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Literal

from tools.msa_space_snapshot import private_size_for_path

type Role = Literal["delta", "clone", "temp"]
type Identity = tuple[int, int, int | None]
_GIB = 1 << 30


@dataclass(frozen=True)
class Reading:
    path: str
    roles: tuple[str, ...]
    identity: Identity | None = None
    logical_bytes: int | None = None
    allocated_bytes: int | None = None
    private_bytes: int | None = None
    issue: str | None = None


@dataclass(frozen=True)
class Sample:
    phase: str
    time_ns: int
    files: tuple[Reading, ...]


def _metadata(path: Path, roles: tuple[str, ...]) -> tuple[Reading, tuple[int, int] | None]:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return Reading(str(path), roles, issue="ABSENT"), None
    except OSError as error:
        return Reading(str(path), roles, issue=type(error).__name__), None
    if not stat.S_ISREG(info.st_mode):
        reason = "SYMLINK" if stat.S_ISLNK(info.st_mode) else "NOT_REGULAR"
        return Reading(str(path), roles, issue=reason), None
    return (
        Reading(
            str(path),
            roles,
            (info.st_dev, info.st_ino, getattr(info, "st_birthtime_ns", None)),
            info.st_size,
            info.st_blocks * 512,
        ),
        (info.st_mtime_ns, info.st_ctime_ns),
    )


def sample_phase(
    phase: str,
    time_ns: int,
    files: Iterable[tuple[Role, Path]],
    *,
    private_size: Callable[[Path], int | None] = private_size_for_path,
) -> Sample:
    """Bracket the whole private measurement pass with two metadata snapshots."""
    if not phase.strip() or time_ns < 0:
        raise ValueError("expected a phase name and a nonnegative timestamp")
    scope: dict[Path, set[str]] = defaultdict(set)
    for role, path in files:
        if not path.is_absolute() or ".." in path.parts or role not in ("delta", "clone", "temp"):
            raise ValueError("expected an absolute file path and a delta, clone or temp role")
        scope[path].add(role)
        if role in ("delta", "clone"):
            for suffix in ("journal", "wal", "shm"):
                scope[Path(f"{path}-{suffix}")].add(suffix)
    before = {p: _metadata(p, tuple(sorted(scope[p]))) for p in sorted(scope)}
    # Private allocation can change without a file length or mtime change,
    # e.g. when another clone stops sharing a block. Check it twice too.
    representatives = {file.identity: path for path, (file, _) in before.items() if file.identity}

    def measure(path: Path) -> tuple[int | None, str | None]:
        try:
            size = private_size(path)
        except OSError as error:
            return None, f"PRIVATE_{type(error).__name__}"
        if size is None or size < 0:
            return None, "INVALID_PRIVATE_SIZE"
        return size, None

    sizes = {key: measure(path) for key, path in representatives.items()}
    for key, path in representatives.items():
        if sizes[key] != measure(path):
            sizes[key] = (None, "PRIVATE_CHANGED_DURING_SAMPLE")

    readings: list[Reading] = []
    for path, (file, stamp) in before.items():
        if _metadata(path, file.roles) != (file, stamp):
            readings.append(Reading(file.path, file.roles, issue="CHANGED_DURING_SAMPLE"))
        elif file.identity is None:
            readings.append(file)
        else:
            size, issue = sizes[file.identity]
            readings.append(replace(file, private_bytes=size, issue=issue))
    return Sample(phase, time_ns, tuple(readings))


def planning_gib(d_bytes: int | None, g_bytes: int | None) -> int | None:
    """R8P integer ceiling. J is deliberately outside this calculation."""
    if d_bytes is None or g_bytes is None:
        return None
    if d_bytes < 0 or g_bytes < 0:
        raise ValueError("negative size")
    denominator = 10 * _GIB
    return max(16, (13 * (d_bytes + g_bytes) + denominator - 1) // denominator)


@dataclass(frozen=True)
class Components:
    delta_bytes: int | None
    clone_private_bytes: int | None
    clone_growth_bytes: int | None
    extra_private_bytes: int | None
    total_bytes: int | None


@dataclass(frozen=True)
class Phase:
    sample: Sample
    observed: Components
    change: Components | None
    overlaps: tuple[tuple[str, ...], ...]
    replaced: tuple[str, ...]
    primary_continuity: tuple[PrimaryContinuity, ...]
    journal_private_bytes: int | None
    observed_lower_bound_bytes: int | None
    sidecar_replaced: tuple[str, ...] = ()


@dataclass(frozen=True)
class PrimaryContinuity:
    role: str
    path: str
    status: str
    reason: str | None = None
    broken_at_phase: str | None = None


@dataclass(frozen=True)
class Report:
    phases: tuple[Phase, ...]
    observed_peak_lower_bound_bytes: int | None
    extra_peak_lower_bound_bytes: int | None
    journal_peak_lower_bound_bytes: int | None
    final_delta_bytes: int | None
    n_gib: int | None
    n_plus_4_gib: int | None
    journal_peak_bytes: None = None
    extra_peak_bytes: None = None
    startup: str = "UNKNOWN"

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"), allow_nan=False)


def _sum(values: Iterable[int | None]) -> int | None:
    total = None
    for value in values:
        if value is None:
            return None
        total = (total or 0) + value
    return total


def _diff(current: int | None, previous: int | None) -> int | None:
    return None if current is None or previous is None else current - previous


def _primary_continuity(history: Sequence[Sample]) -> tuple[PrimaryContinuity, ...]:
    """Keep a primary file's identity gap visible for the rest of the window."""
    if not history:
        return ()
    continuity: list[PrimaryContinuity] = []
    baseline = history[0]
    for first in baseline.files:
        for role in ("delta", "clone"):
            if role not in first.roles:
                continue
            expected = first.identity
            initial_delta_absence = role == "delta" and first.issue == "ABSENT"
            if expected is None and not initial_delta_absence:
                continuity.append(
                    PrimaryContinuity(
                        role,
                        first.path,
                        "BASELINE_IDENTITY_UNAVAILABLE",
                        first.issue or "IDENTITY_UNAVAILABLE",
                        baseline.phase,
                    )
                )
                continue

            broken: PrimaryContinuity | None = None
            for sample in history[1:]:
                current = next((item for item in sample.files if item.path == first.path), None)
                if current is None:
                    broken = PrimaryContinuity(
                        role,
                        first.path,
                        "BROKEN_IDENTITY_UNAVAILABLE",
                        "MISSING_READING",
                        sample.phase,
                    )
                    break
                if current.identity is None:
                    if initial_delta_absence and expected is None and current.issue == "ABSENT":
                        continue
                    status = (
                        "BROKEN_IDENTITY_MISSING"
                        if current.issue == "ABSENT"
                        else "BROKEN_IDENTITY_UNAVAILABLE"
                    )
                    broken = PrimaryContinuity(
                        role,
                        first.path,
                        status,
                        current.issue or "IDENTITY_UNAVAILABLE",
                        sample.phase,
                    )
                    break
                if expected is None:
                    # The documented delta contract permits the primary delta
                    # not to exist at baseline; its first readable identity starts
                    # the continuous interval.
                    expected = current.identity
                elif current.identity != expected:
                    broken = PrimaryContinuity(
                        role,
                        first.path,
                        "BROKEN_IDENTITY_REPLACED",
                        "IDENTITY_CHANGED",
                        sample.phase,
                    )
                    break

            if broken is not None:
                continuity.append(broken)
            elif initial_delta_absence:
                status = (
                    "INITIAL_DELTA_ABSENT_ALLOWED"
                    if expected is None
                    else "CONTINUOUS_AFTER_INITIAL_ABSENCE"
                )
                continuity.append(PrimaryContinuity(role, first.path, status))
            else:
                continuity.append(PrimaryContinuity(role, first.path, "CONTINUOUS"))
    return tuple(continuity)


def _observe(
    sample: Sample,
    baseline: Sample,
    previous: Phase | None,
    baseline_private: int | None,
    history: Sequence[Sample],
) -> Phase:
    # A repeated path has a single reading with multiple roles. Group hard links
    # before charging anything, including links from sidecars to primary files.
    groups: dict[Identity | str, list[Reading]] = defaultdict(list)
    replaced: list[str] = []
    sidecar_replaced: list[str] = []
    invalid_scope: set[str] = set()
    previous_files = previous.sample.files if previous else baseline.files
    for file, first, last in zip(sample.files, baseline.files, previous_files, strict=True):
        if (file.path, file.roles) != (first.path, first.roles):
            raise ValueError("file scope changed")
        groups[file.identity or file.path].append(file)
        if file.identity and any(
            old.identity and old.identity != file.identity for old in (first, last)
        ):
            replaced.append(file.path)
        if (
            set(file.roles) & {"journal", "wal", "shm", "temp"}
            and file.identity
            and last.identity
            and file.identity != last.identity
        ):
            sidecar_replaced.append(file.path)

    delta: list[int | None] = []
    clone: list[int | None] = []
    extra: list[int | None] = []
    journal: list[int | None] = []
    overlaps: list[tuple[str, ...]] = []
    for aliases in groups.values():
        file = aliases[0]
        roles = {role for alias in aliases for role in alias.roles}
        if len(aliases) > 1 or len(roles) > 1:
            overlaps.append(tuple(alias.path for alias in aliases))
        primary = roles & {"delta", "clone"}
        if len(primary) > 1:
            invalid_scope.update(primary)
        if "delta" in primary:
            delta.append(file.logical_bytes)
        elif "clone" in primary:
            clone.append(file.private_bytes)
        elif file.issue != "ABSENT" or "temp" in roles:
            # Absent SQLite siblings are not observed zero-byte files. Errors
            # and missing caller-declared temp files invalidate the subtotal.
            extra.append(file.private_bytes)
        if "journal" in roles and file.issue != "ABSENT":
            journal.append(file.private_bytes)

    d = None if "delta" in invalid_scope else _sum(delta)
    private = None if "clone" in invalid_scope else _sum(clone)
    continuity = _primary_continuity(history)
    lost_roles = {
        item.role
        for item in continuity
        if item.status.startswith("BROKEN_") or item.status == "BASELINE_IDENTITY_UNAVAILABLE"
    }
    base = previous and previous.observed
    growth = (
        None if "clone" in lost_roles else _diff(private, baseline_private if previous else private)
    )
    g = None if growth is None else max(0, growth)
    j = _sum(extra)
    total = None if lost_roles else _sum((d, g, j))
    observed = Components(d, private, g, j, total)
    change = None
    if base is not None:
        change = Components(
            None if "delta" in lost_roles else _diff(d, base.delta_bytes),
            None if "clone" in lost_roles else _diff(private, base.clone_private_bytes),
            None if "clone" in lost_roles else _diff(g, base.clone_growth_bytes),
            None if sidecar_replaced else _diff(j, base.extra_private_bytes),
            None if sidecar_replaced or lost_roles else _diff(total, base.total_bytes),
        )
    # Even when no journal was observable, a measured D+G is a lower
    # bound on the combined footprint. Keep the incomplete total null.
    known_extra = [v for v in extra if v is not None]
    lower_parts = [v for v in (d, g) if v is not None]
    if known_extra:
        lower_parts.append(sum(known_extra))
    lower = sum(lower_parts) if lower_parts else None
    return Phase(
        sample,
        observed,
        change,
        tuple(overlaps),
        tuple(replaced),
        continuity,
        _sum(journal),
        lower,
        tuple(sidecar_replaced),
    )


def summarize(samples: Sequence[Sample], *, final_delta: bool = False) -> Report:
    """Compare strictly ordered phases. No interpolation or sum of separate peaks."""
    phases: list[Phase] = []
    for sample in samples:
        previous = phases[-1] if phases else None
        if previous and sample.time_ns <= previous.sample.time_ns:
            raise ValueError("timestamps must increase")
        baseline_private = phases[0].observed.clone_private_bytes if phases else None
        history = samples[: len(phases) + 1]
        phases.append(_observe(sample, samples[0], previous, baseline_private, history))

    def peak(values: Iterable[int | None]) -> int | None:
        # Only positive observations establish a useful peak lower bound.
        return max((v for v in values if v is not None and v > 0), default=None)

    d = phases[-1].observed.delta_bytes if phases and final_delta else None
    g = phases[-1].observed.clone_growth_bytes if len(phases) >= 2 else None
    allowed_continuity = {
        "CONTINUOUS",
        "INITIAL_DELTA_ABSENT_ALLOWED",
        "CONTINUOUS_AFTER_INITIAL_ABSENCE",
    }
    continuity_ok = bool(phases) and all(
        item.status in allowed_continuity for item in phases[-1].primary_continuity
    )
    n = planning_gib(d, g) if continuity_ok else None
    return Report(
        tuple(phases),
        peak(p.observed_lower_bound_bytes for p in phases),
        peak(p.observed.extra_private_bytes for p in phases),
        peak(p.journal_private_bytes for p in phases),
        d,
        n,
        None if n is None else n + 4,
    )
