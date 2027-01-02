// @vitest-environment jsdom
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, expect, it, vi } from 'vitest'
import DataOperationsPage from '../src/features/data-operations/DataOperationsPage.vue'

const emptyRuns = {
  records: [], page: 1, page_size: 25, total_count: 0, total_pages: 0,
  sort: ['started_at:desc', 'id:desc'],
}

afterEach(() => vi.unstubAllGlobals())

it('does not submit the write-capable missing scan, even with valid dates', async () => {
  const fetchMock = vi.fn().mockResolvedValue({
    ok: true, status: 200, json: async () => emptyRuns,
  })
  vi.stubGlobal('fetch', fetchMock)
  const page = mount(DataOperationsPage)
  await flushPromises()
  await page.get('[data-testid="sync-date-from"]').setValue('2026-01-01')
  await page.get('[data-testid="sync-date-to"]').setValue('2026-12-31')

  const scan = page.get('[data-testid="missing-scan-disabled"]')
  expect(scan.attributes('disabled')).toBeDefined()
  expect(scan.attributes('aria-describedby')).toBe('missing-scan-explanation')
  const explanation = page.get('#missing-scan-explanation').text()
  expect(explanation).toContain('會嘗試匯入資料')
  expect(explanation).toContain('尚無確認符合封存期限制')
  expect(explanation).toContain('此入口不會自動抓取開獎或寫入資料')
  expect(explanation).not.toContain('msa_sync_draws.py --official')
  await scan.trigger('click')
  scan.element.dispatchEvent(new MouseEvent('click', { bubbles: true }))
  await flushPromises()
  const writes = fetchMock.mock.calls.filter((call) => (call[1] as RequestInit | undefined)?.method === 'POST')
  expect(writes).toHaveLength(0)
  page.unmount()
})
