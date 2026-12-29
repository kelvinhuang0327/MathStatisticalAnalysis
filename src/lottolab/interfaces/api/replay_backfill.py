"""Read-only query API for persisted replay backfills.

Offline workers own all prediction and persistence. Every route below performs
bounded, read-only queries against the explicitly configured candidate store.
"""

# pyright: reportUnusedFunction=false

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import stat
import threading
from collections.abc import Callable, Iterator
from contextlib import suppress
from datetime import date
from fractions import Fraction
from pathlib import Path
from typing import Annotated, Literal, cast

from fastapi import APIRouter, FastAPI, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from lottolab.application.holdout.promotion import selection_upper_bound
from lottolab.application.ranking_family_verdict import family_verdict
from lottolab.application.replay_main_three_reference import (
    MAIN_THREE_EVENT,
    main_three_baseline,
    main_three_reference,
)
from lottolab.application.replay_official_ranking import (
    aggregate_ranking,
    ranking_eligibility_summary,
    ranking_exclusion_reason,
)
from lottolab.application.replay_portfolio_qualification import assess_research_portfolio
from lottolab.application.replay_strategy_inventory import load_replay_strategy_inventory
from lottolab.application.replay_uniform_reference import uniform_eight_reference
from lottolab.application.seeded_single_replay import seeded_replay_version
from lottolab.application.strategy_parameter_sources import (
    load_strategy_parameter_sources,
    parameter_lookahead_counts,
    parameter_source_counts,
    source_fields_for_row,
)
from lottolab.application.strategy_source_parity import load_strategy_source_parity
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import (
    ReplayCellStatus,
    SourceHistoryProvenanceStatus,
    parse_source_history_provenance_status,
)
from lottolab.domain.replay_strategy_inventory import (
    ReplayDataStatus,
    ReplayExecutionCapability,
    ReplayLifecycleStatus,
    ReplayStrategyInventoryItem,
)
from lottolab.infrastructure.persistence.official_ranking_result_cache import (
    OfficialRankingResultCache,
    ranking_program_digest,
)
from lottolab.infrastructure.persistence.project_database_paths import (
    canonical_project_root,
    is_project_scratch_database_boundary,
    project_database_environment,
    require_project_database_write_ready,
)
from lottolab.infrastructure.persistence.replay_backfill_store import (
    JsonObject,
    SQLiteBackfillStore,
    canonical_json,
    validate_database_path,
)
from lottolab.infrastructure.persistence.replay_history_coverage import (
    CoverageQueryInterrupted,
    replay_history_coverage,
    replay_history_coverage_summary,
)
from lottolab.infrastructure.persistence.replay_history_default_runs import (
    default_runs,
    strategy_history_counts,
)
from lottolab.infrastructure.persistence.replay_history_selection_end import ReplayHistoryPageStore
from lottolab.interfaces.api.draw_data import ApiValidationErrorResponse
from lottolab.strategies.catalog import production_catalog

_MAX_ID_LENGTH = 200
_PERIODS = {"50": 50, "300": 300, "750": 750, "ALL": None}
COVERAGE_QUERY_TIMEOUT_SECONDS = 30.0
ReplayWindowDrawReader = Callable[[LotteryType, date, date], tuple[tuple[str, str], ...]]
READ_ONLY_PREVIEW_DATABASE_ENV = "LOTTOLAB_REPLAY_BACKFILL_PREVIEW_DB"
_READ_ONLY_PREVIEW_SUFFIXES = ("-wal", "-shm", "-journal")
_official_ranking_cache: OfficialRankingResultCache | None = None
_official_ranking_cache_lock = threading.Lock()


def read_only_preview_store_from_environment() -> SQLiteBackfillStore | None:
    """Load only an explicitly configured, isolated scratch database for preview reads."""
    from lottolab.application.holdout.promotion import DrawReadMode

    configured = os.environ.get(READ_ONLY_PREVIEW_DATABASE_ENV)
    if not configured:
        return None
    raw_path = Path(configured)
    if not raw_path.is_absolute() or ".." in raw_path.parts:
        raise ValueError("read-only preview database must be an absolute path without traversal")
    database = validate_database_path(raw_path).resolve(strict=True)
    root = canonical_project_root()
    if not is_project_scratch_database_boundary(database, root):
        raise ValueError("read-only preview database must be inside project scratch")
    metadata = database.stat()
    if not database.is_file() or metadata.st_nlink != 1 or metadata.st_uid != os.getuid():
        raise ValueError("read-only preview database must be an owner-owned regular file")
    if any(Path(f"{database}{suffix}").exists() for suffix in _READ_ONLY_PREVIEW_SUFFIXES):
        raise ValueError("read-only preview database has an active SQLite sidecar or writer lock")
    holder_path = Path(f"{database}.holder.json")
    holder_metadata = holder_path.lstat()
    if (
        not stat.S_ISREG(holder_metadata.st_mode)
        or holder_metadata.st_nlink != 1
        or holder_metadata.st_uid != os.getuid()
    ):
        raise ValueError("read-only preview holder must be an owner-owned regular file")
    holder_record = _as_json_object(json.loads(holder_path.read_text(encoding="utf-8")))
    lock_identity_record = (
        _as_json_object(holder_record.get("writer_lock_identity"))
        if holder_record is not None
        else None
    )
    if lock_identity_record is None:
        raise ValueError("read-only preview holder lacks writer lock identity")
    device = lock_identity_record.get("device")
    inode = lock_identity_record.get("inode")
    if type(device) is not int or type(inode) is not int or device < 0 or inode < 1:
        raise ValueError("read-only preview holder has invalid writer lock identity")
    lock_path = Path(f"{database}.writer.lock")
    lock_metadata = lock_path.lstat()
    lock_identity = (lock_metadata.st_dev, lock_metadata.st_ino)
    if lock_identity != (device, inode):
        raise ValueError("read-only preview writer lock was replaced after clone creation")
    return SQLiteBackfillStore(
        database,
        read_only=True,
        immutable_read_only=True,
        immutable_lock_identity=lock_identity,
        ranking_read_mode=DrawReadMode.EXPERIMENT,
    )


class ReplayBackfillErrorResponse(BaseModel):
    """Code-only response emitted for query errors handled by the route."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    error_code: str


class OfficialRankingSourceParity(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    conclusion: Literal[
        "SAME",
        "TIE_ONLY",
        "DIFFERENT",
        "UNSEEDED",
        "UNRESOLVED",
        "NO_ORIGINAL",
        "NOT_CHECKED",
        "UNAVAILABLE",
    ]
    compared_periods: int | None
    different_periods: int | None
    repaired_strategy_id: str | None
    repaired_strategy_enabled: bool | None


class OfficialRankingRow(BaseModel):
    strategy_id: str
    strategy_name: str
    registered: bool
    strategy_version: str
    source_parity: OfficialRankingSourceParity
    parameter_source_category: Literal[
        "RULES_OR_MATH", "BACKTEST_SELECTED", "PORTED_ONLY", "SOURCE_UNKNOWN", "PENDING_AUDIT"
    ]
    parameter_lookahead_status: Literal[
        "CONFIRMED_NO_FUTURE", "CONFIRMED_FUTURE", "UNDETERMINED", "NOT_AUDITED"
    ]
    parameter_source_text: str
    parameter_source_reason: str | None
    parameter_source_group_id: str | None
    execution_version: str
    dataset_identity: str
    run_id: str
    scope_status: Literal["MANIFEST", "OUTSIDE_MANIFEST", "UNLINKED", "WINDOW_UNDETERMINED"]
    missing_target_evidence: int
    conflicting_target_evidence: int
    ticket_count: int | None
    target_ids: list[str]
    start_date: str | None
    end_date: str | None
    successes: int
    evaluated: int
    missing: int
    unknown: int
    failed_count: int = Field(default=0, ge=0)
    not_eligible_count: int = Field(default=0, ge=0)
    warmup_excluded_count: int = Field(
        default=0,
        ge=0,
        description="Leading NOT_ELIGIBLE periods excluded from the evaluable rate denominator.",
    )
    rate: float | None
    baseline: float | None
    delta: float | None
    exact_expectation: float | None
    structural_gain: float | None
    predictive_gain: float | None
    structural_parent_id: str | None = Field(
        default=None,
        description="For a structural (_layout) row, the original strategy it rearranges.",
    )
    structural_variant_id: str | None = Field(
        default=None,
        description="For an original row, its structural (_layout) version in this ranking.",
    )
    original_rate: float | None = Field(
        default=None,
        description="For a structural row, the original strategy's win rate in this window.",
    )
    original_evaluated: int | None = Field(
        default=None,
        description="For a structural row, the original strategy's evaluated periods.",
    )
    predictive_gain_ci_low: float | None = Field(
        default=None,
        description="95% exact (Clopper-Pearson) lower bound of the predictive gain. Display only.",
    )
    predictive_gain_ci_high: float | None = Field(
        default=None,
        description="95% exact (Clopper-Pearson) upper bound of the predictive gain. Display only.",
    )
    predictive_gain_p_value: float | None = Field(
        default=None,
        description="Exact one-sided Poisson-binomial p-value of wins above the exact expectation.",
    )
    predictive_gain_p_holm: float | None = Field(
        default=None,
        description="Holm-adjusted p-value within the ranked cohort. Does not change rank.",
    )
    predictive_gain_shrunk: float | None = Field(
        default=None,
        description="Empirical-Bayes shrunk predictive gain in the ranked cohort. Display only.",
    )
    minimum_detectable_gain: float | None = Field(
        default=None,
        description=(
            "Smallest predictive gain these periods detect with 80% power at one-sided 5%. "
            "Display only."
        ),
    )
    merged_into: str | None = Field(
        default=None,
        description="Target strategy when this row is a duplicate alias; such rows are not ranked.",
    )
    zero_predictive_gain: bool = Field(
        default=False,
        description="True when the shrunk predictive gain is zero. Display only.",
    )
    unknown_reason: str | None
    rank: int | None
    comparison_rank: int | None = Field(
        default=None,
        description=(
            "Rank of distinct ticket sequences with the same ticket count and evaluated draws, "
            "across runs. Identical sequences share a rank. Null without a comparison."
        ),
    )
    comparison_group_id: str | None = Field(
        default=None, description="Rows sharing this value were ranked together."
    )
    comparison_group_size: int | None = Field(
        default=None, description="Distinct ticket sequences in the comparison group."
    )
    ticket_sequence_fingerprint: str | None = Field(
        default=None, description="Fingerprint of the complete evaluated ticket sequence."
    )
    same_tickets_as: str | None = Field(
        default=None, description="Another strategy with the same evaluated tickets."
    )
    represented_by_run_id: str | None = Field(
        default=None, description="Run representing this shorter or identical outcome history."
    )
    run_outcome_conflict: bool = Field(
        default=False, description="An overlapping run has an inconsistent period outcome."
    )
    comparison_p_holm: float | None = Field(
        default=None,
        description=(
            "Holm-adjusted p-value across distinct sequences in the comparison group; "
            "missing p-values occupy a slot but remain null. Display only."
        ),
    )
    comparison_note: (
        Literal[
            "NOT_RANKED",
            "SINGLE_ROW_GROUP",
            "DUPLICATE_STRATEGY",
            "DRAW_EVIDENCE_MISMATCH",
            "DRAW_EVIDENCE_UNVERIFIED",
            "TICKET_EVIDENCE_UNVERIFIED",
        ]
        | None
    ) = Field(
        default=None,
        description="Why a row was not compared, or was kept apart from a same-draw row.",
    )
    ranking_exclusion_reason: (
        Literal[
            "NO_MANIFEST",
            "CUTOFF_UNKNOWN",
            "SOURCE_UNKNOWN",
            "CONFIRMED_FUTURE_PARAMETERS",
        ]
        | None
    ) = None


class OfficialRankingRunDiagnostic(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["INVALID_MANIFEST_NO_STRATEGY_IDENTITY"]
    run_id: str
    matrix_reason: str
    successes: Literal[0] = 0
    evaluated: Literal[0] = 0
    denominator: Literal[0] = 0
    rate: None = None
    baseline: None = None
    delta: None = None
    rank: None = None


class OfficialRankingBestTested(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    strategy_id: str
    strategy_name: str
    ticket_count: int | None
    predictive_gain: float | None
    p_value: float
    p_holm: float


class OfficialRankingFamilyVerdict(BaseModel):
    """Does any ranked strategy beat random tickets? Display only; ranks are unchanged."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    verdict: Literal["PREDICTION_SIGNIFICANT", "LAYOUT_ONLY", "NO_EDGE", "NOT_ENOUGH_DATA"]
    alpha: float
    ranked: int = Field(description="Ranked representative rows, including identical tickets.")
    layout_above_random: int = Field(
        description="Ranked rows whose exact expectation is above the random baseline."
    )
    tested: int = Field(
        description="Testable distinct sequences; rows without verified equality remain separate."
    )
    holm_significant: int = Field(
        description="Ticket sequences whose wins beat exact expectation after page-wide Holm."
    )
    bh_significant: int = Field(description="The same after Benjamini-Hochberg (looser).")
    best: OfficialRankingBestTested | None


class OfficialRankingExclusionCounts(BaseModel):
    NO_MANIFEST: int
    CUTOFF_UNKNOWN: int
    SOURCE_UNKNOWN: int
    CONFIRMED_FUTURE_PARAMETERS: int = 0


class OfficialRankingEligibilitySummary(BaseModel):
    strategy_versions: int
    included: int
    excluded: int
    excluded_by_reason: OfficialRankingExclusionCounts


class OfficialRankingParameterSourceSummary(BaseModel):
    items_total: int = Field(ge=0)
    counts_by_category: dict[str, int]
    counts_by_lookahead_status: dict[str, int]
    registry_status: Literal["READY", "FALLBACK"]
    failure_reason: str | None


class OfficialRankingResponse(BaseModel):
    lottery_type: LotteryType
    window: Literal["FULL", "RECENT_750", "RECENT_300", "RECENT_50"]
    baseline_policy: Literal["UNIFORM_IID_LEGAL_TICKETS_WITH_REPLACEMENT"]
    items: list[OfficialRankingRow]
    eligibility_summary: OfficialRankingEligibilitySummary
    parameter_source_summary: OfficialRankingParameterSourceSummary
    excluded_items: list[OfficialRankingRow] | None = None
    run_diagnostics: list[OfficialRankingRunDiagnostic] = Field(
        default_factory=lambda: cast(list[OfficialRankingRunDiagnostic], [])
    )
    family_verdict: OfficialRankingFamilyVerdict | None = None


def _unavailable_source_parity() -> JsonObject:
    return {
        "conclusion": "UNAVAILABLE",
        "compared_periods": None,
        "different_periods": None,
        "repaired_strategy_id": None,
        "repaired_strategy_enabled": None,
    }


def add_source_parity(
    response: JsonObject,
    selected_store: SQLiteBackfillStore,
    lottery_type: str,
) -> JsonObject:
    """Annotate a copied, cached response without changing the ranking cache payload."""
    try:
        registry = load_strategy_source_parity()
    except Exception:
        registry = None

    active_repair_ids: frozenset[str] | None = frozenset()
    if registry is not None:
        repair_ids = frozenset(
            entry.repaired_strategy_id
            for entry in registry.entries.values()
            if entry.lottery_type == lottery_type and entry.repaired_strategy_id is not None
        )
        if repair_ids:
            active_reader = getattr(selected_store, "active_execution_strategy_ids", None)
            if not callable(active_reader):
                active_repair_ids = None
            else:
                try:
                    typed_active_reader = cast(
                        Callable[[str, frozenset[str]], frozenset[str]], active_reader
                    )
                    active_repair_ids = typed_active_reader(lottery_type, repair_ids)
                except Exception:
                    active_repair_ids = None

    def annotate_rows(raw_rows: object) -> list[object]:
        if not isinstance(raw_rows, list):
            return []
        annotated: list[object] = []
        for raw_row in cast(list[object], raw_rows):
            if not isinstance(raw_row, dict):
                annotated.append(raw_row)
                continue
            row = dict(cast(dict[str, object], raw_row))
            if registry is None:
                row["source_parity"] = _unavailable_source_parity()
                annotated.append(row)
                continue
            strategy_id = row.get("strategy_id")
            strategy_version = row.get("strategy_version")
            entry = (
                registry.resolve(lottery_type, strategy_id, strategy_version)
                if isinstance(strategy_id, str) and isinstance(strategy_version, str)
                else None
            )
            if entry is None:
                row["source_parity"] = {
                    "conclusion": "NOT_CHECKED",
                    "compared_periods": None,
                    "different_periods": None,
                    "repaired_strategy_id": None,
                    "repaired_strategy_enabled": None,
                }
            else:
                row["source_parity"] = {
                    "conclusion": entry.conclusion,
                    "compared_periods": entry.compared_periods,
                    "different_periods": entry.different_periods,
                    "repaired_strategy_id": entry.repaired_strategy_id,
                    "repaired_strategy_enabled": (
                        entry.repaired_strategy_id in active_repair_ids
                        if entry.repaired_strategy_id is not None
                        and active_repair_ids is not None
                        else None
                    ),
                }
            annotated.append(row)
        return annotated

    annotated_response = dict(response)
    annotated_response["items"] = annotate_rows(response.get("items"))
    if "excluded_items" in response:
        annotated_response["excluded_items"] = annotate_rows(response.get("excluded_items"))
    return annotated_response


class ReplayBackfillBindingSourceView(BaseModel):
    """Source binding evidence for a strategy."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_kind: str
    source_locator: str


def _empty_replay_backfill_binding_sources() -> list[ReplayBackfillBindingSourceView]:
    return []


class ReplayBackfillHistoryCountsView(BaseModel):
    """Per-status execution and cell counts for one strategy in a run."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    expected_cell_count: int = Field(ge=0)
    persisted_cell_count: int = Field(ge=0)
    saved_prediction_cell_count: int = Field(ge=0)
    saved_ticket_count: int = Field(ge=0)
    pending_cell_count: int = Field(ge=0)
    execution_status_counts: dict[str, int]


class ReplayBackfillStrategyItemView(BaseModel):
    """Replay backfill strategy item with history and status metadata."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    strategy_id: str
    strategy_version: str | None
    display_name: str
    lottery_type: LotteryType
    lifecycle_status: str
    data_status: str
    source_kind: str
    executable: bool
    available_target_count: int | None = Field(default=None, ge=0)
    earliest_target_draw_number: str | None = None
    latest_target_draw_number: str | None = None
    native_ticket_count: int | None = None
    training_status: str
    inventory_lifecycle_status: str | None = None
    inventory_data_status: str | None = None
    inventory_source_kind: str | None = None
    inventory_source_locator: str | None = None
    strategy_source_identity: str | None = None
    reconstructable: bool | None = None
    wrapper_callable: bool | None = None
    backfill_native_binding: bool | None = None
    backfill_native_binding_sources: list[ReplayBackfillBindingSourceView] = Field(
        default_factory=_empty_replay_backfill_binding_sources
    )
    backfill_runnable: bool | None = None
    execution_block_reason: str | None = None
    history_status: str | None = None
    history_statuses: list[str] = Field(default_factory=list)
    history_run_id: str | None = None
    history_scope: str | None = None
    history_source_identity_status: str | None = None
    history_counts: ReplayBackfillHistoryCountsView | None = None
    default_run_id: str | None = None
    default_run_rule: str | None = None


class ReplayBackfillRunSourceView(BaseModel):
    """Source identity metadata for a run."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    identity_status: str | None = None
    source_identity: str | None = None
    source_kind: str | None = None
    source_locator: str | None = None
    source_hash: str | None = None
    artifact_only: bool | None = None


class ReplayBackfillRunListItemView(BaseModel):
    """Compact source summary for one run in the paginated history list."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    lottery_type: str | None = None
    created_at: str
    execution_version: str | None = None
    dataset_identity: str | None = None
    source_identity: str | None = None
    source_kind: str | None = None
    source_locator: str | None = None
    source_hash: str | None = None
    source_count: int = Field(ge=0)
    main_source: ReplayBackfillRunSourceView | None = None
    target_draw_count: int | None = Field(default=None, ge=0)
    expected_cell_count: int
    status: str
    status_counts: dict[str, int] | None = None


class ReplayBackfillRunListResponse(BaseModel):
    """A page from the compact replay run history index."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    items: list[ReplayBackfillRunListItemView]
    total_count: int = Field(ge=0)
    next_cursor: str | None = None


class ReplayBackfillRunScopeView(BaseModel):
    """Run summary and source facts for history scope."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str | None = None
    created_at: str | None = None
    dataset_identity: str | None = None
    execution_version: str | None = None
    source: ReplayBackfillRunSourceView | None = None


class ReplayBackfillHistoryScopeView(BaseModel):
    """Replay run selection rules and snapshot metadata."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    strategy_identity_source: str
    persisted_history_source: str
    run_selection_rule: str
    runs: dict[str, ReplayBackfillRunScopeView]


class ReplayBackfillStrategyHistoryCountsResponse(BaseModel):
    """Exact status counts for one strategy version in one Run."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    lottery_type: LotteryType
    strategy_id: str
    strategy_version: str
    evaluated_target_count: int = Field(ge=0)
    persisted_cell_count: int = Field(ge=0)
    saved_ticket_count: int = Field(ge=0)
    execution_status_counts: dict[str, Annotated[int, Field(ge=0)]]


class ReplayBackfillStrategyPageResponse(BaseModel):
    """Paginated strategy inventory response with run and history scope."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    items: list[ReplayBackfillStrategyItemView]
    total_count: int = Field(ge=0)
    history_scope: ReplayBackfillHistoryScopeView | None = None
    next_cursor: str | None
    strategy_history_counts: ReplayBackfillStrategyHistoryCountsResponse | None = None


class ReplayBackfillStrategyRunItemResponse(BaseModel):
    """Discovery facts for one exact strategy version in one replay run."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    lottery_type: LotteryType
    strategy_id: str
    strategy_version: str
    run_created_at: str
    inventory_present: bool
    associated_cell_count: int = Field(ge=0)
    unique_target_draw_count: int = Field(ge=0)
    execution_identity_count: int = Field(ge=0)
    execution_status_counts: dict[str, Annotated[int, Field(ge=0)]]
    earliest_target_draw_date: str | None
    latest_target_draw_date: str | None


class ReplayBackfillStrategyRunsPageResponse(BaseModel):
    """Paginated strategy-run discovery facts, without cross-run aggregates."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    total_run_version_matches: int = Field(ge=0)
    items: list[ReplayBackfillStrategyRunItemResponse]
    has_more: bool
    limit: int = Field(ge=1, le=250)
    offset: int = Field(ge=0, le=9_007_199_254_740_991)


class ReplayBackfillTicketIdentityView(BaseModel):
    """Identity tuple for a predicted ticket."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    lottery_type: LotteryType
    run_id: str
    target_draw_id: str
    strategy_id: str
    strategy_version: str
    ticket_position: int


class ReplayBackfillPredictedTicketView(BaseModel):
    """Predicted ticket numbers, identity, and hit evaluation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ticket_position: int | None
    main_numbers: list[int] | None
    special_numbers: list[int]
    main_hit_count: int | None
    special_hit: bool | None
    prize_tier: str | None
    ticket_identity: ReplayBackfillTicketIdentityView | None = None


class ReplayBackfillPredictionCutoffView(BaseModel):
    """Training cutoff draw and audit evidence for prediction isolation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: str
    draw_number: str | None = None
    draw_date: str | None = None
    source_identity: str | None = None
    source_locator: str | None = None
    source_hash: str | None = None
    history_draw_count: int | None = None
    reason_code: str | None = None


class ReplayBackfillTrainingView(BaseModel):
    """Training artifact and model version metadata."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    training_status: str
    model_version: str | None = None
    training_cutoff: str | None = None
    training_artifact_id: str | None = None
    training_cutoff_draw_id: str | None = None
    validation_first_draw_id: str | None = None
    validation_last_draw_id: str | None = None
    validation_draw_count: int | None = None


class ReplayBackfillResearchPortfolioDuplicateGroupView(BaseModel):
    """Duplicate main-number combinations and their persisted ticket positions."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    main_numbers: list[int]
    positions: list[int]


class ReplayBackfillResearchPortfolioQualificationView(BaseModel):
    """Evidence-based uniqueness result; import qualification remains separate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["PASS", "FAIL", "UNKNOWN"]
    reason_code: str | None
    duplicate_groups: list[ReplayBackfillResearchPortfolioDuplicateGroupView]
    import_qualification: Literal["NOT_QUALIFIED", "UNKNOWN"]


class ReplayUniformEightReferenceView(BaseModel):
    """A retrospective research metric, separate from historical official prizes."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["SCORABLE", "UNKNOWN"]
    ticket_count: int | None
    any_prize: bool | None


class ReplayMainThreeReferenceView(BaseModel):
    """The explicitly saved K3 research event, separate from official prizes."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    metric_id: Literal["MAIN_HITS_GE_3_ANY_OF_THREE"]
    status: Literal["SCORABLE", "UNKNOWN"]
    success: bool | None
    scorer_version: str | None


class ReplayBackfillPredictionItemView(BaseModel):
    """One draw prediction result with evaluated tickets and audit trails."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    lottery_type: LotteryType
    strategy_id: str
    strategy_version: str
    target_draw_number: str
    target_draw_date: str
    prediction_status: str
    source_history_provenance_status: Literal["VERIFIED", "UNKNOWN", "UNVERIFIED"]
    research_portfolio_qualification: ReplayBackfillResearchPortfolioQualificationView | None = None
    predicted_tickets: list[ReplayBackfillPredictedTicketView]
    actual_main_numbers: list[int]
    actual_special_numbers: list[int]
    source_kind: str
    data_status: str
    training: ReplayBackfillTrainingView
    portfolio_any_prize: bool | None
    uniform_eight_reference: ReplayUniformEightReferenceView | None = None
    research_main_three: ReplayMainThreeReferenceView | None = None
    best_main_hits: int | None
    run_id: str | None = None
    lifecycle_status: str | None = None
    identity_status: str | None = None
    evaluation_status: str | None = None
    prediction_cutoff: ReplayBackfillPredictionCutoffView | None = None
    source_identity: str | None = None
    source_hash: str | None = None
    strategy_fingerprint: str | None = None
    dataset_identity: str | None = None
    history_fingerprint: str | None = None
    engine_version: str | None = None
    execution_version: str | None = None


class ReplayBackfillPredictionPageResponse(BaseModel):
    """Paginated replay backfill predictions response."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str | None
    total_count: int = Field(ge=0)
    items: list[ReplayBackfillPredictionItemView]
    next_cursor: str | None
    selection_end_draw_id: int | None = None
    hidden_after_selection_count: int = Field(default=0, ge=0)


class ReplayUniformEightAggregateView(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    strategy_version: str
    ticket_count: int | None
    scorable_draws: int
    unknown_draws: int
    successes: int
    success_rate_percent: float | None
    unknown_provenance_draws: int
    baseline_kind: Literal["UNIFORM_RANDOM_DISJOINT_K2", "UNIFORM_RANDOM_DISJOINT_K3", "UNKNOWN"]
    baseline_success_rate_percent: float | None
    difference_from_baseline_pp: float | None


class ReplayUniformEightSummaryView(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str | None
    strategy_id: str
    metric_id: Literal["REFERENCE_FIXED_EIGHT_TIER_ANY_PRIZE"]
    groups: list[ReplayUniformEightAggregateView]
    selection_end_draw_id: int | None = None
    hidden_after_selection_count: int = Field(default=0, ge=0)


class ReplayMainThreeAggregateView(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    strategy_version: str
    dataset_identity: str
    execution_version: str
    scorer_version: str | None
    eligible_draws: int = Field(ge=0)
    unknown_draws: int = Field(ge=0)
    successes: int = Field(ge=0)
    success_rate_percent: float | None
    unknown_provenance_draws: int = Field(ge=0)
    baseline_success_rate_percent: float | None
    difference_from_baseline_pp: float | None


class ReplayMainThreeSummaryView(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    strategy_id: str
    metric_id: Literal["MAIN_HITS_GE_3_ANY_OF_THREE"]
    unrelated_cells: int = Field(ge=0)
    groups: list[ReplayMainThreeAggregateView]
    selection_end_draw_id: int | None = None
    hidden_after_selection_count: int = Field(default=0, ge=0)


class K3ComparisonRowView(BaseModel):
    """One candidate draw paired to its saved original, or an explicit gap."""

    target_draw_number: str
    target_draw_date: str
    match_status: str
    source_segment: str | None
    original_source_run_id: str | None
    old_cell_identity: str | None
    old: ReplayBackfillPredictionItemView | None
    new: ReplayBackfillPredictionItemView


class K3ComparisonResponse(BaseModel):
    """Exploratory comparison of the fixed saved K3 historical cohort."""

    run_id: str
    strategy: str
    target_count: int
    paired_count: int
    unmatched_count: int
    old_wins: int
    new_wins: int
    old_only: int
    new_only: int
    fair_delta: float | None
    observed_minus_fair: float | None
    rows: list[K3ComparisonRowView]
    selection_end_draw_id: int | None = None
    hidden_after_selection_count: int = Field(default=0, ge=0)


class ReplayBackfillCoverageResponse(BaseModel):
    """Execution progress and cell coverage summary for one lottery type backfill."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    lottery_type: LotteryType | None = None
    expected_strategy_count: int = Field(ge=0)
    expected_target_count: int = Field(ge=0)
    expected_cell_count: int = Field(ge=0)
    completed_cell_count: int = Field(ge=0)
    failed_cell_count: int = Field(ge=0)
    closed_cell_count: int = Field(ge=0)
    complete_coverage_percent: float = Field(ge=0.0)
    missing_strategy_ids: list[str]
    run_id: str | None
    selection_end_draw_id: int | None = None
    hidden_after_selection_count: int = Field(default=0, ge=0)


class ReplayBackfillCoverageSummaryResponse(BaseModel):
    """Expected scope derived from the selected Run manifest only."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    lottery_type: LotteryType
    expected_strategy_count: int = Field(ge=0)
    expected_target_count: int = Field(ge=0)
    expected_cell_count: int = Field(ge=0)
    run_id: str | None
    selection_end_draw_id: int | None = None
    hidden_after_selection_count: int = Field(default=0, ge=0)


async def _run_cancellable_coverage_query(
    request: Request,
    operation: Callable[[threading.Event], JsonObject],
    *,
    timeout_seconds: float,
) -> JsonObject:
    cancellation_event = threading.Event()
    worker = asyncio.create_task(asyncio.to_thread(operation, cancellation_event))
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    try:
        while not worker.done():
            if await request.is_disconnected():
                cancellation_event.set()
                with suppress(CoverageQueryInterrupted):
                    await asyncio.shield(worker)
                raise CoverageQueryInterrupted("cancelled")
            remaining = deadline - loop.time()
            if remaining <= 0:
                cancellation_event.set()
                with suppress(CoverageQueryInterrupted):
                    await asyncio.shield(worker)
                raise CoverageQueryInterrupted("timeout")
            try:
                await asyncio.wait_for(asyncio.shield(worker), timeout=min(0.05, remaining))
            except TimeoutError:
                continue
        return await worker
    except asyncio.CancelledError:
        cancellation_event.set()
        with suppress(BaseException):
            await asyncio.shield(worker)
        raise


def _as_json_object(value: object) -> JsonObject | None:
    if type(value) is not dict:
        return None
    entries = cast(dict[object, object], value)
    normalized: JsonObject = {}
    for key, item in entries.items():
        if not isinstance(key, str):
            return None
        normalized[key] = item
    return normalized


def _snapshot_strategy_inventory_row(
    lottery_type: str,
    strategy_id: str,
    strategy_version: str | None,
    snapshot: JsonObject,
) -> JsonObject | None:
    if strategy_version is None:
        return None
    rows_value = snapshot.get("strategy_inventory", [])
    if not isinstance(rows_value, list):
        return None
    for row_value in cast(list[object], rows_value):
        if not isinstance(row_value, dict):
            continue
        row = cast(JsonObject, row_value)
        if (
            row.get("lottery_type", lottery_type) == lottery_type
            and row.get("strategy_id") == strategy_id
            and row.get("strategy_version") == strategy_version
        ):
            return row
    return None


def _strategy_history_view(
    lottery_type: str,
    strategy_id: str,
    strategy_version: str | None,
    snapshot: JsonObject,
) -> JsonObject:
    run_id = snapshot.get("run_id")
    snapshot_inventory_row = _snapshot_strategy_inventory_row(
        lottery_type, strategy_id, strategy_version, snapshot
    )
    status_counts = {
        status: 0
        for status in (
            "COMPLETE",
            "FAILED",
            "NOT_ELIGIBLE",
            "TYPED_CLOSURE",
            "MISSING",
            "PARTIAL",
            "ARTIFACT_ONLY",
        )
    }
    saved_prediction_cell_count = 0
    saved_ticket_count = 0
    persisted_cell_count = 0
    exact_identity = (
        lottery_type,
        strategy_id,
        strategy_version,
    )
    cell_rows_value = snapshot.get("cell_status_counts", [])
    cell_rows: list[object] = (
        cast(list[object], cell_rows_value) if isinstance(cell_rows_value, list) else []
    )
    if run_id is None:
        cell_rows = []
    for cell_row_value in cell_rows:
        if not isinstance(cell_row_value, dict):
            continue
        cell_row = cast(JsonObject, cell_row_value)
        identity = (
            cell_row.get("lottery_type", lottery_type),
            cell_row.get("strategy_id"),
            cell_row.get("strategy_version"),
        )
        if identity != exact_identity:
            continue
        execution_status = cell_row.get("execution_status")
        cell_count = cell_row.get("cell_count", 0)
        ticket_count = cell_row.get("ticket_count", 0)
        saved_cells = cell_row.get("saved_prediction_cell_count", 0)
        if isinstance(execution_status, str) and execution_status in status_counts:
            if type(cell_count) is int:
                status_counts[execution_status] += cell_count
                persisted_cell_count += cell_count
            if type(ticket_count) is int and execution_status == "COMPLETE":
                saved_ticket_count += ticket_count
            if type(saved_cells) is int:
                saved_prediction_cell_count += saved_cells

    selected_keys: set[tuple[str, str]] = set()
    for list_name in ("selected_strategies", "strategy_inventory"):
        rows_value = snapshot.get(list_name, [])
        if not isinstance(rows_value, list):
            continue
        for row_value in cast(list[object], rows_value):
            if not isinstance(row_value, dict):
                continue
            row = cast(JsonObject, row_value)
            selected_strategy_id = row.get("strategy_id")
            selected_strategy_version = row.get("strategy_version")
            if (
                row.get("lottery_type", lottery_type) == lottery_type
                and isinstance(selected_strategy_id, str)
                and isinstance(selected_strategy_version, str)
            ):
                selected_keys.add((selected_strategy_id, selected_strategy_version))
    for cell_row_value in cell_rows:
        if not isinstance(cell_row_value, dict):
            continue
        cell_row = cast(JsonObject, cell_row_value)
        selected_strategy_id = cell_row.get("strategy_id")
        selected_strategy_version = cell_row.get("strategy_version")
        if (
            cell_row.get("lottery_type", lottery_type) == lottery_type
            and isinstance(selected_strategy_id, str)
            and isinstance(selected_strategy_version, str)
        ):
            selected_keys.add((selected_strategy_id, selected_strategy_version))
    is_selected = (
        run_id is not None
        and strategy_version is not None
        and (strategy_id, strategy_version) in selected_keys
    )
    run_source_value = snapshot.get("run_source", {})
    run_source = cast(JsonObject, run_source_value) if isinstance(run_source_value, dict) else {}
    source_identity_status = run_source.get("identity_status", "UNKNOWN")

    inventory_target_count = (
        snapshot_inventory_row.get("available_target_count")
        if snapshot_inventory_row is not None
        else None
    )
    target_count = (
        inventory_target_count
        if is_selected and type(inventory_target_count) is int
        else (snapshot.get("target_count", 0) if is_selected else 0)
    )
    expected_cell_count = target_count if type(target_count) is int else 0
    pending_cell_count = max(0, expected_cell_count - persisted_cell_count) if is_selected else 0
    saved_history = saved_prediction_cell_count > 0
    identity_unknown = strategy_version is None and run_id is not None
    statuses: list[str] = []
    if identity_unknown or (run_id is not None and source_identity_status != "VERIFIED"):
        statuses.append("SOURCE_IDENTITY_UNKNOWN")
    if saved_history:
        statuses.append("HAS_HISTORY")
    if status_counts["FAILED"] > 0:
        statuses.append("FAILED")
    if status_counts["NOT_ELIGIBLE"] > 0:
        statuses.append("INSUFFICIENT_HISTORY")
    if pending_cell_count > 0:
        statuses.append("PENDING")
    if status_counts["MISSING"] > 0:
        statuses.append("MISSING")
    if status_counts["PARTIAL"] > 0:
        statuses.append("PARTIAL")
    if status_counts["TYPED_CLOSURE"] > 0:
        statuses.append("TYPED_CLOSURE")
    if status_counts["ARTIFACT_ONLY"] > 0:
        statuses.append("ARTIFACT_ONLY")
    if not is_selected and not identity_unknown:
        statuses.append("NOT_SELECTED_IN_RUN" if run_id is not None else "NO_HISTORY")
    elif not statuses:
        statuses.append("NO_HISTORY")

    primary_status = statuses[0]
    if not identity_unknown:
        for candidate in (
            "HAS_HISTORY",
            "FAILED",
            "INSUFFICIENT_HISTORY",
            "PENDING",
            "MISSING",
            "PARTIAL",
            "TYPED_CLOSURE",
            "ARTIFACT_ONLY",
            "NOT_SELECTED_IN_RUN",
            "NO_HISTORY",
            "SOURCE_IDENTITY_UNKNOWN",
        ):
            if candidate in statuses:
                primary_status = candidate
                break

    return {
        "history_status": primary_status,
        "history_statuses": statuses,
        "history_run_id": run_id,
        "history_scope": (
            "EXPLICIT_RUN_ID"
            if snapshot.get("selection_rule") == "EXPLICIT_RUN_ID"
            else "LATEST_RUN_BY_CREATED_AT_PER_LOTTERY_TYPE"
        ),
        "history_source_identity_status": source_identity_status,
        "history_counts": {
            "expected_cell_count": expected_cell_count,
            "persisted_cell_count": persisted_cell_count,
            "saved_prediction_cell_count": saved_prediction_cell_count,
            "saved_ticket_count": saved_ticket_count,
            "pending_cell_count": pending_cell_count,
            "execution_status_counts": status_counts,
        },
    }


def create_replay_backfill_router(
    store: SQLiteBackfillStore | None,
    *,
    window_draw_reader: ReplayWindowDrawReader | None = None,
    read_only_preview_store: SQLiteBackfillStore | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/api/v1/replay-backfill", tags=["replay-backfill"])

    @router.get(
        "/official-ranking",
        response_model=OfficialRankingResponse,
        responses={
            422: {"model": ApiValidationErrorResponse | ReplayBackfillErrorResponse},
            503: {"model": ReplayBackfillErrorResponse},
        },
    )
    async def official_ranking(
        request: Request,
        lottery_type: LotteryType,
        window: Literal["FULL", "RECENT_750", "RECENT_300", "RECENT_50"] = "FULL",
        include_excluded: bool = False,
    ) -> JsonObject | JSONResponse:
        if store is None:
            return _error(503, "REPLAY_BACKFILL_NOT_CONFIGURED")
        try:
            registered = project_database_environment({}).get("LOTTOLAB_REPLAY_BACKFILL_DB")
            if not registered:
                return _error(503, "OFFICIAL_REPLAY_DATABASE_MISMATCH")
            if store.database.resolve() != Path(registered).resolve():
                return _error(503, "OFFICIAL_REPLAY_DATABASE_MISMATCH")
            try:
                require_project_database_write_ready(store.database.resolve())
            except (PermissionError, FileNotFoundError):
                return _error(503, "OFFICIAL_REPLAY_DATABASE_BUSY")
            global _official_ranking_cache
            selected_cache = _official_ranking_cache
            if selected_cache is None:
                with _official_ranking_cache_lock:
                    selected_cache = _official_ranking_cache
                    if selected_cache is None:
                        source_root = Path(__file__).resolve().parents[4]
                        project_root = canonical_project_root()
                        cache_directory = (
                            project_root
                            / ".task-data"
                            / "_scratch"
                            / "official-ranking-result-cache"
                        )
                        selected_cache = OfficialRankingResultCache(
                            cache_directory,
                            program_digest=lambda: ranking_program_digest(
                                source_root,
                                manifest_path=cache_directory / ".program-inputs.json",
                            ),
                        )
                        _official_ranking_cache = selected_cache
            selected_store = store
            assert selected_store is not None

            def compute_ranking(active: threading.Event) -> JsonObject:
                return ranking_response(
                    selected_store, lottery_type, window, include_excluded, active
                )

            cached_response = await _run_cancellable_coverage_query(
                request,
                lambda cancellation: selected_cache.get_or_compute(
                    selected_store.database.resolve(),
                    lottery_type.value,
                    window,
                    include_excluded,
                    compute_ranking,
                    cancellation_event=cancellation,
                ),
                timeout_seconds=1800,
            )
            return add_source_parity(cached_response, selected_store, lottery_type.value)
        except CoverageQueryInterrupted as error:
            if str(error) == "cancelled":
                return _error(503, "REPLAY_RANKING_CANCELLED")
            return _error(503, "REPLAY_RANKING_TIMEOUT")
        except Exception:
            return _error(503, "REPLAY_BACKFILL_UNAVAILABLE")

    @router.get("/official-ranking/previous", include_in_schema=False)
    def official_ranking_previous(
        lottery_type: LotteryType,
        window: Literal["FULL", "RECENT_750", "RECENT_300", "RECENT_50"] = "FULL",
        include_excluded: bool = True,
    ) -> JsonObject:
        global _official_ranking_cache
        if store is None:
            return {"available": False}
        try:
            registered = project_database_environment({}).get("LOTTOLAB_REPLAY_BACKFILL_DB")
            if not registered or store.database.resolve() != Path(registered).resolve():
                return {"available": False}
            selected_cache = _official_ranking_cache
            if selected_cache is None:
                source_root = Path(__file__).resolve().parents[4]
                project_root = canonical_project_root()
                cache_directory = (
                    project_root / ".task-data" / "_scratch" / "official-ranking-result-cache"
                )
                with _official_ranking_cache_lock:
                    selected_cache = _official_ranking_cache
                    if selected_cache is None:
                        selected_cache = OfficialRankingResultCache(
                            cache_directory,
                            program_digest=lambda: ranking_program_digest(
                                source_root, manifest_path=cache_directory / ".program-inputs.json"
                            ),
                        )
                        _official_ranking_cache = selected_cache
            previous = selected_cache.previous(
                store.database.resolve(), lottery_type.value, window, include_excluded
            )
            if previous is None:
                return {"available": False}
            cached_result = previous.get("result")
            if not isinstance(cached_result, dict):
                return {"available": False}
            return {
                "available": True,
                "stale": True,
                "generated_at": previous.get("generated_at"),
                "result": add_source_parity(
                    cast(JsonObject, cached_result), store, lottery_type.value
                ),
            }
        except Exception:
            return {"available": False}

    @router.get("/official-ranking/status", include_in_schema=False)
    def official_ranking_status(
        lottery_type: LotteryType,
        window: Literal["FULL", "RECENT_750", "RECENT_300", "RECENT_50"] = "FULL",
        include_excluded: bool = False,
    ) -> JsonObject:
        if store is None:
            return {"status": "unavailable"}
        try:
            registered = project_database_environment({}).get("LOTTOLAB_REPLAY_BACKFILL_DB")
            if not registered or store.database.resolve() != Path(registered).resolve():
                return {"status": "unavailable"}
            selected_cache = _official_ranking_cache
            if selected_cache is None:
                return {"status": "idle"}
            return {
                "status": selected_cache.state(
                    store.database.resolve(), lottery_type.value, window, include_excluded
                )
            }
        except Exception:
            return {"status": "unavailable"}

    def ranking_response(
        selected_store: SQLiteBackfillStore,
        lottery_type: LotteryType,
        window: Literal["FULL", "RECENT_750", "RECENT_300", "RECENT_50"],
        include_excluded: bool,
        cancellation: threading.Event | None = None,
    ) -> JsonObject:
        names = {
            (item.strategy_id, item.strategy_version or ""): item.display_name
            for item in load_replay_strategy_inventory().items
            if item.lottery_type == lottery_type
        }
        with selected_store.official_ranking_snapshot(lottery_type.value, window) as (
            targets,
            cells,
            lineage_resolutions,
        ):
            def cancellable_cells() -> Iterator[JsonObject]:
                for cell in cells:
                    if cancellation is not None and cancellation.is_set():
                        raise CoverageQueryInterrupted("cancelled")
                    yield cell

            run_diagnostics: list[JsonObject] = []
            all_items = aggregate_ranking(
                lottery_type.value,
                window,
                targets,
                cancellable_cells(),
                names,
                run_diagnostics=run_diagnostics,
                lineage_resolutions=lineage_resolutions,
            )
        eligibility = ranking_eligibility_summary(all_items)
        source_registry = load_strategy_parameter_sources()
        annotated_items = [
            {
                **item,
                **source_fields_for_row(
                    source_registry,
                    lottery_type=lottery_type.value,
                    strategy_id=str(item.get("strategy_id", "")),
                    strategy_version=str(item.get("strategy_version", "")),
                ),
            }
            for item in all_items
        ]
        items = [item for item in annotated_items if ranking_exclusion_reason(item) is None]
        excluded_items = [
            {
                **item,
                "ranking_exclusion_reason": ranking_exclusion_reason(item),
            }
            for item in annotated_items
            if ranking_exclusion_reason(item) is not None
        ]
        parameter_source_summary = {
            "items_total": len(items),
            "counts_by_category": parameter_source_counts(items),
            "counts_by_lookahead_status": parameter_lookahead_counts(items),
            "registry_status": "READY" if source_registry.available else "FALLBACK",
            "failure_reason": source_registry.failure_reason,
        }
        return {
            "lottery_type": lottery_type.value,
            "window": window,
            "baseline_policy": "UNIFORM_IID_LEGAL_TICKETS_WITH_REPLACEMENT",
            "items": items,
            "eligibility_summary": eligibility,
            "parameter_source_summary": parameter_source_summary,
            **({"excluded_items": excluded_items} if include_excluded else {}),
            "run_diagnostics": run_diagnostics,
            "family_verdict": family_verdict(
                [
                    *items,
                    *(
                        item
                        for item in excluded_items
                        if item["ranking_exclusion_reason"] == "CONFIRMED_FUTURE_PARAMETERS"
                    ),
                ]
            ),
        }

    @router.get(
        "/official-ranking/readonly-preview",
        response_model=OfficialRankingResponse,
        responses={
            422: {"model": ApiValidationErrorResponse | ReplayBackfillErrorResponse},
            503: {"model": ReplayBackfillErrorResponse},
        },
    )
    def official_ranking_readonly_preview(
        lottery_type: LotteryType,
        window: Literal["FULL", "RECENT_750", "RECENT_300", "RECENT_50"] = "FULL",
        include_excluded: bool = True,
    ) -> JsonObject | JSONResponse:
        """Read only the separately configured scratch clone; never fall back to official."""
        if read_only_preview_store is None:
            return _error(503, "REPLAY_BACKFILL_PREVIEW_NOT_CONFIGURED")
        try:
            database = validate_database_path(read_only_preview_store.database).resolve(strict=True)
            root = canonical_project_root()
            if (
                not read_only_preview_store.read_only
                or not read_only_preview_store.immutable_read_only
                or not is_project_scratch_database_boundary(database, root)
                or any(
                    Path(f"{database}{suffix}").exists() for suffix in _READ_ONLY_PREVIEW_SUFFIXES
                )
            ):
                return _error(503, "REPLAY_BACKFILL_PREVIEW_NOT_READ_ONLY")
            if validate_database_path(database) != database:
                return _error(503, "REPLAY_BACKFILL_PREVIEW_DATABASE_INVALID")
            read_only_preview_store.assert_immutable_database_identity()
            response = ranking_response(
                read_only_preview_store, lottery_type, window, include_excluded
            )
            return add_source_parity(response, read_only_preview_store, lottery_type.value)
        except Exception:
            return _error(503, "REPLAY_BACKFILL_PREVIEW_UNAVAILABLE")

    @router.get(
        "/strategy-runs",
        response_model=ReplayBackfillStrategyRunsPageResponse,
        operation_id="discoverReplayBackfillStrategyRuns",
        responses={
            422: {"model": ApiValidationErrorResponse | ReplayBackfillErrorResponse},
            503: {"model": ReplayBackfillErrorResponse},
        },
    )
    def strategy_runs(
        lottery_type: LotteryType,
        strategy_id: Annotated[str, Query(min_length=1, max_length=_MAX_ID_LENGTH)],
        strategy_version: Annotated[str | None, Query(min_length=1)] = None,
        limit: Annotated[int, Query(ge=1, le=250)] = 50,
        offset: Annotated[int, Query(ge=0, le=9_007_199_254_740_991)] = 0,
    ) -> JsonObject | JSONResponse:
        if store is None:
            return _error(503, "REPLAY_BACKFILL_NOT_CONFIGURED")
        if not strategy_id.strip() or (
            strategy_version is not None and not strategy_version.strip()
        ):
            return _error(422, "INVALID_QUERY")
        try:
            return store.discover_strategy_runs(
                lottery_type,
                strategy_id,
                strategy_version,
                limit=limit,
                offset=offset,
            )
        except ValueError:
            return _error(422, "INVALID_QUERY")
        except Exception:
            return _error(503, "REPLAY_BACKFILL_UNAVAILABLE")

    @router.get(
        "/strategies",
        response_model=ReplayBackfillStrategyPageResponse,
        responses={422: {"model": ApiValidationErrorResponse | ReplayBackfillErrorResponse}},
    )
    def strategies(
        lottery_type: LotteryType | None = None,
        q: Annotated[str | None, Query(max_length=_MAX_ID_LENGTH)] = None,
        lifecycle_status: str | None = None,
        data_status: ReplayDataStatus | None = None,
        limit: Annotated[int, Query(ge=1, le=250)] = 50,
        cursor: str | None = None,
        run_id: str | None = None,
        strategy_id: Annotated[str | None, Query(min_length=1, max_length=_MAX_ID_LENGTH)] = None,
        strategy_version: Annotated[
            str | None, Query(min_length=1, max_length=_MAX_ID_LENGTH)
        ] = None,
    ) -> JsonObject | JSONResponse:
        """List strategies, or count one exact version in one Run.

        With strategy_id and strategy_version (plus run_id and lottery_type) the page holds
        only strategy_history_counts, so no whole-Run aggregation is needed.
        """
        if store is None:
            return _error(503, "REPLAY_BACKFILL_NOT_CONFIGURED")
        if run_id is not None:
            if not run_id or run_id != run_id.strip() or len(run_id) > _MAX_ID_LENGTH:
                return _error(422, "INVALID_RUN_ID")
            if lottery_type is None:
                return _error(422, "INVALID_QUERY")
        has_cell_reader = callable(getattr(store, "read_connection", None))
        if strategy_id is not None or strategy_version is not None:
            if strategy_id is None or strategy_version is None or run_id is None:
                return _error(422, "INVALID_QUERY")
            assert lottery_type is not None
            try:
                counts = (
                    strategy_history_counts(
                        store, lottery_type.value, run_id, strategy_id, strategy_version
                    )
                    if has_cell_reader
                    else None
                )
            except ValueError:
                return _error(422, "INVALID_QUERY")
            except Exception:
                return _error(503, "REPLAY_BACKFILL_UNAVAILABLE")
            if counts is None:
                return _error(404, "REPLAY_BACKFILL_STRATEGY_HISTORY_NOT_FOUND")
            return {
                "items": [],
                "total_count": 0,
                "next_cursor": None,
                "strategy_history_counts": counts,
            }
        # Stores without the cell reader keep the original latest-Run listing.
        per_strategy_runs = run_id is None and has_cell_reader
        try:
            inventory = load_replay_strategy_inventory()
        except Exception:
            return _error(503, "REPLAY_BACKFILL_UNAVAILABLE")
        query_lotteries: tuple[LotteryType, ...] = (
            (lottery_type,)
            if lottery_type is not None
            else (
                cast(LotteryType, LotteryType.BIG_LOTTO),
                cast(LotteryType, LotteryType.DAILY_539),
                cast(LotteryType, LotteryType.POWER_LOTTO),
            )
        )
        try:
            snapshot_reader = cast(
                Callable[..., JsonObject] | None,
                getattr(store, "strategy_history_snapshot", None),
            )
            snapshots: dict[str, JsonObject]
            if per_strategy_runs:
                # Blank Run queries only need inventory and per-version Run identity.
                # Defer cell aggregation until a concrete strategy Run is requested.
                snapshots = {
                    selected_lottery.value: {
                        "lottery_type": selected_lottery.value,
                        "run_id": None,
                        "selection_rule": "STRATEGY_DEFAULT_RUNS",
                        "selected_strategies": [],
                        "strategy_inventory": [],
                        "cell_status_counts": [],
                        "run_source": {"identity_status": "UNKNOWN"},
                    }
                    for selected_lottery in query_lotteries
                }
            elif callable(snapshot_reader):
                snapshots = {
                    selected_lottery.value: snapshot_reader(
                        selected_lottery.value,
                        run_id=run_id,
                    )
                    for selected_lottery in query_lotteries
                }
            else:
                snapshots = {
                    selected_lottery.value: cast(
                        JsonObject,
                        {
                            "run_id": run_id,
                            "target_count": 0,
                            "cell_status_counts": [],
                            "strategy_inventory": [],
                            "selected_strategies": [],
                            "run_source": {"identity_status": "UNKNOWN"},
                        },
                    )
                    for selected_lottery in query_lotteries
                }
        except KeyError:
            return _error(404, "REPLAY_BACKFILL_RUN_NOT_FOUND")
        except ValueError:
            return _error(422, "INVALID_QUERY")
        except Exception:
            return _error(503, "REPLAY_BACKFILL_UNAVAILABLE")
        try:
            stored_by_key: dict[tuple[str, str, str], JsonObject] = {}
            for snapshot in snapshots.values():
                stored_rows_value = snapshot.get("strategy_inventory", [])
                if not isinstance(stored_rows_value, list):
                    continue
                for stored_row_value in cast(list[object], stored_rows_value):
                    if not isinstance(stored_row_value, dict):
                        continue
                    stored_row = cast(JsonObject, stored_row_value)
                    key_values = (
                        stored_row.get("lottery_type"),
                        stored_row.get("strategy_id"),
                        stored_row.get("strategy_version"),
                    )
                    if all(isinstance(value, str) for value in key_values):
                        stored_by_key[cast(tuple[str, str, str], key_values)] = stored_row
            stored_inventory_reader = cast(
                Callable[[str], list[object]] | None,
                getattr(store, "stored_strategy_inventory", None),
            )
            stored_rows: list[JsonObject] = []
            if callable(stored_inventory_reader):
                for selected_lottery in query_lotteries:
                    for stored_row_value in stored_inventory_reader(selected_lottery.value):
                        if isinstance(stored_row_value, dict):
                            stored_row = cast(JsonObject, stored_row_value)
                            stored_rows.append(stored_row)
                            key_values = (
                                stored_row.get("lottery_type"),
                                stored_row.get("strategy_id"),
                                stored_row.get("strategy_version"),
                            )
                            if all(isinstance(value, str) for value in key_values):
                                stored_by_key[cast(tuple[str, str, str], key_values)] = stored_row
            seeded_descriptors = {
                descriptor.strategy_id: descriptor
                for descriptor in production_catalog().list(lottery_type=LotteryType.BIG_LOTTO)
                if "randomness:PROCESS_GLOBAL_UNSEEDED_MATH_RANDOM_EQUIVALENT"
                in descriptor.provenance
            }
            rows: list[JsonObject] = []
            for item in inventory.items:
                if lottery_type is not None and item.lottery_type is not lottery_type:
                    continue
                lifecycle = _contract_lifecycle(item.lifecycle_status)
                selected_snapshot = snapshots[item.lottery_type.value]
                source_row = (
                    stored_by_key.get(
                        (item.lottery_type.value, item.strategy_id, item.strategy_version)
                    )
                    if item.strategy_version is not None
                    else None
                )
                item_data_status = (
                    source_row["data_status"]
                    if source_row is not None
                    else item.replay_data_status.value
                )
                if lifecycle_status is not None and lifecycle != lifecycle_status:
                    continue
                if (
                    q
                    and q.casefold() not in (item.strategy_id + " " + item.display_name).casefold()
                ):
                    continue
                history_view = _strategy_history_view(
                    item.lottery_type.value,
                    item.strategy_id,
                    item.strategy_version,
                    selected_snapshot,
                )
                snapshot_inventory_row = _snapshot_strategy_inventory_row(
                    item.lottery_type.value,
                    item.strategy_id,
                    item.strategy_version,
                    selected_snapshot,
                )
                snapshot_target_count = (
                    snapshot_inventory_row.get("available_target_count")
                    if snapshot_inventory_row is not None
                    else None
                )
                if (
                    item_data_status == "REBUILDABLE"
                    and item.execution_capability is ReplayExecutionCapability.UNAVAILABLE
                    and (
                        "CONTROL_BASELINE" in item.source_statuses
                        or item.source_kind == "REPLAY_BACKFILL_IMPORTED_RESULT"
                    )
                    and history_view["history_status"] == "HAS_HISTORY"
                ):
                    # A stored producer may say rebuildable while the current imported
                    # history identity has no runnable binding in this inventory.
                    item_data_status = "HAS_HISTORY"
                if data_status is not None and item_data_status != data_status.value:
                    continue
                row: JsonObject = {
                    "strategy_id": item.strategy_id,
                    "strategy_version": item.strategy_version,
                    "display_name": item.display_name,
                    "lottery_type": item.lottery_type.value,
                    "lifecycle_status": lifecycle,
                    "inventory_lifecycle_status": item.lifecycle_status.value,
                    "data_status": item_data_status,
                    "inventory_data_status": item.replay_data_status.value,
                    "source_kind": (source_row["source_kind"] if source_row else item.source_kind),
                    "inventory_source_kind": item.source_kind,
                    "inventory_source_locator": item.source_locator,
                    "strategy_source_identity": (
                        source_row["source_identity"] if source_row else None
                    ),
                    "executable": (
                        item.execution_capability is ReplayExecutionCapability.EXECUTABLE
                        and (source_row is None or source_row["executable"])
                        and item_data_status not in {"CODE_ONLY", "ARTIFACT_ONLY", "REJECTED"}
                        and not (
                            item.lottery_type is LotteryType.BIG_LOTTO
                            and item.strategy_id in seeded_descriptors
                            and item.strategy_version
                            == seeded_descriptors[item.strategy_id].version
                        )
                    ),
                    "reconstructable": item.reconstructable,
                    "wrapper_callable": item.wrapper_callable,
                    "backfill_native_binding": item.backfill_native_binding,
                    "backfill_native_binding_sources": [
                        {
                            "source_kind": binding.source_kind,
                            "source_locator": binding.source_locator,
                        }
                        for binding in item.backfill_native_binding_sources
                    ],
                    "backfill_runnable": item.backfill_runnable,
                    "execution_block_reason": item.execution_block_reason,
                    "available_target_count": (
                        snapshot_target_count
                        if selected_snapshot.get("run_id") is not None
                        and type(snapshot_target_count) is int
                        else 0
                    ),
                    "earliest_target_draw_number": (
                        str(snapshot_inventory_row["earliest_target_draw_number"])
                        if snapshot_inventory_row is not None
                        and snapshot_inventory_row.get("earliest_target_draw_number") is not None
                        else None
                    ),
                    "latest_target_draw_number": (
                        str(snapshot_inventory_row["latest_target_draw_number"])
                        if snapshot_inventory_row is not None
                        and snapshot_inventory_row.get("latest_target_draw_number") is not None
                        else None
                    ),
                    "native_ticket_count": item.native_ticket_count,
                    "training_status": (
                        source_row["training_status"] if source_row else _training_status(item)
                    ),
                }
                row.update(history_view)
                rows.append(row)
            if lottery_type in (None, LotteryType.BIG_LOTTO):
                for descriptor in seeded_descriptors.values():
                    version = seeded_replay_version(descriptor.version)
                    source_row = stored_by_key.get(
                        (LotteryType.BIG_LOTTO.value, descriptor.strategy_id, version)
                    )
                    seeded_status = source_row["data_status"] if source_row else "REBUILDABLE"
                    lifecycle = descriptor.lifecycle_status.value
                    if lifecycle_status is not None and lifecycle != lifecycle_status:
                        continue
                    if data_status is not None and seeded_status != data_status.value:
                        continue
                    if (
                        q
                        and q.casefold()
                        not in (descriptor.strategy_id + " " + descriptor.strategy_name).casefold()
                    ):
                        continue
                    rows.append(
                        {
                            "strategy_id": descriptor.strategy_id,
                            "strategy_version": version,
                            "display_name": descriptor.strategy_name,
                            "lottery_type": LotteryType.BIG_LOTTO.value,
                            "lifecycle_status": lifecycle,
                            "inventory_lifecycle_status": lifecycle,
                            "data_status": seeded_status,
                            "inventory_data_status": "REBUILDABLE",
                            "source_kind": (
                                source_row["source_kind"] if source_row else "SEEDED_REPLAY"
                            ),
                            "inventory_source_kind": "SEEDED_REPLAY",
                            "inventory_source_locator": descriptor.adapter_path,
                            "strategy_source_identity": (
                                source_row["source_identity"] if source_row else None
                            ),
                            "executable": (
                                descriptor.executable
                                and (source_row is None or source_row["executable"])
                                and seeded_status not in {"CODE_ONLY", "ARTIFACT_ONLY", "REJECTED"}
                            ),
                            "reconstructable": True,
                            "wrapper_callable": True,
                            "backfill_native_binding": True,
                            "backfill_native_binding_sources": [],
                            "backfill_runnable": descriptor.executable,
                            "execution_block_reason": None,
                            "available_target_count": (
                                source_row["available_target_count"] if source_row else 0
                            ),
                            "training_status": (
                                source_row["training_status"] if source_row else "NOT_TRAINABLE"
                            ),
                            "history_status": "NO_HISTORY",
                            "history_statuses": ["NO_HISTORY"],
                            "history_run_id": run_id,
                            "history_scope": (
                                "EXPLICIT_RUN_ID"
                                if run_id is not None
                                else "LATEST_RUN_BY_CREATED_AT_PER_LOTTERY_TYPE"
                            ),
                            "history_source_identity_status": "UNKNOWN",
                            "history_counts": {
                                "expected_cell_count": 0,
                                "persisted_cell_count": 0,
                                "saved_prediction_cell_count": 0,
                                "saved_ticket_count": 0,
                                "pending_cell_count": 0,
                                "execution_status_counts": {
                                    status: 0
                                    for status in (
                                        "COMPLETE",
                                        "FAILED",
                                        "NOT_ELIGIBLE",
                                        "TYPED_CLOSURE",
                                        "MISSING",
                                        "PARTIAL",
                                        "ARTIFACT_ONLY",
                                    )
                                },
                            },
                        }
                    )
            existing_keys = {
                (row["lottery_type"], row["strategy_id"], row["strategy_version"]) for row in rows
            }
            for source_row in stored_rows:
                key = (
                    source_row.get("lottery_type"),
                    source_row.get("strategy_id"),
                    source_row.get("strategy_version"),
                )
                if key in existing_keys or not all(isinstance(value, str) for value in key):
                    continue
                if (
                    lifecycle_status is not None
                    and source_row.get("lifecycle_status") != lifecycle_status
                ):
                    continue
                if data_status is not None and source_row.get("data_status") != data_status.value:
                    continue
                if (
                    q
                    and q.casefold()
                    not in (
                        str(source_row.get("strategy_id", ""))
                        + " "
                        + str(source_row.get("display_name", ""))
                    ).casefold()
                ):
                    continue
                stored_lottery, stored_strategy_id, stored_version = cast(tuple[str, str, str], key)
                selected_snapshot = snapshots.get(stored_lottery, {})
                snapshot_inventory_row = _snapshot_strategy_inventory_row(
                    stored_lottery,
                    stored_strategy_id,
                    stored_version,
                    selected_snapshot,
                )
                snapshot_target_count = (
                    snapshot_inventory_row.get("available_target_count")
                    if snapshot_inventory_row is not None
                    else None
                )
                stored_item_row: JsonObject = {
                    **{
                        field: value
                        for field, value in source_row.items()
                        if field not in {"source_identity", "inventory_run_id"}
                    },
                    "inventory_lifecycle_status": source_row.get("lifecycle_status"),
                    "inventory_data_status": source_row.get("data_status"),
                    "inventory_source_kind": source_row.get("source_kind"),
                    "inventory_source_locator": None,
                    "available_target_count": (
                        snapshot_target_count
                        if selected_snapshot.get("run_id") is not None
                        and type(snapshot_target_count) is int
                        else 0
                    ),
                    "earliest_target_draw_number": (
                        str(snapshot_inventory_row["earliest_target_draw_number"])
                        if snapshot_inventory_row is not None
                        and snapshot_inventory_row.get("earliest_target_draw_number") is not None
                        else None
                    ),
                    "latest_target_draw_number": (
                        str(snapshot_inventory_row["latest_target_draw_number"])
                        if snapshot_inventory_row is not None
                        and snapshot_inventory_row.get("latest_target_draw_number") is not None
                        else None
                    ),
                    "strategy_source_identity": source_row.get("source_identity"),
                    "executable": False,
                    "reconstructable": None,
                    "wrapper_callable": None,
                    "backfill_native_binding": None,
                    "backfill_native_binding_sources": [],
                    "backfill_runnable": False,
                    "execution_block_reason": None,
                }
                stored_item_row.update(
                    _strategy_history_view(
                        stored_lottery,
                        stored_strategy_id,
                        stored_version,
                        selected_snapshot,
                    )
                )
                rows.append(stored_item_row)
                existing_keys.add(key)
            rows.sort(
                key=lambda row: (
                    row["lottery_type"],
                    row["strategy_id"],
                    row["strategy_version"] or "",
                )
            )
            filters: dict[str, str | None] = {
                "lottery_type": None if lottery_type is None else lottery_type.value,
                "q": q,
                "lifecycle_status": lifecycle_status,
                "data_status": None if data_status is None else data_status.value,
            }
            if run_id is not None:
                filters["run_id"] = run_id
            if per_strategy_runs:
                for selected_lottery in query_lotteries:
                    selected_defaults = default_runs(store, selected_lottery.value)
                    for row in rows:
                        if row.get("lottery_type") != selected_lottery.value:
                            continue
                        strategy_id_value = row.get("strategy_id")
                        strategy_version_value = row.get("strategy_version")
                        selected_default = (
                            selected_defaults.get((strategy_id_value, strategy_version_value))
                            if isinstance(strategy_id_value, str)
                            and isinstance(strategy_version_value, str)
                            else None
                        )
                        row["default_run_id"] = (
                            selected_default[0] if selected_default is not None else None
                        )
                        row["default_run_rule"] = (
                            selected_default[1] if selected_default is not None else None
                        )
                        row["history_run_id"] = (
                            selected_default[0] if selected_default is not None else None
                        )
                        row["history_scope"] = (
                            selected_default[1] if selected_default is not None else None
                        )
                        row["history_status"] = (
                            "NOT_CALCULATED" if selected_default is not None else "NO_HISTORY"
                        )
                        row["available_target_count"] = None
                        row["history_statuses"] = []
                        row["history_counts"] = None
            checksum = hashlib.sha256(canonical_json(rows).encode()).hexdigest()
            offset = _read_cursor(cursor, "strategies", checksum, filters)
            page = rows[offset : offset + limit]
            next_offset = offset + len(page)
            return {
                "items": page,
                "total_count": len(rows),
                "history_scope": {
                    "strategy_identity_source": "CURRENT_REPLAY_STRATEGY_INVENTORY",
                    "persisted_history_source": "REPLAY_BACKFILL_SCHEMA_V2",
                    "run_selection_rule": (
                        "EXPLICIT_RUN_ID"
                        if run_id is not None
                        else "LATEST_RUN_BY_CREATED_AT_PER_LOTTERY_TYPE"
                    ),
                    "runs": {
                        key: {
                            "run_id": snapshot.get("run_id"),
                            "created_at": snapshot.get("created_at"),
                            "dataset_identity": snapshot.get("dataset_identity"),
                            "execution_version": snapshot.get("execution_version"),
                            "source": snapshot.get("run_source"),
                        }
                        for key, snapshot in snapshots.items()
                    },
                },
                "next_cursor": (
                    _write_cursor("strategies", checksum, filters, next_offset)
                    if next_offset < len(rows)
                    else None
                ),
            }
        except ValueError:
            return _error(422, "INVALID_CURSOR_OR_FILTER")
        except Exception:
            return _error(503, "REPLAY_BACKFILL_UNAVAILABLE")

    @router.get(
        "/research-main-three-summary",
        response_model=ReplayMainThreeSummaryView,
        responses={422: {"model": ApiValidationErrorResponse}},
    )
    def research_main_three_summary(
        run_id: Annotated[str, Query(min_length=1, max_length=_MAX_ID_LENGTH)],
        strategy_id: Annotated[str, Query(min_length=1, max_length=_MAX_ID_LENGTH)],
        strategy_version: Annotated[
            str | None, Query(min_length=1, max_length=_MAX_ID_LENGTH)
        ] = None,
        from_date: date | None = None,
        to_date: date | None = None,
        period: Annotated[str, Query(pattern="^(50|300|750|ALL)$")] = "ALL",
    ) -> JsonObject | JSONResponse:
        """Summarize only the explicit research event within a single selected run."""
        if store is None:
            return _error(503, "REPLAY_BACKFILL_NOT_CONFIGURED")
        if from_date and to_date and from_date > to_date:
            return _error(422, "INVALID_DATE_RANGE")
        groups: dict[tuple[str, str, str, str | None], JsonObject] = {}
        seen: set[str] = set()
        after: tuple[str, int, str, str, str] | None = None
        expected_total: int | None = None
        unrelated = 0
        try:
            while True:
                page = store.prediction_page(
                    lottery_type=LotteryType.BIG_LOTTO.value,
                    run_id=run_id,
                    strategy_id=strategy_id,
                    strategy_version=strategy_version,
                    from_date=None if from_date is None else from_date.isoformat(),
                    to_date=None if to_date is None else to_date.isoformat(),
                    period=_PERIODS[period],
                    limit=250,
                    after=after,
                )
                raw_total: object = page["total_count"]
                if type(raw_total) is not int or page["run_id"] != run_id:
                    return _error(409, "RESEARCH_SCOPE_CHANGED")
                if expected_total is None:
                    expected_total = raw_total
                    if expected_total > 100_000:
                        return _error(422, "RESEARCH_SCOPE_TOO_LARGE")
                elif raw_total != expected_total:
                    return _error(409, "RESEARCH_SCOPE_CHANGED")
                rows = page.get("rows", [])
                selected = rows[:250]
                for row in selected:
                    row_identity = row["identity"]
                    cell = row_identity["cell_identity"]
                    if cell in seen:
                        return _error(409, "RESEARCH_SCOPE_CHANGED")
                    seen.add(cell)
                    payload = row["payload"]
                    reference = main_three_reference(payload, row_identity)
                    if reference is None:
                        unrelated += 1
                        continue
                    key = (
                        row_identity["strategy_version"],
                        row_identity["dataset_identity"],
                        row_identity["execution_version"],
                        reference["scorer_version"],
                    )
                    group = groups.setdefault(
                        key,
                        {
                            "strategy_version": key[0],
                            "dataset_identity": key[1],
                            "execution_version": key[2],
                            "scorer_version": key[3],
                            "eligible_draws": 0,
                            "unknown_draws": 0,
                            "successes": 0,
                            "unknown_provenance_draws": 0,
                            "_baseline_sum": Fraction(),
                        },
                    )
                    if payload.get("source_history_provenance_status") != "VERIFIED":
                        group["unknown_provenance_draws"] += 1
                    if reference["status"] == "SCORABLE":
                        group["eligible_draws"] += 1
                        group["successes"] += int(reference["success"] is True)
                        group["_baseline_sum"] += main_three_baseline(payload)
                    else:
                        group["unknown_draws"] += 1
                if len(rows) <= 250:
                    break
                if not selected:
                    return _error(409, "RESEARCH_SCOPE_CHANGED")
                after = tuple(selected[-1]["key"])
            if len(seen) != expected_total:
                return _error(409, "RESEARCH_SCOPE_CHANGED")
            for group in groups.values():
                total_baseline = group.pop("_baseline_sum")
                count = group["eligible_draws"]
                rate = 100 * group["successes"] / count if count else None
                baseline = float(100 * total_baseline / count) if count else None
                group["success_rate_percent"] = rate
                group["baseline_success_rate_percent"] = baseline
                group["difference_from_baseline_pp"] = (
                    rate - baseline if rate is not None and baseline is not None else None
                )
            ordered = sorted(
                groups.values(),
                key=lambda g: (
                    g["strategy_version"],
                    g["dataset_identity"],
                    g["execution_version"],
                    g["scorer_version"] or "",
                ),
            )
            return {
                "run_id": run_id,
                "strategy_id": strategy_id,
                "metric_id": MAIN_THREE_EVENT,
                "unrelated_cells": unrelated,
                "groups": ordered,
                "selection_end_draw_id": selection_upper_bound(LotteryType.BIG_LOTTO.value),
                "hidden_after_selection_count": (
                    store.selection_scope(LotteryType.BIG_LOTTO.value, run_id)[1]
                    if isinstance(store, ReplayHistoryPageStore)
                    else 0
                ),
            }
        except KeyError:
            return _error(404, "REPLAY_BACKFILL_RUN_NOT_FOUND")
        except ValueError:
            return _error(422, "INVALID_QUERY")
        except Exception:
            return _error(503, "REPLAY_BACKFILL_UNAVAILABLE")

    @router.get(
        "/uniform-eight-reference",
        response_model=ReplayUniformEightSummaryView,
        responses={422: {"model": ApiValidationErrorResponse}},
    )
    def uniform_eight_summary(
        strategy_id: Annotated[str, Query(min_length=1, max_length=_MAX_ID_LENGTH)],
        run_id: Annotated[str | None, Query(min_length=1, max_length=_MAX_ID_LENGTH)] = None,
        from_date: date | None = None,
        to_date: date | None = None,
        period: Annotated[str, Query(pattern="^(50|300|750|ALL)$")] = "ALL",
    ) -> JsonObject | JSONResponse:
        """Summarize saved simulations, never historical official-prize claims."""
        if store is None:
            return _error(503, "REPLAY_BACKFILL_NOT_CONFIGURED")
        if from_date and to_date and from_date > to_date:
            return _error(422, "INVALID_DATE_RANGE")
        groups: dict[tuple[str, int | None], JsonObject] = {}
        seen: set[str] = set()
        after: tuple[str, int, str, str, str] | None = None
        expected_total: int | None = None
        selected_run = run_id
        persisted_outcomes: JsonObject | None = None
        try:
            while True:
                page = store.prediction_page(
                    lottery_type=LotteryType.BIG_LOTTO.value,
                    run_id=selected_run,
                    strategy_id=strategy_id,
                    from_date=None if from_date is None else from_date.isoformat(),
                    to_date=None if to_date is None else to_date.isoformat(),
                    period=_PERIODS[period],
                    limit=250,
                    after=after,
                )
                if expected_total is None:
                    raw_total: object = page["total_count"]
                    if type(raw_total) is not int:
                        return _error(409, "REFERENCE_SCOPE_CHANGED")
                    expected_total = raw_total
                    selected_run = page["run_id"]
                    if expected_total > 100_000:
                        return _error(422, "REFERENCE_SCOPE_TOO_LARGE")
                    manifest_reader = cast(
                        Callable[[str], JsonObject] | None, getattr(store, "run_manifest", None)
                    )
                    if selected_run is not None and callable(manifest_reader):
                        manifest = manifest_reader(selected_run)
                        raw_projection: object = manifest.get("reference_projection")
                        if raw_projection is not None:
                            projection = _as_json_object(raw_projection)
                            if (
                                projection is None
                                or projection.get("metric_id")
                                != "REFERENCE_FIXED_EIGHT_TIER_ANY_PRIZE"
                                or type(projection.get("outcomes_by_cell")) is not dict
                            ):
                                return _error(409, "REFERENCE_EVIDENCE_INVALID")
                            persisted_outcomes = cast(JsonObject, projection["outcomes_by_cell"])
                elif page["run_id"] != selected_run or page["total_count"] != expected_total:
                    return _error(409, "REFERENCE_SCOPE_CHANGED")
                rows = page.get("rows", [])
                selected = rows[:250]
                for row in selected:
                    identity = row["identity"]
                    cell = identity["cell_identity"]
                    if cell in seen:
                        return _error(409, "REFERENCE_SCOPE_CHANGED")
                    seen.add(cell)
                    payload = row["payload"]
                    reference = uniform_eight_reference(payload, identity)
                    if persisted_outcomes is not None and (
                        cell not in persisted_outcomes
                        or persisted_outcomes[cell] is not reference["any_prize"]
                    ):
                        return _error(409, "REFERENCE_EVIDENCE_MISMATCH")
                    key = (identity["strategy_version"], reference["ticket_count"])
                    group = groups.setdefault(
                        key,
                        {
                            "strategy_version": key[0],
                            "ticket_count": key[1],
                            "scorable_draws": 0,
                            "unknown_draws": 0,
                            "successes": 0,
                            "success_rate_percent": None,
                            "unknown_provenance_draws": 0,
                            "_disjoint": True,
                        },
                    )
                    if payload.get("source_history_provenance_status") != "VERIFIED":
                        group["unknown_provenance_draws"] += 1
                    if reference["status"] == "SCORABLE":
                        group["scorable_draws"] += 1
                        group["successes"] += int(reference["any_prize"] is True)
                        ticket_values = cast(list[JsonObject], payload["predicted_tickets"])
                        numbers = [
                            cast(list[int], ticket["main_numbers"]) for ticket in ticket_values
                        ]
                        ticket_count = reference["ticket_count"]
                        if ticket_count not in (2, 3) or len(set[int]().union(*numbers)) != (
                            6 * ticket_count
                        ):
                            group["_disjoint"] = False
                    else:
                        group["unknown_draws"] += 1
                if len(rows) <= 250:
                    break
                if not selected:
                    return _error(409, "REFERENCE_SCOPE_CHANGED")
                after = tuple(selected[-1]["key"])
            if len(seen) != expected_total:
                return _error(409, "REFERENCE_SCOPE_CHANGED")
            for group in groups.values():
                disjoint = group.pop("_disjoint")
                if group["scorable_draws"]:
                    group["success_rate_percent"] = (
                        100 * group["successes"] / group["scorable_draws"]
                    )
                # Exact fair-draw probabilities for disjoint six-number tickets.
                # This is a theoretical benchmark, not a historical replay.
                counts = {2: 220923, 3: 330422}
                ticket_count = group["ticket_count"]
                baseline = (
                    100 * counts[ticket_count] / 3579191
                    if disjoint and group["scorable_draws"] and ticket_count in counts
                    else None
                )
                group["baseline_kind"] = (
                    f"UNIFORM_RANDOM_DISJOINT_K{ticket_count}"
                    if baseline is not None
                    else "UNKNOWN"
                )
                group["baseline_success_rate_percent"] = baseline
                group["difference_from_baseline_pp"] = (
                    group["success_rate_percent"] - baseline if baseline is not None else None
                )
            return {
                "run_id": selected_run,
                "strategy_id": strategy_id,
                "metric_id": "REFERENCE_FIXED_EIGHT_TIER_ANY_PRIZE",
                "groups": list(groups.values()),
                "selection_end_draw_id": selection_upper_bound(LotteryType.BIG_LOTTO.value),
                "hidden_after_selection_count": (
                    store.selection_scope(LotteryType.BIG_LOTTO.value, selected_run)[1]
                    if isinstance(store, ReplayHistoryPageStore) and selected_run is not None
                    else 0
                ),
            }
        except KeyError:
            return _error(404, "REPLAY_BACKFILL_RUN_NOT_FOUND")
        except ValueError:
            return _error(422, "INVALID_QUERY")
        except Exception:
            return _error(503, "REPLAY_BACKFILL_UNAVAILABLE")

    @router.get(
        "/k3-comparison",
        response_model=K3ComparisonResponse,
        responses={
            404: {"model": ReplayBackfillErrorResponse},
            409: {"model": ReplayBackfillErrorResponse},
            422: {"model": ApiValidationErrorResponse | ReplayBackfillErrorResponse},
        },
    )
    def k3_comparison(strategy: Literal["optimizer", "ecp"]) -> JsonObject | JSONResponse:
        if store is None:
            return _error(503, "REPLAY_BACKFILL_NOT_CONFIGURED")
        try:
            result = _build_k3_comparison(store, strategy)
            selection_end, hidden = (
                store.selection_scope(LotteryType.BIG_LOTTO.value, result.get("run_id"))
                if isinstance(store, ReplayHistoryPageStore)
                else (selection_upper_bound(LotteryType.BIG_LOTTO.value), 0)
            )
            result["selection_end_draw_id"] = selection_end
            result["hidden_after_selection_count"] = hidden
            return result
        except KeyError:
            return _error(404, "K3_COMPARISON_NOT_AVAILABLE")
        except ValueError:
            return _error(409, "K3_COMPARISON_AMBIGUOUS")
        except Exception:
            return _error(503, "REPLAY_BACKFILL_UNAVAILABLE")

    @router.get(
        "/predictions",
        response_model=ReplayBackfillPredictionPageResponse,
        responses={422: {"model": ApiValidationErrorResponse | ReplayBackfillErrorResponse}},
    )
    def predictions(
        lottery_type: LotteryType,
        run_id: Annotated[str | None, Query(min_length=1, max_length=_MAX_ID_LENGTH)] = None,
        strategy_id: Annotated[str | None, Query(min_length=1, max_length=_MAX_ID_LENGTH)] = None,
        strategy_version: Annotated[
            str | None, Query(min_length=1, max_length=_MAX_ID_LENGTH)
        ] = None,
        from_date: date | None = None,
        to_date: date | None = None,
        period: Annotated[str, Query(pattern="^(50|300|750|ALL)$")] = "ALL",
        limit: Annotated[int, Query(ge=1, le=250)] = 50,
        cursor: str | None = None,
    ) -> JsonObject | JSONResponse:
        if store is None:
            return _error(503, "REPLAY_BACKFILL_NOT_CONFIGURED")
        if run_id is not None and (
            not run_id or run_id != run_id.strip() or len(run_id) > _MAX_ID_LENGTH
        ):
            return _error(422, "INVALID_RUN_ID")
        if strategy_version is not None:
            if strategy_version != strategy_version.strip():
                return _error(422, "INVALID_STRATEGY_VERSION")
            if strategy_id is None:
                return _error(422, "STRATEGY_VERSION_REQUIRES_STRATEGY_ID")
        if from_date and to_date and from_date > to_date:
            return _error(422, "INVALID_DATE_RANGE")
        filters = {
            "lottery_type": lottery_type.value,
            "run_id": run_id,
            "strategy_id": strategy_id,
            "from_date": None if from_date is None else from_date.isoformat(),
            "to_date": None if to_date is None else to_date.isoformat(),
            "period": period,
        }
        if strategy_version is not None:
            filters["strategy_version"] = strategy_version
        filter_hash = hashlib.sha256(canonical_json(filters).encode()).hexdigest()
        after: tuple[str, int, str, str, str] | None = None
        expected_run_id: str | None = None
        if cursor:
            try:
                state = _decode(cursor)
                if state.get("kind") != "predictions" or state.get("query") != filter_hash:
                    return _error(422, "INVALID_CURSOR_OR_FILTER")
                raw_after: object = state.get("after")
                if not isinstance(raw_after, list):
                    return _error(422, "INVALID_CURSOR_OR_FILTER")
                after_values = cast(list[object], raw_after)
                if len(after_values) != 5:
                    return _error(422, "INVALID_CURSOR_OR_FILTER")
                (
                    draw_date,
                    draw_id,
                    cursor_strategy_id,
                    cursor_strategy_version,
                    cell_id,
                ) = after_values
                if (
                    type(draw_date) is not str
                    or type(draw_id) is not int
                    or type(cursor_strategy_id) is not str
                    or type(cursor_strategy_version) is not str
                    or type(cell_id) is not str
                ):
                    return _error(422, "INVALID_CURSOR_OR_FILTER")
                after = (
                    draw_date,
                    draw_id,
                    cursor_strategy_id,
                    cursor_strategy_version,
                    cell_id,
                )
                raw_cursor_run_id: object = state.get("run_id")
                if type(raw_cursor_run_id) is not str:
                    return _error(422, "INVALID_CURSOR_OR_FILTER")
                expected_run_id = raw_cursor_run_id
            except (ValueError, TypeError, json.JSONDecodeError):
                return _error(422, "INVALID_CURSOR_OR_FILTER")
        try:
            page = store.prediction_page(
                lottery_type=lottery_type.value,
                run_id=run_id,
                strategy_id=strategy_id,
                strategy_version=strategy_version,
                from_date=None if from_date is None else from_date.isoformat(),
                to_date=None if to_date is None else to_date.isoformat(),
                period=_PERIODS[period],
                limit=limit,
                after=after,
            )
            run_id = page["run_id"]
            if expected_run_id is not None and run_id != expected_run_id:
                return _error(422, "STALE_CURSOR")
            rows = page.get("rows", [])
            has_more = len(rows) > limit
            selected = rows[:limit]
            next_cursor = None
            if has_more and selected:
                next_cursor = _encode(
                    {
                        "kind": "predictions",
                        "query": filter_hash,
                        "run_id": run_id,
                        "after": selected[-1]["key"],
                    }
                )
            selection_end = selection_upper_bound(lottery_type.value)
            hidden_after_end = (
                store.selection_scope(lottery_type.value, run_id)[1]
                if isinstance(store, ReplayHistoryPageStore) and run_id is not None
                else 0
            )
            return {
                "run_id": run_id,
                "total_count": page["total_count"],
                "selection_end_draw_id": selection_end,
                "hidden_after_selection_count": hidden_after_end,
                "items": [
                    _prediction_item(
                        row["payload"],
                        row["identity"],
                        row["cutoff_source"],
                        row.get("portfolio_context"),
                    )
                    for row in selected
                ],
                "next_cursor": next_cursor,
            }
        except KeyError:
            return _error(404, "REPLAY_BACKFILL_RUN_NOT_FOUND")
        except ValueError:
            return _error(422, "INVALID_QUERY")
        except Exception:
            return _error(503, "REPLAY_BACKFILL_UNAVAILABLE")

    @router.get(
        "/coverage/summary",
        response_model=ReplayBackfillCoverageSummaryResponse,
        responses={422: {"model": ApiValidationErrorResponse | ReplayBackfillErrorResponse}},
    )
    def coverage_summary(
        lottery_type: LotteryType,
        run_id: Annotated[str | None, Query(min_length=1, max_length=_MAX_ID_LENGTH)] = None,
        strategy_id: Annotated[str | None, Query(min_length=1, max_length=_MAX_ID_LENGTH)] = None,
        from_date: date | None = None,
        to_date: date | None = None,
        period: Annotated[str, Query(pattern="^(50|300|750|ALL)$")] = "ALL",
    ) -> JsonObject | JSONResponse:
        if store is None:
            return _error(503, "REPLAY_BACKFILL_NOT_CONFIGURED")
        if from_date and to_date and from_date > to_date:
            return _error(422, "INVALID_DATE_RANGE")
        try:
            return replay_history_coverage_summary(
                store,
                lottery_type.value,
                run_id=run_id,
                strategy_id=strategy_id,
                from_date=None if from_date is None else from_date.isoformat(),
                to_date=None if to_date is None else to_date.isoformat(),
                period=_PERIODS[period],
            )
        except KeyError:
            return _error(404, "REPLAY_BACKFILL_RUN_NOT_FOUND")
        except ValueError:
            return _error(422, "INVALID_QUERY")
        except Exception:
            return _error(503, "REPLAY_BACKFILL_UNAVAILABLE")

    @router.get(
        "/coverage",
        response_model=ReplayBackfillCoverageResponse,
        responses={
            422: {"model": ApiValidationErrorResponse | ReplayBackfillErrorResponse},
            504: {"model": ReplayBackfillErrorResponse},
        },
    )
    async def coverage(
        request: Request,
        lottery_type: LotteryType,
        run_id: Annotated[str | None, Query(min_length=1, max_length=_MAX_ID_LENGTH)] = None,
        strategy_id: Annotated[str | None, Query(min_length=1, max_length=_MAX_ID_LENGTH)] = None,
        from_date: date | None = None,
        to_date: date | None = None,
        period: Annotated[str, Query(pattern="^(50|300|750|ALL)$")] = "ALL",
    ) -> JsonObject | JSONResponse:
        if store is None:
            return _error(503, "REPLAY_BACKFILL_NOT_CONFIGURED")
        selected_store = store
        if from_date and to_date and from_date > to_date:
            return _error(422, "INVALID_DATE_RANGE")

        def operation(cancellation_event: threading.Event) -> JsonObject:
            return replay_history_coverage(
                selected_store,
                lottery_type.value,
                run_id=run_id,
                strategy_id=strategy_id,
                from_date=None if from_date is None else from_date.isoformat(),
                to_date=None if to_date is None else to_date.isoformat(),
                period=_PERIODS[period],
                cancellation_event=cancellation_event,
                timeout_seconds=COVERAGE_QUERY_TIMEOUT_SECONDS,
            )

        try:
            return await _run_cancellable_coverage_query(
                request,
                operation,
                timeout_seconds=COVERAGE_QUERY_TIMEOUT_SECONDS,
            )
        except CoverageQueryInterrupted as error:
            if error.reason == "timeout":
                return _error(504, "REPLAY_BACKFILL_COVERAGE_TIMEOUT")
            return _error(499, "REPLAY_BACKFILL_COVERAGE_CANCELLED")
        except KeyError:
            return _error(404, "REPLAY_BACKFILL_RUN_NOT_FOUND")
        except ValueError:
            return _error(422, "INVALID_QUERY")
        except Exception:
            return _error(503, "REPLAY_BACKFILL_UNAVAILABLE")

    @router.get(
        "/coverage/scan",
        response_model=None,
        responses={422: {"model": ApiValidationErrorResponse | ReplayBackfillErrorResponse}},
    )
    def scan_window_coverage(
        lottery_type: LotteryType,
        start_date: date,
        end_date: date,
        strategy_id: Annotated[list[str], Query()],
        strategy_version: Annotated[list[str], Query()],
        limit: Annotated[int, Query(ge=1, le=250)] = 100,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> JsonObject | JSONResponse:
        if store is None:
            return _error(503, "REPLAY_BACKFILL_NOT_CONFIGURED")
        if window_draw_reader is None:
            return _error(503, "REPLAY_WINDOW_DRAW_SOURCE_NOT_CONFIGURED")
        if start_date > end_date:
            return _error(422, "INVALID_DATE_RANGE")
        if (
            len(strategy_id) != 5
            or len(strategy_version) != 5
            or len(set(strategy_id)) != 5
            or any(not value.strip() or len(value) > _MAX_ID_LENGTH for value in strategy_id)
            or any(not value.strip() or len(value) > _MAX_ID_LENGTH for value in strategy_version)
        ):
            return _error(422, "EXACTLY_FIVE_DISTINCT_STRATEGY_IDENTITIES_REQUIRED")
        try:
            targets = window_draw_reader(lottery_type, start_date, end_date)
            selection_end = selection_upper_bound(lottery_type.value)
            hidden_after_end = sum(int(draw_id) > selection_end for draw_id, _ in targets)
            targets = tuple(
                (draw_id, draw_date)
                for draw_id, draw_date in targets
                if int(draw_id) <= selection_end
            )
            if len(targets) > 2500:
                return _error(422, "WINDOW_EXCEEDS_2500_TARGETS")
            if not targets:
                return {
                    "lottery_type": lottery_type.value,
                    "window_start_date": start_date.isoformat(),
                    "window_end_date": end_date.isoformat(),
                    "source_target_count": 0,
                    "expected_cell_count": 0,
                    "complete_cell_count": 0,
                    "incomplete_cell_count": 0,
                    "complete_coverage_percent": 0.0,
                    "status_counts": {},
                    "strategy_counts": {
                        f"{strategy}@{version}": {
                            "complete": 0,
                            "incomplete": 0,
                            "execution_versions": [],
                            "dataset_identities": [],
                        }
                        for strategy, version in zip(strategy_id, strategy_version, strict=True)
                    },
                    "orphan_replay_row_count": 0,
                    "items": [],
                    "total_count": 0,
                    "limit": limit,
                    "offset": offset,
                    "next_offset": None,
                    "selection_end_draw_id": selection_end,
                    "hidden_after_selection_count": hidden_after_end,
                }
            result = store.scan_window_coverage(
                lottery_type=lottery_type.value,
                strategies=tuple(zip(strategy_id, strategy_version, strict=True)),
                targets=targets,
                limit=limit,
                offset=offset,
            )
            result["selection_end_draw_id"] = selection_end
            result["hidden_after_selection_count"] = hidden_after_end
            return result
        except ValueError:
            return _error(422, "INVALID_COVERAGE_SCAN_REQUEST")
        except Exception:
            return _error(503, "REPLAY_BACKFILL_UNAVAILABLE")

    # Retained for existing local consumers; all routes remain GET-only.
    @router.get(
        "/results",
        response_model=None,
        responses={422: {"model": ApiValidationErrorResponse | ReplayBackfillErrorResponse}},
    )
    def results(
        run_id: str | None = None,
        lottery_type: LotteryType | None = None,
        strategy_id: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        target_draw_id: str | None = None,
        execution_status: ReplayCellStatus | None = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> JsonObject | JSONResponse:
        if store is None:
            return _error(503, "REPLAY_BACKFILL_NOT_CONFIGURED")
        if start_date and end_date and start_date > end_date:
            return _error(422, "INVALID_DATE_RANGE")
        try:
            result = store.query(
                run_id=run_id,
                lottery_type=lottery_type.value if lottery_type else None,
                strategy_id=strategy_id,
                start_date=start_date.isoformat() if start_date else None,
                end_date=end_date.isoformat() if end_date else None,
                target_draw_id=target_draw_id,
                execution_status=execution_status.value if execution_status else None,
                limit=limit,
                offset=offset,
            )
            return result
        except Exception:
            return _error(503, "REPLAY_BACKFILL_UNAVAILABLE")

    @router.get(
        "/runs",
        response_model=ReplayBackfillRunListResponse,
        responses={422: {"model": ApiValidationErrorResponse | ReplayBackfillErrorResponse}},
    )
    def runs(
        lottery_type: LotteryType | None = None,
        limit: Annotated[int, Query(ge=1, le=250)] = 50,
        cursor: str | None = None,
    ) -> JsonObject | JSONResponse:
        if store is None:
            return _error(503, "REPLAY_BACKFILL_NOT_CONFIGURED")
        selected_lottery = None if lottery_type is None else lottery_type.value
        legacy_rows: list[JsonObject] = []
        if isinstance(store, ReplayHistoryPageStore):
            try:
                run_index = store.run_listing_index(selected_lottery)
            except Exception:
                return _error(503, "REPLAY_BACKFILL_UNAVAILABLE")
        else:
            try:
                legacy_rows = store.list_runs(lottery_type=selected_lottery)
            except Exception:
                return _error(503, "REPLAY_BACKFILL_UNAVAILABLE")
            run_index = [
                (str(row.get("run_id", "")), str(row.get("created_at", "")))
                for row in legacy_rows
            ]
        filters: JsonObject = {"lottery_type": selected_lottery}
        checksum = hashlib.sha256(canonical_json(run_index).encode()).hexdigest()
        try:
            offset = _read_cursor(cursor, "runs", checksum, filters)
        except ValueError:
            return _error(422, "INVALID_CURSOR_OR_FILTER")
        if offset > len(run_index):
            return _error(422, "INVALID_CURSOR_OR_FILTER")

        if isinstance(store, ReplayHistoryPageStore):
            try:
                page = store.run_listing_page(selected_lottery, offset=offset, limit=limit)
            except Exception:
                return _error(503, "REPLAY_BACKFILL_UNAVAILABLE")
        else:
            page: list[JsonObject] = []
            for legacy_row in legacy_rows[offset : offset + limit]:
                legacy_sources = legacy_row.get("sources")
                sources: list[object] = (
                    cast(list[object], legacy_sources)
                    if isinstance(legacy_sources, list)
                    else []
                )
                selected_source: object | None = sources[0] if len(sources) == 1 else None
                if len(sources) != 1:
                    for source in sources:
                        if isinstance(source, dict):
                            candidate = cast(dict[str, object], source)
                            if candidate.get("source_kind") == "CAUSAL_HISTORY":
                                continue
                            selected_source = candidate
                            break
                main_source = (
                    cast(JsonObject, selected_source)
                    if isinstance(selected_source, dict)
                    else None
                )
                page.append(
                    {
                        **{key: value for key, value in legacy_row.items() if key != "sources"},
                        "source_count": len(sources),
                        "main_source": main_source,
                    }
                )
        next_offset = offset + len(page)
        return {
            "items": page,
            "total_count": len(run_index),
            "next_cursor": (
                _write_cursor("runs", checksum, filters, next_offset)
                if next_offset < len(run_index)
                else None
            ),
        }

    @router.get(
        "/runs/{run_id}",
        response_model=None,
        responses={422: {"model": ApiValidationErrorResponse | ReplayBackfillErrorResponse}},
    )
    def progress(run_id: str) -> JsonObject | JSONResponse:
        if store is None:
            return _error(503, "REPLAY_BACKFILL_NOT_CONFIGURED")
        try:
            return store.summary(run_id)
        except KeyError:
            return _error(404, "REPLAY_BACKFILL_RUN_NOT_FOUND")
        except Exception:
            return _error(503, "REPLAY_BACKFILL_UNAVAILABLE")

    return router


_K3_COMPARISON_RUN = "779b5522cc2c7400fb03256199726f07d1c23c396f0e6ad9abd536e5485e9f2e"
_K3_COMPARISON_STRATEGIES = {
    "optimizer": (
        "research_biglotto__k3_nonoverlap_optimizer_candidate_20261116",
        "legacy_biglotto__biglotto_3bet_optimizer__2835d6cb20c5",
    ),
    "ecp": (
        "research_biglotto__k3_nonoverlap_ecp_candidate_20261116",
        "legacy_biglotto__test_ecp__c9d5ac6decdd",
    ),
}


def _build_k3_comparison(store: SQLiteBackfillStore, strategy: str) -> JsonObject:
    """Pair the fixed cohort by saved source identity; never pick an arbitrary run."""
    new_id, old_id = _K3_COMPARISON_STRATEGIES[strategy]
    candidates, originals = store.k3_comparison_payloads(_K3_COMPARISON_RUN, new_id, old_id)
    if not candidates:
        raise KeyError("candidate run not available")
    by_cell: dict[str, JsonObject] = {}
    by_target: dict[str, list[JsonObject]] = {}
    for record in originals:
        identity = cast(JsonObject, record["identity"])
        by_cell[cast(str, identity["cell_identity"])] = record
        by_target.setdefault(cast(str, identity["target_draw_id"]), []).append(record)

    rows: list[JsonObject] = []
    seen: set[str] = set()
    old_wins = new_wins = old_only = new_only = paired = 0
    fair = Fraction()
    complete_fair = True
    for record in candidates:
        identity = cast(JsonObject, record["identity"])
        payload = cast(JsonObject, record["payload"])
        target = cast(str, identity["target_draw_id"])
        if target in seen:
            raise ValueError("duplicate candidate target")
        seen.add(target)
        source = _as_json_object(payload.get("strategy_source")) or {}
        original_source = _as_json_object(source.get("original_source_identity")) or {}
        original_cell = original_source.get("cell_identity")
        chosen: JsonObject | None = None
        status = "MISSING_OR_AMBIGUOUS"
        if isinstance(original_cell, str) and original_cell:
            chosen = by_cell.get(original_cell)
            if chosen is not None:
                status = "ORIGINAL_CELL"
        elif source.get("source_locator") and original_source:
            matches: list[JsonObject] = []
            for possible in by_target.get(target, []):
                old_payload = cast(JsonObject, possible["payload"])
                old_source = _as_json_object(old_payload.get("strategy_source")) or {}
                if (
                    old_source.get("source_locator") == source.get("source_locator")
                    and old_source.get("original_source_identity") == original_source
                    and old_payload.get("winning_numbers") == payload.get("winning_numbers")
                ):
                    matches.append(possible)
            if len(matches) == 1:
                chosen = matches[0]
                status = "SOURCE_EVIDENCE"
        new_view = _prediction_item(payload, {**identity, "run_id": _K3_COMPARISON_RUN}, None)
        old_view: JsonObject | None = None
        old_cell_id: str | None = None
        if chosen is not None:
            old_identity = cast(JsonObject, chosen["identity"])
            old_payload = cast(JsonObject, chosen["payload"])
            if (
                old_identity.get("target_draw_id") != target
                or old_identity.get("target_draw_date") != identity.get("target_draw_date")
                or old_identity.get("strategy_id") != old_id
                or source.get("original_strategy_id") != old_id
                or source.get("original_strategy_version") != old_identity.get("strategy_version")
                or old_payload.get("winning_numbers") != payload.get("winning_numbers")
                or any(
                    key in original_source and original_source[key] != old_identity.get(key)
                    for key in ("dataset_identity", "execution_version", "result_identity")
                )
            ):
                status = "SOURCE_MISMATCH"
            else:
                old_cell_id = cast(str, old_identity["cell_identity"])
                run_ids = cast(list[str], chosen.get("run_ids", []))
                recorded_run = old_payload.get("run_id")
                selected_run = (
                    recorded_run
                    if isinstance(recorded_run, str) and recorded_run in run_ids
                    else (run_ids[0] if run_ids else None)
                )
                old_view = _prediction_item(
                    old_payload, {**old_identity, "run_id": selected_run}, None
                )
                old_win = old_view.get("portfolio_any_prize")
                new_win = new_view.get("portfolio_any_prize")
                if type(old_win) is bool and type(new_win) is bool:
                    paired += 1
                    old_wins += int(old_win)
                    new_wins += int(new_win)
                    old_only += int(old_win and not new_win)
                    new_only += int(new_win and not old_win)
                    try:
                        old_q = cast(JsonObject, payload["fair_old_q"])
                        new_q = cast(JsonObject, payload["fair_new_q"])
                        fair += Fraction(int(new_q["numerator"]), int(new_q["denominator"]))
                        fair -= Fraction(int(old_q["numerator"]), int(old_q["denominator"]))
                    except (KeyError, TypeError, ValueError, ZeroDivisionError):
                        complete_fair = False
                else:
                    status = "UNSCORED"
        rows.append(
            {
                "target_draw_number": target,
                "target_draw_date": identity["target_draw_date"],
                "match_status": status,
                "source_segment": source.get("source_segment"),
                "original_source_run_id": source.get("original_source_run_id"),
                "old_cell_identity": old_cell_id,
                "old": old_view,
                "new": new_view,
            }
        )
    fair_value = float(fair) if complete_fair and paired else None
    return {
        "run_id": _K3_COMPARISON_RUN,
        "strategy": strategy,
        "target_count": len(rows),
        "paired_count": paired,
        "unmatched_count": len(rows) - paired,
        "old_wins": old_wins,
        "new_wins": new_wins,
        "old_only": old_only,
        "new_only": new_only,
        "fair_delta": fair_value,
        "observed_minus_fair": (
            new_wins - old_wins - fair_value if fair_value is not None else None
        ),
        "rows": rows,
    }


def _historical_prize_tier(identity: JsonObject, hit: JsonObject) -> object:
    """Correct the old Big Lotto 2+special projection without rewriting stored results."""
    tier = hit.get("prize_tier")
    if identity.get("lottery_type") == LotteryType.BIG_LOTTO.value and tier == "NO_PRIZE":
        return None
    draw = identity.get("target_draw_id")
    if (
        identity.get("lottery_type") == LotteryType.BIG_LOTTO.value
        and type(draw) is str
        and draw.isascii()
        and draw.isdecimal()
        and int(draw) < 103000081
        and type(hit.get("zone1_hits")) is int
        and hit.get("zone1_hits") == 2
        and hit.get("zone2_hit") is True
        and tier == "SEVENTH"
    ):
        return None
    return tier


def _prediction_item(
    payload: JsonObject,
    identity: JsonObject,
    cutoff_source: JsonObject | None,
    portfolio_context: JsonObject | None = None,
) -> JsonObject:
    raw_tickets: object = payload.get("predicted_tickets", [])
    raw_hits: object = payload.get("hit_details", [])
    tickets_are_array = isinstance(raw_tickets, list)
    hits_are_array = isinstance(raw_hits, list)
    tickets: list[JsonObject] = []
    hits: list[JsonObject] = []
    invalid_entry = False
    if tickets_are_array:
        for raw_ticket in cast(list[object], raw_tickets):
            ticket = _as_json_object(raw_ticket)
            if ticket is None:
                invalid_entry = True
            else:
                tickets.append(ticket)
    if hits_are_array:
        for raw_hit in cast(list[object], raw_hits):
            hit = _as_json_object(raw_hit)
            if hit is None:
                invalid_entry = True
            else:
                hits.append(hit)
    identity_matches = tickets_are_array and hits_are_array and not invalid_entry
    hits_by_position: dict[int, JsonObject] = {}
    ambiguous_hit_positions: set[int] = set()
    for hit in hits:
        raw_position: object = hit.get("ticket_position")
        if type(raw_position) is not int:
            continue
        position = raw_position
        if position in hits_by_position:
            ambiguous_hit_positions.add(position)
            hits_by_position.pop(position)
        elif position not in ambiguous_hit_positions:
            hits_by_position[position] = hit
    if ambiguous_hit_positions:
        identity_matches = False
    elif (
        tickets and len(hits) == len(tickets) and all("ticket_position" not in hit for hit in hits)
    ):
        # ReplayEvaluation rows are serialized in ticket order and do not carry
        # ticket_position; bind that legacy shape only when the arrays align.
        hits_by_position = {index: hit for index, hit in enumerate(hits, start=1)}
    identity_fields = (
        "lottery_type",
        "target_draw_id",
        "target_draw_date",
        "strategy_id",
        "strategy_version",
    )
    identity_matches = identity_matches and all(
        payload.get(key) == identity.get(key) for key in identity_fields
    )
    identity_has_run_id = isinstance(identity.get("run_id"), str)
    identity_matches = identity_matches and identity_has_run_id
    if "run_id" in payload and payload["run_id"] != identity.get("run_id"):
        identity_matches = False
    if "cell_identity" in payload and payload["cell_identity"] != identity.get("cell_identity"):
        identity_matches = False
    for ticket in tickets:
        if not _ticket_claims_identity_match(ticket, identity, ticket.get("ticket_position")):
            identity_matches = False
    legacy_positional_hits = bool(
        tickets and len(hits) == len(tickets) and all("ticket_position" not in hit for hit in hits)
    )
    for index, hit in enumerate(hits, start=1):
        position = hit.get("ticket_position")
        if type(position) is not int and legacy_positional_hits:
            position = index
        if not _ticket_claims_identity_match(hit, identity, position):
            identity_matches = False
    predicted: list[JsonObject] = []
    for ticket in tickets:
        position = ticket.get("ticket_position")
        raw_main_numbers: object = ticket.get("main_numbers")
        main_numbers: list[int] | None = None
        if type(raw_main_numbers) is list and all(
            type(number) is int for number in cast(list[object], raw_main_numbers)
        ):
            main_numbers = cast(list[int], raw_main_numbers)
        valid_position = position if type(position) is int and position > 0 else None
        hit = (
            hits_by_position.get(position, {})
            if (
                type(position) is int
                and position not in ambiguous_hit_positions
                and identity_matches
            )
            else {}
        )
        ticket_identity = {
            "lottery_type": identity["lottery_type"],
            "run_id": identity.get("run_id"),
            "target_draw_id": identity["target_draw_id"],
            "strategy_id": identity["strategy_id"],
            "strategy_version": identity["strategy_version"],
            "ticket_position": valid_position,
        }
        predicted.append(
            {
                "ticket_position": valid_position,
                "ticket_identity": (
                    ticket_identity if valid_position is not None and identity_has_run_id else None
                ),
                "main_numbers": main_numbers,
                "special_numbers": (
                    [] if ticket.get("special_number") is None else [ticket["special_number"]]
                ),
                "main_hit_count": hit.get("zone1_hits"),
                "special_hit": hit.get("zone2_hit"),
                "prize_tier": _historical_prize_tier(identity, hit),
            }
        )
    winning = payload.get("winning_numbers", {})
    training = payload.get("training", {})
    winning = {} if type(winning) is not dict else cast(JsonObject, winning)
    training = {} if type(training) is not dict else cast(JsonObject, training)
    evaluated = [
        ticket
        for ticket in predicted
        if type(ticket.get("main_hit_count")) is int
        and type(ticket.get("special_hit")) is bool
        and "prize_tier" in ticket
    ]
    fully_evaluated = bool(predicted) and len(evaluated) == len(predicted)
    ticket_positions: list[int] = []
    ticket_evidence_complete = tickets_are_array and len(predicted) == len(tickets)
    for ticket in predicted:
        position = ticket.get("ticket_position")
        numbers = ticket.get("main_numbers")
        if type(position) is not int or position < 1 or type(numbers) is not list or not numbers:
            ticket_evidence_complete = False
            continue
        ticket_positions.append(position)
    if len(set(ticket_positions)) != len(ticket_positions):
        ticket_evidence_complete = False
    source = payload.get("strategy_source", {})
    source = {} if type(source) is not dict else cast(JsonObject, source)
    strategy_fingerprint = payload.get("strategy_fingerprint")
    source_identity = (
        source.get("source_identity") or source.get("fingerprint") or strategy_fingerprint
    )
    prediction_cutoff = _prediction_cutoff(
        payload,
        identity,
        cutoff_source,
        identity_matches=identity_matches,
    )
    context = portfolio_context or {}
    research_portfolio_qualification = assess_research_portfolio(
        cast(object, raw_tickets),
        context.get("expected_count"),
        source_bound=context.get("source_bound") is True and identity_matches,
        execution_status=payload.get("execution_status"),
    )
    return {
        "lottery_type": identity["lottery_type"],
        "run_id": identity.get("run_id"),
        "strategy_id": identity["strategy_id"],
        "strategy_version": identity["strategy_version"],
        "target_draw_number": identity["target_draw_id"],
        "target_draw_date": identity["target_draw_date"],
        "identity_status": "VERIFIED" if identity_matches else "UNTRUSTED",
        "prediction_status": payload["execution_status"],
        "source_history_provenance_status": parse_source_history_provenance_status(
            payload.get(
                "source_history_provenance_status",
                SourceHistoryProvenanceStatus.UNKNOWN.value,
            )
        ).value,
        "research_portfolio_qualification": research_portfolio_qualification,
        "predicted_tickets": predicted,
        "actual_main_numbers": winning.get("main_numbers", []),
        "actual_special_numbers": (
            [] if winning.get("special_number") is None else [winning["special_number"]]
        ),
        "evaluation_status": (
            "UNTRUSTED"
            if not identity_matches
            else ("EVALUATED" if fully_evaluated else ("PARTIAL" if evaluated else "NOT_EVALUATED"))
        ),
        "portfolio_any_prize": (
            any(ticket.get("prize_tier") is not None for ticket in predicted)
            if fully_evaluated and ticket_evidence_complete and identity_matches
            else None
        ),
        "uniform_eight_reference": (
            uniform_eight_reference(payload, identity)
            if identity.get("lottery_type") == LotteryType.BIG_LOTTO.value
            else None
        ),
        "research_main_three": main_three_reference(payload, identity),
        "best_main_hits": (
            max(ticket["main_hit_count"] for ticket in predicted)
            if fully_evaluated and ticket_evidence_complete and identity_matches
            else None
        ),
        "source_kind": source.get("source_kind", source.get("source", "NATIVE_REPLAY")),
        "lifecycle_status": source.get("lifecycle_status", "UNKNOWN"),
        "data_status": source.get(
            "data_status",
            "ARTIFACT_ONLY" if payload["execution_status"] == "ARTIFACT_ONLY" else "REBUILDABLE",
        ),
        "prediction_cutoff": prediction_cutoff,
        "source_identity": source_identity,
        "source_hash": source.get("source_sha256") or strategy_fingerprint,
        "strategy_fingerprint": strategy_fingerprint,
        "dataset_identity": payload.get("dataset_identity"),
        "history_fingerprint": payload.get("history_fingerprint"),
        "engine_version": payload.get("engine_version"),
        "execution_version": payload.get("execution_version"),
        "training": {
            "training_status": training.get("training_status") or "UNKNOWN",
            "model_version": training.get("model_version"),
            "training_cutoff": training.get("training_cutoff"),
            "training_artifact_id": training.get("training_artifact_id"),
            **{
                key: training[key]
                for key in (
                    "training_cutoff_draw_id",
                    "validation_first_draw_id",
                    "validation_last_draw_id",
                    "validation_draw_count",
                )
                if key in training
            },
        },
    }


def _ticket_claims_identity_match(
    item: JsonObject, identity: JsonObject, ticket_position: object
) -> bool:
    fields = (
        "lottery_type",
        "run_id",
        "target_draw_id",
        "strategy_id",
        "strategy_version",
    )
    for key in fields:
        if key in item and item[key] != identity.get(key):
            return False
    nested_identity = item.get("identity")
    if nested_identity is not None:
        if type(nested_identity) is not dict:
            return False
        nested = cast(JsonObject, nested_identity)
        if any(nested.get(key) != identity.get(key) for key in fields):
            return False
        if nested.get("ticket_position") != ticket_position:
            return False
    return type(ticket_position) is int and ticket_position > 0


def _prediction_cutoff(
    payload: JsonObject,
    identity: JsonObject,
    source: JsonObject | None,
    *,
    identity_matches: bool,
) -> JsonObject:
    result: JsonObject = {
        "status": "UNKNOWN",
        "draw_number": None,
        "draw_date": None,
        "source_identity": None,
        "source_locator": None,
        "source_hash": None,
        "history_draw_count": None,
        "reason_code": "CUTOFF_SOURCE_NOT_RECORDED",
    }
    if not identity_matches:
        result["status"] = "UNTRUSTED"
        result["reason_code"] = "PREDICTION_IDENTITY_CONFLICT"
        return result

    cutoff_id = payload.get("cutoff_draw_id")
    cutoff_date = payload.get("cutoff_draw_date")
    if cutoff_id is None and cutoff_date is None:
        return result
    if type(cutoff_id) is not str or type(cutoff_date) is not str:
        result["status"] = "UNTRUSTED"
        result["reason_code"] = "INCOMPLETE_CUTOFF_IDENTITY"
        return result
    try:
        parsed_cutoff_date = date.fromisoformat(cutoff_date)
        parsed_target_date = date.fromisoformat(identity["target_draw_date"])
        cutoff_number = int(cutoff_id)
        target_number = int(identity["target_draw_id"])
    except (TypeError, ValueError):
        result["status"] = "UNTRUSTED"
        result["reason_code"] = "INVALID_CUTOFF_IDENTITY"
        return result
    if cutoff_number >= target_number or parsed_cutoff_date >= parsed_target_date:
        result["status"] = "UNTRUSTED"
        result["reason_code"] = "CUTOFF_NOT_BEFORE_TARGET"
        return result

    history_hash = payload.get("history_fingerprint")
    history_count = payload.get("history_count")
    source_identity = f"causal-history:{identity['cell_identity']}"
    source_locator = (
        f"replay-input://{identity['run_id']}/{identity['cell_identity']}"
        f"?history_draw_count={history_count}"
    )
    if (
        type(history_hash) is not str
        or len(history_hash) != 64
        or any(character not in "0123456789abcdef" for character in history_hash.lower())
        or type(history_count) is not int
        or history_count < 1
        or type(payload.get("dataset_identity")) is not str
    ):
        result["status"] = "UNTRUSTED"
        result["reason_code"] = "CUTOFF_INPUT_IDENTITY_CONFLICT"
        return result
    if source is None:
        result["reason_code"] = "PREDICTION_INPUT_NOT_RECORDED"
        return result
    if (
        source.get("source_identity") != source_identity
        or source.get("source_kind") != "CAUSAL_HISTORY"
        or source.get("source_locator") != source_locator
        or source.get("source_hash") != history_hash
        or source.get("artifact_only") is not False
    ):
        result["status"] = "UNTRUSTED"
        result["reason_code"] = "CUTOFF_SOURCE_RECORD_CONFLICT"
        return result
    result.update(
        {
            "status": "VERIFIED",
            "draw_number": cutoff_id,
            "draw_date": cutoff_date,
            "source_identity": source_identity,
            "source_locator": source_locator,
            "source_hash": history_hash,
            "history_draw_count": history_count,
            "reason_code": None,
        }
    )
    return result


def _contract_lifecycle(status: ReplayLifecycleStatus) -> str:
    if status is ReplayLifecycleStatus.UNREGISTERED_IDENTIFIED:
        return "UNREGISTERED"
    if status in {
        ReplayLifecycleStatus.ARTIFACT_ONLY,
        ReplayLifecycleStatus.CODE_ONLY,
        ReplayLifecycleStatus.IDEA,
        ReplayLifecycleStatus.RETIRED,
    }:
        return "OFFLINE"
    return status.value


def _training_status(item: ReplayStrategyInventoryItem) -> str:
    if item.replay_data_status is ReplayDataStatus.ARTIFACT_ONLY:
        return "HISTORICAL_ARTIFACT"
    return "NOT_TRAINABLE"


def _encode(value: JsonObject) -> str:
    data = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _decode(value: str) -> JsonObject:
    raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    decoded: object = json.loads(raw)
    result = _as_json_object(decoded)
    if result is None:
        raise ValueError("cursor must be an object")
    return result


def _write_cursor(kind: str, checksum: str, filters: JsonObject, offset: int) -> str:
    return _encode({"kind": kind, "checksum": checksum, "filters": filters, "offset": offset})


def _read_cursor(cursor: str | None, kind: str, checksum: str, filters: JsonObject) -> int:
    if cursor is None:
        return 0
    state = _decode(cursor)
    if state.get("kind") != kind or state.get("checksum") != checksum:
        raise ValueError("cursor snapshot changed")
    if state.get("filters") != filters:
        raise ValueError("cursor filters changed")
    offset = state.get("offset")
    if type(offset) is not int or offset < 0:
        raise ValueError("invalid cursor offset")
    return offset


def _error(status: int, code: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error_code": code})


def create_app() -> FastAPI:
    """Use only the explicit LOTTOLAB_REPLAY_BACKFILL_DB candidate path."""
    configured = os.environ.get("LOTTOLAB_REPLAY_BACKFILL_DB")
    store = ReplayHistoryPageStore(Path(configured), read_only=True) if configured else None
    app = FastAPI(title="LottoLab Replay Backfill Results", version="1")
    app.include_router(
        create_replay_backfill_router(
            store, read_only_preview_store=read_only_preview_store_from_environment()
        )
    )
    return app
