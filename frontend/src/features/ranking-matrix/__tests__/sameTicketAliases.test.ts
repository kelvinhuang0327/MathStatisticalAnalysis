import { expect, it } from 'vitest'
import {
  buildSameTicketAliasIndex,
  sameTicketRowIdentity,
  type SameTicketAliasRow,
} from '../sameTicketAliases'

function row(overrides: Partial<SameTicketAliasRow> = {}): SameTicketAliasRow {
  return {
    strategy_id: 'strategy-a',
    strategy_name: 'Strategy A',
    strategy_version: 'v1',
    execution_version: 'exec-1',
    dataset_identity: 'dataset-1',
    run_id: 'run-1',
    ticket_count: 5,
    scope_status: 'MANIFEST',
    comparison_group_id: 'group-1',
    ticket_sequence_fingerprint: 'fingerprint-1',
    same_tickets_as: null,
    ...overrides,
  }
}

const context = { lottery: 'BIG_LOTTO' as const, window: 'FULL' as const }

it('indexes complete API response rows by lottery, window, group and ticket fingerprint', () => {
  const first = row({ same_tickets_as: 'strategy-b' })
  const replay = row({
    strategy_version: 'v2',
    execution_version: 'exec-2',
    dataset_identity: 'dataset-2',
    run_id: 'run-2',
    same_tickets_as: 'strategy-a',
  })
  const differentStrategy = row({
    strategy_id: 'strategy-b',
    strategy_name: 'Strategy B',
    dataset_identity: 'dataset-b',
    run_id: 'run-b',
    same_tickets_as: 'strategy-a',
  })
  const sameNameDifferentTickets = row({
    strategy_id: 'strategy-c',
    strategy_name: 'Strategy B',
    dataset_identity: 'dataset-c',
    run_id: 'run-c',
    ticket_sequence_fingerprint: 'different-tickets',
    same_tickets_as: null,
  })
  const sameFingerprintOtherGroup = row({
    strategy_id: 'strategy-d',
    strategy_name: 'Strategy D',
    dataset_identity: 'dataset-d',
    run_id: 'run-d',
    comparison_group_id: 'group-2',
    same_tickets_as: null,
  })
  const rows = [first, replay, differentStrategy, sameNameDifferentTickets, sameFingerprintOtherGroup]
  const index = buildSameTicketAliasIndex(rows, context)

  const firstEvidence = index.get(sameTicketRowIdentity(first))
  expect(firstEvidence?.kind).toBe('verified')
  if (firstEvidence?.kind !== 'verified') return
  expect(firstEvidence.members.map(({ row: member }) => `${member.strategy_id}/${member.run_id}`))
    .toEqual(['strategy-a/run-1', 'strategy-a/run-2', 'strategy-b/run-b'])
  expect(firstEvidence.members.map(({ replay: isReplay }) => isReplay)).toEqual([false, true, false])

  expect(index.get(sameTicketRowIdentity(sameNameDifferentTickets))?.kind).toBe('none')
  expect(index.get(sameTicketRowIdentity(sameFingerprintOtherGroup))?.kind).toBe('none')
})

it('does not link rows across lottery or window context', () => {
  const first = row({ same_tickets_as: 'strategy-b' })
  const peer = row({
    strategy_id: 'strategy-b',
    run_id: 'run-b',
    dataset_identity: 'dataset-b',
    same_tickets_as: 'strategy-a',
  })

  expect(buildSameTicketAliasIndex([first, peer], { lottery: 'DAILY_539', window: 'FULL' })
    .get(sameTicketRowIdentity(first))?.kind).toBe('verified')
  expect(buildSameTicketAliasIndex([first], { lottery: 'BIG_LOTTO', window: 'RECENT_50' })
    .get(sameTicketRowIdentity(first))?.kind).toBe('unverified')
})

it('fails closed when alias evidence is missing or contradicts the complete response', () => {
  const missingFingerprint = row({ run_id: 'missing-fingerprint', ticket_sequence_fingerprint: null, same_tickets_as: 'strategy-b' })
  const missingGroup = row({ run_id: 'missing-group', comparison_group_id: null, same_tickets_as: 'strategy-b' })
  const contradictoryHint = row({ run_id: 'contradictory-hint', same_tickets_as: 'not-in-response' })
  const rows = [missingFingerprint, missingGroup, contradictoryHint]
  const index = buildSameTicketAliasIndex(rows, context)

  expect(index.get(sameTicketRowIdentity(missingFingerprint))).toMatchObject({
    kind: 'unverified',
    reason: 'missing-ticket-evidence',
  })
  expect(index.get(sameTicketRowIdentity(missingGroup))).toMatchObject({
    kind: 'unverified',
    reason: 'missing-ticket-evidence',
  })
  expect(index.get(sameTicketRowIdentity(contradictoryHint))).toMatchObject({
    kind: 'unverified',
    reason: 'contradictory-alias',
  })
})

it('does not collapse rows with different strategy, version, dataset or run identity', () => {
  const first = row()
  const variants = [
    row({ strategy_version: 'v2' }),
    row({ execution_version: 'exec-2' }),
    row({ dataset_identity: 'dataset-2' }),
    row({ run_id: 'run-2' }),
  ]

  expect(new Set([first, ...variants].map(sameTicketRowIdentity)).size).toBe(5)
})
