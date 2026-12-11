"""Paired backtest: a strategy's own tickets against the same numbers on the
best-known layout (plan task A4).

For every historical period the strategy's tickets are scored twice against the
real draw: as produced, and remapped onto the best-known layout with the same
ticket count (the strategy's most-used numbers keep the layout's most-used
positions). Because both versions face the same draw, the comparison is paired:
only periods where exactly one version won carry information, and McNemar's
exact test asks whether those split evenly. The exact no-skill probability of
each version is reported beside the observed wins, so a difference can be read
as layout (expected) or luck (observed minus expected).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction

from lottolab.application.biglotto_layout_catalog import (
    OFFICIAL_RANKED_PRIZE,
    WinDefinition,
    best_known_layout,
    exact_win_probability,
    remap_to_best_known_layout,
)
from lottolab.domain.lottery_rules import (
    BigLottoPrizeTier,
    BigLottoPrizeTierId,
    resolve_big_lotto_prize_tier,
    score_big_lotto_ticket,
)

type Ticket = tuple[int, ...]
type Tickets = tuple[Ticket, ...]


@dataclass(frozen=True, slots=True)
class PairedPeriod:
    """One historical period: the strategy's tickets and the real draw."""

    target_draw_id: str
    tickets: Tickets
    winning_main: Ticket
    winning_special: int


def portfolio_wins(
    tickets: Sequence[Sequence[int]],
    winning_main: Sequence[int],
    winning_special: int,
    definition: WinDefinition,
) -> bool:
    """Whether any ticket wins under the definition (普獎 counts only for ANY)."""
    main = tuple(sorted(winning_main))
    for ticket in tickets:
        score = score_big_lotto_ticket(
            predicted_main_numbers=tuple(sorted(ticket)),
            winning_main_numbers=main,
            winning_special_number=winning_special,
        )
        tier = resolve_big_lotto_prize_tier(score.main_hits, score.special_hit)
        if not isinstance(tier, BigLottoPrizeTier):
            continue
        if definition == OFFICIAL_RANKED_PRIZE and tier.tier_id == BigLottoPrizeTierId.GENERAL:
            continue
        return True
    return False


def mcnemar_exact_p_value(only_first: int, only_second: int) -> float:
    """Two-sided exact McNemar p-value from the discordant counts."""
    if only_first < 0 or only_second < 0:
        raise ValueError("discordant counts must be non-negative")
    discordant = only_first + only_second
    if discordant == 0:
        return 1.0
    smaller = min(only_first, only_second)
    tail = math.fsum(math.comb(discordant, k) for k in range(smaller + 1)) / 2**discordant
    return min(1.0, 2 * tail)


@dataclass(frozen=True, slots=True)
class PairedBacktest:
    definition: WinDefinition
    ticket_count: int
    periods: int
    both_won: int
    only_original_won: int
    only_remapped_won: int
    original_expected: Fraction
    remapped_expected: Fraction
    best_known_source: str

    @property
    def original_won(self) -> int:
        return self.both_won + self.only_original_won

    @property
    def remapped_won(self) -> int:
        return self.both_won + self.only_remapped_won

    @property
    def p_value(self) -> float:
        return mcnemar_exact_p_value(self.only_original_won, self.only_remapped_won)

    @property
    def expected_gain_per_period(self) -> Fraction:
        """Exact win-probability gain of the remapped version, averaged per period."""
        return (self.remapped_expected - self.original_expected) / self.periods

    @property
    def observed_gain_per_period(self) -> float:
        return (self.remapped_won - self.original_won) / self.periods


def paired_layout_backtest(
    periods: Sequence[PairedPeriod], definition: WinDefinition = OFFICIAL_RANKED_PRIZE
) -> PairedBacktest:
    """Score original and remapped tickets on the same real draws."""
    if not periods:
        raise ValueError("need at least one period")
    counts = {len(period.tickets) for period in periods}
    if len(counts) != 1:
        raise ValueError("every period must have the same ticket count")
    ticket_count = counts.pop()
    choice = best_known_layout(ticket_count, definition)
    if choice is None:
        raise ValueError(f"no known layout for {ticket_count} tickets")
    both = only_original = only_remapped = 0
    original_expected = Fraction()
    remapped_expected = Fraction()
    for period in periods:
        remapped = remap_to_best_known_layout(period.tickets, definition)
        original_win = portfolio_wins(
            period.tickets, period.winning_main, period.winning_special, definition
        )
        remapped_win = portfolio_wins(
            remapped, period.winning_main, period.winning_special, definition
        )
        both += original_win and remapped_win
        only_original += original_win and not remapped_win
        only_remapped += remapped_win and not original_win
        original_expected += exact_win_probability(period.tickets, definition)
        remapped_expected += exact_win_probability(remapped, definition)
    return PairedBacktest(
        definition=definition,
        ticket_count=ticket_count,
        periods=len(periods),
        both_won=both,
        only_original_won=only_original,
        only_remapped_won=only_remapped,
        original_expected=original_expected,
        remapped_expected=remapped_expected,
        best_known_source=choice.source,
    )
