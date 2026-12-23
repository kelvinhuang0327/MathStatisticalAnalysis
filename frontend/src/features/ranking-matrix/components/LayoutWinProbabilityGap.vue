<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  getLayoutWinProbabilityGapSign,
  isProvenLayoutOptimum,
  queryLayoutWinProbability,
  type LayoutLottery,
  type LayoutWinProbabilityResponse,
} from '../../../api/layoutWinProbability'

const props = defineProps<{
  lottery: LayoutLottery
  ticketCount: number
}>()

type GapState = 'idle' | 'loading' | 'ready' | 'error'

const state = ref<GapState>('idle')
const result = ref<LayoutWinProbabilityResponse | null>(null)
const errorMessage = ref('')
let controller: AbortController | undefined
let generation = 0

const gapDescription = computed(() => {
  const response = result.value
  if (response === null || response.gap_value === null) return '無法比較'

  const gapSign = getLayoutWinProbabilityGapSign(response)
  if (gapSign === null || gapSign < 0) return '無法比較'
  if (isProvenLayoutOptimum(response)) return '0，已是最佳版面'

  const amount = points(response.gap_value, gapSign > 0)
  if (response.ceiling_kind === 'UPPER_BOUND') {
    if (gapSign === 0) return `與理論上限的差距為 ${amount}（尚未證明最佳）`
    return `到理論上限最多還能提高 ${amount}`
  }
  if (gapSign === 0) return `與已證明最佳值的差距為 ${amount}`
  return `最多還能提高 ${amount}`
})

async function load(): Promise<void> {
  controller?.abort()
  controller = new AbortController()
  const current = ++generation
  state.value = 'loading'
  result.value = null
  errorMessage.value = ''
  try {
    const response = await queryLayoutWinProbability(props.lottery, props.ticketCount, controller.signal)
    if (current !== generation) return
    result.value = response
    state.value = 'ready'
  } catch (error) {
    if (current !== generation) return
    errorMessage.value = error instanceof Error ? error.message : '載入版面中獎機率失敗。'
    state.value = 'error'
  }
}

watch(
  () => [props.lottery, props.ticketCount] as const,
  () => {
    if (state.value === 'idle') return
    void load()
  },
)

function percent(value: number): string {
  const formatted = (value * 100).toFixed(3)
  // A bound just below 1 must not read as certainty.
  if (value < 1 && formatted === '100.000') return '大於 99.999%'
  return formatted + '%'
}

function points(value: number, isPositiveGap = false): string {
  const formatted = (value * 100).toFixed(3) + ' 個百分點'
  return isPositiveGap && formatted === '0.000 個百分點' ? '小於 0.001 個百分點' : formatted
}
</script>

<template>
  <section class="layout-gap" aria-labelledby="layout-gap-heading" data-testid="layout-gap-section">
    <h2 id="layout-gap-heading">版面中獎機率與理論上限</h2>
    <p>
      公平開獎下每注機會相同，多注只能靠彼此少重疊來提高「至少一注中獎（含普獎）」的機率。
      這裡比較目前最好的版面和已證明的上限，差距就是再怎麼改版面最多還能多出的機率。
    </p>
    <button
      v-if="state === 'idle'"
      type="button"
      class="layout-gap__load"
      data-testid="layout-gap-load"
      @click="load"
    >
      查看 K{{ ticketCount }} 的差距
    </button>
    <p v-else-if="state === 'loading'" data-testid="layout-gap-loading">載入中…</p>
    <div v-else-if="state === 'error'" data-testid="layout-gap-error">
      <p>無法載入版面中獎機率：{{ errorMessage }}</p>
      <button type="button" class="layout-gap__load" @click="load">重試</button>
    </div>
    <dl v-else-if="result" class="layout-gap__facts" data-testid="layout-gap-facts">
      <div>
        <dt>目前最好的版面</dt>
        <dd data-testid="layout-gap-best">
          {{ result.best_known_value === null ? '尚無此注數的版面' : percent(result.best_known_value) }}
        </dd>
      </div>
      <div>
        <dt>{{ result.ceiling_kind === 'PROVEN_OPTIMUM' ? '已證明的最佳值' : '理論上限（尚未證明最佳）' }}</dt>
        <dd data-testid="layout-gap-ceiling">
          {{ result.ceiling_value === null ? '尚未證明上限' : percent(result.ceiling_value) }}
        </dd>
      </div>
      <div>
        <dt>差距</dt>
        <dd data-testid="layout-gap-value">{{ gapDescription }}</dd>
      </div>
    </dl>
  </section>
</template>

<style scoped>
.layout-gap {
  padding: 16px 20px;
  border: 1px solid var(--border-color, rgba(255, 255, 255, 0.09));
  border-radius: var(--radius-md, 10px);
  background: var(--bg-card, rgba(18, 24, 38, 0.72));
}
h2 { margin: 0; }
p { color: var(--text-secondary, #94a3b8); line-height: 1.5; }
.layout-gap__load {
  padding: 6px 14px;
  border: 1px solid var(--border-color, rgba(255, 255, 255, 0.18));
  border-radius: var(--radius-sm, 6px);
  background: transparent;
  color: inherit;
  cursor: pointer;
}
.layout-gap__facts { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 12px; margin: 12px 0 0; }
.layout-gap__facts dt { color: var(--text-secondary, #94a3b8); font-size: 0.85rem; }
.layout-gap__facts dd { margin: 4px 0 0; font-size: 1.1rem; }
</style>
