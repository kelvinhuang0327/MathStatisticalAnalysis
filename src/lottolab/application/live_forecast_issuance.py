"""Coordinate fail-closed, pre-draw live forecast issuance and local witnesses."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Protocol, cast
from zoneinfo import ZoneInfo

from lottolab.domain.draws import LotteryType
from lottolab.domain.prospective_observer import (
    ObservationTarget,
    OutcomePresenceAtPrediction,
)
from lottolab.domain.research_live_forecast import (
    LiveForecastInput,
    LiveForecastResult,
    canonical_json,
    object_json,
    utc_text,
)

_SHA256 = re.compile(r"[0-9a-f]{64}", flags=re.ASCII)
_GIT_OID = re.compile(r"[0-9a-f]{40}", flags=re.ASCII)
_WITNESS_LEVEL = "LOCAL_DB_SEALED_PRE_DRAW"


class PreDrawIssuanceRejected(ValueError):
    """The forecast is not eligible for an immutable pre-draw issuance."""


class OutcomePresenceProbe(Protocol):
    def probe(
        self,
        target: ObservationTarget,
        *,
        as_of: datetime,
    ) -> object: ...


class LiveForecastRepository(Protocol):
    def live_current_version(self, scope: tuple[str, str, str, str, str]) -> int: ...

    def find_live_request(
        self, request_id: str, request_sha256: str
    ) -> LiveForecastResult | None: ...

    def commit_live_forecast(
        self,
        forecast: LiveForecastInput,
        *,
        expected_current_version: int,
        current_eligible: Callable[[], bool],
        clock: Callable[[], datetime],
    ) -> LiveForecastResult: ...


@dataclass(frozen=True, slots=True)
class PreDrawIssuanceWitness:
    target_draw_number: str
    target_draw_date: str
    scheduled_at: str
    generation_started_at: str
    committed_at: str
    pre_draw_cutoff_verified: bool
    schedule_announcement_sha256: str
    causal_history_sha256: str
    canonical_tickets_sha256: str
    provenance_envelope_sha256: str
    version: int
    run_id: str
    witness_digest_sha256: str
    witness_level: str = _WITNESS_LEVEL

    def __post_init__(self) -> None:
        _require_text(self.target_draw_number, "target_draw_number")
        _parse_date(self.target_draw_date, "target_draw_date")
        scheduled = _parse_aware_datetime(self.scheduled_at, "scheduled_at")
        generation_started = _parse_utc_text(self.generation_started_at, "generation_started_at")
        committed = _parse_utc_text(self.committed_at, "committed_at")
        if self.pre_draw_cutoff_verified is not True:
            raise ValueError("pre_draw_cutoff_verified must be true")
        if generation_started >= scheduled or committed >= scheduled:
            raise ValueError("witness timestamps must precede scheduled_at")
        if generation_started > committed:
            raise ValueError("generation_started_at must not follow committed_at")
        for name in (
            "schedule_announcement_sha256",
            "causal_history_sha256",
            "canonical_tickets_sha256",
            "provenance_envelope_sha256",
            "witness_digest_sha256",
        ):
            _require_sha256(getattr(self, name), name)
        if type(self.version) is not int or self.version < 1:
            raise ValueError("version must be a positive integer")
        _require_text(self.run_id, "run_id")
        if self.witness_level != _WITNESS_LEVEL:
            raise ValueError("unsupported witness level")
        if recompute_witness_digest_sha256(self) != self.witness_digest_sha256:
            raise ValueError("witness digest mismatch")


@dataclass(frozen=True, slots=True)
class PreDrawIssuancePreview:
    target_draw_number: str
    target_draw_date: str
    scheduled_at: str
    generation_started_at: str
    pre_draw_cutoff_verified: bool
    outcome_presence_at_prediction: str
    schedule_announcement_sha256: str
    causal_history_sha256: str
    canonical_tickets_sha256: str
    canonical_ticket_count: int


@dataclass(frozen=True, slots=True)
class PreDrawIssuanceResult:
    commit: LiveForecastResult
    witness: PreDrawIssuanceWitness


@dataclass(frozen=True, slots=True)
class _ValidatedForecast:
    target: ObservationTarget
    scheduled_at: datetime
    scheduled_at_text: str
    generation_started_at: datetime
    generation_started_at_text: str
    generation_finished_at: datetime
    schedule_sha256: str
    causal_history_sha256: str
    canonical_tickets_sha256: str
    canonical_ticket_count: int


def _json_roundtrip(value: object) -> object:
    return json.loads(
        json.dumps(
            value,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
            allow_nan=False,
        )
    )


def _sha256_json(value: object) -> str:
    safe_value = _json_roundtrip(value)
    return hashlib.sha256(canonical_json(safe_value).encode("utf-8")).hexdigest()


def _witness_material(witness: PreDrawIssuanceWitness) -> dict[str, object]:
    return {
        "causal_history_sha256": witness.causal_history_sha256,
        "canonical_tickets_sha256": witness.canonical_tickets_sha256,
        "committed_at": witness.committed_at,
        "generation_started_at": witness.generation_started_at,
        "pre_draw_cutoff_verified": witness.pre_draw_cutoff_verified,
        "provenance_envelope_sha256": witness.provenance_envelope_sha256,
        "run_id": witness.run_id,
        "schedule_announcement_sha256": witness.schedule_announcement_sha256,
        "scheduled_at": witness.scheduled_at,
        "target_draw_date": witness.target_draw_date,
        "target_draw_number": witness.target_draw_number,
        "version": witness.version,
        "witness_level": witness.witness_level,
    }


def recompute_witness_digest_sha256(witness: PreDrawIssuanceWitness) -> str:
    """Recompute the witness digest using only its immutable public fields."""

    return _sha256_json(_witness_material(witness))


def _require_text(value: object, label: str) -> str:
    if type(value) is not str or not value.strip():
        raise ValueError(f"{label} must be non-empty text")
    return value


def _require_sha256(value: object, label: str) -> str:
    if type(value) is not str or _SHA256.fullmatch(value) is None:
        raise ValueError(f"{label} must be a lowercase SHA-256 digest")
    return value


def _parse_date(value: object, label: str) -> date:
    text = _require_text(value, label)
    try:
        parsed = date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"{label} must be an ISO date") from exc
    if parsed.isoformat() != text:
        raise ValueError(f"{label} must be a canonical ISO date")
    return parsed


def _parse_aware_datetime(value: object, label: str) -> datetime:
    text = _require_text(value, label)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{label} must be an ISO timestamp") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{label} must include a timezone")
    return parsed


def _parse_utc_text(value: object, label: str) -> datetime:
    text = _require_text(value, label)
    if not text.endswith("Z"):
        raise ValueError(f"{label} must use canonical UTC text")
    try:
        parsed = datetime.fromisoformat(f"{text[:-1]}+00:00")
        if utc_text(parsed) != text:
            raise ValueError(f"{label} must use canonical UTC text")
    except ValueError as exc:
        raise ValueError(f"{label} must use canonical UTC text") from exc
    return parsed


def _mapping(value: object, label: str) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    return cast(Mapping[str, object], value)


def _canonical_ticket_rows(payload_bytes: bytes) -> list[dict[str, object]]:
    try:
        payload: object = json.loads(payload_bytes)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("forecast payload must be JSON") from exc
    payload_map = _mapping(payload, "forecast payload")
    buckets_value = payload_map.get("buckets")
    if not isinstance(buckets_value, list):
        raise ValueError("forecast payload must contain canonical ticket buckets")
    buckets = cast(list[object], buckets_value)
    seen_k: set[int] = set()
    ticket_rows: list[dict[str, object]] = []
    for bucket_value in buckets:
        bucket = _mapping(bucket_value, "ticket bucket")
        native_k = bucket.get("native_k")
        if type(native_k) is not int or native_k < 1 or native_k in seen_k:
            raise ValueError("ticket bucket native_k values must be unique positive integers")
        seen_k.add(native_k)
        tickets_value = bucket.get("tickets")
        if not isinstance(tickets_value, list):
            raise ValueError("ticket bucket tickets must be an array")
        tickets = cast(list[object], tickets_value)
        for position, ticket_value in enumerate(tickets, start=1):
            if not isinstance(ticket_value, list):
                raise ValueError("each canonical ticket must be an array")
            numbers = cast(list[object], ticket_value)
            if (
                len(numbers) != 6
                or any(type(number) is not int or number < 1 or number > 49 for number in numbers)
                or len(set(numbers)) != 6
            ):
                raise ValueError("each canonical Big Lotto ticket must contain six unique numbers")
            canonical_numbers = sorted(cast(list[int], numbers))
            ticket_rows.append(
                {
                    "native_k": native_k,
                    "position": position,
                    "main_numbers": canonical_numbers,
                }
            )
    ticket_rows.sort(key=lambda item: (cast(int, item["native_k"]), cast(int, item["position"])))
    if not ticket_rows:
        raise ValueError("at least one canonical ticket is required for issuance")
    return cast(list[dict[str, object]], _json_roundtrip(ticket_rows))


def _validate_forecast(forecast: LiveForecastInput) -> _ValidatedForecast:
    forecast.validate()
    target_data = forecast.target
    target_number = _require_text(target_data.get("target_draw_number"), "target_draw_number")
    target_date_text = _require_text(target_data.get("target_draw_date"), "target_draw_date")
    target_date = _parse_date(target_date_text, "target_draw_date")
    if target_data.get("lottery_type") != LotteryType.BIG_LOTTO.value:
        raise ValueError("pre-draw issuance currently requires BIG_LOTTO")
    target = ObservationTarget(LotteryType.BIG_LOTTO, target_number, target_date)
    scheduled_text = _require_text(target_data.get("scheduled_at"), "scheduled_at")
    scheduled_at = _parse_aware_datetime(scheduled_text, "scheduled_at")
    target_zone = _require_text(target_data.get("timezone"), "timezone")
    if scheduled_at.astimezone(ZoneInfo(target_zone)).date() != target_date:
        raise ValueError("scheduled_at local date must match target_draw_date")
    schedule_sha256 = _require_sha256(
        target_data.get("schedule_authority_sha256"), "schedule_authority_sha256"
    )
    history_sha256 = _require_sha256(
        target_data.get("causal_history_sha256"), "causal_history_sha256"
    )

    original = forecast.original
    generation_started_text = _require_text(
        original.get("generation_started_at"), "generation_started_at"
    )
    generation_finished_text = _require_text(
        original.get("generation_finished_at"), "generation_finished_at"
    )
    generation_started = _parse_utc_text(generation_started_text, "generation_started_at")
    generation_finished = _parse_utc_text(generation_finished_text, "generation_finished_at")
    if generation_finished < generation_started:
        raise ValueError("generation_finished_at must not precede generation_started_at")
    if generation_finished >= scheduled_at:
        raise PreDrawIssuanceRejected("generation completed at or after scheduled_at")

    history = object_json(cast(str, original["history_snapshot_json"]))
    if (
        history.get("sha256") != history_sha256
        or not isinstance(history.get("draws"), list)
        or len(cast(list[object], history["draws"])) != target_data.get("history_draw_count")
    ):
        raise ValueError("causal history snapshot is incomplete or mismatched")
    source = object_json(cast(str, original["source_execution_json"]))
    for key in ("repository", "commit", "tree", "loaded_code_sha256"):
        _require_text(source.get(key), f"source_execution.{key}")
    if _GIT_OID.fullmatch(cast(str, source["commit"])) is None or _GIT_OID.fullmatch(
        cast(str, source["tree"])
    ) is None:
        raise ValueError("source execution requires full Git commit and tree identities")
    _require_sha256(source["loaded_code_sha256"], "source_execution.loaded_code_sha256")

    producer = object_json(cast(str, original["producer_json"]))
    dependencies = producer.get("dependencies")
    if not isinstance(dependencies, list) or not cast(list[object], dependencies):
        raise ValueError("producer execution fingerprint requires dependencies")
    ticket_rows = _canonical_ticket_rows(forecast.payload_bytes)
    return _ValidatedForecast(
        target=target,
        scheduled_at=scheduled_at,
        scheduled_at_text=scheduled_text,
        generation_started_at=generation_started,
        generation_started_at_text=generation_started_text,
        generation_finished_at=generation_finished,
        schedule_sha256=schedule_sha256,
        causal_history_sha256=history_sha256,
        canonical_tickets_sha256=_sha256_json(ticket_rows),
        canonical_ticket_count=len(ticket_rows),
    )


def _validate_preflight(
    forecast: LiveForecastInput,
    presence_probe: OutcomePresenceProbe,
    clock: Callable[[], datetime],
) -> tuple[_ValidatedForecast, datetime]:
    validated = _validate_forecast(forecast)
    now = clock()
    utc_text(now)
    if now >= validated.scheduled_at:
        raise PreDrawIssuanceRejected("issuance time is at or after scheduled_at")
    if validated.generation_finished_at > now:
        raise PreDrawIssuanceRejected("forecast generation has not finished by issuance time")
    attestation = presence_probe.probe(validated.target, as_of=now)
    presence = getattr(attestation, "presence", None)
    attested_target = getattr(attestation, "target", None)
    if attested_target != validated.target:
        raise PreDrawIssuanceRejected("outcome presence attestation target mismatch")
    if presence is not OutcomePresenceAtPrediction.ABSENT:
        raise PreDrawIssuanceRejected("target outcome is present or absence is unverified")
    return validated, now


def preflight_live_forecast_issuance(
    forecast: LiveForecastInput,
    *,
    presence_probe: OutcomePresenceProbe,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> PreDrawIssuancePreview:
    """Validate a prospective issue without initializing or writing a research DB."""

    validated, _ = _validate_preflight(forecast, presence_probe, clock)
    return PreDrawIssuancePreview(
        target_draw_number=validated.target.draw_number,
        target_draw_date=validated.target.draw_date.isoformat(),
        scheduled_at=validated.scheduled_at_text,
        generation_started_at=validated.generation_started_at_text,
        pre_draw_cutoff_verified=True,
        outcome_presence_at_prediction=OutcomePresenceAtPrediction.ABSENT.value,
        schedule_announcement_sha256=validated.schedule_sha256,
        causal_history_sha256=validated.causal_history_sha256,
        canonical_tickets_sha256=validated.canonical_tickets_sha256,
        canonical_ticket_count=validated.canonical_ticket_count,
    )


def issue_live_forecast_pre_draw(
    forecast: LiveForecastInput,
    *,
    repository: LiveForecastRepository,
    presence_probe: OutcomePresenceProbe,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> PreDrawIssuanceResult:
    """Commit one immutable v6 forecast and return its locally sealed witness."""

    validated, _ = _validate_preflight(forecast, presence_probe, clock)
    existing = repository.find_live_request(forecast.request_id, forecast.request_sha256)
    if existing is not None:
        raise PreDrawIssuanceRejected(
            "forecast request is already committed; reuse the originally issued witness"
        )
    expected_version = repository.live_current_version(forecast.scope)
    committed_at: datetime | None = None

    def repository_clock() -> datetime:
        nonlocal committed_at
        value = clock()
        utc_text(value)
        if committed_at is None:
            committed_at = value
        return value

    def current_eligible() -> bool:
        current = clock()
        utc_text(current)
        if current >= validated.scheduled_at:
            raise PreDrawIssuanceRejected("issuance crossed scheduled_at before transaction commit")
        attestation = presence_probe.probe(validated.target, as_of=current)
        if (
            getattr(attestation, "target", None) != validated.target
            or getattr(attestation, "presence", None) is not OutcomePresenceAtPrediction.ABSENT
        ):
            raise PreDrawIssuanceRejected("target outcome became present or absence was unverified")
        return True

    result = repository.commit_live_forecast(
        forecast,
        expected_current_version=expected_version,
        current_eligible=current_eligible,
        clock=repository_clock,
    )
    if result.idempotent or committed_at is None:
        raise PreDrawIssuanceRejected("repository did not create a new immutable version")
    committed_text = utc_text(committed_at)
    if committed_at >= validated.scheduled_at:
        raise PreDrawIssuanceRejected("committed_at is at or after scheduled_at")
    witness_fields: dict[str, object] = {
        "target_draw_number": validated.target.draw_number,
        "target_draw_date": validated.target.draw_date.isoformat(),
        "scheduled_at": validated.scheduled_at_text,
        "generation_started_at": validated.generation_started_at_text,
        "committed_at": committed_text,
        "pre_draw_cutoff_verified": True,
        "schedule_announcement_sha256": validated.schedule_sha256,
        "causal_history_sha256": validated.causal_history_sha256,
        "canonical_tickets_sha256": validated.canonical_tickets_sha256,
        "provenance_envelope_sha256": result.provenance_envelope_sha256,
        "version": result.version,
        "run_id": result.run_id,
        "witness_level": _WITNESS_LEVEL,
    }
    witness_digest = _sha256_json(witness_fields)
    witness = PreDrawIssuanceWitness(
        **cast(dict[str, object], witness_fields),
        witness_digest_sha256=witness_digest,
    )
    return PreDrawIssuanceResult(commit=result, witness=witness)


__all__ = [
    "LiveForecastRepository",
    "OutcomePresenceProbe",
    "PreDrawIssuancePreview",
    "PreDrawIssuanceRejected",
    "PreDrawIssuanceResult",
    "PreDrawIssuanceWitness",
    "issue_live_forecast_pre_draw",
    "preflight_live_forecast_issuance",
    "recompute_witness_digest_sha256",
]
