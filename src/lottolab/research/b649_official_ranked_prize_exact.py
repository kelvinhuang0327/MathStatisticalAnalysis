"""Exact BIG_LOTTO probability of winning a ranked prize.

This event excludes GENERAL (普獎), unlike
``b649_official_any_prize_exact`` whose established event includes it. The
ranked hit signatures are derived from ``BIG_LOTTO_RULE_CONTRACT`` and omit
only the GENERAL tier. This calculation lives in a new module because the
existing evaluator's bytes are pinned by research certificates and changing
them would invalidate those certificates.

All main draws are counted exactly and the special number is collapsed over
the numbers outside each draw. No sampling or historical draws are used.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from math import comb

import numpy as np

from lottolab.domain.lottery_rules import (
    BIG_LOTTO_RULE_CONTRACT,
    BigLottoPrizeTierId,
)
from lottolab.research.b649_official_any_prize_exact import (
    BIG_LOTTO_DRAW_SIZE,
    BIG_LOTTO_POOL_SIZE,
    DrawMasks,
    all_main_draw_masks,
    ticket_mask,
)

_PRIZE_RULE = BIG_LOTTO_RULE_CONTRACT.prize_rule
assert _PRIZE_RULE is not None
_RANKED_HIT_SIGNATURES = frozenset(
    (tier.main_hits, tier.special_hit)
    for tier in _PRIZE_RULE.tiers
    if tier.tier_id != BigLottoPrizeTierId.GENERAL
)
_RANKED_OUTRIGHT_HITS = frozenset(
    hits for hits, special_hit in _RANKED_HIT_SIGNATURES if not special_hit
)
_RANKED_SPECIAL_HITS = frozenset(
    hits for hits, special_hit in _RANKED_HIT_SIGNATURES if special_hit
)
_RULE = BIG_LOTTO_RULE_CONTRACT
assert _RULE.main_number_min == 1
assert _RULE.main_number_count == BIG_LOTTO_DRAW_SIZE
assert _RULE.main_number_max - _RULE.main_number_min + 1 == BIG_LOTTO_POOL_SIZE


@dataclass(frozen=True, slots=True)
class ExactRankedPrizeProbability:
    """Exact ranked-prize outcome count over all main and special draws."""

    main_draw_count: int
    special_count: int
    official_ranked_prize_outcome_count: int

    @property
    def official_ranked_prize(self) -> Fraction:
        """Probability that at least one ticket wins a prize above GENERAL."""

        return Fraction(
            self.official_ranked_prize_outcome_count,
            self.main_draw_count * self.special_count,
        )


def evaluate_portfolio(
    portfolio: Sequence[Sequence[int]],
    *,
    pool_size: int = BIG_LOTTO_POOL_SIZE,
    draws: DrawMasks | None = None,
    chunk_size: int = 1 << 21,
) -> ExactRankedPrizeProbability:
    """Count ranked-winning outcomes exactly for a portfolio of legal tickets.

    ``pool_size`` may be reduced for exhaustive small-lottery verification.
    The ticket and draw sizes remain those specified by the BIG_LOTTO contract.
    """

    draw_size = BIG_LOTTO_DRAW_SIZE
    if not portfolio:
        raise ValueError("portfolio must contain at least one ticket")
    masks: list[np.uint64] = []
    for ticket in portfolio:
        if (
            len(ticket) != draw_size
            or len(set(ticket)) != draw_size
            or any(type(number) is not int or not 1 <= number <= pool_size for number in ticket)
        ):
            raise ValueError(f"illegal ticket: {tuple(ticket)}")
        masks.append(np.uint64(ticket_mask(ticket)))

    if not draw_size < pool_size <= 64:
        raise ValueError("pool_size must be between draw_size + 1 and 64")
    if draws is None:
        draws = all_main_draw_masks(pool_size, draw_size)
    if draws.size != comb(pool_size, draw_size):
        raise ValueError("draws must be the complete main-draw space")
    if chunk_size < 1:
        raise ValueError("chunk_size must be positive")

    special_count = pool_size - draw_size
    zero = np.uint64(0)
    ranked_outcomes = 0
    for start in range(0, draws.size, chunk_size):
        chunk = draws[start : start + chunk_size]
        ranked_outside_special = np.zeros(chunk.size, dtype=np.bool_)
        special_union = np.zeros(chunk.size, dtype=np.uint64)
        for mask in masks:
            hits = np.bitwise_count(chunk & mask)
            for hit_count in _RANKED_OUTRIGHT_HITS:
                ranked_outside_special |= hits == hit_count
            special_match = np.zeros(chunk.size, dtype=np.bool_)
            for hit_count in _RANKED_SPECIAL_HITS:
                special_match |= hits == hit_count
            special_union |= np.where(special_match, mask, zero)

        special_union &= ~chunk
        ranked_outcomes += int(np.count_nonzero(ranked_outside_special)) * special_count
        ranked_outcomes += int(
            np.bitwise_count(special_union[~ranked_outside_special]).sum(dtype=np.int64)
        )

    return ExactRankedPrizeProbability(
        main_draw_count=int(draws.size),
        special_count=special_count,
        official_ranked_prize_outcome_count=ranked_outcomes,
    )


def official_ranked_prize(
    portfolio: Sequence[Sequence[int]],
    *,
    pool_size: int = BIG_LOTTO_POOL_SIZE,
    draws: DrawMasks | None = None,
    chunk_size: int = 1 << 21,
) -> Fraction:
    """Return a portfolio's exact probability of winning a ranked prize."""

    return evaluate_portfolio(
        portfolio,
        pool_size=pool_size,
        draws=draws,
        chunk_size=chunk_size,
    ).official_ranked_prize


def evaluate_single_ticket_closed_form(
    *,
    pool_size: int = BIG_LOTTO_POOL_SIZE,
) -> Fraction:
    """Single-ticket ranked-prize probability from the prize contract."""

    draw_size = BIG_LOTTO_RULE_CONTRACT.main_number_count
    if not draw_size < pool_size <= 64:
        raise ValueError("pool_size must be between draw_size + 1 and 64")

    special_count = pool_size - draw_size
    winning_outcomes = 0
    for hits in range(draw_size + 1):
        outside_hits = draw_size - hits
        if not 0 <= outside_hits <= pool_size - draw_size:
            continue
        main_draws = comb(draw_size, hits) * comb(pool_size - draw_size, outside_hits)
        ticket_specials = draw_size - hits
        non_ticket_specials = special_count - ticket_specials
        if (hits, True) in _RANKED_HIT_SIGNATURES:
            winning_outcomes += main_draws * ticket_specials
        if (hits, False) in _RANKED_HIT_SIGNATURES:
            winning_outcomes += main_draws * non_ticket_specials

    return Fraction(winning_outcomes, comb(pool_size, draw_size) * special_count)


def independent_random_official_ranked_prize(ticket_count: int) -> Fraction:
    """Probability for independent uniform random tickets, sampled with replacement."""

    if type(ticket_count) is not int or ticket_count < 1:
        raise ValueError("ticket_count must be a positive integer")
    single = evaluate_single_ticket_closed_form()
    return 1 - (1 - single) ** ticket_count


__all__ = [
    "BIG_LOTTO_DRAW_SIZE",
    "BIG_LOTTO_POOL_SIZE",
    "ExactRankedPrizeProbability",
    "all_main_draw_masks",
    "evaluate_portfolio",
    "evaluate_single_ticket_closed_form",
    "independent_random_official_ranked_prize",
    "official_ranked_prize",
    "ticket_mask",
]
