"""Selection and causal replay of 539, Power and Big Lotto structural pairs."""

from __future__ import annotations

import json
import random
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import date, timedelta
from fractions import Fraction
from pathlib import Path

import pytest
from tools import msa_paired_selection_replay as cli

from lottolab.application.biglotto_layout_catalog import OFFICIAL_ANY_PRIZE, exact_win_probability
from lottolab.application.historical_replay_adapters import (
    BigLottoReplayAdapter,
    binding_from_p638_spec,
    t539_replay_bindings,
)
from lottolab.application.holdout.promotion import DrawReadMode
from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.application.replay_official_ranking import iid_period_probability
from lottolab.application.t539_best_layout import exact_t539_success_probability
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw, ReplayStrategy, ReplayTicket
from lottolab.infrastructure.persistence.p638_current_ranking_forwarder import CURRENT_STRATEGIES


def inventory(game: LotteryType, path: Path) -> None:
    if game is LotteryType.DAILY_539:
        table = "strategy_coverage"
        bindings = t539_replay_bindings()
    else:
        table = "strategy_ledger"
        bindings = tuple(binding_from_p638_spec(spec) for spec in CURRENT_STRATEGIES)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            f"CREATE TABLE {table}(strategy_id, strategy_version, native_ticket_count, "
            "min_history, lottery_type, selected)"
        )
        for b in reversed(bindings):
            s = b.strategy
            db.execute(
                f"INSERT INTO {table} VALUES(?,?,?,?,?,1)",
                (
                    s.strategy_id,
                    s.strategy_version,
                    s.native_ticket_count,
                    s.min_history,
                    game.value,
                ),
            )
        if game is LotteryType.POWER_LOTTO:
            db.execute("INSERT INTO strategy_ledger VALUES('blocked','v1',99,1,'POWER_LOTTO',0)")


def draws(game: LotteryType) -> tuple[ReplayDraw, ...]:
    rng = random.Random(9217)
    power = game is LotteryType.POWER_LOTTO
    return tuple(
        ReplayDraw(
            game,
            str(110000001 + i),
            date(2021, 1, 1) + timedelta(days=i),
            tuple(sorted(rng.sample(range(1, 39 if power else 40), 6 if power else 5))),
            rng.randint(1, 8) if power else None,
        )
        for i in range(102)
    )


def biglotto_inventory(path: Path) -> None:
    """Fixture replay-backfill inventory holding both arms of the top pairs."""
    parents = cli.biglotto_parent_bindings()[: cli.PARENTS]
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE TABLE replay_backfill_strategy_inventory("
            "run_id, lottery_type, strategy_id, strategy_version, executable)"
        )
        for parent in parents:
            s = parent.strategy
            db.execute(
                "INSERT INTO replay_backfill_strategy_inventory VALUES(?,?,?,?,1)",
                ("fixture", "BIG_LOTTO", s.strategy_id, s.strategy_version),
            )
            db.execute(
                "INSERT INTO replay_backfill_strategy_inventory VALUES(?,?,?,?,1)",
                (
                    "fixture",
                    "BIG_LOTTO",
                    s.strategy_id + "_layout",
                    s.strategy_version + "+layout_v1",
                ),
            )
        # Excluded / non-executable rows must not affect parent selection.
        db.execute(
            "INSERT INTO replay_backfill_strategy_inventory VALUES(?,?,?,?,0)",
            (
                "fixture",
                "BIG_LOTTO",
                "legacy_biglotto__evolution_engine__3df019c31ce4",
                "v0.5",
            ),
        )


def biglotto_draws(count: int = 402) -> tuple[ReplayDraw, ...]:
    """Synthetic Big Lotto draws ending exactly at the selection end."""
    rng = random.Random(9217)
    draws: list[ReplayDraw] = []
    for i in range(count):
        numbers = rng.sample(range(1, 50), 7)
        draws.append(
            ReplayDraw(
                LotteryType.BIG_LOTTO,
                str(115000011 - (count - 1) + i),
                date(2024, 1, 1) + timedelta(days=i),
                tuple(sorted(numbers[:6])),
                numbers[6],
            )
        )
    assert draws[-1].draw_number == "115000011"
    return tuple(draws)


@pytest.mark.parametrize("game", [LotteryType.DAILY_539, LotteryType.POWER_LOTTO])
def test_latest_pairs_and_exact_gains(
    game: LotteryType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db = tmp_path / "inventory.db"
    inventory(game, db)
    before = db.read_bytes()
    bindings = cli.select_parents(game, db)
    assert [b.strategy.native_ticket_count for b in bindings] == [25, 12, 11, 10, 7]
    assert bindings[-1].strategy.strategy_id.endswith("_elite_7bet")
    data = draws(game)

    def snapshot(
        database: Path, lottery: LotteryType, *, mode: DrawReadMode
    ) -> tuple[ReplayDraw, ...]:
        assert database == tmp_path / "copy.db" and lottery is game
        assert mode is DrawReadMode.EXPERIMENT
        return data

    end = int(data[-1].draw_number)

    def bound(lottery: str, mode: DrawReadMode) -> int:
        assert lottery == game.value and mode is DrawReadMode.EXPERIMENT
        return end

    monkeypatch.setattr(cli, "load_draw_snapshot", snapshot)
    monkeypatch.setattr(cli, "draw_upper_bound", bound)
    monkeypatch.setattr(cli, "PERIODS", 2)
    cli.replay(game, db, tmp_path / "copy.db")
    assert db.read_bytes() == before
    *rows, result = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert len(rows) == 20
    assert len(result["summary"]) == 10
    for sid, totals in result["summary"].items():
        cells = [r for r in rows if r["strategy"] == sid]
        assert [r["draw"] for r in cells] == [d.draw_number for d in data[-2:]]
        assert [r["cutoff"] for r in cells] == [d.draw_number for d in data[-3:-1]]
        assert [r["history_count"] for r in cells] == [100, 101]
        assert all(r["status"] == "COMPLETE" for r in cells)
        for cell in cells:
            if game is LotteryType.POWER_LOTTO:
                p = exact_power_success(zip(cell["mains"], cell["zones"], strict=True))
            else:
                assert cell["zones"] is None
                p = exact_t539_success_probability(cell["mains"])
            assert Fraction(cell["exact"]) == p
        expected = sum(Fraction(r["exact"]) for r in cells) / 2
        baseline = iid_period_probability(game.value, len(cells[0]["mains"]))
        assert baseline is not None
        assert Fraction(totals["random"]) == baseline
        assert Fraction(totals["expected"]) == expected
        assert totals["wins"] == sum(r["won"] for r in cells)
        assert Fraction(totals["structural_gain"]) == expected - baseline
        assert Fraction(totals["predictive_gain"]) == Fraction(totals["wins"], 2) - expected
    data = data[:-1]
    with pytest.raises(ValueError, match="incomplete selection"):
        cli.selection(game, tmp_path / "copy.db")


def test_mismatched_ledger_fails_before_replay(tmp_path: Path) -> None:
    database = tmp_path / "replay.db"
    inventory(LotteryType.DAILY_539, database)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute(
            "UPDATE strategy_coverage SET native_ticket_count=99 WHERE native_ticket_count=1"
        )
    with pytest.raises(ValueError, match="inventory"):
        cli.select_parents(LotteryType.DAILY_539, database)


def test_blind_parent_is_generated_once_per_pair() -> None:
    history = draws(LotteryType.DAILY_539)
    binding = t539_replay_bindings(strategy_ids=["t539_biglotto_elite_7bet"])[0]
    seen: list[ReplayDraw] = []

    class Spy(cli.Daily539ReplayAdapter):
        def generate(
            self, strategy: ReplayStrategy, history: tuple[ReplayDraw, ...], target: ReplayDraw
        ) -> tuple[ReplayTicket, ...]:
            seen.append(target)
            assert history[-1].draw_number == "110000101"
            return super().generate(strategy, history, target)

    def predictions(target: ReplayDraw) -> list[tuple[tuple[ReplayTicket, ...], Fraction]]:
        return [
            (r.tickets, p)
            for r, p in cli.replay_target(
                Spy((binding,)), (binding.strategy,), history[:-1], target
            )
        ]

    target = history[-1]
    assert predictions(target) == predictions(replace(target, main_numbers=(1, 2, 3, 4, 5)))
    assert seen == [replace(target, main_numbers=(0,))] * 2
    with pytest.raises(ValueError, match="NOT_ELIGIBLE"):
        list(cli.replay_target(Spy((binding,)), (binding.strategy,), (), target))


def test_reject_missing_second_zone() -> None:
    with pytest.raises(ValueError, match="second zone"):
        cli.paired_predictions(
            LotteryType.POWER_LOTTO, "parent", (ReplayTicket(1, (1, 2, 3, 4, 5, 6)),)
        )


def test_biglotto_paired_predictions_exact_and_bounded() -> None:
    tickets = (
        ReplayTicket(1, (1, 2, 3, 4, 5, 6)),
        ReplayTicket(2, (1, 2, 3, 4, 5, 6)),
    )
    original, structural = cli.paired_predictions(LotteryType.BIG_LOTTO, "parent", tickets)
    assert original.tickets == tickets
    assert original.probability == exact_win_probability(
        tuple(t.main_numbers for t in tickets), OFFICIAL_ANY_PRIZE
    )
    assert structural.probability == exact_win_probability(
        tuple(t.main_numbers for t in structural.tickets), OFFICIAL_ANY_PRIZE
    )
    assert structural.probability > original.probability
    assert all(t.special_number is None for t in structural.tickets)
    with pytest.raises(ValueError, match=r"1\.\.10"):
        cli.paired_predictions(
            LotteryType.BIG_LOTTO,
            "parent",
            tuple(ReplayTicket(i, (1, 2, 3, 4, 5, 6)) for i in range(1, 12)),
        )


def test_biglotto_selection_pairs_end_at_115000011(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db = tmp_path / "inventory.db"
    biglotto_inventory(db)
    before = db.read_bytes()
    bindings = cli.select_parents(LotteryType.BIG_LOTTO, db)
    assert [b.strategy.native_ticket_count for b in bindings] == [10, 10, 8, 8, 8]
    assert all("evolution_engine" not in b.strategy.strategy_id for b in bindings), (
        "ADR-0006 excluded parent must never be selected"
    )
    assert db.read_bytes() == before

    data = biglotto_draws()

    def snapshot(
        database: Path, lottery: LotteryType, *, mode: DrawReadMode
    ) -> tuple[ReplayDraw, ...]:
        assert database == tmp_path / "copy.db" and lottery is LotteryType.BIG_LOTTO
        assert mode is DrawReadMode.EXPERIMENT
        return data

    # draw_upper_bound is deliberately not monkeypatched: the real configured
    # Big Lotto selection end (115000011) must accept this fixture window.
    monkeypatch.setattr(cli, "load_draw_snapshot", snapshot)
    monkeypatch.setattr(cli, "PERIODS", 2)
    cli.replay(LotteryType.BIG_LOTTO, db, tmp_path / "copy.db")
    assert db.read_bytes() == before, "paired replay must not write any database"
    *rows, result = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert len(rows) == 20
    assert len(result["summary"]) == 10
    for parent in bindings:
        sid = parent.strategy.strategy_id
        for arm in (sid, sid + "_layout"):
            cells = [r for r in rows if r["strategy"] == arm]
            assert [r["draw"] for r in cells] == ["115000010", "115000011"]
            assert [r["cutoff"] for r in cells] == [d.draw_number for d in data[-3:-1]]
            assert [r["history_count"] for r in cells] == [400, 401]
            assert all(r["status"] == "COMPLETE" and r["zones"] is None for r in cells)
            expected_version = parent.strategy.strategy_version + (
                "+layout_v1" if arm.endswith("_layout") else ""
            )
            assert {r["version"] for r in cells} == {expected_version}
            for cell in cells:
                assert len(cell["mains"]) == parent.strategy.native_ticket_count
                assert Fraction(cell["exact"]) == exact_win_probability(
                    tuple(tuple(m) for m in cell["mains"]), OFFICIAL_ANY_PRIZE
                )
            totals = result["summary"][arm]
            expected = sum(Fraction(r["exact"]) for r in cells) / 2
            baseline = iid_period_probability("BIG_LOTTO", parent.strategy.native_ticket_count)
            assert baseline is not None
            assert Fraction(totals["random"]) == baseline
            assert Fraction(totals["expected"]) == expected
            assert totals["wins"] == sum(r["won"] for r in cells)
            assert Fraction(totals["structural_gain"]) == expected - baseline
            assert Fraction(totals["predictive_gain"]) == Fraction(totals["wins"], 2) - expected
        for draw in ("115000010", "115000011"):
            pair = {r["strategy"]: r for r in rows if r["draw"] == draw}
            assert Fraction(pair[sid + "_layout"]["exact"]) >= Fraction(pair[sid]["exact"])
            assert pair[sid]["history_fingerprint"] == pair[sid + "_layout"]["history_fingerprint"]

    # Blind parent: changing the target outcome cannot change either arm, and
    # the parent is generated exactly once per pair.
    parent = bindings[0]
    seen: list[ReplayDraw] = []

    class Spy(BigLottoReplayAdapter):
        def generate(
            self, strategy: ReplayStrategy, history: tuple[ReplayDraw, ...], target: ReplayDraw
        ) -> tuple[ReplayTicket, ...]:
            seen.append(target)
            return super().generate(strategy, history, target)

    def predictions(target: ReplayDraw) -> list[tuple[tuple[ReplayTicket, ...], Fraction]]:
        return [
            (r.tickets, p)
            for r, p in cli.replay_target(Spy((parent,)), (parent.strategy,), data[:-1], target)
        ]

    target = data[-1]
    assert predictions(target) == predictions(
        replace(target, main_numbers=(1, 2, 3, 4, 5, 6), special_number=7)
    )
    assert seen == [replace(target, main_numbers=(0,), special_number=None)] * 2

    # A window past the selection end is refused; a short window is incomplete.
    data = (
        *biglotto_draws(),
        replace(
            biglotto_draws()[-1],
            draw_number="115000012",
            draw_date=biglotto_draws()[-1].draw_date + timedelta(days=1),
        ),
    )
    with pytest.raises(ValueError, match="exceeds the selection end"):
        cli.selection(LotteryType.BIG_LOTTO, tmp_path / "copy.db")
    data = biglotto_draws()[:-1]
    with pytest.raises(ValueError, match="incomplete selection"):
        cli.selection(LotteryType.BIG_LOTTO, tmp_path / "copy.db")


def test_biglotto_mismatched_inventory_fails_before_replay(tmp_path: Path) -> None:
    database = tmp_path / "replay.db"
    biglotto_inventory(database)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute(
            "DELETE FROM replay_backfill_strategy_inventory "
            "WHERE strategy_id LIKE '%\\_layout' ESCAPE '\\'"
        )
    with pytest.raises(ValueError, match="inventory"):
        cli.select_parents(LotteryType.BIG_LOTTO, database)
