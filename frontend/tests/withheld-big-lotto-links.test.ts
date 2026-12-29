import { describe, expect, it } from 'vitest'

import {
  buildBigLottoRankingHref,
  buildBigLottoReplayHistoryHref,
} from '../src/features/replay-history/withheldBigLottoLinks'

describe('withheld Big Lotto destinations', () => {
  it('selects Big Lotto and carries supported ranking selections', () => {
    const href = buildBigLottoRankingHref('http://localhost/#/b649-multi-ticket-records', {
      window: 'RECENT_750',
      tickets: 10,
    })
    const url = new URL(href, 'http://localhost')

    expect(url.searchParams.get('lottery')).toBe('BIG_LOTTO')
    expect(url.searchParams.get('window')).toBe('RECENT_750')
    expect(url.searchParams.get('tickets')).toBe('10')
    expect(url.hash).toBe('#/ranking-matrix')
  })

  it('leaves unsupported period and ticket values to ranking defaults', () => {
    const href = buildBigLottoRankingHref('http://localhost/?lottery=DAILY_539#/b649-replay', {
      window: '115000011',
      tickets: 15,
    })
    const url = new URL(href, 'http://localhost')

    expect(url.searchParams.get('lottery')).toBe('BIG_LOTTO')
    expect(url.searchParams.has('window')).toBe(false)
    expect(url.searchParams.has('tickets')).toBe(false)
  })

  it('opens the Big Lotto replay history route without stale parameters', () => {
    expect(buildBigLottoReplayHistoryHref('http://localhost/?lottery=DAILY_539#/ranking-matrix'))
      .toBe('/#/replay-history')
  })
})
