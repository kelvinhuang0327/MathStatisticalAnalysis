"""HTTP contract for the best-known layout win probability and its ceiling."""

# pyright: reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false
# (starlette TestClient is partially untyped under the httpx v1 compatibility shim)

from __future__ import annotations

import json
from fractions import Fraction
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient

from lottolab.application.layout_win_probability import layout_ceiling
from lottolab.application.t539_searched_layouts_r4 import current_best_t539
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
    assert body["ceiling_probability"] == "9116463/28633528"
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
        ("POWER_LOTTO", 9, "1292633/1577532", "1292633/1577532", "PROVEN_OPTIMUM", "search"),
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


TABLE_PATH = PATH + "/table"


@pytest.mark.parametrize("lottery", ["BIG_LOTTO", "DAILY_539", "POWER_LOTTO"])
def test_table_has_complete_rows(lottery: str) -> None:
    response = client().get(TABLE_PATH, params={"lottery": lottery})
    assert response.status_code == 200
    body = cast(dict[str, Any], response.json())
    assert body["lottery"] == lottery
    assert body["win_definition"] == "ANY_PRIZE"
    expected = range(1, 55) if lottery == "BIG_LOTTO" else range(1, 26)
    assert [row["ticket_count"] for row in body["rows"]] == list(expected)
    for row in body["rows"]:
        best = Fraction(row["best_known_probability"])
        random = Fraction(row["random_probability"])
        assert row["best_known_value"] == float(best)
        assert row["structural_gain_value"] == float(best - random)
        assert len(row["tickets"]) == row["ticket_count"]
        assert all(
            (ticket["special_number"] is None) == (lottery != "POWER_LOTTO")
            for ticket in row["tickets"]
        )


@pytest.mark.parametrize("lottery", ["DAILY_539", "POWER_LOTTO"])
@pytest.mark.parametrize("ticket_count", range(21, 26))
def test_individual_endpoint_reports_new_k21_k25_layouts(lottery: str, ticket_count: int) -> None:
    response = client().get(PATH, params={"lottery": lottery, "ticket_count": ticket_count})
    assert response.status_code == 200
    body = cast(dict[str, Any], response.json())
    assert body["best_known_probability"] is not None
    assert body["best_known_value"] is not None
    assert body["best_known_source"] in {"stored", "search-r5", "search-r4"}
    if body["best_known_probability"] == "1/1":
        assert body["ceiling_probability"] == "1/1"
        assert body["ceiling_kind"] == "PROVEN_OPTIMUM"
        assert body["gap_value"] == 0
    else:
        assert body["ceiling_probability"] is None
        assert body["ceiling_kind"] is None


def test_shared_frontend_table_fixtures_match_current_api_responses() -> None:
    fixture_path = (
        Path(__file__).resolve().parents[2]
        / "frontend/src/api/__fixtures__/layout-decision-table-responses.json"
    )
    fixtures = json.loads(fixture_path.read_text(encoding="utf-8"))
    api = client()
    actual = {
        lottery: api.get(TABLE_PATH, params={"lottery": lottery}).json()
        for lottery in ("BIG_LOTTO", "DAILY_539", "POWER_LOTTO")
    }
    assert json.loads(json.dumps(fixtures)) == json.loads(json.dumps(actual))


def test_daily_539_table_reports_r4_probability_and_ceiling() -> None:
    response = client().get(TABLE_PATH, params={"lottery": "DAILY_539"})
    assert response.status_code == 200
    rows = {
        row["ticket_count"]: row
        for row in cast(dict[str, Any], response.json())["rows"]
    }
    for ticket_count in range(11, 21):
        current = current_best_t539(ticket_count)
        assert current is not None
        ceiling, kind = layout_ceiling("DAILY_539", ticket_count)
        assert ceiling is not None
        row = rows[ticket_count]
        assert row["best_known_probability"] == str(current.probability)
        assert row["best_known_source"] == current.source
        assert row["ceiling_probability"] == f"{ceiling.numerator}/{ceiling.denominator}"
        assert row["ceiling_kind"] == kind
        assert row["gap_value"] == float(ceiling - current.probability)


def test_table_rejects_unknown_lottery_and_extra_fields() -> None:
    api = client()
    assert api.get(TABLE_PATH, params={"lottery": "KENO"}).status_code == 422
    assert api.get(TABLE_PATH).status_code == 422
    extra = api.get(TABLE_PATH, params={"lottery": "BIG_LOTTO", "ticket_count": 3})
    assert extra.status_code == 422
    assert extra.json()["fields"] == [
        {"location": "query.ticket_count", "type": "extra_forbidden"}
    ]
