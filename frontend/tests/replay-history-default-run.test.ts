// @vitest-environment jsdom

import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'

import ReplayHistoryPage from '../src/features/replay-history/ReplayHistoryPage.vue'

function apiResponse(payload: unknown, status = 200): Response {
  return {
    ok: status < 400,
    status,
    json: vi.fn().mockResolvedValue(payload),
  } as unknown as Response
}

function strategy(strategyId: string, dataStatus: string, overrides: Record<string, unknown> = {}) {
  return {
    strategy_id: strategyId,
    strategy_version: 'v1',
    display_name: strategyId,
    lottery_type: 'BIG_LOTTO',
    lifecycle_status: 'ONLINE',
    data_status: dataStatus,
    source_kind: 'TEST_FIXTURE',
    executable: true,
    available_target_count: 5,
    training_status: 'TRAINED',
    ...overrides,
  }
}

function strategyPage(
  items: unknown[] = [strategy('strategy-1', 'HAS_HISTORY')],
  totalCount = items.length,
  nextCursor: string | null = null,
) {
  return { items, total_count: totalCount, next_cursor: nextCursor }
}

function inventoryPage(items: unknown[] = [strategy('strategy-1', 'HAS_HISTORY')]) {
  return {
    lottery_type: 'BIG_LOTTO',
    strategy_count: items.length,
    strategies: items.map((val) => {
      const v = val as Record<string, unknown>
      return {
        lottery_type: v.lottery_type ?? 'BIG_LOTTO',
        strategy_id: v.strategy_id,
        display_name: v.display_name,
        strategy_version: v.strategy_version,
        source_kind: v.source_kind ?? 'TEST_FIXTURE',
        source_locator: `fixture:${String(v.strategy_id)}`,
        lifecycle_status: v.lifecycle_status ?? 'ONLINE',
        replay_data_status: v.data_status ?? 'HAS_HISTORY',
        execution_capability: 'EXECUTABLE',
        reconstructable: null,
        wrapper_callable: null,
        backfill_native_binding: true,
        backfill_runnable: true,
        execution_block_reason: null,
        reconstruction_reason: '',
        from_inventory: true,
        historical_data_count: 0,
        historical_execution_count: 0,
      }
    }),
  }
}

function coverage(runId: string | null = 'cov-run-1', overrides: Record<string, unknown> = {}) {
  return {
    expected_strategy_count: 10,
    expected_target_count: 50,
    expected_cell_count: 500,
    completed_cell_count: 450,
    failed_cell_count: 5,
    closed_cell_count: 0,
    complete_coverage_percent: 90.0,
    missing_strategy_ids: [],
    run_id: runId,
    ...overrides,
  }
}

function predictionPage(
  items: unknown[] = [],
  totalCount = items.length,
  nextCursor: string | null = null,
  runId: string | null = 'pred-run-1',
) {
  return {
    run_id: runId,
    total_count: totalCount,
    items,
    next_cursor: nextCursor,
  }
}

function installDefaultApi(overrides: {
  strategies?: (url: URL) => unknown
  strategyStatus?: number
  inventory?: (url: URL) => unknown
  inventoryStatus?: number
  coverage?: (url: URL) => unknown
  coverageStatus?: number
  coverageSummary?: (url: URL) => unknown
  counts?: (url: URL) => unknown
  predictions?: (url: URL) => unknown
  predictionStatus?: number
} = {}) {
  const fetchMock = vi.fn<typeof fetch>().mockImplementation((input) => {
    const url = new URL(String(input), 'http://localhost')
    if (url.pathname === '/api/v1/historical-results/runs') {
      return Promise.resolve(apiResponse({ items: [], total_count: 0, limit: 50, offset: 0 }))
    }
    if (url.pathname === '/api/v1/replay-strategy-inventory') {
      return Promise.resolve(apiResponse(
        overrides.inventory?.(url) ?? inventoryPage(),
        overrides.inventoryStatus ?? 200,
      ))
    }
    if (url.pathname === '/api/v1/replay-backfill/strategies' && url.searchParams.has('strategy_version')) {
      return Promise.resolve(apiResponse({ strategy_history_counts: overrides.counts?.(url) }))
    }
    if (url.pathname === '/api/v1/replay-backfill/strategies') {
      return Promise.resolve(apiResponse(
        overrides.strategies?.(url) ?? strategyPage(),
        overrides.strategyStatus ?? 200,
      ))
    }
    if (url.pathname === '/api/v1/replay-backfill/coverage') {
      return Promise.resolve(apiResponse(
        overrides.coverage?.(url) ?? coverage(),
        overrides.coverageStatus ?? 200,
      ))
    }
    if (url.pathname === '/api/v1/replay-backfill/coverage/summary') {
      return Promise.resolve(apiResponse(overrides.coverageSummary?.(url) ?? {
        lottery_type: url.searchParams.get('lottery_type') ?? 'BIG_LOTTO',
        expected_strategy_count: coverage().expected_strategy_count,
        expected_target_count: coverage().expected_target_count,
        expected_cell_count: coverage().expected_cell_count,
        run_id: url.searchParams.get('run_id') ?? 'cov-run-1',
        selection_end_draw_id: 115000011,
        hidden_after_selection_count: 0,
      }))
    }
    if (url.pathname === '/api/v1/replay-backfill/predictions') {
      const predResult = overrides.predictions ? overrides.predictions(url) : predictionPage([])
      if (predResult && typeof (predResult as Promise<unknown>).then === 'function') {
        return (predResult as Promise<unknown>).then((resolved) => {
          if (resolved && typeof (resolved as { json?: unknown }).json === 'function') {
            return resolved as Response
          }
          return apiResponse(resolved, overrides.predictionStatus ?? 200)
        })
      }
      if (predResult && typeof (predResult as { json?: unknown }).json === 'function') {
        return Promise.resolve(predResult as Response)
      }
      return Promise.resolve(apiResponse(predResult, overrides.predictionStatus ?? 200))
    }
    throw new Error(`Unexpected fetch: ${url}`)
  })
  vi.stubGlobal('fetch', fetchMock)
  return fetchMock
}

async function openBackfillPage() {
  const wrapper = mount(ReplayHistoryPage)
  await flushPromises()
  await wrapper.findAll('nav[aria-label="Replay history sections"] button')[2]?.trigger('click')
  await flushPromises()
  return wrapper
}

afterEach(() => {
  vi.unstubAllGlobals()
  window.history.replaceState(null, '', '/')
})

function withDefault(strategyId: string, runId: string, rule = 'ACTIVE_EXECUTION_VERSION') {
  return strategy(strategyId, 'HAS_HISTORY', {
    available_target_count: null,
    default_run_id: runId,
    default_run_rule: rule,
  })
}

const items = [
  withDefault('strategy-a', 'run-a'),
  withDefault('strategy-b', 'run-b', 'UNRESOLVED_EXECUTION_LINEAGE'),
]

function counts(url: URL) {
  return {
    run_id: url.searchParams.get('run_id'),
    lottery_type: 'BIG_LOTTO',
    strategy_id: url.searchParams.get('strategy_id'),
    strategy_version: 'v1',
    evaluated_target_count: 7,
    persisted_cell_count: 7,
    saved_ticket_count: 7,
    execution_status_counts: { COMPLETE: 7 },
  }
}

describe('Replay history per-strategy default Run', () => {
  it('follows the selected strategy, never keeps a stale Run, and leaves the Run field blank', async () => {
    const fetchMock = installDefaultApi({
      strategies: () => strategyPage(items),
      inventory: () => inventoryPage(items),
      counts,
      predictions: (url) => predictionPage([], 0, null, url.searchParams.get('run_id')),
    })
    const wrapper = await openBackfillPage()
    const predictionRuns = () => fetchMock.mock.calls
      .map(([input]) => new URL(String(input), 'http://localhost'))
      .filter((url) => url.pathname === '/api/v1/replay-backfill/predictions')
      .map((url) => url.searchParams.get('run_id'))

    for (const [strategyId, runId] of [['strategy-a', 'run-a'], ['strategy-b', 'run-b']]) {
      await wrapper.get('select[name="strategy_id"]').setValue(strategyId)
      await flushPromises()
      const panel = wrapper.get('[data-testid="strategy-default-run"]').text()
      expect(panel).toContain(runId)
      expect(panel).toContain('評估期數 7')
      await wrapper.get('form').trigger('submit')
      await flushPromises()
      expect(predictionRuns().at(-1)).toBe(runId)
      expect((wrapper.get('input[name="replay_run_id"]').element as HTMLInputElement).value).toBe('')
    }
    expect(wrapper.get('[data-testid="strategy-default-run"]').text()).toContain('無法確定生效版本')

    await wrapper.get('select[name="strategy_id"]').setValue('')
    await flushPromises()
    expect(wrapper.find('[data-testid="strategy-default-run"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('keeps a user-typed Run instead of the default', async () => {
    const fetchMock = installDefaultApi({
      strategies: () => strategyPage(items),
      inventory: () => inventoryPage(items),
      counts,
    })
    const wrapper = await openBackfillPage()
    await wrapper.get('input[name="replay_run_id"]').setValue('typed-run')
    await flushPromises()
    await wrapper.get('select[name="strategy_id"]').setValue('strategy-a')
    await flushPromises()
    await wrapper.get('form').trigger('submit')
    await flushPromises()

    const urls = fetchMock.mock.calls.map(([input]) => new URL(String(input), 'http://localhost'))
    expect(urls.filter((url) => url.pathname.endsWith('/predictions')).at(-1)?.searchParams.get('run_id'))
      .toBe('typed-run')
    expect(urls.some((url) => url.searchParams.has('strategy_version') && url.pathname.endsWith('/strategies')))
      .toBe(false)
    wrapper.unmount()
  })

  it('labels uncounted periods as not calculated rather than zero', async () => {
    installDefaultApi({ strategies: () => strategyPage(items), inventory: () => inventoryPage(items) })
    const wrapper = await openBackfillPage()
    expect(wrapper.text()).toContain('尚未計算')
    wrapper.unmount()
  })
})
