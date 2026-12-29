#!/usr/bin/env python3
"""One-command read-only real-data acceptance report.

AGENTS.md asks every PR that changes success rates or the ranking for one
read-only run on an APFS copy of the official database. This tool runs every
acceptance check in one go and writes one report:

    msa_acceptance_report.py --db <copy.db> --out-dir <dir> [--base <main-snapshot.json>]

For each lottery and window it lists, per strategy, the success count, the
evaluated periods, the missing periods, the success rate, the random-ticket
baseline and the difference (the columns AGENTS.md requires), with the exact
expectation, structural gain and predictive gain where the ranking has them.
For Big Lotto it adds each strategy's structural ("_layout") variant with the
original, structural and random win probabilities.

``--base`` takes a snapshot written by this tool (or by
``msa_ranking_acceptance.py snapshot``) from a main checkout on the same
database copy, and appends the rank-order comparison.

Outputs in ``--out-dir``: ``snapshot.json`` (the ranking items, comparable with
``msa_ranking_acceptance.py compare``) and ``report.md``. The database is
opened read-only and the registered official database itself is refused.

Exit code: 0 when the report was written and the rank order is unchanged (or
no base was given); 1 when the rank order changed against the base; 2 when the
input is unusable or the base covers different rankings.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from tools.msa_scratch_clone_guard import TemporaryApfsReadonlyScratchDbClone

if not __package__:
    _ROOT = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(_ROOT), str(_ROOT / "src")]

from tools import msa_ranking_acceptance as acceptance

type Item = dict[str, Any]

RANK_COLUMNS = (
    "排名 | 策略 | 注數 | 成功期數/評估期數 | 缺漏 | 成功率 | 隨機基準 | 差值 | "
    "精確期望 | 結構增益 | 預測增益 | Holm p"
)


@dataclass(frozen=True)
class RankingSummary:
    name: str
    strategies: int
    ranked: int
    with_missing: int
    positive_delta: int


def _percent(value: object, digits: int = 3) -> str:
    if value is None:
        return "-"
    return f"{float(cast(float, value)) * 100:.{digits}f}%"


def _points(value: object) -> str:
    if value is None:
        return "-"
    return f"{float(cast(float, value)) * 100:+.3f}"


def _p_value(value: object) -> str:
    if value is None:
        return "-"
    return f"{float(cast(float, value)):.4f}"


def _sort_key(item: Item) -> tuple[int, int, int, str]:
    rank = item.get("rank")
    ticket_count = item.get("ticket_count")
    return (
        0 if isinstance(rank, int) else 1,
        ticket_count if isinstance(ticket_count, int) else 10**6,
        rank if isinstance(rank, int) else 0,
        str(item.get("strategy_id") or ""),
    )


def ranking_row(item: Item) -> str:
    successes = item.get("successes")
    evaluated = item.get("evaluated")
    counts = "-" if successes is None or evaluated is None else f"{successes}/{evaluated}"
    rank = item.get("rank")
    return " | ".join(
        (
            str(rank) if rank is not None else "-",
            str(item.get("strategy_id") or ""),
            str(item.get("ticket_count") if item.get("ticket_count") is not None else "-"),
            counts,
            str(item.get("missing") or 0),
            _percent(item.get("rate")),
            _percent(item.get("baseline")),
            _points(item.get("delta")),
            _percent(item.get("exact_expectation")),
            _points(item.get("structural_gain")),
            _points(item.get("predictive_gain")),
            _p_value(item.get("predictive_gain_p_holm")),
        )
    )


def summarize(name: str, items: Sequence[Item]) -> RankingSummary:
    return RankingSummary(
        name=name,
        strategies=len(items),
        ranked=sum(isinstance(item.get("rank"), int) for item in items),
        with_missing=sum(bool(item.get("missing")) for item in items),
        positive_delta=sum(
            isinstance(item.get("delta"), (int, float)) and cast(float, item["delta"]) > 0
            for item in items
        ),
    )


def ranking_section(name: str, items: Sequence[Item]) -> list[str]:
    summary = summarize(name, items)
    lines = [
        f"## {name}",
        "",
        f"策略 {summary.strategies}、可排名 {summary.ranked}、有缺漏 {summary.with_missing}、"
        f"成功率高於隨機基準 {summary.positive_delta}。差值、結構增益、預測增益單位為百分點。",
        "",
        RANK_COLUMNS,
        " | ".join("---" for _ in RANK_COLUMNS.split(" | ")),
    ]
    lines.extend(ranking_row(item) for item in sorted(items, key=_sort_key))
    unranked = [item for item in items if item.get("rank") is None and item.get("unknown_reason")]
    if unranked:
        lines.extend(["", "未排名原因:"])
        lines.extend(
            f"- {item.get('strategy_id')}: {item.get('unknown_reason')}"
            for item in sorted(unranked, key=_sort_key)
        )
    lines.append("")
    return lines


def structural_section(variants: Iterable[Item], unsupported: Iterable[Item]) -> list[str]:
    lines = [
        "## 大樂透結構版(各策略最新一期)",
        "",
        "策略 | 注數 | 原版中獎機率 | 結構版中獎機率 | 隨機 | 增益(百分點)",
        "--- | --- | --- | --- | --- | ---",
    ]
    lines.extend(
        f"{item['strategy_id']} | {item['ticket_count']} | "
        f"{item['original_win_probability_percent']}% | "
        f"{item['structural_win_probability_percent']}% | "
        f"{item['random_win_probability_percent']}% | {item['gain_percentage_points']}"
        for item in variants
    )
    lines.extend(
        f"{item['source_strategy_id']} | {item['ticket_count']} | 無已知版面 | - | - | -"
        for item in unsupported
    )
    lines.append("")
    return lines


def comparison_section(code: int, lines: Sequence[str], *, strict: bool = False) -> list[str]:
    verdicts = (
        {0: "比較通過", 1: "比較未通過", 2: "無法比較"}
        if strict
        else {0: "排名順序與基準相同", 1: "排名順序有變動", 2: "無法比較"}
    )
    verdict = verdicts[code]
    return ["## 與基準快照比較", "", f"結論:{verdict}", "", "```", *lines, "```", ""]


def build_report(
    *,
    database: str,
    snapshot: acceptance.Snapshot,
    structural: dict[str, Any] | None,
    comparison: tuple[int, list[str]] | None,
    strict: bool = False,
) -> str:
    rankings = cast(dict[str, list[Item]], snapshot["rankings"])
    lines = ["# 真實資料驗收報告", "", f"資料庫複本:`{database}`(唯讀)", ""]
    lines.append("排行 | 策略 | 可排名 | 有缺漏 | 高於隨機基準")
    lines.append("--- | --- | --- | --- | ---")
    for name in sorted(rankings):
        summary = summarize(name, rankings[name])
        lines.append(
            f"{name} | {summary.strategies} | {summary.ranked} | {summary.with_missing} | "
            f"{summary.positive_delta}"
        )
    lines.append("")
    if comparison is not None:
        lines.extend(comparison_section(*comparison, strict=strict))
    else:
        lines.extend(["## 與基準快照比較", "", "已產出\uff0c未比較", ""])
    for name in sorted(rankings):
        lines.extend(ranking_section(name, rankings[name]))
    if structural is not None:
        lines.extend(
            structural_section(
                cast(list[Item], structural["variants"]),
                cast(list[Item], structural["unsupported"]),
            )
        )
    return "\n".join(lines)


def structural_payload(database: Path) -> dict[str, Any] | None:
    """Big Lotto structural variants of each strategy's latest tickets, or None."""
    from lottolab.application.biglotto_layout_catalog import OFFICIAL_ANY_PRIZE
    from lottolab.application.biglotto_structural_variants import structural_variants
    from tools import msa_structural_variants as variants_cli

    selection_end = variants_cli.biglotto_selection_end()
    with variants_cli.open_read_only(database) as connection:
        portfolios, draws = variants_cli.latest_portfolios(
            connection, run_id=None, strategy_ids=None, selection_end=selection_end
        )
    if not portfolios:
        return None
    variants, unsupported = structural_variants(portfolios, OFFICIAL_ANY_PRIZE)
    return variants_cli.payload_json(
        run_id="ALL_RUNS",
        definition=OFFICIAL_ANY_PRIZE,
        variants=variants,
        unsupported=unsupported,
        draws=draws,
        selection_end=selection_end,
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    pre_import_clone: TemporaryApfsReadonlyScratchDbClone | None = None,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--base", type=Path, help="snapshot.json from a main checkout")
    parser.add_argument("--lottery", choices=acceptance.LOTTERIES, action="append")
    parser.add_argument("--window", choices=acceptance.WINDOWS, action="append")
    parser.add_argument("--strict", action="store_true", help="compare bounded data strictly")
    parser.add_argument(
        "--skip-structural", action="store_true", help="leave out the Big Lotto layout table"
    )
    args = parser.parse_args(argv)

    if args.strict and not args.window:
        print("NOT COMPARABLE: --strict requires an explicit --window", file=sys.stderr)
        return 2

    database = cast(Path, args.db).expanduser().resolve()
    if not database.is_file():
        print(f"error: database not found: {database}", file=sys.stderr)
        return 2
    try:
        pre_import_notice = None
        if pre_import_clone is not None and pre_import_clone.backup is not None:
            acceptance._refuse_official_database(  # pyright: ignore[reportPrivateUsage]
                database, pre_import_clone=pre_import_clone
            )
            pre_import_notice = pre_import_clone.backup.notice
        else:
            acceptance._refuse_official_database(database)  # pyright: ignore[reportPrivateUsage]
    except SystemExit as exc:
        if not args.strict:
            raise
        print(f"NOT COMPARABLE: {exc}", file=sys.stderr)
        return 2
    base: acceptance.Snapshot | None = None
    if args.base is not None:
        try:
            base = json.loads(cast(Path, args.base).read_text(encoding="utf-8"))
            if not isinstance(base, dict):
                raise ValueError("base snapshot must be a JSON object")
        except (OSError, ValueError) as exc:
            print(f"error: cannot read base snapshot: {exc}", file=sys.stderr)
            return 2

    from lottolab.infrastructure.persistence.replay_backfill_store import SQLiteBackfillStore

    if args.strict:
        from lottolab.application.holdout.promotion import DrawReadMode

        store = SQLiteBackfillStore(
            database, read_only=True, ranking_read_mode=DrawReadMode.EXPERIMENT
        )
    else:
        store = SQLiteBackfillStore(database, read_only=True)
    lotteries = cast(list[str] | None, args.lottery) or list(acceptance.LOTTERIES)
    windows = cast(list[str] | None, args.window) or list(acceptance.WINDOWS)
    try:
        snapshot = (
            acceptance.take_strict_snapshot(store, lotteries, windows)
            if args.strict
            else acceptance.take_snapshot(store, lotteries, windows)
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        if not args.strict:
            raise
        print(f"NOT COMPARABLE: {exc}", file=sys.stderr)
        return 2
    snapshot = cast(acceptance.Snapshot, json.loads(json.dumps(snapshot, default=str)))
    structural = (
        None
        if args.skip_structural or "BIG_LOTTO" not in lotteries
        else structural_payload(database)
    )
    comparison = (
        (2, ["已產出\uff0c未比較", "NOT COMPARABLE: strict comparison requires --base"])
        if args.strict and base is None
        else None
        if base is None
        else acceptance.compare_snapshots(base, snapshot, strict=args.strict)
    )

    out_dir = cast(Path, args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    if pre_import_notice:
        snapshot["pre_import_backup"] = pre_import_notice
    (out_dir / "snapshot.json").write_text(
        json.dumps(snapshot, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    report = build_report(
        database=str(database),
        snapshot=snapshot,
        structural=structural,
        comparison=comparison,
        strict=args.strict,
    )
    if pre_import_notice:
        report = f"> {pre_import_notice}\n\n{report}"
    (out_dir / "report.md").write_text(report + "\n", encoding="utf-8")
    print(f"wrote {out_dir / 'report.md'} and {out_dir / 'snapshot.json'}")
    return 0 if comparison is None else comparison[0]


if __name__ == "__main__":
    sys.exit(main())
