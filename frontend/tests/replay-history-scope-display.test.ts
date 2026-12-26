// @vitest-environment jsdom

import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'

import ReplayHistoryPage from '../src/features/replay-history/ReplayHistoryPage.vue'
import { HEDGE_K3_STRATEGY_ID } from '../src/api/replayBackfill'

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

function strategyRun(runId: string, strategyId: string, strategyVersion: string) {
  return {
    run_id: runId,
    lottery_type: 'BIG_LOTTO',
    strategy_id: strategyId,
    strategy_version: strategyVersion,
    run_created_at: '2026-11-30T00:00:00Z',
    inventory_present: true,
    associated_cell_count: 5,
    unique_target_draw_count: 5,
    execution_identity_count: 1,
    execution_status_counts: { COMPLETE: 5 },
    earliest_target_draw_date: '2026-01-01',
    latest_target_draw_date: '2026-02-01',
  }
}

function strategyRunsPage(items: unknown[]) {
  return {
    total_run_version_matches: items.length,
    items,
    has_more: false,
    limit: 50,
    offset: 0,
  }
}

function syntheticReadbackPrediction(
  strategyId: string,
  strategyVersion: string,
  runId: string,
  provenance: 'VERIFIED' | 'UNKNOWN' | 'UNVERIFIED',
) {
  return {
    actual_main_numbers: [1, 2, 3, 4, 5, 6],
    actual_special_numbers: [7],
    best_main_hits: 2,
    data_status: 'HAS_HISTORY',
    dataset_identity: 'ds-synthetic-1',
    engine_version: 'engine-synthetic-1',
    evaluation_status: 'SCORED',
    execution_version: 'exec-synthetic-1',
    history_fingerprint: 'hf-synthetic-1',
    identity_status: 'MATCH',
    lifecycle_status: 'ONLINE',
    lottery_type: 'BIG_LOTTO',
    portfolio_any_prize: false,
    predicted_tickets: [],
    prediction_cutoff: {
      draw_date: '2025-01-01',
      draw_number: '114000001',
      history_draw_count: 100,
      reason_code: null,
      source_hash: 'sh-cutoff-1',
      source_identity: 'si-cutoff-1',
      source_locator: 'fixture:cutoff',
      status: 'VERIFIED',
    },
    prediction_status: 'COMPLETE',
    research_main_three: {
      metric_id: 'MAIN_HITS_GE_3_ANY_OF_THREE',
      scorer_version: null,
      status: 'UNKNOWN',
      success: null,
    },
    research_portfolio_qualification: {
      status: 'PASS',
      import_qualification: 'UNKNOWN',
      reason_code: null,
      duplicate_groups: [],
    },
    run_id: runId,
    source_hash: 'sh-1',
    source_history_provenance_status: provenance,
    source_identity: 'si-1',
    source_kind: 'TEST_FIXTURE',
    strategy_fingerprint: 'sf-1',
    strategy_id: strategyId,
    strategy_version: strategyVersion,
    target_draw_date: '2025-01-03',
    target_draw_number: '114000002',
    training: {
      training_status: 'NOT_TRAINABLE',
      model_version: null,
      training_cutoff: null,
      training_artifact_id: null,
    },
    uniform_eight_reference: {
      status: 'UNKNOWN',
      ticket_count: null,
      any_prize: null,
    },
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
  strategyRuns?: (url: URL) => unknown
  strategyRunsStatus?: number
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
      const summary = overrides.coverageSummary?.(url) ?? coverage()
      return Promise.resolve(apiResponse({
        lottery_type: url.searchParams.get('lottery_type') ?? 'BIG_LOTTO',
        expected_strategy_count: coverage().expected_strategy_count,
        expected_target_count: coverage().expected_target_count,
        expected_cell_count: coverage().expected_cell_count,
        run_id: url.searchParams.get('run_id') ?? 'cov-run-1',
        selection_end_draw_id: 115000011,
        hidden_after_selection_count: 0,
        ...summary,
      }))
    }
    if (url.pathname === '/api/v1/replay-backfill/strategy-runs') {
      return Promise.resolve(apiResponse(
        overrides.strategyRuns?.(url) ?? strategyRunsPage([]),
        overrides.strategyRunsStatus ?? 200,
      ))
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

describe('Replay history scope display and empty results (AC1 - AC7)', () => {
  it('AC1: displays specified run and lottery, without claiming confirmed response before arrival', async () => {
    let resolvePredictions: (res: Response) => void = () => {}
    const predictionPendingPromise = new Promise<Response>((resolve) => {
      resolvePredictions = resolve
    })

    installDefaultApi({
      predictions: () => predictionPendingPromise,
    })

    const wrapper = await openBackfillPage()
    await wrapper.get('input[name="replay_run_id"]').setValue('RUN-SPECIFIED-42')
    await flushPromises()

    const scopePanel = wrapper.get('[data-testid="backfill-run-scope"]')
    expect(scopePanel.text()).toContain('RUN-SPECIFIED-42')
    expect(scopePanel.text()).toContain('B649')
    // Before predictions resolve, it must not claim RUN-SPECIFIED-42 is the confirmed predictions response run
    expect(wrapper.get('[data-testid="backfill-confirmed-prediction-run"]').text()).not.toContain('RUN-SPECIFIED-42')

    // Submit and let predictions resolve
    await wrapper.get('form').trigger('submit')
    resolvePredictions(apiResponse(predictionPage([], 0, null, 'RUN-SPECIFIED-42')))
    await flushPromises()

    expect(wrapper.get('[data-testid="backfill-confirmed-prediction-run"]').text()).toContain('RUN-SPECIFIED-42')
    wrapper.unmount()
  })

  it('AC1: displays "由API選取最新Run" when run ID is empty, and never displays "全部Run"', async () => {
    installDefaultApi()
    const wrapper = await openBackfillPage()
    await wrapper.get('input[name="replay_run_id"]').setValue('')
    await flushPromises()

    const scopePanel = wrapper.get('[data-testid="backfill-run-scope"]')
    expect(scopePanel.text()).toContain('由API選取最新Run')
    expect(scopePanel.text()).not.toContain('全部Run')
    wrapper.unmount()
  })

  it('AC2: shows mismatch warning when predictions run and coverage run differ, without mixing them', async () => {
    installDefaultApi({
      coverage: () => coverage('RUN-COV-AAA'),
      coverageSummary: () => coverage('RUN-COV-AAA'),
      predictions: () => predictionPage([], 0, null, 'RUN-PRED-BBB'),
    })
    const wrapper = await openBackfillPage()
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    await wrapper.get('[data-testid="backfill-coverage-calculate-all"]').trigger('click')
    await flushPromises()

    const mismatchAlert = wrapper.get('[data-testid="backfill-run-mismatch"]')
    expect(mismatchAlert.text()).toContain('來源尚未對齊')
    expect(mismatchAlert.text()).toContain('RUN-PRED-BBB')
    expect(mismatchAlert.text()).toContain('RUN-COV-AAA')
    expect(wrapper.get('[data-testid="backfill-confirmed-prediction-run"]').text()).toContain('RUN-PRED-BBB')
    expect(wrapper.get('[data-testid="backfill-coverage-run"]').text()).toContain('RUN-COV-AAA')
    wrapper.unmount()
  })

  it('AC2: marks strategy catalog request scope without inventing a resolved run', async () => {
    installDefaultApi({
      strategies: () => strategyPage([strategy('strat-1', 'HAS_HISTORY')]),
    })
    const wrapper = await openBackfillPage()
    const catalogScope = wrapper.get('[data-testid="backfill-catalog-scope"]')
    expect(catalogScope.text()).toContain('請求範圍')
    expect(catalogScope.text()).toContain('API未提供已確認Run欄位')
    wrapper.unmount()
  })

  it('shows saved records for the confirmed Run and exact version ahead of inventory counts', async () => {
    installDefaultApi({
      inventory: () => inventoryPage([
        strategy(HEDGE_K3_STRATEGY_ID, 'NO_HISTORY'),
        strategy(HEDGE_K3_STRATEGY_ID, 'NO_HISTORY', { strategy_version: 'v2' }),
      ]),
      strategies: (url) => {
        const runId = url.searchParams.get('run_id') || 'latest-run'
        return {
          ...strategyPage([strategy(HEDGE_K3_STRATEGY_ID, 'NO_HISTORY', {
            history_run_id: runId === 'wrong-run' ? 'other-run' : runId,
            history_status: 'HAS_HISTORY',
            history_counts: { saved_prediction_cell_count: 7, persisted_cell_count: 9 },
          })]),
          history_scope: { runs: { BIG_LOTTO: { run_id: runId } } },
        }
      },
    })
    const wrapper = await openBackfillPage()
    const catalogRows = () => wrapper.get('[data-testid="backfill-catalog-scope"]').element
      .parentElement?.querySelectorAll('tbody tr')
    const catalogCells = (index: number) => Array.from(catalogRows()?.[index]?.cells ?? [])
      .map((cell) => cell.textContent?.trim())

    expect(wrapper.get('[data-testid="backfill-catalog-scope"]').text()).toContain('latest-run')
    expect(catalogCells(0)[3]).toContain('有歷史資料')
    expect(catalogCells(0)[3]).not.toContain('無歷史資料')
    expect(catalogCells(0)[5]).toContain('已保存預測 7 筆')
    expect(catalogCells(0)[5]).toContain('執行狀態期數：尚未計算')
    expect(catalogCells(1)[3]).toBe('本 Run 的歷史狀態待確認')
    expect(catalogCells(1)[5]).toBe('API未提供')

    await wrapper.get('input[name="replay_run_id"]').setValue('wrong-run')
    await flushPromises()
    expect(catalogCells(0)[3]).toBe('本 Run 的歷史狀態待確認')
    expect(catalogCells(0)[5]).toBe('API未提供')
    wrapper.unmount()
  })

  it('AC3: clearly separates inventory count, catalog loaded/total count, predictions count, and coverage cells vs expected periods', async () => {
    installDefaultApi({
      inventory: () => inventoryPage([
        strategy('strat-1', 'HAS_HISTORY'),
        strategy('strat-2', 'HAS_HISTORY'),
      ]),
      strategies: () => strategyPage(
        [strategy('strat-1', 'HAS_HISTORY')],
        15, // total 15
        'cursor-token-next',
      ),
      coverage: () => coverage('cov-run', {
        expected_target_count: 50,
        expected_cell_count: 500,
        completed_cell_count: 300,
      }),
      coverageSummary: () => coverage('cov-run', {
        expected_target_count: 50,
        expected_cell_count: 500,
      }),
      predictions: () => predictionPage([], 0),
    })

    const wrapper = await openBackfillPage()
    await flushPromises()

    // 1. Static inventory count
    expect(wrapper.get('[data-testid="backfill-inventory-count"]').text()).toContain('2')

    // 2. Catalog loaded vs total count, indicating incomplete roster
    const catalogCountElem = wrapper.get('[data-testid="backfill-catalog-count"]')
    expect(catalogCountElem.text()).toContain('1')
    expect(catalogCountElem.text()).toContain('15')
    expect(catalogCountElem.text()).toContain('清單尚未載完，不可視為完整名冊')

    // 3. Prediction count
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.get('[data-testid="backfill-prediction-count"]').text()).toContain('0')

    // 4. Coverage counts: cell count is distinct from expected draw periods, not called unique observation periods
    await wrapper.get('[data-testid="backfill-coverage-calculate-all"]').trigger('click')
    await flushPromises()
    const coverageCounts = wrapper.get('[data-testid="backfill-coverage-counts"]')
    expect(coverageCounts.text()).toContain('預期期數')
    expect(coverageCounts.text()).toContain('50')
    expect(coverageCounts.text()).toContain('預期期數，非實際已有資料期數')
    expect(coverageCounts.text()).toContain('預期 cell 總數')
    expect(coverageCounts.text()).toContain('500')
    expect(coverageCounts.text()).not.toContain('唯一觀察期')
    wrapper.unmount()
  })

  it('AC4: displays "目前Run／篩選條件沒有符合結果" on successful total_count=0, stating other runs not queried', async () => {
    installDefaultApi({
      predictions: () => predictionPage([], 0, null, 'RUN-EMPTY-1'),
    })
    const wrapper = await openBackfillPage()
    await wrapper.get('form').trigger('submit')
    await flushPromises()

    const emptyPanel = wrapper.get('[data-testid="backfill-predictions-empty"]')
    expect(emptyPanel.text()).toContain('目前Run／篩選條件沒有符合結果')
    expect(emptyPanel.text()).toContain('尚未查詢其他Run')
    expect(emptyPanel.text()).not.toContain('此策略從未研究')
    wrapper.unmount()
  })

  it('AC4: treats HTTP 503 as query failure (error state), not as zero-result empty success', async () => {
    installDefaultApi({
      predictions: () => ({ message: 'Replay service temporarily unavailable', error_code: 'SERVICE_UNAVAILABLE' }),
      predictionStatus: 503,
    })
    const wrapper = await openBackfillPage()
    await wrapper.get('form').trigger('submit')
    await flushPromises()

    expect(wrapper.findAll('[data-testid="backfill-predictions-error"]')).toHaveLength(1)
    expect(wrapper.get('[data-testid="backfill-predictions-error"]').text()).toContain('HTTP 503')
    expect(wrapper.findAll('[data-testid="backfill-predictions-empty"]')).toHaveLength(0)
    wrapper.unmount()
  })

  it('AC4: leaves unprovided fields as "API未提供", never converting them to 0 or false', async () => {
    installDefaultApi({
      inventory: () => ({
        lottery_type: 'BIG_LOTTO',
        total_count: 1,
        strategies: [{
          lottery_type: 'BIG_LOTTO',
          strategy_id: 'strat-null-fields',
          display_name: 'Null Fields Strategy',
          strategy_version: null,
          source_kind: 'TEST',
          source_locator: 'test',
          lifecycle_status: 'DRAFT',
          replay_data_status: 'HAS_HISTORY',
          execution_capability: 'EXECUTABLE',
          reconstructable: null,
          wrapper_callable: null,
          backfill_native_binding: null,
          backfill_runnable: null,
          execution_block_reason: null,
          reconstruction_reason: '',
          from_inventory: true,
          historical_data_count: 0,
          historical_execution_count: 0,
        }],
      }),
      strategies: () => strategyPage([{
        strategy_id: 'strat-null-fields',
        strategy_version: null,
        display_name: 'Null Fields Strategy',
        lottery_type: 'BIG_LOTTO',
        lifecycle_status: 'DRAFT',
        data_status: 'HAS_HISTORY',
        source_kind: 'TEST',
        executable: true,
        available_target_count: 5,
        historical_data_count: null,
        historical_execution_count: null,
        training_status: 'UNKNOWN',
      }]),
    })

    const wrapper = await openBackfillPage()
    await flushPromises()

    expect(wrapper.text()).toContain('API未提供')
    wrapper.unmount()
  })

  it('AC5: clears results on run switch so Run A data is not attached to Run B, and late response from A is ignored', async () => {
    let resolveA: (res: Response) => void = () => {}
    const promiseA = new Promise<Response>((resolve) => {
      resolveA = resolve
    })

    const fetchMock = vi.fn<typeof fetch>().mockImplementation((input) => {
      const url = new URL(String(input), 'http://localhost')
      if (url.pathname === '/api/v1/historical-results/runs') {
        return Promise.resolve(apiResponse({ items: [], total_count: 0, limit: 50, offset: 0 }))
      }
      if (url.pathname === '/api/v1/replay-strategy-inventory') {
        return Promise.resolve(apiResponse(inventoryPage()))
      }
      if (url.pathname === '/api/v1/replay-backfill/strategies') {
        return Promise.resolve(apiResponse(strategyPage()))
      }
      if (url.pathname === '/api/v1/replay-backfill/coverage/summary') {
        return Promise.resolve(apiResponse({
          lottery_type: url.searchParams.get('lottery_type') ?? 'BIG_LOTTO',
          expected_strategy_count: coverage().expected_strategy_count,
          expected_target_count: coverage().expected_target_count,
          expected_cell_count: coverage().expected_cell_count,
          run_id: url.searchParams.get('run_id') ?? 'cov-default',
          selection_end_draw_id: 115000011,
          hidden_after_selection_count: 0,
        }))
      }
      if (url.pathname === '/api/v1/replay-backfill/coverage') {
        return Promise.resolve(apiResponse(coverage(url.searchParams.get('run_id') ?? 'cov-default')))
      }
      if (url.pathname === '/api/v1/replay-backfill/predictions') {
        const runId = url.searchParams.get('run_id')
        if (runId === 'RUN-A') {
          return promiseA
        }
        return Promise.resolve(apiResponse(predictionPage([], 0, null, runId)))
      }
      throw new Error(`Unexpected fetch: ${url}`)
    })
    vi.stubGlobal('fetch', fetchMock)

    const wrapper = await openBackfillPage()
    await wrapper.get('input[name="replay_run_id"]').setValue('RUN-A')
    await flushPromises()
    await wrapper.get('form').trigger('submit')

    // Switch to RUN-B before A responds
    await wrapper.get('input[name="replay_run_id"]').setValue('RUN-B')
    await flushPromises()

    // Results must be idle / cleared, not showing RUN-A
    expect(wrapper.get('[data-testid="backfill-run-scope"]').text()).toContain('RUN-B')
    expect(wrapper.get('[data-testid="backfill-confirmed-prediction-run"]').text()).not.toContain('RUN-A')

    // Now resolve late response A
    resolveA(apiResponse(predictionPage([], 999, null, 'RUN-A')))
    await flushPromises()

    // Response A must NOT have attached to RUN-B
    expect(wrapper.get('[data-testid="backfill-confirmed-prediction-run"]').text()).not.toContain('RUN-A')
    expect(wrapper.findAll('[data-testid="backfill-prediction-count"]')).toHaveLength(0) // not queried for B yet
    wrapper.unmount()
  })

  it('keeps rows identical to main with no exact overlay until an exact Run×version is selected and explicitly queried', async () => {
    const fetchMock = installDefaultApi({
      inventory: () => inventoryPage([
        strategy('strategy-unselected-a', 'NO_HISTORY'),
        strategy('strategy-unselected-b', 'HAS_HISTORY'),
      ]),
      strategies: (url) => {
        const runId = url.searchParams.get('run_id') || 'latest-run'
        return {
          ...strategyPage([
            strategy('strategy-unselected-a', 'NO_HISTORY', {
              history_run_id: runId,
              history_status: 'NO_HISTORY',
              history_counts: { saved_prediction_cell_count: 0 },
              available_target_count: 0,
            }),
            strategy('strategy-unselected-b', 'HAS_HISTORY', {
              history_run_id: runId,
              history_status: 'HAS_HISTORY',
              history_counts: { saved_prediction_cell_count: 4 },
            }),
          ]),
          history_scope: { runs: { BIG_LOTTO: { run_id: runId } } },
        }
      },
      strategyRuns: () => strategyRunsPage([strategyRun('run-select-only', 'strategy-unselected-a', 'v1')]),
    })

    const wrapper = await openBackfillPage()
    expect(wrapper.findAll('[data-testid="strategy-history-overlay"]')).toHaveLength(0)
    expect(wrapper.findAll('[data-testid="strategy-history-overlay-query"]')).toHaveLength(0)

    const rowCells = (rowIndex: number) =>
      wrapper.findAll('table')
        .find((t) => t.find('caption').text().startsWith('Strategy identities'))!
        .findAll('tbody tr')[rowIndex]!
        .findAll('td')
        .map((td) => td.text().trim())

    expect(rowCells(0)[3]).toContain('無歷史資料')
    expect(rowCells(0)[5]).toContain('已保存預測 0 筆')
    expect(rowCells(0)[5]).toContain('執行狀態期數：尚未計算')
    expect(rowCells(1)[3]).toContain('有歷史資料')
    expect(rowCells(1)[5]).toContain('已保存預測 4 筆')
    expect(rowCells(1)[5]).toContain('執行狀態期數：尚未計算')

    await wrapper.get('[data-testid="strategy-run-discovery-id"]').setValue('strategy-unselected-a')
    await wrapper.get('[data-testid="strategy-run-discovery-version"]').setValue('v1')
    await wrapper.get('[data-testid="strategy-run-discovery-submit"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="strategy-run-discovery-apply-run-select-only-v1"]').trigger('click')
    await flushPromises()

    // Applying Run×version does NOT automatically trigger /predictions
    const predictionCalls = fetchMock.mock.calls
      .map(([input]) => new URL(String(input), 'http://localhost'))
      .filter((url) => url.pathname === '/api/v1/replay-backfill/predictions')
    expect(predictionCalls).toHaveLength(0)

    // Only the selected row gets the exact overlay control; other rows stay untouched
    expect(wrapper.findAll('[data-testid="strategy-history-overlay"]')).toHaveLength(1)
    expect(wrapper.findAll('[data-testid="strategy-history-overlay-query"]')).toHaveLength(1)
    expect(wrapper.get('[data-testid="selected-exact-run-primary-count"]').text()).toContain('尚未查詢（筆數未知）')
    expect(wrapper.get('[data-testid="selected-exact-run-primary-count"]').text()).not.toContain('0')
    expect(wrapper.get('[data-testid="selected-exact-run-legacy-count"]').text()).toContain('次要資訊')
    expect(wrapper.get('[data-testid="selected-exact-run-legacy-count"]').text()).toContain('歷史資料 0 筆')
    expect(rowCells(1)[5]).toContain('已保存預測 4 筆')
    expect(rowCells(1)[5]).toContain('執行狀態期數：尚未計算')
    wrapper.unmount()
  })

  it('queries exact Run×version summary on explicit button click, shows loading, and clears/discards stale responses on Run or version switch', async () => {
    let resolveFirstRun!: (value: Response) => void
    let resolveSecondRun!: (value: Response) => void
    let resolveLateRun!: (value: Response) => void
    const firstPending = new Promise<Response>((resolve) => { resolveFirstRun = resolve })
    const secondPending = new Promise<Response>((resolve) => { resolveSecondRun = resolve })
    const latePending = new Promise<Response>((resolve) => { resolveLateRun = resolve })

    const fetchMock = installDefaultApi({
      inventory: () => inventoryPage([
        strategy('strategy-switch', 'HAS_HISTORY'),
        strategy('strategy-switch', 'HAS_HISTORY', { strategy_version: 'v2' }),
      ]),
      strategies: (url) => {
        const runId = url.searchParams.get('run_id') || 'latest-run'
        return {
          ...strategyPage([
            strategy('strategy-switch', 'HAS_HISTORY', {
              history_run_id: runId,
              history_status: 'HAS_HISTORY',
              history_counts: { saved_prediction_cell_count: 5 },
            }),
            strategy('strategy-switch', 'HAS_HISTORY', {
              strategy_version: 'v2',
              history_run_id: runId,
              history_status: 'HAS_HISTORY',
              history_counts: { saved_prediction_cell_count: 9 },
            }),
          ]),
          history_scope: { runs: { BIG_LOTTO: { run_id: runId } } },
        }
      },
      coverage: (url) => coverage(url.searchParams.get('run_id')),
      strategyRuns: (url) => {
        const version = url.searchParams.get('strategy_version') || 'v1'
        if (version === 'v2') return strategyRunsPage([strategyRun('run-b', 'strategy-switch', 'v2')])
        return strategyRunsPage([
          strategyRun('run-a', 'strategy-switch', 'v1'),
          strategyRun('run-late', 'strategy-switch', 'v1'),
        ])
      },
      predictions: (url) => {
        const runId = url.searchParams.get('run_id')
        if (runId === 'run-a') return firstPending
        if (runId === 'run-b') return secondPending
        return latePending
      },
    })

    const wrapper = await openBackfillPage()
    const searchRun = async (version: string) => {
      await wrapper.get('[data-testid="strategy-run-discovery-id"]').setValue('strategy-switch')
      await wrapper.get('[data-testid="strategy-run-discovery-version"]').setValue(version)
      await wrapper.get('[data-testid="strategy-run-discovery-submit"]').trigger('click')
      await flushPromises()
    }
    const applyRun = async (runId: string, version: string) => {
      await wrapper.get(`[data-testid="strategy-run-discovery-apply-${runId}-${version}"]`).trigger('click')
      await flushPromises()
    }
    const strategyRow = (version: string) => wrapper.findAll('table')
      .find((t) => t.find('caption').text().startsWith('Strategy identities'))!
      .findAll('tbody tr')
      .find((row) => row.text().includes('strategy-switch') && row.text().includes(version))!
    const historyCell = (version: string) => strategyRow(version).find('[data-testid="strategy-history-overlay"]')

    await searchRun('v1')
    await applyRun('run-a', 'v1')
    await wrapper.get('[data-testid="strategy-history-overlay-query"]').trigger('click')
    expect(historyCell('v1').text()).toContain('查詢中…')
    expect(strategyRow('v1').get('[data-testid="selected-exact-run-primary-count"]').text()).toContain('載入中（筆數未知）')
    expect(strategyRow('v1').get('[data-testid="selected-exact-run-primary-count"]').text()).not.toContain('0')
    resolveFirstRun(apiResponse(predictionPage([syntheticReadbackPrediction('strategy-switch', 'v1', 'run-a', 'UNKNOWN')], 2037, null, 'run-a')))
    await flushPromises()
    expect(strategyRow('v1').get('[data-testid="selected-exact-run-primary-count"]').text()).toContain('API total：2,037')
    expect(strategyRow('v1').get('[data-testid="selected-exact-run-primary-provenance"]').text()).toContain('來源標記（API 回傳樣本）：UNKNOWN')
    expect(strategyRow('v1').get('[data-testid="selected-exact-run-legacy-count"]').text()).toContain('歷史資料 0 筆')
    expect(strategyRow('v1').get('[data-testid="selected-exact-run-legacy-count"]').text()).toContain('次要資訊')
    expect(historyCell('v2').exists()).toBe(false)

    // Switch to (run-b, v2): clears v1 count immediately and does not leak to v2
    await searchRun('v2')
    await applyRun('run-b', 'v2')
    expect(historyCell('v1').exists()).toBe(false)
    expect(historyCell('v2').text()).toContain('尚未查詢 exact predictions 摘要')
    expect(strategyRow('v2').get('[data-testid="selected-exact-run-primary-count"]').text()).toContain('尚未查詢（筆數未知）')
    expect(strategyRow('v2').get('[data-testid="selected-exact-run-primary-count"]').text()).not.toContain('2,037')

    await wrapper.get('[data-testid="strategy-history-overlay-query"]').trigger('click')
    expect(historyCell('v2').text()).toContain('查詢中…')
    expect(strategyRow('v2').get('[data-testid="selected-exact-run-primary-count"]').text()).toContain('載入中（筆數未知）')
    resolveSecondRun(apiResponse(predictionPage([syntheticReadbackPrediction('strategy-switch', 'v2', 'run-b', 'UNVERIFIED')], 9, null, 'run-b')))
    await flushPromises()
    expect(strategyRow('v2').get('[data-testid="selected-exact-run-primary-count"]').text()).toContain('API total：9')
    expect(strategyRow('v2').get('[data-testid="selected-exact-run-primary-provenance"]').text()).toContain('來源標記（API 回傳樣本）：UNVERIFIED')
    expect(strategyRow('v2').get('[data-testid="selected-exact-run-primary-provenance"]').text()).toBe('來源標記（API 回傳樣本）：UNVERIFIED')

    // Start a request for run-late, then switch Run before it completes; late response must be ignored
    await searchRun('v1')
    await applyRun('run-late', 'v1')
    await wrapper.get('[data-testid="strategy-history-overlay-query"]').trigger('click')
    expect(historyCell('v1').text()).toContain('查詢中…')
    await wrapper.get('input[name="replay_run_id"]').setValue('run-other')
    await flushPromises()
    resolveLateRun(apiResponse(predictionPage([syntheticReadbackPrediction('strategy-switch', 'v1', 'run-late', 'VERIFIED')], 77, null, 'run-late')))
    await flushPromises()
    expect(wrapper.text()).not.toContain('API total: 77')

    const predictionUrls = fetchMock.mock.calls
      .map(([input]) => new URL(String(input), 'http://localhost'))
      .filter((url) => url.pathname === '/api/v1/replay-backfill/predictions')
    expect(predictionUrls).toHaveLength(3)
    expect(Object.fromEntries(predictionUrls[0]!.searchParams)).toEqual({
      lottery_type: 'BIG_LOTTO',
      period: 'ALL',
      limit: '1',
      run_id: 'run-a',
      strategy_id: 'strategy-switch',
      strategy_version: 'v1',
    })
    wrapper.unmount()
  })

  it('displays contradictions side-by-side without hiding either side when exact predictions disagree with inventory/catalog status', async () => {
    const runOverlayScenario = async (options: {
      inventoryStatus: string
      catalogStatus: string
      historyStatus?: string
      savedCount?: number
      availableTargetCount: number
      predictionsTotal: number
      provenance: 'VERIFIED' | 'UNKNOWN' | 'UNVERIFIED'
    }) => {
      installDefaultApi({
        inventory: () => inventoryPage([strategy('strategy-conflict', options.inventoryStatus)]),
        strategies: (url) => {
          const runId = url.searchParams.get('run_id') || 'latest-run'
          return {
            ...strategyPage([strategy('strategy-conflict', options.catalogStatus, {
              available_target_count: options.availableTargetCount,
              ...(options.historyStatus ? {
                history_run_id: runId,
                history_status: options.historyStatus,
                history_counts: {
                  persisted_cell_count: options.savedCount ?? 0,
                  saved_prediction_cell_count: options.savedCount ?? 0,
                  execution_status_counts: { COMPLETE: options.savedCount ?? 0 },
                },
              } : {}),
            })]),
            history_scope: { runs: { BIG_LOTTO: { run_id: runId } } },
          }
        },
        strategyRuns: () => strategyRunsPage([strategyRun('run-conflict', 'strategy-conflict', 'v1')]),
        predictions: () => predictionPage(
          options.predictionsTotal > 0
            ? [syntheticReadbackPrediction('strategy-conflict', 'v1', 'run-conflict', options.provenance)]
            : [],
          options.predictionsTotal,
          options.predictionsTotal > 1 ? 'cursor-1' : null,
          'run-conflict',
        ),
      })
      const wrapper = await openBackfillPage()
      await wrapper.get('[data-testid="strategy-run-discovery-id"]').setValue('strategy-conflict')
      await wrapper.get('[data-testid="strategy-run-discovery-version"]').setValue('v1')
      await wrapper.get('[data-testid="strategy-run-discovery-submit"]').trigger('click')
      await flushPromises()
      await wrapper.get('[data-testid="strategy-run-discovery-apply-run-conflict-v1"]').trigger('click')
      await flushPromises()
      await wrapper.get('[data-testid="strategy-history-overlay-query"]').trigger('click')
      await flushPromises()
      return wrapper
    }

    // Case 1: Existing says NO_HISTORY / 0 saved predictions, exact API has 412 (UNKNOWN)
    const noHistoryConflict = await runOverlayScenario({
      inventoryStatus: 'NO_HISTORY',
      catalogStatus: 'NO_HISTORY',
      historyStatus: 'NO_HISTORY',
      savedCount: 0,
      availableTargetCount: 0,
      predictionsTotal: 412,
      provenance: 'UNKNOWN',
    })
    const row1 = noHistoryConflict.findAll('table')
      .find((t) => t.find('caption').text().startsWith('Strategy identities'))!
      .find('tbody tr')
    expect(row1.text()).toContain('本 Run 無歷史資料')
    expect(row1.text()).toContain('已保存預測 0 筆')
    expect(row1.get('[data-testid="selected-exact-run-primary-count"]').text()).toContain('API total：412')
    expect(row1.get('[data-testid="selected-exact-run-primary-provenance"]').text()).toContain('來源標記（API 回傳樣本）：UNKNOWN')
    expect(row1.get('[data-testid="strategy-history-contradiction"]').text()).toContain('狀態矛盾')
    noHistoryConflict.unmount()

    // Case 2: Existing says HAS_HISTORY / 7 saved predictions, exact API returns 0
    const reverseConflict = await runOverlayScenario({
      inventoryStatus: 'HAS_HISTORY',
      catalogStatus: 'HAS_HISTORY',
      historyStatus: 'HAS_HISTORY',
      savedCount: 7,
      availableTargetCount: 7,
      predictionsTotal: 0,
      provenance: 'VERIFIED',
    })
    const row2 = reverseConflict.findAll('table')
      .find((t) => t.find('caption').text().startsWith('Strategy identities'))!
      .find('tbody tr')
    expect(row2.text()).toContain('已保存預測 7 筆')
    expect(row2.get('[data-testid="selected-exact-run-primary-count"]').text()).toContain('API total：0')
    expect(row2.get('[data-testid="strategy-history-contradiction"]').text()).toContain('狀態矛盾')
    reverseConflict.unmount()

    // Case 3: Consistent HAS_HISTORY / 5 saved predictions and exact API total 5 -> no contradiction
    const consistent = await runOverlayScenario({
      inventoryStatus: 'HAS_HISTORY',
      catalogStatus: 'HAS_HISTORY',
      historyStatus: 'HAS_HISTORY',
      savedCount: 5,
      availableTargetCount: 5,
      predictionsTotal: 5,
      provenance: 'UNVERIFIED',
    })
    const row3 = consistent.findAll('table')
      .find((t) => t.find('caption').text().startsWith('Strategy identities'))!
      .find('tbody tr')
    expect(row3.text()).toContain('已保存預測 5 筆')
    expect(row3.text()).toContain('執行狀態期數：有票 5 期')
    expect(row3.get('[data-testid="selected-exact-run-primary-count"]').text()).toContain('API total：5')
    expect(row3.get('[data-testid="selected-exact-run-primary-provenance"]').text()).toContain('來源標記（API 回傳樣本）：UNVERIFIED')
    expect(row3.find('[data-testid="strategy-history-contradiction"]').exists()).toBe(false)
    consistent.unmount()
  })

  it('distinguishes empty success from HTTP errors, run mismatches, and inconsistent responses without showing NO_HISTORY or 0', async () => {
    const queryOverlay = async (predictions: (url: URL) => unknown, predictionStatus = 200) => {
      installDefaultApi({
        inventory: () => inventoryPage([strategy('strategy-err', 'NO_HISTORY')]),
        strategies: (url) => ({
          ...strategyPage([strategy('strategy-err', 'NO_HISTORY')]),
          history_scope: { runs: { BIG_LOTTO: { run_id: url.searchParams.get('run_id') || 'latest-run' } } },
        }),
        strategyRuns: () => strategyRunsPage([strategyRun('run-expected', 'strategy-err', 'v1')]),
        predictions,
        predictionStatus,
      })
      const wrapper = await openBackfillPage()
      await wrapper.get('[data-testid="strategy-run-discovery-id"]').setValue('strategy-err')
      await wrapper.get('[data-testid="strategy-run-discovery-version"]').setValue('v1')
      await wrapper.get('[data-testid="strategy-run-discovery-submit"]').trigger('click')
      await flushPromises()
      await wrapper.get('[data-testid="strategy-run-discovery-apply-run-expected-v1"]').trigger('click')
      await flushPromises()
      await wrapper.get('[data-testid="strategy-history-overlay-query"]').trigger('click')
      await flushPromises()
      return wrapper
    }

    // 1. Valid empty response
    const emptyWrapper = await queryOverlay(() => predictionPage([], 0, null, 'run-expected'))
    const emptyCell = emptyWrapper.get('[data-testid="strategy-history-overlay"]')
    const emptyRow = emptyWrapper.findAll('table')
      .find((t) => t.find('caption').text().startsWith('Strategy identities'))!
      .findAll('tbody tr')[0]!
    expect(emptyCell.text()).toContain('查詢成功，這個 Run×版本沒有歷史列')
    expect(emptyRow.get('[data-testid="selected-exact-run-primary-count"]').text()).toContain('API total：0')
    expect(emptyRow.get('[data-testid="selected-exact-run-primary-provenance"]').text()).toContain('API未提供（空結果）')
    expect(emptyCell.text()).not.toContain('查詢失敗')
    emptyWrapper.unmount()

    // A missing total is an error, never a successful empty result.
    const missingTotalWrapper = await queryOverlay(() => ({
      run_id: 'run-expected',
      items: [],
      next_cursor: null,
    }))
    const missingTotalCell = missingTotalWrapper.get('[data-testid="strategy-history-overlay"]')
    const missingTotalCount = missingTotalWrapper.get('[data-testid="selected-exact-run-primary-count"]')
    expect(missingTotalCell.text()).toContain('查詢失敗；歷史狀態未知')
    expect(missingTotalCount.text()).toContain('未知（查詢失敗）')
    expect(missingTotalCount.text()).not.toContain('0')
    missingTotalWrapper.unmount()

    // 2. HTTP 422 INVALID_QUERY
    const error422Wrapper = await queryOverlay(() => ({ error_code: 'INVALID_QUERY', message: 'Invalid query' }), 422)
    const error422Cell = error422Wrapper.get('[data-testid="strategy-history-overlay"]')
    expect(error422Cell.text()).toContain('查詢失敗；歷史狀態未知')
    expect(error422Cell.text()).toContain('HTTP 422 · INVALID_QUERY')
    expect(error422Cell.text()).not.toContain('API total: 0')
    expect(error422Cell.text()).not.toContain('0 筆')
    expect(error422Cell.text()).not.toContain('NO_HISTORY')
    expect(error422Wrapper.get('[data-testid="selected-exact-run-primary-count"]').text()).toContain('未知（查詢失敗）')
    expect(error422Wrapper.get('[data-testid="selected-exact-run-primary-count"]').text()).not.toContain('0')
    error422Wrapper.unmount()

    // 3. Response run_id null when run-expected was requested
    const nullRunWrapper = await queryOverlay(() => predictionPage([], 0, null, null))
    const nullRunCell = nullRunWrapper.get('[data-testid="strategy-history-overlay"]')
    expect(nullRunCell.text()).toContain('查詢失敗；歷史狀態未知')
    expect(nullRunCell.text()).toContain('Predictions API did not confirm the selected Run')
    expect(nullRunCell.text()).not.toContain('API total: 0')
    expect(nullRunWrapper.get('[data-testid="selected-exact-run-primary-count"]').text()).toContain('未知（查詢失敗）')
    expect(nullRunWrapper.get('[data-testid="selected-exact-run-primary-count"]').text()).not.toContain('0')
    nullRunWrapper.unmount()

    // A row for another version cannot supply the selected version's count.
    const wrongVersionWrapper = await queryOverlay(() => predictionPage([
      syntheticReadbackPrediction('strategy-err', 'v2', 'run-expected', 'VERIFIED'),
    ], 1, null, 'run-expected'))
    const wrongVersionCell = wrongVersionWrapper.get('[data-testid="strategy-history-overlay"]')
    const wrongVersionCount = wrongVersionWrapper.get('[data-testid="selected-exact-run-primary-count"]')
    expect(wrongVersionCell.text()).toContain('查詢失敗；歷史狀態未知')
    expect(wrongVersionCount.text()).toContain('未知（查詢失敗）')
    expect(wrongVersionCount.text()).not.toContain('1')
    wrongVersionWrapper.unmount()

    // 4. Inconsistent response (total_count > 0 with empty items)
    const inconsistentWrapper = await queryOverlay(() => predictionPage([], 10, null, 'run-expected'))
    const inconsistentCell = inconsistentWrapper.get('[data-testid="strategy-history-overlay"]')
    expect(inconsistentCell.text()).toContain('查詢失敗；歷史狀態未知')
    expect(inconsistentCell.text()).toContain('inconsistent exact Run×version summary')
    expect(inconsistentCell.text()).not.toContain('API total: 0')
    expect(inconsistentWrapper.get('[data-testid="selected-exact-run-primary-count"]').text()).toContain('未知（查詢失敗）')
    inconsistentWrapper.unmount()
  })

  it('keeps execution_capability=UNAVAILABLE separate from exact Run×version history with real response shape and handles off-page fallback', async () => {
    const decoyRows = Array.from({ length: 100 }, (_, idx) =>
      strategy(`synthetic-decoy-${String(idx).padStart(3, '0')}`, 'NO_HISTORY'),
    )
    const targetInventoryItem = {
      lottery_type: 'BIG_LOTTO',
      strategy_id: 'strategy-unavailable-exec',
      display_name: 'Unavailable Exec Synthetic',
      strategy_version: 'v1',
      source_kind: 'TEST_FIXTURE',
      source_locator: 'fixture:strategy-unavailable-exec',
      lifecycle_status: 'ONLINE',
      replay_data_status: 'NO_HISTORY',
      execution_capability: 'UNAVAILABLE',
      reconstructable: null,
      wrapper_callable: false,
      backfill_native_binding: false,
      backfill_runnable: false,
      execution_block_reason: 'No runtime executor',
      reconstruction_reason: '',
      from_inventory: true,
      historical_data_count: 0,
      historical_execution_count: 0,
    }

    installDefaultApi({
      inventory: () => ({
        lottery_type: 'BIG_LOTTO',
        strategy_count: 101,
        strategies: [
          ...inventoryPage(decoyRows).strategies,
          targetInventoryItem,
        ],
      }),
      strategies: () => strategyPage([], 0),
      strategyRuns: () => strategyRunsPage([strategyRun('run-real-shape', 'strategy-unavailable-exec', 'v1')]),
      predictions: () => predictionPage(
        [syntheticReadbackPrediction('strategy-unavailable-exec', 'v1', 'run-real-shape', 'VERIFIED')],
        1234,
        'cursor-real-shape-1',
        'run-real-shape',
      ),
    })

    const wrapper = await openBackfillPage()
    await wrapper.get('[data-testid="strategy-run-discovery-id"]').setValue('strategy-unavailable-exec')
    await wrapper.get('[data-testid="strategy-run-discovery-version"]').setValue('v1')
    await wrapper.get('[data-testid="strategy-run-discovery-submit"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="strategy-run-discovery-apply-run-real-shape-v1"]').trigger('click')
    await flushPromises()

    // Target row is #101 (beyond first 100 visible rows), so fallback panel allows querying
    const fallback = wrapper.get('[data-testid="selected-run-history-overlay-fallback"]')
    await fallback.get('[data-testid="strategy-history-overlay-query"]').trigger('click')
    await flushPromises()
    expect(fallback.text()).toContain('API total: 1,234')
    expect(fallback.text()).toContain('來源標記：VERIFIED')
    expect(fallback.find('[data-testid="strategy-history-contradiction"]').exists()).toBe(false)

    // Load more strategies to bring row #101 into table; overlay moves into row cell without duplicating button
    await wrapper.findAll('button').find((b) => b.text().trim() === 'Load more strategies')!.trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="selected-run-history-overlay-fallback"]').exists()).toBe(false)
    expect(wrapper.findAll('[data-testid="strategy-history-overlay-query"]')).toHaveLength(1)

    const targetRow = wrapper.findAll('table')
      .find((t) => t.find('caption').text().startsWith('Strategy identities'))!
      .findAll('tbody tr')
      .find((row) => row.text().includes('strategy-unavailable-exec'))!
    expect(targetRow.text()).toContain('目前沒有可用 Replay 執行器')
    const overlayCell = targetRow.get('[data-testid="strategy-history-overlay"]')
    expect(overlayCell.text()).toContain('已取得這個 Run×版本的歷史')
    expect(targetRow.get('[data-testid="selected-exact-run-primary-count"]').text()).toContain('API total：1,234')
    expect(targetRow.get('[data-testid="selected-exact-run-primary-provenance"]').text()).toContain('來源標記（API 回傳樣本）：VERIFIED')
    expect(overlayCell.find('[data-testid="strategy-history-contradiction"]').exists()).toBe(false)
    wrapper.unmount()
  })
})

describe('Replay history status counts on the page', () => {
  async function openOverlay(options: {
    historyStatus: string
    persisted: number | null
    saved: number | null
    statusCounts: Record<string, number> | null
    total: number
  }) {
    installDefaultApi({
      inventory: () => inventoryPage([strategy('strategy-counts', 'HAS_HISTORY')]),
      strategies: (url) => {
        const runId = url.searchParams.get('run_id') || 'latest-run'
        return {
          ...strategyPage([strategy('strategy-counts', 'HAS_HISTORY', {
            history_run_id: runId,
            history_status: options.historyStatus,
            history_counts: {
              persisted_cell_count: options.persisted,
              saved_prediction_cell_count: options.saved,
              execution_status_counts: options.statusCounts,
            },
          })]),
          history_scope: { runs: { BIG_LOTTO: { run_id: runId } } },
        }
      },
      strategyRuns: () => strategyRunsPage([strategyRun('run-counts', 'strategy-counts', 'v1')]),
      predictions: () => predictionPage(
        options.total > 0
          ? [syntheticReadbackPrediction('strategy-counts', 'v1', 'run-counts', 'VERIFIED')]
          : [],
        options.total,
        options.total > 1 ? 'cursor-1' : null,
        'run-counts',
      ),
    })
    const wrapper = await openBackfillPage()
    await wrapper.get('[data-testid="strategy-run-discovery-id"]').setValue('strategy-counts')
    await wrapper.get('[data-testid="strategy-run-discovery-version"]').setValue('v1')
    await wrapper.get('[data-testid="strategy-run-discovery-submit"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="strategy-run-discovery-apply-run-counts-v1"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="strategy-history-overlay-query"]').trigger('click')
    await flushPromises()
    const row = wrapper.findAll('table')
      .find((t) => t.find('caption').text().startsWith('Strategy identities'))!
      .find('tbody tr')
    return { wrapper, row }
  }

  it('shows failed and warm-up periods as counts, not as a contradiction', async () => {
    const { wrapper, row } = await openOverlay({
      historyStatus: 'HAS_HISTORY',
      persisted: 2093,
      saved: 1935,
      statusCounts: { COMPLETE: 1935, FAILED: 108, NOT_ELIGIBLE: 50 },
      total: 2192,
    })
    expect(row.text()).toContain('執行狀態期數：有票 1,935 期、執行失敗 108 期、未符合執行條件 50 期')
    expect(row.find('[data-testid="strategy-history-contradiction"]').exists()).toBe(false)
    expect(row.get('[data-testid="strategy-history-unlisted-periods"]').text()).toBe('另有 99 期不在清單統計範圍。')
    wrapper.unmount()
  })

  it.each([
    ['saved count exceeds API total', 'HAS_HISTORY', 5, 5, { COMPLETE: 5 }, 4],
    ['API total is zero while history exists', 'HAS_HISTORY', 1, 1, { COMPLETE: 1 }, 0],
    ['list says no history', 'NO_HISTORY', 0, 0, {}, 3],
    ['list says the version is not in the Run', 'NOT_SELECTED_IN_RUN', 0, 0, {}, 3],
    ['status counts differ from persisted count', 'HAS_HISTORY', 3, 2, { COMPLETE: 2 }, 3],
  ])('keeps the banner for a real contradiction: %s', async (_name, historyStatus, persisted, saved, statusCounts, total) => {
    const { wrapper, row } = await openOverlay({ historyStatus, persisted, saved, statusCounts, total })
    expect(row.get('[data-testid="strategy-history-contradiction"]').text()).toContain('狀態矛盾')
    wrapper.unmount()
  })

  it('shows 尚未計算 and no banner when the counts are missing', async () => {
    const { wrapper, row } = await openOverlay({
      historyStatus: 'HAS_HISTORY', persisted: null, saved: null, statusCounts: null, total: 4,
    })
    expect(row.text()).toContain('執行狀態期數：尚未計算')
    expect(row.find('[data-testid="strategy-history-contradiction"]').exists()).toBe(false)
    expect(row.find('[data-testid="strategy-history-unlisted-periods"]').exists()).toBe(false)
    wrapper.unmount()
  })
})
