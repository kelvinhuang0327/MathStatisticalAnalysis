from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from tools.msa_holdout_candidate_selector import select_candidates

from lottolab.domain.historical_replay import ReplayBehavior

_SYNTHETIC_LAYOUT_IDS = (
    "legacy_biglotto__sample_layout",
    "legacy_biglotto__older_layout",
    "legacy_biglotto__full_layout",
    "legacy_biglotto__short_layout",
    "legacy_biglotto__crossing_layout",
    "evolution_engine__candidate_layout",
    "legacy_biglotto__warmup_layout",
    "legacy_biglotto__missing_layout",
    "z_tie_layout",
    "b_tie_layout",
    "a_tie_layout",
    "top_gain_layout",
    "legacy_biglotto__strict_layout",
)


def _row(
    strategy_id: str,
    targets: list[str],
    *,
    structural_gain: float = 0.1,
    successes: int = 80,
    evaluated: int | None = None,
    missing: int = 0,
    warmup: int | None = 0,
    registered: bool = True,
    ticket_count: int = 10,
    version: str = "v1+layout_v1",
    unknown: int = 0,
    failed_count: int = 0,
    not_eligible_count: int = 0,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "strategy_id": strategy_id,
        "strategy_name": strategy_id,
        "strategy_version": version,
        "target_ids": targets,
        "registered": registered,
        "ranking_exclusion_reason": None,
        "ticket_count": ticket_count,
        "structural_gain": structural_gain,
        "successes": successes,
        "evaluated": len(targets) if evaluated is None else evaluated,
        "missing": missing,
        "unknown": unknown,
        "failed_count": failed_count,
        "not_eligible_count": not_eligible_count,
    }
    if warmup is not None:
        row["warmup_excluded_count"] = warmup
    return row


def _write_inputs(
    tmp_path: Path,
    rows: list[dict[str, Any]],
    *,
    selection_end: int,
) -> tuple[Path, Path]:
    snapshot = tmp_path / "snapshot.json"
    boundaries = tmp_path / "boundaries.json"
    snapshot.write_text(json.dumps({"rankings": {"BIG_LOTTO/FULL": rows}}), encoding="utf-8")
    boundaries.write_text(
        json.dumps({"BIG_LOTTO": {"selection_end": str(selection_end)}}), encoding="utf-8"
    )
    return snapshot, boundaries


def _static_layout_bindings(_lottery: str) -> dict[tuple[str, str | None], Any]:
    return {
        (strategy_id, "v1+layout_v1"): SimpleNamespace(
            strategy=SimpleNamespace(
                behavior=ReplayBehavior.DETERMINISTIC,
                native_ticket_count=10,
            )
        )
        for strategy_id in _SYNTHETIC_LAYOUT_IDS
    }


@pytest.fixture(autouse=True)
def fake_static_inventory(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "tools.msa_holdout_candidate_selector._static_layout_bindings",
        _static_layout_bindings,
    )


def _select(
    snapshot: Path,
    boundaries: Path,
    *,
    expected_selection_count: int | None = None,
) -> dict[str, Any]:
    return select_candidates(
        snapshot,
        lottery="BIG_LOTTO",
        boundaries_path=boundaries,
        expected_selection_count=expected_selection_count,
    )


def test_boundary_filter_reconstructs_2093_periods_instead_of_2193(tmp_path: Path) -> None:
    selection_end = 115000011
    legal_targets = [str(draw_id) for draw_id in range(113000001, 113002094)]
    crossing_targets = [*legal_targets, *[str(draw_id) for draw_id in range(115000012, 115000112)]]
    full_row = _row("legacy_biglotto__sample_layout", legal_targets)
    crossing_row = _row("legacy_biglotto__older_layout", crossing_targets)
    snapshot, boundaries = _write_inputs(
        tmp_path, [crossing_row, full_row], selection_end=selection_end
    )

    result = _select(snapshot, boundaries, expected_selection_count=2093)

    assert result["rules"]["full_selection_target_count"] == 2093
    assert len(result["rules"]["full_selection_targets"]) == 2093
    crossing = next(
        row for row in result["all_candidates"] if row["strategy_id"].endswith("older_layout")
    )
    assert "target_ids include a draw after selection_end" in crossing["exclusion_reasons"]


def test_excludes_750_period_candidate_and_candidates_crossing_boundary(tmp_path: Path) -> None:
    end = 1000
    full_targets = [str(value) for value in range(1, 1001)]
    short_targets = [str(value) for value in range(251, 1001)]
    crossing_targets = [*full_targets, "1001"]
    snapshot, boundaries = _write_inputs(
        tmp_path,
        [
            _row("legacy_biglotto__full_layout", full_targets),
            _row("legacy_biglotto__short_layout", short_targets),
            _row("legacy_biglotto__crossing_layout", crossing_targets),
        ],
        selection_end=end,
    )

    result = _select(snapshot, boundaries, expected_selection_count=1000)

    short = next(
        row for row in result["all_candidates"] if row["strategy_id"].endswith("short_layout")
    )
    crossing = next(
        row for row in result["all_candidates"] if row["strategy_id"].endswith("crossing_layout")
    )
    assert not short["eligible"]
    assert (
        "target_ids do not cover full selection scope (750 vs 1000 periods)"
        in short["exclusion_reasons"]
    )
    assert not crossing["eligible"]
    assert "target_ids include a draw after selection_end" in crossing["exclusion_reasons"]


def test_evolution_engine_is_excluded_and_empty_selection_is_explicit(tmp_path: Path) -> None:
    targets = [str(value) for value in range(1, 11)]
    snapshot, boundaries = _write_inputs(
        tmp_path,
        [_row("evolution_engine__candidate_layout", targets)],
        selection_end=10,
    )

    result = _select(snapshot, boundaries)

    assert result["eligible_count"] == 0
    assert result["selected_candidate"] is None
    assert result["candidate_sort_status"].startswith("not applied")
    candidate = result["all_candidates"][0]
    assert not candidate["eligible"]
    assert "evolution_engine is excluded by preregistered rule" in candidate["exclusion_reasons"]


def test_warmup_may_be_explicit_but_missing_periods_never_pass(tmp_path: Path) -> None:
    targets = [str(value) for value in range(1, 11)]
    warmup = _row("legacy_biglotto__warmup_layout", targets, evaluated=8, warmup=2, successes=7)
    missing = _row(
        "legacy_biglotto__missing_layout",
        targets,
        evaluated=8,
        warmup=2,
        missing=1,
        successes=7,
    )
    snapshot, boundaries = _write_inputs(tmp_path, [warmup, missing], selection_end=10)

    result = _select(snapshot, boundaries)

    by_id = {row["strategy_id"]: row for row in result["all_candidates"]}
    assert by_id["legacy_biglotto__warmup_layout"]["eligible"] is True
    assert (
        "missing period count is 1" in by_id["legacy_biglotto__missing_layout"]["exclusion_reasons"]
    )


def test_order_is_structural_gain_then_selection_rate_then_id(tmp_path: Path) -> None:
    targets = [str(value) for value in range(1, 11)]
    rows = [
        _row("z_tie_layout", targets, structural_gain=0.2, successes=8),
        _row("b_tie_layout", targets, structural_gain=0.2, successes=9),
        _row("a_tie_layout", targets, structural_gain=0.2, successes=9),
        _row("top_gain_layout", targets, structural_gain=0.3, successes=1),
    ]
    snapshot, boundaries = _write_inputs(tmp_path, rows, selection_end=10)
    result = _select(snapshot, boundaries)

    assert [row["strategy_id"] for row in result["eligible_candidates_in_rank_order"]] == [
        "top_gain_layout",
        "a_tie_layout",
        "b_tie_layout",
        "z_tie_layout",
    ]


@pytest.mark.parametrize(
    ("rows", "message"),
    [
        ([], "rows are missing or empty"),
        (
            [
                _row("a_layout", ["1", "2"]),
                _row("b_layout", ["1", "3"]),
            ],
            "maximum legal selection target sets disagree",
        ),
    ],
)
def test_missing_or_conflicting_maximum_scope_fails_closed(
    tmp_path: Path, rows: list[dict[str, Any]], message: str
) -> None:
    snapshot, boundaries = _write_inputs(tmp_path, rows, selection_end=10)

    with pytest.raises(ValueError, match=message):
        _select(snapshot, boundaries)


def test_missing_separate_warmup_keeps_strict_scope_equality(tmp_path: Path) -> None:
    targets = [str(value) for value in range(1, 11)]
    row = _row("legacy_biglotto__strict_layout", targets, evaluated=9, warmup=None, successes=8)
    snapshot, boundaries = _write_inputs(tmp_path, [row], selection_end=10)

    result = _select(snapshot, boundaries)

    assert any(
        "warmup is not separately reported" in reason
        for reason in result["all_candidates"][0]["exclusion_reasons"]
    )
