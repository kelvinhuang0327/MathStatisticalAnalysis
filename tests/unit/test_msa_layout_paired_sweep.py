from __future__ import annotations

import json
import random
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass, replace
from fractions import Fraction
from pathlib import Path
from types import ModuleType

import pytest
from tools import msa_layout_paired_sweep as sweep
from tools import msa_t539_layout_paired_sweep as sweep_539

from lottolab.application import biglotto_structural_variants as product
from lottolab.application.biglotto_layout_catalog import (
    OFFICIAL_ANY_PRIZE,
    LayoutChoice,
    exact_win_probability,
    random_win_probability,
)
from lottolab.application.holdout import promotion
from lottolab.application.layout_paired_backtest import PairedPeriod

_TABLES = """
CREATE TABLE replay_backfill_runs (run_id TEXT PRIMARY KEY, created_at TEXT NOT NULL);
CREATE TABLE replay_backfill_targets (
    run_id TEXT, target_draw_id TEXT, actual_main_numbers_json TEXT,
    actual_special_numbers_json TEXT
);
CREATE TABLE replay_backfill_cells (
    cell_identity TEXT PRIMARY KEY, lottery_type TEXT, strategy_id TEXT,
    strategy_version TEXT, target_draw_id TEXT, target_draw_date TEXT, execution_status TEXT,
    payload_json TEXT
);
CREATE TABLE replay_backfill_run_cells (run_id TEXT, cell_identity TEXT);
CREATE TABLE replay_backfill_tickets (
    cell_identity TEXT, ticket_position INTEGER, main_numbers_json TEXT
);
"""


@pytest.fixture(autouse=True)
def synthetic_boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        promotion,
        "load_boundaries",
        lambda: {
            "BIG_LOTTO": {"selection_end": "100000002"},
            "DAILY_539": {"selection_end": "100000003"},
        },
    )


def _draw(rng: random.Random) -> tuple[list[int], int]:
    numbers = rng.sample(range(1, 50), 7)
    return sorted(numbers[:6]), numbers[6]


def _database(
    path: Path,
    *,
    strategies: dict[str, int],
    periods: int,
    runs: dict[str, int] | None = None,
    seed: int = 7,
) -> Path:
    rng = random.Random(seed)
    connection = sqlite3.connect(path)
    connection.executescript(_TABLES)
    runs = runs or {"run-a": periods}
    for index, run in enumerate(runs):
        connection.execute(
            "INSERT INTO replay_backfill_runs VALUES (?, ?)", (run, f"2026-01-0{index + 1}")
        )
    draws = [_draw(rng) for _ in range(periods)]
    for run, run_periods in runs.items():
        for number in range(run_periods):
            main, special = draws[number]
            connection.execute(
                "INSERT INTO replay_backfill_targets VALUES (?, ?, ?, ?)",
                (run, str(99_000_001 + number), json.dumps(main), json.dumps([special])),
            )
    for strategy, ticket_count in strategies.items():
        for run, run_periods in runs.items():
            for number in range(run_periods):
                cell = f"{run}-{strategy}-{number}"
                connection.execute(
                    "INSERT INTO replay_backfill_cells VALUES (?, 'BIG_LOTTO', ?, 'v1', ?, ?, "
                    "'COMPLETE', json_object('source_history_provenance_status','VERIFIED'))",
                    (cell, strategy, str(99_000_001 + number), f"2025-{number:05d}"),
                )
                connection.execute(
                    "INSERT INTO replay_backfill_run_cells VALUES (?, ?)", (run, cell)
                )
                for position in range(ticket_count):
                    connection.execute(
                        "INSERT INTO replay_backfill_tickets VALUES (?, ?, ?)",
                        (cell, position, json.dumps(sorted(rng.sample(range(1, 50), 6)))),
                    )
    connection.commit()
    connection.close()
    return path


def test_exact_any_prize_matches_the_catalog() -> None:
    tickets = ((1, 2, 3, 4, 5, 6), (1, 2, 7, 8, 9, 10), (11, 12, 13, 14, 15, 16))
    assert sweep.exact_any_prize(tickets) == exact_win_probability(tickets, OFFICIAL_ANY_PRIZE)


def test_row_checks_on_synthetic_history(tmp_path: Path) -> None:
    database = _database(tmp_path / "db.sqlite", strategies={"s3": 3}, periods=40)
    with sweep.open_read_only(database) as connection:
        rows, skipped = sweep.sweep(connection)
    assert skipped == []
    (row,) = rows
    assert (row.strategy_id, row.ticket_count, row.periods, row.skipped_short) == ("s3", 3, 40, 0)
    assert row.structural_ok
    assert row.random_probability == random_win_probability(OFFICIAL_ANY_PRIZE, 3)
    assert row.original_won - row.only_original_won == row.structural_won - row.only_structural_won


def test_out_of_range_ticket_counts_are_skipped(tmp_path: Path) -> None:
    database = _database(tmp_path / "db.sqlite", strategies={"big": 11, "one": 1}, periods=5)
    with sweep.open_read_only(database) as connection:
        rows, skipped = sweep.sweep(connection)
    assert [row.strategy_id for row in rows] == ["one"]
    assert [(run.strategy_id, reason) for run, reason in skipped] == [
        ("big", "11 注,超出 1 到 10 注")
    ]


def test_k10_pairs_count_winning_draws_and_keep_emission_order(tmp_path: Path) -> None:
    database = _database(tmp_path / "k10.sqlite", strategies={"s": 10}, periods=5)
    # Ten paid copies. Scoring sorts a copy, but remapping breaks frequency
    # ties by first appearance, giving (3, 6, 7, 10, 12, 13) as its first ticket.
    with closing(sqlite3.connect(database)) as db:
        db.execute("UPDATE replay_backfill_tickets SET main_numbers_json = '[6,5,4,3,2,1]'")
        db.execute(
            "UPDATE replay_backfill_tickets SET cell_identity = 'other' "
            "WHERE cell_identity = 'run-a-s-1' AND ticket_position = 9"
        )
        db.executemany(
            "UPDATE replay_backfill_targets SET actual_main_numbers_json = ?, "
            "actual_special_numbers_json = ? WHERE target_draw_id = ?",
            [
                ("[1,2,3,15,23,31]", "[49]", "99000001"),  # original only, ten general prizes
                ("[1,2,3,4,5,6]", "[7]", "99000002"),  # nine tickets, omit both sides
                ("[3,7,15,22,30,39]", "[6]", "99000003"),  # remapped only, two + special
                ("[7,10,13,15,22,30]", "[39]", "99000004"),  # remapped only, general
                ("[4,5,6,38,39,49]", "[40]", "99000005"),  # both, two winning layout tickets
            ],
        )
        (run,) = sweep.strategy_runs(db)
        periods, count, skipped = sweep.load_periods(db, run)
        assert (count, skipped) == (10, 1)
        assert [p.target_draw_id for p in periods] == [
            "99000001",
            "99000003",
            "99000004",
            "99000005",
        ]
        row = sweep.sweep_row(run, periods, skipped)
    assert (row.periods, row.original_won, row.structural_won) == (4, 2, 3)
    assert (row.only_original_won, row.only_structural_won) == (1, 2)
    assert row.structural_expected == Fraction(536005, 1827672)


def test_run_with_most_cells_is_used(tmp_path: Path) -> None:
    database = _database(
        tmp_path / "db.sqlite",
        strategies={"s2": 2},
        periods=12,
        runs={"short": 4, "long": 12},
    )
    with sweep.open_read_only(database) as connection:
        (run,) = sweep.strategy_runs(connection)
    assert (run.run_id, run.cells) == ("long", 12)


@dataclass
class PairedCase:
    db: sqlite3.Connection
    tool: ModuleType
    lottery: str
    end: int

    def add(self, run: str, draw: str | bytes | None, *, corrupt: bool = False) -> None:
        cell = f"{run}-{draw!r}"
        self.db.execute(
            "INSERT INTO replay_backfill_cells VALUES (?, ?, 's', 'v1', ?, '', 'COMPLETE', "
            "json_object('source_history_provenance_status','VERIFIED'))",
            (cell, self.lottery, draw),
        )
        self.db.execute("INSERT INTO replay_backfill_run_cells VALUES (?, ?)", (run, cell))
        size = 6 if self.lottery == "BIG_LOTTO" else 5
        numbers = sorted(random.Random(7).sample(range(13, 39), size + 1))
        for position, ticket in enumerate((numbers[:-1], numbers[1:])):
            self.db.execute(
                "INSERT INTO replay_backfill_tickets VALUES (?, ?, ?)",
                (cell, position, "broken" if corrupt else json.dumps(ticket)),
            )
        # One win for both, one only for the remapped tickets, then a loss for both.
        main = numbers[:-1] if draw == "99000100" else list(range(1, size + 1))
        if draw == str(self.end):
            main = list(range(7, 7 + size))
        main_json = "broken" if corrupt else json.dumps(main)
        special = "[39]" if size == 6 else "[]"
        self.db.execute(
            "INSERT INTO replay_backfill_targets VALUES (?, ?, ?, ?)",
            (run, draw, main_json, "broken" if corrupt else special),
        )

    def add_future(self) -> None:
        # First holdout draw and first gap draw after the 100-draw holdout.
        for run in ("A", "B"):
            for offset in (1, 101):
                self.add(run, str(self.end + offset), corrupt=True)
        for offset in (2, 3):
            self.add("B", str(self.end + offset), corrupt=True)


@pytest.fixture(params=["BIG_LOTTO", "DAILY_539"])
def paired(request: pytest.FixtureRequest) -> Iterator[PairedCase]:
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(_TABLES)
        db.executemany(
            "INSERT INTO replay_backfill_runs VALUES (?, ?)",
            [("A", "2026-01-01"), ("B", "2026-01-02")],
        )
        if request.param == "BIG_LOTTO":
            yield PairedCase(db, sweep, request.param, 100_000_002)
        else:
            yield PairedCase(db, sweep_539, request.param, 100_000_003)


def test_selection_precedes_run_count_and_paired_scoring(paired: PairedCase) -> None:
    tool, db = paired.tool, paired.db
    draws = ["99000100", "100000001", str(paired.end)]
    for draw in reversed(draws):
        paired.add("A", draw)
    for draw in draws[:2]:
        paired.add("B", draw)
    (run,) = tool.strategy_runs(db)
    assert run == tool.StrategyRun("s", "v1", "A", 3)
    periods, count, skipped = tool.load_periods(db, run)
    assert [period.target_draw_id for period in periods] == draws
    assert (count, skipped) == (2, 0)
    (row,), omitted = tool.sweep(db)
    assert omitted == []
    assert row.periods == len(periods) == 3
    assert (row.original_rate, row.structural_rate) == (1 / 3, 2 / 3)
    baseline = json.loads(json.dumps(tool.row_json(row)))

    paired.add_future()
    # The old unbounded count prefers B (6) over A (5).
    assert db.execute(
        "SELECT run_id, COUNT(*) FROM replay_backfill_run_cells GROUP BY run_id ORDER BY 2 DESC"
    ).fetchall() == [("B", 6), ("A", 5)]
    assert tool.strategy_runs(db) == [run]
    assert tool.load_periods(db, run) == (periods, count, skipped)
    (after,), omitted = tool.sweep(db)
    assert omitted == []
    assert json.loads(json.dumps(tool.row_json(after))) == baseline
    if paired.lottery == "BIG_LOTTO":
        product_periods, product_count, product_skipped = sweep.load_periods(
            db, run, mode="product"
        )
        assert (product_periods, product_count, product_skipped) == (periods, count, skipped)
        (product_row,), _ = sweep.sweep(db, mode="product")
        assert product_row.periods == 3


def test_selection_ties_prefer_newest_then_larger_run_id(paired: PairedCase) -> None:
    for run in ("A", "B"):
        paired.add(run, str(paired.end))
    paired.add("A", str(paired.end + 1), corrupt=True)
    for created, expected in (("2026-01-03", "A"), ("2026-01-02", "B")):
        paired.db.execute(
            "UPDATE replay_backfill_runs SET created_at = ? WHERE run_id = 'A'", (created,)
        )
        (selected,) = paired.tool.strategy_runs(paired.db)
        assert (selected.run_id, selected.cells) == (expected, 1)


def test_invalid_draws_never_reach_python(paired: PairedCase) -> None:
    def decode(raw: bytes) -> str:
        assert raw != b"broken", "SQL returned excluded draw or ticket JSON"
        return raw.decode()

    paired.add("A", str(paired.end))
    paired.add_future()
    for invalid in (
        None,
        "",
        "00000000",
        "1234567",
        "0099000001",
        "abcdefgh",
        "99x00001",
        "9900001x",
        " 9900001",
        "+9900001",
        "99000.01",
        "990000e1",
        "\uff19" * 8,  # Fullwidth digits
        "99000001\x00x",
        b"99000001",
    ):
        paired.add("A", invalid, corrupt=True)
    paired.db.text_factory = decode
    run = paired.tool.StrategyRun("s", "v1", "A", 1)
    periods, _, _ = paired.tool.load_periods(paired.db, run)
    assert [period.target_draw_id for period in periods] == [str(paired.end)]
    assert paired.tool.strategy_runs(paired.db) == [run]


@pytest.mark.parametrize("only_future", [True, False], ids=["only-future", "no-tickets"])
def test_insufficient_data(
    paired: PairedCase,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    only_future: bool,
) -> None:
    def open_synthetic(_: Path) -> sqlite3.Connection:
        return paired.db

    paired.add_future()
    assert paired.tool.strategy_runs(paired.db) == []
    monkeypatch.setattr(paired.tool, "open_read_only", open_synthetic)
    args = ["--database", "synthetic"]
    if only_future:
        args.append("--dominated")
    else:
        paired.add("A", str(paired.end))
        paired.db.execute("UPDATE replay_backfill_tickets SET cell_identity = 'unrelated'")
    assert paired.tool.main(args) == 2
    output = capsys.readouterr()
    assert "資料不足" in output.err
    if not only_future:
        assert json.loads(output.out)["skipped"][0]["reason"] == "沒有含票的完整期"


@pytest.mark.parametrize("unbounded", [True, False], ids=["unbounded", "missing"])
def test_missing_selection_end_stops_both_queries(
    paired: PairedCase, monkeypatch: pytest.MonkeyPatch, unbounded: bool
) -> None:
    def no_bound(lottery: str, mode: promotion.DrawReadMode) -> None:
        assert (lottery, mode) == (paired.lottery, promotion.DrawReadMode.EXPERIMENT)

    if unbounded:
        monkeypatch.setattr(paired.tool, "draw_upper_bound", no_bound)
    else:
        monkeypatch.setattr(promotion, "load_boundaries", lambda: {paired.lottery: None})
    with pytest.raises(ValueError, match="no selection end"):
        paired.tool.strategy_runs(paired.db)
    with pytest.raises(ValueError, match="no selection end"):
        paired.tool.load_periods(paired.db, paired.tool.StrategyRun("s", "v1", "A", 1))


def _row(**changes: object) -> sweep.SweepRow:
    values: dict[str, object] = {
        "strategy_id": "s",
        "strategy_version": "v1",
        "run_id": "r",
        "ticket_count": 2,
        "periods": 400,
        "skipped_short": 0,
        "original_won": 40,
        "structural_won": 44,
        "only_original_won": 2,
        "only_structural_won": 6,
        "original_expected": Fraction(1, 10),
        "structural_expected": Fraction(11, 100),
        "random_probability": Fraction(6, 100),
    }
    values.update(changes)
    return sweep.SweepRow(**values)  # pyright: ignore[reportArgumentType]


def test_checks_flag_lower_structure_and_inconsistent_rates() -> None:
    assert _row().passed
    assert not _row(structural_expected=Fraction(9, 100)).structural_ok
    inconsistent = _row(structural_won=100)
    assert inconsistent.consistency_z > 3
    assert not inconsistent.passed


def test_table_and_json_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    database = _database(tmp_path / "db.sqlite", strategies={"s2": 2}, periods=10)
    code = sweep.main(["--database", str(database), "--table"])
    out = capsys.readouterr().out
    assert code in (0, 1)
    assert out.startswith("大樂透結構版成對驗收(含普獎):策略 1")
    sweep.main(["--database", str(database)])
    payload = json.loads(capsys.readouterr().out)
    assert payload["definition"] == OFFICIAL_ANY_PRIZE
    assert payload["rows"][0]["strategy_id"] == "s2"


def test_short_periods_are_counted(tmp_path: Path) -> None:
    run = sweep.StrategyRun("s", "v1", "r", 3)
    periods = [
        PairedPeriod("1", ((1, 2, 3, 4, 5, 6),), (1, 2, 3, 7, 8, 9), 10),
    ]
    row = sweep.sweep_row(run, periods, skipped=2)
    assert (row.periods, row.skipped_short, row.original_won) == (1, 2, 1)


def test_dominated_needs_never_lower_and_once_higher() -> None:
    assert _row(periods_structural_higher=3).dominated
    assert not _row(periods_structural_higher=3, periods_structural_lower=1).dominated
    assert not _row().dominated


def test_period_by_period_comparison(tmp_path: Path) -> None:
    run = sweep.StrategyRun("s", "v1", "r", 2)
    overlapping = ((1, 2, 3, 4, 5, 6), (1, 2, 3, 4, 5, 7))
    periods = [PairedPeriod("1", overlapping, (10, 11, 12, 13, 14, 15), 16)]
    row = sweep.sweep_row(run, periods, skipped=0)
    assert row.structural_expected > row.original_expected
    assert (row.periods_structural_lower, row.periods_structural_higher) == (0, 1)
    assert row.dominated
    single = sweep.sweep_row(run, [PairedPeriod("1", overlapping[:1], (1, 2, 3, 7, 8, 9), 10)], 0)
    assert (single.periods_structural_lower, single.periods_structural_higher) == (0, 0)
    assert not single.dominated


def test_dominated_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    database = _database(tmp_path / "db.sqlite", strategies={"s3": 3, "one": 1}, periods=20)
    assert sweep.main(["--database", str(database), "--dominated"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["strategies"] == 2
    names = [row["strategy_id"] for row in payload["dominated"]]
    assert "one" not in names
    assert all(row["periods_structural_lower"] == 0 for row in payload["dominated"])
    assert sweep.main(["--database", str(database), "--dominated", "--table"]) == 0
    assert capsys.readouterr().out.startswith("被自己結構版完全勝過的大樂透原版策略(含普獎):")


def test_missing_database_is_an_input_error(tmp_path: Path) -> None:
    assert sweep.main(["--database", str(tmp_path / "missing.db")]) == 2


def test_unknown_source_cannot_pass_as_verified_backtest(tmp_path: Path) -> None:
    database = _database(tmp_path / "s.sqlite", strategies={"s": 2}, periods=20)
    with closing(sqlite3.connect(database)) as db:
        (verified,), _ = sweep.sweep(db)
        assert verified.passed
        db.execute(
            "UPDATE replay_backfill_cells SET payload_json="
            "json_object('source_history_provenance_status','UNKNOWN') "
            "WHERE target_draw_id='99000001'"
        )
        (unknown,), _ = sweep.sweep(db)
        assert not unknown.passed
        assert unknown.structural_won == verified.structural_won
        assert sweep.row_json(unknown)["unverified_periods"] == 1
        assert "來源未核實 1 期" in sweep.format_table([unknown], [])


def test_product_period_contract_and_duplicate_cost(monkeypatch: pytest.MonkeyPatch) -> None:
    run = sweep.StrategyRun("s", "v1", "r", 2)
    # A tied single ticket and a duplicate two-ticket portfolio exercise both branches.
    inputs = [
        ((6, 5, 4, 3, 2, 1),),
        ((1, 2, 3, 4, 5, 6), (1, 2, 3, 4, 5, 6)),
    ]
    outputs: list[product.StructuralVariant] = []
    called: list[product.StructuralVariant] = []

    def product_call(
        strategy_id: str, tickets: tuple[tuple[int, ...], ...], definition: str
    ) -> product.StructuralVariant:
        result = product.structural_variant(strategy_id, tickets, definition)
        called.append(result)
        return result

    monkeypatch.setattr(sweep, "structural_variant", product_call)
    for tickets in inputs:
        period = PairedPeriod("99000001", tickets, (1, 2, 3, 10, 11, 12), 13)
        variant = product.structural_variant(run.strategy_id, tickets, OFFICIAL_ANY_PRIZE)
        row = sweep.sweep_row(run, [period], 0, mode="product")
        outputs.append(variant)
        assert called[-1].tickets == variant.tickets
        assert row.periods == 1 and row.ticket_count == len(tickets)
        assert row.structural_expected == exact_win_probability(variant.tickets, OFFICIAL_ANY_PRIZE)
        assert row.original_expected == exact_win_probability(tickets, OFFICIAL_ANY_PRIZE)
        assert row.structural_won == sweep.portfolio_wins(
            variant.tickets, period.winning_main, period.winning_special, OFFICIAL_ANY_PRIZE
        )
        assert row.mode == "product"
    assert outputs[0].tickets == outputs[0].original_tickets
    assert outputs[0].original_probability == outputs[0].structural_probability
    assert outputs[1].structural_probability > outputs[1].original_probability
    assert len(outputs[1].tickets) == len(inputs[1]) == 2

    # Model a catalog choice below this portfolio to cover the retention branch.
    real_choice = product.best_known_layout

    def lower_choice(count: int, definition: str) -> LayoutChoice | None:
        choice = real_choice(count, definition)
        return replace(choice, probability=Fraction(0)) if choice is not None else None

    monkeypatch.setattr(product, "best_known_layout", lower_choice)
    tickets = ((7, 6, 5, 4, 3, 2), (49, 48, 47, 46, 45, 44))
    variant = product.structural_variant("s", tickets, OFFICIAL_ANY_PRIZE)
    assert variant.original_probability > 0
    assert variant.tickets == variant.original_tickets
    period = PairedPeriod("99000002", tickets, (2, 3, 4, 8, 9, 10), 11)
    row = sweep.sweep_row(run, [period], 0, mode="product")
    assert row.structural_expected == row.original_expected
    assert row.structural_won == row.original_won


def test_product_rejects_invalid_ticket_and_variable_cost() -> None:
    run = sweep.StrategyRun("s", "v1", "r", 2)
    invalid = PairedPeriod("1", ((1, 1, 2, 3, 4, 5),), (1, 2, 3, 7, 8, 9), 10)
    with pytest.raises(ValueError):
        sweep.sweep_row(run, [invalid], 0, mode="product")
    first = PairedPeriod("1", ((1, 2, 3, 4, 5, 6),), (1, 2, 3, 7, 8, 9), 10)
    second = PairedPeriod("2", first.tickets * 2, first.winning_main, first.winning_special)
    with pytest.raises(ValueError, match="ticket cost"):
        sweep.sweep_row(run, [first, second], 0, mode="product")


def test_product_selection_and_modes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    database = _database(tmp_path / "db.sqlite", strategies={"s": 2}, periods=4)
    with closing(sqlite3.connect(database)) as db:
        db.execute(
            "DELETE FROM replay_backfill_tickets "
            "WHERE cell_identity='run-a-s-0' AND ticket_position=1"
        )
        db.execute(
            "INSERT INTO replay_backfill_tickets SELECT cell_identity, 2, main_numbers_json "
            "FROM replay_backfill_tickets WHERE cell_identity='run-a-s-1' AND ticket_position=0"
        )
        (run,) = sweep.strategy_runs(db)
        periods, count, skipped = sweep.load_periods(db, run, mode="product")
        assert (count, skipped, len(periods)) == (2, 2, 2)
        assert len(periods[0].tickets) == 2
    for args, expected in (([], "legacy-remap"), (["--mode", "product"], "product")):
        sweep.main(["--database", str(database), *args])
        assert json.loads(capsys.readouterr().out)["mode"] == expected
