#!/usr/bin/env python3
"""Read-only weekly forecast registration and settlement due check."""

# ruff: noqa: RUF001 -- Traditional Chinese CLI output uses full-width punctuation.

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import stat
import sys
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfo

if not __package__:
    _ROOT = Path(__file__).resolve().parents[1]
    sys.path[:] = [str(_ROOT), str(_ROOT / "src"), *(entry for entry in sys.path if entry)]

from lottolab.application.holdout.promotion import DrawReadMode, reserved_draw_ids
from lottolab.application.holdout.read_guard import (
    HoldoutReadError,
    assert_no_reserved_draws,
    guard_draw_read,
)
from lottolab.application.weekly_plan_record_integrity import weekly_record_sha256
from lottolab.domain.draws import LotteryType
from tools import msa_forecast_readiness
from tools.msa_weekly_registration_deadline import next_unregistered_week

TAIPEI = ZoneInfo("Asia/Taipei")
WEEKLY_LOTTERY = LotteryType.DAILY_539.value
LOTTERIES = tuple(item.value for item in LotteryType)
UNAVAILABLE = "OUTCOME_UNAVAILABLE"
SETTLED_STATUSES = frozenset({"SCORED", "PROJECTED_NUMBER_MISMATCH"})
WEEKLY_STREAM_PREFIX = "weekly_any_prize_budget_"
WEEKLY_STRATEGY_ID = "weekly_any_prize_budget"
DEFAULT_RECORDS = Path(".task-data/forward-weekly-any-prize/records.jsonl")
DEFAULT_DATABASE = Path("data/databases/lottolab.db")
DEFAULT_SETTLEMENT_ROOT = Path(".task-data/_scratch/weekly-cycle")
DEFAULT_OUTPUT_ROOT = Path(".task-data/_scratch/wkn1-weekly-forecast-due-check-20261226")
TASK_HOLDER = "wkn1-weekly-forecast-due-check"


class DueCheckError(RuntimeError):
    """A source could not be read safely or contained contradictory records."""


def main_checkout_root(worktree_root: Path) -> Path:
    git_entry = worktree_root / ".git"
    try:
        if git_entry.is_dir():
            git_dir = git_entry.resolve()
        else:
            git_pointer = git_entry.read_text(encoding="utf-8").strip()
            if not git_pointer.startswith("gitdir:"):
                raise DueCheckError("worktree .git file is invalid")
            git_dir = Path(git_pointer.partition(":")[2].strip())
            if not git_dir.is_absolute():
                git_dir = worktree_root / git_dir
            git_dir = git_dir.resolve()
        common_file = git_dir / "commondir"
        if common_file.is_file():
            common_value = Path(common_file.read_text(encoding="utf-8").strip())
            common_dir = common_value if common_value.is_absolute() else git_dir / common_value
            common_dir = common_dir.resolve()
        else:
            common_dir = git_dir
    except OSError as error:
        raise DueCheckError(f"cannot resolve the main checkout: {type(error).__name__}") from error
    if common_dir.name != ".git":
        raise DueCheckError("unexpected Git common directory")
    return common_dir.parent


def _json_roundtrip(value: object) -> object:
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))
    except (TypeError, ValueError) as error:
        raise DueCheckError("source contains a non-JSON value") from error


@dataclass(frozen=True, slots=True)
class Registration:
    lottery: str
    week_start: date
    target_draw_number: str
    target_draw_date: date
    stream_id: str
    version: int
    status: str

    @property
    def identity(self) -> tuple[str, str, str, int]:
        return (self.lottery, self.target_draw_number, self.stream_id, self.version)


@dataclass(frozen=True, slots=True)
class DrawInventory:
    dates: Mapping[str, date]
    draws: Mapping[tuple[str, str], date]


def _object(value: object, field: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise DueCheckError(f"{field} must be a JSON object")
    return cast(Mapping[str, object], value)


def _canonical_date(value: object, field: str) -> date:
    if type(value) is not str:
        raise DueCheckError(f"{field} must be a YYYY-MM-DD date")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as error:
        raise DueCheckError(f"{field} must be a YYYY-MM-DD date") from error
    if parsed.isoformat() != value:
        raise DueCheckError(f"{field} must be a canonical YYYY-MM-DD date")
    return parsed


def parse_registrations(raw: bytes) -> tuple[Registration, ...]:
    try:
        content = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise DueCheckError("records.jsonl is not UTF-8") from error
    registrations: list[Registration] = []
    seen: set[tuple[str, str, str, int]] = set()
    for line_number, line in enumerate(content.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            value = _json_roundtrip(json.loads(line))
        except json.JSONDecodeError as error:
            raise DueCheckError(f"records.jsonl line {line_number} is invalid JSON") from error
        record = _object(value, f"records.jsonl line {line_number}")
        stored_hash = record.get("settlement_sha256")
        try:
            expected_hash = weekly_record_sha256(record)
        except ValueError as error:
            raise DueCheckError(
                f"records.jsonl line {line_number} is not valid JSON data"
            ) from error
        if type(stored_hash) is not str or stored_hash != expected_hash:
            raise DueCheckError(f"records.jsonl line {line_number} has a settlement hash mismatch")
        key = _object(record.get("key"), f"records.jsonl line {line_number}.key")
        lottery = key.get("lottery_type")
        number = key.get("target_draw_number")
        stream = key.get("forecast_stream_id")
        version = key.get("version", 1)
        if type(lottery) is not str or lottery not in LOTTERIES:
            raise DueCheckError(f"records.jsonl line {line_number} has an unknown lottery")
        if (
            type(number) is not str
            or len(number) not in {8, 9}
            or not number.isascii()
            or not number.isdecimal()
        ):
            raise DueCheckError(f"records.jsonl line {line_number} has an invalid target period")
        if type(stream) is not str or not stream.startswith(WEEKLY_STREAM_PREFIX):
            raise DueCheckError(f"records.jsonl line {line_number} has no forecast stream")
        if type(version) is not int or version < 1:
            raise DueCheckError(f"records.jsonl line {line_number} has an invalid version")
        week = _canonical_date(record.get("week_start"), f"line {line_number}.week_start")
        target_date = _canonical_date(
            record.get("target_draw_date"), f"line {line_number}.target_draw_date"
        )
        if week.weekday() != 0:
            raise DueCheckError(f"records.jsonl line {line_number}.week_start is not Monday")
        status = record.get("status")
        if status != UNAVAILABLE:
            raise DueCheckError(f"records.jsonl line {line_number} has an unknown status")
        recorded_at_value = record.get("recorded_at")
        if type(recorded_at_value) is not str:
            raise DueCheckError(f"records.jsonl line {line_number} has no registration time")
        try:
            recorded_at = datetime.fromisoformat(recorded_at_value.replace("Z", "+00:00"))
        except ValueError as error:
            raise DueCheckError(
                f"records.jsonl line {line_number} has an invalid registration time"
            ) from error
        if recorded_at.tzinfo is None or recorded_at.utcoffset() is None:
            raise DueCheckError(
                f"records.jsonl line {line_number} has a timezone-free registration time"
            )
        if recorded_at.astimezone(TAIPEI) >= datetime.combine(target_date, time(20, 0), TAIPEI):
            raise DueCheckError(f"records.jsonl line {line_number} was registered after its cutoff")
        archived_value = record.get("archived_tickets")
        ticket_count = record.get("ticket_count")
        if not isinstance(archived_value, list):
            raise DueCheckError(f"records.jsonl line {line_number} has invalid archived tickets")
        archived = cast(list[object], archived_value)
        if (
            type(ticket_count) is not int
            or ticket_count < 1
            or len(archived) != ticket_count
        ):
            raise DueCheckError(f"records.jsonl line {line_number} has invalid archived tickets")
        for ticket in archived:
            archived_ticket = _object(ticket, f"line {line_number}.archived_tickets")
            if archived_ticket.get("strategy_id") != WEEKLY_STRATEGY_ID:
                raise DueCheckError(f"records.jsonl line {line_number} has a foreign ticket")
        registration = Registration(
            lottery=lottery,
            week_start=week,
            target_draw_number=number,
            target_draw_date=target_date,
            stream_id=stream,
            version=version,
            status=cast(str, status),
        )
        if registration.identity in seen:
            raise DueCheckError(
                f"records.jsonl line {line_number} duplicates a registered forecast identity"
            )
        seen.add(registration.identity)
        registrations.append(registration)
    if not registrations:
        raise DueCheckError("records.jsonl has no weekly registrations")
    return tuple(registrations)


def load_draw_inventory(path: Path) -> DrawInventory:
    uri = path.resolve(strict=True).as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            connection.execute("PRAGMA query_only = ON")
            rows: list[tuple[object, object, object]] = []
            for lottery in LOTTERIES:
                holdout, deferred = reserved_draw_ids(lottery)
                excluded = sorted(holdout | deferred)
                sql = (
                    "SELECT lottery_type, draw_number, draw_date FROM draws "
                    "WHERE lottery_type = ?"
                )
                parameters: tuple[object, ...] = (lottery,)
                if excluded:
                    placeholders = ",".join("?" for _ in excluded)
                    sql += f" AND CAST(draw_number AS INTEGER) NOT IN ({placeholders})"
                    parameters += tuple(excluded)
                lottery_rows = connection.execute(sql, parameters).fetchall()
                draw_ids = [row[1] for row in lottery_rows]
                guard_draw_read(
                    lottery,
                    draw_ids,
                    entry_point="tools/msa_forecast_due.py",
                    mode=DrawReadMode.STANDARD,
                )
                assert_no_reserved_draws(
                    lottery, draw_ids, entry_point="tools/msa_forecast_due.py"
                )
                rows.extend(lottery_rows)
    except HoldoutReadError as error:
        raise DueCheckError(str(error)) from error
    except (OSError, sqlite3.Error) as error:
        raise DueCheckError(f"draw database cannot be read: {type(error).__name__}") from error

    latest: dict[str, date] = {}
    draws: dict[tuple[str, str], date] = {}
    for raw_lottery, raw_number, raw_day in rows:
        lottery = str(raw_lottery)
        number = str(raw_number)
        day = _canonical_date(raw_day, "draw database draw_date")
        if (
            lottery not in LOTTERIES
            or len(number) not in {8, 9}
            or not number.isascii()
            or not number.isdecimal()
        ):
            raise DueCheckError("draw database contains an invalid draw identity")
        identity = (lottery, number)
        if identity in draws:
            raise DueCheckError("draw database contains duplicate draw identities")
        draws[identity] = day
        if lottery not in latest or day > latest[lottery]:
            latest[lottery] = day
    missing = set(LOTTERIES).difference(latest)
    if missing:
        raise DueCheckError(f"draw database has no rows for {', '.join(sorted(missing))}")
    return DrawInventory(dates=latest, draws=draws)


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _current_monday(now: datetime) -> date:
    local = now.astimezone(TAIPEI)
    monday = local.date() - timedelta(days=local.weekday())
    deadline = datetime.combine(monday, time(20, 0), TAIPEI)
    return monday + timedelta(days=7) if local > deadline else monday


def readiness_status(root: Path, now: datetime) -> tuple[str, int, str | None, str | None]:
    snapshot = msa_forecast_readiness.collect_snapshot(root, now)
    result = msa_forecast_readiness.assess_readiness(snapshot)
    target = snapshot.target
    if result.exit_code == 2:
        state = "無法判斷"
        status_code = 2
    elif result.exit_code != 0 or result.stale:
        state = "缺"
        status_code = 1
    else:
        state = "齊全"
        status_code = 0
    return (
        state,
        status_code,
        target.draw_number if target is not None else None,
        target.draw_date if target is not None else None,
    )


def _settlement_results(root: Path) -> tuple[dict[tuple[str, str, str, int], str], str]:
    results: dict[tuple[str, str, str, int], str] = {}
    manifest = hashlib.sha256()
    if not root.exists():
        manifest.update(b"missing")
        return results, manifest.hexdigest()
    if not root.is_dir():
        raise DueCheckError("settlement root is not a directory")
    try:
        paths = sorted(path for path in root.rglob("settled.jsonl") if path.is_file())
        for path in paths:
            raw = path.read_bytes()
            manifest.update(path.relative_to(root).as_posix().encode("utf-8"))
            manifest.update(b"\0")
            manifest.update(hashlib.sha256(raw).digest())
            try:
                content = raw.decode("utf-8")
            except UnicodeDecodeError as error:
                raise DueCheckError("settlement output is not UTF-8") from error
            for line_number, line in enumerate(content.splitlines(), start=1):
                if not line.strip():
                    continue
                try:
                    value = _json_roundtrip(json.loads(line))
                except json.JSONDecodeError as error:
                    raise DueCheckError("settlement output contains invalid JSON") from error
                record = _object(value, "settlement output")
                stored_hash = record.get("settlement_sha256")
                try:
                    expected_hash = weekly_record_sha256(record)
                except ValueError as error:
                    raise DueCheckError("settlement output is not valid JSON data") from error
                if type(stored_hash) is not str or stored_hash != expected_hash:
                    raise DueCheckError("settlement output has a settlement hash mismatch")
                key = _object(record.get("key"), "settlement output key")
                lottery = key.get("lottery_type")
                number = key.get("target_draw_number")
                stream = key.get("forecast_stream_id")
                version = key.get("version", 1)
                status = record.get("status")
                if (
                    type(lottery) is not str
                    or lottery not in LOTTERIES
                    or type(number) is not str
                    or type(stream) is not str
                    or type(version) is not int
                    or type(status) is not str
                    or status not in SETTLED_STATUSES
                ):
                    raise DueCheckError(
                        f"settlement output has an invalid row at line {line_number}"
                    )
                identity = (lottery, number, stream, version)
                previous = results.get(identity)
                if previous is not None and previous != status:
                    raise DueCheckError("settlement outputs conflict for one forecast identity")
                results[identity] = status
    except OSError as error:
        raise DueCheckError(f"settlement output cannot be read: {type(error).__name__}") from error
    return results, manifest.hexdigest()


def _readiness_fingerprint(root: Path) -> str:
    """Hash every schedule input and prediction file relevant to readiness."""
    digest = hashlib.sha256()
    health_path = root / "scheduler" / "health.json"
    candidates: set[Path] = {health_path}
    content_paths: set[Path] = {health_path}
    if health_path.is_file():
        try:
            parsed: object = json.loads(health_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            parsed = None
        if isinstance(parsed, Mapping):
            health = cast(Mapping[str, object], parsed)
            raw_target = health.get("current_target")
            if not isinstance(raw_target, Mapping):
                raw_target = health.get("next_target")
            prediction_root = root / "predictions"
            if prediction_root.is_dir():
                try:
                    for child in sorted(prediction_root.iterdir()):
                        digest.update(child.name.encode("utf-8"))
                        digest.update(b"\0")
                except OSError as error:
                    raise DueCheckError("scheduler prediction inventory cannot be read") from error
            if isinstance(raw_target, Mapping):
                target_mapping = cast(Mapping[str, object], raw_target)
                draw_number = target_mapping.get("draw_number")
                if type(draw_number) is not str:
                    draw_number = ""
            else:
                draw_number = ""
            if draw_number:
                target_root = prediction_root / draw_number
                if target_root.is_dir():
                    prediction_files = {
                        path for path in target_root.rglob("*.json") if path.is_file()
                    }
                    candidates.update(prediction_files)
                    content_paths.update(prediction_files)
                consensus_path = (
                    root
                    / "forecasts"
                    / draw_number
                    / msa_forecast_readiness.CONSENSUS_METHOD
                    / "1.0.0"
                    / "final_forecast_payload.json"
                )
                portfolio_path = (
                    root
                    / "forecasts"
                    / draw_number
                    / msa_forecast_readiness.PORTFOLIO_METHOD
                    / "5.0.0"
                    / "final_portfolio_payload.json"
                )
                candidates.update((consensus_path, portfolio_path))
                content_paths.update((consensus_path, portfolio_path))
    for path in sorted(candidates, key=lambda item: item.as_posix()):
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        try:
            metadata = path.stat()
        except OSError:
            digest.update(b"missing\0")
            continue
        if not stat.S_ISREG(metadata.st_mode):
            digest.update(b"not-file\0")
            continue
        digest.update(
            f"{metadata.st_size}:{metadata.st_mtime_ns}:{metadata.st_ctime_ns}:"
            f"{metadata.st_ino}:".encode("ascii")
        )
        if path in content_paths:
            digest.update(bytes.fromhex(_file_sha256(path)))
    return digest.hexdigest()


def _format_remaining(seconds: int) -> str:
    if seconds <= 0:
        return "現在到期"
    days, remainder = divmod(seconds, 86_400)
    hours, remainder = divmod(remainder, 3_600)
    minutes = remainder // 60
    if days:
        return f"{days} 天 {hours} 小時"
    if hours:
        return f"{hours} 小時 {minutes} 分鐘"
    return f"{minutes} 分鐘"


def _commands(main_root: Path, output_root: Path, week: date) -> dict[str, str]:
    preview_log = output_root / f"preview-{week.isoformat()}.jsonl"
    write_log = main_root / DEFAULT_RECORDS
    preview_db = output_root / f"preview-{week.isoformat()}" / "lottolab.db"
    write_db = output_root / f"write-{week.isoformat()}" / "lottolab.db"
    clone_tool = ".venv/bin/python -B tools/msa_scratch_clone_guard.py"
    plan_tool = ".venv/bin/python -B tools/msa_weekly_purchase_plan.py"
    source_db = main_root / DEFAULT_DATABASE

    def command(db: Path, log: Path, holder: str, *, write_records: bool) -> str:
        clone = f"{clone_tool} clone --source {source_db} --dest {db} --holder {holder}"
        release = f"{clone_tool} release --clone {db} --holder {holder}"
        arguments = (
            f"{plan_tool} --format record --project-numbering --db {db} "
            f"--week {week.isoformat()} --budget 100 300 500 1000 --log {log}"
        )
        if write_records:
            arguments += " --write"
        run_with_release = f"(trap '{release}' EXIT; chmod 600 {db} && {arguments})"
        return f"cd {main_root} && mkdir -m 700 -p {db.parent} && {clone} && {run_with_release}"

    preview = command(
        preview_db,
        preview_log,
        TASK_HOLDER,
        write_records=False,
    )
    write = command(write_db, write_log, TASK_HOLDER, write_records=True)
    return {"preview": preview, "write_owner_only": write}


def build_report(
    *,
    records_path: Path,
    database_path: Path,
    readiness_root: Path,
    settlement_root: Path,
    main_root: Path,
    output_root: Path,
    now: datetime,
) -> dict[str, object]:
    if now.tzinfo is None or now.utcoffset() is None:
        raise DueCheckError("clock must be timezone-aware")
    observed = now.astimezone(TAIPEI)
    try:
        records_before = records_path.read_bytes()
        records_sha_before = hashlib.sha256(records_before).hexdigest()
        database_sha_before = _file_sha256(database_path)
        readiness_sha_before = _readiness_fingerprint(readiness_root)
    except OSError as error:
        raise DueCheckError(f"a required source cannot be read: {type(error).__name__}") from error

    registrations = parse_registrations(records_before)
    inventory = load_draw_inventory(database_path)
    settlement_statuses, settlement_sha_before = _settlement_results(settlement_root)

    unsettled: dict[str, int] = {lottery: 0 for lottery in LOTTERIES}
    for record in registrations:
        local_date = inventory.draws.get((record.lottery, record.target_draw_number))
        if local_date is not None and local_date != record.target_draw_date:
            raise DueCheckError("registered target date conflicts with the local draw database")
        if local_date is None and record.target_draw_date < observed.date():
            latest_date = inventory.dates[record.lottery]
            reason = "draw database is behind the registered target"
            if latest_date >= record.target_draw_date:
                reason = "local draw database is missing a past registered target"
            raise DueCheckError(reason)
        if local_date is None:
            continue
        if record.identity in settlement_statuses:
            continue
        unsettled[record.lottery] += 1

    weekly_records = tuple(
        record for record in registrations if record.lottery == WEEKLY_LOTTERY
    )
    registered_weeks = sorted({record.week_start for record in weekly_records})
    plan_week = _current_monday(observed)
    deadline_week = next_unregistered_week(
        (record.week_start for record in registrations if record.lottery == WEEKLY_LOTTERY),
        plan_week,
    )
    deadline = datetime.combine(deadline_week, time(20, 0), TAIPEI)
    remaining_seconds = int((deadline - observed).total_seconds())
    schedule_state, schedule_code, next_number, next_date = readiness_status(
        readiness_root, observed
    )

    labels = {
        LotteryType.BIG_LOTTO.value: "大樂透",
        LotteryType.DAILY_539.value: "今彩 539",
        LotteryType.POWER_LOTTO.value: "威力彩",
    }
    reasons: list[str] = []
    registration_due = 0 <= remaining_seconds <= 86_400
    if registration_due:
        reasons.append(
            f"今彩 539：尚未登記 {deadline_week.isoformat()} 週，"
            f"距期限 {_format_remaining(remaining_seconds)}"
        )
    for lottery, count in unsettled.items():
        if count:
            reasons.append(f"{labels[lottery]}：{count} 筆已開獎預測尚未結算")
    if schedule_code == 1:
        reasons.append("大樂透：排程資料缺漏或已過期")
    elif schedule_code == 2:
        reasons.append("大樂透：排程狀態無法判斷")

    try:
        records_sha_after = hashlib.sha256(records_path.read_bytes()).hexdigest()
        database_sha_after = _file_sha256(database_path)
        readiness_sha_after = _readiness_fingerprint(readiness_root)
        _settled_after, settlement_sha_after = _settlement_results(settlement_root)
    except OSError as error:
        raise DueCheckError(
            f"a required source changed or became unreadable: {type(error).__name__}"
        ) from error
    source_sha = {
        "records": {"before": records_sha_before, "after": records_sha_after},
        "draw_database": {"before": database_sha_before, "after": database_sha_after},
        "big_lotto_schedule": {"before": readiness_sha_before, "after": readiness_sha_after},
        "settlement_outputs": {"before": settlement_sha_before, "after": settlement_sha_after},
    }
    if any(item["before"] != item["after"] for item in source_sha.values()):
        raise DueCheckError("a source changed while the read-only check was running")

    exit_code = 1 if reasons else 0
    if schedule_code == 2:
        exit_code = 2
    commands = _commands(main_root, output_root, deadline_week)
    report: dict[str, object] = {
        "exit_code": exit_code,
        "reasons": reasons,
        "observed_at_taipei": observed.isoformat(timespec="seconds"),
        "lotteries": {
            lottery: {
                "weekly_registration": lottery == WEEKLY_LOTTERY,
                "registered_weeks": (
                    [week.isoformat() for week in registered_weeks]
                    if lottery == WEEKLY_LOTTERY
                    else []
                ),
                "next_deadline_taipei": (
                    deadline.isoformat(timespec="minutes") if lottery == WEEKLY_LOTTERY else None
                ),
                "next_registration_week": (
                    deadline_week.isoformat() if lottery == WEEKLY_LOTTERY else None
                ),
                "remaining_seconds": remaining_seconds if lottery == WEEKLY_LOTTERY else None,
                "remaining": _format_remaining(remaining_seconds)
                if lottery == WEEKLY_LOTTERY
                else None,
                "drawn_unsettled_count": unsettled[lottery],
                "last_local_draw_date": inventory.dates[lottery].isoformat(),
            }
            for lottery in LOTTERIES
        },
        "big_lotto_schedule": {
            "status": schedule_state,
            "next_draw_number": next_number,
            "next_draw_date": next_date,
        },
        "source_sha256": source_sha,
        "commands": commands,
    }
    return cast(dict[str, object], _json_roundtrip(report))


def format_text(report: Mapping[str, object]) -> str:
    lotteries = cast(Mapping[str, object], report["lotteries"])
    labels = {
        LotteryType.BIG_LOTTO.value: "大樂透",
        LotteryType.DAILY_539.value: "今彩 539",
        LotteryType.POWER_LOTTO.value: "威力彩",
    }
    lines = [f"每週預測到期檢查：{report['observed_at_taipei']}（台北時間）"]
    for lottery in LOTTERIES:
        entry = cast(Mapping[str, object], lotteries[lottery])
        if lottery == WEEKLY_LOTTERY:
            weeks = ", ".join(cast(list[str], entry["registered_weeks"])) or "無"
            lines.append(
                f"{labels[lottery]}：下一次期限 {entry['next_deadline_taipei']}；"
                f"剩餘 {entry['remaining']}；待登記週 {entry['next_registration_week']}；"
                f"已登記週 {weeks}；"
                f"已開獎未結算 {entry['drawn_unsettled_count']} 筆；"
                f"本機最後開獎日期 {entry['last_local_draw_date']}"
            )
        else:
            registration = "沒有每週登記"
            extra = ""
            if lottery == LotteryType.BIG_LOTTO.value:
                schedule = cast(Mapping[str, object], report["big_lotto_schedule"])
                next_draw = schedule["next_draw_number"]
                next_date = schedule["next_draw_date"]
                extra = (
                    f"；排程 {schedule['status']}；下一期 "
                    f"{next_draw or '無法確認'}（{next_date or '日期未知'}）"
                )
            lines.append(
                f"{labels[lottery]}：{registration}{extra}；"
                f"已開獎未結算 {entry['drawn_unsettled_count']} 筆；"
                f"本機最後開獎日期 {entry['last_local_draw_date']}"
            )
    commands = cast(Mapping[str, str], report["commands"])
    lines.extend(
        (
            "預覽指令（唯讀，可整段複製）：",
            commands["preview"],
            "登記指令（僅由 Owner 執行；本檢查不會執行）：",
            commands["write_owner_only"],
            f"退出碼：{report['exit_code']}",
        )
    )
    reasons = cast(list[str], report["reasons"])
    lines.append("需處理：" + "；".join(reasons) if reasons else "狀態：正常")
    source_sha = cast(Mapping[str, Mapping[str, str]], report["source_sha256"])
    for name, values in source_sha.items():
        lines.append(f"SHA-256 {name}：{values['after']}（前後相同）")
    return "\n".join(lines)


def progress_summary(report: Mapping[str, object], *, now: datetime) -> dict[str, object]:
    """Return the compact forecast status shared by progress and planning tools."""
    from tools.msa_fetch_official_draws import LOTTERY_RULES

    observed = now.astimezone(TAIPEI)
    source_lotteries = cast(Mapping[str, Mapping[str, object]], report["lotteries"])
    big_lotto_schedule = cast(Mapping[str, object], report["big_lotto_schedule"])
    labels = {
        LotteryType.BIG_LOTTO.value: "大樂透",
        LotteryType.DAILY_539.value: "今彩 539",
        LotteryType.POWER_LOTTO.value: "威力彩",
    }
    rows: list[dict[str, object]] = []
    for lottery in LOTTERIES:
        entry = source_lotteries[lottery]
        deadline_text = entry["next_deadline_taipei"]
        remaining_seconds = entry["remaining_seconds"]
        remaining_text = entry["remaining"]
        registration_status = "每週登記" if entry["weekly_registration"] else "沒有登記，無法驗證"
        if lottery == LotteryType.BIG_LOTTO.value:
            next_date = big_lotto_schedule["next_draw_date"]
            deadline_text = None
            remaining_seconds = None
            if big_lotto_schedule["status"] == "齊全" and isinstance(next_date, str):
                big_deadline = datetime.combine(
                    date.fromisoformat(next_date), time(20, 0), TAIPEI
                )
                deadline_text = big_deadline.isoformat(timespec="minutes")
                remaining_seconds = int((big_deadline - observed).total_seconds())
                remaining_text = _format_remaining(remaining_seconds)
            registration_status = f"大樂透排程：{big_lotto_schedule['status']}"
        last_date = date.fromisoformat(cast(str, entry["last_local_draw_date"]))
        elapsed_days = max(0, (observed.date() - last_date).days)
        if observed.hour < 21:
            elapsed_days = max(0, elapsed_days - 1)
        lag = sum(
            1
            for offset in range(1, elapsed_days + 1)
            if (last_date + timedelta(days=offset)).weekday()
            in LOTTERY_RULES[LotteryType(lottery)].draw_weekdays
        )
        unsettled = cast(int, entry["drawn_unsettled_count"])
        registered = cast(bool, entry["weekly_registration"])
        needs_action = unsettled > 0 or (
            isinstance(remaining_seconds, int) and remaining_seconds < 72 * 3600
        )
        rows.append(
            {
                "lottery": lottery,
                "label": labels[lottery],
                "next_deadline_taipei": deadline_text,
                "remaining_seconds": remaining_seconds,
                "remaining": remaining_text,
                "unsettled_count": unsettled,
                "draws_behind": lag,
                "registration_status": registration_status,
                "status": (
                    "沒有登記，無法驗證；需處理"
                    if lottery == LotteryType.POWER_LOTTO.value and unsettled > 0
                    else "沒有登記，無法驗證"
                    if lottery == LotteryType.POWER_LOTTO.value
                    else "需處理"
                    if lottery == LotteryType.BIG_LOTTO.value
                    and (needs_action or big_lotto_schedule["status"] != "齊全")
                    else "需處理"
                    if registered and needs_action
                    else "正常"
                ),
            }
        )
    return cast(
        dict[str, object],
        _json_roundtrip({"lotteries": rows, "commands": report["commands"]}),
    )


def collect_progress_summary(main_root: Path, *, now: datetime | None = None) -> dict[str, object]:
    """Read the same protected forecast sources used by the due-check CLI."""
    observed = now or datetime.now(TAIPEI)
    report = build_report(
        records_path=main_root / DEFAULT_RECORDS,
        database_path=main_root / DEFAULT_DATABASE,
        readiness_root=msa_forecast_readiness.DEFAULT_OPERATION_ROOT,
        settlement_root=main_root / DEFAULT_SETTLEMENT_ROOT,
        main_root=main_root,
        output_root=main_root / DEFAULT_OUTPUT_ROOT,
        now=observed,
    )
    return progress_summary(report, now=observed)


def main(argv: Sequence[str] | None = None, *, now: datetime | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--json", action="store_true", help="emit JSON instead of text")
    parser.add_argument("--records", type=Path, help="weekly forecast records JSONL")
    parser.add_argument("--database", type=Path, help="read-only local draw database")
    parser.add_argument("--readiness-root", type=Path, help="Big Lotto readiness directory")
    parser.add_argument("--settlement-root", type=Path, help="weekly-cycle settlement output root")
    args = parser.parse_args(argv)
    worktree_root = Path(__file__).resolve().parents[1]
    try:
        main_root = main_checkout_root(worktree_root)
        report = build_report(
            records_path=args.records or main_root / DEFAULT_RECORDS,
            database_path=args.database or main_root / DEFAULT_DATABASE,
            readiness_root=args.readiness_root or msa_forecast_readiness.DEFAULT_OPERATION_ROOT,
            settlement_root=args.settlement_root or main_root / DEFAULT_SETTLEMENT_ROOT,
            main_root=main_root,
            output_root=main_root / DEFAULT_OUTPUT_ROOT,
            now=now or datetime.now(TAIPEI),
        )
    except (DueCheckError, OSError, ValueError, sqlite3.Error) as error:
        if args.json:
            print(json.dumps({"exit_code": 2, "error": str(error)}, ensure_ascii=False))
        else:
            print(f"無法判斷：{error}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, ensure_ascii=False, sort_keys=True, allow_nan=False))
    else:
        print(format_text(report))
    return cast(int, report["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
