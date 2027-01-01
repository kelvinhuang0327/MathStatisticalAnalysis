// @vitest-environment jsdom

import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

type LazyImportTestGlobal = typeof globalThis & { __nav1LazyImportAttempts?: number }

function apiResponse(payload: unknown, status = 503): Response {
  return {
    ok: status < 400,
    status,
    json: vi.fn().mockResolvedValue(payload),
    text: vi.fn().mockResolvedValue(JSON.stringify(payload)),
  } as unknown as Response
}

let fetchMock: ReturnType<typeof vi.fn<typeof fetch>>

async function settleRoute(targetSelector?: string): Promise<void> {
  await flushPromises()
  await vi.dynamicImportSettled()
  await flushPromises()
  if (targetSelector) {
    await vi.waitFor(() => {
      expect(document.querySelector(targetSelector)).not.toBeNull()
    }, { timeout: 30_000 })
  }
  await flushPromises()
}

async function changeRoute(route: string, targetSelector?: string): Promise<void> {
  window.location.hash = `#/${route}`
  await settleRoute(targetSelector)
}

beforeEach(() => {
  window.location.hash = '#/data-operations'
  fetchMock = vi.fn<typeof fetch>().mockImplementation(() => Promise.resolve(apiResponse({ error: 'API unavailable' })))
  vi.stubGlobal('fetch', fetchMock)
})

afterEach(() => {
  vi.doUnmock('../src/features/data-operations/DataOperationsPage.vue')
  vi.resetModules()
  vi.unstubAllGlobals()
  window.location.hash = ''
  document.body.replaceChildren()
})

describe('NAV1 ranking entry and lazy page routes', () => {
  it('shows four direct links and returns focus after using the additional menu', async () => {
    const { default: App } = await import('../src/App.vue')
    const wrapper = mount(App, { attachTo: document.body })
    await settleRoute('#data-center-title')

    const nav = wrapper.get('nav[aria-label="主要導覽"]')
    const more = nav.get('details.primary-nav__more')
    expect(more.element.open).toBe(false)
    expect(more.classes()).toContain('primary-nav__more--current')
    for (const href of [
      '#/ranking-matrix',
      '#/history',
      '#/b649-current-forecast',
      '#/forward-results',
    ]) {
      expect(nav.get(`a[href="${href}"]`).element.closest('details')).toBeNull()
    }

    more.element.open = true
    more.element.dispatchEvent(new Event('toggle'))
    await flushPromises()
    const history = nav.findAll('details.primary-nav__group')
      .find((group) => group.get('summary').text() === '歷史回放')
    expect(history).toBeDefined()
    history!.element.open = true
    history!.element.dispatchEvent(new Event('toggle'))
    await flushPromises()
    const link = history!.get('a[href="#/best-replay"]')
    link.element.focus()
    await link.trigger('click')
    await settleRoute()
    expect(window.location.hash).toBe('#/best-replay')
    expect(more.element.open).toBe(false)
    expect(more.classes()).toContain('primary-nav__more--current')
    expect(document.activeElement).toBe(more.get('summary').element)
    wrapper.unmount()
  }, 30_000)

  it('keeps a newly opened nav group open when the previous group closes late', async () => {
    const { default: App } = await import('../src/App.vue')
    const wrapper = mount(App, { attachTo: document.body })
    await settleRoute('#data-center-title')

    const more = wrapper.get('nav[aria-label="主要導覽"] details.primary-nav__more')
    expect(more.element.open).toBe(false)
    more.element.open = true
    more.element.dispatchEvent(new Event('toggle'))
    await flushPromises()
    const groups = wrapper.findAll('nav[aria-label="主要導覽"] details.primary-nav__group')
    const drawDataGroup = groups[0]
    const historyGroup = groups[1]
    expect(drawDataGroup?.element.open).toBe(false)
    expect(historyGroup).toBeDefined()
    const unconnectedGroup = groups.at(-1)
    expect(unconnectedGroup?.find('summary').text()).toBe('資料未接上')
    expect(unconnectedGroup?.element.open).toBe(false)
    expect(unconnectedGroup?.find('a[href="#/historical-success-windows"]').exists()).toBe(true)

    drawDataGroup!.element.open = true
    drawDataGroup!.element.dispatchEvent(new Event('toggle'))
    await flushPromises()
    historyGroup!.element.open = true
    historyGroup!.element.dispatchEvent(new Event('toggle'))
    await flushPromises()
    expect(historyGroup!.element.open).toBe(true)

    drawDataGroup!.element.open = false
    drawDataGroup!.element.dispatchEvent(new Event('toggle'))
    await flushPromises()

    expect(historyGroup!.element.open).toBe(true)
    expect(wrapper.get('nav[aria-label="主要導覽"] a[href="#/best-replay"]').exists()).toBe(true)
    wrapper.unmount()
  }, 30_000)

  it('K4 reports a failed lazy page import and retries it successfully', async () => {
    const importTestGlobal = globalThis as LazyImportTestGlobal
    importTestGlobal.__nav1LazyImportAttempts = 0
    vi.doMock('../src/features/data-operations/DataOperationsPage.vue', () => {
      const state = globalThis as LazyImportTestGlobal
      return Object.defineProperty({}, 'default', {
        enumerable: true,
        get() {
          state.__nav1LazyImportAttempts = (state.__nav1LazyImportAttempts ?? 0) + 1
          if (state.__nav1LazyImportAttempts === 1) throw new Error('Chunk fetch failed')
          return { template: '<section data-testid="retry-loaded-page">資料作業重新載入成功</section>' }
        },
      })
    })
    vi.resetModules()

    const { default: App } = await import('../src/App.vue')
    const wrapper = mount(App, { attachTo: document.body })
    await settleRoute('[role="alert"]')

    expect(wrapper.get('[role="alert"]').text()).toContain('Chunk fetch failed')
    const retryButton = wrapper.get('button').element as HTMLButtonElement
    expect(retryButton.textContent).toBe('重新載入')
    vi.doUnmock('../src/features/data-operations/DataOperationsPage.vue')
    vi.resetModules()
    retryButton.click()
    await settleRoute('#data-center-title')

    expect(importTestGlobal.__nav1LazyImportAttempts).toBe(1)
    expect(wrapper.find('#data-center-title').exists()).toBe(true)
    wrapper.unmount()
  }, 30_000)

  it('K1 opens the official ranking panel from the home page with one click', async () => {
    const { default: App } = await import('../src/App.vue')
    const wrapper = mount(App, { attachTo: document.body })
    await settleRoute('#data-center-title')

    const rankingLink = wrapper.get('nav[aria-label="主要導覽"] a[href="#/ranking-matrix"]')
    await rankingLink.trigger('click')
    await settleRoute('[data-testid="official-ranking-panel"]')

    expect(window.location.hash).toBe('#/ranking-matrix')
    expect(wrapper.find('[data-testid="official-ranking-panel"]').exists(), wrapper.html()).toBe(true)
    wrapper.unmount()
  }, 30_000)

  it('K2 covers all route names and keeps a clickable link for each formerly unlinked page', async () => {
    const { default: App } = await import('../src/App.vue')
    const wrapper = mount(App, { attachTo: document.body })
    await settleRoute('#data-center-title')

    const routes = [
      ['data-operations', '#data-center-title', '#/data-operations'],
      ['data-center', '#data-center-title', '#/data-operations'],
      ['history', '#history-title', '#/history'],
      ['draw-history', '#history-title', '#/history'],
      ['best-replay', '#best-replay-title', '#/best-replay'],
      ['replay-overview', '#replay-overview-title', '#/replay-overview'],
      ['all-strategy-replay', '#replay-overview-title', '#/replay-overview'],
      ['strategy-intelligence', '#strategy-intelligence-title', '#/strategy-intelligence'],
      ['strategies', '#strategy-catalog-title', '#/strategies'],
      ['strategy-evidence', '#strategy-evidence-title', '#/strategy-evidence'],
      ['historical-success-windows', '#historical-success-title', '#/historical-success-windows'],
      ['b649-replay', '.b649-replay-page', '#/b649-replay'],
      ['b649-current-forecast', '#b649-current-forecast-title', '#/b649-current-forecast'],
      ['strategy-forecast-research', '#strategy-forecast-research-title', '#/strategy-forecast-research'],
      ['b649-multi-ticket-records', '#b649-records-title', '#/b649-multi-ticket-records'],
      ['b649-owner-ranking', '#b649-owner-title', '#/b649-owner-ranking'],
      ['p638-replay', '.p638-replay-page', '#/p638-replay'],
      ['p638-historical-replay', '#p638-replay-title', '#/p638-historical-replay'],
      ['p638-strategy-analysis', '#p638-analysis-title', '#/p638-strategy-analysis'],
      ['t539-replay', '.t539-replay-page', '#/t539-replay'],
      ['t539-strategy-analysis', '#t539-analysis-title', '#/t539-strategy-analysis'],
      ['future-modules', '#future-modules-title', '#/future-modules'],
      ['historical-base-data', '#historical-base-data-title', '#/historical-base-data'],
      ['live-zone-split-bets', '#live-zone-split-bets-title', '#/live-zone-split-bets'],
      ['replay-history', '#replay-history-title', '#/replay-history'],
      ['ranking-matrix', '[data-testid="ranking-matrix-page"]', '#/ranking-matrix'],
      ['strategy-ranking', '[data-testid="ranking-matrix-page"]', '#/ranking-matrix'],
      ['ranking-matrix-results', '[data-testid="ranking-matrix-page"]', '#/ranking-matrix'],
    ] as const

    for (const [route, targetSelector, activeHref] of routes) {
      await changeRoute(route, targetSelector)
      expect(wrapper.find(targetSelector).exists(), `route ${route} target`).toBe(true)
      const currentLinks = wrapper.findAll('nav[aria-label="主要導覽"] [aria-current="page"]')
      expect(currentLinks, `route ${route} active nav count`).toHaveLength(1)
      expect(currentLinks[0]?.attributes('href'), `route ${route} active nav link`).toBe(activeHref)
    }

    const previouslyUnlinked = [
      '#/ranking-matrix',
      '#/historical-success-windows',
      '#/b649-owner-ranking',
      '#/p638-historical-replay',
      '#/p638-strategy-analysis',
      '#/t539-strategy-analysis',
      '#/historical-base-data',
      '#/live-zone-split-bets',
    ]
    for (const href of previouslyUnlinked) {
      const link = wrapper.get(`nav[aria-label="主要導覽"] a[href="${href}"]`)
      expect(link.attributes('href')).toBe(href)
      const group = link.element.closest('details')
      const more = wrapper.get('nav[aria-label="主要導覽"] details.primary-nav__more')
      if (group && !more.element.open) {
        more.element.open = true
        more.element.dispatchEvent(new Event('toggle'))
        await flushPromises()
      }
      if (group && !group.open) {
        const summary = group.querySelector('summary')
        expect(summary).not.toBeNull()
        const summaryWrapper = wrapper.findAll('nav[aria-label="主要導覽"] summary')
          .find((candidate) => candidate.element === summary)
        await summaryWrapper?.trigger('click')
        if (!group.open) group.open = true
      }
      expect(group?.open ?? true, `${href} navigation group is open`).toBe(true)
      await link.trigger('click')
      await settleRoute()
      expect(window.location.hash).toBe(href)
    }
    wrapper.unmount()
  }, 30_000)

  it('K3 makes zero official-ranking requests outside the ranking page and exactly one on entry', async () => {
    const { default: App } = await import('../src/App.vue')
    const wrapper = mount(App, { attachTo: document.body })
    await settleRoute('#data-center-title')
    const isOfficialRankingRequest = (input: RequestInfo | URL): boolean =>
      new URL(String(input), 'http://localhost').pathname === '/api/v1/replay-backfill/official-ranking'

    expect(fetchMock.mock.calls.filter(([input]) => isOfficialRankingRequest(input))).toHaveLength(0)
    await changeRoute('historical-base-data', '#historical-base-data-title')
    expect(fetchMock.mock.calls.filter(([input]) => isOfficialRankingRequest(input))).toHaveLength(0)
    await changeRoute('ranking-matrix', '[data-testid="official-ranking-panel"]')
    expect(
      fetchMock.mock.calls.filter(([input]) => isOfficialRankingRequest(input)),
      fetchMock.mock.calls.map(([input]) => String(input)).join('\n'),
    ).toHaveLength(1)
    wrapper.unmount()
  }, 30_000)
})
