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
from typing import Any, Final, Literal, cast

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


def _draw_sequence_key(row: JsonObject) -> tuple[object, ...] | None:
    fingerprint = row.get("ticket_sequence_fingerprint")
    target_ids = row.get("target_ids")
    warmup = row.get("warmup_excluded_count", 0)
    if (
        isinstance(fingerprint, str)
        and isinstance(target_ids, list)
        and type(warmup) is int
        and warmup >= 0
    ):
        ids = cast(list[object], target_ids)
        return ("draws", row.get("ticket_count"), tuple(ids[warmup:]), fingerprint)
    return None


def _sequence_dedup_key(row: JsonObject) -> tuple[object, ...] | None:
    fingerprint = row.get("ticket_sequence_fingerprint")
    if not isinstance(fingerprint, str):
        return None
    group_id = row.get("comparison_group_id")
    if isinstance(group_id, str):
        return ("group", group_id, fingerprint)
    return _draw_sequence_key(row)


def family_verdict(rows: Sequence[JsonObject], alpha: float = FAMILY_ALPHA) -> JsonObject:
    """Summarize every ranked row into one family-level verdict.

    Rows excluded solely for ``CONFIRMED_FUTURE_PARAMETERS`` stay in the Holm/BH
    adjustment family so remaining p-values never shrink, but they are never
    counted as ranked, significant, or ``best``.
    """
    ranked = [
        row for row in rows if row.get("rank") is not None and not row.get("represented_by_run_id")
    ]
    future_unranked = [
        row
        for row in rows
        if row.get("rank") is None
        and row.get("ranking_exclusion_reason") == "CONFIRMED_FUTURE_PARAMETERS"
        and not row.get("represented_by_run_id")
    ]
    layout_above_random = 0
    for row in ranked:
        exact = _number(row.get("exact_expectation"))
        baseline = _number(row.get("baseline"))
        if exact is not None and baseline is not None and exact > baseline:
            layout_above_random += 1

    family_rows: list[tuple[JsonObject, bool]] = []
    seen_group_sequences: set[tuple[object, ...]] = set()
    seen_draw_sequences: set[tuple[object, ...]] = set()
    for row in ranked:
        key = _sequence_dedup_key(row)
        if key is not None:
            if key in seen_group_sequences:
                continue
            seen_group_sequences.add(key)
        draw_key = _draw_sequence_key(row)
        if draw_key is not None:
            seen_draw_sequences.add(draw_key)
        family_rows.append((row, True))
    for row in future_unranked:
        key = _sequence_dedup_key(row)
        if key is not None:
            if key in seen_draw_sequences:
                continue
            seen_draw_sequences.add(key)
        family_rows.append((row, False))

    family_tested = [
        (row, is_ranked, p_value)
        for row, is_ranked in family_rows
        if (p_value := _number(row.get("predictive_gain_p_value"))) is not None
    ]
    p_values = [p_value for _, _, p_value in family_tested]
    holm = holm_adjust(p_values)
    bh = benjamini_hochberg_adjust(p_values)
    ranked_tested = [
        (row, p_value, p_holm, p_bh)
        for (row, is_ranked, p_value), p_holm, p_bh in zip(family_tested, holm, bh, strict=True)
        if is_ranked
    ]
    holm_significant = sum(1 for _, _, p_holm, _ in ranked_tested if p_holm < alpha)
    bh_significant = sum(1 for _, _, _, p_bh in ranked_tested if p_bh < alpha)

    best: JsonObject | None = None
    if ranked_tested:
        row, p_value, p_holm, _ = min(
            ranked_tested, key=lambda item: (item[1], str(item[0].get("strategy_id", "")))
        )
        best = {
            "strategy_id": str(row.get("strategy_id", "")),
            "strategy_name": str(row.get("strategy_name", "")),
            "ticket_count": row.get("ticket_count"),
            "predictive_gain": _number(row.get("predictive_gain")),
            "p_value": p_value,
            "p_holm": p_holm,
        }

    verdict: Verdict
    if holm_significant:
        verdict = "PREDICTION_SIGNIFICANT"
    elif layout_above_random:
        verdict = "LAYOUT_ONLY"
    elif ranked_tested:
        verdict = "NO_EDGE"
    else:
        verdict = "NOT_ENOUGH_DATA"

    return {
        "verdict": verdict,
        "alpha": alpha,
        "ranked": len(ranked),
        "layout_above_random": layout_above_random,
        "tested": len(ranked_tested),
        "holm_significant": holm_significant,
        "bh_significant": bh_significant,
        "best": best,
    }
