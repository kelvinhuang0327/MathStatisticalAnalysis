#!/usr/bin/env python3
"""Per-number log score of every strategy against uniform (plan task N7).

Reads a replay backfill database (pass a copy of the official database; it is
opened read-only). For each strategy of the chosen lottery it takes the run
holding the most COMPLETE periods, turns each period's tickets (the strategy's
usual count, 1 to 10) into per-number probabilities and scores them against
the real draw. It reports the mean log-score difference from the uniform
forecast with a 95% Newey-West interval, the one-sided Diebold-Mariano
p-value, the Holm-adjusted p-value across all strategies, and how many remain
significant at 5%.

Usage:
    msa_per_number_log_score.py --database COPY.db [--lottery BIG_LOTTO|DAILY_539]
        [--strategy-id ID ...] [--table]

Exit code 0 on success, 2 when the input is unusable. Nothing is written.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

if not __package__:
    _ROOT = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(_ROOT), str(_ROOT / "src")]

from lottolab.application.per_number_log_score import (
    DEFAULT_WEIGHT,
    GAMES,
    SIGNIFICANCE,
    LogScoreResult,
    NumberGame,
    evaluate,
    score_difference,
    with_holm,
)

MAX_TICKETS = 10
MIN_PERIODS = 30

RUNS_SQL = """
SELECT c.strategy_id, c.strategy_version, rc.run_id, COUNT(*) AS cells, r.created_at
FROM replay_backfill_cells AS c
JOIN replay_backfill_run_cells AS rc ON rc.cell_identity = c.cell_identity
JOIN replay_backfill_runs AS r ON r.run_id = rc.run_id
WHERE c.lottery_type = ? AND c.execution_status = 'COMPLETE'
GROUP BY c.strategy_id, c.strategy_version, rc.run_id
"""
CELLS_SQL = """
SELECT c.cell_identity, c.target_draw_id, t.actual_main_numbers_json
FROM replay_backfill_cells AS c
JOIN replay_backfill_run_cells AS rc ON rc.cell_identity = c.cell_identity
JOIN replay_backfill_targets AS t
  ON t.run_id = rc.run_id AND t.target_draw_id = c.target_draw_id
WHERE rc.run_id = ? AND c.lottery_type = ? AND c.strategy_id = ?
  AND c.strategy_version = ? AND c.execution_status = 'COMPLETE'
ORDER BY c.target_draw_date, c.target_draw_id
"""
TICKETS_SQL = (
    "SELECT main_numbers_json FROM replay_backfill_tickets "
    "WHERE cell_identity = ? ORDER BY ticket_position"
)


class InputError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class StrategyRun:
    strategy_id: str
    strategy_version: str
    run_id: str


def _numbers(raw: object, label: str) -> tuple[int, ...]:
    parsed: object = json.loads(str(raw))
    if not isinstance(parsed, list) or any(
        type(number) is not int for number in cast(list[object], parsed)
    ):
        raise InputError(f"{label} must be a JSON array of integers")
    return tuple(cast(list[int], parsed))


def open_read_only(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True)
    connection.execute("PRAGMA query_only = ON")
    return connection


def strategy_runs(
    connection: sqlite3.Connection, game: NumberGame, strategy_ids: frozenset[str] | None
) -> list[StrategyRun]:
    """Each strategy version's run with the most COMPLETE cells (newest on ties)."""
    best: dict[tuple[str, str], tuple[int, str, str]] = {}
    for sid, version, run_id, cells, created in connection.execute(RUNS_SQL, (game.lottery_type,)):
        key = (str(sid), str(version))
        if strategy_ids is not None and key[0] not in strategy_ids:
            continue
        candidate = (int(cells), str(created), str(run_id))
        if key not in best or candidate > best[key]:
            best[key] = candidate
    return [
        StrategyRun(strategy_id=sid, strategy_version=version, run_id=run_id)
        for (sid, version), (_, _, run_id) in sorted(best.items())
    ]


def load_periods(
    connection: sqlite3.Connection, game: NumberGame, run: StrategyRun
) -> tuple[list[tuple[tuple[tuple[int, ...], ...], tuple[int, ...]]], int]:
    """(tickets, drawn) per period at the strategy's usual ticket count, and that count."""
    raw: list[tuple[tuple[tuple[int, ...], ...], tuple[int, ...]]] = []
    for cell_identity, _draw_id, main_raw in connection.execute(
        CELLS_SQL, (run.run_id, game.lottery_type, run.strategy_id, run.strategy_version)
    ):
        tickets = tuple(
            _numbers(ticket_raw, "ticket main_numbers_json")
            for (ticket_raw,) in connection.execute(TICKETS_SQL, (cell_identity,))
        )
        if tickets:
            raw.append((tickets, _numbers(main_raw, "actual_main_numbers_json")))
    counts = Counter(len(tickets) for tickets, _ in raw)
    if not counts:
        return [], 0
    ticket_count = max(counts.items(), key=lambda item: (item[1], -item[0]))[0]
    return [
        (tickets[:ticket_count], drawn) for tickets, drawn in raw if len(tickets) >= ticket_count
    ], ticket_count


def score_all(
    connection: sqlite3.Connection,
    game: NumberGame,
    strategy_ids: frozenset[str] | None = None,
    weight: float = DEFAULT_WEIGHT,
) -> tuple[list[LogScoreResult], list[tuple[StrategyRun, str]]]:
    results: list[LogScoreResult] = []
    skipped: list[tuple[StrategyRun, str]] = []
    for run in strategy_runs(connection, game, strategy_ids):
        periods, ticket_count = load_periods(connection, game, run)
        if not 1 <= ticket_count <= MAX_TICKETS:
            skipped.append((run, f"{ticket_count} 注,不在 1 到 {MAX_TICKETS} 注"))
            continue
        if len(periods) < MIN_PERIODS:
            skipped.append((run, f"只有 {len(periods)} 期,少於 {MIN_PERIODS} 期"))
            continue
        differences = [score_difference(tickets, drawn, game, weight) for tickets, drawn in periods]
        results.append(evaluate(run.strategy_id, run.strategy_version, ticket_count, differences))
    results = with_holm(results)
    results.sort(key=lambda result: (result.p_value, result.strategy_id))
    return results, skipped


def result_json(result: LogScoreResult) -> dict[str, object]:
    return {
        "strategy_id": result.strategy_id,
        "strategy_version": result.strategy_version,
        "ticket_count": result.ticket_count,
        "periods": result.periods,
        "mean_log_score_difference": result.mean_difference,
        "ci95_low": result.ci_low,
        "ci95_high": result.ci_high,
        "newey_west_lag": result.lag,
        "dm_statistic": result.dm_statistic,
        "p_value_one_sided": result.p_value,
        "p_holm": result.p_holm,
        "significant": result.significant,
    }


def format_table(
    game: NumberGame,
    results: Sequence[LogScoreResult],
    skipped: Sequence[tuple[StrategyRun, str]],
) -> str:
    significant = sum(result.significant for result in results)
    better = sum(result.mean_difference > 0 for result in results)
    lines = [
        f"{game.lottery_type} 每號碼 log score 對均勻分布:策略 {len(results)},"
        f"平均差值為正 {better},Holm 校正後顯著 {significant},略過 {len(skipped)}",
        "策略 | 注數 | 期數 | 平均差值(千分之一 nat) | 95% 區間(千分之一 nat) | "
        "DM | p 值 | Holm p | 顯著",
        "--- | --- | --- | --- | --- | --- | --- | --- | ---",
    ]
    for r in results:
        lines.append(
            f"{r.strategy_id} | {r.ticket_count} | {r.periods} | "
            f"{r.mean_difference * 1000:+.3f} | "
            f"{r.ci_low * 1000:+.3f} ~ {r.ci_high * 1000:+.3f} | {r.dm_statistic:+.2f} | "
            f"{r.p_value:.3g} | {(r.p_holm if r.p_holm is not None else 1.0):.3g} | "
            f"{'是' if r.significant else '否'}"
        )
    lines.extend(f"{run.strategy_id} | 略過:{reason}" for run, reason in skipped)
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Per-number log score against uniform")
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--lottery", choices=sorted(GAMES), default="BIG_LOTTO")
    parser.add_argument("--strategy-id", action="append")
    parser.add_argument("--table", action="store_true")
    args = parser.parse_args(argv)
    game = GAMES[cast(str, args.lottery)]
    requested = cast(list[str] | None, args.strategy_id)
    try:
        with open_read_only(cast(Path, args.database)) as connection:
            results, skipped = score_all(
                connection, game, frozenset(requested) if requested else None
            )
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if not results and not skipped:
        print(f"error: no COMPLETE {game.lottery_type} cells", file=sys.stderr)
        return 2
    if args.table:
        print(format_table(game, results, skipped))
    else:
        payload = {
            "lottery_type": game.lottery_type,
            "weight": DEFAULT_WEIGHT,
            "significance": SIGNIFICANCE,
            "strategies": len(results),
            "significant_after_holm": sum(result.significant for result in results),
            "results": [result_json(result) for result in results],
            "skipped": [
                {"strategy_id": run.strategy_id, "reason": reason} for run, reason in skipped
            ],
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
