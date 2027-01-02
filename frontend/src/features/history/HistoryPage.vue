<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'

import {
  getIngestionRun,
  listIngestionRuns,
  type IngestionRun,
  type IngestionRunDetail,
} from '../../api/drawData'
import {
  HistoricalImportsRequestError,
  listHistoricalImportRuns,
  type HistoricalImportRunPage,
} from '../../api/historicalImports'
import DrawHistoryPage from '../draw-history/DrawHistoryPage.vue'
import { lotteryTypeDisplayLabel } from '../../utils/lotteryDisplayLabel'
import { isOptionalIsoCalendarDate } from '../../utils/isoDate'

type Tab = 'draws' | 'ingestion' | 'imports'
type State = 'loading' | 'ready' | 'empty' | 'error' | 'not-configured'

const activeTab = ref<Tab>('draws')
const runs = ref<IngestionRun[]>([])
const runDetail = ref<IngestionRunDetail | null>(null)
const ingestionState = ref<State>('loading')
const ingestionMessage = ref('')
const imports = ref<HistoricalImportRunPage | null>(null)
const importsState = ref<State>('loading')
const importsMessage = ref('')
const runFilters = reactive({
  status: '',
  operationType: '',
  source: '',
  dateFrom: '',
  dateTo: '',
})
const runDateFiltersValid = computed(
  () =>
    isOptionalIsoCalendarDate(runFilters.dateFrom) &&
    isOptionalIsoCalendarDate(runFilters.dateTo),
)
const runDateFromError = computed(() =>
  runFilters.dateFrom && !isOptionalIsoCalendarDate(runFilters.dateFrom)
    ? '請輸入有效的西元日期，格式為 YYYY-MM-DD。'
    : '',
)
const runDateToError = computed(() =>
  runFilters.dateTo && !isOptionalIsoCalendarDate(runFilters.dateTo)
    ? '請輸入有效的西元日期，格式為 YYYY-MM-DD。'
    : '',
)
let ingestionController: AbortController | undefined
let detailController: AbortController | undefined
let importsController: AbortController | undefined
let ingestionGeneration = 0
let detailGeneration = 0
let importsGeneration = 0
let unmounted = false

async function loadIngestionRuns(): Promise<void> {
  if (!runDateFiltersValid.value) return
  ingestionController?.abort()
  invalidateRunDetail()
  const controller = new AbortController()
  ingestionController = controller
  const generation = ++ingestionGeneration
  ingestionState.value = 'loading'
  ingestionMessage.value = ''
  runDetail.value = null
  try {
    const page = await listIngestionRuns(
      {
        status:
          runFilters.status === 'RUNNING' ||
          runFilters.status === 'SUCCESS' ||
          runFilters.status === 'FAILED'
            ? runFilters.status
            : undefined,
        operationType:
          runFilters.operationType === 'DRAW_CSV_IMPORT' ||
          runFilters.operationType === 'MANUAL_SYNC' ||
          runFilters.operationType === 'MISSING_DRAW_SCAN' ||
          runFilters.operationType === 'BOUNDED_BACKFILL' ||
          runFilters.operationType === 'SCHEDULED_SYNC'
            ? runFilters.operationType
            : undefined,
        source: runFilters.source.trim() || undefined,
        dateFrom: runFilters.dateFrom || undefined,
        dateTo: runFilters.dateTo || undefined,
      },
      controller.signal,
    )
    if (unmounted || generation !== ingestionGeneration) return
    runs.value = page.records
    ingestionState.value = page.records.length ? 'ready' : 'empty'
  } catch (error: unknown) {
    if (unmounted || generation !== ingestionGeneration || isAbort(error)) return
    ingestionState.value = 'error'
    ingestionMessage.value =
      error instanceof Error ? error.message : '無法載入匯入紀錄。'
  }
}

function invalidateRunDetail(): void {
  detailController?.abort()
  detailController = undefined
  detailGeneration += 1
  runDetail.value = null
}

async function showRunDetail(runId: string): Promise<void> {
  detailController?.abort()
  const controller = new AbortController()
  detailController = controller
  const generation = ++detailGeneration
  runDetail.value = null
  try {
    const detail = await getIngestionRun(runId, controller.signal)
    if (unmounted || generation !== detailGeneration) return
    runDetail.value = detail
  } catch (error: unknown) {
    if (unmounted || generation !== detailGeneration || isAbort(error)) return
    ingestionMessage.value =
      error instanceof Error ? error.message : '無法載入匯入紀錄明細。'
  }
}

async function loadHistoricalImports(): Promise<void> {
  importsController?.abort()
  const controller = new AbortController()
  importsController = controller
  const generation = ++importsGeneration
  importsState.value = 'loading'
  importsMessage.value = ''
  try {
    const page = await listHistoricalImportRuns(controller.signal)
    if (unmounted || generation !== importsGeneration) return
    imports.value = page
    importsState.value = page.items.length ? 'ready' : 'empty'
  } catch (error: unknown) {
    if (unmounted || generation !== importsGeneration || isAbort(error)) return
    imports.value = null
    importsState.value =
      error instanceof HistoricalImportsRequestError &&
      error.errorCode?.toUpperCase().includes('NOT_CONFIGURED') === true
        ? 'not-configured'
        : 'error'
    importsMessage.value =
      error instanceof Error ? error.message : '無法載入歷史匯入作業。'
  }
}

function resetRunFilters(): void {
  runFilters.status = ''
  runFilters.operationType = ''
  runFilters.source = ''
  runFilters.dateFrom = ''
  runFilters.dateTo = ''
  void loadIngestionRuns()
}

function formatTimestamp(value: string | null): string {
  if (!value) return '—'
  const parsed = new Date(value)
  return Number.isNaN(parsed.valueOf()) ? value : parsed.toLocaleString('en-US')
}

function isAbort(error: unknown): boolean {
  return (error instanceof DOMException || error instanceof Error) && error.name === 'AbortError'
}

onMounted(() => {
  void loadIngestionRuns()
  void loadHistoricalImports()
})
onBeforeUnmount(() => {
  unmounted = true
  ingestionController?.abort()
  detailController?.abort()
  importsController?.abort()
})
</script>

<template>
  <section class="workspace-page history-workspace" aria-labelledby="history-title">
    <header class="page-heading">
      <div>
        <p class="eyebrow">歷史資料 · 唯讀</p>
        <h1 id="history-title">歷史紀錄</h1>
        <p class="page-intro">
          查詢開獎紀錄、匯入紀錄與歷史匯入作業。此頁僅供查詢，不提供編輯、刪除、回測、預測、排行或策略執行。
        </p>
      </div>
      <div class="scope-card"><span>存取方式</span><strong>唯讀</strong><small>查詢不會變更資料</small></div>
    </header>

    <nav class="tab-list" aria-label="歷史紀錄分類">
      <button class="button" type="button" :aria-pressed="activeTab === 'draws'" @click="activeTab = 'draws'">開獎紀錄</button>
      <button class="button" type="button" :aria-pressed="activeTab === 'ingestion'" @click="activeTab = 'ingestion'">開獎匯入紀錄</button>
      <button class="button" type="button" :aria-pressed="activeTab === 'imports'" @click="activeTab = 'imports'">歷史資料匯入作業</button>
    </nav>

    <DrawHistoryPage v-if="activeTab === 'draws'" />

    <section v-else-if="activeTab === 'ingestion'" aria-labelledby="ingestion-history-title">
      <h2 id="ingestion-history-title">開獎匯入紀錄</h2>
      <form class="panel filter-panel" @submit.prevent="loadIngestionRuns">
        <div class="filter-grid">
          <label><span>狀態</span><select v-model="runFilters.status"><option value="">全部</option><option>RUNNING</option><option>SUCCESS</option><option>FAILED</option></select></label>
          <label><span>作業類型</span><select v-model="runFilters.operationType"><option value="">全部</option><option>DRAW_CSV_IMPORT</option><option>MANUAL_SYNC</option><option>MISSING_DRAW_SCAN</option><option>BOUNDED_BACKFILL</option><option>SCHEDULED_SYNC</option><option>OFFICIAL_SCHEDULE_SYNC</option><option>MANUAL_FUTURE_IDENTITY_SUPPLEMENT</option><option>MANUAL_SCHEDULE_CERTIFICATE</option></select></label>
          <label><span>來源或檔名</span><input v-model="runFilters.source" maxlength="255" /></label>
          <label><span>起始日期</span><input v-model="runFilters.dateFrom" type="text" inputmode="numeric" pattern="[0-9]{4}-[0-9]{2}-[0-9]{2}" maxlength="10" placeholder="YYYY-MM-DD" autocomplete="off" :aria-invalid="runDateFromError ? 'true' : undefined" :aria-describedby="runDateFromError ? 'run-date-from-error' : undefined" /><small v-if="runDateFromError" id="run-date-from-error" class="date-validation-error" role="alert">{{ runDateFromError }}</small></label>
          <label><span>結束日期</span><input v-model="runFilters.dateTo" type="text" inputmode="numeric" pattern="[0-9]{4}-[0-9]{2}-[0-9]{2}" maxlength="10" placeholder="YYYY-MM-DD" autocomplete="off" :aria-invalid="runDateToError ? 'true' : undefined" :aria-describedby="runDateToError ? 'run-date-to-error' : undefined" /><small v-if="runDateToError" id="run-date-to-error" class="date-validation-error" role="alert">{{ runDateToError }}</small></label>
        </div>
        <div class="filter-actions">
          <button class="button button--primary" type="submit" :disabled="!runDateFiltersValid">查詢</button>
          <button class="button button--quiet" type="button" @click="resetRunFilters">清除條件</button>
        </div>
      </form>

      <p v-if="ingestionState === 'loading'" class="state-panel">正在載入匯入紀錄…</p>
      <div v-else-if="ingestionState === 'error'" class="state-panel state-panel--error"><p>{{ ingestionMessage }}</p><button class="button button--quiet" type="button" @click="loadIngestionRuns">重試</button></div>
      <p v-else-if="ingestionState === 'empty'" class="state-panel">沒有符合條件的匯入紀錄。</p>
      <div v-else class="table-wrap">
        <table>
          <caption>開獎匯入紀錄（最新在前）</caption>
          <thead><tr><th>狀態</th><th>作業類型</th><th>來源／檔案</th><th>請求／實際範圍</th><th>筆數</th><th>時間</th><th>明細</th></tr></thead>
          <tbody>
            <tr v-for="run in runs" :key="run.run_id">
              <td>{{ run.status }}</td><td>{{ run.trigger }}</td>
              <td>{{ run.provider ?? run.source_filename }}</td>
              <td>{{ run.requested_start ?? '—' }} → {{ run.requested_end ?? '—' }}<small>{{ run.resolved_start ?? '—' }} → {{ run.resolved_end ?? '—' }}</small></td>
              <td>取得 {{ run.fetched_count }} · 新增 {{ run.inserted_count }} · 重複 {{ run.skipped_count }} · 衝突 {{ run.conflict_count }} · 失敗 {{ run.failed_count }}</td>
              <td>{{ formatTimestamp(run.started_at) }}<small>{{ formatTimestamp(run.completed_at) }}</small></td>
              <td><button class="button button--quiet" type="button" @click="showRunDetail(run.run_id)">查看</button></td>
            </tr>
          </tbody>
        </table>
      </div>

      <article v-if="runDetail" class="panel" aria-labelledby="run-detail-title">
        <h3 id="run-detail-title">匯入明細 <code>{{ runDetail.run.run_id }}</code></h3>
        <p class="run-error-summary" data-testid="run-error-summary">
          <strong>錯誤摘要：</strong>
          {{ runDetail.run.error_summary?.trim() || '未提供錯誤摘要。' }}
        </p>
        <p v-if="runDetail.items_truncated" class="state-panel state-panel--warning">部分結果：總計 {{ runDetail.item_count }} 筆，僅顯示有限筆數。</p>
        <div class="table-wrap">
          <table>
            <caption>明細、衝突與失敗</caption>
            <thead><tr><th>彩種／期號</th><th>來源</th><th>結果</th><th>重複／衝突識別</th><th>處理訊息</th></tr></thead>
            <tbody>
              <tr v-for="item in runDetail.items" :key="`${item.source_row_number}-${item.draw_number}`">
                <td>{{ item.lottery_type ? lotteryTypeDisplayLabel(item.lottery_type) : '—' }} / {{ item.draw_number ?? '—' }}</td>
                <td>{{ item.source ?? '—' }}</td><td>{{ item.disposition }}</td>
                <td><code>{{ item.normalized_record_hash ?? '—' }}</code></td><td>{{ item.message ?? '—' }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </article>
    </section>

    <section v-else aria-labelledby="historical-imports-title">
      <h2 id="historical-imports-title">歷史資料匯入作業</h2>
      <p class="page-intro">此處僅列匯入資訊。「重複匯入」指相同匯入識別的處理，並非策略回測。</p>
      <p v-if="importsState === 'loading'" class="state-panel">正在載入歷史匯入作業…</p>
      <div v-else-if="importsState === 'not-configured'" class="state-panel state-panel--warning"><p>尚未設定歷史結果儲存位置。</p><button class="button button--quiet" type="button" @click="loadHistoricalImports">重試</button></div>
      <div v-else-if="importsState === 'error'" class="state-panel state-panel--error"><p>{{ importsMessage }}</p><button class="button button--quiet" type="button" @click="loadHistoricalImports">重試</button></div>
      <p v-else-if="importsState === 'empty'" class="state-panel">沒有已完成的歷史匯入作業。</p>
      <div v-else-if="imports" class="table-wrap">
        <table>
          <caption>已完成的歷史匯入作業</caption>
          <thead><tr><th>作業</th><th>匯入識別</th><th>來源</th><th>狀態</th><th>筆數</th><th>時間</th><th>重複匯入</th></tr></thead>
          <tbody>
            <tr v-for="run in imports.items" :key="run.run_id">
              <td><code>{{ run.run_id }}</code></td><td><code>{{ run.import_identity_sha256 }}</code></td>
              <td>{{ run.source_kind }}</td><td>{{ run.status }}</td>
              <td>策略 {{ run.strategy_count }} · 期數 {{ run.draw_count }} · 票組 {{ run.portfolio_count }}</td>
              <td>{{ formatTimestamp(run.started_at) }}<small>{{ formatTimestamp(run.completed_at) }}</small></td>
              <td>{{ run.is_idempotent_replay ? '是' : '否' }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>
  </section>
</template>
