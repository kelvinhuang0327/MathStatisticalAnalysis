"""Read-only check that the next B649 forecast is complete before its draw."""

# ruff: noqa: RUF001 -- Traditional Chinese CLI output uses full-width punctuation.

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, cast

DEFAULT_OPERATION_ROOT = Path(
    "/Users/kelvin/VibeCoding-WorkSpace/.task-data/"
    "B649_OPERATIONAL_PREDICTION_LOOP_R1"
)
EXPECTED_STREAM_IDS = (
    "b649_new_horizon_minimax_disagreement_r1",
    "biglotto_social_wisdom_anti_popularity",
    "biglotto_deviation_2bet",
    "legacy_biglotto__graph_predictor__cd70713a5709",
    "legacy_biglotto__pure_cold_predict__9e89f2b41add",
    "legacy_biglotto__hpsb_optimizer__cf5cd7d971e8",
    "legacy_biglotto__test_asm__d39a233a4c75",
    "legacy_biglotto__test_ces__78d17c530ab8",
    "legacy_biglotto__test_ecp__c9d5ac6decdd",
    "legacy_biglotto__test_mwsc__ba37643d6a3b",
    "legacy_biglotto__test_tme__f3bb5106dfe3",
)
CONSENSUS_METHOD = "B649_11_STREAM_EQUAL_WEIGHT_NUMBER_CONSENSUS"
PORTFOLIO_METHOD = "B649_SEALED_GEOMETRY_PORTFOLIO"
DRAW_DIRECTORY_PATTERN = re.compile(r"^\d{9}$")


@dataclass(frozen=True, slots=True)
class DrawTarget:
    draw_number: str
    draw_date: str
    scheduled_at: datetime


@dataclass(frozen=True, slots=True)
class PredictionRecord:
    source: str
    stream_directory: str
    strategy_id: str
    draw_number: str
    draw_date: str
    lottery_type: str
    temporal_class: str
    availability: str
    created_at: datetime | None
    scheduled_at: datetime | None
    has_tickets: bool


@dataclass(frozen=True, slots=True)
class ArtifactEvidence:
    present: bool
    complete: bool
    unjudgeable: bool
    detail: str
    modified_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class LastError:
    occurred_at: str
    message: str


@dataclass(frozen=True, slots=True)
class ReadinessSnapshot:
    now: datetime
    root_exists: bool
    health_error: str | None
    target: DrawTarget | None
    health_status: str
    health_finished_at: datetime | None
    stale_after_seconds: int
    consecutive_failures: int
    last_success_at: str | None
    announcement_status: str
    announcement_diagnostics: tuple[str, ...]
    predictions_directory_exists: bool
    prediction_records: tuple[PredictionRecord, ...]
    prediction_errors: tuple[str, ...]
    foreign_files: tuple[str, ...]
    consensus: ArtifactEvidence
    portfolio: ArtifactEvidence
    free_bytes: int | None
    missed_draw_ids: tuple[str, ...]
    last_error: LastError | None


@dataclass(frozen=True, slots=True)
class ReadinessResult:
    exit_code: int
    conclusion: str
    ready_streams: tuple[str, ...]
    missing_streams: tuple[str, ...]
    foreign_files: tuple[str, ...]
    stale: bool
    health_status: str
    health_finished_at: datetime | None
    consecutive_failures: int
    last_success_at: str | None
    announcement_status: str
    schedule_failure_category: str
    consensus_complete: bool
    portfolio_complete: bool
    missed_draw_ids: tuple[str, ...]
    free_bytes: int | None
    last_error: LastError | None
    reasons: tuple[str, ...]


def parse_instant(value: object) -> datetime | None:
    """Parse an ISO timestamp only when it includes an explicit timezone."""

    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC)


def _mapping(value: object) -> Mapping[str, object] | None:
    return cast(Mapping[str, object], value) if isinstance(value, Mapping) else None


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _read_object(path: Path) -> tuple[Mapping[str, object] | None, str | None]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return None, f"{path.name}: {type(exc).__name__}"
    value = _mapping(raw)
    if value is None:
        return None, f"{path.name}: JSON 根節點不是物件"
    return value, None


def _load_target(health: Mapping[str, object]) -> tuple[DrawTarget | None, str | None]:
    raw_target = _mapping(health.get("current_target"))
    if raw_target is None:
        raw_target = _mapping(health.get("next_target"))
    if raw_target is None:
        return None, "health.json 沒有可辨識的下一期目標"
    draw_number = _text(raw_target.get("draw_number"))
    draw_date = _text(raw_target.get("draw_date"))
    scheduled_at = parse_instant(raw_target.get("scheduled_at"))
    try:
        parsed_date = date.fromisoformat(draw_date)
    except ValueError:
        parsed_date = None
    if (
        not re.fullmatch(r"\d{9}", draw_number)
        or parsed_date is None
        or parsed_date.isoformat() != draw_date
        or raw_target.get("lottery_type") != "BIG_LOTTO"
        or scheduled_at is None
    ):
        return None, "health.json 的目標期號、日期或開獎時間缺漏／格式錯誤"
    return DrawTarget(draw_number, draw_date, scheduled_at), None


def _load_prediction_records(
    operation_root: Path, target: DrawTarget
) -> tuple[bool, tuple[PredictionRecord, ...], tuple[str, ...], tuple[str, ...]]:
    draw_root = operation_root / "predictions" / target.draw_number
    if not draw_root.is_dir():
        return False, (), (), ()
    records: list[PredictionRecord] = []
    errors: list[str] = []
    foreign: set[str] = set()
    try:
        for child in draw_root.iterdir():
            if (child.is_dir() and child.name not in EXPECTED_STREAM_IDS) or (
                child.is_file() and child.suffix.lower() == ".json"
            ):
                foreign.add(child.name)
        files = sorted(draw_root.rglob("*.json"))
    except OSError as exc:
        return True, (), (f"無法列出預測檔：{type(exc).__name__}",), ()

    for path in files:
        relative = path.relative_to(draw_root)
        stream_directory = relative.parts[0] if relative.parts else ""
        raw, error = _read_object(path)
        if error is not None or raw is None:
            errors.append(f"{relative}: {error or 'JSON 無法讀取'}")
            continue
        created_at = parse_instant(raw.get("prediction_created_at"))
        scheduled_at = parse_instant(raw.get("scheduled_at"))
        if created_at is None or scheduled_at is None:
            errors.append(f"{relative}: prediction_created_at 或 scheduled_at 缺漏／格式錯誤")
        strategy_id = _text(raw.get("strategy_id"))
        if stream_directory not in EXPECTED_STREAM_IDS or strategy_id not in EXPECTED_STREAM_IDS:
            foreign.add(strategy_id or stream_directory or str(relative))
        tickets = raw.get("tickets")
        records.append(
            PredictionRecord(
                source=str(relative),
                stream_directory=stream_directory,
                strategy_id=strategy_id,
                draw_number=_text(raw.get("draw_number")),
                draw_date=_text(raw.get("draw_date")),
                lottery_type=_text(raw.get("lottery_type")),
                temporal_class=_text(raw.get("prediction_temporal_class")),
                availability=_text(raw.get("availability")) or "AVAILABLE",
                created_at=created_at,
                scheduled_at=scheduled_at,
                has_tickets=isinstance(tickets, list)
                and bool(cast(list[object], tickets)),
            )
        )
    return True, tuple(records), tuple(errors), tuple(sorted(foreign))


def _target_matches(payload: Mapping[str, object], target: DrawTarget) -> bool | None:
    actual = _mapping(payload.get("target_draw"))
    if actual is None:
        return None
    draw_number = _text(actual.get("draw_number"))
    draw_date = _text(actual.get("draw_date"))
    if not draw_number or not draw_date:
        return None
    return draw_number == target.draw_number and draw_date == target.draw_date


def _load_consensus(operation_root: Path, target: DrawTarget) -> ArtifactEvidence:
    path = (
        operation_root
        / "forecasts"
        / target.draw_number
        / CONSENSUS_METHOD
        / "1.0.0"
        / "final_forecast_payload.json"
    )
    if not path.is_file():
        return ArtifactEvidence(False, False, False, "共識檔不存在")
    payload, error = _read_object(path)
    if error is not None or payload is None:
        return ArtifactEvidence(True, False, True, error or "共識檔格式錯誤")
    created_at = parse_instant(payload.get("created_at"))
    scheduled_at = parse_instant(payload.get("scheduled_at"))
    matches = _target_matches(payload, target)
    if created_at is None or scheduled_at is None or matches is None:
        return ArtifactEvidence(True, False, True, "共識檔缺少可驗證的期號或時間")
    complete = (
        matches
        and scheduled_at == target.scheduled_at
        and created_at < target.scheduled_at
        and payload.get("target_result_used") is False
        and payload.get("pre_outcome_temporal_integrity") == "PASS"
    )
    detail = "共識檔通過" if complete else "共識檔未通過期號／前瞻時間檢查"
    return ArtifactEvidence(True, complete, False, detail)


def _load_portfolio(operation_root: Path, target: DrawTarget) -> ArtifactEvidence:
    path = (
        operation_root
        / "forecasts"
        / target.draw_number
        / PORTFOLIO_METHOD
        / "5.0.0"
        / "final_portfolio_payload.json"
    )
    if not path.is_file():
        return ArtifactEvidence(False, False, False, "票組檔不存在")
    payload, error = _read_object(path)
    if error is not None or payload is None:
        return ArtifactEvidence(True, False, True, error or "票組檔格式錯誤")
    scheduled_at = parse_instant(payload.get("scheduled_at"))
    matches = _target_matches(payload, target)
    try:
        modified_at = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
    except OSError as exc:
        return ArtifactEvidence(True, False, True, f"票組檔時間無法讀取：{type(exc).__name__}")
    if scheduled_at is None or matches is None:
        return ArtifactEvidence(True, False, True, "票組檔缺少可驗證的期號或開獎時間", modified_at)
    complete = (
        matches
        and scheduled_at == target.scheduled_at
        and modified_at < target.scheduled_at
        and payload.get("portfolio_status") == "COMPLETE"
        and payload.get("k5_status") == "COMPLETE"
        and payload.get("k10_status") == "COMPLETE"
        and payload.get("k20_status") == "COMPLETE"
        and payload.get("target_result_used") is False
        and payload.get("outcome_used") == "NO"
    )
    return ArtifactEvidence(
        True,
        complete,
        False,
        "票組狀態完成（建檔時間以檔案修改時間佐證）"
        if complete
        else "票組狀態／檔案時間未通過檢查",
        modified_at,
    )


def _find_missed_draw_ids(operation_root: Path) -> tuple[str, ...]:
    prediction_root = operation_root / "predictions"
    if not prediction_root.is_dir():
        return ()
    found: dict[str, set[int]] = {}
    try:
        for child in prediction_root.iterdir():
            if child.is_dir() and DRAW_DIRECTORY_PATTERN.fullmatch(child.name):
                found.setdefault(child.name[:6], set()).add(int(child.name[6:]))
    except OSError:
        return ()
    missing: list[str] = []
    for prefix, suffixes in found.items():
        if len(suffixes) < 2:
            continue
        present = set(suffixes)
        missing.extend(
            f"{prefix}{suffix:03d}"
            for suffix in range(min(suffixes), max(suffixes) + 1)
            if suffix not in present
        )
    return tuple(sorted(missing))


def collect_snapshot(operation_root: Path, now: datetime) -> ReadinessSnapshot:
    """Read the minimum runtime evidence needed by the pure readiness check."""

    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    now = now.astimezone(UTC)
    if not operation_root.is_dir():
        empty = ArtifactEvidence(False, False, False, "資料夾不存在")
        return ReadinessSnapshot(
            now=now,
            root_exists=False,
            health_error="正式預測資料夾不存在",
            target=None,
            health_status="UNKNOWN",
            health_finished_at=None,
            stale_after_seconds=900,
            consecutive_failures=0,
            last_success_at=None,
            announcement_status="UNKNOWN",
            announcement_diagnostics=(),
            predictions_directory_exists=False,
            prediction_records=(),
            prediction_errors=(),
            foreign_files=(),
            consensus=empty,
            portfolio=empty,
            free_bytes=None,
            missed_draw_ids=(),
            last_error=None,
        )

    health, health_error = _read_object(operation_root / "scheduler" / "health.json")
    target: DrawTarget | None = None
    status = "UNKNOWN"
    finished_at: datetime | None = None
    stale_after = 900
    consecutive_failures = 0
    last_success_at: str | None = None
    announcement_status = "UNKNOWN"
    announcement_diagnostics: list[str] = []
    last_error: LastError | None = None
    if health is not None:
        target, target_error = _load_target(health)
        if target_error is not None:
            health_error = target_error
        status = _text(health.get("current_status")) or "UNKNOWN"
        finished_at = parse_instant(health.get("finished_at"))
        if finished_at is None:
            health_error = "health.json 的 finished_at 缺漏／格式錯誤"
        stale_value = health.get("stale_after_seconds")
        if isinstance(stale_value, int) and not isinstance(stale_value, bool) and stale_value > 0:
            stale_after = stale_value
        failures_value = health.get("consecutive_failures")
        if (
            isinstance(failures_value, int)
            and not isinstance(failures_value, bool)
            and failures_value >= 0
        ):
            consecutive_failures = failures_value
        else:
            health_error = "health.json 的連續錯誤次數格式錯誤"
        raw_last_success = health.get("last_success_at")
        last_success_at = raw_last_success if isinstance(raw_last_success, str) else None
        raw_error = health.get("error_message")
        if isinstance(raw_error, str) and raw_error:
            last_error = LastError(
                occurred_at=_text(health.get("finished_at")) or "時間未記錄",
                message=raw_error,
            )
        announcement = _mapping(health.get("announcement"))
        if announcement is not None:
            announcement_status = _text(announcement.get("status")) or "UNKNOWN"
        raw_warnings = health.get("warnings")
        if isinstance(raw_warnings, list):
            warnings = cast(list[object], raw_warnings)
            announcement_diagnostics.extend(item for item in warnings if isinstance(item, str))
        for key in ("error_message", "error_class"):
            value = health.get(key)
            if isinstance(value, str) and value:
                announcement_diagnostics.append(value)

    records: tuple[PredictionRecord, ...] = ()
    prediction_errors: tuple[str, ...] = ()
    foreign: tuple[str, ...] = ()
    prediction_dir_exists = False
    consensus = ArtifactEvidence(False, False, False, "目標期無法確認")
    portfolio = ArtifactEvidence(False, False, False, "目標期無法確認")
    if target is not None:
        prediction_dir_exists, records, prediction_errors, foreign = _load_prediction_records(
            operation_root, target
        )
        consensus = _load_consensus(operation_root, target)
        portfolio = _load_portfolio(operation_root, target)

    free_bytes: int | None = None
    with suppress(OSError):
        free_bytes = shutil.disk_usage(operation_root).free
    return ReadinessSnapshot(
        now=now,
        root_exists=True,
        health_error=health_error,
        target=target,
        health_status=status,
        health_finished_at=finished_at,
        stale_after_seconds=stale_after,
        consecutive_failures=consecutive_failures,
        last_success_at=last_success_at,
        announcement_status=announcement_status,
        announcement_diagnostics=tuple(announcement_diagnostics),
        predictions_directory_exists=prediction_dir_exists,
        prediction_records=records,
        prediction_errors=prediction_errors,
        foreign_files=foreign,
        consensus=consensus,
        portfolio=portfolio,
        free_bytes=free_bytes,
        missed_draw_ids=_find_missed_draw_ids(operation_root),
        last_error=last_error,
    )


def classify_schedule_failure(status: str, diagnostics: Sequence[str]) -> str:
    """Classify saved schedule errors without changing certificate validation."""

    if status != "SYNC_WARNING_DB_FALLBACK":
        return "無"
    text = " ".join(diagnostics).casefold()
    certificate_markers = (
        "fortinet",
        "certificate verify failed",
        "certificate verification failed",
        "sslcertverificationerror",
        "unknown ca",
        "issuer certificate",
        "certificate has changed",
    )
    if any(marker in text for marker in certificate_markers):
        return "憑證被換掉／簽發者異常"
    return "其他（本機記錄未保留憑證細節）"


def assess_readiness(snapshot: ReadinessSnapshot) -> ReadinessResult:
    """Purely judge the evidence supplied in a collected snapshot."""

    reasons: list[str] = []
    target = snapshot.target
    scheduler_failed = (
        snapshot.health_status == "ERROR"
        and snapshot.consecutive_failures > 0
        and snapshot.health_error
        in {None, "health.json 沒有可辨識的下一期目標"}
    )
    if snapshot.health_error is not None and not scheduler_failed:
        reasons.append(snapshot.health_error)
    if target is None:
        if scheduler_failed:
            reasons.append("排程錯誤時未提供下一期目標")
        else:
            reasons.append("無法辨識下一期目標")
    if target is not None and not snapshot.predictions_directory_exists:
        reasons.append("該期預測資料夾不存在")
    if scheduler_failed:
        reasons.append("排程狀態為 ERROR，需 Owner 處理")

    ready_streams: list[str] = []
    missing_streams: list[str] = []
    if target is not None:
        for expected in EXPECTED_STREAM_IDS:
            valid_records = [
                record
                for record in snapshot.prediction_records
                if record.strategy_id == expected
                and record.stream_directory == expected
                and record.draw_number == target.draw_number
                and record.draw_date == target.draw_date
                and record.lottery_type == "BIG_LOTTO"
                and record.temporal_class == "PRE_DRAW"
                and record.availability == "AVAILABLE"
                and record.created_at is not None
                and record.scheduled_at == target.scheduled_at
                and record.created_at < target.scheduled_at
                and record.has_tickets
            ]
            if len(valid_records) == 1:
                ready_streams.append(expected)
            else:
                missing_streams.append(expected)
        if snapshot.prediction_errors:
            reasons.extend(snapshot.prediction_errors)

    if snapshot.foreign_files:
        reasons.append("預測資料夾含有非 11 個串流的檔案")
    if (
        not snapshot.consensus.present
        or snapshot.consensus.unjudgeable
        or not snapshot.consensus.complete
    ):
        reasons.append(snapshot.consensus.detail)
    if (
        not snapshot.portfolio.present
        or snapshot.portfolio.unjudgeable
        or not snapshot.portfolio.complete
    ):
        reasons.append(snapshot.portfolio.detail)
    if target is not None and snapshot.now >= target.scheduled_at:
        reasons.append("開獎時間已到，不能確認為開獎前預測")

    stale = False
    if snapshot.health_finished_at is not None:
        age = (snapshot.now - snapshot.health_finished_at).total_seconds()
        stale = age > snapshot.stale_after_seconds
    unjudgeable = (
        not snapshot.root_exists
        or (snapshot.health_error is not None and not scheduler_failed)
        or (target is None and not scheduler_failed)
        or (target is not None and not snapshot.predictions_directory_exists)
        or bool(snapshot.prediction_errors)
        or snapshot.consensus.unjudgeable
        or snapshot.portfolio.unjudgeable
    )
    complete = (
        target is not None
        and not missing_streams
        and not snapshot.foreign_files
        and snapshot.consensus.complete
        and snapshot.portfolio.complete
        and snapshot.now < target.scheduled_at
        and not scheduler_failed
    )
    if unjudgeable:
        exit_code = 2
        result_word = "無法判斷"
    elif complete:
        exit_code = 0
        result_word = "預測齊全"
    else:
        exit_code = 1
        result_word = "預測缺漏，需處理"

    if target is None:
        conclusion = f"下一期無法確認：{result_word}"
    else:
        conclusion = f"下一期 {target.draw_number}（{target.draw_date[5:]}）{result_word}"
    return ReadinessResult(
        exit_code=exit_code,
        conclusion=conclusion,
        ready_streams=tuple(ready_streams),
        missing_streams=tuple(missing_streams),
        foreign_files=snapshot.foreign_files,
        stale=stale,
        health_status=snapshot.health_status,
        health_finished_at=snapshot.health_finished_at,
        consecutive_failures=snapshot.consecutive_failures,
        last_success_at=snapshot.last_success_at,
        announcement_status=snapshot.announcement_status,
        schedule_failure_category=classify_schedule_failure(
            snapshot.announcement_status, snapshot.announcement_diagnostics
        ),
        consensus_complete=snapshot.consensus.complete,
        portfolio_complete=snapshot.portfolio.complete,
        missed_draw_ids=snapshot.missed_draw_ids,
        free_bytes=snapshot.free_bytes,
        last_error=snapshot.last_error,
        reasons=tuple(dict.fromkeys(reasons)),
    )


def _show_time(value: datetime | None) -> str:
    return value.isoformat(timespec="seconds").replace("+00:00", "Z") if value else "未記錄"


def format_text(result: ReadinessResult) -> str:
    """Format the compact Traditional Chinese console report (at most 10 lines)."""

    missing = "、".join(result.missing_streams) if result.missing_streams else "無"
    foreign = "、".join(result.foreign_files[:3]) if result.foreign_files else "無"
    if len(result.foreign_files) > 3:
        foreign += f"，另 {len(result.foreign_files) - 3} 個"
    stale_label = "；health 過期（只提示）" if result.stale else ""
    last_error = "無"
    if result.last_error is not None:
        message = result.last_error.message.replace("\n", " ")[:110]
        last_error = f"{result.last_error.occurred_at} {message}"
    missed = "、".join(result.missed_draw_ids) if result.missed_draw_ids else "無"
    if result.free_bytes is None:
        space = "無法讀取"
    else:
        gib = result.free_bytes / (1024**3)
        space = f"{gib:.2f} GiB" + ("（低於 2 GiB）" if gib < 2 else "")
    schedule = result.announcement_status
    if result.schedule_failure_category != "無":
        schedule += f"；原因分類：{result.schedule_failure_category}"
    lines = [
        result.conclusion + stale_label,
        f"個別預測：{len(result.ready_streams)}/11；缺少串流：{missing}",
        f"外來檔案：{foreign}",
        "共識："
        + ("完成" if result.consensus_complete else "待處理")
        + "；5／10／20 組票："
        + (
            "完成（檔案修改時間佐證）"
            if result.portfolio_complete
            else "待處理（時間僅以檔案修改時間佐證）"
        ),
        f"排程狀態：{result.health_status}；連續錯誤：{result.consecutive_failures} 次",
        f"上次成功：{result.last_success_at or '未記錄'}",
        f"最後錯誤：{last_error}",
        f"曾漏期：{missed}",
        f"可用空間：{space}",
        f"官方期程：{schedule}",
    ]
    return "\n".join(lines)


def format_json(result: ReadinessResult) -> str:
    """Return a stable single-line JSON result for scripts."""

    payload: dict[str, Any] = {
        "exit_code": result.exit_code,
        "conclusion": result.conclusion,
        "ready_stream_count": len(result.ready_streams),
        "missing_stream_ids": list(result.missing_streams),
        "foreign_files": list(result.foreign_files),
        "health_stale": result.stale,
        "health_status": result.health_status,
        "health_finished_at": _show_time(result.health_finished_at),
        "consecutive_failures": result.consecutive_failures,
        "last_success_at": result.last_success_at,
        "announcement_status": result.announcement_status,
        "schedule_failure_category": result.schedule_failure_category,
        "consensus_complete": result.consensus_complete,
        "portfolio_complete": result.portfolio_complete,
        "missed_draw_ids": list(result.missed_draw_ids),
        "free_bytes": result.free_bytes,
        "last_error": (
            {"occurred_at": result.last_error.occurred_at, "message": result.last_error.message}
            if result.last_error
            else None
        ),
        "reasons": list(result.reasons),
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--operation-root", type=Path, default=DEFAULT_OPERATION_ROOT)
    parser.add_argument("--json", action="store_true", help="輸出單行 JSON")
    args = parser.parse_args(argv)
    snapshot = collect_snapshot(args.operation_root, datetime.now(UTC))
    result = assess_readiness(snapshot)
    print(format_json(result) if args.json else format_text(result))
    return result.exit_code


if __name__ == "__main__":
    sys.exit(main())
