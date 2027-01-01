<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { scanReplayCoverage, type CoverageScan, type CoverageScanQuery, type ReplayBackfillLotteryType } from '../../api/replayBackfill'

type CatalogStrategy = {
  lottery_type: ReplayBackfillLotteryType
  strategy_id: string
  strategy_version: string | null
  display_name: string
}
type ScanStrategy = { id: string; version: string }
const props = defineProps<{ lotteryType: ReplayBackfillLotteryType; availableStrategies?: readonly CatalogStrategy[] }>()
const startDate = ref('')
const endDate = ref('')
const strategies = ref(Array.from({ length: 5 }, () => ({ id: '', version: '' })))
const strategyFilter = ref('')
const catalogOptions = computed(() => {
  const identities = new Map<string, CatalogStrategy & { strategy_version: string }>()
  for (const row of props.availableStrategies ?? []) {
    if (row.lottery_type !== props.lotteryType || !row.strategy_id.trim() || !row.strategy_version?.trim() ||
        row.strategy_id !== row.strategy_id.trim() || row.strategy_version !== row.strategy_version.trim() ||
        row.strategy_id.length > 200 || row.strategy_version.length > 200) continue
    const item = { ...row, strategy_version: row.strategy_version }
    identities.set(JSON.stringify([item.strategy_id, item.strategy_version]), item)
  }
  return [...identities.values()].sort((a, b) =>
    a.display_name.localeCompare(b.display_name, 'zh-Hant') ||
    a.strategy_id.localeCompare(b.strategy_id) || a.strategy_version.localeCompare(b.strategy_version),
  )
})
function strategyKey(strategy: ScanStrategy): string {
  return JSON.stringify([strategy.id, strategy.version])
}
function selectedStrategyKey(strategy: ScanStrategy): string {
  const key = strategyKey(strategy)
  return catalogOptions.value.some((item) => JSON.stringify([item.strategy_id, item.strategy_version]) === key) ? key : ''
}
function optionsFor(strategy: ScanStrategy) {
  const search = strategyFilter.value.trim().toLocaleLowerCase()
  return catalogOptions.value.filter((item) =>
    strategyKey(strategy) === JSON.stringify([item.strategy_id, item.strategy_version]) ||
    !search || `${item.display_name} ${item.strategy_id} ${item.strategy_version}`.toLocaleLowerCase().includes(search),
  )
}
function selectStrategy(index: number, event: Event) {
  const key = (event.target as HTMLSelectElement).value
  const chosen = catalogOptions.value.find((item) =>
    JSON.stringify([item.strategy_id, item.strategy_version]) === key,
  )
  if (chosen) strategies.value[index] = { id: chosen.strategy_id, version: chosen.strategy_version }
}
const result = ref<CoverageScan | null>(null)
const state = ref<'idle' | 'loading' | 'ready' | 'error'>('idle')
const error = ref('')
const limit = 20
let sequence = 0
let controller: AbortController | undefined
function invalidate() {
  sequence++
  controller?.abort()
  result.value = null
  state.value = 'idle'
  error.value = ''
}
watch([startDate, endDate, strategies], invalidate, { deep: true, flush: 'sync' })
watch(() => props.lotteryType, () => {
  strategies.value = Array.from({ length: 5 }, () => ({ id: '', version: '' }))
  strategyFilter.value = ''
  invalidate()
}, { flush: 'sync' })
onBeforeUnmount(invalidate)
async function load(offset = 0) {
  const token = ++sequence
  controller?.abort()
  controller = new AbortController()
  state.value = 'loading'
  error.value = ''
  const query: CoverageScanQuery = { lotteryType: props.lotteryType, startDate: startDate.value, endDate: endDate.value, strategies: strategies.value.map(s => ({ ...s })), limit, offset }
  try {
    const response = await scanReplayCoverage(query, controller.signal)
    if (token !== sequence) return
    result.value = response
    state.value = 'ready'
  } catch (e) {
    if (token !== sequence) return
    result.value = null
    error.value = e instanceof Error ? e.message : '掃描失敗'
    state.value = 'error'
  }
}
</script>
<template>
  <section class="panel replay-backfill-section" aria-labelledby="scan-title" data-testid="coverage-scan">
    <h3 id="scan-title">缺期掃描</h3>
    <p>彩種：{{ lotteryType }}；每組策略以來源期數為分母。目前一次掃描需要五組不同策略。</p>
    <form @submit.prevent="load(0)">
      <label>開始日期 <input v-model="startDate" type="date" aria-label="掃描開始日期"></label>
      <label>結束日期 <input v-model="endDate" type="date" aria-label="掃描結束日期"></label>
      <label>搜尋已載入策略 <input v-model="strategyFilter" type="search" aria-label="搜尋掃描策略" placeholder="輸入名稱、ID 或版本"></label>
      <p>選項來自本頁已載入的策略清冊；也可以直接輸入 ID 和版本。</p>
      <div v-for="(strategy, index) in strategies" :key="index">
        <label>從清冊選擇策略 {{ index + 1 }}
          <select :value="selectedStrategyKey(strategy)" :aria-label="`從清冊選擇策略 ${index + 1}`" @change="selectStrategy(index, $event)">
            <option value="" disabled>選擇策略或手動輸入</option>
            <option v-for="item in optionsFor(strategy)" :key="JSON.stringify([item.strategy_id, item.strategy_version])" :value="JSON.stringify([item.strategy_id, item.strategy_version])">
              {{ item.display_name }} · {{ item.strategy_version }} · {{ item.strategy_id }}
            </option>
          </select>
          <small v-if="!selectedStrategyKey(strategy) && (strategy.id.trim() || strategy.version.trim())" class="manual-identity">
            目前輸入：{{ strategy.id.trim() || '未填 ID' }} · {{ strategy.version.trim() || '未填版本' }}
          </small>
        </label>
        <details>
          <summary>手動輸入策略 {{ index + 1 }} ID 和版本</summary>
          <label>策略 {{ index + 1 }} ID <input v-model="strategy.id" :aria-label="`策略 ${index + 1} ID`"></label>
          <label>版本 <input v-model="strategy.version" :aria-label="`策略 ${index + 1} 版本`"></label>
        </details>
      </div>
      <button type="submit">掃描</button>
    </form>
    <p v-if="state === 'loading'" role="status">正在掃描…</p>
    <p v-if="state === 'error'" role="alert">{{ error }}</p>
    <template v-if="result && state === 'ready'">
      <p>掃描只涵蓋挑選期內可見的來源期別，期別上限 {{ result.selection_end_draw_id }}；不能據此判斷是否同步到最新開獎。</p>
      <p v-if="result.source_target_count === 0">此範圍沒有可見來源期別，無法計算覆蓋率或判斷是否缺期。</p>
      <template v-else>
        <p>可見來源期別日期：{{ result.window_start_date }} ～ {{ result.window_end_date }}。</p>
        <p>來源期數 {{ result.source_target_count }}；預期 cell {{ result.expected_cell_count }}；完成 {{ result.complete_cell_count }}／{{ result.expected_cell_count }}；未完成 {{ result.incomplete_cell_count }}／{{ result.expected_cell_count }}；覆蓋 {{ result.complete_coverage_percent.toFixed(1) }}%；orphan {{ result.orphan_replay_row_count }}。</p>
        <ul><li v-for="(counts, key) in result.strategy_counts" :key="key">{{ key }}：完成 {{ counts.complete }}／{{ result.source_target_count }}，缺口 {{ counts.incomplete }}／{{ result.source_target_count }}</li></ul>
        <p v-if="!result.items.length">此頁沒有缺口。</p>
        <table v-else><thead><tr><th>期號</th><th>日期</th><th>策略</th><th>版本</th><th>狀態</th><th>原因</th></tr></thead><tbody><tr v-for="item in result.items" :key="`${item.target_draw_id}-${item.strategy_id}`"><td>{{ item.target_draw_id }}</td><td>{{ item.target_draw_date }}</td><td>{{ item.strategy_id }}</td><td>{{ item.strategy_version }}</td><td>{{ item.status }}</td><td>{{ item.reason }}</td></tr></tbody></table>
        <p>缺口 {{ result.total_count }} 筆；位移 {{ result.offset }}；本頁 {{ result.items.length }} 筆。</p>
        <button type="button" :disabled="result.offset === 0" @click="load(Math.max(0, result.offset - limit))">上一頁</button>
        <button type="button" :disabled="result.next_offset === null" @click="load(result.next_offset ?? 0)">下一頁</button>
      </template>
    </template>
  </section>
</template>
<style scoped>
form { display: grid; gap: 0.5rem; }
form div { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 0.5rem 1rem; align-items: end; }
details label { display: block; margin-top: 0.35rem; }
input, select { color: #172033; background: #fff; border: 1px solid #aab4c4; border-radius: 4px; padding: 0.35rem; max-width: 100%; }
form div > label { display: grid; gap: 0.3rem; min-width: 0; }
select { width: 100%; text-overflow: ellipsis; }
.manual-identity { overflow-wrap: anywhere; }
button { color: #172033; background: #fff; border: 1px solid #aab4c4; border-radius: 4px; padding: 0.4rem 0.8rem; }
button:disabled { color: #616a78; background: #d5dbe3; }
@media (max-width: 640px) {
  form div { grid-template-columns: minmax(0, 1fr); }
}
</style>
