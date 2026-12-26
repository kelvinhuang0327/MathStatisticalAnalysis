import type { ReplayBackfillLotteryType } from '../../api/replayBackfill'

const REPLAY_HISTORY_LOTTERY_TYPES = ['BIG_LOTTO', 'DAILY_539', 'POWER_LOTTO'] as const

export interface ExactReplayHistoryIdentity {
  lotteryType: ReplayBackfillLotteryType
  strategyId: string
  strategyVersion: string
  runId: string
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
    return {
      kind: 'exact',
      lotteryType: lotteryValue as ReplayBackfillLotteryType,
      strategyId,
      strategyVersion,
      runId,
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
  url.hash = '/replay-history'
  return `${url.pathname}${url.search}${url.hash}`
}
