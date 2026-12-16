// @vitest-environment jsdom
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, expect, it, vi } from 'vitest'
import OfficialRankingPanel from '../OfficialRankingPanel.vue'

afterEach(() => vi.unstubAllGlobals())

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
  expect(wrapper.findAll('tbody tr')).toHaveLength(1)
  await lottery.setValue('POWER_LOTTO')
  await flushPromises()
  expect((ticket.element as HTMLSelectElement).value).toBe('ALL')
  expect(wrapper.findAll('tbody tr')).toHaveLength(2)
  expect(wrapper.get('tbody').text()).toContain('power-2')
  expect(wrapper.get('tbody').text()).toContain('power-5')

  await ticket.setValue('2')
  expect(wrapper.findAll('tbody tr')).toHaveLength(1)
  await window.setValue('FULL')
  await flushPromises()
  expect((ticket.element as HTMLSelectElement).value).toBe('ALL')
  expect(wrapper.findAll('tbody tr')).toHaveLength(2)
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
  const rows = wrapper.findAll('tbody tr')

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
  expect(wrapper.get('tbody tr').text()).toContain('100.00%')
  expect(wrapper.get('tbody tr').text()).toContain('11.78%')
  expect(wrapper.get('tbody tr').findAll('td').slice(16, 19).map(cell => cell.text())).toEqual([
    'UNKNOWN',
    'UNKNOWN',
    'UNKNOWN',
  ])
  expect(wrapper.get('[data-testid="gain-fallback"]').text()).toContain('照舊看「成功率 vs 基準」')
})

it('does not display zero successes when a cohort has no evaluated periods', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => ({
    ok: true,
    json: async () => ({ items: [{ strategy_id: 's', strategy_name: 's', registered: false, strategy_version: 'v', execution_version: 'e', dataset_identity: 'd', run_id: 'r', ticket_count: 2, target_ids: ['1'], start_date: '2026-01-01', end_date: '2026-01-01', successes: 0, evaluated: 0, missing: 1, unknown: 0, rate: null, baseline: null, delta: null, rank: null, unknown_reason: null }] }),
  })))
  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()
  expect(wrapper.get('tbody tr').text()).toContain('UNKNOWN')
  expect(wrapper.get('tbody tr').text()).not.toMatch(/\s0\s/)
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
  const row = wrapper.get('tbody tr').text()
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
  const rows = wrapper.findAll('tbody tr')
  expect(rows[0]?.findAll('td').slice(16, 19).map(cell => cell.text())).toEqual(['42.00%', '7.00 pp', '13.00 pp'])
  expect(rows[1]?.findAll('td').slice(16, 19).map(cell => cell.text())).toEqual(['UNKNOWN', 'UNKNOWN', 'UNKNOWN'])
  expect(rows[1]?.findAll('td').slice(13, 16).map(cell => cell.text())).toEqual(['55.00%', '35.00%', '20.00 pp'])
  expect(wrapper.get('[data-testid="gain-fallback"]').text()).toBe('1 列沒有精確期望，結構增益與預測增益顯示 UNKNOWN；這些列照舊看「成功率 vs 基準」（差值欄）。')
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
  expect(headers.slice(16, 19)).toEqual(['精確期望', '結構增益', '預測增益'])
  expect(wrapper.get('tbody tr').findAll('td').slice(16, 19).map(cell => cell.text())).toEqual(['15.30%', '0.75 pp', '1.19 pp'])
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
      predictive_gain_p_holm: 0.16, predictive_gain_shrunk: 0, minimum_detectable_gain: 0.0425 },
    { ...base, strategy_id: 'second', successes: 3, rate: 0.03, delta: 0, predictive_gain: 0, rank: 2,
      predictive_gain_ci_low: null, predictive_gain_ci_high: null, predictive_gain_p_value: null,
      predictive_gain_p_holm: null, predictive_gain_shrunk: null, minimum_detectable_gain: null },
  ]
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => ({ items }) } as Response)))

  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()

  expect(wrapper.get('thead').text()).toContain('預測增益 95% 區間')
  expect(wrapper.get('thead').text()).toContain('p 值 / Holm 校正')
  expect(wrapper.get('thead').text()).toContain('收縮後預測增益')
  const rows = wrapper.findAll('tbody tr')
  expect(rows.map(row => row.findAll('td')[0]?.text())).toEqual(['1', '2'])
  expect(rows[0]?.findAll('td').slice(19, 22).map(cell => cell.text())).toEqual(['-0.77 pp ~ 9.60 pp', '0.0800 / 0.1600', '0.00 pp'])
  expect(rows[1]?.findAll('td').slice(19, 22).map(cell => cell.text())).toEqual(['UNKNOWN', 'UNKNOWN / UNKNOWN', 'UNKNOWN'])
  expect(wrapper.get('thead').text()).toContain('最小可偵測增益')
  expect(rows.map(row => row.findAll('td')[22]?.text())).toEqual(['4.25 pp', 'UNKNOWN'])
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

  const rows = wrapper.findAll('tbody tr')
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
  expect(line).toContain('全頁 12 組已排名，10 組可檢定')
  expect(line).toContain('勝過隨機票的 3 組全部來自票組排法')
  expect(line).toContain('結構版五注（5 注）：p 值 0.0300，Holm 校正後 0.3000')
  expect(line).toContain('BH 校正有 1 組')
})

it('omits the family verdict when an older server sends none', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => ({ items: [] }) } as Response)))
  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()
  expect(wrapper.find('[data-testid="family-verdict"]').exists()).toBe(false)
})

it('shows structural versions by default and the replaced originals on request', async () => {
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

  let rows = wrapper.findAll('tbody tr')
  expect(rows.map(row => row.find('td:nth-child(2)').text().split(' ')[0])).toEqual(['P', 'Q'])
  expect(rows[0]?.get('[data-testid="structural-original"]').text()).toBe('結構版；原版 p 同窗口成功率 25.00%（2 期）')
  const toggle = wrapper.get('[data-testid="show-replaced-originals"]')
  expect(toggle.element.parentElement?.textContent).toContain('也顯示有結構版的原版（1 列）')

  await toggle.setValue(true)
  rows = wrapper.findAll('tbody tr')
  expect(rows).toHaveLength(3)
  expect(rows[1]?.get('[data-testid="has-structural"]').text()).toBe('原版；結構版為 p_layout')
})

it('hides the original toggle when no row has a structural version', async () => {
  const item = { strategy_id: 's', strategy_name: 's', registered: true, strategy_version: 'v', execution_version: 'e', dataset_identity: 'd', run_id: 'r', ticket_count: 5, target_ids: ['1'], start_date: '2026-01-01', end_date: '2026-01-01', successes: 1, evaluated: 1, missing: 0, unknown: 0, rate: 1, baseline: .1, delta: .9, rank: 1, unknown_reason: null }
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => ({ items: [item] }) } as Response)))
  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()
  expect(wrapper.find('[data-testid="show-replaced-originals"]').exists()).toBe(false)
  expect(wrapper.findAll('tbody tr')).toHaveLength(1)
})
