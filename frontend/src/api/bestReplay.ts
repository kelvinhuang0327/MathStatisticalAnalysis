import {
  b649WithheldNotice,
  fetchB649MultiTicketRecords,
  fetchB649MultiTicketSummary,
  type B649HistoryWindow,
  type B649MultiTicketRecord,
  type B649PrefixCount,
} from './b649MultiTicketRecords'
import {
  getP638Rankings,
  listP638Runs,
  type P638Ranking,
} from './p638Historical'
import {
  getT539Rankings,
  listT539Runs,
  type T539Ranking,
} from './t539Historical'
import {
  B649_AVAILABLE_TICKET_COUNTS,
  CANONICAL_HORIZONS,
  P638_AVAILABLE_TICKET_COUNTS,
  T539_AVAILABLE_TICKET_COUNTS,
  type BestReplayItem,
  type BestReplayPrizeCounts,
  type EvidenceStatusLabel,
  type GameCode,
  type HorizonKey,
  type TicketCount,
} from '../features/best-replay/types'

export function isTicketCountAvailable(game: GameCode, ticketCount: TicketCount): boolean {
  if (game === 'B649') return B649_AVAILABLE_TICKET_COUNTS.includes(ticketCount)
  if (game === 'P638') return P638_AVAILABLE_TICKET_COUNTS.includes(ticketCount)
  if (game === 'T539') return T539_AVAILABLE_TICKET_COUNTS.includes(ticketCount)
  return false
}

export function formatRatePercentage(rate: number | null | undefined): string {
  if (rate === null || rate === undefined || Number.isNaN(rate)) return 'Unavailable'
  return `${(rate * 100).toFixed(2)}%`
}

export function formatDeltaPercentage(delta: number | null | undefined): string {
  if (delta === null || delta === undefined || Number.isNaN(delta)) return 'Unavailable'
  const sign = delta > 0 ? '+' : ''
  return `${sign}${(delta * 100).toFixed(2)}%`
}

export function rankByNativeTicketCount(items: BestReplayItem[]): BestReplayItem[] {
  const groups = new Map<string, BestReplayItem[]>()
  for (const item of items) {
    if (!item.isAvailable || item.ticketCount === null || item.hitRate === null) continue
    const key = `${item.game}:${item.ticketCount}`
    groups.set(key, [...(groups.get(key) ?? []), item])
  }
  for (const group of groups.values()) {
    group.sort((a, b) => (b.hitRate ?? -Infinity) - (a.hitRate ?? -Infinity) || a.strategyId.localeCompare(b.strategyId))
    let previousRate: number | null = null
    let currentRank = 0
    group.forEach((item, index) => {
      if (item.hitRate !== previousRate) currentRank = index + 1
      item.rank = currentRank
      item.evidenceStatus = deriveEvidenceStatus(
        item.isAvailable,
        currentRank,
        item.hitRate,
        item.baselineDelta,
        item.evaluatedTargets,
      )
      item.notes = deriveEvidenceNotes(
        item.isAvailable,
        currentRank,
        item.baselineDelta,
        item.evaluatedTargets,
        item.ticketCount as TicketCount,
      )
      previousRate = item.hitRate
    })
  }
  for (const item of items) {
    if (!item.isAvailable || item.ticketCount === null || item.hitRate === null) item.rank = null
  }
  return items
}

export function extractBestHit(prizeCounts: BestReplayPrizeCounts | null | undefined): string {
  if (!prizeCounts) return 'Unavailable'
  if (prizeCounts.first > 0) return `1st Prize (${prizeCounts.first})`
  if (prizeCounts.second > 0) return `2nd Prize (${prizeCounts.second})`
  if (prizeCounts.third > 0) return `3rd Prize (${prizeCounts.third})`
  if (prizeCounts.fourth > 0) return `4th Prize (${prizeCounts.fourth})`
  if (prizeCounts.fifth > 0) return `5th Prize (${prizeCounts.fifth})`
  if (prizeCounts.sixth && prizeCounts.sixth > 0) return `6th Prize (${prizeCounts.sixth})`
  if (prizeCounts.seventh && prizeCounts.seventh > 0) return `7th Prize (${prizeCounts.seventh})`
  if (prizeCounts.general && prizeCounts.general > 0) return `General (${prizeCounts.general})`
  return 'None'
}

export function deriveEvidenceStatus(
  isAvailable: boolean,
  rank: number | null,
  hitRate: number | null,
  baselineDelta: number | null,
  evaluatedTargets: number | null,
  reproductionStatus?: string,
): EvidenceStatusLabel {
  if (!isAvailable || hitRate === null) return 'EVIDENCE UNAVAILABLE'
  if (reproductionStatus === 'CLOSED_UNEXECUTABLE') return 'EXPLORATORY'
  if (evaluatedTargets !== null && evaluatedTargets > 0 && evaluatedTargets <= 50) return 'LOW POWER'
  if (evaluatedTargets !== null && evaluatedTargets > 0 && evaluatedTargets < 300) return 'LIMITED SAMPLE'
  if (rank === 1 && hitRate > 0) return 'DESCRIPTIVE LEADER'
  if (rank !== null && rank <= 3 && baselineDelta !== null && baselineDelta > 0) return 'PARETO FRONTIER'
  if (baselineDelta !== null && baselineDelta <= 0) return 'NO ADJUSTED SUPERIORITY'
  return 'HISTORICAL ONLY'
}

export function deriveEvidenceNotes(
  isAvailable: boolean,
  rank: number | null,
  baselineDelta: number | null,
  evaluatedTargets: number | null,
  ticketCount: TicketCount,
): string {
  if (!isAvailable) {
    return `No canonical multi-ticket backtest evidence is recorded for ticket count ${ticketCount}.`
  }
  const notes: string[] = []
  if (rank === 1) {
    notes.push('Historically strongest strategy at this horizon')
  }
  if (evaluatedTargets !== null && evaluatedTargets > 0 && evaluatedTargets < 300) {
    notes.push(`Limited observation sample size (${evaluatedTargets} evaluated draws)`)
  }
  if (baselineDelta !== null) {
    if (baselineDelta > 0) {
      notes.push('Positive descriptive lift vs uniform random baseline')
    } else if (baselineDelta < 0) {
      notes.push('No adjusted superiority demonstrated vs uniform random baseline')
    } else {
      notes.push('Equivalent to uniform random baseline')
    }
  }
  notes.push('Descriptive historical evidence only; does not infer future performance')
  return notes.join('. ') + '.'
}

export function transformB649Record(
  record: B649MultiTicketRecord,
  horizon: HorizonKey,
  ticketCount: TicketCount,
): BestReplayItem {
  const horizonDef = CANONICAL_HORIZONS.find((h) => h.key === horizon)
  const horizonLabel = horizonDef?.label ?? horizon
  const evaluatedTargets = record.successful_execution_count ?? null
  const isAvailable =
    record.reproduction_status === 'BACKTESTED' &&
    evaluatedTargets !== 0 &&
    record.official_any_prize_rate !== null &&
    record.official_rank !== null

  const rank = record.official_rank ?? record.rank ?? null
  const hitRate = record.official_any_prize_rate !== null && record.official_any_prize_rate !== undefined
    ? Number.parseFloat(record.official_any_prize_rate)
    : null
  const baselineDelta = record.official_random_baseline_delta !== null && record.official_random_baseline_delta !== undefined
    ? Number.parseFloat(record.official_random_baseline_delta)
    : null
  const baselineProbability = record.official_random_baseline_probability !== null && record.official_random_baseline_probability !== undefined
    ? Number.parseFloat(record.official_random_baseline_probability)
    : null
  const winningTargets = record.official_any_prize_count ?? null
  const coverage = record.coverage !== null && record.coverage !== undefined
    ? Number.parseFloat(record.coverage)
    : null

  const prizeCounts: BestReplayPrizeCounts | null = record.official_prize_counts
    ? {
        first: record.official_prize_counts.first,
        second: record.official_prize_counts.second,
        third: record.official_prize_counts.third,
        fourth: record.official_prize_counts.fourth,
        fifth: record.official_prize_counts.fifth,
        sixth: record.official_prize_counts.sixth,
        seventh: record.official_prize_counts.seventh,
        general: record.official_prize_counts.general,
      }
    : null

  const bestHit = extractBestHit(prizeCounts)
  const evidenceStatus = deriveEvidenceStatus(
    isAvailable,
    rank,
    hitRate,
    baselineDelta,
    evaluatedTargets,
    record.reproduction_status,
  )
  const notes = deriveEvidenceNotes(
    isAvailable,
    rank,
    baselineDelta,
    evaluatedTargets,
    ticketCount,
  )

  return {
    id: `B649-${record.strategy_id}-${ticketCount}-${horizon}`,
    rank,
    strategyId: record.strategy_id,
    strategyVersion: record.strategy_version || null,
    legacyMethodId: record.legacy_method_id,
    methodFamily: record.method_family,
    game: 'B649',
    ticketCount,
    horizon,
    horizonLabel,
    evaluatedTargets,
    winningTargets: isAvailable ? winningTargets : null,
    hitRate: isAvailable ? hitRate : null,
    hitRateFormatted: isAvailable ? formatRatePercentage(hitRate) : 'Unavailable',
    baselineProbability: isAvailable ? baselineProbability : null,
    baselineDelta: isAvailable ? baselineDelta : null,
    baselineDeltaFormatted: isAvailable ? formatDeltaPercentage(baselineDelta) : 'Unavailable',
    coverage: isAvailable ? coverage : null,
    bestHit: isAvailable ? bestHit : 'Unavailable',
    prizeCounts: isAvailable ? prizeCounts : null,
    evidenceStatus,
    notes,
    isAvailable,
    reproductionStatus: record.reproduction_status,
    unrankedReason: record.unranked_reason,
  }
}

export const B649_WITHHELD_REASON_CODE = 'AFTER_SELECTION_END'

export function createUnavailableItem(
  game: GameCode,
  strategyId: string,
  strategyVersion: string | null,
  methodFamily: string,
  ticketCount: TicketCount,
  horizon: HorizonKey,
  reasonCode = 'NO_CANONICAL_REPLAY_EVIDENCE',
  customNote?: string,
): BestReplayItem {
  const horizonDef = CANONICAL_HORIZONS.find((h) => h.key === horizon)
  const horizonLabel = horizonDef?.label ?? horizon
  const notes = customNote ?? `No canonical multi-ticket backtest evidence is recorded for ticket count ${ticketCount}.`
  return {
    id: `${game}-${strategyId}-${ticketCount}-${horizon}`,
    rank: null,
    strategyId,
    strategyVersion,
    methodFamily,
    game,
    ticketCount,
    horizon,
    horizonLabel,
    evaluatedTargets: null,
    winningTargets: null,
    hitRate: null,
    hitRateFormatted: 'Unavailable',
    baselineProbability: null,
    baselineDelta: null,
    baselineDeltaFormatted: 'Unavailable',
    coverage: null,
    bestHit: 'Unavailable',
    prizeCounts: null,
    evidenceStatus: 'EVIDENCE UNAVAILABLE',
    notes,
    isAvailable: false,
    unavailableReasonCode: reasonCode,
  }
}

export async function loadB649BestReplayData(
  ticketCounts: readonly TicketCount[],
  horizon: HorizonKey,
  signal?: AbortSignal,
): Promise<BestReplayItem[]> {
  const summary = await fetchB649MultiTicketSummary(signal)
  const availableCountsToFetch = ticketCounts.filter((c) =>
    B649_AVAILABLE_TICKET_COUNTS.includes(c),
  ) as B649PrefixCount[]
  const withheldNotice = b649WithheldNotice(summary)
  if (withheldNotice !== null) {
    return availableCountsToFetch.map((count) =>
      createUnavailableItem(
        'B649',
        'b649_after_selection_end',
        null,
        'withheld_source',
        count,
        horizon,
        B649_WITHHELD_REASON_CODE,
        withheldNotice,
      ),
    )
  }
  if (!summary.records_available) return []

  const results: BestReplayItem[] = []

  const windowKey = horizon as B649HistoryWindow

  const fetchPromises = availableCountsToFetch.map(async (prefixCount) => {
    let offset = 0
    const limit = 100
    let hasMore = true
    const records: B649MultiTicketRecord[] = []

    while (hasMore) {
      const page = await fetchB649MultiTicketRecords(
        {
          prefixCount,
          window: windowKey,
          criterion: 'M3_PLUS',
          limit,
          offset,
        },
        signal,
      )
      if (page.items.length === 0 && records.length < page.total) {
        throw new Error(
          `Incomplete page response for B649 prefix count ${prefixCount}: received ${records.length} of ${page.total} items with no progress.`,
        )
      }
      records.push(...page.items)
      offset = records.length
      hasMore = records.length < page.total
    }

    return records.map((rec) => transformB649Record(rec, horizon, prefixCount))
  })

  const fetchedArrays = await Promise.all(fetchPromises)
  for (const items of fetchedArrays) {
    results.push(...items)
  }

  return results
}

export async function loadP638BestReplayData(
  ticketCounts: readonly TicketCount[],
  horizon: HorizonKey,
  signal?: AbortSignal,
): Promise<BestReplayItem[]> {
  void ticketCounts
  const horizonDef = CANONICAL_HORIZONS.find((h) => h.key === horizon)
  const horizonLabel = horizonDef?.label ?? horizon

  if (horizon !== 'FULL') {
    const unavailableNote = `P638 canonical evidence does not publish an exact ${horizon} ranking window. Descriptive historical evidence only; does not infer future performance.`
    try {
      const runsPage = await listP638Runs({ limit: 5, offset: 0 }, signal)
      if (runsPage.items.length > 0) {
        const latestRun = runsPage.items[0]
        if (latestRun) {
          const rankingPage = await getP638Rankings(latestRun.run_id, signal)
          if (rankingPage.items.length > 0) {
            return rankingPage.items.map((r: P638Ranking): BestReplayItem => ({
              id: `P638-${r.strategy_id}-${r.native_ticket_count || 'unknown'}-${horizon}`,
              sourceRank: r.rank,
              rank: null,
              strategyId: r.strategy_id,
              strategyVersion: r.strategy_version || null,
              methodFamily: 'p638_native',
              game: 'P638',
              ticketCount: Number.isInteger(r.native_ticket_count) && r.native_ticket_count > 0 ? r.native_ticket_count as TicketCount : null,
              horizon,
              horizonLabel,
              evaluatedTargets: null,
              winningTargets: null,
              hitRate: null,
              hitRateFormatted: 'Unavailable',
              baselineProbability: null,
              baselineDelta: null,
              baselineDeltaFormatted: 'Unavailable',
              coverage: null,
              bestHit: 'Unavailable',
              prizeCounts: null,
              evidenceStatus: 'EVIDENCE UNAVAILABLE',
              notes: unavailableNote,
              isAvailable: false,
              unavailableReasonCode: 'NO_CANONICAL_WINDOW_EVIDENCE',
            }))
          }
        }
      }
    } catch {
      // return fallback item below
    }

    return [
      createUnavailableItem(
        'P638',
        'no_canonical_data_p638_t1',
        null,
        'p638_native',
        1,
        horizon,
        'NO_CANONICAL_WINDOW_EVIDENCE',
        unavailableNote,
      ),
    ]
  }

  try {
    const runsPage = await listP638Runs({ limit: 5, offset: 0 }, signal)
    if (!runsPage.items.length) return []
    const latestRun = runsPage.items[0]
    if (!latestRun) return []

    const rankingPage = await getP638Rankings(latestRun.run_id, signal)

    return rankByNativeTicketCount(rankingPage.items.map((r: P638Ranking): BestReplayItem => {
      const evaluatedTargets = r.eligible_target_count ?? null
      const hitRate = evaluatedTargets && evaluatedTargets > 0 && r.winning_target_count !== null
        ? r.winning_target_count / evaluatedTargets
        : null
      const winningTargets = r.winning_target_count ?? null
      const rank = r.native_ticket_count > 0 ? r.rank : null

      const prizeCounts: BestReplayPrizeCounts = {
        first: r.prize_tier_counts.find((p) => p.prize_tier === 'first' || p.prize_tier === '1')?.count ?? 0,
        second: r.prize_tier_counts.find((p) => p.prize_tier === 'second' || p.prize_tier === '2')?.count ?? 0,
        third: r.prize_tier_counts.find((p) => p.prize_tier === 'third' || p.prize_tier === '3')?.count ?? 0,
        fourth: r.prize_tier_counts.find((p) => p.prize_tier === 'fourth' || p.prize_tier === '4')?.count ?? 0,
        fifth: r.prize_tier_counts.find((p) => p.prize_tier === 'fifth' || p.prize_tier === '5')?.count ?? 0,
      }

      const evidenceStatus = deriveEvidenceStatus(
        true,
        rank,
        hitRate,
        null,
        evaluatedTargets,
      )
      const notes = deriveEvidenceNotes(
        true,
        rank,
        null,
        evaluatedTargets,
        1,
      )

      return {
        id: `P638-${r.strategy_id}-${r.native_ticket_count || 'unknown'}-${horizon}`,
        sourceRank: rank,
        rank,
        strategyId: r.strategy_id,
        strategyVersion: r.strategy_version || null,
        methodFamily: 'p638_native',
        game: 'P638',
        ticketCount: Number.isInteger(r.native_ticket_count) && r.native_ticket_count > 0 ? r.native_ticket_count as TicketCount : null,
        horizon,
        horizonLabel,
        evaluatedTargets,
        winningTargets,
        hitRate,
        hitRateFormatted: formatRatePercentage(hitRate),
        baselineProbability: null,
        baselineDelta: null,
        baselineDeltaFormatted: 'Unavailable',
        coverage: null,
        bestHit: extractBestHit(prizeCounts),
        prizeCounts,
        evidenceStatus,
        notes,
        isAvailable: true,
      }
    }))
  } catch {
    return []
  }
}

export async function loadT539BestReplayData(
  ticketCounts: readonly TicketCount[],
  horizon: HorizonKey,
  signal?: AbortSignal,
): Promise<BestReplayItem[]> {
  void ticketCounts
  const horizonDef = CANONICAL_HORIZONS.find((h) => h.key === horizon)
  const horizonLabel = horizonDef?.label ?? horizon

  if (horizon !== 'FULL') {
    const unavailableNote = `T539 canonical evidence does not publish an exact ${horizon} ranking window. Descriptive historical evidence only; does not infer future performance.`
    try {
      const runsPage = await listT539Runs({ limit: 5, offset: 0 }, signal)
      if (runsPage.items.length > 0) {
        const latestRun = runsPage.items[0]
        if (latestRun) {
          const rankingPage = await getT539Rankings(latestRun.run_id, signal)
          if (rankingPage.items.length > 0) {
            return rankingPage.items.map((r: T539Ranking): BestReplayItem => ({
              id: `T539-${r.strategy_id}-${r.native_ticket_count || 'unknown'}-${horizon}`,
              sourceRank: r.rank,
              rank: null,
              strategyId: r.strategy_id,
              strategyVersion: r.strategy_version || null,
              methodFamily: 't539_native',
              game: 'T539',
              ticketCount: Number.isInteger(r.native_ticket_count) && r.native_ticket_count > 0 ? r.native_ticket_count as TicketCount : null,
              horizon,
              horizonLabel,
              evaluatedTargets: null,
              winningTargets: null,
              hitRate: null,
              hitRateFormatted: 'Unavailable',
              baselineProbability: null,
              baselineDelta: null,
              baselineDeltaFormatted: 'Unavailable',
              coverage: null,
              bestHit: 'Unavailable',
              prizeCounts: null,
              evidenceStatus: 'EVIDENCE UNAVAILABLE',
              notes: unavailableNote,
              isAvailable: false,
              unavailableReasonCode: 'NO_CANONICAL_WINDOW_EVIDENCE',
            }))
          }
        }
      }
    } catch {
      // return fallback item below
    }

    return [
      createUnavailableItem(
        'T539',
        'no_canonical_data_t539_t1',
        null,
        't539_native',
        1,
        horizon,
        'NO_CANONICAL_WINDOW_EVIDENCE',
        unavailableNote,
      ),
    ]
  }

  try {
    const runsPage = await listT539Runs({ limit: 5, offset: 0 }, signal)
    if (!runsPage.items.length) return []
    const latestRun = runsPage.items[0]
    if (!latestRun) return []

    const rankingPage = await getT539Rankings(latestRun.run_id, signal)

    return rankByNativeTicketCount(rankingPage.items.map((r: T539Ranking): BestReplayItem => {
      const evaluatedTargets = r.eligible_target_count ?? null
      const hitRate = r.eligible_target_count > 0 && r.winning_target_count !== null
        ? r.winning_target_count / r.eligible_target_count
        : null
      const winningTargets = r.winning_target_count ?? null
      const rank = r.native_ticket_count > 0 ? r.rank : null

      const prizeCounts: BestReplayPrizeCounts = {
        first: r.prize_tier_counts.find((p) => p.prize_tier === 'first' || p.prize_tier === '1')?.count ?? 0,
        second: r.prize_tier_counts.find((p) => p.prize_tier === 'second' || p.prize_tier === '2')?.count ?? 0,
        third: r.prize_tier_counts.find((p) => p.prize_tier === 'third' || p.prize_tier === '3')?.count ?? 0,
        fourth: r.prize_tier_counts.find((p) => p.prize_tier === 'fourth' || p.prize_tier === '4')?.count ?? 0,
        fifth: r.prize_tier_counts.find((p) => p.prize_tier === 'fifth' || p.prize_tier === '5')?.count ?? 0,
      }

      const evidenceStatus = deriveEvidenceStatus(
        true,
        rank,
        hitRate,
        null,
        evaluatedTargets,
      )
      const notes = deriveEvidenceNotes(
        true,
        rank,
        null,
        evaluatedTargets,
        1,
      )

      return {
        id: `T539-${r.strategy_id}-${r.native_ticket_count || 'unknown'}-${horizon}`,
        sourceRank: rank,
        rank,
        strategyId: r.strategy_id,
        strategyVersion: r.strategy_version || null,
        methodFamily: 't539_native',
        game: 'T539',
        ticketCount: Number.isInteger(r.native_ticket_count) && r.native_ticket_count > 0 ? r.native_ticket_count as TicketCount : null,
        horizon,
        horizonLabel,
        evaluatedTargets,
        winningTargets,
        hitRate,
        hitRateFormatted: formatRatePercentage(hitRate),
        baselineProbability: null,
        baselineDelta: null,
        baselineDeltaFormatted: 'Unavailable',
        coverage: null,
        bestHit: extractBestHit(prizeCounts),
        prizeCounts,
        evidenceStatus,
        notes,
        isAvailable: true,
      }
    }))
  } catch {
    return []
  }
}
