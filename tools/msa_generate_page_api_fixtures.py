"""Generate deterministic frontend contract fixtures from synthetic backend APIs."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import argparse
import hashlib
import json
import tempfile
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol, cast
from unittest.mock import patch
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pytest import MonkeyPatch

from lottolab.application.historical_queries import (
    HistoricalRunPage,
    HistoricalRunSummary,
    HistoricalStrategySummary,
    HistoricalStrategySummaryList,
)
from lottolab.application.multiwindow_success_windows import (
    MultiWindowSource,
    StrategySource,
    TargetOutcome,
    source_with_default_null_contract,
)
from lottolab.application.p638_historical import P638RunPage, P638RunSummary
from lottolab.application.ports import (
    MultiWindowSuccessSourceReader,
    P638HistoricalQueryRepository,
    ReplayScoringProjectionReader,
    T539HistoricalQueryRepository,
)
from lottolab.application.t539_historical import T539RunPage, T539RunSummary
from lottolab.application.use_cases.generate_live_zone_split_bets import (
    GenerateLiveZoneSplitBets,
)
from lottolab.application.use_cases.score_replay_artifact import ScoreReplayArtifact
from lottolab.domain.draws import LotteryType
from lottolab.domain.replay_predictions import ReplayTarget
from lottolab.domain.replay_scoring import (
    ReplayTargetOutcome,
    ReplayTargetOutcomeReadReason,
    ReplayTargetOutcomeReadResult,
)
from lottolab.domain.replay_scoring_projection import (
    ReplayOverallAggregateProjection,
    ReplayScoredPredictionProjection,
    ReplayScoringRunProjection,
    ReplayStrategyAggregateProjection,
)
from lottolab.evidence.replay_artifact import (
    build_replay_artifact,
    build_replay_prediction_snapshot,
)
from lottolab.evidence.replay_scoring_artifact import (
    ReplayScoringArtifact,
    build_replay_scoring_artifact,
)
from lottolab.infrastructure.b649_research_board_v2_reader import (
    B649ResearchBoardV2Dataset,
    B649ResearchBoardV2Reader,
)
from lottolab.infrastructure.imports.csv_draws import PARSER_VERSION
from lottolab.infrastructure.persistence.draw_schema import (
    DATA_DIRECTORY_ENV,
    LocalDataPaths,
    resolve_local_data_paths,
)
from lottolab.infrastructure.persistence.replay_backfill_store import SQLiteBackfillStore
from lottolab.interfaces.api.app import create_app
from lottolab.interfaces.api.b649_research_board_v2 import create_b649_research_board_v2_router
from lottolab.strategies.live.biglotto_zone_split import LiveZoneSplitResult

ENDPOINTS = {
    "strategies": "/api/v1/strategies",
    "strategy-overview": "/api/v1/strategy-overview",
    "strategy-evidence": "/api/v1/strategy-evidence",
    "strategy-matrix-structural": "/api/v1/strategy-matrix/structural",
}
REPLAY_BACKFILL_ENDPOINT = (
    "replay-backfill-strategies",
    "/api/v1/replay-backfill/strategies?lottery_type=BIG_LOTTO&limit=1",
)
P638_RUNS_ENDPOINT = ("p638-runs", "/api/v1/p638-historical/runs?limit=1&offset=0")
T539_RUNS_ENDPOINT = ("t539-runs", "/api/v1/t539-historical/runs?limit=1&offset=0")
DRAW_HISTORY_ENDPOINT = ("draws", "/api/v1/draws?lottery_type=BIG_LOTTO&page=1&page_size=1")
MULTIWINDOW_ENDPOINT = (
    "multiwindow-success-windows",
    "/api/v1/t539-historical/runs/SYNTHETIC_T539_RUN/success-windows",
)
REPLAY_PORTFOLIO_ENDPOINT = "/api/v1/replay-rankings/optimal"
REPLAY_SCORING_ENDPOINT = "replay-scoring-overall-aggregate"
B649_SUMMARY_ENDPOINT = ("b649-multi-ticket-records", "/api/v1/b649-multi-ticket-records/summary")
CANONICAL_FORECAST_ENDPOINT = ("b649-canonical-forecast", "/api/b649/canonical-forecast/current")
NATIVE_FORECAST_ENDPOINT = (
    "b649-native-forecast",
    "/api/b649/native-forecast/current?target_draw_number=115000087&target_draw_date=2026-09-11",
)
RESEARCH_BACKTEST_SUMMARY_ENDPOINT = (
    "b649-research-backtest-summary",
    "/api/v1/b649-research-backtests/summary",
)
HISTORICAL_IMPORTS_ENDPOINT = (
    "historical-imports",
    "/api/v1/historical-results/runs?limit=1&offset=0",
)
HISTORICAL_RESULT_STRATEGIES_ENDPOINT = (
    "historical-result-strategies",
    "/api/v1/historical-results/runs/synthetic-historical-run/strategies?ticket_count=10",
)
HISTORICAL_PREFIX_RANKINGS_ENDPOINT = (
    "historical-prefix-analytics-rankings",
    "/api/v1/historical-prefix-analytics/rankings?top_k=2",
)
LIVE_ZONE_SPLIT_ENDPOINT = ("live-zone-split-bets", "/api/v1/live-zone-split-bets")

DEFAULT_OUTPUT_DIR = Path(__file__).resolve().parents[1] / "frontend/src/api/__fixtures__"


class _Response(Protocol):
    status_code: int

    def json(self) -> Any: ...


class _Client(Protocol):
    def get(self, url: str) -> _Response: ...

    def post(self, url: str, *, json: Any) -> _Response: ...


def _canonical_json(value: Any) -> str:
    round_tripped = json.loads(json.dumps(value, ensure_ascii=False))
    return json.dumps(
        round_tripped, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ) + "\n"


def _fixture_p638_run() -> P638RunSummary:
    return P638RunSummary(
        run_id="synthetic-p638-run",
        import_identity_sha256="1" * 64,
        manifest_sha256="2" * 64,
        contract_version="p638-fixture-v1",
        source_run_id="synthetic-source-run",
        source_replay_sha256="3" * 64,
        source_draw_db_sha256="4" * 64,
        source_commit_oid="synthetic-commit",
        source_content_sha256="5" * 64,
        second_zone_ssot_version="synthetic-zone-v1",
        status="COMPLETE",
        started_at="2026-01-01T00:00:00Z",
        completed_at="2026-01-01T00:00:01Z",
        strategy_count=1,
        draw_count=1,
        complete_target_count=1,
        excluded_target_count=0,
        failed_target_count=0,
        ticket_count=1,
        first_draw_number="900000001",
        first_draw_date="2020-01-01",
        last_draw_number="900000001",
        last_draw_date="2020-01-01",
    )


class _P638RunRepository:
    def list_runs(self, *, limit: int, offset: int) -> P638RunPage:
        return P638RunPage((_fixture_p638_run(),), 1, limit, offset)


def _p638_factory() -> P638HistoricalQueryRepository:
    return cast(P638HistoricalQueryRepository, _P638RunRepository())


def _fixture_t539_run() -> T539RunSummary:
    return T539RunSummary(
        run_id="synthetic-t539-run",
        schema_version="t539-fixture-v1",
        lottery_type="DAILY_539",
        source_endpoint="synthetic-fixture",
        source_sha256="6" * 64,
        as_of_date="2026-01-01",
        adapter_source_commit="synthetic-commit",
        strategy_set_fingerprint="7" * 64,
        status="COMPLETE",
        strategy_count=1,
        draw_count=1,
        eligible_target_count=1,
        ticket_count=1,
        failure_count=0,
        first_draw_id="900000001",
        first_draw_date="2020-01-01",
        last_draw_id="900000001",
        last_draw_date="2020-01-01",
    )


class _T539RunRepository:
    def list_runs(self, *, limit: int, offset: int) -> T539RunPage:
        return T539RunPage((_fixture_t539_run(),), 1, limit, offset)


def _t539_factory() -> T539HistoricalQueryRepository:
    return cast(T539HistoricalQueryRepository, _T539RunRepository())


class _HistoricalRunRepository:
    def list_runs(self, query: Any) -> HistoricalRunPage:
        item = HistoricalRunSummary(
            run_id="synthetic-historical-run",
            import_identity_sha256="a" * 64,
            manifest_sha256="b" * 64,
            contract_version="historical-import-v1",
            source_kind="SYNTHETIC_FIXTURE",
            source_repository="fixture://historical-results",
            source_commit_oid="c" * 40,
            source_artifact_sha256="c" * 64,
            dataset_identity="synthetic-dataset",
            dataset_sha256="d" * 64,
            legacy_run_id=None,
            lottery_type="BIG_LOTTO",
            started_at="2026-01-01T00:00:00Z",
            completed_at="2026-01-01T00:00:01Z",
            strategy_count=1,
            draw_count=1,
            portfolio_count=1,
        )
        return HistoricalRunPage((item,), 1, query.limit, query.offset)

    def list_strategies(
        self, run_id: str, *, ticket_count: int
    ) -> HistoricalStrategySummaryList | None:
        if run_id != "synthetic-historical-run":
            return None
        item = HistoricalStrategySummary(
            strategy_snapshot_id="synthetic-strategy-snapshot",
            strategy_id="synthetic_strategy",
            effective_strategy_id="synthetic_strategy",
            strategy_version="v1",
            replicate=1,
            identity_kind="SYNTHETIC_TEST_ONLY",
            governance_status="CANDIDATE",
            alias_of_strategy_id=None,
            equivalence_group=None,
            nested_prefix_supported=True,
            ticket_count=ticket_count,
            evaluated_draws=1,
            complete_portfolios=1,
            m4plus_hit_count=0,
        )
        return HistoricalStrategySummaryList(run_id, ticket_count, (item,))


def _historical_run_factory() -> Any:
    return _HistoricalRunRepository()


def _synthetic_live_zone_split(num_bets: int) -> LiveZoneSplitResult:
    bets = tuple(
        tuple(((offset + index) % 49) + 1 for offset in range(6))
        for index in range(num_bets)
    )
    unique_numbers = {number for bet in bets for number in bet}
    return LiveZoneSplitResult(
        bets=bets,
        coverage_rate=round(len(unique_numbers) / 49, 4),
        total_unique_numbers=len(unique_numbers),
        method="synthetic-live-zone-v1",
        philosophy="fixed synthetic backend response",
    )


class _B649ResearchBoardReader:
    def read(self) -> B649ResearchBoardV2Dataset:
        return B649ResearchBoardV2Dataset(
            source_manifest_sha256="aae584e9b4d991d549e1eacb378f5df7170c50ca3be804407cfaaed0f5125411",
            source_authority_commit="fe3aa81d3844ac11d4360447c243e90fe4a6613a",
            observed_checkout_head="b4e11ebd0981d549ce70055e70f8fbd0065cd2dd",
            method_version_count=1,
            inventory_records=({"evaluation_cohort": "SYNTHETIC"},),
            method_records=(),
            ranking_records=(),
            metrics_availability_counts={"AVAILABLE": 1, "UNAVAILABLE": 0, "NOT_APPLICABLE": 0},
            research_status_counts={"SYNTHETIC": 1},
            windows=("FULL", "RECENT_750", "RECENT_300", "RECENT_50"),
            k_values=(5, 10, 20),
            prize_metrics=("OFFICIAL_ANY_PRIZE",),
            comparison_group_count=1,
            comparable_group_count=1,
            duplicate_output_groups=0,
        )


def _fixture_multiwindow_source() -> MultiWindowSource:
    observations = tuple(
        TargetOutcome(
            target_id=str(900000001 + index),
            target_date=(date(2020, 1, 1) + timedelta(days=index)).isoformat(),
            cutoff_draw_id=None if index == 0 else str(900000000 + index),
            cutoff_draw_date=(
                None if index == 0 else (date(2019, 12, 31) + timedelta(days=index)).isoformat()
            ),
            target_order=index,
            cutoff_order=None if index == 0 else index - 1,
            native_ticket_count=1,
            ticket_count=1,
            winning_ticket_count=0,
            tier_counts=(),
        )
        for index in range(55)
    )
    strategy = StrategySource(
        strategy_id="synthetic_strategy",
        strategy_version="v1",
        native_ticket_count=1,
        min_history=0,
        observations=observations,
    )
    source = source_with_default_null_contract(
        lottery_type="DAILY_539",
        run_id="SYNTHETIC_T539_RUN",
        schema_version="synthetic-v1",
        source_sha256="8" * 64,
        source_commit="synthetic-commit",
        strategy_set_fingerprint="9" * 64,
        status="COMPLETE",
        draw_count=55,
        strategies=(strategy,),
        source_authority="SYNTHETIC_TEST_SOURCE",
    )
    return replace(source, selection_end_draw_id="900000055")


class _MultiWindowReader:
    def __init__(self, source: MultiWindowSource) -> None:
        self.source = source

    def load_source(self, run_id: str) -> MultiWindowSource | None:
        return self.source if run_id == self.source.run_id else None


class _OutcomeReader:
    def __init__(self, outcomes: dict[str, ReplayTargetOutcome]) -> None:
        self.outcomes = outcomes

    def load_target_outcome(
        self, lottery_type: LotteryType, target_draw_number: str
    ) -> ReplayTargetOutcomeReadResult:
        if lottery_type is not LotteryType.BIG_LOTTO:
            return ReplayTargetOutcomeReadResult.not_found(
                ReplayTargetOutcomeReadReason.TARGET_OUTCOME_NOT_FOUND
            )
        outcome = self.outcomes.get(target_draw_number)
        if outcome is None:
            return ReplayTargetOutcomeReadResult.not_found(
                ReplayTargetOutcomeReadReason.TARGET_OUTCOME_NOT_FOUND
            )
        return ReplayTargetOutcomeReadResult.found(outcome)


def _fixture_scoring_artifact() -> ReplayScoringArtifact:
    targets = (ReplayTarget("900000101", date(2020, 2, 1)),)
    strategy_id = "synthetic_strategy"
    main_numbers = (1, 2, 3, 4, 5, 6)
    snapshots = tuple(
        build_replay_prediction_snapshot(
            dataset_id="synthetic-dataset",
            dataset_version="v1",
            lottery_type=LotteryType.BIG_LOTTO,
            target=target,
            strategy_id=strategy_id,
            strategy_identity=(strategy_id, "Synthetic strategy", "v1"),
            history_status="OK",
            history_reason_code=None,
            causal_history=(),
            prediction_status="OK",
            prediction_reason_code=None,
            predicted_main_numbers=main_numbers,
        )
        for target in targets
    )
    source = build_replay_artifact(
        dataset_id="synthetic-dataset",
        dataset_version="v1",
        lottery_type=LotteryType.BIG_LOTTO,
        strategy_ids=(strategy_id,),
        targets=targets,
        snapshots=snapshots,
    )
    outcomes = {
        target.draw_number: ReplayTargetOutcome.create(
            lottery_type=LotteryType.BIG_LOTTO,
            target_draw_number=target.draw_number,
            target_draw_date=target.draw_date,
            winning_main_numbers=main_numbers,
            winning_special_number=7,
        )
        for target in targets
    }
    scored = ScoreReplayArtifact(_OutcomeReader(outcomes)).execute(source)
    return build_replay_scoring_artifact(
        source_artifact=source,
        scored_predictions=scored.scored_predictions,
        strategy_aggregates=scored.strategy_aggregates,
        overall_aggregate=scored.overall_aggregate,
    )


class _ReplayScoringReader:
    def __init__(self, artifact: ReplayScoringArtifact) -> None:
        self.artifact = artifact

    def get_run(self, scoring_artifact_payload_sha256: str) -> ReplayScoringRunProjection | None:
        if scoring_artifact_payload_sha256 != self.artifact.payload_sha256:
            return None
        return ReplayScoringRunProjection(
            scoring_artifact_schema_version=self.artifact.artifact_schema_version,
            scoring_artifact_payload_sha256=self.artifact.payload_sha256,
            source_replay_artifact_payload_sha256=self.artifact.source_replay_artifact_payload_sha256,
            dataset_id=self.artifact.dataset_id,
            dataset_version=self.artifact.dataset_version,
            lottery_type=self.artifact.lottery_type.value,
            target_count=len(self.artifact.target_identities),
            strategy_count=len(self.artifact.strategy_identities),
            scored_record_count=self.artifact.scored_record_count,
            overall_aggregate_sha256=self.artifact.overall_aggregate.aggregation_sha256,
        )

    def get_replay_scoring_artifact(
        self, scoring_artifact_payload_sha256: str
    ) -> ReplayScoringArtifact | None:
        if scoring_artifact_payload_sha256 != self.artifact.payload_sha256:
            return None
        return self.artifact

    def list_scored_predictions(
        self,
        scoring_artifact_payload_sha256: str,
        *,
        target_draw_number: str | None = None,
        strategy_id: str | None = None,
    ) -> tuple[ReplayScoredPredictionProjection, ...]:
        del scoring_artifact_payload_sha256, target_draw_number, strategy_id
        return ()

    def list_strategy_aggregates(
        self, scoring_artifact_payload_sha256: str
    ) -> tuple[ReplayStrategyAggregateProjection, ...]:
        del scoring_artifact_payload_sha256
        return ()

    def get_overall_aggregate(
        self, scoring_artifact_payload_sha256: str
    ) -> ReplayOverallAggregateProjection | None:
        if scoring_artifact_payload_sha256 != self.artifact.payload_sha256:
            return None
        aggregate = self.artifact.overall_aggregate
        return ReplayOverallAggregateProjection(
            run_payload_sha256=self.artifact.payload_sha256,
            source_snapshot_count=aggregate.source_snapshot_count,
            scored_count=aggregate.scored_count,
            history_closed_count=aggregate.history_closed_count,
            prediction_closed_count=aggregate.prediction_closed_count,
            target_outcome_not_found_count=aggregate.target_outcome_not_found_count,
            target_identity_mismatch_count=aggregate.target_identity_mismatch_count,
            first_prize_count=aggregate.first_prize_count,
            second_prize_count=aggregate.second_prize_count,
            third_prize_count=aggregate.third_prize_count,
            fourth_prize_count=aggregate.fourth_prize_count,
            fifth_prize_count=aggregate.fifth_prize_count,
            sixth_prize_count=aggregate.sixth_prize_count,
            seventh_prize_count=aggregate.seventh_prize_count,
            general_prize_count=aggregate.general_prize_count,
            no_prize_count=aggregate.no_prize_count,
            aggregate_sha256=aggregate.aggregation_sha256,
        )


def _replay_scoring_factory(artifact: ReplayScoringArtifact) -> Any:
    return lambda: cast(ReplayScoringProjectionReader, _ReplayScoringReader(artifact))


def _capture_canonical_forecast() -> dict[str, Any]:
    from tests.unit.test_b649_canonical_forecast_api import _client, _write_bundle

    with tempfile.TemporaryDirectory(prefix="page-api-canonical-") as temporary_root:
        monkeypatch = MonkeyPatch()
        try:
            health_path, _forecast_path, _portfolio_path = _write_bundle(Path(temporary_root))
            with _client(monkeypatch, health_path) as client:
                response = client.get(CANONICAL_FORECAST_ENDPOINT[1])
            if response.status_code != 200:
                raise RuntimeError(
                    f"{CANONICAL_FORECAST_ENDPOINT[0]} returned HTTP {response.status_code}"
                )
            return response.json()
        finally:
            monkeypatch.undo()


def _capture_native_forecast() -> dict[str, Any]:
    from tests.unit.test_research_live_forecast import native as native_fixture

    with tempfile.TemporaryDirectory(prefix="page-api-native-") as temporary_root:
        monkeypatch = MonkeyPatch()
        try:
            fixture_function = cast(Any, native_fixture).__wrapped__
            service, generate, _captured = fixture_function(
                Path(temporary_root).resolve(), monkeypatch
            )
            with patch(
                "lottolab.infrastructure.persistence.research_repository.uuid.uuid4",
                return_value=UUID("00000000-0000-0000-0000-000000000002"),
            ):
                generate("page-api-native-forecast-v1")
            database_directory = service.repository.paths.database.parent
            monkeypatch.setenv("LOTTOLAB_DATA_DIR", str(database_directory))
            monkeypatch.delenv("LOTTOLAB_REPLAY_BACKFILL_DB", raising=False)
            with TestClient(create_app()) as raw_client:
                response = cast(_Client, raw_client).get(NATIVE_FORECAST_ENDPOINT[1])
            if response.status_code != 200:
                raise RuntimeError(
                    f"{NATIVE_FORECAST_ENDPOINT[0]} returned HTTP {response.status_code}"
                )
            return response.json()
        finally:
            monkeypatch.undo()


def backend_payloads() -> dict[str, Any]:
    """Capture stable, small responses through the real FastAPI route handlers."""
    payloads: dict[str, Any] = {}
    with TestClient(create_app()) as raw_client:
        client = cast(_Client, raw_client)
        for name, url in ENDPOINTS.items():
            response = client.get(url)
            if response.status_code != 200:
                raise RuntimeError(f"{name} returned HTTP {response.status_code}")
            payloads[name] = response.json()
        response = client.get(B649_SUMMARY_ENDPOINT[1])
        if response.status_code != 200:
            raise RuntimeError(f"{B649_SUMMARY_ENDPOINT[0]} returned HTTP {response.status_code}")
        payloads[B649_SUMMARY_ENDPOINT[0]] = response.json()

    replay_store = cast(SQLiteBackfillStore, object())
    with TestClient(create_app(replay_backfill_store=replay_store)) as raw_client:
        replay_response = cast(_Client, raw_client).get(REPLAY_BACKFILL_ENDPOINT[1])
        if replay_response.status_code != 200:
            raise RuntimeError(
                f"{REPLAY_BACKFILL_ENDPOINT[0]} returned HTTP {replay_response.status_code}"
            )
        payloads[REPLAY_BACKFILL_ENDPOINT[0]] = replay_response.json()

    with TestClient(
        create_app(p638_historical_query_repository_factory=_p638_factory)
    ) as raw_client:
        response = cast(_Client, raw_client).get(P638_RUNS_ENDPOINT[1])
        if response.status_code != 200:
            raise RuntimeError(f"{P638_RUNS_ENDPOINT[0]} returned HTTP {response.status_code}")
        payloads[P638_RUNS_ENDPOINT[0]] = response.json()

    with TestClient(
        create_app(t539_historical_query_repository_factory=_t539_factory)
    ) as raw_client:
        response = cast(_Client, raw_client).get(T539_RUNS_ENDPOINT[1])
        if response.status_code != 200:
            raise RuntimeError(f"{T539_RUNS_ENDPOINT[0]} returned HTTP {response.status_code}")
        payloads[T539_RUNS_ENDPOINT[0]] = response.json()

    with TestClient(
        create_app(historical_query_repository_factory=_historical_run_factory)
    ) as raw_client:
        response = cast(_Client, raw_client).get(HISTORICAL_IMPORTS_ENDPOINT[1])
        if response.status_code != 200:
            raise RuntimeError(
                f"{HISTORICAL_IMPORTS_ENDPOINT[0]} returned HTTP {response.status_code}"
            )
        payloads[HISTORICAL_IMPORTS_ENDPOINT[0]] = response.json()
        strategy_response = cast(_Client, raw_client).get(
            HISTORICAL_RESULT_STRATEGIES_ENDPOINT[1]
        )
        if strategy_response.status_code != 200:
            raise RuntimeError(
                f"{HISTORICAL_RESULT_STRATEGIES_ENDPOINT[0]} returned "
                f"HTTP {strategy_response.status_code}"
            )
        payloads[HISTORICAL_RESULT_STRATEGIES_ENDPOINT[0]] = strategy_response.json()

    from tests.unit.test_historical_prefix_analytics_api import _rich_result

    with TestClient(
        create_app(historical_prefix_analytics_result_provider=_rich_result)
    ) as raw_client:
        response = cast(_Client, raw_client).get(HISTORICAL_PREFIX_RANKINGS_ENDPOINT[1])
        if response.status_code != 200:
            raise RuntimeError(
                f"{HISTORICAL_PREFIX_RANKINGS_ENDPOINT[0]} returned "
                f"HTTP {response.status_code}"
            )
        payloads[HISTORICAL_PREFIX_RANKINGS_ENDPOINT[0]] = response.json()

    live_zone_use_case = GenerateLiveZoneSplitBets(_synthetic_live_zone_split)
    with TestClient(
        create_app(generate_live_zone_split_bets=live_zone_use_case)
    ) as raw_client:
        response = cast(_Client, raw_client).post(
            LIVE_ZONE_SPLIT_ENDPOINT[1], json={"num_bets": 3}
        )
        if response.status_code != 200:
            raise RuntimeError(
                f"{LIVE_ZONE_SPLIT_ENDPOINT[0]} returned HTTP {response.status_code}"
            )
        payloads[LIVE_ZONE_SPLIT_ENDPOINT[0]] = response.json()

    research_app = FastAPI()
    research_reader = cast(B649ResearchBoardV2Reader, _B649ResearchBoardReader())
    research_app.include_router(create_b649_research_board_v2_router(research_reader))
    with TestClient(research_app) as raw_client:
        response = cast(_Client, raw_client).get(RESEARCH_BACKTEST_SUMMARY_ENDPOINT[1])
        if response.status_code != 200:
            raise RuntimeError(
                f"{RESEARCH_BACKTEST_SUMMARY_ENDPOINT[0]} returned HTTP {response.status_code}"
            )
        payloads[RESEARCH_BACKTEST_SUMMARY_ENDPOINT[0]] = response.json()

    payloads[CANONICAL_FORECAST_ENDPOINT[0]] = _capture_canonical_forecast()
    payloads[NATIVE_FORECAST_ENDPOINT[0]] = _capture_native_forecast()

    with tempfile.TemporaryDirectory(prefix="page-api-synthetic-") as temporary_root:
        paths: LocalDataPaths = resolve_local_data_paths(
            environ={DATA_DIRECTORY_ENV: str(Path(temporary_root).resolve() / "data")}
        )
        with TestClient(create_app(data_paths_provider=lambda: paths)) as raw_client:
            client = cast(_Client, raw_client)
            content = (
                "lottery_type,draw_number,draw_date,main_numbers,special_numbers,source\n"
                "BIG_LOTTO,900000001,2020-01-01,1|2|3|4|5|6,7,synthetic-fixture\n"
            )
            request = {
                "filename": "synthetic.csv",
                "csv_text": content,
                "expected_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                "parser_version": PARSER_VERSION,
                "conflict_policy": "REJECT",
            }
            with patch(
                "lottolab.infrastructure.persistence.repositories.uuid.uuid4",
                return_value=UUID("00000000-0000-0000-0000-000000000001"),
            ), patch(
                "lottolab.infrastructure.persistence.repositories._utc_now",
                return_value=datetime(2026, 1, 1, tzinfo=UTC),
            ):
                committed = client.post("/api/v1/draw-imports/commit", json=request)
            if committed.status_code != 200:
                raise RuntimeError(f"synthetic draw commit returned HTTP {committed.status_code}")
            response = client.get(DRAW_HISTORY_ENDPOINT[1])
            if response.status_code != 200:
                raise RuntimeError(
                    f"{DRAW_HISTORY_ENDPOINT[0]} returned HTTP {response.status_code}"
                )
            payloads[DRAW_HISTORY_ENDPOINT[0]] = response.json()

    multiwindow_source = _fixture_multiwindow_source()

    def multiwindow_factory() -> MultiWindowSuccessSourceReader:
        return cast(MultiWindowSuccessSourceReader, _MultiWindowReader(multiwindow_source))

    with TestClient(
        create_app(t539_multiwindow_success_source_reader_factory=multiwindow_factory)
    ) as raw_client:
        response = cast(_Client, raw_client).get(MULTIWINDOW_ENDPOINT[1])
        if response.status_code != 200:
            raise RuntimeError(
                f"{MULTIWINDOW_ENDPOINT[0]} returned HTTP {response.status_code}"
            )
        payloads[MULTIWINDOW_ENDPOINT[0]] = response.json()

    scoring_artifact = _fixture_scoring_artifact()
    reader_factory = _replay_scoring_factory(scoring_artifact)
    with TestClient(
        create_app(replay_scoring_projection_reader_factory=reader_factory)
    ) as raw_client:
        client = cast(_Client, raw_client)
        ranking_url = (
            f"{REPLAY_PORTFOLIO_ENDPOINT}?scoring_artifact_sha256="
            f"{scoring_artifact.payload_sha256}&top_k=1"
        )
        ranking_response = client.get(ranking_url)
        if ranking_response.status_code != 200:
            raise RuntimeError(
                "replay-portfolio-rankings returned "
                f"HTTP {ranking_response.status_code}"
            )
        payloads["replay-portfolio-rankings"] = ranking_response.json()
        aggregate_response = client.get(
            f"/api/v1/replay-scoring/{scoring_artifact.payload_sha256}/overall-aggregate"
        )
        if aggregate_response.status_code != 200:
            raise RuntimeError(
                f"{REPLAY_SCORING_ENDPOINT} returned HTTP {aggregate_response.status_code}"
            )
        payloads[REPLAY_SCORING_ENDPOINT] = aggregate_response.json()
    return payloads


def main(output_dir: Path = DEFAULT_OUTPUT_DIR) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    for name, payload in backend_payloads().items():
        (output_dir / f"{name}.json").write_text(_canonical_json(payload), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output_dir", type=Path, nargs="?", default=DEFAULT_OUTPUT_DIR)
    main(parser.parse_args().output_dir)
