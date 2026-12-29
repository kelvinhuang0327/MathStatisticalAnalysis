"""Show official rank availability and period gaps in staged replay databases."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from collections.abc import Generator
from contextlib import contextmanager
from fractions import Fraction
from itertools import groupby
from pathlib import Path
from typing import Any, cast

from lottolab.application import replay_official_ranking as ranking
from lottolab.application.holdout.promotion import DrawReadMode
from lottolab.infrastructure.persistence.project_database_paths import (
    project_database_environment,
)
from lottolab.infrastructure.persistence.replay_backfill_store import SQLiteBackfillStore
from lottolab.infrastructure.persistence.replay_official_ranking_reads import official_ranking_data
from lottolab.interfaces.cli.heavy_slot_dispatch import (
    maybe_exec_under_slot,
    require_space_before_queue,
)

LOTTERIES = ("BIG_LOTTO", "DAILY_539", "POWER_LOTTO")
WINDOWS = ("FULL", "RECENT_750", "RECENT_300", "RECENT_50")
_WINDOW_LIMITS = {"FULL": None, "RECENT_750": 750, "RECENT_300": 300, "RECENT_50": 50}
_DEFAULT_FIXED_EXPECTATION = ranking.BigLottoExpectations(Fraction(1, 100), Fraction(1, 50))
_PREVIEW_METRIC_FIELDS = (
    "exact_expectation",
    "structural_gain",
    "predictive_gain",
    "predictive_gain_ci_low",
    "predictive_gain_ci_high",
    "predictive_gain_p_value",
    "predictive_gain_p_holm",
    "predictive_gain_shrunk",
    "minimum_detectable_gain",
    "zero_predictive_gain",
    "comparison_p_holm",
)
_PREVIEW_METRICS_STATUS = "預覽未計算"

StrategyKey = tuple[str, str]
# (lottery type, strategy id, strategy version): the unit a take-over replaces.
CohortKey = tuple[str, str, str]
_OFFICIAL_DATABASE_VARIABLE = "LOTTOLAB_REPLAY_BACKFILL_DB"
_VERDICT_LABELS = {
    "ADDED": "新增",
    "KEPT": "維持",
    "LOST": "會失去",
    "UNDETERMINED": "無法判定",
}
_REASON_LABELS = {
    "TICKET_COUNT_MISMATCH": "票數不一致",
    "MIDDLE_GAP": "中間缺期",
    "DUPLICATE_VERSION": "版本重複",
    "OPENING_GAP": "開頭有非暖身缺期",
    "OFFICIAL_RANKING_EXCLUSION": "官方排行排除",
    "NOT_READABLE": "挑選期內讀不到",
    "WINDOW_UNDETERMINED": "窗口無法判定",
}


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
    target_set = set(targets)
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
        if draw_id in target_set:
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


def _gap_summary(
    rows: list[dict[str, Any]], cells: list[dict[str, Any]], *, limit: int | None = 5
) -> list[dict[str, Any]]:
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
            "draw_ids": list(draw_ids)[:limit],
        }
        for (kind, position) in sorted(set(by_kind_position) | set(undetermined_counts))
        for draw_ids in (by_kind_position[(kind, position)],)
    ]


@contextmanager
def _fixed_geometry(fixed_expectation: ranking.BigLottoExpectations) -> Generator[None]:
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
        yield
    finally:
        ranking.compute_geometry_expectations = original_compute
        _clear_geometry_cache()


def preview_database_with_expectation(
    database: Path,
    fixed_expectation: ranking.BigLottoExpectations,
    *,
    include_recount_reference: bool = False,
    stage_details: dict[CohortKey, dict[str, Any]] | None = None,
    full_only: bool = False,
) -> dict[str, Any]:
    if full_only and (stage_details is not None or include_recount_reference):
        raise ValueError("detailed or recount output requires all preview windows")
    windows = ("FULL",) if full_only else WINDOWS
    with _fixed_geometry(fixed_expectation):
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
            strategy_cells: dict[str, dict[StrategyKey, list[dict[str, Any]]]] = {}
            strategy_keys: set[StrategyKey] = set()
            targets, full_cells = _read_official_data(store, lottery)
            for window in windows:
                selected_targets, selected_cells = _window_input(window, targets, full_cells)
                rows = ranking.aggregate_ranking(
                    lottery, window, selected_targets, iter(selected_cells), {},
                    availability_only=full_only,
                )
                window_rows[window] = rows
                if window == "FULL":
                    full_reference_rows.extend(
                        _preview_reference_row(lottery, row)
                        for row in rows
                    )
                window_cells[window] = selected_cells
                grouped: dict[StrategyKey, list[dict[str, Any]]] = defaultdict(list)
                for cell in selected_cells:
                    cell_id = cell.get("strategy_id")
                    if isinstance(cell_id, str):
                        grouped[(cell_id, str(cell.get("strategy_version") or ""))].append(cell)
                strategy_cells[window] = grouped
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
                for window in windows:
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
                        gap_rows, strategy_cells[window].get((strategy_id, strategy_version), []),
                        limit=None if full_only else 5,
                    ) if reason is None else []
                    if reason is not None:
                        gaps = [{"type": reason, "position": "unknown", "count": 0, "draw_ids": []}]
                    window_summaries[window] = {"has_rank": has_rank, "gaps": gaps}
                if stage_details is not None:
                    stage_details[(lottery, strategy_id, strategy_version)] = _stage_detail(
                        (strategy_id, strategy_version), targets, full_cells, window_rows
                    )
                strategies.append(
                    {
                        "strategy_id": strategy_id,
                        "strategy_version": strategy_version,
                        "windows": window_summaries,
                    }
                )
            lottery_results.append({"lottery_type": lottery, "strategies": strategies})
        result: dict[str, Any] = {
            "database": database.name,
            "lotteries": lottery_results,
            "big_lotto_gain_metrics_status": _PREVIEW_METRICS_STATUS,
        }
        if include_recount_reference:
            result["recount_reference_rows"] = full_reference_rows
        return result


def preview_database(
    database: Path, *, include_recount_reference: bool = False, full_only: bool = False
) -> dict[str, Any]:
    return preview_database_with_expectation(
        database,
        _DEFAULT_FIXED_EXPECTATION,
        include_recount_reference=include_recount_reference,
        full_only=full_only,
    )


def _preview_reference_row(lottery: str, row: dict[str, Any]) -> dict[str, Any]:
    result = {"lottery": lottery, **row}
    if lottery == "BIG_LOTTO":
        result.update(dict.fromkeys(_PREVIEW_METRIC_FIELDS))
        result["gain_metrics_status"] = _PREVIEW_METRICS_STATUS
    return result


def _standing(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Collapse one strategy version's official rows for one window."""
    manifest = [row for row in rows if row.get("scope_status") == "MANIFEST"]
    ranked = [row for row in manifest if type(row.get("rank")) is int and row["rank"] > 0]
    best = max(ranked or manifest, key=lambda row: int(row.get("evaluated") or 0), default=None)
    return {
        "ranked": bool(ranked),
        "rank": best["rank"] if ranked and best is not None else None,
        "evaluated": 0 if best is None else int(best.get("evaluated") or 0),
    }


def _stage_reasons(
    targets: list[dict[str, Any]], cells: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Explain from one strategy version's stored cells why it cannot be ranked."""
    reasons: list[dict[str, Any]] = []
    versions = {str(cell.get("execution_version")) for cell in cells}
    run_ids = {str(cell.get("run_id")) for cell in cells}
    if len(versions) > 1 or len(run_ids) > 1:
        seen = Counter(str(cell.get("target_draw_id")) for cell in cells)
        reasons.append(
            {
                "type": "DUPLICATE_VERSION",
                "periods": sum(1 for count in seen.values() if count > 1),
                "detail": f"{len(versions)} 個執行版本, {len(run_ids)} 個 run",
            }
        )
    ticket_counts = Counter(
        len(cell.get("tickets") or [])
        for cell in cells
        if cell.get("execution_status") == "COMPLETE"
    )
    if len(ticket_counts) > 1:
        reasons.append(
            {
                "type": "TICKET_COUNT_MISMATCH",
                "periods": sum(ticket_counts.values()) - max(ticket_counts.values()),
                "detail": ", ".join(
                    f"{size} 注 {periods} 期" for size, periods in sorted(ticket_counts.items())
                ),
            }
        )
    middle: list[str] = []
    opening: list[str] = []
    for run_id in sorted(run_ids):
        by_draw = {
            str(cell["target_draw_id"]): cell
            for cell in cells
            if str(cell.get("run_id")) == run_id
        }
        ordered = sorted(
            (target for target in targets if str(target.get("run_id")) == run_id),
            key=lambda target: ranking.ranking_target_sort_key(
                str(target["target_draw_date"]), str(target["target_draw_id"])
            ),
        )
        evaluating = False
        for target in ordered:
            draw_id = str(target["target_draw_id"])
            gap_type = _cell_gap_type(by_draw.get(draw_id))
            if gap_type is None:
                evaluating = True
            elif evaluating:
                middle.append(draw_id)
            elif gap_type != "NOT_ELIGIBLE":
                opening.append(draw_id)
    for kind, draw_ids in (("MIDDLE_GAP", middle), ("OPENING_GAP", opening)):
        if draw_ids:
            reasons.append(
                {"type": kind, "periods": len(draw_ids), "detail": ",".join(draw_ids[:5])}
            )
    return reasons


def _stage_detail(
    identity: StrategyKey,
    targets: list[dict[str, Any]],
    cells: list[dict[str, Any]],
    window_rows: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    strategy_cells = [
        cell
        for cell in cells
        if (cell.get("strategy_id"), cell.get("strategy_version") or "") == identity
        and cell.get("manifest_expected") is not True
        and cell.get("scope_status") not in ("UNLINKED", "OUTSIDE_MANIFEST")
    ]
    matching = {
        window: [
            row
            for row in window_rows[window]
            if (row.get("strategy_id"), row.get("strategy_version") or "") == identity
        ]
        for window in WINDOWS
    }
    standings = {window: _standing(matching[window]) for window in WINDOWS}
    reasons = _stage_reasons(targets, strategy_cells)
    if not standings["FULL"]["ranked"] and not reasons:
        explanations = sorted(
            {
                str(value)
                for row in matching["FULL"]
                for value in (row.get("unknown_reason"), row.get("ranking_exclusion_reason"))
                if value
            }
        )
        reasons.append(
            {
                "type": "OFFICIAL_RANKING_EXCLUSION",
                "periods": 0,
                "detail": "; ".join(explanations),
            }
        )
    undetermined = any(reason["type"] == "DUPLICATE_VERSION" for reason in reasons)
    if not standings["FULL"]["ranked"] and any(
        row.get("scope_status") == "WINDOW_UNDETERMINED" for row in matching["FULL"]
    ):
        undetermined = True
        reasons.append({"type": "WINDOW_UNDETERMINED", "periods": 0, "detail": ""})
    return {"windows": standings, "reasons": reasons, "undetermined": undetermined}


def _stage_identities(database: Path) -> set[CohortKey]:
    """Every strategy version the stage claims to hold; reads identities only."""
    store = SQLiteBackfillStore(database, read_only=True)
    with store.read_connection() as connection:
        return {
            (str(lottery), str(strategy_id), str(version))
            for lottery, strategy_id, version in connection.execute(
                "SELECT lottery_type,strategy_id,strategy_version "
                "FROM replay_backfill_strategy_inventory"
            )
        }


def _official_standings(
    database: Path, wanted: set[CohortKey]
) -> dict[CohortKey, dict[str, dict[str, Any]]]:
    """What the official ranking shows today, read-only and through lineage."""
    store = SQLiteBackfillStore(database, read_only=True, ranking_read_mode=DrawReadMode.EXPERIMENT)
    rows_by_key: dict[CohortKey, dict[str, list[dict[str, Any]]]] = {}
    with _fixed_geometry(_DEFAULT_FIXED_EXPECTATION):
        for lottery in sorted({key[0] for key in wanted}):
            names = {key[1:] for key in wanted if key[0] == lottery}
            with store.official_ranking_snapshot(lottery, "FULL") as (targets, cells, lineage):
                targets_by_run: dict[str, list[dict[str, Any]]] = defaultdict(list)
                for target in targets:
                    targets_by_run[str(target["run_id"])].append(target)
                # One run at a time: the official database does not fit in memory.
                for run_id, group in groupby(cells, key=lambda cell: str(cell["run_id"])):
                    run_cells = list(group)
                    if not any(
                        (cell.get("strategy_id"), cell.get("strategy_version")) in names
                        for cell in run_cells
                    ):
                        continue
                    for window in WINDOWS:
                        selected, _ = _window_input(window, targets_by_run.get(run_id, []), [])
                        for row in ranking.aggregate_ranking(
                            lottery,
                            window,
                            selected,
                            iter(run_cells),
                            {},
                            lineage_resolutions=lineage,
                        ):
                            key = (
                                lottery,
                                str(row["strategy_id"]),
                                str(row.get("strategy_version") or ""),
                            )
                            if key in wanted:
                                windows = rows_by_key.setdefault(
                                    key, {name: [] for name in WINDOWS}
                                )
                                windows[window].append(
                                    {
                                        field: row.get(field)
                                        for field in ("scope_status", "rank", "evaluated")
                                    }
                                )
    return {
        key: {window: _standing(rows[window]) for window in WINDOWS}
        for key, rows in rows_by_key.items()
    }


def _compare_strategy(
    key: CohortKey,
    detail: dict[str, Any] | None,
    official: dict[str, dict[str, Any]] | None,
) -> dict[str, Any]:
    empty = {"ranked": False, "rank": None, "evaluated": 0}
    current = official or {window: dict(empty) for window in WINDOWS}
    if detail is None:
        after = {window: dict(empty) for window in WINDOWS}
        reasons: list[dict[str, Any]] = [{"type": "NOT_READABLE", "periods": 0, "detail": ""}]
        undetermined = True
    else:
        after = detail["windows"]
        reasons = detail["reasons"]
        undetermined = detail["undetermined"]
    lost = [
        window
        for window in WINDOWS
        if current[window]["ranked"] and not after[window]["ranked"]
    ]
    if undetermined:
        verdict = "UNDETERMINED"
    elif lost:
        verdict = "LOST"
    elif after["FULL"]["ranked"] and not current["FULL"]["ranked"]:
        verdict = "ADDED"
    else:
        verdict = "KEPT"
    return {
        "lottery_type": key[0],
        "strategy_id": key[1],
        "strategy_version": key[2],
        "verdict": verdict,
        "reasons": reasons,
        "current": current["FULL"],
        "after": after["FULL"],
        "lost_windows": lost,
        "in_official_database": official is not None,
    }


def compare_with_official(
    databases: list[Path],
    details: list[dict[CohortKey, dict[str, Any]]],
    official_database: Path,
) -> dict[str, Any]:
    identities = [
        _stage_identities(database) | set(detail)
        for database, detail in zip(databases, details, strict=True)
    ]
    official = _official_standings(official_database, set[CohortKey]().union(*identities))
    counts = dict.fromkeys(_VERDICT_LABELS, 0)
    compared: list[dict[str, Any]] = []
    for database, keys, detail in zip(databases, identities, details, strict=True):
        strategies = [
            _compare_strategy(key, detail.get(key), official.get(key)) for key in sorted(keys)
        ]
        for strategy in strategies:
            counts[strategy["verdict"]] += 1
        compared.append(
            {"database": database.name, "path": str(database), "strategies": strategies}
        )
    return {
        "official_database": str(official_database),
        "counts": counts,
        "databases": compared,
    }


def _render_comparison(comparison: dict[str, Any]) -> str:
    totals = ", ".join(
        f"{label} {comparison['counts'][verdict]}" for verdict, label in _VERDICT_LABELS.items()
    )
    lines = [f"和正式庫比較: {totals}"]
    for database in comparison["databases"]:
        lines.append(f"資料庫: {database['path']}")
        for strategy in database["strategies"]:
            standings = " -> ".join(
                (f"第 {item['rank']} 名" if item["ranked"] else "無名次")
                + f" ({item['evaluated']} 期)"
                for item in (strategy["current"], strategy["after"])
            )
            reason_text = "; ".join(
                f"{_REASON_LABELS[reason['type']]} {reason['periods']} 期"
                + (f" [{reason['detail']}]" if reason["detail"] else "")
                for reason in strategy["reasons"]
            )
            lost = (
                f"; 失去窗口 {','.join(strategy['lost_windows'])}"
                if strategy["lost_windows"]
                else ""
            )
            identity = json.dumps(
                [strategy["strategy_id"], strategy["strategy_version"]], ensure_ascii=False
            )
            lines.append(
                f"{_VERDICT_LABELS[strategy['verdict']]} {strategy['lottery_type']} {identity}: "
                f"{standings}" + lost + (f"; {reason_text}" if reason_text else "")
            )
    return "\n".join(lines)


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
    lines = [
        f"會有 FULL 名次 {ranked}/{total}",
        "大樂透精確期望、增益、信賴區間與 p 值: 預覽未計算",
    ]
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
    parser.add_argument(
        "--compare-official",
        action="store_true",
        help="compare with the registered official database (read-only); "
        "exit 1 if any strategy would lose its rank or cannot be determined",
    )
    parser.add_argument(
        "--official-database",
        type=Path,
        help="compare with this database instead of the registered one",
    )
    args = parser.parse_args(argv)
    if args.expect_full_ranked is not None and args.expect_full_ranked < 0:
        parser.error("--expect-full-ranked must be non-negative")
    if args.include_recount_reference and not args.json:
        parser.error("--include-recount-reference requires --json")
    if argv is None:
        with require_space_before_queue(3.0, failure_code=2):
            queued = maybe_exec_under_slot(
                "stage-rank-preview",
                [sys.executable, "-B", str(Path(__file__).resolve()), *sys.argv[1:]],
            )
        if queued is not None:
            return queued

    comparing = args.compare_official or args.official_database is not None
    results: list[dict[str, Any]] = []
    databases: list[Path] = []
    details: list[dict[CohortKey, dict[str, Any]]] = []
    for raw_database in args.databases:
        database = raw_database.expanduser().resolve()
        databases.append(database)
        try:
            if comparing:
                detail: dict[CohortKey, dict[str, Any]] = {}
                details.append(detail)
                results.append(
                    preview_database_with_expectation(
                        database,
                        _DEFAULT_FIXED_EXPECTATION,
                        include_recount_reference=args.include_recount_reference,
                        stage_details=detail,
                    )
                )
            else:
                results.append(
                    preview_database(
                        database,
                        include_recount_reference=args.include_recount_reference,
                    )
                )
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
            print(f"讀取失敗: {database.name} ({type(exc).__name__})", file=sys.stderr)
            return 2
    comparison: dict[str, Any] | None = None
    if comparing:
        try:
            official_database: Path | None = args.official_database
            if official_database is None:
                registered = project_database_environment({}).get(_OFFICIAL_DATABASE_VARIABLE)
                if not registered:
                    raise ValueError("no official database is registered")
                official_database = Path(registered)
            comparison = compare_with_official(
                databases, details, official_database.expanduser().resolve()
            )
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
            print(f"無法和正式庫比較 ({type(exc).__name__}): 無法判定", file=sys.stderr)
            return 2
    ranked, total = _summary(results)
    assertion_passed = args.expect_full_ranked is None or ranked == args.expect_full_ranked
    if args.json:
        payload = {
            "summary": f"會有 FULL 名次 {ranked}/{total}",
            "big_lotto_gain_metrics_status": _PREVIEW_METRICS_STATUS,
            "databases": results,
            "assertion_passed": assertion_passed,
        }
        if comparison is not None:
            payload["comparison"] = comparison
        print(json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False))
    else:
        print(_render_text(results, ranked, total))
        if comparison is not None:
            print(_render_comparison(comparison))
    unsafe = comparison is not None and (
        comparison["counts"]["LOST"] + comparison["counts"]["UNDETERMINED"] > 0
    )
    return 0 if assertion_passed and not unsafe else 1


if __name__ == "__main__":
    raise SystemExit(main())
