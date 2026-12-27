from __future__ import annotations

import itertools
import sys
from pathlib import Path

import numpy as np
import pytest
from tools.msa_number_signal_gate import (
    GateData,
    biased_hit_distribution,
    conservative_empirical_critical,
    holm_adjust,
    load_scores_npz,
    main,
    mask_matrix,
    replay_scores,
    score_statistic,
    validate_cutoffs,
)


@pytest.mark.parametrize(
    ("maximum", "number"),
    [(39, 1), (39, 39), (49, 1), (49, 49), (38, 1), (38, 38)],
)
def test_mask_bit_n_maps_to_lottery_number_n(maximum: int, number: int) -> None:
    selected = mask_matrix(np.asarray([1 << number], dtype=np.uint64), maximum)
    assert np.flatnonzero(selected[0]).tolist() == [number - 1]


def test_bit_zero_is_rejected() -> None:
    with pytest.raises(ValueError, match="bit zero"):
        mask_matrix(np.asarray([1], dtype=np.uint64), 39)


def test_bit_above_pool_is_rejected() -> None:
    with pytest.raises(ValueError, match="outside the pool"):
        mask_matrix(np.asarray([1 << 40], dtype=np.uint64), 39)


@pytest.mark.parametrize("cutoff", [100, 101])
def test_contemporaneous_or_future_cutoff_is_rejected(cutoff: int) -> None:
    with pytest.raises(ValueError, match="precede"):
        validate_cutoffs(np.array([100], dtype=np.int64), np.array([cutoff], dtype=np.int64))


def test_cutoff_vector_must_match_draw_ids() -> None:
    with pytest.raises(ValueError, match="matching vectors"):
        validate_cutoffs(np.array([100, 101], dtype=np.int64), np.array([99], dtype=np.int64))


def test_variance_matches_enumerated_without_replacement() -> None:
    scores = np.array([[0.0, 1.0, 2.0, 4.0]])
    outcomes = np.zeros((6, 4), dtype=np.bool_)
    for row, numbers in enumerate(itertools.combinations(range(4), 2)):
        outcomes[row, list(numbers)] = True
    deviations: list[float] = []
    expected_variance = 0.0
    for row in outcomes:
        observed, expected_variance, _ = score_statistic(scores, row[None, :], 2)
        deviations.append(observed)
    assert np.var(deviations) == pytest.approx(expected_variance)


def test_replay_portfolios_receive_equal_weight_despite_ticket_count() -> None:
    masks = np.asarray([1 << 1] * 10 + [1 << 2], dtype=np.uint64)
    cell_indices = np.asarray([0] * 10 + [1], dtype=np.int32)
    result = replay_scores(
        masks,
        cell_indices,
        np.asarray([0, 0], dtype=np.int32),
        np.asarray([10, 1], dtype=np.int64),
        1,
        3,
    )
    assert result[0, 0] == pytest.approx(result[0, 1])
    assert result[0, 0] - result[0, 2] == pytest.approx(1.0)


def test_random_score_baseline_hit_count_matches_hypergeometric_expectation() -> None:
    support, probabilities = biased_hit_distribution(39, 5, 5, 0.0)
    assert np.dot(support, probabilities) == pytest.approx(25 / 39)


def test_positive_odds_raise_expected_top_k_hits() -> None:
    baseline = biased_hit_distribution(49, 6, 6, 0.0)
    biased = biased_hit_distribution(49, 6, 6, 0.5)
    assert np.dot(biased[0], biased[1]) > np.dot(baseline[0], baseline[1])


def test_holm_adjustment_is_monotone_and_bounded() -> None:
    adjusted = holm_adjust({"a": 0.001, "b": 0.02, "c": 0.04})
    assert adjusted["a"] == pytest.approx(0.003)
    assert adjusted["b"] == pytest.approx(0.04)
    assert adjusted["c"] == pytest.approx(0.04)


def test_empirical_critical_matches_plus_one_p_resolution() -> None:
    null_values = np.arange(10, dtype=np.float64)
    assert conservative_empirical_critical(null_values, 0.2) == 8.0


@pytest.mark.parametrize("cutoff", [100, 101])
def test_npz_rejects_target_period_leakage(tmp_path: Path, cutoff: int) -> None:
    path = tmp_path / "scores.npz"
    np.savez(
        path,
        lottery=np.asarray("DAILY_539"),
        draw_ids=np.asarray([100], dtype=np.int64),
        last_draw_ids=np.asarray([cutoff], dtype=np.int64),
        draw_main_masks=np.asarray([sum(1 << number for number in range(1, 6))], dtype=np.uint64),
        draw_specials=np.asarray([0], dtype=np.int64),
        scores=np.zeros((1, 39), dtype=np.float64),
    )
    with pytest.raises(ValueError, match="cutoff"):
        load_scores_npz(path)


def test_cli_exits_nonzero_for_target_period_leakage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "future-scores.npz"
    np.savez(
        path,
        lottery=np.asarray("DAILY_539"),
        draw_ids=np.asarray([100], dtype=np.int64),
        last_draw_ids=np.asarray([100], dtype=np.int64),
        draw_main_masks=np.asarray([sum(1 << number for number in range(1, 6))], dtype=np.uint64),
        draw_specials=np.asarray([0], dtype=np.int64),
        scores=np.zeros((1, 39), dtype=np.float64),
    )
    monkeypatch.setattr(sys, "argv", ["msa_number_signal_gate.py", "--scores", str(path)])
    assert main() == 2
    assert "cutoff" in capsys.readouterr().err


def test_npz_rejects_scores_with_wrong_number_pool(tmp_path: Path) -> None:
    path = tmp_path / "scores.npz"
    np.savez(
        path,
        lottery=np.asarray("DAILY_539"),
        draw_ids=np.asarray([100], dtype=np.int64),
        last_draw_ids=np.asarray([99], dtype=np.int64),
        draw_main_masks=np.asarray([sum(1 << number for number in range(1, 6))], dtype=np.uint64),
        draw_specials=np.asarray([0], dtype=np.int64),
        scores=np.zeros((1, 38), dtype=np.float64),
    )
    with pytest.raises(ValueError, match="dimensions"):
        load_scores_npz(path)


def test_gate_data_shape_for_unit_fixture() -> None:
    data = GateData(
        lottery="DAILY_539",
        draw_ids=np.asarray([100], dtype=np.int64),
        last_draw_ids=np.asarray([99], dtype=np.int64),
        draw_main_masks=np.asarray([sum(1 << number for number in range(1, 6))], dtype=np.uint64),
        draw_specials=np.asarray([0], dtype=np.int64),
        scores=np.zeros((1, 39), dtype=np.float64),
    )
    assert data.scores.shape == (len(data.draw_ids), 39)
