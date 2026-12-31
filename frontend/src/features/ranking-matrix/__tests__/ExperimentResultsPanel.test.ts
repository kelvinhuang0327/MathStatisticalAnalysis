// @vitest-environment jsdom
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, expect, it, vi } from 'vitest'
import ExperimentResultsPanel from '../ExperimentResultsPanel.vue'

afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs() })
it('shows experimental results and the comparison metrics in a separate panel', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => ({ items: [{
    strategy_id: 'sample', strategy_version: 'v1', lottery_type: 'BIG_LOTTO', evaluation_window: '50',
    ticket_count: 5, success_definition: 'any prize', success_periods: 10, evaluated_periods: 50,
    missing_periods: 2, baseline_rate: 0.1, success_rate: 0.2, delta: 0.1,
    exact_expectation: 0.12, structural_gain: 0.02, predictive_gain: 0.08,
  }] }) })))
  const wrapper = mount(ExperimentResultsPanel)
  await flushPromises()
  expect(wrapper.text()).toContain('實驗結果（未併入正式庫）')
  expect(wrapper.get('tbody tr').text()).toContain('sample / v1')
  expect(wrapper.get('tbody tr').text()).toContain('2.00%')
  expect(wrapper.get('tbody tr').text()).toContain('8.00%')
})

it('shows why an excluded strategy version is absent from the default ranking', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => ({ items: [{
    strategy_id: 'unknown-source', strategy_version: 'v0.5', lottery_type: 'BIG_LOTTO',
    evaluation_window: 'RECENT_300', run_id: 'replay-run', result_kind: 'RANKING_EXCLUDED',
    exclusion_reason: 'SOURCE_UNKNOWN',
    unknown_reason: 'RANK_QUALIFICATION_SOURCE_HISTORY_PROVENANCE_UNKNOWN',
    success_rate: null, delta: null, structural_gain: null, predictive_gain: null,
  }] }) })))
  const wrapper = mount(ExperimentResultsPanel)
  await flushPromises()
  const row = wrapper.get('tbody tr').text()
  expect(row).toContain('unknown-source / v0.5')
  expect(row).toContain('SOURCE_UNKNOWN')
  expect(row).toContain('RANK_QUALIFICATION_SOURCE_HISTORY_PROVENANCE_UNKNOWN')
})

it('shows legacy and independently identified v2 rows without collapsing them', async () => {
  const base = { strategy_id: 'same', strategy_version: 'v1', lottery_type: 'BIG_LOTTO',
    evaluation_window: 'RECENT_50', run_id: 'run-1', result_kind: 'RANKING_EXCLUDED',
    exclusion_reason: 'SOURCE_UNKNOWN', success_rate: null, delta: null,
    structural_gain: null, predictive_gain: null }
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => ({ items: [
    { ...base, archive_version: 1, archive_identity: null },
    { ...base, archive_version: 2, archive_identity: 'id-2', execution_version: 'exec', dataset_identity: 'data', scope_status: 'MANIFEST', ticket_count: 2 },
    { ...base, archive_version: 2, archive_identity: 'id-5', execution_version: 'exec', dataset_identity: 'data', scope_status: 'MANIFEST', ticket_count: 5 },
  ] }) })))
  const wrapper = mount(ExperimentResultsPanel)
  await flushPromises()
  const rows = wrapper.findAll('tbody tr')
  expect(rows).toHaveLength(3)
  expect(rows[0]!.text()).toContain('舊紀錄（識別未完整核對）')
  expect(rows[1]!.text()).toContain('完整識別紀錄')
  expect(rows[1]!.text()).toContain('執行版本 exec')
  expect(rows[2]!.text()).toContain('完整識別紀錄')
})

it('does not expose archive actions in read-only preview mode', async () => {
  vi.stubEnv('VITE_RANKING_READONLY_PREVIEW', 'true')
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => ({ items: [] }) })))
  const wrapper = mount(ExperimentResultsPanel)
  await flushPromises()
  expect(wrapper.find('[data-testid="exclusion-archive"]').exists()).toBe(false)
})

it('refreshes experimental results after an explicit successful archive', async () => {
  let reads = 0
  const methods: string[] = []
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    methods.push(init?.method ?? 'GET')
    if (url === '/api/experiment-results') {
      reads++
      const items = reads === 1 ? [] : [{ strategy_id: 's', strategy_version: 'v1', lottery_type: 'BIG_LOTTO',
        evaluation_window: 'RECENT_300', run_id: 'r', result_kind: 'RANKING_EXCLUDED',
        exclusion_reason: 'SOURCE_UNKNOWN', archive_version: 2, archive_identity: 'unique',
        success_rate: null, delta: null, structural_gain: null, predictive_gain: null }]
      return { ok: true, json: async () => ({ items }) } as Response
    }
    if (init?.method === 'POST') return { ok: true, json: async () => ({ written: 1 }) } as Response
    return { ok: true, json: async () => ({ lottery_type: 'BIG_LOTTO', window: 'RECENT_300', excluded_items: [{
      strategy_id: 's', strategy_version: 'v1', execution_version: 'e', dataset_identity: 'd',
      run_id: 'r', scope_status: 'MANIFEST', ticket_count: 2, target_ids: ['000000100'], ranking_exclusion_reason: 'SOURCE_UNKNOWN',
    }] }) } as Response
  }))
  const wrapper = mount(ExperimentResultsPanel)
  await flushPromises()
  expect(methods).toEqual(['GET'])
  await wrapper.get('[data-testid="inspect-exclusions"]').trigger('click')
  await flushPromises()
  await wrapper.get('[data-testid="save-exclusions"]').trigger('click')
  await flushPromises()
  expect(methods).toEqual(['GET', 'GET', 'POST', 'GET'])
  expect(wrapper.get('tbody tr').text()).toContain('完整識別紀錄')
})
