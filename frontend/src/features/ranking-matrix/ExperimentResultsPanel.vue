<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import RankingExclusionArchive from './RankingExclusionArchive.vue'

type ExperimentRow = {
  strategy_id: string; strategy_version: string; lottery_type: string; evaluation_window: string
  result_kind?: 'EXPERIMENT' | 'RANKING_EXCLUDED'; exclusion_reason?: string
  run_id?: string; unknown_reason?: string | null
  ticket_count?: number | null; success_definition?: string
  success_periods?: number; evaluated_periods?: number; missing_periods?: number
  baseline_rate?: number | null; success_rate: number | null; delta: number | null
  exact_expectation?: number | null; structural_gain: number | null; predictive_gain: number | null
  archive_version?: 1 | 2; archive_identity?: string | null
  execution_version?: string; dataset_identity?: string; scope_status?: string
  archive_captured_at?: string
}
const rows = ref<ExperimentRow[]>([])
const error = ref('')
const loading = ref(true)
const canArchive = import.meta.env.VITE_RANKING_READONLY_PREVIEW !== 'true'
let generation = 0
const percent = (value: number | null) => value === null ? '未提供' : `${(value * 100).toFixed(2)}%`
async function loadResults(): Promise<void> {
  const current = ++generation
  loading.value = true
  error.value = ''
  try {
    const response = await fetch('/api/experiment-results')
    if (!response.ok) throw new Error('載入失敗')
    const data = await response.json() as { items: ExperimentRow[] }
    if (current === generation) rows.value = data.items
  } catch {
    if (current === generation) error.value = '無法載入實驗結果。'
  } finally {
    if (current === generation) loading.value = false
  }
}
onMounted(() => { void loadResults() })
onBeforeUnmount(() => { ++generation })
</script>

<template>
  <section aria-label="實驗結果（未併入正式庫）" data-testid="experiment-results">
    <h2>實驗結果（未併入正式庫）</h2>
    <RankingExclusionArchive v-if="canArchive" @saved="loadResults" />
    <p v-if="loading">載入中…</p>
    <p v-else-if="error" role="alert">{{ error }}</p>
    <p v-else-if="rows.length === 0">目前沒有實驗結果。</p>
    <div v-else style="overflow-x: auto">
      <table>
        <thead><tr><th>策略／版本</th><th>彩種</th><th>評估窗</th><th>結果類型／排除原因</th><th>執行批次</th><th>票數</th><th>成功定義</th><th>成功期數</th><th>評估期數</th><th>缺漏</th><th>成功率</th><th>基準成功率</th><th>差值</th><th>精確期望</th><th>結構增益</th><th>預測增益</th></tr></thead>
        <tbody><tr v-for="row in rows" :key="JSON.stringify([row.result_kind, row.strategy_id, row.strategy_version, row.lottery_type, row.evaluation_window, row.run_id, row.archive_version, row.archive_identity])">
          <td>{{ row.strategy_id }} / {{ row.strategy_version }}</td><td>{{ row.lottery_type }}</td><td>{{ row.evaluation_window }}</td><td>{{ row.result_kind === 'RANKING_EXCLUDED' ? row.exclusion_reason : '實驗結果' }}<template v-if="row.result_kind === 'RANKING_EXCLUDED'"><br>{{ row.archive_version === 2 ? '完整識別紀錄' : '舊紀錄（識別未完整核對）' }}</template><br v-if="row.unknown_reason"><span>{{ row.unknown_reason }}</span></td><td>{{ row.run_id ?? '—' }}<template v-if="row.archive_version === 2"><br>執行版本 {{ row.execution_version }}<br>資料身分 {{ row.dataset_identity }}<br>範圍 {{ row.scope_status }}<br v-if="row.archive_captured_at"><span v-if="row.archive_captured_at">瀏覽器取得 {{ row.archive_captured_at }}</span></template></td><td>{{ row.ticket_count ?? '—' }}</td><td>{{ row.success_definition ?? '—' }}</td><td>{{ row.success_periods ?? '—' }}</td><td>{{ row.evaluated_periods ?? '—' }}</td><td>{{ row.missing_periods ?? '—' }}</td><td>{{ percent(row.success_rate) }}</td><td>{{ percent(row.baseline_rate ?? null) }}</td><td>{{ percent(row.delta) }}</td><td>{{ percent(row.exact_expectation ?? null) }}</td><td>{{ percent(row.structural_gain) }}</td><td>{{ percent(row.predictive_gain) }}</td>
        </tr></tbody>
      </table>
    </div>
  </section>
</template>
