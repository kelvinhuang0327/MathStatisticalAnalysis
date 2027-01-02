// @vitest-environment jsdom
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, expect, it, vi } from 'vitest'
import RankingExclusionArchive from '../RankingExclusionArchive.vue'

const row = (ticketCount: number | null = 2) => ({
  strategy_id: 'same-strategy', strategy_version: 'v1', execution_version: 'exec-1',
  dataset_identity: 'dataset-1', run_id: 'run-1', scope_status: 'MANIFEST',
  ticket_count: ticketCount, target_ids: ['000000100'], ranking_exclusion_reason: 'SOURCE_UNKNOWN',
})
const payload = (rows: unknown[], window = 'RECENT_300') => ({
  lottery_type: 'BIG_LOTTO', window, excluded_items: rows,
})
const response = (value: unknown, ok = true, status = 200) => ({ ok, status, json: async () => value }) as Response

afterEach(() => { vi.unstubAllGlobals(); vi.useRealTimers() })

it('does not fetch or save until asked, then sends all distinct rows with v2 identities', async () => {
  const calls: Array<[string, RequestInit | undefined]> = []
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    calls.push([String(input), init])
    return init?.method === 'POST' ? response({ written: 2 }) : response(payload([row(2), row(5)]))
  }))
  const wrapper = mount(RankingExclusionArchive)
  expect(calls).toHaveLength(0)
  await wrapper.get('[data-testid="inspect-exclusions"]').trigger('click')
  await flushPromises()
  expect(calls.map(([, init]) => init?.method)).toEqual(['GET'])
  expect(wrapper.get('[data-testid="archive-snapshot"]').text()).toContain('2 筆')
  expect(wrapper.findAll('li').map((item) => item.text())).toEqual([
    expect.stringContaining('2 注'), expect.stringContaining('5 注'),
  ])
  await wrapper.get('[data-testid="save-exclusions"]').trigger('click')
  await flushPromises()
  expect(calls.map(([, init]) => init?.method)).toEqual(['GET', 'POST'])
  const body = JSON.parse(String(calls[1]?.[1]?.body)) as { archive_version: number; items: Array<Record<string, unknown>> }
  expect(body.archive_version).toBe(2)
  expect(body.items.map((item) => item.ticket_count)).toEqual([2, 5])
  expect(body.items[0]).toMatchObject({ lottery_type: 'BIG_LOTTO', evaluation_window: 'RECENT_300', exclusion_reason: 'SOURCE_UNKNOWN' })
  expect(wrapper.text()).toContain('已保存 2 筆至實驗區')
  expect(wrapper.emitted('saved')).toHaveLength(1)
})

it.each([
  payload([row(), row()]),
  payload([{ ...row(), ticket_count: undefined }]),
  payload([{ ...row(), target_ids: ['000000100', '000000100'] }]),
  payload([{ ...row(), target_ids: ['000000000'] }]),
  payload([{ ...row(), dataset_identity: '' }]),
  payload([{ ...row(), scope_status: 'INVALID' }]),
  payload([{ ...row(), lottery_type: 'POWER_LOTTO' }]),
  { lottery_type: 'POWER_LOTTO', window: 'RECENT_300', excluded_items: [row()] },
])('rejects ambiguous or mismatched previews before any write', async (body) => {
  const fetchMock = vi.fn(async () => response(body))
  vi.stubGlobal('fetch', fetchMock)
  const wrapper = mount(RankingExclusionArchive)
  await wrapper.get('[data-testid="inspect-exclusions"]').trigger('click')
  await flushPromises()
  expect(wrapper.find('[role="alert"]').exists()).toBe(true)
  expect(wrapper.find('[data-testid="save-exclusions"]').exists()).toBe(false)
  expect(fetchMock).toHaveBeenCalledTimes(1)
})

it('rejects a late response after switching windows and keeps the new snapshot', async () => {
  let resolveOld!: (value: Response) => void
  const oldResponse = new Promise<Response>((resolve) => { resolveOld = resolve })
  vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
    const params = new URL(String(input), 'http://localhost').searchParams
    return params.get('window') === 'RECENT_300' ? oldResponse : Promise.resolve(response(payload([row(5)], 'FULL')))
  }))
  const wrapper = mount(RankingExclusionArchive)
  await wrapper.get('[data-testid="inspect-exclusions"]').trigger('click')
  await wrapper.get('[data-testid="archive-window"]').setValue('FULL')
  await wrapper.get('[data-testid="inspect-exclusions"]').trigger('click')
  await flushPromises()
  resolveOld(response(payload([row(2)])))
  await flushPromises()
  expect(wrapper.get('[data-testid="archive-snapshot"]').text()).toContain('FULL')
  expect(wrapper.text()).toContain('5 注')
  expect(wrapper.text()).not.toContain('2 注')
})

it('reports an uncertain save response and does not retry or claim success', async () => {
  const fetchMock = vi.fn<typeof fetch>().mockResolvedValueOnce(response(payload([row()])))
    .mockResolvedValueOnce(response({ written: 0 }))
  vi.stubGlobal('fetch', fetchMock)
  const wrapper = mount(RankingExclusionArchive)
  await wrapper.get('[data-testid="inspect-exclusions"]').trigger('click')
  await flushPromises()
  await wrapper.get('[data-testid="save-exclusions"]').trigger('click')
  await flushPromises()
  expect(wrapper.get('[role="alert"]').text()).toContain('無法確認是否保存')
  expect(wrapper.emitted('saved')).toBeUndefined()
  expect(fetchMock).toHaveBeenCalledTimes(2)
})

it('prevents duplicate saves and changing the scope while a save is pending', async () => {
  let resolveSave!: (value: Response) => void
  const pending = new Promise<Response>((resolve) => { resolveSave = resolve })
  const fetchMock = vi.fn<typeof fetch>().mockResolvedValueOnce(response(payload([row()])))
    .mockReturnValueOnce(pending)
  vi.stubGlobal('fetch', fetchMock)
  const wrapper = mount(RankingExclusionArchive)
  await wrapper.get('[data-testid="inspect-exclusions"]').trigger('click')
  await flushPromises()
  await wrapper.get('[data-testid="save-exclusions"]').trigger('click')
  expect(wrapper.get('[data-testid="save-exclusions"]').attributes('disabled')).toBeDefined()
  expect(wrapper.get('[data-testid="archive-window"]').attributes('disabled')).toBeDefined()
  await wrapper.get('[data-testid="save-exclusions"]').trigger('click')
  expect(fetchMock).toHaveBeenCalledTimes(2)
  resolveSave(response({ written: 1 }))
  await flushPromises()
  expect(wrapper.emitted('saved')).toHaveLength(1)
})

it('treats a timed-out save as uncertain instead of retrying', async () => {
  vi.useFakeTimers()
  const fetchMock = vi.fn<typeof fetch>().mockResolvedValueOnce(response(payload([row()])))
    .mockImplementationOnce((_input, init) => new Promise<Response>((_resolve, reject) => {
      init?.signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')))
    }))
  vi.stubGlobal('fetch', fetchMock)
  const wrapper = mount(RankingExclusionArchive)
  await wrapper.get('[data-testid="inspect-exclusions"]').trigger('click')
  await flushPromises()
  await wrapper.get('[data-testid="save-exclusions"]').trigger('click')
  await vi.advanceTimersByTimeAsync(10_000)
  expect(wrapper.get('[role="alert"]').text()).toContain('逾時')
  expect(wrapper.emitted('saved')).toBeUndefined()
  expect(fetchMock).toHaveBeenCalledTimes(2)
})

it('does not offer save for an empty verified list', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => response(payload([]))))
  const wrapper = mount(RankingExclusionArchive)
  await wrapper.get('[data-testid="inspect-exclusions"]').trigger('click')
  await flushPromises()
  expect(wrapper.get('[data-testid="archive-snapshot"]').text()).toContain('0 筆')
  expect(wrapper.find('[data-testid="save-exclusions"]').exists()).toBe(false)
})
