import { afterEach, describe, expect, it, vi } from 'vitest'
import { scanReplayCoverage } from '../src/api/replayBackfill'
const strategies = Array.from({ length: 5 }, (_, i) => ({ id: `s${i}`, version: 'v1' }))
const query = { lotteryType: 'BIG_LOTTO' as const, startDate: '2020-01-01', endDate: '2020-01-02', strategies, limit: 20, offset: 0 }
const fixture = () => ({ lottery_type: 'BIG_LOTTO', window_start_date: '2020-01-01', window_end_date: '2020-01-02', selection_end_draw_id: 100, hidden_after_selection_count: 0, source_target_count: 1, expected_cell_count: 5, complete_cell_count: 4, incomplete_cell_count: 1, complete_coverage_percent: 80, status_counts: { COMPLETE: 4, MISSING: 1 }, strategy_counts: Object.fromEntries(strategies.map((s, i) => [`${s.id}@${s.version}`, { complete: i ? 1 : 0, incomplete: i ? 0 : 1, execution_versions: [], dataset_identities: [] }])), orphan_replay_row_count: 2, items: [{ target_draw_id: '1', target_draw_date: '2020-01-01', strategy_id: 's0', strategy_version: 'v1', status: 'MISSING', reason: 'NO_SAVED_CELL', existing_records: [] }], total_count: 1, limit: 20, offset: 0, next_offset: null })
afterEach(() => vi.unstubAllGlobals())
describe('coverage scan', () => {
  it('maps query and preserves counts', async () => {
    const fetcher = vi.fn().mockResolvedValue(new Response(JSON.stringify(fixture())))
    vi.stubGlobal('fetch', fetcher)
    expect(await scanReplayCoverage(query)).toMatchObject({ source_target_count: 1, incomplete_cell_count: 1, orphan_replay_row_count: 2 })
    const params = new URL(fetcher.mock.calls[0][0], 'http://localhost').searchParams
    expect(params.getAll('strategy_id')).toEqual(strategies.map(s => s.id))
    expect(params.getAll('strategy_version')).toEqual(strategies.map(s => s.version))
    expect(params.get('offset')).toBe('0')
  })
  it('rejects invalid query, malformed and HTTP errors', async () => {
    await expect(scanReplayCoverage({ ...query, startDate: '2020-02-30' })).rejects.toThrow()
    await expect(scanReplayCoverage({ ...query, strategies: Array(5).fill(strategies[0]) })).rejects.toThrow()
    vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(new Response('{}')).mockResolvedValueOnce(new Response('{}', { status: 422 })).mockResolvedValueOnce(new Response('{}', { status: 503 })))
    await expect(scanReplayCoverage(query)).rejects.toMatchObject({ status: 502 })
    await expect(scanReplayCoverage(query)).rejects.toMatchObject({ status: 422 })
    await expect(scanReplayCoverage(query)).rejects.toMatchObject({ status: 503 })
  })
})
it('accepts an empty page while retaining global totals and zero-source response', async () => {
  const emptyPage = { ...fixture(), items: [], offset: 20, next_offset: null }
  const zero = { ...fixture(), source_target_count: 0, expected_cell_count: 0, complete_cell_count: 0, incomplete_cell_count: 0, complete_coverage_percent: 0, status_counts: {}, strategy_counts: Object.fromEntries(strategies.map(s => [`${s.id}@${s.version}`, { complete: 0, incomplete: 0, execution_versions: [], dataset_identities: [] }])), items: [], total_count: 0, orphan_replay_row_count: 0 }
  vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(new Response(JSON.stringify(emptyPage))).mockResolvedValueOnce(new Response(JSON.stringify(zero))))
  expect(await scanReplayCoverage({ ...query, offset: 20 })).toMatchObject({ source_target_count: 1, incomplete_cell_count: 1, items: [] })
  expect(await scanReplayCoverage(query)).toMatchObject({ source_target_count: 0, expected_cell_count: 0, items: [] })
})

it('accepts a nonempty source window narrower than the requested date range', async () => {
  const narrow = { ...fixture(), window_start_date: '2020-01-01', window_end_date: '2020-01-01', hidden_after_selection_count: 2 }
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify(narrow))))
  expect(await scanReplayCoverage(query)).toMatchObject({ window_end_date: '2020-01-01', hidden_after_selection_count: 2 })
})

it.each([
  ['window before the request', { ...fixture(), window_start_date: '2019-12-31' }],
  ['window after the request', { ...fixture(), window_end_date: '2020-01-03' }],
  ['invalid window date', { ...fixture(), window_end_date: '2020-02-30' }],
  ['reversed window', { ...fixture(), window_start_date: '2020-01-02', window_end_date: '2020-01-01' }],
  ['missing selection boundary', { ...fixture(), selection_end_draw_id: null }],
  ['invalid hidden count', { ...fixture(), hidden_after_selection_count: -1 }],
  ['inconsistent percentage', { ...fixture(), complete_coverage_percent: 100 }],
  ['inconsistent status total', { ...fixture(), status_counts: { COMPLETE: 4, MISSING: 0 } }],
  ['inconsistent complete status', { ...fixture(), status_counts: { COMPLETE: 3, MISSING: 2 } }],
  ['inconsistent per-strategy total', { ...fixture(), strategy_counts: { ...fixture().strategy_counts, 's0@v1': { complete: 1, incomplete: 0, execution_versions: [], dataset_identities: [] } } }],
  ['extra strategy', { ...fixture(), strategy_counts: { ...fixture().strategy_counts, 'extra@v1': { complete: 1, incomplete: 0, execution_versions: [], dataset_identities: [] } } }],
  ['item after the selection boundary', { ...fixture(), selection_end_draw_id: 0 }],
  ['item outside the source window', { ...fixture(), items: [{ ...fixture().items[0]!, target_draw_date: '2020-01-03' }] }],
  ['invalid item date', { ...fixture(), items: [{ ...fixture().items[0]!, target_draw_date: 'not-a-date' }] }],
  ['invalid period identity', { ...fixture(), items: [{ ...fixture().items[0]!, target_draw_id: 'bad' }] }],
  ['completed item reported as a gap', { ...fixture(), items: [{ ...fixture().items[0]!, status: 'COMPLETE' }] }],
  ['gap status absent from totals', { ...fixture(), items: [{ ...fixture().items[0]!, status: 'FAILED' }] }],
])('rejects %s rather than showing misleading coverage', async (_name, payload) => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify(payload))))
  await expect(scanReplayCoverage(query)).rejects.toMatchObject({ status: 502 })
})

it('rejects truncated pagination even when the first page itself is valid', async () => {
  const first = fixture()
  const counts = { ...first.strategy_counts, 's1@v1': { complete: 0, incomplete: 1, execution_versions: [], dataset_identities: [] } }
  const truncated = { ...first, complete_cell_count: 3, incomplete_cell_count: 2, complete_coverage_percent: 60, status_counts: { COMPLETE: 3, MISSING: 2 }, strategy_counts: counts, total_count: 2, limit: 1, next_offset: null }
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify(truncated))))
  await expect(scanReplayCoverage({ ...query, limit: 1 })).rejects.toMatchObject({ status: 502 })
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify({ ...truncated, next_offset: 1 }))))
  expect((await scanReplayCoverage({ ...query, limit: 1 })).next_offset).toBe(1)
})

it('rejects duplicate missing cells even if aggregate counts match', async () => {
  const first = fixture()
  const counts = { ...first.strategy_counts, 's1@v1': { complete: 0, incomplete: 1, execution_versions: [], dataset_identities: [] } }
  const duplicate = { ...first, complete_cell_count: 3, incomplete_cell_count: 2, complete_coverage_percent: 60, status_counts: { COMPLETE: 3, MISSING: 2 }, strategy_counts: counts, total_count: 2, items: [first.items[0], first.items[0]] }
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify(duplicate))))
  await expect(scanReplayCoverage(query)).rejects.toMatchObject({ status: 502 })
})

it('rejects identities that collide in the server strategy-count keys before fetching', async () => {
  const fetcher = vi.fn()
  vi.stubGlobal('fetch', fetcher)
  const collision = [{ id: 'a@b', version: 'c' }, { id: 'a', version: 'b@c' }, ...strategies.slice(2)]
  await expect(scanReplayCoverage({ ...query, strategies: collision })).rejects.toThrow()
  expect(fetcher).not.toHaveBeenCalled()
})
