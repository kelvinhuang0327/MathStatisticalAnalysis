import { describe, expect, it, vi } from 'vitest'
import { listStrategies, queryStrategyOverview } from './strategies'
import { queryStrategyEvidence } from './strategyEvidence'
import { queryStrategyMatrixStructural } from './strategyMatrixStructural'
import { listReplayBackfillStrategies } from './replayBackfill'
import { listP638Runs } from './p638Historical'
import { listT539Runs } from './t539Historical'
import { listDraws } from './drawData'
import { getT539MultiWindowSuccessWindows } from './multiWindowSuccessWindows'
import { getOptimalReplayPortfolioRankings } from './replayPortfolioRankings'
import { getReplayScoringOverallAggregate } from './replayScoringProjections'
import { fetchB649MultiTicketSummary } from './b649MultiTicketRecords'
import { queryLayoutDecisionTable } from './layoutWinProbability'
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

  it('loads T539 multi-window success windows', async () => {
    const response = multiwindowSuccessWindows
    const result = await withBackendResponse(response, () =>
      getT539MultiWindowSuccessWindows('SYNTHETIC_T539_RUN'),
    )
    expect(result).toEqual(response)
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

  it.each([
    ['DAILY_539', layoutTables.DAILY_539],
    ['POWER_LOTTO', layoutTables.POWER_LOTTO],
  ] as const)('loads the %s decision table', async (lottery, response) => {
    const result = await withBackendResponse(response, () => queryLayoutDecisionTable(lottery))
    expect(result).toEqual(response)
  })
})
