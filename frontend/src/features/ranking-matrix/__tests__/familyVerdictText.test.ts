import { describe, expect, it } from 'vitest'
import { renderBestTest, renderFamilyVerdict, type FamilyVerdict } from '../familyVerdictText'

function verdict(overrides: Partial<FamilyVerdict> = {}): FamilyVerdict {
  return {
    verdict: 'NO_EDGE',
    alpha: 0.05,
    ranked: 4,
    tested: 3,
    layout_above_random: 2,
    holm_significant: 0,
    bh_significant: 0,
    best: null,
    ...overrides,
  }
}

describe('family verdict text', () => {
  it('separates structural expectation, observed outcome, tested count, total rank count, and page Holm scope', () => {
    const result = verdict({ ranked: 7, tested: 5, layout_above_random: 3 })
    const text = renderFamilyVerdict(result)

    expect(text).toContain('全頁排名 7 列；可檢定 5 組')
    expect(text).toContain('結構期望：3 列的精確期望高於隨機選票基準')
    expect(text).toContain('觀測結果：沒有預測增益通過全頁 Holm')
    expect(text).toContain('Holm 範圍：全頁排名中的 5 組可檢定票組')
    expect(text).toContain('0/5 組通過')
  })

  it('reports zero testable rows without inventing a Holm denominator or p-value', () => {
    const result = verdict({ ranked: 3, tested: 0, layout_above_random: 2, best: null })
    const text = renderFamilyVerdict(result)

    expect(text).toContain('全頁排名 3 列；可檢定 0 組')
    expect(text).toContain('無 Holm 檢定分母')
    expect(text).toContain('沒有可檢定票組，不能評估預測增益')
    expect(renderBestTest(result)).toBe('')
  })

  it('describes a fully untestable ranked page as distinct from an empty page', () => {
    const text = renderFamilyVerdict(verdict({ ranked: 4, tested: 0, layout_above_random: 0 }))

    expect(text).toContain('全頁排名 4 列')
    expect(text).toContain('目前 0 組可檢定')
    expect(text).not.toContain('全頁排名 0 列')
  })

  it('handles an empty page with zero counts', () => {
    const text = renderFamilyVerdict(verdict({
      verdict: 'NOT_ENOUGH_DATA',
      ranked: 0,
      tested: 0,
      layout_above_random: 0,
    }))

    expect(text).toContain('全頁排名 0 列；可檢定 0 組')
    expect(text).toContain('無 Holm 檢定分母')
    expect(text).toContain('可用資料不足，不能判定預測效果')
  })

  it('renders a singleton with its own one-row Holm denominator', () => {
    const text = renderFamilyVerdict(verdict({ ranked: 1, tested: 1, holm_significant: 1 }))

    expect(text).toContain('全頁排名 1 列；可檢定 1 組')
    expect(text).toContain('全頁排名中的 1 組可檢定票組')
    expect(text).toContain('1/1 組通過')
  })

  it('keeps a significant observed residual distinct from the random-ticket baseline', () => {
    const text = renderFamilyVerdict(verdict({
      verdict: 'PREDICTION_SIGNIFICANT',
      ranked: 1,
      tested: 1,
      holm_significant: 1,
    }))

    expect(text).toContain('觀測成功率高於各自的精確結構期望')
    expect(text).toContain('不代表觀測成功率高於隨機選票基準')
  })

  it('labels the best p-value row without calling it the top-ranked strategy', () => {
    const text = renderBestTest(verdict({
      bh_significant: 2,
      best: {
        strategy_id: 'strategy-a',
        strategy_name: '策略 A',
        ticket_count: 3,
        predictive_gain: 0.02,
        p_value: 0.0000123,
        p_holm: 0.0000492,
      },
    }))

    expect(text).toContain('本頁原始 p 值最低的策略：策略 A（3 注）')
    expect(text).toContain('較寬鬆的 BH 校正顯著 2 組')
    expect(text).toContain('不是全頁排名第一或效果最佳')
  })
})
