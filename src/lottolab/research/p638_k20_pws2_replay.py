"""Read-only real-data acceptance for the PWS2 Power Lotto K20 layout (task PWS2).

Replays the previous best-known K20 layout (R3) and the PWS2 layout on the R1
experiment selection, loaded by ``p638_full_history_layout_backtest_r1`` (guarded
read, holdout excluded, read-only immutable SQLite). No fitting or search. Run
on a clone made by ``tools/msa_scratch_clone_guard.py``:

    python -m lottolab.research.p638_k20_pws2_replay --database <clone>
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from fractions import Fraction
from pathlib import Path
from typing import Any

from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.application.power_lotto_searched_layouts_r3 import POWER_LAYOUTS_R3
from lottolab.application.power_lotto_searched_layouts_r5 import POWER_LAYOUTS_R5
from lottolab.domain.draws import Draw
from lottolab.research.p638_full_history_layout_backtest_r1 import (
    Outcome,
    load_selection,
    score_draw,
)

K: int = 20


def _rate(value: Fraction) -> dict[str, str | float]:
    return {"fraction": str(value), "percent": round(float(value) * 100, 6)}


def summarize(draws: Sequence[Draw]) -> dict[str, Any]:
    """Success periods of the R3 and PWS2 K20 layouts on the given draws."""
    if not draws:
        raise ValueError("no draws")
    single = exact_power_success((((1, 2, 3, 4, 5, 6), 1),))
    random = 1 - (1 - single) ** K
    rows: dict[str, Any] = {}
    for name, (layout, exact) in (("r3", POWER_LAYOUTS_R3[K]), ("pws2", POWER_LAYOUTS_R5[K])):
        hits = sum(score_draw(draw, layout) is not Outcome.MISS for draw in draws)
        actual = Fraction(hits, len(draws))
        rows[name] = {
            "success_periods": hits,
            "evaluated_periods": len(draws),
            "success_rate": _rate(actual),
            "exact_expected_rate": _rate(exact),
            "random_baseline_rate": _rate(random),
            "structural_gain_pp": round(float(exact - random) * 100, 6),
            "prediction_gain_pp": round(float(actual - exact) * 100, 6),
        }
    return {
        "ticket_count": K,
        "results": rows,
        "success_period_difference_pws2_minus_r3": rows["pws2"]["success_periods"]
        - rows["r3"]["success_periods"],
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    args = parser.parse_args(argv)
    history, selection = load_selection(args.database)
    report = {"selection": selection, **summarize([item.draw for item in history])}
    print(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
