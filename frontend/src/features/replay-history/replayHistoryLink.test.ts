import { describe, expect, it } from 'vitest'

import { buildReplayHistoryHref, readReplayHistoryLink } from './replayHistoryLink'

describe('replay history deep links', () => {
  it.each(['BIG_LOTTO', 'POWER_LOTTO', 'DAILY_539'] as const)(
    'builds and reads an exact %s Run×version URL while preserving ranking filters',
    (lotteryType) => {
      const href = buildReplayHistoryHref(
        'https://lotto.test/?lottery=POWER_LOTTO&window=FULL&tickets=20#/ranking-matrix',
        {
          lotteryType,
          strategyId: 'strategy-a',
          strategyVersion: 'v3',
          runId: 'run-7',
        },
      )
      const url = new URL(href, 'https://lotto.test')

      expect(url.hash).toBe('#/replay-history')
      expect(url.searchParams.get('lottery')).toBe('POWER_LOTTO')
      expect(url.searchParams.get('window')).toBe('FULL')
      expect(url.searchParams.get('tickets')).toBe('20')
      expect(readReplayHistoryLink(url.search)).toEqual({
        kind: 'exact',
        lotteryType,
        strategyId: 'strategy-a',
        strategyVersion: 'v3',
        runId: 'run-7',
      })
    },
  )

  it('keeps legacy Run and strategy links valid', () => {
    expect(readReplayHistoryLink('?replay_run_id=run-1&replay_strategy_id=strategy-1')).toEqual({
      kind: 'legacy',
      runId: 'run-1',
      strategyId: 'strategy-1',
    })
    expect(readReplayHistoryLink('?replay_run_id=run-1')).toEqual({ kind: 'legacy', runId: 'run-1' })
  })

  it('preserves source parity details when opening the strategy history', () => {
    const href = buildReplayHistoryHref('https://lotto.test/#/ranking-matrix', {
      lotteryType: 'BIG_LOTTO',
      strategyId: 'strategy-a',
      strategyVersion: 'v2',
      runId: 'run-7',
      sourceParity: {
        conclusion: 'DIFFERENT',
        comparedPeriods: 100,
        differentPeriods: 7,
        repairedStrategyId: 'strategy-a-fixed',
        repairedStrategyEnabled: true,
      },
    })

    expect(readReplayHistoryLink(new URL(href, 'https://lotto.test').search)).toMatchObject({
      kind: 'exact',
      sourceParity: {
        conclusion: 'DIFFERENT',
        comparedPeriods: 100,
        differentPeriods: 7,
        repairedStrategyId: 'strategy-a-fixed',
        repairedStrategyEnabled: true,
      },
    })
  })

  it.each([
    '?replay_lottery_type=UNKNOWN&replay_strategy_id=strategy&replay_strategy_version=v1&replay_run_id=run',
    '?replay_lottery_type=BIG_LOTTO&replay_strategy_id=strategy&replay_run_id=run',
    '?replay_lottery_type=BIG_LOTTO&replay_strategy_version=v1&replay_run_id=run',
    '?replay_lottery_type=BIG_LOTTO&replay_strategy_id=strategy&replay_strategy_version=v1&replay_strategy_version=v2&replay_run_id=run',
    '?replay_lottery_type=BIG_LOTTO&replay_strategy_id=strategy&replay_strategy_version=v1&replay_run_id=run&replay_source_parity=DIFFERENT&replay_source_compared_periods=2&replay_source_different_periods=3',
    '?replay_run_id=%20&replay_strategy_id=strategy',
  ])('rejects invalid or incomplete URL identity %s', (search) => {
    expect(readReplayHistoryLink(search)).toMatchObject({ kind: 'invalid' })
  })

  it('preserves NO_ORIGINAL source parity markers', () => {
    const href = buildReplayHistoryHref('https://lotto.test/#/ranking-matrix', {
      lotteryType: 'BIG_LOTTO',
      strategyId: 'research-native',
      strategyVersion: 'v1',
      runId: 'run-9',
      sourceParity: {
        conclusion: 'NO_ORIGINAL',
        comparedPeriods: 0,
        differentPeriods: null,
        repairedStrategyId: null,
        repairedStrategyEnabled: null,
      },
    })

    expect(readReplayHistoryLink(new URL(href, 'https://lotto.test').search)).toMatchObject({
      kind: 'exact',
      sourceParity: {
        conclusion: 'NO_ORIGINAL',
        comparedPeriods: 0,
        differentPeriods: null,
      },
    })
  })

  it('returns the default state when no replay parameters are present', () => {
    expect(readReplayHistoryLink('?lottery=POWER_LOTTO&window=FULL&tickets=20')).toEqual({ kind: 'none' })
  })
})
