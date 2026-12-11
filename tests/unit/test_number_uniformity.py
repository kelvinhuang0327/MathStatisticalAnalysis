from __future__ import annotations

import json
import math
import random
from datetime import date, timedelta
from pathlib import Path

import pytest
from tools import msa_number_uniformity as tool

from lottolab.application.number_uniformity import (
    POOLS,
    chi_square_sf,
    chi_square_test,
    holm_minimum,
    kolmogorov_sf,
    ks_uniform,
    uniformity_report,
)

BIG = POOLS["BIG_LOTTO"]
T539 = POOLS["DAILY_539"]


def _even_sf(x: float, degrees: int) -> float:
    half = x / 2
    return math.exp(-half) * sum(half**k / math.factorial(k) for k in range(degrees // 2))


@pytest.mark.parametrize("degrees", [2, 4, 10, 38, 48])
@pytest.mark.parametrize("x", [0.5, 5.0, 38.0, 48.0, 70.0, 120.0])
def test_chi_square_sf_matches_the_closed_form_for_even_degrees(x: float, degrees: int) -> None:
    assert chi_square_sf(x, degrees) == pytest.approx(_even_sf(x, degrees), rel=1e-9, abs=1e-15)


def test_chi_square_sf_one_degree_is_the_normal_tail() -> None:
    for x in (0.1, 1.0, 3.84, 10.0):
        assert chi_square_sf(x, 1) == pytest.approx(math.erfc(math.sqrt(x / 2)), rel=1e-9)
    assert chi_square_sf(0.0, 48) == 1.0


def _history(
    pool_size: int, drawn: int, count: int, seed: int, weights: list[float] | None = None
) -> list[tuple[date, tuple[int, ...]]]:
    rng = random.Random(seed)
    start = date(2004, 1, 1)
    out: list[tuple[date, tuple[int, ...]]] = []
    numbers = list(range(1, pool_size + 1))
    for index in range(count):
        if weights is None:
            draw = rng.sample(numbers, drawn)
        else:
            chosen: set[int] = set()
            while len(chosen) < drawn:
                chosen.add(rng.choices(numbers, weights)[0])
            draw = list(chosen)
        out.append((start + timedelta(days=3 * index), tuple(sorted(draw))))
    return out


def test_rescaled_statistic_is_calibrated_for_draws_without_repeats() -> None:
    statistics = [
        chi_square_test("x", [d for _, d in _history(49, 6, 300, seed)], BIG).statistic
        for seed in range(300)
    ]
    assert sum(statistics) / len(statistics) == pytest.approx(48, rel=0.05)


def test_fair_history_is_not_flagged_and_biased_history_is() -> None:
    fair = uniformity_report(BIG, _history(49, 6, 2000, 1))
    assert not fair.full.deviates
    weights = [3.0 if n <= 5 else 1.0 for n in range(1, 50)]
    biased = uniformity_report(BIG, _history(49, 6, 2000, 2, weights))
    assert biased.full.deviates and biased.deviates
    assert biased.full.most_frequent[0] <= 5


def test_report_groups_segments_and_years() -> None:
    report = uniformity_report(T539, _history(39, 5, 1500, 3), segments=6)
    assert len(report.segments.tests) == 6
    assert sum(test.draws for test in report.segments.tests) == 1500
    assert report.years.tests[0].label == "2004"
    assert all(test.draws >= 50 for test in report.years.tests)
    assert report.segments.expected_below == pytest.approx(0.3)


def test_invalid_inputs_are_refused() -> None:
    with pytest.raises(ValueError):
        chi_square_test("x", [(1, 1, 2, 3, 4)], T539)
    with pytest.raises(ValueError):
        chi_square_test("x", [], T539)
    with pytest.raises(ValueError):
        uniformity_report(T539, _history(39, 5, 5, 4), segments=10)


def test_ks_and_holm() -> None:
    statistic, p_value = ks_uniform([0.1, 0.3, 0.5, 0.7, 0.9])
    assert statistic == pytest.approx(0.1)
    assert p_value > 0.99
    _, low = ks_uniform([0.001, 0.002, 0.003, 0.004, 0.005] * 4)
    assert low < 1e-6
    assert kolmogorov_sf(0.0, 10) == 1.0
    assert holm_minimum([0.01, 0.5, 0.2]) == pytest.approx(0.03)
    assert holm_minimum([]) == 1.0


def test_tool_reports_both_lotteries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    histories = {
        "BIG_LOTTO": _history(49, 6, 1200, 5),
        "DAILY_539": _history(39, 5, 1200, 6),
    }

    def fake_history(_database: Path, lottery: str) -> list[tuple[date, tuple[int, ...]]]:
        return histories[lottery]

    monkeypatch.setattr(tool, "load_history", fake_history)
    database = tmp_path / "copy.db"
    database.write_bytes(b"")
    out = tmp_path / "uniformity.json"
    code = tool.main(["--db", str(database), "--out", str(out)])
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload == json.loads(capsys.readouterr().out)
    assert [r["lottery_type"] for r in payload["reports"]] == ["BIG_LOTTO", "DAILY_539"]
    assert code == (1 if any(r["deviates"] for r in payload["reports"]) else 0)
    assert tool.main(["--db", str(database), "--lottery", "DAILY_539", "--table"]) in (0, 1)
    assert "每號碼卡方" in capsys.readouterr().out


def test_tool_guards(tmp_path: Path) -> None:
    assert tool.main(["--db", str(tmp_path / "missing.db")]) == 2
    with pytest.raises(tool.InputError):
        tool.refuse_protected_output(tmp_path / "data" / "x.json")
    with pytest.raises(tool.InputError):
        tool.refuse_protected_output(tmp_path / "x.csv")
