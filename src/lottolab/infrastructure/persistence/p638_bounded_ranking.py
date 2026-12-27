"""Recompute a stored P638 official-prize ranking from its per-draw rows.

The stored ``*_ranking`` tables aggregate every replayed draw, so they cannot
be shown once draws after the selection end exist. This reads the sibling
``*_target`` and ``*_ticket`` rows instead, with the same statistics and order
as the forwarders that built the stored tables. It never writes.
"""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from typing import Literal

from lottolab.application.p638_historical import (
    P638HistoricalResultsUnavailableError,
    P638RankingRecord,
)
from lottolab.domain.prize_evaluation import POWER_LOTTO_PRIZE_RULE_CONTRACT

RankingTables = Literal["p638_current", "p638_all10", "p638_all23"]

_TIER_IDS_BY_ORDER = tuple(
    tier.tier_id.value
    for tier in sorted(POWER_LOTTO_PRIZE_RULE_CONTRACT.tiers, key=lambda t: t.tier_order)
)
_NO_LIMIT = 2**63 - 1


def recompute_rankings(
    connection: sqlite3.Connection,
    tables: RankingTables,
    run_id: str,
    selection_end: int | None,
) -> tuple[P638RankingRecord, ...]:
    """Rank one run from draws numbered at or below ``selection_end``.

    ``None`` sets no limit. It exists only to check this recomputation against
    the stored table; request paths always pass the selection end.
    """
    bound = _NO_LIMIT if selection_end is None else selection_end
    run = connection.execute(
        f"SELECT prize_rule_version, prize_rule_provenance FROM {tables}_run WHERE run_id = ?",
        (run_id,),
    ).fetchone()
    if run is None:
        return ()
    complete = (
        "t.run_id = ? AND t.status = 'COMPLETE' AND CAST(t.target_draw_number AS INTEGER) <= ?"
    )
    eligible: dict[str, int] = {}
    first_draw: dict[str, str] = {}
    last_draw: dict[str, str] = {}
    for strategy_id, draw_number in connection.execute(
        f"SELECT t.strategy_id, t.target_draw_number FROM {tables}_target AS t WHERE {complete} "
        "ORDER BY t.strategy_id, t.target_draw_date, CAST(t.target_draw_number AS INTEGER)",
        (run_id, bound),
    ):
        key = str(strategy_id)
        eligible[key] = eligible.get(key, 0) + 1
        first_draw.setdefault(key, str(draw_number))
        last_draw[key] = str(draw_number)
    ticket_join = (
        f"FROM {tables}_ticket AS k JOIN {tables}_target AS t ON t.id = k.target_id "
        f"WHERE {complete}"
    )
    total_tickets: dict[str, int] = {}
    winning_tickets: dict[str, int] = {}
    tiers: dict[tuple[str, str], int] = {}
    for strategy_id, is_winner, prize_tier, count in connection.execute(
        f"SELECT t.strategy_id, k.is_winner, k.prize_tier, COUNT(*) {ticket_join} "
        "GROUP BY t.strategy_id, k.is_winner, k.prize_tier",
        (run_id, bound),
    ):
        key = str(strategy_id)
        total_tickets[key] = total_tickets.get(key, 0) + int(count)
        if is_winner:
            if prize_tier not in _TIER_IDS_BY_ORDER:
                raise P638HistoricalResultsUnavailableError("stored P638 prize tier is malformed")
            winning_tickets[key] = winning_tickets.get(key, 0) + int(count)
            tiers[key, str(prize_tier)] = tiers.get((key, str(prize_tier)), 0) + int(count)
    winning_targets = {
        str(strategy_id): int(count)
        for strategy_id, count in connection.execute(
            f"SELECT t.strategy_id, COUNT(DISTINCT t.id) {ticket_join} AND k.is_winner = 1 "
            "GROUP BY t.strategy_id",
            (run_id, bound),
        )
    }

    records: list[P638RankingRecord] = []
    for strategy_id, version, native_count, provenance in connection.execute(
        "SELECT strategy_id, strategy_version, native_ticket_count, provenance "
        f"FROM {tables}_strategy WHERE run_id = ?",
        (run_id,),
    ):
        key = str(strategy_id)
        target_count = eligible.get(key, 0)
        ticket_count = total_tickets.get(key, 0)
        winners = winning_targets.get(key, 0)
        winner_tickets = winning_tickets.get(key, 0)
        tier_counts = tuple((tier, tiers.get((key, tier), 0)) for tier in _TIER_IDS_BY_ORDER)
        records.append(
            P638RankingRecord(
                run_id=run_id,
                rank=0,
                strategy_id=key,
                strategy_version=str(version),
                native_ticket_count=int(native_count),
                eligible_target_count=target_count,
                winning_target_count=winners,
                winning_target_rate=winners / target_count if target_count else 0.0,
                total_complete_ticket_count=ticket_count,
                winning_ticket_count=winner_tickets,
                ticket_winning_rate=winner_tickets / ticket_count if ticket_count else 0.0,
                prize_tier_counts=tier_counts,
                highest_prize_tier_achieved=next(
                    (tier for tier, count in tier_counts if count > 0), None
                ),
                first_eligible_draw=first_draw.get(key),
                last_eligible_draw=last_draw.get(key),
                prize_rule_version=str(run[0]),
                prize_rule_provenance=str(run[1]),
                provenance=str(provenance),
            )
        )
    records.sort(
        key=lambda record: (
            -record.winning_target_rate,
            tuple(-count for _tier, count in record.prize_tier_counts),
            -record.ticket_winning_rate,
            -record.winning_target_count,
            -record.eligible_target_count,
            record.strategy_id,
        )
    )
    return tuple(replace(record, rank=rank) for rank, record in enumerate(records, start=1))


def hidden_draw_count(
    connection: sqlite3.Connection, tables: RankingTables, run_id: str, selection_end: int
) -> int:
    """Number of replayed draws after the selection end."""
    row = connection.execute(
        f"SELECT COUNT(DISTINCT target_draw_number) FROM {tables}_target "
        "WHERE run_id = ? AND CAST(target_draw_number AS INTEGER) > ?",
        (run_id, selection_end),
    ).fetchone()
    return int(row[0])
