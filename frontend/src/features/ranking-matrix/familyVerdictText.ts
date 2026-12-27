/** Display-only text for the pinned family-level ranking verdict. */
export type FamilyVerdictKind =
  | 'PREDICTION_SIGNIFICANT'
  | 'LAYOUT_ONLY'
  | 'NO_EDGE'
  | 'NOT_ENOUGH_DATA'

export interface FamilyVerdict {
  verdict: FamilyVerdictKind
  alpha: number
  /** Number of rows in the complete ranking page. */
  ranked: number
  /** Distinct comparable ticket sequences with enough observations to test. */
  tested: number
  /** Rows whose exact structural expectation exceeds the random-ticket baseline. */
  layout_above_random: number
  /** Ticket sequences that pass Holm within the page's testable family. */
  holm_significant: number
  bh_significant: number
  best: {
    strategy_id: string
    strategy_name: string
    ticket_count: number | null
    predictive_gain: number | null
    p_value: number
    p_holm: number
  } | null
}

function numberText(value: number): string {
  return value < 0.0001 ? value.toExponential(2) : value.toFixed(4)
}

/**
 * Describe structure and observed predictive evidence separately. Counts are
 * supplied by the backend verdict and are never recomputed here.
 */
export function renderFamilyVerdict(verdict: FamilyVerdict): string {
  const counts = `全頁排名 ${verdict.ranked} 列；可檢定 ${verdict.tested} 組。`
  const structure = `結構期望：${verdict.layout_above_random} 列的精確期望高於隨機選票基準。`
  const holm = verdict.tested === 0
    ? `Holm 範圍：全頁排名中的可檢定票組；目前 0 組可檢定（α = ${verdict.alpha}），無 Holm 檢定分母。`
    : `Holm 範圍：全頁排名中的 ${verdict.tested} 組可檢定票組（α = ${verdict.alpha}）；${verdict.holm_significant}/${verdict.tested} 組通過。`
  const observed = verdict.tested === 0
    ? '觀測結果：沒有可檢定票組，不能評估預測增益。'
    : verdict.holm_significant > 0
      ? `觀測結果：${verdict.holm_significant} 組觀測成功率高於各自的精確結構期望，並通過全頁 Holm。這不代表觀測成功率高於隨機選票基準；結構期望另列。`
      : '觀測結果：沒有預測增益通過全頁 Holm；未顯著不證明效果為零。'

  if (verdict.verdict === 'NOT_ENOUGH_DATA') {
    return `${counts}${structure}${holm}${observed}可用資料不足，不能判定預測效果。`
  }
  return `${counts}${structure}${holm}${observed}`
}

export function renderBestTest(verdict: FamilyVerdict): string {
  if (verdict.best === null) return ''
  const name = verdict.best.strategy_name || '未具名策略'
  const tickets = verdict.best.ticket_count === null ? '注數未知' : `${verdict.best.ticket_count} 注`
  return `本頁原始 p 值最低的策略：${name}（${tickets}）；原始 p = ${numberText(verdict.best.p_value)}，Holm p = ${numberText(verdict.best.p_holm)}；較寬鬆的 BH 校正顯著 ${verdict.bh_significant} 組。這不是全頁排名第一或效果最佳的結論。`
}
