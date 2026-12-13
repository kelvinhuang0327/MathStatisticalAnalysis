#!/usr/bin/env python3
"""Read-only descriptive scoreboard for settled pre-draw structural logs."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from fractions import Fraction
from pathlib import Path
from typing import cast

if not __package__:
    _ROOT = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(_ROOT), str(_ROOT / "src")]

from lottolab.application.holdout.sequential_e_value import sequential_e_value
from lottolab.application.structural_forward_log import (
    DrawOutcome,
    ForwardLogError,
    ForwardRecord,
    draw_cutoff,
    portfolio_won,
    read_log,
)
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw
from tools.msa_forward_structural_log import load_draws, outcomes_from

STATUS_NOTE = "前瞻期僅作描述統計，不單獨宣稱顯著。"  # noqa: RUF001
GroupKey = tuple[str, str, str]


class ScoreboardInputError(ValueError):
    """The selected log directory or its settled records are invalid."""


@dataclass(frozen=True, slots=True)
class _Observation:
    record: ForwardRecord
    draw_date: date
    probability: Fraction
    won: bool


def _strategy_version_hash(record: ForwardRecord) -> str:
    """Hash the recorded code, strategy version, and structural definition."""
    identity = {
        "definition": record.definition,
        "source_commit": record.source_commit,
        "strategy_version": record.strategy_version,
    }
    serializable = json.loads(json.dumps(identity, ensure_ascii=False, allow_nan=False))
    canonical = json.dumps(
        serializable,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _is_pre_draw(record: ForwardRecord) -> bool:
    try:
        target_number = int(record.target_draw_id)
        history_number = int(record.history_last_draw_id)
        recorded_at = datetime.fromisoformat(record.recorded_at.replace("Z", "+00:00"))
        cutoff = draw_cutoff(record.target_draw_date)
    except (ValueError, OverflowError) as error:
        raise ForwardLogError(f"invalid pre-draw timing or draw id: {error}") from error
    if history_number >= target_number:
        raise ForwardLogError(f"history ends at or after target draw {record.target_draw_id}")
    if recorded_at.tzinfo is None or recorded_at.utcoffset() is None:
        raise ForwardLogError("recorded_at must include a timezone")
    return recorded_at < cutoff


def _read_records(log_dir: Path) -> tuple[ForwardRecord, ...]:
    if not log_dir.is_dir():
        raise ScoreboardInputError("--log-dir must be an existing directory")
    records: list[ForwardRecord] = []
    for path in sorted(log_dir.rglob("*.jsonl")):
        if path.is_file():
            records.extend(read_log(path))
    return tuple(records)


def _group_records(records: Sequence[ForwardRecord]) -> dict[GroupKey, dict[str, ForwardRecord]]:
    grouped: dict[GroupKey, dict[str, ForwardRecord]] = {}
    for record in records:
        if not _is_pre_draw(record):
            continue
        group_key = (
            record.lottery_type,
            record.strategy_id,
            _strategy_version_hash(record),
        )
        by_draw = grouped.setdefault(group_key, {})
        existing = by_draw.get(record.target_draw_id)
        if existing is not None:
            if existing.record_hash != record.record_hash:
                raise ForwardLogError(
                    "conflicting pre-draw records for "
                    f"{record.lottery_type}/{record.strategy_id}/{record.target_draw_id}"
                )
            continue
        by_draw[record.target_draw_id] = record
    return grouped


def _missing_draw_count(
    records: Sequence[ForwardRecord],
    draws: Sequence[ReplayDraw],
    observations: Sequence[_Observation],
) -> int:
    missing_ids: set[str] = set()
    settled_ids = {observation.record.target_draw_id for observation in observations}
    if observations:
        first_date = min(observation.draw_date for observation in observations)
        last_date = max(observation.draw_date for observation in observations)
        missing_ids.update(
            draw.draw_number
            for draw in draws
            if first_date <= draw.draw_date <= last_date and draw.draw_number not in settled_ids
        )

    if draws:
        latest_draw_date = max(draw.draw_date for draw in draws)
        in_range = (
            None
            if not observations
            else (
                min(observation.draw_date for observation in observations),
                max(observation.draw_date for observation in observations),
            )
        )
        known_draw_ids = {draw.draw_number for draw in draws}
        for record in records:
            target_date = date.fromisoformat(record.target_draw_date)
            if record.target_draw_id in known_draw_ids or target_date > latest_draw_date:
                continue
            if in_range is None or in_range[0] <= target_date <= in_range[1]:
                missing_ids.add(record.target_draw_id)
    return len(missing_ids)


def _summarize_group(
    key: GroupKey,
    records_by_draw: dict[str, ForwardRecord],
    draws: Sequence[ReplayDraw],
) -> dict[str, object]:
    lottery_type, strategy_id, version_hash = key
    draws_by_id = {draw.draw_number: draw for draw in draws}
    outcomes: dict[str, DrawOutcome] = outcomes_from(draws, LotteryType(lottery_type))
    observations: list[_Observation] = []
    records = tuple(records_by_draw.values())

    for record in records:
        draw = draws_by_id.get(record.target_draw_id)
        if draw is None:
            continue
        if draw.draw_date.isoformat() != record.target_draw_date:
            raise ForwardLogError(
                f"target draw date mismatch for {lottery_type}/{record.target_draw_id}"
            )
        try:
            probability = Fraction(record.structural_probability)
        except (ValueError, ZeroDivisionError) as error:
            raise ForwardLogError(
                f"invalid exact expectation for {record.strategy_id}/{record.target_draw_id}"
            ) from error
        outcome = outcomes[record.target_draw_id]
        observations.append(
            _Observation(
                record=record,
                draw_date=draw.draw_date,
                probability=probability,
                won=portfolio_won(lottery_type, record.structural_tickets, outcome),
            )
        )

    observations.sort(
        key=lambda observation: (
            observation.draw_date,
            int(observation.record.target_draw_id),
        )
    )
    settled_draws = len(observations)
    wins = sum(observation.won for observation in observations)
    if observations:
        probabilities = [observation.probability for observation in observations]
        outcomes_sequence = [observation.won for observation in observations]
        expected_rate = sum(probabilities, Fraction(0)) / settled_draws
        observed_rate = Fraction(wins, settled_draws)
        try:
            e_value = sequential_e_value(probabilities, outcomes_sequence).e_value
        except ValueError as error:
            raise ForwardLogError(
                f"invalid probability in {lottery_type}/{strategy_id}: {error}"
            ) from error
        observed_rate_value: float | None = float(observed_rate)
        expected_rate_value: float | None = float(expected_rate)
        predictive_delta: float | None = float(observed_rate - expected_rate)
        shadow_e_value = float(e_value)
    else:
        observed_rate_value = None
        expected_rate_value = None
        predictive_delta = None
        shadow_e_value = 1.0

    return {
        "lottery_type": lottery_type,
        "strategy_id": strategy_id,
        "strategy_version_hash": version_hash,
        "settled_draws": settled_draws,
        "wins": wins,
        "missing_draws": _missing_draw_count(records, draws, observations),
        "observed_rate": observed_rate_value,
        "mean_exact_expected_rate": expected_rate_value,
        "predictive_delta": predictive_delta,
        "shadow_e_value": shadow_e_value,
        "status_note": STATUS_NOTE,
    }


def build_scoreboard(records: Sequence[ForwardRecord], database: Path) -> dict[str, object]:
    grouped = _group_records(records)
    if not grouped:
        return {
            "status": "NO_SETTLED_RECORDS",
            "evaluated_draws": 0,
            "groups": [],
        }

    draws_by_lottery: dict[str, tuple[ReplayDraw, ...]] = {}
    for lottery_type in sorted({key[0] for key in grouped}):
        draws_by_lottery[lottery_type] = load_draws(database, LotteryType(lottery_type))

    summaries = [
        _summarize_group(key, grouped[key], draws_by_lottery[key[0]]) for key in sorted(grouped)
    ]
    evaluated_draws = 0
    for summary in summaries:
        settled_count = summary["settled_draws"]
        if not isinstance(settled_count, int):
            raise TypeError("settled_draws must be an integer")
        evaluated_draws += settled_count
    return {
        "status": "HAS_SETTLED_RECORDS" if evaluated_draws else "NO_SETTLED_RECORDS",
        "evaluated_draws": evaluated_draws,
        "groups": summaries,
    }


def _render_text(payload: dict[str, object]) -> str:
    lines = [
        f"status: {payload['status']}",
        f"evaluated_draws: {payload['evaluated_draws']}",
    ]
    groups_value = payload["groups"]
    groups = cast(list[dict[str, object]], groups_value) if isinstance(groups_value, list) else []
    if not groups:
        return "\n".join(lines) + "\n"
    lines.append(
        "lottery_type | strategy_id | strategy_version_hash | settled | wins | missing "
        "| observed | exact_expected | delta | shadow_e"
    )
    for value in groups:
        lines.append(
            f"{value['lottery_type']} | {value['strategy_id']} | "
            f"{value['strategy_version_hash']} | {value['settled_draws']} | {value['wins']} "
            f"| {value['missing_draws']} | {value['observed_rate']} "
            f"| {value['mean_exact_expected_rate']} | {value['predictive_delta']} "
            f"| {value['shadow_e_value']}"
        )
    lines.append(STATUS_NOTE)
    return "\n".join(lines) + "\n"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log-dir", type=Path, required=True)
    parser.add_argument("--db", type=Path, required=True, help="read-only draw database")
    parser.add_argument(
        "--format",
        choices=("json", "text"),
        default="json",
        help="output format (default: json)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        records = _read_records(args.log_dir)
        payload = build_scoreboard(records, args.db)
    except (ForwardLogError, OSError, ScoreboardInputError, sqlite3.Error, ValueError) as error:
        print(f"forward scoreboard error: {error}", file=sys.stderr)
        return 2

    if args.format == "text":
        output = _render_text(payload)
    else:
        output = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            indent=2,
            allow_nan=False,
        )
    sys.stdout.write(output + ("" if output.endswith("\n") else "\n"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
