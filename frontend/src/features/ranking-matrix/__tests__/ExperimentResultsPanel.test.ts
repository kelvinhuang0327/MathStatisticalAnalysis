// @vitest-environment jsdom
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, expect, it, vi } from 'vitest'
import ExperimentResultsPanel from '../ExperimentResultsPanel.vue'

afterEach(() => vi.unstubAllGlobals())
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
