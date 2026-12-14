"""Replay today's best-known POWER_LOTTO layouts for K1-K9 over the R1 selection.

R1 (p638_full_history_layout_backtest_r1) covered K8-K20 with the frozen R1
catalog. This run covers K1 to K9 with the layout best_known_power(K) returns
now: disjoint tickets with distinct zone numbers for K1-K6 (proven optimal), the
stored K7 layout and the searched K8 and K9 layouts. The draw reader, the prize
scorer and the exact tails are R1's, so the two reports line up at K8.

Run with --database PATH and redirect stdout to the research JSON. The primary
family is the nine full-selection two-sided tests, Holm adjusted together.
The trailing 300 and 1000 draw windows are descriptive.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from fractions import Fraction
from math import comb
from pathlib import Path
from typing import Any

from lottolab.application.holdout.promotion import canonical_sha256
from lottolab.application.other_lottery_layout_search import best_known_power
from lottolab.application.other_lottery_searched_layouts import PowerLayout
from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.domain.draws import Draw
from lottolab.domain.prize_evaluation import POWER_LOTTO_PRIZE_RULE_CONTRACT
from lottolab.research.exact_statistics import holm_bonferroni_adjusted
from lottolab.research.p638_full_history_layout_backtest_r1 import (
    Observation,
    Outcome,
    exact_tails,
    load_selection,
    score_draw,
)

COUNTS = tuple(range(1, 10))
_DRAWS = comb(38, 6)
_SINGLE_MAIN = sum(comb(6, i) * comb(32, 6 - i) for i in range(3, 7))
_SINGLE_ZONE = sum(comb(6, i) * comb(32, 6 - i) for i in range(1, 3))
SINGLE_MAIN = Fraction(_SINGLE_MAIN, _DRAWS)
SINGLE = Fraction(8 * _SINGLE_MAIN + _SINGLE_ZONE, 8 * _DRAWS)
WINDOWS: dict[str, int | None] = {"full_selection": None, "last_1000": 1000, "last_300": 300}
# Digest of {K: tickets} for K1-K9 as best_known_power returned them on this branch.
# A catalog change must be a new run, not a silent change to this one.
CATALOG_SHA256 = "17feac79dfb04cbfb834c7bf8882eddaeac82762cee2e4d92e215b7b075ca998"


def layout_sha256(tickets: PowerLayout) -> str:
    return canonical_sha256([{"zone1": list(numbers), "zone2": zone} for numbers, zone in tickets])


def fixed_layouts() -> dict[int, tuple[PowerLayout, Fraction, str]]:
    """Best-known layout, its exact probability and source for each K, pinned."""
    layouts: dict[int, tuple[PowerLayout, Fraction, str]] = {}
    for count in COUNTS:
        best = best_known_power(count)
        if best is None or len(best.tickets) != count:
            raise ValueError(f"missing best-known layout at K={count}")
        # The prize scorer wants ascending numbers. Ticket order stays as stored.
        tickets: PowerLayout = tuple(
            (tuple(sorted(numbers)), zone) for numbers, zone in best.tickets
        )
        if exact_power_success(tickets) != best.probability:
            raise ValueError(f"catalog probability mismatch at K={count}")
        layouts[count] = (tickets, best.probability, best.source)
    digest = canonical_sha256(
        json.loads(json.dumps({str(k): value[0] for k, value in layouts.items()}))
    )
    if digest != CATALOG_SHA256:
        raise ValueError("best-known POWER_LOTTO catalog differs from the pinned run")
    return layouts


def direct_win(draw: Draw, tickets: PowerLayout) -> bool:
    """Second scorer written from the rule text, used only to cross-check R1's."""
    drawn = set(draw.numbers)
    for numbers, zone in tickets:
        hits = len(drawn.intersection(numbers))
        if hits >= 3 or (hits >= 1 and zone == draw.special):
            return True
    return False


def _rate(value: Fraction) -> dict[str, str | float]:
    return {"exact": str(value), "decimal": float(value)}


def _window(outcomes: Sequence[Outcome], p_layout: Fraction, p_iid: Fraction) -> dict[str, Any]:
    main = outcomes.count(Outcome.MAIN)
    added = outcomes.count(Outcome.ZONE2_ONLY)
    hits = main + added
    n = len(outcomes)
    actual = Fraction(hits, n)
    tails = exact_tails(hits, n, p_layout)
    return {
        "success_periods": hits,
        "main_success_periods": main,
        "zone2_increment_periods": added,
        "evaluation_periods": n,
        "actual_success_rate": float(actual),
        "actual_minus_iid": float(actual - p_iid),
        "prediction_gain": float(actual - p_layout),
        "p_two_sided": float(tails["two_sided_probability_ordering"]),
        "p_upper": float(tails["upper_inclusive"]),
        "p_lower": float(tails["lower_inclusive"]),
    }


def _result(
    count: int,
    layout: tuple[PowerLayout, Fraction, str],
    history: Sequence[Observation],
) -> dict[str, Any]:
    tickets, probability, source = layout
    iid = 1 - (1 - SINGLE) ** count
    outcomes = [score_draw(item.draw, tickets) for item in history]
    if [o is not Outcome.MISS for o in outcomes] != [
        direct_win(item.draw, tickets) for item in history
    ]:
        raise AssertionError(f"scorers disagree at K={count}")
    return {
        "K": count,
        "layout_source": source,
        "layout_sha256": layout_sha256(tickets),
        "zone2_counts": [sum(zone == z for _, zone in tickets) for z in range(1, 9)],
        "p_iid": _rate(iid),
        "p_layout": _rate(probability),
        "structure_gain": _rate(probability - iid),
        "windows": {
            name: _window(outcomes[-size:] if size else outcomes, probability, iid)
            for name, size in WINDOWS.items()
        },
    }


def build_report(database: Path) -> dict[str, Any]:
    layouts = fixed_layouts()
    history, dataset = load_selection(database)
    dataset["holdout_or_later_rows_read"] = dataset["rows_above_selection_end"]
    results = [_result(k, layouts[k], history) for k in COUNTS]
    windows: dict[str, Any] = {}
    for name, size in WINDOWS.items():
        start = history[-size] if size else history[0]
        windows[name] = {
            "first_draw_number": start.draw.draw_id,
            "first_draw_date": start.day.isoformat(),
            "evaluation_periods": size or len(history),
        }
        rows = [entry["windows"][name] for entry in results]
        adjusted = holm_bonferroni_adjusted([row["p_two_sided"] for row in rows])
        for row, value in zip(rows, adjusted, strict=True):
            row["p_holm"] = value
    return {
        "schema_version": 1,
        "dataset_summary": dataset,
        "catalog_sha256": CATALOG_SHA256,
        "prize_rule": POWER_LOTTO_PRIZE_RULE_CONTRACT.schema_version,
        "p_single_exact": str(SINGLE),
        "success": "At least one of K fixed tickets wins any POWER_LOTTO prize, once per draw.",
        "baseline": "1 - (1 - p_single)^K, independent uniform tickets with replacement",
        "inference": "Exact binomial under p_layout, inclusive tails, probability ordering. "
        "Holm adjusts nine two-sided tests per window. Only full_selection is primary.",
        "windows": windows,
        "results": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    report = build_report(parser.parse_args().database)
    output = json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + "\n"
    if len(output.encode("utf-8")) >= 200_000 or "/Users/" in output:
        raise ValueError("report must be small and free of local paths")
    print(output, end="")


if __name__ == "__main__":
    main()
