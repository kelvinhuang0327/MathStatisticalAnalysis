from __future__ import annotations

import json
import random
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

import pytest
import tools.msa_lookahead_check as check

from lottolab.application.historical_replay_adapters import ReplayStrategyBinding
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import (
    ReplayBehavior,
    ReplayDraw,
    ReplayStrategy,
    ReplayTicket,
)


@dataclass
class _Probe:
    strategy_id: str
    feed: dict[str, tuple[int, ...]]
    calls: int = 0
    strategy_version: str = "test"
    min_history: int = 20

    def get_replay_tickets(
        self, history: tuple[ReplayDraw, ...], target: ReplayDraw
    ) -> tuple[ReplayTicket, ...]:
        kind = self.strategy_id.removeprefix("msa_probe_")
        if kind == "future_file":
            numbers = self.feed[target.draw_number]
        elif kind == "total_count":
            start = max(0, len(self.feed) - 100)
            numbers = _top(history[min(start, max(0, len(history) - 30)):])
        elif kind == "stateful":
            self.calls += 1
            numbers = tuple((number - 1 + self.calls) % 49 + 1 for number in _top(history))
        else:
            numbers = _top(history)
        return (ReplayTicket(1, tuple(sorted(numbers))),)


def _top(history: tuple[ReplayDraw, ...]) -> tuple[int, ...]:
    frequency = [0] * 50
    for draw in history:
        for number in draw.main_numbers:
            frequency[number] += 1
    return tuple(sorted(range(1, 50), key=lambda number: (-frequency[number], number))[:6])


def _draws() -> tuple[ReplayDraw, ...]:
    rng = random.Random(527)
    values: list[ReplayDraw] = []
    for index in range(180):
        values.append(
            ReplayDraw(
                LotteryType.BIG_LOTTO,
                f"{index + 1:09}",
                date(2010, 1, 1) + timedelta(days=index),
                tuple(sorted(rng.sample(range(1, 50), 6))),
                rng.randint(1, 49),
            )
        )
    return tuple(values)


def _run_probe(kind: str, mode: str, draws: tuple[ReplayDraw, ...]) -> check.JsonObject:
    targets = [100, 125]
    mode_draws = check.altered_draws("BIG_LOTTO", draws, targets[0], 99) if mode == "B" else draws
    feed = {draw.draw_number: draw.main_numbers for draw in mode_draws}
    sid = f"msa_probe_{kind}"
    probe = _Probe(sid, feed)
    strategy = ReplayStrategy(
        strategy_id=sid,
        strategy_name=sid,
        strategy_version="test",
        behavior=ReplayBehavior.DETERMINISTIC,
        native_ticket_count=1,
        min_history=20,
    )
    return check.run_strategy(
        "BIG_LOTTO", ReplayStrategyBinding(strategy, probe), draws, targets, mode, 99
    )


def test_four_control_strategies_detect_three_lookahead_patterns() -> None:
    draws = _draws()
    outcomes: dict[str, object] = {}
    for kind in ("future_file", "total_count", "stateful", "causal_control"):
        results = {mode: _run_probe(kind, mode, draws) for mode in ("A", "B", "C")}
        outcomes[kind] = check.compare_modes(results)["outcome"]

    assert sum(value == "LOOKAHEAD_DIFFERENCE" for value in outcomes.values()) == 3
    assert sum(value == "CONFIRMED_NO_LOOKAHEAD" for value in outcomes.values()) == 1


def test_one_line_probe_test_detects_intentional_future_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    output = tmp_path / "probe.jsonl"
    monkeypatch.setattr(
        "sys.argv",
        ["msa_lookahead_check.py", "--lottery", "BIG_LOTTO", "--probe-test",
         "--output", str(output)],
    )

    assert check.main() == 0
    result = json.loads(output.read_text(encoding="utf-8"))
    assert result["strategy_id"] == "msa_lookahead_probe_future_file"
    assert result["outcome"] == "LOOKAHEAD_DIFFERENCE"
    assert result["post_endpoint_draws_read"] == 0
    assert '"LOOKAHEAD_DIFFERENCE"' in capsys.readouterr().out
