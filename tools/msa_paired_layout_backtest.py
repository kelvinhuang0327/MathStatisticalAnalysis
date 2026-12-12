#!/usr/bin/env python3
"""Read-only paired backtest of a strategy's tickets against the best-known layout.

Reads a replay backfill database (pass a copy of the formal database), takes
the first K tickets of each COMPLETE Big Lotto cell in the selection period, and
scores them against the real draw twice: as produced and remapped onto the
best-known layout with K tickets. Nothing is written.

Usage:
    msa_paired_layout_backtest.py --database COPY.db --strategy-id ID --tickets 10
        [--strategy-version V] [--run-id RUN] [--definition OFFICIAL_ANY_PRIZE] [--table]
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from lottolab.application.biglotto_layout_catalog import WIN_DEFINITIONS, WinDefinition
from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound
from lottolab.application.layout_paired_backtest import (
    PairedBacktest,
    PairedPeriod,
    paired_layout_backtest,
)

LOTTERY = "BIG_LOTTO"
# SQLite casts numeric prefixes, and both length() and GLOB stop at an embedded NUL.
# CROSS JOIN keeps the target lookup after the cell filter even without SQLite statistics.
_ELIGIBLE_CELLS = """
FROM replay_backfill_cells AS c
JOIN replay_backfill_run_cells AS rc ON rc.cell_identity = c.cell_identity
JOIN replay_backfill_runs AS r ON r.run_id = rc.run_id
CROSS JOIN replay_backfill_targets AS t
  ON t.run_id = rc.run_id AND t.target_draw_id = c.target_draw_id
 AND t.lottery_type = c.lottery_type
WHERE c.strategy_id = ? AND c.lottery_type = ? AND c.execution_status = 'COMPLETE'
  AND typeof(c.target_draw_id) IN ('text', 'integer')
  AND length(c.target_draw_id) IN (8, 9)
  AND instr(c.target_draw_id, char(0)) = 0
  AND c.target_draw_id NOT GLOB '*[^0-9]*'
  AND CAST(c.target_draw_id AS INTEGER) BETWEEN 1 AND ?
"""
RUNS_SQL = f"""
SELECT DISTINCT r.run_id, c.strategy_version, r.created_at
{_ELIGIBLE_CELLS}
  AND r.run_id = COALESCE(?, r.run_id)
  AND c.strategy_version = COALESCE(?, c.strategy_version)
ORDER BY r.created_at DESC, r.run_id DESC
"""
CELLS_SQL = f"""
SELECT c.cell_identity, c.target_draw_id,
       t.actual_main_numbers_json, t.actual_special_numbers_json
{_ELIGIBLE_CELLS}
  AND r.run_id = ? AND c.strategy_version = ?
ORDER BY CAST(c.target_draw_id AS INTEGER)
"""
TICKETS_SQL = (
    "SELECT main_numbers_json FROM replay_backfill_tickets "
    "WHERE cell_identity = ? ORDER BY ticket_position"
)


class InputError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class StrategyRun:
    run_id: str
    strategy_id: str
    strategy_version: str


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


def _selection_parameters() -> tuple[str, int]:
    selection_end = draw_upper_bound(LOTTERY, DrawReadMode.EXPERIMENT)
    if selection_end is None:
        raise InputError(f"no selection end configured for {LOTTERY}")
    return LOTTERY, selection_end


def select_run(
    connection: sqlite3.Connection,
    *,
    run_id: str | None,
    strategy_id: str,
    strategy_version: str | None,
) -> StrategyRun:
    """Resolve the run and version using metadata only, before requesting draw contents."""
    rows = connection.execute(
        RUNS_SQL, (strategy_id, *_selection_parameters(), run_id, strategy_version)
    ).fetchall()
    if not rows:
        scope = f"run {run_id}" if run_id is not None else "any run"
        strategy = (
            strategy_id if strategy_version is None else f"{strategy_id} ({strategy_version})"
        )
        raise InputError(
            f"no eligible COMPLETE periods for {strategy} in {scope} "
            f"within the {LOTTERY} selection period"
        )
    selected = rows[0][0]
    versions = {str(version) for run, version, _ in rows if run == selected}
    if len(versions) > 1:
        raise InputError(
            "several strategy versions found; pass --strategy-version "
            + ", ".join(sorted(versions))
        )
    return StrategyRun(selected, strategy_id, versions.pop())


def load_periods(
    connection: sqlite3.Connection, run: StrategyRun, ticket_count: int
) -> tuple[list[PairedPeriod], int]:
    """Return the periods with at least ``ticket_count`` tickets and how many were short."""
    rows = connection.execute(
        CELLS_SQL,
        (run.strategy_id, *_selection_parameters(), run.run_id, run.strategy_version),
    )
    periods: list[PairedPeriod] = []
    seen: set[int] = set()
    short = 0
    for cell_identity, draw_id, main_raw, special_raw in rows:
        draw_number = int(draw_id)
        if draw_number in seen:
            raise InputError(f"duplicate draw {draw_id} in run {run.run_id}")
        seen.add(draw_number)
        tickets = tuple(
            _numbers(ticket_raw, "ticket main_numbers_json")
            for (ticket_raw,) in connection.execute(TICKETS_SQL, (cell_identity,))
        )
        if len(tickets) < ticket_count:
            short += 1
            continue
        specials = _numbers(special_raw, "actual_special_numbers_json")
        if len(specials) != 1:
            raise InputError(f"draw {draw_id} must have exactly one special number")
        periods.append(
            PairedPeriod(
                target_draw_id=str(draw_id),
                tickets=tickets[:ticket_count],
                winning_main=_numbers(main_raw, "actual_main_numbers_json"),
                winning_special=specials[0],
            )
        )
    return periods, short


def result_json(
    result: PairedBacktest, *, run: StrategyRun, periods: Sequence[PairedPeriod], short: int
) -> dict[str, object]:
    def percent(value: float) -> float:
        return round(value * 100, 4)

    return {
        "run_id": run.run_id,
        "strategy_id": run.strategy_id,
        "strategy_version": run.strategy_version,
        "target_draw_ids": [period.target_draw_id for period in periods],
        "definition": result.definition,
        "ticket_count": result.ticket_count,
        "best_known_source": result.best_known_source,
        "periods": result.periods,
        "skipped_short_periods": short,
        "original_won": result.original_won,
        "remapped_won": result.remapped_won,
        "both_won": result.both_won,
        "only_original_won": result.only_original_won,
        "only_remapped_won": result.only_remapped_won,
        "mcnemar_p_value": result.p_value,
        "original_expected_rate_percent": percent(
            float(result.original_expected) / result.periods
        ),
        "remapped_expected_rate_percent": percent(
            float(result.remapped_expected) / result.periods
        ),
        "expected_gain_percentage_points": percent(float(result.expected_gain_per_period)),
        "observed_gain_percentage_points": percent(result.observed_gain_per_period),
    }


def format_table(payload: dict[str, object]) -> str:
    return "\n".join(
        [
            f"Run {payload['run_id']}, 策略 {payload['strategy_id']} "
            f"({payload['strategy_version']})",
            f"定義: {payload['definition']}, 注數: {payload['ticket_count']}, "
            f"期數: {payload['periods']} (票數不足略過 {payload['skipped_short_periods']} 期)",
            f"原始注: 實際中 {payload['original_won']} 期, "
            f"精確期望命中率 {payload['original_expected_rate_percent']}%",
            f"改用最佳已知版面 ({payload['best_known_source']}): "
            f"實際中 {payload['remapped_won']} 期, "
            f"精確期望命中率 {payload['remapped_expected_rate_percent']}%",
            f"期望增益 {payload['expected_gain_percentage_points']} 個百分點, "
            f"實際增益 {payload['observed_gain_percentage_points']} 個百分點",
            f"只有原始注中: {payload['only_original_won']} 期, "
            f"只有新版面中: {payload['only_remapped_won']} 期, "
            f"McNemar p={cast(float, payload['mcnemar_p_value']):.3g}",
        ]
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Paired layout backtest (read-only)")
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--strategy-id", required=True)
    parser.add_argument("--strategy-version")
    parser.add_argument("--run-id")
    parser.add_argument("--tickets", type=int, required=True)
    parser.add_argument("--definition", default="OFFICIAL_RANKED_PRIZE", choices=WIN_DEFINITIONS)
    parser.add_argument("--table", action="store_true")
    args = parser.parse_args(argv)
    ticket_count = cast(int, args.tickets)
    if ticket_count < 1:
        print("error: --tickets must be positive", file=sys.stderr)
        return 2

    try:
        with closing(open_read_only(cast(Path, args.database))) as connection:
            run = select_run(
                connection,
                run_id=cast(str | None, args.run_id),
                strategy_id=cast(str, args.strategy_id),
                strategy_version=cast(str | None, args.strategy_version),
            )
            periods, short = load_periods(connection, run, ticket_count)
        if not periods:
            raise InputError(f"no COMPLETE periods with enough tickets in run {run.run_id}")
        result = paired_layout_backtest(periods, cast(WinDefinition, args.definition))
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    payload = result_json(result, run=run, periods=periods, short=short)
    print(format_table(payload) if args.table else json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
