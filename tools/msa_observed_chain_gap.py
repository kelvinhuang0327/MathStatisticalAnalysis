#!/usr/bin/env python3
"""Read-only preview of observed replay execution versions outside explicit chains.

The database query returns cohort/version metadata only. Every cell query is
bounded by the current experiment selection end in SQL and never selects a
draw result, payload, or complete run manifest.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound
from lottolab.infrastructure.persistence.replay_backfill_lineage import (
    ExecutionCohortKey,
    _resolve_execution_group,  # pyright: ignore[reportPrivateUsage] # Bounded SQL input avoids full-draw resolver scan.
)

OBSERVED_REASON = "OBSERVED_EXECUTION_OUTSIDE_EXPLICIT_CHAIN"
ROOT = Path("/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis")
DEFAULT_DS1 = (
    ROOT / ".task-data/_scratch/ds1-delivery-status-20261213/default-report/delivery-status.json"
)
DEFAULT_RANKING = ROOT / ".task-data/_scratch/ranking-first-rate-r6-20261212/ranking-results.json"
DEFAULT_DB = (
    ROOT / ".task-data/_scratch/ranking-cutoff-verification/readonly/replay-backfill.sqlite3"
)
FORMAL_DB = ROOT / "data/databases/replay-backfill.sqlite3"
DEFAULT_OUT = ROOT / ".task-data/_scratch/n11-observed-chain-gap"


def _round_trip(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False))


def _canonical_sha256(value: Any) -> str:
    value = _round_trip(value)
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _raw_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_json(path: Path) -> tuple[Any, dict[str, Any]]:
    raw = path.read_bytes()
    value = json.loads(raw)
    return value, {
        "path": str(path.resolve()),
        "size_bytes": len(raw),
        "raw_bytes_sha256": _raw_sha256(raw),
        "canonical_json_sha256": _canonical_sha256(value),
    }


def historical_full_value_identities(ranking_data: Any) -> set[tuple[str, str, str]]:
    """Return exact strategy identity keys with non-null historical FULL values.

    Numeric rates are intentionally not returned or copied into the report.
    """
    if not isinstance(ranking_data, dict):
        return set()
    ranking = cast(dict[str, Any], ranking_data)
    rows = ranking.get("BIG_LOTTO/FULL")
    if not isinstance(rows, dict):
        return set()
    full_rows = cast(dict[str, Any], rows)
    items = full_rows.get("items")
    if not isinstance(items, list):
        return set()
    item_list = cast(list[Any], items)
    result: set[tuple[str, str, str]] = set()
    for raw_item in item_list:
        if not isinstance(raw_item, dict):
            continue
        item = cast(dict[str, Any], raw_item)
        if item.get("rate") is None:
            continue
        strategy_id = item.get("strategy_id")
        strategy_version = item.get("strategy_version")
        lottery = full_rows.get("lottery_type")
        if isinstance(strategy_id, str) and isinstance(strategy_version, str):
            if lottery is None:
                lottery = "BIG_LOTTO"
            if isinstance(lottery, str):
                result.add((lottery, strategy_id, strategy_version))
    return result


def _observed_targets(ds1_data: Any) -> list[dict[str, Any]]:
    if not isinstance(ds1_data, dict):
        raise ValueError("DS1 report must be a JSON object")
    data = cast(dict[str, Any], ds1_data)
    strategies = data.get("strategies")
    if not isinstance(strategies, list):
        raise ValueError("DS1 report has no strategies array")
    strategy_list = cast(list[Any], strategies)
    selected: list[dict[str, Any]] = []
    for raw_item in strategy_list:
        if not isinstance(raw_item, dict):
            continue
        item = cast(dict[str, Any], raw_item)
        if item.get("lineage_reason") != OBSERVED_REASON and item.get("reason") != OBSERVED_REASON:
            continue
        required = (item.get("lottery_type"), item.get("strategy_id"), item.get("strategy_version"))
        if not all(isinstance(value, str) for value in required):
            raise ValueError("observed chain candidate has incomplete identity")
        selected.append(_round_trip(item))
    selected.sort(
        key=lambda item: (item["lottery_type"], item["strategy_id"], item["strategy_version"])
    )
    return selected


def _db_stat(path: Path) -> dict[str, int | str]:
    info = path.stat()
    return {
        "path": str(path.resolve()),
        "size_bytes": info.st_size,
        "mtime_ns": info.st_mtime_ns,
        "mode": oct(info.st_mode & 0o777),
    }


def validate_database_copy(path: Path, approved_copy: Path, formal_db: Path) -> Path:
    resolved = path.resolve(strict=True)
    if resolved == formal_db.resolve():
        raise ValueError("refusing to inspect the formal replay database")
    if resolved != approved_copy.resolve(strict=True):
        raise ValueError(f"database path is not the recognized read-only copy: {resolved}")
    return resolved


def validate_scratch_output(path: Path, scratch_root: Path) -> Path:
    resolved = path.resolve()
    scratch = scratch_root.resolve(strict=True)
    if not resolved.is_relative_to(scratch):
        raise ValueError(f"output path must stay under {scratch}")
    return resolved


def open_read_only_copy(path: Path, formal_db: Path) -> sqlite3.Connection:
    resolved = path.resolve(strict=True)
    if resolved == formal_db.resolve():
        raise ValueError("refusing to inspect the formal replay database")
    connection = sqlite3.connect(resolved.as_uri() + "?mode=ro", uri=True, timeout=30)
    connection.execute("PRAGMA query_only=ON")
    if connection.execute("PRAGMA query_only").fetchone() != (1,):
        connection.close()
        raise RuntimeError("SQLite query_only could not be enabled")
    return connection


def _decision_shape(decisions: list[tuple[Any, ...]]) -> dict[str, Any]:
    roots = sorted(
        {row[1] for row in decisions if row[0] == "ACTIVATE" and isinstance(row[1], str)}
    )
    edges = {
        row[1]: row[2]
        for row in decisions
        if row[0] == "SUPERSEDE" and isinstance(row[1], str) and isinstance(row[2], str)
    }
    nodes = set(roots)
    for prior, successor in edges.items():
        nodes.add(prior)
        nodes.add(successor)
    terminal_candidates = sorted(nodes - set(edges))
    return {
        "activation_roots": roots,
        "terminal_candidates": terminal_candidates,
        "decision_nodes": sorted(nodes),
    }


def inspect_metadata(
    db_path: Path,
    formal_db_path: Path,
    targets: list[dict[str, Any]],
    *,
    selection_bound_for: Callable[[str], int | None] | None = None,
) -> tuple[dict[tuple[str, str, str], dict[str, Any]], dict[str, Any]]:
    """Read bounded cohort/version and decision metadata, using existing resolver logic."""
    before = _db_stat(db_path)
    connection = open_read_only_copy(db_path, formal_db_path)
    results: dict[tuple[str, str, str], dict[str, Any]] = {}
    try:
        connection.execute("BEGIN")
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
                "('replay_backfill_cells','replay_backfill_execution_lineage')"
            )
        }
        if "replay_backfill_cells" not in tables:
            raise ValueError("database copy has no replay_backfill_cells table")
        has_decisions = "replay_backfill_execution_lineage" in tables
        bound_lookup: Callable[[str], int | None] = selection_bound_for or (
            lambda lottery: draw_upper_bound(lottery, DrawReadMode.EXPERIMENT)
        )
        for target in targets:
            key = cast(
                ExecutionCohortKey,
                (target["lottery_type"], target["strategy_id"], target["strategy_version"]),
            )
            bound = bound_lookup(key[0])
            if not isinstance(bound, int):
                raise ValueError(f"no integer experiment selection bound for {key[0]}")
            raw_rows = connection.execute(
                "SELECT execution_version,COUNT(*) "
                "FROM replay_backfill_cells "
                "WHERE lottery_type=? AND strategy_id=? AND strategy_version=? "
                "AND CASE WHEN trim(target_draw_id)<>'' "
                "AND target_draw_id NOT GLOB '*[^0-9]*' "
                "THEN CAST(target_draw_id AS INTEGER)<=? ELSE 0 END "
                "GROUP BY execution_version ORDER BY execution_version",
                (*key, bound),
            ).fetchall()
            rows = cast(list[tuple[object, object]], raw_rows)
            versions = {version for version, _count in rows if isinstance(version, str)}
            decisions: list[tuple[Any, ...]] = []
            if has_decisions:
                decisions = cast(
                    list[tuple[Any, ...]],
                    connection.execute(
                        "SELECT decision_type,execution_version,replacement_execution_version,"
                        "decision_actor,decision_basis,source_locator,source_sha256 "
                        "FROM replay_backfill_execution_lineage "
                        "WHERE lottery_type=? AND strategy_id=? AND strategy_version=? "
                        "ORDER BY decision_type,execution_version,replacement_execution_version",
                        key,
                    ).fetchall(),
                )
            parsed = _resolve_execution_group(key, versions, decisions)
            decision_shape = _decision_shape(decisions)
            chain_nodes = set(decision_shape["decision_nodes"])
            out_of_chain = sorted(versions - chain_nodes)
            selected_counts = {
                version: count
                for version, count in rows
                if isinstance(version, str) and isinstance(count, int)
            }
            # Retain only non-outcome decision metadata in the report.
            safe_decisions = [
                {
                    "decision_type": row[0],
                    "execution_version": row[1],
                    "replacement_execution_version": row[2],
                    "decision_actor": row[3],
                    "decision_basis": row[4],
                    "source_sha256": row[6],
                }
                for row in decisions
            ]
            results[key] = {
                "selection_upper_bound": bound,
                "selected_cell_count_by_execution_version": selected_counts,
                "observed_execution_versions": sorted(versions),
                "explicit_activation_roots": decision_shape["activation_roots"],
                "explicit_terminal_candidates": decision_shape["terminal_candidates"],
                "explicit_decision_nodes": decision_shape["decision_nodes"],
                "out_of_chain_observed_versions": out_of_chain,
                "resolver_status": parsed.lineage_status,
                "resolver_reason": parsed.reason,
                "resolved_chain": list(parsed.lineage_execution_versions),
                "effective_execution_version": parsed.effective_execution_version,
                "decisions": safe_decisions,
                "planner_candidate_status": "UNKNOWN_WITHOUT_RUN_MANIFEST_READ",
                "run_manifest_and_target_proof": "UNKNOWN_NOT_READ_BY_SCOPE",
                "minimum_run_proof_needed": [
                    "exact Run identity matching lottery/strategy/version/execution version",
                    "complete target set and successful cell payloads through the selection cutoff",
                    "source and per-target cutoff evidence proving no future draw was read",
                ],
            }
        connection.execute("COMMIT")
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    finally:
        connection.close()
    after = _db_stat(db_path)
    return results, {
        "before": before,
        "after": after,
        "unchanged": before == after,
        "sqlite_query_only": True,
        "draw_values_selected": False,
        "payload_selected": False,
        "full_manifests_selected": False,
        "selection_bound_applied_in_sql": True,
    }


def build_report(
    ds1_path: Path, ranking_path: Path, db_path: Path, formal_db_path: Path
) -> dict[str, Any]:
    ds1_data, ds1_source = _read_json(ds1_path)
    ranking_data, ranking_source = _read_json(ranking_path)
    targets = _observed_targets(ds1_data)
    historical_values = historical_full_value_identities(ranking_data)
    metadata, db_audit = inspect_metadata(db_path, formal_db_path, targets)
    rows: list[dict[str, Any]] = []
    for target in targets:
        key = (target["lottery_type"], target["strategy_id"], target["strategy_version"])
        metadata_row = metadata.get(key, {})
        has_historical_value = key in historical_values
        if has_historical_value:
            historical_status = "EXACT_IDENTITY_HAS_NON_NULL_FULL_VALUE"
        else:
            historical_status = "NO_NON_NULL_FULL_VALUE_FOR_EXACT_IDENTITY"
        rows.append(
            {
                "lottery_type": key[0],
                "strategy_id": key[1],
                "strategy_version": key[2],
                "identity_label": "disjoint_repair_v1"
                if "__disjoint_repair_v1" in key[1]
                else "original_or_other_exact_id",
                "ds1_bucket": target.get("bucket", "UNKNOWN"),
                "ds1_reason": target.get("reason", "UNKNOWN"),
                "ds1_lineage_reason": target.get("lineage_reason", "UNKNOWN"),
                "ds1_lineage_skip_reason": target.get("lineage_skip_reason", "UNKNOWN"),
                "ds1_execution_version_count": target.get("execution_version_count", "UNKNOWN"),
                "multi_version_chain_candidate": target.get(
                    "multi_version_chain_candidate", "UNKNOWN"
                ),
                "historical_full_status": historical_status,
                **metadata_row,
            }
        )
    return {
        "schema_version": 1,
        "task": "N11 observed execution chain gap preview",
        "sources": {"ds1": ds1_source, "historical_ranking": ranking_source},
        "database_audit": db_audit,
        "database_source": str(db_path.resolve()),
        "selection_window": "EXPERIMENT selection_end inclusive; SQL cutoff before grouping",
        "comparison_policy": (
            "Exact lottery_type/strategy_id/strategy_version; no short-name match; "
            "non-null FULL membership only; numeric rates omitted"
        ),
        "target_count": len(rows),
        "historical_full_non_null_identity_matches": sum(
            row["historical_full_status"] == "EXACT_IDENTITY_HAS_NON_NULL_FULL_VALUE"
            for row in rows
        ),
        "rows": rows,
    }


def write_report(report: dict[str, Any], out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    normalized = _round_trip(report)
    (out_dir / "chain-gap.json").write_text(
        json.dumps(normalized, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    lines = [
        "# N11 observed execution chain gap",
        "",
        f"Exact identities inspected: {report['target_count']}; "
        f"historical FULL non-null matches: "
        f"{report['historical_full_non_null_identity_matches']}.",
        "",
        "No ranking rate was copied or used to infer a replacement. "
        "Identity matching uses full lottery, strategy ID, and strategy version. "
        "`disjoint_repair_v1` remains a separate identity from its historical original.",
        "",
        f"Read-only DB audit unchanged: {report['database_audit']['unchanged']}; "
        f"query_only: {report['database_audit']['sqlite_query_only']}; "
        f"selection upper bound applied in SQL: "
        f"{report['database_audit']['selection_bound_applied_in_sql']}.",
        "",
        "Run-manifest completeness and per-target cutoff proof were not read; "
        "those fields remain UNKNOWN. Do not add lineage decisions or choose a replacement.",
        "",
        "## Cohort gaps",
        "",
    ]
    for row in report["rows"]:
        roots = ",".join(row.get("explicit_activation_roots", [])) or "UNKNOWN"
        terminals = ",".join(row.get("explicit_terminal_candidates", [])) or "UNKNOWN"
        observed = ",".join(row.get("observed_execution_versions", [])) or "UNKNOWN"
        out = ",".join(row.get("out_of_chain_observed_versions", [])) or "NONE/UNKNOWN"
        lines.append(f"- `{row['strategy_id']}` version `{row['strategy_version']}`")
        lines.append(f"  historical FULL: {row['historical_full_status']}")
        lines.append(f"  observed: `{observed}`; explicit roots: `{roots}`")
        lines.append(f"  terminal candidates: `{terminals}`; out-of-chain: `{out}`")
        lines.append(f"  resolver reason: `{row.get('resolver_reason', 'UNKNOWN')}`")
    lines.extend(
        [
            "",
            "## Minimum next evidence",
            "",
            "For each out-of-chain version, collect the exact run identity and complete "
            "target/cell evidence.",
            "Bound the evidence by selection end and include source/cutoff proof.",
            "Keep existing decisions unchanged pending Owner review.",
            "",
            "## Reproduction",
            "",
            "```bash",
            "PYTHONPATH=<worktree>/src \\",
            "  /Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis/.venv/bin/python -B \\",
            "  tools/msa_observed_chain_gap.py --out <scratch-dir>",
            "```",
            "",
        ]
    )
    (out_dir / "summary.md").write_text("\n".join(lines), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ds1", type=Path, default=DEFAULT_DS1)
    parser.add_argument("--ranking-results", type=Path, default=DEFAULT_RANKING)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)
    try:
        db_path = validate_database_copy(args.db, DEFAULT_DB, FORMAL_DB)
        out_path = validate_scratch_output(args.out, ROOT / ".task-data/_scratch")
        report = build_report(args.ds1, args.ranking_results, db_path, FORMAL_DB)
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    write_report(report, out_path)
    print(
        json.dumps(
            {
                "target_count": report["target_count"],
                "historical_full_non_null_identity_matches": report[
                    "historical_full_non_null_identity_matches"
                ],
                "database_unchanged": report["database_audit"]["unchanged"],
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    return (
        0
        if report["target_count"] == 7
        and report["historical_full_non_null_identity_matches"] == 6
        and report["database_audit"]["unchanged"]
        else 2
    )


if __name__ == "__main__":
    raise SystemExit(main())
