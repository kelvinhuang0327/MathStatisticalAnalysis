#!/usr/bin/env python3
"""Run one acceptance report on a private verified APFS clone.

Exclusion covers only writers using the same database writer-lock protocol.
A forced termination can leave the helper's temporary files behind. A zero
exit without --base means a report was written, not that a comparison passed.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import sqlite3
import stat
import sys
from collections.abc import Generator, Sequence
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import cast

if not __package__:
    _ROOT = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(_ROOT), str(_ROOT / "src")]

from lottolab.infrastructure.persistence.database_registry import RegistryError, verify_registry
from lottolab.infrastructure.persistence.project_database_paths import canonical_project_root
from tools import msa_acceptance_report, msa_ranking_acceptance
from tools.msa_scratch_clone_guard import (
    ActiveMergeWriteError,
    TemporaryApfsReadonlyScratchDbClone,
    pre_import_hint,
)


class WriterBusyError(PermissionError):
    """The registered database is exclusively locked."""


def _checked_path(path: Path, *, directory: bool = False) -> os.stat_result:
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError(f"path must be absolute without parent traversal: {path}")
    current = Path(path.anchor)
    for component in path.parts[1:]:
        current /= component
        info = current.lstat()
        if stat.S_ISLNK(info.st_mode):
            raise ValueError(f"symlink in path: {current}")
        if current != path and not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"not a directory: {current}")
    info = path.lstat()
    if directory:
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"not a directory: {path}")
    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
        raise ValueError(f"not an owner-owned regular file without hardlinks: {path}")
    return info


def _signature(info: os.stat_result) -> tuple[int, int, int, int, int, int]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _source(root: Path) -> tuple[Path, str]:
    directory = root / "data" / "databases"
    registry = directory / "database-locations.json"
    _checked_path(registry)
    verification = verify_registry(root)
    if verification.status != "OK" or verification.registry_sha256 is None:
        raise ValueError(f"registry verification is {verification.status}")
    contents = registry.read_bytes()
    if hashlib.sha256(contents).hexdigest() != verification.registry_sha256:
        raise ValueError("registry changed while reading source")
    payload: object = json.loads(contents)
    if not isinstance(payload, dict):
        raise ValueError("invalid database registry")
    registry_data = cast(dict[str, object], payload)
    if registry_data.get("version") != 1:
        raise ValueError("invalid database registry")
    bindings: object = registry_data.get("read_databases")
    if not isinstance(bindings, dict):
        raise ValueError("invalid read database registry")
    name = cast(dict[str, object], bindings).get("LOTTOLAB_REPLAY_BACKFILL_DB")
    if not isinstance(name, str) or not name or Path(name).name != name or name in {".", ".."}:
        raise ValueError("registered replay source must be a direct database filename")
    source = directory / name
    _checked_path(source)
    # The parsed registry must be the same version verified by its changelog.
    again = verify_registry(root)
    if again.status != "OK" or again.registry_sha256 != verification.registry_sha256:
        raise ValueError("registry changed while selecting source")
    return source, verification.registry_sha256


@contextmanager
def _shared_writer_lock(
    source: Path, root: Path
) -> Generator[tuple[int, Path, tuple[int, int, int, int, int, int]]]:
    lock = root / "data" / "databases" / "locks" / f"{source.name}.writer.lock"
    before = _checked_path(lock)
    fd = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        opened = os.fstat(fd)
        if _signature(opened) != _signature(before) or _signature(
            _checked_path(lock)
        ) != _signature(opened):
            raise ValueError("writer lock identity changed while opening")
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise WriterBusyError(f"writer lock is held: {lock}") from exc
        try:
            yield fd, lock, _signature(opened)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _no_lease(source: Path, root: Path) -> None:
    lease = root / "data" / "databases" / "locks" / f"{source.name}.lease.json"
    try:
        lease.lstat()
    except FileNotFoundError:
        return
    raise ActiveMergeWriteError(f"writer lease exists: {lease}")


def _new_output(root: Path, output: Path) -> Path:
    scratch = root / ".task-data" / "_scratch"
    if (
        not output.is_absolute()
        or ".." in output.parts
        or output == scratch
        or not output.is_relative_to(scratch)
    ):
        raise ValueError("output must be a new directory below project .task-data/_scratch")
    if "b649" in str(output).casefold() or any(p.casefold() == "lotterynew" for p in output.parts):
        raise ValueError("output contains a protected path component")
    _checked_path(output.parent, directory=True)
    output.mkdir(mode=0o700)  # exclusive: never reuse or overwrite an existing directory
    _checked_path(output, directory=True)
    return output


def run(args: argparse.Namespace, *, root: Path) -> int:
    source, registry_hash = _source(root)
    initial_source = _signature(_checked_path(source))
    output = _new_output(root, cast(Path, args.out_dir))
    output_identity = _signature(_checked_path(output, directory=True))[:2]
    with ExitStack() as stack:
        lease = source.parent / "locks" / f"{source.name}.lease.json"
        use_backup = getattr(args, "allow_pre_import_backup", False) and os.path.lexists(lease)
        context = TemporaryApfsReadonlyScratchDbClone(
            source, output, purpose="single acceptance report", allow_pre_import_backup=use_backup
        )
        try:
            if use_backup:
                clone = stack.enter_context(context)
                if context.backup is None:
                    raise ValueError("lease disappeared before backup selection")
                if _source(root) != (source, registry_hash):
                    raise ValueError("registered source changed during clone")
                if _signature(_checked_path(output, directory=True))[:2] != output_identity:
                    raise ValueError("output directory changed during clone")
            else:
                with _shared_writer_lock(source, root) as (fd, lock, lock_identity):
                    _no_lease(source, root)
                    current_source, current_hash = _source(root)
                    source_before = _signature(_checked_path(source))
                    if source_before != initial_source:
                        raise ValueError("source identity changed before clone")
                    if (current_source, current_hash) != (source, registry_hash):
                        raise ValueError("registered source changed")
                    clone = stack.enter_context(context)
                    if _signature(_checked_path(source)) != source_before:
                        raise ValueError("source identity changed during clone")
                    if (
                        _signature(os.fstat(fd)) != lock_identity
                        or _signature(_checked_path(lock)) != lock_identity
                    ):
                        raise ValueError("writer lock identity changed during clone")
                    if _source(root) != (source, registry_hash):
                        raise ValueError("registered source changed during clone")
                    if _signature(_checked_path(output, directory=True))[:2] != output_identity:
                        raise ValueError("output directory changed during clone")
                    _no_lease(source, root)
        except (OSError, RuntimeError, ValueError):
            stack.close()
            # Allow the suggested command to reuse this new output name.
            with suppress(OSError):
                if _signature(_checked_path(output, directory=True))[:2] == output_identity:
                    output.rmdir()
            raise
        report_args = ["--db", str(clone), "--out-dir", str(output)]
        for name in ("lottery", "window"):
            for value in cast(list[str] | None, getattr(args, name)) or []:
                report_args.extend((f"--{name}", value))
        if args.base is not None:
            report_args.extend(("--base", str(args.base)))
        if args.skip_structural:
            report_args.append("--skip-structural")
        if args.strict:
            report_args.append("--strict")
        if args.base is None and not args.strict:
            print("Report only: no baseline comparison was requested.")
        if context.backup:
            print(context.backup.notice, flush=True)
            return msa_acceptance_report.main(report_args, pre_import_notice=context.backup.notice)
        return msa_acceptance_report.main(report_args)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--base", type=Path)
    parser.add_argument("--lottery", choices=msa_ranking_acceptance.LOTTERIES, action="append")
    parser.add_argument("--window", choices=msa_ranking_acceptance.WINDOWS, action="append")
    parser.add_argument("--skip-structural", action="store_true")
    parser.add_argument("--strict", action="store_true")
    parser.add_argument(
        "--allow-pre-import-backup", action="store_true",
        help="use the verified pre-import state during a merge lease",
    )
    args = parser.parse_args(argv)
    if args.strict and not args.window:
        print("NOT COMPARABLE: --strict requires an explicit --window", file=sys.stderr)
        return 2
    try:
        return run(args, root=canonical_project_root())
    except (OSError, RuntimeError, sqlite3.Error, ValueError, RegistryError) as exc:
        print(f"ACCEPTANCE ERROR: {exc}", file=sys.stderr)
        if not args.allow_pre_import_backup and isinstance(
            exc, (WriterBusyError, ActiveMergeWriteError)
        ):
            pre_import_hint(__file__, sys.argv[1:] if argv is None else argv)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
