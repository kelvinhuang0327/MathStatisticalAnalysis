import { describe, expect, it } from 'vitest'

import realStatusCounts from './fixtures/replay-history-status-counts-20261224.json'
import { historyCountsContradiction, historyStatusCountsLabel, unlistedHistoryCount, type HistoryCounts } from '../src/features/replay-history/historyCounts'

describe('replay history status counts', () => {
  it('reconciles all 54 real BIG_LOTTO versions without false contradiction banners', () => {
    const groups = new Map<string, number>()
    for (const row of realStatusCounts) {
      const key = `${row.strategy_id}\0${row.strategy_version}`
      groups.set(key, (groups.get(key) ?? 0) + row.count)
    }
    expect(groups.size).toBe(54)
    for (const [key, persistedCellCount] of groups) {
      const counts: HistoryCounts = {
        persistedCellCount,
        savedPredictionCellCount: realStatusCounts.filter((row) => `${row.strategy_id}\0${row.strategy_version}` === key && row.execution_status === 'COMPLETE').reduce((sum, row) => sum + row.count, 0),
        executionStatusCounts: Object.fromEntries(realStatusCounts
          .filter((row) => `${row.strategy_id}\0${row.strategy_version}` === key)
          .map((row) => [row.execution_status, row.count])),
      }
      expect(historyCountsContradiction(counts, 2192, 'HAS_HISTORY')).toBeNull()
      expect(Object.values(counts.executionStatusCounts ?? {}).reduce((sum, count) => sum + count, 0)).toBe(persistedCellCount)
      expect(historyStatusCountsLabel(counts)).not.toBe('尚未計算')
    }
  })

  it.each([
    ['saved count exceeds API total', { persistedCellCount: 4, savedPredictionCellCount: 5, executionStatusCounts: { COMPLETE: 4 } }, 4, 'HAS_HISTORY'],
    ['API total is zero while history exists', { persistedCellCount: 1, savedPredictionCellCount: 1, executionStatusCounts: { COMPLETE: 1 } }, 0, 'HAS_HISTORY'],
    ['same Run has data while list says no history', { persistedCellCount: 1, savedPredictionCellCount: 1, executionStatusCounts: { COMPLETE: 1 } }, 1, 'NO_HISTORY'],
    ['same Run has data while the version is not in the Run', { persistedCellCount: 0, savedPredictionCellCount: 0, executionStatusCounts: {} }, 1, 'NOT_SELECTED_IN_RUN'],
    ['status counts differ from persisted count', { persistedCellCount: 3, savedPredictionCellCount: 2, executionStatusCounts: { COMPLETE: 2 } }, 2, 'HAS_HISTORY'],
  ])('preserves a real contradiction: %s', (_caseName, counts, total, status) => {
    expect(historyCountsContradiction(counts, total, status)).toContain('狀態矛盾')
  })

  it('reports API periods outside list statistics without contradiction', () => {
    const counts: HistoryCounts = { persistedCellCount: 2093, savedPredictionCellCount: 1935, executionStatusCounts: { COMPLETE: 1935, FAILED: 108, NOT_ELIGIBLE: 50 } }
    expect(historyCountsContradiction(counts, 2192, 'HAS_HISTORY')).toBeNull()
    expect(unlistedHistoryCount(counts, 2192)).toBe(99)
  })

  it('reports missing or null counts as not computed', () => {
    expect(historyCountsContradiction(null, 2, 'HAS_HISTORY')).toBeNull()
    expect(historyCountsContradiction({ persistedCellCount: null, savedPredictionCellCount: null, executionStatusCounts: null }, 2, 'NO_HISTORY')).toBeNull()
    expect(historyStatusCountsLabel(null)).toBe('尚未計算')
  })
})
