import type { components, paths } from './generated/openapi'

export type LayoutWinProbabilityResponse =
  paths['/api/v1/layout-win-probability']['get']['responses'][200]['content']['application/json']
export type LayoutDecisionTableResponse =
  paths['/api/v1/layout-win-probability/table']['get']['responses'][200]['content']['application/json']
export type LayoutDecisionRow = LayoutDecisionTableResponse['rows'][number]
export type LayoutLottery = components['schemas']['LayoutLottery']
export type LayoutCeilingKind = components['schemas']['LayoutCeilingKind']

const LOTTERIES = ['BIG_LOTTO', 'DAILY_539', 'POWER_LOTTO'] as const satisfies readonly LayoutLottery[]
const CEILING_KINDS = ['PROVEN_OPTIMUM', 'UPPER_BOUND'] as const satisfies readonly LayoutCeilingKind[]
const DECISION_TICKET_COUNT = 20
const TICKET_SHAPES: Record<LayoutLottery, { size: number; max: number; specialMax: number | null }> = {
  BIG_LOTTO: { size: 6, max: 49, specialMax: null },
  DAILY_539: { size: 5, max: 39, specialMax: null },
  POWER_LOTTO: { size: 6, max: 38, specialMax: 8 },
}
const FRACTION_PATTERN = /^(0|[1-9][0-9]*)\/([1-9][0-9]*)$/
const FLOAT_TOLERANCE_DENOMINATOR = 1_000_000_000_000n

interface ExactFraction {
  numerator: bigint
  denominator: bigint
}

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
  const payload = await getJson('/api/v1/layout-win-probability?' + parameters.toString(), signal)
  if (!isLayoutWinProbabilityResponse(payload, lottery, ticketCount)) {
    throw new LayoutWinProbabilityRequestError(
      'Layout win probability returned an invalid response contract',
      502,
    )
  }
  return payload
}

export async function queryLayoutDecisionTable(
  lottery: LayoutLottery,
  signal?: AbortSignal,
): Promise<LayoutDecisionTableResponse> {
  const parameters = new URLSearchParams({ lottery })
  const payload = await getJson('/api/v1/layout-win-probability/table?' + parameters.toString(), signal)
  if (!isLayoutDecisionTableResponse(payload, lottery)) {
    throw new LayoutWinProbabilityRequestError('Layout decision table returned an invalid response contract', 502)
  }
  return payload
}

export function isLayoutDecisionTableResponse(
  value: unknown,
  lottery: LayoutLottery,
): value is LayoutDecisionTableResponse {
  if (!isRecord(value) || value.lottery !== lottery || value.win_definition !== 'ANY_PRIZE') return false
  if (!Array.isArray(value.rows) || value.rows.length !== DECISION_TICKET_COUNT) return false
  return value.rows.every((row: unknown, index) => isDecisionRow(row, lottery, index + 1))
}

function isDecisionRow(row: unknown, lottery: LayoutLottery, ticketCount: number): boolean {
  if (!isRecord(row)) return false
  const single = { ...row, lottery, win_definition: 'ANY_PRIZE' }
  if (!isLayoutWinProbabilityResponse(single, lottery, ticketCount)) return false
  const random = parseFractionPair(row.random_probability, row.random_value)
  const best = parseFractionPair(row.best_known_probability, row.best_known_value)
  if (random === null || random === false || best === null || best === false) return false
  if (typeof row.structural_gain_value !== 'number') return false
  if (compareFractions(best, random) < 0) return false
  if (!fractionMatchesNumber(subtractFractions(best, random), row.structural_gain_value)) return false
  return (
    Array.isArray(row.tickets) &&
    row.tickets.length === ticketCount &&
    row.tickets.every((ticket: unknown) => isDecisionTicket(ticket, lottery))
  )
}

function isDecisionTicket(ticket: unknown, lottery: LayoutLottery): boolean {
  const { size, max, specialMax } = TICKET_SHAPES[lottery]
  if (!isRecord(ticket) || !Array.isArray(ticket.main_numbers)) return false
  const numbers: unknown[] = ticket.main_numbers
  if (numbers.length !== size || new Set(numbers).size !== size) return false
  if (!numbers.every((number) => isIntegerInRange(number, max))) return false
  return specialMax === null ? ticket.special_number === null : isIntegerInRange(ticket.special_number, specialMax)
}

function isIntegerInRange(value: unknown, max: number): boolean {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 1 && value <= max
}

async function getJson(url: string, signal?: AbortSignal): Promise<unknown> {
  const response = await fetch(url, {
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
  return payload
}

export function isLayoutWinProbabilityResponse(
  value: unknown,
  lottery: LayoutLottery,
  ticketCount: number,
): value is LayoutWinProbabilityResponse {
  if (!Number.isSafeInteger(ticketCount) || ticketCount <= 0) return false
  if (!isRecord(value)) return false
  if (!(LOTTERIES as readonly unknown[]).includes(value.lottery) || value.lottery !== lottery) return false
  if (!Number.isSafeInteger(value.ticket_count) || value.ticket_count !== ticketCount) return false
  if (value.win_definition !== 'ANY_PRIZE') return false
  const bestKnownFraction = parseFractionPair(value.best_known_probability, value.best_known_value)
  if (bestKnownFraction === false) return false
  const ceilingFraction = parseFractionPair(value.ceiling_probability, value.ceiling_value)
  if (ceilingFraction === false) return false
  if (value.best_known_source !== null && typeof value.best_known_source !== 'string') return false
  if ((bestKnownFraction !== null) !== (value.best_known_source !== null)) return false
  if (typeof value.best_known_source === 'string' && value.best_known_source.trim().length === 0) return false
  const hasCeiling = ceilingFraction !== null
  if (hasCeiling) {
    if (!(CEILING_KINDS as readonly unknown[]).includes(value.ceiling_kind)) return false
  } else if (value.ceiling_kind !== null) {
    return false
  }
  if (bestKnownFraction !== null && ceilingFraction !== null) {
    if (!isProbability(value.gap_value)) return false
    const gapOrder = compareFractions(ceilingFraction, bestKnownFraction)
    if (gapOrder < 0) return false
    if (value.gap_value === 0 && gapOrder > 0) return false
    const exactGap = subtractFractions(ceilingFraction, bestKnownFraction)
    return fractionMatchesNumber(exactGap, value.gap_value)
  }
  return value.gap_value === null
}

export function isProvenLayoutOptimum(response: LayoutWinProbabilityResponse): boolean {
  if (!isLayoutWinProbabilityResponse(response, response.lottery, response.ticket_count)) return false
  if (response.ceiling_kind !== 'PROVEN_OPTIMUM') return false
  if (response.best_known_probability === null || response.ceiling_probability === null) return false
  if (response.best_known_source === null || response.best_known_source.trim().length === 0) return false

  const bestKnown = parseFraction(response.best_known_probability)
  const ceiling = parseFraction(response.ceiling_probability)
  return bestKnown !== null && ceiling !== null && compareFractions(bestKnown, ceiling) === 0
}

export function getLayoutWinProbabilityGapSign(
  response: LayoutWinProbabilityResponse,
): -1 | 0 | 1 | null {
  if (response.best_known_probability === null || response.ceiling_probability === null) return null
  const bestKnown = parseFraction(response.best_known_probability)
  const ceiling = parseFraction(response.ceiling_probability)
  if (bestKnown === null || ceiling === null) return null
  return compareFractions(ceiling, bestKnown)
}

function parseFractionPair(text: unknown, value: unknown): ExactFraction | null | false {
  if (text === null) return value === null ? null : false
  if (typeof text !== 'string' || !isProbability(value)) return false
  const fraction = parseFraction(text)
  if (
    fraction === null ||
    fraction.numerator > fraction.denominator ||
    !fractionMatchesNumber(fraction, value)
  ) {
    return false
  }
  return fraction
}

function parseFraction(text: string): ExactFraction | null {
  const match = FRACTION_PATTERN.exec(text)
  if (match === null) return null
  return { numerator: BigInt(match[1]!), denominator: BigInt(match[2]!) }
}

function compareFractions(left: ExactFraction, right: ExactFraction): -1 | 0 | 1 {
  const difference = left.numerator * right.denominator - right.numerator * left.denominator
  if (difference < 0n) return -1
  if (difference > 0n) return 1
  return 0
}

function subtractFractions(left: ExactFraction, right: ExactFraction): ExactFraction {
  return {
    numerator: left.numerator * right.denominator - right.numerator * left.denominator,
    denominator: left.denominator * right.denominator,
  }
}

function fractionMatchesNumber(fraction: ExactFraction, value: number): boolean {
  const floatingPoint = numberAsFraction(value)
  const difference = fraction.numerator * floatingPoint.denominator - floatingPoint.numerator * fraction.denominator
  const absoluteDifference = difference < 0n ? -difference : difference
  return absoluteDifference * FLOAT_TOLERANCE_DENOMINATOR <= fraction.denominator * floatingPoint.denominator
}

function numberAsFraction(value: number): ExactFraction {
  const data = new DataView(new ArrayBuffer(8))
  data.setFloat64(0, value, false)
  const high = data.getUint32(0, false)
  const low = data.getUint32(4, false)
  const exponentBits = (high >>> 20) & 0x7ff
  const sign = (high >>> 31) === 0 ? 1n : -1n
  let significand = (BigInt(high & 0x000f_ffff) << 32n) | BigInt(low)
  let binaryExponent: number

  if (exponentBits === 0) {
    binaryExponent = -1022 - 52
  } else {
    significand |= 1n << 52n
    binaryExponent = exponentBits - 1023 - 52
  }

  let numerator = sign * significand
  let denominator = 1n
  if (binaryExponent >= 0) {
    numerator <<= BigInt(binaryExponent)
  } else {
    denominator <<= BigInt(-binaryExponent)
  }
  return { numerator, denominator }
}

function isProbability(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0 && value <= 1
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}
