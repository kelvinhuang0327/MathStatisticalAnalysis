<script setup lang="ts">
import { onBeforeUnmount, ref, shallowRef, watch } from 'vue'
import type { LotteryType, RankingWindow } from '../../api/rankingPreview'

type Exclusion = Record<string, unknown> & {
  strategy_id: string; strategy_version: string; execution_version: string
  dataset_identity: string; run_id: string; scope_status: string
  ticket_count: number | null; ranking_exclusion_reason: string; target_ids: string[]
}
type Snapshot = { lottery: LotteryType; window: RankingWindow; rows: Exclusion[]; capturedAt: string }

const emit = defineEmits<{ saved: [] }>()
const lottery = ref<LotteryType>('BIG_LOTTO')
const windowSize = ref<RankingWindow>('RECENT_300')
const snapshot = shallowRef<Snapshot | null>(null)
const loading = ref(false)
const saving = ref(false)
const error = ref('')
const message = ref('')
const scopes = new Set(['MANIFEST', 'OUTSIDE_MANIFEST', 'UNLINKED', 'WINDOW_UNDETERMINED'])
const reasons = new Set(['NO_MANIFEST', 'CUTOFF_UNKNOWN', 'SOURCE_UNKNOWN', 'CONFIRMED_FUTURE_PARAMETERS'])
let generation = 0
let loadController: AbortController | undefined

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}
function checkedRows(payload: unknown, selectedLottery: LotteryType, selectedWindow: RankingWindow): Exclusion[] {
  if (!isObject(payload) || payload.lottery_type !== selectedLottery || payload.window !== selectedWindow ||
      !Array.isArray(payload.excluded_items)) throw new Error('回應的彩種、窗口或排除清單無法核對。')
  const identities = new Set<string>()
  return payload.excluded_items.map((item: unknown) => {
    if (!isObject(item)) throw new Error('排除清單格式無效。')
    const fields = ['strategy_id', 'strategy_version', 'execution_version', 'dataset_identity', 'run_id', 'scope_status'] as const
    if (!fields.every((key) => typeof item[key] === 'string' && (item[key] as string).trim()) ||
        !scopes.has(item.scope_status as string) || !reasons.has(item.ranking_exclusion_reason as string) ||
        !(item.ticket_count === null || (typeof item.ticket_count === 'number' && Number.isSafeInteger(item.ticket_count) && item.ticket_count > 0)) ||
        !Array.isArray(item.target_ids) || !item.target_ids.every((value) => typeof value === 'string' && /^[0-9]{9}$/.test(value) && value !== '000000000') ||
        new Set(item.target_ids).size !== item.target_ids.length ||
        (item.lottery_type !== undefined && item.lottery_type !== selectedLottery) ||
        (item.evaluation_window !== undefined && item.evaluation_window !== selectedWindow) ||
        (item.exclusion_reason !== undefined && item.exclusion_reason !== item.ranking_exclusion_reason)) {
      throw new Error('排除列身分或原因不足，無法安全保存。')
    }
    const key = JSON.stringify([selectedLottery, selectedWindow, ...fields.map((field) => item[field]), item.ticket_count])
    if (identities.has(key)) throw new Error('排除清單含重複的完整識別，無法安全保存。')
    identities.add(key)
    return item as Exclusion
  })
}

watch([lottery, windowSize], () => {
  ++generation
  loadController?.abort()
  snapshot.value = null
  error.value = ''
  message.value = ''
  loading.value = false
})
onBeforeUnmount(() => { ++generation; loadController?.abort() })

async function inspect(): Promise<void> {
  if (loading.value || saving.value) return
  const current = ++generation
  const selectedLottery = lottery.value
  const selectedWindow = windowSize.value
  const controller = new AbortController()
  loadController = controller
  snapshot.value = null
  error.value = ''
  message.value = ''
  loading.value = true
  try {
    const params = new URLSearchParams({ lottery_type: selectedLottery, window: selectedWindow, include_excluded: 'true' })
    const response = await fetch(`/api/v1/replay-backfill/official-ranking?${params}`, { method: 'GET', signal: controller.signal })
    if (!response.ok) throw new Error(`排行讀取失敗（HTTP ${response.status}）。`)
    const data: unknown = await response.json()
    const rows = checkedRows(data, selectedLottery, selectedWindow)
    if (current === generation && !controller.signal.aborted) {
      snapshot.value = { lottery: selectedLottery, window: selectedWindow, rows, capturedAt: new Date().toISOString() }
    }
  } catch (cause) {
    if (current === generation && !controller.signal.aborted) error.value = cause instanceof Error ? cause.message : '無法讀取排除清單。'
  } finally {
    if (current === generation) loading.value = false
  }
}

async function save(): Promise<void> {
  const current = generation
  const selected = snapshot.value
  if (!selected || !selected.rows.length || loading.value || saving.value) return
  saving.value = true
  error.value = ''
  message.value = ''
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), 10_000)
  try {
    const items = selected.rows.map((row) => ({ ...row, lottery_type: selected.lottery,
      evaluation_window: selected.window, exclusion_reason: row.ranking_exclusion_reason,
      archive_captured_at: selected.capturedAt }))
    const response = await fetch('/api/experiment-results/ranking-exclusions', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ archive_version: 2, items }), signal: controller.signal,
    })
    if (!response.ok) throw new Error(`HTTP ${response.status}`)
    const result: unknown = await response.json()
    if (!isObject(result) || result.written !== items.length) throw new Error('儲存回應筆數無法核對')
    if (current === generation) {
      message.value = `已保存 ${items.length} 筆至實驗區。`
      emit('saved')
    }
  } catch (cause) {
    if (current === generation) {
      const reason = controller.signal.aborted ? '逾時' : cause instanceof Error ? cause.message : '連線失敗'
      error.value = `無法確認是否保存（${reason}），請先重新查看實驗結果。`
    }
  } finally {
    clearTimeout(timer)
    saving.value = false
  }
}
</script>

<template>
  <section aria-labelledby="exclusion-archive-title" data-testid="exclusion-archive">
    <details>
      <summary id="exclusion-archive-title">手動保存排行排除紀錄</summary>
      <p>先讀取並核對目前彩種與窗口的排除列；只有按下保存才會寫入實驗區。舊版紀錄保留，不會自動合併。</p>
      <label>彩種 <select v-model="lottery" data-testid="archive-lottery" :disabled="saving"><option value="BIG_LOTTO">大樂透</option><option value="DAILY_539">今彩539</option><option value="POWER_LOTTO">威力彩</option></select></label>
      <label>窗口 <select v-model="windowSize" data-testid="archive-window" :disabled="saving"><option value="FULL">全期</option><option value="RECENT_750">近750期</option><option value="RECENT_300">近300期</option><option value="RECENT_50">近50期</option></select></label>
      <button type="button" data-testid="inspect-exclusions" :disabled="loading || saving" @click="inspect">{{ loading ? '讀取中…' : '讀取排除清單' }}</button>
      <p v-if="error" role="alert">{{ error }}</p>
      <p v-if="message" role="status">{{ message }}</p>
      <template v-if="snapshot">
        <p data-testid="archive-snapshot">{{ snapshot.lottery }}／{{ snapshot.window }}：{{ snapshot.rows.length }} 筆；瀏覽器取得時間 {{ snapshot.capturedAt }}。保存的是這次讀取的快照。</p>
        <details v-if="snapshot.rows.length"><summary>檢視這些排除列</summary><ul><li v-for="(row, index) in snapshot.rows" :key="index">{{ row.strategy_id }} @ {{ row.strategy_version }}；{{ row.ticket_count === null ? '注數未知' : `${row.ticket_count} 注` }}；Run {{ row.run_id }}；{{ row.scope_status }}；{{ row.ranking_exclusion_reason }}<br>執行版本 {{ row.execution_version }}；資料身分 {{ row.dataset_identity }}</li></ul></details>
        <button v-if="snapshot.rows.length" type="button" data-testid="save-exclusions" :disabled="saving" @click="save">{{ saving ? '保存中…' : '保存這份清單至實驗區' }}</button>
      </template>
    </details>
  </section>
</template>
