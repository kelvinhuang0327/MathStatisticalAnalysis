"""Replay frozen BIG_LOTTO producers that rebuild their tickets for every target.

Each producer is a port of one pinned legacy source file.  It receives only the
draws strictly before the target, so no ledger or precomputed ticket is read.
The producers are used unchanged: a period whose frozen source crashes or emits
an illegal ticket stays failed, and one it explicitly declines stays closed.
No ticket is ever padded or repaired.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from functools import lru_cache
from typing import cast

from lottolab.application import legacy_history_native_portfolios_wave5 as history_wave5
from lottolab.application import legacy_source_native_portfolios_wave8 as wave8
from lottolab.application import legacy_source_native_portfolios_wave9 as wave9
from lottolab.application import legacy_source_native_portfolios_wave11 as wave11
from lottolab.application import legacy_source_native_portfolios_wave12 as wave12
from lottolab.application import legacy_source_native_portfolios_wave27 as wave27
from lottolab.application import legacy_source_native_portfolios_wave28 as wave28
from lottolab.application import legacy_source_native_portfolios_wave29 as wave29
from lottolab.application import legacy_source_native_portfolios_wave31 as wave31
from lottolab.application import legacy_source_native_portfolios_wave33 as wave33
from lottolab.application import legacy_source_native_portfolios_wave40 as wave40
from lottolab.application import legacy_source_native_portfolios_wave41 as wave41
from lottolab.application.historical_replay_adapters import ReplayStrategyBinding
from lottolab.application.legacy_history_native_portfolios import LegacyHistoryDraw
from lottolab.application.strategy_preserving_20_ticket import Ticket
from lottolab.application.use_cases.historical_replay_controller import ReplayTypedClosure
from lottolab.domain.historical_replay import (
    ReplayBehavior,
    ReplayDraw,
    ReplayStrategy,
    ReplayTicket,
)

_Producer = Callable[[str, str, tuple[LegacyHistoryDraw, ...]], tuple[Ticket, ...]]

_VERSION_PREFIX = "legacy-source-49a25effa62f-"
# The only reason code that stands for a guard written in the frozen source
# itself.  Every other source error is a failed period.
_SOURCE_DECLINED = "FROZEN_SOURCE_CANDIDATE_POOL_BELOW_REQUIRED_SLICE"


def _history_wave5(
    method: str, target: str, history: tuple[LegacyHistoryDraw, ...]
) -> tuple[Ticket, ...]:
    return history_wave5.generate_legacy_history_native_wave5_portfolio(
        history_wave5.LegacyHistoryNativeWave5Request(method, target, history)
    ).tickets


def _wave8(method: str, target: str, history: tuple[LegacyHistoryDraw, ...]) -> tuple[Ticket, ...]:
    return wave8.generate_legacy_source_native_wave8_portfolio(
        wave8.LegacySourceNativeWave8Request(method, target, history)
    ).tickets


def _wave9(method: str, target: str, history: tuple[LegacyHistoryDraw, ...]) -> tuple[Ticket, ...]:
    return wave9.generate_legacy_source_native_wave9_portfolio(
        wave9.LegacySourceNativeWave9Request(method, target, history)
    ).tickets


def _wave11(method: str, target: str, history: tuple[LegacyHistoryDraw, ...]) -> tuple[Ticket, ...]:
    return wave11.generate_legacy_source_native_wave11_portfolio(
        wave11.LegacySourceNativeWave11Request(method, target, history)
    ).tickets


def _wave12(method: str, target: str, history: tuple[LegacyHistoryDraw, ...]) -> tuple[Ticket, ...]:
    return wave12.generate_legacy_source_native_wave12_portfolio(
        wave12.LegacySourceNativeWave12Request(method, target, history)
    ).tickets


def _wave27(method: str, target: str, history: tuple[LegacyHistoryDraw, ...]) -> tuple[Ticket, ...]:
    try:
        return wave27.generate_legacy_source_native_wave27_portfolio(
            wave27.LegacySourceNativeWave27Request(method, target, history)
        ).tickets
    except wave27.LegacySourceNativeWave27SourceError as exc:
        if exc.reason_code != _SOURCE_DECLINED:
            raise
        raise ReplayTypedClosure(exc.reason_code) from exc


def _wave28(method: str, target: str, history: tuple[LegacyHistoryDraw, ...]) -> tuple[Ticket, ...]:
    return wave28.generate_legacy_source_native_wave28_portfolio(
        wave28.LegacySourceNativeWave28Request(method, target, history)
    ).tickets


def _wave29(method: str, target: str, history: tuple[LegacyHistoryDraw, ...]) -> tuple[Ticket, ...]:
    return wave29.generate_legacy_source_native_wave29_portfolio(
        wave29.LegacySourceNativeWave29Request(method, target, history)
    ).tickets


def _wave31(method: str, target: str, history: tuple[LegacyHistoryDraw, ...]) -> tuple[Ticket, ...]:
    return wave31.generate_legacy_source_native_wave31_portfolio(
        wave31.LegacySourceNativeWave31Request(method, target, history)
    ).tickets


def _wave33(method: str, target: str, history: tuple[LegacyHistoryDraw, ...]) -> tuple[Ticket, ...]:
    return wave33.generate_legacy_source_native_wave33_portfolio(
        wave33.LegacySourceNativeWave33Request(method, target, history)
    ).tickets


def _wave40(method: str, target: str, history: tuple[LegacyHistoryDraw, ...]) -> tuple[Ticket, ...]:
    return wave40.generate_legacy_source_native_wave40_portfolio(
        wave40.LegacySourceNativeWave40Request(method, target, history)
    ).tickets


def _wave41(method: str, target: str, history: tuple[LegacyHistoryDraw, ...]) -> tuple[Ticket, ...]:
    return wave41.generate_legacy_source_native_wave41_portfolio(
        wave41.LegacySourceNativeWave41Request(method, target, history)
    ).tickets


@dataclass(frozen=True, slots=True)
class SourceNativeSpec:
    strategy_id: str
    source_path: str
    source_sha256: str
    min_history: int
    # The largest portfolio the source emits; a period may hold fewer.
    ticket_count: int
    producer: _Producer

    @property
    def strategy_version(self) -> str:
        return _VERSION_PREFIX + self.source_sha256[:12]


def _spec(
    name: str,
    source_path: str,
    ticket_count: int,
    producer: _Producer,
    source_sha256: dict[str, str],
    minimum_history: dict[str, int],
) -> SourceNativeSpec:
    digest = source_sha256[source_path]
    return SourceNativeSpec(
        strategy_id=f"legacy_biglotto__{name}__{digest[:12]}",
        source_path=source_path,
        source_sha256=digest,
        min_history=minimum_history[source_path],
        ticket_count=ticket_count,
        producer=producer,
    )


@lru_cache(maxsize=1)
def source_native_specs() -> tuple[SourceNativeSpec, ...]:
    h5 = (
        history_wave5.SOURCE_SHA256_BY_HISTORY_NATIVE_WAVE5_METHOD,
        history_wave5.MINIMUM_HISTORY_BY_HISTORY_NATIVE_WAVE5_METHOD,
    )
    s8 = (
        wave8.SOURCE_SHA256_BY_SOURCE_NATIVE_WAVE8_METHOD,
        wave8.MINIMUM_HISTORY_BY_SOURCE_NATIVE_WAVE8_METHOD,
    )
    s9 = (
        wave9.SOURCE_SHA256_BY_SOURCE_NATIVE_WAVE9_METHOD,
        wave9.MINIMUM_HISTORY_BY_SOURCE_NATIVE_WAVE9_METHOD,
    )
    s11 = (
        wave11.SOURCE_SHA256_BY_SOURCE_NATIVE_WAVE11_METHOD,
        wave11.MINIMUM_HISTORY_BY_SOURCE_NATIVE_WAVE11_METHOD,
    )
    s12 = (
        wave12.SOURCE_SHA256_BY_SOURCE_NATIVE_WAVE12_METHOD,
        wave12.MINIMUM_HISTORY_BY_SOURCE_NATIVE_WAVE12_METHOD,
    )
    s27 = (
        wave27.SOURCE_SHA256_BY_SOURCE_NATIVE_WAVE27_METHOD,
        wave27.MINIMUM_HISTORY_BY_SOURCE_NATIVE_WAVE27_METHOD,
    )
    s28 = (
        wave28.SOURCE_SHA256_BY_SOURCE_NATIVE_WAVE28_METHOD,
        wave28.MINIMUM_HISTORY_BY_SOURCE_NATIVE_WAVE28_METHOD,
    )
    s29 = (
        wave29.SOURCE_SHA256_BY_SOURCE_NATIVE_WAVE29_METHOD,
        wave29.MINIMUM_HISTORY_BY_SOURCE_NATIVE_WAVE29_METHOD,
    )
    s31 = (
        wave31.SOURCE_SHA256_BY_SOURCE_NATIVE_WAVE31_METHOD,
        wave31.MINIMUM_HISTORY_BY_SOURCE_NATIVE_WAVE31_METHOD,
    )
    s33 = (
        wave33.SOURCE_SHA256_BY_SOURCE_NATIVE_WAVE33_METHOD,
        wave33.MINIMUM_HISTORY_BY_SOURCE_NATIVE_WAVE33_METHOD,
    )
    s40 = (
        wave40.SOURCE_SHA256_BY_SOURCE_NATIVE_WAVE40_METHOD,
        wave40.MINIMUM_HISTORY_BY_SOURCE_NATIVE_WAVE40_METHOD,
    )
    s41 = (
        wave41.SOURCE_SHA256_BY_SOURCE_NATIVE_WAVE41_METHOD,
        wave41.MINIMUM_HISTORY_BY_SOURCE_NATIVE_WAVE41_METHOD,
    )
    return (
        _spec(
            "backtest_biglotto_7bet_optimized",
            "tools/backtest_biglotto_7bet_optimized.py",
            7,
            _wave29,
            *s29,
        ),
        _spec(
            "backtest_biglotto_portfolio",
            "tools/backtest_biglotto_portfolio.py",
            4,
            _wave40,
            *s40,
        ),
        _spec(
            "backtest_cluster_pivot_biglotto",
            "tools/backtest_cluster_pivot_biglotto.py",
            19,
            _wave9,
            *s9,
        ),
        _spec(
            "backtest_diversified_2bet",
            "tools/backtest_diversified_2bet.py",
            8,
            _history_wave5,
            *h5,
        ),
        _spec("backtest_graph_method", "tools/backtest_graph_method.py", 2, _wave41, *s41),
        _spec(
            "backtest_moderate_selection",
            "tools/backtest_moderate_selection.py",
            3,
            _history_wave5,
            *h5,
        ),
        _spec("backtest_p0p1_upgrade", "tools/backtest_p0p1_upgrade.py", 10, _wave9, *s9),
        _spec(
            "exhaustive_nbet_benchmark",
            "tools/exhaustive_nbet_benchmark.py",
            65,
            _wave11,
            *s11,
        ),
        _spec(
            "feasibility_benchmark_biglotto",
            "tools/feasibility_benchmark_biglotto.py",
            8,
            _wave33,
            *s33,
        ),
        _spec("optimize_3rd_bet", "tools/optimize_3rd_bet.py", 1, _wave8, *s8),
        _spec(
            "optimize_moderate_selection",
            "tools/optimize_moderate_selection.py",
            360,
            _wave12,
            *s12,
        ),
        _spec("predict_biglotto_7bets", "tools/predict_biglotto_7bets.py", 7, _wave28, *s28),
        _spec("predict_biglotto_radical", "tools/predict_biglotto_radical.py", 1, _wave31, *s31),
        _spec(
            "research_cluster_enhancements",
            "tools/research_cluster_enhancements.py",
            15,
            _wave8,
            *s8,
        ),
        _spec(
            "research_true_orthogonal",
            "tools/research_true_orthogonal.py",
            21,
            _wave9,
            *s9,
        ),
        _spec("verify_elite7_claim", "tools/verify_elite7_claim.py", 7, _wave29, *s29),
        _spec("verify_gemini_3bet_claim", "tools/verify_gemini_3bet_claim.py", 3, _wave27, *s27),
    )


@dataclass(slots=True)
class SourceNativeReplay:
    spec: SourceNativeSpec
    # The last portfolio, keyed by its exact inputs, so counting and emitting one
    # cell run the producer once.
    _last: tuple[ReplayDraw, tuple[ReplayDraw, ...], tuple[Ticket, ...]] | None = field(
        default=None, repr=False, compare=False
    )

    @property
    def strategy_id(self) -> str:
        return self.spec.strategy_id

    def _portfolio(
        self, history: tuple[ReplayDraw, ...], target: ReplayDraw
    ) -> tuple[Ticket, ...]:
        if any(draw.sort_key >= target.sort_key for draw in history):
            raise ValueError("CAUSAL_CUTOFF_VIOLATION")
        if self._last is not None and self._last[0] == target and self._last[1] == history:
            return self._last[2]
        tickets = self.spec.producer(
            self.spec.source_path,
            target.draw_number,
            # Every producer checks that each draw holds six distinct numbers.
            tuple(
                LegacyHistoryDraw(draw.draw_number, cast(Ticket, draw.main_numbers))
                for draw in history
            ),
        )
        self._last = (target, history, tickets)
        return tickets

    def expected_native_ticket_count(
        self, strategy: ReplayStrategy, history: tuple[ReplayDraw, ...], target: ReplayDraw
    ) -> int:
        try:
            return len(self._portfolio(history, target))
        except Exception:
            # get_replay_tickets raises the same error, where it is recorded.
            return strategy.native_ticket_count

    def get_replay_tickets(
        self, history: tuple[ReplayDraw, ...], target: ReplayDraw
    ) -> tuple[ReplayTicket, ...]:
        return tuple(
            ReplayTicket(position, tuple(numbers))
            for position, numbers in enumerate(self._portfolio(history, target), start=1)
        )


def source_native_bindings() -> tuple[ReplayStrategyBinding, ...]:
    # These catalog identities have no strategy fingerprint; keep them so.  The
    # worker execution identity pins this module and every producer it imports.
    return tuple(
        ReplayStrategyBinding(
            ReplayStrategy(
                strategy_id=spec.strategy_id,
                strategy_name=spec.source_path,
                strategy_version=spec.strategy_version,
                behavior=ReplayBehavior.DETERMINISTIC,
                native_ticket_count=spec.ticket_count,
                min_history=spec.min_history,
            ),
            SourceNativeReplay(spec),
        )
        for spec in source_native_specs()
    )
