// @vitest-environment jsdom
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import OfficialRankingPanel from '../src/features/ranking-matrix/OfficialRankingPanel.vue'
import { captureOfficialRankingDom } from './msa-ranking-dom.mjs'

const baseRow = (overrides = {}) => ({
  strategy_id: 'same-strategy',
  strategy_name: 'Shared Name',
  registered: true,
  strategy_version: 'v1',
  execution_version: 'exec-v1',
  dataset_identity: 'dataset-v1',
  run_id: 'run-1',
  scope_status: 'MANIFEST',
  missing_target_evidence: 0,
  conflicting_target_evidence: 0,
  ticket_count: 2,
  target_ids: ['target-a'],
  start_date: '2026-01-01',
  end_date: '2026-01-01',
  successes: 1,
  evaluated: 1,
  missing: 0,
  unknown: 0,
  failed_count: 0,
  not_eligible_count: 0,
  rate: 1,
  baseline: 0.5,
  delta: 0.5,
  exact_expectation: 0.4,
  structural_gain: 0.1,
  predictive_gain: 0.6,
  rank: 1,
  ...overrides,
})

const mounted = []

function markLayoutVisible() {
  const rectangle = { x: 0, y: 0, top: 0, left: 0, right: 100, bottom: 20, width: 100, height: 20, toJSON: () => ({}) }
  vi.spyOn(HTMLElement.prototype, 'getClientRects').mockImplementation(() => [rectangle])
}

async function mountPanel(rows) {
  vi.stubGlobal('fetch', vi.fn(async () => ({
    ok: true,
    json: async () => ({ items: rows }),
  })))
  const wrapper = mount(OfficialRankingPanel, { attachTo: document.body })
  mounted.push(wrapper)
  await flushPromises()
  return wrapper
}

afterEach(() => {
  mounted.splice(0).forEach(wrapper => wrapper.unmount())
  document.body.replaceChildren()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

beforeEach(() => markLayoutVisible())

it('captures complete identity and separate Run/scope lines while retaining annotations', async () => {
  const rows = [
    baseRow({ run_id: 'run-one', registered: false, merged_into: 'canonical-strategy' }),
    baseRow({ run_id: 'run-two', ticket_count: 0, rate: 1, baseline: 0.5, delta: 0.5 }),
    baseRow({
      strategy_id: 'layout-strategy',
      strategy_name: 'Layout Name',
      run_id: 'layout-run',
      structural_parent_id: 'parent-strategy',
      ticket_count: null,
      evaluated: 0,
      successes: 0,
      rank: null,
      rate: null,
      baseline: 0,
      delta: null,
      structural_gain: null,
      predictive_gain: null,
    }),
    baseRow({
      strategy_id: 'parent-strategy',
      strategy_name: 'Parent Name',
      run_id: 'parent-run',
      structural_variant_id: 'layout-strategy',
    }),
  ]
  const wrapper = await mountPanel(rows)
  const captured = captureOfficialRankingDom({ lottery_type: 'BIG_LOTTO', window: 'RECENT_300' })
  const firstRun = captured.items.find(item => item.run_id === 'run-one')
  const zeroTicketRun = captured.items.find(item => item.run_id === 'run-two')
  const layoutRun = captured.items.find(item => item.strategy_id === 'layout-strategy')

  expect(captured.status).toBe('INDETERMINATE')
  expect(captured.issues).toContainEqual({ code: 'STRUCTURAL_ORIGINALS_HIDDEN' })
  expect(captured.items).toHaveLength(3)
  expect(firstRun).toMatchObject({
    strategy: 'Shared Name (same-strategy)',
    strategy_id: 'same-strategy',
    strategy_version: 'v1',
    execution_version: 'exec-v1',
    dataset_identity: 'dataset-v1',
    run_id: 'run-one',
    scope_status: 'MANIFEST',
    ticket_count: '2',
    rank: '1',
    rate: '100.00%',
  })
  expect(firstRun.annotations).toMatchObject({ unregistered: true, alias: true })
  expect(firstRun.strategy).not.toContain('未登記')
  expect(firstRun.strategy).not.toContain('別名')
  expect(zeroTicketRun).toMatchObject({ ticket_count: '0', ticket_count_state: 'VALUE_VISIBLE' })
  expect(layoutRun).toMatchObject({
    strategy: 'Layout Name (layout-strategy)',
    run_id: 'layout-run',
    scope_status: 'MANIFEST',
    ticket_count: 'UNKNOWN',
    ticket_count_state: 'UNKNOWN_VISIBLE',
    successes: 'UNKNOWN',
    missing: '0',
    baseline: '0.00%',
    rank: '—',
  })
  expect(layoutRun.annotations.structural_original).toBe(true)
  expect(JSON.stringify(captured)).not.toContain('target-a')
  expect(JSON.stringify(captured)).not.toContain('<table')

  await wrapper.get('[data-testid="show-replaced-originals"]').setValue(true)
  const fullVisible = captureOfficialRankingDom({ lottery_type: 'BIG_LOTTO', window: 'RECENT_300' })
  expect(fullVisible.status).toBe('PASS')
  expect(fullVisible.filters.original_visibility).toBe('SHOWN')
  expect(fullVisible.items).toHaveLength(4)
  expect(fullVisible.items.map(item => item.run_id)).toContain('parent-run')
  expect(fullVisible.items.find(item => item.run_id === 'parent-run').annotations.has_structural_variant).toBe(true)
})

it('keeps same-name equal-score rows distinct by Run and reports duplicate full identities', async () => {
  const rows = [baseRow({ run_id: 'run-a' }), baseRow({ run_id: 'run-b' })]
  const wrapper = await mountPanel(rows)
  const captured = captureOfficialRankingDom({ lottery_type: 'BIG_LOTTO', window: 'RECENT_300' })
  expect(captured.items.map(item => item.run_id)).toEqual(['run-a', 'run-b'])
  expect(captured.items.map(item => item.rate)).toEqual(['100.00%', '100.00%'])

  const firstRow = wrapper.find('tbody tr').element
  firstRow.parentElement.appendChild(firstRow.cloneNode(true))
  const duplicate = captureOfficialRankingDom({ lottery_type: 'BIG_LOTTO', window: 'RECENT_300' })
  expect(duplicate.status).toBe('INDETERMINATE')
  expect(duplicate.issues).toContainEqual(expect.objectContaining({ code: 'DUPLICATE_VISIBLE_IDENTITY' }))
})

it('records ticket filtering and requested scope mismatches instead of claiming a full capture', async () => {
  const wrapper = await mountPanel([baseRow(), baseRow({ strategy_id: 'other', strategy_name: 'Other', run_id: 'run-2', ticket_count: 3 })])
  const ticket = wrapper.get('label').element.parentElement?.querySelector('select:not([data-testid])')
  const ticketSelect = wrapper.findAll('select').find(select => select.element.parentElement?.textContent?.includes('注數'))
  expect(ticket).toBeTruthy()
  await ticketSelect.setValue('2')

  const filtered = captureOfficialRankingDom({ lottery_type: 'BIG_LOTTO', window: 'RECENT_300' })
  expect(filtered.status).toBe('INDETERMINATE')
  expect(filtered.filters).toMatchObject({ ticket_count_filter: '2', all_ticket_counts: false })
  expect(filtered.issues).toContainEqual({ code: 'TICKET_FILTER_ACTIVE' })

  const wrongScope = captureOfficialRankingDom({ lottery_type: 'POWER_LOTTO', window: 'FULL' })
  expect(wrongScope.issues).toContainEqual(expect.objectContaining({ code: 'REQUEST_SCOPE_MISMATCH' }))
})

it('reports missing columns and empty tables without silently returning a pass', async () => {
  const wrapper = await mountPanel([baseRow()])
  const executionHeader = wrapper.findAll('th').find(header => header.text() === '執行版本')
  executionHeader.element.remove()

  const missing = captureOfficialRankingDom({ lottery_type: 'BIG_LOTTO', window: 'RECENT_300' })
  expect(missing.status).toBe('INDETERMINATE')
  expect(missing.issues).toContainEqual({ code: 'HEADER_MISSING', field: 'execution_version' })
  expect(missing.items[0].execution_version).toBeNull()

  wrapper.unmount()
  mounted.splice(mounted.indexOf(wrapper), 1)
  const emptyWrapper = await mountPanel([])
  const empty = captureOfficialRankingDom({ lottery_type: 'BIG_LOTTO', window: 'RECENT_300' })
  expect(empty.status).toBe('INDETERMINATE')
  expect(empty.issues).toContainEqual({ code: 'TABLE_EMPTY' })
  expect(empty.items).toEqual([])
  emptyWrapper.unmount()
})

it('is independently serializable and remains explicit when requested scope is absent', async () => {
  await mountPanel([baseRow()])
  const restored = new Function(`return (${captureOfficialRankingDom.toString()})`)()
  const missingRequest = restored()
  expect(missingRequest.status).toBe('INDETERMINATE')
  expect(missingRequest.issues).toContainEqual({ code: 'REQUEST_SCOPE_REQUIRED' })
  expect(missingRequest.items).toHaveLength(1)
})
