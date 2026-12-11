from __future__ import annotations

import copy
import json
import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import cast

import pytest
from tests.integration.test_b649_v6_native_service_adapter import (
    _build_synthetic_fixture,  # pyright: ignore[reportPrivateUsage]
    _setup_service,  # pyright: ignore[reportPrivateUsage]
)
from tools.msa_forward_settle import main as settle_cli_main

from lottolab.application.live_forecast_settlement import (
    ForecastVersionKey,
    SettlementStatus,
    settle_live_forecast_version,
    summarize_forward_settlements,
)
from lottolab.application.replay_official_ranking import exact_portfolio_probability
from lottolab.domain.draws import LotteryType
from lottolab.domain.prize_evaluation import evaluate_historical_lottery_prize
from lottolab.domain.research_live_forecast import NATIVE_STREAM, digest
from lottolab.infrastructure.persistence import research_schema
from lottolab.infrastructure.persistence.research_repository import SQLiteResearchRepository


def _retarget_fixture(
    target_draw: str, target_date: date
) -> tuple[dict[str, object], dict[str, object]]:
    native_raw, context_raw = _build_synthetic_fixture()
    native = cast(dict[str, object], copy.deepcopy(native_raw))
    context = cast(dict[str, object], copy.deepcopy(context_raw))
    history_snapshot = cast(dict[str, object], context["history_snapshot"])
    history = cast(list[dict[str, object]], history_snapshot["draws"])
    first_number = int(target_draw) - len(history)
    for index, draw in enumerate(history):
        draw["draw_number"] = str(first_number + index)
        draw["draw_date"] = (target_date - timedelta(days=len(history) - index + 1)).isoformat()
    history_round_trip = json.loads(json.dumps(history))
    history_digest = digest(history_round_trip)
    history_snapshot["sha256"] = history_digest
    history_snapshot["reference"] = f"research-live-history:sha256:{history_digest}"

    target = cast(dict[str, object], context["target"])
    target["target_draw_number"] = target_draw
    target["target_draw_date"] = target_date.isoformat()
    target["scheduled_at"] = f"{target_date.isoformat()}T20:30:00+08:00"
    target["data_cutoff"] = cast(str, history[-1]["draw_number"])
    target["history_draw_count"] = len(history)
    target["causal_history_sha256"] = history_digest
    native["prediction_target"] = target_draw
    native["generated_at_local"] = f"{target_date.isoformat()}T10:00:01+08:00"
    context["generation_started_at"] = f"{target_date.isoformat()}T02:00:00.000000Z"
    context["generation_finished_at"] = f"{target_date.isoformat()}T02:00:01.000000Z"

    ranking = cast(dict[str, object], context["ranking_evidence"])
    observations = cast(list[dict[str, object]], ranking["observations"])
    history_by_old_number = {
        "990000001": (history[0], digest([])),
        "990000002": (history[1], digest(history[:1])),
    }
    for observation in observations:
        old_number = cast(str, observation["draw_number"])
        draw, prefix_sha256 = history_by_old_number[old_number]
        observation["draw_number"] = draw["draw_number"]
        observation["draw_date"] = draw["draw_date"]
        observation["causal_history_sha256"] = prefix_sha256
    observations.sort(
        key=lambda row: (cast(str, row["strategy_id"]), cast(str, row["draw_number"]))
    )
    ranking["evidence_payload_sha256"] = digest(observations)
    context["ranking_evidence"] = ranking
    context["history_snapshot"] = history_snapshot
    return native, context


def _commit_fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    target_draw: str,
    target_date: date,
) -> tuple[SQLiteResearchRepository, str]:
    clock = datetime(target_date.year, target_date.month, target_date.day, 10, 5, tzinfo=UTC)
    scheduled_at = datetime(
        target_date.year, target_date.month, target_date.day, 12, 30, tzinfo=UTC
    )
    service, repository = _setup_service(
        tmp_path,
        monkeypatch,
        clock_time=clock,
        target_draw=target_draw,
        target_date=target_date,
        scheduled_at=scheduled_at,
    )
    native, context = _retarget_fixture(target_draw, target_date)
    committed = service.commit_native_input(native, context)
    assert committed.version >= 1
    return repository, committed.run_id


def _create_draw_db(path: Path, rows: list[tuple[str, str, tuple[int, ...], int]]) -> Path:
    with sqlite3.connect(path) as connection:
        connection.execute(
            """
            CREATE TABLE draws (
                lottery_type TEXT NOT NULL,
                draw_number TEXT NOT NULL,
                draw_date TEXT NOT NULL,
                main_numbers_json TEXT NOT NULL,
                special_numbers_json TEXT NOT NULL
            )
            """
        )
        connection.executemany(
            "INSERT INTO draws VALUES (?, ?, ?, ?, ?)",
            [
                (
                    LotteryType.BIG_LOTTO.value,
                    number,
                    draw_date,
                    json.dumps(main_numbers),
                    json.dumps([special_number]),
                )
                for number, draw_date, main_numbers, special_number in rows
            ],
        )
    return path


def _key(target_draw: str, version: int) -> ForecastVersionKey:
    return ForecastVersionKey(
        lottery_type=LotteryType.BIG_LOTTO.value,
        target_draw_number=target_draw,
        forecast_stream_id=NATIVE_STREAM,
        version=version,
    )


def test_exact_version_settlement_ignores_newer_pointer_and_preserves_payload_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first_date = date(2030, 1, 5)
    next_date = date(2030, 1, 8)
    repository, first_run_id = _commit_fixture(
        tmp_path, monkeypatch, target_draw="115000003", target_date=first_date
    )
    next_repository, next_run_id = _commit_fixture(
        tmp_path, monkeypatch, target_draw="115000004", target_date=next_date
    )
    assert repository.paths.database == next_repository.paths.database
    assert research_schema.verify_schema_read_only(repository.paths)
    with sqlite3.connect(repository.paths.database) as connection:
        before = connection.execute(
            "SELECT payload_bytes FROM research_live_forecast_versions WHERE run_id = ?",
            (first_run_id,),
        ).fetchone()[0]
        newest_pointer = connection.execute(
            "SELECT target_draw_number, version, run_id "
            "FROM research_live_forecast_current_pointer "
            "WHERE target_draw_number = ?",
            ("115000004",),
        ).fetchone()
    assert newest_pointer == ("115000004", 2, next_run_id)

    draw_db = _create_draw_db(
        tmp_path / "draws.db",
        [
            ("115000003", first_date.isoformat(), (1, 4, 7, 13, 22, 34), 9),
            ("115000004", next_date.isoformat(), (1, 4, 7, 13, 22, 34), 9),
        ],
    )
    database_bytes_before_settlement = repository.paths.database.read_bytes()
    result = settle_live_forecast_version(
        research_db=repository.paths.database,
        draw_db=draw_db,
        key=_key("115000003", 1),
    )
    assert repository.paths.database.read_bytes() == database_bytes_before_settlement
    with sqlite3.connect(repository.paths.database) as connection:
        after = connection.execute(
            "SELECT payload_bytes FROM research_live_forecast_versions WHERE run_id = ?",
            (first_run_id,),
        ).fetchone()[0]
    assert result.status is SettlementStatus.SCORED
    assert result.run_id == first_run_id
    assert result.ticket_count == 15
    assert result.provenance_envelope_sha256
    assert result.forecast_snapshot_sha256
    assert before == after

    archived_payload = json.loads(before)
    original_tickets = [
        position["numbers"]
        for strategy in archived_payload["native_strategies"]
        for position in strategy["native_positions"]
    ]
    assert [list(ticket.main_numbers) for ticket in result.tickets] == original_tickets
    expected_scores = [
        evaluate_historical_lottery_prize(
            lottery_type=LotteryType.BIG_LOTTO,
            target_draw_id="115000003",
            predicted_main_numbers=tuple(numbers),
            predicted_special_number=None,
            winning_main_numbers=(1, 4, 7, 13, 22, 34),
            winning_special_number=9,
        )
        for numbers in original_tickets
    ]
    assert [
        (
            ticket.main_hits,
            ticket.special_number_hit,
            ticket.prize_tier,
            ticket.any_prize,
        )
        for ticket in result.tickets
    ] == [
        (score.zone1_hits, score.zone2_hit, score.prize_tier, score.is_winner)
        for score in expected_scores
    ]
    assert result.exact_portfolio_probability == exact_portfolio_probability(
        tuple(tuple(numbers) for numbers in original_tickets)
    )
    assert result.repeated_ticket_count > 0


def test_unavailable_draw_and_rule_o_boundary_are_reported_exactly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old_target, new_target, missing_target = "103000080", "103000081", "103000082"
    old_date, new_date, missing_date = date(2030, 2, 1), date(2030, 2, 4), date(2030, 2, 7)
    repository, _ = _commit_fixture(
        tmp_path, monkeypatch, target_draw=old_target, target_date=old_date
    )
    _, _ = _commit_fixture(tmp_path, monkeypatch, target_draw=new_target, target_date=new_date)
    _, _ = _commit_fixture(
        tmp_path, monkeypatch, target_draw=missing_target, target_date=missing_date
    )
    draw_db = _create_draw_db(
        tmp_path / "draws.db",
        [
            (old_target, old_date.isoformat(), (1, 4, 11, 12, 13, 14), 9),
            (new_target, new_date.isoformat(), (1, 4, 11, 12, 13, 14), 9),
        ],
    )

    old_result = settle_live_forecast_version(
        research_db=repository.paths.database,
        draw_db=draw_db,
        key=_key(old_target, 1),
    )
    new_result = settle_live_forecast_version(
        research_db=repository.paths.database,
        draw_db=draw_db,
        key=_key(new_target, 2),
    )
    missing_result = settle_live_forecast_version(
        research_db=repository.paths.database,
        draw_db=draw_db,
        key=_key(missing_target, 3),
    )

    assert old_result.tickets[0].main_hits == 2
    assert old_result.tickets[0].special_number_hit is True
    assert old_result.tickets[0].any_prize is False
    assert new_result.tickets[0].main_hits == 2
    assert new_result.tickets[0].special_number_hit is True
    assert new_result.tickets[0].any_prize is True
    assert old_result.exact_portfolio_probability is not None
    assert new_result.exact_portfolio_probability == old_result.exact_portfolio_probability
    assert old_result.repeated_ticket_count == new_result.repeated_ticket_count

    for target, result, target_date in (
        (old_target, old_result, old_date),
        (new_target, new_result, new_date),
    ):
        direct = evaluate_historical_lottery_prize(
            lottery_type=LotteryType.BIG_LOTTO,
            target_draw_id=target,
            predicted_main_numbers=result.tickets[0].main_numbers,
            predicted_special_number=None,
            winning_main_numbers=(1, 4, 11, 12, 13, 14),
            winning_special_number=9,
        )
        assert result.tickets[0].any_prize is direct.is_winner
        assert result.draw_date == target_date.isoformat()

    assert missing_result.status is SettlementStatus.OUTCOME_UNAVAILABLE
    assert missing_result.exact_portfolio_probability is None
    assert missing_result.any_prize is None
    assert missing_result.tickets == ()
    assert missing_result.ticket_count == 15
    assert len(missing_result.archived_tickets) == 15


def test_repeated_settlement_is_idempotent_and_summary_stays_descriptive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    captured = capsys
    target = "115000003"
    target_date = date(2030, 1, 5)
    repository, _ = _commit_fixture(
        tmp_path, monkeypatch, target_draw=target, target_date=target_date
    )
    draw_db = _create_draw_db(
        tmp_path / "draws.db",
        [(target, target_date.isoformat(), (1, 4, 7, 13, 22, 34), 9)],
    )
    first = settle_live_forecast_version(
        research_db=repository.paths.database,
        draw_db=draw_db,
        key=_key(target, 1),
    )
    second = settle_live_forecast_version(
        research_db=repository.paths.database,
        draw_db=draw_db,
        key=_key(target, 1),
    )
    first_json = json.loads(json.dumps(first.to_dict()))
    second_json = json.loads(json.dumps(second.to_dict()))
    assert first_json == second_json
    assert first.settlement_sha256 == second.settlement_sha256

    summary = summarize_forward_settlements([first, second])
    summary_again = summarize_forward_settlements([first, second])
    summary_json = json.loads(json.dumps(summary.to_dict()))
    assert summary_json == json.loads(json.dumps(summary_again.to_dict()))
    assert summary.summary_sha256 == summary_again.summary_sha256
    assert summary.total_scored_periods == 2
    assert summary.successful_periods == 2
    assert first.exact_portfolio_probability is not None
    assert summary.cumulative_expected_hit_count == 2 * first.exact_portfolio_probability
    assert summary.repeated_ticket_count == 2 * first.repeated_ticket_count
    assert summary_json["scope"] == "DESCRIPTIVE_ONLY"
    assert not any(
        token in summary_json for token in ("passed", "qualified", "p_value", "significant")
    )

    output_path = tmp_path / "settlement.json"
    rc = settle_cli_main(
        [
            "--research-db",
            str(repository.paths.database),
            "--draw-db",
            str(draw_db),
            "--target-draw",
            target,
            "--version",
            "1",
            "--json",
            "--output",
            str(output_path),
        ]
    )
    assert rc == 0
    assert captured.readouterr().out == ""
    assert json.loads(output_path.read_text(encoding="utf-8"))["settlement_sha256"] == (
        first.settlement_sha256
    )
