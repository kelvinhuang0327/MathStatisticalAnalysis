"""HTTP contract for the best-known layout win probability and its ceiling."""

# pyright: reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false
# (starlette TestClient is partially untyped under the httpx v1 compatibility shim)

from __future__ import annotations

from fractions import Fraction
from typing import Any, cast

import pytest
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


@pytest.mark.parametrize(
    ("lottery", "ticket_count", "ceiling", "best", "kind", "source"),
    [
        ("DAILY_539", 8, "432632/575757", "432632/575757", "PROVEN_OPTIMUM", "search"),
        ("DAILY_539", 9, "150244/191919", "150244/191919", "PROVEN_OPTIMUM", "search"),
        ("DAILY_539", 10, "156697/191919", "156697/191919", "PROVEN_OPTIMUM", "stored"),
        ("POWER_LOTTO", 7, "1319525/1840454", "1319525/1840454", "PROVEN_OPTIMUM", "stored"),
        ("POWER_LOTTO", 8, "725988/920227", "725988/920227", "PROVEN_OPTIMUM", "search"),
        ("POWER_LOTTO", 9, "2610143/3155064", "1292633/1577532", "UPPER_BOUND", "search"),
    ],
)
def test_certified_counts_in_api(
    lottery: str, ticket_count: int, ceiling: str, best: str, kind: str, source: str
) -> None:
    response = client().get(PATH, params={"lottery": lottery, "ticket_count": ticket_count})
    assert response.status_code == 200
    body = cast(dict[str, Any], response.json())
    assert body["lottery"] == lottery
    assert body["ticket_count"] == ticket_count
    assert body["ceiling_kind"] == kind
    assert body["ceiling_probability"] == ceiling
    assert body["best_known_probability"] == best
    assert body["best_known_source"] == source
    assert body["gap_value"] == float(Fraction(ceiling) - Fraction(best))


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
