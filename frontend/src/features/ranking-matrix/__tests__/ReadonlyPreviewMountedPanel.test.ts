// @vitest-environment jsdom
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, expect, it, vi } from 'vitest'
import OfficialRankingPanel from '../OfficialRankingPanel.vue'
import pydanticResponses from '../../../api/__fixtures__/official-ranking-pydantic-responses.json'

vi.mock('../../../api/layoutWinProbability', () => ({
  queryLayoutDecisionTable: vi.fn(async (lottery: string) => ({
    lottery,
    win_definition: 'ANY_PRIZE',
    rows: Array.from({ length: 20 }, (_, index) => ({ ticket_count: index + 1, best_known_value: 0.5 })),
  })),
}))

const responses = pydanticResponses as Record<string, unknown>
const response = (lottery: string, window: string) => {
  const fixture = responses[`${lottery}|${window}`]
  if (fixture === undefined) throw new Error(`No Pydantic fixture for ${lottery}|${window}`)
  return fixture
}
const flush = () => new Promise(resolve => setTimeout(resolve, 0))
afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs() })

it('mounted panel uses one GET per preview window and preserves excluded rows with zero POST', async () => {
  vi.stubEnv('VITE_RANKING_READONLY_PREVIEW', 'true')
  const calls: Array<{ url: string; method: string }> = []
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input); const method = init?.method ?? 'GET'; calls.push({ url, method })
    const params = new URL(url, 'http://localhost').searchParams
    return { ok: true, json: async () => response(params.get('lottery_type')!, params.get('window')!) } as Response
  }))
  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()
  expect(calls).toHaveLength(1)
  expect(calls[0].url).toContain('/official-ranking/readonly-preview?')
  expect(calls[0].url).toContain('include_excluded=true')
  expect(calls[0].method).toBe('GET')
  expect(calls[0].url).toContain('lottery_type=BIG_LOTTO')
  expect(calls[0].url).toContain('window=RECENT_300')
  expect(wrapper.get('[data-testid="ranking-eligibility-summary"]').text()).toContain('納入 1 個策略版本；排除 1 個')
  expect(wrapper.find('[data-testid="family-verdict"]').exists()).toBe(false)
  expect(wrapper.text()).toContain('排除 1 個')
  expect(wrapper.findAll('tbody tr')).toHaveLength(1)
  const initialCells = wrapper.findAll('tbody tr')[0].findAll('td')
  expect(initialCells[0].get('[data-testid="comparison-rank"]').text()).toBe('無法比較')
  expect(initialCells[1].text()).toContain('BIG_LOTTO|RECENT_300-included')
  expect(initialCells[6].text()).toContain('run-BIG_LOTTO|RECENT_300')
  expect(initialCells[6].text()).toContain('MANIFEST')
  expect(initialCells[7].text()).toBe('2')
  expect(initialCells[8].text()).toBe('4')
  expect(initialCells[13].text()).toBe('50.00%')
  const lotterySelect = wrapper.get('[data-testid="official-lottery"]')
  const windowSelect = wrapper.get('[data-testid="official-window"]')
  for (const lottery of ['BIG_LOTTO', 'DAILY_539', 'POWER_LOTTO']) {
    await lotterySelect.setValue(lottery); await flushPromises(); await flush()
    for (const window of ['FULL', 'RECENT_50']) {
      await windowSelect.setValue(window); await flushPromises(); await flush()
      const last = calls.at(-1)!
      expect(last.url).toContain(`lottery_type=${lottery}`)
      expect(last.url).toContain(`window=${window}`)
      expect(last.url).toContain('/readonly-preview?')
      expect(last.method).toBe('GET')
      expect(wrapper.findAll('tbody tr')[0].findAll('td')[0].get('[data-testid="comparison-rank"]').text()).toBe('無法比較')
      expect(wrapper.findAll('tbody tr')[0].findAll('td')[1].text()).toContain(`${lottery}|${window}-included`)
      expect(wrapper.findAll('tbody tr')[0].findAll('td')[7].text()).toBe('2')
      expect(wrapper.findAll('tbody tr')[0].findAll('td')[8].text()).toBe('4')
      expect(wrapper.findAll('tbody tr')[0].findAll('td')[13].text()).toBe('50.00%')
      expect(wrapper.findAll('tbody tr')).toHaveLength(1)
      expect(wrapper.text()).toContain('排除 1 個')
      expect(wrapper.find('[data-testid="ranking-eligibility-summary"]').text()).toContain('納入 1 個策略版本；排除 1 個')
      expect(wrapper.find('[data-testid="family-verdict"]').exists()).toBe(true)
    }
  }
  expect(calls.every(call => call.method === 'GET')).toBe(true)
  expect(calls.every(call => call.url.includes('/readonly-preview?'))).toBe(true)
  expect(calls).toHaveLength(9)
})

it('preview errors do not fall back to the ordinary or POST route', async () => {
  vi.stubEnv('VITE_RANKING_READONLY_PREVIEW', 'true')
  const calls: Array<{ url: string; method: string }> = []
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    calls.push({ url: String(input), method: init?.method ?? 'GET' })
    return { ok: false, status: 503, json: async () => ({ error_code: 'REPLAY_BACKFILL_PREVIEW_UNAVAILABLE' }) } as Response
  }))
  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()
  expect(wrapper.get('[role="alert"]').text()).toContain('503')
  expect(calls).toHaveLength(1)
  expect(calls[0].url).toContain('/readonly-preview?')
  expect(calls[0].method).toBe('GET')
})

it('ordinary default mode preserves the existing endpoint and POST behavior', async () => {
  vi.stubEnv('VITE_RANKING_READONLY_PREVIEW', '')
  const calls: Array<{ url: string; method: string }> = []
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input); const method = init?.method ?? 'GET'; calls.push({ url, method })
    return { ok: true, json: async () => response('BIG_LOTTO', 'RECENT_300') } as Response
  }))
  mount(OfficialRankingPanel)
  await flushPromises()
  expect(calls.map(call => call.method)).toEqual(['GET', 'POST'])
  expect(calls[0].url).toContain('/official-ranking?')
  expect(calls[1].url).toContain('/ranking-exclusions')
})

it('rejects mismatched or malformed preview data without fallback', async () => {
  vi.stubEnv('VITE_RANKING_READONLY_PREVIEW', 'true')
  const calls: Array<{ url: string; method: string }> = []
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    calls.push({ url: String(input), method: init?.method ?? 'GET' })
    return { ok: true, json: async () => ({ ...response('POWER_LOTTO', 'FULL'), items: [null] }) } as Response
  }))
  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()
  expect(wrapper.find('[role="alert"]').exists()).toBe(true)
  expect(calls).toHaveLength(1)
  expect(calls[0].url).toContain('/readonly-preview?')
  expect(calls[0].method).toBe('GET')
})

it('does not display an older preview response after the user changes windows', async () => {
  vi.stubEnv('VITE_RANKING_READONLY_PREVIEW', 'true')
  const pending: Array<(value: Response) => void> = []
  const calls: string[] = []
  vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
    calls.push(String(input))
    return new Promise<Response>(resolve => pending.push(resolve))
  }))
  const wrapper = mount(OfficialRankingPanel)
  await flushPromises()
  await wrapper.get('[data-testid="official-window"]').setValue('FULL')
  await flushPromises()
  expect(pending).toHaveLength(2)
  pending[1]({ ok: true, json: async () => response('BIG_LOTTO', 'FULL') } as Response)
  await flushPromises()
  pending[0]({ ok: true, json: async () => response('BIG_LOTTO', 'RECENT_300') } as Response)
  await flushPromises()
  expect(wrapper.text()).toContain('BIG_LOTTO|FULL-included')
  expect(wrapper.text()).not.toContain('BIG_LOTTO|RECENT_300-included')
  expect(calls).toHaveLength(2)
  expect(calls.every(url => url.includes('/readonly-preview?'))).toBe(true)
})
