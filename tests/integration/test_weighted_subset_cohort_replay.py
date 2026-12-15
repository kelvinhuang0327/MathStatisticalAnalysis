from __future__ import annotations

import csv
import hashlib
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from typing import cast
from unittest.mock import Mock

import pytest

from lottolab.application.historical_replay_adapters import (
    BigLottoReplayAdapter,
    binding_from_implementation,
)
from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.application.replay_strategy_inventory import load_replay_strategy_inventory
from lottolab.application.use_cases.replay_backfill import (
    BackfillSelection,
    BackfillStore,
    JsonObject,
    ReplayBackfill,
)
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw
from lottolab.interfaces.cli import replay_backfill as cli
from lottolab.strategies.adapters import biglotto_causal_weighted_subset_odds as weighted


def synthetic_draws() -> tuple[ReplayDraw, ...]:
    start = date(2018, 1, 1)
    result: list[ReplayDraw] = []
    for index in range(1317):
        numbers = tuple(sorted(((index * 7 + j) % 49) + 1 for j in range(6)))
        result.append(
            ReplayDraw(
                lottery_type=LotteryType.BIG_LOTTO,
                draw_number=str(100000000 + index),
                draw_date=start + timedelta(days=index),
                main_numbers=numbers,
                special_number=next(n for n in range(1, 50) if n not in numbers),
            )
        )
    return tuple(result)


def test_pinned_csv_cohort_and_runner_reject_wrong_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    draws = synthetic_draws()
    csv_path = tmp_path / "cohort.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(
            stream, fieldnames=["evaluated_K", "target_draw_id", "draw_date", "phase"]
        )
        writer.writeheader()
        for k in (2, 3):
            for index, draw in enumerate(draws):
                writer.writerow(
                    {
                        "evaluated_K": k,
                        "target_draw_id": draw.draw_number,
                        "draw_date": draw.draw_date.isoformat(),
                        "phase": "WARMUP" if index < 878 else "EVALUATION",
                    }
                )
    digest = hashlib.sha256("".join(f"{draw.draw_number}\n" for draw in draws).encode()).hexdigest()
    monkeypatch.setattr(
        cli, "COHORT_INPUT_SHA256", hashlib.sha256(csv_path.read_bytes()).hexdigest()
    )
    monkeypatch.setattr(cli, "COHORT_DRAW_IDS_SHA256", digest)
    monkeypatch.setattr(weighted, "COHORT_DRAW_IDS_SHA256", digest)
    outsider = replace(draws[0], draw_number="999999999", draw_date=date(2010, 1, 1))
    assert cli.weighted_subset_cohort((outsider, *draws), csv_path) == draws
    binding = binding_from_implementation(weighted.BigLottoCausalWeightedSubsetOddsK2Adapter())

    def runner(source: tuple[ReplayDraw, ...]) -> ReplayBackfill:
        return ReplayBackfill(
            adapter=BigLottoReplayAdapter((binding,)),
            strategies=(binding.strategy,),
            draws=source,
            source_identity="synthetic",
            store=cast(BackfillStore, None),
            execution_version="synthetic",
        )

    worker = runner(draws)
    assert worker.manifest(BackfillSelection(latest=1))["target_draw_count"] == 1
    with pytest.raises(ValueError, match="warmup"):
        worker.manifest(
            BackfillSelection(start_date=draws[0].draw_date, end_date=draws[0].draw_date)
        )
    with pytest.raises(ValueError, match="exact 1317-draw cohort"):
        runner((outsider, *draws))
    csv_path.write_text(csv_path.read_text() + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="CSV identity mismatch"):
        cli.weighted_subset_cohort(draws, csv_path)


def test_registered_binding_is_visible_to_inventory() -> None:
    bindings, _ = native_strategy_inventory(LotteryType.BIG_LOTTO)
    selected = {b.strategy.strategy_id for b in bindings} & weighted.WEIGHTED_SUBSET_IDS
    assert selected == weighted.WEIGHTED_SUBSET_IDS
    load_replay_strategy_inventory.cache_clear()
    found = {
        i.strategy_id
        for i in load_replay_strategy_inventory().items
        if i.strategy_id in weighted.WEIGHTED_SUBSET_IDS and i.backfill_runnable
    }
    assert found == weighted.WEIGHTED_SUBSET_IDS


@pytest.mark.parametrize(
    ("record_status", "expected"),
    [("VERIFIED", "UNKNOWN"), ("UNKNOWN", "UNKNOWN"), ("UNVERIFIED", "UNVERIFIED")],
)
def test_record_hash_status_does_not_claim_import_lineage(
    record_status: str, expected: str
) -> None:
    result = cli.weighted_subset_provenance({"status": record_status})
    assert result["record_hash_rule_status"] == record_status
    assert result["status"] == expected


@pytest.mark.parametrize("target_index", [878, 1097, 1316])
def test_weighted_runner_redacts_target_and_future(
    monkeypatch: pytest.MonkeyPatch, target_index: int
) -> None:
    draws = synthetic_draws()
    digest = hashlib.sha256("".join(f"{d.draw_number}\n" for d in draws).encode()).hexdigest()
    monkeypatch.setattr(weighted, "COHORT_DRAW_IDS_SHA256", digest)

    class MemoryStore:
        def __init__(self) -> None:
            self.rows: list[JsonObject] = []

        def prepare(self, manifest: JsonObject) -> None:
            pass

        def lookup_complete_by_logical_keys(self, keys: object) -> dict[object, object]:
            return {}

        def lookup_many_by_unique_keys(self, keys: object) -> dict[object, object]:
            return {}

        def save_many(self, run_id: str, results: tuple[JsonObject, ...]) -> None:
            self.rows.extend(results)

        def summary(self, run_id: str) -> JsonObject:
            return {"failed_cells": sum(r["execution_status"] == "FAILED" for r in self.rows)}

    bindings = tuple(
        binding_from_implementation(adapter())
        for adapter in (
            weighted.BigLottoCausalWeightedSubsetOddsK2Adapter,
            weighted.BigLottoCausalWeightedSubsetOddsK3Adapter,
        )
    )
    altered: list[ReplayDraw] = []
    for index, draw in enumerate(draws):
        if index < target_index:
            altered.append(draw)
            continue
        numbers = tuple(sorted(((n + 10) % 49) + 1 for n in draw.main_numbers))
        altered.append(
            replace(
                draw,
                main_numbers=numbers,
                special_number=next(n for n in range(1, 50) if n not in numbers),
            )
        )

    def run(source: tuple[ReplayDraw, ...]) -> dict[str, JsonObject]:
        store = MemoryStore()
        runner = ReplayBackfill(
            adapter=BigLottoReplayAdapter(bindings),
            strategies=tuple(binding.strategy for binding in bindings),
            draws=source,
            source_identity="synthetic",
            store=cast(BackfillStore, store),
            execution_version="synthetic",
            source_history_provenance_status="UNKNOWN",
        )
        target_date = draws[target_index].draw_date
        summary = runner.execute(BackfillSelection(start_date=target_date, end_date=target_date))
        assert summary["newly_calculated_count"] == 2
        assert summary["failed_count"] == 0
        return {row["strategy_id"]: row for row in store.rows}

    first, second = run(draws), run(tuple(altered))
    assert first.keys() == second.keys() == weighted.WEIGHTED_SUBSET_IDS
    for strategy_id in first:
        assert first[strategy_id]["history_count"] == target_index
        assert first[strategy_id]["predicted_tickets"] == second[strategy_id]["predicted_tickets"]
        assert first[strategy_id]["source_history_provenance_status"] == "UNKNOWN"


def test_weighted_reuse_rejects_legacy_scoring_metadata_before_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    draws = tuple(
        replace(draw, draw_number=str(111_000_000 + index))
        for index, draw in enumerate(synthetic_draws())
    )
    digest = hashlib.sha256("".join(f"{d.draw_number}\n" for d in draws).encode()).hexdigest()
    monkeypatch.setattr(weighted, "COHORT_DRAW_IDS_SHA256", digest)
    binding = binding_from_implementation(weighted.BigLottoCausalWeightedSubsetOddsK2Adapter())

    class LegacyResultStore:
        def __init__(self) -> None:
            self.prepared = False
            self.previous: JsonObject = {}

        def lookup_complete_by_logical_keys(
            self, keys: tuple[tuple[str, str, str, str], ...]
        ) -> dict[tuple[str, str, str, str], tuple[JsonObject, ...]]:
            return {keys[0]: (self.previous,)}

        def prepare(self, manifest: JsonObject) -> None:
            self.prepared = True

    store = LegacyResultStore()
    runner = ReplayBackfill(
        adapter=BigLottoReplayAdapter((binding,)),
        strategies=(binding.strategy,),
        draws=draws,
        source_identity="synthetic-legacy",
        store=cast(BackfillStore, store),
        execution_version="synthetic-legacy",
    )
    store.previous = {
        "execution_version": runner.execution_version,
        "dataset_identity": runner.dataset_identity,
        "strategy_fingerprint": binding.strategy.fingerprint,
        "expected_native_ticket_count": 2,
        "hit_details": [
            {"ticket_position": 1, "is_winner": False},
            {"ticket_position": 2, "is_winner": False},
        ],
    }
    with pytest.raises(ValueError, match="historical scoring identity"):
        runner.execute(BackfillSelection(latest=1))
    assert store.prepared is False


def test_cli_partitions_all_strategies_by_cohort_before_writing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import json

    draws = synthetic_draws()
    outsider = replace(
        draws[0], draw_number="99999999", draw_date=draws[0].draw_date - timedelta(days=1)
    )
    digest = hashlib.sha256("".join(f"{d.draw_number}\n" for d in draws).encode()).hexdigest()
    monkeypatch.setattr(weighted, "COHORT_DRAW_IDS_SHA256", digest)

    class Ordinary(weighted.BigLottoCausalWeightedSubsetOddsK2Adapter):
        strategy_id = "ordinary_synthetic"
        strategy_name = "ordinary synthetic"

    implementations = (Ordinary(), weighted.BigLottoCausalWeightedSubsetOddsK2Adapter())
    bindings = tuple(binding_from_implementation(impl) for impl in implementations)
    accounts = {b.strategy.strategy_id: {"status": "EXECUTABLE"} for b in bindings}
    stores: list[MemoryStore] = []

    class MemoryStore:
        def __init__(self, database: Path) -> None:
            self.rows: list[JsonObject] = []
            self.manifest: JsonObject = {}
            stores.append(self)

        def prepare(self, manifest: JsonObject) -> None:
            self.manifest = manifest

        def lookup_complete_by_logical_keys(self, keys: object) -> dict[object, object]:
            return {}

        def lookup_many_by_unique_keys(self, keys: object) -> dict[object, object]:
            return {}

        def save_many(self, run_id: str, results: tuple[JsonObject, ...]) -> None:
            self.rows.extend(results)

        def summary(self, run_id: str) -> JsonObject:
            return {"status": "COMPLETED", "failed_cells": 0}

    monkeypatch.setattr(cli, "native_strategy_inventory", Mock(return_value=(bindings, accounts)))
    monkeypatch.setattr(
        cli, "resolve_output_database", Mock(return_value=Path("/synthetic/stage"))
    )
    monkeypatch.setattr(cli, "_require_writable_target", Mock(return_value=None))
    monkeypatch.setattr(cli, "source_database_hash", Mock(return_value="synthetic"))
    monkeypatch.setattr(cli, "source_history_provenance", Mock(return_value={"status": "VERIFIED"}))
    monkeypatch.setattr(cli, "load_draw_snapshot", Mock(return_value=(outsider, *draws)))
    monkeypatch.setattr(cli, "weighted_subset_cohort", Mock(return_value=draws))
    monkeypatch.setattr(cli, "execution_source_identity", Mock(return_value="synthetic-execution"))
    monkeypatch.setattr(cli, "SQLiteBackfillStore", MemoryStore)
    args = [
        "--lottery-type",
        "BIG_LOTTO",
        "--source-database",
        "/synthetic/source",
        "--all-strategies",
        "--latest",
        "1",
    ]
    assert cli.main(args) == 1
    assert "requires its cohort CSV" in capsys.readouterr().err
    assert not stores
    assert cli.main([*args, "--weighted-subset-cohort-csv", "/synthetic/cohort.csv"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["group_count"] == len(output["groups"]) == len(stores) == 2
    assert all(summary["status"] == "COMPLETED" for summary in output["groups"])
    assert stores[0].manifest["dataset_identity"] != stores[1].manifest["dataset_identity"]
    assert [len(store.rows) for store in stores] == [1, 1]
    assert [store.rows[0]["history_count"] for store in stores] == [1317, 1316]
    assert [store.rows[0]["source_history_provenance_status"] for store in stores] == [
        "VERIFIED",
        "UNKNOWN",
    ]


def test_layout_only_replay_cannot_bypass_pinned_cohort(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    draws = synthetic_draws()
    bindings, _ = native_strategy_inventory(LotteryType.BIG_LOTTO)
    ids = {sid + "_layout" for sid in weighted.WEIGHTED_SUBSET_IDS}
    layouts = tuple(b for b in bindings if b.strategy.strategy_id in ids)
    assert len(layouts) == 2
    adapter = BigLottoReplayAdapter(layouts)
    with pytest.raises(ValueError, match="exact 1317-draw cohort"):
        ReplayBackfill(
            adapter=adapter,
            strategies=adapter.strategies,
            draws=draws,
            source_identity="synthetic",
            store=cast(BackfillStore, None),
            execution_version="test",
        )
    monkeypatch.setattr(cli, "resolve_output_database", Mock(return_value=Path("/synthetic/stage")))
    monkeypatch.setattr(cli, "_require_writable_target", Mock(return_value=None))
    assert cli.main([
        "--lottery-type", "BIG_LOTTO", "--strategy-id", sorted(ids)[0], "--latest", "1",
    ]) == 1
    assert "requires its cohort CSV" in capsys.readouterr().err
