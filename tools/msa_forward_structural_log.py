#!/usr/bin/env python3
"""Write and score the pre-draw forward log of structural tickets (N3, D1).

``--lottery`` picks Big Lotto (the default), 539 or Power Lotto. Keep one log
file per lottery.

``record`` runs every strategy of that lottery on the full draw history for the next,
not yet drawn period, puts each 1 to 10 ticket portfolio on the best-known
layout (the structural version, shown first as the default) and keeps the
original tickets beside it. With ``--write`` it appends one hash-chained line
per strategy to the forward log; without it, it only prints the table. Lines
must be written before 20:00 Taipei time on the draw date.

``score`` reads the log and the draws, and for lines written before their draw
prints each strategy's success rate, the exact expectation and the random-ticket
baseline. It is descriptive only.

The draw database is opened read-only; pass a copy of the formal database. The
log must be a file of your choice outside ``data/`` (for example under
``.task-data/_scratch/``). Nothing else is written.

Usage:
    msa_forward_structural_log.py record --db COPY.db --log LOG.jsonl
        --target-draw-id ID --target-draw-date YYYY-MM-DD [--strategy-id ID ...] [--write]
        [--lottery BIG_LOTTO|DAILY_539|POWER_LOTTO]
    msa_forward_structural_log.py score --db COPY.db --log LOG.jsonl [--json] [--lottery ...]
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
from datetime import UTC, date, datetime
from pathlib import Path
from typing import cast

if not __package__:
    _ROOT = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(_ROOT), str(_ROOT / "src")]

from lottolab.application.biglotto_layout_catalog import OFFICIAL_ANY_PRIZE
from lottolab.application.biglotto_structural_variants import structural_variant
from lottolab.application.other_lottery_forward_variants import (
    power_forward_variant,
    split_power_ticket,
    t539_forward_variant,
)
from lottolab.application.structural_forward_log import (
    LOTTERY_TYPES,
    DrawOutcome,
    ForwardLogError,
    LoggedVariant,
    StrategyForwardScore,
    append_records,
    build_records,
    last_hash,
    new_variants,
    read_log,
    score_log,
)
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw

MAX_TICKETS = 10
Portfolio = tuple[tuple[tuple[int, ...], ...], str]
Generator = Callable[
    [tuple[ReplayDraw, ...], ReplayDraw], tuple[dict[str, Portfolio], dict[str, str]]
]


class InputError(ValueError):
    pass


def refuse_protected_log(log: Path, database: Path) -> None:
    resolved = log.resolve()
    if resolved == database.resolve():
        raise InputError("the log must not be the draw database")
    if "data" in resolved.parts or "Application Support" in str(resolved):
        raise InputError("the log must not be under data/ or Application Support")
    if resolved.suffix != ".jsonl":
        raise InputError("the log must be a .jsonl file")


def load_draws(
    database: Path, lottery: LotteryType = LotteryType.BIG_LOTTO
) -> tuple[ReplayDraw, ...]:
    from lottolab.application.holdout.promotion import DrawReadMode
    from lottolab.infrastructure.persistence.replay_backfill_store import load_draw_snapshot

    return load_draw_snapshot(database, lottery, mode=DrawReadMode.STANDARD)


def native_generator(
    history: tuple[ReplayDraw, ...], target: ReplayDraw
) -> tuple[dict[str, Portfolio], dict[str, str]]:
    """Run every pinned strategy of the target's lottery; never sees its numbers.

    Power Lotto tickets come back with the second-zone number as the seventh
    integer. Registered ``_layout`` variants of 539 and Power Lotto are left
    out, because the structural column already shows them.
    """
    from lottolab.application.historical_replay_adapters import (
        BigLottoReplayAdapter,
        Daily539ReplayAdapter,
        PowerLottoReplayAdapter,
    )
    from lottolab.application.native_replay_inventory import native_strategy_inventory
    from lottolab.domain.historical_replay import ReplayBehavior

    lottery = target.lottery_type
    bindings, _ = native_strategy_inventory(lottery)
    if lottery is not LotteryType.BIG_LOTTO:
        bindings = tuple(b for b in bindings if not b.strategy.strategy_id.endswith("_layout"))
    if lottery is LotteryType.DAILY_539:
        adapter: BigLottoReplayAdapter | Daily539ReplayAdapter | PowerLottoReplayAdapter = (
            Daily539ReplayAdapter(bindings)
        )
    elif lottery is LotteryType.POWER_LOTTO:
        adapter = PowerLottoReplayAdapter(bindings)
    else:
        adapter = BigLottoReplayAdapter(bindings)
    portfolios: dict[str, Portfolio] = {}
    skipped: dict[str, str] = {}
    for binding in bindings:
        strategy = binding.strategy
        if strategy.behavior is ReplayBehavior.LEGACY_NONDETERMINISTIC:
            skipped[strategy.strategy_id] = "沒有固定種子,無法重現"
            continue
        if len(history) < strategy.min_history:
            skipped[strategy.strategy_id] = f"歷史少於 {strategy.min_history} 期"
            continue
        try:
            tickets = adapter.generate(strategy, history, target)
        except Exception as error:  # report every strategy, never abort
            skipped[strategy.strategy_id] = f"產生失敗: {type(error).__name__}"
            continue
        if lottery is LotteryType.POWER_LOTTO:
            if any(t.special_number is None for t in tickets):
                skipped[strategy.strategy_id] = "缺少第二區號碼"
                continue
            rows = tuple((*sorted(t.main_numbers), cast(int, t.special_number)) for t in tickets)
        else:
            rows = tuple(tuple(t.main_numbers) for t in tickets)
        portfolios[strategy.strategy_id] = (rows, strategy.strategy_version)
    return portfolios, skipped


def next_target(
    draws: Sequence[ReplayDraw],
    target_draw_id: str,
    target_draw_date: str,
    lottery: LotteryType = LotteryType.BIG_LOTTO,
) -> tuple[tuple[ReplayDraw, ...], ReplayDraw]:
    """History is every draw before the target; the target's numbers are redacted."""
    when = date.fromisoformat(target_draw_date)
    if any(d.draw_number == target_draw_id for d in draws):
        raise InputError(f"draw {target_draw_id} is already drawn")
    history = tuple(sorted((d for d in draws if d.draw_date < when), key=lambda d: d.sort_key))
    if not history:
        raise InputError("no history before the target draw")
    if len(history) != len(draws):
        raise InputError("the database has draws on or after the target date")
    # 0 is not a lottery number: it is the same redaction the backfill runner uses.
    target = ReplayDraw(lottery, target_draw_id, when, (0,), None)
    return history, target


def _variant(
    lottery: LotteryType, strategy_id: str, tickets: tuple[tuple[int, ...], ...]
) -> LoggedVariant:
    if lottery is LotteryType.DAILY_539:
        return t539_forward_variant(strategy_id, tickets)
    if lottery is LotteryType.POWER_LOTTO:
        return power_forward_variant(strategy_id, [split_power_ticket(t) for t in tickets])
    return structural_variant(strategy_id, tickets, OFFICIAL_ANY_PRIZE)


def structural_rows(
    portfolios: Mapping[str, Portfolio],
    skipped: dict[str, str],
    lottery: LotteryType = LotteryType.BIG_LOTTO,
) -> list[tuple[LoggedVariant, str]]:
    rows: list[tuple[LoggedVariant, str]] = []
    for strategy_id, (tickets, version) in sorted(portfolios.items()):
        if not 1 <= len(tickets) <= MAX_TICKETS:
            skipped[strategy_id] = f"{len(tickets)} 注,超出 1 到 {MAX_TICKETS} 注"
            continue
        try:
            rows.append((_variant(lottery, strategy_id, tickets), version))
        except ValueError as error:
            skipped[strategy_id] = f"無法轉成結構版: {error}"
    return rows


def source_commit() -> str:
    root = Path(__file__).resolve().parents[1]
    try:
        head = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        dirty = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain", "--untracked-files=no"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return head + ("-dirty" if dirty else "")


def _ticket_text(tickets: Sequence[Sequence[int]]) -> str:
    return " / ".join(" ".join(f"{n:02d}" for n in ticket) for ticket in tickets)


def format_record_table(rows: Sequence[tuple[LoggedVariant, str]]) -> str:
    lines = [
        "| 策略 | 注數 | 結構版(預設) | 原版 | 結構版中獎機率 | 原版中獎機率 | 隨機選票 |",
        "|---|---|---|---|---|---|---|",
    ]
    for variant, _ in rows:
        lines.append(
            f"| {variant.source_strategy_id} | {len(variant.tickets)} "
            f"| {_ticket_text(variant.tickets)} | {_ticket_text(variant.original_tickets)} "
            f"| {float(variant.structural_probability):.4%} "
            f"| {float(variant.original_probability):.4%} "
            f"| {float(variant.random_probability):.4%} |"
        )
    return "\n".join(lines)


def run_record(
    *,
    draws: Sequence[ReplayDraw],
    generator: Generator,
    log: Path,
    target_draw_id: str,
    target_draw_date: str,
    strategy_ids: frozenset[str] | None,
    write: bool,
    now: datetime,
    commit: str,
    lottery: LotteryType = LotteryType.BIG_LOTTO,
) -> tuple[str, int]:
    history, target = next_target(draws, target_draw_id, target_draw_date, lottery)
    portfolios, skipped = generator(history, target)
    if strategy_ids is not None:
        missing = strategy_ids - portfolios.keys() - skipped.keys()
        if missing:
            raise InputError(f"unknown strategies: {sorted(missing)}")
        portfolios = {k: v for k, v in portfolios.items() if k in strategy_ids}
        skipped = {k: v for k, v in skipped.items() if k in strategy_ids}
    rows = structural_rows(portfolios, skipped, lottery)
    out = [
        f"目標期 {target_draw_id}({target_draw_date}),歷史到 {history[-1].draw_number}",
        format_record_table(rows),
    ]
    if skipped:
        out.append("未列入:")
        out.extend(f"- {sid}: {reason}" for sid, reason in sorted(skipped.items()))
    if not write:
        out.append("未寫入前瞻紀錄(加 --write 才會寫入)")
        return "\n".join(out), 0
    existing = read_log(log)
    fresh = new_variants(existing, rows, target_draw_id, lottery.value)
    records = build_records(
        fresh,
        target_draw_id=target_draw_id,
        target_draw_date=target_draw_date,
        history_last_draw_id=history[-1].draw_number,
        source_commit=commit,
        recorded_at=now,
        previous_hash=last_hash(existing),
        lottery_type=lottery.value,
    )
    append_records(log, records)
    out.append(
        f"已寫入 {len(records)} 行到 {log}"
        + (f",{len(rows) - len(fresh)} 個策略本期已有紀錄而略過" if len(fresh) < len(rows) else "")
    )
    return "\n".join(out), 0


def outcomes_from(
    draws: Sequence[ReplayDraw], lottery: LotteryType = LotteryType.BIG_LOTTO
) -> dict[str, DrawOutcome]:
    outcomes: dict[str, DrawOutcome] = {}
    for draw in draws:
        if draw.special_number is None and lottery is not LotteryType.DAILY_539:
            raise InputError(f"draw {draw.draw_number} has no special number")
        outcomes[draw.draw_number] = DrawOutcome(
            draw.draw_number, tuple(draw.main_numbers), draw.special_number
        )
    return outcomes


def format_score_table(scores: Sequence[StrategyForwardScore], late: int) -> str:
    lines = [
        "| 策略 | 期數 | 結構版成功 | 結構版成功率 | 精確期望 | 隨機基準 | 差值 "
        "| 原版成功 | 原版成功率 |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for s in scores:
        lines.append(
            f"| {s.strategy_id} | {s.periods} | {s.structural_successes} "
            f"| {s.structural_rate:.2%} | {s.structural_expectation:.2%} "
            f"| {s.random_baseline:.2%} | {s.structural_minus_random:+.2%} "
            f"| {s.original_successes} | {s.original_rate:.2%} |"
        )
    lines.append(f"開獎後才寫入而不計的行: {late}")
    lines.append("只做描述統計,不做有效性檢定。")
    return "\n".join(lines)


def run_score(
    *,
    draws: Sequence[ReplayDraw],
    log: Path,
    as_json: bool,
    lottery: LotteryType = LotteryType.BIG_LOTTO,
) -> tuple[str, int]:
    scores, late = score_log(read_log(log), outcomes_from(draws, lottery), lottery.value)
    if as_json:
        payload = {"late_lines": late, "strategies": [asdict(s) for s in scores]}
        return json.dumps(payload, ensure_ascii=False, indent=2), 0
    return format_score_table(scores, late), 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    record = commands.add_parser("record")
    score = commands.add_parser("score")
    for sub in (record, score):
        sub.add_argument("--db", type=Path, required=True)
        sub.add_argument("--log", type=Path, required=True)
        sub.add_argument("--lottery", choices=LOTTERY_TYPES, default="BIG_LOTTO")
    record.add_argument("--target-draw-id", required=True)
    record.add_argument("--target-draw-date", required=True)
    record.add_argument("--strategy-id", action="append")
    record.add_argument("--write", action="store_true")
    score.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        refuse_protected_log(args.log, args.db)
        lottery = LotteryType(args.lottery)
        draws = load_draws(args.db, lottery)
        if args.command == "record":
            text, code = run_record(
                draws=draws,
                generator=native_generator,
                log=args.log,
                target_draw_id=args.target_draw_id,
                target_draw_date=args.target_draw_date,
                strategy_ids=frozenset(args.strategy_id) if args.strategy_id else None,
                write=args.write,
                now=datetime.now(UTC),
                commit=source_commit(),
                lottery=lottery,
            )
        else:
            text, code = run_score(
                draws=draws, log=args.log, as_json=args.json, lottery=lottery
            )
    except (InputError, ForwardLogError, ValueError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    print(text)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
