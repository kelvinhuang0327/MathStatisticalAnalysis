from __future__ import annotations

import random

import pytest

from lottolab.application.biglotto_structural_variants import structural_variant
from lottolab.application.online_aggregation import hedge
from lottolab.application.spa_stepm import StrategySeries
from lottolab.application.structural_aggregation import (
    Period,
    StrategyPeriods,
    compare,
    compare_by_ticket_count,
    paired_series,
    structural_portfolio,
)
from lottolab.application.t539_structural_variants import t539_structural_variant


def _draws(count: int) -> list[str]:
    return [f"{i:04d}" for i in range(count)]


def test_hedge_reports_the_exact_gain_of_its_weights() -> None:
    draws = _draws(4)
    a = StrategySeries("a", 1, 0.1, dict.fromkeys(draws, False))
    b = StrategySeries("b", 1, 0.1, dict.fromkeys(draws, False))
    # Equal records keep the weights at one half each: exact gain = 0.25 - 0.1.
    result = hedge([a, b], exact=[dict.fromkeys(draws, 0.2), dict.fromkeys(draws, 0.3)])
    assert result.exact_gain_pp == pytest.approx(15.0)
    assert result.draws == tuple(draws)
    assert result.draw_gains == pytest.approx([-0.1] * 4)
    assert hedge([a, b]).exact_gain_pp is None
    with pytest.raises(ValueError):
        hedge([a, b], exact=[dict.fromkeys(draws, 0.2)])
    with pytest.raises(ValueError):
        hedge([a, b], exact=[dict.fromkeys(draws, 0.2), {"0000": 0.3}])


@pytest.mark.parametrize("ticket_count", [1, 2, 4])
def test_structural_portfolio_matches_the_official_variants(ticket_count: int) -> None:
    rng = random.Random(ticket_count)
    big = [sorted(rng.sample(range(1, 50), 6)) for _ in range(ticket_count)]
    tickets, original, structural = structural_portfolio("BIG_LOTTO", big)
    variant = structural_variant("s", big)
    assert (tickets, original, structural) == (
        variant.tickets,
        variant.original_probability,
        variant.structural_probability,
    )
    t539 = [sorted(rng.sample(range(1, 40), 5)) for _ in range(ticket_count)]
    tickets, original, structural = structural_portfolio("DAILY_539", t539)
    other = t539_structural_variant("s", t539)
    assert tickets == other.tickets and structural == other.structural_probability
    assert structural >= original


def _strategy(name: str, lottery: str, draws: int, ticket_count: int, seed: int) -> StrategyPeriods:
    pool, size = (49, 6) if lottery == "BIG_LOTTO" else (39, 5)
    rng = random.Random(seed)
    periods: list[Period] = []
    for number in range(draws):
        draw = random.Random(10_000 + number).sample(range(1, pool + 1), size + 1)
        special = draw[size] if lottery == "BIG_LOTTO" else None
        # Overlapping tickets: share three numbers, so the layout has room to help.
        core = rng.sample(range(1, pool + 1), 3)
        rest = [n for n in range(1, pool + 1) if n not in core]
        tickets = tuple(
            tuple(sorted(core + rng.sample(rest, size - 3))) for _ in range(ticket_count)
        )
        periods.append(Period(f"{number:04d}", tickets, tuple(sorted(draw[:size])), special))
    return StrategyPeriods(name, ticket_count, tuple(periods))


@pytest.mark.parametrize("lottery", ["BIG_LOTTO", "DAILY_539"])
def test_structural_hedge_is_never_worse_in_exact_gain(lottery: str) -> None:
    items = [_strategy(f"s{k}", lottery, 60, 3, k) for k in range(3)]
    items.append(_strategy("short", lottery, 10, 3, 9))
    items.append(_strategy("alone", lottery, 60, 2, 8))
    results, skipped = compare_by_ticket_count(lottery, items)
    (result,) = results
    assert result.ticket_count == 3 and result.strategies == 3 and result.periods == 60
    assert result.original.draws == result.structural.draws
    assert result.structural_ok and result.exact_difference_pp > 0
    assert {name for name, _ in skipped} == {"short", "alone"}
    assert result.structural.final_top[0][0].endswith("_layout")
    differences = [
        s - o for o, s in zip(result.original.draw_gains, result.structural.draw_gains, strict=True)
    ]
    assert result.paired_gain_pp == pytest.approx(sum(differences) / len(differences) * 100)


def test_compare_shares_one_learning_rate_and_refuses_bad_input() -> None:
    pairs = [
        paired_series("DAILY_539", _strategy(f"s{k}", "DAILY_539", 30, 2, k)) for k in range(2)
    ]
    assert all(not isinstance(pair, str) for pair in pairs)
    result = compare([pair for pair in pairs if not isinstance(pair, str)], learning_rate=0.5)
    assert result.original.learning_rate == result.structural.learning_rate == 0.5
    with pytest.raises(ValueError):
        compare_by_ticket_count("POWER_LOTTO", [])
    with pytest.raises(ValueError):
        compare_by_ticket_count("DAILY_539", [], coverage=0.0)
    assert paired_series("DAILY_539", StrategyPeriods("empty", 2, ())) == "沒有可評分的期"
