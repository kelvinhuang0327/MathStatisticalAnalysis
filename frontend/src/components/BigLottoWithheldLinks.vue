<script setup lang="ts">
import { computed } from 'vue'
import {
  buildBigLottoRankingHref,
  buildBigLottoReplayHistoryHref,
  type BigLottoRankingSelection,
} from '../features/replay-history/withheldBigLottoLinks'

const props = defineProps<{ selection?: BigLottoRankingSelection }>()
const rankingHref = computed(() => buildBigLottoRankingHref(window.location.href, props.selection))
const replayHref = computed(() => buildBigLottoReplayHistoryHref(window.location.href))
</script>

<template>
  <div class="withheld-links" data-testid="b649-withheld-links">
    <p>這些舊紀錄依資料規則暫不顯示；請改看目前可用的大樂透正式資料：</p>
    <nav aria-label="大樂透正式資料">
      <a :href="rankingHref">看大樂透正式排行</a>
      <a :href="replayHref">看大樂透逐期回放</a>
    </nav>
  </div>
</template>

<style scoped>
.withheld-links { margin-top: 1rem; }
.withheld-links nav { display: flex; flex-wrap: wrap; gap: 0.75rem; }
.withheld-links a { display: inline-flex; align-items: center; min-height: 2.75rem; padding: 0.55rem 0.9rem; border: 1px solid currentColor; border-radius: 0.5rem; font-weight: 650; }
.withheld-links a:focus-visible { outline: 3px solid #2563eb; outline-offset: 3px; }
@media (max-width: 390px) { .withheld-links nav { flex-direction: column; align-items: stretch; } }
</style>
