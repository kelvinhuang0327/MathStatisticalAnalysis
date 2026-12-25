import { describe, expect, it, vi } from 'vitest'
import { listStrategies, queryStrategyOverview } from './strategies'
import { queryStrategyEvidence } from './strategyEvidence'
import { queryStrategyMatrixStructural } from './strategyMatrixStructural'
import { queryLayoutDecisionTable } from './layoutWinProbability'
import strategies from './fixtures/strategies.json'
import strategyOverview from './fixtures/strategy-overview.json'
import strategyEvidence from './fixtures/strategy-evidence.json'
import strategyMatrixStructural from './fixtures/strategy-matrix-structural.json'
import layoutDaily539 from './fixtures/layout-daily-539.json'
import layoutPowerLotto from './fixtures/layout-power-lotto.json'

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

  it.each([
    ['DAILY_539', layoutDaily539],
    ['POWER_LOTTO', layoutPowerLotto],
  ] as const)('loads the %s decision table', async (lottery, response) => {
    const result = await withBackendResponse(response, () => queryLayoutDecisionTable(lottery))
    expect(result).toEqual(response)
  })
})
