<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import {
  queryLayoutDecisionTable,
  type LayoutDecisionRow,
  type LayoutDecisionTableResponse,
  type LayoutLottery,
} from '../../../api/layoutWinProbability'

const props = defineProps<{
  lottery: LayoutLottery
  ticketCount: number
}>()

const LOTTERY_LABELS: Record<LayoutLottery, string> = {
  BIG_LOTTO: '大樂透',
  DAILY_539: '今彩 539',
  POWER_LOTTO: '威力彩',
}

type TableState = 'idle' | 'loading' | 'ready' | 'error'

const state = ref<TableState>('idle')
const result = ref<LayoutDecisionTableResponse | null>(null)
const errorMessage = ref('')
const openCount = ref<number | null>(null)
let controller: AbortController | undefined
let generation = 0

const lotteryLabel = computed(() => LOTTERY_LABELS[props.lottery])

async function load(): Promise<void> {
  controller?.abort()
  controller = new AbortController()
  const current = ++generation
  state.value = 'loading'
  result.value = null
  openCount.value = null
  errorMessage.value = ''
  try {
    const response = await queryLayoutDecisionTable(props.lottery, controller.signal)
    if (current !== generation) return
    result.value = response
    state.value = 'ready'
  } catch (error) {
    if (current !== generation) return
    errorMessage.value = error instanceof Error ? error.message : '載入排法定案表失敗。'
    state.value = 'error'
  }
}

watch(
  () => props.lottery,
  () => {
    if (state.value !== 'idle') void load()
  },
)

onBeforeUnmount(() => {
  generation += 1
  controller?.abort()
})

function percent(value: number): string {
  return (value * 100).toFixed(2) + '%'
}

function gain(value: number): string {
  if (value === 0) return '0'
  const points = (value * 100).toFixed(2)
  return points === '0.00' ? '小於 0.01' : '+' + points
}

function verdict(row: LayoutDecisionRow): string {
  if (row.ceiling_kind === 'PROVEN_OPTIMUM') return '已證明最佳'
  if (row.gap_value === null) return '目前最佳（上限未知）'
  return '目前最佳（最多再加 ' + (row.gap_value * 100).toFixed(2) + ' 個百分點）'
}

function toggle(ticketCount: number): void {
  openCount.value = openCount.value === ticketCount ? null : ticketCount
}
</script>

<template>
  <section class="layout-table" aria-labelledby="layout-table-heading" data-testid="layout-table-section">
    <h2 id="layout-table-heading">{{ lotteryLabel }}排法定案表（1–{{ result?.rows.at(-1)?.ticket_count ?? '…' }} 注）</h2>
    <p>
      每個注數只列一組目前最佳的排法。機率是「至少一注中任一官方獎」的精確值，不看歷史開獎，也不預測號碼。
      號碼可以整組對換，只要注與注之間的重疊關係不變，機率就相同。
    </p>
    <button
      v-if="state === 'idle'"
      type="button"
      class="layout-table__button"
      data-testid="layout-table-load"
      @click="load"
    >
      顯示定案表
    </button>
    <p v-else-if="state === 'loading'" data-testid="layout-table-loading">載入中…</p>
    <div v-else-if="state === 'error'" data-testid="layout-table-error">
      <p>無法載入排法定案表：{{ errorMessage }}</p>
      <button type="button" class="layout-table__button" @click="load">重試</button>
    </div>
    <div v-else-if="result" class="layout-table__scroll">
      <table data-testid="layout-table">
        <thead>
          <tr>
            <th scope="col">注數</th>
            <th scope="col">隨機選號</th>
            <th scope="col">最佳排法</th>
            <th scope="col">提高（百分點）</th>
            <th scope="col">判定</th>
            <th scope="col">票組</th>
          </tr>
        </thead>
        <tbody v-for="row in result.rows" :key="row.ticket_count">
          <tr
            :class="{ 'layout-table__selected': row.ticket_count === ticketCount }"
            :aria-current="row.ticket_count === ticketCount ? 'true' : undefined"
            :data-testid="`layout-table-row-${row.ticket_count}`"
          >
            <th scope="row">{{ row.ticket_count }}</th>
            <td>{{ percent(row.random_value) }}</td>
            <td>{{ percent(row.best_known_value) }}</td>
            <td>{{ gain(row.structural_gain_value) }}</td>
            <td>{{ verdict(row) }}</td>
            <td>
              <button
                type="button"
                class="layout-table__button"
                :aria-expanded="openCount === row.ticket_count"
                :data-testid="`layout-table-toggle-${row.ticket_count}`"
                @click="toggle(row.ticket_count)"
              >
                {{ openCount === row.ticket_count ? '收起' : '看號碼' }}
              </button>
            </td>
          </tr>
          <tr v-if="openCount === row.ticket_count" :data-testid="`layout-table-tickets-${row.ticket_count}`">
            <td colspan="6">
              <ol class="layout-table__tickets">
                <li v-for="(ticket, index) in row.tickets" :key="index">
                  {{ ticket.main_numbers.join('、') }}
                  <template v-if="ticket.special_number !== null">｜第二區 {{ ticket.special_number }}</template>
                </li>
              </ol>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </section>
</template>

<style scoped>
.layout-table {
  padding: 16px 20px;
  border: 1px solid var(--border-color, rgba(255, 255, 255, 0.09));
  border-radius: var(--radius-md, 10px);
  background: var(--bg-card, rgba(18, 24, 38, 0.72));
}
h2 { margin: 0; }
p { color: var(--text-secondary, #94a3b8); line-height: 1.5; }
.layout-table__button {
  padding: 4px 12px;
  border: 1px solid var(--border-color, rgba(255, 255, 255, 0.18));
  border-radius: var(--radius-sm, 6px);
  background: transparent;
  color: inherit;
  cursor: pointer;
  white-space: nowrap;
}
.layout-table__scroll { overflow-x: auto; }
table { width: 100%; border-collapse: collapse; font-variant-numeric: tabular-nums; }
th, td { padding: 6px 10px; text-align: left; vertical-align: middle; white-space: nowrap; }
tbody { border-top: 1px solid var(--border-color, rgba(255, 255, 255, 0.09)); }
tbody th { background: transparent; }
.layout-table__selected { background: rgba(96, 165, 250, 0.14); }
.layout-table__tickets { margin: 0; columns: 2; column-gap: 32px; }
</style>
