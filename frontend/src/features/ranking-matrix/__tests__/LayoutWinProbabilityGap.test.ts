// @vitest-environment jsdom
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, expect, it, vi } from 'vitest'
import { isLayoutWinProbabilityResponse } from '../../../api/layoutWinProbability'
import LayoutWinProbabilityGap from '../components/LayoutWinProbabilityGap.vue'

afterEach(() => vi.unstubAllGlobals())

function body(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    lottery: 'BIG_LOTTO',
    ticket_count: 11,
    win_definition: 'ANY_PRIZE',
    best_known_probability: '1/4',
    best_known_value: 0.25,
    best_known_source: 'searched_any',
    ceiling_probability: '3/10',
    ceiling_value: 0.3,
    ceiling_kind: 'UPPER_BOUND',
    gap_value: 0.05,
    ...overrides,
  }
}

function stubFetch(payload: (url: URL) => Record<string, unknown>, ok = true) {
  const fetchMock = vi.fn(async (input: string) => {
    const url = new URL(input, 'http://localhost')
    return { ok, status: ok ? 200 : 422, json: async () => payload(url) }
  })
  vi.stubGlobal('fetch', fetchMock)
  return fetchMock
}

it('fetches nothing until asked, then shows best known, ceiling and gap', async () => {
  const fetchMock = stubFetch((url) =>
    body({ lottery: url.searchParams.get('lottery'), ticket_count: Number(url.searchParams.get('ticket_count')) }),
  )
  const wrapper = mount(LayoutWinProbabilityGap, { props: { lottery: 'BIG_LOTTO', ticketCount: 11 } })
  await flushPromises()
  expect(fetchMock).not.toHaveBeenCalled()

  await wrapper.get('[data-testid="layout-gap-load"]').trigger('click')
  await flushPromises()
  expect(String(fetchMock.mock.calls[0]?.[0])).toBe('/api/v1/layout-win-probability?lottery=BIG_LOTTO&ticket_count=11')
  expect(wrapper.get('[data-testid="layout-gap-best"]').text()).toBe('25.000%')
  expect(wrapper.get('[data-testid="layout-gap-ceiling"]').text()).toBe('30.000%')
  expect(wrapper.get('[data-testid="layout-gap-facts"]').text()).toContain('已證明的上限')
  expect(wrapper.get('[data-testid="layout-gap-value"]').text()).toBe('最多還能提高 5.000 個百分點')

  await wrapper.setProps({ lottery: 'DAILY_539', ticketCount: 5 })
  await flushPromises()
  expect(String(fetchMock.mock.calls[1]?.[0])).toBe('/api/v1/layout-win-probability?lottery=DAILY_539&ticket_count=5')
  wrapper.unmount()
})

it('marks a proven optimum and a missing bound in plain words', async () => {
  stubFetch(() =>
    body({
      ticket_count: 5,
      ceiling_probability: '1/4',
      ceiling_value: 0.25,
      ceiling_kind: 'PROVEN_OPTIMUM',
      gap_value: 0,
    }),
  )
  const proven = mount(LayoutWinProbabilityGap, { props: { lottery: 'BIG_LOTTO', ticketCount: 5 } })
  await proven.get('[data-testid="layout-gap-load"]').trigger('click')
  await flushPromises()
  expect(proven.get('[data-testid="layout-gap-facts"]').text()).toContain('已證明的最佳值')
  expect(proven.get('[data-testid="layout-gap-value"]').text()).toBe('0，已是最佳版面')
  proven.unmount()

  stubFetch(() =>
    body({
      ticket_count: 40,
      ceiling_probability: null,
      ceiling_value: null,
      ceiling_kind: null,
      gap_value: null,
    }),
  )
  const open = mount(LayoutWinProbabilityGap, { props: { lottery: 'BIG_LOTTO', ticketCount: 40 } })
  await open.get('[data-testid="layout-gap-load"]').trigger('click')
  await flushPromises()
  expect(open.get('[data-testid="layout-gap-ceiling"]').text()).toBe('尚未證明上限')
  expect(open.get('[data-testid="layout-gap-value"]').text()).toBe('無法比較')
  open.unmount()
})

it('shows the server message on error and retries', async () => {
  stubFetch(() => ({ error_code: 'REQUEST_VALIDATION_FAILED', message: 'Request validation failed.' }), false)
  const wrapper = mount(LayoutWinProbabilityGap, { props: { lottery: 'POWER_LOTTO', ticketCount: 3 } })
  await wrapper.get('[data-testid="layout-gap-load"]').trigger('click')
  await flushPromises()
  expect(wrapper.get('[data-testid="layout-gap-error"]').text()).toContain('Request validation failed.')

  stubFetch(() => body({ lottery: 'POWER_LOTTO', ticket_count: 3 }))
  await wrapper.get('[data-testid="layout-gap-error"] button').trigger('click')
  await flushPromises()
  expect(wrapper.find('[data-testid="layout-gap-facts"]').exists()).toBe(true)
  wrapper.unmount()
})

it('rejects responses that do not match the query or the contract', () => {
  expect(isLayoutWinProbabilityResponse(body(), 'BIG_LOTTO', 11)).toBe(true)
  expect(isLayoutWinProbabilityResponse(body(), 'DAILY_539', 11)).toBe(false)
  expect(isLayoutWinProbabilityResponse(body(), 'BIG_LOTTO', 12)).toBe(false)
  expect(isLayoutWinProbabilityResponse(body({ best_known_value: 1.5 }), 'BIG_LOTTO', 11)).toBe(false)
  expect(isLayoutWinProbabilityResponse(body({ ceiling_kind: 'GUESS' }), 'BIG_LOTTO', 11)).toBe(false)
  expect(isLayoutWinProbabilityResponse(body({ gap_value: null }), 'BIG_LOTTO', 11)).toBe(false)
  expect(isLayoutWinProbabilityResponse(body({ best_known_probability: '0.25' }), 'BIG_LOTTO', 11)).toBe(false)
})
