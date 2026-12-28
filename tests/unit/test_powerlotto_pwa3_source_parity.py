# pyright: reportPrivateUsage=false
"""Freeze bounded source comparisons without relying on a local database."""

from __future__ import annotations

import json
import random
from functools import lru_cache
from pathlib import Path
from typing import Literal, NotRequired, TypedDict, cast

import pytest

from lottolab.application.strategy_source_parity import load_strategy_source_parity
from lottolab.strategies.adapters.powerlotto_wave1 import coerce_p638_history
from lottolab.strategies.adapters.powerlotto_wave3 import WAVE3_STRATEGY_BY_ID
from lottolab.strategies.adapters.powerlotto_wave4 import WAVE4_STRATEGY_BY_ID
from lottolab.strategies.adapters.powerlotto_wave5 import WAVE5_STRATEGY_BY_ID
from lottolab.strategies.adapters.powerlotto_wave6 import WAVE6_STRATEGY_BY_ID

_IDS = (
    "attention_replay_1bet", "cold_hunter_1bet", "core_satellite_12bet", "deviation_2bet",
    "dynamic_frequency_1bet", "echo_2bet", "elite_7bet", "gap_pressure_1bet",
    "gemini_phase2_7bet", "graph_predictor_1bet", "high_prize_trend_7bet",
    "hot_cooccurrence_1bet", "moderate_rank_1bet", "must_hit_top6_1bet",
    "optimized_ensemble_1bet", "p0_echo_2bet", "pure_cold_1bet", "rebound_aware_1bet",
    "short_window_deviation_1bet", "smart_2bet",
)


class Draw(TypedDict):
    draw: str
    date: str
    numbers: list[int]
    special: int


class Record(TypedDict):
    target: str
    tickets: NotRequired[list[list[int]]]
    error: NotRequired[str]


class Comparison(TypedDict):
    verdict: Literal["同票", "設定差異", "移植錯誤", "呼叫矛盾", "無法執行"]
    source: list[Record]
    product: list[Record]
    source_reference: str
    alternative_source: NotRequired[list[Record]]


class Control(TypedDict):
    source: list[Record]
    product: list[Record]
    differences: int


class Fixture(TypedDict):
    seed: int
    cutoff: int
    draws: list[Draw]
    targets: list[str]
    methods: dict[str, Comparison]
    controls: dict[str, Control]
    pending_methods: NotRequired[list[str]]
    pending_controls: NotRequired[list[str]]


@lru_cache(maxsize=1)
def _fixture() -> Fixture:
    location = (
        Path(__file__).resolve().parents[1] / "fixtures" / "powerlotto_pwa3_source_review.json"
    )
    return cast(Fixture, json.loads(location.read_text(encoding="utf-8")))


def test_fixed_sample_is_bounded_and_reproducible() -> None:
    fixture = _fixture()
    draws = fixture["draws"]
    draw_numbers = [int(row["draw"]) for row in draws]
    assert fixture["seed"] == 20261226
    assert fixture["cutoff"] == 114000065
    assert draw_numbers == sorted(set(draw_numbers))
    assert max(draw_numbers) == fixture["cutoff"]
    anchor = draw_numbers.index(104000011)
    assert anchor >= 500
    population = [index for index in range(500, len(draws)) if index != anchor]
    indices = sorted([*random.Random(fixture["seed"]).sample(population, 99), anchor])
    assert fixture["targets"] == [draws[index]["draw"] for index in indices]
    assert len(fixture["targets"]) == 100
    methods = set(fixture["methods"])
    pending_methods = set(fixture.get("pending_methods", []))
    assert methods.isdisjoint(pending_methods)
    assert methods | pending_methods == set(_IDS)
    controls = set(fixture["controls"])
    pending_controls = set(fixture.get("pending_controls", []))
    assert controls.isdisjoint(pending_controls)
    assert controls | pending_controls == {"asm_3bet", "backtest_10bet"}


def test_source_parity_registry_records_all_review_conclusions() -> None:
    fixture = _fixture()
    registry = load_strategy_source_parity()
    strategies = WAVE3_STRATEGY_BY_ID | WAVE4_STRATEGY_BY_ID | WAVE6_STRATEGY_BY_ID
    expected = {
        "同票": "SAME",
        "設定差異": "DIFFERENT",
        "移植錯誤": "DIFFERENT",
        "呼叫矛盾": "UNRESOLVED",
        "無法執行": "UNRESOLVED",
    }
    assert not fixture.get("pending_methods")
    for method, comparison in fixture["methods"].items():
        strategy_id = f"power_biglotto_{method}"
        spec = strategies[strategy_id]
        entry = registry.resolve("POWER_LOTTO", strategy_id, spec.strategy_version)
        assert entry is not None
        assert entry.conclusion == expected[comparison["verdict"]]
        assert entry.compared_periods == 100
        assert entry.blocks_activation is (comparison["verdict"] != "同票")
        assert entry.evidence_path == "tests/fixtures/powerlotto_pwa3_source_review.json"
        if comparison["verdict"] == "同票":
            assert entry.different_periods == 0
        elif comparison["verdict"] == "設定差異":
            assert entry.different_periods == 100
        elif comparison["verdict"] == "移植錯誤":
            assert entry.different_periods is not None and entry.different_periods > 0
        else:
            assert entry.different_periods is None
        if comparison["verdict"] == "無法執行":
            assert "有效票面對照為 0 期" in entry.reason


@pytest.mark.parametrize("method", _IDS)
def test_recorded_source_comparison(method: str) -> None:
    fixture = _fixture()
    if method in fixture.get("pending_methods", []):
        pytest.skip("原始程式的固定 100 期對票仍在執行")
    comparison = fixture["methods"][method]
    targets = fixture["targets"]
    source = comparison["source"]
    product = comparison["product"]
    assert comparison["source_reference"]
    assert [record["target"] for record in source] == targets
    assert [record["target"] for record in product] == targets

    draws = fixture["draws"]
    indices = {row["draw"]: index for index, row in enumerate(draws)}
    history = coerce_p638_history(draws)
    strategies = WAVE3_STRATEGY_BY_ID | WAVE4_STRATEGY_BY_ID | WAVE6_STRATEGY_BY_ID
    spec = strategies[f"power_biglotto_{method}"]
    differing = 0
    source_errors = 0
    for source_record, product_record in zip(source, product, strict=True):
        target = source_record["target"]
        index = indices[target]
        assert all(int(row.draw) < int(target) for row in history[:index])
        actual = [list(ticket) for ticket in spec._predictor(history[:index])]
        assert actual == product_record.get("tickets")
        if "error" in source_record:
            source_errors += 1
        elif source_record.get("tickets") != actual:
            differing += 1

    if comparison["verdict"] == "同票":
        assert source_errors == differing == 0
    elif comparison["verdict"] in ("設定差異", "移植錯誤"):
        assert source_errors == 0
        assert differing > 0
    elif comparison["verdict"] == "呼叫矛盾":
        assert method == "must_hit_top6_1bet"
        assert source_errors == differing == 0
        assert "alternative_source" in comparison
        alternative = comparison["alternative_source"]
        assert [record["target"] for record in alternative] == targets
        for record, six_record in zip(alternative, source, strict=True):
            assert "tickets" in record
            tickets = record["tickets"]
            assert len(tickets) == 1
            assert len(tickets[0]) == 10
            assert "tickets" in six_record
            assert len(six_record["tickets"]) == 1
            assert set(six_record["tickets"][0]).issubset(tickets[0])
    else:
        assert comparison["verdict"] == "無法執行"
        assert source_errors > 0


@pytest.mark.parametrize("method", ("asm_3bet", "backtest_10bet"))
def test_source_comparison_controls(method: str) -> None:
    fixture = _fixture()
    if method in fixture.get("pending_controls", []):
        pytest.skip("原始程式的固定 100 期對照組仍在執行")
    comparison = fixture["controls"][method]
    targets = fixture["targets"]
    assert [record["target"] for record in comparison["source"]] == targets
    assert [record["target"] for record in comparison["product"]] == targets
    draws = fixture["draws"]
    indices = {row["draw"]: index for index, row in enumerate(draws)}
    history = coerce_p638_history(draws)
    strategies = WAVE4_STRATEGY_BY_ID | WAVE5_STRATEGY_BY_ID
    spec = strategies[f"power_biglotto_{method}"]
    different = 0
    for source, product in zip(comparison["source"], comparison["product"], strict=True):
        assert "error" not in source
        assert "tickets" in source
        index = indices[source["target"]]
        actual = [list(ticket) for ticket in spec._predictor(history[:index])]
        assert actual == product.get("tickets")
        different += source.get("tickets") != actual
    assert different == comparison["differences"]
    assert (different > 0) is (method == "asm_3bet")
