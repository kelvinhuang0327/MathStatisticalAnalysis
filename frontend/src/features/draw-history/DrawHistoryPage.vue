<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'

import {
  listDraws,
  type DrawHistoryQuery,
  type DrawHistoryResponse,
} from '../../api/drawData'
import { lotteryTypeDisplayLabel } from '../../utils/lotteryDisplayLabel'
import LotteryNumberBall from '../../components/LotteryNumberBall.vue'
import { isOptionalIsoCalendarDate } from '../../utils/isoDate'

type LoadState = 'loading' | 'ready' | 'empty' | 'error'

const query = reactive<DrawHistoryQuery>({
  lotteryType: 'BIG_LOTTO',
  drawNumber: '',
  dateFrom: '',
  dateTo: '',
  page: 1,
  pageSize: 25,
})
const result = ref<DrawHistoryResponse | null>(null)
const loadState = ref<LoadState>('loading')
const errorMessage = ref('')
const dateFiltersValid = computed(
  () =>
    isOptionalIsoCalendarDate(query.dateFrom) &&
    isOptionalIsoCalendarDate(query.dateTo),
)
const dateFromError = computed(() =>
  query.dateFrom && !isOptionalIsoCalendarDate(query.dateFrom)
    ? '請輸入有效的西元日期，格式為 YYYY-MM-DD。'
    : '',
)
const dateToError = computed(() =>
  query.dateTo && !isOptionalIsoCalendarDate(query.dateTo)
    ? '請輸入有效的西元日期，格式為 YYYY-MM-DD。'
    : '',
)
let requestController: AbortController | undefined
let activeRequestId = 0

async function loadHistory(): Promise<void> {
  if (!dateFiltersValid.value) return
  requestController?.abort()
  const controller = new AbortController()
  requestController = controller
  const requestId = ++activeRequestId
  loadState.value = 'loading'
  errorMessage.value = ''
  try {
    const page = await listDraws({ ...query }, controller.signal)
    if (requestId !== activeRequestId) return
    result.value = page
    loadState.value = page.records.length === 0 ? 'empty' : 'ready'
  } catch (error: unknown) {
    if (requestId !== activeRequestId || isAbort(error)) return
    result.value = null
    loadState.value = 'error'
    errorMessage.value = error instanceof Error ? error.message : '無法載入開獎紀錄。'
  }
}

async function applyFilters(): Promise<void> {
  if (!dateFiltersValid.value) return
  query.page = 1
  await loadHistory()
}

async function resetQuery(): Promise<void> {
  query.drawNumber = ''
  query.dateFrom = ''
  query.dateTo = ''
  query.page = 1
  query.pageSize = 25
  await loadHistory()
}

async function changePage(direction: -1 | 1): Promise<void> {
  const target = query.page + direction
  const totalPages = result.value?.total_pages ?? 0
  if (target < 1 || (totalPages > 0 && target > totalPages)) return
  query.page = target
  await loadHistory()
}

async function changePageSize(): Promise<void> {
  query.page = 1
  await loadHistory()
}

function displayText(value: unknown): string {
  return typeof value === 'string' && value ? value : '—'
}

function sortLabel(value: string): string {
  const labels: Record<string, string> = {
    'draw_date:desc': '開獎日期由新到舊',
    'draw_number:string_desc': '期號字串遞減',
    'id:desc': '紀錄編號遞減',
  }
  return labels[value] ?? value
}

function formatTimestamp(value: string): string {
  const parsed = new Date(value)
  return Number.isNaN(parsed.valueOf()) ? value : parsed.toLocaleString('en-US')
}

function isAbort(error: unknown): boolean {
  return error instanceof DOMException && error.name === 'AbortError'
}

onMounted(loadHistory)
onBeforeUnmount(() => {
  activeRequestId += 1
  requestController?.abort()
})
</script>

<template>
  <section class="workspace-page" aria-labelledby="draw-history-title">
    <header class="page-heading">
      <div>
        <p class="eyebrow">本機開獎資料 · 唯讀</p>
        <h1 id="draw-history-title">開獎紀錄</h1>
        <p class="page-intro">
          查詢本機已匯入的大樂透（B649）開獎紀錄。僅顯示服務允許讀取的範圍，不能據此判定資料已更新或沒有缺期。
        </p>
      </div>
      <div class="scope-card" aria-label="符合條件的期數">
        <span>符合條件的期數</span>
        <strong>{{ loadState === 'loading' || loadState === 'error' ? '—' : (result?.total_count ?? 0) }}</strong>
        <small>唯讀</small>
      </div>
    </header>

    <form class="panel filter-panel" @submit.prevent="applyFilters">
      <div class="filter-grid">
        <label>
          <span>彩種</span>
          <select :value="query.lotteryType" disabled>
            <option value="BIG_LOTTO">大樂透（B649）</option>
          </select>
        </label>
        <label>
          <span>期號包含</span>
          <input v-model.trim="query.drawNumber" name="draw-number" inputmode="numeric" pattern="[0-9]*" placeholder="例如 0001" />
        </label>
        <label>
          <span>起始日期</span>
          <input v-model="query.dateFrom" name="date-from" type="text" inputmode="numeric" pattern="[0-9]{4}-[0-9]{2}-[0-9]{2}" maxlength="10" placeholder="YYYY-MM-DD" autocomplete="off" :aria-invalid="dateFromError ? 'true' : undefined" :aria-describedby="dateFromError ? 'draw-date-from-error' : undefined" />
          <small v-if="dateFromError" id="draw-date-from-error" class="date-validation-error" role="alert">{{ dateFromError }}</small>
        </label>
        <label>
          <span>結束日期</span>
          <input v-model="query.dateTo" name="date-to" type="text" inputmode="numeric" pattern="[0-9]{4}-[0-9]{2}-[0-9]{2}" maxlength="10" placeholder="YYYY-MM-DD" autocomplete="off" :aria-invalid="dateToError ? 'true' : undefined" :aria-describedby="dateToError ? 'draw-date-to-error' : undefined" />
          <small v-if="dateToError" id="draw-date-to-error" class="date-validation-error" role="alert">{{ dateToError }}</small>
        </label>
      </div>
      <div class="filter-actions">
        <button class="button button--primary" type="submit" :disabled="!dateFiltersValid">查詢</button>
        <button class="button button--quiet" type="button" @click="resetQuery">清除條件</button>
      </div>
    </form>

    <div class="history-toolbar">
      <p v-if="result" class="sort-copy">排序：{{ result.sort.map(sortLabel).join(' · ') }}</p>
      <label class="page-size-control">
        <span>每頁筆數</span>
        <select v-model.number="query.pageSize" name="page-size" @change="changePageSize">
          <option :value="10">10</option>
          <option :value="25">25</option>
          <option :value="50">50</option>
          <option :value="100">100</option>
        </select>
      </label>
    </div>

    <div class="history-state" aria-live="polite">
      <p v-if="loadState === 'loading'" class="state-panel">正在載入開獎紀錄…</p>
      <div v-else-if="loadState === 'error'" class="state-panel state-panel--error">
        <p>{{ errorMessage }}</p>
        <button class="button button--quiet" type="button" @click="loadHistory">重試</button>
      </div>
      <p v-else-if="loadState === 'empty'" class="state-panel">
        沒有符合條件的開獎紀錄。請檢查篩選條件或清除條件後再試。
      </p>
    </div>

    <p v-if="loadState === 'ready' && result" class="history-scroll-hint">表格可左右捲動查看其他欄位。</p>
    <div v-if="loadState === 'ready' && result" class="table-wrap history-table">
      <table>
        <caption>開獎紀錄（唯讀，不提供編輯或刪除）</caption>
        <thead>
          <tr>
            <th>期號</th><th>日期</th><th>主號</th><th>特別號</th><th>來源</th><th>匯入紀錄</th><th>時間</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="record in result.records" :key="`${record.lottery_type}-${record.draw_number}`">
            <td>
              <small>{{ lotteryTypeDisplayLabel(record.lottery_type) }}</small>
              <code class="draw-identity">{{ record.draw_number }}</code>
            </td>
            <td>{{ record.draw_date }}</td>
            <td>
              <span class="number-chips">
                <LotteryNumberBall
                  v-for="number in record.main_numbers"
                  :key="number"
                  :value="number"
                  variant="main"
                  size="sm"
                />
              </span>
            </td>
            <td>
              <span class="number-chips">
                <LotteryNumberBall
                  v-for="sp in record.special_numbers"
                  :key="sp"
                  :value="sp"
                  variant="special"
                  size="sm"
                />
              </span>
            </td>
            <td>
              <strong>{{ displayText(record.source_name) }}</strong>
              <small>{{ displayText(record.source_reference) }}</small>
            </td>
            <td><code>{{ record.ingestion_run_id }}</code></td>
            <td>
              <small>建立：{{ formatTimestamp(record.created_at) }}</small>
              <small>更新：{{ formatTimestamp(record.updated_at) }}</small>
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <nav v-if="result" class="pagination" aria-label="開獎紀錄分頁">
      <button class="button button--quiet" type="button" :disabled="query.page <= 1 || loadState === 'loading'" @click="changePage(-1)">
        上一頁
      </button>
      <span>第 {{ result.page }} 頁，共 {{ result.total_pages || 1 }} 頁</span>
      <button
        class="button button--quiet"
        type="button"
        :disabled="result.total_pages === 0 || query.page >= result.total_pages || loadState === 'loading'"
        @click="changePage(1)"
      >
        下一頁
      </button>
    </nav>
  </section>
</template>

<style scoped>
.history-scroll-hint {
  display: none;
}

@media (max-width: 600px) {
  .history-scroll-hint {
    display: block;
  }

  .history-table th,
  .history-table td {
    padding-inline: 10px;
  }

  .history-table td:nth-child(3) .number-chips {
    display: inline-grid;
    grid-template-columns: repeat(3, 30px);
    gap: 3px;
  }
}
</style>
