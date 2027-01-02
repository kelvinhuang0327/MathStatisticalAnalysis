"""The legacy missing-scan endpoint must not silently import draw data."""

# pyright: reportUnknownVariableType=false, reportUnknownMemberType=false

from __future__ import annotations

from typing import NoReturn

from fastapi import FastAPI
from fastapi.testclient import TestClient

from lottolab.interfaces.api.draw_data import create_draw_data_router


def test_missing_scan_rejects_without_accessing_provider_or_repository() -> None:
    def forbidden_factory() -> NoReturn:
        raise AssertionError("a disabled scan must not access its provider or repository")

    app = FastAPI()
    app.include_router(create_draw_data_router(forbidden_factory, forbidden_factory))
    client = TestClient(app)
    response = client.post(
        "/api/v1/draw-sync/missing-scan",
        json={
            "lottery_type": "BIG_LOTTO",
            "date_from": "2026-01-01",
            "date_to": "2026-12-31",
        },
    )

    assert response.status_code == 409
    assert response.json() == {
        "error_code": "READ_ONLY_SCAN_UNAVAILABLE",
        "message": "The legacy scan imports draws; a holdout-safe scan is not available here.",
    }
    operation = app.openapi()["paths"]["/api/v1/draw-sync/missing-scan"]["post"]
    assert operation["deprecated"] is True
    assert "409" in operation["responses"]
    assert "200" not in operation["responses"]
