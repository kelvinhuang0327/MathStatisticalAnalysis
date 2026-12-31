// @vitest-environment jsdom

import { flushPromises, mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import DrawAvailability from '../src/features/data-operations/DrawAvailability.vue'
import DataOperationsPage from '../src/features/data-operations/DataOperationsPage.vue'

type Lottery = 'BIG_LOTTO' | 'DAILY_539' | 'POWER_LOTTO'

function response(value: unknown, status = 200): Response {
  return { ok: status < 400, status, json: async () => value } as Response
}

function page(lottery: Lottery, drawNumber: string | null) {
  return {
    records: drawNumber === null ? [] : [{
      lottery_type: lottery,
      draw_number: drawNumber,
      draw_date: '2020-01-03',
      main_numbers: [1, 2, 3, 4, 5, 6],
      special_numbers: [7],
      source_name: 'fixture',
      source_reference: null,
      ingestion_run_id: 'run-1',
      created_at: '2020-01-03T12:00:00Z',
      updated_at: '2020-01-03T12:00:00Z',
    }],
    page: 1,
    page_size: 1,
    total_count: drawNumber === null ? 0 : 1,
    total_pages: drawNumber === null ? 0 : 1,
    sort: ['draw_date:desc', 'draw_number:string_desc', 'id:desc'],
  }
}

function requestLottery(input: RequestInfo | URL): Lottery {
  return new URL(String(input), 'http://localhost').searchParams.get('lottery_type') as Lottery
}

function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((done) => { resolve = done })
  return { promise, resolve }
}

beforeEach(() => {
  vi.stubGlobal('fetch', vi.fn<typeof fetch>())
})

afterEach(() => {
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

describe('visible draw availability', () => {
  it('loads each lottery independently and describes a bounded, unverified scope', async () => {
    const fetchMock = vi.mocked(fetch)
    fetchMock.mockImplementation(async (input) => {
      const lottery = requestLottery(input)
      if (lottery === 'BIG_LOTTO') return response(page(lottery, '100000003'))
      if (lottery === 'DAILY_539') return response(page(lottery, null))
      return response({ message: 'unavailable' }, 503)
    })
    const wrapper = mount(DrawAvailability)
    await flushPromises()

    const items = wrapper.findAll('li')
    expect(items[0]?.text()).toContain('大樂透')
    expect(items[0]?.text()).toContain('100000003 期 · 2020-01-03')
    expect(items[1]?.text()).toContain('目前沒有可顯示的期別')
    expect(items[2]?.text()).toContain('讀取失敗')
    expect(wrapper.text()).toContain('不能判斷是否已同步至最新開獎或沒有缺期')
    expect(wrapper.text()).toContain('讀取完成時間')
    expect(fetchMock).toHaveBeenCalledTimes(3)
    expect(fetchMock.mock.calls.map(([input]) => requestLottery(input))).toEqual([
      'BIG_LOTTO', 'DAILY_539', 'POWER_LOTTO',
    ])
    for (const [input, init] of fetchMock.mock.calls) {
      const url = new URL(String(input), 'http://localhost')
      expect(url.pathname).toBe('/api/v1/draws')
      expect(url.searchParams.get('page')).toBe('1')
      expect(url.searchParams.get('page_size')).toBe('1')
      expect(init?.method).toBe('GET')
    }
    wrapper.unmount()
  })

  it('rejects mismatched lottery, sort order and inconsistent empty responses', async () => {
    vi.mocked(fetch).mockImplementation(async (input) => {
      const lottery = requestLottery(input)
      if (lottery === 'BIG_LOTTO') return response(page('DAILY_539', '100000003'))
      if (lottery === 'DAILY_539') return response({ ...page(lottery, '100000003'), sort: [] })
      return response({ ...page(lottery, null), total_count: 9 })
    })
    const wrapper = mount(DrawAvailability)
    await flushPromises()
    expect(wrapper.findAll('li').every((row) => row.text().includes('讀取失敗'))).toBe(true)
    wrapper.unmount()
  })

  it('rejects malformed draw identifiers, dates and page totals', async () => {
    vi.mocked(fetch).mockImplementation(async (input) => {
      const lottery = requestLottery(input)
      const result = page(lottery, '100000003')
      if (lottery === 'BIG_LOTTO') result.records[0]!.draw_number = 'not-a-number'
      if (lottery === 'DAILY_539') result.records[0]!.draw_date = '2020-02-30'
      if (lottery === 'POWER_LOTTO') result.total_pages = 0
      return response(result)
    })
    const wrapper = mount(DrawAvailability)
    await flushPromises()
    expect(wrapper.findAll('li').every((row) => row.text().includes('讀取失敗'))).toBe(true)
    wrapper.unmount()
  })

  it('keeps the newer refresh when cancelled requests finish late', async () => {
    const old = deferred<Response>()
    const fetchMock = vi.mocked(fetch)
    fetchMock.mockImplementation((input) => {
      if (fetchMock.mock.calls.length <= 3) return old.promise
      return Promise.resolve(response(page(requestLottery(input), '100000099')))
    })
    const wrapper = mount(DrawAvailability)
    await wrapper.get('button').trigger('click')
    await flushPromises()
    old.resolve(response(page('BIG_LOTTO', '100000001')))
    await flushPromises()

    expect(wrapper.findAll('li').every((row) => row.text().includes('100000099'))).toBe(true)
    expect(fetchMock.mock.calls.slice(0, 3).every(([, init]) => init?.signal?.aborted)).toBe(true)
    wrapper.unmount()
  })

  it('times out one lottery independently and aborts its request', async () => {
    vi.useFakeTimers()
    const pending = deferred<Response>()
    const fetchMock = vi.mocked(fetch)
    fetchMock.mockImplementation((input) => {
      const lottery = requestLottery(input)
      return lottery === 'POWER_LOTTO'
        ? pending.promise
        : Promise.resolve(response(page(lottery, '100000003')))
    })
    const wrapper = mount(DrawAvailability)
    await vi.advanceTimersByTimeAsync(12_000)
    await nextTick()
    const items = wrapper.findAll('li')
    expect(items[0]?.text()).toContain('100000003')
    expect(items[1]?.text()).toContain('100000003')
    expect(items[2]?.text()).toContain('讀取失敗')
    expect(fetchMock.mock.calls[2]?.[1]?.signal?.aborted).toBe(true)
    expect(wrapper.text()).toContain('讀取完成時間')
    wrapper.unmount()
  })

  it('aborts all outstanding reads when the page is closed', async () => {
    const pending = deferred<Response>()
    const fetchMock = vi.mocked(fetch).mockReturnValue(pending.promise)
    const wrapper = mount(DrawAvailability)
    expect(fetchMock).toHaveBeenCalledTimes(3)
    wrapper.unmount()
    await flushPromises()
    expect(fetchMock.mock.calls.every(([, init]) => init?.signal?.aborted)).toBe(true)
  })

  it('appears on the data operations page without starting any write operation', async () => {
    const fetchMock = vi.mocked(fetch)
    fetchMock.mockImplementation(async (input) => {
      const url = new URL(String(input), 'http://localhost')
      if (url.pathname === '/api/v1/draws') return response(page(requestLottery(input), '100000003'))
      return response({ records: [], page: 1, page_size: 25, total_count: 0, total_pages: 0, sort: [] })
    })
    const wrapper = mount(DataOperationsPage)
    await flushPromises()
    expect(wrapper.get('#draw-availability-title').text()).toBe('目前可見的開獎資料')
    expect(wrapper.findAll('.draw-availability__list li')).toHaveLength(3)
    expect(fetchMock.mock.calls.every(([, init]) => init?.method === 'GET')).toBe(true)
    wrapper.unmount()
  })
})
