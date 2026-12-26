"""One line for the official ranking: does any strategy beat random tickets? (plan task B2)

A page of ranked strategies invites reading the top row as a winner. This
summary answers the family question instead, from fields the ranking already
computes, so it costs nothing extra per request:

* Layout gain is exact: a row whose exact expectation is above the random
  baseline beats random tickets by its ticket layout alone, with no luck and no
  prediction involved.
* Prediction is tested: each distinct verified ticket sequence's one-sided
  p-value is Holm-adjusted across the page, with Benjamini-Hochberg shown as
  the looser view. Unverified sequences remain separate tests.

The bootstrap tests (SPA, MCS, PBO) need the optional ``arch`` package and a
few minutes per run, so they stay in ``tools/msa_spa_stepm.py`` and
``tools/msa_mcs_pbo.py``; this summary is the closed-form counterpart that the
app can show on every load. Display only: ranks are not changed.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Final, Literal

from lottolab.application.win_rate_multiple_comparison import (
    benjamini_hochberg_adjust,
    holm_adjust,
)

type JsonObject = dict[str, Any]
type Verdict = Literal["PREDICTION_SIGNIFICANT", "LAYOUT_ONLY", "NO_EDGE", "NOT_ENOUGH_DATA"]

FAMILY_ALPHA: Final = 0.05


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def family_verdict(rows: Sequence[JsonObject], alpha: float = FAMILY_ALPHA) -> JsonObject:
    """Summarize every ranked row into one family-level verdict."""
    ranked = [
        row for row in rows if row.get("rank") is not None and not row.get("represented_by_run_id")
    ]
    layout_above_random = 0
    for row in ranked:
        exact = _number(row.get("exact_expectation"))
        baseline = _number(row.get("baseline"))
        if exact is not None and baseline is not None and exact > baseline:
            layout_above_random += 1

    tested_rows: list[JsonObject] = []
    seen_sequences: set[tuple[str, str]] = set()
    for row in ranked:
        fingerprint = row.get("ticket_sequence_fingerprint")
        group_id = row.get("comparison_group_id")
        if isinstance(fingerprint, str) and isinstance(group_id, str):
            key = (group_id, fingerprint)
            if key in seen_sequences:
                continue
            seen_sequences.add(key)
        tested_rows.append(row)
    tested = [
        (row, p_value)
        for row in tested_rows
        if (p_value := _number(row.get("predictive_gain_p_value"))) is not None
    ]
    p_values = [p_value for _, p_value in tested]
    holm = holm_adjust(p_values)
    bh = benjamini_hochberg_adjust(p_values)
    holm_significant = sum(1 for value in holm if value < alpha)
    bh_significant = sum(1 for value in bh if value < alpha)

    best: JsonObject | None = None
    if tested:
        index = min(range(len(tested)), key=lambda position: (p_values[position], position))
        row, p_value = tested[index]
        best = {
            "strategy_id": str(row.get("strategy_id", "")),
            "strategy_name": str(row.get("strategy_name", "")),
            "ticket_count": row.get("ticket_count"),
            "predictive_gain": _number(row.get("predictive_gain")),
            "p_value": p_value,
            "p_holm": holm[index],
        }

    verdict: Verdict
    if holm_significant:
        verdict = "PREDICTION_SIGNIFICANT"
    elif layout_above_random:
        verdict = "LAYOUT_ONLY"
    elif tested:
        verdict = "NO_EDGE"
    else:
        verdict = "NOT_ENOUGH_DATA"

    return {
        "verdict": verdict,
        "alpha": alpha,
        "ranked": len(ranked),
        "layout_above_random": layout_above_random,
        "tested": len(tested),
        "holm_significant": holm_significant,
        "bh_significant": bh_significant,
        "best": best,
    }
