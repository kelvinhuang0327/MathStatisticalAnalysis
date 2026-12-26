// @vitest-environment jsdom
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, expect, it, vi } from 'vitest'

import type { ForwardResultsResponse } from '../../api/forwardResults'
import ForwardResultsPage from './ForwardResultsPage.vue'

const results: ForwardResultsResponse = {
  schema_version: 1,
  generated_at: '2026-12-26T10:00:00+08:00',
  run_mode: 'preview',
  disclaimer: '只供追蹤，不能據此宣稱策略有效',
  draw_through: {
    BIG_LOTTO: '115000010',
    DAILY_539: '115000100',
    POWER_LOTTO: '114000064',
  },
  sources: [
    {
      source_id: 'weekly_registration',
      title: '每週登記',
      columns: ['彩種', '成功期數', '評估期數'],
      rows: [['DAILY_539', '2', '5']],
      error: null,
      notes: [],
    },
    {
      source_id: 'immediate_schedule',
      title: '即時預測排程',
      columns: ['彩種', '成功期數', '評估期數'],
      rows: [],
      error: '即時匯出失敗；來源檔無法讀取。',
      notes: [],
    },
    {
      source_id: 'frozen_candidates',
      title: '7 個凍結候選',
      columns: ['彩種', '成功期數', '評估期數'],
      rows: [['POWER_LOTTO', '1', '3']],
      error: null,
      notes: [],
    },
  ],
}

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

it('shows three separate tables, draw cutoffs, mode, and a source-specific error', async () => {
  vi.stubGlobal(
    'fetch',
    vi.fn(async () => ({ ok: true, json: async () => results }) as Response),
  )
  const wrapper = mount(ForwardResultsPage)
  await flushPromises()

  expect(wrapper.findAll('table')).toHaveLength(2)
  expect(wrapper.text()).toContain('預覽')
  expect(wrapper.text()).toContain('大樂透算到')
  expect(wrapper.text()).toContain('115000010')
  expect(wrapper.text()).toContain('只供追蹤，不能據此宣稱策略有效')
  expect(wrapper.get('[role="alert"]').text()).toContain('即時匯出失敗')
})

it('shows the update command when there is no completed result', async () => {
  vi.stubGlobal(
    'fetch',
    vi.fn(async () => ({
      ok: false,
      status: 404,
      json: async () => ({
        error_code: 'FORWARD_RESULTS_NOT_FOUND',
        message: '目前沒有已完成的前瞻成績；請執行每週預覽更新。',
      }),
    }) as Response),
  )
  const wrapper = mount(ForwardResultsPage)
  await flushPromises()

  expect(wrapper.text()).toContain('目前沒有前瞻成績')
  expect(wrapper.text()).toContain('tools/msa_weekly_cycle.py')
  expect(wrapper.findAll('button')[1].text()).toBe('複製更新指令')
})

it('marks a result older than eight days and repeats the copyable command', async () => {
  vi.useFakeTimers()
  vi.setSystemTime(new Date('2026-12-26T10:00:00+08:00'))
  const staleResults: ForwardResultsResponse = {
    ...results,
    generated_at: '2026-12-17T09:00:00+08:00',
    sources: results.sources.map((source) => ({ ...source, error: null })),
  }
  vi.stubGlobal(
    'fetch',
    vi.fn(async () => ({ ok: true, json: async () => staleResults }) as Response),
  )
  const wrapper = mount(ForwardResultsPage)
  await flushPromises()

  expect(wrapper.get('[role="status"]').text()).toContain('資料已超過 8 天')
  expect(wrapper.text()).toContain('複製更新指令')
})
