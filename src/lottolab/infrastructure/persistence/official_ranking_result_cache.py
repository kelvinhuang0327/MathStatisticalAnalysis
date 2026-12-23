"""Validated disk cache for official replay ranking JSON responses."""

from __future__ import annotations

import hashlib
import json
import os
import threading
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import NotRequired, TypedDict, cast

JsonObject = dict[str, object]


class _Flight(TypedDict):
    event: threading.Event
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


def ranking_program_digest(project_root: Path, *, manifest_path: Path | None = None) -> str:
    """Hash ranking, strategy, registry, and configuration inputs on every request."""
    explicit = (
        "src/lottolab/interfaces/api/replay_backfill.py",
        "src/lottolab/infrastructure/persistence/official_ranking_result_cache.py",
        "src/lottolab/infrastructure/persistence/replay_backfill_store.py",
        "src/lottolab/infrastructure/persistence/replay_official_ranking_reads.py",
        "src/lottolab/infrastructure/persistence/project_database_paths.py",
        "src/lottolab/application/replay_official_ranking.py",
        "src/lottolab/application/ranking_family_verdict.py",
        "src/lottolab/application/win_rate_multiple_comparison.py",
        "src/lottolab/application/replay_strategy_inventory.py",
        "src/lottolab/domain/draws.py",
        "src/lottolab/domain/historical_replay.py",
        "src/lottolab/domain/replay_strategy_inventory.py",
        "src/lottolab/strategies/catalog.py",
    )
    selected = {project_root / relative for relative in explicit}
    strategies = project_root / "src/lottolab/strategies"
    if strategies.is_dir():
        selected.update(
            path
            for path in strategies.rglob("*")
            if path.is_file() and not path.is_symlink() and path.suffix.lower() in {".py", ".json"}
        )
    config = project_root / "config"
    if config.is_dir():
        selected.update(
            path
            for path in config.rglob("*")
            if path.is_file() and path.suffix.lower() in {".json", ".yaml", ".yml", ".toml"}
        )
    previous: dict[str, object] = {}
    if manifest_path is not None:
        try:
            parsed: object = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                manifest = cast(dict[str, object], parsed)
                files = manifest.get("files")
                if isinstance(files, dict):
                    previous = cast(dict[str, object], files)
        except (OSError, ValueError):
            pass
    current: dict[str, dict[str, object]] = {}
    hasher = hashlib.sha256()
    for path in sorted(selected):
        if not path.is_file() or path.is_symlink():
            continue
        relative_text = path.relative_to(project_root).as_posix()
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
    if manifest_path is not None and current != previous:
        temporary = manifest_path.with_name(f".{manifest_path.name}.{os.getpid()}.tmp")
        try:
            manifest_path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(
                json.dumps({"files": current}, sort_keys=True, separators=(",", ":")),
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

    def key(self, database: Path, lottery_type: str, window: str, include_excluded: bool) -> str:
        value, _database_group = self._key_value(database, lottery_type, window, include_excluded)
        canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(canonical.encode()).hexdigest()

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

    def get_or_compute(
        self,
        database: Path,
        lottery_type: str,
        window: str,
        include_excluded: bool,
        compute: Callable[[], JsonObject],
    ) -> JsonObject:
        value, database_group = self._key_value(database, lottery_type, window, include_excluded)
        canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        key = hashlib.sha256(canonical.encode()).hexdigest()
        with self._guard:
            flight = self._flights.get(key)
            leader = flight is None
            if flight is None:
                flight = _Flight(event=threading.Event())
                self._flights[key] = flight
        event = flight["event"]
        if not leader:
            event.wait()
            error = flight.get("error")
            if isinstance(error, BaseException):
                raise error
            result = flight.get("result")
            if result is None:
                raise RuntimeError("ranking cache flight completed without a result")
            return result
        try:
            cached = self._read(key, database_group)
            if cached is not None:
                flight["result"] = cached
                return cached
            before = key
            result = compute()
            after_value, _after_group = self._key_value(
                database, lottery_type, window, include_excluded
            )
            after_canonical = json.dumps(
                after_value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
            after = hashlib.sha256(after_canonical.encode()).hexdigest()
            if after == before:
                with suppress(OSError):
                    self._write(key, database_group, result)
            flight["result"] = result
            return result
        except BaseException as error:
            flight["error"] = error
            raise
        finally:
            with self._guard:
                self._flights.pop(key, None)
                event.set()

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

    def _write(self, key: str, database_group: str, result: JsonObject) -> None:
        temporary: Path | None = None
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            payload = json.loads(json.dumps(result, sort_keys=True, ensure_ascii=False))
            canonical = json.dumps(
                payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
            envelope = {
                "sha256": hashlib.sha256(canonical.encode()).hexdigest(),
                "payload": payload,
            }
            temporary = (
                self.directory
                / f".rsc1-{database_group}-{key}-{os.getpid()}-{threading.get_ident()}.tmp"
            )
            target = self.directory / f"rsc1-{database_group}-{key}.json"
            temporary.write_text(
                json.dumps(envelope, sort_keys=True, ensure_ascii=False), encoding="utf-8"
            )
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
]
