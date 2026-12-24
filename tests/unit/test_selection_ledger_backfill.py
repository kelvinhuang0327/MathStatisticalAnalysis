"""Backfilled opening periods, patch draws and source history floors."""

import gzip
import json
from datetime import date, timedelta
from importlib.resources import files
from typing import Any, cast

import pytest

from lottolab.application import selection_ledger_replay as replay
from lottolab.application.use_cases.historical_replay_controller import ReplayTypedClosure
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw
from lottolab.interfaces.cli.replay_backfill import execution_source_files
from lottolab.strategies.adapters.base import InsufficientHistory

# Draws the frozen source dataset lacks but the official database holds.
_PATCH_DRAWS = frozenset({"96000058", "96000090", "97000069", "98000072", "100000003", "100000034"})
_SELECTION_END = 115000011
_EXCLUDED = {"tools/historical_audit_rigorous.py", "tools/predict_consensus_ensemble.py"}
# Ledger strategies outside the 32-strategy roster this backfill covers.
_OUTSIDE_ROSTER = {
    "tools/backtest_diversified_3bet.py",
    "tools/biglotto_diversified_ensemble.py",
    "tools/test_5bet_optimization.py",
}
# Real main numbers of BIG_LOTTO 96000001..96000058, in draw order.
_MAIN_NUMBERS = (
    "13 21 23 27 31 49,12 19 23 42 44 48,26 28 35 39 44 45,10 16 26 28 31 33,"
    "13 28 33 38 43 48,6 26 27 44 45 46,6 7 15 31 36 44,8 13 18 26 34 36,"
    "6 18 26 39 42 45,7 8 10 12 47 48,12 16 26 32 41 48,7 28 30 41 45 48,"
    "2 8 25 39 43 46,18 19 27 34 44 48,1 13 19 33 38 45,5 13 25 30 39 48,"
    "6 22 36 39 48 49,12 15 24 32 39 49,2 15 16 31 33 46,12 14 20 21 23 31,"
    "4 13 22 24 26 41,28 35 36 38 43 49,14 15 25 37 47 49,5 6 17 19 20 32,"
    "4 11 21 39 42 43,14 31 33 40 45 46,4 10 39 43 45 49,10 18 22 34 35 37,"
    "2 4 6 20 42 47,5 15 23 28 31 33,8 31 40 44 45 48,9 15 16 19 44 49,"
    "8 20 22 25 38 40,9 10 29 32 38 42,21 24 28 34 45 49,6 22 34 38 40 44,"
    "1 16 27 28 41 46,10 13 21 26 29 47,13 31 35 40 47 48,11 12 27 41 43 46,"
    "1 18 30 32 41 48,2 11 13 25 34 36,10 15 18 43 45 48,7 8 11 25 34 43,"
    "1 16 23 25 36 47,1 2 11 26 28 46,3 5 20 38 39 44,11 17 28 34 36 46,"
    "20 28 33 41 43 45,13 32 35 39 41 42,18 24 37 38 43 47,9 23 26 28 29 44,"
    "1 5 9 21 24 49,9 12 23 36 44 48,2 29 34 40 44 45,5 10 13 18 34 35,"
    "15 29 37 39 48 49,2 5 10 19 23 25,"
)


def _draws() -> tuple[ReplayDraw, ...]:
    rows = [row for row in _MAIN_NUMBERS.split(",") if row]
    return tuple(
        ReplayDraw(
            LotteryType.BIG_LOTTO,
            str(96000001 + index),
            date(2007, 1, 1) + timedelta(days=index),
            tuple(int(number) for number in row.split()),
        )
        for index, row in enumerate(rows)
    )


def _adapter(source_path: str) -> replay.SelectionLedgerReplay:
    (spec,) = [spec for spec in replay.ledger_specs() if spec.source_path == source_path]
    return replay.SelectionLedgerReplay(spec)


def _replay(source_path: str, draw_number: int) -> list[tuple[int, ...]]:
    draws = _draws()
    index = draw_number - 96000001
    tickets = _adapter(source_path).get_replay_tickets(draws[:index], draws[index])
    return [ticket.main_numbers for ticket in tickets]


def _resource(name: str) -> dict[str, Any]:
    raw = files("lottolab.strategies.data").joinpath(name).read_bytes()
    return cast("dict[str, Any]", json.loads(gzip.decompress(raw)))


def _backfill() -> dict[str, dict[str, Any]]:
    return cast("dict[str, dict[str, Any]]", _resource(replay.BACKFILL_RESOURCE)["strategies"])


def test_one_period_below_the_source_floor_is_insufficient_history() -> None:
    # optimize_biglotto_cluster returns nothing with fewer than 50 prior draws.
    with pytest.raises(InsufficientHistory, match="SOURCE_REQUIRES_50_GOT_49"):
        _replay("tools/optimize_biglotto_cluster.py", 96000050)


def test_the_floor_period_replays_the_backfilled_portfolio() -> None:
    tickets = _replay("tools/optimize_biglotto_cluster.py", 96000051)

    assert len(tickets) == 4
    assert all(len(set(ticket)) == 6 for ticket in tickets)


@pytest.mark.parametrize(
    ("source_path", "count"),
    [("tools/optimize_biglotto_cluster.py", 4), ("tools/quick_predict.py", 5)],
)
def test_a_patch_draw_replays_from_the_sources_own_history(source_path: str, count: int) -> None:
    assert len(_replay(source_path, 96000058)) == count


def test_an_excluded_recipe_strategy_keeps_its_gap() -> None:
    with pytest.raises(ReplayTypedClosure, match="TARGET_OUTSIDE_AVAILABLE"):
        _replay("tools/predict_consensus_ensemble.py", 96000058)
    assert _EXCLUDED.isdisjoint(_backfill())


def test_backfill_fills_only_gaps_at_or_above_each_floor() -> None:
    specs = {spec.source_path: spec for spec in replay.ledger_specs()}
    index = _resource("l8a1_selection_source_grid_native_portfolios_wave46.json.gz")
    source_ids = set(cast("list[str]", index["targets"])) | {"96000001"}
    official = sorted(source_ids | _PATCH_DRAWS, key=int)
    backfill = _backfill()
    assert set(backfill) == set(specs) - _EXCLUDED - _OUTSIDE_ROSTER
    unfilled: dict[str, list[str]] = {}
    for source_path, entry in backfill.items():
        spec = specs[source_path]
        ledger = _resource(spec.resource)
        frozen: dict[str, object] = dict(
            zip(ledger["targets"], ledger["tickets"][source_path], strict=True)
        )
        added = entry["targets"]
        floor = entry["minimum_history"]
        history = 0
        for target in official:
            assert int(target) <= _SELECTION_END
            if target in added:
                assert frozen.get(target) is None and history >= floor, (source_path, target)
                assert len(added[target]["tickets"]) == spec.ticket_count
            elif frozen.get(target) is None and history >= floor:
                unfilled.setdefault(source_path, []).append(target)
            history += target in source_ids
        assert set(added) <= set(official)
    # The source itself returns 11 of its 12 tickets on these three periods.
    assert unfilled == {
        "tools/exhaustive_feature_sweep_v2.py": ["100000084", "100000086", "114000032"]
    }


def test_execution_identity_covers_the_backfill_resource() -> None:
    assert replay.BACKFILL_RESOURCE in {path.name for path in execution_source_files()}
