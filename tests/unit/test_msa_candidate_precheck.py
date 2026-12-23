from __future__ import annotations

import csv
import json
import sqlite3
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
from tools.msa_candidate_precheck import (
    CandidateGroup,
    CsvSource,
    Period,
    Portfolio,
    PrecheckError,
    ReplaySource,
    Ticket,
    build_report,
    compare_incumbents,
    group_identical_candidates,
    read_csv_portfolio,
    read_replay_portfolio,
    render_json,
    render_markdown,
    required_successes,
    simulate_best_probability,
)

from lottolab.application.replay_official_ranking import (
    exact_daily_539_portfolio_probability,
    exact_portfolio_probability,
    exact_power_lotto_portfolio_probability,
)
from lottolab.application.win_rate_reliability import poisson_binomial_upper_tail

FIVE_DISJOINT_TICKETS = tuple(
    tuple(range(start, start + 6)) for start in (1, 7, 13, 19, 25)
)
CSV_FIELDS = ("draw_id", "tickets", "winning_main", "special")


def _portfolio(
    name: str,
    items: tuple[tuple[str, tuple[Ticket, ...], bool], ...],
) -> Portfolio:
    periods = {
        draw_id: Period(draw_id=draw_id, tickets=tickets, success=success)
        for draw_id, tickets, success in items
    }
    return Portfolio(name=name, source=f"test:{name}", periods=periods)


def _csv_row(
    draw_id: str,
    *,
    tickets: str = "1 2 3 4 5 6",
    winning_main: str = "1 2 3 4 5 6",
    special: str = "7",
) -> dict[str, str]:
    return {
        "draw_id": draw_id,
        "tickets": tickets,
        "winning_main": winning_main,
        "special": special,
    }


def _write_csv(path: Path, rows: list[dict[str, str]]) -> Path:
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow(
                {
                    "draw_id": row["draw_id"],
                    "tickets": row["tickets"],
                    "winning_main": row["winning_main"],
                    "special": row["special"],
                }
            )
    return path


def _source(name: str, path: Path) -> CsvSource:
    return CsvSource(
        name=name,
        path=path,
        draw_id_column="draw_id",
        tickets_column="tickets",
        winning_main_column="winning_main",
        special_column="special",
    )


def test_exact_probability_selects_old_and_current_big_lotto_rules() -> None:
    old = exact_portfolio_probability(FIVE_DISJOINT_TICKETS, rule_o=True)
    current = exact_portfolio_probability(FIVE_DISJOINT_TICKETS, rule_o=False)

    assert old == Fraction(54130, 582659)
    assert current == Fraction(547495, 3579191)
    assert old < current


def test_five_non_overlapping_tickets_need_224_and_237_successes() -> None:
    old_probability = float(
        exact_portfolio_probability(FIVE_DISJOINT_TICKETS, rule_o=True)
    )
    current_probability = float(exact_portfolio_probability(FIVE_DISJOINT_TICKETS))
    probabilities = (old_probability,) * 63 + (current_probability,) * 1279
    p_223 = poisson_binomial_upper_tail(223, probabilities)
    p_224 = poisson_binomial_upper_tail(224, probabilities)
    p_236 = poisson_binomial_upper_tail(236, probabilities)
    p_237 = poisson_binomial_upper_tail(237, probabilities)

    assert p_223 >= 0.05
    assert p_224 < 0.05
    assert p_236 >= 0.005
    assert p_237 < 0.005
    assert required_successes(probabilities, 0.05) == 224
    assert required_successes(probabilities, 0.005) == 237


def test_csv_source_scores_with_historical_rule_and_named_columns(tmp_path: Path) -> None:
    source_path = _write_csv(
        tmp_path / "periods.csv",
        [_csv_row("103000018"), _csv_row("103000019", winning_main="10 11 12 13 14 15")],
    )

    portfolio = read_csv_portfolio(_source("candidate", source_path), upper_bound=115000011)

    assert portfolio.ticket_count == 1
    assert portfolio.periods["103000018"].success is True
    assert portfolio.periods["103000019"].success is False
    assert portfolio.missing_periods == 0


def test_csv_rejects_duplicate_draw_id(tmp_path: Path) -> None:
    source_path = _write_csv(
        tmp_path / "duplicate.csv",
        [_csv_row("103000018"), _csv_row("103000018")],
    )

    with pytest.raises(PrecheckError, match="duplicate draw ID"):
        read_csv_portfolio(_source("candidate", source_path), upper_bound=115000011)


def test_csv_rejects_invalid_ticket_numbers(tmp_path: Path) -> None:
    source_path = _write_csv(
        tmp_path / "invalid.csv",
        [_csv_row("103000018", tickets="1 1 3 4 5 6")],
    )

    with pytest.raises(PrecheckError, match="repeated number"):
        read_csv_portfolio(_source("candidate", source_path), upper_bound=115000011)


def test_csv_rejects_inconsistent_ticket_count(tmp_path: Path) -> None:
    source_path = _write_csv(
        tmp_path / "ticket-count.csv",
        [
            _csv_row("103000018"),
            _csv_row("103000019", tickets="1 2 3 4 5 6 / 7 8 9 10 11 12"),
        ],
    )

    with pytest.raises(PrecheckError, match="ticket count is inconsistent"):
        read_csv_portfolio(_source("candidate", source_path), upper_bound=115000011)


def test_csv_rejects_draw_after_selection_endpoint(tmp_path: Path) -> None:
    source_path = _write_csv(tmp_path / "future.csv", [_csv_row("115000012")])

    with pytest.raises(PrecheckError, match="exceeds the BIG_LOTTO selection endpoint"):
        read_csv_portfolio(_source("candidate", source_path), upper_bound=115000011)


@pytest.mark.parametrize("lottery_type", ("DAILY_539", "POWER_LOTTO"))
def test_non_big_lotteries_accept_eight_digit_historical_draw_ids(
    tmp_path: Path, lottery_type: str
) -> None:
    source_path = tmp_path / f"eight-digit-{lottery_type}.csv"
    special_column: str | None = None
    if lottery_type == "DAILY_539":
        with source_path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(
                stream, fieldnames=("draw_id", "tickets", "winning_main")
            )
            writer.writeheader()
            writer.writerow(
                {
                    "draw_id": "96000001",
                    "tickets": "1 2 3 4 5",
                    "winning_main": "1 2 3 4 5",
                }
            )
    else:
        special_column = "special"
        with source_path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(
                stream,
                fieldnames=("draw_id", "tickets", "winning_main", "special"),
            )
            writer.writeheader()
            writer.writerow(
                {
                    "draw_id": "96000001",
                    "tickets": "1 2 3 4 5 6:8",
                    "winning_main": "1 2 3 4 5 6",
                    "special": "8",
                }
            )
    source = CsvSource(
        lottery_type,
        source_path,
        "draw_id",
        "tickets",
        "winning_main",
        special_column,
    )

    portfolio = read_csv_portfolio(
        source,
        upper_bound=115000102 if lottery_type == "DAILY_539" else 114000065,
        lottery_type=lottery_type,
    )

    assert "96000001" in portfolio.periods


def test_big_lotto_keeps_its_nine_digit_draw_id_contract(tmp_path: Path) -> None:
    source_path = _write_csv(tmp_path / "big-lotto-eight.csv", [_csv_row("96000001")])
    with pytest.raises(PrecheckError, match="invalid draw ID"):
        read_csv_portfolio(_source("big", source_path), upper_bound=115000011)


def test_replay_source_is_read_only_and_reports_missing_periods(tmp_path: Path) -> None:
    database = tmp_path / "stage.sqlite3"
    connection = sqlite3.connect(database)
    connection.execute(
        "CREATE TABLE replay_backfill_cells (lottery_type TEXT, strategy_id TEXT, "
        "strategy_version TEXT, target_draw_id TEXT, execution_status TEXT, payload_json TEXT)"
    )
    complete_payload = {
        "strategy_id": "sample",
        "target_draw_id": "103000018",
        "predicted_tickets": [{"main_numbers": [1, 2, 3, 4, 5, 6]}],
        "winning_numbers": {"main_numbers": [1, 2, 3, 4, 5, 6], "special_number": 7},
        "combination_success": True,
    }
    connection.executemany(
        "INSERT INTO replay_backfill_cells VALUES(?,?,?,?,?,?)",
        [
            (
                "BIG_LOTTO",
                "sample",
                "v1",
                "103000018",
                "COMPLETE",
                json.dumps(complete_payload),
            ),
            ("BIG_LOTTO", "sample", "v1", "103000019", "MISSING", "{}"),
        ],
    )
    connection.commit()
    connection.close()

    portfolio = read_replay_portfolio(
        ReplaySource(name="replay", path=database, strategy_id="sample"),
        upper_bound=115000011,
    )

    assert portfolio.periods["103000018"].success is True
    assert portfolio.missing_periods == 1
    check = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    assert check.execute("SELECT COUNT(*) FROM replay_backfill_cells").fetchone()[0] == 2
    check.close()


def test_comparison_requires_common_draw_ids_and_equal_ticket_count() -> None:
    candidate = _portfolio(
        "candidate", (("103000018", ((1, 2, 3, 4, 5, 6),), True),)
    )
    unrelated = _portfolio(
        "unrelated", (("103000019", ((1, 2, 3, 4, 5, 6),), True),)
    )
    with pytest.raises(PrecheckError, match="no common draw IDs"):
        compare_incumbents(
            (CandidateGroup(("candidate",), candidate, "same"),), (unrelated,)
        )

    different_count = _portfolio(
        "different-count",
        (("103000018", ((1, 2, 3, 4, 5, 6), (7, 8, 9, 10, 11, 12)), True),),
    )
    with pytest.raises(PrecheckError, match="inconsistent ticket counts"):
        compare_incumbents(
            (CandidateGroup(("candidate",), candidate, "same"),), (different_count,)
        )


def test_identical_candidate_schedules_merge_and_share_simulated_draws() -> None:
    ticket = ((1, 2, 3, 4, 5, 6),)
    first = _portfolio(
        "first", (("103000018", ticket, True), ("103000019", ticket, False))
    )
    second = _portfolio(
        "second", (("103000018", ticket, True), ("103000019", ticket, False))
    )
    groups = group_identical_candidates((first, second))
    single_group = group_identical_candidates((first,))
    summaries: list[dict[str, Any]] = [
        {
            "success_rate": 0.5,
        }
    ]

    assert len(groups) == 1
    assert groups[0].names == ("first", "second")
    assert simulate_best_probability(
        groups, summaries, seed=9, iterations=25
    ) == simulate_best_probability(single_group, summaries, seed=9, iterations=25)


def test_report_json_and_markdown_are_byte_stable_for_fixed_seed() -> None:
    ticket = ((1, 2, 3, 4, 5, 6),)
    candidate = _portfolio(
        "candidate", (("103000018", ticket, True), ("103000019", ticket, False))
    )
    first = build_report((candidate,), seed=41, simulations=20)
    second = build_report((candidate,), seed=41, simulations=20)

    assert render_json(first).encode("utf-8") == render_json(second).encode("utf-8")
    assert render_markdown(first).encode("utf-8") == render_markdown(second).encode("utf-8")
    assert first["incumbent_status"] == "未比較現任"
    assert first["conclusion_code"] in ("結構增益較高", "只是運氣範圍內", "資料不足")


def test_daily_539_csv_and_exact_probability_are_supported(tmp_path: Path) -> None:
    source_path = tmp_path / "daily-539.csv"
    with source_path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(
            stream, fieldnames=("draw_id", "tickets", "winning_main")
        )
        writer.writeheader()
        writer.writerow(
            {
                "draw_id": "115000102",
                "tickets": "1 2 3 4 5",
                "winning_main": "1 2 3 4 5",
            }
        )
    source = CsvSource(
        "daily", source_path, "draw_id", "tickets", "winning_main", None
    )

    portfolio = read_csv_portfolio(
        source, upper_bound=115000102, lottery_type="DAILY_539"
    )
    report = build_report(
        (portfolio,), lottery_type="DAILY_539", seed=41, simulations=20
    )

    assert portfolio.periods["115000102"].success is True
    assert portfolio.ticket_count == 1
    assert report["lottery_type"] == "DAILY_539"
    assert report["candidates"][0]["exact_expectation"] == float(
        exact_daily_539_portfolio_probability(((1, 2, 3, 4, 5),))
    )
    assert render_markdown(report).startswith("# 今彩 539 候選策略快篩\n")


def test_daily_539_csv_rejects_six_numbers(tmp_path: Path) -> None:
    source_path = tmp_path / "daily-539-six.csv"
    with source_path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(
            stream, fieldnames=("draw_id", "tickets", "winning_main")
        )
        writer.writeheader()
        writer.writerow(
            {
                "draw_id": "115000101",
                "tickets": "1 2 3 4 5 6",
                "winning_main": "1 2 3 4 5",
            }
        )
    source = CsvSource(
        "daily", source_path, "draw_id", "tickets", "winning_main", None
    )

    with pytest.raises(PrecheckError, match="must contain exactly 5 numbers"):
        read_csv_portfolio(source, upper_bound=115000102, lottery_type="DAILY_539")


@pytest.mark.parametrize("invalid_zone", (0, 9))
@pytest.mark.parametrize("invalid_field", ("ticket", "draw"))
def test_power_lotto_csv_rejects_invalid_second_zone(
    tmp_path: Path, invalid_zone: int, invalid_field: str
) -> None:
    source_path = tmp_path / f"power-invalid-{invalid_field}-{invalid_zone}.csv"
    ticket_zone = invalid_zone if invalid_field == "ticket" else 3
    draw_zone = invalid_zone if invalid_field == "draw" else 3
    with source_path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(
            stream,
            fieldnames=("draw_id", "tickets", "winning_main", "special"),
        )
        writer.writeheader()
        writer.writerow(
            {
                "draw_id": "114000065",
                "tickets": f"1 2 3 4 5 6:{ticket_zone}",
                "winning_main": "1 2 3 4 5 6",
                "special": draw_zone,
            }
        )
    source = _source("power", source_path)

    with pytest.raises(PrecheckError, match=r"outside 1..8"):
        read_csv_portfolio(source, upper_bound=114000065, lottery_type="POWER_LOTTO")


def test_power_lotto_csv_scores_second_zone_and_exact_probability(tmp_path: Path) -> None:
    source_path = tmp_path / "power.csv"
    with source_path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(
            stream,
            fieldnames=("draw_id", "tickets", "winning_main", "special"),
        )
        writer.writeheader()
        writer.writerow(
            {
                "draw_id": "114000065",
                "tickets": "1 2 3 4 5 6:8",
                "winning_main": "1 2 3 4 5 6",
                "special": "8",
            }
        )
    source = _source("power", source_path)
    source = CsvSource(
        source.name,
        source.path,
        source.draw_id_column,
        source.tickets_column,
        source.winning_main_column,
        source.special_column,
    )

    portfolio = read_csv_portfolio(
        source, upper_bound=114000065, lottery_type="POWER_LOTTO"
    )
    report = build_report(
        (portfolio,), lottery_type="POWER_LOTTO", seed=41, simulations=20
    )

    assert portfolio.periods["114000065"].success is True
    assert portfolio.periods["114000065"].tickets == (((1, 2, 3, 4, 5, 6), 8),)
    assert report["candidates"][0]["exact_expectation"] == float(
        exact_power_lotto_portfolio_probability((((1, 2, 3, 4, 5, 6), 8),))
    )
    assert render_markdown(report).startswith("# 威力彩候選策略快篩\n")


@pytest.mark.parametrize(
    ("lottery_type", "draw_id", "tickets", "winning_main", "special", "upper_bound"),
    (
        (
            "DAILY_539",
            "115000103",
            "1 2 3 4 5",
            "1 2 3 4 5",
            None,
            115000102,
        ),
        (
            "POWER_LOTTO",
            "114000066",
            "1 2 3 4 5 6:8",
            "1 2 3 4 5 6",
            "8",
            114000065,
        ),
    ),
)
def test_csv_rejects_draw_after_each_lottery_selection_endpoint(
    tmp_path: Path,
    lottery_type: str,
    draw_id: str,
    tickets: str,
    winning_main: str,
    special: str | None,
    upper_bound: int,
) -> None:
    source_path = tmp_path / f"future-{lottery_type}.csv"
    fieldnames = ["draw_id", "tickets", "winning_main"]
    row = {"draw_id": draw_id, "tickets": tickets, "winning_main": winning_main}
    special_column: str | None = None
    if special is not None:
        fieldnames.append("special")
        row["special"] = special
        special_column = "special"
    with source_path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerow(row)
    source = CsvSource(
        lottery_type,
        source_path,
        "draw_id",
        "tickets",
        "winning_main",
        special_column,
    )

    with pytest.raises(
        PrecheckError,
        match=f"exceeds the {lottery_type} selection endpoint {upper_bound}",
    ):
        read_csv_portfolio(source, upper_bound=upper_bound, lottery_type=lottery_type)


def test_replay_rejects_mixed_lottery_type(tmp_path: Path) -> None:
    database = tmp_path / "mixed.sqlite3"
    connection = sqlite3.connect(database)
    connection.execute(
        "CREATE TABLE replay_backfill_cells (lottery_type TEXT, strategy_id TEXT, "
        "strategy_version TEXT, target_draw_id TEXT, execution_status TEXT, payload_json TEXT)"
    )
    connection.execute(
        "INSERT INTO replay_backfill_cells VALUES(?,?,?,?,?,?)",
        (
            "POWER_LOTTO",
            "power-sample",
            "v1",
            "114000001",
            "COMPLETE",
            "{}",
        ),
    )
    connection.commit()
    connection.close()

    with pytest.raises(
        PrecheckError,
        match="replay lottery type POWER_LOTTO does not match DAILY_539",
    ):
        read_replay_portfolio(
            ReplaySource("candidate", database, "power-sample"),
            upper_bound=115000102,
            lottery_type="DAILY_539",
        )


def test_other_lottery_exact_helpers_accept_their_ticket_shapes() -> None:
    daily = exact_daily_539_portfolio_probability(((1, 2, 3, 4, 5),))
    power = exact_power_lotto_portfolio_probability((((1, 2, 3, 4, 5, 6), 8),))

    assert 0 < float(daily) < 1
    assert 0 < float(power) < 1


def test_build_report_rejects_unknown_lottery_type() -> None:
    candidate = _portfolio(
        "candidate", (("103000018", ((1, 2, 3, 4, 5, 6),), True),)
    )
    with pytest.raises(PrecheckError, match="choose one of BIG_LOTTO, DAILY_539, POWER_LOTTO"):
        build_report((candidate,), lottery_type="UNKNOWN")
