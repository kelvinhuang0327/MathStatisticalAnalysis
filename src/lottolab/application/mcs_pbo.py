"""Model confidence set and probability of backtest overfitting (tasks T15, T16).

Both work on the aligned per-period losses that SPA and StepM use
(``p_random(K) - win_t``; see :mod:`lottolab.application.spa_stepm`).

* MCS (Hansen, Lunde and Nason 2011) keeps the strategies that cannot be told
  apart from the best one. Random tickets join as a column of zero losses, so
  the answer to "is random tickets still among the best?" is read directly.
  It runs through the ``arch`` package (stationary bootstrap).
* PBO (Bailey, Borwein, Lopez de Prado and Zhu 2014) uses combinatorially
  symmetric cross-validation: split the draws into ``blocks`` time blocks, and
  for every way to pick half of them as the in-sample part, take the strategy
  that did best in sample and see where it ranks out of sample. PBO is the
  share of splits where it ranks in the bottom half. Near 0.5 means picking
  the past leader is no better than picking at random.

numpy, pandas and arch load only when a computation runs.
"""

from __future__ import annotations

import importlib
import itertools
import math
from dataclasses import dataclass
from typing import Any, Final, cast

from lottolab.application.spa_stepm import DEFAULT_SEED, DEFAULT_SIZE, AlignedLosses

RANDOM_TICKETS: Final = "隨機票"
DEFAULT_MCS_REPS: Final = 1000
DEFAULT_BLOCKS: Final = 16


def _numpy() -> Any:
    return cast(Any, importlib.import_module("numpy"))


@dataclass(frozen=True, slots=True)
class McsResult:
    periods: int
    strategies: int
    size: float
    reps: int
    included: tuple[str, ...]
    pvalues: dict[str, float]

    @property
    def random_tickets_included(self) -> bool:
        return RANDOM_TICKETS in self.included


def run_mcs(
    aligned: AlignedLosses,
    *,
    size: float = DEFAULT_SIZE,
    reps: int = DEFAULT_MCS_REPS,
    block_size: int | None = None,
    seed: int = DEFAULT_SEED,
) -> McsResult:
    """The strategies (and possibly random tickets) in the 1 - size confidence set."""
    if len(aligned.draw_ids) < 2 or not aligned.names:
        raise ValueError("need at least two shared draws and one strategy")
    if RANDOM_TICKETS in aligned.names:
        raise ValueError(f"strategy name {RANDOM_TICKETS!r} is reserved")
    pandas = cast(Any, importlib.import_module("pandas"))
    bootstrap = cast(Any, importlib.import_module("arch.bootstrap"))
    columns = [*aligned.names, RANDOM_TICKETS]
    losses = pandas.DataFrame([[*row, 0.0] for row in aligned.losses], columns=columns)
    mcs = bootstrap.MCS(
        losses,
        size,
        reps=reps,
        block_size=block_size,
        method="R",
        bootstrap="stationary",
        seed=seed,
    )
    mcs.compute()
    raw = cast(dict[str, Any], mcs.pvalues.iloc[:, 0].to_dict())
    pvalues = {str(name): float(value) for name, value in raw.items()}
    included = tuple(sorted(str(name) for name in mcs.included))
    return McsResult(
        periods=len(aligned.draw_ids),
        strategies=len(aligned.names),
        size=size,
        reps=reps,
        included=included,
        pvalues=pvalues,
    )


@dataclass(frozen=True, slots=True)
class PboResult:
    periods: int
    strategies: int
    blocks: int
    splits: int
    pbo: float
    # Share of splits where the in-sample leader did worse than random tickets out of sample.
    leader_loses_to_random: float
    # Mean out-of-sample gain (win rate minus random, percentage points) of the leader.
    leader_mean_oos_gain_pp: float
    # The same for the median strategy out of sample, for comparison.
    median_mean_oos_gain_pp: float
    leader_counts: dict[str, int]


def run_pbo(aligned: AlignedLosses, *, blocks: int = DEFAULT_BLOCKS) -> PboResult:
    """CSCV probability of backtest overfitting for picking the best past strategy."""
    if blocks < 2 or blocks % 2:
        raise ValueError("blocks must be an even number of at least 2")
    periods = len(aligned.draw_ids)
    count = len(aligned.names)
    if count < 2:
        raise ValueError("need at least two strategies")
    if periods < blocks:
        raise ValueError("need at least one draw per block")
    numpy = _numpy()
    gain = -numpy.asarray(aligned.losses, dtype=float)  # periods x strategies
    edges = numpy.linspace(0, periods, blocks + 1).round().astype(int)
    sums = numpy.stack([gain[edges[i] : edges[i + 1]].sum(axis=0) for i in range(blocks)])
    sizes = numpy.diff(edges).astype(float)
    splits = numpy.array(
        [
            [1.0 if b in chosen else 0.0 for b in range(blocks)]
            for chosen in itertools.combinations(range(blocks), blocks // 2)
        ]
    )
    total = sums.sum(axis=0)
    in_sum = splits @ sums
    in_mean = in_sum / (splits @ sizes)[:, None]
    out_mean = (total - in_sum) / ((1.0 - splits) @ sizes)[:, None]
    leader = in_mean.argmax(axis=1)
    rows = numpy.arange(len(splits))
    leader_out = out_mean[rows, leader]
    # Average rank among strategies out of sample (1 = worst), ties shared.
    below = (out_mean < leader_out[:, None]).sum(axis=1)
    equal = (out_mean == leader_out[:, None]).sum(axis=1)
    rank = below + (equal + 1) / 2.0
    omega = rank / (count + 1)
    logit = numpy.log(omega / (1.0 - omega))
    names = aligned.names
    counts: dict[str, int] = {}
    for index in cast(list[int], leader.tolist()):
        counts[names[index]] = counts.get(names[index], 0) + 1
    return PboResult(
        periods=periods,
        strategies=count,
        blocks=blocks,
        splits=len(splits),
        pbo=float((logit <= 0).mean()),
        leader_loses_to_random=float((leader_out < 0).mean()),
        leader_mean_oos_gain_pp=float(leader_out.mean() * 100),
        median_mean_oos_gain_pp=float(numpy.median(out_mean, axis=1).mean() * 100),
        leader_counts=dict(sorted(counts.items(), key=lambda item: (-item[1], item[0]))),
    )


def splits_for(blocks: int) -> int:
    """How many in-sample/out-of-sample splits CSCV uses for ``blocks`` blocks."""
    return math.comb(blocks, blocks // 2)
