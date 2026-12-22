<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  fetchOfficialRanking,
  type OfficialRankingFamilyVerdict,
  type OfficialRankingRow,
  type OfficialRankingResponse,
  type OfficialRankingRunDiagnostic,
  type LotteryType,
  type RankingWindow,
} from '../../api/rankingMatrix'
import { renderBestTest, renderFamilyVerdict } from './familyVerdictText'

const lottery = ref<LotteryType>('BIG_LOTTO')
const windowSize = ref<RankingWindow>('RECENT_300')
const ticketFilter = ref('ALL')
const showReplacedOriginals = ref(false)
const rows = ref<OfficialRankingRow[]>([])
const runDiagnostics = ref<OfficialRankingRunDiagnostic[]>([])
const familyVerdict = ref<OfficialRankingFamilyVerdict | null>(null)
const eligibilitySummary = ref<OfficialRankingResponse['eligibility_summary'] | null>(null)
const error = ref('')
const loading = ref(false)
let generation = 0
watch([lottery, windowSize], async () => {
  ticketFilter.value = 'ALL'
  const current = ++generation
  loading.value = true
  error.value = ''
  rows.value = []
  runDiagnostics.value = []
  familyVerdict.value = null
  eligibilitySummary.value = null
  try {
    const result = await fetchOfficialRanking(lottery.value, windowSize.value)
    if (current === generation) {
      rows.value = result.items
      runDiagnostics.value = result.run_diagnostics ?? []
      familyVerdict.value = result.family_verdict ?? null
      eligibilitySummary.value = result.eligibility_summary
    }
  } catch (e) {
    if (current === generation) error.value = e instanceof Error ? e.message : '載入失敗'
  } finally {
    if (current === generation) loading.value = false
  }
}, { immediate: true })
const ticketCounts = computed(() => [...new Set(rows.value.flatMap(row => row.ticket_count === null ? [] : [row.ticket_count]))].sort((a, b) => a - b))
const replacedOriginalCount = computed(() => rows.value.filter(row => row.structural_variant_id).length)
const visibleRows = computed(() => rows.value.filter(row => (ticketFilter.value === 'ALL' || String(row.ticket_count) === ticketFilter.value) && (showReplacedOriginals.value || !row.structural_variant_id)).slice().sort((a, b) => {
  const key = (r: OfficialRankingRow) => JSON.stringify([r.ticket_count, r.dataset_identity, r.execution_version, r.run_id, r.target_ids])
  return key(a).localeCompare(key(b)) || (a.rank ?? Number.MAX_SAFE_INTEGER) - (b.rank ?? Number.MAX_SAFE_INTEGER) || a.strategy_id.localeCompare(b.strategy_id)
}))
function rankingCohortKey(row: OfficialRankingRow): string | null {
  const targetIds: unknown = row.target_ids
  const warmupExcluded = row.warmup_excluded_count ?? 0
  if (
    row.scope_status !== 'MANIFEST' || row.rank === null || row.rank === undefined ||
    row.rate === null || !Number.isFinite(row.rate) || row.rate < 0 || row.rate > 1 ||
    row.ticket_count === null || !Number.isSafeInteger(row.ticket_count) || row.ticket_count <= 0 ||
    !row.strategy_version?.trim() || row.strategy_version === 'UNKNOWN' ||
    !row.dataset_identity?.trim() || row.dataset_identity === 'UNKNOWN' ||
    !row.execution_version?.trim() || row.execution_version === 'UNKNOWN' ||
    !row.run_id?.trim() || row.run_id === 'UNKNOWN' ||
    row.merged_into != null || row.missing !== 0 || row.unknown !== 0 ||
    !Number.isSafeInteger(warmupExcluded) || warmupExcluded < 0 ||
    !Number.isSafeInteger(row.evaluated) || row.evaluated <= 0 ||
    !Array.isArray(targetIds) || targetIds.some(id => typeof id !== 'string' || id.trim().length === 0)
  ) return null
  const evaluatedTargetIds = targetIds.slice(warmupExcluded) as string[]
  const uniqueTargetIds = new Set(evaluatedTargetIds)
  if (evaluatedTargetIds.length !== row.evaluated || uniqueTargetIds.size !== row.evaluated) return null
  return JSON.stringify([
    row.ticket_count,
    row.strategy_version,
    row.dataset_identity,
    row.execution_version,
    row.run_id,
    [...uniqueTargetIds].sort(),
  ])
}
const rankingCohortSizes = computed(() => {
  const sizes = new Map<string, number>()
  for (const row of rows.value) {
    const key = rankingCohortKey(row)
    if (key !== null) sizes.set(key, (sizes.get(key) ?? 0) + 1)
  }
  return sizes
})
const rankingScopeCellStyle = { whiteSpace: 'nowrap', overflowWrap: 'normal' } as const
function rankingScopeLabel(row: OfficialRankingRow): string {
  const key = rankingCohortKey(row)
  if (key === null) return '比較組未知'
  const size = rankingCohortSizes.value.get(key)
  if (size === undefined) return '比較組未知'
  return size === 1 ? '單一策略，無同組比較' : `同組共 ${size} 個策略`
}
function rankingCellText(row: OfficialRankingRow): string {
  if (row.rank === null || row.rank === undefined) return '未排名'
  const scope = rankingScopeLabel(row)
  if (scope === '單一策略，無同組比較') return scope
  if (scope === '比較組未知') return `第 ${row.rank} 名；比較組未知`
  return `第 ${row.rank} 名／${scope}`
}
const rowsWithoutExact = computed(() => visibleRows.value.filter(row => row.evaluated > 0 && (row.exact_expectation ?? null) === null).length)
function percent(n: number | null): string { return n === null ? 'UNKNOWN' : `${(n * 100).toFixed(2)}%` }
function delta(n: number | null): string { return n === null ? 'UNKNOWN' : `${(n * 100).toFixed(2)} pp` }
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
  <section data-testid="official-ranking-panel">
    <h2>正式庫排行</h2>
    <p>同彩種、相同注數、執行版本、Run、資料身份及目標期別才可比較。基準：合法票券均勻獨立有放回，按期平均；差值僅描述歷史。差值 = 結構增益 + 預測增益；結構增益是這組票的精確期望命中率減隨機選票的期望命中率（基準），預測增益是實際成功率減這組票自己的精確期望。</p>
    <p data-testid="ranking-rank-scope-note" role="note">名次只在相同比較組內有效。顯示「單一策略，無同組比較」時，第一名只表示該組唯一一列；跨策略預測效果請看全頁 Holm 校正結果。</p>
    <p v-if="lottery === 'BIG_LOTTO'">依現行獎規計算；一期中任一注中任何一個獎（含普獎）就算成功：中 3 個主號以上（不論特別號），或中 2 個主號且特別號在同一張票；歷史獎規變更未追溯。</p>
    <p v-if="lottery === 'POWER_LOTTO'">威力彩：一期中任一注中任何一個獎（含普獎）就算成功，也就是第 1 區中 3 個以上，或第 1 區中 1–2 個且第 2 區中。</p>
    <p v-if="eligibilitySummary" data-testid="ranking-eligibility-summary" role="status">截止期與來源可驗證：納入 {{ eligibilitySummary.included }} 個策略版本；排除 {{ eligibilitySummary.excluded }} 個（無 manifest {{ eligibilitySummary.excluded_by_reason.NO_MANIFEST }}、截止期不明 {{ eligibilitySummary.excluded_by_reason.CUTOFF_UNKNOWN }}、來源 UNKNOWN {{ eligibilitySummary.excluded_by_reason.SOURCE_UNKNOWN }}）。</p>
    <p v-if="familyVerdict" data-testid="family-verdict" role="status"><strong>{{ verdictText }}</strong><br v-if="familyVerdict.best">{{ bestText(familyVerdict) }}</p>
    <aside v-if="runDiagnostics.length" data-testid="ranking-run-diagnostics" aria-label="無法排名的 Run 診斷">
      <h3>無有效策略身分的 Run</h3>
      <ul><li v-for="diagnostic in runDiagnostics" :key="diagnostic.run_id">Run {{ diagnostic.run_id }}：manifest 無可用的策略/version 身分；矩陣原因：{{ diagnostic.matrix_reason }}。此診斷不代表策略列；成功、可評估與分母皆為 0，成功率、基準、差值與排名皆為 UNKNOWN。</li></ul>
    </aside>
    <label>彩種 <select v-model="lottery" data-testid="official-lottery"><option value="BIG_LOTTO">大樂透</option><option value="POWER_LOTTO">威力彩</option><option value="DAILY_539">今彩539</option></select></label>
    <label>窗口 <select v-model="windowSize" data-testid="official-window"><option value="FULL">全期</option><option value="RECENT_750">近750期</option><option value="RECENT_300">近300期</option><option value="RECENT_50">近50期</option></select></label>
    <label>注數 <select v-model="ticketFilter"><option value="ALL">全部</option><option v-for="count in ticketCounts" :key="count" :value="String(count)">{{ count }}</option></select></label>
    <label v-if="replacedOriginalCount"><input v-model="showReplacedOriginals" type="checkbox" data-testid="show-replaced-originals"> 也顯示有結構版的原版（{{ replacedOriginalCount }} 列）</label>
    <p v-if="!loading && !error && rowsWithoutExact" data-testid="gain-fallback" role="note">{{ rowsWithoutExact }} 列沒有精確期望，結構增益與預測增益顯示 UNKNOWN；這些列照舊看「成功率 vs 基準」（差值欄）。</p>
    <p v-if="loading">載入中…</p><p v-else-if="error" role="alert">{{ error }}</p>
    <div v-else class="table-wrap"><table><thead><tr><th :style="rankingScopeCellStyle">同組排名</th><th>策略</th><th>注數</th><th>策略版本</th><th>執行版本</th><th>資料身份</th><th>Run / 期別</th><th>成功</th><th>可評估</th><th>缺漏</th><th>UNKNOWN</th><th>失敗</th><th>不符合資格</th><th>成功率</th><th>基準</th><th>差值</th><th>精確期望</th><th>結構增益</th><th>預測增益</th><th>預測增益 95% 區間</th><th>p 值 / Holm 校正</th><th>收縮後預測增益</th><th>最小可偵測增益</th><th>未知原因</th></tr></thead><tbody>
      <tr v-for="row in visibleRows" :key="JSON.stringify([row.strategy_id,row.strategy_version,row.execution_version,row.dataset_identity,row.run_id,row.scope_status,row.ticket_count])"><td data-testid="ranking-cell" :style="rankingScopeCellStyle"><span>{{ row.rank ?? '—' }}</span><br><small data-testid="ranking-cohort-size">{{ rankingCellText(row) }}</small></td><td>{{ row.strategy_name }} ({{ row.strategy_id }}) <strong v-if="!row.registered">未登記</strong> <strong v-if="row.merged_into" data-testid="merged-alias">別名，已合併到 {{ row.merged_into }}</strong><br v-if="row.structural_parent_id"><span v-if="row.structural_parent_id" data-testid="structural-original">結構版；原版 {{ row.structural_parent_id }} 同窗口成功率 {{ percent(row.original_rate ?? null) }}（{{ row.original_evaluated ?? 0 }} 期）</span><br v-if="row.structural_variant_id"><span v-if="row.structural_variant_id" data-testid="has-structural">原版；結構版為 {{ row.structural_variant_id }}</span></td><td>{{ row.ticket_count ?? 'UNKNOWN' }}</td><td>{{ row.strategy_version }}</td><td>{{ row.execution_version }}</td><td>{{ row.dataset_identity }}</td><td>{{ row.run_id }}<br>{{ row.scope_status }}<br>缺開獎證據 {{ row.missing_target_evidence }} 期；號碼衝突 {{ row.conflicting_target_evidence }} 期<br>{{ row.start_date }}–{{ row.end_date }}<template v-if="(row.warmup_excluded_count ?? 0) > 0"><br><span data-testid="warmup-excluded-count">排除熱身 {{ row.warmup_excluded_count }} 期</span></template></td><td>{{ row.evaluated === 0 ? 'UNKNOWN' : row.successes }}</td><td>{{ row.evaluated }}</td><td>{{ row.missing }}</td><td>{{ row.unknown }}</td><td>{{ row.failed_count ?? 0 }}</td><td>{{ row.not_eligible_count ?? 0 }}</td><td>{{ percent(row.rate) }}</td><td>{{ percent(row.baseline) }}</td><td>{{ delta(row.delta) }}</td><td>{{ percent(row.exact_expectation) }}</td><td>{{ delta(row.structural_gain) }}</td><td>{{ delta(row.predictive_gain) }}</td><td>{{ gainInterval(row) }}</td><td>{{ pValue(row.predictive_gain_p_value) }} / {{ pValue(row.predictive_gain_p_holm) }}</td><td>{{ delta(row.predictive_gain_shrunk ?? null) }}<br v-if="row.zero_predictive_gain"><strong v-if="row.zero_predictive_gain" data-testid="zero-gain">零增益</strong></td><td>{{ delta(row.minimum_detectable_gain ?? null) }}</td><td>{{ row.unknown_reason ?? '—' }}</td></tr>
    </tbody></table><p v-if="!visibleRows.length">沒有結果。</p></div>
  </section>
</template>
<style scoped>
label { display: inline-flex; gap: .4rem; margin: .5rem 1rem .5rem 0; }
.table-wrap { overflow-x: auto; }
table { border-collapse: collapse; width: 100%; font-size: .85rem; }
th, td { border-bottom: 1px solid #ccd3dd; padding: .5rem; text-align: left; vertical-align: top; overflow-wrap: anywhere; }
</style>
