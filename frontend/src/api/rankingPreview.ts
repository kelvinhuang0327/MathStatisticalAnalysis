export type LotteryType = 'BIG_LOTTO' | 'POWER_LOTTO' | 'DAILY_539'
export type RankingWindow = 'FULL' | 'RECENT_750' | 'RECENT_300' | 'RECENT_50'

export interface RankingRow {
  failed_count?: number
  not_eligible_count?: number
  warmup_excluded_count?: number
  [key: string]: unknown
}

export interface RankingPreviewResponse {
  lottery_type: LotteryType
  window: RankingWindow
  items: RankingRow[]
  excluded_items?: RankingRow[] | null
  eligibility_summary: unknown
  run_diagnostics?: unknown[]
  family_verdict: unknown
  [key: string]: unknown
}

export type RankingPreviewErrorKind = 'NETWORK' | 'HTTP_ERROR' | 'MALFORMED_RESPONSE'

export class RankingPreviewError extends Error {
  readonly kind: RankingPreviewErrorKind
  readonly status: number | null

  constructor(kind: RankingPreviewErrorKind, message: string, status: number | null = null) {
    super(message)
    this.kind = kind
    this.status = status
    this.name = 'RankingPreviewError'
  }
}

function nonNegativeCount(value: unknown): number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? value : 0
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

/**
 * Explicit opt-in preview route. It performs one GET and never records exclusions.
 * The caller must pass a transport that is already restricted to its intended endpoint.
 */
export async function fetchOfficialRankingReadOnlyPreview(
  lottery: LotteryType,
  window: RankingWindow,
  request: typeof fetch = fetch,
): Promise<RankingPreviewResponse> {
  const query = new URLSearchParams({ lottery_type: lottery, window, include_excluded: 'true' })
  let response: Response
  try {
    response = await request(`/api/v1/replay-backfill/official-ranking/readonly-preview?${query}`, { method: 'GET' })
  } catch {
    throw new RankingPreviewError('NETWORK', '唯讀排行預覽 GET 失敗')
  }
  if (!response.ok) {
    throw new RankingPreviewError('HTTP_ERROR', `唯讀排行預覽失敗（${response.status}）`, response.status)
  }

  let payload: unknown
  try {
    payload = await response.json()
  } catch {
    throw new RankingPreviewError('MALFORMED_RESPONSE', '唯讀排行預覽回應不是有效 JSON')
  }
  if (!isRecord(payload)
      || payload.lottery_type !== lottery
      || payload.window !== window
      || !Array.isArray(payload.items)
      || (payload.excluded_items !== undefined && payload.excluded_items !== null && !Array.isArray(payload.excluded_items))
      || !isRecord(payload.eligibility_summary)
      || (payload.run_diagnostics !== undefined && !Array.isArray(payload.run_diagnostics))
      || !isRecord(payload.family_verdict)) {
    throw new RankingPreviewError('MALFORMED_RESPONSE', '唯讀排行預覽回應缺少必要資料或與請求不符')
  }

  return {
    ...payload,
    run_diagnostics: payload.run_diagnostics ?? [],
    items: payload.items.map((row) => {
      if (!isRecord(row)) throw new RankingPreviewError('MALFORMED_RESPONSE', '排行 items 含無效資料列')
      return {
        ...row,
        failed_count: nonNegativeCount(row.failed_count),
        not_eligible_count: nonNegativeCount(row.not_eligible_count),
        warmup_excluded_count: nonNegativeCount(row.warmup_excluded_count),
      }
    }),
    excluded_items: payload.excluded_items,
  } as RankingPreviewResponse
}

/** Testable mirror of the existing write-capable route behavior, kept separate from preview. */
export async function fetchOfficialRankingWithExclusionRecording(
  lottery: LotteryType,
  window: RankingWindow,
  request: typeof fetch,
): Promise<RankingPreviewResponse> {
  const result = await fetchOfficialRankingReadOnlyPreview(lottery, window, request)
  const exclusions = (result.excluded_items ?? []).flatMap((row) => {
    const reason = row.ranking_exclusion_reason
    return reason === null || reason === undefined
      ? []
      : [{ ...row, lottery_type: lottery, evaluation_window: window, exclusion_reason: reason }]
  })
  if (exclusions.length > 0) {
    const saved = await request('/api/experiment-results/ranking-exclusions', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ items: exclusions }),
    })
    if (!saved.ok) {
      throw new RankingPreviewError('HTTP_ERROR', `排行排除紀錄寫入實驗結果區失敗（${saved.status}）`, saved.status)
    }
  }
  return result
}
