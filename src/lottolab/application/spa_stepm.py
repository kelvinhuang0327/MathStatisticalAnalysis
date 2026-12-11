"""Hansen's SPA test and Romano-Wolf StepM over every strategy (plan task N8).

Testing a hundred strategies one by one finds "winners" by luck. SPA asks one
question of the whole family: does *any* strategy beat random tickets once the
search over all of them is accounted for? StepM then names the strategies that
survive with family-wise error control.

Each strategy's per-period loss is ``p_random(K) - win_t``: the exact
any-prize probability of ``K`` independent random tickets minus whether its
``K`` tickets won (0 or 1). The benchmark (random tickets) has loss 0, so a
negative mean loss means beating random. Losses are aligned on the draws that
every included strategy has, so the bootstrap keeps the cross-strategy
dependence of a shared draw. Both tests come from the ``arch`` package
(stationary bootstrap, studentized), loaded only when a test runs.
"""

from __future__ import annotations

import importlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, cast

DEFAULT_REPS: Final = 2000
DEFAULT_SIZE: Final = 0.05
DEFAULT_COVERAGE: Final = 0.8
DEFAULT_SEED: Final = 20261211


@dataclass(frozen=True, slots=True)
class StrategySeries:
    """One strategy's win (True/False) per target draw and its random baseline."""

    name: str
    ticket_count: int
    random_probability: float
    wins: Mapping[str, bool]


@dataclass(frozen=True, slots=True)
class AlignedLosses:
    draw_ids: tuple[str, ...]
    names: tuple[str, ...]
    losses: tuple[tuple[float, ...], ...]  # one row per draw, one column per strategy
    skipped: tuple[tuple[str, str], ...]


def align(series: Sequence[StrategySeries], coverage: float = DEFAULT_COVERAGE) -> AlignedLosses:
    """Losses on the draws shared by every strategy holding enough periods.

    Strategies with fewer than ``coverage`` times the longest history are left
    out (and reported) so that one short run does not shrink the common draws.
    """
    if not 0.0 < coverage <= 1.0:
        raise ValueError("coverage must be in (0, 1]")
    if not series:
        return AlignedLosses((), (), (), ())
    longest = max(len(item.wins) for item in series)
    included = [item for item in series if len(item.wins) >= coverage * longest]
    skipped = tuple(
        (item.name, f"只有 {len(item.wins)} 期,少於最長 {longest} 期的 {coverage:.0%}")
        for item in series
        if item not in included
    )
    common = set(included[0].wins)
    for item in included[1:]:
        common &= set(item.wins)
    draw_ids = tuple(sorted(common))
    # A strategy whose result never changes on the shared draws has no variance
    # to studentize; leave it out and say so.
    varying = [item for item in included if len({item.wins[draw] for draw in draw_ids}) > 1]
    skipped += tuple(
        (item.name, "共同期數內結果沒有變化(全中或全不中)")
        for item in included
        if item not in varying
    )
    losses = tuple(
        tuple(item.random_probability - float(item.wins[draw]) for item in varying)
        for draw in draw_ids
    )
    return AlignedLosses(draw_ids, tuple(item.name for item in varying), losses, skipped)


@dataclass(frozen=True, slots=True)
class SpaStepMResult:
    periods: int
    strategies: int
    spa_p_lower: float
    spa_p_consistent: float
    spa_p_upper: float
    superior: tuple[str, ...]
    reps: int
    block_size: int | None
    size: float
    mean_loss: Mapping[str, float]

    @property
    def any_beats_random(self) -> bool:
        return self.spa_p_consistent < self.size


def _arch_bootstrap() -> Any:
    return cast(Any, importlib.import_module("arch.bootstrap"))


def run_spa_stepm(
    aligned: AlignedLosses,
    *,
    reps: int = DEFAULT_REPS,
    size: float = DEFAULT_SIZE,
    block_size: int | None = None,
    seed: int = DEFAULT_SEED,
) -> SpaStepMResult:
    """SPA p-values against random tickets and the StepM survivors."""
    if len(aligned.draw_ids) < 2 or not aligned.names:
        raise ValueError("need at least two shared draws and one strategy")
    numpy = cast(Any, importlib.import_module("numpy"))
    pandas = cast(Any, importlib.import_module("pandas"))
    bootstrap = _arch_bootstrap()
    models = pandas.DataFrame(list(aligned.losses), columns=list(aligned.names))
    benchmark = numpy.zeros(len(aligned.draw_ids))
    options: dict[str, Any] = {
        "block_size": block_size,
        "reps": reps,
        "bootstrap": "stationary",
        "studentize": True,
        "seed": seed,
    }
    spa = bootstrap.SPA(benchmark, models, **options)
    spa.compute()
    pvalues = spa.pvalues
    stepm = bootstrap.StepM(benchmark, models, size=size, **options)
    stepm.compute()
    superior = tuple(sorted(str(name) for name in stepm.superior_models))
    mean_loss = {
        name: sum(row[index] for row in aligned.losses) / len(aligned.losses)
        for index, name in enumerate(aligned.names)
    }
    return SpaStepMResult(
        periods=len(aligned.draw_ids),
        strategies=len(aligned.names),
        spa_p_lower=float(pvalues["lower"]),
        spa_p_consistent=float(pvalues["consistent"]),
        spa_p_upper=float(pvalues["upper"]),
        superior=superior,
        reps=reps,
        block_size=block_size,
        size=size,
        mean_loss=mean_loss,
    )
