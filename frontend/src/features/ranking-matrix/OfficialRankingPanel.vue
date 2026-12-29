<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import {
  fetchOfficialRanking,
  fetchPreviousOfficialRanking,
  getOfficialRankingStatus,
  CANONICAL_TICKET_COUNTS,
  type OfficialRankingFamilyVerdict,
  type OfficialRankingRow,
  type OfficialRankingResponse,
  type OfficialRankingRunDiagnostic,
  type LotteryType,
  type RankingWindow,
} from '../../api/rankingMatrix'
import { queryLayoutDecisionTable } from '../../api/layoutWinProbability'
import { renderBestTest, renderFamilyVerdict } from './familyVerdictText'
import { buildReplayHistoryHref } from '../replay-history/replayHistoryLink'
import {
  calculateLayoutUpgrade,
  calculateLuckLine,
  expectedExpectationLossByPredictiveLeader,
  sortByExactExpectation,
  withinGroupOnlyWarningRows,
  type LuckLine,
} from './rankingComparison'
import {
  buildSameTicketAliasIndex,
  sameTicketRowIdentity,
  type SameTicketAliasEvidence,
  type SameTicketAliasMember,
} from './sameTicketAliases'

const LOTTERY_VALUES: LotteryType[] = ['BIG_LOTTO', 'POWER_LOTTO', 'DAILY_539']
const WINDOW_VALUES: RankingWindow[] = ['FULL', 'RECENT_750', 'RECENT_300', 'RECENT_50']
const SHORT_HISTORY_THRESHOLD = 0.9
const params = new URLSearchParams(window.location.search)
const lottery = ref<LotteryType>(LOTTERY_VALUES.includes(params.get('lottery') as LotteryType) ? params.get('lottery') as LotteryType : 'BIG_LOTTO')
const windowSize = ref<RankingWindow>(WINDOW_VALUES.includes(params.get('window') as RankingWindow) ? params.get('window') as RankingWindow : 'RECENT_300')
const initialTicketFilter = params.get('tickets') ?? 'ALL'
const ticketFilter = ref(initialTicketFilter === 'ALL' || /^[1-9]\d*$/.test(initialTicketFilter) ? initialTicketFilter : 'ALL')
const parameterSourceFilter = ref<'ALL' | 'CONFIRMED_NO_FUTURE'>('ALL')
const showOnlyNoSourceDifference = ref(false)
const search = ref('')
const sortBy = ref<'default' | 'rate' | 'predictive_gain' | 'exact_expectation' | 'evaluated'>('default')
const showReplacedOriginals = ref(true)
const showRepresentedRuns = ref(false)
const rankingPanel = ref<HTMLElement | null>(null)
const NOT_CHECKED_SOURCE_PARITY: OfficialRankingRow['source_parity'] = {
  conclusion: 'NOT_CHECKED',
  compared_periods: null,
  different_periods: null,
  repaired_strategy_id: null,
  repaired_strategy_enabled: null,
}
const rows = ref<OfficialRankingRow[]>([])
const runDiagnostics = ref<OfficialRankingRunDiagnostic[]>([])
const familyVerdict = ref<OfficialRankingFamilyVerdict | null>(null)
const eligibilitySummary = ref<OfficialRankingResponse['eligibility_summary'] | null>(null)
const parameterSourceSummary = ref<OfficialRankingResponse['parameter_source_summary'] | null>(null)
const error = ref('')
const loading = ref(false)
const exclusionWarning = ref('')
const loadedAt = ref('')
const elapsedSeconds = ref(0)
const rankingStatus = ref<'idle' | 'queued' | 'computing' | 'unavailable'>('idle')
const showingPreviousResult = ref(false)
const rankingCache = new Map<string, { result: OfficialRankingResponse; loadedAt: string }>()
const exclusionWarnings = new Map<string, string>()
let elapsedTimer: ReturnType<typeof setInterval> | undefined
let selectionInitialized = false
const layoutProbabilities = ref<Map<number, number | null>>(new Map())
const layoutLoading = ref(true)
const layoutLoadError = ref(false)
const layoutTableCache = new Map<LotteryType, Map<number, number | null>>()
let generation = 0
let rankingController: AbortController | undefined
let layoutGeneration = 0
function displayRowsOf(result: OfficialRankingResponse): OfficialRankingRow[] {
  const futureUnranked = (result.excluded_items ?? []).filter(
    (row) => row.ranking_exclusion_reason === 'CONFIRMED_FUTURE_PARAMETERS',
  )
  return [...result.items, ...futureUnranked]
}
async function loadRanking(force = false, resetTicket = false): Promise<void> {
  if (resetTicket && selectionInitialized) {
    ticketFilter.value = 'ALL'
    parameterSourceFilter.value = 'ALL'
  }
  selectionInitialized = true
  const selectedLottery = lottery.value
  const selectedWindow = windowSize.value
  const cacheKey = `${selectedLottery}/${selectedWindow}`
  const current = ++generation
  rankingController?.abort()
  const controller = new AbortController()
  rankingController = controller
  const cached = rankingCache.get(cacheKey)
  exclusionWarning.value = exclusionWarnings.get(cacheKey) ?? ''
  if (!force && cached) {
    if (elapsedTimer !== undefined) clearInterval(elapsedTimer)
    elapsedTimer = undefined
    rows.value = displayRowsOf(cached.result)
    runDiagnostics.value = cached.result.run_diagnostics ?? []
    familyVerdict.value = cached.result.family_verdict ?? null
    eligibilitySummary.value = cached.result.eligibility_summary
    parameterSourceSummary.value = cached.result.parameter_source_summary
    loadedAt.value = cached.loadedAt
    loading.value = false
    error.value = ''
    return
  }
  loading.value = true
  showingPreviousResult.value = rows.value.length > 0
  elapsedSeconds.value = 0
  if (elapsedTimer !== undefined) clearInterval(elapsedTimer)
  rankingStatus.value = 'queued'
  elapsedTimer = setInterval(() => {
    if (current !== generation) return
    elapsedSeconds.value += 1
    void getOfficialRankingStatus(selectedLottery, selectedWindow).then((status) => {
      if (current === generation) rankingStatus.value = status
    })
  }, 1000)
  error.value = ''
  try {
    const previous = await fetchPreviousOfficialRanking(selectedLottery, selectedWindow, controller.signal)
    if (current !== generation || controller.signal.aborted) return
    if (current === generation && previous) {
      const loaded = previous.generatedAt ? new Date(previous.generatedAt).toLocaleString() : '時間未知'
      showingPreviousResult.value = true
      rows.value = displayRowsOf(previous.result)
      runDiagnostics.value = previous.result.run_diagnostics ?? []
      familyVerdict.value = previous.result.family_verdict ?? null
      eligibilitySummary.value = previous.result.eligibility_summary
      parameterSourceSummary.value = previous.result.parameter_source_summary
      loadedAt.value = loaded
    }
    const result = await fetchOfficialRanking(selectedLottery, selectedWindow, (reason) => {
      const selectionChanged = `${lottery.value}/${windowSize.value}` !== cacheKey
      if (current === generation || selectionChanged) exclusionWarnings.set(cacheKey, reason)
      if (current === generation && !selectionChanged) exclusionWarning.value = reason
    }, controller.signal)
    if (current === generation) {
      const loaded = new Date().toLocaleTimeString()
      rankingCache.set(cacheKey, { result, loadedAt: loaded })
      showingPreviousResult.value = false
      const combinedRows = displayRowsOf(result)
      if (ticketFilter.value !== 'ALL'
        && !CANONICAL_TICKET_COUNTS.includes(Number(ticketFilter.value) as (typeof CANONICAL_TICKET_COUNTS)[number])
        && !combinedRows.some((row) => String(row.ticket_count) === ticketFilter.value)) ticketFilter.value = 'ALL'
      rows.value = combinedRows
      runDiagnostics.value = result.run_diagnostics ?? []
      familyVerdict.value = result.family_verdict ?? null
      eligibilitySummary.value = result.eligibility_summary
      parameterSourceSummary.value = result.parameter_source_summary
      loadedAt.value = loaded
    }
  } catch (e) {
    if (current === generation && !controller.signal.aborted) {
      error.value = e instanceof Error ? e.message : '排行計算無法完成'
      showingPreviousResult.value = false
      rows.value = []
      runDiagnostics.value = []
      familyVerdict.value = null
      eligibilitySummary.value = null
      parameterSourceSummary.value = null
    }
  } finally {
    if (current === generation) {
      loading.value = false
      rankingStatus.value = 'idle'
      if (elapsedTimer !== undefined) clearInterval(elapsedTimer)
      elapsedTimer = undefined
    }
  }
}
watch([lottery, windowSize], () => { void loadRanking(false, true) }, { immediate: true })
function refreshRanking(): void {
  const cacheKey = `${lottery.value}/${windowSize.value}`
  exclusionWarnings.delete(cacheKey)
  void loadRanking(true)
}
function updateUrl(): void {
  const next = new URL(window.location.href)
  next.searchParams.set('lottery', lottery.value)
  next.searchParams.set('window', windowSize.value)
  if (ticketFilter.value === 'ALL') next.searchParams.delete('tickets')
  else next.searchParams.set('tickets', ticketFilter.value)
  window.history.replaceState(window.history.state, '', `${next.pathname}${next.search}${next.hash}`)
}
watch([lottery, windowSize, ticketFilter], updateUrl, { immediate: true })
onBeforeUnmount(() => { rankingController?.abort(); rankingController = undefined; if (elapsedTimer !== undefined) clearInterval(elapsedTimer); elapsedTimer = undefined })
watch(lottery, async (selectedLottery) => {
  const current = ++layoutGeneration
  layoutLoading.value = true
  layoutLoadError.value = false
  const cached = layoutTableCache.get(selectedLottery)
  if (cached !== undefined) {
    layoutProbabilities.value = cached
    layoutLoading.value = false
    return
  }
  try {
    const table = await queryLayoutDecisionTable(selectedLottery)
    if (current === layoutGeneration) {
      const probabilities = new Map(table.rows.map((row) => [row.ticket_count, row.best_known_value] as const))
      layoutTableCache.set(selectedLottery, probabilities)
      layoutProbabilities.value = probabilities
    }
  } catch {
    if (current === layoutGeneration) layoutLoadError.value = true
  } finally {
    if (current === layoutGeneration) layoutLoading.value = false
  }
}, { immediate: true })
const ticketCounts = computed(() => [...new Set([...CANONICAL_TICKET_COUNTS, ...rows.value.flatMap(row => row.ticket_count === null ? [] : [row.ticket_count])])].sort((a, b) => a - b))
const replacedOriginalCount = computed(() => rows.value.filter(row => row.structural_variant_id).length)
const representedRunCount = computed(() => rows.value.filter(row => row.represented_by_run_id).length)
function sourceParityOf(row: OfficialRankingRow): OfficialRankingRow['source_parity'] {
  return row.source_parity ?? NOT_CHECKED_SOURCE_PARITY
}
// Ticket count, then the larger comparison groups, then the server's order inside each group.
const matchedRows = computed(() => rows.value.filter(row =>
  (ticketFilter.value === 'ALL' || String(row.ticket_count) === ticketFilter.value)
  && (parameterSourceFilter.value === 'ALL' || row.parameter_lookahead_status === 'CONFIRMED_NO_FUTURE')
  && (!showOnlyNoSourceDifference.value || sourceParityOf(row).conclusion !== 'DIFFERENT')
  && (showReplacedOriginals.value || !row.structural_variant_id)
  && (showRepresentedRuns.value || !row.represented_by_run_id)
  && `${row.strategy_name} ${row.strategy_id}`.toLocaleLowerCase().includes(search.value.trim().toLocaleLowerCase())))
const sameTicketAliasIndex = computed(() => buildSameTicketAliasIndex(rows.value, {
  lottery: lottery.value,
  window: windowSize.value,
}))
const visibleSameTicketGroups = computed(() => {
  const visibleIdentities = new Set(matchedRows.value.map(sameTicketRowIdentity))
  const groups = new Map<string, {
    members: SameTicketAliasMember[]
    hiddenCount: number
  }>()
  for (const row of matchedRows.value) {
    const identity = sameTicketRowIdentity(row)
    const evidence = sameTicketAliasIndex.value.get(identity)
    if (evidence?.kind !== 'verified' || groups.has(evidence.groupKey)) continue
    const members = evidence.members.filter((member) => visibleIdentities.has(member.identity))
    groups.set(evidence.groupKey, {
      members,
      hiddenCount: evidence.members.length - members.length,
    })
  }
  return groups
})
const expandedSameTicketGroups = ref<Set<string>>(new Set())
watch([lottery, windowSize], () => { expandedSameTicketGroups.value = new Set() })
const defaultSortedRows = computed(() => matchedRows.value.slice().sort((a, b) =>
  (a.ticket_count ?? Number.MAX_SAFE_INTEGER) - (b.ticket_count ?? Number.MAX_SAFE_INTEGER)
  || Number(!a.comparison_group_id) - Number(!b.comparison_group_id)
  || (b.comparison_group_size ?? 0) - (a.comparison_group_size ?? 0)
  || (a.comparison_group_id ?? '').localeCompare(b.comparison_group_id ?? '')
  || (a.comparison_rank ?? Number.MAX_SAFE_INTEGER) - (b.comparison_rank ?? Number.MAX_SAFE_INTEGER)
  || (a.rank ?? Number.MAX_SAFE_INTEGER) - (b.rank ?? Number.MAX_SAFE_INTEGER)
  || a.strategy_id.localeCompare(b.strategy_id)))
const visibleRows = computed(() => {
  if (sortBy.value === 'default') return defaultSortedRows.value
  if (sortBy.value === 'exact_expectation') return sortByExactExpectation(matchedRows.value)
  const value = (row: OfficialRankingRow): number | null => sortBy.value === 'rate'
    ? row.rate : sortBy.value === 'predictive_gain' ? row.predictive_gain : row.evaluated
  return defaultSortedRows.value.slice().sort((a, b) => {
    const av = value(a); const bv = value(b)
    if (av === null && bv === null) return 0
    if (av === null) return 1
    if (bv === null) return -1
    return bv - av
  })
})
const predictiveGainPassed = computed(() => {
  return (familyVerdict.value?.holm_significant ?? 0) > 0
})
const predictiveGainWarning = computed(() => {
  if (sortBy.value !== 'predictive_gain' || loading.value || error.value) return ''
  const loss = expectedExpectationLossByPredictiveLeader(matchedRows.value)
  const status = predictiveGainPassed.value ? '有策略通過檢定' : '目前沒有策略通過預測力檢定'
  if (loss.maximumLoss === null) return `${status}；目前畫面沒有足夠的完整資料計算各組最大差距。`
  const incomplete = loss.incompleteGroupCount > 0 ? `，另有 ${loss.incompleteGroupCount} 組資料不完整` : ''
  return `${status}；照預測增益挑選時，畫面上各比較組第一名比同組最高精確期望最多少 ${(loss.maximumLoss * 100).toFixed(2)} 個百分點${incomplete}。`
})
const fullWindowMax = computed(() => rows.value.reduce((max, row) => Math.max(max, row.evaluated), 0))
const shortHistoryRows = computed(() => windowSize.value === 'FULL'
  ? visibleRows.value.filter(row => row.evaluated < fullWindowMax.value * SHORT_HISTORY_THRESHOLD)
  : [])
const allShortHistoryCount = computed(() => windowSize.value === 'FULL'
  ? rows.value.filter(row => row.evaluated < fullWindowMax.value * SHORT_HISTORY_THRESHOLD).length
  : 0)
function isShortHistory(row: OfficialRankingRow): boolean {
  return windowSize.value === 'FULL' && row.evaluated < fullWindowMax.value * SHORT_HISTORY_THRESHOLD
}
const rankingScopeCellStyle = { whiteSpace: 'nowrap', overflowWrap: 'normal' } as const
function rankingCellText(row: OfficialRankingRow): string {
  if (row.ranking_exclusion_reason === 'CONFIRMED_FUTURE_PARAMETERS') {
    return '不列名次：參數確認用到未來資料'
  }
  const size = row.comparison_group_size ?? null
  const rank = row.comparison_rank ?? null
  if (rank !== null && size !== null) return `第 ${rank} 名／共 ${size} 個`
  if (size === 1 || row.comparison_note === 'DRAW_EVIDENCE_UNVERIFIED') return '無法比較'
  return row.rank === null || row.rank === undefined ? '未排名' : '無比較資料'
}
function replayHistoryHref(row: OfficialRankingRow): string {
  const parity = sourceParityOf(row)
  return buildReplayHistoryHref(window.location.href, {
    lotteryType: lottery.value,
    strategyId: row.strategy_id,
    strategyVersion: row.strategy_version,
    runId: row.run_id,
    sourceParity: {
      conclusion: parity.conclusion,
      comparedPeriods: parity.compared_periods,
      differentPeriods: parity.different_periods,
      repairedStrategyId: parity.repaired_strategy_id,
      repairedStrategyEnabled: parity.repaired_strategy_enabled,
    },
  })
}
function sourceParityText(row: OfficialRankingRow): string {
  const parity = sourceParityOf(row)
  const periods = parity.compared_periods === null ? '' : `（比較 ${parity.compared_periods} 期）`
  switch (parity.conclusion) {
    case 'DIFFERENT':
      return `和原始程式不同票：${parity.different_periods ?? '未知'} 期${periods}`
    case 'SAME':
      return `原始程式出票相同：0 期不同${periods}`
    case 'TIE_ONLY':
      return `只有平手處理不同${periods}`
    case 'UNSEEDED':
      return `原始程式未固定隨機種子${periods}`
    case 'UNRESOLVED':
      return `原始程式對票尚未定論${periods}`
    case 'NO_ORIGINAL':
      return '沒有原始程式（專案研究策略）'
    case 'NOT_CHECKED':
      return '尚未核對'
    case 'UNAVAILABLE':
      return '無法取得核對結果'
  }
}
function hasRepairedRankingRow(strategyId: string): boolean {
  return rows.value.some(row => row.strategy_id === strategyId)
}
async function jumpToRepairedStrategy(strategyId: string): Promise<void> {
  ticketFilter.value = 'ALL'
  parameterSourceFilter.value = 'ALL'
  search.value = ''
  sortBy.value = 'default'
  showOnlyNoSourceDifference.value = false
  showReplacedOriginals.value = true
  showRepresentedRuns.value = true
  await nextTick()
  const row = Array.from(rankingPanel.value?.querySelectorAll<HTMLElement>('[data-ranking-row]') ?? [])
    .find((candidate) => candidate.dataset.strategyId === strategyId)
  row?.scrollIntoView({ behavior: 'smooth', block: 'center' })
  row?.focus({ preventScroll: true })
}
const sourceParitySummary = computed(() => {
  const identities = new Map<string, OfficialRankingRow['source_parity']['conclusion']>()
  for (const row of rows.value) {
    const key = `${row.strategy_id}\u0000${row.strategy_version}`
    if (!identities.has(key)) identities.set(key, sourceParityOf(row).conclusion)
  }
  const conclusions = [...identities.values()]
  return {
    total: identities.size,
    different: conclusions.filter((conclusion) => conclusion === 'DIFFERENT').length,
    noOriginal: conclusions.filter((conclusion) => conclusion === 'NO_ORIGINAL').length,
    unchecked: conclusions.filter((conclusion) => conclusion === 'NOT_CHECKED').length,
    unavailable: conclusions.filter((conclusion) => conclusion === 'UNAVAILABLE').length,
  }
})
function comparisonNoteText(row: OfficialRankingRow): string {
  switch (row.comparison_note) {
    case 'SINGLE_ROW_GROUP': return '組內只有一列'
    case 'DUPLICATE_STRATEGY': return '同策略有多列，為避免重複計算未比較'
    case 'DRAW_EVIDENCE_MISMATCH': return '同注數同期別另有開獎依據不同的列，未併組'
    case 'DRAW_EVIDENCE_UNVERIFIED': return '開獎依據無法確認，未併組'
    case 'TICKET_EVIDENCE_UNVERIFIED': return '票面依據無法確認，未併組'
    default: return ''
  }
}
function sameTicketEvidence(row: OfficialRankingRow): SameTicketAliasEvidence {
  return sameTicketAliasIndex.value.get(sameTicketRowIdentity(row)) ?? { kind: 'none' }
}
function sameTicketGroup(row: OfficialRankingRow): {
  members: SameTicketAliasMember[]
  hiddenCount: number
} | null {
  const evidence = sameTicketEvidence(row)
  return evidence.kind === 'verified' ? visibleSameTicketGroups.value.get(evidence.groupKey) ?? null : null
}
function sameTicketGroupSize(row: OfficialRankingRow): number {
  const evidence = sameTicketEvidence(row)
  return evidence.kind === 'verified' ? evidence.members.length : 0
}
function sameTicketCompanions(row: OfficialRankingRow): SameTicketAliasMember[] {
  const identity = sameTicketRowIdentity(row)
  return (sameTicketGroup(row)?.members ?? []).filter((member) => member.identity !== identity)
}
function isSameTicketGroupLeader(row: OfficialRankingRow): boolean {
  return sameTicketGroup(row)?.members[0]?.identity === sameTicketRowIdentity(row)
}
function sameTicketGroupDomId(row: OfficialRankingRow): string {
  const evidence = sameTicketEvidence(row)
  return evidence.kind === 'verified' ? `same-ticket-group-${encodeURIComponent(evidence.groupKey)}` : ''
}
function isSameTicketGroupExpanded(row: OfficialRankingRow): boolean {
  const evidence = sameTicketEvidence(row)
  return evidence.kind === 'verified' && expandedSameTicketGroups.value.has(evidence.groupKey)
}
function toggleSameTicketGroup(row: OfficialRankingRow): void {
  const evidence = sameTicketEvidence(row)
  if (evidence.kind !== 'verified') return
  const next = new Set(expandedSameTicketGroups.value)
  if (next.has(evidence.groupKey)) next.delete(evidence.groupKey)
  else next.add(evidence.groupKey)
  expandedSameTicketGroups.value = next
}
function sameTicketGroupSummary(row: OfficialRankingRow): string {
  const evidence = sameTicketEvidence(row)
  if (evidence.kind !== 'verified') return ''
  const strategies = new Set(evidence.members.map((member) => member.row.strategy_id)).size
  const replayRows = evidence.members.length - strategies
  return `查看同票組（${evidence.members.length} 列；${strategies} 個策略；${replayRows} 列為同策略回放）`
}
function sameTicketMemberLabel(member: SameTicketAliasMember): string {
  return `${member.row.strategy_name} (${member.row.strategy_id})；策略版本 ${member.row.strategy_version}；執行版本 ${member.row.execution_version}；資料 ${member.row.dataset_identity}；Run ${member.row.run_id}`
}
function sameTicketCompanionLabel(member: SameTicketAliasMember): string {
  if (member.replay) {
    return `同策略另一回放：策略版本 ${member.row.strategy_version}；執行版本 ${member.row.execution_version}；資料 ${member.row.dataset_identity}；Run ${member.row.run_id}`
  }
  return `與 ${member.row.strategy_name} (${member.row.strategy_id}) 同票`
}
const rowsWithoutExact = computed(() => visibleRows.value.filter(row => row.evaluated > 0 && (row.exact_expectation ?? null) === null).length)
const groupOnlyWarningRows = computed(() => withinGroupOnlyWarningRows(rows.value))
const groupLuckLines = computed(() => {
  const grouped = new Map<string, OfficialRankingRow[]>()
  const fingerprints = new Map<string, Set<string>>()
  for (const row of rows.value) {
    if (row.comparison_group_id === null || row.comparison_group_id === undefined) continue
    if (row.ranking_exclusion_reason === 'CONFIRMED_FUTURE_PARAMETERS') continue
    const group = grouped.get(row.comparison_group_id) ?? []
    const seen = fingerprints.get(row.comparison_group_id) ?? new Set<string>()
    if (!row.ticket_sequence_fingerprint || !seen.has(row.ticket_sequence_fingerprint)) {
      group.push(row)
      if (row.ticket_sequence_fingerprint) seen.add(row.ticket_sequence_fingerprint)
    }
    grouped.set(row.comparison_group_id, group)
    fingerprints.set(row.comparison_group_id, seen)
  }
  return new Map<string, LuckLine>([...grouped].map(([id, group]) => [
    id,
    calculateLuckLine(group, group[0]?.comparison_group_size, lottery.value),
  ]))
})
function percent(n: number | null): string { return n === null ? 'UNKNOWN' : `${(n * 100).toFixed(2)}%` }
function delta(n: number | null): string { return n === null ? 'UNKNOWN' : `${(n * 100).toFixed(2)} pp` }
function signedDelta(n: number): string { return `${n > 0 ? '+' : ''}${(n * 100).toFixed(2)} pp` }
function layoutUpgradeText(row: OfficialRankingRow): string {
  if (layoutLoading.value) return '最佳排法資料載入中'
  if (layoutLoadError.value) return '無法比較：最佳排法資料載入失敗'
  const result = calculateLayoutUpgrade(row, lottery.value, layoutProbabilities.value.get(row.ticket_count ?? -1))
  if (result.kind === 'already_best') return '已是最佳排法'
  if (result.kind === 'unavailable') return `無法比較：${result.reason}`
  return `+${result.percentagePoints.toFixed(2)} 個百分點`
}
function isLastVisibleComparisonRow(row: OfficialRankingRow, index: number): boolean {
  const id = row.comparison_group_id
  if (id === null || id === undefined || (row.comparison_group_size ?? 0) <= 1) return false
  return visibleRows.value[index + 1]?.comparison_group_id !== id
}
function luckLineText(groupId: string | null | undefined): string {
  if (groupId === null || groupId === undefined) return ''
  const result = groupLuckLines.value.get(groupId)
  if (result === undefined || result.kind === 'unavailable') {
    return `純運氣線：無法比較（${result?.reason ?? '組內列資料缺漏'}）`
  }
  return `純運氣線：${percent(result.expectedRate)}（${result.strategyCount} 個獨立、沒有預測力策略的最高成功率期望）；第一名實際 ${percent(result.firstRate)}；差 ${signedDelta(result.difference)}。假設策略互相獨立；組內策略相似時運氣線會偏高。`
}
function gainInterval(row: OfficialRankingRow): string {
  const low = row.predictive_gain_ci_low ?? null
  const high = row.predictive_gain_ci_high ?? null
  return low === null || high === null ? 'UNKNOWN' : `${delta(low)} ~ ${delta(high)}`
}
function pValue(n: number | null | undefined): string {
  if (n === null || n === undefined) return 'UNKNOWN'
  return n < 0.0001 ? n.toExponential(2) : n.toFixed(4)
}
const verdictText = computed(() => familyVerdict.value === null ? '' : renderFamilyVerdict(familyVerdict.value))
function bestText(v: OfficialRankingFamilyVerdict): string {
  return renderBestTest(v)
}
</script>

<template>
  <section ref="rankingPanel" data-testid="official-ranking-panel">
    <h2>正式庫排行</h2>
    <p>基準：合法票券均勻獨立有放回，按期平均；差值僅描述歷史。差值 = 結構增益 + 預測增益；結構增益是這組票的精確期望命中率減隨機選票的期望命中率（基準），預測增益是實際成功率減這組票自己的精確期望。</p>
    <p data-testid="ranking-rank-scope-note" role="note">名次只在同一比較組內有效：同彩種、同窗口、同注數、同一批評估期（扣除熱身）且每期開獎依據一致的列排在一起，不分 Run。組內先比成功率，再比結構增益，最後比策略代號；組內只有一列時顯示「無法比較」。組內 Holm 只在該組內校正歷史回測的 p 值，不代表策略有效；整頁判定看下方全頁 Holm 結果。</p>
    <p v-if="lottery === 'BIG_LOTTO'">依現行獎規計算；一期中任一注中任何一個獎（含普獎）就算成功：中 3 個主號以上（不論特別號），或中 2 個主號且特別號在同一張票；歷史獎規變更未追溯。</p>
    <p v-if="lottery === 'POWER_LOTTO'">威力彩：一期中任一注中任何一個獎（含普獎）就算成功，也就是第 1 區中 3 個以上，或第 1 區中 1–2 個且第 2 區中。</p>
    <p v-if="eligibilitySummary" data-testid="ranking-eligibility-summary" role="status">截止期與來源可驗證：納入 {{ eligibilitySummary.included }} 個策略版本；排除 {{ eligibilitySummary.excluded }} 個（無 manifest {{ eligibilitySummary.excluded_by_reason.NO_MANIFEST }}、截止期不明 {{ eligibilitySummary.excluded_by_reason.CUTOFF_UNKNOWN }}、來源 UNKNOWN {{ eligibilitySummary.excluded_by_reason.SOURCE_UNKNOWN }}、參數確認用到未來資料 {{ eligibilitySummary.excluded_by_reason.CONFIRMED_FUTURE_PARAMETERS ?? 0 }}）。</p>
    <p v-if="parameterSourceSummary" data-testid="parameter-source-summary" role="status">參數來源分類：規則或數學 {{ parameterSourceSummary.counts_by_category.RULES_OR_MATH }}、回測挑選 {{ parameterSourceSummary.counts_by_category.BACKTEST_SELECTED }}、只確認移植 {{ parameterSourceSummary.counts_by_category.PORTED_ONLY }}、來源不明 {{ parameterSourceSummary.counts_by_category.SOURCE_UNKNOWN }}、尚未稽核 {{ parameterSourceSummary.counts_by_category.PENDING_AUDIT }}。</p>
    <p v-if="familyVerdict" data-testid="family-verdict" role="status"><strong>{{ verdictText }}</strong><br v-if="familyVerdict.best">{{ bestText(familyVerdict) }}</p>
    <aside v-if="runDiagnostics.length" data-testid="ranking-run-diagnostics" aria-label="無法排名的 Run 診斷">
      <h3>無有效策略身分的 Run</h3>
      <ul><li v-for="diagnostic in runDiagnostics" :key="diagnostic.run_id">Run {{ diagnostic.run_id }}：manifest 無可用的策略/version 身分；矩陣原因：{{ diagnostic.matrix_reason }}。此診斷不代表策略列；成功、可評估與分母皆為 0，成功率、基準、差值與排名皆為 UNKNOWN。</li></ul>
    </aside>
    <label>彩種 <select v-model="lottery" data-testid="official-lottery"><option value="BIG_LOTTO">大樂透</option><option value="POWER_LOTTO">威力彩</option><option value="DAILY_539">今彩539</option></select></label>
    <label>窗口 <select v-model="windowSize" data-testid="official-window"><option value="FULL">全期</option><option value="RECENT_750">近750期</option><option value="RECENT_300">近300期</option><option value="RECENT_50">近50期</option></select></label>
    <label>注數 <select v-model="ticketFilter"><option value="ALL">全部</option><option v-for="count in ticketCounts" :key="count" :value="String(count)">{{ count }}</option></select></label>
    <label>參數稽核 <select v-model="parameterSourceFilter" data-testid="parameter-source-filter"><option value="ALL">全部</option><option value="CONFIRMED_NO_FUTURE">只看確認沒用到未來資料</option></select></label>
    <label><input v-model="showOnlyNoSourceDifference" type="checkbox" data-testid="show-only-no-source-difference"> 只看未發現不同的策略</label>
    <label>搜尋 <input v-model="search" data-testid="ranking-search" type="search" placeholder="策略名稱或識別碼"></label>
    <label>排序 <select v-model="sortBy" data-testid="ranking-sort"><option value="default">預設</option><option value="rate">成功率</option><option value="predictive_gain">預測增益</option><option value="exact_expectation">精確期望成功率（建議）</option><option value="evaluated">可評估期數</option></select></label>
    <button type="button" data-testid="ranking-refresh" @click="refreshRanking">重新整理</button>
    <small v-if="loadedAt" data-testid="ranking-loaded-at">取得時間：{{ loadedAt }}</small>
    <p v-if="!loading && !error" data-testid="source-parity-summary" role="status">此排行有 {{ sourceParitySummary.total }} 個策略版本：{{ sourceParitySummary.different }} 個和原始程式不同票；{{ sourceParitySummary.unchecked }} 個尚未核對。<template v-if="sourceParitySummary.noOriginal">{{ sourceParitySummary.noOriginal }} 個沒有原始程式。</template><template v-if="sourceParitySummary.unavailable">無法取得核對結果（{{ sourceParitySummary.unavailable }} 個）。</template></p>
    <label v-if="replacedOriginalCount"><input v-model="showReplacedOriginals" type="checkbox" data-testid="show-replaced-originals"> 也顯示有結構版的原版（{{ replacedOriginalCount }} 列）</label>
    <label v-if="representedRunCount"><input v-model="showRepresentedRuns" type="checkbox" data-testid="show-represented-runs"> 顯示已由較長紀錄代表的 {{ representedRunCount }} 列</label>
    <p v-if="exclusionWarning" data-testid="ranking-exclusion-warning" role="status">排除紀錄沒有存到，排行不受影響（{{ exclusionWarning }}）</p>
    <p v-if="predictiveGainWarning" data-testid="predictive-gain-warning" role="note">{{ predictiveGainWarning }}</p>
    <p v-if="sortBy === 'rate' && windowSize === 'RECENT_50'" data-testid="short-rate-warning" role="note">期數少，成功率受運氣影響大。</p>
    <p v-if="windowSize === 'FULL' && !loading && !error" data-testid="short-history-summary" role="note">全期中歷史較短：全部 {{ allShortHistoryCount }} 列；目前顯示 {{ shortHistoryRows.length }} 列（低於最長可評估期數的 {{ Math.round(SHORT_HISTORY_THRESHOLD * 100) }}%）。</p>
    <p v-if="!loading && !error && rowsWithoutExact" data-testid="gain-fallback" role="note">{{ rowsWithoutExact }} 列沒有精確期望，結構增益與預測增益顯示 UNKNOWN；這些列照舊看「成功率 vs 基準」（差值欄）。</p>
    <p v-if="loading" role="status">{{ showingPreviousResult && rows.length ? `匯入前的結果，正在重算（產生時間：${loadedAt || '未知'}）` : rankingStatus === 'queued' ? '排行排隊中…' : rankingStatus === 'computing' ? '排行計算中…' : '正在確認排行狀態…' }}<template v-if="elapsedSeconds >= 5"> 已等 {{ elapsedSeconds }} 秒。</template></p><p v-else-if="error" role="alert">{{ error }}</p>
    <div v-if="!error && (!loading || (showingPreviousResult && rows.length > 0))" class="table-wrap"><table><thead><tr><th :style="rankingScopeCellStyle">同組排名</th><th>策略</th><th>注數</th><th>策略版本</th><th>執行版本</th><th>資料身份</th><th>Run / 期別</th><th>成功</th><th>可評估</th><th>缺漏</th><th>UNKNOWN</th><th>失敗</th><th>不符合資格</th><th>成功率</th><th>基準</th><th>差值</th><th>精確期望</th><th>改用最佳排法</th><th>結構增益</th><th>預測增益</th><th>預測增益 95% 區間</th><th>p 值 / 組內 Holm 校正</th><th>收縮後預測增益</th><th>最小可偵測增益</th><th>未知原因</th></tr></thead><tbody>
      <template v-for="(row, index) in visibleRows" :key="JSON.stringify([row.strategy_id,row.strategy_version,row.execution_version,row.dataset_identity,row.run_id,row.scope_status,row.ticket_count])">
        <tr data-ranking-row :data-strategy-id="row.strategy_id" :data-strategy-version="row.strategy_version" tabindex="-1">
          <td data-testid="ranking-cell" :style="rankingScopeCellStyle">
            <strong data-testid="comparison-rank">{{ rankingCellText(row) }}</strong><br>
            <small data-testid="comparison-gains">結構 {{ delta(row.structural_gain) }}／預測 {{ delta(row.predictive_gain) }}</small>
            <template v-if="comparisonNoteText(row)"><br><small data-testid="comparison-note">{{ comparisonNoteText(row) }}</small></template>
            <template v-if="groupOnlyWarningRows.has(row)"><br><small data-testid="within-group-only-warning">只通過組內校正，全彩種未通過</small></template>
          </td>
          <td>
            <a :href="replayHistoryHref(row)">{{ row.strategy_name }} ({{ row.strategy_id }})</a>
            <template v-if="sameTicketEvidence(row).kind === 'unverified'"><span data-testid="same-ticket-unverified">同票資料無法核對</span></template> <template v-else-if="sameTicketGroupSize(row) === 2"><span v-for="member in sameTicketCompanions(row)" :key="member.identity" data-testid="same-tickets">{{ sameTicketCompanionLabel(member) }}</span><span v-if="sameTicketGroup(row)?.hiddenCount" data-testid="same-ticket-hidden-count">{{ sameTicketGroup(row)?.hiddenCount }} 列同票同伴被目前篩選隱藏</span></template> <template v-else-if="sameTicketGroupSize(row) >= 3 && isSameTicketGroupLeader(row)"><button type="button" data-testid="same-ticket-group-toggle" :aria-expanded="isSameTicketGroupExpanded(row)" :aria-controls="sameTicketGroupDomId(row)" @click="toggleSameTicketGroup(row)">{{ sameTicketGroupSummary(row) }}</button><ul v-if="isSameTicketGroupExpanded(row)" :id="sameTicketGroupDomId(row)" data-testid="same-ticket-group-members"><li v-for="member in sameTicketGroup(row)?.members ?? []" :key="member.identity" data-testid="same-ticket-group-member">{{ sameTicketMemberLabel(member) }}<strong v-if="member.replay" data-testid="same-ticket-replay">（同策略另一回放）</strong></li></ul><span v-if="sameTicketGroup(row)?.hiddenCount" data-testid="same-ticket-hidden-count">{{ sameTicketGroup(row)?.hiddenCount }} 列同票同伴被目前篩選隱藏</span></template>
            <strong v-if="isShortHistory(row)" data-testid="short-history-mark">歷史較短：{{ row.evaluated }}／{{ fullWindowMax }} 期</strong>
            <strong v-if="!row.registered">未登記</strong>
            <strong v-if="row.merged_into" data-testid="merged-alias">別名，已合併到 {{ row.merged_into }}</strong><br>
            <strong v-if="sourceParityOf(row).conclusion === 'DIFFERENT'" data-testid="source-parity-different">{{ sourceParityText(row) }}</strong>
            <small v-else data-testid="source-parity-status">{{ sourceParityText(row) }}</small>
            <template v-if="sourceParityOf(row).repaired_strategy_id">
              <br>
              <button
                v-if="sourceParityOf(row).repaired_strategy_enabled && hasRepairedRankingRow(sourceParityOf(row).repaired_strategy_id!)"
                type="button"
                data-testid="source-parity-repair-link"
                @click="jumpToRepairedStrategy(sourceParityOf(row).repaired_strategy_id!)"
              >修正版已啟用，移至 {{ sourceParityOf(row).repaired_strategy_id }}</button>
              <small v-else-if="sourceParityOf(row).repaired_strategy_enabled">修正版已啟用：{{ sourceParityOf(row).repaired_strategy_id }}（此窗口沒有排行列）</small>
              <small v-else-if="sourceParityOf(row).repaired_strategy_enabled === false">修正版尚未啟用：{{ sourceParityOf(row).repaired_strategy_id }}</small>
              <small v-else>修正版啟用狀態無法取得：{{ sourceParityOf(row).repaired_strategy_id }}</small>
            </template>
            <br><small data-testid="parameter-source-text">{{ row.parameter_source_text }}</small>
            <br v-if="row.structural_parent_id"><span v-if="row.structural_parent_id" data-testid="structural-original">結構版；原版 {{ row.structural_parent_id }} 同窗口成功率 {{ percent(row.original_rate ?? null) }}（{{ row.original_evaluated ?? 0 }} 期）</span>
            <br v-if="row.structural_variant_id"><span v-if="row.structural_variant_id" data-testid="has-structural">原版；結構版為 {{ row.structural_variant_id }}</span>
          </td>
          <td>{{ row.ticket_count ?? 'UNKNOWN' }}</td><td>{{ row.strategy_version }}</td><td>{{ row.execution_version }}</td><td>{{ row.dataset_identity }}</td>
          <td>{{ row.run_id }}<br v-if="row.represented_by_run_id"><span v-if="row.represented_by_run_id" data-testid="represented-by-run">由 Run {{ row.represented_by_run_id }} 代表</span><br v-if="row.run_outcome_conflict"><strong v-if="row.run_outcome_conflict" data-testid="run-outcome-conflict">重疊期成敗不一致</strong><br>{{ row.scope_status }}<br>缺開獎證據 {{ row.missing_target_evidence }} 期；號碼衝突 {{ row.conflicting_target_evidence }} 期<br>{{ row.start_date }}–{{ row.end_date }}<template v-if="(row.warmup_excluded_count ?? 0) > 0"><br><span data-testid="warmup-excluded-count">排除熱身 {{ row.warmup_excluded_count }} 期</span></template></td>
          <td>{{ row.evaluated === 0 ? 'UNKNOWN' : row.successes }}</td><td>{{ row.evaluated }}</td><td>{{ row.missing }}</td><td>{{ row.unknown }}</td><td>{{ row.failed_count ?? 0 }}</td><td>{{ row.not_eligible_count ?? 0 }}</td>
          <td>{{ percent(row.rate) }}</td><td>{{ percent(row.baseline) }}</td><td>{{ delta(row.delta) }}</td><td>{{ percent(row.exact_expectation) }}</td><td data-testid="layout-upgrade">{{ layoutUpgradeText(row) }}</td><td>{{ delta(row.structural_gain) }}</td><td>{{ delta(row.predictive_gain) }}</td><td>{{ gainInterval(row) }}</td>
          <td>{{ pValue(row.predictive_gain_p_value) }} / {{ pValue(row.comparison_p_holm) }}</td><td>{{ delta(row.predictive_gain_shrunk ?? null) }}<br v-if="row.zero_predictive_gain"><strong v-if="row.zero_predictive_gain" data-testid="zero-gain">零增益</strong></td><td>{{ delta(row.minimum_detectable_gain ?? null) }}</td><td>{{ row.unknown_reason ?? '—' }}</td>
        </tr>
        <tr v-if="sortBy === 'default' && isLastVisibleComparisonRow(row, index)" class="luck-line-row" data-testid="luck-line-row"><td colspan="25" data-testid="luck-line">{{ luckLineText(row.comparison_group_id) }}</td></tr>
      </template>
    </tbody></table><p v-if="!visibleRows.length">沒有結果。</p></div>
  </section>
</template>
<style scoped>
label { display: inline-flex; gap: .4rem; margin: .5rem 1rem .5rem 0; }
.table-wrap { overflow-x: auto; }
table { border-collapse: collapse; width: 100%; min-width: 1800px; font-size: .85rem; }
th, td { border-bottom: 1px solid #ccd3dd; padding: .5rem; text-align: left; vertical-align: top; overflow-wrap: anywhere; }
th:nth-child(2), td:nth-child(2) { min-width: 210px; }
th:nth-child(7), td:nth-child(7) { min-width: 230px; }
.luck-line-row td { background: #f4f7fb; color: #25324a; font-weight: 500; }
</style>
