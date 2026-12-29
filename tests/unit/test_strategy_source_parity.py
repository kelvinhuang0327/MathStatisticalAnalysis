from __future__ import annotations

import json
from pathlib import Path

import pytest

from lottolab.application.strategy_source_parity import (
    StrategySourceParityError,
    load_strategy_source_parity,
)


def _entry(**overrides: object) -> dict[str, object]:
    entry: dict[str, object] = {
        "lottery_type": "POWER_LOTTO",
        "strategy_id": "ported_strategy",
        "strategy_version": "v1",
        "conclusion": "DIFFERENT",
        "compared_periods": 40,
        "different_periods": 3,
        "reason": "候選排序與原始程式不同",
        "evidence_path": ".task-data/_scratch/parity/report.csv",
        "repaired_strategy_id": "ported_strategy__source_v1",
    }
    entry.update(overrides)
    return entry


def _write_registry(path: Path, entries: list[dict[str, object]]) -> None:
    path.write_text(
        json.dumps({"schema_version": 1, "entries": entries}, ensure_ascii=False),
        encoding="utf-8",
    )


def test_loader_returns_exact_key_and_treats_absent_as_unchecked(tmp_path: Path) -> None:
    path = tmp_path / "strategy_source_parity.json"
    _write_registry(path, [_entry()])

    registry = load_strategy_source_parity(path)

    assert registry.resolve("POWER_LOTTO", "ported_strategy", "v1") is not None
    assert registry.resolve("POWER_LOTTO", "ported_strategy", "v2") is None
    assert registry.resolve("BIG_LOTTO", "ported_strategy", "v1") is None


def test_different_count_can_be_unreported_without_downgrading_known_mismatch(
    tmp_path: Path,
) -> None:
    path = tmp_path / "strategy_source_parity.json"
    _write_registry(path, [_entry(different_periods=None)])

    entry = load_strategy_source_parity(path).resolve("POWER_LOTTO", "ported_strategy", "v1")

    assert entry is not None
    assert entry.conclusion == "DIFFERENT"
    assert entry.different_periods is None


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (None, "FILE_MISSING"),
        ("{broken", "INVALID_JSON"),
        (
            json.dumps({"schema_version": 1, "entries": [_entry(conclusion="UNKNOWN")]}),
            "UNKNOWN_CONCLUSION",
        ),
        (json.dumps({"schema_version": True, "entries": []}), "INVALID_SCHEMA"),
        (
            json.dumps({"schema_version": 1, "entries": [_entry(), _entry()]}),
            "DUPLICATE_STRATEGY_VERSION",
        ),
    ],
)
def test_invalid_registry_fails_closed(
    tmp_path: Path, content: str | None, reason: str
) -> None:
    path = tmp_path / "strategy_source_parity.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")

    with pytest.raises(StrategySourceParityError) as error:
        load_strategy_source_parity(path)

    assert error.value.reason_code == reason


def test_duplicate_json_field_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "strategy_source_parity.json"
    path.write_text(
        '{"schema_version":1,"entries":[],"entries":[]}', encoding="utf-8"
    )

    with pytest.raises(StrategySourceParityError) as error:
        load_strategy_source_parity(path)

    assert error.value.reason_code == "DUPLICATE_JSON_KEY"


def test_layout_entry_can_record_its_parent(tmp_path: Path) -> None:
    path = tmp_path / "strategy_source_parity.json"
    _write_registry(
        path,
        [
            _entry(),
            _entry(
                strategy_id="ported_strategy_layout",
                strategy_version="v1+layout_v1",
                inherited_from_strategy_id="ported_strategy",
            )
        ],
    )

    entry = load_strategy_source_parity(path).resolve(
        "POWER_LOTTO", "ported_strategy_layout", "v1+layout_v1"
    )

    assert entry is not None
    assert entry.inherited_from_strategy_id == "ported_strategy"
    assert entry.blocks_activation


def test_layout_entry_requires_matching_parent(tmp_path: Path) -> None:
    path = tmp_path / "strategy_source_parity.json"
    _write_registry(
        path,
        [
            _entry(
                strategy_id="ported_strategy_layout",
                strategy_version="v1+layout_v1",
                inherited_from_strategy_id="missing_parent",
            )
        ],
    )

    with pytest.raises(StrategySourceParityError) as error:
        load_strategy_source_parity(path)

    assert error.value.reason_code == "LAYOUT_PARENT_MISSING"


def test_pwl1_power_13_have_one_final_source_disposition_each() -> None:
    expected = {
        "power_biglotto_backtest_10bet": "SAME",
        "power_biglotto_five_me_5bet": "SAME",
        "power_biglotto_tme_3bet": "SAME",
        "power_biglotto_exhaustive_audit_3bet": "SAME",
        "power_biglotto_random_core_satellite_3bet": "SAME",
        "power_biglotto_random_zone_split_3bet": "SAME",
        "power_biglotto_zone_split_3bet": "SAME",
        "power_biglotto_core_satellite_12bet": "DIFFERENT",
        "power_biglotto_high_prize_trend_7bet": "DIFFERENT",
        "power_biglotto_attention_replay_1bet": "UNRESOLVED",
        "power_biglotto_must_hit_top6_1bet": "UNRESOLVED",
        "power_biglotto_two_bet_final_2bet": "UNRESOLVED",
        "power_biglotto_two_bet_final_2bet_layout": "UNRESOLVED",
    }
    registry = load_strategy_source_parity()
    entries = [
        entry
        for entry in registry.entries.values()
        if entry.lottery_type == "POWER_LOTTO" and entry.strategy_id in expected
    ]

    assert len(entries) == len(expected) == 13
    assert {entry.strategy_id for entry in entries} == set(expected)
    for entry in entries:
        assert entry.conclusion == expected[entry.strategy_id]
        assert entry.compared_periods == 100
        if entry.conclusion == "SAME":
            assert entry.different_periods == 0
            assert not entry.blocks_activation
        elif entry.conclusion == "DIFFERENT":
            assert entry.different_periods == 100
            assert entry.blocks_activation
        else:
            assert entry.different_periods is None
            assert entry.blocks_activation
        assert entry.reason.strip()
        assert "待確認" not in entry.reason
        assert entry.evidence_path.strip()

    layout = next(
        entry
        for entry in entries
        if entry.strategy_id == "power_biglotto_two_bet_final_2bet_layout"
    )
    assert layout.inherited_from_strategy_id == "power_biglotto_two_bet_final_2bet"


def test_spr2_daily539_and_power_lotto_entries_are_valid_and_consistent() -> None:
    registry = load_strategy_source_parity()
    expected_539 = {
        "acb_single_539": "SAME",
        "markov_1bet_539": "TIE_ONLY",
        "daily539_markov_cold": "TIE_ONLY",
        "daily539_f4cold_5bet": "SAME",
        "t539_biglotto_mwsc_3bet": "DIFFERENT",
        "t539_biglotto_core_satellite_12bet": "DIFFERENT",
        "t539_biglotto_high_prize_trend_7bet": "DIFFERENT",
        "t539_biglotto_must_hit_top6_1bet": "UNRESOLVED",
        "t539_biglotto_attention_replay_1bet": "UNRESOLVED",
    }
    expected_power = {
        "cold_complement_2bet": "SAME",
        "fourier30_markov30_2bet": "SAME",
        "zonal_entropy_2bet": "SAME",
        "power_c01_recency_decay_1bet": "SAME",
        "power_c07_borda_ensemble_1bet": "SAME",
        "power_apriori_ext_4bet__warmup_successor_v1": "SAME",
        "power_momentum_2bet": "DIFFERENT",
        "power_lead_lag_2bet": "DIFFERENT",
        "lag_reversion_2bet": "DIFFERENT",
        "power_apriori_2bet": "DIFFERENT",
        "power_fourier_rhythm_2bet": "DIFFERENT",
        "power_orthogonal_5bet": "DIFFERENT",
        "power_biglotto_mwsc_3bet": "DIFFERENT",
        "power_biglotto_diversified_ensemble_v6_3bet": "UNRESOLVED",
    }
    by_ls = {(e.lottery_type, e.strategy_id): e for e in registry.entries.values()}
    for sid, conclusion in expected_539.items():
        entry = by_ls[("DAILY_539", sid)]
        assert entry.conclusion == conclusion
    for sid, conclusion in expected_power.items():
        entry = by_ls[("POWER_LOTTO", sid)]
        assert entry.conclusion == conclusion
    for entry in registry.entries.values():
        if entry.inherited_from_strategy_id is not None:
            parent = by_ls[(entry.lottery_type, entry.inherited_from_strategy_id)]
            assert entry.conclusion == parent.conclusion




def test_no_original_entry_and_layout_inheritance(tmp_path: Path) -> None:
    path = tmp_path / "strategy_source_parity.json"
    _write_registry(
        path,
        [
            _entry(
                lottery_type="BIG_LOTTO",
                strategy_id="research_native_strategy",
                conclusion="NO_ORIGINAL",
                compared_periods=0,
                different_periods=None,
                repaired_strategy_id=None,
            ),
            _entry(
                lottery_type="BIG_LOTTO",
                strategy_id="research_native_strategy_layout",
                strategy_version="v1+layout_v1",
                conclusion="NO_ORIGINAL",
                compared_periods=0,
                different_periods=None,
                repaired_strategy_id=None,
                inherited_from_strategy_id="research_native_strategy",
            ),
        ],
    )

    registry = load_strategy_source_parity(path)
    parent = registry.resolve("BIG_LOTTO", "research_native_strategy", "v1")
    layout = registry.resolve("BIG_LOTTO", "research_native_strategy_layout", "v1+layout_v1")

    assert parent is not None
    assert parent.conclusion == "NO_ORIGINAL"
    assert parent.compared_periods == 0
    assert parent.different_periods is None
    assert not parent.blocks_activation
    assert layout is not None
    assert layout.conclusion == "NO_ORIGINAL"
    assert layout.inherited_from_strategy_id == "research_native_strategy"
    assert not layout.blocks_activation


@pytest.mark.parametrize(
    ("compared_periods", "different_periods"),
    [(1, None), (0, 0), (10, 0)],
)
def test_no_original_rejects_nonzero_or_known_different_periods(
    tmp_path: Path, compared_periods: int, different_periods: int | None
) -> None:
    path = tmp_path / "strategy_source_parity.json"
    _write_registry(
        path,
        [
            _entry(
                lottery_type="BIG_LOTTO",
                strategy_id="research_native_strategy",
                conclusion="NO_ORIGINAL",
                compared_periods=compared_periods,
                different_periods=different_periods,
                repaired_strategy_id=None,
            )
        ],
    )

    with pytest.raises(StrategySourceParityError) as error:
        load_strategy_source_parity(path)

    assert error.value.reason_code == "INVALID_PERIOD_COUNTS"
