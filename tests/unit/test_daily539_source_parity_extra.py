"""Regression checks for independent source-parity 539 successor identities."""

from __future__ import annotations

from lottolab.application.t539_source_parity_registration import (
    t539_source_parity_bindings,
    t539_source_parity_layout_bindings,
)
from lottolab.strategies.adapters import daily539_source_parity_extra as extra
from lottolab.strategies.adapters.powerlotto_wave1 import P638HistoryRow


def test_markov_uses_source_draw_string_order(monkeypatch: object) -> None:
    captured: list[tuple[P638HistoryRow, ...]] = []

    def markov(rows: tuple[P638HistoryRow, ...]) -> tuple[int, ...]:
        captured.append(rows)
        return (1, 2, 3, 4, 5)

    # Pytest supplies its MonkeyPatch fixture; no external state is needed.
    from pytest import MonkeyPatch

    assert isinstance(monkeypatch, MonkeyPatch)
    monkeypatch.setattr(extra.core, "markov_ticket", markov)
    rows = (
        P638HistoryRow(
            draw="99000001", date="2009-01-01", numbers=(1, 2, 3, 4, 5, 6), second_number=1
        ),
        P638HistoryRow(
            draw="100000001", date="2011-01-01", numbers=(7, 8, 9, 10, 11, 12), second_number=1
        ),
    )
    extra.source_markov_ticket(rows)
    assert captured[-1] == tuple(reversed(rows))
    extra.source_markov_ticket(tuple(reversed(rows)))
    assert captured[-1] == tuple(reversed(rows))


def test_all_known_fixes_have_distinct_parent_and_layout_identities() -> None:
    parents = {binding.strategy.strategy_id for binding in t539_source_parity_bindings()}
    layouts = {binding.strategy.strategy_id for binding in t539_source_parity_layout_bindings()}
    expected = {
        "zone_balance_5bet",
        "auto_optimizer_alpha_25bet",
        "tme_optimizer_4bet",
        "dm_dms_2bet",
        "dms_1bet",
        "hpsb_1bet",
        "variant_history_11bet",
        "enhanced_dual_2bet",
        "dms_3bet",
        "gemini_phase2_7bet",
        "gemini_v1_2bet",
        "two_bet_optimizer_2bet",
        "two_bet_optimizer_v2_2bet",
        "two_bet_elite_2bet",
        "two_bet_final_2bet",
        "asm_3bet",
        "cag_3bet",
        "zdp_3bet",
        "diversified_ensemble_v6_3bet",
    }
    expected_parents = {f"t539_biglotto_{name}_sourcefix" for name in expected}
    assert parents == expected_parents
    assert layouts == {f"{name}_layout" for name in expected_parents}
