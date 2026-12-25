from __future__ import annotations

import json
import random
import sqlite3
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction
from math import comb
from pathlib import Path
from typing import Any, cast

import pytest
import tools.msa_forward_final_test as fwt

from lottolab.application.holdout.read_guard import HoldoutReadError

_LAYOUT = "t539_biglotto_backtest_10bet_layout"
_FREEZE = datetime(2026, 12, 25, 3, 0, tzinfo=UTC)  # 11:00 Friday in Taipei


def _row(draw_id: str, day: date, rng: random.Random) -> tuple[str, str, str, str, str]:
    mains = sorted(rng.sample(range(1, 40), 5))
    return ("DAILY_539", draw_id, day.isoformat(), json.dumps(mains), "[]")


def _database(path: Path, *, seed: int, outcome_seed: int, forward: int = 0) -> Path:
    """Selection window, holdout, deferred, pre-start and forward 539 draws."""
    rng, later = random.Random(seed), random.Random(outcome_seed)
    rows: list[tuple[str, str, str, str, str]] = []
    day = date(2025, 6, 1)
    for number in range(114000001, 114000301):
        rows.append(_row(str(number), day, rng))
        day += timedelta(days=1)
    for number in range(115000001, 115000103):
        rows.append(_row(str(number), day, rng))
        day += timedelta(days=1)
    # Holdout, deferred and post-gap draws; their outcomes come from another seed.
    later_ids = [*range(115000103, 115000311), *range(115000312, 115000312 + forward)]
    day = date(2026, 6, 1)
    for number in later_ids:
        if number == 115000310:
            day = date(2026, 12, 24)
        if number == 115000312:
            day = date(2026, 12, 26)
        rows.append(_row(str(number), day, later))
        day += timedelta(days=1)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE draws (lottery_type TEXT, draw_number TEXT, draw_date TEXT, "
            "main_numbers_json TEXT, special_numbers_json TEXT)"
        )
        connection.executemany("INSERT INTO draws VALUES (?, ?, ?, ?, ?)", rows)
    connection.close()
    return path


def _bindings(lottery: str) -> dict[str, Any]:
    if lottery != "DAILY_539":
        return {}
    return {_LAYOUT: fwt._runtime_bindings(lottery)[_LAYOUT]}  # pyright: ignore[reportPrivateUsage]


def _rankings(database: Path) -> dict[str, list[dict[str, Any]]]:
    with sqlite3.connect(database) as connection:
        ids = [
            str(row[0])
            for row in connection.execute(
                "SELECT draw_number FROM draws WHERE CAST(draw_number AS INTEGER) <= 115000102 "
                "ORDER BY CAST(draw_number AS INTEGER)"
            )
        ]
    connection.close()
    version = _bindings("DAILY_539")[_LAYOUT].strategy.strategy_version
    base: dict[str, Any] = {
        "strategy_id": _LAYOUT, "strategy_version": version, "ticket_count": 10, "rank": 1,
        "ranking_exclusion_reason": None, "registered": True, "merged_into": None,
        "scope_status": "MANIFEST", "missing": 0, "unknown": 0, "failed_count": 0,
        "not_eligible_count": 0, "target_ids": ids, "structural_gain": 0.11, "rate": 0.82,
        "successes": 82, "evaluated": 100, "run_id": "r1",
    }
    return {"BIG_LOTTO": [], "DAILY_539": [base], "POWER_LOTTO": []}


def _program(_binding: object) -> dict[str, Any]:
    return {"program_commit": "0" * 40, "program_files_sha256": {}}


def _prepare(database: Path) -> dict[str, Any]:
    return fwt.prepare(
        fwt.load_registration(),
        _rankings(database),
        database,
        _FREEZE,
        bindings_for=_bindings,
        program_for=_program,
    )


def test_committed_registration_is_sealed_pending_and_states_owner_status() -> None:
    document = fwt.load_registration()
    assert document["owner_status"] == (
        "Owner 尚未決定換新保留期，本登記只是方案 A 的準備"  # noqa: RUF001
    )
    assert document["status"] == "METHOD_FROZEN_CANDIDATES_PENDING"
    assert document["method"]["test"]["alpha"] == "0.005"
    assert document["method"]["periods"] == 100
    for candidate in document["candidates"].values():
        assert candidate["strategy_id"] == fwt.PENDING
        assert candidate["start_draw_id"] == fwt.PENDING
    tampered = json.loads(json.dumps(document))
    tampered["method"]["test"]["alpha"] = "0.05"
    with pytest.raises(fwt.FinalTestError, match="content hash"):
        fwt.verify_registration(tampered)
    tampered["content_sha256"] = fwt.content_sha256(tampered)
    with pytest.raises(fwt.FinalTestError, match="method hash"):
        fwt.verify_registration(tampered)


def test_selection_rule_orders_by_structural_gain_then_rate_then_id() -> None:
    targets = ["1", "2", "3"]
    base: dict[str, Any] = {
        "ticket_count": 10, "rank": 1, "ranking_exclusion_reason": None, "registered": True,
        "merged_into": None, "scope_status": "MANIFEST", "missing": 0, "unknown": 0,
        "failed_count": 0, "not_eligible_count": 0, "target_ids": targets,
        "strategy_version": "v", "successes": 2, "evaluated": 3, "rate": 2 / 3,
    }
    rows = [
        base | {"strategy_id": "c_layout", "structural_gain": 0.1},
        base | {"strategy_id": "b_layout", "structural_gain": 0.1},
        base | {"strategy_id": "a_layout", "structural_gain": 0.1, "successes": 1},
        base | {"strategy_id": "z_layout", "structural_gain": 0.05, "successes": 3},
        base | {"strategy_id": "x_evolution_engine_layout", "structural_gain": 0.9},
        base | {"strategy_id": "short_layout", "structural_gain": 0.9, "target_ids": ["2", "3"]},
        base | {"strategy_id": "late_layout", "structural_gain": 0.9, "target_ids": ["1", "4"]},
        base | {"strategy_id": "hidden_layout", "structural_gain": 0.9, "rank": None},
        base | {"strategy_id": "k9_layout", "structural_gain": 0.9, "ticket_count": 9},
        base | {"strategy_id": "plain", "structural_gain": 0.9},
        base | {"strategy_id": "old_layout", "structural_gain": 0.9, "strategy_version": "w"},
        base | {"strategy_id": "seeded_layout", "structural_gain": 0.9},
    ]
    runtime = {str(r["strategy_id"]): ("v", "DETERMINISTIC") for r in rows}
    runtime["seeded_layout"] = ("v", "SEEDED_STOCHASTIC")
    decision = fwt.select_candidate(rows, "3", runtime)
    assert cast(dict[str, Any], decision["selected"])["strategy_id"] == "b_layout"
    order = [row["strategy_id"] for row in decision["eligible_order"]]
    assert order == ["b_layout", "c_layout", "a_layout", "z_layout"]
    reasons = {row["strategy_id"]: row["reason"] for row in decision["excluded"]}
    assert "evolution_engine" in reasons["x_evolution_engine_layout"]
    assert "complete selection window" in reasons["short_layout"]
    assert "past selection_end" in reasons["late_layout"]
    assert "official ranking" in reasons["hidden_layout"]
    assert "reproducible" in reasons["old_layout"]
    assert "deterministic" in reasons["seeded_layout"]
    assert "k9_layout" not in reasons and "plain" not in reasons


def test_prepare_is_reproducible_and_future_outcomes_do_not_change_frozen_tickets(
    tmp_path: Path,
) -> None:
    first = _database(tmp_path / "a.db", seed=1, outcome_seed=2)
    changed = _database(tmp_path / "b.db", seed=1, outcome_seed=99)
    filled = _prepare(first)
    again = _prepare(first)
    other_future = _prepare(changed)
    fwt.verify_registration(filled)
    assert filled == again
    assert filled["method_sha256"] == fwt.load_registration()["method_sha256"]
    candidate = filled["candidates"]["DAILY_539"]
    assert candidate["status"] == "FROZEN"
    assert candidate["frozen_tickets"] == other_future["candidates"]["DAILY_539"]["frozen_tickets"]
    assert candidate["freeze"]["history_through_draw_id"] == "115000102"
    assert candidate["start_draw_id"] == "115000312"
    assert candidate["start_draw_confirmed_by_owner"] is False
    assert filled["candidates"]["BIG_LOTTO"]["status"] == "NO_ELIGIBLE_CANDIDATE"
    tampered = json.loads(json.dumps(filled))
    tampered["candidates"]["DAILY_539"]["frozen_tickets"]["tickets"][0][0] += 1
    tampered["content_sha256"] = fwt.content_sha256(tampered)
    with pytest.raises(fwt.FinalTestError, match="ticket hash"):
        fwt.verify_registration(tampered)


def test_forward_reads_refuse_pre_start_holdout_and_gap_draws(tmp_path: Path) -> None:
    database = _database(tmp_path / "f.db", seed=1, outcome_seed=2, forward=5)
    read = fwt.read_forward_draws(database, "DAILY_539", "115000312")
    assert [d.draw_id for d in read] == [str(n) for n in range(115000312, 115000317)]
    for holdout_or_gap in ("115000150", "115000250"):
        with pytest.raises(HoldoutReadError):
            fwt.read_forward_draws(database, "DAILY_539", holdout_or_gap)
    with pytest.raises(fwt.FinalTestError, match="selection end"):
        fwt.read_forward_draws(database, "DAILY_539", "115000100")
    with pytest.raises(fwt.FinalTestError, match="before the registered start") as caught:
        fwt.reject_pre_start("DAILY_539", "115000312", "115000300")
    assert "115000300" not in str(caught.value)


def test_score_reports_no_conclusion_before_100_draws_then_exact_p_value(
    tmp_path: Path,
) -> None:
    filled = _prepare(_database(tmp_path / "a.db", seed=1, outcome_seed=2))
    partial = fwt.score(filled, _database(tmp_path / "p.db", seed=1, outcome_seed=2, forward=30))
    daily = partial["candidates"]["DAILY_539"]
    assert daily["cumulative_draws"] == 30
    assert daily["conclusion"] == fwt.NOT_YET and daily["p_value"] is None
    assert daily["predictive_gain"] == pytest.approx(
        daily["observed_rate"] - daily["exact_expectation"]
    )
    assert partial["candidates"]["BIG_LOTTO"]["conclusion"].startswith("候選尚未凍結")
    full = fwt.score(filled, _database(tmp_path / "q.db", seed=1, outcome_seed=2, forward=120))
    final = full["candidates"]["DAILY_539"]
    assert final["cumulative_draws"] == 100
    p0 = Fraction(filled["candidates"]["DAILY_539"]["exact_success_probability"]["fraction"])
    tail = sum(
        comb(100, k) * p0**k * (1 - p0) ** (100 - k) for k in range(final["successes"], 101)
    )
    assert final["p_value"] == pytest.approx(float(tail))
    tampered = json.loads(json.dumps(filled))
    tampered["candidates"]["DAILY_539"]["start_draw_id"] = "115000300"
    with pytest.raises(fwt.FinalTestError, match="content hash"):
        fwt.score(tampered, tmp_path / "q.db")


def test_start_draw_inference_and_forward_id_continuity() -> None:
    friday = date(2026, 12, 25)
    assert fwt.infer_start_draw("DAILY_539", "115000310", date(2026, 12, 24), friday)[0] == (
        "115000312"
    )
    assert fwt.infer_start_draw("DAILY_539", "115000311", friday, friday)[0] == "115000312"
    assert fwt.infer_start_draw("BIG_LOTTO", "115000117", friday, friday)[0] == "115000118"
    assert fwt.infer_start_draw("POWER_LOTTO", "115000103", date(2026, 12, 24), friday)[0] == (
        "115000104"
    )
    with pytest.raises(fwt.FinalTestError, match="sync draws"):
        fwt.infer_start_draw("DAILY_539", "115000300", date(2026, 12, 10), friday)
    last_day = date(2026, 12, 31)
    new_year = fwt.infer_start_draw("DAILY_539", "115000320", last_day, last_day)
    assert new_year[0] == "116000001"
    assert fwt.contiguous_forward_ids("115000312", ["115000312", "115000313"]) == (
        ["115000312", "115000313"], 0
    )
    assert fwt.contiguous_forward_ids("115000312", ["115000312", "116000001", "116000002"])[1] == 0
    assert fwt.contiguous_forward_ids("115000312", ["115000312", "115000314"]) == (
        ["115000312"], 1
    )
    assert fwt.contiguous_forward_ids("115000312", ["115000313"]) == ([], 1)


def test_power_plan_matches_binomial_critical_value() -> None:
    p0 = Fraction(156697, 191919)
    plan = fwt.power_plan(p0)
    critical = cast(int, plan["critical_successes"])
    tail = fwt.tail_probabilities([p0] * 100)
    assert tail[critical] < fwt.ALPHA <= tail[critical - 1]
    assert plan["mde_per_draw_probability"] > float(p0)


def test_strict_snapshot_loader_and_verify_cli(tmp_path: Path) -> None:
    rankings: dict[str, list[dict[str, Any]]] = {f"{lot}/FULL": [] for lot in fwt.LOTTERIES}
    loose = tmp_path / "loose.json"
    loose.write_text(json.dumps({"rankings": rankings}), encoding="utf-8")
    with pytest.raises(fwt.FinalTestError, match="strict"):
        fwt.load_strict_snapshot(loose)
    late = {"mode": "experiment", "max_observed_draw_ids": {"DAILY_539/FULL": "115000103"}}
    past = tmp_path / "past.json"
    past.write_text(json.dumps({"rankings": rankings, "provenance": late}), encoding="utf-8")
    with pytest.raises(fwt.FinalTestError, match="past selection_end"):
        fwt.load_strict_snapshot(past)
    strict = tmp_path / "strict.json"
    late["max_observed_draw_ids"] = {"DAILY_539/FULL": "115000102"}
    strict.write_text(json.dumps({"rankings": rankings, "provenance": late}), encoding="utf-8")
    assert set(fwt.load_strict_snapshot(strict)) == set(fwt.LOTTERIES)
    assert fwt.main(["verify"]) == 0
    assert fwt.main(["verify", "--registration", str(loose)]) == 2
