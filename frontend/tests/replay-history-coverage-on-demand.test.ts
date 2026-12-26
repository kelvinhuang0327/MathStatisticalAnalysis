// @vitest-environment jsdom

import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'

import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'

import ReplayHistoryPage from '../src/features/replay-history/ReplayHistoryPage.vue'

interface CapturedResponse {
  status_code: number
  headers?: Record<string, string>
  raw_body: string
}

const capture = JSON.parse(
  readFileSync(resolve(process.cwd(), 'tests/fixtures/replay-441-complete-catalog-http.json'), 'utf8'),
) as { responses: Record<string, CapturedResponse> }

function response(payload: unknown): Response {
  return {
    ok: true,
    status: 200,
    headers: new Headers({ 'content-type': 'application/json' }),
    json: vi.fn().mockResolvedValue(payload),
  } as unknown as Response
}

function captured(name: string): Response {
  const record = capture.responses[name]
  if (!record) throw new Error(`Missing capture ${name}`)
  return {
    ok: record.status_code >= 200 && record.status_code < 400,
    status: record.status_code,
    headers: new Headers(record.headers ?? {}),
    json: vi.fn().mockResolvedValue(JSON.parse(record.raw_body) as unknown),
  } as unknown as Response
}

function expectedScope(url: URL) {
  const strategyId = url.searchParams.get('strategy_id')
  const targets = url.searchParams.get('period') === '50' ? 50 : 80
  const strategyCount = strategyId ? 1 : 12
  return {
    lottery_type: url.searchParams.get('lottery_type') ?? 'BIG_LOTTO',
    run_id: url.searchParams.get('run_id') ?? 'RUN-A',
    expected_strategy_count: strategyCount,
    expected_target_count: targets,
    expected_cell_count: strategyCount * targets,
    selection_end_draw_id: 115000011,
    hidden_after_selection_count: 2,
  }
}

function installFetch(
  coverageHandler: (url: URL, signal: AbortSignal | null) => Promise<Response> = async (url) =>
    response({
      ...expectedScope(url),
      completed_cell_count: 7,
      failed_cell_count: 1,
      closed_cell_count: 2,
      complete_coverage_percent: 7,
      missing_strategy_ids: [],
    }),
) {
  const requests: Array<{ path: string; query: Record<string, string>; signal: AbortSignal | null }> = []
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), 'http://testserver')
    const signal = init?.signal instanceof AbortSignal ? init.signal : null
    requests.push({
      path: url.pathname,
      query: Object.fromEntries(url.searchParams.entries()),
      signal,
    })
    if (url.pathname === '/api/v1/historical-results/runs') {
      return response({ items: [], total_count: 0, limit: 50, offset: 0 })
    }
    if (url.pathname === '/api/v1/replay-strategy-inventory') {
      const name = `inventory_${url.searchParams.get('lottery_type') ?? 'BIG_LOTTO'}`
      return captured(name)
    }
    if (url.pathname === '/api/v1/replay-backfill/strategies') {
      return captured(`strategies_${url.searchParams.get('lottery_type') ?? 'BIG_LOTTO'}_page1`)
    }
    if (url.pathname === '/api/v1/replay-backfill/coverage/summary') {
      return response(expectedScope(url))
    }
    if (url.pathname === '/api/v1/replay-backfill/coverage') {
      return coverageHandler(url, signal)
    }
    throw new Error(`Unexpected request ${url.pathname}${url.search}`)
  })
  vi.stubGlobal('fetch', fetchMock)
  return { fetchMock, requests }
}

async function activateBackfill(wrapper: VueWrapper): Promise<void> {
  const tabs = wrapper.findAll('nav[aria-label="Replay history sections"] button')
  await tabs[2]!.trigger('click')
  await flushPromises()
  await wrapper.get('[data-testid="strategy-backfill"]').get('input[name="replay_run_id"]').setValue('RUN-A')
  await flushPromises()
}

function firstTwoStrategyIds(wrapper: VueWrapper): [string, string] {
  const options = wrapper
    .get('[data-testid="strategy-backfill"]')
    .get('select[name="strategy_id"]')
    .findAll('option')
    .map((option) => (option.element as HTMLOptionElement).value)
    .filter(Boolean)
  if (!options[0] || !options[1]) throw new Error('Expected two available strategy options')
  return [options[0], options[1]]
}

afterEach(() => vi.unstubAllGlobals())

describe('Replay History coverage on demand', () => {
  it('loads manifest expectations on open and leaves batch status uncomputed', async () => {
    const harness = installFetch()
    const wrapper = mount(ReplayHistoryPage)
    await activateBackfill(wrapper)
    await flushPromises()

    expect(harness.requests.filter((request) => request.path === '/api/v1/replay-backfill/coverage')).toHaveLength(0)
    expect(harness.requests.filter((request) => request.path === '/api/v1/replay-backfill/coverage/summary')).toHaveLength(2)
    const section = wrapper.get('[data-testid="strategy-backfill"]')
    expect(section.get('[data-testid="backfill-coverage-summary"]').text()).toContain('預期 cell 總數')
    expect(section.get('[data-testid="backfill-coverage-not-computed"]').text()).toContain('尚未計算')
    expect(section.find('[data-testid="backfill-partial-coverage"]').exists()).toBe(false)
    expect(section.find('[data-testid="backfill-no-formal-data"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('calculates one selected strategy automatically and starts a batch only from the button', async () => {
    const harness = installFetch()
    const wrapper = mount(ReplayHistoryPage)
    await activateBackfill(wrapper)
    const section = wrapper.get('[data-testid="strategy-backfill"]')
    const [strategyId] = firstTwoStrategyIds(wrapper)
    await section.get('select[name="strategy_id"]').setValue(strategyId)
    await flushPromises()

    const singleRequest = harness.requests.find((request) =>
      request.path === '/api/v1/replay-backfill/coverage',
    )
    expect(singleRequest?.query.strategy_id).toBe(strategyId)
    expect(singleRequest?.query.run_id).toBe('RUN-A')
    expect(section.get('[data-testid="backfill-coverage-scope"]').text()).toContain('這個策略')
    expect(section.get('[data-testid="backfill-coverage-scope"]').text()).toContain('RUN-A')

    await section.get('select[name="strategy_id"]').setValue('')
    await flushPromises()
    expect(harness.requests.filter((request) => request.path === '/api/v1/replay-backfill/coverage')).toHaveLength(1)
    await section.get('[data-testid="backfill-coverage-calculate-all"]').trigger('click')
    await flushPromises()
    const coverageRequests = harness.requests.filter((request) => request.path === '/api/v1/replay-backfill/coverage')
    expect(coverageRequests).toHaveLength(2)
    expect(coverageRequests[1]?.query.strategy_id).toBeUndefined()
    wrapper.unmount()
  })

  it('aborts stale strategy calculations and keeps only the last response', async () => {
    let resolveFirst!: (value: Response) => void
    const firstCoverage = new Promise<Response>((resolvePromise) => {
      resolveFirst = resolvePromise
    })
    let slowStrategyId: string | undefined
    const harness = installFetch((url) => {
      if (url.searchParams.get('strategy_id') === slowStrategyId) return firstCoverage
      return response({
        ...expectedScope(url),
        completed_cell_count: 9,
        failed_cell_count: 0,
        closed_cell_count: 0,
        complete_coverage_percent: 100,
        missing_strategy_ids: [],
      })
    })
    const wrapper = mount(ReplayHistoryPage)
    await activateBackfill(wrapper)
    const section = wrapper.get('[data-testid="strategy-backfill"]')
    const [firstStrategyId, lastStrategyId] = firstTwoStrategyIds(wrapper)
    slowStrategyId = firstStrategyId
    await section.get('select[name="strategy_id"]').setValue(firstStrategyId)
    await flushPromises()
    const firstRequest = harness.requests.find((request) =>
      request.path === '/api/v1/replay-backfill/coverage' &&
      request.query.strategy_id === firstStrategyId,
    )
    expect(firstRequest).toBeDefined()

    await section.get('select[name="strategy_id"]').setValue(lastStrategyId)
    await flushPromises()
    expect(firstRequest?.signal?.aborted).toBe(true)
    resolveFirst(response({
      ...expectedScope(new URL(`http://testserver/api/v1/replay-backfill/coverage?strategy_id=${firstStrategyId}&run_id=RUN-A`)),
      completed_cell_count: 1,
      failed_cell_count: 0,
      closed_cell_count: 0,
      complete_coverage_percent: 1,
      missing_strategy_ids: [],
    }))
    await flushPromises()

    expect(section.get('[data-testid="backfill-coverage-counts"]').text()).toContain('9 / 50')
    expect(section.get('[data-testid="backfill-coverage-scope"]').text()).toContain(lastStrategyId)
    wrapper.unmount()
  })

  it('lets the user cancel an active strategy calculation', async () => {
    let resolveCoverage!: (value: Response) => void
    const pending = new Promise<Response>((resolvePromise) => {
      resolveCoverage = resolvePromise
    })
    const harness = installFetch(() => pending)
    const wrapper = mount(ReplayHistoryPage)
    await activateBackfill(wrapper)
    const section = wrapper.get('[data-testid="strategy-backfill"]')
    const [strategyId] = firstTwoStrategyIds(wrapper)
    await section.get('select[name="strategy_id"]').setValue(strategyId)
    await flushPromises()
    const calculation = harness.requests.find((request) =>
      request.path === '/api/v1/replay-backfill/coverage',
    )
    expect(calculation?.signal?.aborted).toBe(false)

    await section.get('[data-testid="backfill-coverage-loading"] button').trigger('click')
    expect(calculation?.signal?.aborted).toBe(true)
    expect(section.get('[data-testid="backfill-coverage-not-computed"]').text()).toContain('尚未計算')
    expect(section.find('[data-testid="backfill-partial-coverage"]').exists()).toBe(false)

    resolveCoverage(response({
      ...expectedScope(new URL(`http://testserver/api/v1/replay-backfill/coverage?strategy_id=${strategyId}&run_id=RUN-A`)),
      completed_cell_count: 0,
      failed_cell_count: 0,
      closed_cell_count: 0,
      complete_coverage_percent: 0,
      missing_strategy_ids: [],
    }))
    await flushPromises()
    expect(section.get('[data-testid="backfill-coverage-not-computed"]').exists()).toBe(true)
    wrapper.unmount()
  })
})
