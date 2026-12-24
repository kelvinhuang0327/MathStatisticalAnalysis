#!/usr/bin/env python3
"""Report registered replay strategies that sit outside ranking coverage."""

# ruff: noqa: RUF001

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, cast

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))

import msa_inventory_ranking_coverage as coverage  # noqa: E402
from lottolab.application.holdout.promotion import load_selection_ends  # noqa: E402
from lottolab.application.replay_strategy_inventory import (  # noqa: E402
    load_replay_strategy_inventory,
)
from lottolab.domain.draws import LotteryType  # noqa: E402
from lottolab.infrastructure.persistence.repositories import (  # noqa: E402
    SQLiteDrawRepository,
)

SCHEMA = "msa-outside-ranking-denominator/1"
CONFIG = ROOT / "config" / "outside_denominator_classification.json"


LIMITS = {lottery: int(draw_id) for lottery, draw_id in load_selection_ends().items()}


def _selection_end_dates(draw_database: Path) -> dict[str, str]:
    uri = f"file:{draw_database.resolve().as_posix()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    try:
        # The guarded repository reads in experiment mode, so nothing after
        # the selection end can be returned.
        repository = SQLiteDrawRepository(connection)
        result: dict[str, str] = {}
        for lottery, draw_id in LIMITS.items():
            record = repository.find(LotteryType(lottery), str(draw_id))
            if record is None:
                raise ValueError(
                    f"selection-end draw missing from draw database: {lottery}/{draw_id}"
                )
            result[lottery] = record.draw_date.isoformat()
        return result
    finally:
        connection.close()


def classify(item: Any, exceptions: dict[tuple[str, str, str], dict[str, str]]) -> tuple[str, str]:
    key = (item.lottery_type.value, item.strategy_id, item.strategy_version or "")
    if key in exceptions:
        row = exceptions[key]
        return row["category"], row["reason"]
    source = item.source_kind
    status = item.replay_data_status.value
    capability = item.execution_capability.value
    block = item.execution_block_reason or ""
    if source == "REPLAY_BACKFILL_STAGE_CANDIDATE":
        return (
            ("隨機對照", "登記來源為回放批次的隨機對照候選")
            if any(token in item.strategy_id.lower() for token in ("random", "histseed"))
            else ("回放候選待整理", "登記來源為回放批次候選，尚未形成可執行綁定")
        )
    if source == "B649_RESEARCH_CATALOG":
        if status == "REJECTED":
            return "外部舊目錄：來源不適用", block or "來源被登記為拒絕"
        if "NO_REPLAYABLE_PREDICTION_SOURCE" in block:
            return "外部舊目錄：無可回放預測", block
        return "外部舊目錄：未接上程式", block or "舊目錄項目沒有現行可執行綁定"
    if source == "REPLAY_BACKFILL_IMPORTED_RESULT":
        if item.lottery_type.value == "POWER_LOTTO":
            return "威力彩匯入歷史結果", "匯入結果尚未接上現行回放綁定；相關工作處理中（PBG1）"
        return "匯入歷史結果", block or "歷史結果登記沒有現行回放綁定"
    if source == "B649_REPLAY_BATCH_REGISTRY":
        return "大樂透批次登記", block or "批次登記缺少明確版本或現行回放綁定"
    if source == "HISTORICAL_RESEARCH_ARTIFACT":
        return "研究產物紀錄", block or "只有歷史研究產物，沒有可執行回放綁定"
    if source == "CODE_ONLY":
        return "只有程式", block or "有程式登記但沒有歷史回放結果"
    if source == "PRODUCTION_CATALOG":
        return "既有目錄但未進排行分母", block or "登記為可執行，但目前排行快照未列入分母"
    if source == "NATIVE_BACKFILL_ENGINE":
        return "可回放引擎策略未進排行分母", block or "存在原生回放綁定，但快照未列入排行分母"
    if capability == "UNAVAILABLE":
        return "其他不可執行登記", block or "目前沒有可執行回放綁定"
    return "未分類", f"未涵蓋登記欄位組合：{source}/{status}/{capability}"


def is_unexplained_complete(history: int, control: bool, reason: str) -> bool:
    """Return whether a full 750+ period non-control row lacks an explanation."""
    return history >= 750 and not control and not reason.strip()


def _rows_from_snapshot(
    snapshot_paths: list[Path],
    endpoint_dates: dict[str, str] | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]]]:
    combined: dict[str, list[dict[str, Any]]] = defaultdict(list)
    hashes: dict[str, dict[str, Any]] = {}
    for path in snapshot_paths:
        raw_bytes = path.read_bytes()
        snapshot_value = json.loads(raw_bytes)
        if not isinstance(snapshot_value, dict):
            raise ValueError(f"snapshot root must be an object: {path}")
        snapshot = cast(dict[str, Any], snapshot_value)
        rankings_value = snapshot.get("rankings", {})
        if not isinstance(rankings_value, dict):
            raise ValueError(f"snapshot rankings missing: {path}")
        rankings = cast(dict[str, Any], rankings_value)
        for key_value, rows_value in rankings.items():
            key = str(key_value)
            if not isinstance(rows_value, list):
                continue
            rows = cast(list[Any], rows_value)
            lottery, _, window = str(key).partition("/")
            if window != "FULL" or lottery not in LIMITS:
                continue
            ceiling = LIMITS[lottery]
            for row_value in rows:
                if not isinstance(row_value, dict):
                    continue
                row = cast(dict[str, Any], row_value)
                # Snapshot rows may identify their endpoint by date or draw ID.
                # Compare like with like; draw IDs are numeric, not lexicographic.
                end_draw_id = row.get("end_draw_id")
                if end_draw_id is not None:
                    try:
                        if int(str(end_draw_id)) > int(ceiling):
                            continue
                    except ValueError as exc:
                        raise ValueError(f"invalid end_draw_id in {path}: {end_draw_id!r}") from exc
                else:
                    end_date = row.get("end_date")
                    if (
                        isinstance(end_date, str)
                        and endpoint_dates is not None
                        and end_date > endpoint_dates[lottery]
                    ):
                        continue
                combined[lottery].append(row)
            hashes[lottery] = {
                "path": str(path),
                "sha256": __import__("hashlib").sha256(raw_bytes).hexdigest(),
            }
    return combined, hashes


def _database_periods(database: Path, inventory: Any) -> dict[tuple[str, str, str], int]:
    """Count completed target periods from the backfill database, without writes."""
    uri = f"file:{database.resolve().as_posix()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    try:
        result: dict[tuple[str, str, str], int] = {}
        for item in inventory:
            lottery = item.lottery_type.value
            if lottery not in LIMITS:
                continue
            rows = connection.execute(
                "SELECT target_draw_id, execution_version FROM replay_backfill_cells "
                "WHERE lottery_type=? AND strategy_id=? AND strategy_version=? "
                "AND execution_status='COMPLETE'",
                (lottery, item.strategy_id, item.strategy_version or ""),
            )
            counts: dict[str, set[int]] = defaultdict(set)
            for draw_id, execution_version in rows:
                if int(str(draw_id)) <= LIMITS[lottery]:
                    counts[str(execution_version or "")].add(int(str(draw_id)))
            result[(lottery, item.strategy_id, item.strategy_version or "")] = max(
                (len(draw_ids) for draw_ids in counts.values()), default=0
            )
        return result
    finally:
        connection.close()


def build(
    snapshot_paths: list[Path],
    fail_unexplained: bool = False,
    database: Path | None = None,
    include_random_controls: bool = False,
    endpoint_dates: dict[str, str] | None = None,
) -> tuple[dict[str, Any], int]:
    rows_by_lottery, source_info = _rows_from_snapshot(snapshot_paths, endpoint_dates)
    snapshot: dict[str, Any] = {
        "rankings": {f"{lottery}/FULL": rows for lottery, rows in rows_by_lottery.items()}
    }
    raw = json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()
    policy_rows, _ = coverage.load_exclusion_policy(ROOT / coverage.EXCLUSION_POLICY_PATH)
    base = cast(
        dict[str, Any],
        coverage.build_report(snapshot, raw, policy_rows, include_identities=True),
    )
    denominator: set[tuple[str, str, str]] = set()
    for lottery, report in base["lotteries"].items():
        for row in report.get("identity_dispositions", []):
            if row["disposition"] != "POLICY_EXCLUDED":
                denominator.add((lottery, row["strategy_id"], row["strategy_version"]))
    config = json.loads(CONFIG.read_text(encoding="utf-8"))
    if config.get("schema") != "msa-outside-denominator-classification/1":
        raise ValueError("unsupported outside-denominator config schema")
    exceptions: dict[tuple[str, str, str], dict[str, str]] = {}
    for row in config.get("exceptions", []):
        key = (row["lottery_type"], row["strategy_id"], row["strategy_version"])
        exceptions[key] = row
    inventory = cast(Any, load_replay_strategy_inventory()).items
    categories: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for lottery in coverage.LOTTERIES:
        categories[lottery]
    outside: list[dict[str, Any]] = []
    full_unranked: list[dict[str, Any]] = []
    unexplained: list[dict[str, Any]] = []
    row_lookup: dict[tuple[str, str, str], dict[str, Any]] = {}
    for lottery, rows in rows_by_lottery.items():
        for row in rows:
            row_lookup[(lottery, str(row.get("strategy_id")), str(row.get("strategy_version")))] = (
                row
            )
    outside_inventory = [
        item
        for item in inventory
        if (item.lottery_type.value, item.strategy_id, item.strategy_version or "")
        not in denominator
    ]
    # Skip only identities classified as random controls. A name that merely
    # contains "random" can belong to a real method, which must still be counted.
    queried_inventory = [
        item
        for item in outside_inventory
        if include_random_controls or classify(item, exceptions)[0] != "隨機對照"
    ]
    database_periods = (
        _database_periods(database, queried_inventory) if database is not None else {}
    )
    for item in inventory:
        key = (item.lottery_type.value, item.strategy_id, item.strategy_version or "")
        if key in denominator:
            continue
        category, reason = classify(item, exceptions)
        row = row_lookup.get(key)
        history = int(row.get("evaluated", 0)) if row else 0
        db_history = database_periods.get(key)
        count = row.get("ticket_count") if row else item.native_ticket_count
        entry = {
            "lottery_type": key[0],
            "strategy_id": key[1],
            "strategy_version": key[2],
            "category": category,
            "reason": reason,
            "disposition": str(exceptions.get(key, {}).get("disposition", "")).strip(),
            "source_kind": item.source_kind,
            "execution_capability": item.execution_capability.value,
            "replay_data_status": item.replay_data_status.value,
            "wrapper_callable": item.wrapper_callable,
            "history_periods": history if row else None,
            "database_complete_periods": db_history,
            "ticket_count": count,
            "has_snapshot_result": row is not None,
            "rank": row.get("rank") if row else None,
        }
        categories[key[0]][category] += 1
        outside.append(entry)
        complete_database_history = db_history is not None and db_history >= 750
        lacks_rank = row is None or row.get("rank") is None
        if lacks_rank and (
            (row is not None and history > 0) or complete_database_history
        ):
            complete = (
                (history >= 750 and row is not None
                 and row.get("missing", 0) == 0
                 and row.get("failed_count", 0) == 0
                 and row.get("unknown", 0) == 0)
                or complete_database_history
            )
            full_unranked.append(
                {
                    **entry,
                    "successes": row.get("successes") if row else None,
                    "evaluated": history if row else db_history,
                    "rate": row.get("rate") if row else None,
                    "exact_expectation": row.get("exact_expectation") if row else None,
                }
            )
            control = category == "隨機對照"
            if complete and is_unexplained_complete(
                max(history, db_history or 0), control, str(entry["disposition"])
            ):
                unexplained.append(entry)
        if category == "未分類":
            unexplained.append(entry)
    power_imports = [
        row
        for row in outside
        if row["lottery_type"] == "POWER_LOTTO" and row["strategy_id"].startswith("power_biglotto_")
    ]
    report = {
        "schema": SCHEMA,
        "scope": {
            "ranking_snapshot_files": source_info,
            "draw_id_ceiling": LIMITS,
            "database_period_lookup": (
                str(database.resolve()) if database is not None else "期數未查"
            ),
            "random_control_period_lookup": (
                "已查"
                if include_random_controls
                else f"對照組，未查 {len(outside_inventory) - len(queried_inventory)} 個"
            ),
        },
        "registered_count": len(inventory),
        "denominator_count": len(denominator),
        "outside_count": len(outside),
        "conservation_difference": len(inventory) - len(denominator) - len(outside),
        "categories": {
            lottery: dict(sorted(counts.items())) for lottery, counts in sorted(categories.items())
        },
        "unclassified_count": sum(row["category"] == "未分類" for row in outside),
        "power_biglotto_imports": sorted(power_imports, key=lambda x: x["strategy_id"]),
        "complete_result_without_rank": sorted(
            full_unranked, key=lambda x: (x["lottery_type"], x["strategy_id"])
        ),
        "unexplained_complete_noncontrol": sorted(
            unexplained, key=lambda x: (x["lottery_type"], x["strategy_id"])
        ),
        "outside": sorted(
            outside, key=lambda x: (x["lottery_type"], x["category"], x["strategy_id"])
        ),
    }
    return report, int(bool(fail_unexplained and unexplained))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--snapshot",
        type=Path,
        action="append",
        required=True,
        help="FULL ranking snapshot JSON; repeat per lottery",
    )
    parser.add_argument(
        "--database",
        type=Path,
        help="optional replay-backfill SQLite database; opened read-only",
    )
    parser.add_argument(
        "--include-random-controls",
        action="store_true",
        help="also query the 1,001 registered random-control identities",
    )
    parser.add_argument(
        "--draw-database",
        type=Path,
        required=True,
        help="read-only draw database used to resolve selection-end dates",
    )
    parser.add_argument(
        "--fail-unexplained-complete",
        action="store_true",
        help="fail on >=750-period complete non-control strategies without a reason",
    )
    parser.add_argument(
        "--output", type=Path, help="write JSON report to this path; stdout otherwise"
    )
    args = parser.parse_args()
    try:
        report, code = build(
            args.snapshot,
            args.fail_unexplained_complete,
            args.database,
            args.include_random_controls,
            _selection_end_dates(args.draw_database),
        )
        rendered = json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
        if args.output:
            args.output.write_text(rendered, encoding="utf-8")
        else:
            print(rendered, end="")
        if code:
            for row in report["unexplained_complete_noncontrol"]:
                print(
                    f"UNEXPLAINED: {row['lottery_type']} {row['strategy_id']} "
                    f"{row['strategy_version']}",
                    file=sys.stderr,
                )
        return code
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
