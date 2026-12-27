// @vitest-environment jsdom
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, expect, it, vi } from 'vitest'
import { isLayoutDecisionTableResponse, type LayoutLottery } from '../../../api/layoutWinProbability'
import realTables from '../../../api/__fixtures__/layout-decision-table-responses.json'
import LayoutDecisionTable from '../components/LayoutDecisionTable.vue'

afterEach(() => vi.unstubAllGlobals())

const SHAPES: Record<LayoutLottery, { size: number; special: number | null }> = {
  BIG_LOTTO: { size: 6, special: null },
  DAILY_539: { size: 5, special: null },
  POWER_LOTTO: { size: 6, special: 3 },
}

function row(lottery: LayoutLottery, count: number, overrides: Record<string, unknown> = {}): Record<string, unknown> {
  const { size, special } = SHAPES[lottery]
  const proven = count <= 10
  const bounded = count <= 15
  return {
    ticket_count: count,
    random_probability: `${count}/40`,
    random_value: count / 40,
    best_known_probability: `${count}/30`,
    best_known_value: count / 30,
    best_known_source: 'disjoint',
    structural_gain_value: count / 30 - count / 40,
    ceiling_probability: proven ? `${count}/30` : bounded ? `${count + 1}/30` : null,
    ceiling_value: proven ? count / 30 : bounded ? (count + 1) / 30 : null,
    ceiling_kind: proven ? 'PROVEN_OPTIMUM' : bounded ? 'UPPER_BOUND' : null,
    gap_value: proven ? 0 : bounded ? 1 / 30 : null,
    tickets: Array.from({ length: count }, () => ({
      main_numbers: Array.from({ length: size }, (_, index) => index + 1),
      special_number: special,
    })),
    ...overrides,
  }
}

function table(lottery: LayoutLottery, overrides: Record<number, Record<string, unknown>> = {}): Record<string, unknown> {
  return {
    lottery,
    win_definition: 'ANY_PRIZE',
    rows: Array.from({ length: 20 }, (_, index) => row(lottery, index + 1, overrides[index + 1])),
  }
}

function stubFetch(payload: (lottery: LayoutLottery) => unknown, ok = true) {
  const fetchMock = vi.fn(async (input: string) => {
    const lottery = new URL(input, 'http://localhost').searchParams.get('lottery') as LayoutLottery
    return { ok, status: ok ? 200 : 422, json: async () => payload(lottery) }
  })
  vi.stubGlobal('fetch', fetchMock)
  return fetchMock
}

it('loads the twenty rows on request and marks the selected ticket count', async () => {
  const fetchMock = stubFetch((lottery) => table(lottery))
  const wrapper = mount(LayoutDecisionTable, { props: { lottery: 'BIG_LOTTO', ticketCount: 5 } })
  await flushPromises()
  expect(fetchMock).not.toHaveBeenCalled()

  await wrapper.get('[data-testid="layout-table-load"]').trigger('click')
  await flushPromises()
  expect(String(fetchMock.mock.calls[0]?.[0])).toBe('/api/v1/layout-win-probability/table?lottery=BIG_LOTTO')
  expect(wrapper.findAll('[data-testid^="layout-table-row-"]')).toHaveLength(20)
  const five = wrapper.get('[data-testid="layout-table-row-5"]')
  expect(five.attributes('aria-current')).toBe('true')
  expect(five.text()).toContain('12.50%')
  expect(five.text()).toContain('16.67%')
  expect(five.text()).toContain('+4.17')
  expect(five.text()).toContain('已證明最佳')
  expect(wrapper.get('[data-testid="layout-table-row-12"]').text()).toContain('最多再加 3.33 個百分點')
  expect(wrapper.get('[data-testid="layout-table-row-20"]').text()).toContain('目前最佳（上限未知）')
  wrapper.unmount()
})

it('accepts real backend responses and renders every supported row', async () => {
  const payloads = realTables as Record<LayoutLottery, unknown>
  for (const lottery of ['BIG_LOTTO', 'DAILY_539', 'POWER_LOTTO'] as const) {
    expect(isLayoutDecisionTableResponse(payloads[lottery], lottery)).toBe(true)
    stubFetch(() => payloads[lottery])
    const wrapper = mount(LayoutDecisionTable, { props: { lottery, ticketCount: 1 } })
    await wrapper.get('[data-testid="layout-table-load"]').trigger('click')
    await flushPromises()
    const expectedRows = lottery === 'BIG_LOTTO' ? 54 : 25
    expect(wrapper.findAll('[data-testid^="layout-table-row-"]')).toHaveLength(expectedRows)
    expect(wrapper.get('#layout-table-heading').text()).toContain(`1–${expectedRows} 注`)
    wrapper.unmount()
  }
})

it('shows the tickets of one row, with the second zone for Power Lotto', async () => {
  stubFetch((lottery) => table(lottery))
  const wrapper = mount(LayoutDecisionTable, { props: { lottery: 'POWER_LOTTO', ticketCount: 2 } })
  await wrapper.get('[data-testid="layout-table-load"]').trigger('click')
  await flushPromises()
  await wrapper.get('[data-testid="layout-table-toggle-3"]').trigger('click')
  const tickets = wrapper.get('[data-testid="layout-table-tickets-3"]')
  expect(tickets.findAll('li')).toHaveLength(3)
  expect(tickets.text()).toContain('1、2、3、4、5、6')
  expect(tickets.text()).toContain('第二區 3')
  await wrapper.get('[data-testid="layout-table-toggle-3"]').trigger('click')
  expect(wrapper.find('[data-testid="layout-table-tickets-3"]').exists()).toBe(false)
  wrapper.unmount()
})

it('reloads for another lottery and reports a failed request with a retry', async () => {
  const fetchMock = stubFetch((lottery) => table(lottery))
  const wrapper = mount(LayoutDecisionTable, { props: { lottery: 'BIG_LOTTO', ticketCount: 5 } })
  await wrapper.get('[data-testid="layout-table-load"]').trigger('click')
  await flushPromises()
  await wrapper.setProps({ lottery: 'DAILY_539' })
  await flushPromises()
  expect(String(fetchMock.mock.calls[1]?.[0])).toBe('/api/v1/layout-win-probability/table?lottery=DAILY_539')
  expect(wrapper.text()).toContain('今彩 539排法定案表')

  stubFetch(() => ({ message: 'nope' }), false)
  await wrapper.setProps({ lottery: 'POWER_LOTTO' })
  await flushPromises()
  expect(wrapper.get('[data-testid="layout-table-error"]').text()).toContain('nope')
  wrapper.unmount()
})

it('rejects tables that are incomplete or inconsistent', () => {
  expect(isLayoutDecisionTableResponse(table('DAILY_539'), 'DAILY_539')).toBe(true)
  expect(isLayoutDecisionTableResponse(table('DAILY_539'), 'BIG_LOTTO')).toBe(false)
  const short = table('DAILY_539') as { rows: unknown[] }
  short.rows.splice(7, 1)
  expect(isLayoutDecisionTableResponse(short, 'DAILY_539')).toBe(false)
  const bad: Array<Record<string, unknown>> = [
    { structural_gain_value: 0.5 },
    { best_known_probability: '1/100', best_known_value: 0.01 },
    { tickets: [] },
    { tickets: Array.from({ length: 4 }, () => ({ main_numbers: [1, 2, 3, 4, 4], special_number: null })) },
    { tickets: Array.from({ length: 4 }, () => ({ main_numbers: [1, 2, 3, 4, 40], special_number: null })) },
    { tickets: Array.from({ length: 4 }, () => ({ main_numbers: [1, 2, 3, 4, 5], special_number: 1 })) },
    { tickets: Array.from({ length: 3 }, () => ({ main_numbers: [1, 2, 3, 4, 5], special_number: null })) },
    { random_probability: '1/5', random_value: 0.2 },
    { best_known_probability: '1/20', best_known_value: 0.06 },
  ]
  for (const overrides of bad) {
    expect(isLayoutDecisionTableResponse(table('DAILY_539', { 4: overrides }), 'DAILY_539')).toBe(false)
  }
  expect(isLayoutDecisionTableResponse({ lottery: 'DAILY_539', win_definition: 'ANY_PRIZE', rows: [] }, 'DAILY_539')).toBe(false)
})
