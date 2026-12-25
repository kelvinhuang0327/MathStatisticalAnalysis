"""Atomic, fail-closed summaries for official ranking read snapshots.

The summary is derived from a read-only ranking snapshot. Its file token is a
fast guard for the common unchanged-database case; any token, code, mode,
selection-end, or window change makes the entry unusable and the ordinary
reader rebuilds it. Per-strategy fingerprints are kept for audit and for
incremental rebuild reporting.
"""

from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import hashlib
import json
import os
import tempfile
import time
from collections.abc import Generator, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, cast

from lottolab.application.holdout.promotion import (
    DrawReadMode,
    SelectionBoundProjection,
    draw_upper_bound,
    selection_upper_bound,
)

SUMMARY_SCHEMA_VERSION = 1
SUMMARY_DIRECTORY_ENV = "LOTTOLAB_OFFICIAL_RANKING_SUMMARY_DIR"
SUMMARY_DISABLED_ENV = "LOTTOLAB_OFFICIAL_RANKING_SUMMARY_DISABLE"
_WINDOWS = frozenset({"FULL", "RECENT_750", "RECENT_300", "RECENT_50"})


class RankingLoader(Protocol):
    def __call__(self) -> contextlib.AbstractContextManager[
        tuple[list[dict[str, Any]], Iterator[dict[str, Any]], tuple[Any, ...] | None]
    ]: ...


@dataclass
class SummaryMetrics:
    lottery_type: str
    window: str
    cache_hit: bool = False
    recomputed_versions: int = 0
    reused_versions: int = 0
    read_seconds: float = 0.0
    fingerprint_seconds: float = 0.0
    total_seconds: float = 0.0
    cache_bytes: int = 0
    database_token_changed: bool = False
    maximum_target_draw_id: str | None = None


class SummaryMetricsScope:
    def __init__(self) -> None:
        self.reports: list[SummaryMetrics] = []


_ACTIVE_METRICS: contextvars.ContextVar[SummaryMetricsScope | None] = contextvars.ContextVar(
    "official_ranking_summary_metrics", default=None
)


@contextlib.contextmanager
def collect_summary_metrics() -> Generator[SummaryMetricsScope]:
    """Collect cache timings for the current context, including async-safe callers."""
    scope = SummaryMetricsScope()
    token = _ACTIVE_METRICS.set(scope)
    try:
        yield scope
    finally:
        _ACTIVE_METRICS.reset(token)


def _json_roundtrip(value: object) -> object:
    """Normalize data through JSON before comparing or hashing persisted values."""
    return json.loads(json.dumps(value, ensure_ascii=False, sort_keys=True))


def _canonical_bytes(value: object) -> bytes:
    normalized = _json_roundtrip(value)
    return json.dumps(
        normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def _project_root() -> Path:
    from lottolab.infrastructure.persistence.project_database_paths import canonical_project_root

    return canonical_project_root()


def _summary_directory() -> Path | None:
    root = _project_root()
    scratch = (root / ".task-data" / "_scratch").resolve()
    requested = os.environ.get(SUMMARY_DIRECTORY_ENV)
    path = Path(requested).expanduser() if requested else scratch / "official-ranking-summary"
    try:
        resolved = path.resolve(strict=False)
        if not resolved.is_relative_to(scratch) or resolved == scratch:
            return None
        if "b649" in str(resolved).casefold() or any(
            part.casefold() == "lotterynew" for part in resolved.parts
        ):
            return None
        return resolved
    except (OSError, RuntimeError, ValueError):
        return None


def _is_disabled() -> bool:
    return os.environ.get(SUMMARY_DISABLED_ENV, "").strip().casefold() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _file_stat(path: Path) -> tuple[int, int, int, int] | None:
    try:
        metadata = path.stat()
    except OSError:
        return None
    return (metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns)


def _sqlite_change_counter(path: Path) -> int | None:
    try:
        with path.open("rb") as stream:
            header = stream.read(100)
    except OSError:
        return None
    if len(header) < 28 or header[:16] != b"SQLite format 3\x00":
        return None
    return int.from_bytes(header[24:28], "big")


def database_file_token(database: Path) -> dict[str, object] | None:
    """Return stable path/inode/size/mtime/change-counter and WAL identities."""
    try:
        resolved = database.expanduser().resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None
    main_stat = _file_stat(resolved)
    change_counter = _sqlite_change_counter(resolved)
    if main_stat is None or change_counter is None:
        return None
    wal_path = Path(f"{resolved}-wal")
    wal_stat = _file_stat(wal_path)
    return {
        "database_path": str(resolved),
        "database_stat": list(main_stat),
        "sqlite_change_counter": change_counter,
        "wal_stat": None if wal_stat is None else list(wal_stat),
    }


def _reader_digest() -> str:
    reads_module = Path(__file__).with_name("replay_official_ranking_reads.py")
    digest = hashlib.sha256()
    digest.update(b"summary-reader-v1\x00")
    digest.update(reads_module.read_bytes())
    digest.update(Path(__file__).read_bytes())
    return digest.hexdigest()


def _context(
    store: Any,
    lottery_type: str,
    window: str,
    *,
    include_execution_lineage: bool,
    selection_projection: SelectionBoundProjection | None,
) -> dict[str, object]:
    if window not in _WINDOWS:
        raise ValueError("unsupported ranking window")
    try:
        read_mode = DrawReadMode(getattr(store, "ranking_read_mode", None))
    except (TypeError, ValueError) as exc:
        raise ValueError("unsupported ranking read mode") from exc
    if read_mode not in (DrawReadMode.EXPERIMENT, DrawReadMode.STANDARD):
        raise ValueError("ranking cannot use promotion read mode")
    configured_upper_bound = selection_upper_bound(lottery_type)
    if selection_projection is not None:
        if read_mode is not DrawReadMode.EXPERIMENT:
            raise ValueError("selection projection requires experiment read mode")
        upper_bound = selection_projection.verified_upper_bound(lottery_type)
        if upper_bound != configured_upper_bound:
            raise ValueError("selection projection upper bound conflicts with selection end")
    else:
        upper_bound = (
            draw_upper_bound(lottery_type, DrawReadMode.EXPERIMENT)
            if read_mode is DrawReadMode.EXPERIMENT
            else None
        )
    return {
        "schema_version": SUMMARY_SCHEMA_VERSION,
        "reader_sha256": _reader_digest(),
        "lottery_type": lottery_type,
        "window": window,
        "read_mode": read_mode.value,
        "selection_end": configured_upper_bound,
        "effective_upper_bound": upper_bound,
        "include_execution_lineage": include_execution_lineage,
    }


def _summary_path(
    directory: Path, context: Mapping[str, object], database_token: Mapping[str, object]
) -> Path:
    database_path = str(database_token["database_path"])
    database_digest = hashlib.sha256(database_path.encode()).hexdigest()[:20]
    lottery = str(context["lottery_type"]).lower()
    window = str(context["window"]).lower()
    mode = str(context["read_mode"]).lower()
    lineage = "lineage" if context["include_execution_lineage"] else "legacy"
    return directory / f"{database_digest}-{lottery}-{window}-{mode}-{lineage}.json"


def _lineage_to_json(lineage: tuple[Any, ...] | None) -> list[dict[str, object]] | None:
    if lineage is None:
        return None
    return [dataclasses.asdict(item) for item in lineage]


def _lineage_from_json(value: object) -> tuple[Any, ...] | None:
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError("invalid cached lineage")
    from lottolab.infrastructure.persistence.replay_backfill_lineage import (
        ExecutionLineageResolution,
    )

    restored: list[ExecutionLineageResolution] = []
    for raw in cast(list[object], value):
        if not isinstance(raw, dict):
            raise ValueError("invalid cached lineage row")
        row = cast(dict[str, object], raw)
        cohort_key = row.get("cohort_key")
        observed = row.get("observed_execution_versions")
        lineage_versions = row.get("lineage_execution_versions")
        status = row.get("lineage_status")
        effective = row.get("effective_execution_version")
        reason = row.get("reason")
        cohort_items = cast(list[object], cohort_key) if isinstance(cohort_key, list) else []
        observed_items = cast(list[object], observed) if isinstance(observed, list) else []
        lineage_items = (
            cast(list[object], lineage_versions) if isinstance(lineage_versions, list) else []
        )
        if (
            len(cohort_items) != 3
            or not all(isinstance(part, str) for part in cohort_items)
            or not isinstance(observed, list)
            or not all(isinstance(part, str) for part in observed_items)
            or not isinstance(lineage_versions, list)
            or not all(isinstance(part, str) for part in lineage_items)
            or status not in ("RESOLVED", "AMBIGUOUS")
            or (effective is not None and not isinstance(effective, str))
            or not isinstance(reason, str)
        ):
            raise ValueError("invalid cached lineage fields")
        restored.append(
            ExecutionLineageResolution(
                cohort_key=cast(tuple[str, str, str], tuple(cast(list[str], cohort_key))),
                observed_execution_versions=tuple(cast(list[str], observed)),
                lineage_execution_versions=tuple(cast(list[str], lineage_versions)),
                lineage_status=cast(Any, status),
                effective_execution_version=effective,
                reason=reason,
            )
        )
    return tuple(restored)


def _version_fingerprints(
    targets: list[dict[str, object]],
    cells: list[dict[str, object]],
    lineage: tuple[Any, ...] | None,
) -> dict[str, str]:
    run_versions: dict[str, set[str]] = {}
    grouped_cells: dict[str, list[dict[str, object]]] = {}
    unkeyed: list[dict[str, object]] = []
    for cell in cells:
        strategy_id = cell.get("strategy_id")
        strategy_version = cell.get("strategy_version")
        if isinstance(strategy_id, str) and isinstance(strategy_version, str):
            key = json.dumps([strategy_id, strategy_version], separators=(",", ":"))
            grouped_cells.setdefault(key, []).append(cell)
            run_id = cell.get("run_id")
            if isinstance(run_id, str):
                run_versions.setdefault(run_id, set()).add(key)
        else:
            unkeyed.append(cell)
    targets_by_key: dict[str, list[dict[str, object]]] = {}
    for target in targets:
        run_id = target.get("run_id")
        target_keys: set[str] = (
            run_versions.get(run_id, set()) if isinstance(run_id, str) else set()
        )
        if not target_keys:
            target_keys = {"__unattributed_targets__"}
        for key in target_keys:
            targets_by_key.setdefault(key, []).append(target)
    lineage_by_key: dict[str, list[dict[str, object]]] = {}
    if lineage is not None:
        for item in lineage:
            key_value: object = getattr(item, "cohort_key", None)
            if not isinstance(key_value, tuple):
                continue
            cohort_items = cast(tuple[object, ...], key_value)
            if len(cohort_items) != 3 or not all(isinstance(part, str) for part in cohort_items):
                continue
            cohort_key = cast(tuple[str, str, str], cohort_items)
            _, strategy_id, strategy_version = cohort_key
            key = json.dumps([strategy_id, strategy_version], separators=(",", ":"))
            lineage_by_key.setdefault(key, []).append(dataclasses.asdict(item))
    keys = set(grouped_cells) | set(targets_by_key) | set(lineage_by_key)
    fingerprints: dict[str, str] = {}
    for key in sorted(keys):
        contribution = {
            "targets": targets_by_key.get(key, []),
            "cells": grouped_cells.get(key, []),
            "lineage": lineage_by_key.get(key, []),
        }
        fingerprints[key] = hashlib.sha256(_canonical_bytes(contribution)).hexdigest()
    if unkeyed:
        fingerprints["__unkeyed__"] = hashlib.sha256(_canonical_bytes(unkeyed)).hexdigest()
    return fingerprints


def _unpack_payload(payload: object) -> tuple[
    list[dict[str, object]], list[dict[str, object]], tuple[Any, ...] | None, dict[str, str]
]:
    if not isinstance(payload, dict):
        raise ValueError("invalid cached summary payload")
    data = cast(dict[str, object], payload)
    targets = data.get("targets")
    cells = data.get("cells")
    fingerprints = data.get("version_fingerprints")
    if (
        not isinstance(targets, list)
        or not isinstance(cells, list)
        or not isinstance(fingerprints, dict)
    ):
        raise ValueError("invalid cached summary rows")
    target_items = cast(list[object], targets)
    cell_items = cast(list[object], cells)
    fingerprint_items = cast(dict[object, object], fingerprints)
    if (
        not all(isinstance(item, dict) for item in target_items)
        or not all(isinstance(item, dict) for item in cell_items)
        or not all(
            isinstance(key, str) and isinstance(value, str)
            for key, value in fingerprint_items.items()
        )
    ):
        raise ValueError("invalid cached summary rows")
    lineage = _lineage_from_json(data.get("lineage"))
    return (
        cast(list[dict[str, object]], target_items),
        cast(list[dict[str, object]], cell_items),
        lineage,
        cast(dict[str, str], fingerprints),
    )


def _read_envelope(path: Path) -> tuple[dict[str, object], object] | None:
    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        envelope = cast(dict[str, object], raw)
        metadata = envelope.get("metadata")
        payload = envelope.get("payload")
        digest = envelope.get("sha256")
        metadata_object = cast(dict[str, object], metadata) if isinstance(metadata, dict) else {}
        if (
            not isinstance(metadata, dict)
            or not isinstance(digest, str)
            or hashlib.sha256(
                _canonical_bytes({"metadata": metadata_object, "payload": payload})
            ).hexdigest()
            != digest
        ):
            return None
        return (cast(dict[str, object], metadata), payload)
    except (OSError, ValueError, TypeError, UnicodeError, json.JSONDecodeError):
        return None


def _save_envelope(path: Path, metadata: dict[str, object], payload: dict[str, object]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {"metadata": metadata, "payload": payload}
    envelope = {**body, "sha256": hashlib.sha256(_canonical_bytes(body)).hexdigest()}
    encoded = _canonical_bytes(envelope)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        try:
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            pass
    finally:
        with contextlib.suppress(FileNotFoundError):
            temporary.unlink()
    return len(encoded)


def _cached_summary(
    store: Any,
    lottery_type: str,
    window: str,
    *,
    include_execution_lineage: bool,
    selection_projection: SelectionBoundProjection | None,
    loader: RankingLoader,
) -> contextlib.AbstractContextManager[
    tuple[list[dict[str, object]], Iterator[dict[str, object]], tuple[Any, ...] | None]
]:
    @contextlib.contextmanager
    def run() -> Generator[
        tuple[list[dict[str, object]], Iterator[dict[str, object]], tuple[Any, ...] | None]
    ]:
        started = time.perf_counter()
        scope = _ACTIVE_METRICS.get()
        metrics = SummaryMetrics(lottery_type, window)
        if scope is not None:
            scope.reports.append(metrics)
        if _is_disabled():
            read_started = time.perf_counter()
            with loader() as (targets, cells, lineage):
                cell_list = list(cells)
                metrics.read_seconds = time.perf_counter() - read_started
                metrics.recomputed_versions = len(
                    _version_fingerprints(targets, cell_list, lineage)
                )
                metrics.total_seconds = time.perf_counter() - started
                yield targets, iter(cell_list), lineage
            return

        try:
            context = _context(
                store,
                lottery_type,
                window,
                include_execution_lineage=include_execution_lineage,
                selection_projection=selection_projection,
            )
            directory = _summary_directory()
            token_before = database_file_token(Path(store.database))
            if directory is None or token_before is None:
                raise ValueError("ranking summary path or database identity is unavailable")
            path = _summary_path(directory, context, token_before)
        except (OSError, TypeError, ValueError, RuntimeError):
            read_started = time.perf_counter()
            with loader() as (targets, cells, lineage):
                cell_list = list(cells)
                metrics.read_seconds = time.perf_counter() - read_started
                metrics.recomputed_versions = len(
                    _version_fingerprints(targets, cell_list, lineage)
                )
                metrics.total_seconds = time.perf_counter() - started
                yield targets, iter(cell_list), lineage
            return

        old_fingerprints: dict[str, str] = {}
        envelope = _read_envelope(path)
        if envelope is not None:
            old_metadata, old_payload = envelope
            old_context = {
                key: value for key, value in old_metadata.items() if key != "database_token"
            }
            if old_context == context:
                try:
                    _, _, _, old_fingerprints = _unpack_payload(old_payload)
                except (TypeError, ValueError):
                    old_fingerprints = {}
            if old_metadata == {**context, "database_token": token_before}:
                try:
                    targets, cells, lineage, fingerprints = _unpack_payload(old_payload)
                    token_after = database_file_token(Path(store.database))
                    if token_after == token_before:
                        metrics.cache_hit = True
                        metrics.reused_versions = len(fingerprints)
                        metrics.cache_bytes = path.stat().st_size
                        metrics.total_seconds = time.perf_counter() - started
                        metrics.maximum_target_draw_id = _maximum_target_id(targets)
                        yield targets, iter(cells), lineage
                        return
                except (OSError, TypeError, ValueError, RuntimeError):
                    pass

        read_started = time.perf_counter()
        with loader() as (targets, cells, lineage):
            cell_list = list(cells)
            metrics.read_seconds = time.perf_counter() - read_started
            fingerprint_started = time.perf_counter()
            fingerprints = _version_fingerprints(targets, cell_list, lineage)
            metrics.fingerprint_seconds = time.perf_counter() - fingerprint_started
            metrics.recomputed_versions = sum(
                1 for key, value in fingerprints.items() if old_fingerprints.get(key) != value
            ) + len(set(old_fingerprints) - set(fingerprints))
            metrics.reused_versions = sum(
                1 for key, value in fingerprints.items() if old_fingerprints.get(key) == value
            )
            metrics.database_token_changed = envelope is not None
            metadata = {**context, "database_token": token_before}
            payload: dict[str, object] = {
                "targets": targets,
                "cells": cell_list,
                "lineage": _lineage_to_json(lineage),
                "version_fingerprints": fingerprints,
            }
            token_after = database_file_token(Path(store.database))
            if token_after == token_before:
                try:
                    metrics.cache_bytes = _save_envelope(path, metadata, payload)
                except (OSError, TypeError, ValueError):
                    metrics.cache_bytes = 0
            metrics.maximum_target_draw_id = _maximum_target_id(targets)
            metrics.total_seconds = time.perf_counter() - started
            yield targets, iter(cell_list), lineage

    return run()


def _maximum_target_id(targets: list[dict[str, object]]) -> str | None:
    maximum: tuple[int, str] | None = None
    for target in targets:
        raw = target.get("target_draw_id")
        if not isinstance(raw, str) or not raw.isdigit():
            continue
        candidate = (int(raw), raw)
        if maximum is None or candidate[0] > maximum[0]:
            maximum = candidate
    return None if maximum is None else maximum[1]


def cached_official_ranking_snapshot(
    store: Any,
    lottery_type: str,
    window: str,
    *,
    include_execution_lineage: bool,
    selection_projection: SelectionBoundProjection | None,
    loader: RankingLoader,
) -> contextlib.AbstractContextManager[
    tuple[list[dict[str, object]], Iterator[dict[str, object]], tuple[Any, ...] | None]
]:
    """Return a verified cached snapshot or materialize the original reader once."""
    return _cached_summary(
        store,
        lottery_type,
        window,
        include_execution_lineage=include_execution_lineage,
        selection_projection=selection_projection,
        loader=loader,
    )


__all__ = [
    "SUMMARY_DIRECTORY_ENV",
    "SUMMARY_DISABLED_ENV",
    "SummaryMetrics",
    "SummaryMetricsScope",
    "cached_official_ranking_snapshot",
    "collect_summary_metrics",
    "database_file_token",
]
