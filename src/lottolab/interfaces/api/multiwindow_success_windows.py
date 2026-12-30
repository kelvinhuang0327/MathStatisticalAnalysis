"""FastAPI adapter for the count-independent T539/P638 success-window evidence."""

# pyright: reportUnusedFunction=false

from __future__ import annotations

import base64
import gzip
import zlib
from collections.abc import Callable
from contextlib import suppress
from decimal import (
    MAX_EMAX,
    MAX_PREC,
    MIN_EMIN,
    Context,
    Decimal,
    Inexact,
    localcontext,
)
from functools import cache
from pathlib import Path as FilePath
from tempfile import NamedTemporaryFile
from typing import Annotated

from fastapi import APIRouter, Path, Query
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from lottolab.application.holdout.promotion import load_selection_ends
from lottolab.application.multiwindow_success_windows import (
    ExactRational,
    MultiWindowAnalysis,
    MultiWindowSuccessQueryError,
    NullContract,
    StabilityDelta,
    TierCount,
    WindowDefinition,
    WindowResult,
    analyze_multiwindow_success_windows,
)
from lottolab.application.ports import MultiWindowSuccessSourceReaderFactory
from lottolab.infrastructure.persistence.multiwindow_success_windows_result_cache import (
    MultiWindowSuccessWindowsResultCache,
    multiwindow_success_windows_program_digest,
)
from lottolab.interfaces.api.draw_data import ApiErrorResponse, ApiValidationErrorResponse
from lottolab.interfaces.api.strategy_catalog import API_PREFIX

_FROZEN_RESPONSE = ConfigDict(frozen=True)
_PROJECT_ROOT = FilePath(__file__).resolve().parents[4]
_DEFAULT_RESULT_CACHE = MultiWindowSuccessWindowsResultCache(
    _PROJECT_ROOT / ".task-data" / "_scratch" / "multiwindow-success-windows-cache",
    program_digest=lambda: multiwindow_success_windows_program_digest(_PROJECT_ROOT),
)
CanonicalSignedInteger = Annotated[
    str,
    Field(pattern=r"^-?(?:0|[1-9][0-9]*)$"),
]
CanonicalPositiveInteger = Annotated[
    str,
    Field(pattern=r"^[1-9][0-9]*$"),
]
RunId = Annotated[str, Path(min_length=1, max_length=128)]


def _integer_text(value: int) -> str:
    """Write an exact integer of any length in decimal digits.

    Exact p-values over long windows pass Python's 4,300-digit int-to-str limit, and
    ``Decimal(value)`` takes time quadratic in the length. Joining halves does not.
    """

    def join(part: int, bits: int) -> Decimal:
        if bits <= 1_024:
            return Decimal(part)
        low_bits = bits // 2
        high = join(part >> low_bits, bits - low_bits)
        return high * power(low_bits) + join(part & ((1 << low_bits) - 1), low_bits)

    @cache
    def power(exponent: int) -> Decimal:
        return Decimal(2) ** exponent

    with localcontext(Context(prec=MAX_PREC, Emax=MAX_EMAX, Emin=MIN_EMIN, traps=[Inexact])):
        digits = str(join(abs(value), value.bit_length()))
    return f"-{digits}" if value < 0 else digits


class ExactRationalView(BaseModel):
    model_config = _FROZEN_RESPONSE

    numerator: CanonicalSignedInteger | None
    denominator: CanonicalPositiveInteger | None
    decimal_18: str

    @classmethod
    def from_value(cls, value: ExactRational) -> ExactRationalView:
        return cls(
            numerator=_integer_text(value.numerator),
            denominator=_integer_text(value.denominator),
            decimal_18=str(value.canonical_dict()["decimal_18"]),
        )


class WindowDefinitionView(BaseModel):
    model_config = _FROZEN_RESPONSE

    window_kind: str
    requested_target_count: int | None
    selection: str
    window_role: str

    @classmethod
    def from_value(cls, value: WindowDefinition) -> WindowDefinitionView:
        return cls(
            window_kind=value.window_kind.value,
            requested_target_count=value.requested_target_count,
            selection=value.selection,
            window_role=value.window_role,
        )


class TierCountView(BaseModel):
    model_config = _FROZEN_RESPONSE

    tier_id: str
    tier_order: int
    count: int

    @classmethod
    def from_value(cls, value: TierCount) -> TierCountView:
        return cls(tier_id=value.tier_id, tier_order=value.tier_order, count=value.count)


class NullContractView(BaseModel):
    model_config = _FROZEN_RESPONSE

    lottery_type: str
    game_spec: str
    sampling_policy: str
    official_evaluator: str
    prize_rule_version: str
    prize_rule_source_sha256: str
    legal_ticket_count: int
    any_prize_ticket_count: int
    single_ticket_any_prize_probability: ExactRationalView
    portfolio_formula: str
    hit_state_weights: list[dict[str, object]]

    @classmethod
    def from_value(cls, value: NullContract) -> NullContractView:
        return cls(
            lottery_type=value.lottery_type,
            game_spec=value.game_spec,
            sampling_policy=value.sampling_policy,
            official_evaluator=value.official_evaluator,
            prize_rule_version=value.prize_rule_version,
            prize_rule_source_sha256=value.prize_rule_source_sha256,
            legal_ticket_count=value.legal_ticket_count,
            any_prize_ticket_count=value.any_prize_ticket_count,
            single_ticket_any_prize_probability=ExactRationalView.from_value(
                value.single_ticket_any_prize_probability
            ),
            portfolio_formula=value.portfolio_formula,
            hit_state_weights=[dict(item) for item in value.hit_state_weights],
        )


class MultiWindowRowView(BaseModel):
    model_config = _FROZEN_RESPONSE

    lottery_type: str
    run_id: str
    strategy_id: str
    strategy_version: str
    native_ticket_count: int
    window_kind: str
    window_role: str
    status: str
    source_target_count: int
    requested_target_count: int | None
    actual_target_count: int
    first_target_id: str | None
    first_target_date: str | None
    last_target_id: str | None
    last_target_date: str | None
    observed_winning_target_count: int
    observed_winning_target_rate: ExactRationalView | None
    observed_ticket_count: int
    observed_winning_ticket_count: int
    observed_ticket_winning_rate: ExactRationalView | None
    prize_tier_vector: list[TierCountView]
    highest_prize_tier: str | None
    null_single_ticket_probability: ExactRationalView
    null_portfolio_probability: ExactRationalView
    expected_null_target_successes: ExactRationalView | None
    observed_minus_null_rate: ExactRationalView | None
    lift_vs_null: ExactRationalView | None
    raw_p_value: ExactRationalView | None
    by_adjusted_p_value: ExactRationalView | None
    observed_winning_target_rate_exact_ref: int | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    observed_ticket_winning_rate_exact_ref: int | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    null_single_ticket_probability_exact_ref: int | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    null_portfolio_probability_exact_ref: int | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    by_adjusted_p_value_exact_ref: int | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    evidence_status: str

    @classmethod
    def from_value(cls, value: WindowResult) -> MultiWindowRowView:
        return cls(
            lottery_type=value.lottery_type,
            run_id=value.run_id,
            strategy_id=value.strategy_id,
            strategy_version=value.strategy_version,
            native_ticket_count=value.native_ticket_count,
            window_kind=value.window_kind.value,
            window_role=value.window_role,
            status=value.status.value,
            source_target_count=value.source_target_count,
            requested_target_count=value.requested_target_count,
            actual_target_count=value.actual_target_count,
            first_target_id=value.first_target_id,
            first_target_date=value.first_target_date,
            last_target_id=value.last_target_id,
            last_target_date=value.last_target_date,
            observed_winning_target_count=value.observed_winning_target_count,
            observed_winning_target_rate=_optional_view(value.observed_winning_target_rate),
            observed_ticket_count=value.observed_ticket_count,
            observed_winning_ticket_count=value.observed_winning_ticket_count,
            observed_ticket_winning_rate=_optional_view(value.observed_ticket_winning_rate),
            prize_tier_vector=[TierCountView.from_value(item) for item in value.prize_tier_vector],
            highest_prize_tier=value.highest_prize_tier,
            null_single_ticket_probability=ExactRationalView.from_value(
                value.null_single_ticket_probability
            ),
            null_portfolio_probability=ExactRationalView.from_value(
                value.null_portfolio_probability
            ),
            expected_null_target_successes=_optional_view(value.expected_null_target_successes),
            observed_minus_null_rate=_optional_view(value.observed_minus_null_rate),
            lift_vs_null=_optional_view(value.lift_vs_null),
            raw_p_value=_optional_view(value.raw_p_value),
            by_adjusted_p_value=_optional_view(value.by_adjusted_p_value),
            evidence_status=value.evidence_status,
        )


class StabilityDeltaView(BaseModel):
    model_config = _FROZEN_RESPONSE

    strategy_id: str
    strategy_version: str
    from_window: str
    to_window: str
    delta_observed_winning_target_rate: ExactRationalView | None
    relation: str

    @classmethod
    def from_value(cls, value: StabilityDelta) -> StabilityDeltaView:
        return cls(
            strategy_id=value.strategy_id,
            strategy_version=value.strategy_version,
            from_window=value.from_window.value,
            to_window=value.to_window.value,
            delta_observed_winning_target_rate=_optional_view(
                value.delta_observed_winning_target_rate
            ),
            relation=value.relation.value,
        )


class MultiWindowSuccessWindowsResponse(BaseModel):
    model_config = _FROZEN_RESPONSE

    lottery_type: str
    run_id: str
    schema_version: str
    source_sha256: str
    source_commit: str
    strategy_set_fingerprint: str
    status: str
    draw_count: int
    selection_end_draw_id: str
    hidden_draw_count: int
    event: str
    evidence_status: str
    research_only: bool
    promotion_allowed: bool
    window_definitions: list[WindowDefinitionView]
    null_contract: NullContractView
    strategy_count: int
    family_size: int
    rows: list[MultiWindowRowView]
    stability: list[StabilityDeltaView]
    displayed_exact_rational_binary: list[tuple[str, str]] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    source_authority: str

    @classmethod
    def from_value(
        cls, value: MultiWindowAnalysis, *, selection_end_draw_id: str, hidden_draw_count: int
    ) -> MultiWindowSuccessWindowsResponse:
        return cls(
            lottery_type=value.lottery_type,
            run_id=value.run_id,
            schema_version=value.schema_version,
            source_sha256=value.source_sha256,
            source_commit=value.source_commit,
            strategy_set_fingerprint=value.strategy_set_fingerprint,
            status=value.status,
            draw_count=value.draw_count,
            selection_end_draw_id=selection_end_draw_id,
            hidden_draw_count=hidden_draw_count,
            event=value.event,
            evidence_status=value.evidence_status,
            research_only=value.research_only,
            promotion_allowed=value.promotion_allowed,
            window_definitions=[
                WindowDefinitionView.from_value(item) for item in value.window_definitions
            ],
            null_contract=NullContractView.from_value(value.null_contract),
            strategy_count=value.strategy_count,
            family_size=value.family_size,
            rows=[MultiWindowRowView.from_value(item) for item in value.rows],
            stability=[StabilityDeltaView.from_value(item) for item in value.stability],
            source_authority=value.source_authority,
        )


def create_multiwindow_success_windows_router(
    t539_source_reader_factory: MultiWindowSuccessSourceReaderFactory | None,
    p638_source_reader_factory: MultiWindowSuccessSourceReaderFactory | None,
    *,
    result_cache: MultiWindowSuccessWindowsResultCache | None = None,
    cache_enabled: bool = True,
) -> APIRouter:
    router = APIRouter(tags=["multiwindow-success-windows"])
    selected_cache = result_cache if result_cache is not None else _DEFAULT_RESULT_CACHE
    if not cache_enabled:
        selected_cache = None

    @router.get(
        f"{API_PREFIX}/t539-historical/runs/{{run_id}}/success-windows",
        response_model=MultiWindowSuccessWindowsResponse,
        responses={
            404: {"model": ApiErrorResponse},
            422: {"model": ApiValidationErrorResponse},
            503: {"model": ApiErrorResponse},
        },
        operation_id="getT539HistoricalSuccessWindows",
    )
    def get_t539_success_windows(
        run_id: RunId, exact: bool = Query(default=False)
    ) -> MultiWindowSuccessWindowsResponse | JSONResponse | Response:
        return _query(
            run_id=run_id,
            source_reader_factory=t539_source_reader_factory,
            not_configured_code="T539_HISTORICAL_NOT_CONFIGURED",
            not_configured_message="T539 Historical Results are not configured.",
            not_found_code="T539_RUN_NOT_FOUND",
            unavailable_code="T539_HISTORICAL_UNAVAILABLE",
            unavailable_message="T539 Historical Results are unavailable.",
            result_cache=selected_cache,
            exact=exact,
        )

    @router.get(
        f"{API_PREFIX}/p638-historical/current-runs/{{run_id}}/success-windows",
        response_model=MultiWindowSuccessWindowsResponse,
        responses={
            404: {"model": ApiErrorResponse},
            422: {"model": ApiValidationErrorResponse},
            503: {"model": ApiErrorResponse},
        },
        operation_id="getP638HistoricalCurrentSuccessWindows",
    )
    def get_p638_success_windows(
        run_id: RunId, exact: bool = Query(default=False)
    ) -> MultiWindowSuccessWindowsResponse | JSONResponse | Response:
        return _query(
            run_id=run_id,
            source_reader_factory=p638_source_reader_factory,
            not_configured_code="P638_HISTORICAL_NOT_CONFIGURED",
            not_configured_message="P638 Historical Results are not configured.",
            not_found_code="P638_CURRENT_RUN_NOT_FOUND",
            unavailable_code="P638_HISTORICAL_UNAVAILABLE",
            unavailable_message="P638 Historical Results are unavailable.",
            result_cache=selected_cache,
            exact=exact,
        )

    return router


def _query(
    *,
    run_id: str,
    source_reader_factory: MultiWindowSuccessSourceReaderFactory | None,
    not_configured_code: str,
    not_configured_message: str,
    not_found_code: str,
    unavailable_code: str,
    unavailable_message: str,
    result_cache: MultiWindowSuccessWindowsResultCache | None,
    exact: bool,
) -> MultiWindowSuccessWindowsResponse | JSONResponse | Response:
    if source_reader_factory is None:
        return _json_error(503, not_configured_code, not_configured_message)
    try:
        source_reader = source_reader_factory()
    except (MultiWindowSuccessQueryError, ValueError):
        return _json_error(503, unavailable_code, unavailable_message)

    def query_source() -> MultiWindowSuccessWindowsResponse | JSONResponse:
        try:
            source = source_reader.load_source(run_id)
            if source is None:
                return _json_error(404, not_found_code, "The requested replay run was not found.")
            if not source.selection_end_draw_id:
                return _json_error(503, unavailable_code, unavailable_message)
            return MultiWindowSuccessWindowsResponse.from_value(
                analyze_multiwindow_success_windows(source),
                selection_end_draw_id=source.selection_end_draw_id,
                hidden_draw_count=source.hidden_draw_count,
            )
        except (MultiWindowSuccessQueryError, ValueError):
            return _json_error(503, unavailable_code, unavailable_message)

    if result_cache is None:
        return _response_format(query_source(), exact=exact)
    cache_context = _result_cache_context(result_cache, source_reader, run_id)
    if cache_context is None:
        return _response_format(query_source(), exact=exact)
    key, key_is_current = cache_context
    if not exact:
        compact_body = _read_compact_response_cache(result_cache, key, key_is_current)
        if compact_body is not None:
            return _gzip_response(compact_body)
    try:
        response = result_cache.get_or_compute(
            key,
            compute=query_source,
            encode=lambda value: (
                value.model_dump(mode="json")
                if isinstance(value, MultiWindowSuccessWindowsResponse)
                else None
            ),
            decode=MultiWindowSuccessWindowsResponse.model_validate,
            key_is_current=key_is_current,
        )
    except (OSError, TypeError, ValueError):
        response = query_source()
    if isinstance(response, MultiWindowSuccessWindowsResponse):
        compact_body = _compact_response_bytes(response)
        _write_compact_response_cache(result_cache, key, compact_body)
        return response if exact else _gzip_response(compact_body)
    return _response_format(response, exact=exact)


def _response_format(
    response: MultiWindowSuccessWindowsResponse | JSONResponse, *, exact: bool
) -> MultiWindowSuccessWindowsResponse | JSONResponse | Response:
    """Keep exact responses byte-stable and pack only displayed fractions by default."""
    if exact or isinstance(response, JSONResponse):
        return response
    return _gzip_response(_compact_response_bytes(response))


def _compact_response_bytes(response: MultiWindowSuccessWindowsResponse) -> bytes:
    compact = _without_exact_fractions(response)
    return gzip.compress(compact.model_dump_json().encode("utf-8"), mtime=0)


def _gzip_response(content: bytes) -> Response:
    return Response(
        content=content,
        media_type="application/json",
        headers={"Content-Encoding": "gzip"},
    )


_COMPACT_RESPONSE_CACHE_PREFIX = "mwsw-compact1-"
_MAX_COMPACT_RESPONSE_CACHE_BYTES = 1_000_000


def _compact_response_cache_path(
    result_cache: MultiWindowSuccessWindowsResultCache, key: str
) -> FilePath:
    return result_cache.directory / f"{_COMPACT_RESPONSE_CACHE_PREFIX}{key}.gz"


def _read_compact_response_cache(
    result_cache: MultiWindowSuccessWindowsResultCache,
    key: str,
    key_is_current: Callable[[], bool],
) -> bytes | None:
    path = _compact_response_cache_path(result_cache, key)
    try:
        if path.stat().st_size > _MAX_COMPACT_RESPONSE_CACHE_BYTES:
            path.unlink()
            return None
        content = path.read_bytes()
        gzip.decompress(content)
        if key_is_current():
            return content
        path.unlink()
    except FileNotFoundError:
        return None
    except (EOFError, OSError, zlib.error):
        with suppress(OSError):
            path.unlink()
    return None


def _write_compact_response_cache(
    result_cache: MultiWindowSuccessWindowsResultCache, key: str, content: bytes
) -> None:
    if len(content) > _MAX_COMPACT_RESPONSE_CACHE_BYTES:
        return
    temporary: FilePath | None = None
    try:
        result_cache.directory.mkdir(parents=True, exist_ok=True)
        path = _compact_response_cache_path(result_cache, key)
        with NamedTemporaryFile(
            mode="wb",
            prefix=f".{_COMPACT_RESPONSE_CACHE_PREFIX}{key}.",
            suffix=".tmp",
            dir=result_cache.directory,
            delete=False,
        ) as stream:
            temporary = FilePath(stream.name)
            temporary_path = temporary
            stream.write(content)
            stream.flush()
        temporary_path.replace(path)
    except OSError:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink()


def _without_exact_fractions(
    response: MultiWindowSuccessWindowsResponse,
) -> MultiWindowSuccessWindowsResponse:
    exact_pairs: dict[tuple[str, str], int] = {}
    exact_binary: list[tuple[str, str]] = []

    def exact_ref(value: ExactRationalView | None) -> int | None:
        if value is None or value.numerator is None or value.denominator is None:
            return None
        pair = (value.numerator, value.denominator)
        if pair not in exact_pairs:
            exact_pairs[pair] = len(exact_binary)
            exact_binary.append(
                (
                    base64.b64encode(_unsigned_integer_bytes(pair[0])).decode("ascii"),
                    base64.b64encode(_unsigned_integer_bytes(pair[1])).decode("ascii"),
                )
            )
        return exact_pairs[pair]

    for row in response.rows:
        exact_ref(row.observed_winning_target_rate)
        exact_ref(row.observed_ticket_winning_rate)
        exact_ref(row.null_single_ticket_probability)
        exact_ref(row.null_portfolio_probability)
        exact_ref(row.by_adjusted_p_value)

    def compact(value: ExactRationalView | None) -> ExactRationalView | None:
        if value is None:
            return None
        return value.model_copy(update={"numerator": None, "denominator": None})

    null_contract = response.null_contract.model_copy(
        update={
            "single_ticket_any_prize_probability": compact(
                response.null_contract.single_ticket_any_prize_probability
            )
        }
    )
    rows = [
        row.model_copy(
            update={
                "observed_winning_target_rate": compact(row.observed_winning_target_rate),
                "observed_ticket_winning_rate": compact(row.observed_ticket_winning_rate),
                "null_single_ticket_probability": compact(row.null_single_ticket_probability),
                "null_portfolio_probability": compact(row.null_portfolio_probability),
                "expected_null_target_successes": compact(row.expected_null_target_successes),
                "observed_minus_null_rate": compact(row.observed_minus_null_rate),
                "lift_vs_null": compact(row.lift_vs_null),
                "raw_p_value": compact(row.raw_p_value),
                "by_adjusted_p_value": compact(row.by_adjusted_p_value),
                "observed_winning_target_rate_exact_ref": exact_ref(
                    row.observed_winning_target_rate
                ),
                "observed_ticket_winning_rate_exact_ref": exact_ref(
                    row.observed_ticket_winning_rate
                ),
                "null_single_ticket_probability_exact_ref": exact_ref(
                    row.null_single_ticket_probability
                ),
                "null_portfolio_probability_exact_ref": exact_ref(row.null_portfolio_probability),
                "by_adjusted_p_value_exact_ref": exact_ref(row.by_adjusted_p_value),
            }
        )
        for row in response.rows
    ]
    stability = [
        item.model_copy(
            update={
                "delta_observed_winning_target_rate": compact(
                    item.delta_observed_winning_target_rate
                )
            }
        )
        for item in response.stability
    ]
    return response.model_copy(
        update={
            "null_contract": null_contract,
            "rows": rows,
            "stability": stability,
            "displayed_exact_rational_binary": exact_binary,
        }
    )


def _unsigned_integer_bytes(value: str) -> bytes:
    """Encode a canonical decimal integer without Python's string digit limit."""
    if value == "0":
        return b"\x00"
    if not value or value.startswith("-") or not value.isascii() or not value.isdigit():
        raise ValueError("exact p-value integer is not a canonical unsigned decimal")
    number = 0
    for offset in range(0, len(value), 9):
        chunk = value[offset : offset + 9]
        number = number * (10 ** len(chunk)) + int(chunk)
    return number.to_bytes(max(1, (number.bit_length() + 7) // 8), "big")


def _result_cache_context(
    result_cache: MultiWindowSuccessWindowsResultCache, source_reader: object, run_id: str
) -> tuple[str, Callable[[], bool]] | None:
    database = getattr(source_reader, "database", None)
    lottery_type = getattr(source_reader, "lottery_type", None)
    selection_ends_path = getattr(source_reader, "selection_ends_path", None)
    if (
        not isinstance(database, FilePath)
        or not isinstance(lottery_type, str)
        or lottery_type not in {"DAILY_539", "POWER_LOTTO"}
        or (selection_ends_path is not None and not isinstance(selection_ends_path, FilePath))
    ):
        return None

    def current_key() -> str:
        selection_key = "DAILY_539" if lottery_type == "DAILY_539" else "POWER_LOTTO"
        selection_ends = (
            load_selection_ends()
            if selection_ends_path is None
            else load_selection_ends(selection_ends_path)
        )
        selection_end = selection_ends[selection_key]
        return result_cache.key(database, lottery_type, run_id, str(selection_end))

    try:
        key = current_key()
    except (KeyError, OSError, TypeError, ValueError, MultiWindowSuccessQueryError):
        return None

    def key_is_current() -> bool:
        try:
            return current_key() == key
        except (KeyError, OSError, TypeError, ValueError, MultiWindowSuccessQueryError):
            return False

    return key, key_is_current


def _optional_view(value: ExactRational | None) -> ExactRationalView | None:
    return None if value is None else ExactRationalView.from_value(value)


def _json_error(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content=ApiErrorResponse(error_code=code, message=message).model_dump(mode="json"),
    )


__all__ = [
    "MultiWindowSuccessWindowsResponse",
    "create_multiwindow_success_windows_router",
]
