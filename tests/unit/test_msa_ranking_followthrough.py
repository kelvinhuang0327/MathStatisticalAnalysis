from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from tools import msa_ranking_followthrough as rft


def panel(n: int = 812, m: int = 12) -> rft.Arrays:
    rng = np.random.default_rng(123)
    expected = rng.uniform(0.1, 0.6, n * m)
    return dict(
        draw_ids=np.arange(n) + 101000001,
        cell_draw=np.repeat(np.arange(n), m),
        cell_strategy=np.tile(np.arange(m), n),
        cell_ticket_counts=np.tile(1 + np.arange(m) // 6, n),
        expected_old=expected,
        expected_current=expected,
        cell_successes=rng.random(n * m) < expected,
    )


def test_future_and_target_results_cannot_change_any_earlier_pick() -> None:
    c = panel()
    before = rft.walk(rft.make_groups(c, "DAILY_539"), c["cell_successes"])
    future = c["cell_draw"] >= 790
    c["cell_successes"][future] ^= True
    c["expected_current"][future] = 0.95
    after = rft.walk(rft.make_groups(c, "DAILY_539"), c["cell_successes"])
    assert len(before) == 30
    for key, pairs in before.items():
        assert len(pairs) == 2
        for group, (a, b) in enumerate(zip(pairs, after[key], strict=True)):
            earlier = a.rows <= 790
            assert earlier.any()
            np.testing.assert_array_equal(a.picked[earlier], b.picked[earlier])
            assert np.all(a.picked // 6 == group)
            assert a.rows[0] == (key[0] or 1)


def test_thirty_decompositions_and_period_counts() -> None:
    c = panel()
    pairs = rft.walk(rft.make_groups(c, "DAILY_539"), c["cell_successes"])
    assert len(pairs) == 30
    for key, parts in pairs.items():
        row = rft.summarize(key, parts, np.arange(10, dtype=float), c["draw_ids"])
        assert row["periods"] == 812 - (key[0] or 1)
        assert row["selections"] == row["periods"] * 2 * key[2]
        assert abs(row["delta_pp"] - row["structure_pp"] - row["prediction_pp"]) < 1e-9


def test_history_gaps_cost_change_and_ties() -> None:
    c = panel(53, 5)
    c["cell_ticket_counts"][0] = 2
    c["cell_successes"][:] = False
    c["cell_successes"][-5] = True
    results = rft.walk(rft.make_groups(c, "DAILY_539"), c["cell_successes"])
    pair = results[50, "success", 1][0]
    assert pair.rows.tolist() == [51, 52]
    assert pair.picked.tolist() == [[0], [0]]
    assert pair.baseline.tolist() == [0, 0.2]
    assert pair.selected.tolist() == [0, 1]
    assert results[0, "success", 1][0].rows[0] == 2
    assert not results[100, "success", 1]
    assert rft.statistic(np.zeros(2)) == (0, 0)


@pytest.mark.parametrize(
    ("lottery", "expected"),
    [("BIG_LOTTO", [False, True]), ("DAILY_539", [True, True]), ("POWER_LOTTO", [True, False])],
)
def test_rescore_keeps_target_rule_and_moves_whole_draw(lottery: str, expected: list[bool]) -> None:
    c: rft.Arrays = dict(
        draw_ids=np.array([103000080, 103000081]),
        cell_draw=np.arange(2),
        cell_ticket_counts=np.array([2, 2]),
        ticket_offsets=np.array([0, 2, 4]),
        ticket_masks=np.array([128, 14, 128, 14], np.uint64),
        ticket_specials=np.array([1, 3, 1, 1]),
        draw_main_masks=np.array([6, 6], np.uint64),
        draw_specials=np.array([3, 3]),
    )
    t = rft.Tickets.prepare(lottery, c)
    assert t.score(np.arange(2)).tolist() == expected
    c["draw_main_masks"][0] = 32
    assert t.score(np.array([1, 0])).tolist() == [expected[0], False]


def test_cli_replay_resume_and_reject_bad_evidence(tmp_path: Path) -> None:
    c = panel(9, 6)
    c.update(
        draw_main_masks=np.array([6, 24, 96] * 3, np.uint64),
        draw_specials=np.zeros(9, int),
        ticket_masks=np.tile(np.array([6, 24, 96, 6, 24, 96], np.uint64), 9),
        ticket_specials=np.zeros(54, int),
        ticket_offsets=np.arange(55),
        cell_missing_counts=np.zeros(6, int),
        strategy_ids=np.arange(6),
        cutoff_violations=np.array(0),
        hit_mismatches=np.array(0),
    )
    game = "DAILY_539"
    c["cell_successes"] = rft.Tickets.prepare(game, c).score(np.arange(9))
    db = tmp_path / "test.npz"
    fields: dict[str, Any] = dict(c)
    np.savez(db, lottery=game, allow_pickle=False, **fields)
    output = tmp_path / "out.json"
    args = [
        "--database",
        str(db),
        "--lottery",
        game,
        "--checkpoint",
        str(tmp_path / "run.json"),
        "--json-output",
        str(output),
        "--summary-output",
        str(tmp_path / "report.md"),
    ]
    assert rft.main(args) == 0
    observed = output.read_text()
    report = json.loads(observed)
    assert len(report["rows"]) == 30
    assert len(report["null_max_z"]) == 1000
    assert report["cell_mismatches"] == 0
    assert rft.main(args) == 0
    assert output.read_text() == observed
    with pytest.raises(ValueError, match="checkpoint"):
        rft.main([*args, "--seed", "3"])
    with pytest.raises(ValueError, match="1000"):
        rft.analyze(c, game, 999, 42)
    c["cell_successes"][0] ^= True
    with pytest.raises(ValueError, match="mismatches"):
        rft.analyze(c, game, 1000, 42)
    c["draw_ids"][-1] = 115000103
    with pytest.raises(ValueError, match="cutoff"):
        rft.analyze(c, game, 1000, 42)


def test_verdict_thresholds() -> None:
    assert rft.adjusted_p(np.array([1.0, 2.0, 3.0]), 2.0) == 0.75
    for p, confirmed in ((0.05, 0), (0.2, 0), (0.049, 1)):
        row = dict(metric="structure", delta_pp=0.5, delta_p=p,
                   prediction_pp=0.5, prediction_p=p)
        assert f"{confirmed} 種下一期成功率差通過檢定" in rft.verdict([row], "structure")
        assert "0 種設定" in rft.verdict([row], "prediction")


def test_permutation_scores_subtract_structure_each_period() -> None:
    c = panel(120, 6)
    groups = rft.make_groups(c, "DAILY_539")
    wins = c["cell_successes"]
    parts = rft.walk(groups, wins)[50, "structure", 1]
    delta = rft.paired(parts, "selected") - rft.paired(parts, "baseline")
    structure = rft.paired(parts, "structure")
    score = rft.z_scores(groups, wins)[50, "structure", 1]
    assert score == pytest.approx(rft.statistic(delta - structure)[0], abs=1e-12)
    assert abs(score - rft.statistic(delta)[0]) > 0.1


def test_total_delta_mutation_is_detected(monkeypatch: pytest.MonkeyPatch) -> None:
    def old_scores(groups: list[rft.Group], wins: rft.Bool) -> dict[rft.Key, float]:
        return {
            key: rft.statistic(rft.paired(parts, "selected") - rft.paired(parts, "baseline"))[0]
            for key, parts in rft.walk(groups, wins).items()
            if parts
        }

    monkeypatch.setattr(rft, "z_scores", old_scores)
    with pytest.raises(AssertionError):
        test_permutation_scores_subtract_structure_each_period()


def test_fast_permutation_scores_match_draw_weighted_comparisons() -> None:
    c = panel()
    # Exercise unequal coverage across the two cost groups.
    keep = ~((c["cell_draw"] % 37 == 0) & (c["cell_ticket_counts"] == 2))
    for field in ("cell_draw", "cell_strategy", "cell_ticket_counts", "expected_old",
                  "expected_current", "cell_successes"):
        c[field] = c[field][keep]
    groups = rft.make_groups(c, "DAILY_539")
    comparisons = rft.walk(groups, c["cell_successes"])
    actual = rft.z_scores(groups, c["cell_successes"])
    for key, parts in comparisons.items():
        if parts:
            prediction = (rft.paired(parts, "selected") - rft.paired(parts, "baseline")
                          - rft.paired(parts, "structure"))
            assert actual[key] == pytest.approx(rft.statistic(prediction)[0], abs=1e-9)


def test_holm_adjustment_and_distinct_standard_errors() -> None:
    assert rft.holm([0.01, 0.02, 0.9]) == pytest.approx([0.03, 0.04, 0.9])
    c = panel(120, 6)
    parts = rft.walk(rft.make_groups(c, "DAILY_539"), c["cell_successes"])[50, "structure", 1]
    row = rft.summarize((50, "structure", 1), parts, np.arange(10, dtype=float), c["draw_ids"])
    assert row["prediction_z"] != row["z"]
    assert row["prediction_ci95_pp"] != row["ci95_pp"]


def test_fast_top_five_matches_stable_sort_with_ties_and_missing_values() -> None:
    rng = np.random.default_rng(712)
    for columns in (6, 16, 25, 100):
        scores = rng.integers(-5, 6, (80, columns)).astype(float)
        eligible = rng.random(scores.shape) > 0.2
        eligible[0] = False
        eligible[1, :5] = False
        scores[2, 0] = np.nan
        scores[3, 1] = np.inf
        expected = np.argsort(np.where(eligible, -scores.round(12), np.inf), axis=1, stable=True)
        np.testing.assert_array_equal(rft.top_five(scores, eligible), expected[:, :5])


def test_parallel_permutations_match_serial_seed_order() -> None:
    c = panel(9, 6)
    c.update(
        draw_main_masks=np.array([6, 24, 96] * 3, np.uint64),
        draw_specials=np.zeros(9, int),
        ticket_masks=np.tile(np.array([6, 24, 96, 6, 24, 96], np.uint64), 9),
        ticket_specials=np.zeros(54, int),
        ticket_offsets=np.arange(55),
        cell_missing_counts=np.zeros(6, int),
        strategy_ids=np.arange(6),
        cutoff_violations=np.array(0),
        hit_mismatches=np.array(0),
    )
    tickets = rft.Tickets.prepare("DAILY_539", c)
    groups = rft.make_groups(c, "DAILY_539")
    seed = 20261223
    expected: list[float] = []
    for index in range(32):
        order = np.random.default_rng([seed, index]).permutation(len(c["draw_ids"]))
        scores = rft.z_scores(groups, tickets.score(order))
        expected.append(max(scores.values(), default=0.0))
    np.testing.assert_array_equal(rft.permute(tickets, groups, 32, seed, None), expected)
