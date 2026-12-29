// @vitest-environment jsdom
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, expect, it, vi } from 'vitest'
import { queryLayoutDecisionTable, type LayoutDecisionTableResponse, type LayoutLottery } from '../../../api/layoutWinProbability'
import OfficialRankingPanel from '../OfficialRankingPanel.vue'
import { sortByExactExpectation } from '../rankingComparison'
import rankingFixtures from '../../../api/__fixtures__/official-ranking-pydantic-responses.json'
import layoutFixtures from '../../../api/__fixtures__/layout-decision-table-responses.json'
import familyVerdictCases from './fixtures/family-verdict-cases.json'
import snapshotSortFixture from './fixtures/rse1-snapshot-sort.json'
import type { FamilyVerdict } from '../familyVerdictText'

interface VerdictSeedRow {
  strategy_id: string
  strategy_name: string
  ticket_count: number
  rank: number | null
  exact_expectation: number | null
  success_rate: number | null
  predictive_gain: number | null
  predictive_gain_p_value: number | null
}

interface VerdictSeedCase {
  id: string
  rows: VerdictSeedRow[]
  actual: FamilyVerdict
}

const verdictSeedCases = familyVerdictCases.cases as unknown as VerdictSeedCase[]

function verdictSeedRow(seed: VerdictSeedCase, row: VerdictSeedRow, ticketCount = row.ticket_count) {
  const rate = row.success_rate
  const exact = row.exact_expectation
  const baseline = rate === null && exact === null
    ? null
    : seed.id === 'significant-residual-but-random-baseline-higher' ? 0.2 : 0.02
  const evaluated = rate === null ? 0 : 1000
  const best = seed.actual.best

  return {
    strategy_id: row.strategy_id,
    strategy_name: row.strategy_name,
    registered: true,
    strategy_version: 'v1',
    execution_version: 'exec-v1',
    dataset_identity: 'seed',
    run_id: seed.id,
    scope_status: 'MANIFEST',
    missing_target_evidence: 0,
    conflicting_target_evidence: 0,
    ticket_count: ticketCount,
    target_ids: ['seed'],
    start_date: '2026-01-01',
    end_date: '2026-01-01',
    successes: rate === null ? 0 : Math.round(rate * evaluated),
    evaluated,
    missing: 0,
    unknown: 0,
    failed_count: 0,
    not_eligible_count: 0,
    rate,
    baseline,
    delta: rate === null || baseline === null ? null : rate - baseline,
    exact_expectation: exact,
    structural_gain: exact === null || baseline === null ? null : exact - baseline,
    predictive_gain: row.predictive_gain,
    predictive_gain_p_value: row.predictive_gain_p_value,
    predictive_gain_p_holm: best?.strategy_id === row.strategy_id ? best.p_holm : null,
    unknown_reason: null,
    rank: row.rank,
  }
}

vi.mock('../../../api/layoutWinProbability', () => ({ queryLayoutDecisionTable: vi.fn() }))

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.unstubAllEnvs()
  vi.mocked(queryLayoutDecisionTable).mockReset()
  window.history.replaceState(null, '', '/')
})

it('resets the ticket filter when lottery or window changes', async () => {
  const row = (strategy_id: string, ticket_count: number) => ({
    strategy_id,
    strategy_name: strategy_id,
    registered: true,
    strategy_version: 'v1',
    execution_version: 'exec-v1',
    dataset_identity: 'dataset-v1',
    run_id: 'run',
    scope_status: 'MANIFEST',
    missing_target_evidence: 0,
    conflicting_target_evidence: 0,
    ticket_count,
    target_ids: ['1'],
    start_date: '2026-01-01',
    end_date: '2026-01-01',
    successes: 1,
    evaluated: 1,
    missing: 0,
    unknown: 0,
    failed_count: 0,
    not_eligible_count: 0,
    rate: 1,
    baseline: 0.5,
    delta: 0.5,
    unknown_reason: null,
    rank: 1,
  })
  const fetchMock = vi.fn(async (url: string) => ({
    ok: true,
    json: async () => ({
      eligibility_summary: {
        strategy_versions: 4,
        included: 2,
        excluded: 2,
        excluded_by_reason: { NO_MANIFEST: 1, CUTOFF_UNKNOWN: 1, SOURCE_UNKNOWN: 0 },
      },
      items: url.includes('POWER_LOTTO')
        ? [row('power-2', 2), row('power-5', 5)]
        : [row('big-2', 2), row('big-30', 30)],
    }),
  } as Response))
  vi.stubGlobal('fetch', fetchMock)
  const wrapper = mount(OfficialRankingPanel)
  const lottery = wrapper.get('[data-testid="official-lottery"]')
  const window = wrapper.get('[data-testid="official-window"]')
  const ticket = wrapper.get('select:not([data-testid])')
  await flushPromises()
  expect(wrapper.get('[data-testid="ranking-eligibility-summary"]').text()).toContain('排除 2 個')
  expect(wrapper.get('[data-testid="ranking-eligibility-summary"]').text()).toContain('無 manifest 1')

  await ticket.setValue('30')
  expect(rankingRows(wrapper)).toHaveLength(1)
  await lottery.setValue('POWER_LOTTO')
  await flushPromises()
  expect((ticket.element as HTMLSelectElement).value).toBe('ALL')
  expect(rankingRows(wrapper)).toHaveLength(2)
  expect(wrapper.get('tbody').text()).toContain('power-2')
  expect(wrapper.get('tbody').text()).toContain('power-5')

  await ticket.setValue('2')
  expect(rankingRows(wrapper)).toHaveLength(1)
  await window.setValue('FULL')
  await flushPromises()
  expect((ticket.element as HTMLSelectElement).value).toBe('ALL')
  expect(rankingRows(wrapper)).toHaveLength(2)
})

it('shows a database-version-compatible previous result until the current ranking finishes', async () => {
  const fixture = (rankingFixtures as Record<string, Record<string, unknown>>)['BIG_LOTTO|RECENT_300']!
  const fixtureItems = fixture.items as Array<Record<string, unknown>>
  const previousResult = {
    ...fixture,
    items: fixtureItems.map(row => ({ ...row, strategy_name: '舊正式庫結果' })),
  }
  const currentResult = {
    ...fixture,
    items: fixtureItems.map(row => ({ ...row, strategy_name: '目前正式庫結果' })),
  }
  const urls: string[] = []
  let resolveCurrent: ((value: Response) => void) | undefined
  const fetchMock = vi.fn((input: RequestInfo | URL) => {
    const url = String(input)
    urls.push(url)
    if (url.includes('/official-ranking/previous?')) {
      return Promise.resolve({
        ok: true,
        json: async () => ({
          available: true,
          stale: true,
          generated_at: '2026-12-29T00:00:00Z',
          result: previousResult,
        }),
      } as Response)
    }
    if (url.includes('/official-ranking/status?')) {
      return Promise.resolve({ ok: true, json: async () => ({ status: 'computing' }) } as Response)
    }
    return new Promise<Response>(resolve => { resolveCurrent = resolve })
  })
  vi.stubGlobal('fetch', fetchMock)
  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()

  const previousRequest = urls.find(url => url.includes('/official-ranking/previous?'))
  expect(previousRequest).toBeDefined()
  const query = new URL(previousRequest!, 'http://localhost').searchParams
  expect(query.get('lottery_type')).toBe('BIG_LOTTO')
  expect(query.get('window')).toBe('RECENT_300')
  expect(query.get('include_excluded')).toBe('true')
  expect(wrapper.findAll('[role="status"]').map(status => status.text()).join(' ')).toContain('匯入前的結果')
  expect(wrapper.text()).toContain('舊正式庫結果')

  resolveCurrent?.({ ok: true, json: async () => currentResult } as Response)
  await flushPromises()
  expect(wrapper.text()).toContain('目前正式庫結果')
  expect(wrapper.text()).not.toContain('匯入前的結果')
})

it('does not display a previous result when the server rejects its identity', async () => {
  const fixture = (rankingFixtures as Record<string, Record<string, unknown>>)['BIG_LOTTO|RECENT_300']!
  let resolveCurrent: ((value: Response) => void) | undefined
  vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
    if (String(input).includes('/official-ranking/previous?')) {
      return Promise.resolve({ ok: true, json: async () => ({ available: false }) } as Response)
    }
    if (String(input).includes('/official-ranking/status?')) {
      return Promise.resolve({ ok: true, json: async () => ({ status: 'computing' }) } as Response)
    }
    return new Promise<Response>(resolve => { resolveCurrent = resolve })
  }))
  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()

  expect(wrapper.find('[role="status"]').exists()).toBe(true)
  expect(wrapper.text()).not.toContain('舊正式庫結果')
  expect(wrapper.text()).not.toContain('匯入前的結果')
  resolveCurrent?.({ ok: true, json: async () => fixture } as Response)
  await flushPromises()
})

it('shows excluded warmup periods beside the displayed date range only when present', async () => {
  const base = {
    registered: true,
    strategy_version: 'v1',
    execution_version: 'exec-v1',
    dataset_identity: 'dataset-v1',
    run_id: 'run',
    scope_status: 'MANIFEST',
    missing_target_evidence: 0,
    conflicting_target_evidence: 0,
    ticket_count: 1,
    target_ids: ['1', '2'],
    start_date: '2008-01-24',
    end_date: '2025-08-14',
    successes: 1,
    evaluated: 2,
    missing: 0,
    unknown: 0,
    failed_count: 0,
    not_eligible_count: 0,
    rate: 0.5,
    baseline: 0.1,
    delta: 0.4,
    exact_expectation: null,
    structural_gain: null,
    predictive_gain: null,
    unknown_reason: null,
  }
  vi.stubGlobal('fetch', vi.fn(async () => ({
    ok: true,
    json: async () => ({
      items: [
        { ...base, strategy_id: 'warm', strategy_name: 'Warm', warmup_excluded_count: 30, rank: 1 },
        { ...base, strategy_id: 'plain', strategy_name: 'Plain', warmup_excluded_count: 0, rank: 2 },
      ],
    }),
  } as Response)))

  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()
  const rows = rankingRows(wrapper)

  expect(rows[0]?.text()).toContain('2008-01-24–2025-08-14')
  expect(rows[0]?.text()).toContain('排除熱身 30 期')
  expect(rows[1]?.text()).not.toContain('排除熱身')
  expect(wrapper.findAll('[data-testid="warmup-excluded-count"]')).toHaveLength(1)
})

it('imports excluded ranking records into the separate experiment results store', async () => {
  const requests: Array<[string, RequestInit | undefined]> = []
  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    requests.push([url, init])
    if (url === '/api/experiment-results/ranking-exclusions') {
      return { ok: true, json: async () => ({ written: 1 }) } as Response
    }
    return {
      ok: true,
      json: async () => ({
        eligibility_summary: {
          strategy_versions: 1,
          included: 0,
          excluded: 1,
          excluded_by_reason: { NO_MANIFEST: 0, CUTOFF_UNKNOWN: 0, SOURCE_UNKNOWN: 1 },
        },
        items: [],
        excluded_items: [{
          strategy_id: 'unknown-source',
          strategy_version: 'v0.5',
          run_id: 'replay-run',
          ranking_exclusion_reason: 'SOURCE_UNKNOWN',
        }],
      }),
    } as Response
  })
  vi.stubGlobal('fetch', fetchMock)
  mount(OfficialRankingPanel)
  await flushPromises()

  expect(requests[0]?.[0]).toContain('include_excluded=true')
  const persistCall = requests.find(([url]) => url === '/api/experiment-results/ranking-exclusions')
  expect(persistCall?.[1]?.method).toBe('POST')
  const body = JSON.parse(String(persistCall?.[1]?.body)) as { items: Array<Record<string, unknown>> }
  expect(body.items[0]).toMatchObject({
    strategy_id: 'unknown-source',
    strategy_version: 'v0.5',
    lottery_type: 'BIG_LOTTO',
    evaluation_window: 'RECENT_300',
    exclusion_reason: 'SOURCE_UNKNOWN',
  })
})

it('keeps the ranking visible and reports an exclusion POST failure', async () => {
  const fetchMock = vi.fn<typeof fetch>()
    .mockResolvedValueOnce({ ok: true, json: async () => ({ available: false }) } as Response)
    .mockResolvedValueOnce({ ok: true, json: async () => (rankingFixtures as Record<string, unknown>)['BIG_LOTTO|RECENT_300'] } as Response)
    .mockResolvedValueOnce({ ok: false, status: 500 } as Response)
  vi.stubGlobal('fetch', fetchMock)
  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()
  expect(wrapper.find('[role="alert"]').exists()).toBe(false)
  expect(wrapper.find('[data-testid="ranking-exclusion-warning"]').text()).toContain('HTTP 500')
  expect(wrapper.find('table').exists()).toBe(true)
})

it('does not wait for exclusion POST and keeps its warning with the selection', async () => {
  let rejectPost: ((cause: Error) => void) | undefined
  const fetchMock = vi.fn<typeof fetch>((input: RequestInfo | URL) => {
    const url = String(input)
    if (url === '/api/experiment-results/ranking-exclusions') {
      return new Promise<Response>((_resolve, reject) => { rejectPost = reject })
    }
    const params = new URL(url, 'http://localhost').searchParams
    const result = rankingFixtures as Record<string, Record<string, unknown>>
    return Promise.resolve({ ok: true, json: async () => result[`${params.get('lottery_type')}|${params.get('window')}`] } as Response)
  })
  vi.stubGlobal('fetch', fetchMock)
  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()
  expect(wrapper.find('table').exists()).toBe(true)
  expect(wrapper.find('[data-testid="ranking-exclusion-warning"]').exists()).toBe(false)
  rejectPost?.(new Error('network down'))
  await flushPromises()
  expect(wrapper.get('[data-testid="ranking-exclusion-warning"]').text()).toContain('network down')
  await wrapper.get('[data-testid="official-window"]').setValue('FULL')
  await flushPromises()
  await wrapper.get('[data-testid="official-window"]').setValue('RECENT_300')
  await flushPromises()
  expect(wrapper.get('[data-testid="ranking-exclusion-warning"]').text()).toContain('network down')
})

it.each([1, 4, 25])('preserves URL ticket filter %i when that count is in the loaded ranking', async (ticketCount) => {
  window.history.replaceState(null, '', `/ranking?lottery=BIG_LOTTO&window=RECENT_300&tickets=${ticketCount}#ranking`)
  const payload = (rankingFixtures as Record<string, { items: Array<Record<string, unknown>> }>)['BIG_LOTTO|RECENT_300']
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    if (String(input) === '/api/experiment-results/ranking-exclusions') return { ok: true } as Response
    return { ok: true, json: async () => ({ ...payload, items: payload.items.map((row) => ({ ...row, ticket_count: ticketCount })) }) } as Response
  }))
  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()
  expect((wrapper.get('select:not([data-testid])').element as HTMLSelectElement).value).toBe(String(ticketCount))
  expect(new URL(window.location.href).searchParams.get('tickets')).toBe(String(ticketCount))
})

it('falls back to ALL for a numeric URL ticket filter missing from canonical and loaded counts', async () => {
  window.history.replaceState(null, '', '/ranking?lottery=BIG_LOTTO&window=RECENT_300&tickets=26#ranking')
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    if (String(input) === '/api/experiment-results/ranking-exclusions') return { ok: true } as Response
    return { ok: true, json: async () => (rankingFixtures as Record<string, unknown>)['BIG_LOTTO|RECENT_300'] } as Response
  }))
  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()
  expect((wrapper.get('select:not([data-testid])').element as HTMLSelectElement).value).toBe('ALL')
  expect(new URL(window.location.href).searchParams.has('tickets')).toBe(false)
})

it('reports the exclusion timeout while keeping the GET result visible', async () => {
  vi.useFakeTimers()
  vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
    if (String(input) === '/api/experiment-results/ranking-exclusions') {
      return new Promise<Response>((_resolve, reject) => {
        init?.signal?.addEventListener('abort', () => reject(new DOMException('Request timed out', 'AbortError')), { once: true })
      })
    }
    return Promise.resolve({ ok: true, json: async () => (rankingFixtures as Record<string, unknown>)['BIG_LOTTO|RECENT_300'] } as Response)
  }))
  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()
  expect(wrapper.find('table').exists()).toBe(true)
  await vi.advanceTimersByTimeAsync(10_000)
  await flushPromises()
  expect(wrapper.get('[data-testid="ranking-exclusion-warning"]').text()).toContain('Request timed out')
  expect(wrapper.find('table').exists()).toBe(true)
})

it('switches lottery and window and displays Power Lotto success-rate results', async () => {
  const fetchMock = vi.fn(async (url: string) => {
    const power = url.includes('POWER_LOTTO')
    const powerBaseline = 15490 / 131461
    return { ok: true, json: async () => ({ items: [{ strategy_id: 's', strategy_name: 's', registered: false, strategy_version: 'v', execution_version: 'e', dataset_identity: 'd', run_id: 'r', ticket_count: 2, target_ids: ['1'], start_date: '2026-01-01', end_date: '2026-01-01', successes: 1, evaluated: 1, missing: 0, unknown: 0, rate: 1, baseline: power ? powerBaseline : .1, delta: power ? 1 - powerBaseline : .9, rank: 1, exact_expectation: null, structural_gain: null, predictive_gain: null, unknown_reason: null }] }) } as Response
  })
  vi.stubGlobal('fetch', fetchMock)
  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()
  expect(wrapper.text()).toContain('依現行獎規計算')
  expect(wrapper.text()).toContain('一期中任一注中任何一個獎（含普獎）就算成功：中 3 個主號以上（不論特別號），或中 2 個主號且特別號在同一張票')
  expect(wrapper.text()).not.toContain('不含普獎')
  expect(wrapper.text()).toContain('歷史獎規變更未追溯')
  expect(wrapper.text()).toContain('未登記')
  expect(wrapper.text()).toContain('100.00%')
  await wrapper.get('[data-testid="official-lottery"]').setValue('POWER_LOTTO')
  await wrapper.get('[data-testid="official-window"]').setValue('RECENT_50')
  await flushPromises()
  expect(fetchMock.mock.calls.at(-1)?.[0]).toContain('lottery_type=POWER_LOTTO&window=RECENT_50')
  expect(wrapper.text()).toContain('威力彩：一期中任一注中任何一個獎（含普獎）就算成功，也就是第 1 區中 3 個以上，或第 1 區中 1–2 個且第 2 區中。')
  expect(wrapper.text()).not.toContain('精確期望、排法增益、預測增益尚未計算。')
  expect(rankingRows(wrapper)[0]!.text()).toContain('100.00%')
  expect(rankingRows(wrapper)[0]!.text()).toContain('11.78%')
  const resultCells = rankingRows(wrapper)[0]!.findAll('td')
  expect(resultCells[16]?.text()).toBe('UNKNOWN')
  expect(resultCells[17]?.text()).toContain('無法比較')
  expect(resultCells[18]?.text()).toBe('UNKNOWN')
  expect(resultCells[19]?.text()).toBe('UNKNOWN')
  expect(wrapper.get('[data-testid="gain-fallback"]').text()).toContain('照舊看「成功率 vs 基準」')
})

it('does not display zero successes when a cohort has no evaluated periods', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => ({
    ok: true,
    json: async () => ({ items: [{ strategy_id: 's', strategy_name: 's', registered: false, strategy_version: 'v', execution_version: 'e', dataset_identity: 'd', run_id: 'r', ticket_count: 2, target_ids: ['1'], start_date: '2026-01-01', end_date: '2026-01-01', successes: 0, evaluated: 0, missing: 1, unknown: 0, rate: null, baseline: null, delta: null, rank: null, unknown_reason: null }] }),
  })))
  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()
  expect(rankingRows(wrapper)[0]!.text()).toContain('UNKNOWN')
  expect(rankingRows(wrapper)[0]!.text()).not.toMatch(/\s0\s/)
})

it('shows an undetermined window without a rate or rank', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => ({
    ok: true,
    json: async () => ({ items: [{ strategy_id: 's', strategy_name: 's', registered: false,
      strategy_version: 'v', execution_version: 'e', dataset_identity: 'd', run_id: 'r',
      scope_status: 'WINDOW_UNDETERMINED', missing_target_evidence: 1, conflicting_target_evidence: 0,
      ticket_count: 1, target_ids: ['1', '2'], start_date: '', end_date: '2026-01-01',
      successes: 0, evaluated: 0, missing: 0, unknown: 2, rate: null, baseline: null,
      delta: null, rank: null, unknown_reason: '目標日期不足, 窗口無法判定' }] }),
  })))
  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()
  const row = rankingRows(wrapper)[0]!.text()
  expect(row).toContain('WINDOW_UNDETERMINED')
  expect(row).toContain('窗口無法判定')
  expect(row).toContain('UNKNOWN')
})

it('shows exact expectation and both gains, using UNKNOWN for null values', async () => {
  const row = (
    strategy_id: string,
    exact_expectation: number | null,
    structural_gain: number | null,
    predictive_gain: number | null,
  ) => ({
    strategy_id,
    strategy_name: strategy_id,
    registered: true,
    strategy_version: 'v1',
    execution_version: 'exec-v1',
    dataset_identity: 'dataset-v1',
    run_id: 'run',
    scope_status: 'MANIFEST',
    missing_target_evidence: 0,
    conflicting_target_evidence: 0,
    ticket_count: 1,
    target_ids: ['1'],
    start_date: '2026-01-01',
    end_date: '2026-01-01',
    successes: 1,
    evaluated: 1,
    missing: 0,
    unknown: 0,
    failed_count: 0,
    not_eligible_count: 0,
    rate: 0.55,
    baseline: 0.35,
    delta: 0.2,
    exact_expectation,
    structural_gain,
    predictive_gain,
    unknown_reason: null,
    rank: 1,
  })
  vi.stubGlobal('fetch', vi.fn(async () => ({
    ok: true,
    json: async () => ({ items: [row('a-values', 0.42, 0.07, 0.13), row('b-null', null, null, null)] }),
  } as Response)))

  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()

  expect(wrapper.get('thead').text()).toContain('精確期望')
  expect(wrapper.get('thead').text()).toContain('結構增益')
  expect(wrapper.get('thead').text()).toContain('預測增益')
  expect(wrapper.get('thead').text()).not.toContain('排法增益')
  const rows = rankingRows(wrapper)
  expect(rows[0]?.findAll('td').slice(16, 20).map(cell => cell.text())).toEqual(['42.00%', '無法比較：最佳排法資料載入失敗', '7.00 pp', '13.00 pp'])
  expect(rows[1]?.findAll('td').slice(16, 20).map(cell => cell.text())).toEqual(['UNKNOWN', '無法比較：最佳排法資料載入失敗', 'UNKNOWN', 'UNKNOWN'])
  expect(rows[1]?.findAll('td').slice(13, 16).map(cell => cell.text())).toEqual(['55.00%', '35.00%', '20.00 pp'])
  expect(wrapper.get('[data-testid="gain-fallback"]').text()).toBe('1 列沒有精確期望，結構增益與預測增益顯示 UNKNOWN；這些列照舊看「成功率 vs 基準」（差值欄）。')
})

it('uses the real 54 row Big Lotto response in the best layout comparison', async () => {
  vi.mocked(queryLayoutDecisionTable).mockResolvedValue(
    layoutFixtures.BIG_LOTTO as LayoutDecisionTableResponse,
  )
  vi.stubGlobal('fetch', vi.fn(async () => ({
    ok: true,
    json: async () => rankingFixtures['BIG_LOTTO|FULL'],
  } as Response)))

  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()

  expect(queryLayoutDecisionTable).toHaveBeenCalledWith('BIG_LOTTO')
  expect(wrapper.text()).not.toContain('無法比較：最佳排法資料載入失敗')
})

it('shows both gain columns for every Big Lotto row with #689 hand-checked values and no fallback note', async () => {
  // PR #689: 5-ticket zone balance layout, 345/2092 hits, exact 547495/3579191, random 14.5471%.
  const exact = 547495 / 3579191
  const rate = 345 / 2092
  const baseline = 0.14547073573011
  vi.stubGlobal('fetch', vi.fn(async () => ({
    ok: true,
    json: async () => ({ items: [{
      strategy_id: 'zone_balance_layout', strategy_name: 'zone balance', registered: true,
      strategy_version: 'v1', execution_version: 'e1', dataset_identity: 'd1', run_id: 'r',
      scope_status: 'MANIFEST', missing_target_evidence: 0, conflicting_target_evidence: 0,
      ticket_count: 5, target_ids: ['1'], start_date: '2007-01-01', end_date: '2026-01-01',
      successes: 345, evaluated: 2092, missing: 0, unknown: 0, failed_count: 0, not_eligible_count: 0,
      rate, baseline, delta: rate - baseline, exact_expectation: exact,
      structural_gain: exact - baseline, predictive_gain: rate - exact, unknown_reason: null, rank: 1,
    }] }),
  } as Response)))
  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()
  const headers = wrapper.findAll('thead th').map(cell => cell.text())
  expect(headers.slice(16, 20)).toEqual(['精確期望', '改用最佳排法', '結構增益', '預測增益'])
  const layoutCells = rankingRows(wrapper)[0]!.findAll('td')
  expect(layoutCells[16]?.text()).toBe('15.30%')
  expect(layoutCells[17]?.text()).toContain('無法比較')
  expect(layoutCells[18]?.text()).toBe('0.75 pp')
  expect(layoutCells[19]?.text()).toBe('1.19 pp')
  expect(wrapper.find('[data-testid="gain-fallback"]').exists()).toBe(false)
})

it('shows read-only reliability columns without changing the server rank order', async () => {
  const base = {
    strategy_name: 's', registered: true, strategy_version: 'v1', execution_version: 'exec-v1',
    dataset_identity: 'dataset-v1', run_id: 'run', scope_status: 'MANIFEST',
    missing_target_evidence: 0, conflicting_target_evidence: 0, ticket_count: 1, target_ids: ['1'],
    start_date: '2026-01-01', end_date: '2026-01-01', evaluated: 100, missing: 0, unknown: 0,
    failed_count: 0, not_eligible_count: 0, baseline: 0.03, exact_expectation: 0.03,
    structural_gain: 0, unknown_reason: null,
  }
  const items = [
    { ...base, strategy_id: 'first', successes: 6, rate: 0.06, delta: 0.03, predictive_gain: 0.03, rank: 1,
      predictive_gain_ci_low: -0.0077, predictive_gain_ci_high: 0.096, predictive_gain_p_value: 0.08,
      predictive_gain_p_holm: 0.08, comparison_p_holm: 0.16, predictive_gain_shrunk: 0,
      minimum_detectable_gain: 0.0425, comparison_group_id: 'g', comparison_group_size: 2, comparison_rank: 1 },
    { ...base, strategy_id: 'second', successes: 3, rate: 0.03, delta: 0, predictive_gain: 0, rank: 2,
      predictive_gain_ci_low: null, predictive_gain_ci_high: null, predictive_gain_p_value: null,
      predictive_gain_p_holm: null, predictive_gain_shrunk: null, minimum_detectable_gain: null,
      comparison_group_id: 'g', comparison_group_size: 2, comparison_rank: 2 },
  ]
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => ({ items }) } as Response)))

  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()

  expect(wrapper.get('thead').text()).toContain('預測增益 95% 區間')
  expect(wrapper.get('thead').text()).toContain('p 值 / 組內 Holm 校正')
  expect(wrapper.get('thead').text()).toContain('收縮後預測增益')
  const rows = rankingRows(wrapper)
  expect(rows.map(row => row.get('[data-testid="comparison-rank"]').text()))
    .toEqual(['第 1 名／共 2 個', '第 2 名／共 2 個'])
  expect(rows[0]?.findAll('td').slice(20, 23).map(cell => cell.text())).toEqual(['-0.77 pp ~ 9.60 pp', '0.0800 / 0.1600', '0.00 pp'])
  expect(rows[1]?.findAll('td').slice(20, 23).map(cell => cell.text())).toEqual(['UNKNOWN', 'UNKNOWN / UNKNOWN', 'UNKNOWN'])
  expect(wrapper.get('thead').text()).toContain('最小可偵測增益')
  expect(rows.map(row => row.findAll('td')[23]?.text())).toEqual(['4.25 pp', 'UNKNOWN'])
})

it('marks zero-gain strategies and merged aliases', async () => {
  const base = {
    strategy_name: 's', registered: true, strategy_version: 'v1', execution_version: 'exec-v1',
    dataset_identity: 'dataset-v1', run_id: 'run', scope_status: 'MANIFEST',
    missing_target_evidence: 0, conflicting_target_evidence: 0, ticket_count: 1, target_ids: ['1'],
    start_date: '2026-01-01', end_date: '2026-01-01', evaluated: 100, missing: 0, unknown: 0,
    failed_count: 0, not_eligible_count: 0, baseline: 0.03, exact_expectation: 0.03,
    structural_gain: 0, successes: 3, rate: 0.03, delta: 0, predictive_gain: 0,
    predictive_gain_ci_low: null, predictive_gain_ci_high: null, predictive_gain_p_value: null,
    predictive_gain_p_holm: null,
  }
  const items = [
    { ...base, strategy_id: 'kept', rank: 1, predictive_gain_shrunk: 0, zero_predictive_gain: true,
      merged_into: null, unknown_reason: null },
    { ...base, strategy_id: 'alias', rank: null, predictive_gain_shrunk: null, zero_predictive_gain: false,
      merged_into: 'kept', unknown_reason: '重複別名, 已合併到 kept, 不另排名' },
  ]
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => ({ items }) } as Response)))

  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()

  const rows = rankingRows(wrapper)
  expect(rows[0]?.find('[data-testid="zero-gain"]').text()).toBe('零增益')
  expect(rows[0]?.find('[data-testid="merged-alias"]').exists()).toBe(false)
  expect(rows[1]?.find('[data-testid="merged-alias"]').text()).toBe('別名，已合併到 kept')
  expect(rows[1]?.find('[data-testid="zero-gain"]').exists()).toBe(false)
})

it('shows the family verdict line above the table', async () => {
  const item = { strategy_id: 's', strategy_name: 's', registered: true, strategy_version: 'v', execution_version: 'e', dataset_identity: 'd', run_id: 'r', ticket_count: 5, target_ids: ['1'], start_date: '2026-01-01', end_date: '2026-01-01', successes: 1, evaluated: 1, missing: 0, unknown: 0, rate: 1, baseline: .1, delta: .9, rank: 1, unknown_reason: null }
  const family_verdict = {
    verdict: 'LAYOUT_ONLY', alpha: 0.05, ranked: 12, layout_above_random: 3, tested: 10,
    holm_significant: 0, bh_significant: 1,
    best: { strategy_id: 'x', strategy_name: '結構版五注', ticket_count: 5, predictive_gain: 0.01, p_value: 0.03, p_holm: 0.3 },
  }
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => ({ items: [item], family_verdict }) } as Response)))
  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()
  const line = wrapper.get('[data-testid="family-verdict"]').text()
  expect(line).toContain('全頁排名 12 列；可檢定 10 組。')
  expect(line).toContain('結構期望：3 列的精確期望高於隨機選票基準。')
  expect(line).toContain('Holm 範圍：全頁排名中的 10 組可檢定票組')
  expect(line).toContain('0/10 組通過')
  expect(line).toContain('未顯著不證明效果為零。')
  expect(line).toContain('本頁原始 p 值最低的策略：結構版五注（5 注）')
  expect(line).toContain('不是全頁排名第一或效果最佳的結論。')
  expect(line).toContain('較寬鬆的 BH 校正顯著 1 組')
})

it('mounts all six pinned seed verdicts without recalculating page statistics', async () => {
  let payload: Record<string, unknown> = {}
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => payload } as Response)))

  for (const seed of verdictSeedCases) {
    payload = {
      items: seed.rows.map(row => verdictSeedRow(seed, row)),
      family_verdict: seed.actual,
    }
    const wrapper = mount(OfficialRankingPanel)
    await flushPromises()
    const line = wrapper.get('[data-testid="family-verdict"]').text()

    expect(line).toContain(`全頁排名 ${seed.actual.ranked} 列；可檢定 ${seed.actual.tested} 組。`)
    expect(line).toContain(`結構期望：${seed.actual.layout_above_random} 列`)
    if (seed.actual.best === null) {
      expect(line).not.toContain('本頁原始 p 值最低的策略')
    } else {
      expect(line).toContain(`本頁原始 p 值最低的策略：${seed.actual.best.strategy_name}`)
    }

    if (seed.id === 'layout-expectation-but-lower-observed-rate') {
      expect(line).toContain('未顯著不證明效果為零。')
      const cells = rankingRows(wrapper)[0]!.findAll('td')
      expect([13, 14, 15, 16, 18, 19].map(index => cells[index]?.text())).toEqual([
        '1.00%', '2.00%', '-1.00 pp', '3.00%', '1.00 pp', '-2.00 pp',
      ])
    } else if (seed.id === 'positive-observed-difference-not-holm-significant') {
      expect(line).toContain('沒有預測增益通過全頁 Holm')
    } else if (seed.id === 'no-testable-rows-with-layout-advantage') {
      expect(line).toContain('無 Holm 檢定分母')
      expect(line).toContain('沒有可檢定票組，不能評估預測增益。')
    } else if (seed.id === 'all-identities-or-values-missing') {
      expect(line).toContain('全頁排名 0 列；可檢定 0 組。')
      expect(line).toContain('可用資料不足，不能判定預測效果。')
    } else if (seed.id === 'significant-residual-but-random-baseline-higher') {
      expect(line).toContain('觀測成功率高於各自的精確結構期望')
      expect(line).toContain('不代表觀測成功率高於隨機選票基準')
      const cells = rankingRows(wrapper)[0]!.findAll('td')
      expect([13, 14, 15, 16, 18, 19].map(index => cells[index]?.text())).toEqual([
        '14.00%', '20.00%', '-6.00 pp', '10.00%', '-10.00 pp', '4.00 pp',
      ])
    } else if (seed.id === 'partial-testability-whole-page-holm') {
      expect(line).toContain('全頁排名 5 列；可檢定 4 組。')
      expect(line).toContain('0/4 組通過')
      expect(line).toContain('較寬鬆的 BH 校正顯著 4 組')
      expect(line).toContain('不是全頁排名第一或效果最佳的結論。')
    }

    wrapper.unmount()
  }
})

it('keeps the family verdict denominator at whole-page scope after ticket filtering', async () => {
  const seed = verdictSeedCases.find(item => item.id === 'partial-testability-whole-page-holm')
  expect(seed).toBeDefined()
  let payload: Record<string, unknown> = {
    items: seed!.rows.map((row, index) => verdictSeedRow(seed!, row, index < 2 ? 5 : 3)),
    family_verdict: seed!.actual,
  }
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => payload } as Response)))

  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()
  const line = wrapper.get('[data-testid="family-verdict"]').text()
  const ticketFilter = wrapper.get('select:not([data-testid])')
  expect(rankingRows(wrapper)).toHaveLength(5)
  expect(line).toContain('全頁排名 5 列；可檢定 4 組。')

  await ticketFilter.setValue('3')
  expect(rankingRows(wrapper)).toHaveLength(3)
  expect(wrapper.get('[data-testid="family-verdict"]').text()).toBe(line)
  await ticketFilter.setValue('5')
  expect(rankingRows(wrapper)).toHaveLength(2)
  expect(wrapper.get('[data-testid="family-verdict"]').text()).toBe(line)
})

it('does not describe the minimum-p strategy as the highest-rate or top-ranked strategy', async () => {
  const base = {
    registered: true, strategy_version: 'v1', execution_version: 'exec-v1', dataset_identity: 'seed',
    run_id: 'min-p-vs-rate', scope_status: 'MANIFEST', missing_target_evidence: 0,
    conflicting_target_evidence: 0, ticket_count: 5, target_ids: ['seed'],
    start_date: '2026-01-01', end_date: '2026-01-01', evaluated: 100, missing: 0, unknown: 0,
    failed_count: 0, not_eligible_count: 0, baseline: 0.02, exact_expectation: 0.02,
    structural_gain: 0, delta: null, predictive_gain_ci_low: null, predictive_gain_ci_high: null,
    predictive_gain_shrunk: null, minimum_detectable_gain: null, unknown_reason: null,
  }
  const items = [
    {
      ...base, strategy_id: 'highest-rate', strategy_name: '高成功率策略', rank: 1,
      successes: 90, rate: 0.9, predictive_gain: 0.88,
      predictive_gain_p_value: 0.4, predictive_gain_p_holm: 0.8,
    },
    {
      ...base, strategy_id: 'minimum-p', strategy_name: '低 p 策略', rank: 2,
      successes: 10, rate: 0.1, predictive_gain: 0.08,
      predictive_gain_p_value: 0.01, predictive_gain_p_holm: 0.02,
    },
  ]
  const family_verdict = {
    verdict: 'NO_EDGE', alpha: 0.05, ranked: 2, tested: 2, layout_above_random: 0,
    holm_significant: 0, bh_significant: 1,
    best: {
      strategy_id: 'minimum-p', strategy_name: '低 p 策略', ticket_count: 5,
      predictive_gain: 0.08, p_value: 0.01, p_holm: 0.02,
    },
  }
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => ({ items, family_verdict }) } as Response)))

  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()
  const line = wrapper.get('[data-testid="family-verdict"]').text()
  const rows = rankingRows(wrapper)

  expect(rows[0]?.findAll('td')[1]?.text()).toContain('高成功率策略')
  expect(rows[0]?.findAll('td')[13]?.text()).toBe('90.00%')
  expect(rows[1]?.findAll('td')[1]?.text()).toContain('低 p 策略')
  expect(rows[1]?.findAll('td')[13]?.text()).toBe('10.00%')
  expect(line).toContain('本頁原始 p 值最低的策略：低 p 策略')
  expect(line).toContain('不是全頁排名第一或效果最佳的結論。')
})

it('clears a prior family verdict when a new window fails to load', async () => {
  const oldVerdict = {
    verdict: 'PREDICTION_SIGNIFICANT', alpha: 0.05, ranked: 1, tested: 1,
    layout_above_random: 0, holm_significant: 1, bh_significant: 1,
    best: {
      strategy_id: 'stale', strategy_name: '舊資料策略', ticket_count: 5,
      predictive_gain: 0.1, p_value: 0.001, p_holm: 0.001,
    },
  }
  let rejectPending: ((reason: Error) => void) | undefined
  const fetchMock = vi.fn((url: string) => {
    if (url.includes('/official-ranking/previous?')) {
      return Promise.resolve({ ok: true, json: async () => ({ available: false }) } as Response)
    }
    if (url.includes('window=RECENT_300')) {
      return Promise.resolve({
        ok: true,
        json: async () => ({ items: [], family_verdict: oldVerdict }),
      } as Response)
    }
    return new Promise<Response>((_resolve, reject) => { rejectPending = reject })
  })
  vi.stubGlobal('fetch', fetchMock)

  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()
  expect(wrapper.get('[data-testid="family-verdict"]').text()).toContain('舊資料策略')

  await wrapper.get('[data-testid="official-window"]').setValue('FULL')
  await flushPromises()
  expect(wrapper.find('[data-testid="family-verdict"]').text()).toContain('舊資料策略')

  expect(rejectPending).toBeTypeOf('function')
  rejectPending!(new Error('transport failed'))
  await flushPromises()
  expect(wrapper.get('[role="alert"]').text()).toContain('transport failed')
  expect(wrapper.find('[data-testid="family-verdict"]').exists()).toBe(false)
  expect(wrapper.text()).not.toContain('舊資料策略')
})

it('omits the family verdict when the server sends null', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => ({ items: [], family_verdict: null }) } as Response)))
  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()
  expect(wrapper.find('[data-testid="family-verdict"]').exists()).toBe(false)
})

it('shows structural versions and originals by default with an optional filter', async () => {
  const base = { registered: true, strategy_version: 'v', execution_version: 'e', dataset_identity: 'd', run_id: 'r', scope_status: 'MANIFEST', missing_target_evidence: 0, conflicting_target_evidence: 0, ticket_count: 3, target_ids: ['1'], start_date: '2026-01-01', end_date: '2026-01-01', successes: 1, evaluated: 2, missing: 0, unknown: 0, baseline: .1, delta: .4, unknown_reason: null }
  const items = [
    { ...base, strategy_id: 'p_layout', strategy_name: 'P 結構版', rate: .5, rank: 1,
      structural_parent_id: 'p', structural_variant_id: null, original_rate: .25, original_evaluated: 2 },
    { ...base, strategy_id: 'p', strategy_name: 'P', rate: .25, rank: 2,
      structural_parent_id: null, structural_variant_id: 'p_layout', original_rate: null, original_evaluated: null },
    { ...base, strategy_id: 'q', strategy_name: 'Q', rate: .2, rank: 3 },
  ]
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => ({ items }) } as Response)))
  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()

  let rows = rankingRows(wrapper)
  expect(rows.map(row => row.find('td:nth-child(2)').text().split(' ')[0])).toEqual(['P', 'P', 'Q'])
  expect(rows[0]?.get('[data-testid="structural-original"]').text()).toBe('結構版；原版 p 同窗口成功率 25.00%（2 期）')
  expect(rows[1]?.get('[data-testid="has-structural"]').text()).toBe('原版；結構版為 p_layout')
  const toggle = wrapper.get('[data-testid="show-replaced-originals"]')
  expect(toggle.element.parentElement?.textContent).toContain('也顯示有結構版的原版（1 列）')

  await toggle.setValue(false)
  rows = rankingRows(wrapper)
  expect(rows).toHaveLength(2)
})

it('hides the original toggle when no row has a structural version', async () => {
  const item = { strategy_id: 's', strategy_name: 's', registered: true, strategy_version: 'v', execution_version: 'e', dataset_identity: 'd', run_id: 'r', ticket_count: 5, target_ids: ['1'], start_date: '2026-01-01', end_date: '2026-01-01', successes: 1, evaluated: 1, missing: 0, unknown: 0, rate: 1, baseline: .1, delta: .9, rank: 1, unknown_reason: null }
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => ({ items: [item] }) } as Response)))
  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()
  expect(wrapper.find('[data-testid="show-replaced-originals"]').exists()).toBe(false)
  expect(rankingRows(wrapper)).toHaveLength(1)
})

function comparisonRow(strategy_id: string, overrides: Record<string, unknown> = {}) {
  return {
    strategy_id, strategy_name: strategy_id, registered: true, strategy_version: 'v1',
    execution_version: 'exec-v1', dataset_identity: `dataset-${strategy_id}`, run_id: `run-${strategy_id}`,
    scope_status: 'MANIFEST', missing_target_evidence: 0, conflicting_target_evidence: 0, ticket_count: 5,
    target_ids: ['1'], start_date: '2026-01-01', end_date: '2026-01-01', successes: 10, evaluated: 100,
    missing: 0, unknown: 0, failed_count: 0, not_eligible_count: 0, rate: 0.1, baseline: 0.08,
    delta: 0.02, exact_expectation: 0.09, structural_gain: 0.01, predictive_gain: 0.01,
    predictive_gain_p_value: 0.04, predictive_gain_p_holm: 0.04, unknown_reason: null, rank: 1,
    comparison_rank: null, comparison_group_id: null, comparison_group_size: null,
    comparison_p_holm: null, comparison_note: null, ...overrides,
  }
}

async function mountRows(items: unknown[], extra: Record<string, unknown> = {}) {
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => ({ items, ...extra }) } as Response)))
  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()
  return wrapper
}

function layoutTable(lottery: LayoutLottery, bestByTicket: Record<number, number>): LayoutDecisionTableResponse {
  return {
    lottery,
    win_definition: 'ANY_PRIZE',
    rows: Array.from({ length: 20 }, (_, index) => ({
      ticket_count: index + 1,
      best_known_value: bestByTicket[index + 1] ?? 0.5,
    })),
  } as unknown as LayoutDecisionTableResponse
}

it('marks only histories below ninety percent and reports all versus filtered counts', async () => {
  window.history.replaceState(null, '', '/ranking?lottery=BIG_LOTTO&window=FULL&tickets=ALL')
  const wrapper = await mountRows([
    comparisonRow('long-history', { evaluated: 1000, successes: 100 }),
    comparisonRow('at-threshold', { evaluated: 900, successes: 90 }),
    comparisonRow('short-history', { evaluated: 899, successes: 89 }),
  ])
  expect(wrapper.get('[data-testid="short-history-summary"]').text()).toContain('全部 1 列；目前顯示 1 列')
  expect(wrapper.findAll('[data-testid="short-history-mark"]')).toHaveLength(1)
  expect(wrapper.get('[data-testid="short-history-mark"]').text()).toContain('899／1000 期')
  await wrapper.get('[data-testid="ranking-search"]').setValue('long-history')
  expect(wrapper.get('[data-testid="short-history-summary"]').text()).toContain('全部 1 列；目前顯示 0 列')
  expect(wrapper.findAll('[data-testid="short-history-mark"]')).toHaveLength(0)
})

const rankingRows = (wrapper: ReturnType<typeof mount>) =>
  wrapper.findAll('tbody tr').filter(row => row.find('[data-testid="ranking-cell"]').exists())

const rankTexts = (wrapper: ReturnType<typeof mount>) =>
  wrapper.findAll('[data-testid="comparison-rank"]').map(cell => cell.text())

const visibleStrategyIds = (wrapper: ReturnType<typeof mount>) =>
  rankingRows(wrapper).map(row => row.get('a').text().match(/\(([^)]+)\)$/)?.[1])

it('sorts exact expectation within ticket-count groups, puts missing values last, and restores default order', async () => {
  const wrapper = await mountRows([
    comparisonRow('z-missing', { comparison_group_id: 'group-a', comparison_group_size: 4, comparison_rank: 1, exact_expectation: null }),
    comparisonRow('a-high', { comparison_group_id: 'group-z', comparison_group_size: 2, comparison_rank: 1, exact_expectation: 0.95 }),
    comparisonRow('z-low', { comparison_group_id: 'group-a', comparison_group_size: 4, comparison_rank: 3, exact_expectation: 0.1 }),
    comparisonRow('m-first-ticket', { ticket_count: 3, comparison_group_id: 'group-c', comparison_group_size: 2, comparison_rank: 1, exact_expectation: 0.5 }),
    comparisonRow('a-low', { comparison_group_id: 'group-z', comparison_group_size: 2, comparison_rank: 2, exact_expectation: 0.8 }),
    comparisonRow('z-high', { comparison_group_id: 'group-a', comparison_group_size: 4, comparison_rank: 2, exact_expectation: 0.2 }),
    comparisonRow('z-tied', { comparison_group_id: 'group-a', comparison_group_size: 4, comparison_rank: 4, exact_expectation: 0.1 }),
  ])
  const originalOrder = visibleStrategyIds(wrapper)

  await wrapper.get('[data-testid="ranking-sort"]').setValue('exact_expectation')
  expect(visibleStrategyIds(wrapper)).toEqual([
    'm-first-ticket', 'z-high', 'z-low', 'z-tied', 'z-missing', 'a-high', 'a-low',
  ])
  expect(wrapper.get('thead').text()).toContain('精確期望')

  await wrapper.get('[data-testid="ranking-sort"]').setValue('default')
  expect(visibleStrategyIds(wrapper)).toEqual(originalOrder)
})

it('matches the standalone K1 first choices for every comparison group in the fixed snapshot', () => {
  const fixture = snapshotSortFixture as unknown as {
    results: Array<{
      lottery: string
      groups: Array<{
        ticket_count: number | null
        comparison_group_id: string | null
        expected_order: string[]
        rows: Array<{
          strategy_id: string
          ticket_count: number | null
          comparison_group_id: string | null
          comparison_group_size: number | null
          comparison_rank: number | null
          rank: number | null
          exact_expectation: number | null
        }>
      }>
    }>
  }
  expect(fixture.results.map(result => result.groups.length)).toEqual([9, 10, 6])
  for (const result of fixture.results) {
    const allRows = result.groups.flatMap(group => group.rows)
    const sorted = sortByExactExpectation(allRows)
    for (const group of result.groups) {
      const actualOrder = sorted
        .filter(row => row.ticket_count === group.ticket_count && row.comparison_group_id === group.comparison_group_id)
        .map(row => row.strategy_id)
      expect(actualOrder).toEqual(group.expected_order)
      expect(actualOrder[0]).toBe(group.expected_order[0])
    }
    const groupKeys = sorted.map(row => `${row.ticket_count}/${row.comparison_group_id}`)
    expect(new Set(groupKeys).size).toBe(result.groups.length)
    expect(groupKeys.filter((key, index) => index === 0 || key !== groupKeys[index - 1])).toHaveLength(result.groups.length)
  }
})

it('calculates the predictive-gain reminder from each visible comparison group', async () => {
  const first = await mountRows([
    comparisonRow('predictive-leader', { comparison_group_id: 'g', comparison_group_size: 2, comparison_rank: 1,
      predictive_gain: 0.2, predictive_gain_p_holm: null, exact_expectation: 0.15 }),
    comparisonRow('higher-expectation', { comparison_group_id: 'g', comparison_group_size: 2, comparison_rank: 2,
      predictive_gain: 0.1, predictive_gain_p_holm: null, exact_expectation: 0.3 }),
  ])
  await first.get('[data-testid="ranking-sort"]').setValue('predictive_gain')
  expect(first.get('[data-testid="predictive-gain-warning"]').text())
    .toContain('目前沒有策略通過預測力檢定')
  expect(first.get('[data-testid="predictive-gain-warning"]').text()).toContain('最多少 15.00 個百分點')
  first.unmount()

  const second = await mountRows([
    comparisonRow('predictive-leader', { comparison_group_id: 'g', comparison_group_size: 2, comparison_rank: 1,
      predictive_gain: 0.2, predictive_gain_p_holm: null, exact_expectation: 0.275 }),
    comparisonRow('higher-expectation', { comparison_group_id: 'g', comparison_group_size: 2, comparison_rank: 2,
      predictive_gain: 0.1, predictive_gain_p_holm: null, exact_expectation: 0.3 }),
  ])
  await second.get('[data-testid="ranking-sort"]').setValue('predictive_gain')
  expect(second.get('[data-testid="predictive-gain-warning"]').text()).toContain('最多少 2.50 個百分點')
})

it('changes the predictive-gain reminder when a strategy passes the full-page test', async () => {
  const wrapper = await mountRows([
    comparisonRow('passed', { comparison_group_id: 'g', comparison_group_size: 1, comparison_rank: 1,
      predictive_gain: 0.2, exact_expectation: 0.15 }),
  ], {
    family_verdict: {
      verdict: 'PREDICTION_SIGNIFICANT', alpha: 0.05, ranked: 1, layout_above_random: 1,
      tested: 1, holm_significant: 1, bh_significant: 1,
      best: { strategy_id: 'passed', strategy_name: 'passed', ticket_count: 5,
        predictive_gain: 0.2, p_value: 0.01, p_holm: 0.01 },
    },
  })
  await wrapper.get('[data-testid="ranking-sort"]').setValue('predictive_gain')
  expect(wrapper.get('[data-testid="predictive-gain-warning"]').text()).toContain('有策略通過檢定')
  expect(wrapper.get('[data-testid="predictive-gain-warning"]').text()).not.toContain('目前沒有策略通過預測力檢定')
})

it('does not treat a within-group Holm result as a full-page pass', async () => {
  const wrapper = await mountRows([
    comparisonRow('within-group-pass', { comparison_group_id: 'g', comparison_group_size: 1, comparison_rank: 1,
      predictive_gain_p_holm: 0.01 }),
  ])
  await wrapper.get('[data-testid="ranking-sort"]').setValue('predictive_gain')
  expect(wrapper.get('[data-testid="predictive-gain-warning"]').text())
    .toContain('目前沒有策略通過預測力檢定')
  expect(wrapper.get('[data-testid="predictive-gain-warning"]').text()).not.toContain('有策略通過檢定')
})

it('shows the short-window reminder only when rate sorting uses fewer than 300 periods', async () => {
  const wrapper = await mountRows([comparisonRow('window-row')])
  await wrapper.get('[data-testid="ranking-sort"]').setValue('rate')
  expect(wrapper.find('[data-testid="short-rate-warning"]').exists()).toBe(false)

  await wrapper.get('[data-testid="official-window"]').setValue('RECENT_50')
  await flushPromises()
  expect(wrapper.get('[data-testid="short-rate-warning"]').text()).toBe('期數少，成功率受運氣影響大。')

  await wrapper.get('[data-testid="official-window"]').setValue('RECENT_300')
  await flushPromises()
  expect(wrapper.find('[data-testid="short-rate-warning"]').exists()).toBe(false)
})

it('shows the best-layout gain and labels a row that is already at that probability', async () => {
  vi.mocked(queryLayoutDecisionTable).mockImplementation(async (lottery) => layoutTable(lottery, { 5: 0.516 }))
  const items = [
    comparisonRow('layout-gain', {
      ticket_count: 5, exact_expectation: 0.4539, evaluated: 100,
      target_ids: ['114000081'],
    }),
    comparisonRow('already-optimal', {
      ticket_count: 5, exact_expectation: 0.516, evaluated: 100,
      target_ids: ['114000081'],
    }),
  ]
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => ({ items }) } as Response)))
  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()
  await wrapper.get('[data-testid="official-lottery"]').setValue('DAILY_539')
  await flushPromises()

  expect(rankingRows(wrapper).map(row => row.get('[data-testid="layout-upgrade"]').text()))
    .toContain('+6.21 個百分點')
  expect(rankingRows(wrapper).map(row => row.get('[data-testid="layout-upgrade"]').text()))
    .toContain('已是最佳排法')
  wrapper.unmount()
})

it('shows the group luck line and the group-only correction note without changing p cells', async () => {
  vi.mocked(queryLayoutDecisionTable).mockImplementation(async (lottery) => layoutTable(lottery, { 5: 0.2 }))
  const group = { comparison_group_id: 'real-group', comparison_group_size: 2 }
  const wrapper = await mountRows([
    comparisonRow('first', {
      ...group, comparison_rank: 1, comparison_p_holm: 0.04,
      predictive_gain_p_value: 0.04, target_ids: ['114000081'],
    }),
    comparisonRow('second', {
      ...group, comparison_rank: 2, comparison_p_holm: 0.04,
      predictive_gain_p_value: 0.04, target_ids: ['114000081'], successes: 8,
    }),
  ])

  expect(wrapper.findAll('[data-testid="within-group-only-warning"]').map(cell => cell.text()))
    .toEqual(['只通過組內校正，全彩種未通過', '只通過組內校正，全彩種未通過'])
  const luckLine = wrapper.get('[data-testid="luck-line"]').text()
  expect(luckLine).toContain('最高成功率期望')
  expect(luckLine).toContain('第一名實際 10.00%')
  expect(luckLine).toContain('組內策略相似時運氣線會偏高')
  expect(rankingRows(wrapper).map(row => row.findAll('td')[21]?.text()))
    .toEqual(['0.0400 / 0.0400', '0.0400 / 0.0400'])
  await wrapper.get('[data-testid="ranking-sort"]').setValue('rate')
  expect(wrapper.findAll('[data-testid="luck-line-row"]')).toHaveLength(0)
})

it('shows a multi-row group in comparison order with both gains and the group Holm value', async () => {
  const group = { comparison_group_id: 'g', comparison_group_size: 3 }
  const wrapper = await mountRows([
    comparisonRow('third', { ...group, comparison_rank: 3, comparison_p_holm: 0.3 }),
    comparisonRow('first', { ...group, comparison_rank: 1, comparison_p_holm: 0.12,
      structural_gain: 0.02, predictive_gain: -0.005 }),
    comparisonRow('second', { ...group, comparison_rank: 2, comparison_p_holm: 0.2 }),
  ])

  expect(wrapper.get('thead th').text()).toBe('同組排名')
  expect(rankTexts(wrapper)).toEqual(['第 1 名／共 3 個', '第 2 名／共 3 個', '第 3 名／共 3 個'])
  const first = rankingRows(wrapper)[0]
  expect(first.findAll('td')[1].text()).toContain('(first)')
  expect(first.get('[data-testid="comparison-gains"]').text()).toBe('結構 2.00 pp／預測 -0.50 pp')
  expect(first.findAll('td')[21].text()).toBe('0.0400 / 0.1200')
  const note = wrapper.get('[data-testid="ranking-rank-scope-note"]').text()
  expect(note).toContain('不分 Run')
  expect(note).toContain('不代表策略有效')
})

it('never shows rank one for single-row groups, even for 275 of them', async () => {
  const items = Array.from({ length: 275 }, (_, index) => comparisonRow(`strategy-${index}`, {
    comparison_group_size: 1, comparison_note: 'SINGLE_ROW_GROUP',
  }))
  const wrapper = await mountRows(items)

  expect(rankingRows(wrapper)).toHaveLength(275)
  expect(rankTexts(wrapper).every(text => text === '無法比較')).toBe(true)
  expect(wrapper.get('tbody').text()).not.toContain('第 1 名')
  expect(wrapper.get('[data-testid="comparison-note"]').text()).toBe('組內只有一列')
  const rankingCellStyle = (wrapper.get('[data-testid="ranking-cell"]').element as HTMLElement).style
  expect(rankingCellStyle.whiteSpace).toBe('nowrap')
  expect(rankingCellStyle.overflowWrap).toBe('normal')
})

it('leaves an excluded row unranked after the compared rows and explains a draw mismatch', async () => {
  const wrapper = await mountRows([
    comparisonRow('excluded', { rank: null, rate: null, comparison_note: 'NOT_RANKED',
      unknown_reason: '期別來源 UNKNOWN' }),
    comparisonRow('apart', { comparison_group_size: 1, comparison_note: 'DRAW_EVIDENCE_MISMATCH' }),
    comparisonRow('b', { comparison_group_id: 'g', comparison_group_size: 2, comparison_rank: 2 }),
    comparisonRow('a', { comparison_group_id: 'g', comparison_group_size: 2, comparison_rank: 1 }),
  ])

  expect(rankTexts(wrapper)).toEqual(['第 1 名／共 2 個', '第 2 名／共 2 個', '無法比較', '未排名'])
  expect(wrapper.findAll('[data-testid="comparison-note"]').map(cell => cell.text()))
    .toEqual(['同注數同期別另有開獎依據不同的列，未併組'])
  expect(rankingRows(wrapper)[3].text()).toContain('期別來源 UNKNOWN')
})

it('keeps the server tie-break order for equal rates and structural gains', async () => {
  const group = { comparison_group_id: 'g', comparison_group_size: 2 }
  const wrapper = await mountRows([
    comparisonRow('z-tied', { ...group, comparison_rank: 2 }),
    comparisonRow('a-tied', { ...group, comparison_rank: 1 }),
  ])

  expect(rankTexts(wrapper)).toEqual(['第 1 名／共 2 個', '第 2 名／共 2 個'])
  expect(rankingRows(wrapper).map(row => row.findAll('td')[1].text().split(' ')[0]))
    .toEqual(['a-tied', 'z-tied'])
})

it('ranks a row without a p-value and shows its corrected value as UNKNOWN', async () => {
  const group = { comparison_group_id: 'g', comparison_group_size: 2 }
  const wrapper = await mountRows([
    comparisonRow('no-p', { ...group, comparison_rank: 1, predictive_gain_p_value: null,
      predictive_gain_p_holm: null }),
    comparisonRow('with-p', { ...group, comparison_rank: 2, comparison_p_holm: 0.04 }),
  ])

  expect(rankTexts(wrapper)).toEqual(['第 1 名／共 2 個', '第 2 名／共 2 個'])
  expect(rankingRows(wrapper).map(row => row.findAll('td')[21].text()))
    .toEqual(['UNKNOWN / UNKNOWN', '0.0400 / 0.0400'])
})

it('shows duplicate strategy rows as incomparable and outside the Holm group', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => ({ items: [
      comparisonRow('same-strategy', { comparison_group_id: null, comparison_rank: null,
        comparison_group_size: 1, comparison_note: 'DUPLICATE_STRATEGY', run_id: 'duplicate-a' }),
      comparisonRow('same-strategy', { comparison_group_id: null, comparison_rank: null,
        comparison_group_size: 1, comparison_note: 'DUPLICATE_STRATEGY', run_id: 'duplicate-b' }),
    ] }) } as Response)))

  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()
  expect(rankTexts(wrapper)).toEqual(['無法比較', '無法比較'])
  expect(wrapper.findAll('[data-testid="comparison-note"]').map(cell => cell.text()))
    .toEqual([
      '同策略有多列，為避免重複計算未比較',
      '同策略有多列，為避免重複計算未比較',
    ])
  expect(rankingRows(wrapper).map(row => row.findAll('td')[21]?.text()))
    .toEqual(['0.0400 / UNKNOWN', '0.0400 / UNKNOWN'])
})

it('keeps the same strategy in FULL and RECENT_750 in separate single-row results', async () => {
  const fetchMock = vi.fn(async (url: string) => {
    const selectedWindow = url.includes('window=RECENT_750') ? 'RECENT_750' : 'FULL'
    return { ok: true, json: async () => ({ items: [comparisonRow('same-strategy', {
      run_id: `run-${selectedWindow}`, comparison_group_id: null, comparison_rank: null,
      comparison_group_size: 1, comparison_note: 'SINGLE_ROW_GROUP',
    })] }) } as Response
  })
  vi.stubGlobal('fetch', fetchMock)

  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()
  const window = wrapper.get('[data-testid="official-window"]')
  await window.setValue('FULL')
  await flushPromises()
  expect(fetchMock.mock.calls.at(-1)?.[0]).toContain('window=FULL')
  expect(rankingRows(wrapper)).toHaveLength(1)
  expect(rankTexts(wrapper)).toEqual(['無法比較'])

  await window.setValue('RECENT_750')
  await flushPromises()
  expect(fetchMock.mock.calls.at(-1)?.[0]).toContain('window=RECENT_750')
  expect(rankingRows(wrapper)).toHaveLength(1)
  expect(rankTexts(wrapper)).toEqual(['無法比較'])
  expect(wrapper.get('tbody').text()).not.toContain('第 1 名')
})

it('keeps a significant full-family verdict distinct from a single-row group', async () => {
  const family_verdict = {
    verdict: 'PREDICTION_SIGNIFICANT', alpha: .05, ranked: 20, layout_above_random: 3,
    tested: 18, holm_significant: 1, bh_significant: 2,
    best: { strategy_id: 's', strategy_name: 'Strategy', ticket_count: 5, predictive_gain: .2, p_value: .001, p_holm: .02 },
  }
  const wrapper = await mountRows(
    [comparisonRow('s', { comparison_group_size: 1, comparison_note: 'SINGLE_ROW_GROUP' })],
    { family_verdict },
  )

  expect(rankTexts(wrapper)).toEqual(['無法比較'])
  expect(wrapper.get('[data-testid="family-verdict"]').text()).toContain('全頁排名 20 列；可檢定 18 組')
  expect(wrapper.get('[data-testid="family-verdict"]').text()).toContain('1 組觀測成功率高於各自的精確結構期望，並通過全頁 Holm')
})

it('omits the family verdict when an older server sends none', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => ({ items: [] }) } as Response)))
  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()
  expect(wrapper.find('[data-testid="family-verdict"]').exists()).toBe(false)
})

it('keeps identical ticket rows visible and labels the representative', async () => {
  const group = { comparison_group_id: 'g', comparison_group_size: 2, target_ids: ['114000081'] }
  const wrapper = await mountRows([
    comparisonRow('original', { ...group, comparison_rank: 1, comparison_p_holm: 0.2, ticket_sequence_fingerprint: 'same', same_tickets_as: 'layout' }),
    comparisonRow('layout', { ...group, comparison_rank: 1, comparison_p_holm: 0.21, ticket_sequence_fingerprint: 'same', same_tickets_as: 'original' }),
    comparisonRow('other', { ...group, comparison_rank: 2, comparison_p_holm: 0.4, ticket_sequence_fingerprint: 'other' }),
  ])
  expect(rankingRows(wrapper)).toHaveLength(3)
  expect(wrapper.findAll('[data-testid="same-tickets"]').map(node => node.text()))
    .toEqual(['與 original (original) 同票', '與 layout (layout) 同票'])
  expect(rankTexts(wrapper)).toEqual(['第 1 名／共 2 個', '第 1 名／共 2 個', '第 2 名／共 2 個'])
  expect(wrapper.get('[data-testid="luck-line"]').text()).toContain('（2 個獨立')
  const numericCells = rankingRows(wrapper).map(row => {
    const cells = row.findAll('td')
    return [cells[7].text(), cells[13].text(), cells[21].text()]
  })
  expect(numericCells).toEqual([
    ['10', '10.00%', '0.0400 / 0.2100'],
    ['10', '10.00%', '0.0400 / 0.2000'],
    ['10', '10.00%', '0.0400 / 0.4000'],
  ])
})

it('expands a full three-row same-ticket group and separates another replay from another strategy', async () => {
  const group = { comparison_group_id: 'three-member-group', comparison_group_size: 2, ticket_sequence_fingerprint: 'full-response-same-ticket' }
  const wrapper = await mountRows([
    comparisonRow('strategy-a', { ...group, strategy_name: 'Shared Name', strategy_version: 'v1', run_id: 'run-a1' }),
    comparisonRow('strategy-a', { ...group, strategy_name: 'Shared Name', strategy_version: 'v2', execution_version: 'exec-2', dataset_identity: 'dataset-a2', run_id: 'run-a2' }),
    comparisonRow('strategy-b', { ...group, strategy_name: 'Strategy B', run_id: 'run-b1' }),
    comparisonRow('strategy-c', { ...group, strategy_name: 'Shared Name', ticket_sequence_fingerprint: 'different-tickets', run_id: 'run-c1' }),
    comparisonRow('strategy-d', { ...group, strategy_name: 'Strategy D', comparison_group_id: 'other-group', run_id: 'run-d1' }),
  ])

  expect(rankingRows(wrapper)).toHaveLength(5)
  expect(wrapper.findAll('[data-testid="same-ticket-group-toggle"]')).toHaveLength(1)
  expect(wrapper.findAll('[data-testid="same-tickets"]')).toHaveLength(0)
  expect(wrapper.findAll('[data-testid="same-ticket-unverified"]')).toHaveLength(0)

  const toggle = wrapper.find('[data-testid="same-ticket-group-toggle"]')
  expect(toggle.attributes('aria-expanded')).toBe('false')
  await toggle.trigger('click')
  expect(toggle.attributes('aria-expanded')).toBe('true')
  const members = wrapper.findAll('[data-testid="same-ticket-group-member"]')
  expect(members).toHaveLength(3)
  expect(members.map(member => member.text()).join(' ')).toContain('strategy-a')
  expect(members.map(member => member.text()).join(' ')).toContain('strategy-b')
  expect(wrapper.findAll('[data-testid="same-ticket-replay"]')).toHaveLength(1)

  await wrapper.get('[data-testid="ranking-search"]').setValue('strategy-a')
  expect(rankingRows(wrapper)).toHaveLength(2)
  expect(wrapper.findAll('[data-testid="same-ticket-group-member"]')).toHaveLength(2)
  expect(wrapper.findAll('[data-testid="same-ticket-hidden-count"]')).toHaveLength(1)
  expect(wrapper.findAll('[data-testid="same-ticket-group-member"]').map(member => member.text()).join(' '))
    .not.toContain('strategy-b')
  await wrapper.get('[data-testid="ranking-sort"]').setValue('rate')
  expect(rankingRows(wrapper)).toHaveLength(2)
})

it('identifies a hidden represented replay without changing the represented-run filter', async () => {
  const wrapper = await mountRows([
    comparisonRow('same-strategy', {
      comparison_group_id: 'replay-group',
      comparison_group_size: 1,
      ticket_sequence_fingerprint: 'replay-tickets',
      run_id: 'long-run',
      strategy_version: 'v1',
      same_tickets_as: null,
    }),
    comparisonRow('same-strategy', {
      comparison_group_id: 'replay-group',
      comparison_group_size: 1,
      ticket_sequence_fingerprint: 'replay-tickets',
      run_id: 'short-run',
      strategy_version: 'v2',
      represented_by_run_id: 'long-run',
      same_tickets_as: 'same-strategy',
    }),
  ])

  expect(rankingRows(wrapper)).toHaveLength(1)
  expect(wrapper.get('[data-testid="same-ticket-hidden-count"]').text()).toContain('1 列同票同伴被目前篩選隱藏')
  await wrapper.get('[data-testid="show-represented-runs"]').setValue(true)
  expect(rankingRows(wrapper)).toHaveLength(2)
  expect(wrapper.findAll('[data-testid="same-tickets"]').map(node => node.text()).join(' '))
    .toContain('Run short-run')
  expect(wrapper.findAll('[data-testid="represented-by-run"]')).toHaveLength(1)
})

it('marks a provided same-ticket alias unverified when the complete response lacks its peer', async () => {
  const wrapper = await mountRows([
    comparisonRow('orphan', {
      comparison_group_id: null,
      ticket_sequence_fingerprint: null,
      same_tickets_as: 'missing-peer',
    }),
  ])

  expect(rankingRows(wrapper)).toHaveLength(1)
  expect(wrapper.get('[data-testid="same-ticket-unverified"]').text()).toContain('同票資料無法核對')
  expect(wrapper.find('[data-testid="same-tickets"]').exists()).toBe(false)
})

it('clears expanded members and old ticket evidence when the selected window changes', async () => {
  window.history.replaceState(null, '', '/ranking?lottery=BIG_LOTTO&window=FULL')
  const fullGroup = { comparison_group_id: 'full-group', comparison_group_size: 2, ticket_sequence_fingerprint: 'full-ticket-set' }
  const recentGroup = { comparison_group_id: 'recent-group', comparison_group_size: 2, ticket_sequence_fingerprint: 'recent-ticket-set' }
  const fullItems = [
    comparisonRow('full-a', { ...fullGroup, run_id: 'full-a1' }),
    comparisonRow('full-a', { ...fullGroup, run_id: 'full-a2', strategy_version: 'v2' }),
    comparisonRow('full-b', { ...fullGroup, run_id: 'full-b1' }),
  ]
  const recentItems = [
    comparisonRow('recent-a', { ...recentGroup, run_id: 'recent-a1' }),
    comparisonRow('recent-b', { ...recentGroup, run_id: 'recent-b1' }),
  ]
  const fetchMock = vi.fn(async (url: string) => ({
    ok: true,
    json: async () => ({ items: url.includes('window=FULL') ? fullItems : recentItems }),
  } as Response))
  vi.stubGlobal('fetch', fetchMock)
  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()

  const toggle = wrapper.get('[data-testid="same-ticket-group-toggle"]')
  await toggle.trigger('click')
  expect(wrapper.findAll('[data-testid="same-ticket-group-member"]')).toHaveLength(3)

  await wrapper.get('[data-testid="official-window"]').setValue('RECENT_50')
  await flushPromises()
  expect(rankingRows(wrapper)).toHaveLength(2)
  expect(visibleStrategyIds(wrapper)).toEqual(['recent-a', 'recent-b'])
  expect(wrapper.findAll('[data-testid="same-ticket-group-member"]')).toHaveLength(0)
  expect(wrapper.findAll('[data-testid="same-tickets"]')).toHaveLength(2)
})

it('shows all five parameter-source labels and filters to confirmed no-future rows', async () => {
  const cases = [
    ['rules', 'RULES_OR_MATH', 'CONFIRMED_NO_FUTURE', '參數：依遊戲規則或精確數學搜尋決定'],
    ['backtest', 'BACKTEST_SELECTED', 'CONFIRMED_FUTURE', '參數：按回測勝率挑選；確認用到未來資料，期別未記錄'],
    ['dynamic-window', 'BACKTEST_SELECTED', 'UNDETERMINED', '參數：用近 50 期命中挑視窗，成績偏樂觀'],
    ['ported', 'PORTED_ONLY', 'UNDETERMINED', '參數：只找到照原程式移植的說明'],
    ['unknown', 'SOURCE_UNKNOWN', 'UNDETERMINED', '參數：來源不明'],
    ['pending', 'PENDING_AUDIT', 'NOT_AUDITED', '參數：尚未稽核'],
  ] as const
  const items = cases.map(([strategy_id, category, lookahead, text]) => comparisonRow(strategy_id, {
    parameter_source_category: category,
    parameter_lookahead_status: lookahead,
    parameter_source_text: text,
    parameter_source_reason: null,
    parameter_source_group_id: null,
  }))
  const countsByCategory = {
    RULES_OR_MATH: 1, BACKTEST_SELECTED: 2, PORTED_ONLY: 1, SOURCE_UNKNOWN: 1, PENDING_AUDIT: 1,
  }
  const countsByLookahead = {
    CONFIRMED_NO_FUTURE: 1, CONFIRMED_FUTURE: 1, UNDETERMINED: 3, NOT_AUDITED: 1,
  }
  const wrapper = await mountRows(items, {
    parameter_source_summary: {
      items_total: items.length,
      counts_by_category: countsByCategory,
      counts_by_lookahead_status: countsByLookahead,
      registry_status: 'READY',
      failure_reason: null,
    },
  })

  const labels = wrapper.findAll('[data-testid="parameter-source-text"]').map(node => node.text())
  expect(labels).toHaveLength(cases.length)
  expect(labels).toEqual(expect.arrayContaining(cases.map(([, , , text]) => text)))
  expect(wrapper.get('[data-testid="parameter-source-summary"]').text()).toContain('回測挑選 2')
  expect(rankingRows(wrapper)).toHaveLength(6)

  await wrapper.get('[data-testid="parameter-source-filter"]').setValue('CONFIRMED_NO_FUTURE')
  expect(rankingRows(wrapper)).toHaveLength(1)
  expect(rankingRows(wrapper)[0]?.text()).toContain('rules')
})

it('shows CONFIRMED_FUTURE_PARAMETERS rows unranked while keeping metrics, filters, and sort working', async () => {
  const rankedRow = comparisonRow('power_biglotto_high_prize_trend_7bet_layout', {
    strategy_name: 'High Prize Trend 7bet Layout',
    strategy_version: 'v0.1-p638-wave4+layout_v1',
    ticket_count: 7,
    rank: 1,
    comparison_rank: 1,
    comparison_group_id: 'grp-7',
    comparison_group_size: 2,
    successes: 120,
    evaluated: 500,
    rate: 0.24,
    baseline: 0.20,
    delta: 0.04,
    exact_expectation: 0.21,
    structural_gain: 0.01,
    predictive_gain: 0.03,
    predictive_gain_p_value: 0.0079,
    comparison_p_holm: 0.0157,
    parameter_source_category: 'RULES_OR_MATH',
    parameter_lookahead_status: 'CONFIRMED_NO_FUTURE',
    parameter_source_text: '參數：由遊戲規則或數學決定',
    ranking_exclusion_reason: null,
  })
  const peerRow = comparisonRow('power_peer_7bet', {
    strategy_name: 'Power Peer 7bet',
    ticket_count: 7,
    rank: 2,
    comparison_rank: 2,
    comparison_group_id: 'grp-7',
    comparison_group_size: 2,
    successes: 110,
    evaluated: 500,
    rate: 0.22,
    baseline: 0.20,
    delta: 0.02,
    exact_expectation: 0.21,
    structural_gain: 0.01,
    predictive_gain: 0.01,
    parameter_source_category: 'RULES_OR_MATH',
    parameter_lookahead_status: 'CONFIRMED_NO_FUTURE',
    parameter_source_text: '參數：由遊戲規則或數學決定',
    ranking_exclusion_reason: null,
  })
  const futureRow = comparisonRow('power_biglotto_elite_7bet_layout', {
    strategy_name: 'Elite 7bet Layout',
    strategy_version: 'v0.1-p638-wave4+layout_v1',
    ticket_count: 7,
    rank: null,
    comparison_rank: null,
    comparison_group_id: null,
    comparison_group_size: null,
    comparison_note: 'NOT_RANKED',
    successes: 130,
    evaluated: 500,
    rate: 0.26,
    baseline: 0.20,
    delta: 0.06,
    exact_expectation: 0.21,
    structural_gain: 0.01,
    predictive_gain: 0.05,
    predictive_gain_p_value: 0.3047,
    comparison_p_holm: 0.3047,
    parameter_source_category: 'BACKTEST_SELECTED',
    parameter_lookahead_status: 'CONFIRMED_FUTURE',
    parameter_source_text: '參數：按回測勝率挑選；確認用到未來資料，期別未記錄（沿用大樂透原策略）',
    ranking_exclusion_reason: 'CONFIRMED_FUTURE_PARAMETERS',
  })
  const wrapper = await mountRows([rankedRow, peerRow], {
    excluded_items: [futureRow],
    eligibility_summary: {
      strategy_versions: 3,
      included: 2,
      excluded: 1,
      excluded_by_reason: {
        NO_MANIFEST: 0,
        CUTOFF_UNKNOWN: 0,
        SOURCE_UNKNOWN: 0,
        CONFIRMED_FUTURE_PARAMETERS: 1,
      },
    },
  })

  expect(rankingRows(wrapper)).toHaveLength(3)
  expect(wrapper.get('[data-testid="ranking-eligibility-summary"]').text()).toContain('參數確認用到未來資料 1')
  const futureTr = wrapper.get('[data-strategy-id="power_biglotto_elite_7bet_layout"]')
  expect(futureTr.get('[data-testid="comparison-rank"]').text()).toBe('不列名次：參數確認用到未來資料')
  expect(futureTr.text()).toContain('26.00%')
  expect(futureTr.text()).toContain('500')

  const leaderTr = wrapper.get('[data-strategy-id="power_biglotto_high_prize_trend_7bet_layout"]')
  expect(leaderTr.get('[data-testid="comparison-rank"]').text()).toBe('第 1 名／共 2 個')
  expect(wrapper.findAll('[data-testid="luck-line-row"]')).toHaveLength(1)

  await wrapper.get('[data-testid="ranking-sort"]').setValue('rate')
  expect(visibleStrategyIds(wrapper)).toEqual([
    'power_biglotto_elite_7bet_layout',
    'power_biglotto_high_prize_trend_7bet_layout',
    'power_peer_7bet',
  ])

  await wrapper.get('[data-testid="parameter-source-filter"]').setValue('CONFIRMED_NO_FUTURE')
  expect(rankingRows(wrapper)).toHaveLength(2)
  expect(visibleStrategyIds(wrapper)).not.toContain('power_biglotto_elite_7bet_layout')
})

it('hides represented runs by default and reveals their representative', async () => {
  const items = [
    comparisonRow('same', { run_id: 'long' }),
    comparisonRow('same', { run_id: 'short', represented_by_run_id: 'long' }),
    comparisonRow('conflict', { run_outcome_conflict: true }),
  ]
  const wrapper = await mountRows(items)
  expect(rankingRows(wrapper)).toHaveLength(2)
  const toggle = wrapper.get('[data-testid="show-represented-runs"]')
  expect(toggle.element.parentElement?.textContent).toContain('1 列')
  expect(wrapper.get('[data-testid="run-outcome-conflict"]').text()).toContain('不一致')
  await toggle.setValue(true)
  expect(rankingRows(wrapper)).toHaveLength(3)
  expect(wrapper.get('[data-testid="represented-by-run"]').text()).toContain('Run long')
})
