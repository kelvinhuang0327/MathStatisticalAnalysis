from __future__ import annotations

from fractions import Fraction
from pathlib import Path
from typing import Any, cast

import numpy as np
import pytest
import tools.msa_bhx1_predictive_recheck as recheck

import lottolab.infrastructure.persistence.repositories as repositories
from lottolab.application.holdout.promotion import load_boundaries
from lottolab.application.holdout.read_guard import HoldoutReadError
from lottolab.infrastructure.imports.csv_draws import parse_draw_csv
from lottolab.infrastructure.persistence.draw_schema import (
    DATA_DIRECTORY_ENV,
    resolve_local_data_paths,
)
from lottolab.infrastructure.persistence.repositories import SQLiteDrawDataRepository


def _database(tmp_path: Path) -> Path:
    boundary = cast(dict[str, Any], load_boundaries()["BIG_LOTTO"])
    draws = (
        str(int(boundary["selection_end"]) - 1),
        str(boundary["selection_end"]),
        str(cast(list[str], boundary["holdout_draw_ids"])[0]),
        str(cast(list[str], boundary["deferred_selection_draw_ids"])[0]),
    )
    paths = resolve_local_data_paths(environ={DATA_DIRECTORY_ENV: str(tmp_path / "data")})
    rows = ["lottery_type,draw_number,draw_date,main_numbers,special_numbers,source"]
    for day, draw in enumerate(draws, start=1):
        rows.append(f"BIG_LOTTO,{draw},2026-01-0{day},1|2|3|4|5|6,7,synthetic")
    document = parse_draw_csv("\n".join((*rows, "")), filename="big.csv")
    assert document.is_valid, document.errors
    SQLiteDrawDataRepository(paths).apply_valid_import(document)
    return paths.database


def _unlimited(*_args: object, **_kwargs: object) -> int:
    return 999_999_999


def test_loader_stops_at_selection_end_and_fails_without_sql_cap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    database = _database(tmp_path)
    selection_end = int(cast(dict[str, Any], load_boundaries()["BIG_LOTTO"])["selection_end"])
    draws = recheck.load_selection_draws(database)
    assert [int(d.draw_id) for d in draws] == [selection_end - 1, selection_end]
    monkeypatch.setattr(repositories, "draw_upper_bound", _unlimited)
    with pytest.raises(HoldoutReadError):
        recheck.load_selection_draws(database)


def test_best_case_family_correction_and_tail_probability() -> None:
    holm, bh = recheck.best_case_adjusted([0.001, 0.2], 4)
    assert holm == [0.004, 0.6]
    assert bh == [0.004, 0.4]
    assert recheck.upper_tail_p(np.asarray([0.0, 1.0, 2.0]), 1.0) == 0.75


def test_uniform_placebo_is_calibrated_for_fixed_tickets() -> None:
    draws = [
        recheck.Draw(str(103000081 + i), f"2020-01-{i % 28 + 1:02d}", (1, 2, 3, 4, 5, 6), 7)
        for i in range(400)
    ]
    tickets = ((1, 2, 3, 4, 5, 6), (7, 8, 9, 10, 11, 12))
    expectation = recheck.exact_portfolio_probability(tickets)
    method = recheck.MethodPeriods(
        "m",
        tuple(range(400)),
        (tickets,) * 400,
        (False,) * 400,
        (expectation,) * 400,
        (Fraction(0),) * 400,
    )
    first = recheck.placebo(draws, [method], {"m": 0.0}, simulations=300, seed=5, shuffled=False)
    again = recheck.placebo(draws, [method], {"m": 0.0}, simulations=300, seed=5, shuffled=False)
    assert first == again
    assert abs(first["m"]["null_mean_z"]) < 0.2
    assert 0.8 < first["m"]["null_sd_z"] < 1.2


def test_decision_rules() -> None:
    summaries = {"a": {"p_one_sided": 0.3}, "b": {"p_one_sided": 0.6}}
    assert recheck.decide(summaries, [1.0, 1.0], [0.4, 0.5]) == "B"
    assert recheck.decide(summaries, [0.001, 0.001], [0.001, 0.001]) == "A"
    assert recheck.decide({"a": {"p_one_sided": 0.01}}, [0.5], [0.2]) == "C"
