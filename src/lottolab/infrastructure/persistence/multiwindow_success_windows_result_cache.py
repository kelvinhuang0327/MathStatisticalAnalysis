"""Small, validated disk cache for multi-window success-window responses."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import threading
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import NotRequired, TypedDict, TypeVar, cast

from lottolab.infrastructure.persistence.official_ranking_result_cache import (
    database_identity,
)

_JsonObject = dict[str, object]
_Result = TypeVar("_Result")
_CACHE_PREFIX = "mwsw1-"
_MAX_CACHE_BYTES = 50 * 1024 * 1024


class _Flight(TypedDict):
    event: threading.Event
    result: NotRequired[object]
    error: NotRequired[BaseException]


def _module_digest(project_root: Path) -> str:
    """Hash only modules that form this feature's reader and response path."""
    relative_paths = (
        "src/lottolab/interfaces/api/multiwindow_success_windows.py",
        "src/lottolab/application/multiwindow_success_windows.py",
        "src/lottolab/infrastructure/persistence/multiwindow_success_windows_repositories.py",
        "src/lottolab/application/holdout/promotion.py",
        "src/lottolab/application/t539_historical.py",
        "src/lottolab/infrastructure/persistence/t539_historical_repositories.py",
        "src/lottolab/domain/prize_evaluation.py",
        "src/lottolab/infrastructure/persistence/multiwindow_success_windows_result_cache.py",
    )
    hasher = hashlib.sha256()
    for relative_text in relative_paths:
        relative = relative_text.encode("utf-8")
        content_digest = hashlib.sha256((project_root / relative_text).read_bytes()).digest()
        hasher.update(len(relative).to_bytes(4, "big"))
        hasher.update(relative)
        hasher.update(content_digest)
    return hasher.hexdigest()


def multiwindow_success_windows_program_digest(project_root: Path) -> str:
    """Return a stable fingerprint for the multi-window response computation."""
    return _module_digest(project_root.resolve())


class MultiWindowSuccessWindowsResultCache:
    """Atomic JSON cache with per-key single-flight computation and a byte limit."""

    def __init__(
        self,
        directory: Path,
        *,
        program_digest: Callable[[], str],
        max_bytes: int = _MAX_CACHE_BYTES,
    ) -> None:
        self.directory = directory
        self._program_digest = program_digest
        self._max_bytes = max(0, max_bytes)
        self._guard = threading.Lock()
        self._flights: dict[str, _Flight] = {}

    def key(
        self,
        database: Path,
        lottery_type: str,
        run_id: str,
        selection_end_draw_id: str,
    ) -> str:
        identity = database_identity(database).__dict__
        with database.resolve(strict=True).open("rb") as stream:
            header = stream.read(100)
        value: dict[str, object] = {
            "database": identity,
            "sqlite_header_versions": list(header[18:20]),
            "sqlite_version_valid_for": int.from_bytes(header[92:96], "big"),
            "program": self._program_digest(),
            "lottery_type": lottery_type,
            "run_id": run_id,
            "selection_end_draw_id": selection_end_draw_id,
        }
        value = cast(dict[str, object], json.loads(json.dumps(value)))
        canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def get_or_compute(
        self,
        key: str,
        *,
        compute: Callable[[], _Result],
        encode: Callable[[_Result], _JsonObject | None],
        decode: Callable[[_JsonObject], _Result],
        key_is_current: Callable[[], bool],
    ) -> _Result:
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
            if "result" not in flight:
                raise RuntimeError("multi-window cache flight completed without a result")
            return cast(_Result, flight["result"])

        try:
            cached = self._read(key)
            if cached is not None:
                try:
                    decoded = decode(cached)
                except (TypeError, ValueError):
                    self._remove(key)
                else:
                    if key_is_current():
                        with suppress(OSError):
                            os.utime(self.directory / f"{_CACHE_PREFIX}{key}.json", None)
                        flight["result"] = decoded
                        return decoded
                    self._remove(key)

            result = compute()
            payload = encode(result)
            if payload is not None and key_is_current():
                with suppress(OSError, TypeError, ValueError):
                    self._write(key, payload)
            flight["result"] = result
            return result
        except BaseException as error:
            flight["error"] = error
            raise
        finally:
            with self._guard:
                self._flights.pop(key, None)
                event.set()

    def _read(self, key: str) -> _JsonObject | None:
        path = self.directory / f"{_CACHE_PREFIX}{key}.json"
        try:
            if self.directory.is_symlink() or path.is_symlink() or not path.is_file():
                return None
            parsed: object = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(parsed, dict):
                self._remove(key)
                return None
            envelope = cast(dict[str, object], parsed)
            payload_value = envelope.get("payload")
            if not isinstance(payload_value, dict) or envelope.get("key") != key:
                self._remove(key)
                return None
            payload = cast(_JsonObject, json.loads(json.dumps(payload_value)))
            canonical = json.dumps(
                payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
            expected = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            if envelope.get("sha256") != expected:
                self._remove(key)
                return None
            return payload
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            self._remove(key)
            return None

    def _write(self, key: str, result: _JsonObject) -> None:
        temporary: Path | None = None
        try:
            payload = cast(
                _JsonObject,
                json.loads(json.dumps(result, ensure_ascii=False, allow_nan=False)),
            )
            canonical = json.dumps(
                payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
            envelope = {
                "key": key,
                "sha256": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
                "payload": payload,
            }
            encoded = json.dumps(
                envelope, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
            if len(encoded) > self._max_bytes:
                return
            self.directory.mkdir(parents=True, exist_ok=True)
            if self.directory.is_symlink():
                return
            lock_path = self.directory / f".{_CACHE_PREFIX}lock"
            with lock_path.open("a+b") as lock_stream:
                fcntl.flock(lock_stream.fileno(), fcntl.LOCK_EX)
                temporary = self.directory / (
                    f".{_CACHE_PREFIX}{key}-{os.getpid()}-{threading.get_ident()}.tmp"
                )
                target = self.directory / f"{_CACHE_PREFIX}{key}.json"
                temporary.write_bytes(encoded)
                os.replace(temporary, target)
                self._prune_locked()
        except OSError:
            if temporary is not None:
                with suppress(OSError):
                    temporary.unlink(missing_ok=True)

    def _prune_locked(self) -> None:
        files: list[tuple[int, int, Path]] = []
        total = 0
        try:
            for path in self.directory.glob(f"{_CACHE_PREFIX}*.json"):
                if path.is_symlink() or not path.is_file():
                    continue
                metadata = path.stat()
                total += metadata.st_size
                files.append((metadata.st_mtime_ns, metadata.st_size, path))
            for _modified_ns, size, path in sorted(files):
                if total <= self._max_bytes:
                    break
                with suppress(OSError):
                    path.unlink(missing_ok=True)
                    total -= size
        except OSError:
            return

    def _remove(self, key: str) -> None:
        path = self.directory / f"{_CACHE_PREFIX}{key}.json"
        try:
            if not self.directory.is_symlink() and not path.is_symlink():
                path.unlink(missing_ok=True)
        except OSError:
            return


__all__ = [
    "MultiWindowSuccessWindowsResultCache",
    "multiwindow_success_windows_program_digest",
]
