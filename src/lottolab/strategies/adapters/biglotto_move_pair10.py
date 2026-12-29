"""Causal K5 MOVE10 and PAIR10 portfolio selectors."""

from __future__ import annotations

import hashlib
from collections import OrderedDict
from collections.abc import Iterable
from datetime import date
from itertools import combinations
from threading import Lock

from lottolab.application.biglotto_consensus_k5 import ConsensusRankedSupplementK5
from lottolab.application.biglotto_rank30_k5 import Rank30K5
from lottolab.application.biglotto_wide_marginal_coverage import FixedDisjointK5
from lottolab.domain import era_scorer
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw, ReplayTicket
from lottolab.domain.prize_evaluation import evaluate_historical_lottery_prize
from lottolab.strategies.adapters.base import (
    CausalDrawRow,
    InsufficientHistory,
    InvalidOutput,
    PortfolioBetAdapter,
    RejectPrediction,
)

type Ticket = tuple[int, ...]
type Tickets = tuple[Ticket, ...]

_MOVE_LOOKBACK = 751
_MOVE_CANDIDATE_SWAPS = 360
_PAIR_LOOKBACK = 251
_PAIR_OVERLAP_CUTOFF = 19
_MOVE_PARENT = ConsensusRankedSupplementK5()
_RANK30 = Rank30K5()
_FIXED = FixedDisjointK5()
_PAIR_PARENT_MIN_HISTORY = max(_RANK30.min_history, _FIXED.min_history)
_PORTFOLIO_CACHE_LIMIT = 4096
_PAIR_PORTFOLIO_CACHE: OrderedDict[
    bytes, tuple[Tickets, Tickets]
] = OrderedDict()
_PAIR_CACHE_LOCK = Lock()


def _validated_history(
    history: tuple[ReplayDraw, ...], target: ReplayDraw, strategy_id: str
) -> tuple[CausalDrawRow, ...]:
    if type(history) is not tuple:
        raise InvalidOutput(f"{strategy_id}: history must be a tuple")
    if type(target) is not ReplayDraw or target.lottery_type is not LotteryType.BIG_LOTTO:
        raise InvalidOutput(f"{strategy_id}: target must be a BIG_LOTTO ReplayDraw")
    rows: list[CausalDrawRow] = []
    previous_key: tuple[date, int] | None = None
    seen: set[str] = set()
    for index, draw in enumerate(history):
        if type(draw) is not ReplayDraw or draw.lottery_type is not LotteryType.BIG_LOTTO:
            raise InvalidOutput(f"{strategy_id}: history row {index} is not BIG_LOTTO")
        if draw.special_number is None:
            raise InvalidOutput(f"{strategy_id}: history row {index} has no special number")
        if (
            len(draw.main_numbers) != 6
            or len(set(draw.main_numbers)) != 6
            or any(not 1 <= number <= 49 for number in draw.main_numbers)
            or not 1 <= draw.special_number <= 49
            or draw.special_number in draw.main_numbers
        ):
            raise InvalidOutput(f"{strategy_id}: history row {index} has invalid numbers")
        if draw.draw_number in seen or (previous_key is not None and draw.sort_key <= previous_key):
            raise InvalidOutput(f"{strategy_id}: history is not strictly chronological")
        if draw.sort_key >= target.sort_key:
            raise InvalidOutput(f"{strategy_id}: history must strictly precede the target")
        seen.add(draw.draw_number)
        previous_key = draw.sort_key
        rows.append(
            CausalDrawRow(
                draw=draw.draw_number,
                date=draw.draw_date.isoformat(),
                numbers=draw.main_numbers,
            )
        )
    return tuple(rows)


def _validate_portfolio(tickets: Tickets, label: str) -> None:
    if (
        len(tickets) != 5
        or any(len(ticket) != 6 or len(set(ticket)) != 6 for ticket in tickets)
        or len({number for ticket in tickets for number in ticket}) != 30
    ):
        raise InvalidOutput(f"{label}: expected five six-number tickets with 30 unique numbers")


def _training_masks(
    history: tuple[ReplayDraw, ...],
) -> tuple[list[int], list[int], int]:
    main_masks = [0] * 50
    special_masks = [0] * 50
    current_rule_mask = 0
    for index, draw in enumerate(history):
        bit = 1 << index
        for number in draw.main_numbers:
            main_masks[number] |= bit
        if draw.special_number is None:
            raise InvalidOutput("K5MOVE10: training draw is missing the special number")
        special_masks[draw.special_number] |= bit
        if int(draw.draw_number) >= era_scorer.BOUNDARY:
            current_rule_mask |= bit
    return main_masks, special_masks, current_rule_mask


def _ticket_success_mask(
    ticket: Ticket,
    main_masks: list[int],
    special_masks: list[int],
    current_rule_mask: int,
) -> int:
    main_three = 0
    for triple in combinations(ticket, 3):
        main_three |= main_masks[triple[0]] & main_masks[triple[1]] & main_masks[triple[2]]
    ticket_specials = 0
    for number in ticket:
        ticket_specials |= special_masks[number]
    main_two_plus_special = 0
    for pair in combinations(ticket, 2):
        main_two_plus_special |= (
            main_masks[pair[0]] & main_masks[pair[1]] & ticket_specials
        )
    return main_three | (main_two_plus_special & current_rule_mask)


def _choose_move10_layout(
    original: Tickets, training_history: tuple[ReplayDraw, ...]
) -> Tickets:
    """Apply the frozen 360-swap search and preserve the parent on no gain."""
    _validate_portfolio(original, "K5MOVE10 parent")
    if len(training_history) != _MOVE_LOOKBACK:
        raise InvalidOutput(f"K5MOVE10: expected {_MOVE_LOOKBACK} training draws")
    main_masks, special_masks, current_rule_mask = _training_masks(training_history)
    ticket_cache: dict[Ticket, int] = {}

    def cached_mask(ticket: Ticket) -> int:
        key = tuple(sorted(ticket))
        if key not in ticket_cache:
            ticket_cache[key] = _ticket_success_mask(
                key, main_masks, special_masks, current_rule_mask
            )
        return ticket_cache[key]

    baseline_mask = 0
    for ticket in original:
        baseline_mask |= cached_mask(ticket)
    baseline_successes = baseline_mask.bit_count()
    best_successes = baseline_successes
    best_layout = original
    best_key = tuple(sorted(tuple(sorted(ticket)) for ticket in original))
    candidate_pool = {number for ticket in original for number in ticket}
    examined = 0

    for left_index, right_index in combinations(range(5), 2):
        left, right = original[left_index], original[right_index]
        unchanged_mask = 0
        for ticket_index, ticket in enumerate(original):
            if ticket_index not in (left_index, right_index):
                unchanged_mask |= cached_mask(ticket)
        for left_number in left:
            for right_number in right:
                changed_left = tuple(sorted((set(left) - {left_number}) | {right_number}))
                changed_right = tuple(sorted((set(right) - {right_number}) | {left_number}))
                candidate = list(original)
                candidate[left_index] = changed_left
                candidate[right_index] = changed_right
                layout = tuple(candidate)
                if {number for ticket in layout for number in ticket} != candidate_pool:
                    raise AssertionError("K5MOVE10 swap changed the candidate pool")
                successes = (
                    unchanged_mask | cached_mask(changed_left) | cached_mask(changed_right)
                ).bit_count()
                examined += 1
                if successes > baseline_successes:
                    key = tuple(sorted(tuple(sorted(ticket)) for ticket in layout))
                    if successes > best_successes or (
                        successes == best_successes and key < best_key
                    ):
                        best_successes, best_layout, best_key = successes, layout, key

    if examined != _MOVE_CANDIDATE_SWAPS:
        raise AssertionError(f"K5MOVE10 expected 360 candidate swaps, saw {examined}")
    return best_layout


def _history_prefix_fingerprints(history: tuple[ReplayDraw, ...]) -> tuple[bytes, ...]:
    prefix = hashlib.sha256(b"K5PAIR10_PREFIX_V1").digest()
    fingerprints = [prefix]
    for draw in history:
        digest = hashlib.sha256()
        digest.update(prefix)
        digest.update(draw.draw_number.encode("ascii"))
        digest.update(b"\0")
        digest.update(draw.draw_date.isoformat().encode("ascii"))
        digest.update(b"\0")
        digest.update(",".join(str(number) for number in draw.main_numbers).encode("ascii"))
        digest.update(b"\0")
        digest.update(str(draw.special_number).encode("ascii"))
        prefix = digest.digest()
        fingerprints.append(prefix)
    return tuple(fingerprints)


def _parent_portfolios(
    fingerprint: bytes, causal_prefix: tuple[CausalDrawRow, ...], target_id: str
) -> tuple[Tickets, Tickets]:
    with _PAIR_CACHE_LOCK:
        cached = _PAIR_PORTFOLIO_CACHE.get(fingerprint)
        if cached is not None:
            _PAIR_PORTFOLIO_CACHE.move_to_end(fingerprint)
            return cached
    portfolios = (
        _RANK30.get_bets_for_target(causal_prefix, LotteryType.BIG_LOTTO, target_id),
        _FIXED.get_bets_for_target(causal_prefix, LotteryType.BIG_LOTTO, target_id),
    )
    _validate_portfolio(portfolios[0], "K5PAIR10 Rank30 parent")
    _validate_portfolio(portfolios[1], "K5PAIR10 fixed parent")
    with _PAIR_CACHE_LOCK:
        existing = _PAIR_PORTFOLIO_CACHE.get(fingerprint)
        if existing is not None:
            _PAIR_PORTFOLIO_CACHE.move_to_end(fingerprint)
            return existing
        _PAIR_PORTFOLIO_CACHE[fingerprint] = portfolios
        if len(_PAIR_PORTFOLIO_CACHE) > _PORTFOLIO_CACHE_LIMIT:
            _PAIR_PORTFOLIO_CACHE.popitem(last=False)
    return portfolios


def _portfolio_wins(tickets: Tickets, target: ReplayDraw) -> bool:
    if target.special_number is None:
        raise InvalidOutput("K5PAIR10: prior draw is missing the special number")
    return any(
        evaluate_historical_lottery_prize(
            lottery_type=LotteryType.BIG_LOTTO,
            target_draw_id=target.draw_number,
            predicted_main_numbers=ticket,
            predicted_special_number=None,
            winning_main_numbers=target.main_numbers,
            winning_special_number=target.special_number,
        ).is_winner
        for ticket in tickets
    )


def _overlap_stratum(rank30: Tickets, fixed: Tickets) -> str:
    rank_pool = {number for ticket in rank30 for number in ticket}
    fixed_pool = {number for ticket in fixed for number in ticket}
    overlap = len(rank_pool & fixed_pool)
    return "GE19" if overlap >= _PAIR_OVERLAP_CUTOFF else "LT19"


def _choose_pair10_parent(
    current_stratum: str,
    prior: Iterable[tuple[str, bool, bool]],
) -> str:
    rank30_only = 0
    fixed_only = 0
    for stratum, rank30_won, fixed_won in prior:
        if stratum != current_stratum or rank30_won == fixed_won:
            continue
        if fixed_won:
            fixed_only += 1
        else:
            rank30_only += 1
    return "FIXED" if fixed_only > rank30_only else "RANK30"


class BigLottoMove10Swap360K5Adapter(PortfolioBetAdapter):
    """Use the Borda10 ranked parent and its causal 751-draw 360-swap search."""

    strategy_id = "research_k5_move10_swap360_751"
    strategy_name = "大樂透 K5 Borda 排名池 360 次跨注互換"
    strategy_version = "K5MOVE10_SWAP360_V1"
    min_history = max(_MOVE_PARENT.min_history, _MOVE_LOOKBACK)
    supported_lottery_types = (LotteryType.BIG_LOTTO,)
    native_ticket_count = 5

    def _predict_all(
        self, history: tuple[CausalDrawRow, ...], lottery_type: LotteryType
    ) -> Tickets:
        del history, lottery_type
        raise RejectPrediction("K5MOVE10 requires the replay history outcome hook")

    def get_replay_tickets(
        self, history: tuple[ReplayDraw, ...], target: ReplayDraw
    ) -> tuple[ReplayTicket, ...]:
        if len(history) < self.min_history:
            raise InsufficientHistory(
                f"{self.strategy_id}: needs {self.min_history} prior draws, got {len(history)}"
            )
        causal = _validated_history(history, target, self.strategy_id)
        parent = _MOVE_PARENT.get_bets_for_target(
            causal, LotteryType.BIG_LOTTO, target.draw_number
        )
        training = history[-_MOVE_LOOKBACK:]
        selected = _choose_move10_layout(parent, training)
        return tuple(
            ReplayTicket(ticket_position=index, main_numbers=ticket)
            for index, ticket in enumerate(selected, start=1)
        )


class BigLottoPair10OverlapSwitchK5Adapter(PortfolioBetAdapter):
    """Switch between Rank30 and fixed K5 only on prior same-stratum wins."""

    strategy_id = "research_k5_pair10_overlap19_switch_251"
    strategy_name = "大樂透 K5 Rank30 / 固定組 overlap19 條件切換"
    strategy_version = "K5PAIR10_OVERLAP19_PRIOR251_V1"
    min_history = _PAIR_PARENT_MIN_HISTORY
    supported_lottery_types = (LotteryType.BIG_LOTTO,)
    native_ticket_count = 5

    def _predict_all(
        self, history: tuple[CausalDrawRow, ...], lottery_type: LotteryType
    ) -> Tickets:
        del history, lottery_type
        raise RejectPrediction("K5PAIR10 requires the replay history outcome hook")

    def get_replay_tickets(
        self, history: tuple[ReplayDraw, ...], target: ReplayDraw
    ) -> tuple[ReplayTicket, ...]:
        if len(history) < self.min_history:
            raise InsufficientHistory(
                f"{self.strategy_id}: needs {self.min_history} prior draws, got {len(history)}"
            )
        causal = _validated_history(history, target, self.strategy_id)
        fingerprints = _history_prefix_fingerprints(history)
        current_rank30, current_fixed = _parent_portfolios(
            fingerprints[-1], causal, target.draw_number
        )
        current_stratum = _overlap_stratum(current_rank30, current_fixed)

        first_prior_index = max(_PAIR_PARENT_MIN_HISTORY, len(history) - _PAIR_LOOKBACK)
        prior: list[tuple[str, bool, bool]] = []
        for index in range(first_prior_index, len(history)):
            rank30, fixed = _parent_portfolios(
                fingerprints[index], causal[:index], history[index].draw_number
            )
            prior.append(
                (
                    _overlap_stratum(rank30, fixed),
                    _portfolio_wins(rank30, history[index]),
                    _portfolio_wins(fixed, history[index]),
                )
            )

        choice = _choose_pair10_parent(current_stratum, prior)
        selected = current_fixed if choice == "FIXED" else current_rank30
        return tuple(
            ReplayTicket(ticket_position=index, main_numbers=ticket)
            for index, ticket in enumerate(selected, start=1)
        )


__all__ = [
    "BigLottoMove10Swap360K5Adapter",
    "BigLottoPair10OverlapSwitchK5Adapter",
]
