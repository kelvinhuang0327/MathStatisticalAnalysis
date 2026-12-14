#!/usr/bin/env python3
"""Paired selection-period acceptance of every Big Lotto strategy's structural variant.

Plan task N2. Reads a replay backfill database (pass a copy of the official
database, opened read-only). For every Big Lotto strategy with 1 to 10 tickets
it takes the run holding the most COMPLETE periods of that strategy and scores
every period twice against the real draw: the tickets as produced, and the
same numbers remapped onto the best-known layout (the ``_layout`` variant).
Wins count 普獎 (OFFICIAL_ANY_PRIZE).

The default ``legacy-remap`` mode preserves historical unconditional remapping.
``--mode product`` instead uses the product structural-variant contract and
excludes periods with a different ticket count rather than truncating them.

Two numerical checks per strategy. A pass also requires VERIFIED source history
for every evaluated draw. Otherwise both rates are descriptive recounts only.

* the structural variant's exact win probability is at least the original's,
  averaged over the periods (``structural_ok``);
* the structural variant's observed win rate agrees with its exact win
  probability, |z| <= 3 with z = (rate - p) / sqrt(p (1 - p) / n)
  (``consistent``), so its observed gain over random tickets matches the exact
  structural gain up to sampling error.

McNemar's exact p-value on the discordant periods is reported beside them.

Plan task T35 adds a third, stricter view: an original is *dominated* by its
own structural variant when, period by period, the variant's exact win
probability is never lower and is higher at least once. ``--dominated`` lists
only those strategies, i.e. the originals that a bettor never has a reason to
prefer over their ``_layout`` variant.

Usage:
    msa_layout_paired_sweep.py --database COPY.db [--strategy-id ID ...] [--table]
        [--dominated]

Exit code 0 when every strategy passes both checks, 1 when any fails, 2 when the
input is unusable (with ``--dominated``: 0 unless the input is unusable).
Nothing is written.
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from fractions import Fraction
from functools import cache
from pathlib import Path
from typing import Literal, cast

if not __package__:
    _ROOT = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(_ROOT), str(_ROOT / "src")]

from lottolab.application.biglotto_layout_catalog import (
    OFFICIAL_ANY_PRIZE,
    random_win_probability,
    remap_to_best_known_layout,
)
from lottolab.application.biglotto_structural_variants import structural_variant
from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound
from lottolab.application.layout_paired_backtest import (
    PairedPeriod,
    mcnemar_exact_p_value,
    portfolio_wins,
)
from lottolab.research.b649_any_prize_fast_dp import covered_outcomes

MAX_TICKETS = 10
TOTAL_OUTCOMES = 601_304_088  # C(49,6) main draws x 43 specials
Z_LIMIT = 3.0

LOTTERY = "BIG_LOTTO"
SweepMode = Literal["legacy-remap", "product"]
# SQLite casts numeric prefixes, and both length() and GLOB stop at an embedded NUL.
_ELIGIBLE_CELL = """
c.lottery_type = ? AND c.execution_status = 'COMPLETE'
  AND typeof(c.target_draw_id) IN ('text', 'integer')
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
WHERE {_ELIGIBLE_CELL}
GROUP BY c.strategy_id, c.strategy_version, rc.run_id
"""
CELLS_SQL = f"""
SELECT c.cell_identity, c.target_draw_id,
       t.actual_main_numbers_json, t.actual_special_numbers_json,
       CASE WHEN json_valid(c.payload_json) THEN
           json_extract(c.payload_json, '$.source_history_provenance_status') = 'VERIFIED'
       ELSE 0 END
FROM replay_backfill_cells AS c
JOIN replay_backfill_run_cells AS rc ON rc.cell_identity = c.cell_identity
JOIN replay_backfill_targets AS t
  ON t.run_id = rc.run_id AND t.target_draw_id = c.target_draw_id
WHERE rc.run_id = ? AND c.strategy_id = ? AND c.strategy_version = ?
  AND {_ELIGIBLE_CELL}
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
    strategy_id: str
    strategy_version: str
    run_id: str
    cells: int


@dataclass(frozen=True, slots=True)
class SweepPeriod(PairedPeriod):
    source_verified: bool


@dataclass(frozen=True, slots=True)
class SweepRow:
    strategy_id: str
    strategy_version: str
    run_id: str
    ticket_count: int
    periods: int
    skipped_short: int
    original_won: int
    structural_won: int
    only_original_won: int
    only_structural_won: int
    original_expected: Fraction
    structural_expected: Fraction
    random_probability: Fraction
    unverified_periods: int = 0
    # Periods where the structural variant's exact probability is below / above the original's.
    periods_structural_lower: int = 0
    periods_structural_higher: int = 0
    mode: SweepMode = "legacy-remap"

    @property
    def dominated(self) -> bool:
        """The original is never better and at least once worse than its structural variant."""
        return self.periods_structural_lower == 0 and self.periods_structural_higher > 0

    @property
    def original_rate(self) -> float:
        return self.original_won / self.periods

    @property
    def structural_rate(self) -> float:
        return self.structural_won / self.periods

    @property
    def mcnemar_p_value(self) -> float:
        return mcnemar_exact_p_value(self.only_original_won, self.only_structural_won)

    @property
    def structural_ok(self) -> bool:
        return self.structural_expected >= self.original_expected

    @property
    def consistency_z(self) -> float:
        p = float(self.structural_expected)
        if p <= 0.0 or p >= 1.0:
            return 0.0
        return (self.structural_rate - p) / math.sqrt(p * (1 - p) / self.periods)

    @property
    def consistent(self) -> bool:
        return abs(self.consistency_z) <= Z_LIMIT

    @property
    def passed(self) -> bool:
        return self.unverified_periods == 0 and self.structural_ok and self.consistent


@cache
def exact_any_prize(tickets: tuple[tuple[int, ...], ...]) -> Fraction:
    """Exact OFFICIAL_ANY_PRIZE win probability (fast dynamic programming)."""
    return Fraction(covered_outcomes(tickets), TOTAL_OUTCOMES)


def _numbers(raw: object, label: str) -> tuple[int, ...]:
    parsed: object = json.loads(str(raw))
    if not isinstance(parsed, list) or any(
        type(number) is not int for number in cast(list[object], parsed)
    ):
        raise InputError(f"{label} must be a JSON array of integers")
    return tuple(cast(list[int], parsed))


def _portfolio(tickets: Iterable[Sequence[int]]) -> tuple[tuple[int, ...], ...]:
    return tuple(sorted(tuple(sorted(ticket)) for ticket in tickets))


def open_read_only(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True)
    connection.execute("PRAGMA query_only = ON")
    return connection


def _selection_parameters() -> tuple[str, int]:
    selection_end = draw_upper_bound(LOTTERY, DrawReadMode.EXPERIMENT)
    if selection_end is None:
        raise InputError(f"no selection end configured for {LOTTERY}")
    return LOTTERY, selection_end


def strategy_runs(
    connection: sqlite3.Connection, strategy_ids: frozenset[str] | None = None
) -> list[StrategyRun]:
    """Most COMPLETE cells in the selection period per strategy version (newest on ties)."""
    best: dict[tuple[str, str], tuple[int, str, str]] = {}
    for strategy_id, version, run_id, cells, created in connection.execute(
        RUNS_SQL, _selection_parameters()
    ):
        key = (str(strategy_id), str(version))
        if strategy_ids is not None and key[0] not in strategy_ids:
            continue
        candidate = (int(cells), str(created), str(run_id))
        if key not in best or candidate > best[key]:
            best[key] = candidate
    return [
        StrategyRun(strategy_id=sid, strategy_version=version, run_id=run_id, cells=cells)
        for (sid, version), (cells, _, run_id) in sorted(best.items())
    ]


def load_periods(
    connection: sqlite3.Connection, run: StrategyRun, *, mode: SweepMode = "legacy-remap"
) -> tuple[list[PairedPeriod], int, int]:
    """Periods at the strategy's usual ticket count, that count, and periods skipped."""
    raw: list[tuple[str, tuple[tuple[int, ...], ...], tuple[int, ...], tuple[int, ...], bool]] = []
    for cell_identity, draw_id, main_raw, special_raw, verified in connection.execute(
        CELLS_SQL, (run.run_id, run.strategy_id, run.strategy_version, *_selection_parameters())
    ):
        tickets = tuple(
            _numbers(ticket_raw, "ticket main_numbers_json")
            for (ticket_raw,) in connection.execute(TICKETS_SQL, (cell_identity,))
        )
        raw.append(
            (
                str(draw_id),
                tickets,
                _numbers(main_raw, "actual_main_numbers_json"),
                _numbers(special_raw, "actual_special_numbers_json"),
                verified == 1,
            )
        )
    counts = Counter(len(tickets) for _, tickets, _, _, _ in raw if tickets)
    if not counts:
        return [], 0, len(raw)
    ticket_count = max(counts.items(), key=lambda item: (item[1], -item[0]))[0]
    periods: list[PairedPeriod] = []
    skipped = 0
    for draw_id, tickets, main, specials, source_verified in raw:
        if len(tickets) < ticket_count or (mode == "product" and len(tickets) != ticket_count):
            skipped += 1
            continue
        if len(specials) != 1:
            raise InputError(f"draw {draw_id} must have exactly one special number")
        periods.append(
            SweepPeriod(
                target_draw_id=draw_id,
                tickets=tickets[:ticket_count],
                winning_main=main,
                winning_special=specials[0],
                source_verified=source_verified,
            )
        )
    return periods, ticket_count, skipped


def sweep_row(
    run: StrategyRun, periods: Sequence[PairedPeriod], skipped: int, *,
    mode: SweepMode = "legacy-remap",
) -> SweepRow:
    if not periods:
        raise ValueError("need at least one period")
    ticket_count = len(periods[0].tickets)
    original_won = structural_won = only_original = only_structural = 0
    original_expected = Fraction()
    structural_expected = Fraction()
    lower = higher = 0
    for period in periods:
        if mode == "product" and len(period.tickets) != ticket_count:
            raise InputError("all periods must retain the same ticket cost")
        if mode == "product":
            structural = structural_variant(
                run.strategy_id, period.tickets, OFFICIAL_ANY_PRIZE
            ).tickets
        elif mode == "legacy-remap":
            structural = remap_to_best_known_layout(period.tickets, OFFICIAL_ANY_PRIZE)
        else:
            raise InputError(f"unknown sweep mode: {mode}")
        original_win = portfolio_wins(
            period.tickets, period.winning_main, period.winning_special, OFFICIAL_ANY_PRIZE
        )
        structural_win = portfolio_wins(
            structural, period.winning_main, period.winning_special, OFFICIAL_ANY_PRIZE
        )
        original_won += original_win
        structural_won += structural_win
        only_original += original_win and not structural_win
        only_structural += structural_win and not original_win
        original_exact = exact_any_prize(_portfolio(period.tickets))
        structural_exact = exact_any_prize(_portfolio(structural))
        original_expected += original_exact
        structural_expected += structural_exact
        lower += structural_exact < original_exact
        higher += structural_exact > original_exact
    count = len(periods)
    return SweepRow(
        strategy_id=run.strategy_id,
        strategy_version=run.strategy_version,
        run_id=run.run_id,
        ticket_count=ticket_count,
        periods=count,
        skipped_short=skipped,
        unverified_periods=sum(
            not isinstance(p, SweepPeriod) or not p.source_verified for p in periods
        ),
        original_won=original_won,
        structural_won=structural_won,
        only_original_won=only_original,
        only_structural_won=only_structural,
        original_expected=original_expected / count,
        structural_expected=structural_expected / count,
        random_probability=random_win_probability(OFFICIAL_ANY_PRIZE, ticket_count),
        periods_structural_lower=lower,
        periods_structural_higher=higher,
        mode=mode,
    )


def _percent(value: float | Fraction) -> float:
    return round(float(value) * 100, 4)


def row_json(row: SweepRow) -> dict[str, object]:
    return {
        "strategy_id": row.strategy_id,
        "mode": row.mode,
        "strategy_version": row.strategy_version,
        "run_id": row.run_id,
        "ticket_count": row.ticket_count,
        "periods": row.periods,
        "skipped_short_periods": row.skipped_short,
        "skipped_cost_mismatch_periods": row.skipped_short if row.mode == "product" else None,
        "unverified_periods": row.unverified_periods,
        "original_won": row.original_won,
        "structural_won": row.structural_won,
        "only_original_won": row.only_original_won,
        "only_structural_won": row.only_structural_won,
        "original_rate_percent": _percent(row.original_rate),
        "structural_rate_percent": _percent(row.structural_rate),
        "original_expected_percent": _percent(row.original_expected),
        "structural_expected_percent": _percent(row.structural_expected),
        "random_percent": _percent(row.random_probability),
        "observed_gain_vs_random_points": _percent(row.structural_rate - row.random_probability),
        "exact_gain_vs_random_points": _percent(row.structural_expected - row.random_probability),
        "prediction_gain_points": _percent(row.structural_rate - row.structural_expected),
        "mcnemar_p_value": row.mcnemar_p_value,
        "consistency_z": round(row.consistency_z, 3),
        "structural_ok": row.structural_ok,
        "consistent": row.consistent,
        "passed": row.passed,
        "periods_structural_lower": row.periods_structural_lower,
        "periods_structural_higher": row.periods_structural_higher,
        "dominated": row.dominated,
    }


def format_table(rows: Sequence[SweepRow], skipped: Sequence[tuple[StrategyRun, str]]) -> str:
    failed = sum(not row.passed for row in rows)
    lines = [
        f"大樂透結構版成對驗收(含普獎):策略 {len(rows)},未通過 {failed},略過 {len(skipped)},"
        f"模式 {rows[0].mode if rows else '無'}",
        "策略 | 注數 | 期數 | 原版中/期望 | 結構版中/期望 | 隨機 | 實際增益/精確增益(百分點) | "
        "McNemar p | z | 結果",
        "--- | --- | --- | --- | --- | --- | --- | --- | --- | ---",
    ]
    for row in rows:
        result = "通過" if row.passed else "未通過"
        if row.unverified_periods:
            result = f"僅重數,來源未核實 {row.unverified_periods} 期"
        lines.append(
            f"{row.strategy_id} | {row.ticket_count} | {row.periods} | "
            f"{_percent(row.original_rate)}%/{_percent(row.original_expected)}% | "
            f"{_percent(row.structural_rate)}%/{_percent(row.structural_expected)}% | "
            f"{_percent(row.random_probability)}% | "
            f"{_percent(row.structural_rate - row.random_probability):+}/"
            f"{_percent(row.structural_expected - row.random_probability):+} | "
            f"{row.mcnemar_p_value:.3g} | {row.consistency_z:+.2f} | "
            f"{result}"
        )
    lines.extend(f"{run.strategy_id} | 略過:{reason}" for run, reason in skipped)
    return "\n".join(lines)


def format_dominated(rows: Sequence[SweepRow]) -> str:
    dominated = [row for row in rows if row.dominated]
    lines = [
        f"被自己結構版完全勝過的大樂透原版策略(含普獎):{len(dominated)} / {len(rows)} "
        f"模式 {rows[0].mode if rows else '無'}",
        "策略 | 注數 | 期數 | 結構版較高期數 | 原版精確/結構版精確 | 精確增益(百分點)",
        "--- | --- | --- | --- | --- | ---",
    ]
    lines.extend(
        f"{row.strategy_id} | {row.ticket_count} | {row.periods} | "
        f"{row.periods_structural_higher} | "
        f"{_percent(row.original_expected)}%/{_percent(row.structural_expected)}% | "
        f"{_percent(row.structural_expected - row.original_expected):+}"
        for row in sorted(
            dominated, key=lambda r: (-(r.structural_expected - r.original_expected), r.strategy_id)
        )
    )
    return "\n".join(lines)


def sweep(
    connection: sqlite3.Connection, strategy_ids: frozenset[str] | None = None, *,
    mode: SweepMode = "legacy-remap",
) -> tuple[list[SweepRow], list[tuple[StrategyRun, str]]]:
    rows: list[SweepRow] = []
    skipped: list[tuple[StrategyRun, str]] = []
    for run in strategy_runs(connection, strategy_ids):
        periods, ticket_count, short = load_periods(connection, run, mode=mode)
        if not periods:
            skipped.append((run, "沒有含票的完整期"))
        elif not 1 <= ticket_count <= MAX_TICKETS:
            skipped.append((run, f"{ticket_count} 注,超出 1 到 {MAX_TICKETS} 注"))
        else:
            rows.append(sweep_row(run, periods, short, mode=mode))
    rows.sort(key=lambda row: (row.ticket_count, -row.structural_won, row.strategy_id))
    return rows, skipped


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Paired structural-variant acceptance")
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--strategy-id", action="append")
    parser.add_argument("--table", action="store_true")
    parser.add_argument("--dominated", action="store_true")
    parser.add_argument("--mode", choices=("legacy-remap", "product"), default="legacy-remap")
    args = parser.parse_args(argv)
    requested = cast(list[str] | None, args.strategy_id)
    try:
        with open_read_only(cast(Path, args.database)) as connection:
            rows, skipped = sweep(
                connection, frozenset(requested) if requested else None, mode=args.mode
            )
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if not rows:
        print(f"error: {LOTTERY} 挑選期資料不足 (沒有可配對的完整期)", file=sys.stderr)
        if not skipped:
            return 2
    if args.dominated:
        if args.table:
            print(format_dominated(rows))
        else:
            payload = {
                "definition": OFFICIAL_ANY_PRIZE,
                "mode": args.mode,
                "strategies": len(rows),
                "dominated": [row_json(row) for row in rows if row.dominated],
            }
            print(json.dumps(payload, indent=2, ensure_ascii=False))
    elif args.table:
        print(format_table(rows, skipped))
    else:
        payload = {
            "definition": OFFICIAL_ANY_PRIZE,
            "mode": args.mode,
            "rows": [row_json(row) for row in rows],
            "skipped": [
                {
                    "strategy_id": run.strategy_id,
                    "strategy_version": run.strategy_version,
                    "reason": reason,
                }
                for run, reason in skipped
            ],
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    if not rows:
        return 2
    return 0 if args.dominated or all(row.passed for row in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
