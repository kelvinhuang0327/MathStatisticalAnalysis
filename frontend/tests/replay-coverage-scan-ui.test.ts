// @vitest-environment jsdom
import { mount, flushPromises } from '@vue/test-utils'
import { afterEach, expect, it, vi } from 'vitest'
import ReplayCoverageScan from '../src/features/replay-history/ReplayCoverageScan.vue'
import { scanReplayCoverage } from '../src/api/replayBackfill'
vi.mock('../src/api/replayBackfill', () => ({ scanReplayCoverage: vi.fn() }))
const scan = vi.mocked(scanReplayCoverage)
const result = (offset = 0, incomplete = 0) => ({ lottery_type: 'BIG_LOTTO' as const, window_start_date: '2020-01-01', window_end_date: '2020-01-02', selection_end_draw_id: 115000011, hidden_after_selection_count: 0, source_target_count: incomplete ? 5 : 0, expected_cell_count: incomplete ? 25 : 0, complete_cell_count: incomplete ? 0 : 0, incomplete_cell_count: incomplete, complete_coverage_percent: 0, status_counts: {}, strategy_counts: Object.fromEntries(Array.from({length:5},(_,i)=>[`s${i}@v1`, { complete:0, incomplete:incomplete ? 5 : 0, execution_versions:[], dataset_identities:[] }])), orphan_replay_row_count: 3, items: offset ? [] : Array.from({length: Math.min(20,incomplete)},(_,i)=>({ target_draw_id:`${i}`,target_draw_date:'2020-01-01',strategy_id:'s0',strategy_version:'v1',status:'MISSING',reason:'NO_SAVED_CELL',existing_records:[] })), total_count:incomplete, limit:20, offset, next_offset: incomplete > offset+20 ? offset+20 : null })
async function fill(wrapper: ReturnType<typeof mount>) {
  await wrapper.get('[aria-label="掃描開始日期"]').setValue('2020-01-01')
  await wrapper.get('[aria-label="掃描結束日期"]').setValue('2020-01-02')
  for (let i=0;i<5;i++) { await wrapper.get(`[aria-label="策略 ${i+1} ID"]`).setValue(`s${i}`); await wrapper.get(`[aria-label="策略 ${i+1} 版本"]`).setValue('v1') }
}
afterEach(() => vi.resetAllMocks())
it('clears prior coverage if the next response describes a different date window', async () => {
  const actual = await vi.importActual<typeof import('../src/api/replayBackfill')>('../src/api/replayBackfill')
  scan.mockImplementation(actual.scanReplayCoverage)
  const valid = { ...result(), source_target_count: 5, expected_cell_count: 25, complete_cell_count: 25, complete_coverage_percent: 100, status_counts: { COMPLETE: 25 }, strategy_counts: Object.fromEntries(Array.from({length: 5}, (_, i) => [`s${i}@v1`, { complete: 5, incomplete: 0, execution_versions: [], dataset_identities: [] }])) }
  const fetcher = vi.fn().mockResolvedValueOnce(new Response(JSON.stringify(valid))).mockResolvedValueOnce(new Response(JSON.stringify({ ...valid, window_end_date: '2020-01-03' })))
  vi.stubGlobal('fetch', fetcher)
  const w = mount(ReplayCoverageScan, { props: { lotteryType: 'BIG_LOTTO' } }); await fill(w)
  await w.get('form').trigger('submit'); await flushPromises(); expect(w.text()).toContain('完成 25／25')
  await w.get('form').trigger('submit'); await flushPromises()
  expect(w.find('[role="alert"]').exists()).toBe(true)
  expect(w.text()).not.toContain('完成 25／25')
  expect(w.text()).not.toContain('此頁沒有缺口')
  vi.unstubAllGlobals()
})
it('shows zero expected and recovers from an error', async () => {
  scan.mockRejectedValueOnce(new Error('HTTP 503')).mockResolvedValueOnce(result())
  const w=mount(ReplayCoverageScan,{props:{lotteryType:'BIG_LOTTO'}}); await fill(w)
  await w.get('form').trigger('submit'); await flushPromises(); expect(w.get('[role="alert"]').text()).toContain('503')
  await w.get('form').trigger('submit'); await flushPromises(); expect(w.text()).toContain('沒有可見來源期別'); expect(w.text()).toContain('無法計算覆蓋率或判斷是否缺期'); expect(w.text()).not.toContain('此頁沒有缺口'); expect(w.text()).not.toContain('缺口 0 筆'); expect(w.text()).not.toContain('完成 0／0')
})
it('preserves global totals on an empty page and resets query to first page', async () => {
  scan.mockResolvedValueOnce(result(0,25)).mockResolvedValueOnce(result(20,20)).mockResolvedValueOnce(result())
  const w=mount(ReplayCoverageScan,{props:{lotteryType:'BIG_LOTTO'}}); await fill(w)
  await w.get('form').trigger('submit'); await flushPromises(); await w.findAll('button').find(b => b.text() === '下一頁')!.trigger('click'); await flushPromises()
  expect(w.text()).toContain('來源期數 5'); expect(w.text()).toContain('缺口 20 筆'); expect(w.text()).toContain('此頁沒有缺口')
  await w.get('[aria-label="策略 1 ID"]').setValue('new'); await w.get('form').trigger('submit'); await flushPromises()
  expect(scan.mock.calls[2]?.[0].offset).toBe(0)
})
it('ignores an older response even when the request ignores abort', async () => {
  let resolveOld!: (v: ReturnType<typeof result>) => void
  scan.mockImplementationOnce(() => new Promise(resolve => { resolveOld=resolve })).mockResolvedValueOnce(result())
  const w=mount(ReplayCoverageScan,{props:{lotteryType:'BIG_LOTTO'}}); await fill(w)
  await w.get('form').trigger('submit'); await w.get('[aria-label="策略 1 ID"]').setValue('new'); await w.get('form').trigger('submit'); await flushPromises()
  resolveOld(result(0,25)); await flushPromises(); expect(w.text()).toContain('沒有可見來源期別'); expect(w.text()).not.toContain('來源期數 5')
})

it.each(['ID', '版本'])('rejects a missing strategy %s without sending an HTTP request', async (field) => {
  const actual = await vi.importActual<typeof import('../src/api/replayBackfill')>('../src/api/replayBackfill')
  scan.mockImplementation(actual.scanReplayCoverage)
  const fetcher = vi.fn()
  vi.stubGlobal('fetch', fetcher)
  const w = mount(ReplayCoverageScan, { props: { lotteryType: 'BIG_LOTTO' } }); await fill(w)
  await w.get(`[aria-label="策略 1 ${field}"]`).setValue('  ')
  await w.get('form').trigger('submit'); await flushPromises()
  expect(w.get('[role="alert"]').text()).toContain('五組不同策略 ID／版本')
  expect(fetcher).not.toHaveBeenCalled()
  vi.unstubAllGlobals()
})

it('shows full denominators and each strategy count when all cells are complete', async () => {
  const complete = { ...result(), source_target_count: 5, expected_cell_count: 25, complete_cell_count: 25, incomplete_cell_count: 0, complete_coverage_percent: 100, status_counts: { COMPLETE: 25 }, strategy_counts: Object.fromEntries(Array.from({length: 5}, (_, i) => [`s${i}@v1`, { complete: 5, incomplete: 0, execution_versions: [], dataset_identities: [] }])), total_count: 0, items: [] }
  scan.mockResolvedValueOnce(complete)
  const w = mount(ReplayCoverageScan, { props: { lotteryType: 'BIG_LOTTO' } }); await fill(w)
  await w.get('form').trigger('submit'); await flushPromises()
  expect(w.text()).toContain('來源期數 5；預期 cell 25；完成 25／25；未完成 0／25；覆蓋 100.0%')
  for (let i = 0; i < 5; i++) expect(w.text()).toContain(`s${i}@v1：完成 5／5，缺口 0／5`)
  expect(w.text()).toContain('此頁沒有缺口'); expect(w.text()).toContain('缺口 0 筆')
  expect(w.find('tbody').exists()).toBe(false)
})

it.each(['422', '503', 'malformed'])('clears the old result and recovers with unchanged query after %s', async (failure) => {
  const actual = await vi.importActual<typeof import('../src/api/replayBackfill')>('../src/api/replayBackfill')
  scan.mockImplementation(actual.scanReplayCoverage)
  const valid = { ...result(), source_target_count: 5, expected_cell_count: 25, complete_cell_count: 25, complete_coverage_percent: 100, status_counts: { COMPLETE: 25 }, strategy_counts: Object.fromEntries(Array.from({length: 5}, (_, i) => [`s${i}@v1`, { complete: 5, incomplete: 0, execution_versions: [], dataset_identities: [] }])) }
  const failedResponse = failure === 'malformed' ? new Response('{}') : new Response('{}', { status: Number(failure) })
  const fetcher = vi.fn().mockResolvedValueOnce(new Response(JSON.stringify(valid))).mockResolvedValueOnce(failedResponse).mockResolvedValueOnce(new Response(JSON.stringify(valid)))
  vi.stubGlobal('fetch', fetcher)
  const w = mount(ReplayCoverageScan, { props: { lotteryType: 'BIG_LOTTO' } }); await fill(w)
  await w.get('form').trigger('submit'); await flushPromises(); expect(w.text()).toContain('完成 25／25')
  await w.get('form').trigger('submit'); await flushPromises()
  expect(w.find('[role="alert"]').exists()).toBe(true); expect(w.text()).not.toContain('完成 25／25'); expect(w.text()).not.toContain('s0@v1：完成')
  await w.get('form').trigger('submit'); await flushPromises()
  expect(w.find('[role="alert"]').exists()).toBe(false); expect(w.text()).toContain('完成 25／25')
  expect(fetcher).toHaveBeenCalledTimes(3); expect(fetcher.mock.calls[0][0]).toBe(fetcher.mock.calls[1][0]); expect(fetcher.mock.calls[1][0]).toBe(fetcher.mock.calls[2][0])
  vi.unstubAllGlobals()
})

const catalog = [
  ...Array.from({ length: 5 }, (_, i) => ({ lottery_type: 'BIG_LOTTO' as const, strategy_id: `s${i}`, strategy_version: 'v1', display_name: `策略名稱 ${i}` })),
  { lottery_type: 'BIG_LOTTO' as const, strategy_id: 's0', strategy_version: 'v2', display_name: '策略名稱 0 新版' },
  { lottery_type: 'BIG_LOTTO' as const, strategy_id: 's0', strategy_version: 'v1', display_name: '策略名稱 0' },
  { lottery_type: 'POWER_LOTTO' as const, strategy_id: 'power', strategy_version: 'v1', display_name: '另一彩種' },
  { lottery_type: 'BIG_LOTTO' as const, strategy_id: 'unknown', strategy_version: null, display_name: '版本不明' },
]

it('selects exact catalog identities, retains selected options while searching, and scans only on submit', async () => {
  scan.mockResolvedValueOnce(result())
  const w = mount(ReplayCoverageScan, { props: { lotteryType: 'BIG_LOTTO', availableStrategies: catalog } })
  const first = w.get<HTMLSelectElement>('[aria-label="從清冊選擇策略 1"]')
  const values = first.findAll('option').map((option) => (option.element as HTMLOptionElement).value)
  expect(values.filter((value) => value === JSON.stringify(['s0', 'v1']))).toHaveLength(1)
  expect(values).toContain(JSON.stringify(['s0', 'v2']))
  expect(values).not.toContain(JSON.stringify(['power', 'v1']))
  expect(w.text()).not.toContain('版本不明')

  await first.setValue(JSON.stringify(['s0', 'v2']))
  expect((w.get<HTMLInputElement>('[aria-label="策略 1 ID"]').element).value).toBe('s0')
  expect((w.get<HTMLInputElement>('[aria-label="策略 1 版本"]').element).value).toBe('v2')
  await w.get('[aria-label="搜尋掃描策略"]').setValue('名稱 3')
  expect((first.element).value).toBe(JSON.stringify(['s0', 'v2']))
  expect(first.text()).toContain('策略名稱 3')
  expect(first.text()).not.toContain('策略名稱 4')
  await w.get('[aria-label="搜尋掃描策略"]').setValue('')
  for (let i = 1; i < 5; i++) {
    await w.get(`[aria-label="從清冊選擇策略 ${i + 1}"]`).setValue(JSON.stringify([`s${i}`, 'v1']))
  }
  await w.get('[aria-label="掃描開始日期"]').setValue('2020-01-01')
  await w.get('[aria-label="掃描結束日期"]').setValue('2020-01-02')
  expect(scan).not.toHaveBeenCalled()
  await w.get('form').trigger('submit')
  await flushPromises()
  expect(scan).toHaveBeenCalledOnce()
  expect(scan.mock.calls[0]?.[0].strategies).toEqual([
    { id: 's0', version: 'v2' },
    ...Array.from({ length: 4 }, (_, i) => ({ id: `s${i + 1}`, version: 'v1' })),
  ])
  expect(w.text()).toContain('目前一次掃描需要五組不同策略')
})

it('clears selected identities and invalidates a pending scan when the lottery changes', async () => {
  let resolveOld!: (value: ReturnType<typeof result>) => void
  scan.mockImplementationOnce(() => new Promise((resolve) => { resolveOld = resolve }))
  const w = mount(ReplayCoverageScan, { props: { lotteryType: 'BIG_LOTTO', availableStrategies: catalog } })
  await fill(w)
  await w.get('form').trigger('submit')
  const signal = scan.mock.calls[0]?.[1]
  await w.setProps({ lotteryType: 'POWER_LOTTO' })
  expect(signal?.aborted).toBe(true)
  expect((w.get<HTMLInputElement>('[aria-label="策略 1 ID"]').element).value).toBe('')
  expect((w.get<HTMLInputElement>('[aria-label="策略 1 版本"]').element).value).toBe('')
  expect(w.get('[aria-label="從清冊選擇策略 1"]').text()).toContain('另一彩種')
  expect(w.get('[aria-label="從清冊選擇策略 1"]').text()).not.toContain('策略名稱 0')
  resolveOld(result(0, 25))
  await flushPromises()
  expect(w.text()).not.toContain('來源期數 5')
})

it('keeps a selected or manually entered identity visible if the catalog no longer contains it', async () => {
  const w = mount(ReplayCoverageScan, { props: { lotteryType: 'BIG_LOTTO', availableStrategies: catalog } })
  await w.get('[aria-label="從清冊選擇策略 1"]').setValue(JSON.stringify(['s0', 'v2']))
  expect(w.find('.manual-identity').exists()).toBe(false)
  await w.setProps({ availableStrategies: [] })
  expect(w.get('.manual-identity').text()).toBe('目前輸入：s0 · v2')
  expect((w.get<HTMLSelectElement>('[aria-label="從清冊選擇策略 1"]').element).value).toBe('')
  await w.get('[aria-label="策略 1 ID"]').setValue('custom-id')
  await w.get('[aria-label="策略 1 版本"]').setValue('')
  expect(w.get('.manual-identity').text()).toBe('目前輸入：custom-id · 未填版本')
  expect(scan).not.toHaveBeenCalled()
})
