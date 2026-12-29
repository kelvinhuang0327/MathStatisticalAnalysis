# pyright: reportPrivateUsage=false
"""Inspect staged full-window ranking without opening the official database."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound
from tools import msa_stage_rank_preview as preview
from tools import msa_takeover_rank_gate as gate

Key = tuple[str, str, str]


@dataclass(frozen=True)
class StageRank:
    key: Key
    ranked: bool | None
    total_periods: int
    reasons: tuple[str, ...]
    draw_ids: tuple[str, ...]


def inspect_stage(source: Path) -> tuple[StageRank, ...]:
    """Use the official stage preview as authority; retain shared loss diagnostics."""
    source = source.resolve(strict=True)
    if any(Path(str(source) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("stage has SQLite sidecars")
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as connection:
        keys = {
            (str(lottery), str(strategy), str(version))
            for lottery, strategy, version in connection.execute(
                "SELECT DISTINCT lottery_type,strategy_id,strategy_version "
                "FROM replay_backfill_strategy_inventory"
            )
        }
        totals: dict[Key, int] = {}
        for lottery in {key[0] for key in keys}:
            bound = draw_upper_bound(lottery, DrawReadMode.EXPERIMENT)
            if bound is None:
                raise ValueError(f"unknown selection boundary: {lottery}")
            outside = connection.execute(
                "SELECT 1 FROM replay_backfill_cells WHERE lottery_type=? "
                "AND target_draw_id<>'' AND target_draw_id NOT GLOB '*[^0-9]*' "
                "AND CAST(target_draw_id AS INTEGER)>? LIMIT 1",
                (lottery, bound),
            ).fetchone()
            if outside is not None:
                raise ValueError(f"stage exceeds selection boundary: {lottery}")
            for strategy, version, count in connection.execute(
                "SELECT i.strategy_id,i.strategy_version,COUNT(DISTINCT t.target_draw_id) "
                "FROM replay_backfill_strategy_inventory i "
                "JOIN replay_backfill_targets t ON t.run_id=i.run_id "
                "AND t.lottery_type=i.lottery_type "
                "WHERE i.lottery_type=? AND t.target_draw_id<>'' "
                "AND t.target_draw_id NOT GLOB '*[^0-9]*' "
                "AND CAST(t.target_draw_id AS INTEGER)<=? "
                "GROUP BY i.strategy_id,i.strategy_version",
                (lottery, bound),
            ):
                totals[(lottery, str(strategy), str(version))] = int(count)

    ordered = sorted(keys)
    losses: dict[Key, list[gate.RankLoss]] = {}
    for start in range(0, len(ordered), 200):
        for loss in gate._stage_losses(
            source, set(ordered[start : start + 200]), include_no_evaluation=True
        ):
            key = (loss.lottery_type, loss.strategy_id, loss.strategy_version)
            losses.setdefault(key, []).append(loss)
    result = preview.preview_database(source, full_only=True)
    standings: dict[Key, tuple[bool | None, list[str], list[str]]] = {}
    for lottery in result["lotteries"]:
        for strategy in lottery["strategies"]:
            key = (lottery["lottery_type"], strategy["strategy_id"], strategy["strategy_version"])
            full = strategy["windows"]["FULL"]
            standings[key] = (
                full["has_rank"],
                [str(gap["type"]) for gap in full["gaps"]],
                [str(draw) for gap in full["gaps"] for draw in gap["draw_ids"]],
            )
    output: list[StageRank] = []
    for key in ordered:
        ranked, reasons, draws = standings.get(key, (None, ["官方預覽無法判定"], []))
        if ranked is True:
            reasons, draws = [], []
        else:
            for loss in losses.get(key, []):
                reasons.append(loss.reason)
                draws.extend(loss.draw_ids)
            if not reasons:
                reasons.append("官方排行未列名")
        output.append(
            StageRank(key, ranked, totals.get(key, 0), tuple(sorted(set(reasons))),
                      tuple(sorted(set(draws))))
        )
    return tuple(output)
