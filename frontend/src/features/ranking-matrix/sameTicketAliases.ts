import type { LotteryType, OfficialRankingRow, RankingWindow } from '../../api/rankingMatrix'

export type SameTicketAliasRow = Pick<
  OfficialRankingRow,
  | 'strategy_id'
  | 'strategy_name'
  | 'strategy_version'
  | 'execution_version'
  | 'dataset_identity'
  | 'run_id'
  | 'ticket_count'
  | 'scope_status'
  | 'comparison_group_id'
  | 'ticket_sequence_fingerprint'
  | 'same_tickets_as'
>

export interface SameTicketAliasMember {
  row: SameTicketAliasRow
  identity: string
  replay: boolean
}

export type SameTicketAliasEvidence =
  | { kind: 'none' }
  | { kind: 'unverified'; reason: 'missing-ticket-evidence' | 'incomplete-row-identity' | 'contradictory-alias' }
  | { kind: 'verified'; groupKey: string; members: SameTicketAliasMember[] }

interface AliasContext {
  lottery: LotteryType
  window: RankingWindow
}

interface IndexedGroup {
  members: SameTicketAliasMember[]
  identityConflict: boolean
}

const missingEvidence: SameTicketAliasEvidence = { kind: 'unverified', reason: 'missing-ticket-evidence' }
const incompleteIdentity: SameTicketAliasEvidence = { kind: 'unverified', reason: 'incomplete-row-identity' }
const contradictoryAlias: SameTicketAliasEvidence = { kind: 'unverified', reason: 'contradictory-alias' }

function nonEmpty(value: unknown): value is string {
  return typeof value === 'string' && value.trim().length > 0
}

export function sameTicketRowIdentity(row: SameTicketAliasRow): string {
  return JSON.stringify([
    row.strategy_id,
    row.strategy_version,
    row.execution_version,
    row.dataset_identity,
    row.run_id,
    row.scope_status,
    row.ticket_count,
  ])
}

function hasCompleteRowIdentity(row: SameTicketAliasRow): boolean {
  return nonEmpty(row.strategy_id)
    && nonEmpty(row.strategy_version)
    && nonEmpty(row.execution_version)
    && nonEmpty(row.dataset_identity)
    && nonEmpty(row.run_id)
}

function ticketGroupKey(row: SameTicketAliasRow, context: AliasContext): string | null {
  const group = row.comparison_group_id
  const fingerprint = row.ticket_sequence_fingerprint
  if (!nonEmpty(group) || !nonEmpty(fingerprint)) return null
  return JSON.stringify([context.lottery, context.window, group, fingerprint])
}

/**
 * Build one response-wide index. Ticket equality requires matching lottery,
 * window, comparison group and non-empty ticket fingerprint. Display filters
 * must be applied after this index is built.
 */
export function buildSameTicketAliasIndex<T extends SameTicketAliasRow>(
  rows: readonly T[],
  context: AliasContext,
): Map<string, SameTicketAliasEvidence> {
  const groups = new Map<string, IndexedGroup>()
  const rowGroups = new Map<string, string>()
  const identityRows = new Map<string, T>()
  const conflictingIdentities = new Set<string>()
  const result = new Map<string, SameTicketAliasEvidence>()

  for (const row of rows) {
    const identity = sameTicketRowIdentity(row)
    const previous = identityRows.get(identity)
    if (previous !== undefined) {
      if (previous.strategy_name !== row.strategy_name
        || previous.comparison_group_id !== row.comparison_group_id
        || previous.ticket_sequence_fingerprint !== row.ticket_sequence_fingerprint
        || previous.same_tickets_as !== row.same_tickets_as) conflictingIdentities.add(identity)
      continue
    }
    identityRows.set(identity, row)
    const groupKey = ticketGroupKey(row, context)
    if (groupKey === null) {
      result.set(identity, nonEmpty(row.same_tickets_as) ? missingEvidence : { kind: 'none' })
      continue
    }
    if (!hasCompleteRowIdentity(row)) {
      result.set(identity, incompleteIdentity)
      continue
    }

    const group = groups.get(groupKey) ?? { members: [], identityConflict: false }
    group.members.push({ row, identity, replay: false })
    groups.set(groupKey, group)
    rowGroups.set(identity, groupKey)
  }

  for (const [groupKey, group] of groups) {
    if (group.members.some((member) => conflictingIdentities.has(member.identity))) {
      group.identityConflict = true
    }
    const seenStrategies = new Set<string>()
    for (const member of group.members) {
      member.replay = seenStrategies.has(member.row.strategy_id)
      seenStrategies.add(member.row.strategy_id)
    }
    const members = group.members.map((member) => ({ ...member }))
    for (const member of group.members) {
      const aliasHint = member.row.same_tickets_as
      const hasMatchingHint = !nonEmpty(aliasHint)
        || members.some((candidate) => candidate.identity !== member.identity
          && candidate.row.strategy_id === aliasHint)
      if (group.identityConflict) result.set(member.identity, incompleteIdentity)
      else if (!hasMatchingHint) {
        result.set(member.identity, contradictoryAlias)
      } else if (members.length < 2) {
        result.set(member.identity, nonEmpty(aliasHint) ? missingEvidence : { kind: 'none' })
      } else {
        result.set(member.identity, { kind: 'verified', groupKey, members })
      }
    }
  }

  for (const [identity, row] of identityRows) {
    if (rowGroups.has(identity) || result.has(identity)) continue
    result.set(identity, nonEmpty(row.same_tickets_as) ? missingEvidence : { kind: 'none' })
  }
  return result
}
