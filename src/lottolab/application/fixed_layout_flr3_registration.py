"""Frozen FLR3 fixed-layout references selected from certified portfolios.

These portfolios are immutable replay fixtures, not predictions. Their ticket
faces are stored here so later search catalog edits cannot change identity.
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

_STRATEGY_VERSION = "FIXED_BEST_KNOWN_LAYOUT_FLR3"

FIXED_LAYOUT_FLR3_SPECS: tuple[FixedLayoutReferenceSpec, ...] = (
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.DAILY_539,
        strategy_id="research_t539_fixed_best_known_layout_k21_flr3",
        strategy_name="今彩539 固定排法參考 FLR3 K21、非預測、已知最佳但未證明",
        strategy_version=_STRATEGY_VERSION,
        ticket_count=21,
        tickets=(
            (1, 5, 10, 35, 38),
            (1, 6, 13, 18, 39),
            (2, 5, 6, 10, 13),
            (2, 15, 19, 27, 34),
            (2, 18, 35, 38, 39),
            (3, 4, 12, 20, 30),
            (3, 20, 21, 30, 31),
            (3, 20, 22, 28, 30),
            (4, 12, 21, 28, 31),
            (5, 10, 18, 27, 39),
            (6, 13, 27, 35, 38),
            (7, 8, 15, 16, 33),
            (7, 11, 16, 19, 24),
            (7, 16, 29, 32, 34),
            (8, 11, 24, 33, 34),
            (8, 19, 29, 32, 33),
            (9, 14, 23, 25, 37),
            (9, 17, 25, 26, 36),
            (11, 15, 24, 29, 32),
            (14, 17, 23, 26, 37),
            (14, 22, 23, 36, 37),
        ),
        tickets_sha256="b89c374599f7b3428c648288507a13c98e3214f8612e1cfbfb902824d8b25770",
        exact_probability=Fraction("9091/9139"),
        random_probability=Fraction(
            "8499434960570443138334648476941101302527085301981985494080719912252505484014642972407524578713923839500984552951307723421/9226219069517542029261955377448769306259104809908298933582693819538925924855023898356234909448922960559551695767276249757"
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.DAILY_539,
        strategy_id="research_t539_fixed_best_known_layout_k22_flr3",
        strategy_name="今彩539 固定排法參考 FLR3 K22、非預測、已知最佳但未證明",
        strategy_version=_STRATEGY_VERSION,
        ticket_count=22,
        tickets=(
            (1, 2, 12, 19, 36),
            (1, 4, 8, 12, 34),
            (1, 12, 15, 20, 36),
            (2, 4, 15, 19, 20),
            (2, 8, 15, 20, 34),
            (3, 6, 11, 24, 28),
            (3, 7, 28, 37, 39),
            (3, 21, 28, 29, 31),
            (4, 8, 19, 34, 36),
            (5, 13, 14, 17, 25),
            (5, 14, 16, 27, 38),
            (6, 7, 11, 29, 31),
            (6, 11, 21, 37, 39),
            (7, 18, 21, 24, 32),
            (9, 10, 16, 30, 33),
            (9, 18, 22, 30, 35),
            (9, 23, 26, 30, 32),
            (10, 18, 23, 26, 33),
            (10, 22, 32, 33, 35),
            (13, 17, 25, 27, 38),
            (16, 22, 23, 26, 35),
            (24, 29, 31, 37, 39),
        ),
        tickets_sha256="662693176417eaf1909850c7691005679abd0f3b13780eb44b3dc03f824102bc",
        exact_probability=Fraction("191759/191919"),
        random_probability=Fraction(
            "4941301474606374206319683009256391344711985904342874636328992084288807995708205430606119449479754025382552597732312751580399353/5312060212808211446141775642253771069463823408038372469102771045456273373716753994645890742759583537002885805699879671731341049"
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.DAILY_539,
        strategy_id="research_t539_fixed_best_known_layout_k23_flr3",
        strategy_name="今彩539 固定排法參考 FLR3 K23、非預測、任何開獎都至少中一張",
        strategy_version=_STRATEGY_VERSION,
        ticket_count=23,
        tickets=(
            (1, 3, 19, 20, 30),
            (1, 11, 17, 19, 27),
            (1, 19, 22, 28, 29),
            (2, 4, 16, 26, 39),
            (2, 8, 16, 34, 39),
            (2, 13, 16, 18, 39),
            (3, 11, 20, 28, 29),
            (3, 17, 20, 22, 27),
            (4, 8, 13, 18, 34),
            (5, 6, 7, 31, 37),
            (5, 9, 21, 31, 33),
            (5, 31, 35, 36, 38),
            (6, 7, 9, 21, 36),
            (6, 7, 33, 35, 38),
            (7, 26, 33, 36, 37),
            (9, 21, 35, 37, 38),
            (10, 12, 14, 25, 26),
            (10, 15, 24, 25, 32),
            (10, 23, 24, 25, 26),
            (11, 22, 26, 30, 32),
            (12, 14, 15, 23, 26),
            (12, 14, 23, 24, 32),
            (17, 27, 28, 29, 30),
        ),
        tickets_sha256="c34a127fb9b81f4a9fb7ce8a5a4d8ba6f7c0a4fdd72782cbdb3eed2312c8e9dd",
        exact_probability=Fraction("1"),
        random_probability=Fraction(
            "2869318472274484955422367271030353166375279197156742735273319644684641470755268199430341347910430430774220221452602901778900935318437/3058455851945817397596250318457104469641282573941949217693204148818767588831037129695334116379029538514170522832345620157021728349093"
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.DAILY_539,
        strategy_id="research_t539_fixed_best_known_layout_k24_flr3",
        strategy_name="今彩539 固定排法參考 FLR3 K24、非預測、任何開獎都至少中一張",
        strategy_version=_STRATEGY_VERSION,
        ticket_count=24,
        tickets=(
            (1, 3, 19, 20, 30),
            (1, 11, 17, 19, 27),
            (1, 19, 22, 28, 29),
            (2, 4, 16, 26, 39),
            (2, 8, 16, 34, 39),
            (2, 13, 16, 18, 39),
            (3, 11, 20, 28, 29),
            (3, 17, 20, 22, 27),
            (4, 8, 13, 18, 34),
            (5, 6, 7, 31, 37),
            (5, 9, 21, 31, 33),
            (5, 31, 35, 36, 38),
            (6, 7, 9, 21, 36),
            (6, 7, 33, 35, 38),
            (7, 26, 33, 36, 37),
            (9, 21, 35, 37, 38),
            (10, 12, 14, 25, 26),
            (10, 15, 24, 25, 32),
            (10, 23, 24, 25, 26),
            (11, 22, 26, 30, 32),
            (12, 14, 15, 23, 26),
            (12, 14, 23, 24, 32),
            (17, 27, 28, 29, 30),
            (18, 19, 27, 29, 31),
        ),
        tickets_sha256="75af7c08fafdba04a1065c0707f7c3ec4ef6277b6dc166474793112bbfa36664",
        exact_probability=Fraction("1"),
        random_probability=Fraction(
            "1664441579632753140667008292321813895284350032305396761615635939710480609271890985672334133908543635580275990769726385842205330375602009185/1760927365948767987387824294603907098127255930925094855731386141111447170642591444681996484844040910006303277714382817224746359249088738401"
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.POWER_LOTTO,
        strategy_id="research_power_fixed_best_known_layout_k21_flr3",
        strategy_name="威力彩 固定排法參考 FLR3 K21、非預測、已知最佳但未證明",
        strategy_version=_STRATEGY_VERSION,
        ticket_count=21,
        tickets=(
            ((1, 2, 7, 25, 28, 34), 5),
            ((1, 6, 21, 22, 28, 34), 8),
            ((1, 7, 13, 21, 28, 33), 4),
            ((2, 6, 11, 22, 25, 34), 4),
            ((2, 7, 11, 13, 25, 33), 8),
            ((3, 4, 5, 9, 14, 19), 6),
            ((3, 5, 17, 20, 26, 30), 2),
            ((3, 15, 27, 30, 35, 37), 1),
            ((4, 5, 12, 24, 29, 37), 3),
            ((4, 9, 14, 23, 31, 37), 2),
            ((4, 14, 20, 24, 26, 36), 1),
            ((5, 9, 10, 23, 29, 38), 1),
            ((6, 11, 13, 21, 22, 33), 5),
            ((8, 9, 10, 14, 17, 20), 3),
            ((8, 12, 16, 18, 30, 36), 7),
            ((8, 12, 17, 23, 31, 32), 6),
            ((10, 16, 18, 24, 29, 35), 6),
            ((15, 17, 24, 27, 29, 31), 7),
            ((15, 19, 27, 32, 36, 38), 2),
            ((16, 18, 19, 23, 26, 31), 3),
            ((20, 26, 32, 35, 37, 38), 7),
        ),
        tickets_sha256="3259d833aff986fae997c1f3fecbba1c2729b85464c91524050ca1369db39440",
        exact_probability=Fraction("3141911/3155064"),
        random_probability=Fraction(
            "289961390220989773261869692206703079934256121633523430044344813337384881597000876365155066893475604051012290/312417650983030057722551572185167978556347660899975859024157724875701216524596910025596099682620930815276661"
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.POWER_LOTTO,
        strategy_id="research_power_fixed_best_known_layout_k22_flr3",
        strategy_name="威力彩 固定排法參考 FLR3 K22、非預測、已知最佳但未證明",
        strategy_version=_STRATEGY_VERSION,
        ticket_count=22,
        tickets=(
            ((1, 6, 21, 22, 24, 28), 7),
            ((1, 13, 14, 23, 31, 33), 2),
            ((1, 20, 24, 30, 33, 37), 6),
            ((2, 5, 7, 15, 17, 19), 5),
            ((2, 5, 10, 15, 34, 36), 4),
            ((2, 7, 11, 15, 25, 34), 8),
            ((3, 6, 8, 9, 16, 21), 6),
            ((3, 8, 13, 28, 32, 35), 3),
            ((3, 8, 16, 20, 26, 30), 7),
            ((3, 13, 22, 26, 29, 31), 1),
            ((4, 9, 18, 24, 29, 32), 2),
            ((4, 14, 16, 22, 29, 33), 3),
            ((4, 14, 18, 27, 31, 32), 6),
            ((4, 16, 23, 28, 32, 38), 1),
            ((5, 10, 12, 17, 19, 36), 8),
            ((6, 20, 21, 27, 30, 37), 4),
            ((7, 11, 12, 17, 19, 25), 4),
            ((8, 9, 14, 18, 33, 35), 1),
            ((9, 18, 23, 26, 31, 38), 3),
            ((10, 11, 12, 25, 34, 36), 5),
            ((13, 23, 29, 35, 37, 38), 7),
            ((22, 26, 27, 28, 35, 38), 2),
        ),
        tickets_sha256="f78c8a3a23718615fae0b1c1a744c8a68038e6d8558d8097bf12e601db00e94f",
        exact_probability=Fraction("2753075/2760681"),
        random_probability=Fraction(
            "38466461799045540589074613928051814870893441949301971761956915505874473947651794769239881846787057495728581762480/41070736815880114418264352231034367628996019849571726403174798669884557625540034388874888860377030185907085131721"
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.POWER_LOTTO,
        strategy_id="research_power_fixed_best_known_layout_k23_flr3",
        strategy_name="威力彩 固定排法參考 FLR3 K23、非預測、已知最佳但未證明",
        strategy_version=_STRATEGY_VERSION,
        ticket_count=23,
        tickets=(
            ((1, 2, 9, 16, 23, 25), 3),
            ((1, 4, 7, 9, 19, 34), 4),
            ((1, 7, 10, 11, 14, 25), 6),
            ((1, 9, 12, 14, 19, 20), 7),
            ((2, 4, 11, 17, 25, 38), 7),
            ((2, 10, 20, 25, 26, 29), 2),
            ((2, 17, 19, 20, 23, 34), 6),
            ((3, 5, 15, 21, 27, 36), 8),
            ((3, 8, 18, 21, 35, 36), 1),
            ((3, 18, 21, 27, 31, 32), 5),
            ((4, 7, 12, 14, 19, 34), 3),
            ((4, 9, 12, 16, 29, 38), 6),
            ((5, 8, 15, 24, 35, 36), 5),
            ((5, 15, 24, 27, 31, 32), 1),
            ((6, 13, 16, 17, 30, 33), 2),
            ((6, 13, 22, 26, 28, 30), 4),
            ((6, 22, 26, 28, 33, 37), 5),
            ((7, 10, 16, 23, 29, 34), 7),
            ((8, 18, 24, 31, 32, 35), 8),
            ((10, 11, 17, 20, 29, 38), 3),
            ((11, 22, 23, 28, 37, 38), 2),
            ((12, 14, 16, 23, 33, 37), 4),
            ((13, 22, 28, 30, 33, 37), 1),
        ),
        tickets_sha256="e230369a9d8c0888456207d2f0f3d03150a7b008fd1a4c5074ee1b6ea0e0f290",
        exact_probability=Fraction("3150055/3155064"),
        random_probability=Fraction(
            "5097179754575093359994486867908819376965531703772365009191083079528280415802741423867190366100982042416840104266926370/5399200132552415721539450008644009002875445765444548724687762207941693830011118460795881764474024765269531318501174381"
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.POWER_LOTTO,
        strategy_id="research_power_fixed_best_known_layout_k24_flr3",
        strategy_name="威力彩 固定排法參考 FLR3 K24、非預測、已知最佳但未證明",
        strategy_version=_STRATEGY_VERSION,
        ticket_count=24,
        tickets=(
            ((1, 2, 11, 18, 23, 25), 8),
            ((1, 6, 11, 12, 22, 34), 5),
            ((1, 10, 11, 17, 26, 29), 6),
            ((1, 11, 19, 21, 35, 37), 3),
            ((2, 6, 18, 19, 21, 36), 6),
            ((2, 10, 17, 18, 35, 37), 5),
            ((2, 12, 18, 26, 29, 34), 3),
            ((3, 4, 5, 15, 24, 38), 1),
            ((3, 7, 27, 28, 33, 38), 4),
            ((3, 8, 20, 30, 31, 38), 7),
            ((3, 9, 13, 14, 16, 38), 2),
            ((4, 5, 7, 8, 27, 31), 2),
            ((4, 5, 9, 13, 20, 32), 4),
            ((4, 5, 14, 16, 28, 33), 7),
            ((6, 26, 29, 35, 36, 37), 8),
            ((7, 9, 13, 15, 24, 27), 7),
            ((7, 14, 16, 20, 30, 32), 1),
            ((8, 9, 13, 28, 31, 33), 1),
            ((8, 14, 15, 16, 24, 31), 4),
            ((10, 12, 17, 19, 21, 34), 8),
            ((10, 17, 22, 23, 25, 36), 3),
            ((12, 22, 25, 34, 35, 37), 6),
            ((15, 24, 28, 30, 32, 33), 2),
            ((19, 21, 23, 25, 26, 29), 5),
        ),
        tickets_sha256="3436aab14799d9c1d27210661fb78cd0b264609e69c520e2295aed7814d5be65",
        exact_probability=Fraction("920061/920227"),
        random_probability=Fraction(
            "674758643371065071578566717192149391420610332124921002226312532416991045527931950625030142478799632055148403855522909216960/709784248625473123169297637586350067527008975771105819896177907618223012587091643974687412639519769667097856661482885300641"
        ),
    ),
)


def _validate_spec(spec: FixedLayoutReferenceSpec) -> None:
    FixedLayoutReferenceImplementation(
        strategy_id=spec.strategy_id,
        strategy_name=spec.strategy_name,
        strategy_version=spec.strategy_version,
        lottery_type=spec.lottery_type,
        native_ticket_count=spec.ticket_count,
        tickets=spec.tickets,
        tickets_sha256=spec.tickets_sha256,
    )


def fixed_layout_flr3_bindings(lottery_type: LotteryType) -> tuple[ReplayStrategyBinding, ...]:
    """Return the FLR3 frozen portfolios for the selected lottery."""
    source_sha256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    bindings: list[ReplayStrategyBinding] = []
    for spec in FIXED_LAYOUT_FLR3_SPECS:
        if spec.lottery_type is not lottery_type:
            continue
        _validate_spec(spec)
        payload = {
            "contract": "FIXED_BEST_KNOWN_LAYOUT_REFERENCE_R3",
            "lottery_type": spec.lottery_type.value,
            "strategy_id": spec.strategy_id,
            "strategy_version": spec.strategy_version,
            "native_ticket_count": spec.ticket_count,
            "tickets_sha256": spec.tickets_sha256,
            "source_sha256": source_sha256,
            "behavior": ReplayBehavior.DETERMINISTIC.value,
        }
        payload = json.loads(json.dumps(payload))
        fingerprint = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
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


__all__ = ["FIXED_LAYOUT_FLR3_SPECS", "fixed_layout_flr3_bindings"]
