#!/usr/bin/env python3
"""Interactive lottery promotion. See docs/holdout_promotion.md.

The command reads the 100 holdout outcomes from the project draw database
itself and checks them against the hash pinned in config/holdout_boundaries.json.
Every check, passed or not, is appended as one hash-chained record to the single
log in the main checkout's data/ directory, which all worktrees share.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import sqlite3
import subprocess
import sys
from collections.abc import Sequence
from datetime import date
from pathlib import Path
from typing import Any, cast

if __package__:
    from .msa_main_freshness import check_main_freshness, check_official_tool_version
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tools.msa_main_freshness import check_main_freshness, check_official_tool_version

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lottolab.application.holdout.promotion import (
    canonical_outcomes,
    canonical_sha256,
    check_promotion,
    check_threshold,
    count_checks,
    ledger_line,
    load_boundaries,
    validate_inputs,
)
from lottolab.infrastructure.persistence.draw_schema import (
    DATABASE_FILENAME,
    LocalDataError,
    LocalDataPaths,
    SchemaMigrationError,
    open_database,
)
from lottolab.infrastructure.persistence.project_database_paths import (
    canonical_project_root,
    project_database_directory,
)

LOTTERY = "BIG_LOTTO"
LEDGER_NAME = "holdout_promotion.jsonl"
REPO = Path(__file__).resolve().parents[1]


def ledger_path() -> Path:
    """The one log every checkout shares, so k never restarts in a new worktree."""

    return canonical_project_root() / "data" / LEDGER_NAME


def read_rows(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        value: Any = json.loads(line)
        if not isinstance(value, dict):
            raise ValueError("JSONL rows must be objects")
        rows.append(cast(dict[str, Any], value))
    return rows


def fetch_holdout_draws(
    connection: sqlite3.Connection, draw_ids: Sequence[str], lottery: str = LOTTERY
) -> list[dict[str, Any]]:
    """Holdout outcomes in boundary order, shaped like the pinned hash input."""

    placeholders = ",".join("?" for _ in draw_ids)
    rows = connection.execute(
        "SELECT draw_number, main_numbers_json, special_numbers_json FROM draws "
        f"WHERE lottery_type = ? AND draw_number IN ({placeholders})",
        (lottery, *draw_ids),
    ).fetchall()
    by_id: dict[str, tuple[str, str]] = {}
    for draw_number, main_json, special_json in rows:
        by_id[str(draw_number)] = (str(main_json), str(special_json))
    missing = [draw_id for draw_id in draw_ids if draw_id not in by_id]
    if missing:
        raise ValueError(f"draw database is missing {len(missing)} holdout draws")
    outcomes: list[dict[str, Any]] = []
    for draw_id in draw_ids:
        main_json, special_json = by_id[draw_id]
        main: object = json.loads(main_json)
        special: object = json.loads(special_json)
        if not isinstance(main, list) or not isinstance(special, list):
            raise ValueError(f"invalid draw record in database: {draw_id}")
        numbers = cast(list[object], main)
        specials = cast(list[object], special)
        if len(specials) != (0 if lottery == "DAILY_539" else 1) or any(
            type(x) is not int for x in (*numbers, *specials)
        ):
            raise ValueError(f"invalid draw record in database: {draw_id}")
        outcomes.append(
            {
                "draw_id": draw_id,
                "main_numbers": sorted(cast(list[int], numbers)),
                "special_number": cast(int, specials[0]) if specials else None,
            }
        )
    return outcomes


def read_holdout_draws(draw_ids: Sequence[str], lottery: str = LOTTERY) -> list[dict[str, Any]]:
    """Read the holdout from the project draw database, never from a caller file."""

    directory = project_database_directory()
    paths = LocalDataPaths(data_directory=directory, database=directory / DATABASE_FILENAME)
    with open_database(paths, read_only=True) as connection:
        return fetch_holdout_draws(connection, draw_ids, lottery)


def verify_source_commit(commit: str, *, repo: Path = REPO, ref: str = "origin/main") -> None:
    """The strategy code must already be merged, so the Owner has reviewed it."""

    result = subprocess.run(
        ["git", "-C", str(repo), "merge-base", "--is-ancestor", commit, ref],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise ValueError(f"source git_commit is not on {ref}; merge the strategy code first")


def main() -> int:
    version_status = check_official_tool_version("msa_promote", tool_path=Path(__file__))
    if version_status:
        return version_status
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lottery", choices=(LOTTERY, "DAILY_539", "POWER_LOTTO"), default=LOTTERY)
    parser.add_argument("--print-outcome-hash", action="store_true")
    parser.add_argument("--strategy")
    parser.add_argument("--registration-date", help="YYYY-MM-DD")
    parser.add_argument("--source", type=Path, help="JSON provenance object")
    parser.add_argument("--tickets", type=Path, help="100-line JSONL")
    args = parser.parse_args()
    if args.print_outcome_hash:
        if any((args.strategy, args.registration_date, args.source, args.tickets)):
            parser.error("--print-outcome-hash cannot be combined with promotion arguments")
        try:
            boundary = load_boundaries()[args.lottery]
            ids = cast(list[str], boundary["holdout_draw_ids"])
            draws = read_holdout_draws(ids, args.lottery)
            normalized = canonical_outcomes(draws, args.lottery)
            print(canonical_sha256(json.loads(json.dumps(normalized))))
            return 0
        except (
            OSError,
            ValueError,
            json.JSONDecodeError,
            LocalDataError,
            SchemaMigrationError,
        ) as exc:
            print(f"拒絕: {exc}", file=sys.stderr)
            return 2
    if not all((args.strategy, args.registration_date, args.source, args.tickets)):
        parser.error("--strategy, --registration-date, --source and --tickets are required")
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("拒絕: 需要互動終端", file=sys.stderr)
        return 2
    # Argument and terminal rejections above write nothing, so they run before
    # the freshness check; every path below can append to the shared ledger.
    freshness_status = check_main_freshness("msa_promote")
    if freshness_status:
        return freshness_status
    try:
        boundary = load_boundaries()[args.lottery]
        holdout_id = str(boundary["pinned_date"])
        source: Any = json.loads(args.source.read_text(encoding="utf-8"))
        if not isinstance(source, dict):
            raise ValueError("source must be an object")
        source = cast(dict[str, Any], source)
        tickets = read_rows(args.tickets)
        draws = (
            read_holdout_draws(cast(list[str], boundary["holdout_draw_ids"]))
            if args.lottery == LOTTERY
            else read_holdout_draws(cast(list[str], boundary["holdout_draw_ids"]), args.lottery)
        )
        log_path = ledger_path()
        if not log_path.parent.is_dir():
            raise ValueError(f"shared log directory is missing: {log_path.parent}")
        before = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
        completed, _ = count_checks(before, lottery=args.lottery, holdout_id=holdout_id)
        today = date.today()
        validate_inputs(
            args.strategy,
            args.registration_date,
            source,
            tickets,
            draws,
            today=today,
            completed_checks=completed,
            lottery=args.lottery,
        )
        verify_source_commit(str(source["git_commit"]))
        threshold = check_threshold(boundary)
        print(f"紀錄: {log_path}")
        print(
            f"策略: {args.strategy}  k: {completed + 1}/{boundary['renew_at_checks']}  "
            f"門檻: {float(threshold):.8f}"
        )
        if input("輸入 y 確認晉升核對: ").strip() != "y":
            print("已取消")
            return 1
        # Open only after confirmation. All writers must use this lock and log.
        with log_path.open("a+", encoding="utf-8") as log:
            fcntl.flock(log, fcntl.LOCK_EX)
            log.seek(0)
            recount, tip = count_checks(log.read(), lottery=args.lottery, holdout_id=holdout_id)
            if recount != completed:
                raise ValueError("晉升紀錄已變更, 請重新執行並確認新的 k")
            result = check_promotion(
                args.strategy,
                args.registration_date,
                source,
                tickets,
                draws,
                today=date.today(),
                completed_checks=completed,
                lottery=args.lottery,
            )
            log.write(ledger_line(result, tip) + "\n")
            log.flush()
            os.fsync(log.fileno())
        print(f"{result['status']}: {result['successes']}/100, p={result['p_value']:.8g}")
        shadow = result["shadow_sequential_e_value"]
        print(
            f"序貫 e 值({shadow['label']}): {shadow['e_value']:.4g}, "
            f"最高 {shadow['running_max']:.4g} / 門檻 {shadow['threshold']:.0f}"
        )
        return 0
    except (
        OSError,
        ValueError,
        json.JSONDecodeError,
        LocalDataError,
        SchemaMigrationError,
    ) as exc:
        print(f"拒絕: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
