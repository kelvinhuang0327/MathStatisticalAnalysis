"""Source-exact POWER_LOTTO successors for five padded-FFT Wave 1 ports.

The existing Wave 1 identities keep their historical predictors and
fingerprints. These new identities only replace the Fourier scoring call
with the exact-length DFT helper already used by the orthogonal strategy.
"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

from functools import lru_cache
from types import MappingProxyType

from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters import powerlotto_wave1 as wave1
from lottolab.strategies.adapters.base import CausalDrawRow, PortfolioBetAdapter

P638StrategySpec = wave1.P638StrategySpec
P638HistoryRow = wave1.P638HistoryRow
P638FirstZoneTicketSet = wave1.P638FirstZoneTicketSet


@lru_cache(maxsize=4096)
def _midfreq_fourier_fusion_source_fft(
    history: tuple[P638HistoryRow, ...],
    *,
    rank_by_combined_score: bool,
) -> tuple[int, ...]:
    midfreq = wave1._midfreq_scores(history)
    fourier = wave1._fourier_scores_exact(history, wave1._FOURIER_LONG_WINDOW)
    midfreq_ranked = sorted(range(1, 39), key=lambda number: (-midfreq[number], number))
    fourier_ranked = sorted(range(1, 39), key=lambda number: (-fourier[number], number))
    intersection_candidates = set(midfreq_ranked[:20]) & set(fourier_ranked[:20])
    if rank_by_combined_score:
        intersection = sorted(
            intersection_candidates,
            key=lambda number: -(midfreq[number] + fourier[number]),
        )
    else:
        intersection = sorted(
            intersection_candidates,
            key=lambda number: (-midfreq[number], number),
        )
    if len(intersection) < 6:
        intersection.extend(number for number in midfreq_ranked if number not in intersection)
    return tuple(sorted(intersection[:6]))


@lru_cache(maxsize=4096)
def _midfreq_fourier_source_fft_tickets(
    history: tuple[P638HistoryRow, ...],
) -> P638FirstZoneTicketSet:
    return (
        _midfreq_fourier_fusion_source_fft(history, rank_by_combined_score=True),
        wave1._ranked_ticket(wave1._fourier_scores_exact(history, wave1._FOURIER_LONG_WINDOW)),
    )


@lru_cache(maxsize=4096)
def _midfreq_fourier_mk_source_fft_tickets(
    history: tuple[P638HistoryRow, ...],
) -> P638FirstZoneTicketSet:
    return (
        wave1._ranked_ticket(wave1._midfreq_scores(history)),
        wave1._ranked_ticket(wave1._fourier_scores_exact(history, wave1._FOURIER_LONG_WINDOW)),
        wave1._markov_ticket(history, wave1._MARKOV_WINDOW),
    )


@lru_cache(maxsize=4096)
def _fourier_rhythm_source_fft_tickets(
    history: tuple[P638HistoryRow, ...],
) -> P638FirstZoneTicketSet:
    return (
        wave1._ranked_ticket(wave1._fourier_scores_exact(history, wave1._FOURIER_LONG_WINDOW)),
        wave1._ranked_ticket(wave1._fourier_scores_exact(history, wave1._FOURIER_SHORT_WINDOW)),
        wave1._ranked_ticket(wave1._acb_scores(history)),
    )


@lru_cache(maxsize=4096)
def _power_precision_source_fft_tickets(
    history: tuple[P638HistoryRow, ...],
) -> P638FirstZoneTicketSet:
    return (
        _midfreq_fourier_fusion_source_fft(history, rank_by_combined_score=False),
        wave1._cold_ticket(history, wave1._COLD_WINDOW),
        wave1._markov_ticket(history, wave1._MARKOV_WINDOW),
    )


@lru_cache(maxsize=4096)
def _pp3_freqort_source_fft_tickets(
    history: tuple[P638HistoryRow, ...],
) -> P638FirstZoneTicketSet:
    return (
        wave1._ranked_ticket(wave1._midfreq_scores(history)),
        wave1._ranked_ticket(wave1._fourier_scores_exact(history, wave1._FOURIER_LONG_WINDOW)),
        wave1._cold_ticket(history, wave1._COLD_WINDOW),
        wave1._markov_ticket(history, wave1._MARKOV_WINDOW),
    )


_SOURCE_COMMITS = "p128:00e2e91c; p47:49a25effa62fc24f40789c16be6f11bdfb41a4a9"
_SOURCE = "POWER_LOTTO source-exact unpadded rfft port using Bluestein DFT"
_SOURCE_PATH = "src/lottolab/strategies/adapters/powerlotto_source_fft.py"
_P128_PHASE1 = "lottery_api/models/p128_wave2_phase1_adapters.py"
_P128_PHASE2 = "lottery_api/models/p128_wave2_phase2_adapters.py"
_P47 = "lottery_api/models/p47_wave4_powerlotto_adapters.py"

SOURCE_FFT_STRATEGIES: tuple[P638StrategySpec, ...] = (
    P638StrategySpec(
        strategy_id="midfreq_fourier_2bet__source_fft_v1",
        strategy_version="v1-p638-source-fft",
        native_ticket_count=2,
        min_history=10,
        source_paths=(_P128_PHASE1, _P47, _SOURCE_PATH),
        provenance=f"donor_commits:{_SOURCE_COMMITS}; {_SOURCE}; successor_of:midfreq_fourier_2bet",
        _predictor=_midfreq_fourier_source_fft_tickets,
    ),
    P638StrategySpec(
        strategy_id="midfreq_fourier_mk_3bet__source_fft_v1",
        strategy_version="v1-p638-source-fft",
        native_ticket_count=3,
        min_history=30,
        source_paths=(_P128_PHASE2, _P47, _SOURCE_PATH),
        provenance=(
            f"donor_commits:{_SOURCE_COMMITS}; {_SOURCE}; "
            "successor_of:midfreq_fourier_mk_3bet"
        ),
        _predictor=_midfreq_fourier_mk_source_fft_tickets,
    ),
    P638StrategySpec(
        strategy_id="fourier_rhythm_3bet__source_fft_v1",
        strategy_version="v1-p638-source-fft",
        native_ticket_count=3,
        min_history=10,
        source_paths=(_P128_PHASE2, _SOURCE_PATH),
        provenance=f"donor_commits:{_SOURCE_COMMITS}; {_SOURCE}; successor_of:fourier_rhythm_3bet",
        _predictor=_fourier_rhythm_source_fft_tickets,
    ),
    P638StrategySpec(
        strategy_id="power_precision_3bet__source_fft_v1",
        strategy_version="v1-p638-source-fft",
        native_ticket_count=3,
        min_history=30,
        source_paths=(_P128_PHASE2, _SOURCE_PATH),
        provenance=f"donor_commits:{_SOURCE_COMMITS}; {_SOURCE}; successor_of:power_precision_3bet",
        _predictor=_power_precision_source_fft_tickets,
    ),
    P638StrategySpec(
        strategy_id="pp3_freqort_4bet__source_fft_v1",
        strategy_version="v1-p638-source-fft",
        native_ticket_count=4,
        min_history=30,
        source_paths=(_P128_PHASE2, _P47, _SOURCE_PATH),
        provenance=f"donor_commits:{_SOURCE_COMMITS}; {_SOURCE}; successor_of:pp3_freqort_4bet",
        _predictor=_pp3_freqort_source_fft_tickets,
    ),
)

SOURCE_FFT_STRATEGY_BY_ID = MappingProxyType(
    {spec.strategy_id: spec for spec in SOURCE_FFT_STRATEGIES}
)
POWERLOTTO_WAVE1_AND_SOURCE_FFT = (*wave1.WAVE1_STRATEGIES, *SOURCE_FFT_STRATEGIES)


def _p638_history(history: tuple[CausalDrawRow, ...]) -> tuple[P638HistoryRow, ...]:
    return tuple(
        P638HistoryRow(row.draw, row.date, row.numbers, 1)
        for row in history
    )


class _SourceFftPortfolioAdapter(PortfolioBetAdapter):
    """Catalog adapter base for first-zone-only source FFT successors."""

    _spec: P638StrategySpec

    def _predict_all(
        self,
        history: tuple[CausalDrawRow, ...],
        lottery_type: LotteryType,
    ) -> P638FirstZoneTicketSet:
        del lottery_type
        return self._spec._predictor(_p638_history(history))


class PowerLottoMidFreqFourier2BetSourceFftAdapter(_SourceFftPortfolioAdapter):
    strategy_id = "midfreq_fourier_2bet__source_fft_v1"
    strategy_name = "威力彩 MidFreq Fourier Source FFT 2注"
    strategy_version = "v1-p638-source-fft"
    min_history = 10
    supported_lottery_types = (LotteryType.POWER_LOTTO,)
    native_ticket_count = 2
    _spec = SOURCE_FFT_STRATEGY_BY_ID[strategy_id]


class PowerLottoMidFreqFourierMarkov3BetSourceFftAdapter(_SourceFftPortfolioAdapter):
    strategy_id = "midfreq_fourier_mk_3bet__source_fft_v1"
    strategy_name = "威力彩 MidFreq Fourier Markov Source FFT 3注"
    strategy_version = "v1-p638-source-fft"
    min_history = 30
    supported_lottery_types = (LotteryType.POWER_LOTTO,)
    native_ticket_count = 3
    _spec = SOURCE_FFT_STRATEGY_BY_ID[strategy_id]


class PowerLottoFourierRhythm3BetSourceFftAdapter(_SourceFftPortfolioAdapter):
    strategy_id = "fourier_rhythm_3bet__source_fft_v1"
    strategy_name = "威力彩 Fourier Rhythm Source FFT 3注"
    strategy_version = "v1-p638-source-fft"
    min_history = 10
    supported_lottery_types = (LotteryType.POWER_LOTTO,)
    native_ticket_count = 3
    _spec = SOURCE_FFT_STRATEGY_BY_ID[strategy_id]


class PowerLottoPowerPrecision3BetSourceFftAdapter(_SourceFftPortfolioAdapter):
    strategy_id = "power_precision_3bet__source_fft_v1"
    strategy_name = "威力彩 Power Precision Source FFT 3注"
    strategy_version = "v1-p638-source-fft"
    min_history = 30
    supported_lottery_types = (LotteryType.POWER_LOTTO,)
    native_ticket_count = 3
    _spec = SOURCE_FFT_STRATEGY_BY_ID[strategy_id]


class PowerLottoPp3Freqort4BetSourceFftAdapter(_SourceFftPortfolioAdapter):
    strategy_id = "pp3_freqort_4bet__source_fft_v1"
    strategy_name = "威力彩 PP3 Frequency Orthogonal Source FFT 4注"
    strategy_version = "v1-p638-source-fft"
    min_history = 30
    supported_lottery_types = (LotteryType.POWER_LOTTO,)
    native_ticket_count = 4
    _spec = SOURCE_FFT_STRATEGY_BY_ID[strategy_id]


__all__ = [
    "POWERLOTTO_WAVE1_AND_SOURCE_FFT",
    "SOURCE_FFT_STRATEGIES",
    "SOURCE_FFT_STRATEGY_BY_ID",
    "PowerLottoFourierRhythm3BetSourceFftAdapter",
    "PowerLottoMidFreqFourier2BetSourceFftAdapter",
    "PowerLottoMidFreqFourierMarkov3BetSourceFftAdapter",
    "PowerLottoPowerPrecision3BetSourceFftAdapter",
    "PowerLottoPp3Freqort4BetSourceFftAdapter",
]
