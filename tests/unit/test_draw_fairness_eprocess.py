from __future__ import annotations

import itertools
import json
import math
import random
from datetime import date, timedelta
from pathlib import Path

import pytest
from tools import msa_draw_fairness as tool

from lottolab.application.draw_fairness_eprocess import (
    log_bet_ratio,
    log_elementary_symmetric,
    monitor,
)


def _history(
    count: int, pool: int, drawn: int, seed: int, favourite: int | None = None
) -> list[tuple[date, tuple[int, ...]]]:
    rng = random.Random(seed)
    start = date(2020, 1, 1)
    draws: list[tuple[date, tuple[int, ...]]] = []
    for index in range(count):
        numbers = rng.sample(range(1, pool + 1), drawn)
        if favourite is not None and favourite not in numbers and rng.random() < 0.3:
            numbers[0] = favourite
        draws.append((start + timedelta(days=3 * index), tuple(sorted(numbers))))
    return draws


def test_elementary_symmetric_matches_brute_force() -> None:
    weights = [0.5, 1.0, 2.0, 3.0, 0.25]
    for k in range(6):
        expected = sum(math.prod(c) for c in itertools.combinations(weights, k))
        log_value = log_elementary_symmetric([math.log(w) for w in weights], k)
        assert math.exp(log_value) == pytest.approx(expected, rel=1e-12)
    with pytest.raises(ValueError):
        log_elementary_symmetric([0.0], 2)


def test_each_bet_pays_exactly_one_on_average_under_fair_draws() -> None:
    counts = [5.0, 0.0, 3.0, 9.0, 1.0, 2.0, 7.0]
    sets = list(itertools.combinations(range(1, 8), 3))
    mean = sum(math.exp(log_bet_ratio(counts, s, 2.0)) for s in sets) / len(sets)
    assert mean == pytest.approx(1.0, rel=1e-12)


@pytest.mark.parametrize(("pool", "drawn"), [(49, 6), (39, 5)])
def test_fair_draws_raise_no_alarm(pool: int, drawn: int) -> None:
    report = monitor(_history(600, pool, drawn, seed=1), pool, drawn)
    assert report.draws == 600
    assert report.alarm is False
    assert report.max_e < 20
    assert len(report.bettors) == 6
    assert [year for year, _ in report.year_end] == list(range(2020, report.last_date.year + 1))


def test_a_favoured_number_raises_the_alarm() -> None:
    report = monitor(_history(600, 49, 6, seed=2, favourite=7), 49, 6)
    assert report.alarm is True
    assert report.first_alarm is not None and report.first_alarm < report.last_date
    assert report.max_e >= 20


def test_monitor_refuses_bad_input() -> None:
    with pytest.raises(ValueError):
        monitor([], 49, 6)
    with pytest.raises(ValueError):
        monitor([(date(2020, 1, 1), (1, 1, 2, 3, 4, 5))], 49, 6)
    with pytest.raises(ValueError):
        monitor([(date(2020, 1, 1), (1, 2, 3, 4, 5, 50))], 49, 6)
    with pytest.raises(ValueError):
        monitor(_history(5, 49, 6, seed=3), 49, 6, alpha=1.5)
    with pytest.raises(ValueError):
        monitor(_history(5, 49, 6, seed=3), 49, 6, windows=[0])


def test_tool_reports_both_lotteries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    database = tmp_path / "copy.db"
    database.write_bytes(b"")

    def fake_history(_database: Path, lottery: str) -> list[tuple[date, tuple[int, ...]]]:
        return _history(300, 49, 6, 4) if lottery == "BIG_LOTTO" else _history(300, 39, 5, 5)

    monkeypatch.setattr(tool, "load_history", fake_history)
    out = tmp_path / "fairness.json"
    assert tool.main(["--db", str(database), "--out", str(out)]) == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload == json.loads(capsys.readouterr().out)
    assert [r["lottery_type"] for r in payload["reports"]] == ["BIG_LOTTO", "DAILY_539"]
    assert payload["reports"][0]["threshold"] == 20.0
    assert tool.main(["--db", str(database), "--lottery", "DAILY_539", "--table"]) == 0
    assert "沒有警報" in capsys.readouterr().out


def test_tool_guards(tmp_path: Path) -> None:
    assert tool.main(["--db", str(tmp_path / "missing.db")]) == 2
    with pytest.raises(tool.InputError):
        tool.refuse_protected_output(tmp_path / "data" / "x.json")
