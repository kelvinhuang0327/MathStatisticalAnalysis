<script setup lang="ts">
import { computed } from 'vue'

import type { BestReplayItem } from './types'

const props = defineProps<{ item: BestReplayItem }>()

const sourceIdentity = computed(() => {
  if (props.item.legacyMethodId) return `Source identity: ${props.item.legacyMethodId}`
  if (props.item.sourceRunId) return `Source run: ${props.item.sourceRunId}`
  return ''
})

const ticketCountLabel = computed(() => props.item.ticketCount === null
  ? 'Native ticket count: unknown'
  : `Native ticket count: ${props.item.ticketCount}`)
</script>

<template>
  <small class="source-evidence">{{ ticketCountLabel }}</small>
  <small v-if="item.sourceRank !== undefined && item.sourceRank !== null" class="source-evidence">
    Source rank across ticket counts: #{{ item.sourceRank }}
  </small>
  <small v-if="sourceIdentity" class="source-evidence">{{ sourceIdentity }}</small>
  <small v-if="item.sourceCompletedAt" class="source-evidence">
    Source completed: {{ item.sourceCompletedAt }}
  </small>
  <small v-if="item.sourceSelectionEndDrawId" class="source-evidence">
    Ranking selection cutoff draw: {{ item.sourceSelectionEndDrawId }}
  </small>
  <small class="source-evidence">
    Source last eligible draw: {{ item.sourceAsOfDate || 'Not provided' }}
  </small>
</template>

<style scoped>
.source-evidence {
  display: block;
  color: var(--text-muted, #64748b);
  font-size: 0.7rem;
  line-height: 1.35;
  overflow-wrap: anywhere;
}
</style>
