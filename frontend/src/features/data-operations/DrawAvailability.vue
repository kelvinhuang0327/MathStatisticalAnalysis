<script setup lang="ts">
import { onBeforeUnmount, onMounted, reactive, ref } from 'vue'

import {
  listDraws,
  type DrawHistoryResponse,
  type DrawRecord,
  type IngestionRunLotteryType,
} from '../../api/drawData'
import { isValidIsoCalendarDate } from '../../utils/isoDate'

type RowState = 'loading' | 'ready' | 'empty' | 'error'
type Row = { lottery: IngestionRunLotteryType; label: string; state: RowState; draw: DrawRecord | null }

const rows = reactive<Row[]>([
  { lottery: 'BIG_LOTTO', label: '大樂透', state: 'loading', draw: null },
  { lottery: 'DAILY_539', label: '今彩 539', state: 'loading', draw: null },
  { lottery: 'POWER_LOTTO', label: '威力彩', state: 'loading', draw: null },
])
const checkedAt = ref<string | null>(null)
let generation = 0
let controller: AbortController | undefined

async function fetchVisibleDraw(
  lottery: IngestionRunLotteryType,
  parentSignal: AbortSignal,
): Promise<DrawHistoryResponse> {
  const request = new AbortController()
  const cancel = () => request.abort()
  parentSignal.addEventListener('abort', cancel, { once: true })
  let timer: ReturnType<typeof setTimeout> | undefined
  const cancelled = new Promise<never>((_resolve, reject) => {
    request.signal.addEventListener('abort', () => reject(new Error('Request cancelled')), { once: true })
    timer = setTimeout(cancel, 12_000)
  })
  if (parentSignal.aborted) cancel()
  try {
    return await Promise.race([
      listDraws({
        lotteryType: lottery,
        drawNumber: '',
        dateFrom: '',
        dateTo: '',
        page: 1,
        pageSize: 1,
      }, request.signal),
      cancelled,
    ])
  } finally {
    if (timer !== undefined) clearTimeout(timer)
    parentSignal.removeEventListener('abort', cancel)
  }
}

async function refresh(): Promise<void> {
  controller?.abort()
  const active = new AbortController()
  controller = active
  const current = ++generation
  checkedAt.value = null
  for (const row of rows) {
    row.state = 'loading'
    row.draw = null
  }
  await Promise.all(rows.map(async (row) => {
    try {
      const result = await fetchVisibleDraw(row.lottery, active.signal)
      if (current !== generation || active.signal.aborted) return
      const draw = result.records[0]
      if (
        result.page !== 1 ||
        result.page_size !== 1 ||
        result.sort[0] !== 'draw_date:desc' ||
        result.records.length > 1 ||
        result.total_pages !== result.total_count ||
        (draw && (
          draw.lottery_type !== row.lottery ||
          result.total_count < 1 ||
          !/^[0-9]+$/.test(draw.draw_number) ||
          !isValidIsoCalendarDate(draw.draw_date)
        )) ||
        (!draw && result.total_count !== 0)
      ) {
        throw new Error('Draw history scope does not match request')
      }
      row.draw = draw ?? null
      row.state = draw ? 'ready' : 'empty'
    } catch {
      if (current !== generation || active.signal.aborted) return
      row.state = 'error'
    }
  }))
  if (current === generation && !active.signal.aborted) {
    checkedAt.value = new Date().toLocaleString('zh-TW')
    controller = undefined
  }
}

onMounted(refresh)
onBeforeUnmount(() => {
  ++generation
  controller?.abort()
})
</script>

<template>
  <section class="draw-availability panel" aria-labelledby="draw-availability-title">
    <div class="draw-availability__heading">
      <div>
        <h2 id="draw-availability-title">目前可見的開獎資料</h2>
        <p>資料受服務讀取範圍與挑選期限制，不能判斷是否已同步至最新開獎或沒有缺期。</p>
      </div>
      <button class="button button--quiet" type="button" @click="refresh">重新讀取</button>
    </div>
    <ul class="draw-availability__list" aria-live="polite">
      <li v-for="row in rows" :key="row.lottery">
        <strong>{{ row.label }}</strong>
        <span v-if="row.state === 'loading'">讀取中</span>
        <span v-else-if="row.state === 'error'">讀取失敗，請重新讀取</span>
        <span v-else-if="row.state === 'empty'">目前沒有可顯示的期別</span>
        <span v-else>{{ row.draw?.draw_number }} 期 · {{ row.draw?.draw_date }}</span>
      </li>
    </ul>
    <p v-if="checkedAt" class="draw-availability__checked">讀取完成時間 {{ checkedAt }}</p>
    <p class="draw-availability__hint">查缺與同步需在下方自行選擇彩種及日期後執行。</p>
  </section>
</template>

<style scoped>
.draw-availability {
  margin: 20px 0 24px;
}
.draw-availability__heading {
  display: flex;
  align-items: start;
  justify-content: space-between;
  gap: 16px;
}
.draw-availability__heading h2 {
  font-size: 1.1rem;
  margin: 0 0 6px;
}
.draw-availability__heading p,
.draw-availability__checked,
.draw-availability__hint {
  color: var(--text-secondary);
  font-size: 0.875rem;
  margin: 0;
}
.draw-availability__list {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
  list-style: none;
  margin: 18px 0 12px;
  padding: 0;
}
.draw-availability__list li {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
  overflow-wrap: anywhere;
}
.draw-availability__list span {
  color: var(--text-secondary);
}
.draw-availability__hint {
  margin-top: 6px;
}
@media (max-width: 640px) {
  .draw-availability__heading { flex-direction: column; }
  .draw-availability__list { grid-template-columns: 1fr; }
}
</style>
