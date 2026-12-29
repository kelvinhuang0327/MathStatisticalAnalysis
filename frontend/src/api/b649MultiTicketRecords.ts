import type { components, paths } from './generated/openapi'

export type B649MultiTicketSummary =
  paths['/api/v1/b649-multi-ticket-records/summary']['get']['responses'][200]['content']['application/json']
export type B649MultiTicketRecordPage =
  paths['/api/v1/b649-multi-ticket-records']['get']['responses'][200]['content']['application/json']
export type B649MultiTicketRecord = B649MultiTicketRecordPage['items'][number]
export type B649ExactNativeRecordPage =
  paths['/api/v1/b649-exact-native-records']['get']['responses'][200]['content']['application/json']
export type B649ExactNativeRecord = components['schemas']['B649ExactNativeRecordView']
export type B649K5Record = components['schemas']['B649K5Record']
export type B649K5RecordPage = components['schemas']['B649K5RecordPageResponse']
export type B649K5Tie = components['schemas']['B649K5Tie']
export type B649K10Record = components['schemas']['B649K10Record']
export type B649PrefixCount = components['schemas']['B649PrefixCount']
export type B649ExactNativeTicketCount = components['schemas']['B649ExactNativeTicketCount']
export type B649HistoryWindow = components['schemas']['B649HistoryWindow']
export type B649SuccessCriterion = components['schemas']['B649SuccessCriterion']
export type B649PrimaryRankingCriterion = 'OFFICIAL_ANY_PRIZE'
export type B649ReproductionStatus =
  | 'BACKTESTED'
  | 'CLOSED_UNEXECUTABLE'
  | 'DUPLICATE_ALIAS'

export const B649_PREFIX_COUNTS = [5, 10, 15, 20] as const satisfies readonly B649PrefixCount[]
export const B649_EXACT_NATIVE_TICKET_COUNTS = [2, 3, 5, 10] as const satisfies readonly B649ExactNativeTicketCount[]
export const B649_HISTORY_WINDOWS = [
  'FULL',
  'RECENT_750',
  'RECENT_300',
  'RECENT_50',
] as const satisfies readonly B649HistoryWindow[]
export const B649_SUCCESS_CRITERIA = [
  'M3_PLUS',
  'M4_PLUS',
  'M5_PLUS',
  'M6',
  'M2_PLUS_SPECIAL',
  'M3_PLUS_SPECIAL',
  'M4_PLUS_SPECIAL',
  'M5_PLUS_SPECIAL',
] as const satisfies readonly B649SuccessCriterion[]
export const B649_PRIMARY_RANKING_CRITERION: B649PrimaryRankingCriterion =
  'OFFICIAL_ANY_PRIZE'
export const B649_REPRODUCTION_STATUSES = [
  'BACKTESTED',
  'CLOSED_UNEXECUTABLE',
  'DUPLICATE_ALIAS',
] as const satisfies readonly B649ReproductionStatus[]
export const B649_RESEARCH_DISCLAIMER =
  '歷史成功率、排名與隨機基準差異僅供描述性研究，不構成未來預測、推薦、上線決策或中獎保證。'

const SUMMARY_ENDPOINT = '/api/v1/b649-multi-ticket-records/summary'
const RECORDS_ENDPOINT = '/api/v1/b649-multi-ticket-records'
const EXACT_NATIVE_RECORDS_ENDPOINT = '/api/v1/b649-exact-native-records'
const SHA256_PATTERN = /^[0-9a-f]{64}$/
const REQUIRED_STRING_PLACEHOLDERS = new Set([
  'UNKNOWN',
  'UNDEFINED',
  'NULL',
  'N/A',
  'NA',
  'TBD',
  'TBC',
  'TODO',
  'UNSET',
  'NOT SET',
  'NOT PROVIDED',
  'PLACEHOLDER',
  '-',
  '--',
  '—',
  '<UNKNOWN>',
  '<UNSET>',
  '<PLACEHOLDER>',
  '未填',
  '待填',
  '未提供',
  '未知',
  '占位',
])

export interface B649MultiTicketRecordQuery {
  prefixCount: B649PrefixCount
  window: B649HistoryWindow
  criterion: B649SuccessCriterion
  q?: string
  methodFamily?: string
  reproductionStatus?: B649ReproductionStatus
  limit: number
  offset: number
}

export interface B649ExactNativeRecordQuery {
  ticketCount: B649ExactNativeTicketCount
  window: B649HistoryWindow
  q?: string
  methodFamily?: string
  reproductionStatus?: B649ReproductionStatus
  limit?: number
  offset?: number
}

export type B649RecordsErrorKind =
  | 'UNAVAILABLE'
  | 'INVALID_REQUEST'
  | 'MALFORMED_RESPONSE'
  | 'NETWORK'
  | 'WITHHELD'

export class B649RecordsRequestError extends Error {
  readonly status: number
  readonly kind: B649RecordsErrorKind
  readonly errorCode: string | null

  constructor(
    message: string,
    status: number,
    kind: B649RecordsErrorKind,
    errorCode: string | null = null,
  ) {
    super(message)
    this.name = 'B649RecordsRequestError'
    this.status = status
    this.kind = kind
    this.errorCode = errorCode
  }
}

type B649SelectionEndFields = Pick<
  B649MultiTicketSummary,
  'selection_end_draw_id' | 'hidden_record_count'
> & { records_available?: boolean }

/** Explain why totals that reach past the selection end are not shown. */
export function b649WithheldNotice(value: B649SelectionEndFields): string | null {
  if (value.records_available === true || !(value.hidden_record_count > 0)) return null
  return `大樂透成績只顯示到挑選期終點（第 ${value.selection_end_draw_id} 期）。這批紀錄只有整段加總，含有終點之後的期別，無法扣除，所以 ${value.hidden_record_count} 筆全部不顯示。`
}

/** Stop before an empty response is mistaken for "no strategies". */
export function assertB649RecordsShown(value: B649SelectionEndFields): void {
  const notice = b649WithheldNotice(value)
  if (notice !== null) throw new B649RecordsRequestError(notice, 200, 'WITHHELD')
}

export function isB649RecordsWithheld(error: unknown): error is B649RecordsRequestError {
  return error instanceof B649RecordsRequestError && error.kind === 'WITHHELD'
}

export async function fetchB649MultiTicketSummary(
  signal?: AbortSignal,
): Promise<B649MultiTicketSummary> {
  return requestJson(SUMMARY_ENDPOINT, isSummary, signal)
}

export async function fetchB649MultiTicketRecords(
  query: B649MultiTicketRecordQuery,
  signal?: AbortSignal,
): Promise<B649MultiTicketRecordPage> {
  assertQueryInteger(query.limit, 'limit', 1, 100)
  assertQueryInteger(query.offset, 'offset', 0)
  const parameters = new URLSearchParams({
    prefix_count: String(query.prefixCount),
    window: query.window,
    criterion: query.criterion,
    limit: String(query.limit),
    offset: String(query.offset),
  })
  if (query.q) parameters.set('q', query.q)
  if (query.methodFamily) parameters.set('method_family', query.methodFamily)
  if (query.reproductionStatus) {
    parameters.set('reproduction_status', query.reproductionStatus)
  }
  return requestJson(
    `${RECORDS_ENDPOINT}?${parameters}`,
    (value): value is B649MultiTicketRecordPage => isRecordPage(value, query),
    signal,
  )
}

export async function fetchB649ExactNativeRecords(
  query: B649ExactNativeRecordQuery,
  signal?: AbortSignal,
): Promise<B649ExactNativeRecordPage> {
  if (query.limit !== undefined) assertQueryInteger(query.limit, 'limit', 1)
  if (query.offset !== undefined) assertQueryInteger(query.offset, 'offset', 0)
  const parameters = new URLSearchParams({
    ticket_count: String(query.ticketCount),
    window: query.window,
  })
  if (query.limit !== undefined) parameters.set('limit', String(query.limit))
  if (query.offset !== undefined) parameters.set('offset', String(query.offset))
  if (query.q) parameters.set('q', query.q)
  if (query.methodFamily) parameters.set('method_family', query.methodFamily)
  if (query.reproductionStatus) {
    parameters.set('reproduction_status', query.reproductionStatus)
  }
  return requestJson(`${EXACT_NATIVE_RECORDS_ENDPOINT}?${parameters}`, isExactNativeRecordPage, signal)
}

async function requestJson<T>(
  url: string,
  validate: (value: unknown) => value is T,
  signal?: AbortSignal,
): Promise<T> {
  let response: Response
  try {
    response = await fetch(url, { signal })
  } catch (error) {
    if (error instanceof DOMException && error.name === 'AbortError') throw error
    throw new B649RecordsRequestError('Network request failed.', 0, 'NETWORK')
  }

  let payload: unknown
  try {
    payload = await response.json()
  } catch {
    throw new B649RecordsRequestError(
      'The server returned invalid JSON.',
      response.status,
      'MALFORMED_RESPONSE',
    )
  }
  if (!response.ok) {
    const errorCode =
      isRecord(payload) && typeof payload.error_code === 'string'
        ? payload.error_code
        : null
    const message =
      isRecord(payload) && typeof payload.message === 'string'
        ? payload.message
        : 'The request failed.'
    throw new B649RecordsRequestError(
      message,
      response.status,
      response.status === 503 ? 'UNAVAILABLE' : 'INVALID_REQUEST',
      errorCode,
    )
  }
  if (!validate(payload)) {
    throw new B649RecordsRequestError(
      'The server response did not match the pinned B649 contract.',
      response.status,
      'MALFORMED_RESPONSE',
    )
  }
  return payload
}

function hasSelectionEnd(value: Record<string, unknown>): boolean {
  return (
    isInteger(value.hidden_record_count) &&
    (value.selection_end_draw_id === null
      ? value.hidden_record_count === 0
      : typeof value.selection_end_draw_id === 'string' &&
        /^\d{9}$/.test(value.selection_end_draw_id))
  )
}

function isSummary(value: unknown): value is B649MultiTicketSummary {
  if (!isRecord(value) || !isRecord(value.progress)) return false
  const progress = value.progress
  return (
    isInteger(progress.total_strategy_count) &&
    isInteger(progress.reproduced_count) &&
    isInteger(progress.backtested_count) &&
    isInteger(progress.closed_count) &&
    isInteger(progress.duplicate_alias_count) &&
    isInteger(progress.owner_decision_required_count) &&
    isInteger(progress.uncompleted_count) &&
    isExactNumberArray(value.prefix_counts, B649_PREFIX_COUNTS) &&
    isExactStringArray(value.windows, B649_HISTORY_WINDOWS) &&
    isExactStringArray(value.success_criteria, B649_SUCCESS_CRITERIA) &&
    value.primary_ranking_criterion === B649_PRIMARY_RANKING_CRITERION &&
    Array.isArray(value.method_families) &&
    // The catalog really has a family named "unknown"; it is not a placeholder here.
    value.method_families.every((family) => family === 'unknown' || isString(family)) &&
    isExactStringArray(value.reproduction_statuses, B649_REPRODUCTION_STATUSES) &&
    isSha256(value.catalog_sha256) &&
    typeof value.records_available === 'boolean' &&
    (value.projection_sha256 === null || isSha256(value.projection_sha256)) &&
    (value.source_report_count === null || isInteger(value.source_report_count)) &&
    hasSelectionEnd(value) &&
    value.research_disclaimer === B649_RESEARCH_DISCLAIMER
  )
}

function isRecordPage(
  value: unknown,
  query: B649MultiTicketRecordQuery,
): value is B649MultiTicketRecordPage {
  if (!isRecord(value) || !Array.isArray(value.items)) return false
  const items = value.items
  const validItemIdentity = items.every(
    (item) =>
      isMultiTicketRecord(item) &&
      item.prefix_count === query.prefixCount &&
      item.window === query.window &&
      item.criterion === query.criterion,
  )
  const validPageRange =
    isInteger(value.total) &&
    isInteger(value.offset) &&
    value.offset === query.offset &&
    items.length ===
      Math.min(query.limit, Math.max(value.total - value.offset, 0))
  return (
    validItemIdentity &&
    items.length <= query.limit &&
    isInteger(value.total) &&
    value.limit === query.limit &&
    value.offset === query.offset &&
    B649_PREFIX_COUNTS.includes(value.prefix_count as B649PrefixCount) &&
    B649_HISTORY_WINDOWS.includes(value.window as B649HistoryWindow) &&
    B649_SUCCESS_CRITERIA.includes(value.criterion as B649SuccessCriterion) &&
    value.prefix_count === query.prefixCount &&
    value.window === query.window &&
    value.criterion === query.criterion &&
    validPageRange &&
    hasSelectionEnd(value) &&
    value.research_disclaimer === B649_RESEARCH_DISCLAIMER
  )
}

function isMultiTicketRecord(value: unknown): value is B649MultiTicketRecord {
  if (!isRecord(value)) return false
  const nullableInteger = (item: unknown) => item === null || isInteger(item)
  const nullableString = (item: unknown) => item === null || typeof item === 'string'
  const nullableBoolean = (item: unknown) => item === null || typeof item === 'boolean'
  return (
    isString(value.strategy_id) &&
    isString(value.strategy_version) &&
    isString(value.legacy_method_id) &&
    isString(value.source_path) &&
    isString(value.method_family) &&
    B649_REPRODUCTION_STATUSES.includes(
      value.reproduction_status as B649ReproductionStatus,
    ) &&
    nullableString(value.duplicate_alias_target) &&
    B649_PREFIX_COUNTS.includes(value.prefix_count as B649PrefixCount) &&
    B649_HISTORY_WINDOWS.includes(value.window as B649HistoryWindow) &&
    B649_SUCCESS_CRITERIA.includes(value.criterion as B649SuccessCriterion) &&
    nullableInteger(value.rank) &&
    nullableInteger(value.official_rank) &&
    nullableInteger(value.official_any_prize_count) &&
    nullableString(value.official_any_prize_rate) &&
    nullableString(value.official_random_baseline_probability) &&
    nullableString(value.official_random_baseline_delta) &&
    nullableString(value.unranked_reason) &&
    nullableInteger(value.success_count) &&
    nullableInteger(value.effective_backtest_draw_count) &&
    nullableInteger(value.successful_execution_count) &&
    nullableString(value.historical_success_rate) &&
    nullableString(value.random_baseline_success_rate) &&
    nullableString(value.random_baseline_rate_difference) &&
    nullableString(value.coverage) &&
    nullableInteger(value.window_available_draws) &&
    nullableInteger(value.window_requested_draws) &&
    nullableBoolean(value.window_complete) &&
    (value.official_prize_counts === null ||
      isOfficialPrizeCounts(value.official_prize_counts)) &&
    nullableInteger(value.no_prize_count) &&
    (value.report_sha256 === null || isSha256(value.report_sha256)) &&
    (value.report_file_sha256 === null || isSha256(value.report_file_sha256)) &&
    isSha256(value.catalog_sha256)
  )
}

function isExactNativeRecordPage(value: unknown): value is B649ExactNativeRecordPage {
  if (isRecord(value) && value.ticket_count === 5) return isK5RecordPage(value)
  return (
    isRecord(value) &&
    Array.isArray(value.items) &&
    value.items.every(isExactNativeRecord) &&
    isInteger(value.total) &&
    isInteger(value.limit) &&
    isInteger(value.offset) &&
    B649_EXACT_NATIVE_TICKET_COUNTS.includes(value.ticket_count as B649ExactNativeTicketCount) &&
    B649_HISTORY_WINDOWS.includes(value.window as B649HistoryWindow) &&
    isString(value.criterion) &&
    hasSelectionEnd(value) &&
    value.research_disclaimer === B649_RESEARCH_DISCLAIMER
  )
}

function isExactNativeRecord(value: unknown): value is B649ExactNativeRecord | B649K10Record {
  if (!isRecord(value)) return false
  if (value.ticket_count === 10) return isK10Record(value)
  const nullableInteger = (item: unknown) => item === null || isInteger(item)
  const nullableString = (item: unknown) => item === null || typeof item === 'string'
  const nullableBoolean = (item: unknown) => item === null || typeof item === 'boolean'
  return (
    isString(value.strategy_id) &&
    isString(value.strategy_version) &&
    isString(value.legacy_method_id) &&
    isString(value.source_path) &&
    isString(value.method_family) &&
    B649_REPRODUCTION_STATUSES.includes(
      value.reproduction_status as B649ReproductionStatus,
    ) &&
    nullableString(value.duplicate_alias_target) &&
    B649_EXACT_NATIVE_TICKET_COUNTS.includes(value.ticket_count as B649ExactNativeTicketCount) &&
    B649_HISTORY_WINDOWS.includes(value.window as B649HistoryWindow) &&
    isString(value.criterion) &&
    (value.metric_status === 'AVAILABLE' || value.metric_status === 'UNAVAILABLE') &&
    typeof value.rankable === 'boolean' &&
    nullableString(value.unavailable_reason) &&
    nullableString(value.metrics_unavailable_reason) &&
    nullableString(value.unranked_reason) &&
    (value.rank === undefined || nullableInteger(value.rank)) &&
    nullableInteger(value.official_any_prize_count) &&
    nullableString(value.official_any_prize_rate) &&
    nullableString(value.official_random_baseline_probability) &&
    nullableString(value.official_random_baseline_delta) &&
    nullableString(value.coverage) &&
    (value.official_prize_counts === null ||
      isOfficialPrizeCounts(value.official_prize_counts)) &&
    nullableInteger(value.no_prize_count) &&
    nullableInteger(value.available_observation_count) &&
    nullableInteger(value.effective_backtest_draw_count) &&
    nullableInteger(value.successful_observation_count) &&
    nullableInteger(value.window_available_draws) &&
    nullableInteger(value.window_requested_draws) &&
    nullableBoolean(value.window_complete) &&
    nullableString(value.native_ticket_count_classification) &&
    nullableString(value.authority_mode) &&
    isSha256(value.catalog_sha256) &&
    (value.official_rank === undefined || value.official_rank === null)
  )
}

function isK5Authority(value: Record<string, unknown>): boolean {
  return isRecord(value.provenance) &&
    value.provenance.k === 5 && value.provenance.cutoff === '115000084' &&
    isExactNumberArray(value.provenance.sealed_manifest_k_values, [2, 3, 5]) &&
    isExactNumberArray(value.provenance.target_evidence_k_values, [2, 3, 5]) &&
    isExactNumberArray(value.provenance.source_ranking_k_values, [2, 3, 5, 10]) &&
    isRecord(value.window_boundary) && value.window_boundary.last_target === '115000084'
}

function isK5RecordPage(value: Record<string, unknown>): value is B649K5RecordPage {
  return value.ticket_count === 5 && value.criterion === 'OFFICIAL_ANY_PRIZE' &&
    B649_HISTORY_WINDOWS.includes(value.window as B649HistoryWindow) &&
    Array.isArray(value.items) && value.items.every((row: unknown) =>
      isRecord(row) && isK5Record(row) && row.window === value.window) &&
    isInteger(value.total) && isInteger(value.limit) && isInteger(value.offset) &&
    isSha256(value.projection_sha256) && hasSelectionEnd(value) &&
    (value.provenance === null && value.window_boundary === null
      ? value.items.length === 0
      : isK5Authority(value)) &&
    Array.isArray(value.ties) && value.ties.every((tie: unknown) =>
      isRecord(tie) && isInteger(tie.rank) && isString(tie.strategy_id)) &&
    value.research_disclaimer === B649_RESEARCH_DISCLAIMER
}

function isK5Record(value: Record<string, unknown>): value is B649K5Record {
  const nullableInteger = (v: unknown) => v === null || isInteger(v)
  const nullableDecimal = (v: unknown) => v === null || (typeof v === 'string' && /^-?\d+\.\d{18}$/.test(v))
  const nullableString = (v: unknown) => v === null || typeof v === 'string'
  const metrics = [value.official_any_prize_rate, value.official_random_baseline, value.baseline_delta, value.coverage]
  return value.ticket_count === 5 && value.native_ticket_count === 5 && value.criterion === 'OFFICIAL_ANY_PRIZE' &&
    B649_HISTORY_WINDOWS.includes(value.window as B649HistoryWindow) &&
    isString(value.strategy_id) && isString(value.display_name) && isString(value.strategy_version) &&
    nullableString(value.catalog_strategy_version) && nullableString(value.legacy_method_id) &&
    nullableString(value.source_path) && nullableString(value.method_family) &&
    (value.reproduction_status === null || B649_REPRODUCTION_STATUSES.includes(value.reproduction_status as B649ReproductionStatus)) &&
    nullableString(value.duplicate_alias_target) &&
    isInteger(value.source_order) && value.source_order > 0 &&
    nullableInteger(value.position) && nullableInteger(value.rank) && value.official_rank === value.rank &&
    nullableString(value.metric_unavailable_reason) && metrics.every(nullableDecimal) &&
    nullableInteger(value.official_any_prize_numerator) && nullableInteger(value.official_any_prize_denominator) &&
    nullableInteger(value.evaluated_draws) && isInteger(value.requested_draws) &&
    nullableString(value.first_evaluated_draw) && nullableString(value.last_evaluated_draw) &&
    (value.best_prize_counts === null || (isRecord(value.best_prize_counts) && Object.values(value.best_prize_counts).every(isInteger))) &&
    isRecord(value.replay_status_counts) && Object.values(value.replay_status_counts).every(isInteger) &&
    isInteger(value.typed_replay_failures_count) &&
    isRecord(value.provenance) && isSha256(value.provenance.source_ranking_sha256) &&
    value.provenance.k === 5 && value.provenance.cutoff === '115000084' &&
    isRecord(value.window_boundary) && value.window_boundary.last_target === '115000084' &&
    ((value.metric_status === 'AVAILABLE' && metrics.every((v) => v !== null) &&
      value.rank !== null && value.position !== null && value.metric_unavailable_reason === null) ||
     (value.metric_status === 'UNAVAILABLE' && metrics.every((v) => v === null) &&
      value.rank === null && isString(value.metric_unavailable_reason)))
}

function isK10Record(value: Record<string, unknown>): value is B649K10Record {
  const nullableInteger = (v: unknown) => v === null || isInteger(v)
  const nullableDecimal = (v: unknown) => v === null || (typeof v === 'string' && /^-?\d+\.\d{18}$/.test(v))
  const nullableString = (v: unknown) => v === null || typeof v === 'string'
  return value.native_ticket_count === 10 && value.criterion === 'OFFICIAL_ANY_PRIZE' &&
    B649_HISTORY_WINDOWS.includes(value.window as B649HistoryWindow) &&
    isString(value.strategy_id) && isString(value.display_name) && isString(value.strategy_version) &&
    isString(value.method_family) && isString(value.reproduction_status) &&
    isInteger(value.source_order) && value.source_order > 0 && value.position === null &&
    nullableInteger(value.rank) && value.official_rank === value.rank &&
    (value.metric_status === 'AVAILABLE' || value.metric_status === 'UNAVAILABLE') &&
    nullableString(value.unranked_reason) && nullableString(value.unavailable_reason) &&
    nullableDecimal(value.official_any_prize_rate) && nullableDecimal(value.official_random_baseline) &&
    nullableDecimal(value.baseline_delta) && nullableDecimal(value.coverage) &&
    nullableInteger(value.official_any_prize_numerator) && nullableInteger(value.official_any_prize_denominator) &&
    nullableInteger(value.evaluated_draws) && isInteger(value.requested_draws) &&
    (value.best_prize_counts === null || (isRecord(value.best_prize_counts) && Object.values(value.best_prize_counts).every(isInteger))) &&
    isRecord(value.provenance) && isSha256(value.provenance.source_ranking_sha256) &&
    value.provenance.cutoff === '115000084' && value.provenance.k === 10
}

function isOfficialPrizeCounts(value: unknown): boolean {
  return (
    isRecord(value) &&
    isInteger(value.first) &&
    isInteger(value.second) &&
    isInteger(value.third) &&
    isInteger(value.fourth) &&
    isInteger(value.fifth) &&
    isInteger(value.sixth) &&
    isInteger(value.seventh) &&
    isInteger(value.general)
  )
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function isInteger(value: unknown): value is number {
  return Number.isSafeInteger(value) && Number(value) >= 0
}

function assertQueryInteger(
  value: number,
  name: string,
  minimum: number,
  maximum?: number,
): void {
  if (
    !isInteger(value) ||
    value < minimum ||
    (maximum !== undefined && value > maximum)
  ) {
    throw new B649RecordsRequestError(
      maximum === undefined
        ? `The ${name} query parameter must be a safe integer greater than or equal to ${minimum}.`
        : `The ${name} query parameter must be a safe integer between ${minimum} and ${maximum}.`,
      0,
      'INVALID_REQUEST',
    )
  }
}

function isString(value: unknown): value is string {
  if (typeof value !== 'string') return false
  const normalized = value.trim().toUpperCase()
  return normalized.length > 0 && !REQUIRED_STRING_PLACEHOLDERS.has(normalized)
}

function isSha256(value: unknown): value is string {
  return typeof value === 'string' && SHA256_PATTERN.test(value)
}

function isExactNumberArray(
  value: unknown,
  expected: readonly number[],
): boolean {
  return (
    Array.isArray(value) &&
    value.length === expected.length &&
    expected.every((item, index) => value[index] === item)
  )
}

function isExactStringArray(
  value: unknown,
  expected: readonly string[],
): boolean {
  return (
    Array.isArray(value) &&
    value.length === expected.length &&
    expected.every((item, index) => value[index] === item)
  )
}
