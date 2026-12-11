import type { components, paths } from './generated/openapi'

export type LayoutWinProbabilityResponse =
  paths['/api/v1/layout-win-probability']['get']['responses'][200]['content']['application/json']
export type LayoutLottery = components['schemas']['LayoutLottery']
export type LayoutCeilingKind = components['schemas']['LayoutCeilingKind']

const LOTTERIES = ['BIG_LOTTO', 'DAILY_539', 'POWER_LOTTO'] as const satisfies readonly LayoutLottery[]
const CEILING_KINDS = ['PROVEN_OPTIMUM', 'UPPER_BOUND'] as const satisfies readonly LayoutCeilingKind[]
const FRACTION_PATTERN = /^[1-9][0-9]*\/[1-9][0-9]*$/

export class LayoutWinProbabilityRequestError extends Error {
  readonly status: number

  constructor(message: string, status: number) {
    super(message)
    this.name = 'LayoutWinProbabilityRequestError'
    this.status = status
  }
}

export async function queryLayoutWinProbability(
  lottery: LayoutLottery,
  ticketCount: number,
  signal?: AbortSignal,
): Promise<LayoutWinProbabilityResponse> {
  const parameters = new URLSearchParams({ lottery, ticket_count: String(ticketCount) })
  const response = await fetch('/api/v1/layout-win-probability?' + parameters.toString(), {
    method: 'GET',
    headers: { Accept: 'application/json' },
    signal,
  })
  const payload: unknown = await response.json()
  if (!response.ok) {
    throw new LayoutWinProbabilityRequestError(
      isRecord(payload) && typeof payload.message === 'string'
        ? payload.message
        : 'Layout win probability request failed with HTTP ' + response.status,
      response.status,
    )
  }
  if (!isLayoutWinProbabilityResponse(payload, lottery, ticketCount)) {
    throw new LayoutWinProbabilityRequestError(
      'Layout win probability returned an invalid response contract',
      502,
    )
  }
  return payload
}

export function isLayoutWinProbabilityResponse(
  value: unknown,
  lottery: LayoutLottery,
  ticketCount: number,
): value is LayoutWinProbabilityResponse {
  if (!isRecord(value)) return false
  if (!(LOTTERIES as readonly unknown[]).includes(value.lottery) || value.lottery !== lottery) return false
  if (value.ticket_count !== ticketCount || value.win_definition !== 'ANY_PRIZE') return false
  if (!isFractionPair(value.best_known_probability, value.best_known_value)) return false
  if (!isFractionPair(value.ceiling_probability, value.ceiling_value)) return false
  if (value.best_known_source !== null && typeof value.best_known_source !== 'string') return false
  const hasBestKnown = value.best_known_probability !== null
  if (hasBestKnown !== (value.best_known_source !== null)) return false
  const hasCeiling = value.ceiling_probability !== null
  if (hasCeiling) {
    if (!(CEILING_KINDS as readonly unknown[]).includes(value.ceiling_kind)) return false
  } else if (value.ceiling_kind !== null) {
    return false
  }
  if (hasBestKnown && hasCeiling) return isProbability(value.gap_value)
  return value.gap_value === null
}

function isFractionPair(text: unknown, number: unknown): boolean {
  if (text === null) return number === null
  return typeof text === 'string' && FRACTION_PATTERN.test(text) && isProbability(number)
}

function isProbability(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0 && value <= 1
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}
