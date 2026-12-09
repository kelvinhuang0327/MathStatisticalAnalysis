"""Standalone G4 checks. Inputs must come from trusted, independently kept records.

The success event is the official BIG_LOTTO any-prize event. Exact fair-draw
probabilities are conditional on the supplied portfolios; the one-sided test
assumes independent fair draws and all portfolios fixed before any holdout outcome.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import re
from collections.abc import Mapping, Sequence
from datetime import date
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from typing import Any, cast

from lottolab.research.b649_official_any_prize_exact import evaluate_portfolio

ROOT = Path(__file__).resolve().parents[4]
BOUNDARIES = ROOT / "config/holdout_boundaries.json"
LEGACY = ROOT / "config/holdout_legacy_strategies.json"
CUTOVER = date(2026, 12, 9)


def _draw_id(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"\d{9}", value):
        raise ValueError("draw_id must be a nine-digit string")
    return value


def _successor(left: str, right: str, year_ends: Mapping[str, str]) -> bool:
    if left[:3] == right[:3]:
        return int(right[3:]) == int(left[3:]) + 1
    return (
        int(right[:3]) == int(left[:3]) + 1
        and right[3:] == "000001"
        and year_ends.get(left[:3]) == left
    )


def load_boundaries(path: Path = BOUNDARIES) -> dict[str, Any]:
    raw: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("boundary lotteries invalid")
    data = cast(dict[str, Any], raw)
    if set(data) != {"BIG_LOTTO", "DAILY_539", "POWER_LOTTO"}:
        raise ValueError("boundary lotteries invalid")
    for raw_boundary in data.values():
        if not isinstance(raw_boundary, dict):
            raise ValueError("invalid boundary")
        boundary = cast(dict[str, Any], raw_boundary)
        ids = boundary.get("holdout_draw_ids")
        year_ends = boundary.get("year_end_ids")
        if not isinstance(ids, list) or not isinstance(year_ends, dict):
            raise ValueError("holdout must have 100 draws and year-end data")
        if len(cast(list[Any], ids)) != 100:
            raise ValueError("holdout must have 100 draws and year-end data")
        ordered = [
            _draw_id(boundary.get("selection_end")),
            *(_draw_id(x) for x in cast(list[Any], ids)),
        ]
        ends = cast(dict[str, str], year_ends)
        if any(not _successor(a, b, ends) for a, b in itertools.pairwise(ordered)):
            raise ValueError("boundary must be contiguous, oldest first, after selection end")
        if (
            boundary.get("pinned_date") != "2026-12-09"
            or boundary.get("renew_at_checks") != 10
            or boundary.get("renew_after_years") != 1
        ):
            raise ValueError("invalid pinned date or renewal policy")
    return data


def visible_history(lottery: str, draws: Sequence[str], mode: str) -> list[str]:
    """Return only pre-holdout draws in experiment mode; explicit later requests fail.

    Pass only the requested draw IDs, not an unfiltered whole source. Promotion
    access is intentionally separate from this experiment-only entry point.
    """
    if mode != "experiment":
        raise ValueError("only experiment mode is supported")
    bounds = load_boundaries()
    if lottery not in bounds:
        raise ValueError("unknown lottery")
    end = int(bounds[lottery]["selection_end"])
    result = [_draw_id(draw) for draw in draws]
    if any(int(draw) > end for draw in result):
        raise ValueError("requested draw exceeds selection end")
    return result


def poisson_binomial_tail(probabilities: Sequence[Fraction], successes: int) -> Fraction:
    """Exact P[X >= successes], using rational dynamic programming."""
    if type(successes) is not int or not 0 <= successes <= len(probabilities):
        raise ValueError("invalid observed success count")
    dist = [Fraction(1)]
    for probability in probabilities:
        if not 0 <= probability <= 1:
            raise ValueError("probabilities must be fractions in [0,1]")
        nxt = [Fraction(0)] * (len(dist) + 1)
        for i, mass in enumerate(dist):
            nxt[i] += mass * (1 - probability)
            nxt[i + 1] += mass * probability
        dist = nxt
    return sum(dist[successes:], Fraction(0))


@lru_cache(maxsize=128)
def portfolio_probability(portfolio: tuple[tuple[int, ...], ...]) -> Fraction:
    return evaluate_portfolio(portfolio).official_any_prize


def _numbers(value: object) -> tuple[int, ...]:
    if not isinstance(value, list):
        raise ValueError("invalid six-number set")
    numbers = cast(list[Any], value)
    if (
        len(numbers) != 6
        or any(type(x) is not int or not 1 <= x <= 49 for x in numbers)
        or len(set(numbers)) != 6
    ):
        raise ValueError("invalid six-number set")
    return tuple(sorted(cast(list[int], numbers)))


def _tickets(value: object) -> tuple[tuple[int, ...], ...]:
    if not isinstance(value, list) or not value:
        raise ValueError("tickets must be a nonempty list")
    return tuple(sorted(_numbers(ticket) for ticket in cast(list[object], value)))


def validate_inputs(
    strategy: str,
    registration_date: str,
    source: Mapping[str, Any],
    tickets: Sequence[Mapping[str, Any]],
    draws: Sequence[Mapping[str, Any]],
    *,
    today: date,
    completed_checks: int,
) -> tuple[dict[str, Any], list[tuple[tuple[int, ...], ...]], list[bool]]:
    if not strategy.strip():
        raise ValueError("strategy required")
    if type(completed_checks) is not int or completed_checks < 0:
        raise ValueError("invalid completed check count")
    b = load_boundaries()["BIG_LOTTO"]
    if completed_checks >= b["renew_at_checks"] or today >= date(2027, 12, 9):
        raise ValueError("需換新")
    if today < CUTOVER:
        raise ValueError("date before cutover")
    try:
        registered = date.fromisoformat(registration_date)
    except (TypeError, ValueError) as exc:
        raise ValueError("valid registration date required") from exc
    legacy: Any = json.loads(LEGACY.read_text(encoding="utf-8"))
    if registered < CUTOVER or strategy in legacy["strategies"]["BIG_LOTTO"]:
        raise ValueError("舊策略只看前瞻追蹤")
    if registered > today:
        raise ValueError("registration date is in the future")
    if (
        not isinstance(source.get("git_commit"), str)
        or not re.fullmatch(r"[0-9a-fA-F]{40}", source["git_commit"])
        or not isinstance(source.get("parameters"), dict)
        or not source["parameters"]
        or type(source.get("seed")) is not int
    ):
        raise ValueError("source requires full git commit, parameters, and integer seed")
    expected: list[str] = b["holdout_draw_ids"]
    if len(tickets) != 100 or [_draw_id(row.get("draw_id")) for row in tickets] != expected:
        raise ValueError("ticket file must cover exactly the 100 holdout draws in order")
    if len(draws) != 100 or [_draw_id(row.get("draw_id")) for row in draws] != expected:
        raise ValueError("draw file must cover exactly the 100 holdout draws in order")
    portfolios = [_tickets(row.get("tickets")) for row in tickets]
    outcomes: list[bool] = []
    for row, portfolio in zip(draws, portfolios, strict=True):
        main = _numbers(row.get("main_numbers"))
        special = row.get("special_number")
        if type(special) is not int or not 1 <= special <= 49 or special in main:
            raise ValueError("invalid draw outcome")
        main_set = set(main)
        outcomes.append(
            any(
                (hits := len(main_set.intersection(t))) >= 3 or (hits == 2 and special in t)
                for t in portfolio
            )
        )
    return b, portfolios, outcomes


def check_promotion(
    strategy: str,
    registration_date: str,
    source: Mapping[str, Any],
    tickets: Sequence[Mapping[str, Any]],
    draws: Sequence[Mapping[str, Any]],
    *,
    today: date,
    completed_checks: int,
) -> dict[str, Any]:
    b, portfolios, outcomes = validate_inputs(
        strategy,
        registration_date,
        source,
        tickets,
        draws,
        today=today,
        completed_checks=completed_checks,
    )
    probs = [portfolio_probability(p) for p in portfolios]
    pvalue = poisson_binomial_tail(probs, sum(outcomes))
    k = completed_checks + 1
    threshold = Fraction(1, 20 * k)

    def digest(obj: object) -> str:
        return hashlib.sha256(
            json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
        ).hexdigest()

    return {
        "lottery": "BIG_LOTTO",
        "holdout_id": b["pinned_date"],
        "k": k,
        "strategy": strategy,
        "registration_date": registration_date,
        "source": dict(source),
        "checked_on": today.isoformat(),
        "success_definition": "official_any_prize",
        "successes": sum(outcomes),
        "draw_count": len(outcomes),
        "p_value": float(pvalue),
        "p_value_exact": f"{pvalue.numerator}/{pvalue.denominator}",
        "threshold": float(threshold),
        "passed": pvalue < threshold,
        "status": "未在保留期被推翻\uff08前瞻追蹤中\uff09" if pvalue < threshold else "晉升未通過",
        "ticket_sha256": digest(tickets),
        "draw_sha256": digest(draws),
        "probabilities": [f"{p.numerator}/{p.denominator}" for p in probs],
    }
