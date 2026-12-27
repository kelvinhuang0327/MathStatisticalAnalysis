import type { LotteryType, OfficialRankingRow } from '../../api/rankingMatrix'

const FAMILY_ALPHA = 0.05
const BIG_LOTTO_CURRENT_RULE_START = 103000081n
const PROBABILITY_EPSILON = 1e-12

type RuleAwareRow = Pick<OfficialRankingRow, 'target_ids' | 'warmup_excluded_count'>
type LayoutUpgradeRow = RuleAwareRow & Pick<OfficialRankingRow, 'ticket_count' | 'evaluated' | 'exact_expectation'>
type LuckLineRow = RuleAwareRow & Pick<
  OfficialRankingRow,
  'comparison_rank' | 'comparison_group_size' | 'evaluated' | 'successes' | 'exact_expectation'
>
type FamilyCorrectionRow = Pick<
  OfficialRankingRow,
  'rank' | 'predictive_gain_p_value' | 'comparison_p_holm'
> & Partial<Pick<OfficialRankingRow, 'ticket_sequence_fingerprint' | 'comparison_group_id'>>

export type LayoutUpgrade =
  | { kind: 'already_best' }
  | { kind: 'available'; percentagePoints: number }
  | { kind: 'unavailable'; reason: string }

export type LuckLine =
  | {
      kind: 'available'
      strategyCount: number
      expectedRate: number
      firstRate: number
      difference: number
    }
  | { kind: 'unavailable'; reason: string }

export interface BinomialRate {
  trials: number
  probability: number
}

type ExactSortRow = Pick<
  OfficialRankingRow,
  'ticket_count' | 'comparison_group_id' | 'comparison_group_size' | 'comparison_rank' |
  'rank' | 'strategy_id' | 'exact_expectation'
>

type PredictiveExpectationRow = Pick<
  OfficialRankingRow,
  'ticket_count' | 'comparison_group_id' | 'predictive_gain' | 'comparison_rank' | 'exact_expectation'
>

export interface ExpectedExpectationLossSummary {
  maximumLoss: number | null
  comparableGroupCount: number
  incompleteGroupCount: number
}

function compareGroupScope(a: ExactSortRow, b: ExactSortRow): number {
  return (a.ticket_count ?? Number.MAX_SAFE_INTEGER) - (b.ticket_count ?? Number.MAX_SAFE_INTEGER)
    || Number(!a.comparison_group_id) - Number(!b.comparison_group_id)
    || (b.comparison_group_size ?? 0) - (a.comparison_group_size ?? 0)
    || (a.comparison_group_id ?? '').localeCompare(b.comparison_group_id ?? '')
}

function sameComparisonGroup(a: ExactSortRow, b: ExactSortRow): boolean {
  return a.ticket_count === b.ticket_count
    && a.comparison_group_id !== null
    && a.comparison_group_id !== undefined
    && a.comparison_group_id === b.comparison_group_id
}

function compareExistingRank(a: ExactSortRow, b: ExactSortRow): number {
  return (a.comparison_rank ?? Number.MAX_SAFE_INTEGER) - (b.comparison_rank ?? Number.MAX_SAFE_INTEGER)
    || (a.rank ?? Number.MAX_SAFE_INTEGER) - (b.rank ?? Number.MAX_SAFE_INTEGER)
    || a.strategy_id.localeCompare(b.strategy_id)
}

/** Sort exact expectations only inside the same ticket-count comparison group. */
export function sortByExactExpectation<T extends ExactSortRow>(rows: readonly T[]): T[] {
  return rows.slice().sort((a, b) => {
    const sameGroup = sameComparisonGroup(a, b)
    const scopeOrder = sameGroup ? 0 : compareGroupScope(a, b)
    if (scopeOrder !== 0) return scopeOrder
    if (sameGroup) {
      const aExpected = a.exact_expectation ?? null
      const bExpected = b.exact_expectation ?? null
      if (aExpected === null && bExpected !== null) return 1
      if (aExpected !== null && bExpected === null) return -1
      if (aExpected !== null && bExpected !== null && aExpected !== bExpected) return bExpected - aExpected
    }
    return compareExistingRank(a, b)
  })
}

/** Measure the largest exact-expectation drop among visible predictive-gain group leaders. */
export function expectedExpectationLossByPredictiveLeader(
  rows: readonly PredictiveExpectationRow[],
): ExpectedExpectationLossSummary {
  const groups = new Map<string, PredictiveExpectationRow[]>()
  for (const row of rows) {
    if (row.comparison_group_id === null || row.comparison_group_id === undefined) continue
    const key = JSON.stringify([row.ticket_count, row.comparison_group_id])
    const group = groups.get(key) ?? []
    group.push(row)
    groups.set(key, group)
  }

  const losses: number[] = []
  let incompleteGroupCount = 0
  for (const group of groups.values()) {
    const candidates = group.filter((row) => row.predictive_gain !== null && row.predictive_gain !== undefined)
    candidates.sort((a, b) => (b.predictive_gain ?? 0) - (a.predictive_gain ?? 0)
      || (a.comparison_rank ?? Number.MAX_SAFE_INTEGER) - (b.comparison_rank ?? Number.MAX_SAFE_INTEGER))
    const leader = candidates[0]
    if (leader === undefined) continue
    if (leader.exact_expectation === null || leader.exact_expectation === undefined
      || group.some((row) => row.exact_expectation === null || row.exact_expectation === undefined)) {
      incompleteGroupCount += 1
      continue
    }
    const groupMaximum = Math.max(...group.map((row) => row.exact_expectation ?? Number.NEGATIVE_INFINITY))
    losses.push(Math.max(0, groupMaximum - leader.exact_expectation))
  }
  return {
    maximumLoss: losses.length === 0 ? null : Math.max(...losses),
    comparableGroupCount: losses.length,
    incompleteGroupCount,
  }
}

function historicalBigLottoRuleReason(row: RuleAwareRow, lottery: LotteryType): string | null {
  if (lottery !== 'BIG_LOTTO') return null
  const excluded = Math.max(0, row.warmup_excluded_count ?? 0)
  const evaluatedTargetIds = row.target_ids.slice(excluded)
  if (evaluatedTargetIds.length === 0) return null

  for (const drawId of evaluatedTargetIds) {
    if (!/^\d+$/.test(drawId)) return '評估期別無法核對大樂透歷史獎制'
    if (BigInt(drawId) < BIG_LOTTO_CURRENT_RULE_START) {
      return '評估期包含 103000081 之前期別；最佳排法資料使用現行獎制'
    }
  }
  return null
}

export function calculateLayoutUpgrade(
  row: LayoutUpgradeRow,
  lottery: LotteryType,
  bestKnownProbability: number | null | undefined,
): LayoutUpgrade {
  const ruleReason = historicalBigLottoRuleReason(row, lottery)
  if (ruleReason !== null) return { kind: 'unavailable', reason: ruleReason }
  if (row.ticket_count === null || row.ticket_count <= 0) {
    return { kind: 'unavailable', reason: '注數不明' }
  }
  if (row.ticket_count > 20) return { kind: 'unavailable', reason: '注數超過 20 注' }
  if (row.evaluated <= 0) return { kind: 'unavailable', reason: '沒有可評估期別' }
  if (row.exact_expectation === null) return { kind: 'unavailable', reason: '缺少精確期望' }
  if (bestKnownProbability === null || bestKnownProbability === undefined) {
    return { kind: 'unavailable', reason: '最佳排法資料缺漏' }
  }
  if (
    !Number.isFinite(row.exact_expectation) ||
    row.exact_expectation < 0 ||
    row.exact_expectation > 1 ||
    !Number.isFinite(bestKnownProbability) ||
    bestKnownProbability < 0 ||
    bestKnownProbability > 1
  ) {
    return { kind: 'unavailable', reason: '機率資料超出範圍' }
  }

  const difference = bestKnownProbability - row.exact_expectation
  if (difference < -PROBABILITY_EPSILON) {
    return { kind: 'unavailable', reason: '精確期望高於定案表的最佳機率' }
  }
  if (difference <= PROBABILITY_EPSILON) return { kind: 'already_best' }
  return { kind: 'available', percentagePoints: difference * 100 }
}

function binomialMass(trials: number, probability: number): Float64Array {
  const mass = new Float64Array(trials + 1)
  if (probability === 0) {
    mass[0] = 1
    return mass
  }
  if (probability === 1) {
    mass[trials] = 1
    return mass
  }

  const mode = Math.floor((trials + 1) * probability)
  mass[mode] = 1
  for (let successes = mode; successes > 0; successes -= 1) {
    mass[successes - 1] =
      mass[successes] * (successes / (trials - successes + 1)) * ((1 - probability) / probability)
  }
  for (let successes = mode; successes < trials; successes += 1) {
    mass[successes + 1] =
      mass[successes] * ((trials - successes) / (successes + 1)) * (probability / (1 - probability))
  }

  let total = 0
  for (const value of mass) total += value
  for (let successes = 0; successes <= trials; successes += 1) mass[successes] /= total
  return mass
}

function updateLogProduct(
  rowIndex: number,
  massAtRate: number,
  cumulative: Float64Array,
  zeroCount: { value: number },
  logProduct: { value: number },
): void {
  const previous = cumulative[rowIndex] ?? 0
  const next = Math.min(1, previous + massAtRate)
  if (previous === next) return
  cumulative[rowIndex] = next
  if (previous === 0) {
    zeroCount.value -= 1
    logProduct.value += Math.log(next)
  } else {
    logProduct.value += Math.log(next) - Math.log(previous)
  }
}

function probabilityAtOrBelowMaximum(
  zeroCount: { value: number },
  logProduct: { value: number },
): number {
  return zeroCount.value > 0 ? 0 : Math.exp(logProduct.value)
}

interface SupportEvent {
  rowIndex: number
  successes: number
  trials: number
}

function compareEvents(left: SupportEvent, right: SupportEvent): number {
  return left.successes * right.trials - right.successes * left.trials
}

function pushEvent(heap: SupportEvent[], event: SupportEvent): void {
  heap.push(event)
  let index = heap.length - 1
  while (index > 0) {
    const parent = Math.floor((index - 1) / 2)
    const parentEvent = heap[parent]
    if (parentEvent === undefined || compareEvents(parentEvent, event) <= 0) break
    heap[index] = parentEvent
    index = parent
  }
  heap[index] = event
}

function popEvent(heap: SupportEvent[]): SupportEvent | undefined {
  const first = heap[0]
  const last = heap.pop()
  if (first === undefined || last === undefined || heap.length === 0) return first

  let index = 0
  while (true) {
    const left = index * 2 + 1
    const right = left + 1
    if (left >= heap.length) break
    let child = left
    const leftEvent = heap[left]
    const rightEvent = heap[right]
    if (
      right < heap.length &&
      leftEvent !== undefined &&
      rightEvent !== undefined &&
      compareEvents(rightEvent, leftEvent) < 0
    ) {
      child = right
    }
    const childEvent = heap[child]
    if (childEvent === undefined || compareEvents(last, childEvent) <= 0) break
    heap[index] = childEvent
    index = child
  }
  heap[index] = last
  return first
}

function nextPositiveSupport(mass: Float64Array, start: number): number | null {
  for (let successes = start; successes < mass.length; successes += 1) {
    if ((mass[successes] ?? 0) > 0) return successes
  }
  return null
}

export function expectedMaximumSuccessRate(rows: readonly BinomialRate[]): number | null {
  if (
    rows.length === 0 ||
    rows.some((row) =>
      !Number.isSafeInteger(row.trials) ||
      row.trials <= 0 ||
      !Number.isFinite(row.probability) ||
      row.probability < 0 ||
      row.probability > 1,
    )
  ) {
    return null
  }

  const masses = rows.map((row) => binomialMass(row.trials, row.probability))
  const cumulative = new Float64Array(rows.length)
  const zeroCount = { value: rows.length }
  const logProduct = { value: 0 }

  if (rows.every((row) => row.trials === rows[0]?.trials)) {
    const trials = rows[0]!.trials
    let expectedRate = 0
    for (let successes = 0; successes <= trials; successes += 1) {
      if (successes > 0) {
        expectedRate +=
          (1 / trials) * (1 - probabilityAtOrBelowMaximum(zeroCount, logProduct))
      }
      for (let rowIndex = 0; rowIndex < rows.length; rowIndex += 1) {
        updateLogProduct(
          rowIndex,
          masses[rowIndex]?.[successes] ?? 0,
          cumulative,
          zeroCount,
          logProduct,
        )
      }
    }
    return expectedRate
  }

  const heap: SupportEvent[] = []
  for (let rowIndex = 0; rowIndex < rows.length; rowIndex += 1) {
    const mass = masses[rowIndex]
    const first = mass === undefined ? null : nextPositiveSupport(mass, 0)
    const row = rows[rowIndex]
    if (first !== null && row !== undefined) {
      pushEvent(heap, { rowIndex, successes: first, trials: row.trials })
    }
  }

  let expectedRate = 0
  let previousRate = 0
  while (heap.length > 0) {
    const threshold = heap[0]
    if (threshold === undefined) break
    const rate = threshold.successes / threshold.trials
    expectedRate += (rate - previousRate) * (1 - probabilityAtOrBelowMaximum(zeroCount, logProduct))

    while (heap[0] !== undefined && compareEvents(heap[0], threshold) === 0) {
      const event = popEvent(heap)
      if (event === undefined) break
      const mass = masses[event.rowIndex]
      const row = rows[event.rowIndex]
      if (mass === undefined || row === undefined) continue
      updateLogProduct(
        event.rowIndex,
        mass[event.successes] ?? 0,
        cumulative,
        zeroCount,
        logProduct,
      )
      const next = nextPositiveSupport(mass, event.successes + 1)
      if (next !== null) {
        pushEvent(heap, { rowIndex: event.rowIndex, successes: next, trials: row.trials })
      }
    }
    previousRate = rate
  }
  expectedRate += (1 - previousRate) * (1 - probabilityAtOrBelowMaximum(zeroCount, logProduct))
  return expectedRate
}

export function calculateLuckLine(
  rows: readonly LuckLineRow[],
  declaredGroupSize: number | null | undefined,
  lottery: LotteryType,
): LuckLine {
  if (!Number.isSafeInteger(declaredGroupSize) || declaredGroupSize === null || declaredGroupSize === undefined) {
    return { kind: 'unavailable', reason: '比較組大小不明' }
  }
  if (declaredGroupSize <= 1) return { kind: 'unavailable', reason: '組內少於兩列' }
  if (rows.length !== declaredGroupSize) {
    return { kind: 'unavailable', reason: `組內列資料不完整（${rows.length}/${declaredGroupSize}）` }
  }

  for (const row of rows) {
    const ruleReason = historicalBigLottoRuleReason(row, lottery)
    if (ruleReason !== null) return { kind: 'unavailable', reason: ruleReason }
    if (row.evaluated <= 0) return { kind: 'unavailable', reason: '組內有列沒有可評估期別' }
    if (row.exact_expectation === null) return { kind: 'unavailable', reason: '組內有列缺少精確期望' }
  }

  const first = rows.find((row) => row.comparison_rank === 1)
  if (first === undefined || first.evaluated <= 0) {
    return { kind: 'unavailable', reason: '第一名的成功率資料缺漏' }
  }
  const expectedRate = expectedMaximumSuccessRate(
    rows.map((row) => ({ trials: row.evaluated, probability: row.exact_expectation! })),
  )
  if (expectedRate === null) return { kind: 'unavailable', reason: '組內精確期望無法計算' }
  const firstRate = first.successes / first.evaluated
  return {
    kind: 'available',
    strategyCount: rows.length,
    expectedRate,
    firstRate,
    difference: firstRate - expectedRate,
  }
}

export function withinGroupOnlyWarningRows<T extends FamilyCorrectionRow>(rows: readonly T[]): Set<T> {
  const entries = rows.map((row, index) => ({
    row, index, p: row.predictive_gain_p_value,
    key: row.ticket_sequence_fingerprint && row.comparison_group_id
      ? JSON.stringify([row.comparison_group_id, row.ticket_sequence_fingerprint])
      : `row:${index}`,
  }))
  const seen = new Set<string>()
  const scored = entries
    .filter((entry): entry is { row: T; index: number; p: number; key: string } =>
      entry.row.rank !== null &&
      entry.row.rank !== undefined &&
      typeof entry.p === 'number' &&
      Number.isFinite(entry.p) &&
      entry.p >= 0 &&
      entry.p <= 1,
    )
    .filter((entry) => {
      if (seen.has(entry.key)) return false
      seen.add(entry.key)
      return true
    })
    .sort((left, right) => left.p - right.p || left.index - right.index)

  let previousAdjusted = 0
  const familyAdjusted = new Map<string, number>()
  for (let index = 0; index < scored.length; index += 1) {
    const item = scored[index]
    if (item === undefined) continue
    previousAdjusted = Math.max(previousAdjusted, Math.min(1, (scored.length - index) * item.p))
    familyAdjusted.set(item.key, previousAdjusted)
  }

  return new Set(
    entries.filter(({ row, key }) => {
      const local = row.comparison_p_holm
      const global = familyAdjusted.get(key)
      return (
        typeof local === 'number' &&
        local < FAMILY_ALPHA &&
        global !== undefined &&
        global >= FAMILY_ALPHA
      )
    }).map(({ row }) => row),
  )
}
