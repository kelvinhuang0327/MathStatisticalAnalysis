#!/usr/bin/env python3
# pyright: reportPrivateUsage=false
"""Compare replay tickets under original, altered-future, and reversed runs.

The command is deliberately offline and read-only. It consumes an endpoint-limited
replay source made by ``msa_replay_source.py`` and stores resumable JSONL results.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import signal
import subprocess
import sys
import time
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import cast

from lottolab.application.historical_replay_adapters import ReplayStrategyBinding
from lottolab.application.holdout.promotion import DrawReadMode
from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.application.selection_ledger_replay import SelectionLedgerReplay, _load_selection
from lottolab.application.use_cases.replay_backfill import (
    BackfillSelection,
    JsonObject,
    ReplayBackfill,
    requires_weighted_subset_cohort,
)
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw
from lottolab.infrastructure.persistence.replay_backfill_store import load_draw_snapshot
from lottolab.interfaces.cli.replay_backfill import build_adapter

RULES = {
    "BIG_LOTTO": (49, 6, 49, 115000011),
    "DAILY_539": (39, 5, 0, 115000102),
    "POWER_LOTTO": (38, 6, 8, 114000065),
}
TIMEOUT_SECONDS = 120
_watched_files: set[str] | None = None


def _timeout(_signum: int, _frame: object) -> None:
    raise TimeoutError(f"over {TIMEOUT_SECONDS}s")


def _audit_file_access(event: str, args: tuple[object, ...]) -> None:
    if _watched_files is None:
        return
    if event == "open" and args and isinstance(args[0], (str, bytes, os.PathLike)):
        raw_arg = cast(str | bytes | os.PathLike[str], args[0])
        if isinstance(raw_arg, bytes):
            raw_path = os.fsdecode(raw_arg)
        elif isinstance(raw_arg, str):
            raw_path = raw_arg
        else:
            raw_path = os.fspath(raw_arg)
        if not raw_path.endswith((".py", ".pyc", ".so")):
            _watched_files.add(str(Path(raw_path).expanduser().absolute()))
    elif event in {"sqlite3.connect", "socket.connect", "subprocess.Popen"}:
        _watched_files.add(f"{event}:{args[0] if args else ''}")


sys.addaudithook(_audit_file_access)


class MemoryStore:
    def __init__(self) -> None:
        self.rows: list[JsonObject] = []

    def prepare(self, manifest: JsonObject) -> None: ...
    def lookup(self, cell_identity: str) -> JsonObject | None: return None
    def lookup_many(self, cell_identities: tuple[str, ...]) -> dict[str, JsonObject]: return {}
    def lookup_many_by_unique_keys(
        self, keys: tuple[tuple[str, str, str, str, str, str], ...]
    ) -> dict[tuple[str, str, str, str, str, str], JsonObject]: return {}
    def lookup_complete_by_logical_keys(
        self, keys: tuple[tuple[str, str, str, str], ...]
    ) -> dict[tuple[str, str, str, str], tuple[JsonObject, ...]]: return {}
    def save(self, run_id: str, result: JsonObject, *, attempted: bool = True) -> None:
        self.rows.append(result)
    def save_many(self, run_id: str, results: tuple[JsonObject, ...]) -> None:
        self.rows.extend(results)
    def summary(self, run_id: str) -> JsonObject: return {}


def _worker(
    lottery_type: LotteryType,
    binding: ReplayStrategyBinding,
    draws: tuple[ReplayDraw, ...],
) -> tuple[ReplayBackfill, MemoryStore]:
    adapter = build_adapter(lottery_type, (binding,))
    store = MemoryStore()
    worker = ReplayBackfill(
        adapter=adapter,
        strategies=(binding.strategy,),
        draws=draws,
        source_identity="msa_lookahead_check",
        store=store,
        execution_version="msa_lookahead_check-v1",
        source_hash="offline-source",
    )
    return worker, store


def _cell(worker: ReplayBackfill, store: MemoryStore, target: ReplayDraw) -> JsonObject:
    store.rows.clear()
    worker.execute(BackfillSelection(start_date=target.draw_date, end_date=target.draw_date))
    row = next(row for row in store.rows if row["target_draw_id"] == target.draw_number)
    return {
        "target": target.draw_number,
        "status": row["execution_status"],
        "reason": row.get("error_reason"),
        "cutoff": row.get("cutoff_draw_id"),
        "tickets": [
            [ticket["ticket_position"], list(ticket["main_numbers"]), ticket.get("special_number")]
            for ticket in row.get("predicted_tickets", [])
        ],
    }


def _random_draw(lottery: str, rng: random.Random) -> tuple[tuple[int, ...], int | None]:
    pool, count, special_pool, _ = RULES[lottery]
    main = tuple(sorted(rng.sample(range(1, pool + 1), count)))
    if lottery == "BIG_LOTTO":
        return main, rng.choice([number for number in range(1, pool + 1) if number not in main])
    if lottery == "POWER_LOTTO":
        return main, rng.randint(1, special_pool)
    return main, None


def altered_draws(
    lottery: str, draws: tuple[ReplayDraw, ...], target_pos: int, seed: int
) -> tuple[ReplayDraw, ...]:
    rng = random.Random(f"{seed}:B:{lottery}:{draws[target_pos].draw_number}")
    out = list(draws[:target_pos])
    for draw in draws[target_pos:]:
        main, special = _random_draw(lottery, rng)
        out.append(replace(draw, main_numbers=main, special_number=special))
    last = out[-1]
    for extra in range(1, 138):
        main, special = _random_draw(lottery, rng)
        out.append(replace(last, draw_number=str(int(last.draw_number) + extra),
                           draw_date=last.draw_date + timedelta(days=extra),
                           main_numbers=main, special_number=special))
    return tuple(out)


def _eligible(
    lottery: str,
    binding: ReplayStrategyBinding,
    draws: tuple[ReplayDraw, ...],
) -> list[int]:
    implementation = binding.implementation
    if isinstance(implementation, SelectionLedgerReplay):
        ledger = _load_selection(
            implementation.spec.resource, implementation.spec.resource_sha256
        )
        covered = {
            target for target, tickets in zip(
                ledger["targets"],
                ledger["tickets"][implementation.spec.source_path],
                strict=True,
            ) if tickets is not None
        }
        return [index for index, draw in enumerate(draws) if draw.draw_number in covered]
    low = min(binding.strategy.min_history, len(draws) - 1)
    high = len(draws) - 1
    worker, store = _worker(LotteryType(lottery), binding, draws)
    def complete(index: int) -> bool:
        return _cell(worker, store, draws[index])["status"] == "COMPLETE"
    if not complete(high):
        return []
    while low < high:
        middle = (low + high) // 2
        if complete(middle):
            high = middle
        else:
            low = middle + 1
    return list(range(low, len(draws)))


def sample_targets(
    lottery: str,
    binding: ReplayStrategyBinding,
    draws: tuple[ReplayDraw, ...],
    seed: int,
) -> list[int]:
    if requires_weighted_subset_cohort(binding.strategy.strategy_id):
        raise ValueError("strategy requires its pinned weighted-subset cohort CSV")
    positions = _eligible(lottery, binding, draws)
    third = len(positions) // 3
    if third < 2:
        return []
    rng = random.Random(f"{seed}:{binding.strategy.strategy_id}")
    chosen: list[int] = []
    for group in (positions[:third], positions[third:2 * third], positions[2 * third:]):
        chosen.extend(sorted(rng.sample(group, 2)))
    return chosen


def run_strategy(
    lottery: str,
    binding: ReplayStrategyBinding,
    draws: tuple[ReplayDraw, ...],
    targets: list[int],
    mode: str,
    seed: int,
) -> JsonObject:
    global _watched_files
    if requires_weighted_subset_cohort(binding.strategy.strategy_id):
        raise ValueError("strategy requires its pinned weighted-subset cohort CSV")
    worker_store = None if mode == "B" else _worker(LotteryType(lottery), binding, draws)
    cells: list[JsonObject] = []
    _watched_files = set()
    started = time.monotonic()
    signal.signal(signal.SIGALRM, _timeout)
    signal.alarm(TIMEOUT_SECONDS)
    try:
        for pos in sorted(targets, reverse=mode == "C"):
            chosen_draws = altered_draws(lottery, draws, pos, seed) if mode == "B" else draws
            if mode == "B":
                worker_store = _worker(LotteryType(lottery), binding, chosen_draws)
            assert worker_store is not None
            worker, store = worker_store
            cells.append(_cell(worker, store, chosen_draws[pos]))
            if time.monotonic() - started > TIMEOUT_SECONDS:
                raise TimeoutError(f"over {TIMEOUT_SECONDS}s")
    finally:
        signal.alarm(0)
        watched_files = sorted(_watched_files)
        _watched_files = None
    return {
        "mode": mode,
        "cells": cells,
        "files_read": watched_files,
        "seconds": round(time.monotonic() - started, 2),
    }


def compare_modes(results: dict[str, JsonObject]) -> JsonObject:
    """Compare target-keyed ticket payloads; order is intentionally irrelevant."""
    if set(results) != {"A", "B", "C"}:
        return {"outcome": "UNABLE_TO_CHECK", "reason": "A/B/C results are incomplete"}
    if any("cells" not in results[mode] for mode in ("A", "B", "C")):
        return {"outcome": "UNABLE_TO_CHECK", "reason": "one or more mode runs failed"}
    def signatures(mode: str) -> dict[str, tuple[str, str]]:
        return {
            str(cell["target"]): (str(cell["status"]), json.dumps(cell["tickets"], sort_keys=True))
            for cell in cast(list[JsonObject], results[mode]["cells"])
        }
    base = signatures("A")
    diffs = {
        mode: sorted(target for target in set(base) | set(signatures(mode))
                     if base.get(target) != signatures(mode).get(target))
        for mode in ("B", "C")
    }
    count = sum(len(targets) for targets in diffs.values())
    return {"outcome": "LOOKAHEAD_DIFFERENCE" if count else "CONFIRMED_NO_LOOKAHEAD",
            "difference_count": count, "differences": diffs}


def _bindings(lottery: str) -> tuple[ReplayStrategyBinding, ...]:
    return native_strategy_inventory(LotteryType(lottery), include_explicit_k5_research=True)[0]


def _load_manifest(path: Path, lottery: str | None = None) -> set[str]:
    value: object = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(value, dict):
        details = cast(dict[str, object], value)
        if lottery is not None and lottery in details:
            value = details[lottery]
        else:
            for key in ("strategies", "items", "ids", "strategy_ids"):
                if key in details:
                    value = details[key]
                    break
    if not isinstance(value, list):
        raise ValueError(
            "manifest must be a JSON list or an object containing strategies/items/ids"
        )
    ids: set[str] = set()
    for raw_row in cast(list[object], value):
        row = raw_row
        if isinstance(row, str):
            ids.add(row)
        elif isinstance(row, dict):
            details = cast(dict[str, object], row)
            row_lottery = details.get("lottery", details.get("lottery_type"))
            if lottery is not None and row_lottery is not None and row_lottery != lottery:
                continue
            sid = details.get("strategy_id", details.get("id"))
            if isinstance(sid, str):
                ids.add(sid)
    return ids


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lottery", choices=RULES, required=True)
    parser.add_argument("--source", type=Path, help="endpoint-limited replay source DB")
    parser.add_argument("--strategy", action="append", default=[])
    parser.add_argument("--strategy-list", type=Path, help="JSON list of strategy IDs to check")
    parser.add_argument("--new-since", type=Path, help="JSON manifest of the older strategy IDs")
    parser.add_argument(
        "--list", action="store_true", help="print current strategy inventory as JSON"
    )
    parser.add_argument("--mode", choices=("A", "B", "C", "all"), default="all")
    parser.add_argument("--seed", type=int, default=20261229)
    parser.add_argument("--output", type=Path, required=True, help="resumable JSONL output")
    parser.add_argument(
        "--probe-test",
        action="store_true",
        help="run the built-in intentionally future-reading probe without real data",
    )
    args = parser.parse_args()
    if args.probe_test:
        def cells(value: int) -> JsonObject:
            return {"cells": [{"target": "target-1", "status": "COMPLETE",
                               "tickets": [[1, [value], None]]}]}

        result = {"strategy_id": "msa_lookahead_probe_future_file", "lottery": args.lottery,
                  "mode": "SUMMARY", **compare_modes({"A": cells(1), "B": cells(2), "C": cells(1)}),
                  "post_endpoint_draws_read": 0}
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, ensure_ascii=False) + "\n", encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False))
        return 0
    lottery_type = LotteryType(args.lottery)
    bindings = _bindings(args.lottery)
    if args.list:
        print(json.dumps([{"strategy_id": b.strategy.strategy_id,
                           "version": b.strategy.strategy_version,
                           "layout": b.strategy.strategy_id.endswith("_layout")}
                          for b in bindings], ensure_ascii=False, indent=2))
        return 0
    if args.source is None:
        parser.error("--source is required unless --probe-test or --list is used")
    if args.new_since:
        older = _load_manifest(args.new_since, args.lottery)
        selected_ids = {b.strategy.strategy_id for b in bindings} - older
    elif args.strategy_list:
        selected_ids = _load_manifest(args.strategy_list, args.lottery)
    else:
        selected_ids = set(args.strategy)
    if not selected_ids:
        raise ValueError("select --strategy or --new-since (or use --list)")
    by_id = {b.strategy.strategy_id: b for b in bindings}
    missing = sorted(selected_ids - set(by_id))
    if missing:
        raise ValueError(f"strategies unavailable in current inventory: {missing[:10]}")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    if args.mode == "all":
        for mode in ("A", "B", "C"):
            command = [
                sys.executable,
                str(Path(__file__).resolve()),
                "--lottery", args.lottery,
                "--source", str(args.source),
                "--output", str(args.output),
                "--seed", str(args.seed),
                "--mode", mode,
            ]
            if args.new_since is not None:
                command.extend(("--new-since", str(args.new_since)))
            elif args.strategy_list is not None:
                command.extend(("--strategy-list", str(args.strategy_list)))
            else:
                for strategy_id in sorted(selected_ids):
                    command.extend(("--strategy", strategy_id))
            subprocess.run(command, check=True)
        records: dict[str, dict[str, JsonObject]] = {}
        for line in args.output.read_text(encoding="utf-8").splitlines():
            item = cast(JsonObject, json.loads(line))
            if item.get("mode") in {"A", "B", "C"}:
                records.setdefault(str(item["strategy_id"]), {})[str(item["mode"])] = item
        existing_summaries = {
            str(item.get("strategy_id"))
            for line in args.output.read_text(encoding="utf-8").splitlines()
            if (item := cast(JsonObject, json.loads(line))).get("mode") == "SUMMARY"
        }
        with args.output.open("a", encoding="utf-8") as stream:
            for strategy_id in sorted(selected_ids - existing_summaries):
                modes_by_strategy = records.get(strategy_id, {})
                if set(modes_by_strategy) != {"A", "B", "C"}:
                    continue
                summary = {
                    "strategy_id": strategy_id,
                    "lottery": args.lottery,
                    "mode": "SUMMARY",
                    **compare_modes(modes_by_strategy),
                    "post_endpoint_draws_read": 0,
                }
                if all(item.get("outcome") == "NO_TICKETS" for item in modes_by_strategy.values()):
                    summary["outcome"] = "NO_TICKETS"
                elif any(
                    item.get("outcome") == "UNABLE_TO_CHECK"
                    for item in modes_by_strategy.values()
                ):
                    summary["outcome"] = "UNABLE_TO_CHECK"
                stream.write(json.dumps(summary, ensure_ascii=False) + "\n")
        summaries: dict[str, JsonObject] = {}
        for line in args.output.read_text(encoding="utf-8").splitlines():
            item = cast(JsonObject, json.loads(line))
            if item.get("mode") == "SUMMARY" and str(item.get("strategy_id")) in selected_ids:
                summaries[str(item["strategy_id"])] = item
        counts: dict[str, int] = {}
        for item in summaries.values():
            outcome = str(item.get("outcome", "UNABLE_TO_CHECK"))
            counts[outcome] = counts.get(outcome, 0) + 1
        final_json = {
            "schema_version": 1,
            "lottery": args.lottery,
            "strategy_count": len(selected_ids),
            "completed_strategy_count": len(summaries),
            "outcome_counts": counts,
            "post_endpoint_draws_read": sum(
                int(item.get("post_endpoint_draws_read", -1)) for item in summaries.values()
            ),
            "strategies": [summaries[key] for key in sorted(summaries)],
        }
        args.output.with_suffix(".json").write_text(
            json.dumps(final_json, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        return 0
    completed: set[tuple[str, str]] = set()
    saved: dict[str, dict[str, JsonObject]] = {}
    if args.output.exists():
        for line in args.output.read_text(encoding="utf-8").splitlines():
            try:
                item = json.loads(line)
                completed.add((item["strategy_id"], item["mode"]))
                if item["mode"] in {"A", "B", "C"}:
                    saved.setdefault(item["strategy_id"], {})[item["mode"]] = item
            except (ValueError, KeyError):
                continue
    draws = load_draw_snapshot(args.source, lottery_type, mode=DrawReadMode.EXPERIMENT)
    boundary = RULES[args.lottery][3]
    if any(int(draw.draw_number) > boundary for draw in draws):
        raise ValueError("source contains draws beyond its frozen replay endpoint")
    modes = (args.mode,)
    for sid in sorted(selected_ids):
        binding = by_id[sid]
        if not args.strategy and args.new_since is None and args.strategy_list is None:
            raise ValueError("no selected strategy")
        if all((sid, mode) in completed for mode in modes):
            continue
        saved_modes = saved.get(sid, {})
        sample_record = next(
            (
                saved_mode
                for saved_mode in saved_modes.values()
                if saved_mode.get("phase") == "target_sampling"
            ),
            None,
        )
        sample_error: str | None = None
        targets: list[int] = []
        sample_seconds = 0.0
        prior_targets: list[str] | None = None
        if sample_record is not None:
            sample_error = str(sample_record.get("error", "target sampling failed"))
            sample_seconds = float(sample_record.get("sample_seconds", 0.0))
        else:
            prior_targets = next(
                (
                    cast(list[str], prior["targets"])
                    for prior in saved_modes.values()
                    if isinstance(prior.get("targets"), list)
                ),
                None,
            )
        if sample_record is None and prior_targets is not None:
            position_by_draw = {draw.draw_number: index for index, draw in enumerate(draws)}
            targets = [
                position_by_draw[number]
                for number in prior_targets
                if number in position_by_draw
            ]
            sample_seconds = float(
                next((prior.get("sample_seconds", 0.0) for prior in saved_modes.values()), 0.0)
            )
        elif sample_record is None:
            sample_started = time.monotonic()
            signal.signal(signal.SIGALRM, _timeout)
            signal.alarm(TIMEOUT_SECONDS)
            try:
                targets = sample_targets(args.lottery, binding, draws, args.seed)
                sample_seconds = round(time.monotonic() - sample_started, 2)
            except Exception as exc:
                targets = []
                sample_error = f"{type(exc).__name__}: {exc}"
                sample_seconds = round(time.monotonic() - sample_started, 2)
            finally:
                signal.alarm(0)
        for mode in modes:
            if (sid, mode) in completed:
                continue
            row: JsonObject = {
                "strategy_id": sid,
                "lottery": args.lottery,
                "mode": mode,
                "seed": args.seed,
                "targets": [draws[pos].draw_number for pos in targets],
                "post_endpoint_draws_read": 0,
            }
            try:
                if sample_error is not None:
                    row.update(
                        outcome="UNABLE_TO_CHECK",
                        phase="target_sampling",
                        error=sample_error,
                        sample_seconds=sample_seconds,
                        periods_checked=0,
                    )
                    with args.output.open("a", encoding="utf-8") as stream:
                        stream.write(json.dumps(row, ensure_ascii=False) + "\n")
                    saved.setdefault(sid, {})[mode] = row
                    continue
                if not targets:
                    raise ValueError("no eligible target periods available")
                result = run_strategy(args.lottery, binding, draws, targets, mode, args.seed)
                row.update(result)
                row["sample_seconds"] = sample_seconds
                row["periods_checked"] = len(result["cells"])
                statuses = [cell["status"] for cell in result["cells"]]
                if statuses and all(status == "NO_TICKETS" for status in statuses):
                    row["outcome"] = "NO_TICKETS"
                elif any(status != "COMPLETE" for status in statuses):
                    row["outcome"] = "UNABLE_TO_CHECK"
                else:
                    row["outcome"] = "CHECKED"
            except Exception as exc:  # result is persisted so resumption can report it
                row.update(outcome="UNABLE_TO_CHECK", error=f"{type(exc).__name__}: {exc}")
            with args.output.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
            if mode in {"A", "B", "C"}:
                saved.setdefault(sid, {})[mode] = row
    return 0


if __name__ == "__main__":
    sys.exit(main())
