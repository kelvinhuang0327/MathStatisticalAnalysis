// @vitest-environment jsdom

import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Component } from 'vue'

import {
  B649_RESEARCH_DISCLAIMER,
  fetchB649ExactNativeRecords,
  fetchB649MultiTicketSummary,
} from '../src/api/b649MultiTicketRecords'
import { fetchMultiTicketMatrix, fetchRankingData } from '../src/api/rankingMatrix'
import B649MultiTicketRecordsPage from '../src/features/b649-multi-ticket-records/B649MultiTicketRecordsPage.vue'
import B649OwnerRankingPage from '../src/features/b649-owner-ranking/B649OwnerRankingPage.vue'
import B649ReplayPage from '../src/features/b649-replay/B649ReplayPage.vue'
import BestReplayPage from '../src/features/best-replay/BestReplayPage.vue'
import RankingMatrixPage from '../src/features/ranking-matrix/RankingMatrixPage.vue'
import ReplayOverviewPage from '../src/features/replay-overview/ReplayOverviewPage.vue'
import FullStrategyBacktestArchive from '../src/features/strategy-forecast-research/FullStrategyBacktestArchive.vue'
import StrategyForecastResearchPage from '../src/features/strategy-forecast-research/StrategyForecastResearchPage.vue'

const SELECTION_END = '115000011'
const NOTICE = `大樂透成績只顯示到挑選期終點（第 ${SELECTION_END} 期）`

/** What the two routes return while every packaged total reaches past the selection end. */
function withheldResponse(url: URL): unknown {
  const query = url.searchParams
  const page = {
    items: [],
    total: 0,
    limit: Number(query.get('limit') ?? 50),
    offset: Number(query.get('offset') ?? 0),
    window: query.get('window'),
    research_disclaimer: B649_RESEARCH_DISCLAIMER,
    selection_end_draw_id: SELECTION_END,
    hidden_record_count: 221,
  }
  if (url.pathname.endsWith('/b649-multi-ticket-records/summary')) {
    return {
      progress: {
        total_strategy_count: 221,
        reproduced_count: 135,
        backtested_count: 135,
        closed_count: 74,
        duplicate_alias_count: 12,
        owner_decision_required_count: 0,
        uncompleted_count: 0,
      },
      prefix_counts: [5, 10, 15, 20],
      windows: ['FULL', 'RECENT_750', 'RECENT_300', 'RECENT_50'],
      success_criteria: [
        'M3_PLUS',
        'M4_PLUS',
        'M5_PLUS',
        'M6',
        'M2_PLUS_SPECIAL',
        'M3_PLUS_SPECIAL',
        'M4_PLUS_SPECIAL',
        'M5_PLUS_SPECIAL',
      ],
      method_families: ['frequency', 'unknown'],
      reproduction_statuses: ['BACKTESTED', 'CLOSED_UNEXECUTABLE', 'DUPLICATE_ALIAS'],
      catalog_sha256: 'c'.repeat(64),
      records_available: false,
      projection_sha256: null,
      source_report_count: null,
      metrics_available_strategy_count: null,
      metrics_unavailable_strategy_count: null,
      primary_ranking_criterion: 'OFFICIAL_ANY_PRIZE',
      research_disclaimer: B649_RESEARCH_DISCLAIMER,
      selection_end_draw_id: SELECTION_END,
      hidden_record_count: 28288,
    }
  }
  if (url.pathname.endsWith('/b649-multi-ticket-records')) {
    return {
      ...page,
      prefix_count: Number(query.get('prefix_count')),
      criterion: query.get('criterion'),
    }
  }
  if (url.pathname.endsWith('/b649-exact-native-records')) {
    const ticketCount = Number(query.get('ticket_count'))
    const native = { ...page, ticket_count: ticketCount, criterion: 'OFFICIAL_ANY_PRIZE' }
    return ticketCount === 5
      ? {
          ...native,
          projection_sha256: 'b'.repeat(64),
          provenance: null,
          window_boundary: null,
          ties: [],
        }
      : native
  }
  return null
}

let wrapper: VueWrapper | null = null

beforeEach(() => {
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: string) => {
      const payload = withheldResponse(new URL(input, 'http://localhost'))
      return payload === null
        ? new Response(JSON.stringify({ error_code: 'NOT_FOUND', message: 'not found' }), {
            status: 404,
          })
        : new Response(JSON.stringify(payload), { status: 200 })
    }),
  )
})

afterEach(() => {
  wrapper?.unmount()
  wrapper = null
  vi.unstubAllGlobals()
})

async function mounted(component: Component): Promise<VueWrapper> {
  wrapper = mount(component)
  await flushPromises()
  await flushPromises()
  return wrapper
}

describe('B649 totals past the selection end', () => {
  it.each([
    ['multi-ticket records', B649MultiTicketRecordsPage, 0],
    ['owner ranking', B649OwnerRankingPage, 0],
    ['replay explorer', B649ReplayPage, 0],
    ['full strategy archive', FullStrategyBacktestArchive, 0],
    // Its one alert is the separate forecast panel, whose route is stubbed as missing.
    ['strategy forecast research', StrategyForecastResearchPage, 1],
  ])('explains in Chinese why %s shows nothing', async (_name, component, alerts) => {
    const page = await mounted(component)

    expect(page.get('[data-testid="b649-withheld-notice"]').text()).toContain(NOTICE)
    if (['multi-ticket records', 'owner ranking', 'replay explorer'].includes(_name)) {
      expect(page.get('[data-testid="b649-withheld-links"]').text()).toContain('看大樂透正式排行')
      expect(page.get('[data-testid="b649-withheld-links"]').text()).toContain('看大樂透逐期回放')
      if (_name === 'replay explorer') expect(page.find('.query-panel').exists()).toBe(false)
    }
    expect(page.findAll('[role="alert"]')).toHaveLength(alerts)
  })


  it('renders query controls only when the backend marks the projection available', async () => {
    vi.mocked(fetch).mockImplementation(async (input) => {
      const url = new URL(String(input), 'http://localhost')
      const payload = withheldResponse(url) as Record<string, unknown>
      if (url.pathname.endsWith('/summary')) payload.records_available = true
      return new Response(JSON.stringify(payload), { status: 200 })
    })

    const page = await mounted(B649MultiTicketRecordsPage)
    expect(page.find('[data-testid="b649-withheld-links"]').exists()).toBe(false)
    expect(page.find('form.records-query').exists()).toBe(true)
  })

  it('shows an endpoint error instead of the withheld state for HTTP 503', async () => {
    vi.mocked(fetch).mockResolvedValue(new Response(JSON.stringify({ message: 'unavailable' }), { status: 503 }))
    const page = await mounted(B649MultiTicketRecordsPage)
    expect(page.find('[data-testid="b649-withheld-notice"]').exists()).toBe(false)
    expect(page.find('[role="alert"]').text()).toContain('could not be loaded')
    expect(page.find('[role="alert"]').text()).toContain('unavailable')
  })

  it('shows a malformed-response error instead of treating the endpoint as withheld', async () => {
    vi.mocked(fetch).mockResolvedValue(new Response(JSON.stringify({ records_available: false }), { status: 200 }))
    const page = await mounted(B649MultiTicketRecordsPage)
    expect(page.find('[data-testid="b649-withheld-notice"]').exists()).toBe(false)
    expect(page.find('[role="alert"]').text()).toContain('could not be loaded')
    expect(page.find('[role="alert"]').text()).toContain('did not match the pinned B649 contract')
  })

  it('does not show the static owner annotations drawn from the later draws', async () => {
    const page = await mounted(B649OwnerRankingPage)

    expect(page.text()).not.toContain('coldpool_15')
    expect(page.text()).not.toContain('RECENT_50 higher than FULL')
  })

  it('explains the hidden totals on the best replay page when B649 is selected', async () => {
    const page = await mounted(BestReplayPage)
    const b649 = page.findAll('button').find((button) => /B649/.test(button.text()))
    await b649?.trigger('click')
    await flushPromises()

    expect(page.get('[data-testid="b649-withheld-notice"]').text()).toContain(NOTICE)
  })

  it('explains the hidden totals in the ranking matrix historical view', async () => {
    const page = await mounted(RankingMatrixPage)
    await page.get('[data-testid="view-table-btn"]').trigger('click')
    await flushPromises()

    expect(page.get('[data-testid="b649-withheld-notice"]').text()).toContain(NOTICE)
    expect(page.find('[data-testid="page-error-state"]').exists()).toBe(false)
  })

  it('explains the hidden totals in both replay overview views', async () => {
    const page = await mounted(ReplayOverviewPage)
    expect(page.get('[data-testid="evidence-unavailable-state"]').text()).toContain(NOTICE)
    expect(page.get('[data-testid="b649-withheld-links"]').text()).toContain('看大樂透正式排行')

    const matrix = page.findAll('button').find((button) => /matrix/i.test(button.text()))
    await matrix?.trigger('click')
    await flushPromises()
    expect(page.get('[data-testid="evidence-unavailable-state"]').text()).toContain(NOTICE)
  })

  it.each([2, 3, 5, 10, 20] as const)('rejects %i-ticket rankings as withheld', async (count) => {
    await expect(fetchRankingData('BIG_LOTTO', count, 'FULL')).rejects.toMatchObject({
      kind: 'WITHHELD',
    })
  })

  it('keeps a withheld ticket count from failing the whole matrix', async () => {
    await expect(fetchMultiTicketMatrix('BIG_LOTTO', 'FULL')).resolves.toEqual([])
  })

  it('rejects responses without the selection-end fields', async () => {
    vi.mocked(fetch).mockImplementation(async (input) => {
      const payload = withheldResponse(new URL(String(input), 'http://localhost')) as Record<
        string,
        unknown
      >
      delete payload.hidden_record_count
      return new Response(JSON.stringify(payload), { status: 200 })
    })

    await expect(fetchB649MultiTicketSummary()).rejects.toMatchObject({
      kind: 'MALFORMED_RESPONSE',
    })
    await expect(
      fetchB649ExactNativeRecords({ ticketCount: 5, window: 'FULL' }),
    ).rejects.toMatchObject({ kind: 'MALFORMED_RESPONSE' })
  })
})
