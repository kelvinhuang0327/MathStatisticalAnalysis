from __future__ import annotations

import csv
import hashlib
from dataclasses import replace
from datetime import date, timedelta

import pytest

from lottolab.application.historical_replay_adapters import (
    BigLottoReplayAdapter,
    binding_from_implementation,
)
from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.application.replay_strategy_inventory import load_replay_strategy_inventory
from lottolab.application.use_cases.replay_backfill import BackfillSelection, ReplayBackfill
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw
from lottolab.interfaces.cli import replay_backfill as cli
from lottolab.strategies.adapters import biglotto_causal_weighted_subset_odds as weighted


def synthetic_draws():
    start = date(2018, 1, 1)
    result = []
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


def test_pinned_csv_cohort_and_runner_reject_wrong_history(tmp_path, monkeypatch):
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

    def runner(source):
        return ReplayBackfill(
            adapter=BigLottoReplayAdapter((binding,)),
            strategies=(binding.strategy,),
            draws=source,
            source_identity="synthetic",
            store=None,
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


def test_registered_binding_is_visible_to_inventory():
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
def test_record_hash_status_does_not_claim_import_lineage(record_status, expected):
    result = cli.weighted_subset_provenance({"status": record_status})
    assert result["record_hash_rule_status"] == record_status
    assert result["status"] == expected


@pytest.mark.parametrize("target_index", [878, 1097, 1316])
def test_weighted_runner_redacts_target_and_future(tmp_path, monkeypatch, target_index):
    draws = synthetic_draws()
    digest = hashlib.sha256("".join(f"{d.draw_number}\n" for d in draws).encode()).hexdigest()
    monkeypatch.setattr(weighted, "COHORT_DRAW_IDS_SHA256", digest)

    class MemoryStore:
        def __init__(self):
            self.rows = []

        def prepare(self, manifest):
            pass

        def lookup_complete_by_logical_keys(self, keys):
            return {}

        def lookup_many_by_unique_keys(self, keys):
            return {}

        def save_many(self, run_id, results):
            self.rows.extend(results)

        def summary(self, run_id):
            return {"failed_cells": sum(r["execution_status"] == "FAILED" for r in self.rows)}

    bindings = tuple(
        binding_from_implementation(adapter())
        for adapter in (
            weighted.BigLottoCausalWeightedSubsetOddsK2Adapter,
            weighted.BigLottoCausalWeightedSubsetOddsK3Adapter,
        )
    )
    altered = []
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

    def run(source):
        store = MemoryStore()
        runner = ReplayBackfill(
            adapter=BigLottoReplayAdapter(bindings),
            strategies=tuple(binding.strategy for binding in bindings),
            draws=source,
            source_identity="synthetic",
            store=store,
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


def test_cli_partitions_all_strategies_by_cohort_before_writing(tmp_path, monkeypatch, capsys):
    import json
    from pathlib import Path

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
    stores = []

    class MemoryStore:
        def __init__(self, database):
            self.rows = []
            stores.append(self)

        def prepare(self, manifest):
            self.manifest = manifest

        def lookup_complete_by_logical_keys(self, keys):
            return {}

        def lookup_many_by_unique_keys(self, keys):
            return {}

        def save_many(self, run_id, results):
            self.rows.extend(results)

        def summary(self, run_id):
            return {"status": "COMPLETED", "failed_cells": 0}

    monkeypatch.setattr(cli, "native_strategy_inventory", lambda lottery: (bindings, accounts))
    monkeypatch.setattr(
        cli, "resolve_output_database", lambda *args, **kwargs: Path("/synthetic/stage")
    )
    monkeypatch.setattr(cli, "_require_writable_target", lambda target: None)
    monkeypatch.setattr(cli, "source_database_hash", lambda source: "synthetic")
    monkeypatch.setattr(cli, "source_history_provenance", lambda *args: {"status": "VERIFIED"})
    monkeypatch.setattr(cli, "load_draw_snapshot", lambda *args: (outsider, *draws))
    monkeypatch.setattr(cli, "weighted_subset_cohort", lambda source, file: draws)
    monkeypatch.setattr(cli, "execution_source_identity", lambda: "synthetic-execution")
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
