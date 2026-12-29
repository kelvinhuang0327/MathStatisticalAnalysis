const RANKING_WINDOWS = new Set(['FULL', 'RECENT_750', 'RECENT_300', 'RECENT_50'])
const RANKING_TICKETS = new Set(['2', '3', '5', '10', '20'])

export interface BigLottoRankingSelection {
  window?: string | number | null
  tickets?: string | number | null
}

export function buildBigLottoRankingHref(currentHref: string, selection: BigLottoRankingSelection = {}): string {
  const url = new URL(currentHref, 'http://localhost')
  url.search = ''
  url.searchParams.set('lottery', 'BIG_LOTTO')

  const window = selection.window === null || selection.window === undefined ? '' : String(selection.window)
  if (RANKING_WINDOWS.has(window)) url.searchParams.set('window', window)

  const tickets = selection.tickets === null || selection.tickets === undefined ? '' : String(selection.tickets)
  if (tickets === 'ALL' || RANKING_TICKETS.has(tickets)) url.searchParams.set('tickets', tickets)

  url.hash = '/ranking-matrix'
  return `${url.pathname}${url.search}${url.hash}`
}

export function buildBigLottoReplayHistoryHref(currentHref: string): string {
  const url = new URL(currentHref, 'http://localhost')
  url.search = ''
  url.hash = '/replay-history'
  return `${url.pathname}${url.hash}`
}
