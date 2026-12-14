#!/usr/bin/env python3
"""Full-history replay report for DAILY_539 and POWER_LOTTO original vs structural variants.

Reads replay-backfill stage databases read-only and, per strategy, per actual
ticket count K and per original/structural (``_layout``) pair, reports:

* evaluated periods (COMPLETE cells), success periods (any official prize,
  普獎 included, on at least one ticket, recounted from the stored tickets),
  warm-up periods excluded (NOT_ELIGIBLE: insufficient history) and missing
  periods (any other non-COMPLETE status);
* the exact chance that the period's actual ticket set wins (summed over the
  evaluated periods), the iid uniform random baseline for the same K, the
  structural gain (exact - iid) and the predictive gain (actual - exact);
* a one-sided exact Poisson-binomial p-value for predictive gain > 0 and its
  Holm adjustment across every strategy of the same lottery.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from functools import cache
from math import comb, sqrt
from pathlib import Path
from typing import Any, Literal, cast

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.application.t539_best_layout import exact_t539_success_probability
from lottolab.application.win_rate_multiple_comparison import holm_adjust

Lottery = Literal["DAILY_539", "POWER_LOTTO"]
LOTTERIES: tuple[Lottery, ...] = ("DAILY_539", "POWER_LOTTO")
LAYOUT_SUFFIX = "_layout"
WARMUP_STATUS = "NOT_ELIGIBLE"
COMPLETE_STATUS = "COMPLETE"
Ticket = tuple[tuple[int, ...], int | None]


@dataclass(frozen=True, slots=True)
class StrategyInfo:
    """Inventory facts for one replayed strategy."""

    strategy_id: str
    strategy_version: str
    declared_ticket_count: int

    @property
    def is_structural(self) -> bool:
        return self.strategy_id.endswith(LAYOUT_SUFFIX)

    @property
    def parent_id(self) -> str:
        return self.strategy_id.removesuffix(LAYOUT_SUFFIX)


@dataclass(frozen=True, slots=True)
class Cell:
    """One replayed (strategy, target draw) cell."""

    lottery: Lottery
    strategy_id: str
    strategy_version: str
    target_draw_id: str
    status: str
    tickets: tuple[Ticket, ...] = ()
    winning_main: tuple[int, ...] = ()
    winning_special: int | None = None
    recorded_success: bool | None = None


@dataclass(slots=True)
class Tally:
    """Running totals for a set of evaluated periods."""

    evaluated: int = 0
    wins: int = 0
    expected: float = 0.0
    variance: float = 0.0
    iid: float = 0.0
    probabilities: list[float] = field(default_factory=lambda: [])

    def add(self, win: bool, probability: float, iid: float) -> None:
        self.evaluated += 1
        self.wins += int(win)
        self.expected += probability
        self.variance += probability * (1.0 - probability)
        self.iid += iid
        self.probabilities.append(probability)

    def merge(self, other: Tally) -> None:
        self.evaluated += other.evaluated
        self.wins += other.wins
        self.expected += other.expected
        self.variance += other.variance
        self.iid += other.iid

    def summary(self) -> dict[str, Any]:
        n = self.evaluated
        if n == 0:
            return {"evaluated": 0, "wins": 0}
        z = (self.wins - self.expected) / sqrt(self.variance) if self.variance > 0 else 0.0
        return {
            "evaluated": n,
            "wins": self.wins,
            "win_rate": self.wins / n,
            "exact_expected_rate": self.expected / n,
            "iid_random_rate": self.iid / n,
            "structural_gain_pp": 100.0 * (self.expected - self.iid) / n,
            "predictive_gain_pp": 100.0 * (self.wins - self.expected) / n,
            "z": z,
        }


def iid_single_ticket_probability(lottery: Lottery) -> Fraction:
    """Chance one uniformly random ticket wins any official prize (普獎 included)."""
    if lottery == "DAILY_539":
        total = comb(39, 5)
        losing = comb(34, 5) + 5 * comb(34, 4)
        return Fraction(total - losing, total)
    total = comb(38, 6)
    three_plus = sum(comb(6, m) * comb(32, 6 - m) for m in range(3, 7))
    one_or_two = sum(comb(6, m) * comb(32, 6 - m) for m in (1, 2))
    return Fraction(three_plus, total) + Fraction(one_or_two, total) * Fraction(1, 8)


def iid_baseline(lottery: Lottery, ticket_count: int) -> Fraction:
    """Chance at least one of K independent uniformly random tickets wins."""
    if ticket_count < 1:
        raise ValueError("ticket count must be positive")
    return 1 - (1 - iid_single_ticket_probability(lottery)) ** ticket_count


def ticket_wins(
    lottery: Lottery, ticket: Ticket, winning_main: Sequence[int], winning_special: int | None
) -> bool:
    """Any official prize: 539 two or more matches; Power 3+ or 1+ with zone 2."""
    numbers, zone = ticket
    matches = len(set(numbers) & set(winning_main))
    if lottery == "DAILY_539":
        return matches >= 2
    return matches >= 3 or (matches >= 1 and zone is not None and zone == winning_special)


def ticket_set_wins(
    lottery: Lottery,
    tickets: Iterable[Ticket],
    winning_main: Sequence[int],
    winning_special: int | None,
) -> bool:
    return any(ticket_wins(lottery, t, winning_main, winning_special) for t in tickets)


def _normalize(tickets: Iterable[Ticket]) -> tuple[Ticket, ...]:
    return tuple(sorted((tuple(sorted(numbers)), zone) for numbers, zone in tickets))


@cache
def _exact_cached(lottery: Lottery, tickets: tuple[Ticket, ...]) -> float:
    if lottery == "DAILY_539":
        return float(exact_t539_success_probability([numbers for numbers, _ in tickets]))
    power: list[tuple[Sequence[int], int]] = []
    for numbers, zone in tickets:
        if zone is None:
            raise ValueError("Power Lotto ticket has no second-zone number")
        power.append((numbers, zone))
    return float(exact_power_success(power))


def exact_ticket_set_probability(lottery: Lottery, tickets: Iterable[Ticket]) -> float:
    """Exact chance the ticket set wins any prize over all equally likely draws."""
    return _exact_cached(lottery, _normalize(tickets))


def poisson_binomial_upper_tail(probabilities: Sequence[float], observed: int) -> float:
    """P(X >= observed) for a sum of independent Bernoulli(p_i) variables."""
    if observed <= 0:
        return 1.0
    if observed > len(probabilities):
        return 0.0
    pmf = [1.0]
    for p in probabilities:
        q = 1.0 - p
        nxt = [0.0] * (len(pmf) + 1)
        for count, mass in enumerate(pmf):
            if mass:
                nxt[count] += mass * q
                nxt[count + 1] += mass * p
        pmf = nxt
    return min(1.0, max(0.0, sum(pmf[observed:])))


def _poisson_binomial_upper_tail_fast(probabilities: Sequence[float], observed: int) -> float:
    """Same as ``poisson_binomial_upper_tail`` using numpy for long sequences."""
    if observed <= 0:
        return 1.0
    if observed > len(probabilities):
        return 0.0
    import numpy as np

    pmf = np.zeros(len(probabilities) + 1, dtype=np.float64)
    pmf[0] = 1.0
    for index, p in enumerate(probabilities, start=1):
        pmf[1 : index + 1] = pmf[1 : index + 1] * (1.0 - p) + pmf[0:index] * p
        pmf[0] *= 1.0 - p
    return float(min(1.0, max(0.0, float(pmf[observed:].sum()))))


def _parse_cell(lottery: Lottery, payload: Mapping[str, Any]) -> Cell:
    tickets: list[Ticket] = []
    for raw in cast(list[dict[str, Any]], payload.get("predicted_tickets") or []):
        special = raw.get("special_number")
        tickets.append(
            (
                tuple(int(n) for n in cast(list[int], raw["main_numbers"])),
                int(special) if special is not None else None,
            )
        )
    winning = cast(dict[str, Any], payload.get("winning_numbers") or {})
    special_win = winning.get("special_number")
    recorded = payload.get("combination_success")
    return Cell(
        lottery=lottery,
        strategy_id=str(payload["strategy_id"]),
        strategy_version=str(payload["strategy_version"]),
        target_draw_id=str(payload["target_draw_id"]),
        status=str(payload["execution_status"]),
        tickets=tuple(tickets),
        winning_main=tuple(int(n) for n in cast(list[int], winning.get("main_numbers") or [])),
        winning_special=int(special_win) if special_win is not None else None,
        recorded_success=recorded if isinstance(recorded, bool) else None,
    )


def load_cells(databases: Sequence[Path], lotteries: Sequence[Lottery]) -> Iterator[Cell]:
    """Yield every stage cell of the requested lotteries, opening each DB read-only."""
    for database in databases:
        connection = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            connection.execute("PRAGMA query_only=ON")
            for lottery in lotteries:
                rows = connection.execute(
                    "SELECT payload_json FROM replay_backfill_cells WHERE lottery_type=?",
                    (lottery,),
                )
                for (raw,) in rows:
                    yield _parse_cell(lottery, cast(dict[str, Any], json.loads(raw)))
        finally:
            connection.close()


@dataclass(slots=True)
class _StrategyState:
    info: StrategyInfo
    lottery: Lottery
    total: Tally = field(default_factory=Tally)
    by_k: dict[int, Tally] = field(default_factory=lambda: {})
    warmup: int = 0
    missing: int = 0
    missing_by_status: dict[str, int] = field(default_factory=lambda: {})
    recount_mismatches: int = 0
    first_evaluated: str | None = None
    last_evaluated: str | None = None
    outcomes: dict[str, tuple[bool, float, int]] = field(default_factory=lambda: {})


def _draw_key(draw_id: str) -> tuple[int, str]:
    return (int(draw_id), draw_id) if draw_id.isdigit() else (0, draw_id)


def build_report(
    cells: Iterable[Cell],
    inventory: Mapping[Lottery, Mapping[str, StrategyInfo]],
    *,
    exact_tail: bool = True,
) -> dict[str, Any]:
    """Aggregate cells into per-strategy, per-K and paired original/structural results."""
    states: dict[tuple[Lottery, str], _StrategyState] = {}
    for lottery, strategies in inventory.items():
        for strategy_id, info in strategies.items():
            states[(lottery, strategy_id)] = _StrategyState(info=info, lottery=lottery)
    unknown: dict[str, int] = defaultdict(int)
    duplicates = 0
    for cell in cells:
        state = states.get((cell.lottery, cell.strategy_id))
        if state is None or state.info.strategy_version != cell.strategy_version:
            unknown[f"{cell.lottery}:{cell.strategy_id}:{cell.strategy_version}"] += 1
            continue
        if cell.status == WARMUP_STATUS:
            state.warmup += 1
            continue
        if cell.status != COMPLETE_STATUS or not cell.tickets:
            state.missing += 1
            state.missing_by_status[cell.status] = state.missing_by_status.get(cell.status, 0) + 1
            continue
        if cell.target_draw_id in state.outcomes:
            duplicates += 1
            continue
        win = ticket_set_wins(cell.lottery, cell.tickets, cell.winning_main, cell.winning_special)
        if cell.recorded_success is not None and cell.recorded_success != win:
            state.recount_mismatches += 1
        k = len(cell.tickets)
        probability = exact_ticket_set_probability(cell.lottery, cell.tickets)
        iid = float(iid_baseline(cell.lottery, k))
        state.total.add(win, probability, iid)
        state.by_k.setdefault(k, Tally()).add(win, probability, iid)
        state.outcomes[cell.target_draw_id] = (win, probability, k)
        if state.first_evaluated is None or _draw_key(cell.target_draw_id) < _draw_key(
            state.first_evaluated
        ):
            state.first_evaluated = cell.target_draw_id
        if state.last_evaluated is None or _draw_key(cell.target_draw_id) > _draw_key(
            state.last_evaluated
        ):
            state.last_evaluated = cell.target_draw_id

    tail = _poisson_binomial_upper_tail_fast if exact_tail else poisson_binomial_upper_tail
    report: dict[str, Any] = {
        "success_definition": "OFFICIAL_ANY_PRIZE (普獎 included); a period wins when "
        "at least one ticket wins",
        "p_value": "one-sided exact Poisson-binomial P(W >= observed) under each period's "
        "exact ticket-set probability; Holm across all strategies of one lottery",
        "unknown_cells": dict(sorted(unknown.items())),
        "duplicate_cells": duplicates,
        "lotteries": {},
    }
    for lottery in inventory:
        lottery_states = sorted(
            (s for (lt, _), s in states.items() if lt == lottery),
            key=lambda s: (s.info.declared_ticket_count, s.info.parent_id, s.info.is_structural),
        )
        rows: list[dict[str, Any]] = []
        for state in lottery_states:
            row: dict[str, Any] = {
                "strategy_id": state.info.strategy_id,
                "strategy_version": state.info.strategy_version,
                "role": "structural" if state.info.is_structural else "original",
                "parent_strategy_id": state.info.parent_id,
                "declared_k": state.info.declared_ticket_count,
                "actual_k_counts": {str(k): t.evaluated for k, t in sorted(state.by_k.items())},
                "warmup_excluded": state.warmup,
                "missing": state.missing,
                "missing_by_status": dict(sorted(state.missing_by_status.items())),
                "recount_mismatches": state.recount_mismatches,
                "first_evaluated_draw": state.first_evaluated,
                "last_evaluated_draw": state.last_evaluated,
                **state.total.summary(),
            }
            row["p_one_sided"] = (
                tail(state.total.probabilities, state.total.wins) if state.total.evaluated else None
            )
            rows.append(row)
        tested = [i for i, row in enumerate(rows) if row["p_one_sided"] is not None]
        adjusted = holm_adjust([float(rows[i]["p_one_sided"]) for i in tested])
        for i, value in zip(tested, adjusted, strict=True):
            rows[i]["holm_p"] = value

        groups: dict[tuple[str, int], Tally] = {}
        for state in lottery_states:
            role = "structural" if state.info.is_structural else "original"
            for k, tally in state.by_k.items():
                groups.setdefault((role, k), Tally()).merge(tally)
        group_rows = [
            {"role": role, "k": k, **tally.summary()}
            for (role, k), tally in sorted(groups.items(), key=lambda kv: (kv[0][1], kv[0][0]))
        ]

        by_id = {state.info.strategy_id: state for state in lottery_states}
        paired_by_k: dict[int, dict[str, Tally]] = {}
        pair_rows: list[dict[str, Any]] = []
        for state in lottery_states:
            if state.info.is_structural:
                continue
            layout = by_id.get(state.info.strategy_id + LAYOUT_SUFFIX)
            partner = layout if layout is not None else state
            common = sorted(set(state.outcomes) & set(partner.outcomes), key=_draw_key)
            original_tally, structural_tally = Tally(), Tally()
            for draw_id in common:
                for tally, source in ((original_tally, state), (structural_tally, partner)):
                    win, probability, k = source.outcomes[draw_id]
                    tally.add(win, probability, float(iid_baseline(lottery, k)))
            k_key = state.info.declared_ticket_count
            bucket = paired_by_k.setdefault(k_key, {"original": Tally(), "structural": Tally()})
            bucket["original"].merge(original_tally)
            bucket["structural"].merge(structural_tally)
            pair_rows.append(
                {
                    "original_strategy_id": state.info.strategy_id,
                    "structural_strategy_id": layout.info.strategy_id if layout else None,
                    "declared_k": k_key,
                    "common_periods": len(common),
                    "original_wins": original_tally.wins,
                    "structural_wins": structural_tally.wins,
                    "original_exact_expected": original_tally.expected,
                    "structural_exact_expected": structural_tally.expected,
                }
            )
        paired_rows = [
            {
                "k": k,
                "original": bucket["original"].summary(),
                "structural": bucket["structural"].summary(),
            }
            for k, bucket in sorted(paired_by_k.items())
        ]
        headline: dict[str, Any] = {}
        for scope, min_k in (("all_k", 1), ("k_ge_2", 2)):
            totals = {"original": Tally(), "structural": Tally()}
            for k, bucket in paired_by_k.items():
                if k >= min_k:
                    for name, tally in totals.items():
                        tally.merge(bucket[name])
            headline[scope] = {name: tally.summary() for name, tally in totals.items()}
        holm_values = [row["holm_p"] for row in rows if "holm_p" in row]
        report["lotteries"][lottery] = {
            "strategy_count": {
                "original": sum(1 for s in lottery_states if not s.info.is_structural),
                "structural": sum(1 for s in lottery_states if s.info.is_structural),
            },
            "warmup_excluded_cells": sum(s.warmup for s in lottery_states),
            "missing_cells": sum(s.missing for s in lottery_states),
            "recount_mismatches": sum(s.recount_mismatches for s in lottery_states),
            "min_holm_p": min(holm_values) if holm_values else None,
            "headline_paired": headline,
            "paired_by_k": paired_rows,
            "groups_by_actual_k": group_rows,
            "pairs": pair_rows,
            "strategies": rows,
        }
    return report


def native_inventory(lottery: Lottery, max_k: int = 10) -> dict[str, StrategyInfo]:
    """Current native 1..max_k ticket bindings for one lottery (originals and layouts)."""
    from lottolab.application.native_replay_inventory import native_strategy_inventory
    from lottolab.domain.draws import LotteryType

    bindings, _ = native_strategy_inventory(LotteryType(lottery))
    result: dict[str, StrategyInfo] = {}
    for binding in bindings:
        strategy = binding.strategy
        if 1 <= strategy.native_ticket_count <= max_k:
            result[strategy.strategy_id] = StrategyInfo(
                strategy.strategy_id, strategy.strategy_version, strategy.native_ticket_count
            )
    return result


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", type=Path, action="append", required=True)
    parser.add_argument("--lottery", choices=LOTTERIES, action="append")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--max-k", type=int, default=10)
    args = parser.parse_args(argv)
    lotteries: list[Lottery] = list(args.lottery or LOTTERIES)
    inventory: dict[Lottery, Mapping[str, StrategyInfo]] = {
        lottery: native_inventory(lottery, args.max_k) for lottery in lotteries
    }
    stages: list[Path] = list(args.stage)
    report = build_report(load_cells(stages, lotteries), inventory)
    report["stage_databases"] = [
        {"path": str(path), "sha256": _sha256(path), "bytes": path.stat().st_size}
        for path in stages
    ]
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8"
    )
    for lottery in lotteries:
        section = report["lotteries"][lottery]
        print(lottery, json.dumps(section["headline_paired"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
