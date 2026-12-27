"""Replay bindings for the layouts of source-exact P638 FFT successors."""

from __future__ import annotations

from lottolab.application.historical_replay_adapters import (
    ReplayStrategyBinding,
    binding_from_p638_spec,
)
from lottolab.application.other_lottery_layout_replay import power_layout_spec
from lottolab.strategies.adapters.powerlotto_source_fft import SOURCE_FFT_STRATEGIES


def powerlotto_source_fft_layout_bindings() -> tuple[ReplayStrategyBinding, ...]:
    """Build only the new source-FFT layouts without changing legacy layout fingerprints."""

    return tuple(binding_from_p638_spec(power_layout_spec(spec)) for spec in SOURCE_FFT_STRATEGIES)


__all__ = ["powerlotto_source_fft_layout_bindings"]
