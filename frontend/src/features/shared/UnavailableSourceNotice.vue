<script setup lang="ts">
defineProps<{ reason: string }>()
</script>

<template>
  <details class="unavailable-source-notice" data-testid="source-not-configured">
    <summary>這一塊目前沒有資料來源</summary>
    <p>{{ reason }}</p>
  </details>
</template>

<style scoped>
.unavailable-source-notice {
  margin: 8px 0;
  color: var(--text-secondary, #64748b);
  font-size: 0.82rem;
}

.unavailable-source-notice summary {
  cursor: pointer;
}

.unavailable-source-notice p {
  margin: 6px 0 0;
  padding-left: 1.1rem;
}
</style>
