// @vitest-environment jsdom
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, expect, it, vi } from 'vitest'
import { isLayoutWinProbabilityResponse } from '../../../api/layoutWinProbability'
import LayoutWinProbabilityGap from '../components/LayoutWinProbabilityGap.vue'

afterEach(() => vi.unstubAllGlobals())

type MockResponse = {
  ok: boolean
  status: number
  json: () => Promise<unknown>
}

function fractionValue(fraction: string): number {
  const [numerator, denominator] = fraction.split('/')
  return Number(numerator) / Number(denominator)
}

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

function stubFetch(payload: (url: URL) => unknown, ok = true) {
  const fetchMock = vi.fn(async (input: string): Promise<MockResponse> => {
    const url = new URL(input, 'http://localhost')
    return { ok, status: ok ? 200 : 422, json: async () => payload(url) }
  })
  vi.stubGlobal('fetch', fetchMock)
  return fetchMock
}

function renderWithResponse(
  lottery: 'BIG_LOTTO' | 'DAILY_539' | 'POWER_LOTTO',
  ticketCount: number,
  response: Record<string, unknown>,
) {
  stubFetch((url) => ({
    ...response,
    lottery: url.searchParams.get('lottery'),
    ticket_count: Number(url.searchParams.get('ticket_count')),
  }))
  return mount(LayoutWinProbabilityGap, { props: { lottery, ticketCount } })
}

it('does not fetch until asked and keeps the original valid response behavior', async () => {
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
  expect(wrapper.get('[data-testid="layout-gap-facts"]').text()).toContain('理論上限（尚未證明最佳）')
  expect(wrapper.get('[data-testid="layout-gap-value"]').text()).toBe('到理論上限最多還能提高 5.000 個百分點')

  await wrapper.setProps({ lottery: 'DAILY_539', ticketCount: 5 })
  await flushPromises()
  expect(String(fetchMock.mock.calls[1]?.[0])).toBe('/api/v1/layout-win-probability?lottery=DAILY_539&ticket_count=5')
  wrapper.unmount()
})

it('accepts the exact 539 K9 proven optimum and labels it as optimal', async () => {
  const fraction = '150244/191919'
  const probability = fractionValue(fraction)
  const response = body({
    lottery: 'DAILY_539',
    ticket_count: 9,
    best_known_probability: fraction,
    best_known_value: probability,
    ceiling_probability: fraction,
    ceiling_value: probability,
    ceiling_kind: 'PROVEN_OPTIMUM',
    gap_value: 0,
  })
  expect(isLayoutWinProbabilityResponse(response, 'DAILY_539', 9)).toBe(true)

  const wrapper = renderWithResponse('DAILY_539', 9, response)
  await wrapper.get('[data-testid="layout-gap-load"]').trigger('click')
  await flushPromises()
  expect(wrapper.get('[data-testid="layout-gap-best"]').text()).toBe((probability * 100).toFixed(3) + '%')
  expect(wrapper.get('[data-testid="layout-gap-ceiling"]').text()).toBe((probability * 100).toFixed(3) + '%')
  expect(wrapper.get('[data-testid="layout-gap-facts"]').text()).toContain('已證明的最佳值')
  expect(wrapper.get('[data-testid="layout-gap-value"]').text()).toBe('0，已是最佳版面')
  wrapper.unmount()
})

it('shows the current 539 K17 layout against the new certified ceiling', async () => {
  const bestFraction = '14978/15561'
  const ceilingFraction = '573635/575757'
  const bestValue = fractionValue(bestFraction)
  const ceilingValue = fractionValue(ceilingFraction)
  const response = body({
    lottery: 'DAILY_539',
    ticket_count: 17,
    best_known_probability: bestFraction,
    best_known_value: bestValue,
    ceiling_probability: ceilingFraction,
    ceiling_value: ceilingValue,
    gap_value: ceilingValue - bestValue,
  })
  expect(isLayoutWinProbabilityResponse(response, 'DAILY_539', 17)).toBe(true)

  const wrapper = renderWithResponse('DAILY_539', 17, response)
  await wrapper.get('[data-testid="layout-gap-load"]').trigger('click')
  await flushPromises()
  expect(wrapper.get('[data-testid="layout-gap-best"]').text()).toBe(
    (bestValue * 100).toFixed(3) + '%',
  )
  expect(wrapper.get('[data-testid="layout-gap-ceiling"]').text()).toBe(
    (ceilingValue * 100).toFixed(3) + '%',
  )
  expect(wrapper.get('[data-testid="layout-gap-facts"]').text()).toContain('理論上限（尚未證明最佳）')
  wrapper.unmount()
})

it('shows the POWER K10 theoretical upper bound and positive exact gap', async () => {
  const bestFraction = '18738271/22085448'
  const ceilingFraction = '4919975/5521362'
  const bestValue = fractionValue(bestFraction)
  const ceilingValue = fractionValue(ceilingFraction)
  const gap = ceilingValue - bestValue
  const response = body({
    lottery: 'POWER_LOTTO',
    ticket_count: 10,
    best_known_probability: bestFraction,
    best_known_value: bestValue,
    ceiling_probability: ceilingFraction,
    ceiling_value: ceilingValue,
    ceiling_kind: 'UPPER_BOUND',
    gap_value: gap,
  })
  expect(isLayoutWinProbabilityResponse(response, 'POWER_LOTTO', 10)).toBe(true)
  expect(gap * 100).toBeCloseTo(4.2636, 3)

  const wrapper = renderWithResponse('POWER_LOTTO', 10, response)
  await wrapper.get('[data-testid="layout-gap-load"]').trigger('click')
  await flushPromises()
  expect(wrapper.get('[data-testid="layout-gap-facts"]').text()).toContain('理論上限（尚未證明最佳）')
  expect(wrapper.get('[data-testid="layout-gap-value"]').text()).toBe('到理論上限最多還能提高 4.264 個百分點')
  expect(wrapper.get('[data-testid="layout-gap-value"]').text()).not.toContain('已是最佳版面')
  wrapper.unmount()
})

it('never claims an upper bound is optimal, even when exact fractions and gap are zero', async () => {
  const fraction = '1/2'
  const response = body({
    best_known_probability: fraction,
    best_known_value: 0.5,
    ceiling_probability: fraction,
    ceiling_value: 0.5,
    ceiling_kind: 'UPPER_BOUND',
    gap_value: 0,
  })
  const wrapper = renderWithResponse('BIG_LOTTO', 11, response)
  await wrapper.get('[data-testid="layout-gap-load"]').trigger('click')
  await flushPromises()
  expect(wrapper.get('[data-testid="layout-gap-value"]').text()).toBe(
    '與理論上限的差距為 0.000 個百分點（尚未證明最佳）',
  )
  expect(wrapper.get('[data-testid="layout-gap-facts"]').text()).not.toContain('已是最佳版面')
  wrapper.unmount()
})

it('shows a tiny positive exact gap below the display precision', async () => {
  const response = body({
    best_known_probability: '1/2',
    best_known_value: 0.5,
    ceiling_probability: '500000000001/1000000000000',
    ceiling_value: 0.500000000001,
    ceiling_kind: 'UPPER_BOUND',
    gap_value: 0.000000000001,
  })
  expect(isLayoutWinProbabilityResponse(response, 'BIG_LOTTO', 11)).toBe(true)

  const wrapper = renderWithResponse('BIG_LOTTO', 11, response)
  await wrapper.get('[data-testid="layout-gap-load"]').trigger('click')
  await flushPromises()
  expect(wrapper.get('[data-testid="layout-gap-value"]').text()).toBe('到理論上限最多還能提高 小於 0.001 個百分點')
  wrapper.unmount()
})

it('does not round a ceiling just below 1 up to 100%', async () => {
  const ceilingValue = fractionValue('575756/575757')
  const response = body({
    lottery: 'DAILY_539',
    ticket_count: 18,
    best_known_probability: '1/2',
    best_known_value: 0.5,
    ceiling_probability: '575756/575757',
    ceiling_value: ceilingValue,
    gap_value: ceilingValue - 0.5,
  })
  const wrapper = renderWithResponse('DAILY_539', 18, response)
  await wrapper.get('[data-testid="layout-gap-load"]').trigger('click')
  await flushPromises()
  expect(wrapper.get('[data-testid="layout-gap-ceiling"]').text()).toBe('大於 99.999%')
  wrapper.unmount()
})

it('rejects conflicting fractions, numbers, gaps, and a ceiling below the best known value', () => {
  const valid = body()
  expect(isLayoutWinProbabilityResponse(valid, 'BIG_LOTTO', 11)).toBe(true)
  expect(isLayoutWinProbabilityResponse(body({ best_known_value: 0.2500000000005 }), 'BIG_LOTTO', 11)).toBe(true)
  expect(isLayoutWinProbabilityResponse(body({ best_known_value: 0.25000000001 }), 'BIG_LOTTO', 11)).toBe(false)
  expect(isLayoutWinProbabilityResponse(body({ ceiling_value: 0.31 }), 'BIG_LOTTO', 11)).toBe(false)
  expect(isLayoutWinProbabilityResponse(body({ gap_value: 0.0500000000005 }), 'BIG_LOTTO', 11)).toBe(true)
  expect(isLayoutWinProbabilityResponse(body({ gap_value: 0.05000000001 }), 'BIG_LOTTO', 11)).toBe(false)
  expect(isLayoutWinProbabilityResponse(body({ gap_value: 0 }), 'BIG_LOTTO', 11)).toBe(false)
  expect(
    isLayoutWinProbabilityResponse(
      body({ ceiling_probability: '2/5', ceiling_value: 0.4, gap_value: 0 }),
      'BIG_LOTTO',
      11,
    ),
  ).toBe(false)
})

it('handles unavailable data and rejects null, malformed fractions, and out-of-range probabilities', () => {
  expect(isLayoutWinProbabilityResponse(null, 'BIG_LOTTO', 11)).toBe(false)
  const unavailable = body({
    best_known_probability: null,
    best_known_value: null,
    best_known_source: null,
    ceiling_probability: null,
    ceiling_value: null,
    ceiling_kind: null,
    gap_value: null,
  })
  expect(isLayoutWinProbabilityResponse(unavailable, 'BIG_LOTTO', 11)).toBe(true)
  expect(
    isLayoutWinProbabilityResponse(
      body({ ceiling_probability: '3/0', ceiling_value: 0.3 }),
      'BIG_LOTTO',
      11,
    ),
  ).toBe(false)
  expect(
    isLayoutWinProbabilityResponse(
      body({ best_known_probability: '2/1', best_known_value: 2 }),
      'BIG_LOTTO',
      11,
    ),
  ).toBe(false)
  expect(
    isLayoutWinProbabilityResponse(
      body({ best_known_probability: '1000000000001/1000000000000', best_known_value: 1 }),
      'BIG_LOTTO',
      11,
    ),
  ).toBe(false)
  expect(
    isLayoutWinProbabilityResponse(
      body({ best_known_probability: '1/2', best_known_value: 0.25 }),
      'BIG_LOTTO',
      11,
    ),
  ).toBe(false)
  expect(isLayoutWinProbabilityResponse(body({ best_known_source: '   ' }), 'BIG_LOTTO', 11)).toBe(false)
  expect(isLayoutWinProbabilityResponse(unavailable, 'BIG_LOTTO', 0)).toBe(false)
})

it('shows no comparison when the ceiling is missing', async () => {
  const wrapper = renderWithResponse(
    'BIG_LOTTO',
    40,
    body({ ceiling_probability: null, ceiling_value: null, ceiling_kind: null, gap_value: null }),
  )
  await wrapper.get('[data-testid="layout-gap-load"]').trigger('click')
  await flushPromises()
  expect(wrapper.get('[data-testid="layout-gap-ceiling"]').text()).toBe('尚未證明上限')
  expect(wrapper.get('[data-testid="layout-gap-value"]').text()).toBe('無法比較')
  wrapper.unmount()
})

it('shows invalid API replies as an error with retry instead of showing contradictory probabilities', async () => {
  stubFetch(() => body({ best_known_value: 0.9 }))
  const wrapper = mount(LayoutWinProbabilityGap, { props: { lottery: 'BIG_LOTTO', ticketCount: 11 } })
  await wrapper.get('[data-testid="layout-gap-load"]').trigger('click')
  await flushPromises()
  expect(wrapper.get('[data-testid="layout-gap-error"]').text()).toContain('invalid response contract')
  expect(wrapper.find('[data-testid="layout-gap-facts"]').exists()).toBe(false)
  wrapper.unmount()
})

it('ignores an older response after quickly switching lottery and ticket count', async () => {
  const pending: Array<{ url: URL; resolve: (response: MockResponse) => void }> = []
  const fetchMock = vi.fn(
    (input: string) =>
      new Promise<MockResponse>((resolve) => {
        pending.push({ url: new URL(input, 'http://localhost'), resolve })
      }),
  )
  vi.stubGlobal('fetch', fetchMock)

  const wrapper = mount(LayoutWinProbabilityGap, { props: { lottery: 'BIG_LOTTO', ticketCount: 11 } })
  await wrapper.get('[data-testid="layout-gap-load"]').trigger('click')
  await wrapper.setProps({ lottery: 'POWER_LOTTO', ticketCount: 7 })
  await flushPromises()
  expect(fetchMock).toHaveBeenCalledTimes(2)
  expect(pending.map(({ url }) => [url.searchParams.get('lottery'), url.searchParams.get('ticket_count')])).toEqual([
    ['BIG_LOTTO', '11'],
    ['POWER_LOTTO', '7'],
  ])

  pending[1]!.resolve({
    ok: true,
    status: 200,
    json: async () =>
      body({
        lottery: 'POWER_LOTTO',
        ticket_count: 7,
        best_known_value: 0.75,
        best_known_probability: '3/4',
        ceiling_value: 0.9,
        ceiling_probability: '9/10',
        gap_value: 0.15,
      }),
  })
  await flushPromises()
  expect(wrapper.get('[data-testid="layout-gap-best"]').text()).toBe('75.000%')

  pending[0]!.resolve({
    ok: true,
    status: 200,
    json: async () => body({ lottery: 'BIG_LOTTO', ticket_count: 11 }),
  })
  await flushPromises()
  expect(wrapper.get('[data-testid="layout-gap-best"]').text()).toBe('75.000%')
  expect(wrapper.find('[data-testid="layout-gap-error"]').exists()).toBe(false)
  wrapper.unmount()
})

it('shows the server message on API failure and retries successfully', async () => {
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
