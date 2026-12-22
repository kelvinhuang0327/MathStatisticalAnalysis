"""Versioned successor of the four-ticket DCB adapter for short candidate pools.

The frozen v0.1 adapter slices an 18-number pool into four tickets. When the
pool holds fewer than 18 numbers the fourth ticket is short and the adapter
closes. This successor keeps the frozen pool and its order, and only extends a
short pool with the existing full deviation and Markov rankings at DCB's own
1.5 / 1.5 weights, never adding a P1 kill number.

It lives outside ``biglotto_unified_portfolio_successors`` because a catalog
strategy's fingerprint covers its whole adapter module: adding a class there
would change the identity of the successors already registered in it.
"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.base import CausalDrawRow, PortfolioBetAdapter
from lottolab.strategies.adapters.biglotto_unified_portfolio_successors import (
    _complete_candidate_pool,
)
from lottolab.strategies.adapters.biglotto_wave3 import _ticket
from lottolab.strategies.adapters.biglotto_wave13 import (
    _FOUR_BET_DCB_SLICES,
    _dcb_top18,
)

_POOL_SIZE = 18
_DCB_RANK_WEIGHT = 1.5


class BigLottoTestFourBetDcbSuccessorAdapter(PortfolioBetAdapter):
    """4-bet DCB successor with full-rank completion for short pools."""

    strategy_id = "biglotto__test_4bet_dcb__3c7e3e661ad8__rank_successor"
    strategy_name = "大樂透 4注 DCB 全池覆蓋預測器（候選排名續補）"  # noqa: RUF001
    strategy_version = "v1.0"
    min_history = 1
    supported_lottery_types = (LotteryType.BIG_LOTTO,)
    native_ticket_count = 4

    def _predict_all(
        self,
        history: tuple[CausalDrawRow, ...],
        lottery_type: LotteryType,
    ) -> tuple[tuple[int, ...], ...]:
        pool = _complete_candidate_pool(
            history,
            _dcb_top18(history),
            required_size=_POOL_SIZE,
            deviation_weight=_DCB_RANK_WEIGHT,
            markov_weight=_DCB_RANK_WEIGHT,
        )
        return tuple(_ticket(pool[start:end]) for start, end in _FOUR_BET_DCB_SLICES)


__all__ = ["BigLottoTestFourBetDcbSuccessorAdapter"]
