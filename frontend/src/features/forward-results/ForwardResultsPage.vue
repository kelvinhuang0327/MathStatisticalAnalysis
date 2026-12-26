<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'

import {
  fetchForwardResults,
  ForwardResultsRequestError,
  type ForwardResultSource,
  type ForwardResultsResponse,
} from '../../api/forwardResults'

const UPDATE_COMMAND =
  './.venv/bin/python -B tools/msa_weekly_cycle.py --output-root .task-data/_scratch/weekly-cycle'
const STALE_AFTER_MS = 8 * 24 * 60 * 60 * 1000
const LOTTERY_ORDER = ['BIG_LOTTO', 'DAILY_539', 'POWER_LOTTO'] as const
const LOTTERY_LABELS: Record<(typeof LOTTERY_ORDER)[number], string> = {
  BIG_LOTTO: '大樂透',
  DAILY_539: '今彩 539',
  POWER_LOTTO: '威力彩',
}

const results = ref<ForwardResultsResponse | null>(null)
const loading = ref(false)
const requestError = ref<ForwardResultsRequestError | null>(null)
const copied = ref(false)
let requestController: AbortController | null = null

const hasNoResults = computed(
  () => requestError.value?.status === 404 || requestError.value?.errorCode === 'FORWARD_RESULTS_NOT_FOUND',
)
const isStale = computed(() => {
  const generatedAt = results.value?.generated_at
  if (!generatedAt) return false
  const age = Date.now() - Date.parse(generatedAt)
  return Number.isFinite(age) && age > STALE_AFTER_MS
})
const drawThroughRows = computed(() =>
  LOTTERY_ORDER.map((lottery) => ({
    lottery,
    label: LOTTERY_LABELS[lottery],
    draw: results.value?.draw_through[lottery] ?? '尚無資料',
  })),
)

function formatGeneratedAt(value: string): string {
  const timestamp = new Date(value)
  if (Number.isNaN(timestamp.valueOf())) return value
  return new Intl.DateTimeFormat('zh-TW', {
    dateStyle: 'medium',
    timeStyle: 'short',
    timeZone: 'Asia/Taipei',
  }).format(timestamp)
}

function sourceState(source: ForwardResultSource): string {
  if (source.error) return '來源未算到'
  if (source.rows.length === 0) return '尚無資料列'
  return `${source.rows.length} 列`
}

async function loadResults(): Promise<void> {
  requestController?.abort()
  const controller = new AbortController()
  requestController = controller
  results.value = null
  requestError.value = null
  loading.value = true

  try {
    results.value = await fetchForwardResults(controller.signal)
  } catch (error) {
    if (error instanceof Error && error.name === 'AbortError') return
    requestError.value =
      error instanceof ForwardResultsRequestError
        ? error
        : new ForwardResultsRequestError('目前無法讀取前瞻成績。', 0, null)
  } finally {
    if (requestController === controller) {
      requestController = null
      loading.value = false
    }
  }
}

async function copyUpdateCommand(): Promise<void> {
  try {
    await navigator.clipboard.writeText(UPDATE_COMMAND)
    copied.value = true
    window.setTimeout(() => {
      copied.value = false
    }, 1800)
  } catch {
    copied.value = false
  }
}

onMounted(() => {
  void loadResults()
})

onBeforeUnmount(() => {
  requestController?.abort()
})
</script>

<template>
  <section class="forward-results" aria-labelledby="forward-results-title">
    <header class="forward-results__header">
      <div>
        <p class="forward-results__eyebrow">前瞻追蹤</p>
        <h1 id="forward-results-title">前瞻成績</h1>
        <p class="forward-results__intro">每週登記、即時預測排程、凍結候選各自呈現。</p>
      </div>
      <button class="forward-results__refresh" type="button" :disabled="loading" @click="loadResults">
        {{ loading ? '讀取中…' : '重新載入' }}
      </button>
    </header>

    <p class="forward-results__disclaimer">只供追蹤，不能據此宣稱策略有效</p>

    <p v-if="loading" class="forward-results__loading" role="status">正在讀取已產生的前瞻成績…</p>

    <section v-else-if="requestError" class="forward-results__unavailable" role="alert">
      <h2>{{ hasNoResults ? '目前沒有前瞻成績' : '前瞻成績暫不可用' }}</h2>
      <p>{{ requestError.message }}</p>
      <p v-if="hasNoResults">執行每週預覽後，這裡會顯示三個來源各自的結果。</p>
      <div class="forward-results__command">
        <code>{{ UPDATE_COMMAND }}</code>
        <button type="button" @click="copyUpdateCommand">{{ copied ? '已複製' : '複製更新指令' }}</button>
      </div>
    </section>

    <template v-else-if="results">
      <section class="forward-results__summary" aria-label="資料時間與期別">
        <dl>
          <div>
            <dt>產生時間</dt>
            <dd><time :datetime="results.generated_at">{{ formatGeneratedAt(results.generated_at) }}</time></dd>
          </div>
          <div>
            <dt>本次模式</dt>
            <dd>{{ results.run_mode === 'preview' ? '預覽' : '已登記' }}</dd>
          </div>
          <div v-for="item in drawThroughRows" :key="item.lottery">
            <dt>{{ item.label }}算到</dt>
            <dd>{{ item.draw }}</dd>
          </div>
        </dl>
      </section>

      <section v-if="isStale" class="forward-results__stale" role="status">
        <strong>資料已超過 8 天。</strong>
        <span>執行每週預覽更新後，再回來重新載入。</span>
        <div class="forward-results__command">
          <code>{{ UPDATE_COMMAND }}</code>
          <button type="button" @click="copyUpdateCommand">{{ copied ? '已複製' : '複製更新指令' }}</button>
        </div>
      </section>

      <section class="forward-results__sources" aria-label="前瞻來源成績">
        <article
          v-for="source in results.sources"
          :key="source.source_id"
          class="forward-results__source"
          :aria-labelledby="`forward-source-${source.source_id}`"
        >
          <header class="forward-results__source-header">
            <h2 :id="`forward-source-${source.source_id}`">{{ source.title }}</h2>
            <span>{{ sourceState(source) }}</span>
          </header>
          <p v-if="source.error" class="forward-results__source-error" role="alert">
            {{ source.error }}
          </p>
          <p v-for="note in source.notes" :key="note" class="forward-results__source-note">
            {{ note }}
          </p>
          <div v-if="!source.error" class="forward-results__table-scroll" tabindex="0">
            <table>
              <thead>
                <tr>
                  <th v-for="column in source.columns" :key="column" scope="col">{{ column }}</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="(row, rowIndex) in source.rows" :key="`${source.source_id}-${rowIndex}`">
                  <td v-for="(cell, cellIndex) in row" :key="`${source.source_id}-${rowIndex}-${cellIndex}`">
                    {{ cell }}
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </article>
      </section>
    </template>
  </section>
</template>

<style scoped>
.forward-results {
  display: grid;
  gap: 20px;
  min-width: 0;
  padding: 32px 0 48px;
}

.forward-results__header,
.forward-results__source-header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
}

.forward-results__eyebrow {
  margin: 0 0 6px;
  color: #526579;
  font-size: 0.8rem;
  letter-spacing: 0.06em;
}

.forward-results h1,
.forward-results h2,
.forward-results p {
  margin-top: 0;
}

.forward-results h1 {
  margin-bottom: 8px;
  font-size: clamp(1.7rem, 4vw, 2.2rem);
}

.forward-results__intro {
  margin-bottom: 0;
  color: #526579;
}

.forward-results__refresh,
.forward-results__command button {
  min-height: 40px;
  padding: 8px 14px;
  border: 1px solid #8fa3b8;
  border-radius: 8px;
  background: #fff;
  color: #183047;
  font: inherit;
  cursor: pointer;
}

.forward-results__refresh:disabled {
  cursor: wait;
  opacity: 0.65;
}

.forward-results__disclaimer {
  margin: 0;
  padding: 12px 14px;
  border-left: 4px solid #53738d;
  background: #eef4f8;
  color: #233d54;
}

.forward-results__loading,
.forward-results__summary,
.forward-results__source,
.forward-results__unavailable,
.forward-results__stale {
  min-width: 0;
  padding: 18px;
  border: 1px solid #d4dee7;
  border-radius: 12px;
  background: #fff;
  color: #1f2d3d;
}

.forward-results__summary dl {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(145px, 1fr));
  gap: 14px 20px;
  margin: 0;
}

.forward-results__summary dt {
  margin-bottom: 5px;
  color: #526579;
  font-size: 0.86rem;
}

.forward-results__summary dd {
  margin: 0;
  font-weight: 650;
  overflow-wrap: anywhere;
}

.forward-results__sources {
  display: grid;
  gap: 16px;
  min-width: 0;
}

.forward-results__source-header {
  align-items: center;
  margin-bottom: 12px;
}

.forward-results__source-header h2,
.forward-results__unavailable h2 {
  margin-bottom: 0;
  font-size: 1.15rem;
}

.forward-results__source-header span {
  color: #526579;
  font-size: 0.9rem;
  white-space: nowrap;
}

.forward-results__source-error {
  margin-bottom: 0;
  color: #8f2f27;
}

.forward-results__source-note {
  margin-bottom: 8px;
  color: #526579;
}

.forward-results__table-scroll {
  min-width: 0;
  overflow-x: auto;
  border-radius: 8px;
}

.forward-results table {
  width: 100%;
  min-width: 720px;
  border-collapse: collapse;
  text-align: left;
  font-size: 0.92rem;
}

.forward-results th,
.forward-results td {
  padding: 10px 12px;
  border-bottom: 1px solid #e0e7ed;
  vertical-align: top;
}

.forward-results th {
  background: #f2f6f9;
  color: #334c62;
  font-weight: 650;
  white-space: nowrap;
}

.forward-results td {
  white-space: nowrap;
  color: #1f2d3d;
}

.forward-results__unavailable,
.forward-results__stale {
  display: grid;
  gap: 12px;
}

.forward-results__unavailable p,
.forward-results__stale span {
  margin-bottom: 0;
}

.forward-results__stale {
  border-color: #d9b772;
  background: #fff9e9;
}

.forward-results__command {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.forward-results__command code {
  overflow-wrap: anywhere;
  color: #24425d;
}

@media (max-width: 620px) {
  .forward-results {
    padding-top: 22px;
  }

  .forward-results__header,
  .forward-results__command {
    align-items: stretch;
    flex-direction: column;
  }

  .forward-results__refresh,
  .forward-results__command button {
    width: 100%;
  }

  .forward-results__source-header {
    align-items: flex-start;
  }

  .forward-results__source {
    padding: 14px;
  }
}
</style>
