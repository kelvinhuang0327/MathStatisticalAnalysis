"""FastAPI application factory.

Run locally:
    uv run uvicorn --factory lottolab.interfaces.api.app:create_app --reload
"""

# pyright: reportUnusedFunction=false
# (route handlers are registered by FastAPI decorators, not called by name)

from __future__ import annotations

import os
from collections.abc import Callable
from datetime import date
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from lottolab.application.draw_data import DrawHistoryQuery
from lottolab.application.holdout.promotion import DrawReadMode
from lottolab.application.ports import (
    B649ExactNativeRecordReaderFactory,
    B649K5RecordReaderFactory,
    B649K10RecordReaderFactory,
    B649MultiTicketRecordReaderFactory,
    DrawDataProviderFactory,
    HistoricalPrefixSuccessWindowSourceReaderFactory,
    HistoricalResultQueryRepositoryFactory,
    MultiWindowSuccessSourceReaderFactory,
    P638All10RankingQueryRepositoryFactory,
    P638All23RankingQueryRepositoryFactory,
    P638CurrentRankingQueryRepositoryFactory,
    P638HistoricalQueryRepositoryFactory,
    ReplayScoringProjectionReaderFactory,
    StrategyEvidenceRegistryReader,
    StrategyMatrixStructuralReaderFactory,
    T539HistoricalQueryRepositoryFactory,
)
from lottolab.application.use_cases.generate_bet import (
    GenerateOneBet,
    build_production_generate_one_bet,
)
from lottolab.application.use_cases.generate_live_zone_split_bets import (
    GenerateLiveZoneSplitBets,
    build_production_generate_live_zone_split_bets,
)
from lottolab.domain.biglotto_full_strategy_catalog import load_full_strategy_catalog
from lottolab.domain.draws import LotteryType
from lottolab.infrastructure.b649_research_board_v2_reader import (
    B649ResearchBoardV2Reader,
)
from lottolab.infrastructure.b649_research_record_archive_reader import (
    B649ResearchRecordArchiveReader,
)
from lottolab.infrastructure.biglotto_multi_ticket_record_reader import (
    PackagedB649ExactNativeRecordReader,
    PackagedB649K5RecordReader,
    PackagedB649K10RecordReader,
    PackagedB649MultiTicketRecordReader,
)
from lottolab.infrastructure.persistence.draw_schema import (
    LocalDataPaths,
    resolve_local_data_paths,
    verify_schema_read_only,
)
from lottolab.infrastructure.persistence.replay_backfill_store import SQLiteBackfillStore
from lottolab.infrastructure.persistence.replay_history_selection_end import ReplayHistoryPageStore
from lottolab.infrastructure.persistence.repositories import SQLiteDrawDataRepository
from lottolab.infrastructure.strategy_evidence_registry import (
    CommittedStrategyEvidenceRegistry,
)
from lottolab.infrastructure.strategy_matrix_structural_reader import (
    PackagedStrategyMatrixStructuralReader,
)
from lottolab.interfaces.api.b649_canonical_forecast import (
    create_b649_canonical_forecast_router,
)
from lottolab.interfaces.api.b649_multi_ticket_records import (
    create_b649_multi_ticket_records_router,
)
from lottolab.interfaces.api.b649_native_forecast import create_b649_native_forecast_router
from lottolab.interfaces.api.b649_research_board_v2 import (
    create_b649_research_board_v2_router,
)
from lottolab.interfaces.api.b649_research_record_archive import (
    create_b649_research_record_archive_router,
)
from lottolab.interfaces.api.b649_sealed084_replays import (
    create_b649_sealed084_replays_router,
)
from lottolab.interfaces.api.draw_data import (
    ApiValidationErrorResponse,
    RequestValidationIssueView,
    create_draw_data_router,
)
from lottolab.interfaces.api.experiment_results import create_experiment_results_router
from lottolab.interfaces.api.forward_results import create_forward_results_router
from lottolab.interfaces.api.generate_bet import create_generate_bet_router
from lottolab.interfaces.api.historical_prefix_analytics import (
    HistoricalPrefixAnalyticsResultProvider,
    create_historical_prefix_analytics_router,
)
from lottolab.interfaces.api.historical_prefix_success_windows import (
    create_historical_prefix_success_windows_router,
)
from lottolab.interfaces.api.historical_results import create_historical_results_router
from lottolab.interfaces.api.layout_win_probability import (
    create_layout_win_probability_router,
)
from lottolab.interfaces.api.live_zone_split import create_live_zone_split_router
from lottolab.interfaces.api.multiwindow_success_windows import (
    create_multiwindow_success_windows_router,
)
from lottolab.interfaces.api.p638_historical import create_p638_historical_router
from lottolab.interfaces.api.replay_backfill import (
    create_replay_backfill_router,
    read_only_preview_store_from_environment,
)
from lottolab.interfaces.api.replay_execution import (
    ReplayExecutor,
    create_replay_execution_router,
)
from lottolab.interfaces.api.replay_portfolio_rankings import (
    create_replay_portfolio_rankings_router,
)
from lottolab.interfaces.api.replay_scoring_projections import (
    create_replay_scoring_projections_router,
)
from lottolab.interfaces.api.replay_strategy_inventory import (
    create_replay_strategy_inventory_router,
)
from lottolab.interfaces.api.research_backtest_events import (
    create_research_backtest_events_router,
)
from lottolab.interfaces.api.research_backtests import create_research_backtests_router
from lottolab.interfaces.api.research_crosswalk import create_research_crosswalk_router
from lottolab.interfaces.api.strategy_catalog import (
    API_VERSION,
    create_strategy_catalog_router,
)
from lottolab.interfaces.api.strategy_evidence import create_strategy_evidence_router
from lottolab.interfaces.api.strategy_matrix_structural import (
    create_strategy_matrix_structural_router,
)
from lottolab.interfaces.api.t539_historical import create_t539_historical_router
from lottolab.strategies.catalog import StrategyCatalog, production_catalog

LocalDataPathsProvider = Callable[[], LocalDataPaths]


def create_app(
    catalog: StrategyCatalog | None = None,
    data_paths_provider: LocalDataPathsProvider | None = None,
    generate_one_bet: GenerateOneBet | None = None,
    generate_live_zone_split_bets: GenerateLiveZoneSplitBets | None = None,
    historical_query_repository_factory: HistoricalResultQueryRepositoryFactory | None = None,
    p638_historical_query_repository_factory: P638HistoricalQueryRepositoryFactory | None = None,
    p638_all10_ranking_query_repository_factory: (
        P638All10RankingQueryRepositoryFactory | None
    ) = None,
    p638_all23_ranking_query_repository_factory: (
        P638All23RankingQueryRepositoryFactory | None
    ) = None,
    p638_current_ranking_query_repository_factory: (
        P638CurrentRankingQueryRepositoryFactory | None
    ) = None,
    historical_prefix_analytics_result_provider: (
        HistoricalPrefixAnalyticsResultProvider | None
    ) = None,
    replay_scoring_projection_reader_factory: (ReplayScoringProjectionReaderFactory | None) = None,
    replay_executor: ReplayExecutor | None = None,
    historical_prefix_success_window_source_reader_factory: (
        HistoricalPrefixSuccessWindowSourceReaderFactory | None
    ) = None,
    draw_data_provider_factory: DrawDataProviderFactory | None = None,
    strategy_evidence_registry_reader: StrategyEvidenceRegistryReader | None = None,
    strategy_matrix_structural_reader_factory: (
        StrategyMatrixStructuralReaderFactory | None
    ) = None,
    b649_multi_ticket_record_reader_factory: (B649MultiTicketRecordReaderFactory | None) = None,
    b649_exact_native_record_reader_factory: (B649ExactNativeRecordReaderFactory | None) = None,
    b649_k10_record_reader_factory: B649K10RecordReaderFactory | None = None,
    b649_k5_record_reader_factory: B649K5RecordReaderFactory | None = None,
    t539_historical_query_repository_factory: (T539HistoricalQueryRepositoryFactory | None) = None,
    t539_multiwindow_success_source_reader_factory: (
        MultiWindowSuccessSourceReaderFactory | None
    ) = None,
    p638_multiwindow_success_source_reader_factory: (
        MultiWindowSuccessSourceReaderFactory | None
    ) = None,
    replay_backfill_store: SQLiteBackfillStore | None = None,
    b649_sealed084_replay_source_root: Path | None = None,
) -> FastAPI:
    app = FastAPI(title="LottoLab API", version="0.1.0")
    resolved_replay_backfill_store = replay_backfill_store
    if resolved_replay_backfill_store is None:
        configured_replay_backfill_db = os.environ.get("LOTTOLAB_REPLAY_BACKFILL_DB")
        resolved_replay_backfill_store = (
            ReplayHistoryPageStore(Path(configured_replay_backfill_db), read_only=True)
            if configured_replay_backfill_db
            else None
        )
    resolved_catalog = catalog if catalog is not None else production_catalog()
    read_only_preview_store = read_only_preview_store_from_environment()
    resolved_paths_provider = (
        data_paths_provider if data_paths_provider is not None else resolve_local_data_paths
    )
    resolved_generate_one_bet = (
        generate_one_bet if generate_one_bet is not None else build_production_generate_one_bet()
    )
    resolved_generate_live_zone_split_bets = (
        generate_live_zone_split_bets
        if generate_live_zone_split_bets is not None
        else build_production_generate_live_zone_split_bets()
    )
    resolved_strategy_evidence_registry = (
        strategy_evidence_registry_reader
        if strategy_evidence_registry_reader is not None
        else CommittedStrategyEvidenceRegistry.default()
    )
    resolved_b649_reader_factory = (
        b649_multi_ticket_record_reader_factory
        if b649_multi_ticket_record_reader_factory is not None
        else PackagedB649MultiTicketRecordReader
    )
    resolved_b649_exact_native_reader_factory = (
        b649_exact_native_record_reader_factory
        if b649_exact_native_record_reader_factory is not None
        else PackagedB649ExactNativeRecordReader
    )
    resolved_strategy_matrix_structural_reader_factory = (
        strategy_matrix_structural_reader_factory
        if strategy_matrix_structural_reader_factory is not None
        else PackagedStrategyMatrixStructuralReader
    )

    def repository_factory() -> SQLiteDrawDataRepository:
        return SQLiteDrawDataRepository(
            resolved_paths_provider(),
            mode=DrawReadMode.EXPERIMENT,
        )

    def replay_window_draw_reader(
        lottery_type: LotteryType, start_date: date, end_date: date
    ) -> tuple[tuple[str, str], ...]:
        paths = resolved_paths_provider()
        if not verify_schema_read_only(paths):
            raise RuntimeError("canonical draw database is unavailable")
        repository = SQLiteDrawDataRepository(paths, mode=DrawReadMode.EXPERIMENT)
        query = DrawHistoryQuery(
            lottery_type=lottery_type,
            date_from=start_date,
            date_to=end_date,
            page=1,
            page_size=2501,
        )
        records = sorted(
            repository.list_draws(query).records,
            key=lambda record: (record.draw_date, record.draw_number),
        )
        return tuple((record.draw_number, record.draw_date.isoformat()) for record in records)

    @app.exception_handler(RequestValidationError)
    async def sanitized_validation_error(
        request: Request, error: RequestValidationError
    ) -> JSONResponse:
        del request
        fields = [
            RequestValidationIssueView(
                location=".".join(str(part) for part in issue.get("loc", ())),
                type=str(issue.get("type", "validation_error")),
            )
            for issue in error.errors()
        ]
        response = ApiValidationErrorResponse(
            error_code="REQUEST_VALIDATION_FAILED",
            message="Request validation failed.",
            fields=fields,
        )
        return JSONResponse(
            status_code=422,
            content=response.model_dump(mode="json"),
        )

    @app.get("/api/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "api_version": API_VERSION}

    app.include_router(create_b649_canonical_forecast_router())
    app.include_router(create_b649_native_forecast_router())
    app.include_router(create_b649_sealed084_replays_router(b649_sealed084_replay_source_root))
    app.include_router(create_strategy_catalog_router(resolved_catalog))
    app.include_router(create_experiment_results_router())
    app.include_router(create_forward_results_router())
    app.include_router(create_replay_strategy_inventory_router())
    app.include_router(
        create_b649_research_record_archive_router(
            B649ResearchRecordArchiveReader.from_environment()
        )
    )
    app.include_router(
        create_b649_research_board_v2_router(B649ResearchBoardV2Reader.from_environment())
    )
    app.include_router(
        create_b649_multi_ticket_records_router(
            load_full_strategy_catalog(),
            resolved_b649_reader_factory,
            exact_native_reader_factory=resolved_b649_exact_native_reader_factory,
            k10_reader_factory=b649_k10_record_reader_factory or PackagedB649K10RecordReader,
            k5_reader_factory=b649_k5_record_reader_factory or PackagedB649K5RecordReader,
        )
    )
    app.include_router(
        create_strategy_evidence_router(
            resolved_catalog,
            resolved_strategy_evidence_registry,
        )
    )
    app.include_router(
        create_strategy_matrix_structural_router(resolved_strategy_matrix_structural_reader_factory)
    )
    app.include_router(create_layout_win_probability_router())
    app.include_router(
        create_draw_data_router(
            repository_factory,
            provider_factory=draw_data_provider_factory,
        )
    )
    app.include_router(create_generate_bet_router(resolved_generate_one_bet))
    app.include_router(create_live_zone_split_router(resolved_generate_live_zone_split_bets))
    app.include_router(create_historical_results_router(historical_query_repository_factory))
    app.include_router(
        create_p638_historical_router(
            p638_historical_query_repository_factory,
            all10_ranking_repository_factory=p638_all10_ranking_query_repository_factory,
            all23_ranking_repository_factory=p638_all23_ranking_query_repository_factory,
            current_ranking_repository_factory=p638_current_ranking_query_repository_factory,
        )
    )
    app.include_router(
        create_historical_prefix_analytics_router(historical_prefix_analytics_result_provider)
    )
    app.include_router(
        create_historical_prefix_success_windows_router(
            historical_prefix_success_window_source_reader_factory
        )
    )
    app.include_router(
        create_replay_portfolio_rankings_router(replay_scoring_projection_reader_factory)
    )
    app.include_router(
        create_replay_scoring_projections_router(replay_scoring_projection_reader_factory)
    )
    app.include_router(create_research_backtest_events_router())
    app.include_router(create_research_backtests_router())
    app.include_router(create_research_crosswalk_router())
    app.include_router(create_replay_execution_router(replay_executor))
    app.include_router(
        create_replay_backfill_router(
            resolved_replay_backfill_store,
            window_draw_reader=replay_window_draw_reader,
            read_only_preview_store=read_only_preview_store,
        )
    )
    app.include_router(create_t539_historical_router(t539_historical_query_repository_factory))
    app.include_router(
        create_multiwindow_success_windows_router(
            t539_multiwindow_success_source_reader_factory,
            p638_multiwindow_success_source_reader_factory,
        )
    )

    return app
