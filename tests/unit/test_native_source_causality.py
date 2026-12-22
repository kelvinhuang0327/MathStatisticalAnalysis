"""Native producers ignore later draws; the two non-causal ledgers stay unbound."""

# pyright: reportPrivateUsage=false

import ast
import random
from datetime import date, timedelta
from pathlib import Path

import pytest

import lottolab
from lottolab.application import legacy_source_native_portfolios_wave8 as wave8
from lottolab.application import native_source_replay as replay
from lottolab.application.historical_replay_adapters import BigLottoReplayAdapter
from lottolab.application.replay_strategy_inventory import load_replay_strategy_inventory
from lottolab.application.selection_ledger_replay import (
    CAUSALITY_REJECTED,
    ledger_specs,
    selection_ledger_bindings,
)
from lottolab.application.use_cases.historical_replay_controller import HistoricalReplayController
from lottolab.domain.biglotto_full_strategy_catalog import load_full_strategy_catalog
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import (
    HistoricalReplayMode,
    HistoricalReplayRequest,
    ReplayCellStatus,
    ReplayDraw,
    ReplaySourceSnapshot,
    ReplayTargetRecord,
)
from lottolab.domain.replay_strategy_inventory import ReplayExecutionCapability
from lottolab.interfaces.cli.replay_backfill import execution_source_files

_SPECS = replay.native_source_specs()


def _draws(count: int, *, seed: int, start: int = 0) -> tuple[ReplayDraw, ...]:
    generator = random.Random(seed)
    draws: list[ReplayDraw] = []
    for index in range(start, start + count):
        numbers = generator.sample(range(1, 50), 7)
        draws.append(
            ReplayDraw(
                LotteryType.BIG_LOTTO,
                f"{100000001 + index}",
                date(2000, 1, 1) + timedelta(days=index),
                tuple(sorted(numbers[:6])),
                numbers[6],
            )
        )
    return tuple(draws)


def _spec(name: str) -> replay.NativeSourceSpec:
    return next(spec for spec in _SPECS if spec.source_path == f"tools/{name}.py")


def _record(
    spec: replay.NativeSourceSpec,
    history: tuple[ReplayDraw, ...],
    official: tuple[ReplayDraw, ...],
) -> ReplayTargetRecord:
    replay._produce_checked.cache_clear()
    binding = next(
        item
        for item in replay.native_source_bindings()
        if item.strategy.strategy_id == spec.strategy_id
    )
    result = HistoricalReplayController(BigLottoReplayAdapter((binding,))).execute(
        HistoricalReplayRequest(
            LotteryType.BIG_LOTTO,
            HistoricalReplayMode.INCREMENTAL_REFRESH,
            ReplaySourceSnapshot(LotteryType.BIG_LOTTO, history, official),
            (binding.strategy,),
        )
    )
    return result.records[0]


@pytest.mark.parametrize("spec", _SPECS, ids=lambda spec: spec.source_path)
def test_later_draws_do_not_change_a_producer_portfolio(spec: replay.NativeSourceSpec) -> None:
    # The research_cluster source emits an illegal ticket on most histories; seed 4
    # is one where it completes.
    seed = 4 if "research_cluster" in spec.source_path else 7
    history = _draws(spec.minimum_history + 40, seed=seed)
    target = _draws(1, seed=8, start=len(history))
    first = _record(spec, history, target + _draws(3, seed=9, start=len(history) + 1))
    second = _record(spec, history, target + _draws(5, seed=10, start=len(history) + 1))

    assert first.status is ReplayCellStatus.COMPLETE, first.reason
    assert second.status is ReplayCellStatus.COMPLETE, second.reason
    assert first.tickets == second.tickets
    assert 0 < len(first.tickets) <= spec.max_ticket_count


def test_cluster_enhancements_is_independent_of_the_fixed_purchased_tickets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # wave8 also ports optimize_3rd_bet, which builds on two hand-written purchased
    # tickets of unproven date.  That one stays unbound; this one must not read them.
    spec = _spec("research_cluster_enhancements")
    history = _draws(spec.minimum_history + 40, seed=4)
    target = _draws(1, seed=8, start=len(history))
    before = _record(spec, history, target)
    monkeypatch.setattr(wave8, "_FROZEN_PURCHASED_BET_1", (2, 3, 4, 5, 6, 7))
    monkeypatch.setattr(wave8, "_FROZEN_PURCHASED_BET_2", (8, 9, 10, 11, 12, 13))
    after = _record(spec, history, target)

    assert before.status is ReplayCellStatus.COMPLETE, before.reason
    assert after.tickets == before.tickets
    assert "tools/optimize_3rd_bet.py" not in {item.source_path for item in _SPECS}


def test_every_producer_keeps_its_catalog_identity_and_is_executable() -> None:
    catalog = {record.strategy_id: record for record in load_full_strategy_catalog().records}
    executable = {item.strategy_id for item in load_replay_strategy_inventory().executable_items}
    for spec in _SPECS:
        record = catalog[spec.strategy_id]
        assert (spec.strategy_version, spec.source_path, spec.source_sha256) == (
            record.strategy_version,
            record.source_path,
            record.source_sha256,
        )
        assert spec.strategy_id in executable


def test_non_causal_ledgers_are_not_executable() -> None:
    assert set(CAUSALITY_REJECTED) < {spec.strategy_id for spec in ledger_specs()}
    assert len(CAUSALITY_REJECTED) == 2
    assert not set(CAUSALITY_REJECTED) & {
        item.strategy.strategy_id for item in selection_ledger_bindings()
    }
    items = {
        item.strategy_id: item
        for item in load_replay_strategy_inventory().items
        if item.strategy_id in CAUSALITY_REJECTED
    }
    assert set(items) == set(CAUSALITY_REJECTED)
    for strategy_id, item in items.items():
        assert item.execution_capability is ReplayExecutionCapability.UNAVAILABLE
        assert item.adapter_mapping is None
        assert item.backfill_runnable is False
        assert item.execution_block_reason == CAUSALITY_REJECTED[strategy_id]


def test_execution_identity_covers_every_module_a_producer_imports() -> None:
    package = Path(lottolab.__file__).resolve().parent
    pending = [package / "application" / f"{spec.module}.py" for spec in _SPECS]
    seen: set[Path] = set()
    while pending:
        path = pending.pop()
        if path in seen:
            continue
        seen.add(path)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.ImportFrom) or node.module is None:
                continue
            for name in (node.module, *(f"{node.module}.{a.name}" for a in node.names)):
                if name.startswith("lottolab.application.legacy_") or name.startswith(
                    "lottolab.application.strategy_preserving"
                ):
                    candidate = package.parent / f"{name.replace('.', '/')}.py"
                    if candidate.is_file():
                        pending.append(candidate)
    assert seen <= set(execution_source_files())
