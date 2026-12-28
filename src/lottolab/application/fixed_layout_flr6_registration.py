"""Immutable Big Lotto references from the R4 layouts at 3b15b822.

These portfolios replay fixed tickets, independently of the draw history.
Keep the tickets local so later search results cannot alter a replay.
"""

from __future__ import annotations

import hashlib
import json
from fractions import Fraction
from pathlib import Path
from typing import cast

from lottolab.application.fixed_layout_reference_registration import (
    FixedLayoutReferenceImplementation,
    FixedLayoutReferenceSpec,
)
from lottolab.application.historical_replay_adapters import (
    NativeReplayStrategyImplementation,
    ReplayStrategyBinding,
    binding_from_implementation,
)
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayBehavior
from lottolab.research.b649_official_any_prize_exact import independent_random_official_any_prize


def _reference(
    count: int, probability: Fraction, digest: str, tickets: tuple[tuple[int, ...], ...]
) -> FixedLayoutReferenceSpec:
    return FixedLayoutReferenceSpec(
        lottery_type=LotteryType.BIG_LOTTO,
        strategy_id=f"research_biglotto_fixed_best_known_layout_k{count}_flr6",
        strategy_name=f"大樂透 固定排法參考 FLR6 K{count}、非預測、已知最佳但未證明",
        strategy_version="FIXED_BEST_KNOWN_LAYOUT_FLR6",
        ticket_count=count,
        tickets=tickets,
        tickets_sha256=digest,
        exact_probability=probability,
        random_probability=independent_random_official_any_prize(count),
    )


FIXED_LAYOUT_FLR6_SPECS = (
    _reference(
        25,
        Fraction("1885321/3067878"),
        "7671cfc229ab5e93b4ff807142d979e2fd78226f3a0735d399d1f65d8fb2c251",
        (
            (1, 4, 12, 25, 28, 45),
            (1, 6, 11, 26, 42, 47),
            (1, 14, 20, 22, 27, 34),
            (2, 11, 31, 38, 45, 48),
            (2, 12, 14, 24, 36, 47),
            (2, 26, 27, 28, 32, 41),
            (3, 5, 7, 15, 18, 39),
            (3, 6, 9, 16, 23, 33),
            (3, 8, 24, 35, 37, 49),
            (4, 11, 13, 17, 27, 36),
            (4, 20, 41, 43, 47, 48),
            (5, 16, 21, 40, 44, 49),
            (5, 23, 29, 35, 46, 48),
            (6, 15, 19, 29, 37, 40),
            (7, 8, 21, 29, 33, 34),
            (7, 12, 17, 22, 38, 41),
            (8, 10, 15, 16, 30, 46),
            (9, 10, 18, 19, 21, 35),
            (9, 29, 30, 39, 42, 49),
            (10, 13, 22, 28, 31, 47),
            (13, 20, 25, 32, 38, 40),
            (14, 17, 25, 26, 31, 43),
            (18, 23, 30, 34, 37, 44),
            (19, 24, 33, 39, 44, 46),
            (22, 32, 36, 42, 43, 45),
        ),
    ),
    _reference(
        35,
        Fraction("16237861/21475146"),
        "6f183a2c7105da2bd85c0d429c943efd9ad7b64101d350f5a9f5c67dd0750757",
        (
            (1, 2, 16, 17, 24, 27),
            (1, 4, 6, 19, 39, 46),
            (1, 5, 25, 36, 38, 41),
            (1, 10, 14, 20, 42, 43),
            (2, 7, 29, 37, 44, 47),
            (2, 9, 10, 15, 38, 39),
            (2, 28, 30, 35, 40, 45),
            (3, 4, 24, 38, 43, 45),
            (3, 6, 16, 31, 36, 42),
            (3, 7, 12, 13, 26, 48),
            (3, 11, 28, 34, 44, 49),
            (4, 5, 9, 37, 42, 48),
            (4, 8, 10, 22, 25, 28),
            (4, 14, 15, 17, 32, 36),
            (5, 6, 8, 13, 14, 24),
            (5, 10, 17, 31, 45, 46),
            (5, 15, 16, 19, 22, 43),
            (6, 11, 26, 27, 29, 32),
            (6, 12, 17, 25, 37, 43),
            (7, 11, 21, 23, 31, 39),
            (7, 22, 27, 33, 34, 35),
            (8, 9, 40, 41, 43, 46),
            (8, 17, 19, 34, 38, 42),
            (8, 21, 26, 35, 47, 49),
            (9, 20, 23, 27, 28, 47),
            (10, 19, 24, 36, 37, 40),
            (11, 12, 14, 18, 33, 47),
            (12, 20, 30, 39, 41, 49),
            (13, 18, 20, 29, 31, 35),
            (13, 21, 32, 33, 41, 44),
            (14, 16, 21, 38, 46, 48),
            (15, 24, 25, 30, 42, 46),
            (16, 18, 25, 32, 34, 45),
            (18, 22, 23, 26, 30, 44),
            (23, 29, 33, 40, 48, 49),
        ),
    ),
    _reference(
        40,
        Fraction("4982785/6135756"),
        "8267043f3db760f8f9fa7116357081a7025b7df2813a9f7e49fdeda46cf09f1d",
        (
            (1, 2, 3, 4, 13, 22),
            (1, 5, 21, 28, 36, 37),
            (1, 6, 8, 15, 30, 47),
            (1, 23, 34, 41, 45, 49),
            (1, 29, 31, 33, 35, 38),
            (2, 7, 9, 17, 25, 37),
            (2, 10, 14, 26, 31, 32),
            (2, 16, 24, 28, 40, 48),
            (2, 18, 27, 39, 42, 43),
            (3, 5, 9, 45, 46, 47),
            (3, 15, 21, 23, 38, 43),
            (3, 18, 20, 34, 35, 36),
            (3, 28, 29, 32, 44, 49),
            (4, 7, 16, 19, 31, 39),
            (4, 9, 18, 24, 32, 38),
            (4, 14, 17, 35, 40, 43),
            (5, 6, 19, 23, 32, 35),
            (5, 8, 22, 34, 38, 40),
            (5, 20, 30, 33, 48, 49),
            (6, 12, 14, 16, 41, 42),
            (6, 17, 22, 24, 26, 39),
            (6, 21, 33, 34, 44, 46),
            (7, 10, 11, 24, 42, 46),
            (7, 12, 13, 18, 26, 40),
            (8, 9, 13, 36, 43, 49),
            (8, 12, 27, 31, 46, 48),
            (8, 20, 21, 25, 29, 45),
            (9, 10, 12, 15, 28, 39),
            (10, 13, 16, 17, 38, 45),
            (10, 19, 29, 37, 41, 48),
            (11, 12, 30, 43, 44, 45),
            (11, 13, 14, 25, 39, 48),
            (11, 15, 17, 18, 31, 41),
            (11, 16, 26, 27, 33, 37),
            (14, 15, 19, 24, 27, 44),
            (19, 25, 26, 28, 30, 42),
            (20, 23, 37, 42, 44, 47),
            (21, 22, 27, 35, 47, 49),
            (22, 23, 29, 30, 36, 46),
            (25, 32, 33, 36, 41, 47),
        ),
    ),
    _reference(
        54,
        Fraction("78935257/85900584"),
        "ac0ec30ee98c10ec3bfaf3b569da65c236c110ca0d3b612e46d3e3b4a0bd5b87",
        (
            (1, 2, 3, 4, 6, 7),
            (1, 8, 15, 22, 36, 43),
            (1, 9, 17, 25, 33, 41),
            (1, 11, 21, 24, 34, 47),
            (1, 12, 16, 27, 31, 42),
            (1, 13, 18, 35, 40, 45),
            (1, 14, 26, 32, 38, 44),
            (2, 8, 21, 27, 39, 45),
            (2, 9, 16, 23, 37, 44),
            (2, 10, 18, 34, 42, 43),
            (2, 12, 15, 25, 35, 38),
            (2, 17, 28, 32, 36, 47),
            (2, 20, 22, 31, 40, 49),
            (3, 8, 25, 30, 42, 47),
            (3, 10, 17, 31, 38, 45),
            (3, 11, 19, 27, 36, 44),
            (3, 12, 21, 23, 32, 43),
            (3, 13, 26, 29, 39, 49),
            (4, 8, 19, 23, 38, 49),
            (4, 9, 21, 26, 36, 48),
            (4, 11, 25, 32, 39, 46),
            (4, 13, 15, 24, 42, 44),
            (4, 14, 17, 27, 40, 43),
            (4, 20, 28, 29, 37, 45),
            (5, 8, 18, 28, 31, 41),
            (5, 9, 20, 24, 35, 43),
            (5, 11, 17, 23, 29, 48),
            (5, 12, 19, 26, 33, 47),
            (5, 13, 21, 22, 30, 46),
            (5, 14, 16, 25, 34, 36),
            (6, 11, 16, 28, 33, 38),
            (6, 13, 20, 34, 41, 48),
            (6, 14, 15, 23, 39, 47),
            (6, 17, 26, 35, 37, 46),
            (6, 21, 25, 29, 40, 44),
            (7, 8, 16, 24, 32, 40),
            (7, 9, 18, 27, 38, 47),
            (7, 11, 26, 30, 41, 45),
            (7, 12, 22, 34, 39, 44),
            (7, 13, 19, 31, 37, 43),
            (7, 14, 21, 28, 42, 49),
            (8, 9, 10, 11, 12, 14),
            (9, 19, 22, 32, 42, 45),
            (10, 15, 27, 32, 37, 49),
            (10, 16, 22, 35, 41, 47),
            (10, 19, 28, 30, 39, 48),
            (10, 20, 23, 33, 36, 46),
            (14, 19, 24, 29, 41, 46),
            (15, 16, 17, 18, 20, 30),
            (18, 22, 24, 33, 37, 48),
            (23, 24, 25, 26, 27, 28),
            (29, 30, 31, 33, 34, 35),
            (36, 37, 38, 39, 40, 42),
            (43, 44, 45, 46, 48, 49),
        ),
    ),
)


def fixed_layout_flr6_bindings(lottery_type: LotteryType) -> tuple[ReplayStrategyBinding, ...]:
    if lottery_type is not LotteryType.BIG_LOTTO:
        return ()
    source_sha256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    bindings: list[ReplayStrategyBinding] = []
    for spec in FIXED_LAYOUT_FLR6_SPECS:
        implementation = FixedLayoutReferenceImplementation(
            strategy_id=spec.strategy_id,
            strategy_name=spec.strategy_name,
            strategy_version=spec.strategy_version,
            lottery_type=lottery_type,
            native_ticket_count=spec.ticket_count,
            tickets=spec.tickets,
            tickets_sha256=spec.tickets_sha256,
        )
        identity = [
            lottery_type.value,
            spec.strategy_id,
            spec.strategy_version,
            spec.ticket_count,
            spec.tickets_sha256,
            source_sha256,
            ReplayBehavior.DETERMINISTIC.value,
        ]
        canonical = json.loads(json.dumps(identity))
        fingerprint = hashlib.sha256(
            json.dumps(canonical, separators=(",", ":")).encode()
        ).hexdigest()
        bindings.append(
            binding_from_implementation(
                cast(NativeReplayStrategyImplementation, implementation),
                behavior=ReplayBehavior.DETERMINISTIC,
                fingerprint=fingerprint,
            )
        )
    return tuple(bindings)
