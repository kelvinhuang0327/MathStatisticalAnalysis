"""Replay today's best-known DAILY_539 layouts for K1-K20 over the R1 selection.

R1 (t539_full_history_layout_backtest_r1) covered only the ten searched counts
K8, K9 and K13-K20 with the frozen R1 catalog. This run covers every K from 1
to 20 with the layout best_known_t539(K) returns now: disjoint tickets for
K1-K7, the stored K10-K12 layouts and the promoted R2 searches. The draw
selection, the reader and the exact tests are R1's, so the two reports line up.

Run with --database PATH and redirect stdout to the research JSON. The primary
family is the twenty full-selection two-sided tests, Holm adjusted together.
Shorter overlapping windows are descriptive.
"""

from __future__ import annotations

import argparse
import json
from fractions import Fraction
from math import comb
from pathlib import Path

from lottolab.application import other_lottery_layout_search
from lottolab.application.holdout.promotion import canonical_sha256
from lottolab.application.other_lottery_layout_search import BestKnown
from lottolab.application.other_lottery_searched_layouts import SEARCHED_T539_LAYOUTS_R2
from lottolab.application.t539_best_layout import exact_t539_success_probability
from lottolab.domain.draws import LotteryType
from lottolab.domain.prize_evaluation import evaluate_lottery_prize
from lottolab.research.other_lottery_layout_historical_backtest_r1 import (
    DrawRecord,
    summarize_dataset,
)
from lottolab.research.t539_full_history_layout_backtest_r1 import (
    exact_binomial,
    holm,
    load_selection,
)

_GAME = LotteryType.DAILY_539
COUNTS = tuple(range(1, 21))
SINGLE = Fraction(sum(comb(5, m) * comb(34, 5 - m) for m in range(2, 6)), comb(39, 5))
# Digest of {K: tickets} for K1-K20 as best_known_t539 returned them on 2026-12-13.
# A catalog change must be a new run, not a silent change to this one.
CATALOG_SHA256 = "755eb872509535ef82ce89edb616e9e4023a364665a29d21e028e03d4572f8b7"

type Ticket = tuple[int, ...]
type Layout = tuple[Ticket, ...]


def best_known_t539(count: int) -> BestKnown[Ticket] | None:
    """The catalog as of this pinned run: later searched catalogs do not apply."""
    return other_lottery_layout_search.best_known_t539(count, SEARCHED_T539_LAYOUTS_R2)


def fixed_layouts() -> dict[int, tuple[Layout, Fraction, str]]:
    """Best-known layout, its exact probability and source for each K, pinned."""
    layouts: dict[int, tuple[Layout, Fraction, str]] = {}
    for count in COUNTS:
        best = best_known_t539(count)
        if best is None or len(best.tickets) != count:
            raise ValueError(f"missing best-known layout at K={count}")
        tickets = tuple(tuple(ticket) for ticket in best.tickets)
        if exact_t539_success_probability(tickets) != best.probability:
            raise ValueError(f"catalog probability mismatch at K={count}")
        layouts[count] = (tickets, best.probability, best.source)
    digest = canonical_sha256(json.loads(json.dumps({str(k): v[0] for k, v in layouts.items()})))
    if digest != CATALOG_SHA256:
        raise ValueError("best-known DAILY_539 catalog differs from the pinned run")
    return layouts


def wins(tickets: Layout, draw: DrawRecord) -> bool:
    """Any of the tickets wins any DAILY_539 prize (two or more main numbers)."""
    return any(
        evaluate_lottery_prize(
            lottery_type=_GAME,
            predicted_main_numbers=ticket,
            predicted_special_number=None,
            winning_main_numbers=draw.main_numbers,
            winning_special_number=None,
        ).is_winner
        for ticket in tickets
    )


def results(
    n: int,
    layouts: dict[int, tuple[Layout, Fraction, str]],
    hits: dict[int, tuple[bool, ...]],
) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    raw: list[Fraction] = []
    for count in COUNTS:
        _, layout, source = layouts[count]
        iid = 1 - (1 - SINGLE) ** count
        successes = sum(hits[count][-n:])
        rate = Fraction(successes, n)
        tails = exact_binomial(successes, n, layout)
        raw.append(tails.two_sided)
        rows.append(
            {
                "K": count,
                "layout_source": source,
                "p_iid": float(iid),
                "p_layout": float(layout),
                "structure_gain": float(layout - iid),
                "success_periods": successes,
                "evaluation_periods": n,
                "actual_success_rate": float(rate),
                "actual_minus_iid": float(rate - iid),
                "prediction_gain": float(rate - layout),
                "p_two_sided": float(tails.two_sided),
                "p_upper": float(tails.upper),
                "p_lower": float(tails.lower),
            }
        )
    for row, adjusted in zip(rows, holm(raw), strict=True):
        row["p_holm"] = float(adjusted)
    return rows


def build_report(database: Path) -> dict[str, object]:
    layouts = fixed_layouts()
    draws, summary = load_selection(database)
    years = [int(d.draw_number[:-6]) for d in draws if d.draw_number.endswith("000001")]
    if (
        draws[0].draw_number != "96000001"
        or years != list(range(96, 116))
        or draws[-1].draw_number != summary["selection_end"]
        or len(draws) < 1500
    ):
        raise ValueError("incomplete DAILY_539 history for the R1 windows")
    hits = {k: tuple(wins(layouts[k][0], draw) for draw in draws) for k in COUNTS}
    return {
        "schema_version": 1,
        "dataset_summary": summary,
        "catalog_sha256": CATALOG_SHA256,
        "p_single_exact": str(SINGLE),
        "p_layout_exact": {str(k): str(layouts[k][1]) for k in COUNTS},
        "success": "At least one of K fixed tickets wins any DAILY_539 prize.",
        "baseline": "1 - (1 - p_single)^K, independent uniform tickets with replacement",
        "inference": "Exact binomial under p_layout, inclusive tails, probability ordering. "
        "Holm adjusts twenty two-sided tests per window. Only full selection is primary.",
        "results_table": results(len(draws), layouts, hits),
        "descriptive_windows": {
            f"last_{n}": {
                "dataset_summary": summarize_dataset(_GAME, draws[-n:]),
                "results_table": results(n, layouts, hits),
            }
            for n in (500, 1500)
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    report = build_report(parser.parse_args().database)
    output = json.dumps(report, indent=2, allow_nan=False) + "\n"
    if len(output.encode("utf-8")) >= 200_000:
        raise ValueError("report must be smaller than 200 KB")
    print(output, end="")


if __name__ == "__main__":
    main()
