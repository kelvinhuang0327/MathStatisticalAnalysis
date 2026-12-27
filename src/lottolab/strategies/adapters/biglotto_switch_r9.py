"""Causal 251-outcome selector between the frozen K5 Orthogonal and Quick donors."""

from __future__ import annotations

import hashlib
from collections import OrderedDict
from datetime import date
from threading import Lock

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
from lottolab.strategies.adapters.biglotto_composite_quick_predict_5bet import (
    BigLottoCompositeQuickPredict5BetAdapter,
)
from lottolab.strategies.adapters.biglotto_orthogonal_5bet import (
    BigLottoOrthogonal5BetAdapter,
)

_LOOKBACK_OUTCOMES = 251
_MOTHER_MIN_HISTORY = 500
_MIN_HISTORY = _MOTHER_MIN_HISTORY + _LOOKBACK_OUTCOMES
_CACHE_LIMIT = 4096

_ORTHOGONAL = BigLottoOrthogonal5BetAdapter()
_QUICK = BigLottoCompositeQuickPredict5BetAdapter()
_PORTFOLIO_CACHE: OrderedDict[
    bytes, tuple[tuple[tuple[int, ...], ...], tuple[tuple[int, ...], ...]]
] = OrderedDict()
_CACHE_LOCK = Lock()


def _history_prefix_fingerprints(history: tuple[ReplayDraw, ...]) -> tuple[bytes, ...]:
    """Return a chained SHA-256 identity for every causal prefix in linear time."""

    prefix = hashlib.sha256(b"K5_SWITCH_R9_PREFIX_V1").digest()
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


def _validated_causal_history(history: tuple[ReplayDraw, ...]) -> tuple[CausalDrawRow, ...]:
    if type(history) is not tuple:
        raise InvalidOutput("K5_SWITCH_R9: history must be a tuple")
    rows: list[CausalDrawRow] = []
    previous_key: tuple[date, int] | None = None
    seen_draws: set[str] = set()
    for index, draw in enumerate(history):
        if type(draw) is not ReplayDraw or draw.lottery_type is not LotteryType.BIG_LOTTO:
            raise InvalidOutput(f"K5_SWITCH_R9: history row {index} is not BIG_LOTTO")
        if draw.special_number is None:
            raise InvalidOutput(f"K5_SWITCH_R9: history row {index} is missing special number")
        if (
            len(draw.main_numbers) != 6
            or len(set(draw.main_numbers)) != 6
            or any(not 1 <= number <= 49 for number in draw.main_numbers)
        ):
            raise InvalidOutput(f"K5_SWITCH_R9: history row {index} has invalid main numbers")
        if not 1 <= draw.special_number <= 49 or draw.special_number in draw.main_numbers:
            raise InvalidOutput(f"K5_SWITCH_R9: history row {index} has invalid special number")
        if draw.draw_number in seen_draws:
            raise InvalidOutput("K5_SWITCH_R9: duplicate draw identity in history")
        if previous_key is not None and draw.sort_key <= previous_key:
            raise InvalidOutput("K5_SWITCH_R9: history is not strictly chronological")
        seen_draws.add(draw.draw_number)
        previous_key = draw.sort_key
        rows.append(
            CausalDrawRow(
                draw=draw.draw_number,
                date=draw.draw_date.isoformat(),
                numbers=draw.main_numbers,
            )
        )
    return tuple(rows)


def _mother_portfolios(
    fingerprint: bytes,
    prefix: tuple[CausalDrawRow, ...],
) -> tuple[tuple[tuple[int, ...], ...], tuple[tuple[int, ...], ...]]:
    with _CACHE_LOCK:
        cached = _PORTFOLIO_CACHE.get(fingerprint)
        if cached is not None:
            _PORTFOLIO_CACHE.move_to_end(fingerprint)
            return cached

    if len(prefix) < _MOTHER_MIN_HISTORY:
        raise InsufficientHistory(
            f"K5_SWITCH_R9 mothers need {_MOTHER_MIN_HISTORY} draws, got {len(prefix)}"
        )
    portfolios = (
        _ORTHOGONAL.get_bets(prefix, LotteryType.BIG_LOTTO),
        _QUICK.get_bets(prefix, LotteryType.BIG_LOTTO),
    )
    with _CACHE_LOCK:
        existing = _PORTFOLIO_CACHE.get(fingerprint)
        if existing is not None:
            _PORTFOLIO_CACHE.move_to_end(fingerprint)
            return existing
        _PORTFOLIO_CACHE[fingerprint] = portfolios
        if len(_PORTFOLIO_CACHE) > _CACHE_LIMIT:
            _PORTFOLIO_CACHE.popitem(last=False)
    return portfolios


def _portfolio_wins(
    tickets: tuple[tuple[int, ...], ...],
    target: ReplayDraw,
) -> bool:
    if target.special_number is None:
        raise InvalidOutput("K5_SWITCH_R9: prior target is missing special number")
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


class BigLottoSwitchR9Adapter(PortfolioBetAdapter):
    """Choose the better donor from exactly 251 prior official any-prize outcomes.

    The replay hook consumes only prior ``ReplayDraw`` rows, including their
    historical special numbers. The current target is redacted by ReplayBackfill
    before this hook runs, so the selector cannot inspect its result.
    """

    strategy_id = "research_k5_switch_r9_orthogonal_quick_251"
    strategy_name = "大樂透 K5 Orthogonal / Quick Predict 251 期切換"
    strategy_version = "K5_SWITCH_R9_251_PRIOR_OUTCOMES_V1"
    min_history = _MIN_HISTORY
    supported_lottery_types = (LotteryType.BIG_LOTTO,)
    native_ticket_count = 5

    def _predict_all(
        self,
        history: tuple[CausalDrawRow, ...],
        lottery_type: LotteryType,
    ) -> tuple[tuple[int, ...], ...]:
        del history, lottery_type
        raise RejectPrediction(
            "K5_SWITCH_R9 requires the outcome-blind historical replay hook"
        )

    def get_replay_tickets(
        self,
        history: tuple[ReplayDraw, ...],
        target: ReplayDraw,
    ) -> tuple[ReplayTicket, ...]:
        if type(target) is not ReplayDraw or target.lottery_type is not LotteryType.BIG_LOTTO:
            raise InvalidOutput("K5_SWITCH_R9: target must be a BIG_LOTTO ReplayDraw")
        if len(history) < self.min_history:
            raise InsufficientHistory(
                f"{self.strategy_id}: needs {self.min_history} draws, got {len(history)}"
            )
        causal_history = _validated_causal_history(history)
        if history[-1].sort_key >= target.sort_key:
            raise InvalidOutput("K5_SWITCH_R9: history must precede the redacted target")
        prefix_fingerprints = _history_prefix_fingerprints(history)
        start = len(history) - _LOOKBACK_OUTCOMES
        orthogonal_wins = 0
        quick_wins = 0
        for index in range(start, len(history)):
            orthogonal, quick = _mother_portfolios(
                prefix_fingerprints[index], causal_history[:index]
            )
            orthogonal_wins += _portfolio_wins(orthogonal, history[index])
            quick_wins += _portfolio_wins(quick, history[index])

        chosen = _ORTHOGONAL.get_bets(causal_history, LotteryType.BIG_LOTTO)
        if quick_wins > orthogonal_wins:
            chosen = _QUICK.get_bets(causal_history, LotteryType.BIG_LOTTO)
        return tuple(
            ReplayTicket(ticket_position=index, main_numbers=ticket)
            for index, ticket in enumerate(chosen, start=1)
        )


__all__ = ["BigLottoSwitchR9Adapter"]
