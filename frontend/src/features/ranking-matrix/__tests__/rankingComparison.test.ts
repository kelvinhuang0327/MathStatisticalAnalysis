import { expect, it } from 'vitest'
import {
  calculateLayoutUpgrade,
  calculateLuckLine,
  expectedMaximumSuccessRate,
  withinGroupOnlyWarningRows,
} from '../rankingComparison'

const baseLayoutRow = {
  ticket_count: 5,
  evaluated: 1342,
  exact_expectation: 0.4539,
  target_ids: ['103000081'],
  warmup_excluded_count: 0,
}

it('matches the 539 and Power Lotto best-layout percentage-point examples', () => {
  const daily539 = calculateLayoutUpgrade(baseLayoutRow, 'DAILY_539', 0.516)
  const power = calculateLayoutUpgrade(
    { ...baseLayoutRow, ticket_count: 7, exact_expectation: 0.5842 },
    'POWER_LOTTO',
    0.717,
  )

  expect(daily539.kind).toBe('available')
  expect(power.kind).toBe('available')
  if (daily539.kind === 'available') expect(daily539.percentagePoints).toBeCloseTo(6.21, 10)
  if (power.kind === 'available') expect(power.percentagePoints).toBeCloseTo(13.28, 10)
})

it('calls a row already at the best known probability optimal and fails closed on missing inputs', () => {
  expect(calculateLayoutUpgrade(baseLayoutRow, 'DAILY_539', 0.4539)).toEqual({ kind: 'already_best' })
  expect(calculateLayoutUpgrade({ ...baseLayoutRow, ticket_count: 21 }, 'DAILY_539', 0.6)).toEqual({
    kind: 'unavailable',
    reason: '注數超過 20 注',
  })
  expect(calculateLayoutUpgrade({ ...baseLayoutRow, exact_expectation: null }, 'DAILY_539', 0.6)).toEqual({
    kind: 'unavailable',
    reason: '缺少精確期望',
  })
  expect(calculateLayoutUpgrade(baseLayoutRow, 'DAILY_539', null)).toEqual({
    kind: 'unavailable',
    reason: '最佳排法資料缺漏',
  })
})

it('does not compare Big Lotto rows that include draws before the current prize-rule boundary', () => {
  const crossing = {
    ...baseLayoutRow,
    target_ids: ['103000080', '103000081'],
    evaluated: 2,
  }
  const postBoundary = {
    ...crossing,
    target_ids: ['103000081', '103000082'],
  }

  expect(calculateLayoutUpgrade(crossing, 'BIG_LOTTO', 0.52)).toEqual({
    kind: 'unavailable',
    reason: '評估期包含 103000081 之前期別；最佳排法資料使用現行獎制',
  })
  const result = calculateLayoutUpgrade(postBoundary, 'BIG_LOTTO', 0.52)
  expect(result.kind).toBe('available')
  if (result.kind === 'available') expect(result.percentagePoints).toBeCloseTo(6.61, 10)
})

it('matches the expected maximum success counts for a shared binomial null', () => {
  const expectedCounts = [201.5, 216.8, 223.0, 227.8]
  const strategyCounts = [1, 5, 12, 26]

  strategyCounts.forEach((strategyCount, index) => {
    const expectedRate = expectedMaximumSuccessRate(
      Array.from({ length: strategyCount }, () => ({ trials: 1342, probability: 0.150146 })),
    )
    expect(expectedRate).not.toBeNull()
    expect(Math.abs(expectedRate! * 1342 - expectedCounts[index]!)).toBeLessThanOrEqual(0.2)
  })
})

it('matches a separate seeded simulation when period counts and expectations differ', () => {
  const inputs = [
    { trials: 17, probability: 0.16 },
    { trials: 23, probability: 0.21 },
    { trials: 31, probability: 0.12 },
    { trials: 42, probability: 0.24 },
  ]
  const exact = expectedMaximumSuccessRate(inputs)
  expect(exact).not.toBeNull()

  let seed = 0x6d2b79f5
  const random = (): number => {
    seed ^= seed << 13
    seed ^= seed >>> 17
    seed ^= seed << 5
    seed >>>= 0
    return seed / 0x1_0000_0000
  }
  let simulatedMaximumRate = 0
  const samples = 20_000
  for (let sample = 0; sample < samples; sample += 1) {
    let maximumRate = 0
    for (const input of inputs) {
      let successes = 0
      for (let trial = 0; trial < input.trials; trial += 1) {
        if (random() < input.probability) successes += 1
      }
      maximumRate = Math.max(maximumRate, successes / input.trials)
    }
    simulatedMaximumRate += maximumRate
  }
  simulatedMaximumRate /= samples

  expect(Math.abs(exact! - simulatedMaximumRate) * 100).toBeLessThanOrEqual(0.3)
})

it('does not produce a luck line when the group is incomplete or mixes Big Lotto rules', () => {
  const completeGroup = [
    {
      comparison_rank: 1,
      comparison_group_size: 2,
      evaluated: 100,
      successes: 20,
      exact_expectation: 0.1,
      target_ids: ['103000081'],
      warmup_excluded_count: 0,
    },
    {
      comparison_rank: 2,
      comparison_group_size: 2,
      evaluated: 100,
      successes: 15,
      exact_expectation: 0.15,
      target_ids: ['103000081'],
      warmup_excluded_count: 0,
    },
  ]
  expect(calculateLuckLine(completeGroup.slice(0, 1), 2, 'DAILY_539')).toEqual({
    kind: 'unavailable',
    reason: '組內列資料不完整（1/2）',
  })
  expect(calculateLuckLine(completeGroup.map((row) => ({
    ...row,
    target_ids: ['103000080'],
  })), 2, 'BIG_LOTTO')).toMatchObject({ kind: 'unavailable' })
})

it('marks only rows that pass group Holm but not the whole-page Holm correction', () => {
  const rows = Array.from({ length: 20 }, (_, index) => ({
    rank: index + 1,
    predictive_gain_p_value: 0.01,
    comparison_p_holm: 0.04,
  }))
  const warnings = withinGroupOnlyWarningRows(rows)
  expect(warnings.size).toBe(20)
  expect(rows.every((row) => row.predictive_gain_p_value === 0.01 && row.comparison_p_holm === 0.04)).toBe(true)

  const globallySignificant = withinGroupOnlyWarningRows([
    { rank: 1, predictive_gain_p_value: 0.001, comparison_p_holm: 0.04 },
    { rank: 2, predictive_gain_p_value: 0.9, comparison_p_holm: 0.9 },
  ])
  expect(globallySignificant.size).toBe(0)
})

it('returns null for invalid binomial inputs', () => {
  expect(expectedMaximumSuccessRate([])).toBeNull()
  expect(expectedMaximumSuccessRate([{ trials: 0, probability: 0.2 }])).toBeNull()
  expect(expectedMaximumSuccessRate([{ trials: 10, probability: 1.1 }])).toBeNull()
})
