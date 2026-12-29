import type { ReplayBackfillLotteryType } from '../../api/replayBackfill'

const REPLAY_HISTORY_LOTTERY_TYPES = ['BIG_LOTTO', 'DAILY_539', 'POWER_LOTTO'] as const
const SOURCE_PARITY_CONCLUSIONS = [
  'SAME',
  'TIE_ONLY',
  'DIFFERENT',
  'UNSEEDED',
  'UNRESOLVED',
  'NO_ORIGINAL',
  'NOT_CHECKED',
  'UNAVAILABLE',
] as const

export type ReplaySourceParityConclusion = (typeof SOURCE_PARITY_CONCLUSIONS)[number]

export interface ReplaySourceParityMarker {
  conclusion: ReplaySourceParityConclusion
  comparedPeriods: number | null
  differentPeriods: number | null
  repairedStrategyId: string | null
  repairedStrategyEnabled: boolean | null
}

export interface ExactReplayHistoryIdentity {
  lotteryType: ReplayBackfillLotteryType
  strategyId: string
  strategyVersion: string
  runId: string
  sourceParity?: ReplaySourceParityMarker
}

export type ReplayHistoryLink =
  | { kind: 'none' }
  | { kind: 'legacy'; strategyId?: string; runId?: string }
  | ({ kind: 'exact' } & ExactReplayHistoryIdentity)
  | { kind: 'invalid'; message: string }

const exactIdentityParams = [
  'replay_lottery_type',
  'replay_strategy_version',
] as const
const sourceParityParams = [
  'replay_source_parity',
  'replay_source_compared_periods',
  'replay_source_different_periods',
  'replay_source_repaired_strategy_id',
  'replay_source_repaired_strategy_enabled',
] as const

function readCount(value: string | null): number | null | undefined {
  if (value === null) return null
  if (!/^(0|[1-9]\d*)$/.test(value)) return undefined
  const parsed = Number(value)
  return Number.isSafeInteger(parsed) ? parsed : undefined
}

function readSourceParity(params: URLSearchParams): ReplaySourceParityMarker | null | undefined {
  const present = sourceParityParams.some((name) => params.has(name))
  if (!present) return null
  if (sourceParityParams.some((name) => params.getAll(name).length > 1)) return undefined
  const rawConclusion = params.get('replay_source_parity')
  if (!SOURCE_PARITY_CONCLUSIONS.includes(rawConclusion as ReplaySourceParityConclusion)) {
    return undefined
  }
  const comparedPeriods = readCount(params.get('replay_source_compared_periods'))
  const differentPeriods = readCount(params.get('replay_source_different_periods'))
  if (
    comparedPeriods === undefined ||
    differentPeriods === undefined ||
    (differentPeriods !== null && comparedPeriods !== null && differentPeriods > comparedPeriods)
  ) {
    return undefined
  }
  const repairedStrategyId = params.get('replay_source_repaired_strategy_id')
  const repairedEnabledValue = params.get('replay_source_repaired_strategy_enabled')
  const repairedStrategyEnabled = repairedEnabledValue === null || repairedEnabledValue === 'unknown'
    ? null
    : repairedEnabledValue === 'true'
      ? true
      : repairedEnabledValue === 'false'
        ? false
        : undefined
  if (repairedStrategyEnabled === undefined || (repairedStrategyId !== null && !repairedStrategyId.trim())) {
    return undefined
  }
  return {
    conclusion: rawConclusion as ReplaySourceParityConclusion,
    comparedPeriods,
    differentPeriods,
    repairedStrategyId,
    repairedStrategyEnabled,
  }
}

export function readReplayHistoryLink(search: string): ReplayHistoryLink {
  const params = new URLSearchParams(search)
  const hasExactIdentity = exactIdentityParams.some((name) => params.has(name))
  const runValue = params.get('replay_run_id')
  const strategyValue = params.get('replay_strategy_id')

  if (hasExactIdentity) {
    const lotteryValue = params.get('replay_lottery_type')?.trim() ?? ''
    const strategyVersion = params.get('replay_strategy_version')?.trim() ?? ''
    const strategyId = strategyValue?.trim() ?? ''
    const runId = runValue?.trim() ?? ''
    if (
      ['replay_lottery_type', 'replay_strategy_id', 'replay_strategy_version', 'replay_run_id']
        .some((name) => params.getAll(name).length !== 1) ||
      !REPLAY_HISTORY_LOTTERY_TYPES.includes(lotteryValue as (typeof REPLAY_HISTORY_LOTTERY_TYPES)[number]) ||
      !strategyId || !strategyVersion || !runId
    ) {
      return {
        kind: 'invalid',
        message: '排行連結參數不完整或無效，已回到歷史頁預設條件。',
      }
    }
    const sourceParity = readSourceParity(params)
    if (sourceParity === undefined) {
      return {
        kind: 'invalid',
        message: '排行連結的原始程式核對資訊無效，已回到歷史頁預設條件。',
      }
    }
    return {
      kind: 'exact',
      lotteryType: lotteryValue as ReplayBackfillLotteryType,
      strategyId,
      strategyVersion,
      runId,
      ...(sourceParity !== null ? { sourceParity } : {}),
    }
  }

  if (runValue !== null || strategyValue !== null) {
    const runId = runValue?.trim() ?? ''
    const strategyId = strategyValue?.trim() ?? ''
    if (
      params.getAll('replay_run_id').length > 1 ||
      params.getAll('replay_strategy_id').length > 1 ||
      (runValue !== null && !runId) ||
      (strategyValue !== null && !strategyId)
    ) {
      return {
        kind: 'invalid',
        message: '歷史連結的 Run 或策略代號是空值，已回到歷史頁預設條件。',
      }
    }
    return {
      kind: 'legacy',
      ...(strategyValue !== null ? { strategyId } : {}),
      ...(runValue !== null ? { runId } : {}),
    }
  }

  return { kind: 'none' }
}

export function buildReplayHistoryHref(
  currentHref: string,
  identity: ExactReplayHistoryIdentity,
): string {
  const url = new URL(currentHref, 'http://localhost')
  url.searchParams.set('replay_lottery_type', identity.lotteryType)
  url.searchParams.set('replay_strategy_id', identity.strategyId)
  url.searchParams.set('replay_strategy_version', identity.strategyVersion)
  url.searchParams.set('replay_run_id', identity.runId)
  if (identity.sourceParity !== undefined) {
    const sourceParity = identity.sourceParity
    url.searchParams.set('replay_source_parity', sourceParity.conclusion)
    if (sourceParity.comparedPeriods === null) url.searchParams.delete('replay_source_compared_periods')
    else url.searchParams.set('replay_source_compared_periods', String(sourceParity.comparedPeriods))
    if (sourceParity.differentPeriods === null) url.searchParams.delete('replay_source_different_periods')
    else url.searchParams.set('replay_source_different_periods', String(sourceParity.differentPeriods))
    if (sourceParity.repairedStrategyId === null) url.searchParams.delete('replay_source_repaired_strategy_id')
    else url.searchParams.set('replay_source_repaired_strategy_id', sourceParity.repairedStrategyId)
    url.searchParams.set(
      'replay_source_repaired_strategy_enabled',
      sourceParity.repairedStrategyEnabled === null ? 'unknown' : String(sourceParity.repairedStrategyEnabled),
    )
  }
  url.hash = '/replay-history'
  return `${url.pathname}${url.search}${url.hash}`
}
