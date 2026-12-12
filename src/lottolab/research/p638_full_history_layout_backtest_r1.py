"""Replay frozen Power Lotto portfolios on the R1 experiment selection only.

Run with -m lottolab.research.p638_full_history_layout_backtest_r1 --database
<official db> and redirect stdout to the research JSON. No fitting or search.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import date, timedelta
from enum import Enum, auto
from fractions import Fraction
from math import comb
from pathlib import Path
from typing import Any

from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound, visible_history
from lottolab.application.other_lottery_searched_layouts_r1 import (
    SEARCHED_POWER_LAYOUTS,
    PowerLayout,
)
from lottolab.domain.draws import Draw, LotteryType
from lottolab.domain.prize_evaluation import POWER_LOTTO_PRIZE_RULE_CONTRACT, evaluate_lottery_prize
from lottolab.research.exact_statistics import holm_bonferroni_adjusted
from lottolab.research.other_lottery_layout_historical_backtest_r1 import open_readonly_database
from lottolab.research.p638_k10_k20_layout_search_r1 import layout_probability_parts

_GAME = LotteryType.POWER_LOTTO
_ROOT = Path(__file__).resolve().parents[3]
_SEARCH = "docs/research/p638-k10-k20-layout-search-r1.json"
# The R1 report identifies the catalog by its original path and content digest.
_ORIGINAL_CATALOG = "src/lottolab/application/other_lottery_searched_layouts.py"
_FROZEN_CATALOG = "src/lottolab/application/other_lottery_searched_layouts_r1.py"
_R1_END = 114000065
_WINDOWS = {"last_300": 300, "last_1000": 1000, "full_selection": None}


def _digest(value: object) -> str:
    normalized = json.loads(json.dumps(value))
    data = json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(data.encode()).hexdigest()


def _rate(value: Fraction) -> dict[str, str | float]:
    return {"exact": str(value), "decimal": float(value)}


@dataclass(frozen=True, slots=True)
class Observation:
    draw: Draw
    day: date


def _calendar(end: int) -> dict[int, date]:
    """Monday and Thursday issues, serial reset each January, starting at launch."""
    day = date(2008, 1, 24)
    serial = 0
    expected: dict[int, date] = {}
    while day.year <= end // 1_000_000 + 1911:
        if (day.month, day.day) == (1, 1):
            serial = 0
        if day.weekday() in (0, 3):
            serial += 1
            issue = (day.year - 1911) * 1_000_000 + serial
            expected[issue] = day
            if issue == end:
                return expected
        day += timedelta(days=1)
    raise ValueError("selection end is not a scheduled issue")


def load_selection(database: Path) -> tuple[list[Observation], dict[str, Any]]:
    end = draw_upper_bound(_GAME.value, DrawReadMode.EXPERIMENT)
    if end != _R1_END:
        raise ValueError("R1 requires the original POWER_LOTTO selection end")
    # Shared opener uses mode=ro&immutable=1 and verifies PRAGMA query_only = ON.
    with closing(open_readonly_database(database)) as db:
        before = db.total_changes
        rows = db.execute(
            """
            SELECT draw_number, draw_date, main_numbers_json, special_numbers_json
            FROM draws
            WHERE lottery_type = ?
              AND CAST(draw_number AS INTEGER) <= ?
              AND typeof(draw_number) = 'text' AND length(draw_number) IN (8, 9)
              AND instr(draw_number, char(0)) = 0 AND draw_number NOT GLOB '*[^0-9]*'
              AND substr(draw_number, 1, 1) <> '0'
            """,
            (_GAME.value, end),
        ).fetchall()
        changes = db.total_changes - before

    issues = [str(row["draw_number"]) for row in rows]
    visible_history(_GAME.value, issues, DrawReadMode.EXPERIMENT)
    expected = _calendar(end)
    missing = len(expected.keys() - {int(issue) for issue in issues})
    if len(set(issues)) != len(issues):
        raise ValueError("duplicate POWER_LOTTO issue")
    if missing:
        raise ValueError(f"missing {missing} scheduled POWER_LOTTO issues")

    history: list[Observation] = []
    for row, issue in zip(rows, issues, strict=True):
        day = date.fromisoformat(row["draw_date"])
        if expected.get(int(issue)) != day:
            raise ValueError(f"issue/date mismatch at {issue}")
        main: list[int] = json.loads(row["main_numbers_json"])
        special: list[int] = json.loads(row["special_numbers_json"])
        if type(main) is not list or type(special) is not list or len(special) != 1:
            raise ValueError(f"invalid number arrays at {issue}")
        # The domain scorer validates canonical order, unique values and both ranges.
        history.append(Observation(Draw(_GAME, issue, tuple(main), special[0]), day))
    history.sort(key=lambda item: item.draw.sort_key)
    records = [
        {
            "draw_number": item.draw.draw_id,
            "draw_date": item.day.isoformat(),
            "main_numbers": item.draw.numbers,
            "special_number": item.draw.special,
        }
        for item in history
    ]
    return history, {
        "lottery_type": _GAME.value,
        "read_mode": DrawReadMode.EXPERIMENT.value,
        "selection_end": str(end),
        "first_draw_number": history[0].draw.draw_id,
        "first_draw_date": history[0].day.isoformat(),
        "last_draw_number": history[-1].draw.draw_id,
        "last_draw_date": history[-1].day.isoformat(),
        "expected_periods": len(expected),
        "evaluation_periods": len(rows),
        "missing_draws": missing,
        "rows_above_selection_end": sum(int(issue) > end for issue in issues),
        "formal_db_writes": changes,
        "draw_data_sha256": _digest(records),
    }


def _layout_hash(tickets: PowerLayout) -> str:
    return _digest([{"zone1": numbers, "zone2": zone} for numbers, zone in tickets])


def fixed_layouts() -> tuple[dict[int, tuple[PowerLayout, Fraction]], dict[str, str]]:
    raw = (_ROOT / _SEARCH).read_bytes()
    sources = {
        _SEARCH: hashlib.sha256(raw).hexdigest(),
        _ORIGINAL_CATALOG: hashlib.sha256((_ROOT / _FROZEN_CATALOG).read_bytes()).hexdigest(),
    }
    layouts = {k: SEARCHED_POWER_LAYOUTS[k] for k in (8, 9)}
    for row in json.loads(raw)["results"]:
        k = row["K"]
        tickets: PowerLayout = tuple((tuple(t["zone1"]), t["zone2"]) for t in row["tickets"])
        if (
            k in layouts
            or k != len(tickets)
            or row["search"]["draw_data_used_for_selection"] is not False
            or _layout_hash(tickets) != row["layout_sha256"]
        ):
            raise ValueError(f"invalid frozen layout at K={k}")
        layouts[k] = tickets, Fraction(row["p_layout"]["exact"])
    if sorted(layouts) != list(range(8, 21)):
        raise ValueError("expected exactly K=8..20")
    return layouts, sources


class Outcome(Enum):
    MISS = auto()
    MAIN = auto()
    ZONE2_ONLY = auto()


def score_draw(draw: Draw, tickets: PowerLayout) -> Outcome:
    """A main win supersedes any earlier zone-2-dependent win in the same draw."""
    if draw.lottery_type != _GAME or draw.sort_key > _R1_END:
        raise ValueError("outside POWER_LOTTO selection end")
    outcome = Outcome.MISS
    for numbers, zone in tickets:
        result = evaluate_lottery_prize(
            lottery_type=_GAME,
            predicted_main_numbers=numbers,
            predicted_special_number=zone,
            winning_main_numbers=draw.numbers,
            winning_special_number=draw.special,
        )
        if result.is_winner:
            if result.zone1_hits >= 3:
                return Outcome.MAIN
            outcome = Outcome.ZONE2_ONLY
    return outcome


def exact_tails(hits: int, n: int, p: Fraction) -> dict[str, Fraction]:
    """Sum integer binomial weights over a common denominator, including all ties."""
    if not 0 <= hits <= n or n < 1 or not 0 <= p <= 1:
        raise ValueError("invalid binomial parameters")
    a, total = p.as_integer_ratio()
    b = total - a
    observed = comb(n, hits) * a**hits * b ** (n - hits)
    weight = b**n
    lower = upper = two = 0
    for i in range(n + 1):
        if i <= hits:
            lower += weight
        if i >= hits:
            upper += weight
        if weight <= observed:
            two += weight
        # w(i+1)/w(i) = (n-i)/(i+1) * p/(1-p). At p=1 all mass is at n.
        if i < n:
            weight = weight * (n - i) * a // ((i + 1) * b) if b else int(i + 1 == n)
    denominator = total**n
    if lower + upper - observed != denominator:
        raise ArithmeticError("binomial mass did not sum to one")
    return {
        "lower_inclusive": Fraction(lower, denominator),
        "upper_inclusive": Fraction(upper, denominator),
        "two_sided_probability_ordering": Fraction(two, denominator),
    }


def _window(outcomes: Sequence[Outcome], p: Fraction) -> dict[str, Any]:
    main = outcomes.count(Outcome.MAIN)
    added = outcomes.count(Outcome.ZONE2_ONLY)
    hits = main + added
    n = len(outcomes)
    actual = Fraction(hits, n)
    tails = exact_tails(hits, n, p)
    return {
        "success_periods": hits,
        "main_success_periods": main,
        "zone2_increment_periods": added,
        "evaluation_periods": n,
        "actual_success_rate": _rate(actual),
        "prediction_gain": _rate(actual - p),
        "exact_binomial_p_values": {key: float(value) for key, value in tails.items()},
    }


def _result(
    k: int, tickets: PowerLayout, stored: Fraction, history: Sequence[Observation]
) -> dict[str, Any]:
    # Only use the pure combinatorial calculator, never the search or its data loader.
    parts = layout_probability_parts(tickets)
    if len(tickets) != k or parts.total != stored:
        raise ValueError(f"frozen probability mismatch at K={k}")
    single = layout_probability_parts(tickets[:1])
    iid = 1 - (1 - single.total) ** k
    iid_main = 1 - (1 - single.main_zone_only) ** k
    iid_added = iid - iid_main
    outcomes = [score_draw(item.draw, tickets) for item in history]
    return {
        "K": k,
        "layout_sha256": _layout_hash(tickets),
        "zone2_counts": [sum(z == i for _, z in tickets) for i in range(1, 9)],
        "p_iid": _rate(iid),
        "p_layout": _rate(parts.total),
        "layout_main": _rate(parts.main_zone_only),
        "layout_zone2_increment": _rate(parts.zone2_increment),
        "iid_main": _rate(iid_main),
        "iid_zone2_increment": _rate(iid_added),
        "structure_gain": _rate(parts.total - iid),
        "structure_gain_main": _rate(parts.main_zone_only - iid_main),
        "structure_gain_zone2": _rate(parts.zone2_increment - iid_added),
        "windows": {
            name: _window(outcomes[-size:] if size else outcomes, parts.total)
            for name, size in _WINDOWS.items()
        },
    }


def build_report(database: Path) -> dict[str, Any]:
    layouts, sources = fixed_layouts()
    history, dataset = load_selection(database)
    results = [_result(k, *layouts[k], history) for k in sorted(layouts)]
    windows: dict[str, object] = {}
    for name, size in _WINDOWS.items():
        start = history[-size] if size else history[0]
        windows[name] = {
            "first_draw_number": start.draw.draw_id,
            "first_draw_date": start.day.isoformat(),
            "evaluation_periods": size or len(history),
        }
        rows = [entry["windows"][name] for entry in results]
        adjusted = holm_bonferroni_adjusted(
            [row["exact_binomial_p_values"]["two_sided_probability_ordering"] for row in rows]
        )
        for row, value in zip(rows, adjusted, strict=True):
            row["holm_two_sided_p"] = value
    return {
        "dataset_summary": dataset,
        "source_sha256": sources,
        "prize_rule": POWER_LOTTO_PRIZE_RULE_CONTRACT.schema_version,
        "success": "any prize on at least one fixed ticket, counted once per draw",
        "baseline": "K independent uniform tickets with replacement",
        "holm_family": "13 two-sided tests vs p_layout per window, full_selection primary",
        "windows": windows,
        "results": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    report = build_report(parser.parse_args().database)
    print(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
