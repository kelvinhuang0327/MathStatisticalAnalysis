import { readFileSync } from 'node:fs'
import { afterEach, describe, expect, it, vi } from 'vitest'

import {
  getP638CurrentRankings,
  P638HistoricalRequestError,
  type P638RankingPage,
} from '../src/api/p638Historical'

const backendGeneratedRankingResponse = JSON.parse(
  readFileSync(new URL('./fixtures/p638-current-rankings.backend.json', import.meta.url), 'utf8'),
) as P638RankingPage

function jsonRoundTrip<T>(value: T): T {
  return JSON.parse(JSON.stringify(value)) as T
}

function apiResponse(payload: unknown, status = 200): Response {
  return {
    ok: status < 400,
    status,
    json: vi.fn().mockResolvedValue(payload),
  } as unknown as Response
}

afterEach(() => vi.unstubAllGlobals())

describe('P638 registered current ranking API', () => {
  it('accepts a response produced by the backend and uses the current-runs route', async () => {
    const sample = jsonRoundTrip(backendGeneratedRankingResponse)
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(apiResponse(sample))
    vi.stubGlobal('fetch', fetchMock)

    const page = await getP638CurrentRankings('latest')

    expect(String(fetchMock.mock.calls[0]?.[0])).toBe(
      '/api/v1/p638-historical/current-runs/latest/rankings',
    )
    expect(page.run_id).toBe(sample.run_id)
    expect(page.items).toHaveLength(70)
    expect(page.selection_end_draw_id).toBe('114000065')
    expect(page.items.every((item) => item.run_id === page.run_id)).toBe(true)
  })

  it('rejects a response whose Run does not match the requested Run', async () => {
    const sample = jsonRoundTrip(backendGeneratedRankingResponse)
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(apiResponse(sample))
    vi.stubGlobal('fetch', fetchMock)

    const error = await getP638CurrentRankings('requested-run').catch((value: unknown) => value)

    expect(error).toBeInstanceOf(P638HistoricalRequestError)
    expect(error).toMatchObject({ kind: 'MALFORMED_RESPONSE' })
    expect(String(fetchMock.mock.calls[0]?.[0])).toBe(
      '/api/v1/p638-historical/current-runs/requested-run/rankings',
    )
  })

  it('rejects a ranking response with required scope or row fields missing', async () => {
    const missingScope = jsonRoundTrip(backendGeneratedRankingResponse) as unknown as Record<string, unknown>
    delete missingScope.selection_end_draw_id
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(apiResponse(missingScope))
    vi.stubGlobal('fetch', fetchMock)

    const scopeError = await getP638CurrentRankings().catch((value: unknown) => value)
    expect(scopeError).toMatchObject({ kind: 'MALFORMED_RESPONSE' })

    const missingRowField = jsonRoundTrip(backendGeneratedRankingResponse) as unknown as {
      items: Array<Record<string, unknown>>
    }
    delete missingRowField.items[0]?.eligible_target_count
    fetchMock.mockResolvedValue(apiResponse(missingRowField))
    const rowError = await getP638CurrentRankings().catch((value: unknown) => value)
    expect(rowError).toMatchObject({ kind: 'MALFORMED_RESPONSE' })
  })

  it('reports a missing current-ranking Run without switching to another Run', async () => {
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(apiResponse({
      error_code: 'P638_CURRENT_RUN_NOT_FOUND',
      message: 'The requested P638 current ranking run was not found.',
    }, 404))
    vi.stubGlobal('fetch', fetchMock)

    const error = await getP638CurrentRankings('absent-run').catch((value: unknown) => value)

    expect(error).toMatchObject({ kind: 'NOT_FOUND', status: 404 })
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(String(fetchMock.mock.calls[0]?.[0])).toBe(
      '/api/v1/p638-historical/current-runs/absent-run/rankings',
    )
  })

  it('preserves the not-configured API response', async () => {
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(apiResponse({
      error_code: 'P638_HISTORICAL_NOT_CONFIGURED',
      message: 'The registered current ranking is not configured.',
    }, 503))
    vi.stubGlobal('fetch', fetchMock)

    const error = await getP638CurrentRankings().catch((value: unknown) => value)

    expect(error).toMatchObject({ kind: 'NOT_CONFIGURED', status: 503 })
  })
})
