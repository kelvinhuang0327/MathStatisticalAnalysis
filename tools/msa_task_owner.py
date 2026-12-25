"""Resolve task ownership by exact run code or a unique output-root path."""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Literal, cast
from zoneinfo import ZoneInfo

try:
    from . import msa_run_guard
except ImportError:  # imported as a script from tools/
    import msa_run_guard  # type: ignore[no-redef]

_TAIPEI = ZoneInfo("Asia/Taipei")
OwnerMatchMethod = Literal["code", "output_root_path", "none", "ambiguous", "unreadable"]


@dataclass(frozen=True, slots=True)
class TaskRegistration:
    code: str
    output_root: Path | None
    owner: dict[str, object]
    owner_paths: tuple[Path, ...]


@dataclass(frozen=True, slots=True)
class RegistrationSnapshot:
    roots: tuple[Path, ...]
    tasks: tuple[TaskRegistration, ...]
    continued_codes: frozenset[str] | None
    errors: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class OwnerMatch:
    method: OwnerMatchMethod
    task: TaskRegistration | None = None
    reason: str | None = None
    candidate_codes: tuple[str, ...] = ()


def registration_roots(
    scratch_root: Path, now: datetime, *, days: int | None = 7
) -> tuple[Path, ...]:
    """Return day roots used by run-guard, newest first."""
    today = now.astimezone(_TAIPEI).date()
    if days is None:
        found: list[tuple[date, Path]] = []
        try:
            entries = tuple(scratch_root.iterdir())
        except FileNotFoundError:
            return ()
        except OSError:
            return (scratch_root,)
        for entry in entries:
            if not entry.name.startswith("run-guard-"):
                continue
            raw_day = entry.name.removeprefix("run-guard-")
            parsed: date | None = None
            for pattern in ("%Y%m%d", "%Y-%m-%d"):
                try:
                    parsed = datetime.strptime(raw_day, pattern).date()
                    break
                except ValueError:
                    continue
            if parsed is not None and parsed <= today:
                found.append((parsed, entry))
        ordered = sorted(found, key=lambda item: (item[0], item[1].name), reverse=True)
        return tuple(path for _, path in ordered)

    if days < 1:
        raise ValueError("days must be positive or None")
    roots: list[Path] = []
    for days_ago in range(days):
        day = today - timedelta(days=days_ago)
        roots.extend(
            (
                scratch_root / f"run-guard-{day:%Y%m%d}",
                scratch_root / f"run-guard-{day:%Y-%m-%d}",
            )
        )
    return tuple(roots)


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_constant(value: str) -> object:
    raise ValueError(f"invalid JSON constant: {value}")


def _absolute_path(value: object, *, label: str) -> Path | None:
    if not isinstance(value, str) or not value or "\x00" in value:
        return None
    raw = Path(value)
    if not raw.is_absolute() or ".." in raw.parts:
        raise ValueError(f"{label} must be an absolute path without '..'")
    return Path(os.path.abspath(os.fspath(raw)))


def _owner_identity(owner: dict[str, object], output_root: Path | None) -> tuple[str | None, ...]:
    fields = ("created_at", "branch", "continued_from", "goal_normalized", "goal")
    identity: list[str | None] = [str(owner["code"])]
    identity.append(str(output_root) if output_root is not None else None)
    for field in fields:
        value = owner.get(field)
        identity.append(value if isinstance(value, str) else None)
    return tuple(identity)


def load_registration_snapshot(roots: tuple[Path, ...] | list[Path]) -> RegistrationSnapshot:
    """Read and validate registrations once for lease/holder matching."""
    root_tuple = tuple(roots)
    try:
        owner_paths, unknown_path = msa_run_guard._continuation_owner_paths(  # pyright: ignore[reportPrivateUsage]
            list(root_tuple)
        )
    except (OSError, RuntimeError, ValueError, OverflowError) as exc:
        return RegistrationSnapshot(root_tuple, (), None, (f"registration scan failed: {exc}",))
    if unknown_path is not None:
        return RegistrationSnapshot(
            root_tuple, (), None, (f"registration path cannot be read safely: {unknown_path}",)
        )

    groups: dict[tuple[str | None, ...], list[tuple[Path, dict[str, object], Path | None]]] = {}
    errors: list[str] = []
    continued: set[str] = set()
    for owner_path in owner_paths:
        try:
            raw: object = json.loads(
                (owner_path / "owner.json").read_text(encoding="utf-8"),
                object_pairs_hook=_unique_object,
                parse_constant=_reject_constant,
            )
        except (OSError, UnicodeError, ValueError, RecursionError) as exc:
            errors.append(f"registration cannot be read: {owner_path / 'owner.json'}: {exc}")
            continue
        if not isinstance(raw, dict):
            errors.append(f"registration is not a JSON object: {owner_path / 'owner.json'}")
            continue
        owner = cast(dict[str, object], json.loads(json.dumps(raw, ensure_ascii=False)))
        code = owner.get("code")
        if (
            not isinstance(code, str)
            or not code
            or code in {".", ".."}
            or "\x00" in code
            or os.sep in code
            or (os.altsep is not None and os.altsep in code)
        ):
            errors.append(f"registration has an invalid code: {owner_path / 'owner.json'}")
            continue
        output_root: Path | None = None
        if "output_root_path" in owner:
            output_value = owner.get("output_root_path")
            if output_value not in (None, ""):
                if not isinstance(output_value, str):
                    errors.append(
                        f"registration has an invalid output root: {owner_path / 'owner.json'}"
                    )
                    continue
                try:
                    output_root = _absolute_path(output_value, label="output_root_path")
                except ValueError as exc:
                    errors.append(
                        f"registration has an invalid output root: "
                        f"{owner_path / 'owner.json'}: {exc}"
                    )
                    continue
                if output_root is None:
                    errors.append(
                        f"registration has an invalid output root: "
                        f"{owner_path / 'owner.json'}: output_root_path must be absolute"
                    )
                    continue
        continued_from = owner.get("continued_from")
        if continued_from is not None and not isinstance(continued_from, str):
            errors.append(
                f"registration has an invalid continuation code: {owner_path / 'owner.json'}"
            )
            continue
        if continued_from:
            try:
                released = msa_run_guard._entry_is_released(  # pyright: ignore[reportPrivateUsage]
                    owner_path, list(root_tuple)
                )
            except (OSError, RuntimeError, ValueError, OverflowError) as exc:
                errors.append(f"registration release state cannot be read: {owner_path}: {exc}")
                continue
            if not released:
                continued.add(continued_from)
        identity = _owner_identity(owner, output_root)
        groups.setdefault(identity, []).append((owner_path, owner, output_root))

    if errors:
        return RegistrationSnapshot(root_tuple, (), None, tuple(errors))

    tasks: list[TaskRegistration] = []
    for members in groups.values():
        first_path, first_owner, output_root = members[0]
        del first_path
        task_code = str(first_owner["code"])
        task_paths = tuple(sorted({path for path, _, _ in members}))
        tasks.append(TaskRegistration(task_code, output_root, first_owner, task_paths))
    tasks.sort(key=lambda task: (task.code, str(task.output_root or ""), str(task.owner_paths[0])))
    return RegistrationSnapshot(root_tuple, tuple(tasks), frozenset(continued))


def resolve_owner(
    snapshot: RegistrationSnapshot,
    requested_code: str,
    resource_paths: Sequence[str | Path] = (),
) -> OwnerMatch:
    """Match exact code first, then a resource path inside one task output root."""
    if snapshot.errors or snapshot.continued_codes is None:
        detail = snapshot.errors[0] if snapshot.errors else "registration state is unavailable"
        return OwnerMatch("unreadable", reason=detail)

    exact = [task for task in snapshot.tasks if task.code == requested_code]
    if len(exact) == 1:
        return OwnerMatch("code", exact[0])
    if len(exact) > 1:
        return OwnerMatch(
            "ambiguous",
            reason="multiple task registrations share the exact code",
            candidate_codes=tuple(sorted({task.code for task in exact})),
        )

    normalized_resources: list[Path] = []
    for value in resource_paths:
        try:
            candidate = _absolute_path(os.fspath(value), label="resource path")
        except (TypeError, ValueError):
            continue
        if candidate is not None:
            normalized_resources.append(candidate)

    matches: list[TaskRegistration] = []
    for task in snapshot.tasks:
        output_root = task.output_root
        if output_root is None:
            continue
        for resource in normalized_resources:
            if resource == output_root or output_root in resource.parents:
                matches.append(task)
                break
    if len(matches) == 1:
        return OwnerMatch("output_root_path", matches[0])
    if len(matches) > 1:
        return OwnerMatch(
            "ambiguous",
            reason="resource path is inside more than one task output root",
            candidate_codes=tuple(sorted({task.code for task in matches})),
        )
    return OwnerMatch("none", reason="no task registration matched the identifier or path")


def mismatch_warning(match: OwnerMatch, requested_code: str, option: str) -> str | None:
    """Explain a non-exact registration match without blocking work."""
    if match.method == "code":
        return None
    if match.method == "output_root_path" and match.task is not None:
        return (
            f"WARNING {option} {requested_code} maps by output_root_path to "
            f"{match.task.code}; use {option} {match.task.code}"
        )
    detail = match.reason or "registration could not be matched"
    return (
        f"WARNING {option} {requested_code} has no safe exact task match ({detail}); "
        f"use the full identifier printed by msa_start"
    )
