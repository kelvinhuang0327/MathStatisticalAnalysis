<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'

import MultiWindowSuccessWindowsPanel from '../multiwindow-success/MultiWindowSuccessWindowsPanel.vue'
import {
  getP638Metrics,
  getP638CurrentRankings,
  listP638Runs,
  listP638Strategies,
  P638HistoricalRequestError,
  type P638Metrics,
  type P638RankingPage,
  type P638Run,
  type P638RunPage,
  type P638Strategy,
  type P638StrategyPage,
} from '../../api/p638Historical'

type State = 'loading' | 'ready' | 'empty' | 'not-configured' | 'unavailable' | 'error'
type MetricState = State | 'idle'
const PAGE_SIZE = 10
const LATEST_RANKING_RUN = 'latest'

const runsState = ref<State>('loading')
const runsPage = ref<P638RunPage | null>(null)
const runsMessage = ref('')
const selectedRunId = ref('')
const strategiesPage = ref<P638StrategyPage | null>(null)
const strategiesState = ref<State>('loading')
const strategiesMessage = ref('')
const metrics = ref<P638Metrics | null>(null)
const selectedMetrics = ref<P638Metrics | null>(null)
const aggregateMetricsState = ref<State>('loading')
const aggregateMetricsMessage = ref('')
const selectedMetricsState = ref<MetricState>('idle')
const selectedMetricsMessage = ref('')
const strategyOffset = ref(0)
const selectedStrategyId = ref('')
const rankingsState = ref<State>('loading')
const rankingsPage = ref<P638RankingPage | null>(null)
const rankingsMessage = ref('')

let mounted = false
let runsController: AbortController | undefined
let strategyController: AbortController | undefined
let aggregateMetricsController: AbortController | undefined
let selectedMetricsController: AbortController | undefined
let rankingsController: AbortController | undefined
let runsGeneration = 0
let strategyGeneration = 0
let aggregateMetricsGeneration = 0
let selectedMetricsGeneration = 0
let rankingsGeneration = 0

const selectedRun = computed<P638Run | null>(
  () => runsPage.value?.items.find((run) => run.run_id === selectedRunId.value) ?? null,
)
const selectedStrategy = computed<P638Strategy | null>(
  () => strategiesPage.value?.items.find((strategy) => strategy.strategy_id === selectedStrategyId.value) ?? null,
)
const strategyPageNumber = computed(() => Math.floor(strategyOffset.value / PAGE_SIZE) + 1)
const strategyPageCount = computed(() =>
  strategiesPage.value ? Math.max(1, Math.ceil(strategiesPage.value.total_count / PAGE_SIZE)) : 1,
)

async function loadRuns(): Promise<void> {
  runsController?.abort()
  const controller = new AbortController()
  runsController = controller
  const generation = ++runsGeneration
  runsState.value = 'loading'
  runsMessage.value = ''
  try {
    const page = await listP638Runs({ limit: 25, offset: 0 }, controller.signal)
    if (!mounted || generation !== runsGeneration) return
    runsPage.value = page
    runsState.value = page.items.length ? 'ready' : 'empty'
    const runId = page.items.some((run) => run.run_id === selectedRunId.value)
      ? selectedRunId.value
      : page.items[0]?.run_id ?? ''
    selectedRunId.value = runId
    if (runId) await loadSelectedRun(runId)
  } catch (error: unknown) {
    if (!mounted || generation !== runsGeneration || isAbort(error)) return
    runsPage.value = null
    runsState.value = mapState(error)
    runsMessage.value = errorMessage(error)
  }
}

async function loadSelectedRun(runId: string): Promise<void> {
  if (!runId) return
  selectedRunId.value = runId
  strategyOffset.value = 0
  selectedStrategyId.value = ''
  metrics.value = null
  clearSelectedMetrics()
  await Promise.all([loadStrategies(runId, 0), loadAggregateMetrics(runId)])
}

async function loadStrategies(runId: string, offset: number): Promise<void> {
  strategyController?.abort()
  const controller = new AbortController()
  strategyController = controller
  const generation = ++strategyGeneration
  strategiesState.value = 'loading'
  strategiesMessage.value = ''
  try {
    const page = await listP638Strategies(runId, { limit: PAGE_SIZE, offset }, controller.signal)
    if (!mounted || generation !== strategyGeneration) return
    strategiesPage.value = page
    strategyOffset.value = offset
    strategiesState.value = page.items.length ? 'ready' : 'empty'
  } catch (error: unknown) {
    if (!mounted || generation !== strategyGeneration || isAbort(error)) return
    strategiesPage.value = null
    strategiesState.value = mapState(error)
    strategiesMessage.value = errorMessage(error)
  }
}

async function loadAggregateMetrics(runId: string): Promise<void> {
  if (!runId) return
  aggregateMetricsController?.abort()
  const controller = new AbortController()
  aggregateMetricsController = controller
  const generation = ++aggregateMetricsGeneration
  aggregateMetricsState.value = 'loading'
  aggregateMetricsMessage.value = ''
  try {
    const result = await getP638Metrics(runId, undefined, controller.signal)
    if (!mounted || generation !== aggregateMetricsGeneration || runId !== selectedRunId.value) return
    metrics.value = result
    aggregateMetricsState.value = 'ready'
  } catch (error: unknown) {
    if (
      !mounted ||
      generation !== aggregateMetricsGeneration ||
      runId !== selectedRunId.value ||
      isAbort(error)
    ) {
      return
    }
    metrics.value = null
    aggregateMetricsState.value = mapState(error)
    aggregateMetricsMessage.value = errorMessage(error)
  }
}

function clearSelectedMetrics(): void {
  selectedMetricsController?.abort()
  selectedMetricsController = undefined
  selectedMetricsGeneration += 1
  selectedMetrics.value = null
  selectedMetricsState.value = 'idle'
  selectedMetricsMessage.value = ''
}

async function loadSelectedMetrics(runId: string, strategyId: string): Promise<void> {
  if (!runId || !strategyId) return
  selectedMetricsController?.abort()
  const controller = new AbortController()
  selectedMetricsController = controller
  const generation = ++selectedMetricsGeneration
  selectedMetricsState.value = 'loading'
  selectedMetricsMessage.value = ''
  try {
    const result = await getP638Metrics(runId, strategyId, controller.signal)
    if (
      !mounted ||
      generation !== selectedMetricsGeneration ||
      runId !== selectedRunId.value ||
      strategyId !== selectedStrategyId.value
    ) {
      return
    }
    selectedMetrics.value = result
    selectedMetricsState.value = 'ready'
  } catch (error: unknown) {
    if (
      !mounted ||
      generation !== selectedMetricsGeneration ||
      runId !== selectedRunId.value ||
      strategyId !== selectedStrategyId.value ||
      isAbort(error)
    ) {
      return
    }
    selectedMetrics.value = null
    selectedMetricsState.value = mapState(error)
    selectedMetricsMessage.value = errorMessage(error)
  }
}

async function loadRankings(): Promise<void> {
  rankingsController?.abort()
  const controller = new AbortController()
  rankingsController = controller
  const generation = ++rankingsGeneration
  rankingsState.value = 'loading'
  rankingsMessage.value = ''
  try {
    const page = await getP638CurrentRankings(LATEST_RANKING_RUN, controller.signal)
    if (!mounted || generation !== rankingsGeneration) return
    rankingsPage.value = page
    rankingsState.value = page.items.length ? 'ready' : 'empty'
  } catch (error: unknown) {
    if (!mounted || generation !== rankingsGeneration || isAbort(error)) return
    rankingsPage.value = null
    rankingsState.value = mapState(error)
    rankingsMessage.value = errorMessage(error)
  }
}

function isValidRate(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0 && value <= 1
}

function isValidCount(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0
}

function formatRate(value: unknown): string {
  return isValidRate(value) ? `${(value * 100).toFixed(1)}%` : 'Unavailable'
}

function formatFraction(numerator: unknown, denominator: unknown): string {
  if (!isValidCount(numerator) || !isValidCount(denominator)) return 'Unavailable'
  return `${formatCount(numerator)}/${formatCount(denominator)}`
}

function fractionUnavailableMessage(numerator: unknown, denominator: unknown): string {
  if (!isValidCount(numerator) || !isValidCount(denominator)) {
    return 'Count fraction unavailable: invalid count data.'
  }
  if (denominator === 0) return 'Count fraction unavailable: denominator is zero.'
  if (numerator > denominator) return 'Count fraction unavailable: winning count exceeds denominator.'
  return ''
}

function hasSourceRateCountMismatch(rate: unknown, numerator: unknown, denominator: unknown): boolean {
  if (
    !isValidRate(rate) ||
    !isValidCount(numerator) ||
    !isValidCount(denominator) ||
    denominator === 0 ||
    numerator > denominator
  ) {
    return false
  }
  // Rates are shown to one decimal place, so differences within half of that
  // percentage-point step are consistent with the displayed precision.
  return Math.abs(rate - numerator / denominator) > 0.0005
}

function formatTierCounts(items: Array<{ prize_tier: string; count: number }>): string {
  const won = items.filter((item) => item.count > 0)
  return won.length ? won.map((item) => `${item.prize_tier}: ${item.count.toLocaleString()}`).join(' · ') : 'No wins'
}

function selectStrategy(strategyId: string): void {
  selectedStrategyId.value = strategyId
  clearSelectedMetrics()
  if (selectedRunId.value && strategyId) void loadSelectedMetrics(selectedRunId.value, strategyId)
}

function changeStrategyPage(delta: number): void {
  if (!strategiesPage.value) return
  const nextOffset = strategyOffset.value + delta * PAGE_SIZE
  if (nextOffset < 0 || nextOffset >= strategiesPage.value.total_count) return
  if (selectedRunId.value) void loadStrategies(selectedRunId.value, nextOffset)
}

function mapState(error: unknown): State {
  if (error instanceof P638HistoricalRequestError) {
    if (error.kind === 'NOT_CONFIGURED') return 'not-configured'
    if (error.kind === 'UNAVAILABLE' || error.kind === 'MALFORMED_RESPONSE') return 'unavailable'
  }
  return 'error'
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : 'P638 Strategy Analysis could not load.'
}

function isAbort(error: unknown): boolean {
  return (error instanceof DOMException || error instanceof Error) && error.name === 'AbortError'
}

function formatCount(value: unknown): string {
  return isValidCount(value) ? value.toLocaleString() : 'Unavailable'
}

function distributionText(items: Array<{ value: number; count: number }>): string {
  return items.map((item) => `${item.value}: ${item.count.toLocaleString()}`).join(' · ') || '—'
}

onMounted(() => {
  mounted = true
  void loadRuns()
  void loadRankings()
})

onBeforeUnmount(() => {
  mounted = false
  runsController?.abort()
  strategyController?.abort()
  aggregateMetricsController?.abort()
  selectedMetricsController?.abort()
  aggregateMetricsGeneration += 1
  selectedMetricsGeneration += 1
  rankingsController?.abort()
})
</script>

<template>
  <section class="workspace-page" aria-labelledby="p638-analysis-title">
    <header class="page-heading p638-page-heading">
      <div>
        <p class="eyebrow">Registry coverage · descriptive statistics</p>
        <h1 id="p638-analysis-title">P638 Strategy Analysis</h1>
        <p class="page-intro">
          The registry snapshot describes P638 strategy identities. The ranking table uses the
          registered current ranking set returned by the API. Historical statistics are
          descriptive and are not a forecast, rank guarantee, or recommendation.
        </p>
      </div>
      <div class="scope-card"><span>Ranking scope</span><strong>{{ rankingsPage?.items.length ?? '—' }} strategy rows</strong><small>Registered current ranking set</small></div>
    </header>

    <section aria-labelledby="p638-ranking-title" class="panel p638-ranking-panel">
      <div class="panel__heading">
        <div>
          <p class="step-label">Registered current ranking</p>
          <h2 id="p638-ranking-title">Current strategy set prize ranking</h2>
        </div>
        <button class="button button--quiet" type="button" @click="loadRankings">Refresh</button>
      </div>
      <p class="panel__note">
        Historical winning rank describes past replay only and does not guarantee future
        winning.
      </p>
      <p v-if="rankingsPage" class="panel__note" data-testid="p638-ranking-source">
        Ranking source Run {{ rankingsPage.run_id }} · current ranking rows {{ rankingsPage.items.length }} · selection cutoff draw {{ rankingsPage.selection_end_draw_id }}.
      </p>
      <p v-if="rankingsPage?.hidden_draw_count" class="panel__note" data-testid="p638-ranking-hidden-draws">
        另有 {{ rankingsPage.hidden_draw_count }} 期不顯示（只顯示至挑選期終點 {{ rankingsPage.selection_end_draw_id }}）。
      </p>
      <p v-if="rankingsState === 'loading'" class="state-panel">Loading the registered current ranking…</p>
      <div v-else-if="rankingsState === 'not-configured'" class="state-panel state-panel--warning">
        <p>The registered current ranking is not configured for this local runtime.</p>
      </div>
      <div v-else-if="rankingsState === 'unavailable' || rankingsState === 'error'" class="state-panel state-panel--error">
        <p>{{ rankingsMessage }}</p>
        <button class="button button--quiet" type="button" @click="loadRankings">Retry</button>
      </div>
      <p v-else-if="rankingsState === 'empty'" class="state-panel">No registered current ranking run is available yet.</p>
      <div v-else-if="rankingsPage" class="table-wrap">
        <table>
          <caption>{{ rankingsPage.items.length }} registered current strategies ranked by historical winning-target rate</caption>
          <thead>
            <tr>
              <th>Rank</th>
              <th>Strategy</th>
              <th>Tickets</th>
              <th>Eligible draws</th>
              <th>Winning draws</th>
              <th>Winning-target rate</th>
              <th>Ticket win rate</th>
              <th>Highest tier</th>
              <th>Prize tier distribution</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in rankingsPage.items" :key="row.strategy_id">
              <td><strong>{{ row.rank }}</strong></td>
              <td><strong>{{ row.strategy_id }}</strong><small>{{ row.strategy_version }}</small></td>
              <td>{{ row.native_ticket_count }}</td>
              <td>{{ formatCount(row.eligible_target_count) }}</td>
              <td>{{ formatCount(row.winning_target_count) }}</td>
              <td>
                {{ formatRate(row.winning_target_rate) }}
                <small>({{ formatFraction(row.winning_target_count, row.eligible_target_count) }})</small>
                <small
                  v-if="fractionUnavailableMessage(row.winning_target_count, row.eligible_target_count)"
                  class="table-note"
                  role="status"
                >
                  {{ fractionUnavailableMessage(row.winning_target_count, row.eligible_target_count) }}
                </small>
                <small
                  v-if="hasSourceRateCountMismatch(row.winning_target_rate, row.winning_target_count, row.eligible_target_count)"
                  class="table-note source-rate-mismatch"
                  role="status"
                >
                  Source rate/count mismatch
                </small>
              </td>
              <td>
                {{ formatRate(row.ticket_winning_rate) }}
                <small>({{ formatFraction(row.winning_ticket_count, row.total_complete_ticket_count) }})</small>
                <small
                  v-if="fractionUnavailableMessage(row.winning_ticket_count, row.total_complete_ticket_count)"
                  class="table-note"
                  role="status"
                >
                  {{ fractionUnavailableMessage(row.winning_ticket_count, row.total_complete_ticket_count) }}
                </small>
                <small
                  v-if="hasSourceRateCountMismatch(row.ticket_winning_rate, row.winning_ticket_count, row.total_complete_ticket_count)"
                  class="table-note source-rate-mismatch"
                  role="status"
                >
                  Source rate/count mismatch
                </small>
              </td>
              <td>{{ row.highest_prize_tier_achieved ?? 'No wins' }}</td>
              <td><small>{{ formatTierCounts(row.prize_tier_counts) }}</small></td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <p v-if="runsState === 'loading'" class="state-panel">Loading P638 analysis runs…</p>
    <div v-else-if="runsState === 'not-configured'" class="state-panel state-panel--warning"><p>Historical Results storage is not configured for this local runtime.</p></div>
    <div v-else-if="runsState === 'unavailable' || runsState === 'error'" class="state-panel state-panel--error"><p>{{ runsMessage }}</p><button class="button button--quiet" type="button" @click="loadRuns">Retry</button></div>
    <p v-else-if="runsState === 'empty'" class="state-panel">No completed P638 analysis run is available.</p>

    <template v-else-if="runsPage && runsPage.items.length">
      <article class="panel">
        <div class="panel__heading"><div><p class="step-label">Frozen source</p><h2>Analysis run</h2></div><button class="button button--quiet" type="button" @click="loadRuns">Refresh</button></div>
        <label class="filter-field"><span>Historical run</span><select v-model="selectedRunId" @change="loadSelectedRun(selectedRunId)"><option v-for="run in runsPage.items" :key="run.run_id" :value="run.run_id">{{ run.run_id }} · {{ run.source_run_id }}</option></select></label>
        <p v-if="selectedRun" class="panel__note">Source replay <code>{{ selectedRun.source_replay_sha256 }}</code> · draw authority <code>{{ selectedRun.source_draw_db_sha256 }}</code> · SSOT <code>{{ selectedRun.second_zone_ssot_version }}</code></p>
      </article>

      <MultiWindowSuccessWindowsPanel lottery="P638" :run-id="selectedRunId" />

      <div v-if="aggregateMetricsState === 'loading'" class="state-panel">Loading aggregate P638 statistics…</div>
      <div v-else-if="aggregateMetricsState === 'not-configured'" class="state-panel state-panel--warning"><p>Aggregate P638 metrics are not configured for this local runtime.</p></div>
      <div v-else-if="aggregateMetricsState === 'unavailable' || aggregateMetricsState === 'error'" class="state-panel state-panel--error"><p>{{ aggregateMetricsMessage }}</p><button class="button button--quiet" type="button" @click="loadAggregateMetrics(selectedRunId)">Retry</button></div>
      <template v-else-if="metrics">
        <div class="section-heading p638-section-heading"><div><p class="step-label">Run aggregate</p><h2>Descriptive coverage</h2></div><span class="table-note">P638 only · no predictive interpretation</span></div>
        <p v-if="metrics?.hidden_draw_count" class="panel__note" data-testid="p638-metrics-hidden-draws">
          另有 {{ metrics.hidden_draw_count }} 期不顯示（只顯示至挑選期終點 {{ metrics.selection_end_draw_id }}）。
        </p>
        <div class="metric-grid metric-grid--p638"><div><span>Targets</span><strong>{{ formatCount(metrics.target_count) }}</strong></div><div><span>Complete</span><strong>{{ formatCount(metrics.complete_target_count) }}</strong></div><div><span>Excluded</span><strong>{{ formatCount(metrics.excluded_target_count) }}</strong></div><div><span>Failed</span><strong>{{ formatCount(metrics.failed_target_count) }}</strong></div><div><span>Tickets</span><strong>{{ formatCount(metrics.ticket_count) }}</strong></div><div><span>4+ + zone 2</span><strong>{{ formatCount(metrics.combined_zone1_4plus_zone2_hit_count) }}</strong></div></div>
        <div class="workspace-grid workspace-grid--p638"><article class="panel"><p class="step-label">Zone 1 hit distribution</p><h2>Stored comparisons</h2><p class="distribution-line">{{ distributionText(metrics.zone1_hit_distribution) }}</p></article><article class="panel"><p class="step-label">Zone 2 distribution</p><h2>Stored comparisons</h2><p class="distribution-line">{{ distributionText(metrics.zone2_hit_distribution) }}</p></article></div>
      </template>

      <div class="section-heading p638-section-heading"><div><p class="step-label">Registry snapshot</p><h2>All identities and replay coverage</h2></div><span class="table-note">{{ strategiesPage?.total_count ?? 0 }} identities</span></div>
      <div v-if="strategiesState === 'loading'" class="state-panel">Loading the strategy ledger…</div>
      <div v-else-if="strategiesState === 'unavailable' || strategiesState === 'error'" class="state-panel state-panel--error"><p>{{ strategiesMessage }}</p><button class="button button--quiet" type="button" @click="loadStrategies(selectedRunId, strategyOffset)">Retry</button></div>
      <p v-else-if="strategiesState === 'empty'" class="state-panel">The P638 identity ledger is empty.</p>
      <template v-else-if="strategiesPage">
        <div class="table-wrap"><table><caption>Versioned P638 strategy identities</caption><thead><tr><th>Identity</th><th>Lifecycle / replay</th><th>Contracts</th><th>Coverage</th><th>Provenance</th><th>Analysis</th></tr></thead><tbody>
          <tr v-for="strategy in strategiesPage.items" :key="strategy.strategy_snapshot_id"><td><strong>{{ strategy.strategy_id }}</strong><small>{{ strategy.display_label }}</small><small>{{ strategy.strategy_version }}</small></td><td>{{ strategy.lifecycle_status }}<small>{{ strategy.replay_status }}</small></td><td>{{ strategy.zone1_contract }}<small>{{ strategy.zone2_contract }}</small></td><td>{{ formatCount(strategy.complete_target_count) }} complete<small>{{ formatCount(strategy.excluded_target_count) }} excluded · {{ formatCount(strategy.ticket_count) }} tickets</small></td><td><code>{{ strategy.source_paths.join(' · ') }}</code><small>{{ strategy.provenance }}</small></td><td><button class="button button--quiet" type="button" @click="selectStrategy(strategy.strategy_id)">Analyse</button></td></tr>
        </tbody></table></div>
        <div class="pagination p638-pagination"><button class="button button--quiet" type="button" :disabled="strategyOffset === 0" @click="changeStrategyPage(-1)">Previous</button><span>Page {{ strategyPageNumber }} / {{ strategyPageCount }}</span><button class="button button--quiet" type="button" :disabled="strategyOffset + PAGE_SIZE >= strategiesPage.total_count" @click="changeStrategyPage(1)">Next</button></div>
      </template>

      <div v-if="selectedStrategy" class="panel p638-detail-panel" aria-live="polite">
        <div class="panel__heading"><div><p class="step-label">Selected identity</p><h2>{{ selectedStrategy.strategy_id }}</h2></div><span class="status-pill status-pill--complete">{{ selectedStrategy.replay_status }}</span></div>
        <p class="panel__note">{{ selectedStrategy.display_label }} · {{ selectedStrategy.strategy_version }} · {{ selectedStrategy.zone1_contract }} + {{ selectedStrategy.zone2_contract }}. Metrics describe stored replay rows only.</p>
        <div v-if="selectedMetrics" class="metric-grid metric-grid--p638"><div><span>Targets</span><strong>{{ formatCount(selectedMetrics.target_count) }}</strong></div><div><span>Complete</span><strong>{{ formatCount(selectedMetrics.complete_target_count) }}</strong></div><div><span>Excluded</span><strong>{{ formatCount(selectedMetrics.excluded_target_count) }}</strong></div><div><span>Tickets</span><strong>{{ formatCount(selectedMetrics.ticket_count) }}</strong></div><div><span>4+ + zone 2</span><strong>{{ formatCount(selectedMetrics.combined_zone1_4plus_zone2_hit_count) }}</strong></div><div><span>Draw range</span><strong>{{ selectedMetrics.first_draw_number ?? '—' }} → {{ selectedMetrics.last_draw_number ?? '—' }}</strong></div></div>
        <p v-if="selectedMetricsState === 'loading'" class="state-panel">Loading identity metrics…</p>
        <div v-else-if="selectedMetricsState === 'not-configured'" class="state-panel state-panel--warning"><p>Identity metrics are not configured for this local runtime.</p></div>
        <div v-else-if="selectedMetricsState === 'unavailable' || selectedMetricsState === 'error'" class="state-panel state-panel--error"><p>{{ selectedMetricsMessage || 'Identity metrics are unavailable.' }}</p><button class="button button--quiet" type="button" @click="loadSelectedMetrics(selectedRunId, selectedStrategyId)">Retry</button></div>
        <p v-else-if="!selectedMetrics" class="state-panel state-panel--error">Identity metrics are unavailable.</p>
      </div>
    </template>
  </section>
</template>
