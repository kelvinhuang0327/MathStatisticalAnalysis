# ruff: noqa: RUF001
# pyright: reportUnusedFunction=false
"""Read-only API for completed weekly forward result projections."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Literal

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

RESULT_FILE_NAME = "forward-results.json"
_RUN_NAME = re.compile(r"^run-[0-9]{8}T[0-9]{6}-[0-9]+-[0-9]{6}$")
_MAX_RESULT_BYTES = 4 * 1024 * 1024


class ForwardResultSource(BaseModel):
    """One source table and its own error state."""

    model_config = ConfigDict(extra="forbid")

    source_id: str
    title: str
    columns: list[str]
    rows: list[list[str]]
    error: str | None = None
    notes: list[str] = Field(default_factory=list)


class ForwardResultsResponse(BaseModel):
    """Completed, precomputed forward result tables."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    generated_at: datetime
    run_mode: Literal["preview", "registered"]
    disclaimer: Literal["只供追蹤，不能據此宣稱策略有效"]
    draw_through: dict[str, str]
    sources: list[ForwardResultSource]


class ForwardResultsErrorResponse(BaseModel):
    """Sanitized API error without filesystem details."""

    model_config = ConfigDict(extra="forbid")

    error_code: str
    message: str


def _default_results_root() -> Path:
    configured = os.environ.get("LOTTOLAB_FORWARD_RESULTS_ROOT")
    if configured:
        return Path(configured)
    repository_root = Path(__file__).resolve().parents[4]
    return repository_root / ".task-data" / "_scratch" / "weekly-cycle"


def _error(status_code: int, error_code: str, message: str) -> JSONResponse:
    body = ForwardResultsErrorResponse(error_code=error_code, message=message)
    return JSONResponse(status_code=status_code, content=body.model_dump(mode="json"))


def _latest_result_file(output_root: Path) -> Path | None:
    if not output_root.is_dir():
        return None
    runs = sorted(
        (
            path
            for path in output_root.iterdir()
            if _RUN_NAME.fullmatch(path.name) and path.is_dir() and not path.is_symlink()
        ),
        key=lambda path: path.name,
        reverse=True,
    )
    for run_root in runs:
        result_path = run_root / RESULT_FILE_NAME
        if result_path.is_symlink():
            return result_path
        if result_path.exists():
            return result_path
    return None


def _read_result(path: Path) -> ForwardResultsResponse:
    if path.is_symlink() or not path.is_file():
        raise ValueError("result file is not a regular file")
    if path.stat().st_size > _MAX_RESULT_BYTES:
        raise ValueError("result file exceeds the supported size")
    payload: object = json.loads(path.read_text(encoding="utf-8"))
    result = ForwardResultsResponse.model_validate(payload)
    if result.generated_at.tzinfo is None:
        raise ValueError("generated_at must include a timezone")
    if len(result.sources) != 3:
        raise ValueError("result must contain exactly three sources")
    if any(len(row) != len(source.columns) for source in result.sources for row in source.rows):
        raise ValueError("source row does not match its column count")
    if any(source.error is not None and source.rows for source in result.sources):
        raise ValueError("a failed source cannot contain result rows")
    return result


def create_forward_results_router(
    output_root_provider: Callable[[], Path] | None = None,
) -> APIRouter:
    """Create a GET-only route that reads the newest atomically published result."""

    resolve_output_root = output_root_provider or _default_results_root
    router = APIRouter(prefix="/api", tags=["forward-results"])

    @router.get(
        "/forward-results/latest",
        response_model=ForwardResultsResponse,
        responses={
            404: {"model": ForwardResultsErrorResponse},
            500: {"model": ForwardResultsErrorResponse},
            503: {"model": ForwardResultsErrorResponse},
        },
        operation_id="getForwardResultsLatest",
    )
    def latest() -> ForwardResultsResponse | JSONResponse:
        try:
            result_path = _latest_result_file(resolve_output_root())
            if result_path is None:
                return _error(
                    404,
                    "FORWARD_RESULTS_NOT_FOUND",
                    "目前沒有已完成的前瞻成績；請執行每週預覽更新。",
                )
            return _read_result(result_path)
        except (OSError, UnicodeDecodeError) as error:
            del error
            return _error(
                503,
                "FORWARD_RESULTS_UNAVAILABLE",
                "前瞻成績檔目前無法讀取，請稍後重試。",
            )
        except (json.JSONDecodeError, ValidationError, ValueError):
            return _error(
                500,
                "FORWARD_RESULTS_INVALID",
                "最新前瞻成績檔格式錯誤；請重新執行每週預覽。",
            )

    return router
