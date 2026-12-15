<script setup lang="ts">
import { onMounted, ref } from 'vue'

type ExperimentRow = {
  strategy_id: string; strategy_version: string; lottery_type: string; evaluation_window: string
  result_kind?: 'EXPERIMENT' | 'RANKING_EXCLUDED'; exclusion_reason?: string
  run_id?: string; unknown_reason?: string | null
  ticket_count?: number | null; success_definition?: string
  success_periods?: number; evaluated_periods?: number; missing_periods?: number
  baseline_rate?: number | null; success_rate: number | null; delta: number | null
  exact_expectation?: number | null; structural_gain: number | null; predictive_gain: number | null
}
const rows = ref<ExperimentRow[]>([])
const error = ref('')
const loading = ref(true)
const percent = (value: number | null) => value === null ? '未提供' : `${(value * 100).toFixed(2)}%`
onMounted(async () => {
  try {
    const response = await fetch('/api/experiment-results')
    if (!response.ok) throw new Error('載入失敗')
    const data = await response.json() as { items: ExperimentRow[] }
    rows.value = data.items
  } catch {
    error.value = '無法載入實驗結果。'
  } finally {
    loading.value = false
  }
})
</script>

<template>
  <section aria-label="實驗結果（未併入正式庫）" data-testid="experiment-results">
    <h2>實驗結果（未併入正式庫）</h2>
    <p v-if="loading">載入中…</p>
    <p v-else-if="error" role="alert">{{ error }}</p>
    <p v-else-if="rows.length === 0">目前沒有實驗結果。</p>
    <div v-else style="overflow-x: auto">
      <table>
        <thead><tr><th>策略／版本</th><th>彩種</th><th>評估窗</th><th>結果類型／排除原因</th><th>執行批次</th><th>票數</th><th>成功定義</th><th>成功期數</th><th>評估期數</th><th>缺漏</th><th>成功率</th><th>基準成功率</th><th>差值</th><th>精確期望</th><th>結構增益</th><th>預測增益</th></tr></thead>
        <tbody><tr v-for="row in rows" :key="JSON.stringify([row.strategy_id, row.strategy_version, row.lottery_type, row.evaluation_window, row.run_id])">
          <td>{{ row.strategy_id }} / {{ row.strategy_version }}</td><td>{{ row.lottery_type }}</td><td>{{ row.evaluation_window }}</td><td>{{ row.result_kind === 'RANKING_EXCLUDED' ? row.exclusion_reason : '實驗結果' }}<br v-if="row.unknown_reason"><span>{{ row.unknown_reason }}</span></td><td>{{ row.run_id ?? '—' }}</td><td>{{ row.ticket_count ?? '—' }}</td><td>{{ row.success_definition ?? '—' }}</td><td>{{ row.success_periods ?? '—' }}</td><td>{{ row.evaluated_periods ?? '—' }}</td><td>{{ row.missing_periods ?? '—' }}</td><td>{{ percent(row.success_rate) }}</td><td>{{ percent(row.baseline_rate ?? null) }}</td><td>{{ percent(row.delta) }}</td><td>{{ percent(row.exact_expectation ?? null) }}</td><td>{{ percent(row.structural_gain) }}</td><td>{{ percent(row.predictive_gain) }}</td>
        </tr></tbody>
      </table>
    </div>
  </section>
</template>
