// @vitest-environment jsdom

import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type { ReplayBackfillLotteryType } from '../src/api/replayBackfill'
import OfficialRankingPanel from '../src/features/ranking-matrix/OfficialRankingPanel.vue'
import ReplayHistoryPage from '../src/features/replay-history/ReplayHistoryPage.vue'

vi.mock('../src/api/layoutWinProbability', () => ({
  queryLayoutDecisionTable: vi.fn(async () => ({ rows: [] })),
}))

function rankingRow(overrides: Record<string, unknown> = {}) {
  return {
    strategy_id: 'strategy-a',
    strategy_name: 'Strategy A',
    registered: true,
    strategy_version: 'v3',
    source_parity: {
      conclusion: 'DIFFERENT',
      compared_periods: 100,
      different_periods: 7,
      repaired_strategy_id: 'strategy-a-fixed',
      repaired_strategy_enabled: false,
    },
    execution_version: 'exec-v4',
    dataset_identity: 'dataset-2',
    run_id: 'run-7',
    scope_status: 'MANIFEST',
    missing_target_evidence: 0,
    conflicting_target_evidence: 0,
    ticket_count: 5,
    target_ids: ['101'],
    start_date: '2026-01-01',
    end_date: '2026-01-01',
    successes: 1,
    evaluated: 1,
    missing: 0,
    unknown: 0,
    failed_count: 0,
    not_eligible_count: 0,
    rate: 1,
    baseline: 0.2,
    delta: 0.8,
    exact_expectation: 0.3,
    structural_gain: 0.1,
    predictive_gain: 0.7,
    unknown_reason: null,
    rank: 1,
    comparison_rank: 1,
    comparison_group_size: 1,
    ...overrides,
  }
}

function response(payload: unknown, status = 200): Response {
  return {
    ok: status < 400,
    status,
    json: vi.fn().mockResolvedValue(payload),
  } as unknown as Response
}

function installApi(options: {
  includeRepresented?: boolean
  predictionRunId?: string | null
  predictionResponse?: (url: URL, init: RequestInit | undefined) => Promise<Response>
} = {}) {
  const fetchMock = vi.fn<typeof fetch>((input, init) => {
    const url = new URL(String(input), 'http://localhost')
    if (url.pathname === '/api/v1/replay-backfill/official-ranking') {
      const lotteryType = url.searchParams.get('lottery_type') as ReplayBackfillLotteryType
      const ticketCount = Number(url.searchParams.get('tickets')) || 5
      const rows = lotteryType === 'DAILY_539' && options.includeRepresented
        ? [
            rankingRow({ run_id: 'representative-run', ticket_count: ticketCount, strategy_name: 'Strategy A representative' }),
            rankingRow({ run_id: 'run-7', ticket_count: ticketCount, represented_by_run_id: 'representative-run' }),
          ]
        : [rankingRow({ ticket_count: ticketCount })]
      return Promise.resolve(response({ items: rows, excluded_items: [] }))
    }
    if (url.pathname === '/api/v1/replay-strategy-inventory') {
      return Promise.resolve(response({
        lottery_type: url.searchParams.get('lottery_type'),
        strategy_count: 0,
        strategies: [],
      }))
    }
    if (url.pathname === '/api/v1/replay-backfill/strategies') {
      return Promise.resolve(response({ items: [], total_count: 0, next_cursor: null }))
    }
    if (url.pathname === '/api/v1/replay-backfill/coverage') {
      return Promise.resolve(response({
        expected_strategy_count: 0,
        expected_target_count: 0,
        expected_cell_count: 0,
        completed_cell_count: 0,
        failed_cell_count: 0,
        closed_cell_count: 0,
        complete_coverage_percent: 0,
        missing_strategy_ids: [],
        run_id: url.searchParams.get('run_id') || null,
      }))
    }
    if (url.pathname === '/api/v1/replay-backfill/predictions') {
      if (options.predictionResponse) return options.predictionResponse(url, init)
      const runId = options.predictionRunId === undefined
        ? url.searchParams.get('run_id')
        : options.predictionRunId
      const hasResult = runId !== null
      return Promise.resolve(response({
        run_id: runId,
        total_count: hasResult ? 1 : 0,
        items: hasResult ? [{
          lottery_type: url.searchParams.get('lottery_type'),
          strategy_id: url.searchParams.get('strategy_id'),
          strategy_version: url.searchParams.get('strategy_version'),
          target_draw_number: '115000011',
          target_draw_date: '2026-01-01',
          prediction_status: 'COMPLETE',
          predicted_tickets: [],
          actual_main_numbers: [],
          actual_special_numbers: [],
          portfolio_any_prize: null,
          best_main_hits: null,
          source_kind: 'test',
          data_status: 'VERIFIED',
          training: {
            training_status: 'UNKNOWN',
            model_version: null,
            training_cutoff: null,
            training_artifact_id: null,
          },
        }] : [],
        next_cursor: null,
      }))
    }
    throw new Error(`Unexpected fetch: ${url}`)
  })
  vi.stubGlobal('fetch', fetchMock)
  return fetchMock
}

function requestUrls(fetchMock: ReturnType<typeof installApi>, pathname: string): URL[] {
  return fetchMock.mock.calls
    .map(([input]) => new URL(String(input), 'http://localhost'))
    .filter((url) => url.pathname === pathname)
}

afterEach(() => {
  vi.unstubAllGlobals()
  window.history.replaceState(null, '', '/')
})

describe('ranking row direct history links', () => {
  it.each([
    ['BIG_LOTTO', false],
    ['POWER_LOTTO', false],
    ['DAILY_539', false],
    ['DAILY_539', true],
  ] as const)(
    'K1 opens exact %s %s history and sends the row Run×version to predictions',
    async (lotteryType, represented) => {
      const fetchMock = installApi({ includeRepresented: represented })
      const initialUrl = `/?lottery=${lotteryType}&window=FULL&tickets=5#/ranking-matrix`
      window.history.replaceState(null, '', initialUrl)
      const ranking = mount(OfficialRankingPanel)
      await flushPromises()

      if (represented) {
        await ranking.get('[data-testid="show-represented-runs"]').setValue(true)
      }
      const rowLinks = ranking.findAll('tbody a')
      const link = represented
        ? rowLinks.find((candidate) => candidate.text().includes('Strategy A (strategy-a)'))
        : rowLinks[0]
      expect(link?.element.tagName).toBe('A')
      expect(link?.attributes('href')).toContain('#/replay-history')
      const historySearch = new URL(link?.attributes('href') ?? '', 'http://localhost').searchParams
      expect(historySearch.get('replay_source_parity')).toBe('DIFFERENT')
      expect(historySearch.get('replay_source_different_periods')).toBe('7')
      const href = link?.attributes('href')
      expect(href).toBeTruthy()
      let clickObserved = false
      link?.element.addEventListener('click', (event) => {
        clickObserved = true
        event.preventDefault()
      }, { once: true })
      await link?.trigger('click')
      expect(clickObserved).toBe(true)

      window.history.pushState(null, '', href)
      ranking.unmount()
      const history = mount(ReplayHistoryPage)
      await vi.waitFor(() => {
        expect(requestUrls(fetchMock, '/api/v1/replay-backfill/predictions')).toHaveLength(1)
      })
      await flushPromises()

      const predictionRequest = requestUrls(fetchMock, '/api/v1/replay-backfill/predictions')[0]
      expect(Object.fromEntries(predictionRequest!.searchParams)).toMatchObject({
        lottery_type: lotteryType,
        strategy_id: 'strategy-a',
        strategy_version: 'v3',
        run_id: 'run-7',
        period: 'ALL',
      })
      expect(history.get('[data-testid="backfill-run-scope"]').text()).toContain('run-7')
      expect(history.get('[data-testid="backfill-version-selection"]').text()).toContain('v3')
      expect(history.text()).toContain('115000011')
      expect(requestUrls(fetchMock, '/api/v1/replay-backfill/strategy-runs')).toHaveLength(0)
      history.unmount()
    },
  )

  it('retains exact Run×version when the period changes while a request is pending', async () => {
    let resolveFirstRequest: (value: Response) => void = () => undefined
    const firstRequest = new Promise<Response>((resolve) => {
      resolveFirstRequest = resolve
    })
    let predictionCallCount = 0
    let firstRequestSignal: AbortSignal | undefined
    const fetchMock = installApi({
      predictionResponse: (url, init) => {
        predictionCallCount += 1
        if (predictionCallCount === 1) {
          firstRequestSignal = init?.signal ?? undefined
          return firstRequest
        }
        const runId = url.searchParams.get('run_id')
        const strategyVersion = url.searchParams.get('strategy_version')
        return Promise.resolve(response({
          run_id: runId,
          total_count: 1,
          items: [{
            lottery_type: url.searchParams.get('lottery_type'),
            strategy_id: url.searchParams.get('strategy_id'),
            strategy_version: strategyVersion,
            target_draw_number: '115000011',
            target_draw_date: '2026-01-01',
            prediction_status: 'COMPLETE',
            predicted_tickets: [],
            actual_main_numbers: [],
            actual_special_numbers: [],
            portfolio_any_prize: null,
            best_main_hits: null,
            source_kind: 'test',
            data_status: 'VERIFIED',
            training: {
              training_status: 'UNKNOWN',
              model_version: null,
              training_cutoff: null,
              training_artifact_id: null,
            },
          }],
          next_cursor: null,
        }))
      },
    })
    window.history.replaceState(
      null,
      '',
      '/?replay_lottery_type=BIG_LOTTO&replay_strategy_id=strategy-a&replay_strategy_version=v3&replay_run_id=run-7#/replay-history',
    )
    const wrapper = mount(ReplayHistoryPage)
    await vi.waitFor(() => {
      expect(requestUrls(fetchMock, '/api/v1/replay-backfill/predictions')).toHaveLength(1)
    })
    const initialRequest = requestUrls(fetchMock, '/api/v1/replay-backfill/predictions')[0]
    expect(initialRequest?.searchParams.get('period')).toBe('ALL')
    expect(initialRequest?.searchParams.get('strategy_version')).toBe('v3')

    await wrapper.get('select[name="period"]').setValue('50')
    expect(firstRequestSignal?.aborted).toBe(true)
    await wrapper.get('form.filter-panel').trigger('submit')
    await vi.waitFor(() => {
      expect(requestUrls(fetchMock, '/api/v1/replay-backfill/predictions')).toHaveLength(2)
    })
    const recentRequest = requestUrls(fetchMock, '/api/v1/replay-backfill/predictions')[1]
    expect(recentRequest?.searchParams.get('period')).toBe('50')
    expect(recentRequest?.searchParams.get('strategy_version')).toBe('v3')
    expect(recentRequest?.searchParams.get('run_id')).toBe('run-7')

    await flushPromises()
    await wrapper.get('select[name="period"]').setValue('ALL')
    await wrapper.get('form.filter-panel').trigger('submit')
    await vi.waitFor(() => {
      expect(requestUrls(fetchMock, '/api/v1/replay-backfill/predictions')).toHaveLength(3)
    })
    const allRequest = requestUrls(fetchMock, '/api/v1/replay-backfill/predictions')[2]
    expect(allRequest?.searchParams.get('period')).toBe('ALL')
    expect(allRequest?.searchParams.get('strategy_version')).toBe('v3')
    expect(allRequest?.searchParams.get('run_id')).toBe('run-7')

    resolveFirstRequest(response({ run_id: 'run-7', total_count: 0, items: [], next_cursor: null }))
    await flushPromises()
    expect(wrapper.text()).toContain('115000011')
    expect(wrapper.text()).not.toContain('找不到這個版本')
    wrapper.unmount()
  })

  it('K2 reports a missing exact Run×version and never queries another Run', async () => {
    const fetchMock = installApi({ predictionRunId: 'different-run' })
    window.history.replaceState(
      null,
      '',
      '/?replay_lottery_type=POWER_LOTTO&replay_strategy_id=strategy-a&replay_strategy_version=v3&replay_run_id=run-7#/replay-history',
    )
    const wrapper = mount(ReplayHistoryPage)
    await flushPromises()

    expect(wrapper.get('[data-testid="replay-history-link-message"]').text()).toContain('找不到這個版本')
    expect(requestUrls(fetchMock, '/api/v1/replay-backfill/predictions')).toHaveLength(1)
    expect(requestUrls(fetchMock, '/api/v1/replay-backfill/predictions')[0]?.searchParams.get('run_id'))
      .toBe('run-7')
    expect(wrapper.find('[data-testid="backfill-run-scope"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('K2 rejects a predictions response that does not confirm the exact Run', async () => {
    const fetchMock = installApi({ predictionRunId: null })
    window.history.replaceState(
      null,
      '',
      '/?replay_lottery_type=BIG_LOTTO&replay_strategy_id=strategy-a&replay_strategy_version=v3&replay_run_id=run-7#/replay-history',
    )
    const wrapper = mount(ReplayHistoryPage)
    await vi.waitFor(() => {
      expect(requestUrls(fetchMock, '/api/v1/replay-backfill/predictions')).toHaveLength(1)
    })
    await flushPromises()

    expect(wrapper.get('[data-testid="replay-history-link-message"]').text()).toContain('找不到這個版本')
    expect(requestUrls(fetchMock, '/api/v1/replay-backfill/predictions')[0]?.searchParams.get('run_id'))
      .toBe('run-7')
    expect(wrapper.find('[data-testid="backfill-run-scope"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('K2 returns invalid URL parameters to Strategy history replay defaults with a visible explanation', async () => {
    const fetchMock = installApi()
    window.history.replaceState(
      null,
      '',
      '/?replay_lottery_type=UNKNOWN&replay_strategy_id=strategy-a&replay_strategy_version=v3&replay_run_id=run-7#/replay-history',
    )
    const wrapper = mount(ReplayHistoryPage)
    await flushPromises()

    expect(wrapper.get('[data-testid="replay-history-link-message"]').text()).toContain('參數不完整或無效')
    expect(requestUrls(fetchMock, '/api/v1/replay-backfill/predictions')).toHaveLength(0)
    expect(requestUrls(fetchMock, '/api/v1/replay-backfill/strategy-runs')).toHaveLength(0)
    const defaultTab = wrapper.findAll('nav[aria-label="Replay history sections"] button')
      .find((button) => button.text().trim() === 'Strategy history replay')
    expect(defaultTab?.attributes('aria-pressed')).toBe('true')
    wrapper.unmount()
  })

  it('K2 keeps the no-parameter page on Strategy history replay without querying predictions', async () => {
    const fetchMock = installApi()
    window.history.replaceState(null, '', '/#/replay-history')
    const wrapper = mount(ReplayHistoryPage)
    await flushPromises()

    expect(wrapper.find('[data-testid="replay-history-link-message"]').exists()).toBe(false)
    expect(requestUrls(fetchMock, '/api/v1/replay-backfill/predictions')).toHaveLength(0)
    expect(requestUrls(fetchMock, '/api/v1/replay-backfill/strategy-runs')).toHaveLength(0)
    const defaultTab = wrapper.findAll('nav[aria-label="Replay history sections"] button')
      .find((button) => button.text().trim() === 'Strategy history replay')
    expect(defaultTab?.attributes('aria-pressed')).toBe('true')
    wrapper.unmount()
  })

  it('keeps existing replay_run_id and replay_strategy_id links working without version filtering', async () => {
    const fetchMock = installApi()
    window.history.replaceState(
      null,
      '',
      '/?replay_run_id=legacy-run&replay_strategy_id=legacy-strategy#/replay-history',
    )
    const wrapper = mount(ReplayHistoryPage)
    await vi.waitFor(() => {
      expect(requestUrls(fetchMock, '/api/v1/replay-backfill/predictions')).toHaveLength(1)
    })

    const predictionRequest = requestUrls(fetchMock, '/api/v1/replay-backfill/predictions')[0]
    expect(Object.fromEntries(predictionRequest!.searchParams)).toMatchObject({
      lottery_type: 'BIG_LOTTO',
      run_id: 'legacy-run',
      strategy_id: 'legacy-strategy',
      period: 'ALL',
    })
    expect(predictionRequest?.searchParams.has('strategy_version')).toBe(false)
    expect(requestUrls(fetchMock, '/api/v1/replay-backfill/strategy-runs')).toHaveLength(0)
    wrapper.unmount()
  })

  it('K3 keeps ranking filters in the outgoing link and restores them on browser back', async () => {
    const fetchMock = installApi()
    const initialUrl = '/?lottery=POWER_LOTTO&window=FULL&tickets=5#/ranking-matrix'
    window.history.replaceState(null, '', initialUrl)
    const ranking = mount(OfficialRankingPanel)
    await flushPromises()
    const href = ranking.get('tbody a').attributes('href')
    const next = new URL(href, 'http://localhost')
    expect(Object.fromEntries(next.searchParams)).toMatchObject({
      lottery: 'POWER_LOTTO',
      window: 'FULL',
      tickets: '5',
    })
    window.history.pushState(null, '', href)
    ranking.unmount()
    const history = mount(ReplayHistoryPage)
    await flushPromises()
      expect(history.get('[data-testid="replay-history-source-parity"]').text()).toContain('和原始程式不同票：7 期')
      expect(history.get('[data-testid="replay-history-source-parity"]').text()).toContain('修正版尚未啟用：strategy-a-fixed')
    history.unmount()
    window.history.back()
    await vi.waitFor(() => expect(window.location.href).toContain(initialUrl), { timeout: 2_000 })

    const restoredRanking = mount(OfficialRankingPanel)
    await flushPromises()
    expect((restoredRanking.get('[data-testid="official-lottery"]').element as HTMLSelectElement).value)
      .toBe('POWER_LOTTO')
    expect((restoredRanking.get('[data-testid="official-window"]').element as HTMLSelectElement).value)
      .toBe('FULL')
    expect((restoredRanking.get('select:not([data-testid])').element as HTMLSelectElement).value)
      .toBe('5')
    restoredRanking.unmount()
  })
})
