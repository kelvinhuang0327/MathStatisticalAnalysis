#!/usr/bin/env python3
"""SPA and StepM for every strategy against random tickets (plan task N8).

Reads a replay backfill database (pass a copy of the official database; it is
opened read-only). For each strategy of the chosen lottery it takes the run
holding the most COMPLETE periods through the lottery's experiment cutoff
and scores each eligible period at the strategy's usual ticket count (1 to 10)
with the official ranking's rule (Big Lotto counts
普獎; 539 counts two or more matches). Losses against the exact random-ticket
probability are aligned on the shared draws, then Hansen's SPA and the
Romano-Wolf StepM run through the ``arch`` package.

Usage:
    msa_spa_stepm.py --database COPY.db [--lottery BIG_LOTTO|DAILY_539]
        [--reps 2000] [--seed N] [--out RESULT.json] [--table]

``--out`` writes the result as JSON (never under data/ or the app's support
folder). Exit code 0 on success, 2 when the input is unusable.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

if not __package__:
    _ROOT = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(_ROOT), str(_ROOT / "src")]

from lottolab.application.holdout import promotion
from lottolab.application.replay_official_ranking import iid_period_probability, score_period
from lottolab.application.spa_stepm import (
    DEFAULT_REPS,
    DEFAULT_SEED,
    AlignedLosses,
    SpaStepMResult,
    StrategySeries,
    align,
    run_spa_stepm,
)

LOTTERIES = ("BIG_LOTTO", "DAILY_539")
MAX_TICKETS = 10

# SQLite CAST accepts numeric prefixes, and both length and GLOB stop at NUL.
# Apply the same predicate before counting runs and before projecting draw JSON.
EXPERIMENT_CELLS = """
    c.lottery_type = ? AND c.execution_status = 'COMPLETE'
    AND typeof(c.target_draw_id) = 'text'
    AND length(c.target_draw_id) IN (8, 9)
    AND instr(c.target_draw_id, char(0)) = 0
    AND c.target_draw_id NOT GLOB '*[^0-9]*'
    AND CAST(c.target_draw_id AS INTEGER) BETWEEN 1 AND ?
"""
RUNS_SQL = f"""
SELECT c.strategy_id, c.strategy_version, rc.run_id, COUNT(*) AS cells, r.created_at
FROM replay_backfill_cells AS c
JOIN replay_backfill_run_cells AS rc ON rc.cell_identity = c.cell_identity
JOIN replay_backfill_runs AS r ON r.run_id = rc.run_id
WHERE {EXPERIMENT_CELLS}
GROUP BY c.strategy_id, c.strategy_version, rc.run_id
"""
CELLS_SQL = f"""
SELECT c.cell_identity, c.target_draw_id,
       t.actual_main_numbers_json, t.actual_special_numbers_json
FROM replay_backfill_cells AS c
JOIN replay_backfill_run_cells AS rc ON rc.cell_identity = c.cell_identity
JOIN replay_backfill_targets AS t
  ON t.run_id = rc.run_id AND t.target_draw_id = c.target_draw_id
WHERE rc.run_id = ? AND c.strategy_id = ? AND c.strategy_version = ?
  AND {EXPERIMENT_CELLS}
ORDER BY CAST(c.target_draw_id AS INTEGER)
"""
TICKETS_SQL = (
    "SELECT main_numbers_json FROM replay_backfill_tickets "
    "WHERE cell_identity = ? ORDER BY ticket_position"
)


class InputError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class ExperimentSelection:
    """One lottery and its configured cutoff for the whole sweep."""

    lottery: str
    end: int = field(init=False)

    def __post_init__(self) -> None:
        bound = promotion.draw_upper_bound(self.lottery, promotion.DrawReadMode.EXPERIMENT)
        if bound is None:
            raise InputError(f"no experiment selection_end for {self.lottery}")
        object.__setattr__(self, "end", bound)


@dataclass(frozen=True, slots=True)
class StrategyRun:
    strategy_id: str
    strategy_version: str
    run_id: str
    selection: ExperimentSelection | None = field(default=None, repr=False, compare=False)

    def cell_parameters(self, lottery: str) -> tuple[str, str, str, str, int]:
        selection = self.selection or ExperimentSelection(lottery)
        if lottery != selection.lottery:
            raise InputError("run selected for a different lottery")
        return self.run_id, self.strategy_id, self.strategy_version, lottery, selection.end


def _numbers(raw: object, label: str) -> tuple[int, ...]:
    parsed: object = json.loads(str(raw)) if raw is not None else []
    if not isinstance(parsed, list) or any(
        type(number) is not int for number in cast(list[object], parsed)
    ):
        raise InputError(f"{label} must be a JSON array of integers")
    return tuple(cast(list[int], parsed))


def open_read_only(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True)
    connection.execute("PRAGMA query_only = ON")
    return connection


def refuse_protected_output(path: Path) -> None:
    resolved = path.expanduser().resolve()
    parts = resolved.parts
    if "data" in parts or "Application Support" in parts or resolved.suffix != ".json":
        raise InputError("--out must be a .json file outside data/ and Application Support")


def strategy_runs(connection: sqlite3.Connection, lottery: str) -> list[StrategyRun]:
    best: dict[tuple[str, str], tuple[int, str, str]] = {}
    selection = ExperimentSelection(lottery)
    for sid, version, run_id, cells, created in connection.execute(
        RUNS_SQL, (lottery, selection.end)
    ):
        key = (str(sid), str(version))
        candidate = (int(cells), str(created), str(run_id))
        if key not in best or candidate > best[key]:
            best[key] = candidate
    return [
        StrategyRun(sid, version, run_id, selection)
        for (sid, version), (_, _, run_id) in sorted(best.items())
    ]


def strategy_series(
    connection: sqlite3.Connection, lottery: str, run: StrategyRun
) -> StrategySeries | str:
    """The strategy's wins per draw, or the reason it is left out."""
    raw: list[tuple[str, tuple[tuple[int, ...], ...], tuple[int, ...], tuple[int, ...]]] = []
    for cell_identity, draw_id, main_raw, special_raw in connection.execute(
        CELLS_SQL, run.cell_parameters(lottery)
    ):
        tickets = tuple(
            _numbers(ticket_raw, "ticket main_numbers_json")
            for (ticket_raw,) in connection.execute(TICKETS_SQL, (cell_identity,))
        )
        if tickets:
            raw.append(
                (
                    str(draw_id),
                    tickets,
                    _numbers(main_raw, "actual_main_numbers_json"),
                    _numbers(special_raw, "actual_special_numbers_json"),
                )
            )
    counts = Counter(len(tickets) for _, tickets, _, _ in raw)
    if not counts:
        return "沒有含票的完整期"
    ticket_count = max(counts.items(), key=lambda item: (item[1], -item[0]))[0]
    if not 1 <= ticket_count <= MAX_TICKETS:
        return f"{ticket_count} 注,不在 1 到 {MAX_TICKETS} 注"
    wins: dict[str, bool] = {}
    for draw_id, tickets, main, specials in raw:
        if len(tickets) < ticket_count:
            continue
        special = specials[0] if lottery == "BIG_LOTTO" and len(specials) == 1 else None
        outcome = score_period(lottery, tickets[:ticket_count], main, special)
        if outcome is not None:
            wins[draw_id] = outcome
    probability = iid_period_probability(lottery, ticket_count)
    if not wins or probability is None:
        return "沒有可評分的期"
    name = f"{run.strategy_id}@{run.strategy_version}"
    return StrategySeries(name, ticket_count, float(probability), wins)


def collect(
    connection: sqlite3.Connection, lottery: str
) -> tuple[list[StrategySeries], list[tuple[str, str]]]:
    series: list[StrategySeries] = []
    skipped: list[tuple[str, str]] = []
    for run in strategy_runs(connection, lottery):
        item = strategy_series(connection, lottery, run)
        if isinstance(item, str):
            skipped.append((f"{run.strategy_id}@{run.strategy_version}", item))
        else:
            series.append(item)
    return series, skipped


def aligned_sample(series: Sequence[StrategySeries]) -> AlignedLosses:
    aligned = align(series)
    if len(aligned.draw_ids) < 2 or not aligned.names:
        raise InputError(
            f"資料不足:共同期數 {len(aligned.draw_ids)},至少需要兩期與一個有變化的策略"
        )
    # align sorts text keys. Keep each loss row with its draw across ROC years 99/100.
    order = sorted(range(len(aligned.draw_ids)), key=lambda i: int(aligned.draw_ids[i]))
    return AlignedLosses(
        tuple(aligned.draw_ids[i] for i in order),
        aligned.names,
        tuple(aligned.losses[i] for i in order),
        aligned.skipped,
    )


def result_json(
    lottery: str, aligned: AlignedLosses, result: SpaStepMResult, skipped: Sequence[tuple[str, str]]
) -> dict[str, object]:
    return {
        "lottery_type": lottery,
        "benchmark": "independent random tickets, same count (exact probability)",
        "periods": result.periods,
        "strategies": result.strategies,
        "first_draw_id": aligned.draw_ids[0],
        "last_draw_id": aligned.draw_ids[-1],
        "spa_p_value": {
            "lower": result.spa_p_lower,
            "consistent": result.spa_p_consistent,
            "upper": result.spa_p_upper,
        },
        "any_beats_random": result.any_beats_random,
        "stepm_size": result.size,
        "stepm_superior": list(result.superior),
        "stepm_superior_count": len(result.superior),
        "reps": result.reps,
        "mean_loss": dict(sorted(result.mean_loss.items(), key=lambda item: item[1])),
        "skipped": [{"strategy": name, "reason": reason} for name, reason in skipped],
    }


def format_table(lottery: str, result: SpaStepMResult, skipped_count: int) -> str:
    verdict = "至少一個策略勝過隨機票" if result.any_beats_random else "沒有策略勝過隨機票"
    best = sorted(result.mean_loss.items(), key=lambda item: item[1])[:10]
    lines = [
        f"{lottery} SPA/StepM 對隨機票:策略 {result.strategies},共同期數 {result.periods},"
        f"略過 {skipped_count}",
        f"SPA p 值(consistent){result.spa_p_consistent:.4f}"
        f"(lower {result.spa_p_lower:.4f},upper {result.spa_p_upper:.4f}):{verdict}",
        f"StepM 存活策略 {len(result.superior)} 個:{', '.join(result.superior) or '無'}",
        "平均增益前 10 名(百分點,正值為勝過隨機):",
    ]
    lines.extend(f"- {name}: {-loss * 100:+.3f}" for name, loss in best)
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SPA and StepM against random tickets")
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--lottery", choices=LOTTERIES, default="BIG_LOTTO")
    parser.add_argument("--reps", type=int, default=DEFAULT_REPS)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--table", action="store_true")
    args = parser.parse_args(argv)
    lottery = cast(str, args.lottery)
    out = cast(Path | None, args.out)
    try:
        if out is not None:
            refuse_protected_output(out)
        with open_read_only(cast(Path, args.database)) as connection:
            series, skipped = collect(connection, lottery)
        aligned = aligned_sample(series)
        skipped.extend(aligned.skipped)
        result = run_spa_stepm(aligned, reps=cast(int, args.reps), seed=cast(int, args.seed))
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    payload = result_json(lottery, aligned, result, skipped)
    if out is not None:
        out.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if args.table:
        print(format_table(lottery, result, len(skipped)))
    else:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
