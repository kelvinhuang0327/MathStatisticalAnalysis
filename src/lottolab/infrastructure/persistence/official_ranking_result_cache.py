"""Validated disk cache for official replay ranking JSON responses."""

from __future__ import annotations

import ast
import hashlib
import inspect
import json
import os
import threading
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NotRequired, TypedDict, cast, overload

JsonObject = dict[str, object]


class _Flight(TypedDict):
    event: threading.Event
    cancellation: threading.Event
    waiters: int
    result: NotRequired[JsonObject]
    error: NotRequired[BaseException]


@dataclass(frozen=True)
class DatabaseIdentity:
    path: str
    device: int
    inode: int
    size: int
    mtime_ns: int
    ctime_ns: int
    change_counter: int


def database_identity(database: Path) -> DatabaseIdentity:
    resolved = database.resolve(strict=True)
    metadata = resolved.stat()
    with resolved.open("rb") as stream:
        header = stream.read(100)
    if len(header) < 28 or header[:16] != b"SQLite format 3\x00":
        raise ValueError("official ranking database is not a SQLite database")
    return DatabaseIdentity(
        str(resolved),
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
        int.from_bytes(header[24:28], "big"),
    )


class _ImportExpansionError(RuntimeError):
    pass


def _files_under(directory: Path) -> tuple[Path, ...]:
    if not directory.exists():
        return ()
    if directory.is_symlink():
        raise _ImportExpansionError(f"source data directory is a symlink: {directory}")
    files: list[Path] = []
    for path in directory.rglob("*"):
        if path.is_symlink() and path.is_dir():
            raise _ImportExpansionError(f"source data directory contains a symlink: {path}")
        if path.is_file():
            files.append(path)
    return tuple(files)


def _module_paths(package_root: Path, module_name: str) -> tuple[Path, ...]:
    if module_name != "lottolab" and not module_name.startswith("lottolab."):
        return ()
    parts = module_name.split(".")[1:]
    base = package_root.joinpath(*parts)
    if parts:
        candidates = (base.with_suffix(".py"), base / "__init__.py")
    else:
        candidates = (base / "__init__.py",)
    return tuple(path for path in candidates if path.is_file())


def _module_name_for_path(package_root: Path, path: Path) -> str:
    relative = path.relative_to(package_root)
    if relative.name == "__init__.py":
        parts = relative.parent.parts
    else:
        parts = (*relative.parent.parts, relative.stem)
    return ".".join(("lottolab", *parts))


def _queue_module(package_root: Path, module_name: str, pending: list[tuple[str, Path]]) -> None:
    if not module_name or (module_name != "lottolab" and not module_name.startswith("lottolab.")):
        return
    parts = module_name.split(".")
    for length in range(1, len(parts) + 1):
        prefix = ".".join(parts[:length])
        candidates = _module_paths(package_root, prefix)
        if length == len(parts) and not candidates:
            raise _ImportExpansionError(f"cannot resolve imported module {module_name}")
        pending.extend((prefix, path) for path in candidates)


def _imported_lottolab_modules(
    tree: ast.Module, module_name: str, source_path: Path, package_root: Path
) -> tuple[str, ...]:
    imported: list[str] = []
    if source_path.name == "__init__.py":
        current_package = module_name.split(".")
    else:
        current_package = module_name.split(".")[:-1]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(
                alias.name
                for alias in node.names
                if alias.name == "lottolab" or alias.name.startswith("lottolab.")
            )
            continue
        if not isinstance(node, ast.ImportFrom):
            continue
        base = node.module or ""
        if node.level:
            if node.level > len(current_package):
                raise _ImportExpansionError(f"invalid relative import in {source_path}")
            prefix = current_package[: len(current_package) - node.level + 1]
            base_parts = [*prefix, *([*base.split(".")] if base else [])]
            base = ".".join(base_parts)
        if base != "lottolab" and not base.startswith("lottolab."):
            continue
        imported.append(base)
        for alias in node.names:
            if alias.name == "*":
                continue
            child = f"{base}.{alias.name}"
            if _module_paths(package_root, child):
                imported.append(child)
    return tuple(imported)


def _expanded_ranking_sources(project_root: Path, strategy_files: tuple[Path, ...]) -> set[Path]:
    package_root = project_root / "src" / "lottolab"
    entry = package_root / "interfaces" / "api" / "replay_backfill.py"
    if not package_root.is_dir() or not entry.is_file():
        raise _ImportExpansionError("ranking entry point is unavailable")
    pending = [(_module_name_for_path(package_root, entry), entry)]
    pending.extend(
        (_module_name_for_path(package_root, path), path)
        for path in strategy_files
        if path.suffix == ".py"
    )
    selected: set[Path] = set()
    while pending:
        module_name, path = pending.pop()
        if path in selected:
            continue
        try:
            source = path.read_bytes()
            tree = ast.parse(source, filename=str(path))
        except (OSError, SyntaxError, UnicodeError) as error:
            raise _ImportExpansionError(f"cannot parse imported source {path}") from error
        selected.add(path)
        for imported_module in _imported_lottolab_modules(tree, module_name, path, package_root):
            _queue_module(package_root, imported_module, pending)
    return selected


def _compute_program_files(root: Path) -> tuple[tuple[Path, ...], bool]:
    package_root = root / "src" / "lottolab"
    strategy_root = package_root / "strategies"
    config_root = root / "config"
    strategy_files = _files_under(strategy_root)
    config_files = _files_under(config_root)
    try:
        selected = _expanded_ranking_sources(root, strategy_files)
        fallback = False
    except (OSError, SyntaxError, UnicodeError, ValueError, _ImportExpansionError):
        selected = set(_files_under(package_root))
        fallback = True
    selected.update(strategy_files)
    selected.update(config_files)
    files = tuple(sorted(selected, key=lambda path: path.relative_to(root).as_posix()))
    return files, fallback


def _program_input_inventory(root: Path, *, include_package: bool) -> dict[str, list[int]]:
    package_root = root / "src" / "lottolab"
    if include_package:
        inputs = set(_files_under(package_root))
    else:
        inputs = {path for path in package_root.rglob("*.py") if path.is_file()}
    inputs.update(_files_under(package_root / "strategies"))
    inputs.update(_files_under(root / "config"))
    inventory: dict[str, list[int]] = {}
    for path in sorted(inputs, key=lambda item: item.relative_to(root).as_posix()):
        metadata = path.stat()
        inventory[path.relative_to(root).as_posix()] = [
            metadata.st_dev,
            metadata.st_ino,
            metadata.st_size,
            metadata.st_mtime_ns,
            metadata.st_ctime_ns,
        ]
    return cast(dict[str, list[int]], json.loads(json.dumps(inventory)))


def _read_manifest(manifest_path: Path | None) -> dict[str, object]:
    if manifest_path is None:
        return {}
    try:
        parsed: object = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return cast(dict[str, object], parsed) if isinstance(parsed, dict) else {}


def _program_file_selection(
    root: Path, previous_manifest: dict[str, object]
) -> tuple[tuple[Path, ...], bool, dict[str, list[int]]]:
    previous_fallback = previous_manifest.get("fallback") is True
    inventory = _program_input_inventory(root, include_package=previous_fallback)
    cached_inventory = previous_manifest.get("inventory")
    cached_paths = previous_manifest.get("paths")
    if cached_inventory == inventory and isinstance(cached_paths, list):
        try:
            path_values = cast(list[object], cached_paths)
            files = tuple(root / str(relative) for relative in path_values)
            if all(path.is_file() for path in files):
                return files, previous_fallback, inventory
        except (OSError, TypeError, ValueError):
            pass
    files, fallback = _compute_program_files(root)
    inventory = _program_input_inventory(root, include_package=fallback)
    return files, fallback, inventory


def ranking_program_files(
    project_root: Path, *, manifest_path: Path | None = None
) -> tuple[Path, ...]:
    """Return the static ranking import closure and its strategy/config inputs."""
    root = project_root.resolve()
    files, _fallback, _inventory = _program_file_selection(root, _read_manifest(manifest_path))
    return files


def ranking_program_digest(project_root: Path, *, manifest_path: Path | None = None) -> str:
    """Hash the ranking import closure, strategy data, and configuration contents."""
    root = project_root.resolve()
    previous_manifest = _read_manifest(manifest_path)
    selected, fallback, inventory = _program_file_selection(root, previous_manifest)
    previous_value = previous_manifest.get("files")
    previous = cast(dict[str, object], previous_value) if isinstance(previous_value, dict) else {}
    current: dict[str, dict[str, object]] = {}
    hasher = hashlib.sha256()
    for path in sorted(selected):
        relative_text = path.relative_to(root).as_posix()
        relative = relative_text.encode()
        metadata = path.stat()
        identity = [
            metadata.st_dev,
            metadata.st_ino,
            metadata.st_size,
            metadata.st_mtime_ns,
            metadata.st_ctime_ns,
        ]
        prior_value = previous.get(relative_text)
        prior = cast(dict[str, object], prior_value) if isinstance(prior_value, dict) else {}
        if prior.get("identity") == identity and isinstance(prior.get("sha256"), str):
            content_digest = cast(str, prior["sha256"])
        else:
            content_digest = hashlib.sha256(path.read_bytes()).hexdigest()
        current[relative_text] = {"identity": identity, "sha256": content_digest}
        hasher.update(len(relative).to_bytes(4, "big"))
        hasher.update(relative)
        hasher.update(content_digest.encode())
    manifest_value: dict[str, object] = {
        "files": current,
        "fallback": fallback,
        "inventory": inventory,
        "paths": [path.relative_to(root).as_posix() for path in selected],
    }
    manifest_value = cast(dict[str, object], json.loads(json.dumps(manifest_value)))
    if manifest_path is not None and manifest_value != previous_manifest:
        temporary = manifest_path.with_name(f".{manifest_path.name}.{os.getpid()}.tmp")
        try:
            manifest_path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(
                json.dumps(manifest_value, sort_keys=True, separators=(",", ":")),
                encoding="utf-8",
            )
            os.replace(temporary, manifest_path)
        except OSError:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)
    return hasher.hexdigest()


class OfficialRankingResultCache:
    """Atomic JSON disk cache with per-key single-flight calculation."""

    def __init__(self, directory: Path, *, program_digest: Callable[[], str]) -> None:
        self.directory = directory
        self._program_digest = program_digest
        self._guard = threading.Lock()
        self._flights: dict[str, _Flight] = {}
        self._compute_lock = threading.Lock()
        self._states: dict[str, str] = {}

    def key(self, database: Path, lottery_type: str, window: str, include_excluded: bool) -> str:
        value, _database_group = self._key_value(database, lottery_type, window, include_excluded)
        canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(canonical.encode()).hexdigest()

    def state(self, database: Path, lottery_type: str, window: str, include_excluded: bool) -> str:
        key = self.key(database, lottery_type, window, include_excluded)
        with self._guard:
            return self._states.get(key, "idle")

    def previous(
        self, database: Path, lottery_type: str, window: str, include_excluded: bool
    ) -> JsonObject | None:
        """Return a prior database-version payload for display while the current key computes."""
        value, _database_group = self._key_value(database, lottery_type, window, include_excluded)
        comparable_value = json.loads(json.dumps(value, ensure_ascii=False))
        comparable = {
            key: item for key, item in cast(dict[str, object], comparable_value).items()
            if key != "database"
        }
        newest: tuple[str, JsonObject] | None = None
        try:
            paths = tuple(self.directory.glob("rsc1-*.json"))
        except OSError:
            return None
        for path in paths:
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                envelope_value: object = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(envelope_value, dict):
                    continue
                envelope = cast(dict[str, object], envelope_value)
                old_value = envelope.get("key_value")
                payload = envelope.get("payload")
                created_at = envelope.get("created_at")
                if not isinstance(old_value, dict) or not isinstance(payload, dict):
                    continue
                old_key_value = cast(dict[str, object], old_value)
                previous_comparable = {
                    key: item for key, item in old_key_value.items() if key != "database"
                }
                if previous_comparable != comparable:
                    continue
                canonical = json.dumps(
                    payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                )
                if envelope.get("sha256") != hashlib.sha256(canonical.encode()).hexdigest():
                    continue
                if not isinstance(created_at, str):
                    continue
                if newest is None or created_at > newest[0]:
                    newest = (created_at, cast(JsonObject, payload))
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                continue
        if newest is None:
            return None
        return {"result": newest[1], "generated_at": newest[0]}

    def _key_value(
        self, database: Path, lottery_type: str, window: str, include_excluded: bool
    ) -> tuple[dict[str, object], str]:
        formal_identity = database_identity(database).__dict__
        exact_cache_path = os.environ.get("LOTTOLAB_EXACT_EXPECTATION_CACHE_DB")
        exact_cache_identity: dict[str, object] | str | None = None
        if exact_cache_path:
            try:
                exact_cache_identity = database_identity(Path(exact_cache_path)).__dict__
            except (OSError, ValueError):
                exact_cache_identity = str(Path(exact_cache_path).resolve())
        program_digest = self._program_digest()
        database_payload = {
            "formal": formal_identity,
            "exact_expectation_cache": exact_cache_identity,
            "program": program_digest,
        }
        database_json = json.dumps(database_payload, sort_keys=True, separators=(",", ":"))
        database_group = hashlib.sha256(database_json.encode()).hexdigest()[:24]
        value: dict[str, object] = {
            "database": formal_identity,
            "exact_expectation_cache": exact_cache_identity,
            "program": program_digest,
            "lottery_type": lottery_type,
            "window": window,
            "include_excluded": include_excluded,
        }
        return value, database_group

    @overload
    def get_or_compute(
        self,
        database: Path,
        lottery_type: str,
        window: str,
        include_excluded: bool,
        compute: Callable[[], Any],
        *,
        cancellation_event: threading.Event | None = None,
    ) -> JsonObject: ...

    @overload
    def get_or_compute(
        self,
        database: Path,
        lottery_type: str,
        window: str,
        include_excluded: bool,
        compute: Callable[[threading.Event], Any],
        *,
        cancellation_event: threading.Event | None = None,
    ) -> JsonObject: ...

    def get_or_compute(
        self,
        database: Path,
        lottery_type: str,
        window: str,
        include_excluded: bool,
        compute: Callable[..., JsonObject],
        *,
        cancellation_event: threading.Event | None = None,
    ) -> JsonObject:
        value, database_group = self._key_value(database, lottery_type, window, include_excluded)
        canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        key = hashlib.sha256(canonical.encode()).hexdigest()
        with self._guard:
            flight = self._flights.get(key)
            leader = flight is None
            if flight is None:
                flight = _Flight(
                    event=threading.Event(), cancellation=threading.Event(), waiters=0
                )
                self._flights[key] = flight
                self._states[key] = "queued"
            flight["waiters"] += 1
        event = flight["event"]
        if not leader:
            try:
                while not event.wait(0.05):
                    if cancellation_event is not None and cancellation_event.is_set():
                        raise InterruptedError("ranking request cancelled")
                error = flight.get("error")
                if isinstance(error, BaseException):
                    raise error
                result = flight.get("result")
                if result is None:
                    raise RuntimeError("ranking cache flight completed without a result")
                return result
            finally:
                self._leave_flight(key, flight)
        try:
            cached = self._read(key, database_group)
            if cached is not None:
                flight["result"] = cached
                return cached
            while not self._compute_lock.acquire(timeout=0.05):
                if cancellation_event is not None and cancellation_event.is_set():
                    raise InterruptedError("ranking request cancelled")
            try:
                if flight["cancellation"].is_set():
                    raise InterruptedError("ranking request cancelled")
                if cancellation_event is not None and cancellation_event.is_set():
                    raise InterruptedError("ranking request cancelled")
                # Another key may have populated its own entry while this flight
                # waited for the one calculation slot.
                cached = self._read(key, database_group)
                if cached is not None:
                    flight["result"] = cached
                    return cached
                monitor: threading.Thread | None = None
                if cancellation_event is not None:
                    def relay_cancellation() -> None:
                        while not event.wait(0.05):
                            if cancellation_event.is_set():
                                with self._guard:
                                    if flight["waiters"] <= 1:
                                        flight["cancellation"].set()
                                return

                    monitor = threading.Thread(target=relay_cancellation, daemon=True)
                    monitor.start()
                with self._guard:
                    self._states[key] = "computing"
                if len(inspect.signature(compute).parameters) == 0:
                    result = cast(Callable[[], JsonObject], compute)()
                else:
                    result = compute(flight["cancellation"])
            finally:
                self._compute_lock.release()
            before = key
            after_value, _after_group = self._key_value(
                database, lottery_type, window, include_excluded
            )
            after_canonical = json.dumps(
                after_value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
            after = hashlib.sha256(after_canonical.encode()).hexdigest()
            if after == before:
                with suppress(OSError):
                    self._write(key, database_group, result, value)
            flight["result"] = result
            return result
        except BaseException as error:
            flight["error"] = error
            raise
        finally:
            with self._guard:
                if flight["waiters"] > 0:
                    flight["waiters"] -= 1
                self._flights.pop(key, None)
                self._states.pop(key, None)
                event.set()

    def _leave_flight(self, key: str, flight: _Flight) -> None:
        with self._guard:
            current = self._flights.get(key)
            if current is flight:
                flight["waiters"] -= 1
                if flight["waiters"] == 0:
                    flight["cancellation"].set()

    def _read(self, key: str, database_group: str) -> JsonObject | None:
        path = self.directory / f"rsc1-{database_group}-{key}.json"
        try:
            if path.is_symlink() or not path.is_file():
                return None
            parsed: object = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(parsed, dict):
                return None
            envelope = cast(dict[str, object], parsed)
            payload = envelope.get("payload")
            canonical = json.dumps(
                payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
            if envelope["sha256"] != hashlib.sha256(
                canonical.encode()
            ).hexdigest() or not isinstance(payload, dict):
                path.unlink(missing_ok=True)
                return None
            return cast(JsonObject, payload)
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            try:
                if path.is_file() and not path.is_symlink():
                    path.unlink(missing_ok=True)
            except OSError:
                pass
            return None

    def _write(
        self, key: str, database_group: str, result: JsonObject, key_value: dict[str, object]
    ) -> None:
        temporary: Path | None = None
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            payload = json.loads(json.dumps(result, ensure_ascii=False, allow_nan=False))
            canonical = json.dumps(
                payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
            envelope = {
                "sha256": hashlib.sha256(canonical.encode()).hexdigest(),
                "payload": payload,
                "key_value": key_value,
                "created_at": datetime.now(UTC).isoformat(),
            }
            temporary = (
                self.directory
                / f".rsc1-{database_group}-{key}-{os.getpid()}-{threading.get_ident()}.tmp"
            )
            target = self.directory / f"rsc1-{database_group}-{key}.json"
            temporary.write_text(json.dumps(envelope, ensure_ascii=False), encoding="utf-8")
            os.replace(temporary, target)
            self._remove_stale(database_group, key)
        except OSError:
            if temporary is not None:
                with suppress(OSError):
                    temporary.unlink(missing_ok=True)

    def _remove_stale(self, database_group: str, current_key: str) -> None:
        try:
            prefix = f"rsc1-{database_group}-{current_key}.json"
            for path in self.directory.glob("rsc1-*.json"):
                parts = path.name.split("-", 2)
                if (
                    len(parts) == 3
                    and parts[0] == "rsc1"
                    and parts[1] != database_group
                    and path.name != prefix
                    and path.is_file()
                    and not path.is_symlink()
                ):
                    path.unlink(missing_ok=True)
        except OSError:
            pass


__all__ = [
    "DatabaseIdentity",
    "OfficialRankingResultCache",
    "database_identity",
    "ranking_program_digest",
    "ranking_program_files",
]
