"""Regression checks for source-engine history ordering."""

from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.powerlotto_biglotto_core import markov_ticket
from lottolab.strategies.adapters.powerlotto_source_v1 import (
    source_engine_history,
    source_markov_ticket,
)
from lottolab.strategies.adapters.powerlotto_wave1 import P638HistoryRow


def _row(draw: str, date: str, numbers: tuple[int, ...]) -> P638HistoryRow:
    return P638HistoryRow(draw=draw, date=date, numbers=numbers, second_number=1)


def test_source_order_preserves_string_comparison_across_identifier_lengths() -> None:
    old = _row("99000032", "2010-04-22", (1, 2, 3, 4, 5, 6))
    new = _row("104000010", "2015-02-02", (7, 8, 9, 10, 11, 12))

    assert source_engine_history((old, new)) == (new, old)
    assert source_markov_ticket((old, new)) == markov_ticket((new, old))


def test_source_order_handles_descending_equal_and_short_histories() -> None:
    old = _row("114000001", "2025-01-02", (1, 2, 3, 4, 5, 6))
    new = _row("114000002", "2025-01-06", (7, 8, 9, 10, 11, 12))

    assert source_engine_history((new, old)) == (old, new)
    assert source_engine_history((old, new)) == (old, new)
    assert source_engine_history((old, old)) == (old, old)
    assert source_engine_history((old,)) == (old,)
    assert source_engine_history(()) == ()


def test_tme_source_spec_corrects_markov_and_preserves_other_tickets() -> None:
    from lottolab.strategies.adapters.powerlotto_source_v1 import TME_OPTIMIZER_SOURCE_V1
    from lottolab.strategies.adapters.powerlotto_wave4 import WAVE4_STRATEGY_BY_ID

    history = tuple(
        _row(
            str(99000032 + index) if index < 35 else str(104000001 + index - 35),
            "2010-01-01" if index < 35 else "2015-01-01",
            tuple(sorted(((index + 5 * offset) % 38) + 1 for offset in range(6))),
        )
        for index in range(70)
    )
    original = WAVE4_STRATEGY_BY_ID["power_biglotto_tme_optimizer_4bet"]
    before = original.predict_tickets(history, LotteryType.POWER_LOTTO)
    after = TME_OPTIMIZER_SOURCE_V1.predict_tickets(history, LotteryType.POWER_LOTTO)

    assert TME_OPTIMIZER_SOURCE_V1.strategy_id == original.strategy_id + "__source_v1"
    assert (after[0], after[1], after[3]) == (before[0], before[1], before[3])
    assert after[2][0] == source_markov_ticket(history)
    assert len(after) == 4


def test_source_zone_balance_uses_three_zones_for_38_number_pool() -> None:
    from lottolab.strategies.adapters.powerlotto_source_v1 import source_zone_balance_ticket

    history = tuple(
        _row(
            str(99000032 + index) if index < 35 else str(104000001 + index - 35),
            "2010-01-01" if index < 35 else "2015-01-01",
            tuple(sorted(((index + 5 * offset) % 38) + 1 for offset in range(6))),
        )
        for index in range(70)
    )

    # Fixture from the donor's original zone_balance_predict at 1..38.
    assert source_zone_balance_ticket(history) == (24, 26, 27, 28, 29, 30)


def test_variant_source_spec_preserves_tickets_and_corrects_zone() -> None:
    from lottolab.strategies.adapters.powerlotto_source_v1 import (
        VARIANT_HISTORY_SOURCE_V1,
        source_zone_balance_ticket,
    )
    from lottolab.strategies.adapters.powerlotto_wave4 import WAVE4_STRATEGY_BY_ID

    history = tuple(
        _row(
            str(99000032 + index) if index < 35 else str(104000001 + index - 35),
            "2010-01-01" if index < 35 else "2015-01-01",
            tuple(sorted(((index + 5 * offset) % 38) + 1 for offset in range(6))),
        )
        for index in range(70)
    )
    original = WAVE4_STRATEGY_BY_ID["power_biglotto_variant_history_11bet"]
    before = original.predict_tickets(history, LotteryType.POWER_LOTTO)
    after = VARIANT_HISTORY_SOURCE_V1.predict_tickets(history, LotteryType.POWER_LOTTO)

    assert VARIANT_HISTORY_SOURCE_V1.strategy_id == original.strategy_id + "__source_v1"
    assert after[:10] == before[:10]
    assert after[10][0] == source_zone_balance_ticket(history[-100:])


def test_enhanced_dual_source_spec_preserves_complete_ticket_boundary() -> None:
    from lottolab.strategies.adapters.powerlotto_source_v1 import ENHANCED_DUAL_SOURCE_V1
    from lottolab.strategies.adapters.powerlotto_wave5 import WAVE5_STRATEGY_BY_ID

    history = tuple(
        _row(
            f"114{index + 1:06d}",
            f"2025-{index // 28 + 1:02d}-{index % 28 + 1:02d}",
            tuple(sorted(((index + 5 * offset) % 38) + 1 for offset in range(6))),
        )
        for index in range(120)
    )
    original = WAVE5_STRATEGY_BY_ID["power_biglotto_enhanced_dual_2bet"]
    after = ENHANCED_DUAL_SOURCE_V1.predict_tickets(history, LotteryType.POWER_LOTTO)

    assert ENHANCED_DUAL_SOURCE_V1.strategy_id == original.strategy_id + "__source_v1"
    assert len(after) == 2
    assert all(len(first) == 6 and 1 <= second <= 8 for first, second in after)


def test_zone_balance_five_source_spec_preserves_native_ticket_order() -> None:
    from lottolab.strategies.adapters.powerlotto_source_v1 import ZONE_BALANCE_FIVE_SOURCE_V1
    from lottolab.strategies.adapters.powerlotto_wave3 import WAVE3_STRATEGY_BY_ID

    history = tuple(
        _row(
            f"114{index + 1:06d}",
            f"2025-{index // 28 + 1:02d}-{index % 28 + 1:02d}",
            tuple(sorted(((index + 5 * offset) % 38) + 1 for offset in range(6))),
        )
        for index in range(150)
    )
    original = WAVE3_STRATEGY_BY_ID["power_biglotto_zone_balance_5bet"]
    after = ZONE_BALANCE_FIVE_SOURCE_V1.predict_tickets(history, LotteryType.POWER_LOTTO)

    assert ZONE_BALANCE_FIVE_SOURCE_V1.strategy_id == original.strategy_id + "__source_v1"
    assert len(after) == 5
    assert after[0] == after[4]
    assert all(len(first) == 6 and 1 <= second <= 8 for first, second in after)


def test_asm_source_spec_retains_three_valid_power_tickets() -> None:
    from lottolab.strategies.adapters.powerlotto_source_v1 import ASM_SOURCE_V1
    from lottolab.strategies.adapters.powerlotto_wave5 import WAVE5_STRATEGY_BY_ID

    history = tuple(
        _row(
            f"114{index + 1:06d}",
            f"2025-{index // 28 + 1:02d}-{index % 28 + 1:02d}",
            tuple(sorted(((index + 5 * offset) % 38) + 1 for offset in range(6))),
        )
        for index in range(150)
    )
    original = WAVE5_STRATEGY_BY_ID["power_biglotto_asm_3bet"]
    after = ASM_SOURCE_V1.predict_tickets(history, LotteryType.POWER_LOTTO)

    assert ASM_SOURCE_V1.strategy_id == original.strategy_id + "__source_v1"
    assert len(after) == 3
    assert all(len(first) == 6 and 1 <= second <= 8 for first, second in after)


def test_two_bet_source_specs_preserve_complete_ticket_boundaries() -> None:
    from lottolab.strategies.adapters.powerlotto_source_v1 import (
        GEMINI_V1_SOURCE_V1,
        TWO_BET_ELITE_SOURCE_V1,
        TWO_BET_OPTIMIZER_SOURCE_V1,
        TWO_BET_OPTIMIZER_V2_SOURCE_V1,
    )
    from lottolab.strategies.adapters.powerlotto_wave4 import WAVE4_STRATEGY_BY_ID

    history = tuple(
        _row(
            f"114{index + 1:06d}",
            f"2025-{index // 28 + 1:02d}-{index % 28 + 1:02d}",
            tuple(sorted(((index + 5 * offset) % 38) + 1 for offset in range(6))),
        )
        for index in range(150)
    )
    for spec, original_id in (
        (GEMINI_V1_SOURCE_V1, "power_biglotto_gemini_v1_2bet"),
        (TWO_BET_ELITE_SOURCE_V1, "power_biglotto_two_bet_elite_2bet"),
        (TWO_BET_OPTIMIZER_SOURCE_V1, "power_biglotto_two_bet_optimizer_2bet"),
        (TWO_BET_OPTIMIZER_V2_SOURCE_V1, "power_biglotto_two_bet_optimizer_v2_2bet"),
    ):
        original = WAVE4_STRATEGY_BY_ID[original_id]
        after = spec.predict_tickets(history, LotteryType.POWER_LOTTO)
        assert spec.strategy_id == original.strategy_id + "__source_v1"
        assert len(after) == 2
        assert all(len(first) == 6 and 1 <= second <= 8 for first, second in after)


def test_cag_source_spec_retains_three_valid_power_tickets() -> None:
    from lottolab.strategies.adapters.powerlotto_source_v1 import CAG_SOURCE_V1
    from lottolab.strategies.adapters.powerlotto_wave5 import WAVE5_STRATEGY_BY_ID

    history = tuple(
        _row(
            f"114{index + 1:06d}",
            f"2025-{index // 28 + 1:02d}-{index % 28 + 1:02d}",
            tuple(sorted(((index + 5 * offset) % 38) + 1 for offset in range(6))),
        )
        for index in range(150)
    )
    original = WAVE5_STRATEGY_BY_ID["power_biglotto_cag_3bet"]
    after = CAG_SOURCE_V1.predict_tickets(history, LotteryType.POWER_LOTTO)

    assert CAG_SOURCE_V1.strategy_id == original.strategy_id + "__source_v1"
    assert len(after) == 3
    assert all(len(first) == 6 and 1 <= second <= 8 for first, second in after)


def test_dms_and_hpsb_source_specs_return_complete_power_tickets() -> None:
    from lottolab.strategies.adapters.powerlotto_source_v1 import DMS_SOURCE_V1, HPSB_SOURCE_V1
    from lottolab.strategies.adapters.powerlotto_wave5 import WAVE5_STRATEGY_BY_ID

    history = tuple(
        _row(
            f"114{index + 1:06d}",
            f"2025-{index // 28 + 1:02d}-{index % 28 + 1:02d}",
            tuple(sorted(((index + 5 * offset) % 38) + 1 for offset in range(6))),
        )
        for index in range(150)
    )
    for spec, original_id, count in (
        (DMS_SOURCE_V1, "power_biglotto_dms_3bet", 3),
        (HPSB_SOURCE_V1, "power_biglotto_hpsb_1bet", 1),
    ):
        original = WAVE5_STRATEGY_BY_ID[original_id]
        after = spec.predict_tickets(history, LotteryType.POWER_LOTTO)
        assert spec.strategy_id == original.strategy_id + "__source_v1"
        assert len(after) == count
        assert all(len(first) == 6 and 1 <= second <= 8 for first, second in after)


def test_auto_optimizer_source_spec_returns_25_complete_tickets() -> None:
    from lottolab.strategies.adapters.powerlotto_source_v1 import AUTO_OPTIMIZER_SOURCE_V1
    from lottolab.strategies.adapters.powerlotto_wave4 import WAVE4_STRATEGY_BY_ID

    history = tuple(
        _row(
            f"114{index + 1:06d}",
            f"2025-{index // 28 + 1:02d}-{index % 28 + 1:02d}",
            tuple(sorted(((index + 5 * offset) % 38) + 1 for offset in range(6))),
        )
        for index in range(150)
    )
    original = WAVE4_STRATEGY_BY_ID["power_biglotto_auto_optimizer_alpha_25bet"]
    after = AUTO_OPTIMIZER_SOURCE_V1.predict_tickets(history, LotteryType.POWER_LOTTO)

    assert AUTO_OPTIMIZER_SOURCE_V1.strategy_id == original.strategy_id + "__source_v1"
    assert len(after) == 25
    assert all(len(first) == 6 and 1 <= second <= 8 for first, second in after)


def test_zdp_source_spec_returns_complete_power_tickets() -> None:
    from lottolab.strategies.adapters.powerlotto_source_v1 import ZDP_SOURCE_V1
    from lottolab.strategies.adapters.powerlotto_wave5 import WAVE5_STRATEGY_BY_ID

    history = tuple(
        _row(
            f"114{index + 1:06d}",
            f"2025-{index // 28 + 1:02d}-{index % 28 + 1:02d}",
            tuple(sorted(((index + 5 * offset) % 38) + 1 for offset in range(6))),
        )
        for index in range(150)
    )
    original = WAVE5_STRATEGY_BY_ID["power_biglotto_zdp_3bet"]
    after = ZDP_SOURCE_V1.predict_tickets(history, LotteryType.POWER_LOTTO)

    assert ZDP_SOURCE_V1.strategy_id == original.strategy_id + "__source_v1"
    assert len(after) == 3
    assert all(len(first) == 6 and 1 <= second <= 8 for first, second in after)


def test_batch15_source_specs_keep_power_ticket_boundaries() -> None:
    from lottolab.strategies.adapters.powerlotto_source_v1 import (
        DM_DMS_SOURCE_V1,
        DMS_SOLO_SOURCE_V1,
    )
    from lottolab.strategies.adapters.powerlotto_wave6 import WAVE6_STRATEGY_BY_ID

    history = tuple(
        _row(
            f"114{index + 1:06d}",
            f"2025-{index // 28 + 1:02d}-{index % 28 + 1:02d}",
            tuple(sorted(((index + 5 * offset) % 38) + 1 for offset in range(6))),
        )
        for index in range(150)
    )
    for spec, original_id, count in (
        (DM_DMS_SOURCE_V1, "power_biglotto_dm_dms_2bet", 2),
        (DMS_SOLO_SOURCE_V1, "power_biglotto_dms_1bet", 1),
    ):
        original = WAVE6_STRATEGY_BY_ID[original_id]
        after = spec.predict_tickets(history, LotteryType.POWER_LOTTO)
        assert spec.strategy_id == original.strategy_id + "__source_v1"
        assert len(after) == count
        assert all(len(first) == 6 and 1 <= second <= 8 for first, second in after)
