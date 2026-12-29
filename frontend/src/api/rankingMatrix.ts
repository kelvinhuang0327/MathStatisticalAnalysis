import type { components } from './generated/openapi'
import { fetchOfficialRankingReadOnlyPreview, isValidOfficialRankingResponse } from './rankingPreview'
import {
  assertB649RecordsShown,
  fetchB649ExactNativeRecords,
  fetchB649MultiTicketRecords,
  fetchB649MultiTicketSummary,
  isB649RecordsWithheld,
  type B649ExactNativeRecord,
  type B649K5Record,
  type B649K5Tie,
  type B649K10Record,
  type B649ExactNativeTicketCount,
  type B649HistoryWindow,
  type B649MultiTicketRecord,
  type B649PrefixCount,
} from './b649MultiTicketRecords'
import {
  getP638CurrentRankings,
  type P638Ranking,
} from './p638Historical'
import {
  listT539Runs,
  getT539Rankings,
  T539HistoricalRequestError,
  type T539Ranking,
} from './t539Historical'
import {
  listStrategies,
  type StrategyView,
} from './strategies'

export type LotteryType = 'BIG_LOTTO' | 'POWER_LOTTO' | 'DAILY_539'
export type TicketCount = 2 | 3 | 5 | 10 | 20
export type RankingWindow = 'FULL' | 'RECENT_750' | 'RECENT_300' | 'RECENT_50'
export type OfficialRankingRow = components['schemas']['OfficialRankingRow'] & {
  /** Optional on the wire so older server responses remain consumable. */
  failed_count?: number
  /** Optional on the wire so older server responses remain consumable. */
  not_eligible_count?: number
  /** Optional on the wire so older server responses remain consumable. */
  warmup_excluded_count?: number
}
export type OfficialRankingRunDiagnostic = {
  kind: 'INVALID_MANIFEST_NO_STRATEGY_IDENTITY'
  run_id: string
  matrix_reason: string
  successes: 0
  evaluated: 0
  denominator: 0
  rate: null
  baseline: null
  delta: null
  rank: null
}
export type OfficialRankingFamilyVerdict = components['schemas']['OfficialRankingFamilyVerdict']
export type OfficialRankingResponse = Omit<
  components['schemas']['OfficialRankingResponse'],
  'items' | 'run_diagnostics'
> & { items: OfficialRankingRow[]; run_diagnostics?: OfficialRankingRunDiagnostic[] }

function nonNegativeCount(value: unknown): number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? value : 0
}

export async function fetchOfficialRanking(
  lottery: LotteryType,
  window: RankingWindow,
  onExclusionRecordError?: (message: string) => void,
  signal?: AbortSignal,
): Promise<OfficialRankingResponse> {
  if (import.meta.env.VITE_RANKING_READONLY_PREVIEW === 'true') {
    const preview = await fetchOfficialRankingReadOnlyPreview(lottery, window)
    if (!isValidOfficialRankingResponse(preview, lottery, window)) throw new Error('唯讀排行預覽回應欄位無效')
    return preview as OfficialRankingResponse
  }
  const query = new URLSearchParams({ lottery_type: lottery, window, include_excluded: 'true' })
  const response = await fetch(`/api/v1/replay-backfill/official-ranking?${query}`, { signal })
  if (!response.ok) {
    let code = ''
    try { code = (await response.json() as { error_code?: string }).error_code ?? '' } catch { /* use safe fallback */ }
    const messages: Record<string, string> = {
      REPLAY_BACKFILL_NOT_CONFIGURED: '正式庫尚未設定',
      OFFICIAL_REPLAY_DATABASE_MISMATCH: '正式庫忙碌或正在匯入',
      OFFICIAL_REPLAY_DATABASE_BUSY: '正式庫忙碌或正在匯入',
      PROJECT_DATABASE_WRITE_NOT_READY: '正式庫忙碌或正在匯入',
      REPLAY_RANKING_CANCELLED: '計算已取消',
      REPLAY_RANKING_TIMEOUT: '排行計算逾時',
    }
    throw new Error(messages[code] ?? '排行計算無法完成')
  }
  // Preserve the established write-capable route contract. The stricter runtime
  // shape check belongs to the separate read-only preview route above.
  const payload = await response.json() as OfficialRankingResponse
  const exclusions = (payload.excluded_items ?? []).flatMap((row) => {
    const reason = row.ranking_exclusion_reason
    return reason === null || reason === undefined
      ? []
      : [{ ...row, lottery_type: lottery, evaluation_window: window, exclusion_reason: reason }]
  })
  if (exclusions.length > 0) {
    const controller = new AbortController()
    const timeout = setTimeout(() => controller.abort(), 10_000)
    void fetch('/api/experiment-results/ranking-exclusions', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ items: exclusions }),
      signal: controller.signal,
    }).then((saved) => {
      if (!saved.ok) onExclusionRecordError?.(`HTTP ${saved.status}`)
    }).catch((cause: unknown) => {
      onExclusionRecordError?.(cause instanceof Error ? cause.message : String(cause))
    }).finally(() => clearTimeout(timeout))
  }
  return {
    ...payload,
    run_diagnostics: payload.run_diagnostics ?? [],
    items: payload.items.map((row) => ({
      ...row,
      failed_count: nonNegativeCount(row.failed_count),
      not_eligible_count: nonNegativeCount(row.not_eligible_count),
      warmup_excluded_count: nonNegativeCount(row.warmup_excluded_count),
    })),
    excluded_items: payload.excluded_items?.map((row) => ({
      ...row,
      failed_count: nonNegativeCount(row.failed_count),
      not_eligible_count: nonNegativeCount(row.not_eligible_count),
      warmup_excluded_count: nonNegativeCount(row.warmup_excluded_count),
    })) ?? payload.excluded_items,
  }
}

export async function getOfficialRankingStatus(
  lottery: LotteryType,
  window: RankingWindow,
): Promise<'idle' | 'queued' | 'computing' | 'unavailable'> {
  if (import.meta.env.VITE_RANKING_READONLY_PREVIEW === 'true') return 'idle'
  const query = new URLSearchParams({ lottery_type: lottery, window, include_excluded: 'true' })
  try {
    const response = await fetch(`/api/v1/replay-backfill/official-ranking/status?${query}`)
    if (!response.ok) return 'unavailable'
    const status = (await response.json() as { status?: string }).status
    return status === 'queued' || status === 'computing' || status === 'idle' ? status : 'unavailable'
  } catch {
    return 'unavailable'
  }
}

export async function fetchPreviousOfficialRanking(
  lottery: LotteryType,
  window: RankingWindow,
  signal?: AbortSignal,
): Promise<{ result: OfficialRankingResponse; generatedAt: string } | null> {
  if (import.meta.env.VITE_RANKING_READONLY_PREVIEW === 'true') return null
  const query = new URLSearchParams({ lottery_type: lottery, window, include_excluded: 'true' })
  try {
    const response = await fetch(`/api/v1/replay-backfill/official-ranking/previous?${query}`, { signal })
    if (!response.ok) return null
    const payload = await response.json() as {
      available?: boolean
      stale?: boolean
      generated_at?: string
      result?: OfficialRankingResponse
    }
    if (!payload.available || !payload.stale || !payload.result
      || !isValidOfficialRankingResponse(payload.result, lottery, window)) return null
    return { result: payload.result, generatedAt: payload.generated_at ?? '' }
  } catch {
    return null
  }
}

export type B649Sealed084Window = 'FULL' | 'RECENT_750' | 'RECENT_300' | 'RECENT_50'

export interface B649Sealed084Source {
  source_task_id: string
  source_artifact_identity: string
  source_validation_status: string
  draw_source_status: string
  original_draw_data_v3_status: string
  source_gaps: string | null
}

export interface B649Sealed084ReplayStatus {
  status: string
  game: string
  source_cutoff: string
  source_tier: string
  strategy_count: number
  returned_window_rows: number
  sources: B649Sealed084Source[]
}

export interface B649Sealed084ReplayResult {
  game: string
  strategy_id: string
  strategy_version: string
  ticket_count: number
  window: B649Sealed084Window
  successful_issues: number
  evaluated_issues: number
  success_rate: number
  source_cutoff: string
  source_tier: string
  source_task_id: string
  source_artifact_identity: string
  comparability_status: string
  historical_replay_status: string
  owner_rank: number | null
  source_validation_status: string
  draw_source_status: string
  original_draw_data_v3_status: string
  source_gaps: string | null
}

export interface B649Sealed084ReplayResponse extends B649Sealed084ReplayStatus {
  results: B649Sealed084ReplayResult[]
}

export type B649Sealed084RequestErrorKind =
  | 'SOURCE_UNAVAILABLE'
  | 'NETWORK'
  | 'MALFORMED_RESPONSE'
  | 'HTTP_ERROR'

export class B649Sealed084RequestError extends Error {
  readonly status: number
  readonly kind: B649Sealed084RequestErrorKind
  readonly errorCode: string | null

  constructor(message: string, status: number, kind: B649Sealed084RequestErrorKind, errorCode: string | null = null) {
    super(message)
    this.name = 'B649Sealed084RequestError'
    this.status = status
    this.kind = kind
    this.errorCode = errorCode
  }
}

export const CANONICAL_TICKET_COUNTS = [2, 3, 5, 10, 20] as const satisfies readonly TicketCount[]
export const CANONICAL_WINDOWS = [
  'FULL',
  'RECENT_750',
  'RECENT_300',
  'RECENT_50',
] as const satisfies readonly RankingWindow[]

export const LOTTERY_OPTIONS: readonly { key: LotteryType; label: string; name: string }[] = [
  { key: 'BIG_LOTTO', label: '大樂透 (6/49)', name: 'Big Lotto' },
  { key: 'POWER_LOTTO', label: '威力彩 (6/38)', name: 'Power Lotto' },
  { key: 'DAILY_539', label: '今彩539 (5/39)', name: 'Daily 539' },
] as const

export const WINDOW_OPTIONS: readonly { key: RankingWindow; label: string; subLabel: string }[] = [
  { key: 'FULL', label: 'FULL', subLabel: '全歷史窗口 (Full History)' },
  { key: 'RECENT_750', label: '750', subLabel: '近 750 期 (Recent 750)' },
  { key: 'RECENT_300', label: '300', subLabel: '近 300 期 (Recent 300)' },
  { key: 'RECENT_50', label: '50', subLabel: '近 50 期 (Recent 50)' },
] as const

export type ComparabilityStatus =
  | 'COMPARABLE'
  | 'NOT_HISTORICALLY_COMPARABLE'
  | 'INSUFFICIENT_WINDOW'
  | 'LOW_SAMPLE_SIZE'
  | 'UNAVAILABLE'

export interface RankingRow {
  k5Record?: B649K5Record
  producerTies?: B649K5Tie[]
  projectionSha256?: string
  lotteryType: LotteryType
  ticketCount: TicketCount
  window: RankingWindow
  officialRank: number | null
  sourceOrder?: number
  rawRank?: number | null
  position?: number | null
  requestedDraws?: number
  sourceWindow?: RankingWindow | null
  sourceRun?: RankingSourceRun
  strategyId: string
  displayName: string
  strategyVersion: string
  methodFamily: string
  lifecycleStatus: string
  successes: number | null
  observations: number | null
  rawOfficialAnyPrizeRate?: number | null
  officialAnyPrizeRate: number | null
  officialAnyPrizeRateFormatted: string
  coverage: number | null
  coverageFormatted: string
  baselineRate: number | null
  baselineRateFormatted: string
  baselineDelta: number | null
  baselineDeltaFormatted: string
  bestOfficialPrize: string
  comparabilityStatus: ComparabilityStatus
  comparabilityLabel: string
  warningCodes: string[]
  isAvailable: boolean
  unrankedReason: string | null
}

export interface RankingSourceRun {
  runId: string
  status: string
  firstDraw: string | null
  firstDrawDate: string | null
  lastDraw: string | null
  lastDrawDate: string | null
  drawCount: number | null
  selectionEndDrawId?: string | null
  strategyCount?: number | null
}

export interface MatrixCell {
  k5Record?: B649K5Record
  producerTies?: B649K5Tie[]
  projectionSha256?: string
  ticketCount: TicketCount
  officialRank: number | null
  officialAnyPrizeRate: number | null
  officialAnyPrizeRateFormatted: string
  baselineDelta: number | null
  baselineDeltaFormatted: string
  isAvailable: boolean
  comparabilityStatus: ComparabilityStatus
  comparabilityLabel: string
  warningCodes: string[]
  reason?: string
}

export interface MatrixRow {
  strategyId: string
  displayName: string
  methodFamily: string
  lifecycleStatus: string
  cells: Record<TicketCount, MatrixCell>
}

export interface CrossWindowPoint {
  k5Record?: B649K5Record
  producerTies?: B649K5Tie[]
  projectionSha256?: string
  window: RankingWindow
  windowLabel: string
  officialRank: number | null
  officialAnyPrizeRate: number | null
  officialAnyPrizeRateFormatted: string
  baselineRate: number | null
  baselineRateFormatted: string
  baselineDelta: number | null
  baselineDeltaFormatted: string
  observations: number | null
  coverage: number | null
  coverageFormatted: string
  isAvailable: boolean
}

export interface CrossWindowData {
  strategyId: string
  displayName: string
  ticketCount: TicketCount
  lotteryType: LotteryType
  points: CrossWindowPoint[]
}

export function formatRatePercentage(rate: number | null | undefined): string {
  if (rate === null || rate === undefined || Number.isNaN(rate)) return 'Unavailable'
  return `${(rate * 100).toFixed(2)}%`
}

export function formatDeltaPercentage(delta: number | null | undefined): string {
  if (delta === null || delta === undefined || Number.isNaN(delta)) return 'Unavailable'
  const sign = delta > 0 ? '+' : ''
  return `${sign}${(delta * 100).toFixed(2)}%`
}

export function formatCoveragePercentage(coverage: number | null | undefined): string {
  if (coverage === null || coverage === undefined || Number.isNaN(coverage)) return 'Unavailable'
  return `${(coverage * 100).toFixed(2)}%`
}

export function parseNumberString(value: string | null | undefined): number | null {
  if (!value || typeof value !== 'string') return null
  const parsed = Number.parseFloat(value)
  return Number.isNaN(parsed) ? null : parsed
}

export function extractBestPrizeFromCounts(
  prizeCounts: components['schemas']['B649OfficialPrizeCountsView'] | null | undefined,
): string {
  if (!prizeCounts) return 'Unavailable'
  if (prizeCounts.first > 0) return `頭獎 (${prizeCounts.first})`
  if (prizeCounts.second > 0) return `貳獎 (${prizeCounts.second})`
  if (prizeCounts.third > 0) return `參獎 (${prizeCounts.third})`
  if (prizeCounts.fourth > 0) return `肆獎 (${prizeCounts.fourth})`
  if (prizeCounts.fifth > 0) return `伍獎 (${prizeCounts.fifth})`
  if (prizeCounts.sixth > 0) return `陸獎 (${prizeCounts.sixth})`
  if (prizeCounts.seventh > 0) return `柒獎 (${prizeCounts.seventh})`
  if (prizeCounts.general > 0) return `普獎 (${prizeCounts.general})`
  return '無中獎'
}

export function deriveComparabilityStatus(
  isAvailable: boolean,
  reproductionStatus: string | undefined,
  unrankedReason: string | null | undefined,
  observations: number | null | undefined,
  window: RankingWindow,
): { status: ComparabilityStatus; label: string } {
  if (!isAvailable) {
    return { status: 'UNAVAILABLE', label: '不可用 (Unavailable)' }
  }
  if (reproductionStatus === 'CLOSED_UNEXECUTABLE' || reproductionStatus === 'DUPLICATE_ALIAS') {
    return { status: 'NOT_HISTORICALLY_COMPARABLE', label: '歷史不可直接比較 (Not Comparable)' }
  }
  if (unrankedReason && unrankedReason !== 'RANKED_BACKTEST_EVIDENCE_AVAILABLE') {
    return { status: 'NOT_HISTORICALLY_COMPARABLE', label: '未正式納入排名 (Unranked)' }
  }
  if (observations !== null && observations !== undefined && observations > 0 && observations < 50) {
    return { status: 'LOW_SAMPLE_SIZE', label: '低樣本數 (Low Sample Size)' }
  }
  if (window === 'RECENT_50' && (observations === null || observations === undefined || observations < 50)) {
    return { status: 'INSUFFICIENT_WINDOW', label: '窗口樣本不足 (Insufficient Window)' }
  }
  return { status: 'COMPARABLE', label: '可正常比較 (Comparable)' }
}

export function deriveWarningCodes(
  rank: number | null,
  coverage: number | null,
  observations: number | null,
  successes: number | null,
  window: RankingWindow,
  reproductionStatus?: string,
  unrankedReason?: string | null,
  metricsUnavailableReason?: string | null,
): string[] {
  const warnings: string[] = []

  if (metricsUnavailableReason) {
    warnings.push(metricsUnavailableReason)
  }
  if (reproductionStatus === 'CLOSED_UNEXECUTABLE') {
    warnings.push('CLOSED_UNEXECUTABLE')
  }
  if (reproductionStatus === 'DUPLICATE_ALIAS') {
    warnings.push('DUPLICATE_ALIAS')
  }
  if (unrankedReason && unrankedReason !== 'RANKED_BACKTEST_EVIDENCE_AVAILABLE') {
    warnings.push('NOT_HISTORICALLY_COMPARABLE')
  }
  if (rank !== null && rank <= 3 && coverage !== null && coverage < 0.10) {
    warnings.push('HIGH_RANK_LOW_COVERAGE')
  }
  if ((window === 'RECENT_50' || window === 'RECENT_300') && observations !== null && observations > 0 && (successes === 0 || successes === null)) {
    warnings.push('NO_RECENT_OBSERVATIONS')
  }
  if (observations !== null && observations > 0 && observations < 50) {
    warnings.push('LOW_SAMPLE_SIZE')
  }
  if (observations !== null && observations < 50 && window === 'RECENT_50') {
    warnings.push('INSUFFICIENT_WINDOW')
  }

  return Array.from(new Set(warnings))
}

export const WARNING_CODE_METADATA: Record<string, { label: string; description: string; severity: 'warning' | 'info' | 'danger' }> = {
  HIGH_RANK_LOW_COVERAGE: {
    label: '高排名低覆蓋率',
    description: '官方排名前列但有效觀察覆蓋率低於 10%，可能存在抽樣稀疏性。',
    severity: 'warning',
  },
  NO_RECENT_OBSERVATIONS: {
    label: '近期無成功樣本',
    description: '在近 50 或 300 期窗口中無命中成功記錄。',
    severity: 'warning',
  },
  NOT_HISTORICALLY_COMPARABLE: {
    label: '歷史不可直接比較',
    description: '此策略因未提供統一回測口徑或為別名映射，不可直接作為排名對象。',
    severity: 'info',
  },
  INSUFFICIENT_WINDOW: {
    label: '窗口樣本不足',
    description: '該時間窗口內可用開獎期數不足 50 期。',
    severity: 'warning',
  },
  LOW_SAMPLE_SIZE: {
    label: '低樣本數限制',
    description: '回測觀察樣本總數過低，統計檢定能力有限。',
    severity: 'info',
  },
  CLOSED_UNEXECUTABLE: {
    label: '已封存無法重算',
    description: '該策略在歷史中已封存，不可作為線上執行候選。',
    severity: 'info',
  },
  DUPLICATE_ALIAS: {
    label: '重複別名策略',
    description: '該策略為另一策略之等價別名。',
    severity: 'info',
  },
  FROZEN_PREDICTION_OUTPUT_AND_PRODUCER_UNAVAILABLE: {
    label: '預測產出已封存',
    description: '策略產出已固化，無動態產生器。',
    severity: 'info',
  },
  WINDOW_SOURCE_UNVERIFIED: {
    label: '窗口來源未驗證',
    description: '上游 Run 未提供可驗證的 FULL 或近期窗口身份；此結果只描述該 Run。',
    severity: 'warning',
  },
}

export function getWarningMeta(code: string): { label: string; description: string; severity: 'warning' | 'info' | 'danger' } {
  return WARNING_CODE_METADATA[code] ?? {
    label: code,
    description: `未預設之檢驗代碼：${code}`,
    severity: 'warning',
  }
}

/**
 * Loads ranking rows for a specific lottery, ticket count, and window.
 * Strictly respects upstream ranking authority; does NOT recompute ranks.
 */
const B649_SEALED_084_REPLAYS_ENDPOINT = '/api/v1/b649/sealed-084-replays'
const B649_SEALED_084_STATUS_ENDPOINT = '/api/v1/b649/sealed-084-replays/status'

export async function fetchB649Sealed084ReplayStatus(
  signal?: AbortSignal,
): Promise<B649Sealed084ReplayStatus> {
  return requestB649Sealed084Json(
    B649_SEALED_084_STATUS_ENDPOINT,
    isB649Sealed084ReplayStatus,
    signal,
  )
}

export async function fetchB649Sealed084Replays(
  signal?: AbortSignal,
): Promise<B649Sealed084ReplayResponse> {
  return requestB649Sealed084Json(
    B649_SEALED_084_REPLAYS_ENDPOINT,
    isB649Sealed084ReplayResponse,
    signal,
  )
}

async function requestB649Sealed084Json<T>(
  url: string,
  validate: (value: unknown) => value is T,
  signal?: AbortSignal,
): Promise<T> {
  let response: Response
  try {
    response = await fetch(url, { signal })
  } catch (error) {
    if (signal?.aborted || (error instanceof Error && error.name === 'AbortError')) throw error
    throw new B649Sealed084RequestError('084 研究來源連線失敗。', 0, 'NETWORK')
  }

  let payload: unknown
  try {
    payload = await response.json()
  } catch {
    if (!response.ok && response.status === 503) {
      throw new B649Sealed084RequestError('084 研究來源目前不可用。', 503, 'SOURCE_UNAVAILABLE')
    }
    throw new B649Sealed084RequestError(
      '084 研究來源回傳的內容不是有效 JSON。',
      response.status,
      'MALFORMED_RESPONSE',
    )
  }

  if (!response.ok) {
    const errorCode = isB649Sealed084Record(payload) && typeof payload.error_code === 'string'
      ? payload.error_code
      : null
    const message = isB649Sealed084Record(payload) && typeof payload.message === 'string'
      ? payload.message
      : `HTTP ${response.status}`
    const kind = response.status === 503 || errorCode === 'SOURCE_UNAVAILABLE'
      ? 'SOURCE_UNAVAILABLE'
      : 'HTTP_ERROR'
    throw new B649Sealed084RequestError(
      `084 研究來源不可用：${message}`,
      response.status,
      kind,
      errorCode,
    )
  }

  if (!validate(payload)) {
    throw new B649Sealed084RequestError(
      '084 研究來源回應不符合已確認的 API 契約。',
      response.status,
      'MALFORMED_RESPONSE',
    )
  }
  return payload
}

function isB649Sealed084ReplayStatus(value: unknown): value is B649Sealed084ReplayStatus {
  return isB649Sealed084Record(value) &&
    typeof value.status === 'string' &&
    typeof value.game === 'string' &&
    typeof value.source_cutoff === 'string' &&
    typeof value.source_tier === 'string' &&
    Number.isInteger(value.strategy_count) &&
    Number.isInteger(value.returned_window_rows) &&
    Array.isArray(value.sources) &&
    value.sources.every(isB649Sealed084Source)
}

function isB649Sealed084ReplayResponse(value: unknown): value is B649Sealed084ReplayResponse {
  if (!isB649Sealed084ReplayStatus(value) || !('results' in value)) return false
  return Array.isArray(value.results) && value.results.every(isB649Sealed084ReplayResult)
}

function isB649Sealed084Source(value: unknown): value is B649Sealed084Source {
  return isB649Sealed084Record(value) &&
    typeof value.source_task_id === 'string' &&
    typeof value.source_artifact_identity === 'string' &&
    typeof value.source_validation_status === 'string' &&
    typeof value.draw_source_status === 'string' &&
    typeof value.original_draw_data_v3_status === 'string' &&
    (value.source_gaps === null || typeof value.source_gaps === 'string')
}

function isB649Sealed084ReplayResult(value: unknown): value is B649Sealed084ReplayResult {
  return isB649Sealed084Record(value) &&
    typeof value.game === 'string' &&
    typeof value.strategy_id === 'string' &&
    typeof value.strategy_version === 'string' &&
    Number.isInteger(value.ticket_count) &&
    (value.window === 'FULL' || value.window === 'RECENT_750' || value.window === 'RECENT_300' || value.window === 'RECENT_50') &&
    Number.isInteger(value.successful_issues) &&
    Number.isInteger(value.evaluated_issues) &&
    typeof value.success_rate === 'number' &&
    Number.isFinite(value.success_rate) &&
    typeof value.source_cutoff === 'string' &&
    typeof value.source_tier === 'string' &&
    typeof value.source_task_id === 'string' &&
    typeof value.source_artifact_identity === 'string' &&
    typeof value.comparability_status === 'string' &&
    typeof value.historical_replay_status === 'string' &&
    (value.owner_rank === null || typeof value.owner_rank === 'number') &&
    typeof value.source_validation_status === 'string' &&
    typeof value.draw_source_status === 'string' &&
    typeof value.original_draw_data_v3_status === 'string' &&
    (value.source_gaps === null || typeof value.source_gaps === 'string')
}

function isB649Sealed084Record(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

export async function fetchRankingData(
  lotteryType: LotteryType,
  ticketCount: TicketCount,
  window: RankingWindow,
  signal?: AbortSignal,
): Promise<RankingRow[]> {
  if (lotteryType === 'BIG_LOTTO') {
    return loadB649RankingRows(ticketCount, window, signal)
  }
  if (lotteryType === 'POWER_LOTTO') {
    return loadP638RankingRows(ticketCount, window, signal)
  }
  if (lotteryType === 'DAILY_539') {
    return loadT539RankingRows(ticketCount, window, signal)
  }
  return []
}

async function loadB649RankingRows(
  ticketCount: TicketCount,
  window: RankingWindow,
  signal?: AbortSignal,
): Promise<RankingRow[]> {
  if (ticketCount === 5) {
    const rows: RankingRow[] = []
    let offset = 0
    while (true) {
      const page = await fetchB649ExactNativeRecords({ ticketCount: 5, window, limit: 100, offset }, signal)
      assertB649RecordsShown(page)
      if (!('ties' in page) || page.ticket_count !== 5 || page.window !== window) throw new Error('Invalid K5 authority response')
      rows.push(...page.items.map((record) => transformB649K5ToRankingRow(record, page.ties, page.projection_sha256)))
      offset += page.items.length
      if (offset >= page.total) break
      if (!page.items.length) throw new Error('Incomplete K5 authority page')
    }
    return rows
  }

  if (ticketCount === 10) {
    const records: B649K10Record[] = []
    let offset = 0
    while (true) {
      const page = await fetchB649ExactNativeRecords({ ticketCount: 10, window, limit: 100, offset }, signal)
      assertB649RecordsShown(page)
      for (const row of page.items) {
        if (!('source_order' in row) || 'metric_unavailable_reason' in row || row.ticket_count !== 10) throw new Error('Invalid K10 authority response')
        records.push(row)
      }
      offset += page.items.length
      if (offset >= page.total) break
      if (!page.items.length) throw new Error('Incomplete K10 authority page')
    }
    return records.map(transformB649K10ToRankingRow)
  }

  const summary = await fetchB649MultiTicketSummary(signal)
  assertB649RecordsShown(summary)
  if (!summary.records_available) {
    return []
  }

  // Fetch strategy metadata catalog to enrich display names if possible
  let catalogMap = new Map<string, StrategyView>()
  try {
    const catalog = await listStrategies(signal)
    catalogMap = new Map((catalog as StrategyView[]).map((s: StrategyView) => [s.strategy_id, s]))
  } catch {
    // Ignore catalog lookup error, fallback to record names
  }

  // Exact-native ticket counts (2, 3) from canonical V3 projection
  if (ticketCount === 2 || ticketCount === 3) {
    const exactNativeCount = ticketCount as B649ExactNativeTicketCount
    const windowKey = window as B649HistoryWindow
    let offset = 0
    const limit = 100
    let hasMore = true
    const records: B649ExactNativeRecord[] = []

    while (hasMore) {
      const page = await fetchB649ExactNativeRecords(
        {
          ticketCount: exactNativeCount,
          window: windowKey,
          limit,
          offset,
        },
        signal,
      )
      assertB649RecordsShown(page)
      for (const row of page.items) {
        if ('source_order' in row) throw new Error('Unexpected K10 record for K2/K3')
        records.push(row)
      }
      offset += page.items.length
      hasMore = records.length < page.total
      if (hasMore && page.items.length === 0) throw new Error('Incomplete K2/K3 exact-native page')
    }

    return records.map((rec) => transformB649ExactNativeToRankingRow(rec, ticketCount, window, catalogMap))
  }

  // Canonical B649 multi-ticket dataset supports prefix counts 5, 10, 15, 20.
  const isAvailablePrefix = (ticketCount === 20)
  if (!isAvailablePrefix) {
    // Return empty array (the UI will show clean unavailable state for this ticket count)
    return []
  }

  const prefix = ticketCount as B649PrefixCount
  const windowKey = window as B649HistoryWindow
  let offset = 0
  const limit = 100
  let hasMore = true
  const records: B649MultiTicketRecord[] = []

  while (hasMore) {
    const page = await fetchB649MultiTicketRecords(
      {
        prefixCount: prefix,
        window: windowKey,
        criterion: 'M3_PLUS',
        limit,
        offset,
      },
      signal,
    )
    records.push(...page.items)
    offset += page.items.length
    hasMore = records.length < page.total
    if (hasMore && page.items.length === 0) throw new Error('Incomplete K20 prefix page')
  }

  return records.map((rec) => transformB649ToRankingRow(rec, ticketCount, window, catalogMap))
}

export function transformB649K5ToRankingRow(
  record: B649K5Record,
  ties: B649K5Tie[] = [],
  projectionSha256?: string,
): RankingRow {
  const rate = parseNumberString(record.official_any_prize_rate)
  const baseline = parseNumberString(record.official_random_baseline)
  const delta = parseNumberString(record.baseline_delta)
  const coverage = parseNumberString(record.coverage)
  const isAvailable = record.metric_status === 'AVAILABLE'
  const reason = record.metric_unavailable_reason
  const comp = deriveComparabilityStatus(isAvailable, record.reproduction_status ?? undefined, reason, record.evaluated_draws, record.window)
  const prizes: [string, string][] = [['FIRST', '頭獎'], ['SECOND', '貳獎'], ['THIRD', '參獎'], ['FOURTH', '肆獎'], ['FIFTH', '伍獎'], ['SIXTH', '陸獎'], ['SEVENTH', '柒獎'], ['GENERAL', '普獎']]
  const best = prizes.find(([key]) => (record.best_prize_counts?.[key] ?? 0) > 0)
  return {
    k5Record: record, producerTies: ties, projectionSha256,
    lotteryType: 'BIG_LOTTO', ticketCount: 5, window: record.window,
    officialRank: record.official_rank, rawRank: record.rank, position: record.position,
    sourceOrder: record.source_order, requestedDraws: record.requested_draws,
    strategyId: record.strategy_id, displayName: record.display_name,
    strategyVersion: record.strategy_version, methodFamily: record.method_family ?? 'Unavailable',
    lifecycleStatus: record.reproduction_status ?? 'Unavailable',
    successes: record.official_any_prize_numerator, observations: record.evaluated_draws,
    officialAnyPrizeRate: rate, officialAnyPrizeRateFormatted: formatRatePercentage(rate),
    baselineRate: baseline, baselineRateFormatted: formatRatePercentage(baseline),
    baselineDelta: delta, baselineDeltaFormatted: formatDeltaPercentage(delta),
    coverage, coverageFormatted: formatCoveragePercentage(coverage),
    bestOfficialPrize: record.best_prize_counts === null ? 'Unavailable' : best ? `${best[1]} (${record.best_prize_counts[best[0]]})` : '無中獎',
    comparabilityStatus: comp.status, comparabilityLabel: comp.label,
    warningCodes: reason ? [reason] : [], isAvailable, unrankedReason: reason,
  }
}

export function transformB649K10ToRankingRow(record: B649K10Record): RankingRow {
  const rate = parseNumberString(record.official_any_prize_rate)
  const baseline = parseNumberString(record.official_random_baseline)
  const delta = parseNumberString(record.baseline_delta)
  const coverage = parseNumberString(record.coverage)
  const isAvailable = record.metric_status === 'AVAILABLE'
  const reason = record.unranked_reason ?? record.unavailable_reason
  const comp = deriveComparabilityStatus(isAvailable, record.reproduction_status, reason, record.evaluated_draws, record.window)
  const prizes: [string, string][] = [['FIRST', '頭獎'], ['SECOND', '貳獎'], ['THIRD', '參獎'], ['FOURTH', '肆獎'], ['FIFTH', '伍獎'], ['SIXTH', '陸獎'], ['SEVENTH', '柒獎'], ['GENERAL', '普獎']]
  const best = prizes.find(([key]) => (record.best_prize_counts?.[key] ?? 0) > 0)
  return {
    lotteryType: 'BIG_LOTTO', ticketCount: 10, window: record.window,
    officialRank: record.official_rank, rawRank: record.rank, position: record.position,
    sourceOrder: record.source_order, requestedDraws: record.requested_draws,
    strategyId: record.strategy_id, displayName: record.display_name,
    strategyVersion: record.strategy_version, methodFamily: record.method_family,
    lifecycleStatus: record.reproduction_status,
    successes: record.official_any_prize_numerator, observations: record.evaluated_draws,
    officialAnyPrizeRate: rate, officialAnyPrizeRateFormatted: formatRatePercentage(rate),
    baselineRate: baseline, baselineRateFormatted: formatRatePercentage(baseline),
    baselineDelta: delta, baselineDeltaFormatted: formatDeltaPercentage(delta),
    coverage, coverageFormatted: formatCoveragePercentage(coverage),
    bestOfficialPrize: record.best_prize_counts === null ? 'Unavailable' : best ? `${best[1]} (${record.best_prize_counts[best[0]]})` : '無中獎',
    comparabilityStatus: comp.status, comparabilityLabel: comp.label,
    warningCodes: reason ? [reason] : [], isAvailable, unrankedReason: reason,
  }
}

function transformB649ExactNativeToRankingRow(
  record: B649ExactNativeRecord,
  ticketCount: TicketCount,
  window: RankingWindow,
  catalogMap: Map<string, StrategyView>,
): RankingRow {
  const rateNum = parseNumberString(record.official_any_prize_rate)
  const baselineRateNum = parseNumberString(record.official_random_baseline_probability)
  const deltaNum = parseNumberString(record.official_random_baseline_delta)
  const coverageNum = parseNumberString(record.coverage)
  const observations =
    record.window_available_draws ??
    record.effective_backtest_draw_count ??
    record.available_observation_count ??
    null
  const successes = record.official_any_prize_count ?? null

  const catalogMeta = catalogMap.get(record.strategy_id)
  const displayName = catalogMeta?.display_name || record.legacy_method_id || record.strategy_id
  const lifecycleStatus = catalogMeta?.lifecycle_status || record.reproduction_status

  const isAvailable = record.metric_status === 'AVAILABLE' && rateNum !== null
  const comp = deriveComparabilityStatus(
    isAvailable,
    record.reproduction_status,
    record.unranked_reason,
    observations,
    window,
  )

  const warnings = deriveWarningCodes(
    null,
    coverageNum,
    observations,
    successes,
    window,
    record.reproduction_status,
    record.unranked_reason,
    record.unavailable_reason ?? record.metrics_unavailable_reason,
  )

  const bestPrize = extractBestPrizeFromCounts(record.official_prize_counts)

  return {
    lotteryType: 'BIG_LOTTO',
    ticketCount,
    window,
    officialRank: null, // STRICT: formal rank is unreleased/unavailable
    strategyId: record.strategy_id,
    displayName,
    strategyVersion: record.strategy_version,
    methodFamily: record.method_family,
    lifecycleStatus,
    successes,
    observations,
    officialAnyPrizeRate: rateNum,
    officialAnyPrizeRateFormatted: formatRatePercentage(rateNum),
    coverage: coverageNum,
    coverageFormatted: formatCoveragePercentage(coverageNum),
    baselineRate: baselineRateNum,
    baselineRateFormatted: formatRatePercentage(baselineRateNum),
    baselineDelta: deltaNum,
    baselineDeltaFormatted: formatDeltaPercentage(deltaNum),
    bestOfficialPrize: bestPrize,
    comparabilityStatus: comp.status,
    comparabilityLabel: comp.label,
    warningCodes: warnings,
    isAvailable,
    unrankedReason: record.unranked_reason ?? record.unavailable_reason,
  }
}

function transformB649ToRankingRow(
  record: B649MultiTicketRecord,
  ticketCount: TicketCount,
  window: RankingWindow,
  catalogMap: Map<string, StrategyView>,
): RankingRow {
  const rawRateNum = parseNumberString(record.official_any_prize_rate)
  const successfulExecutions = record.successful_execution_count
  const hasLegalScoringDenominator =
    typeof successfulExecutions === 'number' &&
    Number.isInteger(successfulExecutions) &&
    successfulExecutions > 0
  const rateNum = hasLegalScoringDenominator ? rawRateNum : null
  const baselineRateNum = parseNumberString(record.official_random_baseline_probability)
  const deltaNum = parseNumberString(record.official_random_baseline_delta)
  const coverageNum = parseNumberString(record.coverage)
  const observations = record.window_available_draws ?? record.effective_backtest_draw_count ?? null
  const successes = record.official_any_prize_count ?? null

  const catalogMeta = catalogMap.get(record.strategy_id)
  const displayName = catalogMeta?.display_name || record.legacy_method_id || record.strategy_id
  const lifecycleStatus = catalogMeta?.lifecycle_status || record.reproduction_status

  const isAvailable = rateNum !== null && record.reproduction_status === 'BACKTESTED'
  const comp = deriveComparabilityStatus(
    isAvailable,
    record.reproduction_status,
    record.unranked_reason,
    observations,
    window,
  )

  const warnings = deriveWarningCodes(
    record.official_rank,
    coverageNum,
    observations,
    successes,
    window,
    record.reproduction_status,
    record.unranked_reason,
    record.metrics_unavailable_reason,
  )

  const bestPrize = extractBestPrizeFromCounts(record.official_prize_counts)

  return {
    lotteryType: 'BIG_LOTTO',
    ticketCount,
    window,
    officialRank: record.official_rank,
    strategyId: record.strategy_id,
    displayName,
    strategyVersion: record.strategy_version,
    methodFamily: record.method_family,
    lifecycleStatus,
    successes,
    observations,
    rawOfficialAnyPrizeRate: rawRateNum,
    officialAnyPrizeRate: rateNum,
    officialAnyPrizeRateFormatted: formatRatePercentage(rateNum),
    coverage: coverageNum,
    coverageFormatted: formatCoveragePercentage(coverageNum),
    baselineRate: baselineRateNum,
    baselineRateFormatted: formatRatePercentage(baselineRateNum),
    baselineDelta: deltaNum,
    baselineDeltaFormatted: formatDeltaPercentage(deltaNum),
    bestOfficialPrize: bestPrize,
    comparabilityStatus: comp.status,
    comparabilityLabel: comp.label,
    warningCodes: warnings,
    isAvailable,
    unrankedReason: record.unranked_reason,
  }
}

async function loadP638RankingRows(
  ticketCount: TicketCount,
  window: RankingWindow,
  signal?: AbortSignal,
): Promise<RankingRow[]> {
  const rankingPage = await getP638CurrentRankings('latest', signal)

  const sourceRun: RankingSourceRun = {
    runId: rankingPage.run_id,
    status: 'REGISTERED CURRENT RANKING',
    firstDraw: null,
    firstDrawDate: null,
    lastDraw: rankingPage.selection_end_draw_id,
    lastDrawDate: null,
    drawCount: null,
    selectionEndDrawId: rankingPage.selection_end_draw_id,
    strategyCount: rankingPage.items.length,
  }

  return rankingPage.items.map((r: P638Ranking): RankingRow => {
    const ticketCountMatches = ticketCount === r.native_ticket_count
    const successes = ticketCountMatches ? r.winning_target_count : null
    const observations = ticketCountMatches ? r.eligible_target_count : null
    const rateNum = observations !== null && observations > 0 ? r.winning_target_rate : null

    return {
      lotteryType: 'POWER_LOTTO',
      ticketCount,
      window,
      sourceWindow: null,
      sourceRun,
      officialRank: ticketCountMatches ? r.rank : null,
      rawRank: r.rank,
      strategyId: r.strategy_id,
      displayName: r.strategy_id,
      strategyVersion: r.strategy_version,
      methodFamily: 'p638_native',
      lifecycleStatus: 'ONLINE',
      successes,
      observations,
      officialAnyPrizeRate: rateNum,
      officialAnyPrizeRateFormatted: formatRatePercentage(rateNum),
      coverage: null,
      coverageFormatted: 'Unavailable',
      baselineRate: null,
      baselineRateFormatted: 'Unavailable',
      baselineDelta: null,
      baselineDeltaFormatted: 'Unavailable',
      bestOfficialPrize: r.highest_prize_tier_achieved || '無中獎',
      comparabilityStatus: 'UNAVAILABLE',
      comparabilityLabel: '窗口來源未驗證 (Window Source Unavailable)',
      warningCodes: [
        ...(ticketCountMatches ? [] : ['UNAVAILABLE_TICKET_COUNT']),
        'WINDOW_SOURCE_UNVERIFIED',
      ],
      isAvailable: false,
      unrankedReason: null,
    }
  })
}

async function loadT539RankingRows(
  ticketCount: TicketCount,
  window: RankingWindow,
  signal?: AbortSignal,
): Promise<RankingRow[]> {
  const runsPage = await listT539Runs({ limit: 25, offset: 0 }, signal)
  if (!runsPage.items.length) return []
  const run = runsPage.items.find((candidate) => candidate.status === 'COMPLETE')
  if (!run) {
    throw new T539HistoricalRequestError(
      'UNAVAILABLE',
      'T539 Historical Results has no completed run available.',
      503,
    )
  }

  const rankingPage = await getT539Rankings(run.run_id, signal)
  if (rankingPage.run_id !== run.run_id || rankingPage.items.some((row) => row.run_id !== run.run_id)) {
    throw new T539HistoricalRequestError(
      'MALFORMED_RESPONSE',
      'T539 Historical Results returned an unexpected response.',
    )
  }

  const sourceRun: RankingSourceRun = {
    runId: run.run_id,
    status: run.status,
    firstDraw: run.first_draw_id,
    firstDrawDate: run.first_draw_date,
    lastDraw: run.last_draw_id,
    lastDrawDate: run.last_draw_date,
    drawCount: run.draw_count,
  }

  return rankingPage.items.map((r: T539Ranking): RankingRow => {
    const ticketCountMatches = ticketCount === r.native_ticket_count
    const successes = ticketCountMatches ? r.winning_target_count : null
    const observations = ticketCountMatches ? r.eligible_target_count : null
    const rateNum = observations !== null && observations > 0 ? r.winning_target_rate : null

    return {
      lotteryType: 'DAILY_539',
      ticketCount,
      window,
      sourceWindow: null,
      sourceRun,
      officialRank: ticketCountMatches ? r.rank : null,
      rawRank: r.rank,
      strategyId: r.strategy_id,
      displayName: r.strategy_id,
      strategyVersion: r.strategy_version,
      methodFamily: 't539_native',
      lifecycleStatus: 'ONLINE',
      successes,
      observations,
      officialAnyPrizeRate: rateNum,
      officialAnyPrizeRateFormatted: formatRatePercentage(rateNum),
      coverage: null,
      coverageFormatted: 'Unavailable',
      baselineRate: null,
      baselineRateFormatted: 'Unavailable',
      baselineDelta: null,
      baselineDeltaFormatted: 'Unavailable',
      bestOfficialPrize: r.highest_prize_tier_achieved || '無中獎',
      comparabilityStatus: 'UNAVAILABLE',
      comparabilityLabel: '窗口來源未驗證 (Window Source Unavailable)',
      warningCodes: [
        ...(ticketCountMatches ? [] : ['UNAVAILABLE_TICKET_COUNT']),
        'WINDOW_SOURCE_UNVERIFIED',
      ],
      isAvailable: false,
      unrankedReason: null,
    }
  })
}

/**
 * Builds the Multi-Ticket Matrix for all strategies across 2, 3, 5, 10, 20 tickets for a given window.
 */
export async function fetchMultiTicketMatrix(
  lotteryType: LotteryType,
  window: RankingWindow,
  signal?: AbortSignal,
): Promise<MatrixRow[]> {
  // Load data for all canonical ticket counts (2, 3, 5, 10, 20)
  const ticketCountsToFetch: TicketCount[] = lotteryType === 'BIG_LOTTO' ? [5, 2, 3, 10, 20] : [2, 3, 5, 10, 20]
  const rowsPerCount = await Promise.all(
    ticketCountsToFetch.map(async (tc) => ({
      ticketCount: tc,
      // A withheld ticket count stays an unavailable column; the others still load.
      rows: await fetchRankingData(lotteryType, tc, window, signal).catch((error: unknown) => {
        if (isB649RecordsWithheld(error)) return []
        throw error
      }),
    })),
  )

  // Collect all unique strategies
  const strategyMap = new Map<string, {
    strategyId: string
    displayName: string
    methodFamily: string
    lifecycleStatus: string
    cells: Partial<Record<TicketCount, MatrixCell>>
  }>()

  for (const { ticketCount, rows } of rowsPerCount) {
    for (const row of rows) {
      if (!strategyMap.has(row.strategyId)) {
        strategyMap.set(row.strategyId, {
          strategyId: row.strategyId,
          displayName: row.displayName,
          methodFamily: row.methodFamily,
          lifecycleStatus: row.lifecycleStatus,
          cells: {},
        })
      }
      const entry = strategyMap.get(row.strategyId)!
      entry.cells[ticketCount] = {
        ...(row.k5Record ? { k5Record: row.k5Record, producerTies: row.producerTies, projectionSha256: row.projectionSha256 } : {}),
        ticketCount,
        ...(row.k5Record ? { k5Record: row.k5Record, producerTies: row.producerTies, projectionSha256: row.projectionSha256 } : {}),
      officialRank: row.officialRank,
        officialAnyPrizeRate: row.officialAnyPrizeRate,
        officialAnyPrizeRateFormatted: row.officialAnyPrizeRateFormatted,
        baselineDelta: row.baselineDelta,
        baselineDeltaFormatted: row.baselineDeltaFormatted,
        isAvailable: row.isAvailable,
        comparabilityStatus: row.comparabilityStatus,
        comparabilityLabel: row.comparabilityLabel,
        warningCodes: row.warningCodes,
        reason: row.unrankedReason || undefined,
      }
    }
  }

  // Ensure all ticket counts have a cell for every strategy
  const matrixRows: MatrixRow[] = []
  for (const entry of strategyMap.values()) {
    const completeCells: Record<TicketCount, MatrixCell> = {
      2: entry.cells[2] ?? createUnavailableCell(2),
      3: entry.cells[3] ?? createUnavailableCell(3),
      5: entry.cells[5] ?? createUnavailableCell(5),
      10: entry.cells[10] ?? createUnavailableCell(10),
      20: entry.cells[20] ?? createUnavailableCell(20),
    }

    matrixRows.push({
      strategyId: entry.strategyId,
      displayName: entry.displayName,
      methodFamily: entry.methodFamily,
      lifecycleStatus: entry.lifecycleStatus,
      cells: completeCells,
    })
  }

  // Sort rows primarily by 5-ticket rank (or first available rank)
  matrixRows.sort((a, b) => {
    const rankA = a.cells[5]?.k5Record?.source_order ?? a.cells[5]?.officialRank ?? 9999
    const rankB = b.cells[5]?.k5Record?.source_order ?? b.cells[5]?.officialRank ?? 9999
    return rankA - rankB
  })

  return matrixRows
}

function createUnavailableCell(ticketCount: TicketCount): MatrixCell {
  return {
    ticketCount,
    officialRank: null,
    officialAnyPrizeRate: null,
    officialAnyPrizeRateFormatted: 'Unavailable',
    baselineDelta: null,
    baselineDeltaFormatted: 'Unavailable',
    isAvailable: false,
    comparabilityStatus: 'UNAVAILABLE',
    comparabilityLabel: '未提供回測',
    warningCodes: [],
    reason: `${ticketCount} 注未包含在此回測數據集中`,
  }
}

/**
 * Loads cross-window comparison points (FULL / 750 / 300 / 50) for a selected strategy.
 */
export async function fetchCrossWindowData(
  lotteryType: LotteryType,
  ticketCount: TicketCount,
  strategyId: string,
  displayName: string,
  signal?: AbortSignal,
): Promise<CrossWindowData> {
  const windows: RankingWindow[] = ['FULL', 'RECENT_750', 'RECENT_300', 'RECENT_50']
  const windowResults = await Promise.all(
    windows.map(async (w) => {
      const rows = await fetchRankingData(lotteryType, ticketCount, w, signal)
      const match = rows.find((r) => r.strategyId === strategyId)
      return { window: w, row: match }
    }),
  )

  const points: CrossWindowPoint[] = windowResults.map(({ window, row }) => {
    const winOption = WINDOW_OPTIONS.find((wo) => wo.key === window)
    const windowLabel = winOption?.label ?? window
    if (!row || !row.isAvailable) {
      return {
        window,
        windowLabel,
        ...(row?.k5Record ? { k5Record: row.k5Record, producerTies: row.producerTies, projectionSha256: row.projectionSha256 } : {}),
        officialRank: row?.officialRank ?? null,
        officialAnyPrizeRate: null,
        officialAnyPrizeRateFormatted: 'Unavailable',
        baselineRate: null,
        baselineRateFormatted: 'Unavailable',
        baselineDelta: null,
        baselineDeltaFormatted: 'Unavailable',
        observations: row?.observations ?? null,
        coverage: row?.coverage ?? null,
        coverageFormatted: row?.coverageFormatted ?? 'Unavailable',
        isAvailable: false,
      }
    }
    return {
      window,
      windowLabel,
      ...(row.k5Record ? { k5Record: row.k5Record, producerTies: row.producerTies, projectionSha256: row.projectionSha256 } : {}),
      officialRank: row.officialRank,
      officialAnyPrizeRate: row.officialAnyPrizeRate,
      officialAnyPrizeRateFormatted: row.officialAnyPrizeRateFormatted,
      baselineRate: row.baselineRate,
      baselineRateFormatted: row.baselineRateFormatted,
      baselineDelta: row.baselineDelta,
      baselineDeltaFormatted: row.baselineDeltaFormatted,
      observations: row.observations,
      coverage: row.coverage,
      coverageFormatted: row.coverageFormatted,
      isAvailable: true,
    }
  })

  return {
    strategyId,
    displayName,
    ticketCount,
    lotteryType,
    points,
  }
}
