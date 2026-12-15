"""Read-only checks for a staged replay database before a G1 merge."""

from __future__ import annotations

import json
import shlex
import shutil
import sqlite3
from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, cast

from tools.msa_merge_safety import (
    clone_space_requirement,
    full_copy_space_requirement,
)

ActivatedHold = tuple[str, str, str, str]
ACCEPT_ACTIVATED_HOLDS_FLAG = "--accept-activated-holds"


class RegistryResult(Protocol):
    @property
    def status(self) -> str: ...


def held_cohort_count(holds: Sequence[ActivatedHold]) -> int:
    return len({hold[:3] for hold in holds})


def format_activated_holds(holds: Sequence[ActivatedHold]) -> list[str]:
    """Return one WOULD_HOLD line per execution version outside a chain, then the totals."""
    lines = [f"WOULD_HOLD {'|'.join(hold)}" for hold in holds]
    lines.append(
        f"WOULD_HOLD total: {held_cohort_count(holds)} cohorts, "
        f"{len(holds)} execution versions"
    )
    return lines


@dataclass(frozen=True)
class SourcePreflightHooks:
    canonical_root: Callable[[], Path]
    verify_registry: Callable[[Path], RegistryResult]
    registered_target: Callable[[], Path]
    require_write_ready: Callable[[Path], None]
    resolve_source: Callable[[Path], Path]
    validate_database_path: Callable[[Path], Path]
    source_database_hash: Callable[[Path], str]
    sha256_file: Callable[[Path], str]
    readonly: Callable[[Path], sqlite3.Connection]
    verify_stage_schema: Callable[[sqlite3.Connection], None]
    validate_manifest: Callable[..., None]
    verify_store_commit: Callable[[str], None]
    check_target: Callable[[Path, Path], str]
    manifest_version: int
    # Target cohorts with lineage decisions that the stage would give a version
    # outside their explicit chain; the merge refuses them unless accepted.
    activated_holds: Callable[[Path, Path], tuple[ActivatedHold, ...]] | None = None
    accept_activated_holds: bool = False


@dataclass(frozen=True)
class _Check:
    name: str
    passed: bool
    detail: str


def run_source_preflight(source_arg: Path, hooks: SourcePreflightHooks) -> int:
    """Run every source merge check without taking a lease or writing files."""
    checks: list[_Check] = []
    root: Path | None = None
    target: Path | None = None
    source: Path | None = None
    manifest_path: Path | None = None
    manifest: dict[str, Any] | None = None
    manifest_sha256: str | None = None
    stage_sha256: str | None = None
    verified_cell_count: int | None = None

    try:
        root = hooks.canonical_root()
        registry = hooks.verify_registry(root)
        if registry.status != "OK":
            raise ValueError(f"registry verification is {registry.status}")
        target = hooks.registered_target()
        hooks.require_write_ready(target)
        checks.append(_Check("registry", True, f"registry OK; target {target}"))
    except Exception as exc:
        checks.append(_Check("registry", False, str(exc)))

    try:
        source = hooks.resolve_source(source_arg)
        if any(ord(character) < 32 or ord(character) == 127 for character in str(source)):
            raise ValueError("stage path contains control characters")
        hooks.validate_database_path(source)
        if target is not None and source == target:
            raise ValueError("stage and target must differ")
        if any(
            Path(str(source) + suffix).exists()
            for suffix in ("-wal", "-shm", "-journal")
        ):
            raise ValueError("stage has SQLite sidecars; checkpoint it before merging")
        manifest_path = source.parent / "MERGE_PENDING.json"
        if manifest_path.is_symlink() or not manifest_path.is_file():
            raise ValueError("MERGE_PENDING.json is missing or a symlink")
        manifest_sha256 = hooks.sha256_file(manifest_path)
        parsed: object = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("manifest must be an object")
        manifest = cast(dict[str, Any], parsed)
        if manifest.get("manifest_version") != hooks.manifest_version:
            raise ValueError("a versioned per-run stage manifest is required")
        if manifest.get("db_path") != str(source):
            raise ValueError("manifest stage path does not match the source")
        stage_sha256 = hooks.source_database_hash(source)
        checks.append(
            _Check(
                "manifest",
                True,
                f"version {hooks.manifest_version}; stage SHA-256 {stage_sha256}",
            )
        )
    except Exception as exc:
        checks.append(_Check("manifest", False, str(exc)))

    schema_ok = False
    if source is None:
        checks.append(_Check("schema", False, "source could not be resolved"))
    else:
        try:
            with closing(hooks.readonly(source)) as connection:
                connection.execute("BEGIN")
                hooks.verify_stage_schema(connection)
                schema_version = connection.execute(
                    "SELECT version FROM replay_backfill_schema"
                ).fetchone()
            schema_ok = True
            checks.append(_Check("schema", True, f"stage schema version {schema_version[0]}"))
        except Exception as exc:
            checks.append(_Check("schema", False, str(exc)))

    if manifest is None or source is None or stage_sha256 is None:
        checks.append(_Check("manifest contents", False, "blocked by manifest validation"))
    elif not schema_ok:
        checks.append(_Check("manifest contents", False, "blocked by schema validation"))
    else:
        try:
            with closing(hooks.readonly(source)) as connection:
                connection.execute("BEGIN")
                hooks.validate_manifest(connection, manifest, db_sha256=stage_sha256)
            checks.append(_Check("manifest contents", True, "matches stage database rows"))
        except Exception as exc:
            checks.append(_Check("manifest contents", False, str(exc)))

    if manifest is None:
        checks.append(_Check("store commit", False, "blocked by manifest validation"))
    else:
        try:
            commit = manifest.get("store_commit")
            if not isinstance(commit, str):
                raise ValueError("manifest store_commit is missing or invalid")
            hooks.verify_store_commit(commit)
            checks.append(_Check("store commit", True, f"{commit} is available in origin/main"))
        except Exception as exc:
            checks.append(_Check("store commit", False, str(exc)))

    if source is None:
        checks.append(_Check("cell provenance", False, "source could not be resolved"))
    else:
        try:
            count = 0
            with closing(hooks.readonly(source)) as connection:
                connection.execute("BEGIN")
                for (payload,) in connection.execute(
                    "SELECT payload_json FROM replay_backfill_cells"
                ):
                    status = json.loads(payload).get("source_history_provenance_status")
                    if not isinstance(status, str) or not status:
                        raise ValueError("a stage cell is missing source history provenance")
                    count += 1
            verified_cell_count = count
            checks.append(_Check("cell provenance", True, f"verified {count} stage cells"))
        except Exception as exc:
            checks.append(_Check("cell provenance", False, str(exc)))

    if target is None or source is None:
        checks.append(_Check("six-column key overlap", False, "target or source unavailable"))
    else:
        try:
            overlap_summary = hooks.check_target(target, source)
            checks.append(_Check("six-column key overlap", True, overlap_summary))
        except Exception as exc:
            checks.append(_Check("six-column key overlap", False, str(exc)))

    # Silent when nothing would be held, so ordinary stages print exactly as before.
    hold_lines: list[str] = []
    if hooks.activated_holds is not None and target is not None and source is not None:
        try:
            holds = hooks.activated_holds(target, source)
            if holds:
                hold_lines = format_activated_holds(holds)
                checks.append(
                    _Check(
                        "activated cohort holds",
                        hooks.accept_activated_holds,
                        f"{held_cohort_count(holds)} cohorts with lineage decisions "
                        "would be held from the "
                        "official ranking; "
                        + (
                            f"accepted with {ACCEPT_ACTIVATED_HOLDS_FLAG}"
                            if hooks.accept_activated_holds
                            else f"the merge refuses without {ACCEPT_ACTIVATED_HOLDS_FLAG}"
                        ),
                    )
                )
        except Exception as exc:
            checks.append(_Check("activated cohort holds", False, str(exc)))

    if target is None or source is None:
        checks.append(_Check("space", False, "target or source unavailable"))
    else:
        try:
            stage_bytes = source.stat().st_size
            required = clone_space_requirement(stage_bytes)
            fallback_required = full_copy_space_requirement(target.stat().st_size)
            available = shutil.disk_usage(target.parent).free
            equation = f"{stage_bytes} * 2 + 2 GiB = {required} bytes"
            fallback_equation = (
                f"{target.stat().st_size} bytes * 2 = {fallback_required} bytes"
            )
            fallback_capacity = (
                "available" if available >= fallback_required else "insufficient"
            )
            checks.append(
                _Check(
                    "space",
                    available >= required,
                    f"available {available} bytes ≥ required {equation}"
                    f"; full-copy fallback {fallback_equation} ({fallback_capacity})"
                    if available >= required
                    else f"available {available} bytes < required {equation}; "
                    f"full-copy fallback {fallback_equation} ({fallback_capacity})",
                )
            )
        except Exception as exc:
            checks.append(_Check("space", False, str(exc)))

    if source is not None and manifest_path is not None and stage_sha256 and manifest_sha256:
        try:
            if hooks.source_database_hash(source) != stage_sha256:
                raise ValueError("stage database changed during preflight")
            if hooks.sha256_file(manifest_path) != manifest_sha256:
                raise ValueError("manifest changed during preflight")
        except Exception as exc:
            for index, check in enumerate(checks):
                if check.name == "manifest":
                    checks[index] = _Check("manifest", False, str(exc))
                    break

    for check in checks:
        print(f"{'PASS' if check.passed else 'FAIL'} {check.name}: {check.detail}")
        if check.name == "activated cohort holds":
            for line in hold_lines:
                print(line)
    passed = all(check.passed for check in checks)
    print(f"Preflight: {'ready' if passed else 'blocked'}")
    if not passed:
        return 1

    # Successful gates establish these values; keep the guard explicit so a
    # future gate refactor cannot accidentally print an unverified command.
    if root is None or source is None or stage_sha256 is None or verified_cell_count is None:
        print("Owner command: unavailable; verified stage identity is incomplete")
        return 1

    # The merge command mirrors the exact overlap policy that passed preflight.
    # The flag is necessary only when an identical overlap was explicitly allowed;
    # conflicting overlaps already make preflight fail and never reach this point.
    overlap_detail = next(
        check.detail for check in checks if check.name == "six-column key overlap"
    )
    owner_argv = [
        str(root / ".venv" / "bin" / "python"),
        str(root / "tools" / "msa_merge.py"),
        "--source",
        str(source),
    ]
    if overlap_detail.endswith("identical overlapping cell keys allowed"):
        owner_argv.append("--allow-identical-overlap")
    if hold_lines:
        owner_argv.append(ACCEPT_ACTIVATED_HOLDS_FLAG)

    print(f"Verified stage path: {source}")
    print(f"Verified stage SHA-256: {stage_sha256}")
    print(f"Verified stage cells: {verified_cell_count}")
    print("Acceptance: SOURCE_PREFLIGHT_PASS_ONLY; not merged, backtested, or UI-accepted")
    print(
        "Owner command (interactive; review it and type y yourself to confirm): "
        f"{shlex.join(owner_argv)}"
    )
    return 0
