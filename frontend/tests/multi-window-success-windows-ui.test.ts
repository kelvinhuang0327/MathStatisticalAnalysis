// @vitest-environment jsdom

import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'

import {
  getP638MultiWindowSuccessWindows,
  getT539MultiWindowSuccessWindows,
} from '../src/api/multiWindowSuccessWindows'
import type { components } from '../src/api/generated/openapi'
import MultiWindowSuccessWindowsPanel from '../src/features/multiwindow-success/MultiWindowSuccessWindowsPanel.vue'

type ResponseBody = components['schemas']['MultiWindowSuccessWindowsResponse']
type Row = components['schemas']['MultiWindowRowView']
type ExactRational = components['schemas']['ExactRationalView']

function exact(numerator: string, denominator: string, decimal: string): ExactRational {
  return { numerator, denominator, decimal_18: decimal }
}

function multiWindowRow(
  runId: string,
  lotteryType: string,
  overrides: Partial<Row> = {},
): Row {
  return {
    lottery_type: lotteryType,
    run_id: runId,
    strategy_id: 'strategy-alpha',
    strategy_version: 'v3',
    native_ticket_count: 2,
    window_kind: 'LONG',
    window_role: 'PRIMARY_EVIDENCE',
    status: 'COMPLETE',
    source_target_count: 8,
    requested_target_count: 8,
    actual_target_count: 8,
    first_target_id: 'target-1',
    first_target_date: '2026-01-01',
    last_target_id: 'target-8',
    last_target_date: '2026-02-01',
    observed_winning_target_count: 1,
    observed_winning_target_rate: exact('1', '8', '0.125000000000000000'),
    observed_ticket_count: 16,
    observed_winning_ticket_count: 3,
    observed_ticket_winning_rate: exact('3', '16', '0.187500000000000000'),
    prize_tier_vector: [],
    highest_prize_tier: null,
    null_single_ticket_probability: exact('1', '100', '0.010000000000000000'),
    null_portfolio_probability: exact('2', '25', '0.080000000000000000'),
    expected_null_target_successes: exact('4', '25', '0.160000000000000000'),
    observed_minus_null_rate: exact('9', '100', '0.090000000000000000'),
    lift_vs_null: exact('9', '8', '1.125000000000000000'),
    raw_p_value: exact('1', '4', '0.250000000000000000'),
    by_adjusted_p_value: exact('1', '2', '0.500000000000000000'),
    evidence_status: 'DESCRIPTIVE_ONLY',
    ...overrides,
  }
}

function response(
  runId: string,
  lotteryType: string,
  rows: Row[] = [multiWindowRow(runId, lotteryType)],
): ResponseBody {
  return {
    lottery_type: lotteryType,
    run_id: runId,
    schema_version: 'multi-window-success-windows-v1',
    source_sha256: 'a'.repeat(64),
    source_commit: 'b'.repeat(40),
    strategy_set_fingerprint: 'c'.repeat(64),
    status: 'COMPLETE',
    draw_count: 8,
    event: 'ANY_PRIZE',
    evidence_status: 'DESCRIPTIVE_ONLY',
    research_only: true,
    promotion_allowed: false,
    window_definitions: [],
    null_contract: {
      lottery_type: lotteryType,
      game_spec: 'fixture game spec',
      sampling_policy: 'WITHOUT_REPLACEMENT',
      official_evaluator: 'official evaluator',
      prize_rule_version: 'v1',
      prize_rule_source_sha256: 'd'.repeat(64),
      legal_ticket_count: 100,
      any_prize_ticket_count: 10,
      single_ticket_any_prize_probability: exact('1', '10', '0.100000000000000000'),
      portfolio_formula: 'fixture formula',
      hit_state_weights: [],
    },
    strategy_count: 1,
    family_size: 1,
    rows,
    stability: [],
    source_authority: 'fixture authority',
  }
}

function apiResponse(payload: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: vi.fn().mockResolvedValue(payload),
  } as unknown as Response
}

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('multi-window success windows API and UI', () => {
  it.each([
    [
      'a decimal that disagrees with its fraction',
      response('bad-decimal', 'POWER_LOTTO', [
        multiWindowRow('bad-decimal', 'POWER_LOTTO', {
          observed_winning_target_rate: exact('1', '8', '0.126000000000000000'),
        }),
      ]),
    ],
    [
      'a probability above one',
      response('bad-probability', 'POWER_LOTTO', [
        multiWindowRow('bad-probability', 'POWER_LOTTO', {
          null_portfolio_probability: exact('2', '1', '2.000000000000000000'),
        }),
      ]),
    ],
    [
      'a winning count above the observed count',
      response('bad-count', 'POWER_LOTTO', [
        multiWindowRow('bad-count', 'POWER_LOTTO', { observed_winning_ticket_count: 17 }),
      ]),
    ],
    [
      'a null contract for a different lottery',
      {
        ...response('bad-null-contract', 'POWER_LOTTO'),
        null_contract: {
          ...response('bad-null-contract', 'POWER_LOTTO').null_contract,
          lottery_type: 'DAILY_539',
        },
      },
    ],
    [
      'zero observations represented as a zero rate',
      response('bad-zero-rate', 'POWER_LOTTO', [
        multiWindowRow('bad-zero-rate', 'POWER_LOTTO', {
          actual_target_count: 0,
          observed_winning_target_count: 0,
          observed_winning_target_rate: exact('0', '1', '0.000000000000000000'),
          observed_ticket_count: 0,
          observed_winning_ticket_count: 0,
          observed_ticket_winning_rate: exact('0', '1', '0.000000000000000000'),
        }),
      ]),
    ],
  ])('rejects HTTP 200 payloads with %s', async (_description, payload) => {
    vi.stubGlobal('fetch', vi.fn<typeof fetch>().mockResolvedValueOnce(apiResponse(payload)))

    await expect(getP638MultiWindowSuccessWindows(payload.run_id)).rejects.toMatchObject({
      name: 'MultiWindowSuccessWindowsRequestError',
      kind: 'MALFORMED_RESPONSE',
    })
  })

  it.each([
    ['zero denominator', exact('1', '0', '0.000000000000000000')],
    ['negative denominator', exact('1', '-3', '-0.333333333333333333')],
    ['nonnumeric numerator', exact('NaN', '1', '0.000000000000000000')],
    ['fractional numerator', exact('1.5', '1', '1.500000000000000000')],
    ['null numerator', exact(null as unknown as string, '1', '0.000000000000000000')],
  ])('rejects an ExactRational with %s', async (_description, rational) => {
    const payload = response('bad-rational-text', 'POWER_LOTTO', [
      multiWindowRow('bad-rational-text', 'POWER_LOTTO', {
        null_single_ticket_probability: rational,
      }),
    ])
    vi.stubGlobal('fetch', vi.fn<typeof fetch>().mockResolvedValueOnce(apiResponse(payload)))

    await expect(getP638MultiWindowSuccessWindows('bad-rational-text')).rejects.toMatchObject({
      name: 'MultiWindowSuccessWindowsRequestError',
      kind: 'MALFORMED_RESPONSE',
    })
  })

  it('keeps signed differences, lifts above one, and decimal rounding exact', async () => {
    const payload = response('exact-edges', 'POWER_LOTTO', [
      multiWindowRow('exact-edges', 'POWER_LOTTO', {
        observed_minus_null_rate: exact('-1', '8', '-0.125000000000000000'),
        lift_vs_null: exact('9007199254740993', '9007199254740992', '1.000000000000000111'),
        raw_p_value: exact('1', '6', '0.166666666666666667'),
        by_adjusted_p_value: exact('1', '2000000000000000000', '0.000000000000000000'),
      }),
    ])
    vi.stubGlobal('fetch', vi.fn<typeof fetch>().mockResolvedValueOnce(apiResponse(payload)))

    await expect(getP638MultiWindowSuccessWindows('exact-edges')).resolves.toEqual(payload)
  })

  it('restores every displayed exact fraction from the compact response', async () => {
    const payload = response('packed-adjusted-p', 'DAILY_539')
    const row = payload.rows[0]
    if (!row) throw new Error('fixture row is missing')
    row.observed_winning_target_rate = exact(
      null as unknown as string,
      null as unknown as string,
      '0.333333333333333333',
    )
    row.observed_winning_target_rate_exact_ref = 0
    row.observed_ticket_winning_rate = exact(
      null as unknown as string,
      null as unknown as string,
      '0.125000000000000000',
    )
    row.observed_ticket_winning_rate_exact_ref = 1
    row.null_single_ticket_probability = exact(
      null as unknown as string,
      null as unknown as string,
      '0.010000000000000000',
    )
    row.null_single_ticket_probability_exact_ref = 2
    row.null_portfolio_probability = exact(
      null as unknown as string,
      null as unknown as string,
      '0.080000000000000000',
    )
    row.null_portfolio_probability_exact_ref = 3
    row.by_adjusted_p_value = exact(
      null as unknown as string,
      null as unknown as string,
      '0.333333333333333333',
    )
    row.by_adjusted_p_value_exact_ref = 0
    payload.displayed_exact_rational_binary = [
      ['AQ==', 'Aw=='],
      ['AQ==', 'CA=='],
      ['AQ==', 'ZA=='],
      ['Ag==', 'GQ=='],
    ]
    vi.stubGlobal('fetch', vi.fn<typeof fetch>().mockResolvedValueOnce(apiResponse(payload)))

    const restored = await getT539MultiWindowSuccessWindows('packed-adjusted-p')

    expect(restored.rows[0]?.observed_winning_target_rate).toEqual(
      exact('1', '3', '0.333333333333333333'),
    )
    expect(restored.rows[0]?.observed_ticket_winning_rate).toEqual(
      exact('1', '8', '0.125000000000000000'),
    )
    expect(restored.rows[0]?.null_single_ticket_probability).toEqual(
      exact('1', '100', '0.010000000000000000'),
    )
    expect(restored.rows[0]?.null_portfolio_probability).toEqual(
      exact('2', '25', '0.080000000000000000'),
    )
    expect(restored.rows[0]?.by_adjusted_p_value).toEqual(
      exact('1', '3', '0.333333333333333333'),
    )
    expect(restored.rows[0]).not.toHaveProperty('by_adjusted_p_value_exact_ref')
    expect(restored).not.toHaveProperty('displayed_exact_rational_binary')
    expect(String(vi.mocked(fetch).mock.calls[0]?.[0])).toBe(
      '/api/v1/t539-historical/runs/packed-adjusted-p/success-windows',
    )
  })

  it('uses each generated-contract GET endpoint and retains its exact rational strings', async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(apiResponse(response('run/p638', 'POWER_LOTTO')))
      .mockResolvedValueOnce(apiResponse(response('run/t539', 'DAILY_539')))
    vi.stubGlobal('fetch', fetchMock)

    const p638 = await getP638MultiWindowSuccessWindows('run/p638')
    const t539 = await getT539MultiWindowSuccessWindows('run/t539')

    expect(fetchMock.mock.calls[0]?.[0]).toBe(
      '/api/v1/p638-historical/current-runs/run%2Fp638/success-windows',
    )
    expect(fetchMock.mock.calls[1]?.[0]).toBe('/api/v1/t539-historical/runs/run%2Ft539/success-windows')
    expect(fetchMock.mock.calls.every(([, init]) => init?.method === 'GET')).toBe(true)
    expect(p638.rows[0]?.observed_winning_target_rate).toEqual(
      exact('1', '8', '0.125000000000000000'),
    )
    expect(t539.rows[0]?.observed_ticket_winning_rate).toEqual(
      exact('3', '16', '0.187500000000000000'),
    )
  })

  it('loads only the selected run and removes an older result after switching runs', async () => {
    const fetchMock = vi.fn<typeof fetch>().mockImplementation((input) => {
      const runId = String(input).includes('/run-two/') ? 'run-two' : 'run-one'
      const strategyId = runId === 'run-one' ? 'old-strategy' : 'selected-strategy'
      return Promise.resolve(
        apiResponse(
          response(runId, 'POWER_LOTTO', [
            multiWindowRow(runId, 'POWER_LOTTO', { strategy_id: strategyId }),
          ]),
        ),
      )
    })
    vi.stubGlobal('fetch', fetchMock)

    const wrapper = mount(MultiWindowSuccessWindowsPanel, {
      props: { lottery: 'P638', runId: 'run-one' },
    })
    await flushPromises()
    expect(wrapper.text()).toContain('old-strategy')
    expect(wrapper.text()).toContain('Target span: 2026-01-01 · target-1')
    expect(wrapper.text()).toContain('2026-02-01 · target-8')
    expect(wrapper.text()).toContain('Source targets: 8 · requested targets: 8')
    expect(wrapper.text()).toContain('0.125000000000000000 (1/8)')
    expect(wrapper.text()).toContain('0.187500000000000000 (3/16)')
    expect(wrapper.text()).toContain('0.500000000000000000 (1/2)')
    expect(wrapper.text()).toContain('Portfolio: 0.080000000000000000 (2/25)')

    await wrapper.setProps({ runId: 'run-two' })
    await flushPromises()

    expect(fetchMock.mock.calls.map(([url]) => String(url))).toEqual([
      '/api/v1/p638-historical/current-runs/run-one/success-windows',
      '/api/v1/p638-historical/current-runs/run-two/success-windows',
    ])
    expect(wrapper.text()).toContain('selected-strategy')
    expect(wrapper.text()).not.toContain('old-strategy')
    expect(wrapper.text()).toContain('run-two')
    wrapper.unmount()
  })

  it('ignores a late response from the previous run even when fetch does not honor abort', async () => {
    let resolveSlow: ((value: Response) => void) | undefined
    const fetchMock = vi.fn<typeof fetch>().mockImplementation((input) => {
      if (String(input).includes('/slow-run/')) {
        return new Promise<Response>((resolve) => {
          resolveSlow = resolve
        })
      }
      return Promise.resolve(
        apiResponse(
          response('fast-run', 'DAILY_539', [
            multiWindowRow('fast-run', 'DAILY_539', { strategy_id: 'fast-result' }),
          ]),
        ),
      )
    })
    vi.stubGlobal('fetch', fetchMock)

    const wrapper = mount(MultiWindowSuccessWindowsPanel, {
      props: { lottery: 'T539', runId: 'slow-run' },
    })
    expect(wrapper.text()).toContain('Loading multi-window results for slow-run')
    await wrapper.setProps({ runId: 'fast-run' })
    await flushPromises()
    resolveSlow?.(apiResponse(response('slow-run', 'DAILY_539', [
      multiWindowRow('slow-run', 'DAILY_539', { strategy_id: 'stale-result' }),
    ])))
    await flushPromises()

    expect(wrapper.text()).toContain('fast-result')
    expect(wrapper.text()).not.toContain('stale-result')
    wrapper.unmount()
  })

  it.each([
    [404, 'P638_CURRENT_RUN_NOT_FOUND', 'HTTP_ERROR · HTTP 404'],
    [422, 'REQUEST_VALIDATION_FAILED', 'HTTP_ERROR · HTTP 422'],
    [503, 'P638_HISTORICAL_UNAVAILABLE', 'HTTP 503'],
  ])('shows HTTP %s and retries the selected run', async (status, errorCode, expectedText) => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        apiResponse({ error_code: errorCode, message: 'The request has no available result.' }, status),
      )
      .mockResolvedValueOnce(apiResponse(response('retry-run', 'POWER_LOTTO')))
    vi.stubGlobal('fetch', fetchMock)

    const wrapper = mount(MultiWindowSuccessWindowsPanel, {
      props: { lottery: 'P638', runId: 'retry-run' },
    })
    await flushPromises()

    expect(wrapper.text()).toContain(expectedText)
    expect(wrapper.text()).toContain(errorCode)
    expect(wrapper.get('[data-testid="p638-multi-window-retry"]').exists()).toBe(true)
    await wrapper.get('[data-testid="p638-multi-window-retry"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('strategy-alpha')
    expect(fetchMock).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it('renders empty, null, target, ticket, baseline, adjusted p-value, and evidence values without inventing numbers', async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(apiResponse(response('empty-run', 'DAILY_539', [])))
      .mockResolvedValueOnce(
        apiResponse(
          response('null-run', 'DAILY_539', [
            multiWindowRow('null-run', 'DAILY_539', {
              observed_winning_target_rate: null,
              observed_ticket_winning_rate: null,
              by_adjusted_p_value: null,
              evidence_status: 'INSUFFICIENT_EVIDENCE',
            }),
          ]),
        ),
      )
    vi.stubGlobal('fetch', fetchMock)

    const wrapper = mount(MultiWindowSuccessWindowsPanel, {
      props: { lottery: 'T539', runId: 'empty-run' },
    })
    await flushPromises()
    expect(wrapper.text()).toContain('No multi-window success-window rows are available')
    expect(wrapper.text()).toContain('API query: SUCCESS_EMPTY')

    await wrapper.setProps({ runId: 'null-run' })
    await flushPromises()
    expect(wrapper.text()).toContain('Unavailable (null)')
    expect(wrapper.text()).toContain('Single ticket: 0.010000000000000000 (1/100)')
    expect(wrapper.text()).toContain('Portfolio: 0.080000000000000000 (2/25)')
    expect(wrapper.text().match(/Unavailable \(null\)/g)).toHaveLength(3)
    expect(wrapper.text()).toContain('INSUFFICIENT_EVIDENCE')
    expect(wrapper.text()).toContain('native_ticket_count: 2')
    expect(wrapper.text()).toContain('LONG')
    expect(wrapper.text()).toContain('PRIMARY_EVIDENCE')
    expect(wrapper.text()).not.toContain('0/0')
    expect(wrapper.text()).not.toContain('0.500000000000000000')
    wrapper.unmount()
  })
  it('shows success state, distinct event definition, and response provenance', async () => {
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValueOnce(
      apiResponse(response('source-run', 'POWER_LOTTO')),
    )
    vi.stubGlobal('fetch', fetchMock)

    const wrapper = mount(MultiWindowSuccessWindowsPanel, {
      props: { lottery: 'P638', runId: 'source-run' },
    })
    await flushPromises()

    expect(wrapper.text()).toContain('API query: SUCCESS_WITH_DATA')
    expect(wrapper.text()).toContain('Event')
    expect(wrapper.text()).toContain('ANY_PRIZE')
    expect(wrapper.text()).toContain(
      'OFFICIAL_ANY_PRIZE means at least one ticket receives an official prize.',
    )
    expect(wrapper.text()).toContain('Source SHA-256')
    expect(wrapper.text()).toContain('a'.repeat(64))
    expect(wrapper.text()).toContain('Source commit')
    expect(wrapper.text()).toContain('b'.repeat(40))
    expect(wrapper.text()).toContain('Strategy-set fingerprint')
    expect(wrapper.text()).toContain('c'.repeat(64))
    expect(wrapper.text()).toContain('fixture authority')
    wrapper.unmount()
  })

  it.each([
    [503, 'HISTORICAL_RESULTS_NOT_CONFIGURED', 'SOURCE_NOT_CONFIGURED'],
    [503, 'P638_HISTORICAL_UNAVAILABLE', 'API_UNAVAILABLE'],
    [500, 'INTERNAL_ERROR', 'HTTP_ERROR'],
  ])('distinguishes source configuration and HTTP state for status %s', async (status, errorCode, expectedState) => {
    vi.stubGlobal(
      'fetch',
      vi.fn<typeof fetch>().mockResolvedValueOnce(
        apiResponse({ error_code: errorCode, message: 'API detail' }, status),
      ),
    )

    const wrapper = mount(MultiWindowSuccessWindowsPanel, {
      props: { lottery: 'P638', runId: 'error-run' },
    })
    await flushPromises()

    expect(wrapper.text()).toContain(expectedState)
    expect(wrapper.text()).toContain(errorCode)
    wrapper.unmount()
  })

})
