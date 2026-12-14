#!/usr/bin/env python3
"""Extend a P638 replay using a verified, archived historical producer.

All database inputs are read-only; all outputs must be new files under the
project's task scratch directory. The producer is checked against its Git tree
and against both historical replay and ranking records before new work starts.
The CLI reconstructs standard history. Python research reads and extensions
use the current worktree's POWER_LOTTO selection boundary.
Writable replay outputs continue to use the full SQLite backup path; read-only
real-data validation should use the APFS clone mode in ``msa_scratch_clone_guard``.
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
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

try:
    from tools.msa_scratch_clone_guard import assert_clone_headroom
except ModuleNotFoundError:
    from msa_scratch_clone_guard import assert_clone_headroom

SCRATCH_ROOT = Path(
    "/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis/.task-data/_scratch"
)
PROJECT_ROOT = Path("/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis")

# GLOB stops at NUL and CAST accepts numeric prefixes. Check the entire ID first.
_VISIBLE_NUMBER = """
    typeof(draw_number) IN ('text', 'integer')
    AND length(draw_number) IN (8, 9)
    AND instr(draw_number, char(0)) = 0
    AND draw_number NOT GLOB '*[^0-9]*'
    AND CAST(draw_number AS INTEGER) <= ?
"""


def _selection_end() -> int:
    # Importing the worktree package in the CLI would shadow the pinned producer.
    from lottolab.application.holdout import promotion

    if Path(__file__).resolve().parents[1] != promotion.ROOT:
        raise ValueError("POWER_LOTTO experiment requires the current worktree's holdout policy")
    end = promotion.draw_upper_bound("POWER_LOTTO", promotion.DrawReadMode.EXPERIMENT)
    if type(end) is not int or end <= 0:
        raise ValueError("POWER_LOTTO experiment requires selection_end")
    return end


def readonly(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    connection.execute("PRAGMA query_only=ON")
    return connection


def digest_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def copy_replay(source_path: Path, output: Path) -> None:
    """Create the writable replay output only when full-copy space is available."""
    assert_clone_headroom(source_path, output.parent)
    with readonly(source_path) as source, sqlite3.connect(output) as destination:
        source.backup(destination)


def output_path(path: Path) -> Path:
    resolved = path.resolve()
    root = SCRATCH_ROOT.resolve()
    if not resolved.is_relative_to(root) or resolved == root:
        raise ValueError(f"output outside task scratch: {path}")
    if resolved.exists():
        raise FileExistsError(f"output already exists: {resolved}")
    if not resolved.parent.is_dir():
        raise ValueError(f"output parent does not exist: {resolved.parent}")
    return resolved


def verify_producer(producer: Path, commit: str) -> str:
    full = subprocess.check_output(
        ["git", "-C", str(PROJECT_ROOT), "rev-parse", "--verify", f"{commit}^{{commit}}"], text=True
    ).strip()
    if len(full) != 40 or commit != full:
        raise ValueError("producer commit must be its complete Git SHA")
    listing = subprocess.check_output(
        ["git", "-C", str(PROJECT_ROOT), "ls-tree", "-rz", "--full-tree", full, "src"]
    )
    expected: set[Path] = set()
    for entry in listing.split(b"\0"):
        if not entry:
            continue
        header, name = entry.split(b"\t", 1)
        mode, kind, oid = header.split(b" ")
        if kind != b"blob" or mode not in (b"100644", b"100755"):
            raise ValueError(f"unsupported source tree entry: {name!r}")
        rel = Path(os.fsdecode(name))
        expected.add(rel)
        file = producer / rel
        if file.is_symlink() or not file.is_file():
            raise ValueError(f"missing or unsafe producer file: {rel}")
        data = file.read_bytes()
        actual = hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()
        if actual != oid.decode():
            raise ValueError(f"producer differs from commit: {rel}")
    actual_files = {
        p.relative_to(producer)
        for p in (producer / "src").rglob("*")
        if p.is_file() or p.is_symlink()
    }
    if actual_files != expected:
        raise ValueError(
            "producer source files differ from commit: "
            f"extra={sorted(actual_files - expected)[:3]} "
            f"missing={sorted(expected - actual_files)[:3]}"
        )
    return full


def read_draws(connection: sqlite3.Connection, run_id: str, wave: Any) -> tuple[Any, ...]:
    """Reject the entire selected replay run if it cannot be used for research."""
    return _read_draws(connection, run_id, wave, selection_end=_selection_end())


def _read_draws(
    connection: sqlite3.Connection, run_id: str, wave: Any, *, selection_end: int | None
) -> tuple[Any, ...]:
    clause = ""
    params: tuple[object, ...] = (run_id,)
    if selection_end is not None:
        params = (run_id, selection_end)
        if connection.execute(
            f"SELECT 1 FROM draws WHERE run_id=? AND NOT ({_VISIBLE_NUMBER}) LIMIT 1", params
        ).fetchone():
            raise ValueError("historical replay violates the POWER_LOTTO experiment boundary")
        clause = " AND " + _VISIBLE_NUMBER
    records: list[Any] = []
    for n, date, main, second, ref in connection.execute(
        "SELECT draw_number, draw_date, main_numbers_json, second_number, source_reference "
        f"FROM draws WHERE run_id=?{clause}",
        params,
    ):
        if selection_end is not None and (type(second) is not int or not 1 <= second <= 8):
            raise ValueError(f"invalid second zone for {n}")
        records.append(
            wave.PowerLottoDrawRecord(
                str(n), str(date), tuple(json.loads(main)), int(second), str(ref)
            )
        )
    draws = wave.normalize_draws(records)
    if selection_end is not None:
        _validate_history(draws, selection_end)
    return draws


def _validate_history(draws: tuple[Any, ...], selection_end: int) -> None:
    if not draws:
        raise ValueError("historical replay is empty")
    for draw in draws:
        number = str(draw.draw_number)
        if (
            len(number) not in (8, 9)
            or not number.isascii()
            or not number.isdecimal()
            or int(number) > selection_end
        ):
            raise ValueError("historical replay violates the POWER_LOTTO experiment boundary")
    for before, after in itertools.pairwise(draws):
        a, b = int(before.draw_number), int(after.draw_number)
        if b == a:
            raise ValueError(f"duplicate draw number: {b}")
        if after.draw_date < before.draw_date or not (
            b == a + 1 or (b // 1000000 == a // 1000000 + 1 and b % 1000000 == 1)
        ):
            raise ValueError(f"gap or incorrect order between {a} and {b}")


def extend_draws(
    old: tuple[Any, ...], db: sqlite3.Connection, wave: Any
) -> tuple[tuple[Any, ...], int]:
    """Append only eligible research draws, including the selection endpoint."""
    return _extend_draws(old, db, wave, selection_end=_selection_end())


def _extend_draws(
    old: tuple[Any, ...], db: sqlite3.Connection, wave: Any, *, selection_end: int | None
) -> tuple[tuple[Any, ...], int]:
    clause = ""
    params: tuple[int, ...] = ()
    if selection_end is not None:
        _validate_history(old, selection_end)
        clause = " AND " + _VISIBLE_NUMBER
        params = (selection_end,)
    by_id = {d.draw_number: d for d in old}
    additions: list[Any] = []
    for number, date, main_json, special_json, ref in db.execute(
        "SELECT draw_number,draw_date,main_numbers_json,special_numbers_json,source_reference "
        f"FROM draws WHERE lottery_type='POWER_LOTTO'{clause}",
        params,
    ):
        special: Any = json.loads(special_json)
        if not isinstance(special, list):
            raise ValueError(f"invalid second zone for {number}")
        special_values = cast(list[Any], special)
        if len(special_values) != 1 or (
            selection_end is not None
            and (type(special_values[0]) is not int or not 1 <= special_values[0] <= 8)
        ):
            raise ValueError(f"invalid second zone for {number}")
        record = wave.PowerLottoDrawRecord(
            str(number),
            str(date),
            tuple(sorted(json.loads(main_json))),
            int(special_values[0]),
            str(ref or ""),
        )
        previous = by_id.get(record.draw_number)
        if previous is not None:
            if (record.draw_date, record.main_numbers, record.second_number) != (
                previous.draw_date,
                previous.main_numbers,
                previous.second_number,
            ):
                raise ValueError(f"overlapping draw differs: {number}")
        else:
            if (record.draw_date, int(record.draw_number)) <= (
                old[-1].draw_date,
                int(old[-1].draw_number),
            ):
                raise ValueError(f"draw before cutoff missing from replay: {number}")
            additions.append(record)
    result = wave.normalize_draws((*old, *additions))
    if tuple(result[: len(old)]) != old:
        raise ValueError("new draws did not append chronologically")
    if not additions:
        raise ValueError("no new draws")
    if selection_end is not None:
        _validate_history(result, selection_end)
    return result, len(additions)


def selected(wave: Any, ranking: Any) -> tuple[Any, ...]:
    _, _, minimum, _ = wave._import_ssot()
    return tuple(
        replace(s, min_history=max(s.min_history, minimum))
        for s in wave.select_wave1_strategies(
            ranking.CURRENT_STRATEGIES, selected_ids=ranking.CURRENT_SELECTED_STRATEGY_IDS
        )
    )


def verify_sample(
    connection: sqlite3.Connection,
    run_id: str,
    draws: tuple[Any, ...],
    strategies: tuple[Any, ...],
    wave: Any,
) -> None:
    identities = {(s.strategy_id, s.strategy_version) for s in strategies}
    old = set(
        connection.execute(
            "SELECT strategy_id,strategy_version FROM strategy_ledger "
            "WHERE run_id=? AND selected=1",
            (run_id,),
        )
    )
    if identities != old or len(identities) != len(strategies):
        raise ValueError(
            f"strategy mismatch candidate-only={sorted(identities - old)} "
            f"formal-only={sorted(old - identities)}"
        )
    if len(draws) < 1500:
        raise ValueError("at least 1500 old draws required for historical producer validation")
    indices = sorted(set((0, 499, 1499, *range(len(draws) - 5, len(draws)))))
    _, _, _, predict = wave._import_ssot()
    closure = importlib.import_module(
        "lottolab.strategies.adapters.base"
    ).SourceNativePortfolioClosure
    checked_tickets = 0
    for idx in indices:
        target = draws[idx]
        history = draws[:idx]
        payload = wave._history_payload(history)
        for strategy in strategies:
            key = (run_id, strategy.strategy_id, strategy.strategy_version, target.draw_number)
            row = connection.execute(
                "SELECT status FROM strategy_targets WHERE run_id=? AND strategy_id=? "
                "AND strategy_version=? AND target_draw_number=?",
                key,
            ).fetchone()
            if row is None:
                raise ValueError(f"missing old target: {key}")
            try:
                if len(history) < strategy.min_history:
                    status = wave.TARGET_STATUS_EXCLUDED_INSUFFICIENT_HISTORY
                    tickets: tuple[Any, ...] = ()
                else:
                    tickets = wave._invoke_strategy(strategy, payload)
                    second = predict(list(payload))
                    if any(ticket[1] != second for ticket in tickets):
                        raise ValueError("second zone disagrees with SSOT")
                    status = wave.TARGET_STATUS_COMPLETE
            except closure:
                status = wave.TARGET_STATUS_EXCLUDED_SOURCE_NATIVE_PORTFOLIO_CLOSURE
                tickets = ()
            if status != row[0]:
                raise ValueError(f"target status mismatch: {key} expected={row[0]} actual={status}")
            expected = list(
                connection.execute(
                    "SELECT t.ticket_position,t.predicted_main_numbers_json,"
                    "t.predicted_second_number,s.zone1_hits,s.zone2_hit FROM tickets t "
                    "JOIN scores s USING(run_id,strategy_id,strategy_version,"
                    "target_draw_number,ticket_position) WHERE t.run_id=? AND t.strategy_id=? "
                    "AND t.strategy_version=? AND t.target_draw_number=? "
                    "ORDER BY t.ticket_position",
                    key,
                )
            )
            actual = [
                (
                    i,
                    json.dumps(nums, separators=(",", ":")),
                    second,
                    len(set(nums).intersection(target.main_numbers)),
                    int(second == target.second_number),
                )
                for i, (nums, second) in enumerate(tickets, 1)
            ]
            if expected != actual:
                raise ValueError(
                    f"ticket/score mismatch: {key} expected={expected} actual={actual}"
                )
            checked_tickets += len(actual)
    print(
        f"verified strategies={len(strategies)} targets={len(indices)} "
        f"tickets_and_scores={checked_tickets}",
        flush=True,
    )


def build_projection(
    replay: Path,
    output: Path,
    run_id: str,
    draws: tuple[Any, ...],
    ranking: Any,
    replay_hash: str,
    draw_hash: str,
    created: str,
    completed: str,
) -> None:
    targets, tickets = ranking._read_replay_bundle(
        replay, run_id=run_id, draws_by_number={d.draw_number: d for d in draws}
    )
    tbs = {
        s.strategy_id: tuple(t for t in targets if t.strategy_id == s.strategy_id)
        for s in ranking.CURRENT_STRATEGIES
    }
    vbs = {
        s.strategy_id: tuple(t for t in tickets if t.strategy_id == s.strategy_id)
        for s in ranking.CURRENT_STRATEGIES
    }
    unranked = tuple(
        ranking._compute_ranking(
            run_id=run_id, spec=s, targets=tbs[s.strategy_id], tickets=vbs[s.strategy_id]
        )
        for s in ranking.CURRENT_STRATEGIES
    )
    ranks = tuple(
        replace(record, rank=i)
        for i, record in enumerate(sorted(unranked, key=ranking._rank_key), 1)
    )
    ranking._write_projection(
        output_db=output,
        run_id=run_id,
        created_at=created,
        completed_at=completed,
        draws=draws,
        source_replay_db_sha256=replay_hash,
        source_draw_db_sha256=draw_hash,
        targets_by_strategy=tbs,
        tickets_by_strategy=vbs,
        rankings=ranks,
    )


def verify_projection(
    replay: Path,
    formal: Path,
    verification: Path,
    run_id: str,
    draws: tuple[Any, ...],
    ranking: Any,
) -> None:
    with readonly(formal) as source:
        meta = source.execute(
            "SELECT source_replay_db_sha256,source_draw_db_sha256,created_at,completed_at "
            "FROM p638_current_run WHERE run_id=?",
            (run_id,),
        ).fetchone()
        migration = source.execute(
            "SELECT applied_at FROM p638_current_schema_migrations"
        ).fetchone()
    if meta is None or migration is None:
        raise ValueError("formal ranking metadata missing")
    schema = importlib.import_module(
        "lottolab.infrastructure.persistence.p638_current_ranking_schema"
    )
    schema.initialize_schema(verification)
    with sqlite3.connect(verification) as db:
        db.execute("UPDATE p638_current_schema_migrations SET applied_at=?", (migration[0],))
    build_projection(replay, verification, run_id, draws, ranking, *meta)
    with readonly(verification) as db:
        db.execute("ATTACH DATABASE ? AS original", (formal.resolve().as_uri() + "?mode=ro",))
        names = [
            r[0]
            for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        ]
        old_names = [
            r[0]
            for r in db.execute(
                "SELECT name FROM original.sqlite_master WHERE type='table' ORDER BY name"
            )
        ]
        if names != old_names:
            raise ValueError("ranking table set differs")
        for name in names:
            n = db.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
            old = db.execute(f'SELECT COUNT(*) FROM original."{name}"').fetchone()[0]
            first = db.execute(
                f'SELECT * FROM "{name}" EXCEPT SELECT * FROM original."{name}" LIMIT 1'
            ).fetchone()
            second = db.execute(
                f'SELECT * FROM original."{name}" EXCEPT SELECT * FROM "{name}" LIMIT 1'
            ).fetchone()
            print(
                f"ranking table={name} reconstructed={n} formal={old} "
                f"equal={n == old and first is None and second is None}",
                flush=True,
            )
            if n != old or first is not None or second is not None:
                raise ValueError(f"ranking mismatch table={name} candidate={first} formal={second}")


def clone_run(
    db: sqlite3.Connection, old: str, new: str, digest: str, count: int, commit: str, draw_hash: str
) -> None:
    metadata = db.execute(
        "SELECT lottery_type,runner_version,second_zone_ssot_version,second_zone_ssot_provenance "
        "FROM run_metadata WHERE run_id=?",
        (old,),
    ).fetchone()
    if metadata is None:
        raise ValueError("replay metadata missing")
    db.execute(
        "INSERT INTO run_metadata VALUES (?,?,?,?,?,?,?,?,?)",
        (new, metadata[0], metadata[1], digest, count, commit, metadata[2], metadata[3], "RUNNING"),
    )
    for table in ("strategy_ledger", "draws", "strategy_targets", "tickets", "scores", "failures"):
        columns = [r[1] for r in db.execute(f'PRAGMA table_info("{table}")')]
        if columns[0] != "run_id":
            raise ValueError(f"unexpected schema: {table}")
        rest = ",".join(f'"{name}"' for name in columns[1:])
        db.execute(
            f'INSERT INTO "{table}" SELECT ?,{rest} FROM "{table}" WHERE run_id=?', (new, old)
        )
    db.execute(
        "CREATE TABLE IF NOT EXISTS p638_extension_provenance (run_id TEXT PRIMARY KEY, "
        "producer_commit TEXT NOT NULL, source_draw_db_sha256 TEXT NOT NULL, "
        "FOREIGN KEY(run_id) REFERENCES run_metadata(run_id))"
    )
    db.execute("INSERT INTO p638_extension_provenance VALUES (?,?,?)", (new, commit, draw_hash))


def add_targets(
    db: sqlite3.Connection,
    run_id: str,
    draws: tuple[Any, ...],
    old_count: int,
    strategies: tuple[Any, ...],
    wave: Any,
) -> int:
    version, _, _, predict = wave._import_ssot()
    closure = importlib.import_module(
        "lottolab.strategies.adapters.base"
    ).SourceNativePortfolioClosure
    failures = 0
    for idx in range(old_count, len(draws)):
        target = draws[idx]
        history = draws[:idx]
        payload = wave._history_payload(history)
        db.execute(
            "INSERT INTO draws VALUES (?,?,?,?,?,?)",
            (
                run_id,
                target.draw_number,
                target.draw_date,
                json.dumps(target.main_numbers, separators=(",", ":")),
                target.second_number,
                target.source_reference,
            ),
        )
        for strategy in strategies:
            key = (
                run_id,
                strategy.strategy_id,
                strategy.strategy_version,
                wave.LOTTERY_TYPE,
                target.draw_number,
            )
            try:
                if len(history) < strategy.min_history:
                    raise ValueError("insufficient causal history")
                tickets = wave._invoke_strategy(strategy, payload)
                second = predict(list(payload))
                if any(s != second for _, s in tickets):
                    raise ValueError("second zone disagrees with SSOT")
                db.execute(
                    "INSERT INTO strategy_targets VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        *key,
                        history[-1].draw_number if history else None,
                        idx,
                        strategy.native_ticket_count,
                        "COMPLETE",
                        None,
                    ),
                )
                for pos, (numbers, second) in enumerate(tickets, 1):
                    db.execute(
                        "INSERT INTO tickets VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            *key,
                            pos,
                            json.dumps(numbers, separators=(",", ":")),
                            second,
                            strategy.native_ticket_count,
                            "COMPLETE",
                            version,
                            strategy.provenance,
                        ),
                    )
                    db.execute(
                        "INSERT INTO scores VALUES (?,?,?,?,?,?,?,?)",
                        (
                            *key,
                            pos,
                            len(set(numbers).intersection(target.main_numbers)),
                            int(second == target.second_number),
                        ),
                    )
            except closure as exc:
                reason = f"{type(exc).__name__}: {exc}"
                status = wave.TARGET_STATUS_EXCLUDED_SOURCE_NATIVE_PORTFOLIO_CLOSURE
                db.execute(
                    "INSERT INTO strategy_targets VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        *key,
                        history[-1].draw_number if history else None,
                        idx,
                        strategy.native_ticket_count,
                        status,
                        reason,
                    ),
                )
                db.execute("INSERT INTO failures VALUES (?,?,?,?,?,?,?)", (*key, status, reason))
                print(
                    f"excluded target={target.draw_number} "
                    f"strategy={strategy.strategy_id}: {reason}",
                    flush=True,
                )
            except Exception as exc:
                failures += 1
                reason = f"{type(exc).__name__}: {exc}"
                db.execute(
                    "DELETE FROM scores WHERE run_id=? AND strategy_id=? "
                    "AND strategy_version=? AND target_draw_number=?",
                    (run_id, strategy.strategy_id, strategy.strategy_version, target.draw_number),
                )
                db.execute(
                    "DELETE FROM tickets WHERE run_id=? AND strategy_id=? "
                    "AND strategy_version=? AND target_draw_number=?",
                    (run_id, strategy.strategy_id, strategy.strategy_version, target.draw_number),
                )
                db.execute(
                    "INSERT OR REPLACE INTO strategy_targets VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        *key,
                        history[-1].draw_number if history else None,
                        idx,
                        strategy.native_ticket_count,
                        "FAILED",
                        reason,
                    ),
                )
                db.execute("INSERT INTO failures VALUES (?,?,?,?,?,?,?)", (*key, "FAILED", reason))
                print(
                    f"failure target={target.draw_number} "
                    f"strategy={strategy.strategy_id}: {reason}",
                    flush=True,
                )
        db.commit()
        print(
            f"extended {target.draw_number} ({idx + 1}/{len(draws)}) failures={failures}",
            flush=True,
        )
    return failures


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in (
        "replay",
        "ranking",
        "draw-db",
        "producer",
        "commit",
        "output-replay",
        "output-ranking",
        "verification-ranking",
    ):
        parser.add_argument("--" + flag, required=True)
    args = parser.parse_args()
    replay, formal_ranking, draw_db, producer = (
        Path(x).resolve() for x in (args.replay, args.ranking, args.draw_db, args.producer)
    )
    out_replay, out_ranking, verification = (
        output_path(Path(x))
        for x in (args.output_replay, args.output_ranking, args.verification_ranking)
    )
    if len({out_replay, out_ranking, verification}) != 3 or {
        out_replay,
        out_ranking,
        verification,
    } & {replay, formal_ranking, draw_db}:
        raise ValueError("input and output paths must be distinct")
    commit = verify_producer(producer, args.commit)
    sys.path.insert(0, str(producer / "src"))
    wave = importlib.import_module("lottolab.research.powerlotto_wave1")
    ranking = importlib.import_module(
        "lottolab.infrastructure.persistence.p638_current_ranking_forwarder"
    )
    module_file = importlib.import_module("lottolab").__file__
    if module_file is None or not Path(module_file).resolve().is_relative_to(producer):
        raise ValueError("producer module imported from wrong location")
    with readonly(formal_ranking) as db:
        rows = db.execute(
            "SELECT run_id FROM p638_current_run ORDER BY completed_at DESC,run_id DESC LIMIT 1"
        ).fetchall()
    if len(rows) != 1:
        raise ValueError("formal ranking has no run")
    old_run = str(rows[0][0])
    draw_hash = digest_file(draw_db)
    # Reproduce the verified standard replay and ranking together (PR #532).
    with readonly(replay) as db:
        old_draws = _read_draws(db, old_run, wave, selection_end=None)
        strategies = selected(wave, ranking)
        verify_sample(db, old_run, old_draws, strategies, wave)
    with readonly(draw_db) as db:
        draws, added = _extend_draws(old_draws, db, wave, selection_end=None)
    verify_projection(replay, formal_ranking, verification, old_run, old_draws, ranking)
    if digest_file(draw_db) != draw_hash:
        raise ValueError("draw source changed during validation")
    source_digest = wave.source_sha256(draws)
    new_run = (
        "p638-extend-"
        + hashlib.sha256(f"{old_run}|{commit}|{draw_hash}|{source_digest}".encode()).hexdigest()[
            :24
        ]
    )
    print(
        f"old_run={old_run} new_run={new_run} new_draws={added} "
        f"producer={commit} draw_db_sha256={draw_hash}",
        flush=True,
    )
    copy_replay(replay, out_replay)
    with sqlite3.connect(out_replay) as db:
        db.execute("PRAGMA foreign_keys=ON")
        clone_run(db, old_run, new_run, source_digest, len(draws), commit, draw_hash)
        db.commit()
        failed = add_targets(db, new_run, draws, len(old_draws), strategies, wave)
        counts = dict(
            db.execute(
                "SELECT status, COUNT(*) FROM strategy_targets WHERE run_id=? GROUP BY status",
                (new_run,),
            )
        )
        tickets = db.execute("SELECT COUNT(*) FROM tickets WHERE run_id=?", (new_run,)).fetchone()[
            0
        ]
        eligible = db.execute(
            "SELECT COUNT(*) FROM strategy_targets WHERE run_id=? AND cutoff_index >= "
            "(SELECT min_history FROM strategy_ledger l WHERE l.run_id=strategy_targets.run_id "
            "AND l.strategy_id=strategy_targets.strategy_id "
            "AND l.strategy_version=strategy_targets.strategy_version)",
            (new_run,),
        ).fetchone()[0]
        excluded = sum(v for k, v in counts.items() if k.startswith("EXCLUDED_"))
        status = "FAILED" if failed else "COMPLETE"
        db.execute(
            "INSERT INTO completion VALUES (?,?,?,?,?,?,?,?,?)",
            (
                new_run,
                len(draws),
                len(strategies),
                eligible,
                counts.get("COMPLETE", 0),
                excluded,
                counts.get("FAILED", 0),
                tickets,
                status,
            ),
        )
        db.execute("UPDATE run_metadata SET status=? WHERE run_id=?", (status, new_run))
        db.commit()
        if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise ValueError("replay foreign-key check failed")
    if failed:
        raise ValueError(
            f"{failed} targets failed; details saved in replay failures; ranking not built"
        )
    if digest_file(draw_db) != draw_hash:
        raise ValueError("draw source changed during replay")
    now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    build_projection(
        out_replay,
        out_ranking,
        new_run,
        draws,
        ranking,
        digest_file(out_replay),
        draw_hash,
        now,
        now,
    )
    print(f"complete replay={out_replay} ranking={out_ranking}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
