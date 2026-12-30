import { describe, expect, it, vi } from 'vitest'
import { listStrategies, queryStrategyOverview } from './strategies'
import { queryStrategyEvidence } from './strategyEvidence'
import { queryStrategyMatrixStructural } from './strategyMatrixStructural'
import { listReplayBackfillStrategies } from './replayBackfill'
import { listP638Runs } from './p638Historical'
import { listT539Runs } from './t539Historical'
import { listDraws, listIngestionRuns, type IngestionRunPage } from './drawData'
import { getT539MultiWindowSuccessWindows } from './multiWindowSuccessWindows'
import { getOptimalReplayPortfolioRankings } from './replayPortfolioRankings'
import { getReplayScoringOverallAggregate } from './replayScoringProjections'
import { fetchB649MultiTicketSummary } from './b649MultiTicketRecords'
import { queryLayoutDecisionTable } from './layoutWinProbability'
import { fetchB649CanonicalForecast } from './b649CanonicalForecast'
import { fetchB649NativeForecast } from './b649NativeForecast'
import { fetchB649ResearchBacktestSummary } from './b649ResearchBacktests'
import { listHistoricalImportRuns } from './historicalImports'
import { getHistoricalPrefixAnalyticsRankings } from './historicalPrefixAnalytics'
import { listHistoricalRunStrategies } from './historicalResults'
import { listHistoricalRuns as listHistoricalSuccessRuns } from './historicalSuccessWindows'
import { generateLiveZoneSplitBets } from './liveZoneSplitBets'
import strategies from './__fixtures__/strategies.json'
import strategyOverview from './__fixtures__/strategy-overview.json'
import strategyEvidence from './__fixtures__/strategy-evidence.json'
import strategyMatrixStructural from './__fixtures__/strategy-matrix-structural.json'
import layoutTables from './__fixtures__/layout-decision-table-responses.json'
import replayBackfillStrategies from './__fixtures__/replay-backfill-strategies.json'
import p638Runs from './__fixtures__/p638-runs.json'
import t539Runs from './__fixtures__/t539-runs.json'
import draws from './__fixtures__/draws.json'
import multiwindowSuccessWindows from './__fixtures__/multiwindow-success-windows.json'
import replayPortfolioRankings from './__fixtures__/replay-portfolio-rankings.json'
import replayScoringOverallAggregate from './__fixtures__/replay-scoring-overall-aggregate.json'
import b649MultiTicketRecords from './__fixtures__/b649-multi-ticket-records.json'
import b649CanonicalForecast from './__fixtures__/b649-canonical-forecast.json'
import b649NativeForecast from './__fixtures__/b649-native-forecast.json'
import b649ResearchBacktestSummary from './__fixtures__/b649-research-backtest-summary.json'
import historicalImports from './__fixtures__/historical-imports.json'
import historicalResultStrategies from './__fixtures__/historical-result-strategies.json'
import historicalPrefixAnalyticsRankings from './__fixtures__/historical-prefix-analytics-rankings.json'
import liveZoneSplitBets from './__fixtures__/live-zone-split-bets.json'

async function withBackendResponse<T>(payload: unknown, load: () => Promise<T>): Promise<T> {
  const fetchMock = vi.fn().mockResolvedValue(
    new Response(JSON.stringify(payload), { status: 200, headers: { 'content-type': 'application/json' } }),
  )
  vi.stubGlobal('fetch', fetchMock)
  try {
    const result = await load()
    expect(fetchMock).toHaveBeenCalledOnce()
    return result
  } finally {
    vi.unstubAllGlobals()
  }
}

describe('page loaders accept shared backend responses', () => {
  it('loads the strategy catalog', async () => {
    const response = strategies
    const result = await withBackendResponse(response, () => listStrategies())
    expect(result).toEqual(response)
  })

  it('loads strategy overview and evidence', async () => {
    const overviewResponse = strategyOverview
    const overview = await withBackendResponse(overviewResponse, () => queryStrategyOverview())
    expect(overview).toEqual(overviewResponse)
    const evidenceResponse = strategyEvidence
    const evidence = await withBackendResponse(evidenceResponse, () => queryStrategyEvidence())
    expect(evidence).toEqual(evidenceResponse)
  })

  it('loads structural matrix responses', async () => {
    const response = strategyMatrixStructural
    const result = await withBackendResponse(response, () => queryStrategyMatrixStructural())
    expect(result).toEqual(response)
  })

  it('loads replay backfill strategies', async () => {
    const response = replayBackfillStrategies
    const result = await withBackendResponse(response, () =>
      listReplayBackfillStrategies({ lotteryType: 'BIG_LOTTO', limit: 1 }),
    )
    expect(result).toEqual(response)
  })

  it('loads P638 historical runs', async () => {
    const response = p638Runs
    const result = await withBackendResponse(response, () => listP638Runs({ limit: 1, offset: 0 }))
    expect(result).toEqual(response)
  })

  it('loads T539 historical runs', async () => {
    const response = t539Runs
    const result = await withBackendResponse(response, () => listT539Runs({ limit: 1, offset: 0 }))
    expect(result).toEqual(response)
  })

  it('loads draw history', async () => {
    const response = draws
    const result = await withBackendResponse(response, () =>
      listDraws({
        lotteryType: 'BIG_LOTTO',
        page: 1,
        pageSize: 1,
        drawNumber: '',
        dateFrom: '',
        dateTo: '',
      }),
    )
    expect(result).toEqual(response)
  })

  it.each([
    'OFFICIAL_SCHEDULE_SYNC',
    'MANUAL_FUTURE_IDENTITY_SUPPLEMENT',
    'MANUAL_SCHEDULE_CERTIFICATE',
  ] as const)('loads ingestion runs with the %s operation type', async (operationType) => {
    const response: IngestionRunPage = {
      records: [
        {
          run_id: 'synthetic-ingestion-run',
          operation_type: operationType,
          status: 'SUCCESS',
          lottery_type: null,
          source_filename: 'synthetic schedule metadata',
          source_sha256: '0'.repeat(64),
          parser_version: 'synthetic-v1',
          trigger: operationType,
          provider: null,
          provider_version: null,
          requested_start: null,
          requested_end: null,
          resolved_start: null,
          resolved_end: null,
          fetched_count: 0,
          total_count: 0,
          inserted_count: 0,
          skipped_count: 0,
          conflict_count: 0,
          failed_count: 0,
          first_draw_number: null,
          last_draw_number: null,
          started_at: '2026-01-01T00:00:00Z',
          completed_at: '2026-01-01T00:00:00Z',
          error_summary: null,
        },
      ],
      page: 1,
      page_size: 25,
      total_count: 1,
      total_pages: 1,
      sort: ['started_at DESC'],
    }

    const result = await withBackendResponse(response, () => listIngestionRuns())
    expect(result).toEqual(response)
  })

  it('loads T539 multi-window success windows', async () => {
    const response = multiwindowSuccessWindows
    const result = await withBackendResponse(response, () =>
      getT539MultiWindowSuccessWindows('SYNTHETIC_T539_RUN', undefined, { exact: true }),
    )
    expect(result).not.toHaveProperty('displayed_exact_rational_binary')
    expect(result.rows[0]!.by_adjusted_p_value).toEqual({
      numerator: '1',
      denominator: '1',
      decimal_18: '1.000000000000000000',
    })
    expect(result.rows[0]!.null_single_ticket_probability).toEqual({
      numerator: '65621',
      denominator: '575757',
      decimal_18: '0.113973429762903447',
    })
    expect(result.rows.every((row) => !('by_adjusted_p_value_exact_ref' in row))).toBe(true)
  })

  it('accepts decimal-only multi-window rational values without exact references', async () => {
    const compact = removeExactFractions(multiwindowSuccessWindows)
    const result = await withBackendResponse(compact, () =>
      getT539MultiWindowSuccessWindows('SYNTHETIC_T539_RUN'),
    )
    expect(result).toEqual(compact)
  })

  it('loads optimal replay portfolio rankings', async () => {
    const response = replayPortfolioRankings
    const result = await withBackendResponse(response, () =>
      getOptimalReplayPortfolioRankings(response.source_scoring_artifact_payload_sha256, 1),
    )
    expect(result).toEqual(response)
  })

  it('loads replay scoring overall aggregates', async () => {
    const response = replayScoringOverallAggregate
    const result = await withBackendResponse(response, () =>
      getReplayScoringOverallAggregate(response.run_payload_sha256),
    )
    expect(result).toEqual(response)
  })

  it('loads B649 multi-ticket summary', async () => {
    const response = b649MultiTicketRecords
    const result = await withBackendResponse(response, () => fetchB649MultiTicketSummary())
    expect(result).toEqual(response)
  })

  it('loads the B649 canonical forecast', async () => {
    const response = b649CanonicalForecast
    const result = await withBackendResponse(response, () => fetchB649CanonicalForecast())
    expect(result).toEqual(response)
  })

  it('loads the B649 native forecast for the requested draw', async () => {
    const response = b649NativeForecast
    const result = await withBackendResponse(response, () =>
      fetchB649NativeForecast({
        target_draw_number: response.scope.target_draw_number,
        target_draw_date: response.scope.target_draw_date,
      }),
    )
    expect(result).toEqual(response)
  })

  it('loads the B649 research backtest summary', async () => {
    const response = b649ResearchBacktestSummary
    const result = await withBackendResponse(response, () => fetchB649ResearchBacktestSummary())
    expect(result).toEqual(response)
  })

  it('loads historical import runs', async () => {
    const response = historicalImports
    const result = await withBackendResponse(response, () =>
      listHistoricalImportRuns(undefined, { limit: 1, offset: 0 }),
    )
    expect(result).toEqual(response)
  })

  it('loads historical runs through the success windows page validator', async () => {
    const response = historicalImports
    const result = await withBackendResponse(response, () =>
      listHistoricalSuccessRuns({ limit: 1, offset: 0 }),
    )
    expect(result).toEqual(response)
  })

  it('loads historical run strategy summaries', async () => {
    const response = historicalResultStrategies
    const result = await withBackendResponse(response, () =>
      listHistoricalRunStrategies('synthetic-historical-run', 10),
    )
    expect(result).toEqual(response)
  })

  it('loads historical prefix analytics rankings', async () => {
    const response = historicalPrefixAnalyticsRankings
    const result = await withBackendResponse(response, () =>
      getHistoricalPrefixAnalyticsRankings(undefined, { top_k: 2 }),
    )
    expect(result).toEqual(response)
  })

  it('loads live zone split bets', async () => {
    const response = liveZoneSplitBets
    const result = await withBackendResponse(response, () => generateLiveZoneSplitBets(3))
    expect(result).toEqual(response)
  })

  it.each([
    ['DAILY_539', layoutTables.DAILY_539],
    ['POWER_LOTTO', layoutTables.POWER_LOTTO],
  ] as const)('loads the %s decision table', async (lottery, response) => {
    const result = await withBackendResponse(response, () => queryLayoutDecisionTable(lottery))
    expect(result).toEqual(response)
  })
})

function removeExactFractions(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(removeExactFractions)
  if (typeof value !== 'object' || value === null) return value
  const record = value as Record<string, unknown>
  if (typeof record.decimal_18 === 'string') {
    return { ...record, numerator: null, denominator: null }
  }
  return Object.fromEntries(
    Object.entries(record)
      .filter(([key]) => key !== 'displayed_exact_rational_binary' && !key.endsWith('_exact_ref'))
      .map(([key, item]) => [key, removeExactFractions(item)]),
  )
}
