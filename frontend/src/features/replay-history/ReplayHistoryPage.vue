<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, toRaw, watch } from 'vue'

import { listHistoricalImportRuns, type HistoricalImportRunPage } from '../../api/historicalImports'
import {
  listHistoricalRunStrategies,
  listHistoricalRunReplayPortfolios,
  HistoricalResultsRequestError,
  type HistoricalReplayPageResponse,
  type HistoricalStrategySummaryListResponse,
  type HistoricalStrategySummaryView,
  type TicketCountFilter,
} from '../../api/historicalResults'
import {
  getOptimalReplayPortfolioRankings,
  isValidScoringArtifactSha256,
  ReplayPortfolioRankingsRequestError,
  type ReplayPortfolioRankingResponse,
} from '../../api/replayPortfolioRankings'
import {
  getReplayScoringOverallAggregate,
  getReplayScoringRun,
  listReplayScoringPredictions,
  listReplayScoringStrategyAggregates,
  ReplayScoringProjectionsRequestError,
  type ReplayOverallAggregateResponse,
  type ReplayScoredPredictionView,
  type ReplayScoringPredictionsQuery,
  type ReplayStrategyAggregateView,
} from '../../api/replayScoringProjections'
import type { LotteryType } from '../../api/strategies'
import {
  getReplayBackfillCoverage,
  getReplayBackfillCoverageSummary,
  getReplayBackfillStrategyHistoryCounts,
  getMainThreeSummary,
  getUniformEightSummary,
  HEDGE_K3_STRATEGY_ID,
  isValidReplayDateRange,
  listReplayStrategyRuns,
  listReplayBackfillPredictions,
  listReplayBackfillStrategies,
  listReplayStrategyInventory,
  REPLAY_BACKFILL_LOTTERY_TYPES,
  REPLAY_BACKFILL_PERIODS,
  ReplayBackfillRequestError,
  type ReplayBackfillCoverageSummary,
  type ReplayBackfillCoverage,
  type ReplayBackfillDataStatus,
  type ReplayBackfillLotteryType,
  type ReplayBackfillPeriod,
  type ReplayBackfillPredictionItem,
  type ReplayBackfillStrategyItem,
  type ReplayBackfillStrategyHistoryCounts,
  type ReplayBackfillStrategyRunItem,
  type ReplayStrategyInventoryItem,
  type UniformEightSummary,
  type MainThreeSummary,
} from '../../api/replayBackfill'
import { lotteryTypeDisplayLabel } from '../../utils/lotteryDisplayLabel'
import LotteryNumberBall from '../../components/LotteryNumberBall.vue'
import K3ComparisonPanel from './K3ComparisonPanel.vue'
import ReplayPairComparison from './ReplayPairComparison.vue'
import ReplayCoverageScan from './ReplayCoverageScan.vue'
import HedgeK3Summary from './HedgeK3Summary.vue'
import {
  assessReplayScoreTrust,
  type ReplayScoreTrustAssessment,
} from './replayScoreTrust'
import { historyCountsContradiction, historyStatusCountsLabel, unlistedHistoryCount, type HistoryCounts } from './historyCounts'
import {
  readReplayHistoryLink,
  type ExactReplayHistoryIdentity,
} from './replayHistoryLink'

function lotteryLabel(value: string): string {
  return lotteryTypeDisplayLabel(value as LotteryType)
}

type Tab = 'overview' | 'optimal' | 'backfill'
type LoadState = 'idle' | 'loading' | 'ready' | 'empty' | 'error'
interface AppliedStrategyRunIdentity {
  lotteryType: ReplayBackfillLotteryType
  runId: string
  strategyId: string
  strategyVersion: string
}
const TICKET_COUNTS: readonly TicketCountFilter[] = [10, 15, 20]

const activeTab = ref<Tab>('backfill')

// --- Strategy-by-strategy historical replay (GET-only replay-backfill API) ---

const backfillInitialized = ref(false)
const initialReplayLink = readReplayHistoryLink(window.location.search)
const initialExactReplayLink = initialReplayLink.kind === 'exact' ? initialReplayLink : null
const initialLegacyReplayLink = initialReplayLink.kind === 'legacy' ? initialReplayLink : null
const exactReplayLinkRequested = ref<ExactReplayHistoryIdentity | null>(initialExactReplayLink)
const replayLinkMessage = ref(initialReplayLink.kind === 'invalid' ? initialReplayLink.message : '')
const replaySourceParityText = computed(() => {
  const parity = initialExactReplayLink?.sourceParity
  if (parity === undefined) return ''
  const periods = parity.comparedPeriods === null ? '' : `（比較 ${parity.comparedPeriods} 期）`
  const conclusion = parity.conclusion === 'DIFFERENT'
    ? `和原始程式不同票：${parity.differentPeriods ?? '未知'} 期${periods}`
    : parity.conclusion === 'SAME'
      ? `原始程式出票相同：0 期不同${periods}`
      : parity.conclusion === 'TIE_ONLY'
        ? `只有平手處理不同${periods}`
        : parity.conclusion === 'UNSEEDED'
          ? `原始程式未固定隨機種子${periods}`
          : parity.conclusion === 'UNRESOLVED'
            ? `原始程式對票尚未定論${periods}`
            : parity.conclusion === 'NO_ORIGINAL'
              ? '沒有原始程式（專案研究策略）'
              : parity.conclusion === 'UNAVAILABLE'
                ? '無法取得核對結果'
                : '尚未核對'
  const repaired = parity.repairedStrategyId === null
    ? ''
    : parity.repairedStrategyEnabled === true
      ? `；修正版已啟用：${parity.repairedStrategyId}`
      : parity.repairedStrategyEnabled === false
        ? `；修正版尚未啟用：${parity.repairedStrategyId}`
        : `；修正版啟用狀態無法取得：${parity.repairedStrategyId}`
  return `${conclusion}${repaired}`
})
const backfillLotteryType = ref<ReplayBackfillLotteryType>(initialExactReplayLink?.lotteryType ?? 'BIG_LOTTO')
const backfillRunId = ref(initialExactReplayLink?.runId ?? initialLegacyReplayLink?.runId ?? '')
const backfillStrategySearch = ref(initialExactReplayLink?.strategyId ?? initialLegacyReplayLink?.strategyId ?? '')
const backfillStrategyId = ref(initialExactReplayLink?.strategyId ?? initialLegacyReplayLink?.strategyId ?? '')
const backfillFromDate = ref('')
const backfillToDate = ref('')
const backfillPeriod = ref<ReplayBackfillPeriod>(backfillRunId.value ? 'ALL' : 50)
const backfillDateError = ref('')

const strategyCatalogState = ref<LoadState>('idle')
const strategyCatalogError = ref('')
const strategyCatalog = ref<ReplayBackfillStrategyItem[]>([])
const defaultHistoryCounts = ref<ReplayBackfillStrategyHistoryCounts | null>(null)
const defaultHistoryCountsState = ref<LoadState>('idle')
let defaultHistoryCountsController: AbortController | undefined
const strategyCatalogCursor = ref<string | null>(null)
const strategyCatalogVisibleCount = ref(100)
const strategyLookup = ref<ReplayBackfillStrategyItem[]>([])
const strategyLookupRun = ref<string | null>(null)
const strategyCatalogTotal = ref<number | null>(null)
const strategyCatalogScope = ref<{
  lotteryType: ReplayBackfillLotteryType
  requestedRunId: string
  runId: string | null
} | null>(null)

const queryScopeLottery = computed(() => lotteryLabel(backfillLotteryType.value))
const requestedRunId = computed(() => backfillRunId.value.trim())

// Blank Run field + a chosen strategy: use that strategy version's own default Run.
// Derived (never written into the Run field) so a new selection cannot keep a stale Run.
const autoRun = computed<AppliedStrategyRunIdentity & { rule: string } | null>(() => {
  const strategyId = backfillStrategyId.value.trim()
  if (backfillRunId.value.trim() || !strategyId) return null
  const candidates = [...strategyCatalog.value, ...strategyLookup.value].filter((item) =>
    item.lottery_type === backfillLotteryType.value && item.strategy_id === strategyId &&
    item.default_run_id,
  )
  candidates.sort((left, right) =>
    Number(right.default_run_rule === 'ACTIVE_EXECUTION_VERSION') -
      Number(left.default_run_rule === 'ACTIVE_EXECUTION_VERSION') ||
    (right.strategy_version ?? '').localeCompare(left.strategy_version ?? '', undefined, { numeric: true }))
  const selected = candidates[0]
  if (!selected?.default_run_id) return null
  return {
    lotteryType: selected.lottery_type,
    runId: selected.default_run_id,
    strategyId: selected.strategy_id,
    strategyVersion: selected.strategy_version ?? '',
    rule: selected.default_run_rule ?? '',
  }
})
const effectiveRunId = computed(() => backfillRunId.value.trim() || (autoRun.value?.runId ?? ''))
const autoRunKey = computed(() => {
  const run = autoRun.value
  return run ? JSON.stringify([run.lotteryType, run.runId, run.strategyId, run.strategyVersion]) : ''
})

const queryScopeRunLabel = computed(() =>
  effectiveRunId.value || '由API選取最新Run',
)
const confirmedStrategyCatalogRun = computed(() => {
  const scope = strategyCatalogScope.value
  return scope?.lotteryType === backfillLotteryType.value &&
    scope.requestedRunId === requestedRunId.value ? scope.runId : null
})

const confirmedPredictionRun = computed(() => {
  if (backfillPredictionsState.value === 'loading') return '載入中…'
  if (backfillPredictionsState.value === 'error') return '查詢失敗（未取得確認Run）'
  if (!backfillPredictionHasQueried.value || backfillPredictionsState.value === 'idle') {
    return '尚未查詢（未取得確認Run）'
  }
  return backfillPredictionRunId.value || 'API未回傳run_id'
})

const confirmedCoverageRun = computed(() => {
  if (coverageState.value === 'loading') return '載入中…'
  if (coverageState.value === 'error') return '載入失敗'
  if (!coverage.value) return '未載入'
  return coverage.value.run_id ?? '尚無回放或未提供'
})

const isRunMismatch = computed(() => {
  return Boolean(
    backfillPredictionRunId.value &&
    coverage.value?.run_id &&
    backfillPredictionRunId.value !== coverage.value.run_id,
  )
})

const catalogIsFullyLoaded = computed(() => {
  if (strategyCatalogTotal.value === null) return null
  return !strategyCatalogCursor.value && strategyCatalog.value.length >= strategyCatalogTotal.value
})

const strategyInventoryState = ref<LoadState>('idle')
const strategyInventoryError = ref('')
const strategyInventory = ref<ReplayStrategyInventoryItem[]>([])

const strategyRunDiscoveryStrategyId = ref('')
const strategyRunDiscoveryVersion = ref('')
const strategyRunDiscoveryState = ref<LoadState>('idle')
const strategyRunDiscoveryError = ref('')
const strategyRunDiscoveryItems = ref<ReplayBackfillStrategyRunItem[]>([])
const strategyRunDiscoveryTotal = ref(0)
const strategyRunDiscoveryOffset = ref(0)
const strategyRunDiscoveryHasMore = ref(false)
const selectedStrategyRunIdentity = ref<AppliedStrategyRunIdentity | null>(null)
const STRATEGY_RUN_DISCOVERY_LIMIT = 50

const coverageState = ref<LoadState>('idle')
const coverageError = ref('')
const coverage = ref<ReplayBackfillCoverage | null>(null)
const coverageSummaryState = ref<LoadState>('idle')
const coverageSummaryError = ref('')
const coverageSummary = ref<ReplayBackfillCoverageSummary | null>(null)
const coverageElapsedSeconds = ref(0)

const backfillPredictionsState = ref<LoadState>('idle')
const backfillPredictionsError = ref('')
const backfillPredictions = ref<ReplayBackfillPredictionItem[]>([])
const backfillPredictionRunId = ref('')
const backfillPredictionTotal = ref(0)
const replaySelectionEnd = ref<number | null>(null)
const replayHiddenAfterSelection = ref(0)
const backfillPredictionCursor = ref<string | null>(null)
const backfillPredictionHasQueried = ref(false)
const hedgeK3Version = computed(() => {
  if (backfillPredictionsState.value !== 'ready' || backfillLotteryType.value !== 'BIG_LOTTO' ||
      backfillStrategyId.value.trim() !== HEDGE_K3_STRATEGY_ID) return undefined
  const versions = new Set(backfillPredictions.value.map((item) => item.strategy_version))
  return backfillStrategyVersion.value ?? (versions.size === 1 ? backfillPredictions.value[0]?.strategy_version : undefined)
})
let applyingStrategyRun = false

const backfillStrategyVersion = computed(() => {
  const selected = selectedStrategyRunIdentity.value
  if (!selected) return autoRun.value?.strategyVersion || undefined
  if (
    selected.lotteryType !== backfillLotteryType.value ||
    selected.runId !== backfillRunId.value.trim() ||
    selected.strategyId !== backfillStrategyId.value.trim()
  ) {
    return undefined
  }
  return selected.strategyVersion
})

const backfillVersionSelectionLabel = computed(() => {
  const selected = selectedStrategyRunIdentity.value
  const requestedLink = exactReplayLinkRequested.value
  if (requestedLink && !selected) {
    return replayLinkMessage.value ||
      `正在確認 Run ${requestedLink.runId} / ${requestedLink.strategyId} / ${requestedLink.strategyVersion}。`
  }
  if (!selected && autoRun.value) {
    return `依預設 Run 選定版本 ${autoRun.value.strategyVersion || '版本未提供'}。查詢狀態：${backfillPredictionStateLabel()}。`
  }
  if (!selected) {
    return `未選定版本；指定 Strategy ID 時會查詢該策略的全部版本。查詢狀態：${backfillPredictionStateLabel()}。`
  }
  if (!backfillStrategyVersion.value) {
    return `已選版本 ${selected.strategyVersion}（Run ${selected.runId} / ${selected.strategyId}），但目前查詢條件不一致；版本未套用。`
  }
  const queryState = backfillPredictionStateLabel()
  return `已選定 Run×版本：${selected.runId} / ${selected.strategyId} / ${selected.strategyVersion}。查詢狀態：${queryState}。`
})

function backfillPredictionStateLabel(): string {
  if (!backfillPredictionHasQueried.value) return '尚未查詢'
  if (backfillPredictionsState.value === 'loading') return '查詢中'
  if (backfillPredictionsState.value === 'error') return '查詢失敗'
  if (backfillPredictionsState.value === 'ready' || backfillPredictionsState.value === 'empty') {
    return '查詢完成'
  }
  return '尚未查詢'
}

const uniformReferenceState = ref<LoadState>('idle')
const uniformReferenceError = ref('')
const uniformReference = ref<UniformEightSummary | null>(null)
const mainThreeState = ref<LoadState>('idle')
const mainThreeError = ref('')
const mainThreeSummary = ref<MainThreeSummary | null>(null)

const isPartialCoverage = computed(() => {
  if (!coverage.value) return false
  return (
    coverage.value.completed_cell_count < coverage.value.expected_cell_count ||
    coverage.value.failed_cell_count > 0 ||
    coverage.value.closed_cell_count > 0
  )
})

let backfillStrategyController: AbortController | undefined
let strategyLookupController: AbortController | undefined
let strategyLookupTimer: ReturnType<typeof setTimeout> | undefined
let strategyLookupGeneration = 0
let strategyInventoryController: AbortController | undefined
let backfillCoverageController: AbortController | undefined
let backfillCoverageSummaryController: AbortController | undefined
let backfillCoverageTimer: ReturnType<typeof setInterval> | undefined
let backfillPredictionsController: AbortController | undefined
let strategyRunDiscoveryController: AbortController | undefined
let uniformReferenceController: AbortController | undefined
let mainThreeController: AbortController | undefined
let backfillStrategyGeneration = 0
let strategyInventoryGeneration = 0
let backfillCoverageGeneration = 0
let backfillCoverageSummaryGeneration = 0
let backfillPredictionsGeneration = 0
let strategyRunDiscoveryGeneration = 0
let uniformReferenceGeneration = 0
let mainThreeGeneration = 0
let selectedRunHistoryGeneration = 0
let selectedRunHistoryController: AbortController | undefined

interface ExactRunHistoryIdentity {
  lotteryType: ReplayBackfillLotteryType
  runId: string
  strategyId: string
  strategyVersion: string
}

interface ExactRunHistoryOverlay {
  identity: ExactRunHistoryIdentity
  state: LoadState
  totalCount: number | null
  sourceHistoryProvenanceStatus: string | null
  error: string
}

const selectedRunHistoryOverlay = ref<ExactRunHistoryOverlay | null>(null)

interface ReplayStrategyCatalogRow {
  strategy_id: string
  strategy_version: string | null
  display_name: string
  lottery_type: ReplayBackfillLotteryType
  lifecycle_status: string
  data_status: string
  source_kind: string
  executable: boolean
  reconstructable: boolean | null
  wrapper_callable: boolean | null
  backfill_native_binding: boolean | null
  backfill_runnable: boolean | null
  execution_block_reason: string | null
  available_target_count: number | null
  training_status: string
  execution_capability: string
  historical_data_count: number | null
  historical_execution_count: number | null
  replay_history: { status: string; savedPredictionCount: number | null; counts: HistoryCounts } | null
  reconstruction_reason: string
  from_inventory: boolean
  default_run_id?: string | null
  default_run_rule?: string | null
}

const statusLabels: Record<ReplayBackfillDataStatus, string> = {
  HAS_HISTORY: '有歷史資料',
  REBUILDABLE: '可重建',
  NO_HISTORY: '無歷史資料',
  ARTIFACT_ONLY: '僅有研究產物',
  CODE_ONLY: '僅有程式',
  REJECTED: '已拒絕',
}

function dataStatusLabel(value: string): string {
  if (value === 'HISTORY_UNCONFIRMED') return '歷史狀態待確認'
  if (value === 'REPLAY_PERIODS_AVAILABLE') return '已提供可用回放期數'
  return Object.prototype.hasOwnProperty.call(statusLabels, value)
    ? statusLabels[value as ReplayBackfillDataStatus]
    : `未註冊或未辨識（${value}）`
}

function dataStatusReason(value: string): string {
  switch (value) {
    case 'REPLAY_PERIODS_AVAILABLE':
      return 'API 回報可用回放期數；逐期紀錄請以查詢結果為準。'
    case 'HISTORY_UNCONFIRMED':
      return '策略清冊未確認回測資料；請查詢或選取策略以取得回放狀態。'
    case 'HAS_HISTORY':
      return 'API 回報此策略有歷史資料。'
    case 'REBUILDABLE':
      return 'API 回報此策略可重建；可用回放期數另列，未提供數值不代表 0。'
    case 'NO_HISTORY':
      return 'API 回報此批次沒有歷史資料；其他批次的狀態未確認。'
    case 'ARTIFACT_ONLY':
      return '目前僅回報研究產物，未表示已部署或可即時預測。'
    case 'CODE_ONLY':
      return 'API 回報僅有程式資料；其他回測批次的狀態未確認。'
    case 'REJECTED':
      return 'API 回報此策略資料狀態為已拒絕。'
    default:
      return 'API 回報了未註冊或未辨識的資料狀態；保留原始代碼供辨識。'
  }
}

const replayHistoryLabels: Record<string, string> = {
  HAS_HISTORY: '有歷史資料',
  NOT_CALCULATED: '尚未計算',
  NO_HISTORY: '本 Run 無歷史資料',
  NOT_SELECTED_IN_RUN: '本 Run 未納入此版本',
  SOURCE_IDENTITY_UNKNOWN: '來源身份待確認',
  FAILED: '執行失敗',
  INSUFFICIENT_HISTORY: '歷史資料不足',
  PENDING: '待補資料',
  MISSING: '缺少紀錄',
  PARTIAL: '部分紀錄',
  TYPED_CLOSURE: '已關閉',
  ARTIFACT_ONLY: '僅有研究產物',
}

function replayHistoryLabel(status: string): string {
  return Object.hasOwn(replayHistoryLabels, status) ? (replayHistoryLabels[status] ?? status) : status
}

const defaultRunRuleLabels: Record<string, string> = {
  ACTIVE_EXECUTION_VERSION: '生效執行版本',
  NEWEST_RUN_WITHOUT_DECISION: '沒有生效決定，用最新 Run',
  UNRESOLVED_EXECUTION_LINEAGE: '無法確定生效版本：有執行版本不在決定鏈內',
}

function defaultRunRuleLabel(rule: string): string {
  return defaultRunRuleLabels[rule] ?? rule
}

function needsRunHistory(strategy: ReplayStrategyCatalogRow): boolean {
  return Boolean(requestedRunId.value) || strategy.strategy_id === HEDGE_K3_STRATEGY_ID
}

function lifecycleLabel(value: string): string {
  return `生命週期：${value}`
}

function trainingStatusLabel(value: string): string {
  switch (value) {
    case 'NOT_TRAINABLE':
      return '此策略不需要模型訓練。'
    case 'NOT_RUN':
      return '尚未執行重新訓練。'
    case 'HISTORICAL_ARTIFACT':
      return '僅有封存研究結果。'
    case 'API_NOT_PROVIDED':
      return '策略清冊未提供訓練狀態。'
    default:
      return `訓練狀態：${value}`
  }
}

function strategyIdentityKey(
  strategy: Pick<ReplayBackfillStrategyItem, 'lottery_type' | 'strategy_id' | 'strategy_version'>,
): string {
  const encodeString = (value: string) => `${value.length}:${value}`
  const versionKey = strategy.strategy_version === null
    ? 'N'
    : `S${encodeString(strategy.strategy_version)}`
  return `${encodeString(strategy.lottery_type)}${encodeString(strategy.strategy_id)}${versionKey}`
}

function predictionIdentityKey(item: ReplayBackfillPredictionItem): string | null {
  const executionVersion = item.execution_version?.trim()
  const datasetIdentity = item.dataset_identity?.trim()
  if (!executionVersion || !datasetIdentity) return null
  return JSON.stringify([
    item.lottery_type,
    item.strategy_id,
    item.strategy_version,
    executionVersion,
    datasetIdentity,
    item.target_draw_number,
    item.target_draw_date,
  ])
}

function predictionRowTestId(item: ReplayBackfillPredictionItem, itemIndex: number): string {
  const base = `backfill-row-${item.target_draw_number}-${item.strategy_id}`
  const hasSibling = backfillPredictions.value.some((other, otherIndex) =>
    otherIndex !== itemIndex &&
    other.target_draw_number === item.target_draw_number &&
    other.target_draw_date === item.target_draw_date &&
    other.strategy_id === item.strategy_id,
  )
  if (!hasSibling) return base
  const execution = item.execution_version?.trim() || `unidentified-execution-${itemIndex}`
  const dataset = item.dataset_identity?.trim() || `unidentified-dataset-${itemIndex}`
  return `${base}-${item.strategy_version}-${execution}-${dataset}`
}

function inventoryStrategyRow(strategy: ReplayStrategyInventoryItem): ReplayStrategyCatalogRow {
  return {
    strategy_id: strategy.strategy_id,
    strategy_version: strategy.strategy_version,
    display_name: strategy.display_name,
    lottery_type: strategy.lottery_type,
    lifecycle_status: strategy.lifecycle_status,
    data_status: strategy.strategy_version?.trim() && ['CODE_ONLY', 'NO_HISTORY'].includes(strategy.replay_data_status)
      ? 'HISTORY_UNCONFIRMED' : strategy.replay_data_status,
    source_kind: strategy.source_kind,
    executable: strategy.execution_capability === 'EXECUTABLE',
    reconstructable: strategy.reconstructable,
    wrapper_callable: strategy.wrapper_callable,
    backfill_native_binding: strategy.backfill_native_binding,
    backfill_runnable: strategy.backfill_runnable,
    execution_block_reason: strategy.execution_block_reason,
    available_target_count: null,
    training_status: 'API_NOT_PROVIDED',
    execution_capability: strategy.execution_capability,
    historical_data_count: strategy.historical_data_count,
    historical_execution_count: strategy.historical_execution_count,
    replay_history: null,
    reconstruction_reason: strategy.reconstruction_reason,
    from_inventory: true,
  }
}

function backfillStrategyRow(strategy: ReplayBackfillStrategyItem, runId: string | null): ReplayStrategyCatalogRow {
  const status = strategy.history_status
  const count = strategy.history_counts?.saved_prediction_cell_count
  const scopedHistory = runId !== null &&
    strategy.history_run_id === runId &&
    strategy.lottery_type === backfillLotteryType.value &&
    typeof strategy.strategy_version === 'string' && Boolean(strategy.strategy_version.trim()) &&
    typeof status === 'string' && Boolean(status.trim())
  return {
    ...strategy,
    available_target_count: strategy.available_target_count ?? null,
    execution_capability: strategy.executable ? 'EXECUTABLE' : 'UNAVAILABLE',
    reconstructable: null,
    wrapper_callable: null,
    backfill_native_binding: null,
    backfill_runnable: null,
    execution_block_reason: null,
    historical_data_count: null,
    historical_execution_count: null,
    replay_history: scopedHistory ? {
      status,
      savedPredictionCount: typeof count === 'number' && Number.isSafeInteger(count) && count >= 0
        ? count : null,
      counts: {
        persistedCellCount: typeof strategy.history_counts?.persisted_cell_count === 'number' && Number.isSafeInteger(strategy.history_counts.persisted_cell_count)
          ? strategy.history_counts.persisted_cell_count : null,
        savedPredictionCellCount: typeof count === 'number' && Number.isSafeInteger(count) && count >= 0 ? count : null,
        executionStatusCounts: strategy.history_counts?.execution_status_counts ?? null,
      },
    } : null,
    reconstruction_reason: '',
    from_inventory: false,
  }
}

const strategyRows = computed<ReplayStrategyCatalogRow[]>(() => {
  const rows = new Map<string, ReplayStrategyCatalogRow>()
  for (const strategy of strategyInventory.value) {
    const row = inventoryStrategyRow(strategy)
    rows.set(strategyIdentityKey(row), row)
  }
  const replayRows = [
    ...strategyCatalog.value.map((item) => ({ item, runId: confirmedStrategyCatalogRun.value })),
    ...(confirmedStrategyCatalogRun.value && strategyLookupRun.value &&
      confirmedStrategyCatalogRun.value !== strategyLookupRun.value ? [] : strategyLookup.value)
      .map((item) => ({ item, runId: strategyLookupRun.value })),
  ]
  for (const { item: strategy, runId } of replayRows) {
    const row = backfillStrategyRow(strategy, runId)
    const key = strategyIdentityKey(row)
    const inventoryRow = rows.get(key)
    if (!inventoryRow) {
      rows.set(key, row)
      continue
    }
    rows.set(key, {
      ...row,
      ...inventoryRow,
      data_status: inventoryRow.data_status === 'HISTORY_UNCONFIRMED' && strategy.strategy_version?.trim()
        ? (!row.replay_history && (strategy.available_target_count ?? 0) > 0 &&
          ['CODE_ONLY', 'NO_HISTORY'].includes(strategy.data_status)
            ? 'REPLAY_PERIODS_AVAILABLE' : strategy.data_status)
        : inventoryRow.data_status,
      available_target_count: strategy.available_target_count ?? null,
      training_status: strategy.training_status,
      replay_history: row.replay_history,
    })
  }
  return [...rows.values()]
})

const filteredStrategyRows = computed(() => {
  const query = backfillStrategySearch.value.trim().toLocaleLowerCase()
  return strategyRows.value.filter((strategy) => {
    if (strategy.lottery_type !== backfillLotteryType.value) return false
    if (!query) return true
    return `${strategy.strategy_id} ${strategy.strategy_version ?? ''} ${strategy.display_name}`
      .toLocaleLowerCase()
      .includes(query)
  })
})

const backfillStrategyQueryOptions = computed(() => {
  const byStrategyId = new Map<string, { displayNames: Set<string>; versions: Set<string> }>()
  for (const strategy of filteredStrategyRows.value) {
    const option = byStrategyId.get(strategy.strategy_id) ?? {
      displayNames: new Set<string>(),
      versions: new Set<string>(),
    }
    option.displayNames.add(strategy.display_name)
    option.versions.add(strategy.strategy_version ?? '版本未提供')
    byStrategyId.set(strategy.strategy_id, option)
  }
  return [...byStrategyId].map(([strategy_id, option]) => ({
    strategy_id,
    label: `${[...option.displayNames].join(' / ')} · ${strategy_id} · versions: ${[...option.versions].join(', ')}`,
  }))
})

const backfillStrategyOptionMissing = computed(() =>
  Boolean(
    backfillStrategyId.value &&
    !backfillStrategyQueryOptions.value.some((option) => option.strategy_id === backfillStrategyId.value),
  ),
)

const visibleStrategyRows = computed(() =>
  filteredStrategyRows.value.slice(0, strategyCatalogVisibleCount.value),
)

const hasMoreStrategyRows = computed(() =>
  filteredStrategyRows.value.length > strategyCatalogVisibleCount.value || Boolean(strategyCatalogCursor.value),
)

const strategyIdentityState = computed<LoadState>(() => {
  if (strategyRows.value.length) return 'ready'
  if (strategyInventoryState.value === 'loading' || strategyCatalogState.value === 'loading') return 'loading'
  if (strategyInventoryState.value === 'idle' && strategyCatalogState.value === 'idle') return 'idle'
  if (strategyInventoryState.value === 'empty' && strategyCatalogState.value === 'empty') return 'empty'
  return 'error'
})

const strategyIdentityError = computed(() => {
  const reasons = [
    strategyInventoryState.value === 'error' ? strategyInventoryError.value : '',
    strategyCatalogState.value === 'error' ? strategyCatalogError.value : '',
  ].filter(Boolean)
  return `資料取得失敗，無法確認策略清冊。${reasons.join('；')}`
})

function strategyDisplayName(item: ReplayBackfillPredictionItem): string {
  return strategyRows.value.find((strategy) =>
    strategy.lottery_type === item.lottery_type &&
    strategy.strategy_id === item.strategy_id &&
    strategy.strategy_version === item.strategy_version,
  )?.display_name ?? item.strategy_id
}

function executionCapabilityLabel(value: string): string {
  switch (value) {
    case 'EXECUTABLE':
      return '具有 Replay 執行能力'
    case 'UNAVAILABLE':
      return '目前沒有可用 Replay 執行器'
    case 'ARTIFACT_ONLY':
      return '僅有研究產物，沒有可用 Replay 執行器'
    default:
      return `執行能力：${value}`
  }
}

function wrapperCallableLabel(value: boolean | null): string {
  if (value === true) return 'Wrapper 可呼叫'
  if (value === false) return 'Wrapper 不可呼叫'
  return 'Wrapper 狀態未提供'
}

function nativeBackfillLabel(binding: boolean | null, runnable: boolean | null): string {
  const bindingValue = binding === null ? 'null' : String(binding)
  const runnableValue = runnable === null ? '未提供' : String(runnable)
  const rawState = `(binding=${bindingValue}, runnable=${runnableValue})`
  if (binding === false) return `未證明可正式回填：沒有 Native binding ${rawState}`
  if (binding === null) return `未證明可正式回填：Native binding 未知 ${rawState}`
  if (runnable === true) return `Native Backfill 可執行 ${rawState}`
  if (runnable === false) return `已有 Native binding，但目前不可執行 ${rawState}`
  return `Native runnable 狀態未提供 ${rawState}`
}

function predictionCutoffLabel(item: ReplayBackfillPredictionItem): string {
  const cutoff = item.prediction_cutoff
  if (!cutoff) return 'API未提供'
  return cutoff.reason_code ? `${cutoff.status} · ${cutoff.reason_code}` : cutoff.status
}

function clearPredictionResults(): void {
  mainThreeController?.abort()
  mainThreeGeneration += 1
  mainThreeState.value = 'idle'
  mainThreeError.value = ''
  mainThreeSummary.value = null
  uniformReferenceController?.abort()
  uniformReferenceGeneration += 1
  uniformReferenceState.value = 'idle'
  uniformReferenceError.value = ''
  uniformReference.value = null
  backfillPredictionsController?.abort()
  backfillPredictionsGeneration += 1
  backfillPredictionsState.value = 'idle'
  backfillPredictionsError.value = ''
  backfillPredictions.value = []
  backfillPredictionRunId.value = ''
  backfillPredictionTotal.value = 0
  replaySelectionEnd.value = null
  replayHiddenAfterSelection.value = 0
  backfillPredictionCursor.value = null
  backfillPredictionHasQueried.value = false
}

function clearStrategyRunDiscovery(): void {
  strategyRunDiscoveryController?.abort()
  strategyRunDiscoveryGeneration += 1
  strategyRunDiscoveryState.value = 'idle'
  strategyRunDiscoveryError.value = ''
  strategyRunDiscoveryItems.value = []
  strategyRunDiscoveryTotal.value = 0
  strategyRunDiscoveryOffset.value = 0
  strategyRunDiscoveryHasMore.value = false
}

watch(
  [
    backfillLotteryType,
    backfillRunId,
    backfillStrategyId,
    backfillFromDate,
    backfillToDate,
    backfillPeriod,
    backfillStrategyVersion,
    autoRunKey,
  ],
  clearPredictionResults,
  { flush: 'sync' },
)

watch(
  [backfillLotteryType, backfillRunId, backfillStrategyId, autoRunKey],
  () => {
    if (!applyingStrategyRun) selectedStrategyRunIdentity.value = null
  },
  { flush: 'sync' },
)

const selectedExactRunIdentity = computed<ExactRunHistoryIdentity | null>(() => {
  const selected = selectedStrategyRunIdentity.value
  const version = backfillStrategyVersion.value
  if (!selected || !version) return null
  return {
    lotteryType: selected.lotteryType,
    runId: selected.runId,
    strategyId: selected.strategyId,
    strategyVersion: version,
  }
})

function isSelectedExactRunRow(strategy: ReplayStrategyCatalogRow): boolean {
  const selected = selectedExactRunIdentity.value
  if (!selected) return false
  return (
    strategy.lottery_type === selected.lotteryType &&
    strategy.strategy_id === selected.strategyId &&
    strategy.strategy_version === selected.strategyVersion
  )
}

function exactRunHistoryFor(strategy: ReplayStrategyCatalogRow): ExactRunHistoryOverlay | null {
  if (!isSelectedExactRunRow(strategy)) return null
  const selected = selectedExactRunIdentity.value
  const overlay = selectedRunHistoryOverlay.value
  if (!selected || !overlay) return null
  const id = overlay.identity
  return (
    id.lotteryType === selected.lotteryType &&
    id.runId === selected.runId &&
    id.strategyId === selected.strategyId &&
    id.strategyVersion === selected.strategyVersion
  )
    ? overlay
    : null
}

function exactRunHistoryItemsFor(strategy: ReplayStrategyCatalogRow): ExactRunHistoryOverlay[] {
  const overlay = exactRunHistoryFor(strategy)
  return overlay ? [overlay] : []
}

function selectedExactRunPrimaryCountLabel(strategy: ReplayStrategyCatalogRow): string {
  const overlay = exactRunHistoryFor(strategy)
  if (!overlay) return '尚未查詢（筆數未知）'
  if (overlay.state === 'loading') return '載入中（筆數未知）'
  if (overlay.state === 'error') return '未知（查詢失敗）'
  if (overlay.totalCount === null) return 'API未提供（筆數未知）'
  return overlay.totalCount.toLocaleString('zh-TW')
}

function selectedExactRunPrimaryProvenanceLabel(strategy: ReplayStrategyCatalogRow): string {
  const overlay = exactRunHistoryFor(strategy)
  if (!overlay || overlay.state === 'idle') return '尚未查詢'
  if (overlay.state === 'loading') return '尚未取得（載入中）'
  if (overlay.state === 'error') return '未知（查詢失敗）'
  return overlay.sourceHistoryProvenanceStatus ??
    (overlay.state === 'empty' ? 'API未提供（空結果）' : 'API未提供')
}

const hasVisibleSelectedExactRunRow = computed(() =>
  Boolean(selectedExactRunIdentity.value && visibleStrategyRows.value.some((row) => isSelectedExactRunRow(row))),
)

const selectedExactRunOverlay = computed<ExactRunHistoryOverlay | null>(() => {
  const selected = selectedExactRunIdentity.value
  const overlay = selectedRunHistoryOverlay.value
  if (!selected || !overlay) return null
  const id = overlay.identity
  return (
    id.lotteryType === selected.lotteryType &&
    id.runId === selected.runId &&
    id.strategyId === selected.strategyId &&
    id.strategyVersion === selected.strategyVersion
  )
    ? overlay
    : null
})

const selectedExactRunCatalogRow = computed<ReplayStrategyCatalogRow | null>(() =>
  strategyRows.value.find((row) => isSelectedExactRunRow(row)) ?? null,
)

function clearSelectedRunHistoryOverlay(): void {
  selectedRunHistoryController?.abort()
  selectedRunHistoryGeneration += 1
  selectedRunHistoryOverlay.value = null
}

function exactRunHistoryErrorMessage(error: unknown): string {
  if (error instanceof ReplayBackfillRequestError) {
    return error.errorCode
      ? `HTTP ${error.status} · ${error.errorCode}`
      : `HTTP ${error.status} · ${error.message}`
  }
  return error instanceof Error ? error.message : '查詢錯誤未提供訊息'
}

function exactRunHistoryStatusLabel(state: LoadState): string {
  switch (state) {
    case 'loading': return '查詢中…'
    case 'ready': return '已取得這個 Run×版本的歷史'
    case 'empty': return '查詢成功，這個 Run×版本沒有歷史列'
    case 'error': return '查詢失敗；歷史狀態未知'
    default: return '尚未查詢'
  }
}

function exactRunHistoryContradiction(
  strategy: ReplayStrategyCatalogRow,
  overlay: ExactRunHistoryOverlay,
): string | null {
  if ((overlay.state !== 'ready' && overlay.state !== 'empty') || overlay.totalCount === null) {
    return null
  }
  const exactTotal = overlay.totalCount
  const scoped = strategy.replay_history
  const conflict = historyCountsContradiction(scoped?.counts ?? null, exactTotal, scoped?.status ?? null)
  return conflict && `${conflict}（exact Run×版本 predictions API：${exactTotal.toLocaleString('zh-TW')} 期）。`
}

function exactRunUnlistedNote(
  strategy: ReplayStrategyCatalogRow,
  overlay: ExactRunHistoryOverlay,
): string | null {
  if (overlay.totalCount === null || exactRunHistoryContradiction(strategy, overlay)) return null
  const unlisted = unlistedHistoryCount(strategy.replay_history?.counts ?? null, overlay.totalCount)
  return unlisted > 0 ? `另有 ${unlisted.toLocaleString('zh-TW')} 期不在清單統計範圍。` : null
}

async function loadSelectedRunHistory(identity: ExactRunHistoryIdentity): Promise<void> {
  selectedRunHistoryController?.abort()
  const controller = new AbortController()
  selectedRunHistoryController = controller
  const generation = ++selectedRunHistoryGeneration
  selectedRunHistoryOverlay.value = {
    identity,
    state: 'loading',
    totalCount: null,
    sourceHistoryProvenanceStatus: null,
    error: '',
  }

  try {
    const page = await listReplayBackfillPredictions({
      lotteryType: identity.lotteryType,
      runId: identity.runId,
      strategyId: identity.strategyId,
      strategyVersion: identity.strategyVersion,
      period: 'ALL',
      limit: 1,
    }, controller.signal)
    if (controller.signal.aborted || generation !== selectedRunHistoryGeneration) return
    if (!Number.isSafeInteger(page.total_count) || page.total_count < 0) {
      throw new Error('Predictions API did not return a valid exact total_count.')
    }
    if (page.run_id !== identity.runId) {
      throw new Error('Predictions API did not confirm the selected Run.')
    }
    if (page.items.length > 1 || (page.total_count > 0 && page.items.length === 0) ||
        (page.total_count === 0 && page.items.length > 0)) {
      throw new Error('Predictions API returned an inconsistent exact Run×version summary.')
    }
    if (page.items.some((item) =>
      item.lottery_type !== identity.lotteryType ||
      item.strategy_id !== identity.strategyId ||
      item.strategy_version !== identity.strategyVersion ||
      (item.run_id != null && item.run_id !== identity.runId))) {
      throw new Error('Predictions API rows do not match the selected exact Run×version identity.')
    }
    selectedRunHistoryOverlay.value = {
      identity,
      state: page.total_count > 0 ? 'ready' : 'empty',
      totalCount: page.total_count,
      sourceHistoryProvenanceStatus: page.items[0]?.source_history_provenance_status ?? null,
      error: '',
    }
  } catch (error) {
    if (controller.signal.aborted || generation !== selectedRunHistoryGeneration) return
    selectedRunHistoryOverlay.value = {
      identity,
      state: 'error',
      totalCount: null,
      sourceHistoryProvenanceStatus: null,
      error: exactRunHistoryErrorMessage(error),
    }
  }
}

function querySelectedRunHistory(): void {
  const identity = selectedExactRunIdentity.value
  if (!identity) return
  void loadSelectedRunHistory(identity)
}

watch(
  [backfillLotteryType, backfillRunId, backfillStrategyId, backfillStrategyVersion],
  () => {
    clearSelectedRunHistoryOverlay()
  },
  { flush: 'sync' },
)

watch(autoRunKey, async () => {
  defaultHistoryCountsController?.abort()
  defaultHistoryCounts.value = null
  const run = autoRun.value
  if (!run) {
    defaultHistoryCountsState.value = 'idle'
    return
  }
  const controller = new AbortController()
  defaultHistoryCountsController = controller
  defaultHistoryCountsState.value = 'loading'
  try {
    const counts = await getReplayBackfillStrategyHistoryCounts({
      lotteryType: run.lotteryType,
      runId: run.runId,
      strategyId: run.strategyId,
      strategyVersion: run.strategyVersion,
    }, controller.signal)
    if (controller.signal.aborted) return
    defaultHistoryCounts.value = counts
    defaultHistoryCountsState.value = 'ready'
  } catch {
    if (controller.signal.aborted) return
    defaultHistoryCountsState.value = 'error'
  }
})

// Inventory is complete but the replay catalog is paginated. Resolve a search or
// selection separately, retaining the response's run scope for every history row.
watch([backfillInitialized, backfillLotteryType, backfillRunId, backfillStrategySearch, backfillStrategyId], () => {
  strategyLookupController?.abort()
  if (strategyLookupTimer !== undefined) clearTimeout(strategyLookupTimer)
  const generation = ++strategyLookupGeneration
  strategyLookup.value = []
  strategyLookupRun.value = null
  const lotteryType = backfillLotteryType.value
  const requestedRun = backfillRunId.value.trim()
  const selectedId = backfillStrategyId.value.trim()
  const query = selectedId || backfillStrategySearch.value.trim()
  if (!backfillInitialized.value || !query) return
  strategyLookupTimer = setTimeout(() => {
    void (async () => {
      const controller = new AbortController()
      strategyLookupController = controller
      const items: ReplayBackfillStrategyItem[] = []
      const seenCursors = new Set<string>()
      let cursor: string | null = null
      let confirmedRun: string | null | undefined
      try {
        do {
          const page = await listReplayBackfillStrategies(
            { lotteryType, runId: requestedRun, q: query, limit: 100, cursor }, controller.signal,
          )
          if (controller.signal.aborted || generation !== strategyLookupGeneration) return
          const run = page.history_scope?.runs?.[lotteryType]?.run_id
          const pageRun = typeof run === 'string' && run.trim() && (!requestedRun || run === requestedRun)
            ? run : null
          if (requestedRun && pageRun !== requestedRun) throw new Error('策略查詢的 Run 未確認')
          if (confirmedRun !== undefined && pageRun !== confirmedRun) throw new Error('策略查詢的 Run 已變更')
          confirmedRun = pageRun
          items.push(...page.items.filter((item) => !selectedId || item.strategy_id === selectedId))
          cursor = selectedId ? page.next_cursor : null
          if (cursor && seenCursors.has(cursor)) throw new Error('策略查詢游標沒有前進')
          if (cursor) seenCursors.add(cursor)
        } while (cursor)
        strategyLookupRun.value = confirmedRun ?? null
        strategyLookup.value = items
      } catch {
        // Inventory-only identities remain explicitly unconfirmed on lookup failure.
      }
    })()
  }, selectedId ? 0 : 250)
}, { immediate: true })

watch(backfillRunId, () => {
  if (!backfillInitialized.value) return
  void loadStrategyCatalog(true)
})

watch(
  [
    backfillInitialized,
    backfillLotteryType,
    backfillRunId,
    backfillStrategyId,
    backfillFromDate,
    backfillToDate,
    backfillPeriod,
    effectiveRunId,
  ],
  () => {
    if (!backfillInitialized.value) return
    resetCoverageRequests()
    void refreshCoverageScope()
  },
)

watch(
  [backfillLotteryType, strategyRunDiscoveryStrategyId, strategyRunDiscoveryVersion],
  clearStrategyRunDiscovery,
  { flush: 'sync' },
)

watch(backfillLotteryType, () => {
  backfillStrategyId.value = ''
  backfillStrategySearch.value = ''
  strategyCatalogVisibleCount.value = 100
  backfillInitialized.value = true
  void loadStrategyInventory()
  void loadStrategyCatalog(true)
})

function requestErrorMessage(error: unknown, fallback: string): string {
  if (
    error instanceof ReplayBackfillRequestError && error.status === 504 &&
    error.errorCode === 'REPLAY_BACKFILL_COVERAGE_TIMEOUT'
  ) {
    return '覆蓋統計超過 30 秒，查詢已停止。'
  }
  if (error instanceof ReplayBackfillRequestError && error.status === 503) {
    const status = error.message.includes('HTTP 503') ? '' : 'HTTP 503，'
    return `${error.message}（${status}服務暫不可用）`
  }
  return error instanceof Error ? error.message : fallback
}

async function loadStrategyRunDiscovery(reset: boolean): Promise<void> {
  const strategyId = strategyRunDiscoveryStrategyId.value.trim()
  if (!strategyId) {
    clearStrategyRunDiscovery()
    return
  }

  const strategyVersion = strategyRunDiscoveryVersion.value.trim() || undefined
  if (reset) {
    strategyRunDiscoveryItems.value = []
    strategyRunDiscoveryTotal.value = 0
    strategyRunDiscoveryOffset.value = 0
    strategyRunDiscoveryHasMore.value = false
  } else if (!strategyRunDiscoveryHasMore.value || strategyRunDiscoveryState.value === 'loading') {
    return
  }

  const requestedOffset = reset ? 0 : strategyRunDiscoveryOffset.value
  strategyRunDiscoveryController?.abort()
  const controller = new AbortController()
  strategyRunDiscoveryController = controller
  const generation = ++strategyRunDiscoveryGeneration
  strategyRunDiscoveryState.value = 'loading'
  strategyRunDiscoveryError.value = ''
  try {
    const page = await listReplayStrategyRuns(
      {
        lotteryType: backfillLotteryType.value,
        strategyId,
        ...(strategyVersion ? { strategyVersion } : {}),
        limit: STRATEGY_RUN_DISCOVERY_LIMIT,
        offset: requestedOffset,
      },
      controller.signal,
    )
    if (controller.signal.aborted || generation !== strategyRunDiscoveryGeneration) return
    const current = reset ? [] : strategyRunDiscoveryItems.value
    const known = new Set(current.map((item) => `${item.run_id}\u0000${item.strategy_version}`))
    if (page.items.some((item) => known.has(`${item.run_id}\u0000${item.strategy_version}`))) {
      throw new Error('Run×版本分頁回傳重複身份，已停止合併頁面。')
    }
    strategyRunDiscoveryItems.value = [...current, ...page.items]
    strategyRunDiscoveryTotal.value = page.total_run_version_matches
    strategyRunDiscoveryOffset.value = page.offset + page.items.length
    strategyRunDiscoveryHasMore.value = page.has_more
    strategyRunDiscoveryState.value = strategyRunDiscoveryItems.value.length ? 'ready' : 'empty'
  } catch (error) {
    if (controller.signal.aborted || generation !== strategyRunDiscoveryGeneration) return
    strategyRunDiscoveryError.value = requestErrorMessage(error, '無法查詢策略 Run 紀錄')
    strategyRunDiscoveryState.value = 'error'
  }
}

function findStrategyRuns(): void {
  void loadStrategyRunDiscovery(true)
}

function loadMoreStrategyRuns(): void {
  void loadStrategyRunDiscovery(false)
}

function applyStrategyRun(item: Pick<ReplayBackfillStrategyRunItem, 'lottery_type' | 'run_id' | 'strategy_id' | 'strategy_version'>): void {
  const runIsUnchanged =
    backfillLotteryType.value === item.lottery_type && backfillRunId.value.trim() === item.run_id
  clearPredictionResults()
  coverage.value = null
  coverageState.value = 'idle'
  coverageError.value = ''
  applyingStrategyRun = true
  try {
    selectedStrategyRunIdentity.value = {
      lotteryType: item.lottery_type,
      runId: item.run_id,
      strategyId: item.strategy_id,
      strategyVersion: item.strategy_version,
    }
    backfillLotteryType.value = item.lottery_type
    backfillRunId.value = item.run_id
    backfillStrategyId.value = item.strategy_id
  } finally {
    applyingStrategyRun = false
  }
  if (runIsUnchanged && backfillInitialized.value) void refreshCoverageScope()
}

function resetBackfillToDefault(): void {
  applyingStrategyRun = true
  try {
    selectedStrategyRunIdentity.value = null
    backfillLotteryType.value = 'BIG_LOTTO'
    backfillRunId.value = ''
    backfillStrategySearch.value = ''
    backfillStrategyId.value = ''
    backfillFromDate.value = ''
    backfillToDate.value = ''
    backfillPeriod.value = 50
  } finally {
    applyingStrategyRun = false
  }
}

function resolveExactReplayHistoryLink(link: ExactReplayHistoryIdentity): void {
  try {
    exactReplayLinkRequested.value = link
    applyStrategyRun({
      lottery_type: link.lotteryType,
      run_id: link.runId,
      strategy_id: link.strategyId,
      strategy_version: link.strategyVersion,
    })
    replayLinkMessage.value = `正在以 Run ${link.runId} / ${link.strategyId} / ${link.strategyVersion} 查詢 predictions。`
    queryBackfillPredictions()
  } catch (error) {
    resetBackfillToDefault()
    activeTab.value = 'backfill'
    replayLinkMessage.value =
      `找不到這個版本：無法確認 Run ${link.runId}、策略 ${link.strategyId}、版本 ${link.strategyVersion}（${requestErrorMessage(error, '查詢失敗')}）。`
  }
}

function discoveryDateLabel(value: string | null): string {
  return value ?? '未提供'
}

async function loadStrategyCatalog(reset: boolean): Promise<void> {
  if (reset) {
    backfillStrategyController?.abort()
    strategyCatalog.value = []
    strategyCatalogCursor.value = null
    strategyCatalogVisibleCount.value = 100
    strategyCatalogTotal.value = null
    strategyCatalogScope.value = null
  }
  const requestedCursor = reset ? null : strategyCatalogCursor.value
  if (!reset && !requestedCursor) return
  backfillStrategyController?.abort()
  const controller = new AbortController()
  backfillStrategyController = controller
  const generation = ++backfillStrategyGeneration
  strategyCatalogState.value = 'loading'
  strategyCatalogError.value = ''
  const lotteryType = backfillLotteryType.value
  const requestedRun = requestedRunId.value
  try {
    const page = await listReplayBackfillStrategies(
      {
        lotteryType,
        runId: requestedRun,
        q: backfillStrategySearch.value,
        limit: 100,
        cursor: requestedCursor,
      },
      controller.signal,
    )
    if (controller.signal.aborted || generation !== backfillStrategyGeneration) return
    const run = page.history_scope?.runs?.[lotteryType]?.run_id
    const confirmedRun = typeof run === 'string' && run.trim() && (!requestedRun || run === requestedRun)
      ? run : null
    if (!reset && confirmedRun !== confirmedStrategyCatalogRun.value) {
      throw new Error('策略清單的 Run 已變更，請重新查詢。')
    }
    if (!page.items.length && page.total_count > 0) {
      throw new Error('策略清單回傳空頁，但 API 仍回報有資料；清單狀態無法確認。')
    }
    const current = reset ? [] : strategyCatalog.value
    const known = new Set(current.map(strategyIdentityKey))
    const newItems = page.items.filter((item) => {
      const key = strategyIdentityKey(item)
      if (known.has(key)) return false
      known.add(key)
      return true
    })
    strategyCatalog.value = [...current, ...newItems]
    strategyCatalogScope.value = { lotteryType, requestedRunId: requestedRun, runId: confirmedRun }
    strategyCatalogTotal.value = page.total_count
    if (requestedCursor && page.next_cursor === requestedCursor) {
      throw new Error('策略清單分頁游標沒有前進，已停止載入以避免重複資料。')
    }
    strategyCatalogCursor.value = page.next_cursor
    strategyCatalogState.value = strategyCatalog.value.length ? 'ready' : 'empty'
  } catch (error) {
    if (controller.signal.aborted || generation !== backfillStrategyGeneration) return
    strategyCatalogError.value = requestErrorMessage(error, '無法載入策略清單')
    strategyCatalogState.value = 'error'
  }
}

async function loadStrategyInventory(): Promise<void> {
  strategyInventoryController?.abort()
  const controller = new AbortController()
  strategyInventoryController = controller
  const generation = ++strategyInventoryGeneration
  strategyInventoryState.value = 'loading'
  strategyInventoryError.value = ''
  strategyInventory.value = []
  try {
    const result = await listReplayStrategyInventory(backfillLotteryType.value, controller.signal)
    if (controller.signal.aborted || generation !== strategyInventoryGeneration) return
    strategyInventory.value = result.strategies
    strategyInventoryState.value = result.strategies.length ? 'ready' : 'empty'
  } catch (error) {
    if (controller.signal.aborted || generation !== strategyInventoryGeneration) return
    strategyInventoryError.value = requestErrorMessage(error, '無法載入正式策略 inventory')
    strategyInventoryState.value = 'error'
  }
}

function stopCoverageTimer(): void {
  if (backfillCoverageTimer !== undefined) clearInterval(backfillCoverageTimer)
  backfillCoverageTimer = undefined
}

function resetCoverageRequests(): void {
  backfillCoverageSummaryController?.abort()
  backfillCoverageSummaryGeneration += 1
  backfillCoverageController?.abort()
  backfillCoverageGeneration += 1
  stopCoverageTimer()
  coverageElapsedSeconds.value = 0
  coverageSummary.value = null
  coverageSummaryState.value = 'idle'
  coverageSummaryError.value = ''
  coverage.value = null
  coverageState.value = 'idle'
  coverageError.value = ''
}

async function loadCoverageSummary(): Promise<void> {
  backfillCoverageSummaryController?.abort()
  const controller = new AbortController()
  backfillCoverageSummaryController = controller
  const generation = ++backfillCoverageSummaryGeneration
  const strategyId = backfillStrategyId.value.trim()
  coverageSummaryState.value = 'loading'
  coverageSummaryError.value = ''
  coverageSummary.value = null
  try {
    const result = await getReplayBackfillCoverageSummary(
      backfillLotteryType.value,
      controller.signal,
      effectiveRunId.value,
      {
        strategyId: strategyId || undefined,
        fromDate: backfillFromDate.value || undefined,
        toDate: backfillToDate.value || undefined,
        period: backfillPeriod.value,
      },
    )
    if (controller.signal.aborted || generation !== backfillCoverageSummaryGeneration) return
    coverageSummary.value = result
    coverageSummaryState.value = 'ready'
  } catch (error) {
    if (controller.signal.aborted || generation !== backfillCoverageSummaryGeneration) return
    coverageSummaryError.value = requestErrorMessage(error, '無法載入 Run manifest 範圍')
    coverageSummaryState.value = 'error'
  }
}

async function refreshCoverageScope(): Promise<void> {
  const strategyId = backfillStrategyId.value.trim()
  const summaryRequest = loadCoverageSummary()
  const generation = backfillCoverageSummaryGeneration
  await summaryRequest
  if (
    generation !== backfillCoverageSummaryGeneration ||
    coverageSummaryState.value !== 'ready' ||
    !coverageSummary.value?.run_id ||
    !strategyId ||
    strategyId !== backfillStrategyId.value.trim()
  ) return
  await loadCoverage(strategyId)
}

async function loadCoverage(strategyId?: string): Promise<void> {
  backfillCoverageController?.abort()
  const controller = new AbortController()
  backfillCoverageController = controller
  const generation = ++backfillCoverageGeneration
  const requestedRunId = effectiveRunId.value || coverageSummary.value?.run_id || ''
  coverageState.value = 'loading'
  coverageError.value = ''
  coverage.value = null
  stopCoverageTimer()
  coverageElapsedSeconds.value = 0
  const startedAt = Date.now()
  backfillCoverageTimer = setInterval(() => {
    coverageElapsedSeconds.value = Math.floor((Date.now() - startedAt) / 1000)
  }, 1000)
  try {
    const result = await getReplayBackfillCoverage(
      backfillLotteryType.value,
      controller.signal,
      requestedRunId,
      {
        strategyId,
        fromDate: backfillFromDate.value || undefined,
        toDate: backfillToDate.value || undefined,
        period: backfillPeriod.value,
      },
    )
    if (controller.signal.aborted || generation !== backfillCoverageGeneration) return
    coverage.value = result
    coverageState.value = 'ready'
  } catch (error) {
    if (controller.signal.aborted || generation !== backfillCoverageGeneration) return
    coverageError.value = requestErrorMessage(error, '無法載入回放覆蓋資料')
    coverageState.value = 'error'
  } finally {
    if (generation === backfillCoverageGeneration) stopCoverageTimer()
  }
}

function cancelCoverageCalculation(): void {
  backfillCoverageController?.abort()
  backfillCoverageGeneration += 1
  stopCoverageTimer()
  coverage.value = null
  coverageError.value = ''
  coverageState.value = 'idle'
}

function activateBackfill(): void {
  activeTab.value = 'backfill'
  if (backfillInitialized.value) return
  backfillInitialized.value = true
  void loadStrategyInventory()
  void loadStrategyCatalog(true)
}

onMounted(() => {
  activateBackfill()
  if (initialReplayLink.kind === 'exact') {
    void resolveExactReplayHistoryLink(initialReplayLink)
    return
  }
  if (!backfillRunId.value) return
  if (backfillStrategyId.value) queryBackfillPredictions()
})

function searchBackfillStrategies(): void {
  backfillStrategyId.value = ''
  clearPredictionResults()
  void loadStrategyCatalog(true)
}

function loadMoreBackfillStrategies(): void {
  if (filteredStrategyRows.value.length > strategyCatalogVisibleCount.value) {
    strategyCatalogVisibleCount.value += 100
  }
  if (strategyCatalogCursor.value) void loadStrategyCatalog(false)
}

function validateBackfillDates(): boolean {
  if (!isValidReplayDateRange(backfillFromDate.value, backfillToDate.value)) {
    backfillDateError.value = '請輸入有效日期，且起始日期不可晚於結束日期。'
    return false
  }
  backfillDateError.value = ''
  return true
}

async function loadBackfillPredictionPage(loadMore: boolean): Promise<void> {
  if (!validateBackfillDates()) return
  const requestedCursor = loadMore ? backfillPredictionCursor.value : null
  if (loadMore && !requestedCursor) return
  const query = {
    lotteryType: backfillLotteryType.value,
    runId: effectiveRunId.value,
    ...(backfillStrategyId.value.trim() ? { strategyId: backfillStrategyId.value.trim() } : {}),
    ...(backfillStrategyVersion.value ? { strategyVersion: backfillStrategyVersion.value } : {}),
    ...(backfillFromDate.value ? { fromDate: backfillFromDate.value } : {}),
    ...(backfillToDate.value ? { toDate: backfillToDate.value } : {}),
    period: backfillPeriod.value,
    limit: 50,
    cursor: requestedCursor,
  }
  backfillPredictionsController?.abort()
  const controller = new AbortController()
  backfillPredictionsController = controller
  const generation = ++backfillPredictionsGeneration
  backfillPredictionsState.value = 'loading'
  backfillPredictionsError.value = ''
  backfillPredictionHasQueried.value = true
  try {
    const page = await listReplayBackfillPredictions(query, controller.signal)
    if (controller.signal.aborted || generation !== backfillPredictionsGeneration) return
    const replayLink = exactReplayLinkRequested.value
    if (replayLink) {
      const responseMatchesLink =
        page.run_id === replayLink.runId &&
        page.total_count > 0 &&
        page.items.length > 0 &&
        backfillLotteryType.value === replayLink.lotteryType &&
        backfillRunId.value.trim() === replayLink.runId &&
        backfillStrategyId.value.trim() === replayLink.strategyId &&
        backfillStrategyVersion.value === replayLink.strategyVersion &&
        page.items.every((item) =>
          item.lottery_type === replayLink.lotteryType &&
          item.strategy_id === replayLink.strategyId &&
          item.strategy_version === replayLink.strategyVersion)
      if (!responseMatchesLink) {
        resetBackfillToDefault()
        activeTab.value = 'overview'
        replayLinkMessage.value =
          `找不到這個版本：predictions 回應沒有確認 Run ${replayLink.runId}、策略 ${replayLink.strategyId}、版本 ${replayLink.strategyVersion}。已回到預設條件。`
        return
      }
      exactReplayLinkRequested.value = null
      replayLinkMessage.value = ''
    }
    if (loadMore && (page.run_id ?? '') !== backfillPredictionRunId.value) {
      throw new Error('Replay run changed during pagination; query again to avoid mixing runs.')
    }
    if (requestedCursor && page.next_cursor === requestedCursor) {
      throw new Error('預測清單分頁游標沒有前進，已停止載入以避免重複資料。')
    }
    if (!page.items.length && page.total_count > 0) {
      throw new Error('Replay API returned an empty page while reporting results; query again to avoid skipping data.')
    }
    const current = loadMore ? backfillPredictions.value : []
    const known = new Set(
      current.map(predictionIdentityKey).filter((key): key is string => key !== null),
    )
    const knownObjectReferences = new Set(current.map((item) => toRaw(item)))
    const newItems = page.items.filter((item) => {
      const rawItem = toRaw(item)
      if (knownObjectReferences.has(rawItem)) return false
      const key = predictionIdentityKey(item)
      if (key !== null && known.has(key)) return false
      knownObjectReferences.add(rawItem)
      if (key !== null) known.add(key)
      return true
    })
    backfillPredictions.value = [...current, ...newItems]
    backfillPredictionRunId.value = page.run_id ?? ''
    backfillPredictionTotal.value = page.total_count
    replaySelectionEnd.value = page.selection_end_draw_id ?? null
    replayHiddenAfterSelection.value = page.hidden_after_selection_count ?? 0
    backfillPredictionCursor.value = page.next_cursor
    backfillPredictionsState.value = backfillPredictions.value.length ? 'ready' : 'empty'
    if (mainThreeState.value === 'idle' && query.lotteryType === 'BIG_LOTTO' && query.strategyId && page.run_id &&
        page.items.some((item) => item.research_main_three != null)) {
      void loadMainThreeSummary({ ...query, strategyId: query.strategyId, runId: page.run_id })
    }
    if (
      !loadMore &&
      page.items.length > 0 &&
      query.lotteryType === 'BIG_LOTTO' &&
      query.strategyId &&
      query.strategyId !== HEDGE_K3_STRATEGY_ID &&
      page.run_id
    ) {
      void loadUniformReference({ ...query, strategyId: query.strategyId, runId: page.run_id })
    }
  } catch (error) {
    if (controller.signal.aborted || generation !== backfillPredictionsGeneration) return
    const replayLink = exactReplayLinkRequested.value
    if (replayLink) {
      resetBackfillToDefault()
      activeTab.value = 'overview'
      replayLinkMessage.value =
        `找不到這個版本：無法確認 Run ${replayLink.runId}、策略 ${replayLink.strategyId}、版本 ${replayLink.strategyVersion}（${requestErrorMessage(error, '查詢失敗')}）。`
    }
    if (loadMore) {
      mainThreeController?.abort()
      mainThreeGeneration += 1
      mainThreeState.value = 'idle'
      mainThreeSummary.value = null
      backfillPredictions.value = []
      backfillPredictionRunId.value = ''
      backfillPredictionTotal.value = 0
      backfillPredictionCursor.value = null
    }
    backfillPredictionsError.value = requestErrorMessage(error, '無法查詢正式 Replay 資料')
    backfillPredictionsState.value = 'error'
  }
}

async function loadMainThreeSummary(
  query: Parameters<typeof getMainThreeSummary>[0],
): Promise<void> {
  mainThreeController?.abort()
  const controller = new AbortController()
  mainThreeController = controller
  const generation = ++mainThreeGeneration
  mainThreeState.value = 'loading'
  try {
    const summary = await getMainThreeSummary(query, controller.signal)
    if (controller.signal.aborted || generation !== mainThreeGeneration) return
    mainThreeSummary.value = summary
    mainThreeState.value = summary.groups.length ? 'ready' : 'empty'
  } catch (error) {
    if (controller.signal.aborted || generation !== mainThreeGeneration) return
    mainThreeError.value = requestErrorMessage(error, '無法查詢主號三中研究成功率')
    mainThreeState.value = 'error'
  }
}

async function loadUniformReference(
  query: Parameters<typeof getUniformEightSummary>[0],
): Promise<void> {
  uniformReferenceController?.abort()
  const controller = new AbortController()
  uniformReferenceController = controller
  const generation = ++uniformReferenceGeneration
  uniformReferenceState.value = 'loading'
  try {
    const summary = await getUniformEightSummary(query, controller.signal)
    if (controller.signal.aborted || generation !== uniformReferenceGeneration) return
    uniformReference.value = summary
    uniformReferenceState.value = summary.groups.length ? 'ready' : 'empty'
  } catch (error) {
    if (controller.signal.aborted || generation !== uniformReferenceGeneration) return
    uniformReferenceError.value = requestErrorMessage(error, '無法查詢研究參考成功率')
    uniformReferenceState.value = 'error'
  }
}

function queryBackfillPredictions(): void {
  clearPredictionResults()
  void loadBackfillPredictionPage(false)
}

function loadMoreBackfillPredictions(): void {
  void loadBackfillPredictionPage(true)
}

function actualSpecialLabel(lotteryType: ReplayBackfillLotteryType): string {
  if (lotteryType === 'BIG_LOTTO') return '開獎特別號（來源見明細）'
  if (lotteryType === 'POWER_LOTTO') return '開獎第二區（來源見明細）'
  return '特別號／第二區（539 不適用）'
}

function showNumbers(numbers: number[] | null): string {
  return numbers?.length ? numbers.join('、') : '—'
}

function scoreTrust(item: ReplayBackfillPredictionItem): ReplayScoreTrustAssessment {
  return assessReplayScoreTrust(item)
}

function scoreTrustLabel(item: ReplayBackfillPredictionItem): string {
  switch (scoreTrust(item).status) {
    case 'VERIFIED':
      return '已評估結果'
    case 'NOT_COMPUTED':
      return '尚未計算'
    case 'UNVERIFIABLE':
      return '評估狀態未確認'
    case 'INCONSISTENT':
      return '資料核對不一致'
  }
  return '評估狀態未確認'
}

function bestMainHitsLabel(item: ReplayBackfillPredictionItem): string {
  const assessment = scoreTrust(item)
  if (assessment.status === 'INCONSISTENT') return '資料核對不一致'
  if (assessment.aggregate_status === 'VERIFIED' && item.best_main_hits !== null) {
    return String(item.best_main_hits)
  }
  if (assessment.aggregate_status === 'NOT_COMPUTED') return '尚未計算'
  if (item.best_main_hits !== null) return `${item.best_main_hits}（評估狀態未確認）`
  return '評估狀態未確認'
}

function ticketMainHitsLabel(item: ReplayBackfillPredictionItem, ticketIndex: number): string {
  const result = scoreTrust(item).tickets[ticketIndex]
  if (!result) return '評估狀態未確認'
  if (result.status === 'INCONSISTENT') {
    return `資料核對不一致（來源 ${result.source_hits}；集合交集 ${result.computed_hits}）`
  }
  if (result.status === 'VERIFIED') return String(result.computed_hits)
  if (result.status === 'NOT_COMPUTED') return '尚未計算'
  return '評估狀態未確認'
}

function specialHitLabel(item: ReplayBackfillPredictionItem, value: boolean | null): string {
  if (value === null) return '尚未計算'
  if (scoreTrust(item).status !== 'VERIFIED') return '評估狀態未確認'
  return value ? '命中' : '未命中'
}

function prizeTierLabel(item: ReplayBackfillPredictionItem, value: string | null): string {
  if (scoreTrust(item).status !== 'VERIFIED') return '評估狀態未確認'
  return value ?? '—'
}

function portfolioAnyPrizeLabel(
  value: boolean | null | undefined,
  item: ReplayBackfillPredictionItem,
): string {
  if (value === null) return '尚未計算'
  if (value === undefined) return 'API未提供'
  if (scoreTrust(item).status !== 'VERIFIED') return '評估狀態未確認'
  if (value === true) return '中獎'
  if (value === false) return '未命中'
  return 'API未提供'
}

// --- Overview replay (req #4): all strategies for one run + ticket count -----

const runsState = ref<LoadState>('idle')
const runsError = ref('')
const runs = ref<HistoricalImportRunPage['items']>([])
const selectedRunId = ref('')
const selectedTicketCount = ref<TicketCountFilter>(10)

const strategiesState = ref<LoadState>('idle')
const strategiesError = ref('')
const strategies = ref<HistoricalStrategySummaryView[]>([])
const selectedStrategyId = ref('')

const replayState = ref<LoadState>('idle')
const replayError = ref('')
const replayPage = ref<HistoricalReplayPageResponse | null>(null)
const m4plusOnly = ref(false)
const replayOffset = ref(0)
const REPLAY_PAGE_SIZE = 20

let runsController: AbortController | undefined
let strategiesController: AbortController | undefined
let replayController: AbortController | undefined

function activateOverview(): void {
  activeTab.value = 'overview'
  if (runsState.value === 'idle') void loadRuns()
}

async function loadRuns(): Promise<void> {
  runsController?.abort()
  const controller = new AbortController()
  runsController = controller
  runsState.value = 'loading'
  runsError.value = ''
  try {
    const page = await listHistoricalImportRuns(controller.signal)
    if (controller.signal.aborted) return
    runs.value = page.items
    runsState.value = page.items.length ? 'ready' : 'empty'
  } catch (error) {
    if (controller.signal.aborted) return
    runsError.value = error instanceof Error ? error.message : 'Unable to load runs'
    runsState.value = 'error'
  }
}

function hitRate(summary: HistoricalStrategySummaryView): string {
  if (summary.evaluated_draws === 0) return '—'
  return `${((summary.m4plus_hit_count / summary.evaluated_draws) * 100).toFixed(1)}%`
}

async function loadStrategies(): Promise<void> {
  if (!selectedRunId.value) return
  strategiesController?.abort()
  const controller = new AbortController()
  strategiesController = controller
  strategiesState.value = 'loading'
  strategiesError.value = ''
  selectedStrategyId.value = ''
  replayPage.value = null
  replayState.value = 'idle'
  try {
    const response: HistoricalStrategySummaryListResponse = await listHistoricalRunStrategies(
      selectedRunId.value,
      selectedTicketCount.value,
      controller.signal,
    )
    if (controller.signal.aborted) return
    strategies.value = response.items
    strategiesState.value = response.items.length ? 'ready' : 'empty'
  } catch (error) {
    if (controller.signal.aborted) return
    strategiesError.value =
      error instanceof HistoricalResultsRequestError
        ? error.message
        : error instanceof Error
          ? error.message
          : 'Unable to load strategies'
    strategiesState.value = 'error'
  }
}

async function loadReplay(): Promise<void> {
  if (!selectedRunId.value || !selectedStrategyId.value) return
  replayController?.abort()
  const controller = new AbortController()
  replayController = controller
  replayState.value = 'loading'
  replayError.value = ''
  try {
    const page = await listHistoricalRunReplayPortfolios(
      selectedRunId.value,
      {
        strategyId: selectedStrategyId.value,
        ticketCount: selectedTicketCount.value,
        m4plusOnly: m4plusOnly.value,
        limit: REPLAY_PAGE_SIZE,
        offset: replayOffset.value,
      },
      controller.signal,
    )
    if (controller.signal.aborted) return
    replayPage.value = page
    replayState.value = page.items.length ? 'ready' : 'empty'
  } catch (error) {
    if (controller.signal.aborted) return
    replayError.value = error instanceof Error ? error.message : 'Unable to load replay portfolios'
    replayState.value = 'error'
  }
}

function chooseStrategy(strategyId: string): void {
  selectedStrategyId.value = strategyId
  replayOffset.value = 0
  void loadReplay()
}

function nextReplayPage(): void {
  if (!replayPage.value) return
  if (replayOffset.value + REPLAY_PAGE_SIZE >= replayPage.value.total_count) return
  replayOffset.value += REPLAY_PAGE_SIZE
  void loadReplay()
}

function previousReplayPage(): void {
  replayOffset.value = Math.max(0, replayOffset.value - REPLAY_PAGE_SIZE)
  void loadReplay()
}

// --- Optimal replay (req #3): rank-1 portfolios for one scoring artifact -----

const scoringArtifactSha256 = ref('')
const topK = ref(10)
const optimalState = ref<LoadState>('idle')
const optimalError = ref('')
const optimalResult = ref<ReplayPortfolioRankingResponse | null>(null)
let optimalController: AbortController | undefined

const shaInputInvalid = ref(false)
const scoringDetailVisible = ref(false)
const scoringDetailState = ref<LoadState>('idle')
const scoringDetailError = ref('')
const scoringDetailRun = ref<Awaited<ReturnType<typeof getReplayScoringRun>> | null>(null)
const scoringStrategyAggregates = ref<ReplayStrategyAggregateView[]>([])
const scoringOverallAggregate = ref<ReplayOverallAggregateResponse | null>(null)
const scoringPredictions = ref<ReplayScoredPredictionView[]>([])
const scoringPredictionsState = ref<LoadState>('idle')
const scoringPredictionsError = ref('')
const predictionFilters = ref({ targetDraw: '', strategyId: '', status: '', tier: '' })
let scoringDetailController: AbortController | undefined
let scoringPredictionsController: AbortController | undefined

const aggregateCountFields = [
  { key: 'source_snapshot_count', label: 'Source snapshots' },
  { key: 'scored_count', label: 'Scored' },
  { key: 'history_closed_count', label: 'History closed' },
  { key: 'prediction_closed_count', label: 'Prediction closed' },
  { key: 'target_outcome_not_found_count', label: 'Outcome not found' },
  { key: 'target_identity_mismatch_count', label: 'Identity mismatch' },
] as const

const prizeCountFields = [
  { key: 'first_prize_count', label: '1st prize' },
  { key: 'second_prize_count', label: '2nd prize' },
  { key: 'third_prize_count', label: '3rd prize' },
  { key: 'fourth_prize_count', label: '4th prize' },
  { key: 'fifth_prize_count', label: '5th prize' },
  { key: 'sixth_prize_count', label: '6th prize' },
  { key: 'seventh_prize_count', label: '7th prize' },
  { key: 'general_prize_count', label: 'General prize' },
  { key: 'no_prize_count', label: 'No prize' },
] as const

function clearScoringDetail(): void {
  scoringDetailController?.abort()
  scoringPredictionsController?.abort()
  scoringDetailVisible.value = false
  scoringDetailState.value = 'idle'
  scoringDetailError.value = ''
  scoringDetailRun.value = null
  scoringStrategyAggregates.value = []
  scoringOverallAggregate.value = null
  scoringPredictions.value = []
  scoringPredictionsState.value = 'idle'
  scoringPredictionsError.value = ''
}

function resetOptimalSelection(): void {
  optimalController?.abort()
  optimalResult.value = null
  optimalState.value = 'idle'
  optimalError.value = ''
  shaInputInvalid.value = false
  clearScoringDetail()
}

function apiFailureLabel(status: number, errorCode: string | undefined): string {
  if (errorCode?.toUpperCase().includes('NOT_CONFIGURED')) return 'SOURCE_NOT_CONFIGURED'
  if (status === 0 || status === 503) return 'API_UNAVAILABLE'
  return 'HTTP_ERROR'
}

function replayApiErrorMessage(error: unknown, label: string): string {
  if (
    error instanceof ReplayScoringProjectionsRequestError ||
    error instanceof ReplayPortfolioRankingsRequestError
  ) {
    const statusLabel = apiFailureLabel(error.status, error.errorCode)
    const status = error.status > 0 ? ' (HTTP ' + error.status + ')' : ''
    return statusLabel + status + ': ' + error.message
  }
  const detail = error instanceof Error ? error.message : 'Unknown API error.'
  return 'API_UNAVAILABLE: ' + label + ': ' + detail
}

function scoringErrorMessage(error: unknown): string {
  return replayApiErrorMessage(error, 'Scoring detail request failed')
}
function selectedPredictionFilters(): ReplayScoringPredictionsQuery {
  const filters = predictionFilters.value
  return {
    ...(filters.targetDraw ? { target_draw: filters.targetDraw.trim() } : {}),
    ...(filters.strategyId ? { strategy_id: filters.strategyId.trim() } : {}),
    ...(filters.status ? { status: filters.status.trim() } : {}),
    ...(filters.tier ? { tier: filters.tier.trim() } : {}),
  }
}

function isCurrentScoringArtifact(hash: string, signal: AbortSignal): boolean {
  return (
    !signal.aborted &&
    optimalResult.value?.source_scoring_artifact_payload_sha256 === hash
  )
}

async function loadScoringArtifactDetail(): Promise<void> {
  const hash = optimalResult.value?.source_scoring_artifact_payload_sha256 ?? ''
  scoringDetailVisible.value = true
  if (!isValidScoringArtifactSha256(hash)) {
    scoringDetailState.value = 'error'
    scoringDetailError.value =
      'The ranking response does not contain a valid source scoring artifact SHA-256.'
    scoringDetailRun.value = null
    scoringStrategyAggregates.value = []
    scoringOverallAggregate.value = null
    scoringPredictions.value = []
    scoringPredictionsState.value = 'idle'
    return
  }

  scoringDetailController?.abort()
  scoringPredictionsController?.abort()
  const controller = new AbortController()
  scoringDetailController = controller
  scoringDetailState.value = 'loading'
  scoringDetailError.value = ''
  scoringPredictionsState.value = 'loading'
  scoringPredictionsError.value = ''
  scoringDetailRun.value = null
  scoringStrategyAggregates.value = []
  scoringOverallAggregate.value = null
  scoringPredictions.value = []
  try {
    const [run, predictions, strategyAggregates, overallAggregate] = await Promise.all([
      getReplayScoringRun(hash, controller.signal),
      listReplayScoringPredictions(hash, selectedPredictionFilters(), controller.signal),
      listReplayScoringStrategyAggregates(hash, controller.signal),
      getReplayScoringOverallAggregate(hash, controller.signal),
    ])
    if (!isCurrentScoringArtifact(hash, controller.signal)) return
    if (run.scoring_artifact_payload_sha256 !== hash) {
      throw new ReplayScoringProjectionsRequestError(
        'The returned scoring artifact identity did not match the ranking source.',
        502,
      )
    }
    scoringDetailRun.value = run
    scoringPredictions.value = predictions
    scoringStrategyAggregates.value = strategyAggregates
    scoringOverallAggregate.value = overallAggregate
    scoringDetailState.value = 'ready'
    scoringPredictionsState.value = predictions.length ? 'ready' : 'empty'
  } catch (error) {
    if (!isCurrentScoringArtifact(hash, controller.signal)) return
    scoringDetailError.value = scoringErrorMessage(error)
    scoringDetailState.value = 'error'
    scoringPredictionsState.value = 'error'
  }
}

async function loadFilteredScoringPredictions(): Promise<void> {
  const hash = optimalResult.value?.source_scoring_artifact_payload_sha256 ?? ''
  if (!isValidScoringArtifactSha256(hash)) {
    scoringPredictionsState.value = 'error'
    scoringPredictionsError.value =
      'The ranking response does not contain a valid source scoring artifact SHA-256.'
    return
  }
  scoringPredictionsController?.abort()
  const controller = new AbortController()
  scoringPredictionsController = controller
  scoringPredictionsState.value = 'loading'
  scoringPredictionsError.value = ''
  scoringPredictions.value = []
  try {
    const predictions = await listReplayScoringPredictions(
      hash,
      selectedPredictionFilters(),
      controller.signal,
    )
    if (!isCurrentScoringArtifact(hash, controller.signal)) return
    scoringPredictions.value = predictions
    scoringPredictionsState.value = predictions.length ? 'ready' : 'empty'
  } catch (error) {
    if (!isCurrentScoringArtifact(hash, controller.signal)) return
    scoringPredictionsError.value = scoringErrorMessage(error)
    scoringPredictionsState.value = 'error'
  }
}


async function loadOptimalRankings(): Promise<void> {
  if (!isValidScoringArtifactSha256(scoringArtifactSha256.value)) {
    shaInputInvalid.value = true
    return
  }
  clearScoringDetail()
  shaInputInvalid.value = false
  optimalController?.abort()
  const controller = new AbortController()
  optimalController = controller
  optimalState.value = 'loading'
  optimalError.value = ''
  try {
    const result = await getOptimalReplayPortfolioRankings(
      scoringArtifactSha256.value,
      topK.value,
      controller.signal,
    )
    if (controller.signal.aborted) return
    optimalResult.value = result
    optimalState.value = result.groups.some((group) => group.candidates.length) ? 'ready' : 'empty'
  } catch (error) {
    if (controller.signal.aborted) return
    optimalError.value =
      error instanceof ReplayPortfolioRankingsRequestError
        ? error.message
        : error instanceof Error
          ? error.message
          : 'Unable to load optimal replay rankings'
    optimalState.value = 'error'
  }
}

onBeforeUnmount(() => {
  runsController?.abort()
  strategiesController?.abort()
  replayController?.abort()
  optimalController?.abort()
  scoringDetailController?.abort()
  scoringPredictionsController?.abort()
  backfillStrategyController?.abort()
  strategyLookupController?.abort()
  if (strategyLookupTimer !== undefined) clearTimeout(strategyLookupTimer)
  strategyInventoryController?.abort()
  backfillCoverageController?.abort()
  backfillPredictionsController?.abort()
  strategyRunDiscoveryController?.abort()
  uniformReferenceController?.abort()
  mainThreeController?.abort()
  selectedRunHistoryController?.abort()
})
function nullableText(value: string | null | undefined): string {
  return value ?? '—'
}

function predictedNumbers(value: number[] | null | undefined): string {
  return value?.join(', ') ?? '—'
}
</script>

<template>
  <section class="workspace-page" aria-labelledby="replay-history-title">
    <header class="page-heading">
      <div>
        <p class="eyebrow">Descriptive research only</p>
        <h1 id="replay-history-title">Replay History</h1>
        <p class="page-intro">
          Historical success rates, rankings, and random-baseline differences are descriptive
          research only — not a prediction, recommendation, go-live decision, or winning
          guarantee.
        </p>
        <p v-if="replayLinkMessage" data-testid="replay-history-link-message" role="status">
          {{ replayLinkMessage }}
        </p>
        <p v-if="replaySourceParityText" data-testid="replay-history-source-parity" role="status">
          {{ replaySourceParityText }}
        </p>
      </div>
    </header>

    <nav class="tab-list" aria-label="Replay history sections">
      <button
        class="button"
        type="button"
        :aria-pressed="activeTab === 'overview'"
        @click="activateOverview"
      >
        Overview Replay
      </button>
      <button
        class="button"
        type="button"
        :aria-pressed="activeTab === 'optimal'"
        @click="activeTab = 'optimal'"
      >
        Optimal Replay
      </button>
      <button
        class="button"
        type="button"
        :aria-pressed="activeTab === 'backfill'"
        @click="activateBackfill"
      >
        Strategy history replay
      </button>
    </nav>

    <section v-if="activeTab === 'overview'" aria-labelledby="overview-replay-title">
      <h2 id="overview-replay-title">Overview replay</h2>

      <form class="panel filter-panel" @submit.prevent="loadStrategies">
        <div class="filter-grid">
          <label>
            <span>Run</span>
            <select v-model="selectedRunId" name="run_id" :disabled="runsState !== 'ready'">
              <option value="">Select a completed run</option>
              <option v-for="run in runs" :key="run.run_id" :value="run.run_id">
                {{ run.run_id }} · {{ lotteryLabel(run.lottery_type) }} · {{ run.completed_at }}
              </option>
            </select>
          </label>
          <label>
            <span>Ticket count</span>
            <select v-model.number="selectedTicketCount" name="ticket_count">
              <option v-for="count in TICKET_COUNTS" :key="count" :value="count">{{ count }}</option>
            </select>
          </label>
        </div>
        <div class="filter-actions">
          <button class="button button--primary" type="submit" :disabled="!selectedRunId">
            Load strategies
          </button>
        </div>
      </form>

      <p v-if="runsState === 'loading'" class="state-panel">Loading runs…</p>
      <p v-else-if="runsState === 'empty'" class="state-panel">No completed runs are available.</p>
      <p v-else-if="runsState === 'error'" class="state-panel state-panel--error">{{ runsError }}</p>

      <p v-if="strategiesState === 'loading'" class="state-panel">Loading strategies…</p>
      <p v-else-if="strategiesState === 'empty'" class="state-panel">
        No strategies match this run and ticket count.
      </p>
      <p v-else-if="strategiesState === 'error'" class="state-panel state-panel--error">
        {{ strategiesError }}
      </p>

      <div v-if="strategiesState === 'ready'" class="table-wrap">
        <table>
          <caption>All strategies for this run and ticket count</caption>
          <thead>
            <tr>
              <th scope="col">Strategy</th>
              <th scope="col">Governance</th>
              <th scope="col">Evaluated draws</th>
              <th scope="col">Complete portfolios</th>
              <th scope="col">M4+ hit rate</th>
              <th scope="col"></th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="summary in strategies"
              :key="summary.strategy_snapshot_id"
              :data-testid="`strategy-row-${summary.strategy_id}`"
              :aria-current="selectedStrategyId === summary.strategy_id ? 'true' : undefined"
            >
              <td>{{ summary.effective_strategy_id }}</td>
              <td>{{ summary.governance_status }}</td>
              <td>{{ summary.evaluated_draws }}</td>
              <td>{{ summary.complete_portfolios }}</td>
              <td>{{ hitRate(summary) }} ({{ summary.m4plus_hit_count }}/{{ summary.evaluated_draws }})</td>
              <td>
                <button
                  class="button button--quiet"
                  type="button"
                  @click="chooseStrategy(summary.strategy_id)"
                >
                  View replay
                </button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <p v-if="replayState === 'loading'" class="state-panel">Loading replay portfolios…</p>
      <p v-else-if="replayState === 'empty'" class="state-panel">
        No replay portfolios match this selection.
      </p>
      <p v-else-if="replayState === 'error'" class="state-panel state-panel--error">
        {{ replayError }}
      </p>

      <section v-if="replayPage" aria-labelledby="replay-portfolios-title">
        <h3 id="replay-portfolios-title">Replay portfolios — {{ replayPage.strategy_id }}</h3>
        <label class="confirmation">
          <input v-model="m4plusOnly" type="checkbox" name="m4plus_only" @change="chooseStrategy(selectedStrategyId)" />
          <span>M4+ only</span>
        </label>
        <div class="table-wrap">
          <table>
            <caption>Per-draw replay portfolios (descriptive; no prediction or recommendation)</caption>
            <thead>
              <tr>
                <th scope="col">Target draw</th>
                <th scope="col">Cutoff draw</th>
                <th scope="col">M4+</th>
                <th scope="col">Tickets</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="portfolio in replayPage.items" :key="portfolio.portfolio_id">
                <td>{{ portfolio.target_draw.draw_number }} · {{ portfolio.target_draw.draw_date }}</td>
                <td>{{ portfolio.cutoff_draw.draw_number }} · {{ portfolio.cutoff_draw.draw_date }}</td>
                <td>{{ portfolio.m4plus ? 'YES' : 'NO' }}</td>
                <td>
                  <details>
                    <summary>{{ portfolio.tickets.length }} tickets</summary>
                    <ul class="ticket-list">
                      <li v-for="ticket in portfolio.tickets" :key="ticket.ticket_sha256">
                        <span class="number-chips">
                          <LotteryNumberBall
                            v-for="num in ticket.main_numbers"
                            :key="num"
                            :value="num"
                            variant="main"
                            size="sm"
                          />
                          <LotteryNumberBall
                            v-for="snum in ticket.special_numbers"
                            :key="snum"
                            :value="snum"
                            variant="special"
                            size="sm"
                          />
                        </span>
                        — {{ ticket.main_hit_count }} hit(s){{ ticket.special_hit ? ' + special' : '' }}
                      </li>
                    </ul>
                  </details>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <div class="filter-actions">
          <button class="button" type="button" :disabled="replayOffset === 0" @click="previousReplayPage">
            Previous
          </button>
          <button
            class="button"
            type="button"
            :disabled="replayOffset + REPLAY_PAGE_SIZE >= replayPage.total_count"
            @click="nextReplayPage"
          >
            Next
          </button>
          <span>{{ replayPage.total_count }} total</span>
        </div>
      </section>
    </section>

    <section v-else-if="activeTab === 'optimal'" aria-labelledby="optimal-replay-title">
      <h2 id="optimal-replay-title">Optimal replay</h2>
      <p class="page-intro">
        Ranks 1–5-strategy portfolios drawn from one already-validated Replay-scoring artifact.
        "Optimal" means rank 1 under a frozen descriptive policy only — this carries no payout,
        probability, EV, ROI, recommendation, or future-performance claim.
      </p>

      <form class="panel filter-panel" @submit.prevent="loadOptimalRankings">
        <div class="filter-grid">
          <label>
            <span>Scoring artifact SHA-256</span>
            <input
              v-model.trim="scoringArtifactSha256"
              name="scoring_artifact_sha256"
              placeholder="64 hex characters"
              autocomplete="off"
            />
          </label>
          <label>
            <span>Top K</span>
            <input v-model.number="topK" type="number" name="top_k" min="1" max="50" @input="resetOptimalSelection" />
          </label>
        </div>
        <p v-if="shaInputInvalid" class="state-panel state-panel--error">
          Enter an exact lowercase 64-character SHA-256.
        </p>
        <div class="filter-actions">
          <button class="button button--primary" type="submit">Load rankings</button>
        </div>
      </form>

      <p v-if="optimalState === 'loading'" class="state-panel">Loading rankings…</p>
      <p v-else-if="optimalState === 'empty'" class="state-panel">No candidates were found.</p>
      <p v-else-if="optimalState === 'error'" class="state-panel state-panel--error">
        {{ optimalError }}
      </p>

      <template v-if="optimalResult && optimalState === 'ready'">
        <p class="table-note" data-testid="optimal-ranking-success">
          API query: SUCCESS_WITH_DATA · rankings and positions below are returned by the API.
        </p>
        <p class="panel__note">
          OFFICIAL_ANY_PRIZE means at least one ticket receives an official prize. Prize tiers and
          rank order come from the API; this page does not recalculate them.
        </p>
        <dl class="source-facts">
          <div>
            <dt>Source scoring artifact</dt>
            <dd><code>{{ optimalResult.source_scoring_artifact_payload_sha256 }}</code></dd>
          </div>
          <div>
            <dt>Source replay artifact</dt>
            <dd><code>{{ optimalResult.source_replay_artifact_payload_sha256 }}</code></dd>
          </div>
          <div>
            <dt>Ranking artifact SHA-256</dt>
            <dd><code>{{ optimalResult.artifact_sha256 }}</code></dd>
          </div>
          <div><dt>Lottery</dt><dd>{{ lotteryLabel(optimalResult.lottery_type) }}</dd></div>
          <div><dt>Dataset</dt><dd>{{ optimalResult.dataset_id }} · {{ optimalResult.dataset_version }}</dd></div>
          <div><dt>Ranking policy</dt><dd>{{ optimalResult.ranking_policy_id }}</dd></div>
          <div><dt>Strategy count</dt><dd>{{ optimalResult.strategy_count }}</dd></div>
        </dl>
        <div class="filter-actions">
          <button class="button button--primary" type="button" @click="loadScoringArtifactDetail">
            Scoring Artifact Detail
          </button>
        </div>

        <section v-if="scoringDetailVisible" aria-labelledby="scoring-artifact-detail-title">
          <h3 id="scoring-artifact-detail-title">Scoring Artifact Detail</h3>
          <p v-if="scoringDetailState === 'loading'" class="state-panel">
            Loading scoring artifact, predictions, and aggregates…
          </p>
          <div v-else-if="scoringDetailState === 'error'" class="state-panel state-panel--error" role="alert">
            <p>{{ scoringDetailError }}</p>
            <button class="button button--quiet" type="button" @click="loadScoringArtifactDetail">
              Retry scoring detail
            </button>
          </div>

          <template v-else-if="scoringDetailState === 'ready' && scoringDetailRun && scoringOverallAggregate">
            <p class="table-note" data-testid="scoring-detail-query-success">
              API query: SUCCESS_WITH_DATA · scoring artifact, aggregates, and prediction rows are read-only API results.
            </p>
            <dl class="source-facts">
              <div>
                <dt>Scoring artifact SHA-256</dt>
                <dd><code>{{ scoringDetailRun.scoring_artifact_payload_sha256 }}</code></dd>
              </div>
              <div>
                <dt>Dataset</dt>
                <dd>{{ scoringDetailRun.dataset_id }} · {{ scoringDetailRun.dataset_version }}</dd>
              </div>
              <div><dt>Lottery</dt><dd>{{ lotteryLabel(scoringDetailRun.lottery_type) }}</dd></div>
              <div><dt>Target count</dt><dd>{{ scoringDetailRun.target_count }}</dd></div>
              <div><dt>Strategy count</dt><dd>{{ scoringDetailRun.strategy_count }}</dd></div>
              <div><dt>Scored record count</dt><dd>{{ scoringDetailRun.scored_record_count }}</dd></div>
              <div>
                <dt>Source replay artifact</dt>
                <dd><code>{{ scoringDetailRun.source_replay_artifact_payload_sha256 }}</code></dd>
              </div>
            </dl>

            <section aria-labelledby="strategy-scoring-aggregates-title">
              <h4 id="strategy-scoring-aggregates-title">Strategy aggregates</h4>
              <div v-if="scoringStrategyAggregates.length" class="table-wrap">
                <table>
                  <caption>Raw per-strategy source, status, and prize counts</caption>
                  <thead>
                    <tr>
                      <th scope="col">Strategy</th>
                      <th scope="col">Version</th>
                      <th v-for="field in aggregateCountFields" :key="field.key" scope="col">
                        {{ field.label }}
                      </th>
                      <th v-for="field in prizeCountFields" :key="field.key" scope="col">
                        {{ field.label }}
                      </th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="aggregate in scoringStrategyAggregates" :key="aggregate.aggregate_sha256">
                      <th scope="row">{{ aggregate.strategy_id }}</th>
                      <td>{{ nullableText(aggregate.strategy_version) }}</td>
                      <td v-for="field in aggregateCountFields" :key="field.key">
                        {{ aggregate[field.key] }}
                      </td>
                      <td v-for="field in prizeCountFields" :key="field.key">
                        {{ aggregate[field.key] }}
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
              <p v-else class="state-panel">
                Strategy aggregates API: SUCCESS_EMPTY · No strategy aggregate rows are available.
              </p>
            </section>

            <section aria-labelledby="overall-scoring-aggregate-title">
              <h4 id="overall-scoring-aggregate-title">Overall aggregate</h4>
              <dl class="source-facts">
                <div v-for="field in aggregateCountFields" :key="field.key">
                  <dt>{{ field.label }}</dt>
                  <dd>{{ scoringOverallAggregate[field.key] }}</dd>
                </div>
                <div v-for="field in prizeCountFields" :key="field.key">
                  <dt>{{ field.label }}</dt>
                  <dd>{{ scoringOverallAggregate[field.key] }}</dd>
                </div>
              </dl>
            </section>

            <section aria-labelledby="scored-predictions-title">
              <h4 id="scored-predictions-title">Scored predictions</h4>
              <form class="panel filter-panel" @submit.prevent="loadFilteredScoringPredictions">
                <div class="filter-grid">
                  <label>
                    <span>Target draw</span>
                    <input v-model.trim="predictionFilters.targetDraw" name="target_draw" />
                  </label>
                  <label>
                    <span>Strategy ID</span>
                    <input v-model.trim="predictionFilters.strategyId" name="strategy_id" />
                  </label>
                  <label>
                    <span>Status</span>
                    <input v-model.trim="predictionFilters.status" name="status" />
                  </label>
                  <label>
                    <span>Prize tier</span>
                    <input v-model.trim="predictionFilters.tier" name="tier" />
                  </label>
                </div>
                <div class="filter-actions">
                  <button class="button button--primary" type="submit">
                    Apply prediction filters
                  </button>
                </div>
              </form>

              <p v-if="scoringPredictionsState === 'loading'" class="state-panel">
                Loading predictions…
              </p>
              <div v-else-if="scoringPredictionsState === 'error'" class="state-panel state-panel--error" role="alert">
                <p>{{ scoringPredictionsError }}</p>
                <button class="button button--quiet" type="button" @click="loadFilteredScoringPredictions">
                  Retry predictions
                </button>
              </div>
              <p v-else-if="scoringPredictionsState === 'empty'" class="state-panel">
                Predictions API: SUCCESS_EMPTY · No predictions match these filters.
              </p>
              <p v-else-if="scoringPredictionsState === 'ready'" class="table-note">
                Predictions API: SUCCESS_WITH_DATA · {{ scoringPredictions.length }} rows returned.
              </p>
              <div v-if="scoringPredictionsState === 'ready'" class="table-wrap">
                <table>
                  <caption>Prediction status fields and scoring results are shown independently</caption>
                  <thead>
                    <tr>
                      <th scope="col">Target draw</th>
                      <th scope="col">Strategy</th>
                      <th scope="col">History status / reason</th>
                      <th scope="col">Prediction status / reason</th>
                      <th scope="col">Scoring status / reason</th>
                      <th scope="col">Predicted numbers</th>
                      <th scope="col">Main hits</th>
                      <th scope="col">Special hit</th>
                      <th scope="col">Prize tier</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr
                      v-for="prediction in scoringPredictions"
                      :key="`${prediction.run_payload_sha256}-${prediction.ordinal}`"
                    >
                      <td>{{ prediction.target_draw_number }} · {{ prediction.target_draw_date }}</td>
                      <td>{{ prediction.strategy_id }}</td>
                      <td>
                        {{ prediction.source_history_status }} / {{ nullableText(prediction.source_history_reason_code) }}
                      </td>
                      <td>
                        {{ nullableText(prediction.source_prediction_status) }} /
                        {{ nullableText(prediction.source_prediction_reason_code) }}
                      </td>
                      <td>{{ prediction.scoring_status }} / {{ nullableText(prediction.scoring_reason_code) }}</td>
                      <td>{{ predictedNumbers(prediction.predicted_main_numbers) }}</td>
                      <td>{{ prediction.main_number_hit_count ?? '—' }}</td>
                      <td>
                        {{ prediction.special_number_hit === null || prediction.special_number_hit === undefined
                          ? '—'
                          : prediction.special_number_hit ? 'Yes' : 'No' }}
                      </td>
                      <td>
                        {{ nullableText(prediction.prize_tier_id) }}
                        <span v-if="prediction.prize_official_label">· {{ prediction.prize_official_label }}</span>
                        <span v-if="prediction.no_prize_result">· {{ prediction.no_prize_result }}</span>
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </section>
          </template>
        </section>

        <section v-for="group in optimalResult.groups" :key="group.ticket_count">
          <h3>{{ group.ticket_count }}-ticket portfolios — {{ group.status }}</h3>
          <div v-if="group.candidates.length" class="table-wrap">
            <table>
              <caption>Rank-ordered {{ group.ticket_count }}-ticket portfolio candidates</caption>
              <thead>
                <tr>
                  <th scope="col">Rank</th>
                  <th scope="col">Strategies</th>
                  <th scope="col">Winning tickets</th>
                  <th scope="col">No-prize tickets</th>
                  <th scope="col">Scored</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="candidate in group.candidates" :key="candidate.candidate_sha256">
                  <td>{{ candidate.rank }}</td>
                  <td>{{ candidate.members.map((member) => member.strategy_id).join(', ') }}</td>
                  <td>{{ candidate.winning_ticket_count }} / {{ candidate.total_ticket_count }}</td>
                  <td>{{ candidate.no_prize_count }}</td>
                  <td>{{ candidate.scored_count }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <p v-else class="state-panel">No candidates in this group.</p>
        </section>
      </template>
    </section>

    <section v-else aria-labelledby="strategy-backfill-title" data-testid="strategy-backfill">
      <h2 id="strategy-backfill-title">Strategy history replay</h2>
      <p class="page-intro">
        Read-only, per-draw historical results returned by the Replay Backfill API. This view does
        not run strategies, rebuild data, or retrain models.
      </p>

      <section class="panel replay-backfill-section replay-backfill-scope-banner" data-testid="backfill-run-scope">
        <h3>目前查詢範圍與回應身份</h3>
        <dl class="source-facts replay-backfill-coverage-facts">
          <div>
            <dt>查詢彩種</dt>
            <dd>{{ queryScopeLottery }}</dd>
          </div>
          <div>
            <dt>查詢 Run 條件</dt>
            <dd>{{ queryScopeRunLabel }}</dd>
          </div>
          <div>
            <dt>預測確認回傳 Run</dt>
            <dd><span data-testid="backfill-confirmed-prediction-run">{{ confirmedPredictionRun }}</span></dd>
          </div>
          <div>
            <dt>覆蓋確認回傳 Run</dt>
            <dd><span data-testid="backfill-coverage-run">{{ confirmedCoverageRun }}</span></dd>
          </div>
          <div>
            <dt>正式 Inventory 身份數</dt>
            <dd><span data-testid="backfill-inventory-count">{{ strategyInventory.length }}</span></dd>
          </div>
          <div>
            <dt>策略清單載入 / 回報總數</dt>
            <dd>
              <span data-testid="backfill-catalog-count">
                已載入 {{ strategyCatalog.length }} 筆 / 總數 {{ strategyCatalogTotal !== null ? strategyCatalogTotal : 'API未提供' }}
                <template v-if="catalogIsFullyLoaded === false">（清單尚未載完，不可視為完整名冊）</template>
              </span>
            </dd>
          </div>
          <div v-if="backfillPredictionHasQueried">
            <dt>預測查詢結果列數</dt>
            <dd>
              <span data-testid="backfill-prediction-count">
                {{ backfillPredictions.length }} 列（API 回報總數：{{ backfillPredictionTotal }}）
              </span>
            </dd>
          </div>
        </dl>
        <div v-if="isRunMismatch" class="state-panel state-panel--warning" role="alert" data-testid="backfill-run-mismatch">
          <strong>來源尚未對齊（Run 不一致）：</strong>
          預測查詢回傳 Run「{{ backfillPredictionRunId }}」，但覆蓋統計回傳 Run「{{ coverage?.run_id }}」。兩者來源 Run 不一致，尚未對齊，不可視為同一份統計。
        </div>
      </section>

      <section
        class="panel replay-backfill-section"
        aria-labelledby="strategy-run-discovery-title"
        data-testid="strategy-run-discovery"
      >
        <h3 id="strategy-run-discovery-title">Discover strategy runs</h3>
        <p class="panel__note">
          查詢彩種沿用下方 Query conditions；請輸入完整 strategy ID，可選擇精確版本。每列代表一個 Run×版本匹配。
        </p>
        <div class="filter-panel" role="group" aria-labelledby="strategy-run-discovery-title">
          <div class="filter-grid replay-backfill-filters">
            <label>
              <span>完整 Strategy ID</span>
              <input
                v-model.trim="strategyRunDiscoveryStrategyId"
                name="discovery_strategy_id"
                autocomplete="off"
                data-testid="strategy-run-discovery-id"
                @keydown.enter.prevent="findStrategyRuns"
              />
            </label>
            <label>
              <span>Strategy version（選填，精確比對）</span>
              <input
                v-model.trim="strategyRunDiscoveryVersion"
                name="discovery_strategy_version"
                autocomplete="off"
                data-testid="strategy-run-discovery-version"
                @keydown.enter.prevent="findStrategyRuns"
              />
            </label>
          </div>
          <div class="filter-actions">
            <button
              class="button button--primary"
              type="button"
              data-testid="strategy-run-discovery-submit"
              :disabled="!strategyRunDiscoveryStrategyId.trim() || strategyRunDiscoveryState === 'loading'"
              @click="findStrategyRuns"
            >
              查詢策略在哪些 Run 留有紀錄
            </button>
          </div>
        </div>
        <p class="panel__note" data-testid="strategy-run-discovery-version-limit">
          逐期 API 已支援正式 strategy_version 篩選；舊版「尚無正式 strategy_version 篩選」提示已更新。套用 Run×版本會更新下方單 Run、Strategy ID 與版本條件，但不會自動查詢或計算跨 Run 統計。
        </p>
        <p v-if="strategyRunDiscoveryState === 'idle'" class="state-panel" data-testid="strategy-run-discovery-idle">
          輸入完整 Strategy ID 後主動查詢；本區不會在頁面載入時遍歷 Run。
        </p>
        <p v-else-if="strategyRunDiscoveryState === 'loading'" class="state-panel" data-testid="strategy-run-discovery-loading">
          正在查詢策略的 Run×版本紀錄…
        </p>
        <div
          v-else-if="strategyRunDiscoveryState === 'error'"
          class="state-panel state-panel--error"
          role="alert"
          data-testid="strategy-run-discovery-error"
        >
          {{ strategyRunDiscoveryError }}
        </div>
        <p v-else-if="strategyRunDiscoveryState === 'empty'" class="state-panel" data-testid="strategy-run-discovery-empty">
          查詢成功，沒有符合的 Run×版本紀錄。
        </p>
        <template v-else-if="strategyRunDiscoveryState === 'ready'">
          <p class="table-note" data-testid="strategy-run-discovery-count">
            {{ strategyRunDiscoveryTotal }} 個 Run×版本匹配（不是唯一 Run 數）；目前顯示 {{ strategyRunDiscoveryItems.length }} 列。
          </p>
          <div class="table-wrap">
            <table data-testid="strategy-run-discovery-table">
              <caption>每列是一個 Run×版本身分；下列為原始關聯數量，不是成功次數或命中率分母。</caption>
              <thead>
                <tr>
                  <th scope="col">Run</th>
                  <th scope="col">Strategy ID</th>
                  <th scope="col">Version</th>
                  <th scope="col">Run 建立時間</th>
                  <th scope="col">Inventory 登記</th>
                  <th scope="col">Cell 關聯數</th>
                  <th scope="col">唯一目標期數</th>
                  <th scope="col">Execution 身份數</th>
                  <th scope="col">目標日期範圍</th>
                  <th scope="col">操作</th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="item in strategyRunDiscoveryItems"
                  :key="`${item.run_id}-${item.strategy_version}`"
                  :data-testid="`strategy-run-discovery-row-${item.run_id}-${item.strategy_version}`"
                >
                  <th scope="row"><code>{{ item.run_id }}</code></th>
                  <td><code>{{ item.strategy_id }}</code></td>
                  <td>{{ item.strategy_version }}</td>
                  <td>{{ item.run_created_at || '未提供' }}</td>
                  <td>
                    <template v-if="item.inventory_present && item.associated_cell_count === 0">
                      已登記於該Run，沒有對應Cell
                    </template>
                    <template v-else-if="item.inventory_present">已登記於該Run</template>
                    <template v-else>API 未回報該 Run 有 Inventory 登記</template>
                  </td>
                  <td>{{ item.associated_cell_count }}</td>
                  <td>{{ item.unique_target_draw_count }}</td>
                  <td>{{ item.execution_identity_count }}</td>
                  <td>{{ discoveryDateLabel(item.earliest_target_draw_date) }} – {{ discoveryDateLabel(item.latest_target_draw_date) }}</td>
                  <td>
                    <button
                      class="button button--quiet"
                      type="button"
                      :data-testid="`strategy-run-discovery-apply-${item.run_id}-${item.strategy_version}`"
                      @click="applyStrategyRun(item)"
                    >
                      套用 Run×版本
                    </button>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
          <div v-if="strategyRunDiscoveryHasMore" class="filter-actions">
            <button
              class="button"
              type="button"
              data-testid="strategy-run-discovery-load-more"
              @click="loadMoreStrategyRuns"
            >
              載入更多 Run×版本匹配
            </button>
          </div>
        </template>
      </section>
      <K3ComparisonPanel v-if="backfillLotteryType === 'BIG_LOTTO'" />

      <section class="panel replay-backfill-section" aria-labelledby="backfill-query-title">
        <h3 id="backfill-query-title">1. Query conditions</h3>
        <form class="filter-panel" @submit.prevent="queryBackfillPredictions">
          <div class="filter-grid replay-backfill-filters">
            <label>
              <span>Lottery</span>
              <select
                v-model="backfillLotteryType"
                name="lottery_type"
              >
                <option v-for="lotteryType in REPLAY_BACKFILL_LOTTERY_TYPES" :key="lotteryType" :value="lotteryType">
                  {{ lotteryLabel(lotteryType) }}
                </option>
              </select>
            </label>
            <label>
              <span>Replay run ID（留空由策略版本決定）</span>
              <input v-model.lazy.trim="backfillRunId" name="replay_run_id" autocomplete="off" placeholder="Latest run" />
            </label>
            <label>
              <span>Search strategy ID or name</span>
              <input
                v-model="backfillStrategySearch"
                name="strategy_search"
                autocomplete="off"
                placeholder="Search the API strategy list"
              />
            </label>
            <label>
              <span>Strategy ID</span>
              <select v-model="backfillStrategyId" name="strategy_id">
                <option value="">All strategies</option>
                <option v-if="backfillStrategyOptionMissing" :value="backfillStrategyId">
                  {{ backfillStrategyId }} · 由 Run×版本發現選取
                </option>
                <option
                  v-for="option in backfillStrategyQueryOptions"
                  :key="option.strategy_id"
                  :value="option.strategy_id"
                >
                  {{ option.label }}
                </option>
              </select>
            </label>
            <label>
              <span>From date</span>
              <input v-model="backfillFromDate" type="date" name="from_date" />
            </label>
            <label>
              <span>To date</span>
              <input v-model="backfillToDate" type="date" name="to_date" />
            </label>
            <label>
              <span>Replay periods</span>
              <select v-model="backfillPeriod" name="period">
                <option v-for="period in REPLAY_BACKFILL_PERIODS" :key="period" :value="period">
                  {{ period }}
                </option>
              </select>
            </label>
          </div>
          <p v-if="autoRun" class="state-panel" data-testid="strategy-default-run">
            策略版本 {{ autoRun.strategyVersion || '版本未提供' }} 使用 Run
            <code>{{ autoRun.runId }}</code>（{{ defaultRunRuleLabel(autoRun.rule) }}）。
            <span v-if="defaultHistoryCountsState === 'loading'">正在讀取此 Run 的狀態格數。</span>
            <span v-else-if="defaultHistoryCountsState === 'ready' && defaultHistoryCounts">
              評估期數 {{ defaultHistoryCounts.evaluated_target_count }}（至挑選期終點）；
              狀態格數
              {{ Object.entries(defaultHistoryCounts.execution_status_counts)
                .map(([status, count]) => `${status} ${count}`).join('、') || '0' }}。
            </span>
            <span v-else-if="defaultHistoryCountsState === 'error'">狀態格數讀取失敗。</span>
            <span v-else>狀態格數尚未計算。</span>
          </p>
          <p v-if="backfillDateError" class="state-panel state-panel--error" role="alert">
            {{ backfillDateError }}
          </p>
          <div class="filter-actions">
            <button
              class="button"
              type="button"
              :disabled="strategyCatalogState === 'loading' || strategyInventoryState === 'loading'"
              @click="searchBackfillStrategies"
            >
              Search strategies
            </button>
            <button class="button button--primary" type="submit" :disabled="backfillPredictionsState === 'loading'">
              Query history
            </button>
          </div>
          <p class="panel__note" data-testid="backfill-version-selection">
            {{ backfillVersionSelectionLabel }}
          </p>
        </form>
        <div
          v-if="selectedExactRunIdentity && !hasVisibleSelectedExactRunRow"
          class="replay-history-overlay replay-history-overlay--fallback"
          data-testid="selected-run-history-overlay-fallback"
        >
          <button
            class="button button--quiet replay-history-overlay__button"
            type="button"
            data-testid="strategy-history-overlay-query"
            :disabled="selectedExactRunOverlay?.state === 'loading'"
            @click="querySelectedRunHistory"
          >
            {{ selectedExactRunOverlay ? '重新查詢 exact Run×版本歷史' : '查詢 exact Run×版本歷史' }}
          </button>
          <p v-if="!selectedExactRunOverlay" class="replay-backfill-reason">
            已選定 exact Run <code>{{ selectedExactRunIdentity.runId }}</code> · Version <code>{{ selectedExactRunIdentity.strategyVersion }}</code>（策略列目前未顯示於目前分頁，可直接查詢 exact predictions 摘要）
          </p>
          <template v-else>
            <strong>{{ exactRunHistoryStatusLabel(selectedExactRunOverlay.state) }}</strong>
            <p class="replay-backfill-reason">
              exact Run <code>{{ selectedExactRunOverlay.identity.runId }}</code> · Version <code>{{ selectedExactRunOverlay.identity.strategyVersion }}</code>（predictions API · period=ALL）
            </p>
            <template v-if="selectedExactRunOverlay.state === 'ready' || selectedExactRunOverlay.state === 'empty'">
              <p>API total: {{ selectedExactRunOverlay.totalCount !== null ? selectedExactRunOverlay.totalCount.toLocaleString('zh-TW') : 'API未提供' }}</p>
              <p>
                來源標記：{{ selectedExactRunOverlay.sourceHistoryProvenanceStatus ??
                  (selectedExactRunOverlay.state === 'empty' ? 'API未提供（空結果）' : 'API未提供') }}
              </p>
              <p
                v-if="selectedExactRunCatalogRow && exactRunHistoryContradiction(selectedExactRunCatalogRow, selectedExactRunOverlay)"
                class="state-panel state-panel--warning"
                role="status"
                data-testid="strategy-history-contradiction"
              >
                {{ exactRunHistoryContradiction(selectedExactRunCatalogRow, selectedExactRunOverlay) }}
              </p>
              <p
                v-if="selectedExactRunCatalogRow && exactRunUnlistedNote(selectedExactRunCatalogRow, selectedExactRunOverlay)"
                class="replay-backfill-reason"
                data-testid="strategy-history-unlisted-periods"
              >
                {{ exactRunUnlistedNote(selectedExactRunCatalogRow, selectedExactRunOverlay) }}
              </p>
            </template>
            <p
              v-else-if="selectedExactRunOverlay.state === 'error'"
              class="state-panel state-panel--error"
              role="alert"
            >
              錯誤：{{ selectedExactRunOverlay.error }}
            </p>
          </template>
        </div>

        <p v-if="strategyInventoryState === 'error' && strategyCatalog.length" class="state-panel" data-testid="backfill-inventory-fallback">
          正式策略 inventory 暫時無法取得；目前保留顯示 Replay 策略 API 已回傳的身份。
          {{ strategyInventoryError }}
        </p>
        <p v-if="strategyCatalogState === 'error' && strategyInventory.length" class="state-panel" data-testid="backfill-strategy-metadata-error">
          策略補充資料暫時無法取得；正式 inventory 身份仍保留顯示。
          {{ strategyCatalogError }}
        </p>
        <p v-if="strategyIdentityState === 'loading'" class="state-panel" data-testid="backfill-strategies-loading">
          Loading strategies…
        </p>
        <p v-else-if="strategyIdentityState === 'empty'" class="state-panel" data-testid="backfill-strategies-empty">
          策略 inventory 與 Replay 策略 API 均未回傳策略身份。
        </p>
        <div v-else-if="strategyIdentityState === 'error'" class="state-panel state-panel--error" role="alert" data-testid="backfill-strategies-error">
          {{ strategyIdentityError }}
        </div>
        <p v-else-if="strategyIdentityState === 'ready' && !filteredStrategyRows.length" class="state-panel" data-testid="backfill-strategies-no-match">
          No strategies match this search. The loaded strategy identities remain unchanged.
        </p>
        <div v-else-if="strategyIdentityState === 'ready'" class="table-wrap">
          <p
            v-if="strategyCatalogState === 'error' && strategyCatalogError"
            class="state-panel state-panel--error"
            role="alert"
            data-testid="backfill-strategies-pagination-error"
          >
            策略清單分頁或補充資料載入失敗：{{ strategyCatalogError }}
          </p>
          <p class="replay-backfill-reason" data-testid="backfill-catalog-scope">
            策略清單請求範圍：{{ requestedRunId || '不限定 Run（各策略版本用自己的預設 Run）' }}。
            <template v-if="confirmedStrategyCatalogRun">歷史欄位的 API 確認 Run：<code>{{ confirmedStrategyCatalogRun }}</code></template>
            <template v-else>策略清單 API未提供已確認Run欄位。</template>
          </p>
          <table>
            <caption>Strategy identities ({{ visibleStrategyRows.length }} shown / {{ filteredStrategyRows.length }} matching)</caption>
            <thead>
              <tr>
                <th scope="col">Name / ID / version</th>
                <th scope="col">Lottery</th>
                <th scope="col">Lifecycle</th>
                <th scope="col">Data status</th>
                <th scope="col">Available periods</th>
                <th scope="col">Historical records</th>
                <th scope="col">Execution capability</th>
                <th scope="col">Wrapper callable</th>
                <th scope="col">Native Backfill</th>
                <th scope="col">Training status</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="strategy in visibleStrategyRows" :key="strategyIdentityKey(strategy)">
                <td>
                  <strong>{{ strategy.display_name }}</strong><br />
                  <code>{{ strategy.strategy_id }}</code><br />
                  <span>{{ strategy.strategy_version ?? '版本未提供' }}</span>
                  <p class="replay-backfill-reason">
                    {{ strategy.from_inventory ? '身份來源：正式 inventory' : '身份來源：Replay 策略 API' }}
                  </p>
                </td>
                <td>{{ lotteryLabel(strategy.lottery_type) }}</td>
                <td>{{ lifecycleLabel(strategy.lifecycle_status) }}</td>
                <td v-if="strategy.replay_history">
                  <template v-if="strategy.from_inventory && strategy.strategy_id !== HEDGE_K3_STRATEGY_ID && !(['NO_HISTORY', 'CODE_ONLY'].includes(strategy.data_status) && strategy.replay_history.status === 'HAS_HISTORY')">
                    <strong>{{ dataStatusLabel(strategy.data_status) }}</strong>
                    <p class="replay-backfill-reason">Inventory · {{ dataStatusReason(strategy.data_status) }}</p>
                  </template>
                  <strong>{{ replayHistoryLabel(strategy.replay_history.status) }}</strong>
                  <p class="replay-backfill-reason">Replay API · 目前 Run 與版本</p>
                </td>
                <td v-else-if="needsRunHistory(strategy)">本 Run 的歷史狀態待確認</td>
                <td v-else>
                  <strong>{{ dataStatusLabel(strategy.data_status) }}</strong>
                  <p class="replay-backfill-reason">{{ dataStatusReason(strategy.data_status) }}</p>
                </td>
                <td>
                  {{ (strategy.replay_history || !needsRunHistory(strategy)) && strategy.available_target_count !== null
                    ? strategy.available_target_count : strategy.default_run_id ? '尚未計算' : 'API未提供' }}
                  <p v-if="strategy.default_run_rule === 'UNRESOLVED_EXECUTION_LINEAGE'" class="replay-backfill-reason" data-testid="strategy-unresolved-lineage">
                    {{ defaultRunRuleLabel(strategy.default_run_rule) }}
                  </p>
                </td>
                <td>
                  <template v-if="isSelectedExactRunRow(strategy)">
                    <p class="replay-backfill-reason" data-testid="selected-exact-run-primary-count">
                      所選 exact Run×版本 API total：{{ selectedExactRunPrimaryCountLabel(strategy) }}
                    </p>
                    <p class="replay-backfill-reason" data-testid="selected-exact-run-primary-provenance">
                      來源標記（API 回傳樣本）：{{ selectedExactRunPrimaryProvenanceLabel(strategy) }}
                    </p>
                    <p class="replay-backfill-reason" data-testid="selected-exact-run-legacy-count">
                      舊 Inventory／Catalog 次要資訊（非所選 exact Run×版本）：
                      歷史資料 {{ strategy.historical_data_count === null ? 'API未提供' : strategy.historical_data_count }} 筆 /
                      歷史執行 {{ strategy.historical_execution_count === null ? 'API未提供' : strategy.historical_execution_count }} 筆
                      <template v-if="strategy.replay_history">
                        · 策略清單 API 已保存預測 {{ strategy.replay_history.savedPredictionCount === null
                          ? 'API未提供' : strategy.replay_history.savedPredictionCount.toLocaleString('zh-TW') }} 筆
                        <br />執行狀態期數：{{ historyStatusCountsLabel(strategy.replay_history.counts) }}
                      </template>
                    </p>
                  </template>
                  <template v-else-if="strategy.replay_history">
                    {{ strategy.replay_history.savedPredictionCount === null
                      ? 'API未提供' : `已保存預測 ${strategy.replay_history.savedPredictionCount.toLocaleString('zh-TW')} 筆` }}
                    <p class="replay-backfill-reason">執行狀態期數：{{ historyStatusCountsLabel(strategy.replay_history.counts) }}</p>
                  </template>
                  <template v-else-if="needsRunHistory(strategy)">API未提供</template>
                  <template v-else>
                    {{ strategy.historical_data_count === null ? 'API未提供' : strategy.historical_data_count }} /
                    {{ strategy.historical_execution_count === null ? 'API未提供' : strategy.historical_execution_count }}
                  </template>
                  <div
                    v-if="isSelectedExactRunRow(strategy)"
                    class="replay-history-overlay"
                    data-testid="strategy-history-overlay"
                  >
                    <button
                      class="button button--quiet replay-history-overlay__button"
                      type="button"
                      data-testid="strategy-history-overlay-query"
                      :disabled="exactRunHistoryFor(strategy)?.state === 'loading'"
                      @click="querySelectedRunHistory"
                    >
                      {{ exactRunHistoryFor(strategy) ? '重新查詢 exact Run×版本歷史' : '查詢 exact Run×版本歷史' }}
                    </button>
                    <p v-if="!exactRunHistoryFor(strategy)" class="replay-backfill-reason">
                      已選定 exact Run <code>{{ selectedExactRunIdentity?.runId }}</code> · Version <code>{{ selectedExactRunIdentity?.strategyVersion }}</code>（尚未查詢 exact predictions 摘要）
                    </p>
                    <template v-for="overlay in exactRunHistoryItemsFor(strategy)" :key="`${overlay.identity.runId}-${overlay.identity.strategyVersion}`">
                      <strong>{{ exactRunHistoryStatusLabel(overlay.state) }}</strong>
                      <p class="replay-backfill-reason">
                        exact Run <code>{{ overlay.identity.runId }}</code> · Version <code>{{ overlay.identity.strategyVersion }}</code>（predictions API · period=ALL）
                      </p>
                      <template v-if="overlay.state === 'ready' || overlay.state === 'empty'">
                        <p
                          v-if="exactRunHistoryContradiction(strategy, overlay)"
                          class="state-panel state-panel--warning"
                          role="status"
                          data-testid="strategy-history-contradiction"
                        >
                          {{ exactRunHistoryContradiction(strategy, overlay) }}
                        </p>
                        <p
                          v-if="exactRunUnlistedNote(strategy, overlay)"
                          class="replay-backfill-reason"
                          data-testid="strategy-history-unlisted-periods"
                        >
                          {{ exactRunUnlistedNote(strategy, overlay) }}
                        </p>
                      </template>
                      <p
                        v-else-if="overlay.state === 'error'"
                        class="state-panel state-panel--error"
                        role="alert"
                      >
                        錯誤：{{ overlay.error }}
                      </p>
                    </template>
                  </div>
                </td>
                <td>{{ executionCapabilityLabel(strategy.execution_capability) }}</td>
                <td>{{ wrapperCallableLabel(strategy.wrapper_callable) }}</td>
                <td>
                  {{ nativeBackfillLabel(strategy.backfill_native_binding, strategy.backfill_runnable) }}
                  <p v-if="strategy.execution_block_reason" class="replay-backfill-reason">
                    {{ strategy.execution_block_reason }}
                  </p>
                </td>
                <td>{{ trainingStatusLabel(strategy.training_status) }}</td>
              </tr>
            </tbody>
          </table>
          <div v-if="hasMoreStrategyRows" class="filter-actions">
            <button
              class="button"
              type="button"
              :disabled="strategyCatalogState === 'loading'"
              @click="loadMoreBackfillStrategies"
            >
              Load more strategies
            </button>
          </div>
        </div>
        <p
          v-if="strategyIdentityState === 'error' && backfillPredictionsState === 'error' && backfillPredictionHasQueried"
          class="state-panel state-panel--error"
          data-testid="backfill-data-unavailable"
        >
          資料取得失敗：策略清冊與預測服務均無法取得，無法判定策略身份或預測結果。
        </p>
      </section>

      <section class="panel replay-backfill-section" aria-labelledby="backfill-coverage-title">
        <h3 id="backfill-coverage-title">2. Coverage and data status</h3>
        <p v-if="coverageSummaryState === 'loading'" class="state-panel" data-testid="backfill-coverage-summary-loading">
          正在讀取 Run manifest 的預期範圍；尚未查詢完成、失敗、關閉或缺漏格數。
        </p>
        <p v-else-if="coverageSummaryState === 'error'" class="state-panel state-panel--error" role="alert" data-testid="backfill-coverage-summary-error">
          {{ coverageSummaryError }}
        </p>
        <div
          v-else-if="coverageSummaryState === 'ready' && coverageSummary"
          class="state-panel"
          data-testid="backfill-coverage-summary"
        >
          <p data-testid="backfill-coverage-scope">
            覆蓋統計範圍：{{ backfillStrategyId.trim() ? '這個策略' : '整批策略' }}；
            <template v-if="backfillStrategyId.trim()">Strategy ID：<code>{{ backfillStrategyId.trim() }}</code>；</template>
            實際使用 Run：<code>{{ coverageSummary.run_id ?? '尚無可計算的 Run' }}</code>。
          </p>
          <dl v-if="coverageSummary.run_id" class="source-facts replay-backfill-coverage-facts">
            <div><dt>預期策略數</dt><dd>{{ coverageSummary.expected_strategy_count }}</dd></div>
            <div><dt>預期期數</dt><dd>{{ coverageSummary.expected_target_count }}</dd></div>
            <div><dt>預期 cell 總數</dt><dd>{{ coverageSummary.expected_cell_count }}</dd></div>
          </dl>
          <p v-if="(coverageSummary.hidden_after_selection_count ?? 0) > 0" class="replay-backfill-reason">
            另有 {{ coverageSummary.hidden_after_selection_count ?? 0 }} 期不顯示（超過挑選期終點）。
          </p>
        </div>
        <p v-if="coverageState === 'loading'" class="state-panel" data-testid="backfill-coverage-loading">
          正在計算{{ backfillStrategyId.trim() ? '這個策略' : '整批策略' }}的覆蓋統計；
          Run <code>{{ (coverageSummary?.run_id ?? effectiveRunId) || 'API 選取的 Run' }}</code>；
          已等 {{ coverageElapsedSeconds }} 秒。
          <button class="button button--quiet" type="button" @click="cancelCoverageCalculation">
            取消計算
          </button>
        </p>
        <div v-else-if="coverageState === 'error'" class="state-panel state-panel--error" role="alert" data-testid="backfill-coverage-error">
          {{ coverageError }}
          <p data-testid="backfill-coverage-error-not-computed">
            完成、失敗、關閉與缺漏：尚未計算。
          </p>
        </div>
        <p v-else-if="coverageState === 'idle'" class="state-panel" data-testid="backfill-coverage-not-computed">
          完成、失敗、關閉與缺漏：尚未計算。
        </p>
        <div v-if="!backfillStrategyId.trim()" class="filter-actions">
          <button
            class="button button--primary"
            type="button"
            data-testid="backfill-coverage-calculate-all"
            :disabled="coverageSummaryState === 'loading' || coverageState === 'loading' || !coverageSummary?.run_id"
            @click="loadCoverage()"
          >
            計算整批
          </button>
        </div>
        <template v-if="coverageState === 'ready' && coverage">
          <div v-if="coverage.completed_cell_count === 0 && backfillPredictions.length === 0 && backfillPredictionsState !== 'error'" class="state-panel" data-testid="backfill-no-formal-data">
            尚無可查詢的正式Replay資料。
          </div>
          <p v-if="isPartialCoverage" class="state-panel" data-testid="backfill-partial-coverage">
            Partial coverage: some expected cells are missing, failed, or closed. Counts below come
            from the coverage API.
          </p>
          <dl class="source-facts replay-backfill-coverage-facts" data-testid="backfill-coverage-counts">
            <div>
              <dt title="Expected strategy count minus the strategy IDs returned by the coverage API as missing">Completed strategies</dt>
              <dd>{{ Math.max(0, coverage.expected_strategy_count - coverage.missing_strategy_ids.length) }} / {{ coverage.expected_strategy_count }}</dd>
            </div>
            <div>
              <dt>Completed replay cells（已完成 cell 數）</dt>
              <dd>{{ coverage.completed_cell_count }} / {{ coverage.expected_cell_count }} <span class="replay-backfill-reason">（cell 計數為策略 × 期數組合）</span></dd>
            </div>
            <div>
              <dt>Expected draw periods（預期期數）</dt>
              <dd>{{ coverage.expected_target_count }} <span class="replay-backfill-reason">（預期期數，非實際已有資料期數）</span></dd>
            </div>
            <div><dt>預期 cell 總數</dt><dd>{{ coverage.expected_cell_count }}</dd></div>
            <div><dt>Missing cells</dt><dd>{{ Math.max(0, coverage.expected_cell_count - coverage.completed_cell_count - coverage.failed_cell_count - coverage.closed_cell_count) }}</dd></div>
            <div><dt>Failed cells</dt><dd>{{ coverage.failed_cell_count }}</dd></div>
            <div><dt>Closed cells</dt><dd>{{ coverage.closed_cell_count }}</dd></div>
            <div><dt>Complete coverage</dt><dd>{{ coverage.complete_coverage_percent.toFixed(1) }}%</dd></div>
            <div><dt>Coverage run</dt><dd><code>{{ coverage.run_id ?? '尚無回放' }}</code></dd></div>
          </dl>
          <p class="replay-backfill-reason" data-testid="backfill-coverage-version-scope">
            Coverage 目前依{{ backfillStrategyId.trim() ? '這個策略 ID' : '整批策略' }}與此 Run 計算；
            不會因 Strategy version 篩選而變成版本專屬 coverage。
          </p>
          <p v-if="coverage.missing_strategy_ids.length" class="replay-backfill-reason">
            Missing strategy IDs: {{ coverage.missing_strategy_ids.join(', ') }}
          </p>
        </template>
        <p class="state-panel" data-testid="backfill-query-status">
          Last query status:
          <strong>{{ backfillPredictionsState === 'idle' ? (backfillPredictionHasQueried ? 'idle' : 'not queried') : backfillPredictionsState }}</strong>
          <span v-if="backfillPredictionRunId"> · run {{ backfillPredictionRunId }}</span>
        </p>
      </section>

      <section class="panel replay-backfill-section" aria-labelledby="backfill-results-title">
        <h3 id="backfill-results-title">3. Historical prediction list</h3>
        <HedgeK3Summary
          v-if="hedgeK3Version && backfillPredictionRunId"
          :run-id="backfillPredictionRunId"
          :strategy-version="hedgeK3Version"
        />
        <p
          v-else-if="backfillPredictionsState === 'ready' && backfillStrategyId.trim() === HEDGE_K3_STRATEGY_ID"
          class="state-panel"
        >
          請套用單一 Run×版本，以查看 K3 Hedge 成功旗標。
        </p>
        <div v-if="uniformReferenceState === 'loading'" class="state-panel">正在計算統一八獎級研究參考…</div>
        <div v-else-if="uniformReferenceState === 'error'" class="state-panel state-panel--error" role="alert">{{ uniformReferenceError }}</div>
        <section v-else-if="uniformReferenceState === 'ready' && uniformReference" aria-label="統一八獎級研究參考" data-testid="uniform-eight-summary">
          <h4>統一八獎級研究參考</h4>
          <p>以同一八獎級回看模擬票，與既有歷史規則結果分開；歷史規則來源仍須核實，不代表實際中獎、收益或未來表現。</p>
          <ul>
            <li v-for="group in uniformReference.groups" :key="`${group.strategy_version}-${group.ticket_count}`">
              版本 {{ group.strategy_version }} · K={{ group.ticket_count ?? 'UNKNOWN' }}：
              {{ group.successes }}／{{ group.scorable_draws }} 期 ·
              {{ group.success_rate_percent === null ? 'UNKNOWN' : `${group.success_rate_percent.toFixed(2)}%` }}；
              無法評分 {{ group.unknown_draws }} 期；來源未驗證 {{ group.unknown_provenance_draws }} 期。
              <template v-if="group.baseline_success_rate_percent !== null && group.difference_from_baseline_pp !== null">
                公平隨機開獎理論基準 {{ group.baseline_success_rate_percent.toFixed(2) }}%；
                差 {{ group.difference_from_baseline_pp >= 0 ? '+' : '' }}{{ group.difference_from_baseline_pp.toFixed(2) }} 個百分點。
              </template>
              <template v-else>理論基準 UNKNOWN。</template>
            </li>
          </ul>
        </section>
        <div v-if="mainThreeState === 'loading'" class="state-panel">正在計算主號三中研究結果…</div>
        <div v-else-if="mainThreeState === 'error'" class="state-panel state-panel--error" role="alert">{{ mainThreeError }}</div>
        <section v-else-if="mainThreeState === 'ready' && mainThreeSummary" aria-label="主號三中研究結果" data-testid="main-three-summary">
          <h4>主號三中研究結果</h4>
          <p>同一期三張票至少一張主號命中三個；與八獎級結果分開計算。</p>
          <ul>
            <li v-for="group in mainThreeSummary.groups" :key="`${group.strategy_version}-${group.dataset_identity}-${group.execution_version}-${group.scorer_version}`">
              版本 {{ group.strategy_version }} · 執行 <code>{{ group.execution_version }}</code> · 來源 <code>{{ group.dataset_identity }}</code> ·
              計分 {{ group.scorer_version ?? 'UNKNOWN' }}：{{ group.successes }}／{{ group.eligible_draws }} 期 ·
              {{ group.success_rate_percent === null ? 'UNKNOWN' : `${group.success_rate_percent.toFixed(2)}%` }}；
              無法評分 {{ group.unknown_draws }} 期；來源未驗證 {{ group.unknown_provenance_draws }} 期。
              <template v-if="group.baseline_success_rate_percent !== null && group.difference_from_baseline_pp !== null">
                固定票組公平隨機基準 {{ group.baseline_success_rate_percent.toFixed(2) }}%；
                差 {{ group.difference_from_baseline_pp >= 0 ? '+' : '' }}{{ group.difference_from_baseline_pp.toFixed(2) }} 個百分點。
              </template>
              <template v-else>基準 UNKNOWN。</template>
            </li>
          </ul>
        </section>
        <p v-if="backfillPredictionsState === 'idle' && !backfillPredictionHasQueried" class="state-panel" data-testid="backfill-predictions-not-queried">
          尚未執行預測查詢。請設定條件後點擊「Query history」。
        </p>
        <p v-else-if="backfillPredictionsState === 'loading'" class="state-panel" data-testid="backfill-predictions-loading">
          Loading replay results…
        </p>
        <div v-else-if="backfillPredictionsState === 'error'" class="state-panel state-panel--error" role="alert" data-testid="backfill-predictions-error">
          {{ backfillPredictionsError }}
        </div>
        <div v-else-if="backfillPredictionsState === 'empty'" class="state-panel" data-testid="backfill-predictions-empty">
          {{ coverage?.completed_cell_count === 0 ? '尚無可查詢的正式Replay資料。' : '' }}目前Run／篩選條件沒有符合結果（No replay records match the selected filters.）。本次僅查詢目前指定的 Run 範圍（{{ backfillPredictionRunId ? ('Run: ' + backfillPredictionRunId) : '最新 Run' }}），尚未查詢其他Run，不代表其他Run沒有資料。
        </div>
        <p v-if="replaySelectionEnd !== null" class="page-intro" data-testid="replay-selection-end-note">
          挑選期終點：{{ replaySelectionEnd }}；另有 {{ replayHiddenAfterSelection }} 期不顯示。
        </p>
        <div v-if="backfillPredictions.length" class="table-wrap">
          <table>
            <caption>Per-draw replay predictions — {{ backfillPredictionTotal }} total</caption>
            <thead>
              <tr>
                <th scope="col">Lottery</th>
                <th scope="col">Draw</th>
                <th scope="col">Date</th>
                <th scope="col">Strategy</th>
                <th scope="col">Original predictions</th>
                <th scope="col">開獎主號（來源見明細）</th>
                <th scope="col">{{ actualSpecialLabel(backfillLotteryType) }}</th>
                <th scope="col">Ticket hits</th>
                <th scope="col">既有歷史規則結果（來源待核）</th>
                <th v-if="backfillLotteryType === 'BIG_LOTTO'" scope="col">統一八獎級研究參考</th>
                <th v-if="backfillLotteryType === 'BIG_LOTTO'" scope="col">主號三中研究事件</th>
                <th scope="col">Strategy data status</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="(item, itemIndex) in backfillPredictions"
                :key="predictionIdentityKey(item) ?? `unidentified-${itemIndex}`"
                :data-testid="predictionRowTestId(item, itemIndex)"
              >
                <td>{{ lotteryLabel(item.lottery_type) }}</td>
                <td>{{ item.target_draw_number }}</td>
                <td>{{ item.target_draw_date }}</td>
                <td>
                  <strong>{{ strategyDisplayName(item) }}</strong><br />
                  <code>{{ item.strategy_id }}</code><br />
                  <span>{{ item.strategy_version }}</span><br />
                    <span data-testid="prediction-execution-identity">
                    Execution <code>{{ item.execution_version ?? '未提供' }}</code> · Dataset <code>{{ item.dataset_identity ?? '未提供' }}</code>
                  </span><br />
                  <span>生命週期：{{ item.lifecycle_status ?? 'API未提供' }}</span>
                </td>
                <td>
                  <ul v-if="item.predicted_tickets.length" class="replay-backfill-ticket-list">
                    <li
                      v-for="(ticket, ticketIndex) in item.predicted_tickets"
                      :key="ticket.ticket_position ?? ticketIndex"
                    >
                      #{{ ticket.ticket_position }} · {{ showNumbers(ticket.main_numbers) }}<template v-if="ticket.special_numbers.length"> + {{ showNumbers(ticket.special_numbers) }}</template>
                    </li>
                  </ul>
                  <span v-else>API returned no ticket rows</span>
                </td>
                <td>{{ showNumbers(item.actual_main_numbers) }}</td>
                <td>{{ item.actual_special_numbers.length ? showNumbers(item.actual_special_numbers) : '不適用' }}</td>
                <td>
                  <div>
                    Best main hits: {{ bestMainHitsLabel(item) }}
                    <span class="replay-score-trust-status" :data-testid="`score-trust-${item.target_draw_number}-${item.strategy_id}`">
                      {{ scoreTrustLabel(item) }}
                    </span>
                  </div>
                  <details v-if="item.predicted_tickets.length">
                    <summary>Per-ticket detail ({{ item.predicted_tickets.length }})</summary>
                    <table>
                      <thead><tr><th>Position</th><th>Main numbers</th><th>Special / second zone</th><th>Main hits</th><th>Special hit</th><th>Prize tier</th></tr></thead>
                      <tbody>
                        <tr v-for="(ticket, ticketIndex) in item.predicted_tickets" :key="`detail-${ticket.ticket_position}`">
                          <td>{{ ticket.ticket_position }}</td>
                          <td>{{ showNumbers(ticket.main_numbers) }}</td>
                          <td>{{ ticket.special_numbers.length ? showNumbers(ticket.special_numbers) : '不適用' }}</td>
                          <td>{{ ticketMainHitsLabel(item, ticketIndex) }}</td>
                          <td>{{ specialHitLabel(item, ticket.special_hit) }}</td>
                          <td>{{ prizeTierLabel(item, ticket.prize_tier) }}</td>
                        </tr>
                      </tbody>
                    </table>
                  </details>
                  <details>
                    <summary>Training and provenance</summary>
                    <p>{{ trainingStatusLabel(item.training.training_status) }}</p>
                    <dl>
                      <div><dt>Model version</dt><dd>{{ item.training.model_version ?? 'API未提供' }}</dd></div>
                      <div><dt>Training cutoff</dt><dd>{{ item.training.training_cutoff ?? 'API未提供' }}</dd></div>
                      <div><dt>Training artifact</dt><dd><code>{{ item.training.training_artifact_id ?? 'API未提供' }}</code></dd></div>
                      <div><dt>Prediction status</dt><dd>{{ item.prediction_status }}</dd></div>
                      <div><dt>Source history provenance</dt><dd>{{ item.source_history_provenance_status ?? 'API未提供' }}</dd></div>
                      <div><dt>組合唯一性</dt><dd>{{ item.research_portfolio_qualification?.status ?? 'UNKNOWN' }}</dd></div>
                      <div><dt>匯入資格</dt><dd>{{ item.research_portfolio_qualification?.import_qualification ?? 'UNKNOWN' }}</dd></div>
                      <div><dt>Prediction cutoff</dt><dd>{{ predictionCutoffLabel(item) }}</dd></div>
                      <div><dt>Cutoff draw</dt><dd>{{ item.prediction_cutoff?.draw_number ?? 'API未提供' }} / {{ item.prediction_cutoff?.draw_date ?? 'API未提供' }}</dd></div>
                      <div><dt>Cutoff history count</dt><dd>{{ item.prediction_cutoff?.history_draw_count ?? 'API未提供' }}</dd></div>
                      <div><dt>Cutoff source identity</dt><dd>{{ item.prediction_cutoff?.source_identity ?? 'API未提供' }}</dd></div>
                      <div><dt>Source kind</dt><dd>{{ item.source_kind }}</dd></div>
                    </dl>
                  </details>
                </td>
                <td>{{ portfolioAnyPrizeLabel(item.portfolio_any_prize, item) }}</td>
                <td v-if="backfillLotteryType === 'BIG_LOTTO'">{{ item.uniform_eight_reference?.status === 'SCORABLE' ? (item.uniform_eight_reference.any_prize ? '符合' : '未符合') : 'UNKNOWN' }}</td>
                <td v-if="backfillLotteryType === 'BIG_LOTTO'" data-testid="main-three-outcome">{{ item.research_main_three?.status === 'SCORABLE' ? (item.research_main_three.success ? '符合' : '未符合') : 'UNKNOWN' }}</td>
                <td>
                  <strong>{{ dataStatusLabel(item.data_status) }}</strong>
                  <p class="replay-backfill-reason">{{ dataStatusReason(item.data_status) }}</p>
                </td>
              </tr>
            </tbody>
          </table>
          <div class="filter-actions">
            <span>Showing {{ backfillPredictions.length }} / {{ backfillPredictionTotal }}</span>
            <button
              v-if="backfillPredictionCursor"
              class="button"
              type="button"
              :disabled="backfillPredictionsState === 'loading'"
              @click="loadMoreBackfillPredictions"
            >
              Load more
            </button>
          </div>
        </div>
      </section>
      <ReplayPairComparison v-if="backfillLotteryType === 'BIG_LOTTO'" />
      <ReplayCoverageScan :lottery-type="backfillLotteryType" :available-strategies="strategyRows" />
    </section>
  </section>
</template>

<style scoped>
.replay-backfill-section {
  margin-top: 22px;
  padding: 18px;
}

.replay-backfill-section h3 {
  margin-top: 0;
}

.replay-backfill-filters {
  grid-template-columns: repeat(auto-fit, minmax(190px, 1fr));
}

.replay-backfill-reason {
  margin: 5px 0 0;
  color: var(--muted);
  font-size: 0.9em;
}

.replay-backfill-ticket-list {
  margin: 0;
  padding-left: 18px;
  min-width: 150px;
}

.replay-backfill-coverage-facts {
  grid-template-columns: repeat(auto-fit, minmax(145px, 1fr));
}

.replay-backfill-section details {
  margin-top: 8px;
}

.replay-backfill-section details table {
  margin-top: 8px;
}

.replay-history-overlay {
  margin-top: 8px;
  padding-top: 8px;
  border-top: 1px dashed var(--line);
}

.replay-history-overlay--fallback {
  padding: 10px 12px;
  border: 1px dashed var(--line);
  border-radius: 6px;
}

.replay-history-overlay__button {
  margin-bottom: 6px;
}
</style>
