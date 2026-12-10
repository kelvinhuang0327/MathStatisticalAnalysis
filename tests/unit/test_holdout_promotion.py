from __future__ import annotations

import importlib.util
import itertools
import json
import subprocess
import sys
from datetime import date
from fractions import Fraction
from math import prod
from pathlib import Path
from typing import Any

import pytest

from lottolab.application.holdout import promotion as h
from lottolab.research.b649_official_any_prize_exact import evaluate_portfolio

ROOT = Path(__file__).resolve().parents[2]
TODAY = date(2026, 12, 9)
SOURCE: dict[str, Any] = {"git_commit": "a" * 40, "parameters": {"size": 1}, "seed": 0}


def fake_probability(_portfolio: tuple[tuple[int, ...], ...]) -> Fraction:
    return Fraction(1, 10)


def confirm_yes(_prompt: str) -> str:
    return "y"


def confirm_no(_prompt: str) -> str:
    return "n"


def samples(win: bool = False) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    ids = h.load_boundaries()["BIG_LOTTO"]["holdout_draw_ids"]
    tickets = [{"draw_id": d, "tickets": [[1, 2, 3, 4, 5, 6]]} for d in ids]
    main = [1, 2, 3, 4, 5, 6] if win else [10, 11, 12, 13, 14, 15]
    draws = [{"draw_id": d, "main_numbers": main, "special_number": 20} for d in ids]
    return tickets, draws


def test_poisson_binomial_brute_force() -> None:
    for n in range(1, 13):
        ps = [Fraction((i % 4) + 1, 5) for i in range(n)]
        for k in range(n + 1):
            brute = sum(
                (
                    prod(
                        (p if bit else 1 - p for p, bit in zip(ps, bits, strict=True)),
                        start=Fraction(1),
                    )
                    for bits in itertools.product((0, 1), repeat=n)
                    if sum(bits) >= k
                ),
                Fraction(0),
            )
            assert h.poisson_binomial_tail(ps, k) == brute


@pytest.mark.parametrize(
    "portfolio",
    [
        ((1, 2, 3, 4, 5, 6),),
        ((1, 2, 3, 4, 5, 6), (1, 2, 3, 7, 8, 9)),
        ((1, 2, 3, 4, 5, 6), (7, 8, 9, 10, 11, 12)),
    ],
)
def test_exact_probability_matches_existing(portfolio: tuple[tuple[int, ...], ...]) -> None:
    assert h.portfolio_probability(portfolio) == evaluate_portfolio(portfolio).official_any_prize


def test_boundaries_validate_and_hide_holdout(tmp_path: Path) -> None:
    bounds = h.load_boundaries()
    for lottery, b in bounds.items():
        assert len(b["holdout_draw_ids"]) == 100
        assert h.visible_history(lottery, [b["selection_end"]], h.DrawReadMode.EXPERIMENT) == [
            b["selection_end"]
        ]
        for draw in b["holdout_draw_ids"]:
            with pytest.raises(ValueError, match="selection end"):
                h.visible_history(lottery, [draw], h.DrawReadMode.EXPERIMENT)
    for change in ("missing", "reverse", "gap", "end", "year_end"):
        obj = json.loads(json.dumps(bounds))
        b = obj["POWER_LOTTO"]
        if change == "missing":
            b["holdout_draw_ids"].pop()
        if change == "reverse":
            b["holdout_draw_ids"].reverse()
        if change == "gap":
            b["holdout_draw_ids"][10] = b["holdout_draw_ids"][11]
        if change == "end":
            b["selection_end"] = "114000064"
        if change == "year_end":
            b["year_end_ids"] = {}
        path = tmp_path / "bounds.json"
        path.write_text(json.dumps(obj))
        with pytest.raises(ValueError):
            h.load_boundaries(path)


def test_rejections_and_renewal() -> None:
    tickets, draws = samples()

    def validate(
        strategy: str = "new_strategy",
        registered: str = "2026-12-09",
        source: dict[str, Any] = SOURCE,
        ts: list[dict[str, Any]] = tickets,
        k: int = 0,
        today: date = TODAY,
    ) -> None:
        h.validate_inputs(strategy, registered, source, ts, draws, today=today, completed_checks=k)

    with pytest.raises(ValueError, match="舊策略只看前瞻追蹤"):
        validate(registered="2026-12-08")
    legacy = json.loads(h.LEGACY.read_text())["strategies"]["BIG_LOTTO"][0]
    with pytest.raises(ValueError, match="舊策略只看前瞻追蹤"):
        validate(strategy=legacy)
    with pytest.raises(ValueError, match="100 holdout"):
        validate(ts=tickets[:-1])
    with pytest.raises(ValueError, match="source requires"):
        validate(source={"seed": 0})
    with pytest.raises(ValueError, match="需換新"):
        validate(k=10)
    with pytest.raises(ValueError, match="需換新"):
        validate(today=date(2027, 12, 9))


def test_pass_fail_and_k(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(h, "portfolio_probability", fake_probability)
    for n, win in enumerate((True, False, False)):
        tickets, draws = samples(win)
        record = h.check_promotion(
            "new_strategy", "2026-12-09", SOURCE, tickets, draws, today=TODAY, completed_checks=n
        )
        assert record["k"] == n + 1
        assert record["threshold"] == float(Fraction(1, 20 * (n + 1)))
        assert record["passed"] == win
        assert record["status"] == (
            "未在保留期被推翻\uff08前瞻追蹤中\uff09" if win else "晉升未通過"
        )


def test_noninteractive_rejected(tmp_path: Path) -> None:
    path = tmp_path / "no_log"
    run = subprocess.run(
        [
            sys.executable,
            str(ROOT / "tools/msa_promote.py"),
            "--strategy",
            "new",
            "--registration-date",
            "2026-12-09",
            "--source",
            "none",
            "--tickets",
            "none",
            "--draws",
            "none",
            "--log",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    assert run.returncode == 2 and "需要互動終端" in run.stderr
    assert not path.exists()


def test_cli_append_and_confirmation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spec = importlib.util.spec_from_file_location("msa_promote", ROOT / "tools/msa_promote.py")
    assert spec and spec.loader
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)

    class FixedDate(date):
        @classmethod
        def today(cls) -> date:
            return TODAY

    monkeypatch.setattr(cli, "date", FixedDate)
    monkeypatch.setattr(h, "portfolio_probability", fake_probability)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", confirm_yes)
    source = tmp_path / "source.json"
    source.write_text(json.dumps(SOURCE))
    tickets_path = tmp_path / "tickets.jsonl"
    draws_path = tmp_path / "draws.jsonl"
    log = tmp_path / "log.jsonl"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "msa_promote",
            "--strategy",
            "new",
            "--registration-date",
            "2026-12-09",
            "--source",
            str(source),
            "--tickets",
            str(tickets_path),
            "--draws",
            str(draws_path),
            "--log",
            str(log),
        ],
    )
    original = ""
    for win in (True, False):
        tickets, draws = samples(win)
        tickets_path.write_text("".join(json.dumps(row) + "\n" for row in tickets))
        draws_path.write_text("".join(json.dumps(row) + "\n" for row in draws))
        assert cli.main() == 0
        current = log.read_text()
        assert current.startswith(original)
        original = current
    rows = [json.loads(line) for line in original.splitlines()]
    assert [(r["k"], r["passed"], r["threshold"]) for r in rows] == [
        (1, True, 0.05),
        (2, False, 0.025),
    ]
    monkeypatch.setattr("builtins.input", confirm_no)
    assert cli.main() == 1
    assert log.read_text() == original
