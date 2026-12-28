from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from lottolab.domain.draws import LotteryType
from lottolab.interfaces.api.replay_backfill import (
    OfficialRankingEligibilitySummary,
    OfficialRankingExclusionCounts,
    OfficialRankingFamilyVerdict,
    OfficialRankingParameterSourceSummary,
    OfficialRankingResponse,
    OfficialRankingRow,
    OfficialRankingSourceParity,
)

OUTPUT = (
    Path(__file__).resolve().parents[1]
    / "frontend/src/api/__fixtures__/official-ranking-pydantic-responses.json"
)
RankingWindow = Literal["FULL", "RECENT_750", "RECENT_300", "RECENT_50"]
PAIRS: list[tuple[LotteryType, RankingWindow]] = [
    (LotteryType.BIG_LOTTO, "FULL"),
    (LotteryType.BIG_LOTTO, "RECENT_50"),
    (LotteryType.BIG_LOTTO, "RECENT_300"),
    (LotteryType.DAILY_539, "FULL"),
    (LotteryType.DAILY_539, "RECENT_50"),
    (LotteryType.POWER_LOTTO, "FULL"),
    (LotteryType.POWER_LOTTO, "RECENT_50"),
]


def row(*, pair: str, excluded: bool) -> OfficialRankingRow:
    if excluded:
        return OfficialRankingRow(
            strategy_id=f"{pair}-excluded",
            strategy_name="Excluded synthetic strategy",
            registered=False,
            strategy_version="v1",
            source_parity=OfficialRankingSourceParity(
                conclusion="NOT_CHECKED",
                compared_periods=None,
                different_periods=None,
                repaired_strategy_id=None,
                repaired_strategy_enabled=None,
            ),
            parameter_source_category="PENDING_AUDIT",
            parameter_lookahead_status="NOT_AUDITED",
            parameter_source_text="參數：尚未稽核",  # noqa: RUF001
            parameter_source_reason="SOURCE_FILE_INVALID_JSON",
            parameter_source_group_id=None,
            execution_version="exec-synthetic-1",
            dataset_identity="dataset-synthetic-1",
            run_id=f"run-{pair}",
            scope_status="UNLINKED",
            missing_target_evidence=0,
            conflicting_target_evidence=0,
            ticket_count=None,
            target_ids=[],
            start_date=None,
            end_date=None,
            successes=0,
            evaluated=0,
            missing=0,
            unknown=1,
            rate=None,
            baseline=None,
            delta=None,
            exact_expectation=None,
            structural_gain=None,
            predictive_gain=None,
            unknown_reason="SOURCE_UNKNOWN",
            rank=None,
            comparison_note="NOT_RANKED",
            ranking_exclusion_reason="SOURCE_UNKNOWN",
        )
    return OfficialRankingRow(
        strategy_id=f"{pair}-included",
        strategy_name="Included synthetic strategy",
        registered=True,
        strategy_version="v1",
        source_parity=OfficialRankingSourceParity(
            conclusion="SAME",
            compared_periods=4,
            different_periods=0,
            repaired_strategy_id=None,
            repaired_strategy_enabled=None,
        ),
        parameter_source_category="SOURCE_UNKNOWN",
        parameter_lookahead_status="UNDETERMINED",
        parameter_source_text="參數：來源不明",  # noqa: RUF001
        parameter_source_reason=None,
        parameter_source_group_id=None,
        execution_version="exec-synthetic-1",
        dataset_identity="dataset-synthetic-1",
        run_id=f"run-{pair}",
        scope_status="MANIFEST",
        missing_target_evidence=0,
        conflicting_target_evidence=0,
        ticket_count=1,
        target_ids=["synthetic-11001", "synthetic-11002", "synthetic-11003", "synthetic-11004"],
        start_date="2026-01-01",
        end_date="2026-01-04",
        successes=2,
        evaluated=4,
        missing=0,
        unknown=0,
        rate=0.5,
        baseline=0.25,
        delta=0.25,
        exact_expectation=0.25,
        structural_gain=0.0,
        predictive_gain=0.25,
        predictive_gain_ci_low=0.1,
        predictive_gain_ci_high=0.4,
        predictive_gain_p_value=0.03,
        predictive_gain_p_holm=0.06,
        predictive_gain_shrunk=0.08,
        minimum_detectable_gain=0.15,
        unknown_reason=None,
        rank=1,
        comparison_group_size=1,
        comparison_note="SINGLE_ROW_GROUP",
        zero_predictive_gain=False,
    )


fixtures: dict[str, object] = {}
for lottery, window in PAIRS:
    pair = f"{lottery.value}|{window}"
    verdict = (
        None
        if pair == "BIG_LOTTO|RECENT_300"
        else OfficialRankingFamilyVerdict(
            verdict="NOT_ENOUGH_DATA",
            alpha=0.05,
            ranked=1,
            layout_above_random=0,
            tested=1,
            holm_significant=0,
            bh_significant=0,
            best=None,
        )
    )
    response = OfficialRankingResponse(
        lottery_type=lottery,
        window=window,
        baseline_policy="UNIFORM_IID_LEGAL_TICKETS_WITH_REPLACEMENT",
        items=[row(pair=pair, excluded=False)],
        eligibility_summary=OfficialRankingEligibilitySummary(
            strategy_versions=2,
            included=1,
            excluded=1,
            excluded_by_reason=OfficialRankingExclusionCounts(
                NO_MANIFEST=0,
                CUTOFF_UNKNOWN=0,
                SOURCE_UNKNOWN=1,
            ),
        ),
        parameter_source_summary=OfficialRankingParameterSourceSummary(
            items_total=1,
            counts_by_category={
                "RULES_OR_MATH": 0,
                "BACKTEST_SELECTED": 0,
                "PORTED_ONLY": 0,
                "SOURCE_UNKNOWN": 1,
                "PENDING_AUDIT": 0,
            },
            counts_by_lookahead_status={
                "CONFIRMED_NO_FUTURE": 0,
                "CONFIRMED_FUTURE": 0,
                "UNDETERMINED": 1,
                "NOT_AUDITED": 0,
            },
            registry_status="READY",
            failure_reason=None,
        ),
        excluded_items=[row(pair=pair, excluded=True)],
        family_verdict=verdict,
    )
    fixtures[pair] = response.model_dump(mode="json")

OUTPUT.write_text(json.dumps(fixtures, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print(f"wrote {OUTPUT} pairs={len(fixtures)} bytes={OUTPUT.stat().st_size}")
