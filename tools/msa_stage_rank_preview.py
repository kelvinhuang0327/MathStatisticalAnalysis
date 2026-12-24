"""Show official rank availability and period gaps in staged replay databases."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import defaultdict
from fractions import Fraction
from pathlib import Path
from typing import Any, cast

from lottolab.application import replay_official_ranking as ranking
from lottolab.application.holdout.promotion import DrawReadMode
from lottolab.infrastructure.persistence.replay_backfill_store import SQLiteBackfillStore
from lottolab.infrastructure.persistence.replay_official_ranking_reads import official_ranking_data
from lottolab.interfaces.cli.heavy_slot_dispatch import maybe_exec_under_slot

LOTTERIES = ("BIG_LOTTO", "DAILY_539", "POWER_LOTTO")
WINDOWS = ("FULL", "RECENT_750", "RECENT_300", "RECENT_50")
_WINDOW_LIMITS = {"FULL": None, "RECENT_750": 750, "RECENT_300": 300, "RECENT_50": 50}
_DEFAULT_FIXED_EXPECTATION = ranking.BigLottoExpectations(Fraction(1, 100), Fraction(1, 50))

StrategyKey = tuple[str, str]


def _clear_geometry_cache() -> None:
    probability_cache = getattr(ranking, "_geometry_probability", None)
    clear_cache = getattr(probability_cache, "cache_clear", None)
    if callable(clear_cache):
        clear_cache()


def _read_official_data(
    store: SQLiteBackfillStore, lottery: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    with official_ranking_data(store, lottery, "FULL") as (targets, cell_iterator):
        cells = list(cell_iterator)
    return targets, cells


def _window_input(
    window: str,
    targets: list[dict[str, Any]],
    cells: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    limit = _WINDOW_LIMITS[window]
    if limit is None:
        return targets, cells
    by_run: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for target in targets:
        run_id = target.get("run_id")
        if isinstance(run_id, str):
            by_run[run_id].append(target)
    selected_ids: set[tuple[str, str]] = set()
    for run_id, run_targets in by_run.items():
        ordered = sorted(
            run_targets,
            key=lambda target: ranking.ranking_target_sort_key(
                str(target["target_draw_date"]), str(target["target_draw_id"])
            ),
        )
        selected_ids.update(
            (run_id, str(target["target_draw_id"])) for target in ordered[-limit:]
        )
    selected_targets = [
        target
        for target in targets
        if (target.get("run_id"), target.get("target_draw_id")) in selected_ids
    ]
    selected_cells = [
        cell
        for cell in cells
        if cell.get("manifest_expected") is True
        or cell.get("run_diagnostic") is not None
        or cell.get("scope_status") == "UNLINKED"
        or (cell.get("run_id"), cell.get("target_draw_id")) in selected_ids
    ]
    return selected_targets, selected_cells


def _cell_gap_type(cell: dict[str, Any] | None) -> str | None:
    if cell is None:
        return "MISSING"
    status = cell.get("execution_status")
    if status != "COMPLETE":
        return str(status) if isinstance(status, str) else "UNKNOWN"
    provenance = cell.get("source_history_provenance_status")
    if provenance != "VERIFIED":
        return f"SOURCE_HISTORY_PROVENANCE_{provenance}"
    if cell.get("ticket_evidence_valid") is not True:
        return "TICKET_EVIDENCE"
    return None


def _row_gaps(
    row: dict[str, Any], cells: list[dict[str, Any]]
) -> dict[tuple[str, str], set[str]]:
    raw_targets: object = row.get("target_ids")
    if not isinstance(raw_targets, list):
        return {}
    targets = [target for target in cast(list[object], raw_targets) if isinstance(target, str)]
    identity_fields = (
        "run_id",
        "strategy_id",
        "strategy_version",
        "execution_version",
        "dataset_identity",
    )
    matching_cells = [
        cell
        for cell in cells
        if all(cell.get(field) == row.get(field) for field in identity_fields)
        and isinstance(cell.get("target_draw_id"), str)
    ]
    by_draw: dict[str, dict[str, Any]] = {}
    for cell in matching_cells:
        draw_id = cell["target_draw_id"]
        if draw_id in targets:
            by_draw[draw_id] = cell

    first_complete = next(
        (
            index
            for index, draw_id in enumerate(targets)
            if _cell_gap_type(by_draw.get(draw_id)) is None
        ),
        None,
    )
    gaps: dict[tuple[str, str], set[str]] = defaultdict(set)
    for index, draw_id in enumerate(targets):
        gap_type = _cell_gap_type(by_draw.get(draw_id))
        if gap_type is None:
            continue
        position = "middle" if first_complete is not None and index > first_complete else "opening"
        gaps[(gap_type, position)].add(draw_id)

    return gaps


def _gap_summary(rows: list[dict[str, Any]], cells: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_kind_position: dict[tuple[str, str], dict[str, None]] = defaultdict(dict)
    undetermined_counts: dict[tuple[str, str], int] = defaultdict(int)
    for row in rows:
        row_gaps = _row_gaps(row, cells)
        for key, draw_ids in row_gaps.items():
            raw_targets: object = row.get("target_ids")
            if isinstance(raw_targets, list):
                for draw_id in cast(list[object], raw_targets):
                    if isinstance(draw_id, str) and draw_id in draw_ids:
                        by_kind_position[key].setdefault(draw_id, None)
        if not row_gaps and row.get("rank") is None:
            unknown = row.get("unknown")
            if type(unknown) is int and unknown > 0:
                undetermined_counts[("UNKNOWN_EVIDENCE", "undetermined")] += unknown
            else:
                undetermined_counts[("OFFICIAL_RANKING_EXCLUSION", "undetermined")]
    return [
        {
            "type": kind,
            "position": position,
            "count": len(draw_ids) + undetermined_counts[(kind, position)],
            "draw_ids": list(draw_ids)[:5],
        }
        for (kind, position) in sorted(set(by_kind_position) | set(undetermined_counts))
        for draw_ids in (by_kind_position[(kind, position)],)
    ]


def preview_database_with_expectation(
    database: Path,
    fixed_expectation: ranking.BigLottoExpectations,
    *,
    include_recount_reference: bool = False,
) -> dict[str, Any]:
    # Exact geometry values do not affect official rank presence. Keeping this
    # fixed avoids an expensive portfolio enumeration during a preview.
    ranking.configure_exact_expectation_cache(None)
    original_compute = ranking.compute_geometry_expectations

    def fixed_compute(
        key: tuple[tuple[int, int], ...], ticket_count: int
    ) -> ranking.BigLottoExpectations:
        del key, ticket_count
        return fixed_expectation

    ranking.compute_geometry_expectations = fixed_compute
    _clear_geometry_cache()
    try:
        store = SQLiteBackfillStore(
            database,
            read_only=True,
            ranking_read_mode=DrawReadMode.EXPERIMENT,
        )
        lottery_results: list[dict[str, Any]] = []
        full_reference_rows: list[dict[str, Any]] = []
        for lottery in LOTTERIES:
            window_rows: dict[str, list[dict[str, Any]]] = {}
            window_cells: dict[str, list[dict[str, Any]]] = {}
            strategy_keys: set[StrategyKey] = set()
            targets, full_cells = _read_official_data(store, lottery)
            for window in WINDOWS:
                selected_targets, selected_cells = _window_input(window, targets, full_cells)
                rows = ranking.aggregate_ranking(
                    lottery, window, selected_targets, iter(selected_cells), {}
                )
                window_rows[window] = rows
                if window == "FULL":
                    full_reference_rows.extend({"lottery": lottery, **row} for row in rows)
                window_cells[window] = selected_cells
                strategy_keys.update(
                    (str(row["strategy_id"]), str(row.get("strategy_version") or ""))
                    for row in rows
                    if isinstance(row.get("strategy_id"), str)
                )

            execution_versions: dict[StrategyKey, set[str]] = defaultdict(set)
            for cell in window_cells["FULL"]:
                strategy_id = cell.get("strategy_id")
                strategy_version = cell.get("strategy_version")
                execution_version = cell.get("execution_version")
                if (
                    isinstance(strategy_id, str)
                    and isinstance(strategy_version, str)
                    and isinstance(execution_version, str)
                    and execution_version
                ):
                    execution_versions[(strategy_id, strategy_version)].add(execution_version)
                    strategy_keys.add((strategy_id, strategy_version))

            if not strategy_keys:
                continue
            strategies: list[dict[str, Any]] = []
            for strategy_id, strategy_version in sorted(strategy_keys):
                multiple_versions = len(execution_versions[(strategy_id, strategy_version)]) > 1
                window_summaries: dict[str, dict[str, Any]] = {}
                for window in WINDOWS:
                    strategy_rows = [
                        row
                        for row in window_rows[window]
                        if row.get("strategy_id") == strategy_id
                        and (row.get("strategy_version") or "") == strategy_version
                        and row.get("scope_status") == "MANIFEST"
                    ]
                    has_rank: bool | None
                    reason: str | None = None
                    if multiple_versions:
                        has_rank = None
                        reason = "MULTIPLE_EXECUTION_VERSIONS"
                    else:
                        has_rank = any(
                            type(row.get("rank")) is int and row["rank"] > 0
                            for row in strategy_rows
                        )
                    gap_rows = (
                        [row for row in strategy_rows if type(row.get("rank")) is int]
                        if has_rank is True
                        else strategy_rows
                    )
                    gaps: list[dict[str, Any]] = _gap_summary(
                        gap_rows, window_cells[window]
                    ) if reason is None else []
                    if reason is not None:
                        gaps = [{"type": reason, "position": "unknown", "count": 0, "draw_ids": []}]
                    window_summaries[window] = {"has_rank": has_rank, "gaps": gaps}
                strategies.append(
                    {
                        "strategy_id": strategy_id,
                        "strategy_version": strategy_version,
                        "windows": window_summaries,
                    }
                )
            lottery_results.append({"lottery_type": lottery, "strategies": strategies})
        result: dict[str, Any] = {"database": database.name, "lotteries": lottery_results}
        if include_recount_reference:
            result["recount_reference_rows"] = full_reference_rows
        return result
    finally:
        ranking.compute_geometry_expectations = original_compute
        _clear_geometry_cache()


def preview_database(
    database: Path, *, include_recount_reference: bool = False
) -> dict[str, Any]:
    return preview_database_with_expectation(
        database,
        _DEFAULT_FIXED_EXPECTATION,
        include_recount_reference=include_recount_reference,
    )


def _summary(results: list[dict[str, Any]]) -> tuple[int, int]:
    ranked = 0
    total = 0
    for result in results:
        for lottery in result["lotteries"]:
            for strategy in lottery["strategies"]:
                total += 1
                if strategy["windows"]["FULL"]["has_rank"] is True:
                    ranked += 1
    return ranked, total


def _render_text(results: list[dict[str, Any]], ranked: int, total: int) -> str:
    lines = [f"會有 FULL 名次 {ranked}/{total}"]
    for result in results:
        lines.append(f"資料庫: {result['database']}")
        for lottery in result["lotteries"]:
            for strategy in lottery["strategies"]:
                identity = json.dumps(
                    [strategy["strategy_id"], strategy["strategy_version"]],
                    ensure_ascii=False,
                )
                windows: list[str] = []
                for window in WINDOWS:
                    item = strategy["windows"][window]
                    state = "有名次" if item["has_rank"] is True else (
                        "無法判定" if item["has_rank"] is None else "無名次"
                    )
                    gap_text = "; ".join(
                        f"{gap['type']} {gap['position']} {gap['count']} 格, 前 5 期號 "
                        f"{','.join(gap['draw_ids'])}"
                        for gap in item["gaps"]
                    )
                    windows.append(f"{window}={state}" + (f" ({gap_text})" if gap_text else ""))
                lines.append(f"{lottery} {identity}: " + "; ".join(windows))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("databases", nargs="+", type=Path, help="staged replay database paths")
    parser.add_argument("--expect-full-ranked", type=int)
    parser.add_argument("--json", action="store_true", help="emit JSON without outcome data")
    parser.add_argument(
        "--include-recount-reference",
        action="store_true",
        help="include official FULL ranking totals for independent recounts",
    )
    args = parser.parse_args(argv)
    if args.expect_full_ranked is not None and args.expect_full_ranked < 0:
        parser.error("--expect-full-ranked must be non-negative")
    if args.include_recount_reference and not args.json:
        parser.error("--include-recount-reference requires --json")
    if argv is None:
        queued = maybe_exec_under_slot(
            "stage-rank-preview",
            [sys.executable, "-B", str(Path(__file__).resolve()), *sys.argv[1:]],
        )
        if queued is not None:
            return queued

    results: list[dict[str, Any]] = []
    for raw_database in args.databases:
        database = raw_database.expanduser().resolve()
        try:
            results.append(
                preview_database(
                    database,
                    include_recount_reference=args.include_recount_reference,
                )
            )
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
            print(f"讀取失敗: {database.name} ({type(exc).__name__})", file=sys.stderr)
            return 2
    ranked, total = _summary(results)
    assertion_passed = args.expect_full_ranked is None or ranked == args.expect_full_ranked
    if args.json:
        payload = {
            "summary": f"會有 FULL 名次 {ranked}/{total}",
            "databases": results,
            "assertion_passed": assertion_passed,
        }
        print(json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False))
    else:
        print(_render_text(results, ranked, total))
    return 0 if assertion_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
