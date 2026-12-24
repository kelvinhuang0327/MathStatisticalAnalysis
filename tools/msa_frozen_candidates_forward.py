#!/usr/bin/env python3
"""Read-only descriptive forward scores for the FWD1 frozen candidates."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import subprocess
from collections.abc import Mapping
from datetime import date
from fractions import Fraction
from pathlib import Path
from typing import Any

from lottolab.application.historical_replay_adapters import (
    Daily539ReplayAdapter,
    PowerLottoReplayAdapter,
)
from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.application.replay_official_ranking import (
    exact_daily_539_portfolio_probability,
    exact_power_lotto_portfolio_probability,
    score_period,
)
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw

FREEZE_COMMIT = "73accaaa9d95b33a2ac62a97297b8f0ddf05f5dc"
FORWARD_START = date(2026, 12, 24)
MANIFEST = (
    Path(__file__).resolve().parents[1] / "docs/research/fwd1-near-significant-candidates-v1.json"
)
DISCLAIMER = "只供追蹤，不能據此宣稱策略有效"  # noqa: RUF001
PENDING_TEXT = "等開獎"


def unique_candidates(manifest: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    """Deduplicate rows by lottery, frozen strategy identity and version."""
    unique: dict[tuple[str, str, str], dict[str, Any]] = {}
    for index, candidate in enumerate(manifest["candidates"], 1):
        key = (candidate["lottery_type"], candidate["strategy_id"], candidate["strategy_version"])
        if key not in unique:
            row = dict(candidate)
            row["manifest_rows"] = [index]
            unique[key] = row
        else:
            unique[key]["manifest_rows"].append(index)
    return tuple(unique.values())


def reject_pre_forward_target(target_date: date, target_draw_id: str | None = None) -> None:
    """Reject an ineligible target without echoing its identifier or outcome."""
    del target_draw_id
    if target_date < FORWARD_START:
        raise ValueError("target is before the frozen forward start")


def exact_probability(
    lottery: str, tickets: tuple[tuple[int, ...], ...], specials: tuple[int, ...]
) -> Fraction:
    if lottery == "DAILY_539":
        return exact_daily_539_portfolio_probability(tickets)
    if lottery == "POWER_LOTTO":
        return exact_power_lotto_portfolio_probability(
            tuple((t, z) for t, z in zip(tickets, specials, strict=True))
        )
    raise ValueError("unsupported lottery")


def score_candidate(
    lottery: str,
    tickets_by_target: Mapping[str, tuple[tuple[tuple[int, ...], ...], tuple[int, ...]]],
    outcomes: Mapping[str, tuple[tuple[int, ...], int | None] | None],
    random_baseline: float,
) -> dict[str, Any]:
    successes = evaluated = missing = 0
    exact_total = 0.0
    for target_id, (tickets, specials) in tickets_by_target.items():
        outcome = outcomes.get(target_id)
        if outcome is None:
            missing += 1
            continue
        mains, special = outcome
        success = score_period(
            lottery, tickets, mains, special, specials if lottery == "POWER_LOTTO" else None
        )
        if success is None:
            missing += 1
        else:
            evaluated += 1
            successes += int(success)
            exact_total += float(exact_probability(lottery, tickets, specials))
    if not evaluated:
        return {
            "successes": successes,
            "evaluated": 0,
            "missing": missing,
            "evaluation_text": "尚無資料",
            "pending_text": PENDING_TEXT,
            "rate": None,
            "random_baseline": random_baseline,
            "exact_expectation": None,
            "structural_gain": None,
            "predictive_gain": None,
        }
    rate = successes / evaluated
    expected = exact_total / evaluated
    return {
        "successes": successes,
        "evaluated": evaluated,
        "missing": missing,
        "evaluation_text": "已評估",
        "pending_text": PENDING_TEXT,
        "rate": rate,
        "random_baseline": random_baseline,
        "exact_expectation": expected,
        "structural_gain": expected - random_baseline,
        "predictive_gain": rate - expected,
    }


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _verify_frozen_source(candidate: dict[str, Any]) -> None:
    relative = candidate["program_source_file"]
    expected = candidate["program_source_file_sha256"]
    root = Path(__file__).resolve().parents[1]
    frozen = subprocess.run(
        ["git", "show", f"{FREEZE_COMMIT}:{relative}"],
        cwd=root,
        check=True,
        capture_output=True,
    ).stdout
    # Verify the manifest against the pinned commit, not the merged checkout.
    # Main may extend a source module's inventory after freezing without changing
    # the pinned candidate implementation; K1 separately checks generated faces.
    if hashlib.sha256(frozen).hexdigest() != expected:
        raise ValueError("frozen strategy source hash mismatch")


def _read_draws(db_path: Path, lottery: str) -> tuple[ReplayDraw, ...]:
    uri = f"file:{db_path.resolve()}?mode=ro"
    with sqlite3.connect(uri, uri=True) as con:
        con.execute("PRAGMA query_only=ON")
        rows = con.execute(
            """
            SELECT draw_number, draw_date, main_numbers_json, special_numbers_json
            FROM draws
            WHERE lottery_type = ?
            ORDER BY draw_date, CAST(draw_number AS INTEGER)
            """,
            (lottery,),
        ).fetchall()
    kind = LotteryType(lottery)
    draws: list[ReplayDraw] = []
    for number, draw_date, mains_json, specials_json in rows:
        when = date.fromisoformat(draw_date)
        mains = tuple(json.loads(mains_json))
        specials = tuple(json.loads(specials_json))
        draws.append(ReplayDraw(kind, str(number), when, mains, specials[0] if specials else None))
    return tuple(draws)


def _generate(
    candidate: dict[str, Any],
    draws: tuple[ReplayDraw, ...],
    *,
    start_date: date = FORWARD_START,
) -> dict[str, tuple[tuple[tuple[int, ...], ...], tuple[int, ...]]]:
    kind = LotteryType(candidate["lottery_type"])
    bindings, _ = native_strategy_inventory(kind)
    binding = next(
        (b for b in bindings if b.strategy.strategy_id == candidate["strategy_id"]), None
    )
    if binding is None or binding.strategy.strategy_version != candidate["strategy_version"]:
        raise ValueError("frozen strategy is unavailable in pinned runtime")
    adapter = (
        Daily539ReplayAdapter((binding,))
        if kind is LotteryType.DAILY_539
        else PowerLottoReplayAdapter((binding,))
    )
    generated: dict[str, tuple[tuple[tuple[int, ...], ...], tuple[int, ...]]] = {}
    for index, target in enumerate(draws):
        if target.draw_date < start_date:
            continue
        history = tuple(d for d in draws[:index] if d.sort_key < target.sort_key)
        if len(history) < binding.strategy.min_history:
            continue
        tickets = adapter.generate(binding.strategy, history, target)
        mains = tuple(tuple(ticket.main_numbers) for ticket in tickets)
        specials = tuple(
            int(ticket.special_number) for ticket in tickets if ticket.special_number is not None
        )
        generated[target.draw_number] = (mains, specials)
    return generated


def run(db_path: Path, manifest_path: Path = MANIFEST) -> dict[str, Any]:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("reproduction_contract", {}).get("program_commit") != FREEZE_COMMIT:
        raise ValueError("candidate manifest is not pinned to the frozen commit")
    candidates = unique_candidates(manifest)
    report: list[dict[str, Any]] = []
    for candidate in candidates:
        _verify_frozen_source(candidate)
        lottery = candidate["lottery_type"]
        draws = _read_draws(db_path, lottery)
        generated = _generate(candidate, draws)
        outcomes = {d.draw_number: (d.main_numbers, d.special_number) for d in draws}
        stats = score_candidate(
            lottery,
            generated,
            outcomes,
            candidate["exact_random_baseline"]["per_draw_success_probability"],
        )
        report.append(
            {
                "strategy_id": candidate["strategy_id"],
                "lottery_type": lottery,
                "manifest_rows": candidate["manifest_rows"],
                **stats,
            }
        )
    return {
        "frozen_commit": FREEZE_COMMIT,
        "forward_start": FORWARD_START.isoformat(),
        "candidates": report,
        "disclaimer": DISCLAIMER,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path, help="draw database opened read-only")
    args = parser.parse_args()
    before = _sha256(args.db)
    result = run(args.db)
    after = _sha256(args.db)
    if before != after:
        raise RuntimeError("draw database changed during read-only scoring")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
