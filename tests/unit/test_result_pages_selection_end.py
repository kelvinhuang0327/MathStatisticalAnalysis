"""Result pages count only draws at or below the lottery's selection end.

Draw numbers are placed around the configured end, so each case stays valid
when the boundary moves. All data is synthetic.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lottolab.application.holdout.promotion import load_selection_ends
from lottolab.application.multiwindow_success_windows import ExactRational
from lottolab.application.p638_historical import (
    P638HistoricalResultsUnavailableError,
    P638ReplayQuery,
)
from lottolab.application.t539_historical import (
    T539HistoricalResultsUnavailableError,
    T539ReplayQuery,
)
from lottolab.infrastructure.persistence import (
    p638_all10_ranking_schema,
    p638_all23_ranking_schema,
    p638_current_ranking_schema,
)
from lottolab.infrastructure.persistence.p638_all10_ranking_repositories import (
    SQLiteP638All10RankingQueryRepository,
)
from lottolab.infrastructure.persistence.p638_all23_ranking_repositories import (
    SQLiteP638All23RankingQueryRepository,
)
from lottolab.infrastructure.persistence.p638_base_data_repositories import (
    SQLiteP638BaseDataQueryRepository,
)
from lottolab.infrastructure.persistence.p638_current_ranking_repositories import (
    SQLiteP638CurrentRankingQueryRepository,
)
from lottolab.infrastructure.persistence.t539_historical_repositories import (
    SQLiteT539HistoricalQueryRepository,
)
from lottolab.interfaces.api import research_backtest_events, research_backtests
from lottolab.interfaces.api.multiwindow_success_windows import ExactRationalView

# Offsets from the selection end. Draws at offsets <= 0 are visible.
CASES = {
    "crossing": (-1, 0, 1),
    "entirely_after": (1, 2),
    "entirely_before": (-2, -1),
}
RANKINGS = {
    "p638_current": (p638_current_ranking_schema, SQLiteP638CurrentRankingQueryRepository),
    "p638_all10": (p638_all10_ranking_schema, SQLiteP638All10RankingQueryRepository),
    "p638_all23": (p638_all23_ranking_schema, SQLiteP638All23RankingQueryRepository),
}


def _draws(lottery: str, case: str) -> tuple[list[str], list[str], int]:
    end = int(load_selection_ends()[lottery])
    numbers = [str(end + offset) for offset in CASES[case]]
    return numbers, [number for number in numbers if int(number) <= end], end


def _insert(db: sqlite3.Connection, table: str, **values: object) -> None:
    names = ", ".join(values)
    marks = ", ".join("?" * len(values))
    db.execute(f"INSERT INTO {table} ({names}) VALUES ({marks})", tuple(values.values()))


def _t539_database(path: Path, numbers: Sequence[str]) -> None:
    keys = "run_id, strategy_id, strategy_version, target_draw_id"
    with sqlite3.connect(path) as db:
        db.executescript(
            f"""
            CREATE TABLE run_metadata (run_id, as_of_date);
            CREATE TABLE source_draws (draw_id, draw_date, draw_order, main_numbers_json);
            CREATE TABLE strategy_coverage (run_id, strategy_id, strategy_version,
                native_ticket_count, min_history, first_eligible_target_draw_id,
                expected_target_draw_count, processed_target_draw_count,
                successful_target_draw_count, failed_target_draw_count, status);
            CREATE TABLE prediction_tickets ({keys}, target_draw_date, cutoff_draw_id,
                cutoff_draw_date, ticket_position, main_numbers_json);
            CREATE TABLE prediction_scores ({keys}, ticket_position,
                actual_main_numbers_json, hit_numbers_json, hits);
            CREATE TABLE failure_ledger ({keys}, target_draw_date, cutoff_draw_id);
            CREATE TABLE target_completion ({keys}, status, native_ticket_count);
            """
        )
        _insert(db, "run_metadata", run_id="run", as_of_date="2099-12-31")
        _insert(
            db,
            "strategy_coverage",
            run_id="run",
            strategy_id="s",
            strategy_version="v1",
            native_ticket_count=1,
            min_history=0,
            first_eligible_target_draw_id=numbers[0],
            expected_target_draw_count=len(numbers),
            processed_target_draw_count=len(numbers),
            successful_target_draw_count=len(numbers),
            failed_target_draw_count=0,
            status="COMPLETE",
        )
        for order, number in enumerate(numbers, start=1):
            date = f"2030-01-{order:02d}"
            key: dict[str, object] = {
                "run_id": "run",
                "strategy_id": "s",
                "strategy_version": "v1",
                "target_draw_id": number,
            }
            drawn = "[1,2,3,4,5]"
            _insert(
                db,
                "source_draws",
                draw_id=number,
                draw_date=date,
                draw_order=order,
                main_numbers_json=drawn,
            )
            _insert(
                db,
                "prediction_tickets",
                **key,
                target_draw_date=date,
                ticket_position=1,
                main_numbers_json=drawn,
            )
            _insert(
                db,
                "prediction_scores",
                **key,
                ticket_position=1,
                actual_main_numbers_json=drawn,
                hit_numbers_json=drawn,
                hits=5,
            )
            _insert(db, "target_completion", **key, status="SUCCESS", native_ticket_count=1)


@pytest.mark.parametrize("case", CASES)
def test_t539_pages_stop_at_the_selection_end(tmp_path: Path, case: str) -> None:
    numbers, visible, _end = _draws("DAILY_539", case)
    path = tmp_path / "t539.sqlite3"
    _t539_database(path, numbers)
    repository = SQLiteT539HistoricalQueryRepository(path)

    metrics = repository.get_metrics("run")
    strategies = repository.list_strategies("run", limit=10, offset=0)
    rankings = repository.list_rankings("run")
    draws = repository.list_draws("run", limit=10, offset=0)
    replay = repository.list_replay(
        "run",
        T539ReplayQuery(
            strategy_id=None, date_from=None, date_to=None, status=None, limit=10, offset=0
        ),
    )
    assert metrics and strategies and rankings and draws and replay

    count = len(visible)
    assert (metrics.ticket_count, metrics.winning_target_count) == (count, count)
    assert strategies.items[0].winning_ticket_count == count
    assert rankings.items[0].eligible_target_count == count
    # T539 ranking rows carry the draw date, which the fixture numbers in draw order.
    assert rankings.items[0].last_eligible_draw == (f"2030-01-{count:02d}" if count else None)
    assert [item.draw_id for item in draws.items] == visible
    assert [item.target_draw_id for item in replay.items] == visible
    assert replay.total_count == draws.total_count == count
    hidden = len(numbers) - count
    for page in (metrics, strategies, rankings, draws, replay):
        assert page.hidden_draw_count == hidden
    for number in numbers:
        shown = number in visible
        assert (repository.get_draw("run", number) is not None) is shown
        assert (repository.get_target("run", f"s:v1:{number}") is not None) is shown


def _ranking_database(path: Path, tables: str, numbers: Sequence[str]) -> None:
    """One strategy that wins every draw; the stored ranking covers all of them."""
    schema = cast(Any, RANKINGS[tables][0])
    schema.initialize_schema(path)
    with sqlite3.connect(path) as db:
        run: dict[str, object] = {
            "run_id": "run",
            "contract_version": schema.CONTRACT_VERSION,
            "lottery_type": "POWER_LOTTO",
            "source_replay_db_sha256": "a" * 64,
            "source_draw_db_sha256": "b" * 64,
            "draw_count": len(numbers),
            "first_draw_number": numbers[0],
            "last_draw_number": numbers[-1],
            "strategy_count": {"p638_current": 1, "p638_all10": 10, "p638_all23": 23}[tables],
            "excluded_strategy_count": 0,
            "eligible_target_failure_count": 0,
            "prize_rule_version": "prize",
            "prize_rule_provenance": "rules",
            "created_at": "2030-01-01",
            "completed_at": "2030-01-01",
        }
        if tables == "p638_current":
            run["strategy_set_fingerprint"] = "c" * 64
        _insert(db, f"{tables}_run", **run)
        identity: dict[str, object] = {"run_id": "run", "strategy_id": "s"}
        _insert(
            db,
            f"{tables}_strategy",
            **identity,
            strategy_version="v1",
            native_ticket_count=1,
            min_history=0,
            source_paths_json="[]",
            provenance="test",
        )
        for order, number in enumerate(numbers, start=1):
            _insert(
                db,
                f"{tables}_target",
                **identity,
                id=f"t{number}",
                strategy_version="v1",
                target_draw_number=number,
                target_draw_date=f"2030-01-{order:02d}",
                history_length=0,
                expected_ticket_count=1,
                status="COMPLETE",
                target_is_winner=1,
            )
            _insert(
                db,
                f"{tables}_ticket",
                **identity,
                id=f"k{number}",
                target_id=f"t{number}",
                target_draw_number=number,
                ticket_position=1,
                predicted_zone1_numbers_json="[1,2,3,4,5,6]",
                predicted_zone2_number=1,
                actual_zone1_numbers_json="[1,2,3,4,5,6]",
                actual_zone2_number=1,
                zone1_hit_count=6,
                zone2_hit=1,
                is_winner=1,
                prize_tier="FIRST",
                prize_tier_order=1,
            )
        _insert(
            db,
            f"{tables}_ranking",
            **identity,
            rank=1,
            strategy_version="v1",
            native_ticket_count=1,
            eligible_target_count=len(numbers),
            winning_target_count=len(numbers),
            winning_target_rate=1.0,
            total_complete_ticket_count=len(numbers),
            winning_ticket_count=len(numbers),
            ticket_winning_rate=1.0,
            prize_tier_counts_json=json.dumps({"FIRST": len(numbers)}),
            first_eligible_draw=numbers[0],
            last_eligible_draw=numbers[-1],
            prize_rule_version="prize",
            prize_rule_provenance="rules",
            provenance="test",
        )


@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("tables", RANKINGS)
def test_p638_rankings_are_recomputed_to_the_selection_end(
    tmp_path: Path, tables: str, case: str
) -> None:
    numbers, visible, _end = _draws("POWER_LOTTO", case)
    path = tmp_path / "ranking.sqlite3"
    _ranking_database(path, tables, numbers)

    page = RANKINGS[tables][1](path).list_rankings("run")

    assert page is not None
    (row,) = page.items
    assert (row.eligible_target_count, row.winning_target_count) == (len(visible), len(visible))
    assert row.total_complete_ticket_count == row.winning_ticket_count == len(visible)
    assert row.last_eligible_draw == (visible[-1] if visible else None)
    assert page.hidden_draw_count == len(numbers) - len(visible)


@pytest.mark.parametrize("case", CASES)
def test_p638_pages_stop_at_the_selection_end(tmp_path: Path, case: str) -> None:
    numbers, visible, _end = _draws("POWER_LOTTO", case)
    path = tmp_path / "ranking.sqlite3"
    _ranking_database(path, "p638_current", numbers)
    replay_path = tmp_path / "replay.sqlite3"
    with sqlite3.connect(replay_path) as db:
        db.executescript(
            """
            CREATE TABLE run_metadata (run_id);
            CREATE TABLE draws (run_id, draw_number, draw_date, main_numbers_json, second_number);
            CREATE TABLE strategy_targets (run_id, strategy_id, strategy_version,
                target_draw_number, failure_reason);
            """
        )
        for order, number in enumerate(numbers, start=1):
            _insert(
                db,
                "draws",
                run_id="run",
                draw_number=number,
                draw_date=f"2030-01-{order:02d}",
                main_numbers_json="[1,2,3,4,5,6]",
                second_number=1,
            )
    repository = SQLiteP638BaseDataQueryRepository(path, replay_path)

    metrics = repository.get_metrics("run")
    strategies = repository.list_strategies("run", limit=10, offset=0)
    draws = repository.list_draws("run", limit=10, offset=0)
    replay = repository.list_replay(
        "run",
        P638ReplayQuery(
            strategy_id=None, date_from=None, date_to=None, status=None, limit=10, offset=0
        ),
    )
    runs = repository.list_runs(limit=10, offset=0)
    assert metrics and strategies and draws and replay

    count = len(visible)
    assert (metrics.ticket_count, metrics.combined_zone1_4plus_zone2_hit_count) == (count, count)
    assert strategies.items[0].ticket_count == count
    assert [item.draw_number for item in draws.items] == visible
    assert [item.target_draw_number for item in replay.items] == visible
    assert replay.total_count == draws.total_count == count
    for page in (metrics, strategies, draws, replay):
        assert page.hidden_draw_count == len(numbers) - count
    assert len(runs.items) == 1
    for number in numbers:
        shown = number in visible
        assert (repository.get_draw("run", number) is not None) is shown
        assert (repository.get_target("run", f"t{number}") is not None) is shown


def test_unreadable_boundary_is_an_error_not_an_open_limit(tmp_path: Path) -> None:
    missing = tmp_path / "missing.json"
    database = tmp_path / "unused.sqlite3"
    t539 = SQLiteT539HistoricalQueryRepository(database, selection_ends_path=missing)
    p638 = SQLiteP638BaseDataQueryRepository(database, selection_ends_path=missing)
    calls: list[tuple[Callable[[], object], type[Exception]]] = [
        (lambda: t539.get_metrics("run"), T539HistoricalResultsUnavailableError),
        (lambda: t539.list_rankings("run"), T539HistoricalResultsUnavailableError),
        (lambda: p638.get_metrics("run"), P638HistoricalResultsUnavailableError),
    ]
    for _schema, ranking in RANKINGS.values():
        repository = ranking(database, selection_ends_path=missing)
        calls.append(
            (lambda r=repository: r.list_rankings("run"), P638HistoricalResultsUnavailableError)
        )
    for call, error in calls:
        with pytest.raises(error, match="selection-end boundary"):
            call()


def _research_model(last_draw_id: str | None) -> research_backtests.ReadModel:
    row: dict[str, Any] = {
        "strategy_id": "s",
        "K": 2,
        "window": "LONG",
        "rank_type": "FORMAL",
        "formal_rank": 1,
        "historical_success_count": 7,
        "status_record_id": "r",
    }
    return research_backtests.ReadModel(
        manifest={
            "source_task_id": "task",
            "source_task_lane": "D",
            "canonical_source_commit": "commit",
            "source_receipts": {},
            "source_files": {},
            "reference": {
                "history_contract_id": "h",
                "historical_source_sha256": "sha",
                "windows": {"LONG": 3},
                "h24_master_status": "status",
                "greedy_success_count_by_window_k": {"LONG": {"K2": 1}},
            },
        },
        manifest_path=Path("manifest.json"),
        manifest_sha256="m",
        data_version="v",
        rankings=(row,),
        scores=(row,),
        method_status=(row,),
        retained_methods=(),
        score_indexes={},
        history_last_draw_id=last_draw_id,
    )


@pytest.mark.parametrize(("offset", "shown"), ((-1, True), (0, True), (5, False), (None, False)))
def test_research_aggregates_past_the_selection_end_are_withheld(
    offset: int | None, shown: bool
) -> None:
    end = int(load_selection_ends()["BIG_LOTTO"])
    model = _research_model(None if offset is None else str(end + offset))
    prefix = "/v1/research/backtests/"
    hidden = None if offset is None else max(offset, 0)

    for path, query, key in (
        ("rankings", "K=2&window=LONG&type=formal", "rankings"),
        ("scores", "", "scores"),
        ("strategies", "", "strategies"),
    ):
        status, payload = research_backtests._response_for(  # pyright: ignore[reportPrivateUsage]
            model, prefix + path, query
        )
        assert status == 200
        assert payload["hidden_draw_count"] == hidden
        reference = payload["source_reference"]
        assert ("greedy_success_count_by_window_k" in reference) is shown
        if key == "strategies":
            assert payload[key][0]["strategy_id"] == "s"
            assert payload[key][0]["historical_success_count"] == (7 if shown else None)
        else:
            assert payload["count"] == len(payload[key]) == (1 if shown else 0)


@pytest.mark.parametrize("case", CASES)
def test_research_draw_events_stop_at_the_selection_end(case: str) -> None:
    numbers, visible, _end = _draws("BIG_LOTTO", case)
    records = tuple(
        research_backtest_events.DrawEvent(
            identity=(number,),
            source_id="base",
            prediction={
                "lottery_type": "BIG_LOTTO",
                "K": 5,
                "target_draw": number,
                "strategy_id": "s",
                "strategy_version": "v1",
                "policy_version": "p",
                "algorithm_version": "a",
                "run_identity": "r",
                "history_cutoff": "0",
                "ordered_tickets": [[1, 2, 3, 4, 5, 6]],
            },
            official_result={
                "winning_result": {"main_numbers": [1, 2, 3, 4, 5, 6]},
                "candidate_any_prize": True,
                "ticket_prize_tiers": ["FIRST"],
            },
        )
        for number in numbers
    )
    app = FastAPI()
    app.include_router(
        research_backtest_events.create_research_backtest_events_router(
            research_backtest_events.EventIndex(
                records=records, data_version="v", source_manifest={}
            )
        )
    )

    client = cast(Any, TestClient(app))
    payload = client.get(research_backtest_events.API_PATH + "?K=5&strategy_id=s").json()

    assert [item["target_draw"] for item in payload["draw_events"]] == visible
    assert payload["count"] == len(visible)
    assert payload["hidden_draw_count"] == len(numbers) - len(visible)


def test_long_window_p_values_can_be_served() -> None:
    denominator = 39**3000  # more than 4,300 digits

    view = ExactRationalView.from_value(ExactRational(1, denominator))

    assert view.numerator == "1"
    denominator_text = view.denominator
    assert denominator_text is not None
    assert len(denominator_text) > 4300
    assert denominator_text.endswith(str(denominator % 10**9).zfill(9))
