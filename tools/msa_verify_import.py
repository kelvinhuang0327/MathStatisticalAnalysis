#!/usr/bin/env python3
# ruff: noqa: E501, RUF001
"""Read-only verification of a replay-backfill import against its pre-import backup."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

from lottolab.application.holdout.promotion import selection_upper_bound

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data/databases/replay-backfill.sqlite3"
LOG = ROOT / "data/databases/MERGE_CHANGELOG.jsonl"
TABLES = (
    "replay_backfill_cells",
    "replay_backfill_run_cells",
    "replay_backfill_runs",
    "replay_backfill_sources",
    "replay_backfill_strategy_inventory",
    "replay_backfill_targets",
    "replay_backfill_tickets",
    "replay_backfill_training",
)


class Unknown(Exception):
    pass


def connect(path: Path, immutable: bool) -> sqlite3.Connection:
    if not path.is_file():
        raise Unknown(f"備份不存在：{path}")
    uri = f"file:{path}?mode=ro" + ("&immutable=1" if immutable else "")
    db = sqlite3.connect(uri, uri=True)
    db.execute("PRAGMA query_only=ON")
    return db


def rows(db: sqlite3.Connection, sql: str, args: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    return db.execute(sql, args).fetchall()


def table_exists(db: sqlite3.Connection, name: str) -> bool:
    return bool(rows(db, "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)))


def effective(db: sqlite3.Connection) -> dict[tuple[str, str, str], str]:
    if not table_exists(db, "replay_backfill_execution_lineage"):
        raise Unknown("execution lineage 表不存在")
    decisions = rows(
        db,
        "SELECT lottery_type,strategy_id,strategy_version,decision_type,execution_version,replacement_execution_version FROM replay_backfill_execution_lineage",
    )
    grouped: dict[tuple[str, str, str], list[tuple[str, str, str | None]]] = {}
    for lottery, strategy, version, kind, old, new in decisions:
        grouped.setdefault((lottery, strategy, version), []).append((kind, old, new))
    result: dict[tuple[str, str, str], str] = {}
    for key, chain in grouped.items():
        roots = {old for kind, old, _ in chain if kind == "ACTIVATE"}
        edges = {old: new for kind, old, new in chain if kind == "SUPERSEDE"}
        if len(roots) != 1:
            raise Unknown(f"{key[1]}：ACTIVATE 根版本不唯一")
        current = next(iter(roots))
        seen: set[str] = set()
        while current in edges:
            if current in seen or edges[current] is None:
                raise Unknown(f"{key[1]}：execution version chain 無效")
            seen.add(current)
            current = edges[current] or ""
        result[key] = current
    return result


def verify(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    data_root = getattr(args, "data_root", None)
    log_path = (
        LOG if data_root is None else Path(data_root) / "data/databases/MERGE_CHANGELOG.jsonl"
    )
    formal_db = (
        DB if data_root is None else Path(data_root) / "data/databases/replay-backfill.sqlite3"
    )
    if not log_path.is_file():
        raise Unknown(f"匯入紀錄不存在：{log_path}")
    log = [
        json.loads(line)
        for line in log_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if not log:
        raise Unknown("匯入紀錄為空")
    index = args.entry - 1 if args.entry is not None else len(log) - 1
    if index < 0 or index >= len(log):
        raise Unknown(f"entry 超出範圍：{index + 1}")
    entry = log[index]
    before_path = Path(entry.get("backup", ""))
    after_path = args.after or formal_db
    formal = formal_db
    lease = formal.parent / "locks/replay-backfill.sqlite3.lease.json"
    if lease.exists():
        raise Unknown(f"正式庫有寫入租約：{lease}")
    for suffix in ("-wal", "-journal"):
        sidecar = Path(str(formal) + suffix)
        if sidecar.exists() and sidecar.stat().st_size:
            raise Unknown(f"正式庫有非空 {suffix}：{sidecar}")
    watched = {
        path: (path.stat().st_size, path.stat().st_mtime_ns, path.stat().st_ino)
        for path in {before_path, after_path, formal}
        if path.exists()
    }
    sidecars_before = {Path(str(formal) + suffix) for suffix in ("-wal", "-shm", "-journal")}
    sidecars_before |= {
        Path(str(path) + suffix)
        for path in (before_path, after_path)
        for suffix in ("-wal", "-shm", "-journal")
    }
    existing_sidecars = {path for path in sidecars_before if path.exists()}
    before = connect(before_path, immutable=True)
    after = connect(after_path, immutable=False)
    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, detail: str) -> None:
        checks.append({"check": name, "status": "PASS" if ok else "FAIL", "detail": detail})

    bv, av = effective(before), effective(after)
    all_changed = {key for key in set(bv) | set(av) if bv.get(key) != av.get(key)}
    takeover = entry.get("lineage_takeover", {}).get("runs", [])
    expected_cohorts = {
        (part[0], part[1], part[2])
        for run in takeover
        for raw in run.get("superseded", [])
        if len(part := raw.split("|")) > 2
    }
    if expected_cohorts:
        changed = {key for key in all_changed if key in expected_cohorts}
        first_expected = sorted(expected_cohorts)[:1]
        first_expected_draw = None
        if first_expected:
            cohort = first_expected[0]
            source = after if cohort in av else before
            sample = rows(
                source,
                "SELECT target_draw_id FROM replay_backfill_cells WHERE lottery_type=? AND strategy_id=? AND strategy_version=? ORDER BY CAST(target_draw_id AS INTEGER) LIMIT 1",
                cohort,
            )
            first_expected_draw = str(sample[0][0]) if sample else None
        check(
            "策略生效版本",
            changed == expected_cohorts,
            f"changed={len(changed)} expected={len(expected_cohorts)} first_expected={first_expected} first_draw={first_expected_draw}",
        )
    elif entry.get("operation") == "activate_explicit_run":
        run_id = entry.get("run_id")
        run_cells = rows(
            before,
            "SELECT DISTINCT c.lottery_type,c.strategy_id,c.strategy_version,c.execution_version FROM replay_backfill_run_cells r JOIN replay_backfill_cells c USING(cell_identity) WHERE r.run_id=?",
            (run_id,),
        )
        selected_versions: dict[tuple[str, str, str], set[str]] = {}
        for lottery_type, strategy_id, strategy_version, execution_version in run_cells:
            selected_versions.setdefault((lottery_type, strategy_id, strategy_version), set()).add(
                execution_version
            )
        selected = set(selected_versions)
        changed = {key for key in selected if bv.get(key) != av.get(key)}
        activation_ok = len(changed) == int(entry.get("activated_cohorts", -1))
        activation_ok = activation_ok and all(
            len(selected_versions[key]) == 1 and av.get(key) == next(iter(selected_versions[key]))
            for key in selected
        )
        check(
            "策略生效版本",
            activation_ok,
            f"changed={len(changed)} expected={entry.get('activated_cohorts')} run_cohorts={len(selected)}",
        )
    else:
        changed = all_changed
        check("策略生效版本", bool(changed), f"changed={len(changed)}")

    old_cells_checked = 0
    for key in sorted(changed):
        if entry.get("operation") == "activate_explicit_run":
            check(
                f"{key[1]} 啟用版本",
                key in av,
                f"execution_version={av.get(key)}",
            )
            continue
        if key not in bv or key not in av:
            check(f"{key[1]} 版本接續", False, "前後版本缺漏")
            continue
        old_rows = rows(
            before,
            "SELECT target_draw_id,execution_status FROM replay_backfill_cells WHERE lottery_type=? AND strategy_id=? AND strategy_version=? AND execution_version=? ORDER BY target_draw_id",
            (*key, bv[key]),
        )
        new_rows = rows(
            after,
            "SELECT target_draw_id,execution_status FROM replay_backfill_cells WHERE lottery_type=? AND strategy_id=? AND strategy_version=? AND execution_version=? ORDER BY target_draw_id",
            (*key, av[key]),
        )
        old_map: dict[str, tuple[Any, ...]] = {str(r[0]): tuple(r[1:]) for r in old_rows}
        new_map: dict[str, tuple[Any, ...]] = {str(r[0]): tuple(r[1:]) for r in new_rows}
        old_cells_checked += len(old_map)
        missing = set(old_map) - set(new_map)
        diffs: list[str] = [
            draw for draw in old_map.keys() & new_map.keys() if old_map[draw] != new_map[draw]
        ]

        def ticket_map(
            db: sqlite3.Connection,
            cohort_key: tuple[str, str, str],
            execution_version: str,
        ) -> dict[str, list[tuple[Any, ...]]]:
            result: dict[str, list[tuple[Any, ...]]] = {}
            ticket_rows = rows(
                db,
                "SELECT c.target_draw_id,t.ticket_position,t.main_numbers_json,t.special_numbers_json,t.main_hit_count,t.special_hit,t.prize_tier FROM replay_backfill_tickets t JOIN replay_backfill_cells c USING(cell_identity) WHERE c.lottery_type=? AND c.strategy_id=? AND c.strategy_version=? AND c.execution_version=? ORDER BY c.target_draw_id,t.ticket_position",
                (*cohort_key, execution_version),
            )
            for item in ticket_rows:
                result.setdefault(str(item[0]), []).append(item[1:])
            return result

        old_tickets = ticket_map(before, key, bv[key])
        new_tickets = ticket_map(after, key, av[key])
        ticket_diffs = [
            draw
            for draw in old_map.keys() & new_map.keys()
            if old_tickets.get(draw, []) != new_tickets.get(draw, [])
        ]
        bad_draws = missing | set(diffs) | set(ticket_diffs)
        check(
            f"{key[1]} 舊格保留",
            not bad_draws,
            f"old={len(old_rows)} missing={len(missing)} status={len(diffs)} ticket={len(ticket_diffs)}"
            + (f" first_draw={sorted(bad_draws)[0]}" if bad_draws else ""),
        )

    unaffected = (set(bv) | set(av)) - changed
    unexpected = {k for k in unaffected if bv.get(k) != av.get(k)}
    check(
        "其他策略生效版本不變",
        not unexpected,
        f"unchanged={len(unaffected) - len(unexpected)} unexpected={len(unexpected)} first={sorted(unexpected)[:1]}",
    )
    cell_count_diffs: list[tuple[str, str, int, int]] = []
    for cohort in unaffected:
        old_version, new_version = bv.get(cohort), av.get(cohort)
        if old_version is None or new_version is None:
            old_count = new_count = 0
        else:
            old_count = int(
                rows(
                    before,
                    "SELECT count(*) FROM replay_backfill_cells WHERE lottery_type=? AND strategy_id=? AND strategy_version=? AND execution_version=?",
                    (*cohort, old_version),
                )[0][0]
            )
            new_count = int(
                rows(
                    after,
                    "SELECT count(*) FROM replay_backfill_cells WHERE lottery_type=? AND strategy_id=? AND strategy_version=? AND execution_version=?",
                    (*cohort, new_version),
                )[0][0]
            )
        if old_count != new_count:
            cell_count_diffs.append((cohort[1], cohort[2], old_count, new_count))
    check(
        "其他策略格數不變",
        not cell_count_diffs,
        f"changed={len(cell_count_diffs)} first={cell_count_diffs[:1]}",
    )

    counts: dict[str, dict[str, int]] = {}
    count_ok = True
    declared = entry.get("counts", {}).get("added_rows", {})
    for table in TABLES:
        if not table_exists(before, table) or not table_exists(after, table):
            raise Unknown(f"必要資料表缺漏：{table}")
        count_sql = (
            "SELECT count(*) FROM replay_backfill_cells INDEXED BY replay_backfill_status"
            if table == "replay_backfill_cells"
            else f'SELECT count(*) FROM "{table}"'
        )
        old_n = int(rows(before, count_sql)[0][0])
        new_n = int(rows(after, count_sql)[0][0])
        delta = new_n - old_n
        counts[table] = {"before": old_n, "after": new_n, "delta": delta}
        expected_delta = (
            declared.get(table, 0)
            if entry.get("operation") == "activate_explicit_run"
            else declared.get(table)
        )
        if expected_delta is not None and delta != int(expected_delta):
            count_ok = False
    check("各表新增列數", count_ok, json.dumps(counts, ensure_ascii=False, sort_keys=True))
    if "added_total" in entry.get("counts", {}):
        observed_total = sum(value["delta"] for value in counts.values())
        check(
            "總新增列數",
            observed_total == int(entry["counts"]["added_total"]),
            f"observed={observed_total} expected={entry['counts']['added_total']}",
        )

    failed: list[tuple[str, str]] = []
    over: list[tuple[str, str]] = []
    if changed:
        for key in changed:
            end = selection_upper_bound(key[0])
            ev = av[key]
            failed.extend(
                (key[1], str(r[0]))
                for r in rows(
                    after,
                    "SELECT target_draw_id FROM replay_backfill_cells WHERE lottery_type=? AND strategy_id=? AND strategy_version=? AND execution_version=? AND execution_status='FAILED'",
                    (*key, ev),
                )
            )
            over.extend(
                (key[1], str(r[0]))
                for r in rows(
                    after,
                    "SELECT target_draw_id FROM replay_backfill_cells WHERE lottery_type=? AND strategy_id=? AND strategy_version=? AND execution_version=? AND CAST(target_draw_id AS INTEGER)>?",
                    (*key, ev, end),
                )
            )
        check("新批次 FAILED", not failed, str(failed[:1] or "0"))
        check("新格期號在選期終點內", not over, str(over[:1] or "0"))
    else:
        check("新批次 FAILED", False, "無法識別變更策略")
        check("新格期號在選期終點內", False, "無法識別變更策略")
    manifests_ok = True
    for run_id in entry.get("run_ids", []):
        run = rows(
            after, "SELECT manifest_json FROM replay_backfill_runs WHERE run_id=?", (run_id,)
        )
        if not run:
            manifests_ok = False
            continue
        manifest = json.loads(run[0][0])
        if not isinstance(manifest.get("target_draw_ids"), list):
            manifests_ok = False
    if entry.get("run_ids"):
        check("manifest target_draw_ids", manifests_ok, f"runs={len(entry['run_ids'])}")
    elif entry.get("operation") == "activate_explicit_run":
        check("manifest target_draw_ids", True, "activation does not add a batch")
    else:
        check("manifest target_draw_ids", False, "run_ids 缺漏")
    before.close()
    after.close()
    changed_files = [
        str(path)
        for path, facts in watched.items()
        if not path.exists()
        or (path.stat().st_size, path.stat().st_mtime_ns, path.stat().st_ino) != facts
    ]
    created_sidecars = [
        str(path) for path in sidecars_before if path.exists() and path not in existing_sidecars
    ]
    check(
        "唯讀檔案未變",
        not changed_files and not created_sidecars,
        f"changed={changed_files} created_sidecars={created_sidecars}",
    )
    failed_checks = [c for c in checks if c["status"] == "FAIL"]
    report = {
        "entry": index + 1,
        "task_id": entry.get("task_id"),
        "before": str(before_path),
        "after": str(after_path),
        "changed_cohorts": len(changed),
        "old_cells_rechecked": old_cells_checked,
        "counts": counts,
        "checks": checks,
    }
    return (1 if failed_checks else 0), report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--entry", type=int, help="1-based MERGE_CHANGELOG entry")
    parser.add_argument(
        "--after", type=Path, help="after database; defaults to formal replay-backfill DB"
    )
    parser.add_argument(
        "--data-root",
        type=Path,
        help="project root containing data/; defaults to this checkout",
    )
    args = parser.parse_args()
    started = time.monotonic()
    load_before = os.getloadavg()
    try:
        code, report = verify(args)
    except (
        Unknown,
        OSError,
        sqlite3.Error,
        ValueError,
        KeyError,
        TypeError,
        json.JSONDecodeError,
    ) as exc:
        print("結論：無法判斷")
        print(f"原因：{exc}")
        print(json.dumps({"status": "UNKNOWN", "reason": str(exc)}, ensure_ascii=False))
        return 2
    report["elapsed_seconds"] = round(time.monotonic() - started, 3)
    report["load_average_start"] = [round(value, 2) for value in load_before]
    report["load_average_end"] = [round(value, 2) for value in os.getloadavg()]
    print("結論：" + ("全部相符" if code == 0 else "發現不符"))
    print("項目 | 結果 | 說明")
    for item in report["checks"]:
        print(f"{item['check']} | {item['status']} | {item['detail']}")
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
