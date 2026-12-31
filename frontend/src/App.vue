<script setup lang="ts">
import {
  computed,
  defineAsyncComponent,
  defineComponent,
  h,
  onBeforeUnmount,
  onMounted,
  ref,
  watch,
  type Component,
} from 'vue'

type Page =
  | 'data-operations'
  | 'data-center'
  | 'history'
  | 'draw-history'
  | 'best-replay'
  | 'replay-overview'
  | 'all-strategy-replay'
  | 'strategy-intelligence'
  | 'strategies'
  | 'strategy-evidence'
  | 'historical-success-windows'
  | 'b649-replay'
  | 'b649-current-forecast'
  | 'forward-results'
  | 'strategy-forecast-research'
  | 'b649-multi-ticket-records'
  | 'b649-owner-ranking'
  | 'p638-replay'
  | 'p638-historical-replay'
  | 'p638-strategy-analysis'
  | 't539-replay'
  | 't539-strategy-analysis'
  | 'future-modules'
  | 'historical-base-data'
  | 'live-zone-split-bets'
  | 'replay-history'
  | 'ranking-matrix'

type NavGroupId = 'history' | 'forecast' | 'draw-data' | 'strategy-research' | 'unconnected'
type NavLink = { label: string; href: string; routes: Page[] }
type NavGroup = { id: NavGroupId; label: string; links: NavLink[] }

function lazyPage(loader: () => Promise<{ default: Component }>): () => Promise<Component> {
  return () => loader().then((module) => module.default)
}

const pageLoaders = {
  'data-operations': lazyPage(() => import('./features/data-operations/DataOperationsPage.vue')),
  'data-center': lazyPage(() => import('./features/data-operations/DataOperationsPage.vue')),
  history: lazyPage(() => import('./features/history/HistoryPage.vue')),
  'draw-history': lazyPage(() => import('./features/history/HistoryPage.vue')),
  'best-replay': lazyPage(() => import('./features/best-replay/BestReplayPage.vue')),
  'replay-overview': lazyPage(() => import('./features/replay-overview/ReplayOverviewPage.vue')),
  'all-strategy-replay': lazyPage(() => import('./features/replay-overview/ReplayOverviewPage.vue')),
  'strategy-intelligence': lazyPage(() => import('./features/strategy-intelligence/StrategyIntelligencePage.vue')),
  strategies: lazyPage(() => import('./features/strategy-catalog/StrategyCatalogPage.vue')),
  'strategy-evidence': lazyPage(() => import('./features/strategy-evidence/StrategyEvidencePage.vue')),
  'historical-success-windows': lazyPage(() => import('./features/historical-success-windows/HistoricalSuccessWindowsPage.vue')),
  'b649-replay': lazyPage(() => import('./features/b649-replay/B649ReplayPage.vue')),
  'b649-current-forecast': lazyPage(() => import('./features/b649-current-forecast/B649CurrentForecastPage.vue')),
  'forward-results': lazyPage(() => import('./features/forward-results/ForwardResultsPage.vue')),
  'strategy-forecast-research': lazyPage(() => import('./features/strategy-forecast-research/StrategyForecastResearchPage.vue')),
  'b649-multi-ticket-records': lazyPage(() => import('./features/b649-multi-ticket-records/B649MultiTicketRecordsPage.vue')),
  'b649-owner-ranking': lazyPage(() => import('./features/b649-owner-ranking/B649OwnerRankingPage.vue')),
  'p638-replay': lazyPage(() => import('./features/p638-replay/P638ReplayPage.vue')),
  'p638-historical-replay': lazyPage(() => import('./features/p638-historical-replay/P638HistoricalReplayPage.vue')),
  'p638-strategy-analysis': lazyPage(() => import('./features/p638-strategy-analysis/P638StrategyAnalysisPage.vue')),
  't539-replay': lazyPage(() => import('./features/t539-replay/T539ReplayPage.vue')),
  't539-strategy-analysis': lazyPage(() => import('./features/t539-strategy-analysis/T539StrategyAnalysisPage.vue')),
  'future-modules': lazyPage(() => import('./features/future-modules/FutureModulesPage.vue')),
  'historical-base-data': lazyPage(() => import('./features/historical-base-data/HistoricalBaseDataPage.vue')),
  'live-zone-split-bets': lazyPage(() => import('./features/live-zone-split-bets/LiveZoneSplitBetsPage.vue')),
  'replay-history': lazyPage(() => import('./features/replay-history/ReplayHistoryPage.vue')),
  'ranking-matrix': lazyPage(() => import('./features/ranking-matrix/RankingMatrixPage.vue')),
} satisfies Record<Page, () => Promise<Component>>

const navGroups: NavGroup[] = [
  {
    id: 'draw-data',
    label: '開獎資料',
    links: [
      { label: '資料作業', href: '#/data-operations', routes: ['data-operations', 'data-center'] },
      { label: '歷史開獎資料', href: '#/historical-base-data', routes: ['historical-base-data'] },
      { label: '區域拆分投注', href: '#/live-zone-split-bets', routes: ['live-zone-split-bets'] },
    ],
  },
  {
    id: 'history',
    label: '歷史回放',
    links: [
      { label: '最佳回放', href: '#/best-replay', routes: ['best-replay'] },
      { label: '回放總覽', href: '#/replay-overview', routes: ['replay-overview', 'all-strategy-replay'] },
      { label: '回放紀錄', href: '#/replay-history', routes: ['replay-history'] },
      { label: 'B649 歷史回放', href: '#/b649-replay', routes: ['b649-replay'] },
      { label: 'B649 多注紀錄', href: '#/b649-multi-ticket-records', routes: ['b649-multi-ticket-records'] },
      { label: 'B649 盤主排行', href: '#/b649-owner-ranking', routes: ['b649-owner-ranking'] },
      { label: 'P638 歷史回放', href: '#/p638-replay', routes: ['p638-replay'] },
      { label: 'P638 歷史重播', href: '#/p638-historical-replay', routes: ['p638-historical-replay'] },
      { label: 'P638 策略分析', href: '#/p638-strategy-analysis', routes: ['p638-strategy-analysis'] },
      { label: 'T539 歷史回放', href: '#/t539-replay', routes: ['t539-replay'] },
      { label: 'T539 策略分析', href: '#/t539-strategy-analysis', routes: ['t539-strategy-analysis'] },
    ],
  },
  {
    id: 'forecast',
    label: '目前預測',
    links: [
      { label: '預測研究', href: '#/strategy-forecast-research', routes: ['strategy-forecast-research'] },
    ],
  },
  {
    id: 'strategy-research',
    label: '策略研究',
    links: [
      { label: '策略智庫', href: '#/strategy-intelligence', routes: ['strategy-intelligence'] },
      { label: '策略型錄', href: '#/strategies', routes: ['strategies'] },
      { label: '策略證據', href: '#/strategy-evidence', routes: ['strategy-evidence'] },
      { label: '研究模組', href: '#/future-modules', routes: ['future-modules'] },
    ],
  },
  {
    id: 'unconnected',
    label: '資料未接上',
    links: [
      { label: '歷史成功視窗', href: '#/historical-success-windows', routes: ['historical-success-windows'] },
    ],
  },
]

const pageNavGroup: Record<Page, NavGroupId | 'ranking'> = {
  'data-operations': 'draw-data',
  'data-center': 'draw-data',
  history: 'draw-data',
  'draw-history': 'draw-data',
  'best-replay': 'history',
  'replay-overview': 'history',
  'all-strategy-replay': 'history',
  'strategy-intelligence': 'strategy-research',
  strategies: 'strategy-research',
  'strategy-evidence': 'strategy-research',
  'historical-success-windows': 'unconnected',
  'b649-replay': 'history',
  'b649-current-forecast': 'forecast',
  'forward-results': 'forecast',
  'strategy-forecast-research': 'forecast',
  'b649-multi-ticket-records': 'history',
  'b649-owner-ranking': 'history',
  'p638-replay': 'history',
  'p638-historical-replay': 'history',
  'p638-strategy-analysis': 'history',
  't539-replay': 'history',
  't539-strategy-analysis': 'history',
  'future-modules': 'strategy-research',
  'historical-base-data': 'draw-data',
  'live-zone-split-bets': 'draw-data',
  'replay-history': 'history',
  'ranking-matrix': 'ranking',
}

const currentPage = ref<Page>(pageFromHash())
const pageLoadRetry = ref(0)
const openNavGroup = ref<NavGroupId | null>(null)
const moreMenuOpen = ref(false)
const moreMenuSummary = ref<HTMLElement | null>(null)
const isMorePage = computed(() => ![
  'ranking-matrix', 'history', 'draw-history', 'b649-current-forecast', 'forward-results',
].includes(currentPage.value))

const PageLoadMessage = defineComponent({
  name: 'PageLoadMessage',
  setup() {
    return () => h('p', { class: 'page-load-message', role: 'status', 'aria-live': 'polite' }, '頁面載入中…')
  },
})

const PageLoadError = defineComponent({
  name: 'PageLoadError',
  props: { error: { type: Error, required: false } },
  setup(props) {
    return () => h('section', { class: 'page-load-error', role: 'alert' }, [
      h('p', `頁面載入失敗：${props.error?.message ?? '發生未知錯誤。'}`),
      h('button', { type: 'button', onClick: () => { pageLoadRetry.value += 1 } }, '重新載入'),
    ])
  },
})

const pageComponentCache = new Map<string, Component>()
const selectedPageComponent = computed(() => {
  const page = currentPage.value
  const cacheKey = `${page}-${pageLoadRetry.value}`
  const cached = pageComponentCache.get(cacheKey)
  if (cached) return cached
  const component = defineAsyncComponent({
    loader: pageLoaders[page],
    loadingComponent: PageLoadMessage,
    errorComponent: PageLoadError,
    delay: 0,
  })
  pageComponentCache.set(cacheKey, component)
  return component
})

function pageFromHash(): Page {
  const route = window.location.hash.replace(/^#\/?/, '')
  if (route === 'data-operations' || route === 'data-center') return route as Page
  if (route === 'history' || route === 'draw-history') return route as Page
  if (route === 'best-replay') return 'best-replay'
  if (route === 'replay-overview' || route === 'all-strategy-replay') return 'replay-overview'
  if (route === 'strategy-intelligence') return 'strategy-intelligence'
  if (route === 'strategies') return 'strategies'
  if (route === 'strategy-evidence') return 'strategy-evidence'
  if (route === 'historical-success-windows') return 'historical-success-windows'
  if (route === 'b649-replay') return 'b649-replay'
  if (route === 'b649-current-forecast') return 'b649-current-forecast'
  if (route === 'forward-results') return 'forward-results'
  if (route === 'strategy-forecast-research') return 'strategy-forecast-research'
  if (route === 'b649-multi-ticket-records') return 'b649-multi-ticket-records'
  if (route === 'b649-owner-ranking') return 'b649-owner-ranking'
  if (route === 'p638-replay') return 'p638-replay'
  if (route === 'p638-historical-replay') return 'p638-historical-replay'
  if (route === 'p638-strategy-analysis') return 'p638-strategy-analysis'
  if (route === 't539-replay') return 't539-replay'
  if (route === 't539-strategy-analysis') return 't539-strategy-analysis'
  if (route === 'future-modules') return 'future-modules'
  if (route === 'historical-base-data') return 'historical-base-data'
  if (route === 'live-zone-split-bets') return 'live-zone-split-bets'
  if (route === 'replay-history') return 'replay-history'
  if (route === 'ranking-matrix' || route === 'strategy-ranking' || route === 'ranking-matrix-results') return 'ranking-matrix'
  return 'data-operations'
}

const activeNavSection = computed(() => {
  const p = currentPage.value
  if (p === 'data-operations' || p === 'data-center') return 'data-operations'
  if (p === 'history' || p === 'draw-history') return 'history'
  if (p === 'historical-success-windows') return 'unconnected'
  if (p === 'best-replay' || p === 'ranking-matrix') return 'best-replay'
  if (p === 'replay-overview' || p === 'all-strategy-replay') return 'replay-overview'
  if (p === 'strategy-intelligence' || p === 'strategies' || p === 'strategy-evidence') return 'strategy-intelligence'
  if (p === 'strategy-forecast-research') return 'strategy-forecast-research'
  if (p === 'b649-current-forecast') return 'b649-current-forecast'
  if (p === 'b649-replay' || p === 'b649-multi-ticket-records' || p === 'b649-owner-ranking') return 'b649-replay'
  if (p === 'p638-replay' || p === 'p638-historical-replay' || p === 'p638-strategy-analysis') return 'p638-replay'
  if (p === 't539-replay' || p === 't539-strategy-analysis') return 't539-replay'
  if (p === 'future-modules' || p === 'historical-base-data' || p === 'live-zone-split-bets') return 'future-modules'
  if (p === 'replay-history') return 'replay-history'
  return 'data-operations'
})

function handleNavGroupToggle(groupId: NavGroupId, event: Event): void {
  const details = event.currentTarget as HTMLDetailsElement
  if (details.open) {
    openNavGroup.value = groupId
  } else if (openNavGroup.value === groupId) {
    openNavGroup.value = null
  }
}

function handleMoreToggle(event: Event): void {
  const details = event.currentTarget as HTMLDetailsElement
  moreMenuOpen.value = details.open
  if (!details.open) openNavGroup.value = null
}

function closeNavigation(): void {
  const activeElement = document.activeElement
  if (activeElement instanceof HTMLElement && activeElement.closest('.primary-nav__more-panel')) {
    moreMenuSummary.value?.focus()
  }
  moreMenuOpen.value = false
  openNavGroup.value = null
}

function synchronizePage(): void {
  currentPage.value = pageFromHash()
}

watch(currentPage, closeNavigation)

onMounted(() => window.addEventListener('hashchange', synchronizePage))
onBeforeUnmount(() => window.removeEventListener('hashchange', synchronizePage))
</script>

<template>
  <div class="app-shell">
    <!-- Ambient Background Animation Orbs -->
    <div class="ambient-orbs" aria-hidden="true">
      <div class="orb orb-1" />
      <div class="orb orb-2" />
      <div class="orb orb-3" />
    </div>

    <header class="app-header">
      <a class="brand" href="#/data-operations" aria-label="LottoLab home">
        <span class="brand__mark">LL</span>
        <span>
          <strong>LottoLab</strong>
          <small>Statistical Analysis</small>
        </span>
      </a>
      <nav class="primary-nav primary-nav--grouped" aria-label="主要導覽">
        <a
          class="primary-nav__ranking"
          href="#/ranking-matrix"
          :aria-current="pageNavGroup[currentPage] === 'ranking' ? 'page' : undefined"
          @click="closeNavigation"
        >
          排行
        </a>
        <a
          class="primary-nav__ranking"
          href="#/history"
          :aria-current="currentPage === 'history' || currentPage === 'draw-history' ? 'page' : undefined"
          @click="closeNavigation"
        >
          開獎歷史
        </a>
        <a
          class="primary-nav__ranking"
          href="#/b649-current-forecast"
          :aria-current="currentPage === 'b649-current-forecast' ? 'page' : undefined"
          @click="closeNavigation"
        >
          目前預測
        </a>
        <a
          class="primary-nav__ranking"
          href="#/forward-results"
          :aria-current="currentPage === 'forward-results' ? 'page' : undefined"
          @click="closeNavigation"
        >
          前瞻成績
        </a>
        <details
          class="primary-nav__more"
          :class="{ 'primary-nav__more--current': isMorePage }"
          :open="moreMenuOpen"
          @toggle="handleMoreToggle"
        >
          <summary ref="moreMenuSummary">更多功能</summary>
          <div class="primary-nav__more-panel">
            <details
              v-for="group in navGroups"
              :key="group.id"
              class="primary-nav__group"
              :open="openNavGroup === group.id"
              @toggle="handleNavGroupToggle(group.id, $event)"
            >
              <summary>{{ group.label }}</summary>
              <div class="primary-nav__links">
                <a
                  v-for="link in group.links"
                  :key="link.href"
                  :href="link.href"
                  :aria-current="link.routes.includes(currentPage) ? 'page' : undefined"
                  @click="closeNavigation"
                >
                  {{ link.label }}
                </a>
              </div>
            </details>
          </div>
        </details>
      </nav>
      <span class="environment-badge">Audited Research</span>
    </header>

    <main>
      <component :is="selectedPageComponent" :key="`${currentPage}-${pageLoadRetry}`" />
    </main>

    <footer class="app-footer">
      <div>
        <template v-if="activeNavSection === 'data-operations'">
          Local draw data stays outside Git. Import writes occur only after explicit confirmation.
        </template>
        <template v-else-if="activeNavSection === 'strategy-intelligence'">
          Strategy Intelligence presents descriptive quantitative metadata and evidence verification gates without prediction claims.
        </template>
        <template v-else-if="activeNavSection === 'b649-replay'">
          B649 historical records and rankings are descriptive research evidence only.
        </template>
        <template v-else-if="activeNavSection === 'b649-current-forecast'">
          Current B649 ticket sets are read from the scheduler authority and do not establish predictive out-of-sample lift.
        </template>
        <template v-else-if="activeNavSection === 'strategy-forecast-research'">
          B649 historical comparisons are descriptive; current consensus tickets are shown separately from strategy forecasts.
        </template>
        <template v-else-if="activeNavSection === 'p638-replay'">
          P638 replay is read-only historical evidence; no ticket generation or predictive edge is claimed.
        </template>
        <template v-else-if="activeNavSection === 't539-replay'">
          T539 rankings and coverage are descriptive historical evidence drawn from stored replay results.
        </template>
        <template v-else-if="activeNavSection === 'best-replay'">
          Best Replay evaluates multi-ticket performance across structured historical horizons.
        </template>
        <template v-else-if="activeNavSection === 'replay-overview'">
          Replay Overview provides an audited, full-universe quantitative comparison of all strategies across canonical 10/15/20 ticket allocations.
        </template>
        <template v-else-if="activeNavSection === 'future-modules'">
          Future modules follow strict statistical validation and reproducibility gates before deployment.
        </template>
        <template v-else-if="activeNavSection === 'replay-history'">
          Replay History provides access to stored replay records for historical review.
        </template>
        <template v-else-if="activeNavSection === 'unconnected'">
          此頁保留網址入口，等待歷史資料來源設定完成。
        </template>
        <template v-else>
          Draw history and ingestion logs are append-only historical audit records.
        </template>
      </div>
      <div>
        <span>LottoLab Quant Engine · <code>B649 · P638 · T539</code></span>
      </div>
    </footer>
  </div>
</template>

<style scoped>
.primary-nav.primary-nav--grouped {
  align-items: flex-start;
  flex-wrap: wrap;
  overflow: visible;
}

.primary-nav__ranking,
.primary-nav__group > summary,
.primary-nav__more > summary {
  display: inline-flex;
  align-items: center;
  min-height: 36px;
  padding: 8px 14px;
  border-radius: var(--radius-md);
  color: var(--text-secondary);
  font-size: 12.5px;
  font-weight: 700;
  text-decoration: none;
  white-space: nowrap;
  cursor: pointer;
  list-style: none;
}

.primary-nav__group > summary::-webkit-details-marker,
.primary-nav__more > summary::-webkit-details-marker {
  display: none;
}

.primary-nav__group > summary::after,
.primary-nav__more > summary::after {
  content: '⌄';
  margin-left: 6px;
  color: var(--text-tertiary);
}

.primary-nav__group[open] > summary::after,
.primary-nav__more[open] > summary::after {
  content: '⌃';
}

.primary-nav__ranking:hover,
.primary-nav__group > summary:hover,
.primary-nav__more > summary:hover {
  color: var(--text-primary);
  background: rgba(255, 255, 255, 0.06);
}

.primary-nav__ranking[aria-current='page'] {
  color: #fff;
  background: var(--gradient-primary);
  box-shadow: 0 2px 10px rgba(124, 58, 237, 0.35);
}

.primary-nav__more--current > summary {
  color: var(--text-primary);
  background: rgba(255, 255, 255, 0.08);
}

.primary-nav__links {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 2px;
  padding: 6px;
  border: 1px solid var(--border-color);
  border-radius: var(--radius-md);
  background: rgba(14, 19, 32, 0.96);
}

.primary-nav__more {
  position: relative;
}

.primary-nav__more-panel {
  position: absolute;
  z-index: 20;
  right: 0;
  width: min(420px, calc(100vw - 48px));
  padding: 8px;
  border: 1px solid var(--border-color);
  border-radius: var(--radius-md);
  background: var(--bg-secondary);
}

.primary-nav__links a {
  min-width: 0;
  padding: 8px 10px;
  color: var(--text-secondary);
  font-size: 12px;
  line-height: 1.4;
  text-decoration: none;
  white-space: normal;
  overflow-wrap: anywhere;
}

.primary-nav__links a:hover,
.primary-nav__links a[aria-current='page'] {
  color: var(--text-primary);
  background: rgba(255, 255, 255, 0.08);
}

.page-load-message,
.page-load-error {
  margin: 24px 0;
  padding: 18px;
  border: 1px solid var(--border-color);
  border-radius: var(--radius-lg);
  color: var(--text-primary);
}

.page-load-error button {
  padding: 8px 14px;
  border: 1px solid var(--border-color);
  border-radius: var(--radius-md);
  background: var(--bg-tertiary);
  color: var(--text-primary);
  cursor: pointer;
}

@media (max-width: 640px) {
  .app-header {
    position: static;
    align-items: center;
  }

  .primary-nav.primary-nav--grouped {
    align-items: stretch;
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 2px;
    box-sizing: border-box;
    width: 100%;
    overflow: visible;
  }

  .primary-nav__ranking,
  .primary-nav__group > summary,
  .primary-nav__more > summary {
    justify-content: space-between;
    width: 100%;
    box-sizing: border-box;
  }

  .primary-nav__more {
    grid-column: 1 / -1;
  }

  .primary-nav__more-panel {
    position: static;
    width: 100%;
    box-sizing: border-box;
  }

  .primary-nav__links {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
</style>
