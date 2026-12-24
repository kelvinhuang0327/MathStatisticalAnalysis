"""Maximize the chance of any official prize in a regular Monday-Sunday week."""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from functools import cache
from math import comb, prod

from lottolab.application.biglotto_layout_catalog import OFFICIAL_ANY_PRIZE, best_known_layout
from lottolab.application.other_lottery_forward_variants import join_power_ticket
from lottolab.application.other_lottery_layout_search import best_known_power
from lottolab.application.t539_searched_layouts_r4 import current_best_t539
from lottolab.domain.draws import LotteryType
from lottolab.domain.prize_evaluation import DAILY_FIVE39_PRIZE_RULE_CONTRACT


@dataclass(frozen=True, slots=True)
class Game:
    lottery: LotteryType
    price: int
    weekdays: tuple[int, ...]  # Monday = 0
    max_k: int


# Taiwan Lottery regular draw calendar, excluding promotional draws.
# https://www.taiwanlottery.com/run_lottery/schedule/
BIG = Game(LotteryType.BIG_LOTTO, 50, (1, 4), 10)
DAILY = Game(LotteryType.DAILY_539, 50, (0, 1, 2, 3, 4, 5), 20)
POWER = Game(LotteryType.POWER_LOTTO, 100, (0, 3), 9)
GAMES = (BIG, DAILY, POWER)


@dataclass(frozen=True, slots=True)
class Layout:
    # In the structural scorer's format: Power zone 2 is the last number.
    tickets: tuple[tuple[int, ...], ...]
    probability: Fraction


@cache
def layout(game: Game, k: int) -> Layout:
    """Use the same fixed tickets for exact planning and historical scoring."""
    if game not in GAMES or type(k) is not int or not 1 <= k <= game.max_k:
        raise ValueError(f"unsupported layout for {game.lottery} K={k}")
    if game == BIG:
        big = best_known_layout(k, OFFICIAL_ANY_PRIZE)
        if big is not None:
            return Layout(big.tickets, big.probability)
    elif game == DAILY:
        daily = current_best_t539(k)
        if daily is not None:
            return Layout(daily.tickets, daily.probability)
    else:
        power = best_known_power(k)
        if power is not None:
            return Layout(tuple(map(join_power_ticket, power.tickets)), power.probability)
    raise ValueError(f"missing catalog entry for {game.lottery} K={k}")


# Secondary, gross TWD per ticket. Daily uses face amounts before prize caps.
# Big and Power use the long-run prize pools (第五屆電腦型彩券遊戲規則,
# 總獎金率), without attempting to price a particular rollover or split.
_GROSS_PER_TICKET = {
    BIG: BIG.price * Fraction(56, 100),
    POWER: POWER.price * Fraction(55, 100),
    DAILY: Fraction(
        sum(
            tier.prize_amount * comb(5, tier.match_count) * comb(34, 5 - tier.match_count)
            for tier in DAILY_FIVE39_PRIZE_RULE_CONTRACT.tiers
        ),
        comb(39, 5),
    ),
}


@dataclass(frozen=True, slots=True)
class Purchase:
    game: Game
    weekday: int
    k: int


@dataclass(frozen=True, slots=True)
class WeeklyPlan:
    budget: int
    purchases: tuple[Purchase, ...]
    probability: Fraction

    @property
    def spent(self) -> int:
        return sum(bet.game.price * bet.k for bet in self.purchases)

    @property
    def expected_prize(self) -> Fraction:
        return sum((_GROSS_PER_TICKET[b.game] * b.k for b in self.purchases), Fraction())

    @property
    def random_probability(self) -> Fraction:
        """Same draws and spend, independent uniform tickets with replacement."""
        return 1 - prod(
            ((1 - layout(b.game, 1).probability) ** b.k for b in self.purchases),
            start=Fraction(1),
        )


type State = tuple[Fraction, tuple[int, ...]]


@cache
def _frontier(games: tuple[Game, ...]) -> dict[int, State]:
    """Best (success probability, K sequence) for every attainable spend.

    Every future draw multiplies the current miss probability by a nonnegative
    factor, so one state per spend suffices. Include K=0 in every slot. Equal
    probabilities prefer larger K earlier in the fixed game/weekday order.
    """
    states: dict[int, State] = {0: (Fraction(), ())}
    for game in games:
        chances = [Fraction()] + [layout(game, k).probability for k in range(1, game.max_k + 1)]
        for _ in game.weekdays:
            updated: dict[int, State] = {}
            for cost, (chance, counts) in states.items():
                for k, p in enumerate(chances):
                    spend = cost + game.price * k
                    candidate = (chance + (1 - chance) * p, (*counts, k))
                    if spend not in updated or candidate > updated[spend]:
                        updated[spend] = candidate
            states = updated
    return states


def optimize(budget: int, *, only: Game | None = None) -> WeeklyPlan:
    """Choose independently per draw. Unspendable TWD stay in the budget."""
    if type(budget) is not int or budget < 0:
        raise ValueError("budget must be a nonnegative integer in TWD")
    games = GAMES if only is None else (only,)
    states = _frontier(games)
    probability, counts = max(state for cost, state in states.items() if cost <= budget)
    slots = ((game, day) for game in games for day in game.weekdays)
    purchases = tuple(
        Purchase(game, day, k) for (game, day), k in zip(slots, counts, strict=True) if k
    )
    return WeeklyPlan(budget, purchases, probability)
