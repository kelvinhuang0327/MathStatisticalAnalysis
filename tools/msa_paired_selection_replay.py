"""Replay five largest 539, Power or Big Lotto portfolios and layouts, no writeback.

Run as python -m tools.msa_paired_selection_replay --lottery DAILY_539
--draws COPY/lottolab.db --inventory COPY/t539-historical.sqlite3. For POWER_LOTTO
use a copy of the current P638 replay database. For BIG_LOTTO use a copy of
lottolab.db for --draws and a copy of the replay backfill database for
--inventory. Draws are read in EXPERIMENT mode only, so the selection window
ends at the configured selection end (BIG_LOTTO 115000011) and holdout draws
are never read. Both databases are opened read-only; redirect stdout to
scratch JSONL. Only the final summary denotes a complete run. Each earlier
line retains the ordered predictions, causal cutoff, score and exact
probability for one cell.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing
from dataclasses import dataclass, replace
from fractions import Fraction
from itertools import pairwise
from pathlib import Path

from lottolab.application.biglotto_structural_variants import (
    structural_variant as biglotto_structural_variant,
)
from lottolab.application.historical_replay_adapters import (
    BigLottoReplayAdapter,
    Daily539ReplayAdapter,
    PowerLottoReplayAdapter,
    ReplayStrategyBinding,
    binding_from_p638_spec,
    t539_replay_bindings,
)
from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound
from lottolab.application.other_lottery_layout_replay import layout_strategy_version
from lottolab.application.replay_official_ranking import iid_period_probability, score_period
from lottolab.application.t539_structural_variants import t539_structural_variant
from lottolab.application.use_cases.historical_replay_controller import (
    HistoricalReplayAdapter,
    HistoricalReplayController,
)
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import (
    HistoricalReplayMode,
    HistoricalReplayRequest,
    ReplayBehavior,
    ReplayCellStatus,
    ReplayDraw,
    ReplayEvaluation,
    ReplaySourceSnapshot,
    ReplayStrategy,
    ReplayTargetRecord,
    ReplayTicket,
)
from lottolab.infrastructure.persistence.p638_current_ranking_forwarder import CURRENT_STRATEGIES
from lottolab.infrastructure.persistence.replay_backfill_store import load_draw_snapshot
from tools.msa_structural_variants import power_variant

GAMES = (LotteryType.DAILY_539, LotteryType.POWER_LOTTO, LotteryType.BIG_LOTTO)
PERIODS = 750
PARENTS = 5
# Any-prize Big Lotto layouts are certified for 1..10 tickets
# (BigLottoSelectionLayout); larger portfolios have no structural arm here.
BIG_LOTTO_MAX_LAYOUT_TICKETS = 10
# ADR-0006: evolution_engine (and its layout) is formally excluded from replay.
BIG_LOTTO_EXCLUDED_PARENTS = frozenset({"legacy_biglotto__evolution_engine__3df019c31ce4"})
type Portfolio = tuple[ReplayTicket, ...]


def biglotto_parent_bindings(
    bindings: Sequence[ReplayStrategyBinding] | None = None,
) -> tuple[ReplayStrategyBinding, ...]:
    """Eligible Big Lotto parents, largest portfolio first, outcome-free.

    A parent must have a registered ``_layout`` child in the native inventory,
    a 1..10 ticket budget, and a reproducible behavior. Ranking is by ticket
    count then strategy id only; no draw outcome is consulted.
    """
    if bindings is None:
        bindings = _native_biglotto_bindings()
    ids = {b.strategy.strategy_id for b in bindings}
    eligible = [
        b
        for b in bindings
        if not b.strategy.strategy_id.endswith("_layout")
        and b.strategy.strategy_id not in BIG_LOTTO_EXCLUDED_PARENTS
        and 1 <= b.strategy.native_ticket_count <= BIG_LOTTO_MAX_LAYOUT_TICKETS
        and b.strategy.behavior is not ReplayBehavior.LEGACY_NONDETERMINISTIC
        and b.strategy.strategy_id + "_layout" in ids
    ]
    eligible.sort(key=lambda b: (-b.strategy.native_ticket_count, b.strategy.strategy_id))
    return tuple(eligible)


def _select_biglotto_parents(inventory: Path) -> tuple[ReplayStrategyBinding, ...]:
    """Check the replay backfill inventory before ranking, without outcomes.

    Only strategy identities are read (never target draws), so no holdout
    outcome can leak into parent selection. Both arms of every selected pair
    must be registered executable for BIG_LOTTO.
    """
    bindings = _native_biglotto_bindings()
    parents = biglotto_parent_bindings(bindings)[:PARENTS]
    if len(parents) < PARENTS:
        raise ValueError("replay inventory does not match the native strategies")
    by_id = {b.strategy.strategy_id: b.strategy for b in bindings}
    expected = {
        (strategy.strategy_id, strategy.strategy_version)
        for parent in parents
        for strategy in (
            parent.strategy,
            by_id[parent.strategy.strategy_id + "_layout"],
        )
    }
    with closing(
        sqlite3.connect(inventory.resolve(strict=True).as_uri() + "?mode=ro", uri=True)
    ) as db:
        db.execute("PRAGMA query_only = ON")
        rows = db.execute(
            "SELECT DISTINCT strategy_id, strategy_version "
            "FROM replay_backfill_strategy_inventory "
            "WHERE lottery_type=? AND executable=1",
            (LotteryType.BIG_LOTTO.value,),
        ).fetchall()
    if not expected.issubset({(row[0], row[1]) for row in rows}):
        raise ValueError("replay inventory does not match the native strategies")
    return parents


def _native_biglotto_bindings() -> tuple[ReplayStrategyBinding, ...]:
    from lottolab.application.native_replay_inventory import native_strategy_inventory

    bindings, _accounts = native_strategy_inventory(LotteryType.BIG_LOTTO)
    return bindings


def select_parents(game: LotteryType, inventory: Path) -> tuple[ReplayStrategyBinding, ...]:
    """Check the full replay ledger before ranking, without consulting outcomes."""
    if game is LotteryType.BIG_LOTTO:
        return _select_biglotto_parents(inventory)
    if game is LotteryType.DAILY_539:
        bindings = t539_replay_bindings()
        source = "strategy_coverage WHERE lottery_type=?"
    elif game is LotteryType.POWER_LOTTO:
        # The generic backfill CLI only binds Waves 1 and 2.
        bindings = tuple(binding_from_p638_spec(spec) for spec in CURRENT_STRATEGIES)
        source = "strategy_ledger WHERE lottery_type=? AND selected=1"
    else:
        raise ValueError("unsupported lottery")
    query = (
        "SELECT DISTINCT strategy_id, strategy_version, native_ticket_count, min_history "
        f"FROM {source} ORDER BY native_ticket_count DESC, strategy_id"
    )
    with closing(
        sqlite3.connect(inventory.resolve(strict=True).as_uri() + "?mode=ro", uri=True)
    ) as db:
        db.execute("PRAGMA query_only = ON")
        rows = db.execute(query, (game.value,)).fetchall()
    by_id = {b.strategy.strategy_id: b for b in bindings}
    expected = {
        (s.strategy_id, s.strategy_version, s.native_ticket_count, s.min_history)
        for s in (b.strategy for b in bindings)
    }
    if len(by_id) != len(bindings) or len(rows) < PARENTS or set(rows) != expected:
        raise ValueError("replay inventory does not match the native strategies")
    return tuple(by_id[row[0]] for row in rows[:PARENTS])


def selection(game: LotteryType, database: Path) -> tuple[ReplayDraw, ...]:
    mode = DrawReadMode.EXPERIMENT
    end = draw_upper_bound(game.value, mode)
    if end is None:
        raise ValueError("missing experiment boundary")
    draws = load_draw_snapshot(database, game, mode=mode)
    # Fail closed even if a snapshot source ever returns past the selection
    # end: holdout and deferred draws must never enter a paired replay.
    if any(int(draw.draw_number) > end for draw in draws):
        raise ValueError("selection window exceeds the selection end")
    if len(draws) < PERIODS or int(draws[-1].draw_number) != end:
        raise ValueError("incomplete selection window")
    if any(
        int(a.draw_number) >= int(b.draw_number) or a.draw_date >= b.draw_date
        for a, b in pairwise(draws)
    ):
        raise ValueError("draw IDs and dates must strictly increase")
    return draws


def zones(tickets: Portfolio) -> tuple[int, ...]:
    numbers = tuple(t.special_number for t in tickets if t.special_number is not None)
    if len(numbers) != len(tickets):
        raise ValueError("missing Power second zone")
    return numbers


@dataclass(frozen=True)
class Prediction:
    tickets: Portfolio
    probability: Fraction


def paired_predictions(
    game: LotteryType, sid: str, tickets: Portfolio
) -> tuple[Prediction, Prediction]:
    mains = tuple(t.main_numbers for t in tickets)
    if game is LotteryType.DAILY_539:
        if any(t.special_number is not None for t in tickets):
            raise ValueError("unexpected 539 special number")
        daily = t539_structural_variant(sid, mains)
        mapped = tuple(ReplayTicket(i, m) for i, m in enumerate(daily.tickets, 1))
        return Prediction(tickets, daily.original_probability), Prediction(
            mapped, daily.structural_probability
        )
    if game is LotteryType.BIG_LOTTO:
        # Big Lotto tickets carry no chosen special number; the draw's special
        # is scored, not predicted. Any-prize layouts exist for 1..10 tickets.
        if not 1 <= len(tickets) <= BIG_LOTTO_MAX_LAYOUT_TICKETS:
            raise ValueError("Big Lotto paired replay requires 1..10 tickets")
        big = biglotto_structural_variant(sid, mains)
        mapped = tuple(ReplayTicket(i, m) for i, m in enumerate(big.tickets, 1))
        return Prediction(tickets, big.original_probability), Prediction(
            mapped, big.structural_probability
        )
    if game is not LotteryType.POWER_LOTTO:
        raise ValueError("unsupported lottery")
    power = power_variant(sid, tuple(zip(mains, zones(tickets), strict=True)))
    mapped = tuple(ReplayTicket(i, m, z) for i, (m, z) in enumerate(power.tickets, 1))
    return Prediction(tickets, power.original_probability), Prediction(
        mapped, power.structural_probability
    )


class PairedAdapter:
    """One target per instance. Both arms share exactly one blinded parent prediction."""

    def __init__(self, native: HistoricalReplayAdapter, parents: Sequence[ReplayStrategy]):
        self.native = native
        self.lottery_type = native.lottery_type
        self.parents = {s.strategy_id: s for s in parents}
        self.predictions: dict[str, Prediction] = {}

    def expected_native_ticket_count(
        self, strategy: ReplayStrategy, history: tuple[ReplayDraw, ...], target: ReplayDraw
    ) -> int:
        """Both arms share the parent's (possibly draw-specific) budget."""
        sid = strategy.strategy_id.removesuffix("_layout")
        parent = self.parents[sid]
        resolver = getattr(self.native, "expected_native_ticket_count", None)
        if not callable(resolver):
            return parent.native_ticket_count
        blind = replace(target, main_numbers=(0,), special_number=None)
        count = resolver(parent, history, blind)
        if type(count) is not int or count < 1:
            raise ValueError("expected_native_ticket_count must return a positive exact integer")
        return count

    def generate(
        self, strategy: ReplayStrategy, history: tuple[ReplayDraw, ...], target: ReplayDraw
    ) -> Portfolio:
        sid = strategy.strategy_id.removesuffix("_layout")
        if sid not in self.predictions:
            blind = replace(target, main_numbers=(0,), special_number=None)
            tickets = self.native.generate(self.parents[sid], history, blind)
            self.predictions[sid], self.predictions[sid + "_layout"] = paired_predictions(
                self.lottery_type, sid, tickets
            )
        return self.predictions[strategy.strategy_id].tickets

    def evaluate(
        self, strategy: ReplayStrategy, ticket: ReplayTicket, target: ReplayDraw
    ) -> ReplayEvaluation:
        return self.native.evaluate(strategy, ticket, target)


def replay_target(
    native: HistoricalReplayAdapter,
    parents: Sequence[ReplayStrategy],
    history: tuple[ReplayDraw, ...],
    target: ReplayDraw,
) -> Iterator[tuple[ReplayTargetRecord, Fraction]]:
    adapter = PairedAdapter(native, parents)
    big = target.lottery_type is LotteryType.BIG_LOTTO
    strategies = tuple(
        arm
        for s in parents
        for arm in (
            s,
            replace(
                s,
                strategy_id=s.strategy_id + "_layout",
                # Big Lotto layout identity matches the registered
                # BigLottoSelectionLayout child; other games keep "v1".
                strategy_version=layout_strategy_version(s.strategy_version) if big else "v1",
                strategy_name=s.strategy_name + (" — 結構版" if big else " layout"),
                fingerprint=None,
            ),
        )
    )
    result = HistoricalReplayController(adapter).execute(
        HistoricalReplayRequest(
            target.lottery_type,
            HistoricalReplayMode.INCREMENTAL_REFRESH,
            ReplaySourceSnapshot(target.lottery_type, history, (target,)),
            strategies,
        )
    )
    if {r.strategy for r in result.records} != set(strategies) or len(result.records) != len(
        strategies
    ):
        raise ValueError("missing or duplicate cells")
    if len({r.history_fingerprint for r in result.records}) != 1:
        raise ValueError("inconsistent causal histories")
    for record in result.records:
        if record.status is not ReplayCellStatus.COMPLETE:
            raise ValueError(f"{record.cell_key}: {record.status} {record.reason}")
        if record.target != target or record.causal_history != history:
            raise ValueError("unexpected target or causal history")
        yield record, adapter.predictions[record.strategy.strategy_id].probability


@dataclass
class Scores:
    wins: int = 0
    periods: int = 0
    expected: Fraction = Fraction()
    # Sum of per-period iid baselines at each period's actual ticket count,
    # so a draw-specific budget does not distort the random comparison.
    baseline: Fraction = Fraction()

    def summary(self) -> dict[str, int | str]:
        expected = self.expected / self.periods
        baseline = self.baseline / self.periods
        return {
            "periods": self.periods,
            "wins": self.wins,
            "expected": str(expected),
            "random": str(baseline),
            "structural_gain": str(expected - baseline),
            "predictive_gain": str(Fraction(self.wins, self.periods) - expected),
        }


def replay(game: LotteryType, inventory: Path, database: Path) -> None:
    bindings = select_parents(game, inventory)
    parents = tuple(b.strategy for b in bindings)
    native: HistoricalReplayAdapter
    if game is LotteryType.DAILY_539:
        native = Daily539ReplayAdapter(bindings)
    elif game is LotteryType.POWER_LOTTO:
        native = PowerLottoReplayAdapter(bindings)
    elif game is LotteryType.BIG_LOTTO:
        native = BigLottoReplayAdapter(bindings)
    else:
        raise ValueError("unsupported lottery")
    draws = selection(game, database)
    scores: dict[str, Scores] = {}
    for index in range(len(draws) - PERIODS, len(draws)):
        target = draws[index]
        for cell, probability in replay_target(native, parents, draws[:index], target):
            sid = cell.strategy.strategy_id
            mains = tuple(t.main_numbers for t in cell.tickets)
            special = zones(cell.tickets) if game is LotteryType.POWER_LOTTO else None
            won = score_period(
                game.value, mains, target.main_numbers, target.special_number, special
            )
            if won is None or won != any(e.is_winner for e in cell.evaluations):
                raise ValueError(f"unverified period score for {cell.cell_key}")
            baseline = iid_period_probability(game.value, len(mains))
            if baseline is None:
                raise ValueError("missing random baseline")
            score = scores.setdefault(sid, Scores())
            score.periods += 1
            score.wins += won
            score.expected += probability
            score.baseline += baseline
            print(
                json.dumps(
                    {
                        "lottery": game.value,
                        "draw": target.draw_number,
                        "strategy": sid,
                        "version": cell.strategy.strategy_version,
                        "status": cell.status.value,
                        "cutoff": draws[index - 1].draw_number,
                        "history_count": index,
                        "history_fingerprint": cell.history_fingerprint,
                        "mains": mains,
                        "zones": special,
                        "won": won,
                        "exact": str(probability),
                    }
                ),
                flush=True,
            )
    summary: dict[str, object] = {}
    for parent in parents:
        for sid in (parent.strategy_id, parent.strategy_id + "_layout"):
            if scores[sid].periods != PERIODS:
                raise ValueError(f"incomplete window for {sid}")
            summary[sid] = scores[sid].summary()
    print(json.dumps({"summary": summary}))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lottery", choices=[g.value for g in GAMES], required=True)
    parser.add_argument("--draws", type=Path, required=True)
    parser.add_argument("--inventory", type=Path, required=True)
    args = parser.parse_args()
    replay(LotteryType(args.lottery), args.inventory, args.draws)


if __name__ == "__main__":
    main()
