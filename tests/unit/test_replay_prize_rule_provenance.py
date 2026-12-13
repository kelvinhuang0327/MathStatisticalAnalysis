import hashlib
from datetime import date
from pathlib import Path
from types import ModuleType
from typing import cast

import pytest

import lottolab.application.historical_replay_adapters as adapters_module
import lottolab.application.use_cases.replay_backfill as backfill_module
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import (
    ReplayBehavior,
    ReplayDraw,
    ReplayEvaluation,
    ReplayStrategy,
    ReplayTicket,
)
from lottolab.domain.lottery_rules import BIG_LOTTO_RULE_CONTRACT
from lottolab.domain.prize_evaluation import (
    DAILY_FIVE39_PRIZE_RULE_CONTRACT,
    POWER_LOTTO_PRIZE_RULE_CONTRACT,
)

adapters = cast(ModuleType, adapters_module)
backfill = cast(ModuleType, backfill_module)
big_lotto_prize_rule = BIG_LOTTO_RULE_CONTRACT.prize_rule
assert big_lotto_prize_rule is not None


@pytest.mark.parametrize(
    ("lottery", "main", "special", "version"),
    [
        (
            LotteryType.BIG_LOTTO,
            (1, 2, 3, 4, 5, 6),
            7,
            big_lotto_prize_rule.schema_version,
        ),
        (
            LotteryType.DAILY_539,
            (1, 2, 3, 4, 5),
            None,
            DAILY_FIVE39_PRIZE_RULE_CONTRACT.schema_version,
        ),
        (
            LotteryType.POWER_LOTTO,
            (1, 2, 3, 4, 5, 6),
            1,
            POWER_LOTTO_PRIZE_RULE_CONTRACT.schema_version,
        ),
    ],
)
def test_ticket_evaluation_retains_its_prize_rule_version(
    lottery: LotteryType, main: tuple[int, ...], special: int | None, version: str
) -> None:
    strategy = ReplayStrategy(
        strategy_id="example",
        strategy_name="example",
        strategy_version="v1",
        behavior=ReplayBehavior.DETERMINISTIC,
        native_ticket_count=1,
        min_history=0,
    )
    target = ReplayDraw(lottery, "114000001", date(2025, 1, 1), main, special)
    ticket = ReplayTicket(1, main, special if lottery is LotteryType.POWER_LOTTO else None)
    result = adapters._PrizeEvaluatingAdapter().evaluate(strategy, ticket, target)
    assert result.prize_rule_version == version
    assert backfill._evaluation_payload(result)["prize_rule_version"] == version


def test_legacy_evaluation_omits_unknown_version() -> None:
    result = ReplayEvaluation(0, False, False, None)
    assert "prize_rule_version" not in backfill._evaluation_payload(result)


@pytest.mark.parametrize("lottery", list(LotteryType))
def test_run_scoring_metadata_uses_the_observed_ticket_version(
    lottery: LotteryType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    main = (1, 2, 3, 4, 5) if lottery is LotteryType.DAILY_539 else (1, 2, 3, 4, 5, 6)
    special = None if lottery is LotteryType.DAILY_539 else 7
    draw = ReplayDraw(lottery, "114000001", date(2025, 1, 1), main, special)
    scorer = (
        backfill.era_scorer if lottery is LotteryType.BIG_LOTTO else backfill.prize_evaluation
    )
    scorer_file = tmp_path / "synthetic_scorer.py"
    scorer_file.write_text("# synthetic scorer\n")
    monkeypatch.setattr(scorer, "__file__", str(scorer_file))
    metadata = backfill.ranking_scoring_metadata(lottery, (draw,), "observed-ticket-version")
    assert metadata["prize_rule_version"] == "observed-ticket-version"
    if lottery is LotteryType.BIG_LOTTO:
        assert metadata["rule"] == "RULE_O"
        assert metadata["rule_boundary_exclusive"] == 103000081
        assert metadata["scorer_version"] == "rule-o-era-scorer-v1"
    else:
        assert metadata["rule"] == f"{lottery.value}_RULE_CURRENT_ALL_DRAWS"
        assert metadata["rule_boundary_exclusive"] == 114000001
    expected_hash = hashlib.sha256(scorer_file.read_bytes()).hexdigest()
    assert metadata["scorer_sha256"] == expected_hash
