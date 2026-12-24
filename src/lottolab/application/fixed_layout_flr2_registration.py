"""Frozen FLR2 fixed-layout references selected as current best known.

These portfolios are immutable replay fixtures, not predictions. Their ticket
faces are stored here so future search catalog edits do not change strategy
identity or the historical replay output.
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

_STRATEGY_VERSION = "FIXED_BEST_KNOWN_LAYOUT_FLR2"

FIXED_LAYOUT_FLR2_SPECS: tuple[FixedLayoutReferenceSpec, ...] = (
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.DAILY_539,
        strategy_id="research_t539_fixed_best_known_layout_k16_flr2",
        strategy_name="今彩539 固定排法參考 FLR2 K16、非預測、已知最佳但未證明",
        strategy_version=_STRATEGY_VERSION,
        ticket_count=16,
        tickets=(
            (1, 5, 18, 27, 33),
            (1, 8, 25, 35, 36),
            (2, 4, 11, 34, 37),
            (2, 7, 12, 23, 29),
            (3, 7, 15, 19, 34),
            (3, 11, 29, 31, 37),
            (4, 14, 19, 23, 31),
            (5, 6, 16, 28, 36),
            (6, 22, 32, 35, 39),
            (8, 10, 17, 28, 33),
            (9, 16, 20, 22, 25),
            (9, 21, 30, 38, 39),
            (10, 18, 21, 24, 26),
            (11, 12, 14, 15, 37),
            (13, 17, 24, 27, 38),
            (13, 20, 26, 30, 32),
        ),
        tickets_sha256="02b202aeee94105b83f0ded14419a827d66011dd229dfaa939d5d5b167864688",
        exact_probability=Fraction("548144/575757"),
        random_probability=Fraction(
            "124786936624065093185310749539891590256717922145001491235415580343952554101849783507902592065/145823537166173632112933576639921008030592358297423913909500799043900568599745361239457985601"
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.DAILY_539,
        strategy_id="research_t539_fixed_best_known_layout_k17_flr2",
        strategy_name="今彩539 固定排法參考 FLR2 K17、非預測、已知最佳但未證明",
        strategy_version=_STRATEGY_VERSION,
        ticket_count=17,
        tickets=(
            (1, 3, 16, 31, 35),
            (1, 5, 17, 19, 31),
            (1, 7, 14, 31, 32),
            (2, 9, 15, 24, 25),
            (2, 11, 12, 26, 39),
            (3, 5, 7, 19, 32),
            (4, 8, 21, 27, 36),
            (4, 10, 13, 18, 23),
            (5, 14, 16, 19, 35),
            (6, 10, 20, 21, 37),
            (6, 13, 27, 29, 33),
            (7, 16, 17, 32, 35),
            (8, 18, 20, 25, 29),
            (9, 22, 26, 28, 38),
            (11, 22, 33, 34, 37),
            (12, 24, 28, 30, 34),
            (15, 23, 30, 38, 39),
        ),
        tickets_sha256="40d73fa14da6a4c6fd6c363b15a7291636246f3d1d67d851b320de7a287289ae",
        exact_probability=Fraction("14978/15561"),
        random_probability=Fraction(
            "73227395034035550290064498759970392755176555075197735387525314428402379351385131509481869178794061/83958922288184631904446297285470999820669764436249900400792451555119059675283589951146611415674957"
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.DAILY_539,
        strategy_id="research_t539_fixed_best_known_layout_k19_flr2",
        strategy_name="今彩539 固定排法參考 FLR2 K19、非預測、已知最佳但未證明",
        strategy_version=_STRATEGY_VERSION,
        ticket_count=19,
        tickets=(
            (1, 10, 14, 22, 29),
            (1, 15, 26, 27, 32),
            (2, 4, 16, 26, 35),
            (2, 5, 21, 22, 38),
            (3, 9, 23, 25, 36),
            (3, 11, 19, 33, 37),
            (4, 5, 12, 14, 27),
            (6, 8, 20, 24, 39),
            (6, 13, 17, 24, 28),
            (6, 24, 30, 34, 35),
            (7, 9, 19, 25, 37),
            (7, 11, 23, 33, 36),
            (8, 13, 17, 30, 34),
            (9, 11, 18, 25, 33),
            (10, 16, 21, 31, 32),
            (12, 15, 29, 31, 38),
            (13, 17, 20, 35, 39),
            (18, 19, 23, 36, 37),
            (20, 28, 30, 34, 39),
        ),
        tickets_sha256="1cdae558b119a445f79399a59cc29152e6ba3648014125315bcfbffecddad3e4",
        exact_probability=Fraction("564730/575757"),
        random_probability=Fraction(
            "25039298119150281595383434595977018366867663908978307481072822068515924226070743412757842470603080052217611477/27832057233905481376627100975156929236473801165152941099375088937826119211962982918415756996489973633059783893"
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.DAILY_539,
        strategy_id="research_t539_fixed_best_known_layout_k20_flr2",
        strategy_name="今彩539 固定排法參考 FLR2 K20、非預測、已知最佳但未證明",
        strategy_version=_STRATEGY_VERSION,
        ticket_count=20,
        tickets=(
            (1, 2, 11, 18, 30),
            (1, 4, 11, 15, 20),
            (1, 11, 13, 35, 38),
            (2, 4, 13, 20, 35),
            (2, 5, 15, 17, 22),
            (3, 5, 6, 16, 34),
            (3, 10, 17, 33, 34),
            (3, 21, 22, 23, 34),
            (4, 18, 20, 30, 38),
            (5, 10, 21, 23, 33),
            (6, 10, 16, 22, 33),
            (6, 16, 17, 21, 23),
            (7, 14, 27, 32, 36),
            (7, 24, 26, 38, 39),
            (8, 9, 19, 27, 31),
            (8, 12, 26, 29, 37),
            (9, 14, 25, 28, 29),
            (12, 19, 25, 36, 39),
            (13, 15, 18, 30, 35),
            (24, 28, 31, 32, 37),
        ),
        tickets_sha256="5b6239981439ddb2a4720d9c6e07ae75bcb9d108b6d898bfb0f041f964573951",
        exact_probability=Fraction("81293/82251"),
        random_probability=Fraction(
            "14599814813056959645358170784144105095027049902129059013046657869933527289799047663699995116450241405293099527273425/16024501776821718240962689776153428106404446337444961908552903081575952919122171156158301001028077749049601994882001"
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.POWER_LOTTO,
        strategy_id="research_power_fixed_best_known_layout_k11_flr2",
        strategy_name="威力彩 固定排法參考 FLR2 K11、非預測、已知最佳但未證明",
        strategy_version=_STRATEGY_VERSION,
        ticket_count=11,
        tickets=(
            ((1, 2, 20, 27, 28, 33), 5),
            ((3, 4, 15, 22, 34, 36), 8),
            ((3, 6, 8, 12, 16, 21), 4),
            ((4, 5, 11, 13, 22, 32), 1),
            ((5, 12, 25, 32, 35, 38), 8),
            ((6, 8, 23, 26, 29, 31), 2),
            ((7, 10, 11, 14, 17, 24), 6),
            ((7, 15, 30, 34, 35, 38), 1),
            ((9, 16, 18, 19, 21, 37), 7),
            ((9, 19, 26, 29, 31, 37), 3),
            ((13, 18, 23, 25, 30, 36), 4),
        ),
        tickets_sha256="6bb9052f577b35da4d4b48fe34edf8c6bf2fc33f67e15c64d683a5af0e941a1a",
        exact_probability=Fraction("6441223/7361816"),
        random_probability=Fraction(
            "151627066247255921128942657045474565248907063352456353890/202659164154696232720898394244328405056495105644227124061"
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.POWER_LOTTO,
        strategy_id="research_power_fixed_best_known_layout_k12_flr2",
        strategy_name="威力彩 固定排法參考 FLR2 K12、非預測、已知最佳但未證明",
        strategy_version=_STRATEGY_VERSION,
        ticket_count=12,
        tickets=(
            ((1, 2, 8, 9, 16, 25), 8),
            ((1, 5, 7, 16, 24, 28), 2),
            ((2, 4, 9, 15, 18, 19), 2),
            ((3, 4, 7, 12, 20, 29), 3),
            ((3, 12, 23, 25, 33, 34), 4),
            ((5, 15, 18, 21, 23, 28), 8),
            ((6, 10, 14, 30, 36, 37), 5),
            ((6, 11, 13, 14, 30, 37), 1),
            ((8, 20, 21, 26, 29, 32), 4),
            ((11, 13, 27, 31, 35, 38), 6),
            ((17, 22, 27, 31, 35, 38), 7),
            ((19, 24, 26, 32, 33, 34), 3),
        ),
        tickets_sha256="c550f6a74946fc887c7a2f6bb25bf21ad2f5074dbb3e8af495d62bdb42e888f0",
        exact_probability=Fraction("2484509/2760681"),
        random_probability=Fraction(
            "20723532952516761074091325007065377800806110230476793968682080/26641776378940521449722023805753656457131903083095741956183121"
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.POWER_LOTTO,
        strategy_id="research_power_fixed_best_known_layout_k15_flr2",
        strategy_name="威力彩 固定排法參考 FLR2 K15、非預測、已知最佳但未證明",
        strategy_version=_STRATEGY_VERSION,
        ticket_count=15,
        tickets=(
            ((1, 2, 31, 32, 34, 37), 5),
            ((1, 4, 7, 29, 32, 37), 6),
            ((1, 7, 17, 32, 34, 38), 4),
            ((2, 4, 12, 29, 31, 37), 4),
            ((2, 12, 17, 31, 34, 38), 6),
            ((3, 6, 11, 16, 20, 36), 7),
            ((3, 10, 13, 16, 18, 36), 8),
            ((4, 7, 12, 17, 29, 38), 5),
            ((5, 6, 14, 19, 23, 24), 1),
            ((5, 9, 14, 21, 26, 28), 2),
            ((5, 14, 15, 21, 22, 35), 3),
            ((8, 9, 19, 26, 30, 33), 3),
            ((8, 22, 23, 30, 33, 35), 2),
            ((10, 13, 18, 24, 25, 27), 7),
            ((11, 15, 20, 25, 27, 28), 1),
        ),
        tickets_sha256="296e435467992aee95b9138745e1bc1f307ae01d880ca5185d0f4088b2e40389",
        exact_probability=Fraction("3028129/3155064"),
        random_probability=Fraction(
            "51296836493786504119802009903864354197974258573694860738574277842297880370850/60527672395185274724338057317801734496467334467014017875794024999851832869901"
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.POWER_LOTTO,
        strategy_id="research_power_fixed_best_known_layout_k16_flr2",
        strategy_name="威力彩 固定排法參考 FLR2 K16、非預測、已知最佳但未證明",
        strategy_version=_STRATEGY_VERSION,
        ticket_count=16,
        tickets=(
            ((1, 7, 11, 15, 30, 35), 1),
            ((1, 7, 16, 27, 30, 36), 8),
            ((2, 11, 15, 18, 34, 35), 8),
            ((2, 16, 18, 27, 34, 36), 1),
            ((3, 5, 14, 31, 37, 38), 3),
            ((3, 13, 17, 20, 21, 38), 7),
            ((4, 8, 9, 19, 23, 33), 5),
            ((4, 9, 19, 22, 24, 29), 6),
            ((4, 10, 19, 24, 28, 33), 4),
            ((5, 6, 26, 31, 32, 37), 7),
            ((5, 14, 20, 21, 25, 32), 2),
            ((6, 13, 17, 21, 25, 26), 3),
            ((6, 13, 17, 31, 37, 38), 2),
            ((8, 9, 12, 22, 23, 29), 4),
            ((8, 10, 12, 23, 28, 33), 6),
            ((10, 12, 22, 24, 28, 29), 5),
        ),
        tickets_sha256="dfac456beed0c8a28c2f393658443675304142a2e48d9aac00d9551a125d021b",
        exact_probability=Fraction("7198575/7361816"),
        random_probability=Fraction(
            "6886519070422334574757555398413801888043551751944013831609247022896832375642611840/7957028340743451400536205353055533818640092256368129803969758320505521800910055361"
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.POWER_LOTTO,
        strategy_id="research_power_fixed_best_known_layout_k17_flr2",
        strategy_name="威力彩 固定排法參考 FLR2 K17、非預測、已知最佳但未證明",
        strategy_version=_STRATEGY_VERSION,
        ticket_count=17,
        tickets=(
            ((1, 4, 14, 16, 21, 31), 2),
            ((1, 7, 9, 12, 16, 18), 1),
            ((2, 8, 10, 23, 25, 36), 3),
            ((2, 10, 11, 22, 25, 32), 4),
            ((2, 17, 22, 23, 32, 36), 7),
            ((3, 15, 27, 28, 29, 37), 8),
            ((3, 19, 24, 27, 28, 38), 6),
            ((3, 28, 30, 35, 37, 38), 5),
            ((4, 9, 12, 20, 31, 34), 1),
            ((5, 15, 19, 24, 27, 29), 5),
            ((5, 15, 29, 30, 35, 37), 6),
            ((5, 19, 24, 30, 35, 38), 8),
            ((6, 8, 10, 11, 25, 33), 7),
            ((6, 8, 17, 23, 33, 36), 4),
            ((6, 11, 17, 22, 32, 33), 3),
            ((7, 13, 18, 20, 26, 34), 2),
            ((9, 12, 13, 14, 21, 26), 1),
        ),
        tickets_sha256="beea3d1764f75aa493c09d9d2e1a2c71ede1331e89bf46ac75e1958bf02fb5d9",
        exact_probability=Fraction("904340/920227"),
        random_probability=Fraction(
            "921890872114064625163514278028277237609033769275841558729047542876999080131746095238530/1046038902702474864565890091918033531332245168114410712159668398571976401469436787812421"
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.POWER_LOTTO,
        strategy_id="research_power_fixed_best_known_layout_k18_flr2",
        strategy_name="威力彩 固定排法參考 FLR2 K18、非預測、已知最佳但未證明",
        strategy_version=_STRATEGY_VERSION,
        ticket_count=18,
        tickets=(
            ((1, 2, 13, 21, 22, 28), 5),
            ((1, 6, 11, 21, 25, 28), 4),
            ((1, 7, 13, 17, 21, 25), 8),
            ((2, 6, 11, 12, 22, 28), 8),
            ((2, 7, 12, 13, 17, 22), 4),
            ((3, 5, 18, 19, 23, 27), 2),
            ((3, 16, 23, 34, 35, 37), 1),
            ((3, 18, 26, 27, 36, 37), 3),
            ((4, 5, 18, 20, 34, 36), 1),
            ((4, 8, 14, 16, 29, 34), 2),
            ((4, 14, 15, 24, 32, 38), 7),
            ((5, 9, 19, 20, 23, 35), 3),
            ((6, 7, 11, 12, 17, 25), 5),
            ((8, 10, 29, 30, 31, 33), 7),
            ((8, 16, 24, 30, 33, 38), 6),
            ((9, 19, 24, 26, 27, 34), 1),
            ((9, 20, 26, 35, 36, 37), 2),
            ((10, 14, 15, 29, 31, 32), 6),
        ),
        tickets_sha256="42f570d0f4bb0ee09d6e4d169f6367a020122eb165647bee58729eac9ed7b07f",
        exact_probability=Fraction("53401/54131"),
        random_probability=Fraction(
            "123115748932801524296963551861027678923093732910780843338719636088868374780720302254121963920/137513320188170048170696477373636606062468282045488546631222167344670589713573629562608677081"
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.POWER_LOTTO,
        strategy_id="research_power_fixed_best_known_layout_k20_flr2",
        strategy_name="威力彩 固定排法參考 FLR2 K20、非預測、已知最佳但未證明",
        strategy_version=_STRATEGY_VERSION,
        ticket_count=20,
        tickets=(
            ((1, 2, 7, 11, 25, 28), 5),
            ((1, 6, 7, 13, 22, 28), 8),
            ((1, 7, 13, 21, 25, 33), 4),
            ((2, 6, 11, 12, 22, 28), 4),
            ((2, 11, 12, 21, 25, 33), 8),
            ((3, 4, 10, 20, 32, 34), 3),
            ((3, 10, 16, 17, 23, 30), 1),
            ((3, 14, 19, 20, 35, 36), 6),
            ((4, 5, 8, 15, 23, 34), 2),
            ((4, 18, 26, 27, 31, 36), 7),
            ((5, 16, 19, 23, 36, 37), 3),
            ((5, 20, 24, 32, 34, 37), 1),
            ((6, 12, 13, 21, 22, 33), 5),
            ((8, 14, 15, 26, 29, 35), 1),
            ((8, 14, 17, 30, 35, 38), 7),
            ((8, 17, 24, 26, 29, 31), 6),
            ((9, 10, 16, 19, 29, 32), 7),
            ((9, 14, 24, 27, 31, 35), 2),
            ((9, 15, 18, 27, 30, 38), 6),
            ((17, 18, 26, 29, 37, 38), 2),
        ),
        tickets_sha256="00b30b7509ddad785395b745a15cb22e36c1d87b36a931c5204da31522fe649f",
        exact_probability=Fraction("10964293/11042724"),
        random_probability=Fraction(
            "2182867581995283297921026246340981048986874288642371371283693931041927897015749531824572803655305712800/2376504446056473461502282594725188295816612234046415735649034503584342249979818425431086783780900273201"
        ),
    ),
)


def _validate_spec(spec: FixedLayoutReferenceSpec) -> None:
    implementation = FixedLayoutReferenceImplementation(
        strategy_id=spec.strategy_id,
        strategy_name=spec.strategy_name,
        strategy_version=spec.strategy_version,
        lottery_type=spec.lottery_type,
        native_ticket_count=spec.ticket_count,
        tickets=spec.tickets,
        tickets_sha256=spec.tickets_sha256,
    )
    del implementation


def fixed_layout_flr2_bindings(
    lottery_type: LotteryType,
) -> tuple[ReplayStrategyBinding, ...]:
    """Return the R2 frozen portfolios for the selected lottery."""

    source_sha256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    bindings: list[ReplayStrategyBinding] = []
    for spec in FIXED_LAYOUT_FLR2_SPECS:
        if spec.lottery_type is not lottery_type:
            continue
        _validate_spec(spec)
        fingerprint_payload = {
            "contract": "FIXED_BEST_KNOWN_LAYOUT_REFERENCE_R2",
            "lottery_type": spec.lottery_type.value,
            "strategy_id": spec.strategy_id,
            "strategy_version": spec.strategy_version,
            "native_ticket_count": spec.ticket_count,
            "tickets_sha256": spec.tickets_sha256,
            "source_sha256": source_sha256,
            "behavior": ReplayBehavior.DETERMINISTIC.value,
        }
        fingerprint_payload = json.loads(json.dumps(fingerprint_payload))
        fingerprint = hashlib.sha256(
            json.dumps(
                fingerprint_payload,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        implementation = FixedLayoutReferenceImplementation(
            strategy_id=spec.strategy_id,
            strategy_name=spec.strategy_name,
            strategy_version=spec.strategy_version,
            lottery_type=spec.lottery_type,
            native_ticket_count=spec.ticket_count,
            tickets=spec.tickets,
            tickets_sha256=spec.tickets_sha256,
        )
        bindings.append(
            binding_from_implementation(
                cast(NativeReplayStrategyImplementation, implementation),
                behavior=ReplayBehavior.DETERMINISTIC,
                fingerprint=fingerprint,
            )
        )
    return tuple(bindings)


__all__ = ["FIXED_LAYOUT_FLR2_SPECS", "fixed_layout_flr2_bindings"]
