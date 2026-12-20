import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  fetchOfficialRankingReadOnlyPreview,
  fetchOfficialRankingWithExclusionRecording,
  RankingPreviewError,
  type LotteryType,
  type RankingWindow,
} from './rankingPreview'

const lottery: LotteryType = 'BIG_LOTTO'
const window: RankingWindow = 'FULL'

function payload(overrides: Record<string, unknown> = {}) {
  return {
    lottery_type: lottery,
    window,
    baseline_policy: 'SYNTHETIC',
    items: [{ strategy_id: 'included', rank: 1, failed_count: -1 }],
    excluded_items: [],
    eligibility_summary: { included: 1, excluded: 0 },
    run_diagnostics: [{ run_id: 'synthetic-run' }],
    family_verdict: { verdict: 'NOT_ENOUGH_DATA', ranked: 1 },
    ...overrides,
  }
}

function response(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

afterEach(() => vi.restoreAllMocks())

describe('explicit read-only ranking preview', () => {
  it('performs exactly one GET with excluded rows requested and preserves the complete response', async () => {
    const body = payload({
      items: [{ strategy_id: 'included', failed_count: -1, not_eligible_count: 2, warmup_excluded_count: 3 }],
      excluded_items: [{ strategy_id: 'excluded', ranking_exclusion_reason: 'SOURCE_UNKNOWN' }],
    })
    const request = vi.fn<typeof fetch>().mockResolvedValue(response(body))
    const result = await fetchOfficialRankingReadOnlyPreview(lottery, window, request)

    expect(request).toHaveBeenCalledTimes(1)
    expect(request.mock.calls[0]?.[1]?.method).toBe('GET')
    const url = new URL(String(request.mock.calls[0]?.[0]), 'http://local.test')
    expect(url.pathname).toBe('/api/v1/replay-backfill/official-ranking/readonly-preview')
    expect(url.searchParams.get('include_excluded')).toBe('true')
    expect(result).toMatchObject({
      items: [{ strategy_id: 'included', failed_count: 0, not_eligible_count: 2, warmup_excluded_count: 3 }],
      excluded_items: body.excluded_items,
      eligibility_summary: body.eligibility_summary,
      run_diagnostics: body.run_diagnostics,
      family_verdict: body.family_verdict,
    })
  })

  it('accepts no exclusions without a write and handles null exclusions', async () => {
    for (const excluded_items of [[], null]) {
      const request = vi.fn<typeof fetch>().mockResolvedValue(response(payload({ excluded_items })))
      const result = await fetchOfficialRankingReadOnlyPreview(lottery, window, request)
      expect(request).toHaveBeenCalledTimes(1)
      expect(result.excluded_items).toEqual(excluded_items)
    }
  })

  it('normalizes absent optional run diagnostics to an empty list', async () => {
    const request = vi.fn<typeof fetch>().mockResolvedValue(response(payload({ run_diagnostics: undefined })))
    const result = await fetchOfficialRankingReadOnlyPreview(lottery, window, request)
    expect(result.run_diagnostics).toEqual([])
    expect(request).toHaveBeenCalledTimes(1)
  })

  it('rejects a mismatched window and lottery', async () => {
    for (const overrides of [{ window: 'RECENT_50' }, { lottery_type: 'DAILY_539' }]) {
      const request = vi.fn<typeof fetch>().mockResolvedValue(response(payload(overrides)))
      await expect(fetchOfficialRankingReadOnlyPreview(lottery, window, request))
        .rejects.toMatchObject({ kind: 'MALFORMED_RESPONSE' })
      expect(request).toHaveBeenCalledTimes(1)
    }
  })

  it('rejects missing family grouping evidence and malformed exclusion payloads', async () => {
    for (const overrides of [{ family_verdict: null }, { family_verdict: undefined }, { excluded_items: {} }]) {
      const request = vi.fn<typeof fetch>().mockResolvedValue(response(payload(overrides)))
      await expect(fetchOfficialRankingReadOnlyPreview(lottery, window, request))
        .rejects.toMatchObject({ kind: 'MALFORMED_RESPONSE' })
      expect(request).toHaveBeenCalledTimes(1)
    }
  })

  it('surfaces HTTP and network errors without falling back to a write-capable route', async () => {
    const http = vi.fn<typeof fetch>().mockResolvedValue(response({}, 503))
    await expect(fetchOfficialRankingReadOnlyPreview(lottery, window, http))
      .rejects.toMatchObject({ kind: 'HTTP_ERROR', status: 503 })
    expect(http).toHaveBeenCalledTimes(1)

    const network = vi.fn<typeof fetch>().mockRejectedValue(new TypeError('network denied'))
    await expect(fetchOfficialRankingReadOnlyPreview(lottery, window, network))
      .rejects.toMatchObject({ kind: 'NETWORK' })
    expect(network).toHaveBeenCalledTimes(1)
  })

  it('keeps the existing exclusion-recording behavior distinct and reports a failed POST', async () => {
    const request = vi.fn<typeof fetch>()
      .mockResolvedValueOnce(response(payload({
        excluded_items: [{ strategy_id: 'excluded', ranking_exclusion_reason: 'CUTOFF_UNKNOWN' }],
      })))
      .mockResolvedValueOnce(response({}, 503))
    await expect(fetchOfficialRankingWithExclusionRecording(lottery, window, request))
      .rejects.toMatchObject({ kind: 'HTTP_ERROR', status: 503 })
    expect(request.mock.calls.map((call) => call[1]?.method ?? 'GET')).toEqual(['GET', 'POST'])
    expect(request.mock.calls[1]?.[0]).toBe('/api/experiment-results/ranking-exclusions')
    expect(request).toHaveBeenCalledTimes(2)
  })

  it('keeps excluded rows visible when the legacy route records them', async () => {
    const body = payload({ excluded_items: [{ strategy_id: 'excluded', ranking_exclusion_reason: 'NO_MANIFEST' }] })
    const request = vi.fn<typeof fetch>().mockResolvedValue(response(body))
    const result = await fetchOfficialRankingWithExclusionRecording(lottery, window, request)
    expect(result.excluded_items).toEqual(body.excluded_items)
    expect(request.mock.calls.map((call) => call[1]?.method ?? 'GET')).toEqual(['GET', 'POST'])
  })
})
