import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  fetchOfficialRankingReadOnlyPreview,
  fetchOfficialRankingWithExclusionRecording,
  type LotteryType,
  type RankingWindow,
} from './rankingPreview'

const lottery: LotteryType = 'BIG_LOTTO'
const window: RankingWindow = 'FULL'

function row(overrides: Record<string, unknown> = {}) {
  return {
    strategy_id: 'included',
    strategy_name: 'Included synthetic strategy',
    registered: true,
    strategy_version: 'v1',
    source_parity: {
      conclusion: 'NOT_CHECKED',
      compared_periods: null,
      different_periods: null,
      repaired_strategy_id: null,
      repaired_strategy_enabled: null,
    },
    parameter_source_category: 'SOURCE_UNKNOWN',
    parameter_lookahead_status: 'UNDETERMINED',
    parameter_source_text: '參數：來源不明',
    parameter_source_reason: null,
    parameter_source_group_id: 'PRV1-G001',
    execution_version: 'exec-1',
    dataset_identity: 'dataset-1',
    run_id: 'run-1',
    scope_status: 'MANIFEST',
    missing_target_evidence: 0,
    conflicting_target_evidence: 0,
    ticket_count: 1,
    target_ids: ['synthetic-1', 'synthetic-2'],
    start_date: '2026-01-01',
    end_date: '2026-01-01',
    successes: 1,
    evaluated: 2,
    missing: 0,
    unknown: 0,
    rate: 0.5,
    baseline: 0.25,
    delta: 0.25,
    exact_expectation: 0.25,
    structural_gain: 0,
    predictive_gain: 0.25,
    unknown_reason: null,
    rank: 1,
    ...overrides,
  }
}

function excludedRow(reason: string = 'SOURCE_UNKNOWN') {
  return row({
    strategy_id: 'excluded',
    registered: false,
    scope_status: 'UNLINKED',
    ticket_count: null,
    target_ids: [],
    start_date: null,
    end_date: null,
    successes: 0,
    evaluated: 0,
    unknown: 1,
    rate: null,
    baseline: null,
    delta: null,
    exact_expectation: null,
    structural_gain: null,
    predictive_gain: null,
    unknown_reason: reason,
    rank: null,
    ranking_exclusion_reason: reason,
  })
}

function payload(overrides: Record<string, unknown> = {}) {
  const items = (overrides.items as ReturnType<typeof row>[] | undefined) ?? [row()]
  const countCategory = (category: string) => items.filter((item) => item.parameter_source_category === category).length
  return {
    lottery_type: lottery,
    window,
    baseline_policy: 'UNIFORM_IID_LEGAL_TICKETS_WITH_REPLACEMENT',
    items,
    excluded_items: [],
    eligibility_summary: {
      strategy_versions: 1,
      included: 1,
      excluded: 0,
      excluded_by_reason: { NO_MANIFEST: 0, CUTOFF_UNKNOWN: 0, SOURCE_UNKNOWN: 0 },
    },
    run_diagnostics: [{
      kind: 'INVALID_MANIFEST_NO_STRATEGY_IDENTITY',
      run_id: 'synthetic-run',
      matrix_reason: 'NO_STRATEGY_IDENTITY',
      successes: 0,
      evaluated: 0,
      denominator: 0,
      rate: null,
      baseline: null,
      delta: null,
      rank: null,
    }],
    family_verdict: {
      verdict: 'NOT_ENOUGH_DATA',
      alpha: 0.05,
      ranked: 1,
      layout_above_random: 0,
      tested: 1,
      holm_significant: 0,
      bh_significant: 0,
      best: null,
    },
    parameter_source_summary: {
      items_total: items.length,
      counts_by_category: {
        RULES_OR_MATH: countCategory('RULES_OR_MATH'),
        BACKTEST_SELECTED: countCategory('BACKTEST_SELECTED'),
        PORTED_ONLY: countCategory('PORTED_ONLY'),
        SOURCE_UNKNOWN: countCategory('SOURCE_UNKNOWN'),
        PENDING_AUDIT: countCategory('PENDING_AUDIT'),
      },
      counts_by_lookahead_status: {
        CONFIRMED_NO_FUTURE: items.filter((item) => item.parameter_lookahead_status === 'CONFIRMED_NO_FUTURE').length,
        CONFIRMED_FUTURE: items.filter((item) => item.parameter_lookahead_status === 'CONFIRMED_FUTURE').length,
        UNDETERMINED: items.filter((item) => item.parameter_lookahead_status === 'UNDETERMINED').length,
        NOT_AUDITED: items.filter((item) => item.parameter_lookahead_status === 'NOT_AUDITED').length,
      },
      registry_status: 'READY',
      failure_reason: null,
    },
    ...overrides,
  }
}

function response(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

afterEach(() => vi.restoreAllMocks())

describe('explicit read-only ranking preview', () => {
  it('labels every row pending when an older server has no provenance fields', async () => {
    const legacy = payload()
    delete (legacy.items[0] as Record<string, unknown>).parameter_source_category
    delete (legacy.items[0] as Record<string, unknown>).parameter_lookahead_status
    delete (legacy.items[0] as Record<string, unknown>).parameter_source_text
    delete (legacy.items[0] as Record<string, unknown>).parameter_source_reason
    delete (legacy.items[0] as Record<string, unknown>).parameter_source_group_id
    delete (legacy as Record<string, unknown>).parameter_source_summary

    const result = await fetchOfficialRankingReadOnlyPreview(lottery, window, vi.fn<typeof fetch>().mockResolvedValue(response(legacy)))

    expect(result.items[0]).toMatchObject({
      parameter_source_category: 'PENDING_AUDIT',
      parameter_lookahead_status: 'NOT_AUDITED',
      parameter_source_text: '參數：尚未稽核',
    })
    expect(result.parameter_source_summary).toMatchObject({
      registry_status: 'FALLBACK',
      counts_by_category: { PENDING_AUDIT: 1 },
    })
  })

  it('performs exactly one GET with excluded rows requested and preserves the complete response', async () => {
    const body = payload({
      items: [row({ not_eligible_count: 2, warmup_excluded_count: 3 })],
      excluded_items: [excludedRow()],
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

  it('rejects a missing or malformed source parity result', async () => {
    const missing = row() as Record<string, unknown>
    delete missing.source_parity
    const malformed = [
      payload({ items: [missing] }),
      payload({ items: [row({ source_parity: { conclusion: 'SAME', compared_periods: 1, different_periods: 2 } })] }),
    ]
    for (const body of malformed) {
      const request = vi.fn<typeof fetch>().mockResolvedValue(response(body))
      await expect(fetchOfficialRankingReadOnlyPreview(lottery, window, request))
        .rejects.toMatchObject({ kind: 'MALFORMED_RESPONSE' })
    }
  })

  it('accepts NO_ORIGINAL source parity entries for native research strategies', async () => {
    const request = vi.fn<typeof fetch>().mockResolvedValue(
      response(payload({
        items: [row({
          source_parity: {
            conclusion: 'NO_ORIGINAL',
            compared_periods: 0,
            different_periods: null,
            repaired_strategy_id: null,
            repaired_strategy_enabled: null,
          },
        })],
      })),
    )
    const result = await fetchOfficialRankingReadOnlyPreview(lottery, window, request)
    expect(result.items[0]?.source_parity).toMatchObject({
      conclusion: 'NO_ORIGINAL',
      compared_periods: 0,
      different_periods: null,
    })
  })

  it('accepts nullable family verdict and rejects malformed verdict or exclusion payloads', async () => {
    for (const family_verdict of [null, undefined]) {
      const request = vi.fn<typeof fetch>().mockResolvedValue(response(payload({ family_verdict })))
      const result = await fetchOfficialRankingReadOnlyPreview(lottery, window, request)
      expect(result.family_verdict).toBe(family_verdict)
      expect(request).toHaveBeenCalledTimes(1)
    }
    for (const overrides of [
      { family_verdict: { verdict: 'UNKNOWN' } },
      { family_verdict: { verdict: ['NO_EDGE'] } },
      { excluded_items: {} },
    ]) {
      const request = vi.fn<typeof fetch>().mockResolvedValue(response(payload(overrides)))
      await expect(fetchOfficialRankingReadOnlyPreview(lottery, window, request))
        .rejects.toMatchObject({ kind: 'MALFORMED_RESPONSE' })
      expect(request).toHaveBeenCalledTimes(1)
    }
  })

  it('rejects the legacy baseline label and malformed count values instead of coercing them to zero', async () => {
    const malformed = [
      payload({ baseline_policy: 'IID' }),
      ...[-1, 1.5, null, '2'].map(failed_count => payload({ items: [row({ failed_count })] })),
    ]
    for (const body of malformed) {
      const request = vi.fn<typeof fetch>().mockResolvedValue(response(body))
      await expect(fetchOfficialRankingReadOnlyPreview(lottery, window, request))
        .rejects.toMatchObject({ kind: 'MALFORMED_RESPONSE' })
      expect(request).toHaveBeenCalledTimes(1)
      expect(request.mock.calls[0]?.[1]?.method).toBe('GET')
    }
  })

  it('rejects impossible success counts and rates outside probability bounds', async () => {
    const malformed = [
      payload({ items: [row({ successes: 3, evaluated: 2, rate: 1.5 })] }),
      payload({ items: [row({ successes: 0, evaluated: 2, rate: -0.01 })] }),
      payload({ items: [row({ successes: 2, evaluated: 2, rate: 1.01 })] }),
      payload({ items: [row({ successes: 0, evaluated: 0, target_ids: [], rate: 0.5 })] }),
      payload({ items: [row({ successes: 1, evaluated: 2, rate: 0.25 })] }),
      payload({ items: [row({ baseline: -0.01 })] }),
      payload({ items: [row({ exact_expectation: 1.01 })] }),
    ]
    for (const body of malformed) {
      const request = vi.fn<typeof fetch>().mockResolvedValue(response(body))
      await expect(fetchOfficialRankingReadOnlyPreview(lottery, window, request))
        .rejects.toMatchObject({ kind: 'MALFORMED_RESPONSE' })
      expect(request).toHaveBeenCalledTimes(1)
      expect(request.mock.calls[0]?.[1]?.method).toBe('GET')
    }
  })

  it('rejects derived gains that disagree with their source rates', async () => {
    const malformed = [
      payload({ items: [row({ delta: 0.249 })] }),
      payload({ items: [row({ structural_gain: 0.001 })] }),
      payload({ items: [row({ predictive_gain: 0.249 })] }),
      payload({ items: [row({ delta: null })] }),
      payload({ items: [], excluded_items: [row({ predictive_gain: 0.249 })] }),
    ]
    for (const body of malformed) {
      const request = vi.fn<typeof fetch>().mockResolvedValue(response(body))
      await expect(fetchOfficialRankingReadOnlyPreview(lottery, window, request))
        .rejects.toMatchObject({ kind: 'MALFORMED_RESPONSE' })
      expect(request).toHaveBeenCalledTimes(1)
      expect(request.mock.calls[0]?.[1]?.method).toBe('GET')
    }
  })

  it('accepts derived gains within numeric tolerance and preserves legal boundaries and nulls', async () => {
    const validRows = [
      row({ delta: 0.25 + 5e-10, structural_gain: 5e-10, predictive_gain: 0.25 - 5e-10 }),
      row({ successes: 0, evaluated: 2, rate: 0, baseline: 0, exact_expectation: 0,
        delta: 0, structural_gain: 0, predictive_gain: 0 }),
      row({ successes: 2, evaluated: 2, rate: 1, baseline: 1, exact_expectation: 1,
        delta: 0, structural_gain: 0, predictive_gain: 0 }),
      row({ successes: 0, evaluated: 0, target_ids: [], rate: null, baseline: null, exact_expectation: null,
        delta: -0.25, structural_gain: -0.5, predictive_gain: -0.25 }),
    ]
    for (const item of validRows) {
      const request = vi.fn<typeof fetch>().mockResolvedValue(response(payload({ items: [item] })))
      await expect(fetchOfficialRankingReadOnlyPreview(lottery, window, request)).resolves.toBeDefined()
      expect(request).toHaveBeenCalledTimes(1)
    }
  })

  it('preserves legal zero, one, null, and negative gain values', async () => {
    const legalRows = [
      row({ successes: 0, evaluated: 2, rate: 0, baseline: 0, exact_expectation: 0,
        delta: 0, structural_gain: 0, predictive_gain: 0 }),
      row({ successes: 2, evaluated: 2, rate: 1, baseline: 1, exact_expectation: 1,
        delta: 0, structural_gain: 0, predictive_gain: 0 }),
      row({ successes: 0, evaluated: 0, target_ids: [], rate: null, baseline: null, exact_expectation: null,
        delta: -0.25, structural_gain: -0.5, predictive_gain: -0.25 }),
    ]
    for (const item of legalRows) {
      const request = vi.fn<typeof fetch>().mockResolvedValue(response(payload({ items: [item] })))
      await expect(fetchOfficialRankingReadOnlyPreview(lottery, window, request)).resolves.toBeDefined()
      expect(request).toHaveBeenCalledTimes(1)
      expect(request.mock.calls[0]?.[1]?.method).toBe('GET')
    }
  })

  it('rejects invalid p-values and family counts inconsistent with tested rows', async () => {
    const malformed = [
      payload({ items: [row({ predictive_gain_p_value: -0.01 })] }),
      payload({ items: [row({ predictive_gain_p_holm: 1.01 })] }),
      payload({ family_verdict: { verdict: 'NO_EDGE', alpha: 0.05, ranked: 1, layout_above_random: 0,
        tested: 1, holm_significant: 2, bh_significant: 0, best: null } }),
      payload({ family_verdict: { verdict: 'NO_EDGE', alpha: 0.05, ranked: 1, layout_above_random: 0,
        tested: 0, holm_significant: 0, bh_significant: 1, best: null } }),
    ]
    for (const body of malformed) {
      const request = vi.fn<typeof fetch>().mockResolvedValue(response(body))
      await expect(fetchOfficialRankingReadOnlyPreview(lottery, window, request))
        .rejects.toMatchObject({ kind: 'MALFORMED_RESPONSE' })
      expect(request).toHaveBeenCalledTimes(1)
      expect(request.mock.calls[0]?.[1]?.method).toBe('GET')
    }
  })

  it('accepts comparison fields and rejects ranks that no group can hold', async () => {
    const respond = (overrides: Record<string, unknown>) => (async () => ({
      ok: true,
      json: async () => payload({ items: [row(overrides)] }),
    })) as unknown as typeof fetch

    for (const accepted of [
      { comparison_rank: 2, comparison_group_size: 3, comparison_group_id: 'g', comparison_p_holm: 0.2 },
      { comparison_rank: null, comparison_group_size: 1, comparison_note: 'SINGLE_ROW_GROUP' },
      { comparison_rank: 1, comparison_group_size: 1, comparison_group_id: 'g', ticket_sequence_fingerprint: 'abc' },
      { comparison_note: 'TICKET_EVIDENCE_UNVERIFIED' },
    ]) {
      await expect(fetchOfficialRankingReadOnlyPreview(lottery, window, respond(accepted))).resolves.toBeTruthy()
    }
    for (const rejected of [
      { comparison_rank: 1, comparison_group_size: 1 },
      { comparison_rank: 4, comparison_group_size: 3 },
      { comparison_rank: 1 },
      { comparison_group_size: 0 },
      { comparison_p_holm: 1.5 },
      { comparison_note: 'ANYTHING' },
    ]) {
      await expect(fetchOfficialRankingReadOnlyPreview(lottery, window, respond(rejected)))
        .rejects.toMatchObject({ kind: 'MALFORMED_RESPONSE' })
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

  it('returns the ranking without waiting for a failed exclusion POST and reports the failure', async () => {
    const request = vi.fn<typeof fetch>()
      .mockResolvedValueOnce(response(payload({
        excluded_items: [excludedRow('CUTOFF_UNKNOWN')],
      })))
      .mockResolvedValueOnce(response({}, 503))
    const report = vi.fn<(message: string) => void>()
    const result = await fetchOfficialRankingWithExclusionRecording(lottery, window, request, report)
    expect(result.excluded_items).toHaveLength(1)
    await Promise.resolve()
    expect(report).toHaveBeenCalledWith('HTTP 503')
    expect(request.mock.calls.map((call) => call[1]?.method ?? 'GET')).toEqual(['GET', 'POST'])
    expect(request.mock.calls[1]?.[0]).toBe('/api/experiment-results/ranking-exclusions')
    expect(request).toHaveBeenCalledTimes(2)
  })

  it('reports a network failure from the exclusion POST without rejecting the ranking', async () => {
    const request = vi.fn<typeof fetch>()
      .mockResolvedValueOnce(response(payload({ excluded_items: [excludedRow('NO_MANIFEST')] })))
      .mockRejectedValueOnce(new TypeError('network down'))
    const report = vi.fn<(message: string) => void>()
    await expect(fetchOfficialRankingWithExclusionRecording(lottery, window, request, report)).resolves.toBeDefined()
    await Promise.resolve()
    expect(report).toHaveBeenCalledWith('network down')
  })

  it('keeps excluded rows visible when the legacy route records them', async () => {
    const body = payload({ excluded_items: [excludedRow('NO_MANIFEST')] })
    const request = vi.fn<typeof fetch>().mockResolvedValue(response(body))
    const result = await fetchOfficialRankingWithExclusionRecording(lottery, window, request)
    expect(result.excluded_items).toMatchObject(body.excluded_items)
    expect(request.mock.calls.map((call) => call[1]?.method ?? 'GET')).toEqual(['GET', 'POST'])
  })

  it('accepts CONFIRMED_FUTURE_PARAMETERS exclusion reason and count', async () => {
    const body = payload({
      eligibility_summary: {
        strategy_versions: 2,
        included: 1,
        excluded: 1,
        excluded_by_reason: {
          NO_MANIFEST: 0,
          CUTOFF_UNKNOWN: 0,
          SOURCE_UNKNOWN: 0,
          CONFIRMED_FUTURE_PARAMETERS: 1,
        },
      },
      excluded_items: [
        row({
          strategy_id: 'power_biglotto_elite_7bet_layout',
          strategy_version: 'v0.1-p638-wave4+layout_v1',
          parameter_source_category: 'BACKTEST_SELECTED',
          parameter_lookahead_status: 'CONFIRMED_FUTURE',
          parameter_source_text: '參數：按回測勝率挑選；確認用到未來資料，期別未記錄（沿用大樂透原策略）',
          rank: null,
          comparison_rank: null,
          comparison_group_id: null,
          comparison_group_size: null,
          comparison_note: 'NOT_RANKED',
          ranking_exclusion_reason: 'CONFIRMED_FUTURE_PARAMETERS',
        }),
      ],
    })
    const request = vi.fn<typeof fetch>().mockResolvedValueOnce(response(body))
    const result = await fetchOfficialRankingReadOnlyPreview(lottery, window, request)
    expect(result.excluded_items).toHaveLength(1)
    expect(result.excluded_items?.[0]?.ranking_exclusion_reason).toBe('CONFIRMED_FUTURE_PARAMETERS')
  })
})
