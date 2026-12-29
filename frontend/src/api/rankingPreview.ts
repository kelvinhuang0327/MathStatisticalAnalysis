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

const BASELINE_POLICY = 'UNIFORM_IID_LEGAL_TICKETS_WITH_REPLACEMENT'
const SCOPE_STATUSES = new Set(['MANIFEST', 'OUTSIDE_MANIFEST', 'UNLINKED', 'WINDOW_UNDETERMINED'])
const EXCLUSION_REASONS = new Set([
  'NO_MANIFEST',
  'CUTOFF_UNKNOWN',
  'SOURCE_UNKNOWN',
  'CONFIRMED_FUTURE_PARAMETERS',
])
const COMPARISON_NOTES = new Set([
  'NOT_RANKED', 'SINGLE_ROW_GROUP', 'DUPLICATE_STRATEGY', 'DRAW_EVIDENCE_MISMATCH',
  'DRAW_EVIDENCE_UNVERIFIED', 'TICKET_EVIDENCE_UNVERIFIED',
])
const SOURCE_PARITY_CONCLUSIONS = new Set([
  'SAME', 'TIE_ONLY', 'DIFFERENT', 'UNSEEDED', 'UNRESOLVED', 'NO_ORIGINAL', 'NOT_CHECKED', 'UNAVAILABLE',
])
const DERIVED_GAIN_TOLERANCE = 1e-9

function isCount(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0
}

function isNullableFiniteNumber(value: unknown): value is number | null {
  return value === null || (typeof value === 'number' && Number.isFinite(value))
}

function isProbability(value: unknown): value is number | null {
  return value === null || (typeof value === 'number' && Number.isFinite(value) && value >= 0 && value <= 1)
}

function isNullableInteger(value: unknown): value is number | null {
  return value === null || isCount(value)
}

function isOptionalNullableFiniteNumber(row: Record<string, unknown>, key: string): boolean {
  const value = row[key]
  return value === undefined || isNullableFiniteNumber(value)
}

function matchesDifference(derived: number | null, minuend: number | null, subtrahend: number | null): boolean {
  if (minuend === null || subtrahend === null) return true
  return derived !== null && Math.abs(derived - (minuend - subtrahend)) <= DERIVED_GAIN_TOLERANCE
}

/** A single unique portfolio can have several identical displayed rows. */
function hasValidComparison(row: Record<string, unknown>): boolean {
  const { comparison_rank: rank, comparison_group_size: size, comparison_group_id: group,
    comparison_p_holm: pHolm, comparison_note: note } = row
  if (rank !== undefined && !isNullableInteger(rank)) return false
  if (size !== undefined && !isNullableInteger(size)) return false
  if (size === 0) return false
  if (typeof rank === 'number' && (rank < 1 || typeof size !== 'number' || rank > size)) return false
  if (typeof rank === 'number' && size === 1 &&
      !(typeof group === 'string' && group.length > 0 && typeof row.ticket_sequence_fingerprint === 'string')) return false
  if (group !== undefined && group !== null && typeof group !== 'string') return false
  if (pHolm !== undefined && !isProbability(pHolm)) return false
  return note === undefined || note === null || (typeof note === 'string' && COMPARISON_NOTES.has(note))
}

function isOfficialRankingRow(value: unknown): value is RankingRow {
  if (!isRecord(value)) return false
  const row = value
  if (!['RULES_OR_MATH', 'BACKTEST_SELECTED', 'PORTED_ONLY', 'SOURCE_UNKNOWN', 'PENDING_AUDIT']
    .includes(String(row.parameter_source_category))) return false
  if (!['CONFIRMED_NO_FUTURE', 'CONFIRMED_FUTURE', 'UNDETERMINED', 'NOT_AUDITED']
    .includes(String(row.parameter_lookahead_status))) return false
  if (typeof row.parameter_source_text !== 'string' || !row.parameter_source_text
      || !(row.parameter_source_reason === null || typeof row.parameter_source_reason === 'string')
      || !(row.parameter_source_group_id === null || typeof row.parameter_source_group_id === 'string')) return false
  if (!['strategy_id', 'strategy_name', 'strategy_version', 'execution_version', 'dataset_identity', 'run_id']
    .every(key => typeof row[key] === 'string')) return false
  if (typeof row.registered !== 'boolean' || typeof row.scope_status !== 'string' || !SCOPE_STATUSES.has(row.scope_status)) return false
  if (!['missing_target_evidence', 'conflicting_target_evidence', 'successes', 'evaluated', 'missing', 'unknown']
    .every(key => isCount(row[key]))) return false
  const successes = row.successes as number
  const evaluated = row.evaluated as number
  if (!['failed_count', 'not_eligible_count', 'warmup_excluded_count']
    .every(key => row[key] === undefined || isCount(row[key]))) return false
  if (!isNullableInteger(row.ticket_count)
    || !Array.isArray(row.target_ids)
    || !row.target_ids.every(id => typeof id === 'string')
    || !(row.start_date === null || typeof row.start_date === 'string')
    || !(row.end_date === null || typeof row.end_date === 'string')) return false
  if (![row.rate, row.baseline, row.exact_expectation].every(isProbability)
      || (row.original_rate !== undefined && !isProbability(row.original_rate))) return false
  if (successes > evaluated || evaluated > row.target_ids.length) return false
  const rate = row.rate as number | null
  if (rate !== null) {
    if (evaluated === 0 || Math.abs(rate - successes / evaluated) > DERIVED_GAIN_TOLERANCE) return false
  }
  if (!['rate', 'baseline', 'delta', 'exact_expectation', 'structural_gain', 'predictive_gain']
    .every(key => isNullableFiniteNumber(row[key]))) return false
  const baseline = row.baseline as number | null
  const exactExpectation = row.exact_expectation as number | null
  const delta = row.delta as number | null
  const structuralGain = row.structural_gain as number | null
  const predictiveGain = row.predictive_gain as number | null
  if (!matchesDifference(delta, rate, baseline)
      || !matchesDifference(structuralGain, exactExpectation, baseline)
      || !matchesDifference(predictiveGain, rate, exactExpectation)) return false
  if (!['original_rate', 'predictive_gain_ci_low', 'predictive_gain_ci_high', 'predictive_gain_p_value',
    'predictive_gain_p_holm', 'predictive_gain_shrunk', 'minimum_detectable_gain']
    .every(key => isOptionalNullableFiniteNumber(row, key))) return false
  if (row.original_evaluated !== undefined && !isNullableInteger(row.original_evaluated)) return false
  if (row.predictive_gain_p_value !== undefined && !isProbability(row.predictive_gain_p_value)) return false
  if (row.predictive_gain_p_holm !== undefined && !isProbability(row.predictive_gain_p_holm)) return false
  const ciLow = row.predictive_gain_ci_low
  const ciHigh = row.predictive_gain_ci_high
  if (ciLow !== undefined && ciLow !== null
      && (!isNullableFiniteNumber(ciLow) || ciLow < -1 || ciLow > 1)) return false
  if (ciHigh !== undefined && ciHigh !== null
      && (!isNullableFiniteNumber(ciHigh) || ciHigh < -1 || ciHigh > 1)) return false
  if (isNullableFiniteNumber(ciLow) && ciLow !== null
      && isNullableFiniteNumber(ciHigh) && ciHigh !== null && ciLow > ciHigh) return false
  const shrunkGain = row.predictive_gain_shrunk
  if (shrunkGain !== undefined && shrunkGain !== null
      && (!isNullableFiniteNumber(shrunkGain) || shrunkGain < -1 || shrunkGain > 1)) return false
  if (!((row.unknown_reason === null) || typeof row.unknown_reason === 'string')) return false
  if (row.rank !== null && !isCount(row.rank)) return false
  if (!hasValidComparison(row)) return false
  if (row.structural_parent_id !== undefined && !(row.structural_parent_id === null || typeof row.structural_parent_id === 'string')) return false
  if (row.structural_variant_id !== undefined && !(row.structural_variant_id === null || typeof row.structural_variant_id === 'string')) return false
  if (row.merged_into !== undefined && !(row.merged_into === null || typeof row.merged_into === 'string')) return false
  if (row.zero_predictive_gain !== undefined && typeof row.zero_predictive_gain !== 'boolean') return false
  if (row.ranking_exclusion_reason !== undefined
      && row.ranking_exclusion_reason !== null
      && (typeof row.ranking_exclusion_reason !== 'string' || !EXCLUSION_REASONS.has(row.ranking_exclusion_reason))) return false
  if (!isRecord(row.source_parity)) return false
  const parity = row.source_parity
  if (typeof parity.conclusion !== 'string' || !SOURCE_PARITY_CONCLUSIONS.has(parity.conclusion)
      || !(parity.compared_periods === null || isCount(parity.compared_periods))
      || !(parity.different_periods === null || isCount(parity.different_periods))
      || (parity.different_periods !== null && parity.compared_periods !== null
        && (parity.different_periods as number) > (parity.compared_periods as number))
      || !(parity.repaired_strategy_id === null || typeof parity.repaired_strategy_id === 'string')
      || !(parity.repaired_strategy_enabled === null || typeof parity.repaired_strategy_enabled === 'boolean')) return false
  return true
}

function isRunDiagnostic(value: unknown): boolean {
  if (!isRecord(value)) return false
  return value.kind === 'INVALID_MANIFEST_NO_STRATEGY_IDENTITY'
    && typeof value.run_id === 'string'
    && typeof value.matrix_reason === 'string'
    && value.successes === 0
    && value.evaluated === 0
    && value.denominator === 0
    && value.rate === null
    && value.baseline === null
    && value.delta === null
    && value.rank === null
}

function isFamilyVerdict(value: unknown): boolean {
  if (value === null) return true
  if (!isRecord(value)) return false
  if (typeof value.verdict !== 'string'
      || !['PREDICTION_SIGNIFICANT', 'LAYOUT_ONLY', 'NO_EDGE', 'NOT_ENOUGH_DATA'].includes(value.verdict)) return false
  if (!isProbability(value.alpha)
      || value.alpha === null
      || value.alpha === 0
      || !['ranked', 'layout_above_random', 'tested', 'holm_significant', 'bh_significant'].every(key => isCount(value[key]))) return false
  if ((value.layout_above_random as number) > (value.ranked as number)
      || (value.tested as number) > (value.ranked as number)
      || (value.holm_significant as number) > (value.tested as number)
      || (value.bh_significant as number) > (value.tested as number)) return false
  if (value.best === null) return true
  if (!isRecord(value.best)) return false
  const best = value.best
  return typeof best.strategy_id === 'string'
    && typeof best.strategy_name === 'string'
    && isNullableInteger(best.ticket_count)
    && isNullableFiniteNumber(best.predictive_gain)
    && isProbability(best.p_value) && best.p_value !== null
    && isProbability(best.p_holm) && best.p_holm !== null
}

/** Validates the actual Pydantic wire contract before preview or legacy behavior can consume it. */
export function isValidOfficialRankingResponse(
  value: unknown,
  lottery: LotteryType,
  window: RankingWindow,
): value is RankingPreviewResponse {
  if (!isRecord(value)
      || value.lottery_type !== lottery
      || value.window !== window
      || value.baseline_policy !== BASELINE_POLICY
      || !Array.isArray(value.items)
      || !value.items.every(isOfficialRankingRow)
      || (value.excluded_items !== undefined
        && value.excluded_items !== null
        && (!Array.isArray(value.excluded_items) || !value.excluded_items.every(isOfficialRankingRow)))) return false
  if (!isRecord(value.eligibility_summary)) return false
  const summary = value.eligibility_summary
  if (!['strategy_versions', 'included', 'excluded'].every(key => isCount(summary[key]))) return false
  const reasonCounts = summary.excluded_by_reason
  if (!isRecord(reasonCounts)
      || !['NO_MANIFEST', 'CUTOFF_UNKNOWN', 'SOURCE_UNKNOWN'].every(key => isCount(reasonCounts[key]))
      || (reasonCounts.CONFIRMED_FUTURE_PARAMETERS !== undefined
        && !isCount(reasonCounts.CONFIRMED_FUTURE_PARAMETERS))) return false
  if (!isRecord(value.parameter_source_summary)) return false
  const sourceSummary = value.parameter_source_summary
  if (!isCount(sourceSummary.items_total)
      || (sourceSummary.registry_status !== 'READY' && sourceSummary.registry_status !== 'FALLBACK')
      || !(sourceSummary.failure_reason === null || typeof sourceSummary.failure_reason === 'string')) return false
  const countsByCategory = sourceSummary.counts_by_category
  if (!isRecord(countsByCategory)
      || !['RULES_OR_MATH', 'BACKTEST_SELECTED', 'PORTED_ONLY', 'SOURCE_UNKNOWN', 'PENDING_AUDIT']
        .every(key => isCount(countsByCategory[key]))) return false
  const countsByLookaheadStatus = sourceSummary.counts_by_lookahead_status
  if (!isRecord(countsByLookaheadStatus)
      || !['CONFIRMED_NO_FUTURE', 'CONFIRMED_FUTURE', 'UNDETERMINED', 'NOT_AUDITED']
        .every(key => isCount(countsByLookaheadStatus[key]))) return false
  if (sourceSummary.items_total !== value.items.length) return false
  if (value.run_diagnostics !== undefined
      && (!Array.isArray(value.run_diagnostics) || !value.run_diagnostics.every(isRunDiagnostic))) return false
  return value.family_verdict === undefined || isFamilyVerdict(value.family_verdict)
}

function addPendingParameterSourceFallback(payload: unknown): unknown {
  if (!isRecord(payload) || !Array.isArray(payload.items)) return payload
  const everyRowOmitsSource = (rows: unknown[]): boolean => rows.every((row) =>
    isRecord(row)
    && !('parameter_source_category' in row)
    && !('parameter_lookahead_status' in row)
    && !('parameter_source_text' in row)
    && !('parameter_source_reason' in row)
    && !('parameter_source_group_id' in row))
  const items = payload.items
  const excluded = Array.isArray(payload.excluded_items) ? payload.excluded_items : []
  if ('parameter_source_summary' in payload || !everyRowOmitsSource(items) || !everyRowOmitsSource(excluded)) {
    return payload
  }

  const pendingFields = {
    parameter_source_category: 'PENDING_AUDIT',
    parameter_lookahead_status: 'NOT_AUDITED',
    parameter_source_text: '參數：尚未稽核',
    parameter_source_reason: 'SOURCE_FIELDS_NOT_PROVIDED',
    parameter_source_group_id: null,
  }
  const countsByCategory = {
    RULES_OR_MATH: 0,
    BACKTEST_SELECTED: 0,
    PORTED_ONLY: 0,
    SOURCE_UNKNOWN: 0,
    PENDING_AUDIT: items.length,
  }
  const countsByLookahead = {
    CONFIRMED_NO_FUTURE: 0,
    CONFIRMED_FUTURE: 0,
    UNDETERMINED: 0,
    NOT_AUDITED: items.length,
  }
  return {
    ...payload,
    items: items.map((row) => ({ ...row as Record<string, unknown>, ...pendingFields })),
    ...(Array.isArray(payload.excluded_items)
      ? { excluded_items: excluded.map((row) => ({ ...row as Record<string, unknown>, ...pendingFields })) }
      : {}),
    parameter_source_summary: {
      items_total: items.length,
      counts_by_category: countsByCategory,
      counts_by_lookahead_status: countsByLookahead,
      registry_status: 'FALLBACK',
      failure_reason: 'SOURCE_FIELDS_NOT_PROVIDED',
    },
  }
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
  payload = addPendingParameterSourceFallback(payload)
  if (!isValidOfficialRankingResponse(payload, lottery, window)) {
    throw new RankingPreviewError('MALFORMED_RESPONSE', '唯讀排行預覽回應缺少必要資料或與請求不符')
  }

  const normalizeOptionalCounts = (row: RankingRow): RankingRow => ({
    ...row,
    failed_count: row.failed_count === undefined ? 0 : row.failed_count,
    not_eligible_count: row.not_eligible_count === undefined ? 0 : row.not_eligible_count,
    warmup_excluded_count: row.warmup_excluded_count === undefined ? 0 : row.warmup_excluded_count,
  })

  return {
    ...payload,
    run_diagnostics: payload.run_diagnostics ?? [],
    items: payload.items.map(normalizeOptionalCounts),
    excluded_items: payload.excluded_items?.map(normalizeOptionalCounts) ?? payload.excluded_items,
  } as RankingPreviewResponse
}

/** Testable mirror of the existing write-capable route behavior, kept separate from preview. */
export async function fetchOfficialRankingWithExclusionRecording(
  lottery: LotteryType,
  window: RankingWindow,
  request: typeof fetch,
  onExclusionRecordError?: (message: string) => void,
): Promise<RankingPreviewResponse> {
  const result = await fetchOfficialRankingReadOnlyPreview(lottery, window, request)
  const exclusions = (result.excluded_items ?? []).flatMap((row) => {
    const reason = row.ranking_exclusion_reason
    return reason === null || reason === undefined
      ? []
      : [{ ...row, lottery_type: lottery, evaluation_window: window, exclusion_reason: reason }]
  })
  if (exclusions.length > 0) {
    const controller = new AbortController()
    const timeout = setTimeout(() => controller.abort(), 10_000)
    void request('/api/experiment-results/ranking-exclusions', {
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
  return result
}
