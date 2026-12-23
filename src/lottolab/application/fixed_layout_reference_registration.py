"""Immutable fixed-layout references for 1-20 ticket strategies.

Each portfolio is copied into this module so later catalog changes cannot
silently alter an existing strategy identity. These are fixed-layout references,
not predictions; they never inspect the replay history.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import cast

from lottolab.application.historical_replay_adapters import (
    NativeReplayStrategyImplementation,
    ReplayStrategyBinding,
    binding_from_implementation,
)
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayBehavior
from lottolab.strategies.adapters.base import BetAdapterExecution, CausalDrawRow

MainTicket = tuple[int, ...]
PowerTicket = tuple[tuple[int, ...], int]
LayoutTicket = MainTicket | PowerTicket


@dataclass(frozen=True, slots=True)
class FixedLayoutReferenceSpec:
    """Stored fixed portfolio and its source-independent identity metadata."""

    lottery_type: LotteryType
    strategy_id: str
    strategy_name: str
    strategy_version: str
    ticket_count: int
    tickets: tuple[LayoutTicket, ...]
    tickets_sha256: str
    exact_probability: Fraction
    random_probability: Fraction


FIXED_LAYOUT_REFERENCE_SPECS: tuple[FixedLayoutReferenceSpec, ...] = (
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.DAILY_539,
        strategy_id='research_t539_fixed_best_known_layout_k13_r1',
        strategy_name='今彩539 固定排法參考 R1 K13、非預測',
        strategy_version='FIXED_BEST_KNOWN_LAYOUT_R1',
        ticket_count=13,
        tickets=(
            (1, 2, 3, 9, 22),
            (4, 8, 18, 31, 37),
            (4, 14, 17, 24, 26),
            (5, 12, 15, 24, 31),
            (5, 16, 26, 27, 37),
            (6, 7, 10, 23, 29),
            (6, 12, 17, 18, 27),
            (7, 14, 30, 34, 36),
            (8, 11, 19, 25, 28),
            (10, 16, 32, 34, 35),
            (11, 13, 23, 30, 32),
            (13, 15, 29, 35, 36),
            (20, 21, 33, 38, 39),
        ),
        tickets_sha256='af85af3b48a93f6196a7ace597c2aafc4bbac29c18257b4601353ccb562d4d11',
        exact_probability=Fraction(
            '517513/575757',
        ),
        random_probability=Fraction(
            '605569917461028002142774338045074760494693426413355272325592570535747087101/764029184509927111054595935343172832224038971764775273982974557432565820157',
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.DAILY_539,
        strategy_id='research_t539_fixed_best_known_layout_k14_r1',
        strategy_name='今彩539 固定排法參考 R1 K14、非預測',
        strategy_version='FIXED_BEST_KNOWN_LAYOUT_R1',
        ticket_count=14,
        tickets=(
            (1, 5, 6, 8, 28),
            (1, 11, 30, 37, 39),
            (2, 5, 11, 22, 36),
            (2, 8, 19, 21, 37),
            (3, 7, 9, 18, 24),
            (3, 10, 12, 14, 25),
            (4, 7, 12, 13, 15),
            (4, 14, 16, 34, 38),
            (6, 19, 22, 30, 35),
            (9, 15, 25, 26, 38),
            (10, 13, 24, 26, 34),
            (16, 17, 18, 31, 32),
            (20, 23, 27, 29, 33),
            (21, 28, 35, 36, 39),
        ),
        tickets_sha256='af2f545ed80f759e181ec564dde3a65d69fb535178959ef513fdc3cb1e59f43b',
        exact_probability=Fraction(
            '25252/27417',
        ),
        random_probability=Fraction(
            '359059374530624907855619969586116602443094587142979723457125264996106277709878233/439895151185882103679460991945379160362816006266371717422615482263701798916133849',
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.DAILY_539,
        strategy_id='research_t539_fixed_best_known_layout_k15_r1',
        strategy_name='今彩539 固定排法參考 R1 K15、非預測',
        strategy_version='FIXED_BEST_KNOWN_LAYOUT_R1',
        ticket_count=15,
        tickets=(
            (1, 5, 14, 22, 25),
            (1, 23, 28, 32, 34),
            (2, 5, 15, 23, 30),
            (2, 8, 10, 25, 32),
            (3, 9, 12, 16, 18),
            (4, 6, 7, 17, 33),
            (4, 19, 20, 27, 38),
            (6, 13, 24, 26, 31),
            (7, 27, 31, 35, 36),
            (8, 14, 15, 34, 39),
            (9, 26, 29, 33, 37),
            (10, 22, 28, 30, 39),
            (11, 12, 20, 29, 36),
            (11, 13, 21, 35, 38),
            (17, 19, 21, 24, 37),
        ),
        tickets_sha256='1ccf23a119ec59707ab43a212c0786c2eef7e09bf5d2b30e1468f544445e119c',
        exact_probability=Fraction(
            '180178/191919',
        ),
        random_probability=Fraction(
            '212035472801523637519384458557230904986078849453976682674513504745680047832482061574917/253272712561329922368175422339495669233013855319907380908092822221702156638556476498693',
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.DAILY_539,
        strategy_id='research_t539_fixed_best_known_layout_k16_r1',
        strategy_name='今彩539 固定排法參考 R1 K16、非預測',
        strategy_version='FIXED_BEST_KNOWN_LAYOUT_R1',
        ticket_count=16,
        tickets=(
            (1, 2, 6, 10, 37),
            (1, 4, 5, 31, 32),
            (2, 8, 21, 27, 39),
            (3, 6, 24, 31, 34),
            (3, 27, 29, 37, 38),
            (4, 9, 22, 24, 33),
            (5, 13, 26, 33, 39),
            (6, 22, 32, 34, 38),
            (7, 11, 14, 20, 30),
            (7, 19, 23, 35, 36),
            (8, 10, 13, 17, 29),
            (9, 17, 21, 26, 34),
            (11, 12, 15, 23, 28),
            (12, 16, 18, 19, 20),
            (14, 18, 25, 28, 35),
            (15, 16, 25, 30, 36),
        ),
        tickets_sha256='7afbdf52c7222e07cab7924a21928fc17c901cf2f461001e5c473f2105f09166',
        exact_probability=Fraction(
            '78302/82251',
        ),
        random_probability=Fraction(
            '124786936624065093185310749539891590256717922145001491235415580343952554101849783507902592065/145823537166173632112933576639921008030592358297423913909500799043900568599745361239457985601',
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.DAILY_539,
        strategy_id='research_t539_fixed_best_known_layout_k17_r1',
        strategy_name='今彩539 固定排法參考 R1 K17、非預測',
        strategy_version='FIXED_BEST_KNOWN_LAYOUT_R1',
        ticket_count=17,
        tickets=(
            (1, 9, 17, 20, 39),
            (1, 11, 23, 34, 36),
            (1, 12, 21, 22, 34),
            (2, 6, 18, 25, 31),
            (2, 13, 14, 26, 30),
            (3, 7, 9, 29, 34),
            (3, 24, 27, 33, 35),
            (4, 5, 10, 25, 26),
            (4, 30, 31, 32, 38),
            (5, 8, 13, 37, 38),
            (6, 19, 20, 28, 29),
            (7, 12, 16, 23, 24),
            (8, 14, 15, 19, 27),
            (9, 11, 12, 22, 36),
            (10, 18, 32, 33, 37),
            (11, 16, 17, 21, 36),
            (15, 22, 28, 35, 39),
        ),
        tickets_sha256='33fcde0e74347716ce88b2df9a5fb495783e3f60189250d3fe6f75cf8c32ea7f',
        exact_probability=Fraction(
            '552397/575757',
        ),
        random_probability=Fraction(
            '73227395034035550290064498759970392755176555075197735387525314428402379351385131509481869178794061/83958922288184631904446297285470999820669764436249900400792451555119059675283589951146611415674957',
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.DAILY_539,
        strategy_id='research_t539_fixed_best_known_layout_k18_r1',
        strategy_name='今彩539 固定排法參考 R1 K18、非預測',
        strategy_version='FIXED_BEST_KNOWN_LAYOUT_R1',
        ticket_count=18,
        tickets=(
            (1, 5, 11, 25, 36),
            (1, 6, 10, 11, 35),
            (1, 11, 15, 20, 31),
            (2, 4, 9, 21, 39),
            (2, 17, 27, 33, 38),
            (3, 26, 30, 34, 38),
            (3, 27, 29, 32, 39),
            (4, 13, 16, 24, 37),
            (5, 6, 31, 35, 36),
            (5, 10, 15, 20, 36),
            (6, 15, 20, 25, 35),
            (7, 12, 23, 30, 37),
            (7, 14, 16, 19, 21),
            (8, 9, 12, 14, 24),
            (8, 13, 19, 23, 28),
            (10, 18, 25, 31, 32),
            (17, 22, 26, 28, 32),
            (18, 22, 29, 33, 34),
        ),
        tickets_sha256='d2dd31639e0084757480c30c12e35c2248120e69ba62d32f864b16aa07127d0c',
        exact_probability=Fraction(
            '186674/191919',
        ),
        random_probability=Fraction(
            '42865398832555723212974013613586148757786917711912226653851015264745944007749989903905234603101293455593/48339937219878319111408286786190926443749361562521933905059059530020684441462253899502319548854766217449',
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.DAILY_539,
        strategy_id='research_t539_fixed_best_known_layout_k19_r1',
        strategy_name='今彩539 固定排法參考 R1 K19、非預測',
        strategy_version='FIXED_BEST_KNOWN_LAYOUT_R1',
        ticket_count=19,
        tickets=(
            (1, 3, 18, 29, 37),
            (1, 7, 14, 19, 32),
            (1, 9, 10, 11, 38),
            (2, 8, 15, 17, 26),
            (2, 10, 17, 33, 35),
            (2, 11, 17, 22, 30),
            (3, 7, 9, 14, 29),
            (3, 19, 29, 32, 38),
            (4, 5, 12, 20, 39),
            (4, 15, 28, 34, 35),
            (5, 13, 27, 28, 31),
            (6, 8, 10, 22, 26),
            (6, 12, 16, 25, 36),
            (7, 14, 18, 37, 38),
            (8, 11, 26, 30, 33),
            (9, 18, 19, 32, 37),
            (13, 21, 23, 25, 34),
            (16, 21, 24, 31, 39),
            (20, 23, 24, 27, 36),
        ),
        tickets_sha256='a228b71f32cbd214f730b0cfb484a71b24721205ede483e2e00da615faad3c18',
        exact_probability=Fraction(
            '43366/44289',
        ),
        random_probability=Fraction(
            '25039298119150281595383434595977018366867663908978307481072822068515924226070743412757842470603080052217611477/27832057233905481376627100975156929236473801165152941099375088937826119211962982918415756996489973633059783893',
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.DAILY_539,
        strategy_id='research_t539_fixed_best_known_layout_k20_r1',
        strategy_name='今彩539 固定排法參考 R1 K20、非預測',
        strategy_version='FIXED_BEST_KNOWN_LAYOUT_R1',
        ticket_count=20,
        tickets=(
            (1, 3, 21, 24, 37),
            (1, 10, 25, 29, 32),
            (2, 4, 16, 34, 36),
            (2, 5, 18, 26, 33),
            (2, 7, 13, 16, 22),
            (3, 11, 22, 25, 30),
            (4, 5, 19, 28, 39),
            (4, 7, 18, 20, 34),
            (5, 8, 15, 27, 35),
            (6, 8, 33, 35, 39),
            (6, 9, 13, 15, 34),
            (6, 16, 20, 27, 28),
            (7, 15, 19, 33, 36),
            (8, 9, 19, 26, 28),
            (9, 22, 26, 27, 39),
            (10, 11, 17, 23, 31),
            (12, 14, 17, 30, 37),
            (12, 21, 31, 32, 38),
            (13, 18, 20, 35, 36),
            (14, 23, 24, 29, 38),
        ),
        tickets_sha256='87c6a3c958e928c48c392ab7580792b7c3d19fe09e30868653987826df0c8c27',
        exact_probability=Fraction(
            '188264/191919',
        ),
        random_probability=Fraction(
            '14599814813056959645358170784144105095027049902129059013046657869933527289799047663699995116450241405293099527273425/16024501776821718240962689776153428106404446337444961908552903081575952919122171156158301001028077749049601994882001',
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.POWER_LOTTO,
        strategy_id='research_power_fixed_best_known_layout_k11_r2',
        strategy_name='威力彩 固定排法參考 R2 K11、非預測',
        strategy_version='FIXED_BEST_KNOWN_LAYOUT_R2',
        ticket_count=11,
        tickets=(
            ((1, 3, 5, 15, 17, 28), 2),
            ((2, 4, 14, 19, 25, 31), 4),
            ((4, 9, 11, 22, 37, 38), 6),
            ((6, 10, 24, 27, 33, 36), 1),
            ((6, 11, 12, 16, 24, 32), 8),
            ((7, 8, 16, 23, 30, 32), 1),
            ((7, 20, 21, 23, 26, 33), 7),
            ((8, 10, 22, 27, 29, 37), 8),
            ((9, 13, 18, 34, 35, 38), 5),
            ((12, 13, 29, 30, 31, 36), 6),
            ((18, 20, 21, 26, 34, 35), 3),
        ),
        tickets_sha256='93d9c9d11246586b3d0b4dd3975dc8f03da06598efd3f4871b64812990b154bb',
        exact_probability=Fraction(
            '1756399/2007768',
        ),
        random_probability=Fraction(
            '151627066247255921128942657045474565248907063352456353890/202659164154696232720898394244328405056495105644227124061',
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.POWER_LOTTO,
        strategy_id='research_power_fixed_best_known_layout_k12_r2',
        strategy_name='威力彩 固定排法參考 R2 K12、非預測',
        strategy_version='FIXED_BEST_KNOWN_LAYOUT_R2',
        ticket_count=12,
        tickets=(
            ((1, 2, 21, 25, 26, 27), 5),
            ((1, 3, 7, 11, 13, 36), 4),
            ((2, 10, 17, 25, 26, 27), 1),
            ((3, 5, 10, 17, 23, 35), 8),
            ((4, 14, 15, 30, 34, 38), 7),
            ((5, 6, 9, 18, 29, 37), 2),
            ((6, 9, 11, 12, 22, 31), 3),
            ((7, 8, 13, 16, 28, 29), 8),
            ((8, 12, 19, 23, 24, 31), 2),
            ((14, 15, 30, 32, 33, 34), 6),
            ((16, 20, 21, 22, 28, 35), 4),
            ((18, 19, 20, 24, 36, 37), 3),
        ),
        tickets_sha256='8cfbdac30a3966f0b7a5aa97ca347827b652d166df13aab487881fd2c984e1f3',
        exact_probability=Fraction(
            '6621957/7361816',
        ),
        random_probability=Fraction(
            '20723532952516761074091325007065377800806110230476793968682080/26641776378940521449722023805753656457131903083095741956183121',
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.POWER_LOTTO,
        strategy_id='research_power_fixed_best_known_layout_k13_r1',
        strategy_name='威力彩 固定排法參考 R1 K13、非預測',
        strategy_version='FIXED_BEST_KNOWN_LAYOUT_R1',
        ticket_count=13,
        tickets=(
            ((1, 3, 26, 31, 33, 36), 5),
            ((1, 9, 17, 25, 26, 31), 1),
            ((2, 4, 10, 18, 21, 29), 2),
            ((2, 11, 12, 13, 21, 25), 8),
            ((3, 11, 28, 33, 36, 38), 1),
            ((4, 7, 17, 19, 28, 29), 8),
            ((5, 6, 17, 23, 37, 38), 4),
            ((5, 10, 16, 23, 27, 35), 3),
            ((6, 8, 18, 20, 24, 37), 3),
            ((7, 12, 13, 19, 24, 27), 2),
            ((8, 16, 20, 22, 28, 35), 4),
            ((9, 14, 15, 30, 32, 34), 7),
            ((14, 15, 22, 30, 32, 34), 6),
        ),
        tickets_sha256='4377af3f084b8e9783f743c7a30fe954be643a047e694d95adf1d1b104dd5832',
        exact_probability=Fraction(
            '20344613/22085448',
        ),
        random_probability=Fraction(
            '2816009956146109975779639201145503067458258588295777316243306043970/3502354564551899890301906971528181431511017111206849333301789269781',
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.POWER_LOTTO,
        strategy_id='research_power_fixed_best_known_layout_k14_r1',
        strategy_name='威力彩 固定排法參考 R1 K14、非預測',
        strategy_version='FIXED_BEST_KNOWN_LAYOUT_R1',
        ticket_count=14,
        tickets=(
            ((1, 3, 5, 17, 33, 36), 2),
            ((1, 5, 8, 16, 20, 37), 1),
            ((2, 4, 8, 9, 18, 29), 2),
            ((2, 9, 23, 24, 33, 38), 1),
            ((3, 4, 16, 17, 23, 29), 3),
            ((6, 7, 10, 11, 22, 31), 5),
            ((6, 7, 10, 13, 28, 35), 8),
            ((6, 7, 21, 22, 26, 35), 4),
            ((10, 11, 19, 25, 28, 31), 4),
            ((11, 19, 21, 22, 26, 31), 8),
            ((12, 14, 15, 30, 32, 34), 6),
            ((13, 19, 21, 25, 26, 35), 5),
            ((14, 15, 27, 30, 32, 34), 7),
            ((18, 20, 24, 36, 37, 38), 3),
        ),
        tickets_sha256='b4c9659124485ed8d476108cf2b443884de41491ff90592f4f1f9305961e4d80',
        exact_probability=Fraction(
            '20789495/22085448',
        ),
        random_probability=Fraction(
            '380826962829129449301917076785016666610307361795843687314897161014152560/460423033410557311478978992384066259167869820456363620205186519194680041',
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.POWER_LOTTO,
        strategy_id='research_power_fixed_best_known_layout_k15_r1',
        strategy_name='威力彩 固定排法參考 R1 K15、非預測',
        strategy_version='FIXED_BEST_KNOWN_LAYOUT_R1',
        ticket_count=15,
        tickets=(
            ((1, 2, 14, 15, 21, 22), 6),
            ((1, 7, 9, 12, 18, 23), 2),
            ((2, 5, 8, 14, 26, 32), 4),
            ((2, 14, 16, 22, 25, 26), 5),
            ((3, 4, 9, 18, 23, 29), 3),
            ((3, 4, 13, 17, 19, 29), 2),
            ((4, 10, 11, 20, 27, 36), 1),
            ((5, 16, 24, 25, 26, 28), 6),
            ((6, 10, 11, 31, 33, 37), 7),
            ((6, 30, 31, 33, 35, 38), 8),
            ((7, 12, 13, 17, 19, 20), 3),
            ((8, 15, 21, 24, 28, 32), 5),
            ((9, 17, 19, 29, 34, 37), 1),
            ((15, 16, 21, 22, 24, 25), 4),
            ((27, 30, 34, 35, 36, 38), 7),
        ),
        tickets_sha256='8858dc6bc131e206eca910125938076fc1b88571bdd198deb47ade767985f874',
        exact_probability=Fraction(
            '2646895/2760681',
        ),
        random_probability=Fraction(
            '51296836493786504119802009903864354197974258573694860738574277842297880370850/60527672395185274724338057317801734496467334467014017875794024999851832869901',
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.POWER_LOTTO,
        strategy_id='research_power_fixed_best_known_layout_k16_r1',
        strategy_name='威力彩 固定排法參考 R1 K16、非預測',
        strategy_version='FIXED_BEST_KNOWN_LAYOUT_R1',
        ticket_count=16,
        tickets=(
            ((1, 2, 7, 13, 25, 28), 8),
            ((1, 2, 12, 21, 25, 26), 5),
            ((1, 7, 11, 13, 17, 26), 4),
            ((2, 6, 21, 22, 25, 28), 4),
            ((3, 5, 16, 20, 29, 36), 3),
            ((3, 9, 20, 27, 35, 36), 1),
            ((3, 23, 27, 29, 34, 35), 2),
            ((4, 8, 10, 14, 24, 31), 6),
            ((4, 8, 14, 15, 30, 38), 7),
            ((5, 16, 18, 23, 34, 37), 1),
            ((6, 7, 11, 13, 22, 28), 5),
            ((6, 11, 12, 17, 21, 22), 8),
            ((9, 16, 18, 20, 36, 37), 2),
            ((9, 18, 23, 27, 35, 37), 3),
            ((10, 19, 24, 31, 32, 33), 7),
            ((15, 19, 30, 32, 33, 38), 6),
        ),
        tickets_sha256='86d802bd6b0c9a95aa0476f461692863e7375137c4fcf844d6772b4917f80a6e',
        exact_probability=Fraction(
            '2699264/2760681',
        ),
        random_probability=Fraction(
            '6886519070422334574757555398413801888043551751944013831609247022896832375642611840/7957028340743451400536205353055533818640092256368129803969758320505521800910055361',
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.POWER_LOTTO,
        strategy_id='research_power_fixed_best_known_layout_k17_r1',
        strategy_name='威力彩 固定排法參考 R1 K17、非預測',
        strategy_version='FIXED_BEST_KNOWN_LAYOUT_R1',
        ticket_count=17,
        tickets=(
            ((1, 2, 7, 13, 25, 28), 8),
            ((1, 2, 12, 17, 25, 26), 5),
            ((1, 7, 11, 12, 13, 17), 4),
            ((2, 6, 21, 22, 25, 28), 4),
            ((3, 5, 15, 16, 18, 36), 6),
            ((3, 5, 18, 23, 27, 37), 1),
            ((3, 16, 23, 30, 34, 36), 3),
            ((4, 8, 9, 14, 19, 38), 7),
            ((4, 8, 10, 14, 24, 31), 2),
            ((5, 15, 18, 20, 35, 37), 3),
            ((6, 7, 11, 13, 22, 28), 5),
            ((6, 11, 12, 17, 21, 22), 8),
            ((9, 19, 29, 32, 33, 38), 2),
            ((10, 15, 19, 26, 27, 30), 1),
            ((10, 24, 29, 31, 32, 33), 7),
            ((16, 20, 27, 34, 35, 36), 1),
            ((20, 23, 30, 34, 35, 37), 6),
        ),
        tickets_sha256='7bcd73675e87e8a8c61de259b05b2ce035946b5d1075fd15a47330a2a06f2856',
        exact_probability=Fraction(
            '3098485/3155064',
        ),
        random_probability=Fraction(
            '921890872114064625163514278028277237609033769275841558729047542876999080131746095238530/1046038902702474864565890091918033531332245168114410712159668398571976401469436787812421',
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.POWER_LOTTO,
        strategy_id='research_power_fixed_best_known_layout_k18_r1',
        strategy_name='威力彩 固定排法參考 R1 K18、非預測',
        strategy_version='FIXED_BEST_KNOWN_LAYOUT_R1',
        ticket_count=18,
        tickets=(
            ((1, 2, 7, 13, 25, 28), 8),
            ((1, 2, 12, 17, 21, 25), 5),
            ((1, 7, 11, 12, 13, 17), 4),
            ((2, 6, 21, 22, 25, 28), 4),
            ((3, 5, 18, 19, 27, 37), 2),
            ((3, 9, 19, 26, 34, 38), 1),
            ((3, 20, 26, 27, 36, 37), 3),
            ((4, 8, 15, 16, 29, 34), 2),
            ((4, 14, 15, 24, 31, 38), 7),
            ((4, 23, 27, 34, 35, 37), 1),
            ((5, 9, 18, 19, 23, 35), 3),
            ((5, 16, 18, 20, 34, 36), 1),
            ((6, 7, 11, 13, 22, 28), 5),
            ((6, 11, 12, 17, 21, 22), 8),
            ((8, 10, 29, 30, 32, 33), 7),
            ((8, 16, 24, 30, 32, 38), 6),
            ((9, 20, 23, 26, 35, 36), 2),
            ((10, 14, 15, 29, 31, 33), 6),
        ),
        tickets_sha256='51907598be0656855ac5b3c23f5653db83cec9cd47210df41781b1901debd0e8',
        exact_probability=Fraction(
            '82527/83657',
        ),
        random_probability=Fraction(
            '123115748932801524296963551861027678923093732910780843338719636088868374780720302254121963920/137513320188170048170696477373636606062468282045488546631222167344670589713573629562608677081',
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.POWER_LOTTO,
        strategy_id='research_power_fixed_best_known_layout_k19_r1',
        strategy_name='威力彩 固定排法參考 R1 K19、非預測',
        strategy_version='FIXED_BEST_KNOWN_LAYOUT_R1',
        ticket_count=19,
        tickets=(
            ((1, 3, 29, 32, 36, 38), 1),
            ((1, 4, 5, 11, 12, 13), 2),
            ((1, 6, 7, 9, 10, 13), 3),
            ((2, 3, 4, 5, 9, 11), 3),
            ((2, 3, 6, 7, 8, 10), 2),
            ((2, 4, 6, 10, 12, 26), 1),
            ((5, 7, 8, 11, 13, 26), 1),
            ((8, 12, 27, 30, 31, 33), 3),
            ((9, 26, 28, 34, 35, 37), 2),
            ((14, 16, 17, 18, 20, 23), 6),
            ((14, 17, 19, 21, 22, 23), 4),
            ((14, 18, 22, 23, 24, 25), 5),
            ((15, 16, 17, 19, 20, 21), 5),
            ((15, 16, 18, 20, 24, 25), 4),
            ((15, 19, 21, 22, 24, 25), 6),
            ((27, 31, 32, 34, 37, 38), 8),
            ((27, 32, 33, 34, 35, 36), 7),
            ((28, 29, 30, 31, 37, 38), 7),
            ((28, 29, 30, 33, 35, 36), 8),
        ),
        tickets_sha256='f035169b7a66baa8d03b260e3f008a34a2f93bff8b6e1380df58a8ff5e37d50c',
        exact_probability=Fraction(
            '1988225/2007768',
        ),
        random_probability=Fraction(
            '16407937849200679620407248507392871980297736988280782770152286289031101726358169694637586685751010/18077638585257022702567929612015641869578142825981969828687097341297740394336102915930099297745341',
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.POWER_LOTTO,
        strategy_id='research_power_fixed_best_known_layout_k20_r1',
        strategy_name='威力彩 固定排法參考 R1 K20、非預測',
        strategy_version='FIXED_BEST_KNOWN_LAYOUT_R1',
        ticket_count=20,
        tickets=(
            ((1, 2, 7, 13, 24, 28), 8),
            ((1, 2, 12, 21, 25, 28), 5),
            ((1, 7, 11, 12, 13, 21), 4),
            ((2, 6, 22, 24, 25, 28), 4),
            ((3, 5, 9, 17, 27, 35), 2),
            ((3, 5, 16, 19, 36, 37), 3),
            ((3, 18, 19, 26, 31, 34), 6),
            ((4, 8, 10, 16, 36, 37), 7),
            ((4, 9, 17, 29, 32, 33), 6),
            ((4, 15, 20, 26, 32, 38), 2),
            ((5, 8, 18, 20, 23, 37), 1),
            ((6, 7, 11, 13, 22, 24), 5),
            ((6, 11, 12, 21, 22, 25), 8),
            ((8, 10, 18, 31, 34, 35), 3),
            ((9, 10, 14, 19, 30, 38), 1),
            ((9, 20, 27, 29, 33, 38), 7),
            ((14, 15, 17, 23, 30, 32), 7),
            ((14, 15, 27, 30, 35, 38), 6),
            ((14, 23, 26, 29, 30, 33), 2),
            ((15, 16, 27, 31, 34, 36), 1),
        ),
        tickets_sha256='f59ad1d834b80df8d9fee2cfef65ed800159e8619053ff70a01c15300cf15cb2',
        exact_probability=Fraction(
            '10963291/11042724',
        ),
        random_probability=Fraction(
            '2182867581995283297921026246340981048986874288642371371283693931041927897015749531824572803655305712800/2376504446056473461502282594725188295816612234046415735649034503584342249979818425431086783780900273201',
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.BIG_LOTTO,
        strategy_id='research_biglotto_fixed_best_known_layout_k9_r1',
        strategy_name='大樂透 固定排法參考 R1 K9、非預測',
        strategy_version='FIXED_BEST_KNOWN_LAYOUT_R1',
        ticket_count=9,
        tickets=(
            (1, 2, 3, 4, 12, 17),
            (5, 6, 7, 8, 13, 18),
            (9, 10, 11, 12, 13, 19),
            (14, 15, 16, 17, 18, 19),
            (20, 21, 22, 23, 24, 25),
            (26, 27, 28, 29, 30, 31),
            (32, 33, 34, 35, 36, 37),
            (38, 39, 40, 41, 42, 43),
            (44, 45, 46, 47, 48, 49),
        ),
        tickets_sha256='b00e0ac47b1befa7c8049f3ce8d0dcb74721e83b133a073b9415ad4079eea4d4',
        exact_probability=Fraction(
            '960340/3579191',
        ),
        random_probability=Fraction(
            '930419574768121183752191742167491238998310021359/3775192178944317538375615360733796208136357258991',
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.BIG_LOTTO,
        strategy_id='research_biglotto_fixed_best_known_layout_k11_r1',
        strategy_name='大樂透 固定排法參考 R1 K11、非預測',
        strategy_version='FIXED_BEST_KNOWN_LAYOUT_R1',
        ticket_count=11,
        tickets=(
            (1, 25, 26, 30, 39, 45),
            (2, 9, 11, 13, 32, 43),
            (2, 10, 12, 14, 21, 38),
            (3, 6, 8, 17, 32, 36),
            (3, 11, 27, 31, 41, 47),
            (4, 5, 19, 20, 46, 49),
            (6, 13, 22, 29, 37, 47),
            (7, 15, 18, 33, 34, 40),
            (8, 9, 24, 37, 41, 48),
            (12, 24, 27, 29, 36, 43),
            (16, 23, 28, 35, 42, 44),
        ),
        tickets_sha256='16d8406b496498b01a1989db992019305ca5b24c213493b5024c6ba451427cf9',
        exact_probability=Fraction(
            '27329833/85900584',
        ),
        random_probability=Fraction(
            '68827831168234865829913485866865386324647447061834425678543/235404311221988369872525806296006773303839724819707928687311',
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.BIG_LOTTO,
        strategy_id='research_biglotto_fixed_best_known_layout_k12_r1',
        strategy_name='大樂透 固定排法參考 R1 K12、非預測',
        strategy_version='FIXED_BEST_KNOWN_LAYOUT_R1',
        ticket_count=12,
        tickets=(
            (1, 2, 3, 13, 38, 45),
            (1, 10, 23, 30, 41, 44),
            (2, 10, 17, 25, 28, 48),
            (3, 11, 15, 31, 41, 48),
            (4, 5, 8, 21, 26, 42),
            (4, 12, 27, 32, 37, 46),
            (6, 7, 9, 18, 24, 29),
            (11, 25, 30, 34, 43, 45),
            (13, 17, 19, 23, 31, 43),
            (14, 20, 33, 36, 39, 42),
            (15, 19, 28, 34, 38, 44),
            (16, 22, 35, 40, 47, 49),
        ),
        tickets_sha256='c425efbdcbba7abd876dced95d925c52946f952054ff07d1b438116b10b7c5d7',
        exact_probability=Fraction(
            '29455477/85900584',
        ),
        random_probability=Fraction(
            '18474536163186557413998877093897656264476215768048340575369418945/58783045959553937829238291615982147368475121524454086580437117121',
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.BIG_LOTTO,
        strategy_id='research_biglotto_fixed_best_known_layout_k13_r1',
        strategy_name='大樂透 固定排法參考 R1 K13、非預測',
        strategy_version='FIXED_BEST_KNOWN_LAYOUT_R1',
        ticket_count=13,
        tickets=(
            (1, 11, 33, 41, 45, 48),
            (2, 5, 16, 21, 37, 49),
            (2, 8, 9, 15, 25, 40),
            (3, 6, 13, 22, 23, 24),
            (4, 10, 24, 34, 44, 47),
            (5, 15, 18, 32, 36, 38),
            (6, 19, 27, 30, 31, 44),
            (7, 8, 14, 16, 32, 43),
            (7, 9, 12, 21, 26, 38),
            (10, 17, 20, 29, 30, 35),
            (12, 18, 28, 37, 40, 43),
            (13, 27, 34, 39, 42, 46),
            (14, 25, 26, 28, 36, 49),
        ),
        tickets_sha256='fb33b4119910062dc71298a365b002986350b57b9b61c121fdd5408a16f2e2e6',
        exact_probability=Fraction(
            '716941/1952286',
        ),
        random_probability=Fraction(
            '4924839372061601921636459032835468675201427858246379184289241213377199/14678773189606173369276923037718518001529291070992954414087532953402031',
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.BIG_LOTTO,
        strategy_id='research_biglotto_fixed_best_known_layout_k14_r1',
        strategy_name='大樂透 固定排法參考 R1 K14、非預測',
        strategy_version='FIXED_BEST_KNOWN_LAYOUT_R1',
        ticket_count=14,
        tickets=(
            (1, 2, 7, 14, 15, 25),
            (1, 3, 8, 27, 38, 39),
            (2, 6, 17, 24, 27, 41),
            (3, 18, 19, 25, 31, 41),
            (4, 5, 11, 12, 16, 28),
            (5, 9, 21, 32, 36, 47),
            (6, 13, 14, 18, 26, 38),
            (7, 8, 17, 19, 26, 43),
            (9, 20, 28, 30, 37, 49),
            (10, 22, 23, 29, 40, 46),
            (11, 21, 33, 37, 44, 45),
            (12, 34, 35, 36, 44, 49),
            (13, 15, 24, 31, 39, 43),
            (16, 30, 32, 34, 42, 48),
        ),
        tickets_sha256='5f0165762d15ea03d300c7d20c691187d129a86d0d674b9ee12396c369d0e4d1',
        exact_probability=Fraction(
            '8408849/21475146',
        ),
        random_probability=Fraction(
            '1305174718912676670172574967842118806596411806681879872439161709492285666017/3665451131949747158215509728671728848679880802628721639696211941326974563041',
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.BIG_LOTTO,
        strategy_id='research_biglotto_fixed_best_known_layout_k15_r1',
        strategy_name='大樂透 固定排法參考 R1 K15、非預測',
        strategy_version='FIXED_BEST_KNOWN_LAYOUT_R1',
        ticket_count=15,
        tickets=(
            (1, 2, 7, 14, 15, 25),
            (1, 3, 8, 27, 38, 39),
            (2, 6, 17, 24, 27, 41),
            (3, 19, 22, 25, 31, 41),
            (4, 20, 23, 29, 40, 46),
            (5, 9, 21, 32, 36, 47),
            (5, 11, 12, 16, 18, 28),
            (6, 10, 14, 22, 26, 38),
            (7, 8, 17, 19, 26, 43),
            (9, 13, 28, 30, 37, 49),
            (10, 15, 24, 31, 39, 43),
            (11, 21, 33, 37, 44, 45),
            (12, 34, 35, 36, 44, 49),
            (13, 18, 35, 45, 47, 48),
            (16, 30, 32, 34, 42, 48),
        ),
        tickets_sha256='3cda95ef72ba80fe274090ea91ca217439a0ed4338474427bf7fa1cd181f4c46',
        exact_probability=Fraction(
            '2976525/7158382',
        ),
        random_probability=Fraction(
            '344159060630766921787547710561275385329259720528012044845785250880878456431869583/915303467610303312625153149856346082532701715105220709370180780080700145111531151',
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.BIG_LOTTO,
        strategy_id='research_biglotto_fixed_best_known_layout_k16_r1',
        strategy_name='大樂透 固定排法參考 R1 K16、非預測',
        strategy_version='FIXED_BEST_KNOWN_LAYOUT_R1',
        ticket_count=16,
        tickets=(
            (1, 3, 5, 6, 7, 42),
            (1, 4, 12, 26, 36, 48),
            (2, 8, 14, 18, 25, 49),
            (2, 11, 22, 33, 39, 41),
            (3, 15, 21, 43, 44, 45),
            (4, 9, 19, 20, 42, 45),
            (5, 20, 21, 36, 37, 47),
            (6, 15, 29, 34, 40, 48),
            (7, 9, 17, 26, 34, 43),
            (8, 13, 27, 32, 38, 39),
            (10, 14, 16, 27, 30, 33),
            (10, 24, 28, 38, 41, 49),
            (11, 13, 18, 24, 30, 35),
            (12, 23, 31, 40, 46, 47),
            (16, 22, 25, 28, 32, 35),
            (17, 19, 29, 31, 37, 44),
        ),
        tickets_sha256='b6979f86059cd0308522d7a491f4d6f76ed91c4479b687067f8ca77260f6ce59',
        exact_probability=Fraction(
            '1348445/3067878',
        ),
        random_probability=Fraction(
            '90354678310714275571274178792278239164640177248857661498594933827900462065863689699585/228561344200436450498939618203778036615323477980639768557537212774731713935945555247361',
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.BIG_LOTTO,
        strategy_id='research_biglotto_fixed_best_known_layout_k17_r1',
        strategy_name='大樂透 固定排法參考 R1 K17、非預測',
        strategy_version='FIXED_BEST_KNOWN_LAYOUT_R1',
        ticket_count=17,
        tickets=(
            (1, 3, 9, 14, 18, 23),
            (1, 22, 24, 39, 44, 49),
            (2, 4, 11, 35, 37, 47),
            (2, 13, 28, 29, 33, 40),
            (3, 8, 16, 19, 32, 45),
            (4, 12, 25, 36, 40, 46),
            (5, 8, 10, 24, 27, 43),
            (5, 15, 18, 21, 42, 49),
            (6, 13, 17, 38, 46, 47),
            (6, 29, 35, 36, 41, 48),
            (7, 9, 19, 27, 34, 39),
            (7, 20, 23, 26, 32, 43),
            (9, 10, 16, 21, 30, 44),
            (10, 14, 15, 20, 34, 45),
            (11, 12, 17, 28, 31, 41),
            (14, 22, 26, 27, 30, 42),
            (25, 31, 33, 37, 38, 48),
        ),
        tickets_sha256='e6d9d8b94b16f4c3b9943ad44e80575fa2533989cd3db16dc4ca3755c67f5a8b',
        exact_probability=Fraction(
            '6597775/14316764',
        ),
        random_probability=Fraction(
            '23630756396308435157194372641610073314537794532345439415934204395078911028632750557391830639/57074281821635186490540711001283617301249041010023537246271174939191031018658900546373762671',
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.BIG_LOTTO,
        strategy_id='research_biglotto_fixed_best_known_layout_k18_r1',
        strategy_name='大樂透 固定排法參考 R1 K18、非預測',
        strategy_version='FIXED_BEST_KNOWN_LAYOUT_R1',
        ticket_count=18,
        tickets=(
            (1, 5, 8, 17, 19, 33),
            (1, 6, 7, 15, 35, 48),
            (2, 11, 13, 41, 45, 47),
            (2, 16, 27, 36, 39, 43),
            (3, 4, 7, 19, 30, 34),
            (3, 6, 17, 20, 25, 37),
            (4, 8, 15, 25, 29, 32),
            (5, 32, 34, 37, 44, 48),
            (9, 10, 12, 38, 39, 45),
            (9, 11, 14, 16, 24, 31),
            (9, 22, 40, 41, 42, 43),
            (10, 11, 18, 23, 27, 40),
            (10, 14, 21, 28, 43, 47),
            (12, 13, 14, 22, 27, 46),
            (12, 16, 26, 40, 47, 49),
            (18, 24, 26, 28, 38, 42),
            (20, 29, 30, 33, 35, 44),
            (21, 23, 31, 36, 46, 49),
        ),
        tickets_sha256='a35d24830403dd0765e219603d1aef286370238ad76c6a93abb1b54789571ef1',
        exact_probability=Fraction(
            '41316509/85900584',
        ),
        random_probability=Fraction(
            '6159344818490926112593597835891009838919838434492486040123020559034992527273824887701712773370657/14252075987962344053739411484841533359912199279653987509303621365240331546700332714335538650338081',
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.BIG_LOTTO,
        strategy_id='research_biglotto_fixed_best_known_layout_k19_r1',
        strategy_name='大樂透 固定排法參考 R1 K19、非預測',
        strategy_version='FIXED_BEST_KNOWN_LAYOUT_R1',
        ticket_count=19,
        tickets=(
            (1, 6, 19, 25, 28, 33),
            (1, 12, 18, 20, 36, 42),
            (2, 6, 10, 11, 18, 39),
            (2, 13, 16, 17, 22, 42),
            (3, 4, 7, 40, 48, 49),
            (3, 24, 35, 38, 43, 45),
            (4, 5, 32, 34, 35, 46),
            (5, 7, 8, 37, 38, 41),
            (8, 9, 30, 40, 45, 46),
            (9, 34, 41, 43, 47, 49),
            (10, 13, 15, 31, 33, 36),
            (10, 14, 16, 19, 20, 21),
            (11, 12, 14, 15, 22, 25),
            (11, 17, 19, 27, 29, 36),
            (12, 16, 23, 27, 33, 39),
            (13, 14, 18, 27, 28, 44),
            (15, 17, 20, 26, 28, 39),
            (21, 23, 26, 29, 31, 44),
            (24, 30, 32, 37, 47, 48),
        ),
        tickets_sha256='455182e6c33fcb170bf3e68c47157bead49e4cdaa78d4e73a51032f079279bc5',
        exact_probability=Fraction(
            '6148553/12271512',
        ),
        random_probability=Fraction(
            '1600604873179032239768975902890918554180261732287806426420456450448348084259221565524935238554241350223/3558900147030064896003322181291264136837035194321676874935716594735528430858086782429441691914572544591',
        ),
    ),
    FixedLayoutReferenceSpec(
        lottery_type=LotteryType.BIG_LOTTO,
        strategy_id='research_biglotto_fixed_best_known_layout_k20_r1',
        strategy_name='大樂透 固定排法參考 R1 K20、非預測',
        strategy_version='FIXED_BEST_KNOWN_LAYOUT_R1',
        ticket_count=20,
        tickets=(
            (1, 2, 3, 4, 5, 21),
            (1, 6, 7, 8, 9, 22),
            (1, 11, 14, 18, 19, 26),
            (2, 7, 14, 16, 17, 24),
            (2, 10, 11, 12, 13, 22),
            (3, 6, 10, 14, 15, 23),
            (3, 8, 13, 17, 20, 26),
            (4, 6, 12, 19, 20, 24),
            (4, 8, 10, 16, 18, 25),
            (5, 7, 11, 15, 20, 25),
            (5, 9, 12, 17, 18, 23),
            (9, 13, 15, 16, 19, 21),
            (27, 29, 30, 31, 32, 33),
            (27, 34, 35, 36, 37, 38),
            (27, 39, 40, 41, 42, 43),
            (28, 29, 34, 39, 44, 45),
            (28, 30, 35, 40, 46, 47),
            (28, 31, 36, 41, 48, 49),
            (32, 37, 42, 44, 46, 48),
            (33, 38, 43, 45, 47, 49),
        ),
        tickets_sha256='eaed652900d101881b678a1515d2a366bff9de6723dbec2ec9c82fe0d0d7844c',
        exact_probability=Fraction(
            '1864666/3579191',
        ),
        random_probability=Fraction(
            '414824307658003951024986004072550434091261539519380215244453046353103065367317105610252033732640161606805825/888696514615024535245885585212422858873712895409260254117072726588003539998003708527238314329679824682363201',
        ),
    ),
)


def _power_ticket(ticket: LayoutTicket) -> PowerTicket:
    if (
        type(ticket) is not tuple
        or len(ticket) != 2
        or type(ticket[0]) is not tuple
        or type(ticket[1]) is not int
    ):
        raise ValueError(
            "Power Lotto reference tickets must contain six numbers and a second-zone number"
        )
    numbers = ticket[0]
    return numbers, ticket[1]


def _main_ticket(ticket: LayoutTicket) -> MainTicket:
    if type(ticket) is not tuple or not all(type(number) is int for number in ticket):
        raise ValueError("main-zone reference tickets must contain only integers")
    return cast(MainTicket, ticket)


def _ticket_payload(
    lottery_type: LotteryType, tickets: tuple[LayoutTicket, ...]
) -> list[object]:
    if lottery_type is LotteryType.POWER_LOTTO:
        payload: list[object] = [
            [list(numbers), special_number]
            for numbers, special_number in (_power_ticket(ticket) for ticket in tickets)
        ]
    else:
        payload = [list(_main_ticket(ticket)) for ticket in tickets]
    # Keep the project-wide JSON round-trip before data is hashed.
    return cast(list[object], json.loads(json.dumps(payload)))


def ticket_group_sha256(
    lottery_type: LotteryType, tickets: tuple[LayoutTicket, ...]
) -> str:
    """Hash the exact ticket order with compact canonical JSON encoding."""

    payload = _ticket_payload(lottery_type, tickets)
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def verify_ticket_group_sha256(
    lottery_type: LotteryType,
    tickets: tuple[LayoutTicket, ...],
    expected_sha256: str,
) -> None:
    actual = ticket_group_sha256(lottery_type, tickets)
    if actual != expected_sha256:
        raise ValueError(
            f"fixed-layout ticket SHA-256 mismatch: expected {expected_sha256}, got {actual}"
        )


def _validate_spec(spec: FixedLayoutReferenceSpec) -> None:
    if len(spec.tickets) != spec.ticket_count:
        raise ValueError(f"{spec.strategy_id}: ticket count does not match its identity")
    payload = _ticket_payload(spec.lottery_type, spec.tickets)
    encoded_tickets = [json.dumps(ticket, separators=(",", ":")) for ticket in payload]
    if len(set(encoded_tickets)) != spec.ticket_count:
        raise ValueError(f"{spec.strategy_id}: duplicate ticket in fixed portfolio")
    if spec.lottery_type is LotteryType.POWER_LOTTO:
        for ticket in spec.tickets:
            numbers, special_number = _power_ticket(ticket)
            if (
                len(numbers) != 6
                or tuple(sorted(numbers)) != numbers
                or len(set(numbers)) != 6
                or any(not 1 <= number <= 38 for number in numbers)
                or not 1 <= special_number <= 8
            ):
                raise ValueError(f"{spec.strategy_id}: illegal Power Lotto ticket")
    else:
        expected_size, max_number = (
            (5, 39)
            if spec.lottery_type is LotteryType.DAILY_539
            else (6, 49)
            if spec.lottery_type is LotteryType.BIG_LOTTO
            else (0, 0)
        )
        if expected_size == 0:
            raise ValueError(f"{spec.strategy_id}: unsupported lottery type")
        for ticket in spec.tickets:
            numbers = _main_ticket(ticket)
            if (
                len(numbers) != expected_size
                or tuple(sorted(numbers)) != numbers
                or len(set(numbers)) != expected_size
                or any(not 1 <= number <= max_number for number in numbers)
            ):
                raise ValueError(f"{spec.strategy_id}: illegal main-zone ticket")
    verify_ticket_group_sha256(spec.lottery_type, spec.tickets, spec.tickets_sha256)


@dataclass(frozen=True, slots=True)
class FixedLayoutReferenceImplementation:
    """Native replay implementation that emits one stored portfolio unchanged."""

    strategy_id: str
    strategy_name: str
    strategy_version: str
    lottery_type: LotteryType
    native_ticket_count: int
    tickets: tuple[LayoutTicket, ...]
    tickets_sha256: str
    min_history: int = 0

    def __post_init__(self) -> None:
        spec = FixedLayoutReferenceSpec(
            lottery_type=self.lottery_type,
            strategy_id=self.strategy_id,
            strategy_name=self.strategy_name,
            strategy_version=self.strategy_version,
            ticket_count=self.native_ticket_count,
            tickets=self.tickets,
            tickets_sha256=self.tickets_sha256,
            exact_probability=Fraction(0),
            random_probability=Fraction(0),
        )
        _validate_spec(spec)

    def get_bets_with_emission(
        self,
        history: tuple[CausalDrawRow, ...],
        lottery_type: LotteryType,
    ) -> tuple[BetAdapterExecution, ...]:
        del history
        if lottery_type is not self.lottery_type:
            raise ValueError(f"{self.strategy_id}: lottery type does not match fixed layout")
        if lottery_type is LotteryType.POWER_LOTTO:
            return tuple(
                BetAdapterExecution(
                    emitted_main_numbers=numbers,
                    legal_main_numbers=numbers,
                    special_number=special_number,
                )
                for numbers, special_number in (_power_ticket(ticket) for ticket in self.tickets)
            )
        return tuple(
            BetAdapterExecution(
                emitted_main_numbers=numbers,
                legal_main_numbers=numbers,
                special_number=None,
            )
            for numbers in (_main_ticket(ticket) for ticket in self.tickets)
        )


def fixed_layout_reference_bindings(
    lottery_type: LotteryType,
) -> tuple[ReplayStrategyBinding, ...]:
    """Return all immutable STR4 fixed-layout references for one lottery."""

    source_sha256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    bindings: list[ReplayStrategyBinding] = []
    for spec in FIXED_LAYOUT_REFERENCE_SPECS:
        if spec.lottery_type is not lottery_type:
            continue
        _validate_spec(spec)
        fingerprint_payload = {
            "contract": "FIXED_LAYOUT_REFERENCE_PORTFOLIO_V1",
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


__all__ = [
    "FIXED_LAYOUT_REFERENCE_SPECS",
    "FixedLayoutReferenceImplementation",
    "FixedLayoutReferenceSpec",
    "fixed_layout_reference_bindings",
    "ticket_group_sha256",
    "verify_ticket_group_sha256",
]
