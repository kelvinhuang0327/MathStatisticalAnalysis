"""T539 research extensions and the verified historical reconstruction CLI.

The CLI reproduces the standard archive. Python research reads and extensions
must use the current worktree's selection boundary.
Writable reconstruction outputs continue to use the full SQLite backup path;
read-only real-data validation should use the APFS clone mode in
``msa_scratch_clone_guard``.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import itertools
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

try:
    from tools.msa_scratch_clone_guard import assert_clone_headroom
except ModuleNotFoundError:
    from msa_scratch_clone_guard import assert_clone_headroom

ROOT = Path(__file__).resolve().parents[1]
SCRATCH = Path("/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis/.task-data/_scratch")
FIELDS = ("strategy_id", "strategy_version", "min_history", "native_ticket_count")
VERIFIED_COMMIT = "c159da43ba79694d91c983f623d567560fe617a6"

# GLOB stops at NUL and CAST accepts numeric prefixes. Check the entire ID first.
_VISIBLE_ID = """
    typeof({column}) IN ('text', 'integer')
    AND length({column}) IN (8, 9)
    AND instr({column}, char(0)) = 0
    AND {column} NOT GLOB '*[^0-9]*'
    AND CAST({column} AS INTEGER) <= ?
"""


def _selection_end() -> int:
    # Import only on the research path. The CLI loads a pinned lottolab instead.
    from lottolab.application.holdout import promotion

    if promotion.ROOT != ROOT:
        raise ValueError("DAILY_539 experiment requires the current worktree's holdout policy")
    end = promotion.draw_upper_bound("DAILY_539", promotion.DrawReadMode.EXPERIMENT)
    if type(end) is not int or end <= 0:
        raise ValueError("DAILY_539 experiment requires selection_end")
    return end


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def readonly(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise ValueError(f"input does not exist: {path}")
    for suffix in ("-wal", "-journal"):
        sidecar = Path(str(path) + suffix)
        if sidecar.exists() and sidecar.stat().st_size:
            raise ValueError(f"input has an active SQLite sidecar: {sidecar}")
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)


def verify_producer(producer: Path, commit: str) -> str:
    """Check every archived src/tools file against the local pinned Git tree."""
    full = subprocess.check_output(
        ["git", "-C", str(ROOT), "rev-parse", "--verify", f"{commit}^{{commit}}"], text=True
    ).strip()
    if len(full) != 40:
        raise ValueError("expected a full SHA-1 commit")
    if full != VERIFIED_COMMIT:
        raise ValueError("producer commit has not passed the historical reproduction check")
    raw = subprocess.check_output(
        ["git", "-C", str(ROOT), "ls-tree", "-rz", "--full-tree", full, "--", "src", "tools"]
    )
    expected: set[Path] = set()
    for item in raw.split(b"\0"):
        if not item:
            continue
        header, name = item.split(b"\t", 1)
        mode, kind, blob = header.decode().split()
        if kind != "blob" or mode not in ("100644", "100755"):
            raise ValueError(f"unsupported producer file: {name!r}")
        rel = Path(os.fsdecode(name))
        path = producer / rel
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"missing or unsafe producer file: {rel}")
        data = path.read_bytes()
        actual = hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()
        if actual != blob:
            raise ValueError(f"producer differs from {full}: {rel}")
        expected.add(rel)
    for directory in ("src", "tools"):
        for path in (producer / directory).rglob("*"):
            if path.is_file() and path.relative_to(producer) not in expected:
                raise ValueError(f"unexpected producer file: {path}")
    return full


def load_producer(producer: Path) -> ModuleType:
    sys.path.insert(0, str(producer / "tools"))
    sys.path.insert(0, str(producer / "src"))
    module = importlib.import_module("run_daily539_t539_wave1")
    if (
        Path(str(module.__file__)).resolve()
        != (producer / "tools/run_daily539_t539_wave1.py").resolve()
    ):
        raise ValueError("loaded producer is not the requested archive")
    return module


def strategy_keys(items: list[dict[str, Any]]) -> set[tuple[Any, ...]]:
    keys = {tuple(item[field] for field in FIELDS) for item in items}
    if len(keys) != len(items):
        raise ValueError("duplicate strategy specifications")
    return keys


def consecutive(before: str, after: str) -> bool:
    a, b = int(before), int(after)
    return b == a + 1 or (b // 1000000 == a // 1000000 + 1 and b % 1000000 == 1)


def source_extension(
    old: sqlite3.Connection, source: sqlite3.Connection
) -> tuple[list[tuple[str, str, str]], list[tuple[str, str, str]]]:
    """Read a complete experimental prefix and only eligible additions."""
    return _source_extension(old, source, selection_end=_selection_end())


def _source_extension(
    old: sqlite3.Connection, source: sqlite3.Connection, *, selection_end: int | None
) -> tuple[list[tuple[str, str, str]], list[tuple[str, str, str]]]:
    history_filter = source_filter = ""
    params: tuple[int, ...] = ()
    if selection_end is not None:
        params = (selection_end,)
        eligible = _VISIBLE_ID.format(column="draw_id")
        if old.execute(
            f"SELECT 1 FROM source_draws WHERE NOT ({eligible}) LIMIT 1", params
        ).fetchone():
            raise ValueError("historical source_draws violates the DAILY_539 experiment boundary")
        history_filter = " WHERE " + eligible
        source_filter = " AND " + _VISIBLE_ID.format(column="draw_number")
    history = [
        (str(a), str(b), str(c))
        for a, b, c in old.execute(
            "SELECT draw_id, draw_date, main_numbers_json FROM source_draws"
            f"{history_filter} ORDER BY draw_date",
            params,
        )
    ]
    if not history:
        raise ValueError("historical source_draws is empty")
    if selection_end is not None:
        for before, after in itertools.pairwise(history):
            if not consecutive(before[0], after[0]) or after[1] <= before[1]:
                raise ValueError(f"gap or duplicate in history between {before[0]} and {after[0]}")
    existing = {draw_id: (date, json.loads(numbers)) for draw_id, date, numbers in history}
    rows = [
        (str(a), str(b), str(c))
        for a, b, c in source.execute(
            "SELECT draw_number, draw_date, main_numbers_json FROM draws "
            f"WHERE lottery_type = 'DAILY_539'{source_filter} ORDER BY draw_date",
            params,
        )
    ]
    added: list[tuple[str, str, str]] = []
    for draw_id, date, numbers in rows:
        parsed = json.loads(numbers)
        if (
            len(parsed) != 5
            or len(set(parsed)) != 5
            or any(type(n) is not int or n < 1 or n > 39 for n in parsed)
        ):
            raise ValueError(f"invalid draw: {draw_id}")
        if draw_id in existing:
            if existing[draw_id] != (date, parsed):
                raise ValueError(f"overlapping draw mismatch: {draw_id}")
        elif date <= history[-1][1]:
            raise ValueError(f"new source draw precedes historical end: {draw_id}")
        else:
            added.append((draw_id, date, json.dumps(parsed, separators=(",", ":"))))
    if not added:
        raise ValueError("no new draws")
    if not consecutive(history[-1][0], added[0][0]):
        raise ValueError("gap at extension boundary")
    for before, after in itertools.pairwise(added):
        if not consecutive(before[0], after[0]) or after[1] <= before[1]:
            raise ValueError(f"gap between {before[0]} and {after[0]}")
    return history, added


def extend(
    historical: Path, draws_path: Path, output: Path, runner: ModuleType, commit: str
) -> None:
    """Build a scratch research extension, never truncating an ineligible parent."""
    _extend(historical, draws_path, output, runner, commit, selection_end=_selection_end())


def _extend(
    historical: Path,
    draws_path: Path,
    output: Path,
    runner: ModuleType,
    commit: str,
    *,
    selection_end: int | None,
) -> None:
    output = output.resolve()
    if not output.is_relative_to(SCRATCH.resolve()) or output in (
        historical.resolve(),
        draws_path.resolve(),
    ):
        raise ValueError("output must be a new file beneath the approved scratch root")
    before_hash = sha256_file(draws_path)
    with readonly(historical) as old, readonly(draws_path) as source:
        metadata = old.execute("SELECT * FROM run_metadata").fetchall()
        if len(metadata) != 1:
            raise ValueError("historical input must contain exactly one run")
        (
            old_run,
            schema,
            lottery,
            _endpoint,
            _old_hash,
            _old_date,
            _old_commit,
            strategy_json,
            _status,
        ) = metadata[0]
        specs = runner.BIGLOTTO68_TO_T539_CROSS_LOTTERY_R2_STRATEGY_SPECS
        payload = runner._strategy_set_payload(specs)
        if strategy_keys(json.loads(strategy_json)) != strategy_keys(payload):
            raise ValueError("producer strategy set differs from historical metadata")
        history, added = _source_extension(old, source, selection_end=selection_end)
        if sha256_file(draws_path) != before_hash:
            raise ValueError("source database changed while being read")
        run_id = f"T539_EXTEND_{added[-1][0]}_{commit[:8]}"
        output.parent.mkdir(parents=True, exist_ok=True)
        assert_clone_headroom(historical, output.parent)
        fd = os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        with sqlite3.connect(output) as out:
            old.backup(out)
            out.execute(
                "CREATE TABLE extension_lineage "
                "(run_id TEXT PRIMARY KEY, parent_run_id TEXT NOT NULL)"
            )
            out.execute("INSERT INTO extension_lineage VALUES (?, ?)", (run_id, old_run))
            out.execute(
                "INSERT INTO run_metadata VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    schema,
                    lottery,
                    f"file:{draws_path.resolve()}",
                    before_hash,
                    added[-1][1],
                    commit,
                    strategy_json,
                    "IN_PROGRESS",
                ),
            )
            start_order = (
                int(out.execute("SELECT MAX(draw_order) FROM source_draws").fetchone()[0]) + 1
            )
            out.executemany(
                "INSERT INTO source_draws VALUES (?, ?, ?, ?, ?)",
                [
                    (draw_id, lottery, date, numbers, start_order + i)
                    for i, (draw_id, date, numbers) in enumerate(added)
                ],
            )
            all_draws = [
                runner.SourceDraw(draw_id, date, tuple(json.loads(numbers)))
                for draw_id, date, numbers in history + added
            ]
            for spec in specs:
                out.execute(
                    "INSERT INTO strategy_coverage VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, ?)",
                    (
                        run_id,
                        spec.strategy_id,
                        spec.strategy_version,
                        lottery,
                        spec.native_ticket_count,
                        spec.min_history,
                        added[0][0],
                        len(added),
                        "PENDING",
                    ),
                )
            out.commit()
            for index in range(len(history), len(all_draws)):
                for spec in specs:
                    runner._target_rows(out, run_id, all_draws, spec, commit, before_hash, index)
                out.commit()
                print(
                    f"processed {index - len(history) + 1}/{len(added)} {all_draws[index].draw_id}",
                    flush=True,
                )
            runner._refresh_coverage(out, run_id, specs)
            failures = out.execute(
                "SELECT COUNT(*) FROM failure_ledger WHERE run_id=?", (run_id,)
            ).fetchone()[0]
            out.execute(
                "UPDATE run_metadata SET status=? WHERE run_id=?",
                ("PARTIAL" if failures else "COMPLETE", run_id),
            )
            out.commit()
            print(
                f"run_id={run_id} new_draws={len(added)} failures={failures} "
                f"source_sha256={before_hash}",
                flush=True,
            )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--historical", type=Path, required=True)
    parser.add_argument("--draws", type=Path, required=True)
    parser.add_argument("--producer", type=Path, required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    commit = verify_producer(args.producer, args.commit)
    runner = load_producer(args.producer)
    # The verified historical CLI must reproduce the full archive (PR #531).
    _extend(args.historical, args.draws, args.output, runner, commit, selection_end=None)


if __name__ == "__main__":
    main()
