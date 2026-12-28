// @vitest-environment jsdom
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'

import OfficialRankingPanel from '../src/features/ranking-matrix/OfficialRankingPanel.vue'
import {
  fetchOfficialRanking,
  type OfficialRankingRunDiagnostic,
  type OfficialRankingResponse,
} from '../src/api/rankingMatrix'

vi.mock('../src/api/layoutWinProbability', () => ({
  queryLayoutDecisionTable: vi.fn(async (lottery: string) => ({
    lottery,
    win_definition: 'ANY_PRIZE',
    rows: Array.from({ length: 20 }, (_, index) => ({ ticket_count: index + 1, best_known_value: 0.5 })),
  })),
}))

function response(
  item: Record<string, unknown>,
  runDiagnostics: OfficialRankingRunDiagnostic[] = [],
): OfficialRankingResponse {
  return {
    lottery_type: 'BIG_LOTTO',
    window: 'RECENT_300',
    baseline_policy: 'UNIFORM_IID_LEGAL_TICKETS_WITH_REPLACEMENT',
    items: [item as OfficialRankingResponse['items'][number]],
    run_diagnostics: runDiagnostics,
  }
}

const failedItem = {
  strategy_id: 'failed-strategy',
  strategy_name: 'Failed Strategy',
  registered: true,
  strategy_version: 'v1',
  source_parity: {
    conclusion: 'NOT_CHECKED',
    compared_periods: null,
    different_periods: null,
    repaired_strategy_id: null,
    repaired_strategy_enabled: null,
  },
  execution_version: 'e1',
  dataset_identity: 'd1',
  run_id: 'r1',
  scope_status: 'MANIFEST' as const,
  missing_target_evidence: 0,
  conflicting_target_evidence: 0,
  ticket_count: 1,
  target_ids: ['1', '2', '3', '4', '5'],
  start_date: '2026-01-01',
  end_date: '2026-01-01',
  successes: 0,
  evaluated: 0,
  missing: 2,
  unknown: 1,
  rate: null,
  baseline: null,
  delta: null,
  unknown_reason: 'UNKNOWN cells: 1; FAILED cells: 1; NOT_ELIGIBLE cells: 1',
  rank: null,
  failed_count: 1,
  not_eligible_count: 1,
}

afterEach(() => vi.restoreAllMocks())

describe('official ranking status counts', () => {
  it('shows legacy rows without source parity as unchecked', async () => {
    const legacyItem: Record<string, unknown> = { ...failedItem }
    delete legacyItem.source_parity
    vi.spyOn(globalThis, 'fetch').mockResolvedValue({
      ok: true,
      json: async () => response(legacyItem),
    } as Response)

    const wrapper = mount(OfficialRankingPanel)
    await flushPromises()
    expect(wrapper.get('[data-testid="source-parity-status"]').text()).toBe('尚未核對')
    const historyHref = wrapper.get('a[href*="replay-history"]').attributes('href') ?? ''
    expect(new URL(historyHref, 'http://localhost').searchParams.get('replay_source_parity')).toBe('NOT_CHECKED')
  })

  it('defaults missing additive counts from older responses to zero', async () => {
    const olderItem: Record<string, unknown> = { ...failedItem }
    delete olderItem.failed_count
    delete olderItem.not_eligible_count
    const olderResponse = response(olderItem)
    delete olderResponse.run_diagnostics
    vi.spyOn(globalThis, 'fetch').mockResolvedValue({
      ok: true,
      json: async () => olderResponse,
    } as Response)

    const result = await fetchOfficialRanking('BIG_LOTTO', 'RECENT_300')
    expect(result.items[0]?.failed_count).toBe(0)
    expect(result.items[0]?.not_eligible_count).toBe(0)
    expect(result.run_diagnostics).toEqual([])
  })

  it('shows failed and not-eligible counts and their reason', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue({
      ok: true,
      json: async () => response(failedItem),
    } as Response)

    const wrapper = mount(OfficialRankingPanel)
    await flushPromises()
    const cells = wrapper.find('tbody tr').findAll('td')
    expect(cells[9]?.text()).toBe('2')
    expect(cells[10]?.text()).toBe('1')
    expect(cells[11]?.text()).toBe('1')
    expect(cells[12]?.text()).toBe('1')
    expect(cells[24]?.text()).toContain('FAILED')
    expect(cells[24]?.text()).toContain('NOT_ELIGIBLE')
  })

  it('shows an invalid-manifest run diagnostic without a strategy identity', async () => {
    const diagnostic: OfficialRankingRunDiagnostic = {
      kind: 'INVALID_MANIFEST_NO_STRATEGY_IDENTITY',
      run_id: 'run-without-strategies',
      matrix_reason: 'invalid_manifest_strategies; expected_cells_mismatch',
      successes: 0,
      evaluated: 0,
      denominator: 0,
      rate: null,
      baseline: null,
      delta: null,
      rank: null,
    }
    vi.spyOn(globalThis, 'fetch').mockResolvedValue({
      ok: true,
      json: async () => response(failedItem, [diagnostic]),
    } as Response)

    const wrapper = mount(OfficialRankingPanel)
    await flushPromises()
    const text = wrapper.get('[data-testid="ranking-run-diagnostics"]').text()
    expect(text).toContain('run-without-strategies')
    expect(text).toContain('invalid_manifest_strategies; expected_cells_mismatch')
    expect(text).toContain('分母皆為 0')
  })

  it('marks source differences, keeps original ranks, and filters without renumbering', async () => {
    const differentItem = {
      ...failedItem,
      strategy_id: 'wrong-strategy',
      strategy_name: 'Wrong Strategy',
      comparison_rank: 2,
      comparison_group_id: 'group-a',
      comparison_group_size: 3,
      source_parity: {
        conclusion: 'DIFFERENT',
        compared_periods: 100,
        different_periods: 7,
        repaired_strategy_id: 'fixed-strategy',
        repaired_strategy_enabled: true,
      },
    }
    const repairedItem = {
      ...failedItem,
      strategy_id: 'fixed-strategy',
      strategy_name: 'Fixed Strategy',
      comparison_rank: 1,
      comparison_group_id: 'group-a',
      comparison_group_size: 3,
    }
    const payload = response(differentItem)
    payload.items.push(repairedItem as OfficialRankingResponse['items'][number])
    vi.spyOn(globalThis, 'fetch').mockResolvedValue({ ok: true, json: async () => payload } as Response)

    const wrapper = mount(OfficialRankingPanel)
    await flushPromises()
    expect(wrapper.get('[data-testid="source-parity-different"]').text()).toContain('不同票：7 期')
    expect(wrapper.get('[data-testid="source-parity-repair-link"]').exists()).toBe(true)

    await wrapper.get('[data-testid="show-only-no-source-difference"]').setValue(true)
    expect(wrapper.findAll('[data-testid="source-parity-different"]')).toHaveLength(0)
    expect(wrapper.findAll('[data-testid="comparison-rank"]')).toHaveLength(1)
    expect(wrapper.get('[data-testid="comparison-rank"]').text()).toContain('第 1 名')

    await wrapper.get('[data-testid="show-only-no-source-difference"]').setValue(false)
    expect(wrapper.get('[data-testid="source-parity-different"]').exists()).toBe(true)
    expect(wrapper.findAll('[data-testid="comparison-rank"]')[0]?.text()).toContain('第 1 名')
  })

  it('carries the parity marker into replay history and opens an enabled repair row', async () => {
    const differentItem = {
      ...failedItem,
      strategy_id: 'wrong-strategy',
      comparison_rank: 2,
      comparison_group_id: 'group-a',
      comparison_group_size: 2,
      source_parity: {
        conclusion: 'DIFFERENT',
        compared_periods: 100,
        different_periods: 7,
        repaired_strategy_id: 'fixed-strategy',
        repaired_strategy_enabled: true,
      },
    }
    const repairedItem = {
      ...failedItem,
      strategy_id: 'fixed-strategy',
      comparison_rank: 1,
      comparison_group_id: 'group-a',
      comparison_group_size: 2,
    }
    const payload = response(differentItem)
    payload.items.push(repairedItem as OfficialRankingResponse['items'][number])
    vi.spyOn(globalThis, 'fetch').mockResolvedValue({ ok: true, json: async () => payload } as Response)
    const scrollTo = vi.fn()
    HTMLElement.prototype.scrollIntoView = scrollTo

    const wrapper = mount(OfficialRankingPanel)
    await flushPromises()
    const historyHref = wrapper.get(
      '[data-ranking-row][data-strategy-id="wrong-strategy"] a[href*="replay-history"]',
    ).attributes('href') ?? ''
    const historyUrl = new URL(historyHref, 'http://localhost')
    expect(historyUrl.searchParams.get('replay_source_parity')).toBe('DIFFERENT')
    expect(historyUrl.searchParams.get('replay_source_different_periods')).toBe('7')

    await wrapper.get('[data-testid="ranking-search"]').setValue('wrong-strategy')
    await wrapper.get('[data-testid="source-parity-repair-link"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="ranking-search"]').element).toHaveProperty('value', '')
    expect(wrapper.find('[data-ranking-row][data-strategy-id="fixed-strategy"]').exists()).toBe(true)
    expect(scrollTo).toHaveBeenCalled()
  })
})
