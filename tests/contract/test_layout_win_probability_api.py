"""HTTP contract for the best-known layout win probability and its ceiling."""

# pyright: reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false
# (starlette TestClient is partially untyped under the httpx v1 compatibility shim)

from __future__ import annotations

from typing import Any, cast

from fastapi.testclient import TestClient

from lottolab.interfaces.api.app import create_app

PATH = "/api/v1/layout-win-probability"


def client() -> TestClient:
    return TestClient(create_app())


def test_proven_count_reports_zero_gap() -> None:
    response = client().get(PATH, params={"lottery": "DAILY_539", "ticket_count": 7})
    assert response.status_code == 200
    assert response.json() == {
        "lottery": "DAILY_539",
        "ticket_count": 7,
        "win_definition": "ANY_PRIZE",
        "best_known_probability": "56321/82251",
        "best_known_value": 56321 / 82251,
        "best_known_source": "disjoint",
        "ceiling_probability": "56321/82251",
        "ceiling_value": 56321 / 82251,
        "ceiling_kind": "PROVEN_OPTIMUM",
        "gap_value": 0.0,
    }


def test_bounded_count_reports_ceiling_and_gap() -> None:
    response = client().get(PATH, params={"lottery": "BIG_LOTTO", "ticket_count": 11})
    assert response.status_code == 200
    body = cast(dict[str, Any], response.json())
    assert body["ceiling_kind"] == "UPPER_BOUND"
    assert body["ceiling_probability"] == "839067/2603048"
    assert body["best_known_source"] is not None
    assert 0 < body["gap_value"] < 0.01


def test_count_without_layout_or_bound_returns_nulls() -> None:
    response = client().get(PATH, params={"lottery": "POWER_LOTTO", "ticket_count": 100})
    assert response.status_code == 200
    body = cast(dict[str, Any], response.json())
    assert body["best_known_probability"] is None
    assert body["ceiling_kind"] is None
    assert body["gap_value"] is None


def test_invalid_and_extra_query_fields_are_422() -> None:
    api = client()
    for params in (
        {"lottery": "KENO", "ticket_count": 3},
        {"lottery": "BIG_LOTTO", "ticket_count": 0},
        {"lottery": "BIG_LOTTO", "ticket_count": 101},
        {"lottery": "BIG_LOTTO"},
    ):
        response = api.get(PATH, params=params)
        assert response.status_code == 422, params
        assert response.json()["error_code"] == "REQUEST_VALIDATION_FAILED"
    extra = api.get(PATH, params={"lottery": "BIG_LOTTO", "ticket_count": 3, "window": 50})
    assert extra.status_code == 422
    assert extra.json()["fields"] == [{"location": "query.window", "type": "extra_forbidden"}]


def test_openapi_documents_one_get_operation() -> None:
    paths = cast(dict[str, dict[str, Any]], create_app().openapi()["paths"])
    assert set(paths[PATH]) == {"get"}
    assert paths[PATH]["get"]["operationId"] == "queryLayoutWinProbability"
