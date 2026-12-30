from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Sequence
from fractions import Fraction
from pathlib import Path
from typing import cast

import pytest
from tools import msa_paired_layout_cost as paired

from lottolab.application.layout_paired_backtest import PairedPeriod


def _period(draw_id: str, tickets: tuple[tuple[int, ...], ...]) -> PairedPeriod:
    return PairedPeriod(draw_id, tickets, (1, 2, 3, 4, 5, 6), 7)


def test_compare_portfolios_reports_paired_and_expected_metrics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def wins(tickets: tuple[tuple[int, ...], ...], *_args: object) -> bool:
        return tickets[0][0] == 1

    def exact(tickets: tuple[tuple[int, ...], ...], _definition: str) -> Fraction:
        return Fraction(1, 10) if tickets[0][0] == 1 else Fraction(1, 5)

    monkeypatch.setattr(paired, "portfolio_wins", wins)
    monkeypatch.setattr(paired, "exact_win_probability", exact)
    left_ticket = ((1, 2, 3, 4, 5, 6),)
    right_ticket = ((20, 21, 22, 23, 24, 25),)
    left = {"115000001": _period("115000001", left_ticket)}
    right = {"115000001": _period("115000001", right_ticket)}

    result = paired.compare_portfolios(left, right, expected_ticket_count=1)

    assert result["periods"] == 1
    assert result["paired_outcomes"] == {
        "both_won": 0,
        "left_only_won": 1,
        "right_only_won": 0,
        "neither_won": 0,
        "check_sum": 1,
    }
    assert result["left"]["successes"] == 1  # type: ignore[index]
    assert result["right"]["successes"] == 0  # type: ignore[index]
    assert result["observed_difference_percentage_points"] == -100.0


def test_compare_portfolios_rejects_target_or_ticket_mismatch() -> None:
    with pytest.raises(ValueError, match="targets disagree"):
        paired.compare_portfolios(
            {"115000001": _period("115000001", ((1, 2, 3, 4, 5, 6),))},
            {
                "115000001": PairedPeriod(
                    "115000001", ((7, 8, 9, 10, 11, 12),), (7, 8, 9, 10, 11, 12), 13
                )
            },
            expected_ticket_count=1,
        )
    with pytest.raises(ValueError, match="ticket count mismatch"):
        paired.compare_portfolios(
            {"115000001": _period("115000001", ((1, 2, 3, 4, 5, 6),))},
            {"115000001": _period("115000001", ((7, 8, 9, 10, 11, 12),))},
            expected_ticket_count=2,
        )


def test_analyze_database_applies_cutoff_and_never_changes_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def upper_bound(_lottery: str, _mode: paired.DrawReadMode) -> int:
        return 115000011

    def exact_probability(_tickets: Sequence[Sequence[int]], _definition: str) -> Fraction:
        return Fraction(1, 10)

    def no_win(
        _tickets: Sequence[Sequence[int]],
        _winning_main: Sequence[int],
        _winning_special: int,
        _definition: str,
    ) -> bool:
        return False

    monkeypatch.setattr(paired, "MAIN", tmp_path)
    monkeypatch.setattr(paired, "draw_upper_bound", upper_bound)
    monkeypatch.setattr(paired, "exact_win_probability", exact_probability)
    monkeypatch.setattr(paired, "portfolio_wins", no_win)
    scratch = tmp_path / ".task-data" / "_scratch" / "fixture"
    scratch.mkdir(parents=True)
    database = scratch / "stage.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.executescript(
            """
            CREATE TABLE replay_backfill_cells (
                cell_identity TEXT, target_draw_id TEXT, target_draw_date TEXT,
                execution_status TEXT, dataset_identity TEXT, execution_version TEXT,
                lottery_type TEXT, strategy_id TEXT, strategy_version TEXT
            );
            CREATE TABLE replay_backfill_run_cells (run_id TEXT, cell_identity TEXT);
            CREATE TABLE replay_backfill_targets (
                run_id TEXT, target_draw_id TEXT, lottery_type TEXT,
                actual_main_numbers_json TEXT, actual_special_numbers_json TEXT,
                UNIQUE (run_id, target_draw_id, lottery_type)
            );
            CREATE TABLE replay_backfill_tickets (
                cell_identity TEXT, ticket_position INTEGER, main_numbers_json TEXT
            );
            """
        )
        for pair in paired.PAIRS:
            for strategy_id, strategy_version, count in (
                (pair[1], pair[2], pair[5]),
                (pair[3], pair[4], pair[5]),
            ):
                for draw_id in (115000010, 115000011, 115000012):
                    identity = f"{strategy_id}:{draw_id}"
                    connection.execute(
                        "INSERT INTO replay_backfill_cells VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            identity,
                            str(draw_id),
                            "2026-01-01",
                            "COMPLETE",
                            "dataset-1",
                            "engine-1",
                            paired.LOTTERY,
                            strategy_id,
                            strategy_version,
                        ),
                    )
                    connection.execute(
                        "INSERT INTO replay_backfill_run_cells VALUES (?, ?)",
                        ("run-1", identity),
                    )
                    tickets = [
                        [((index + offset) % 49) + 1 for offset in range(6)]
                        for index in range(count)
                    ]
                    connection.execute(
                        "INSERT OR IGNORE INTO replay_backfill_targets VALUES (?, ?, ?, ?, ?)",
                        ("run-1", str(draw_id), paired.LOTTERY, "[1,2,3,4,5,6]", "[7]"),
                    )
                    for position, ticket in enumerate(tickets):
                        connection.execute(
                            "INSERT INTO replay_backfill_tickets VALUES (?, ?, ?)",
                            (identity, position, json.dumps(ticket)),
                        )
        connection.commit()
    Path(f"{database}.writer.lock").touch()
    before = hashlib.sha256(database.read_bytes()).hexdigest()

    result = paired.analyze_database(database)

    assert result["selection_end_draw_id"] == "115000011"
    assert len(result["comparisons"]) == 2  # type: ignore[arg-type]
    comparisons = cast(list[dict[str, object]], result["comparisons"])
    for comparison in comparisons:
        assert comparison["periods"] == 2
        assert comparison["left_periods"] == 2
        assert comparison["right_periods"] == 2
        assert comparison["left_status_counts"] == {"COMPLETE": 2}
        assert comparison["right_status_counts"] == {"COMPLETE": 2}
    assert hashlib.sha256(database.read_bytes()).hexdigest() == before

    profile = paired.profile_database(database)
    profiles = cast(list[dict[str, object]], profile["profiles"])
    assert len(profiles) == 2
    left_profile = cast(dict[str, object], profiles[0]["left"])
    assert left_profile["complete_periods"] == 2
    assert left_profile["unique_geometries"] == 1
    assert left_profile["largest_geometry_frequency"] == 2
    assert left_profile["status_counts"] == {"COMPLETE": 2}

    cache_path = scratch / "apriori-exact-cache.json"
    cache_result = paired.build_exact_cache(database, pair_name="apriori_k13", output=cache_path)
    assert cache_result["complete"] is True
    assert cache_result["completed_geometry_count"] == 1

    def unexpected_exact_call(_tickets: Sequence[Sequence[int]], _definition: str) -> Fraction:
        raise AssertionError("complete geometry cache should avoid recomputation")

    monkeypatch.setattr(paired, "exact_win_probability", unexpected_exact_call)
    cached_result = paired.analyze_database(
        database,
        pair_name="apriori_k13",
        exact_cache_paths=(cache_path,),
    )
    cached_comparison = cast(list[dict[str, object]], cached_result["comparisons"])[0]
    assert cached_comparison["exact_geometry_cache_count"] == 1

    cache_snapshot = cast(dict[str, object], json.loads(cache_path.read_text(encoding="utf-8")))
    cached_items = cast(list[object], cache_snapshot["items"])
    extra_geometry_cache = {**cache_snapshot, "geometry_key_count": 2}
    extra_geometry_cache["completed_geometry_count"] = 2
    extra_geometry_cache["items"] = [
        *cached_items,
        {"geometry_key_json": "[[1,1]]", "numerator": 1, "denominator": 2},
    ]
    cache_path.write_text(json.dumps(extra_geometry_cache), encoding="utf-8")
    with pytest.raises(paired.InputError, match="coverage does not match"):
        paired.analyze_database(
            database,
            pair_name="apriori_k13",
            exact_cache_paths=(cache_path,),
        )

    missing_geometry_cache = {**cache_snapshot, "geometry_key_count": 0}
    missing_geometry_cache["completed_geometry_count"] = 0
    missing_geometry_cache["items"] = []
    cache_path.write_text(json.dumps(missing_geometry_cache), encoding="utf-8")
    with pytest.raises(paired.InputError, match="coverage does not match"):
        paired.analyze_database(
            database,
            pair_name="apriori_k13",
            exact_cache_paths=(cache_path,),
        )


@pytest.mark.parametrize(
    "mutation",
    (
        "wrong_run",
        "wrong_cutoff",
        "wrong_source",
        "incomplete",
        "wrong_definition",
        "duplicate_geometry",
        "probability_out_of_range",
        "geometry_count_mismatch",
    ),
)
def test_exact_cache_rejects_identity_and_coverage_mismatches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutation: str
) -> None:
    monkeypatch.setattr(paired, "MAIN", tmp_path)
    scratch = tmp_path / ".task-data" / "_scratch" / "fixture"
    scratch.mkdir(parents=True)
    cache_path = scratch / "cache.json"
    cache: dict[str, object] = {
        "complete": True,
        "lottery_type": "BIG_LOTTO",
        "selection_end_draw_id": "115000011",
        "source_sha256": "a" * 64,
        "run_id": "run-1",
        "pair_id": "apriori_k13",
        "definition": "OFFICIAL_ANY_PRIZE",
        "geometry_key_count": 1,
        "items": [
            {"geometry_key_json": "[]", "numerator": 1, "denominator": 2}
        ],
    }
    if mutation == "wrong_run":
        cache["run_id"] = "other-run"
    elif mutation == "wrong_cutoff":
        cache["selection_end_draw_id"] = "115000012"
    elif mutation == "wrong_source":
        cache["source_sha256"] = "b" * 64
    elif mutation == "incomplete":
        cache["complete"] = False
    elif mutation == "wrong_definition":
        cache["definition"] = "OTHER"
    elif mutation == "duplicate_geometry":
        cache["geometry_key_count"] = 2
        cache["items"] = [*cast(list[object], cache["items"]), *cast(list[object], cache["items"])]
    elif mutation == "probability_out_of_range":
        cache["items"] = [
            {"geometry_key_json": "[]", "numerator": 3, "denominator": 2}
        ]
    elif mutation == "geometry_count_mismatch":
        cache["geometry_key_count"] = 2
    cache_path.write_text(json.dumps(cache), encoding="utf-8")

    cache_loader = cast(
        Callable[..., dict[str, Fraction] | None],
        vars(paired)["_load_exact_cache"],
    )
    with pytest.raises(paired.InputError):
        cache_loader(
            (cache_path,),
            pair_name="apriori_k13",
            run_id="run-1",
            source_sha256="a" * 64,
            selection_end_draw_id="115000011",
        )
