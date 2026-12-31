// @vitest-environment jsdom
import { flushPromises, shallowMount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import * as api from '../src/api/rankingMatrix'
import * as structural from '../src/api/strategyMatrixStructural'
import type { MatrixRow, RankingRow } from '../src/api/rankingMatrix'
import ErrorState from '../src/components/ErrorState.vue'
import RankingTable from '../src/features/ranking-matrix/components/RankingTable.vue'
import MultiTicketMatrix from '../src/features/ranking-matrix/components/MultiTicketMatrix.vue'
import RankingMatrixPage from '../src/features/ranking-matrix/RankingMatrixPage.vue'

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}
const row = { strategyId: 'strategy-a', displayName: 'Strategy A', methodFamily: 'test',
  lifecycleStatus: 'ACTIVE', officialRank: 1, officialAnyPrizeRate: 0.2,
  baselineDelta: 0.01, isAvailable: true, warningCodes: [] } as RankingRow
const matrix = [{ strategyId: 'strategy-a', displayName: 'Strategy A', methodFamily: 'test',
  lifecycleStatus: 'ACTIVE', cells: {} }] as unknown as MatrixRow[]
let wrapper: ReturnType<typeof shallowMount> | undefined
beforeEach(() => {
  vi.spyOn(api, 'fetchCrossWindowData').mockResolvedValue({
    lotteryType: 'BIG_LOTTO', ticketCount: 5, strategyId: 'strategy-a', displayName: 'Strategy A', points: [],
  })
  vi.spyOn(structural, 'queryStrategyMatrixStructural').mockResolvedValue({ cells: [] })
})
afterEach(() => { wrapper?.unmount(); wrapper = undefined; vi.restoreAllMocks() })
function mountPage() {
  wrapper = shallowMount(RankingMatrixPage, {
    global: { stubs: { SectionHeader: { template: '<section><slot name="actions" /></section>' } } },
  })
  return wrapper
}

describe('independent ranking and matrix loads', () => {
  it('loads the table first and requests the matrix only on demand', async () => {
    const ranking = deferred<RankingRow[]>()
    const detail = deferred<MatrixRow[]>()
    const rankingRequest = vi.spyOn(api, 'fetchRankingData').mockReturnValue(ranking.promise)
    const matrixRequest = vi.spyOn(api, 'fetchMultiTicketMatrix').mockReturnValue(detail.promise)
    const page = mountPage()
    await page.get('[data-testid="view-table-btn"]').trigger('click')
    expect(rankingRequest).toHaveBeenCalledTimes(1)
    expect(matrixRequest).not.toHaveBeenCalled()
    ranking.resolve([row]); await flushPromises()
    expect(page.getComponent(RankingTable).props('rows')).toEqual([row])
    await page.get('[data-testid="view-matrix-btn"]').trigger('click')
    expect(matrixRequest).toHaveBeenCalledTimes(1)
    expect(page.find('[data-testid="page-loading-skeleton"]').exists()).toBe(true)
    detail.resolve(matrix); await flushPromises()
    expect(page.getComponent(MultiTicketMatrix).props('rows')).toEqual(matrix)
    await page.get('[data-testid="view-table-btn"]').trigger('click')
    expect(page.getComponent(RankingTable).props('rows')).toEqual([row])
    await page.get('[data-testid="view-matrix-btn"]').trigger('click')
    expect(matrixRequest).toHaveBeenCalledTimes(1)
  })

  it('shows a completed matrix even if the table request fails', async () => {
    const ranking = deferred<RankingRow[]>()
    vi.spyOn(api, 'fetchRankingData').mockReturnValue(ranking.promise)
    vi.spyOn(api, 'fetchMultiTicketMatrix').mockResolvedValue(matrix)
    const page = mountPage()
    await page.get('[data-testid="view-matrix-btn"]').trigger('click')
    ranking.reject(new Error('table failed')); await flushPromises()
    expect(page.getComponent(MultiTicketMatrix).props('rows')).toEqual(matrix)
    expect(page.find('[data-testid="page-error-state"]').exists()).toBe(false)
    await page.get('[data-testid="view-table-btn"]').trigger('click')
    expect(page.getComponent(ErrorState).props('message')).toContain('table failed')
  })

  it('keeps matrix errors separate and retries only the matrix', async () => {
    const rankingRequest = vi.spyOn(api, 'fetchRankingData').mockResolvedValue([row])
    const matrixRequest = vi.spyOn(api, 'fetchMultiTicketMatrix')
      .mockRejectedValueOnce(new Error('matrix failed')).mockResolvedValueOnce(matrix)
    const page = mountPage()
    await page.get('[data-testid="view-table-btn"]').trigger('click'); await flushPromises()
    await page.get('[data-testid="view-matrix-btn"]').trigger('click'); await flushPromises()
    expect(page.getComponent(ErrorState).props('message')).toContain('matrix failed')
    page.getComponent(ErrorState).vm.$emit('retry'); await flushPromises()
    expect(matrixRequest).toHaveBeenCalledTimes(2)
    expect(rankingRequest).toHaveBeenCalledTimes(1)
    expect(page.getComponent(MultiTicketMatrix).props('rows')).toEqual(matrix)
    await page.get('[data-testid="view-table-btn"]').trigger('click')
    expect(page.getComponent(RankingTable).props('rows')).toEqual([row])
  })

  it('aborts outdated windows and ignores late responses', async () => {
    vi.spyOn(api, 'fetchRankingData').mockResolvedValue([row])
    const first = deferred<MatrixRow[]>(), second = deferred<MatrixRow[]>()
    const matrixRequest = vi.spyOn(api, 'fetchMultiTicketMatrix')
      .mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise)
    const page = mountPage()
    await page.get('[data-testid="view-matrix-btn"]').trigger('click'); await flushPromises()
    const oldSignal = matrixRequest.mock.calls[0]![2]!
    await page.get('[data-testid="window-btn-50"]').trigger('click'); await flushPromises()
    expect(oldSignal.aborted).toBe(true)
    expect(matrixRequest).toHaveBeenCalledTimes(2)
    const current = [{ ...matrix[0]!, strategyId: 'new-window' }]
    second.resolve(current); await flushPromises()
    first.resolve(matrix); await flushPromises()
    expect(page.getComponent(MultiTicketMatrix).props('rows')).toEqual(current)
  })

  it('keeps the table on the newest selected window when an older result arrives late', async () => {
    const first = deferred<RankingRow[]>(), second = deferred<RankingRow[]>()
    const rankingRequest = vi.spyOn(api, 'fetchRankingData')
      .mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise)
    const matrixRequest = vi.spyOn(api, 'fetchMultiTicketMatrix').mockResolvedValue(matrix)
    const page = mountPage()
    await page.get('[data-testid="view-table-btn"]').trigger('click')
    const oldSignal = rankingRequest.mock.calls[0]![3]!
    await page.get('[data-testid="window-btn-50"]').trigger('click'); await flushPromises()
    expect(oldSignal.aborted).toBe(true)
    const current = { ...row, strategyId: 'new-window' }
    second.resolve([current]); await flushPromises()
    first.resolve([row]); await flushPromises()
    expect(page.getComponent(RankingTable).props('rows')).toEqual([current])
    expect(matrixRequest).not.toHaveBeenCalled()
  })

  it('does not reload the matrix when only the selected ticket count changes', async () => {
    vi.spyOn(api, 'fetchRankingData').mockResolvedValue([row])
    const matrixRequest = vi.spyOn(api, 'fetchMultiTicketMatrix').mockResolvedValue(matrix)
    const page = mountPage()
    await page.get('[data-testid="view-matrix-btn"]').trigger('click'); await flushPromises()
    await page.get('[data-testid="ticket-btn-10"]').trigger('click'); await flushPromises()
    expect(matrixRequest).toHaveBeenCalledTimes(1)
    expect(page.getComponent(MultiTicketMatrix).props('rows')).toEqual(matrix)
  })

  it('cancels unfinished matrix loads on exit and avoids loading them on table ticket changes', async () => {
    vi.spyOn(api, 'fetchRankingData').mockResolvedValue([row])
    const first = deferred<MatrixRow[]>()
    const matrixRequest = vi.spyOn(api, 'fetchMultiTicketMatrix').mockReturnValue(first.promise)
    const page = mountPage()
    await page.get('[data-testid="view-matrix-btn"]').trigger('click'); await flushPromises()
    const signal = matrixRequest.mock.calls[0]![2]!
    await page.get('[data-testid="view-table-btn"]').trigger('click')
    expect(signal.aborted).toBe(true)
    first.resolve(matrix); await flushPromises()
    await page.get('[data-testid="ticket-btn-10"]').trigger('click'); await flushPromises()
    expect(matrixRequest).toHaveBeenCalledTimes(1)
    expect(page.getComponent(RankingTable).exists()).toBe(true)
  })

  it('restarts an unfinished matrix after leaving for the official view', async () => {
    vi.spyOn(api, 'fetchRankingData').mockResolvedValue([row])
    const first = deferred<MatrixRow[]>()
    const matrixRequest = vi.spyOn(api, 'fetchMultiTicketMatrix')
      .mockReturnValueOnce(first.promise).mockResolvedValueOnce(matrix)
    const page = mountPage()
    await page.get('[data-testid="view-matrix-btn"]').trigger('click'); await flushPromises()
    const signal = matrixRequest.mock.calls[0]![2]!
    await page.get('[data-testid="view-official-btn"]').trigger('click')
    expect(signal.aborted).toBe(true)
    first.resolve([{ ...matrix[0]!, strategyId: 'late-result' }]); await flushPromises()
    await page.get('[data-testid="view-matrix-btn"]').trigger('click'); await flushPromises()
    expect(matrixRequest).toHaveBeenCalledTimes(2)
    expect(page.getComponent(MultiTicketMatrix).props('rows')).toEqual(matrix)
  })
})
