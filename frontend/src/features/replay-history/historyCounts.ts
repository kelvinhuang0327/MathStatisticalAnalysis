export interface HistoryCounts {
  persistedCellCount: number | null
  savedPredictionCellCount: number | null
  executionStatusCounts: Record<string, number> | null
}

const executionStatusLabels: Record<string, string> = {
  COMPLETE: '有票',
  FAILED: '執行失敗',
  NOT_ELIGIBLE: '未符合執行條件',
  TYPED_CLOSURE: '已關閉',
  MISSING: '缺少紀錄',
  PARTIAL: '部分紀錄',
  ARTIFACT_ONLY: '僅有研究產物',
}

export function historyStatusCountsLabel(counts: HistoryCounts | null): string {
  if (!counts || counts.persistedCellCount === null || counts.executionStatusCounts === null) {
    return '尚未計算'
  }
  return Object.entries(counts.executionStatusCounts)
    .filter(([, count]) => count > 0)
    .map(([status, count]) => `${executionStatusLabels[status] ?? status} ${count.toLocaleString('zh-TW')} 期`)
    .join('、') || '0 期'
}

export function historyCountsContradiction(
  counts: HistoryCounts | null,
  exactTotal: number,
  status: string | null,
): string | null {
  if (!counts || counts.persistedCellCount === null || counts.savedPredictionCellCount === null ||
      counts.executionStatusCounts === null) return null

  const conflicts: string[] = []
  const statusTotal = Object.values(counts.executionStatusCounts).reduce((sum, count) => sum + count, 0)
  if (statusTotal !== counts.persistedCellCount) {
    conflicts.push(`各狀態合計 ${statusTotal.toLocaleString('zh-TW')} 期，但 persisted_cell_count 為 ${counts.persistedCellCount.toLocaleString('zh-TW')} 期`)
  }
  if (counts.savedPredictionCellCount > exactTotal) {
    conflicts.push(`已保存預測 ${counts.savedPredictionCellCount.toLocaleString('zh-TW')} 期多於 API 總數`)
  }
  if (exactTotal === 0 && (counts.persistedCellCount > 0 || counts.savedPredictionCellCount > 0 || status === 'HAS_HISTORY')) {
    conflicts.push('API 總數為 0，但清單有歷史資料')
  }
  if (exactTotal > 0 && (status === 'NO_HISTORY' || status === 'NOT_SELECTED_IN_RUN')) {
    conflicts.push('同一 Run 有資料，但清單標示無歷史資料')
  }
  return conflicts.length ? `狀態矛盾：${conflicts.join('；')}` : null
}

export function unlistedHistoryCount(counts: HistoryCounts | null, exactTotal: number): number {
  return counts?.persistedCellCount === null || counts?.persistedCellCount === undefined
    ? 0
    : Math.max(0, exactTotal - counts.persistedCellCount)
}
