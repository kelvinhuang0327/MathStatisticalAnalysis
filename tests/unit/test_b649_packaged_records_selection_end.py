"""The packaged B649 record routes show nothing drawn after the selection end."""

# pyright: reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false
# (starlette TestClient is partially untyped under the httpx v1 compatibility shim)

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from importlib.resources import files
from typing import Any

import pytest
from fastapi.testclient import TestClient

from lottolab.application.holdout.promotion import load_selection_ends
from lottolab.interfaces.api.app import create_app

RECORDS_PATH = "/api/v1/b649-multi-ticket-records"
SUMMARY_PATH = f"{RECORDS_PATH}/summary"
EXACT_NATIVE_PATH = "/api/v1/b649-exact-native-records"
WINDOWS = ("FULL", "RECENT_750", "RECENT_300", "RECENT_50")

# (path, query, last draw of the packaged source, records in the source)
CASES: list[tuple[str, dict[str, int | str], int, int]] = [
    (RECORDS_PATH, {"prefix_count": k, "window": w, "criterion": "M3_PLUS"}, 115000073, 221)
    for k in (5, 10, 15, 20)
    for w in WINDOWS
] + [
    (EXACT_NATIVE_PATH, {"ticket_count": k, "window": w}, last, count)
    for k, last, count in ((2, 115000073, 221), (3, 115000073, 221), (5, 115000084, 5),
                           (10, 115000084, 2))
    for w in WINDOWS
]
ONE_PER_SOURCE = [CASES[0], CASES[16], CASES[24], CASES[28]]


@pytest.fixture(scope="module")
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as value:
        yield value


def _set_selection_end(monkeypatch: pytest.MonkeyPatch, end: int) -> None:
    from lottolab.infrastructure import b649_packaged_record_bound

    def selection_end(lottery: str) -> int:
        assert lottery == "BIG_LOTTO"
        return end

    monkeypatch.setattr(b649_packaged_record_bound, "read_selection_end", selection_end)


def _draws_after(payload: object, end: int) -> int:
    """Count, without printing, nine-digit draw numbers after ``end``."""
    found = re.findall(r"(?<!\d)1\d{8}(?!\d)", json.dumps(payload))
    return sum(int(number) > end for number in found)


@pytest.mark.parametrize(("path", "query", "last_draw", "count"), CASES)
def test_routes_show_no_totals_past_the_configured_selection_end(
    client: TestClient, path: str, query: dict[str, object], last_draw: int, count: int
) -> None:
    end = int(load_selection_ends()["BIG_LOTTO"])
    response = client.get(path, params=query)
    assert response.status_code == 200
    payload = response.json()

    if last_draw > end:
        assert len(payload["items"]) == payload["total"] == 0
        assert _draws_after(payload, end) == 0
        assert payload["hidden_record_count"] == count
    else:
        assert payload["total"] == count
        assert payload["hidden_record_count"] == 0
    assert payload["selection_end_draw_id"] == str(end)


def test_summary_reports_withheld_records(client: TestClient) -> None:
    end = int(load_selection_ends()["BIG_LOTTO"])
    payload = client.get(SUMMARY_PATH).json()

    withheld = end < 115000073
    assert payload["records_available"] is not withheld
    assert (payload["hidden_record_count"] > 0) is withheld
    assert (payload["metrics_available_strategy_count"] is None) is withheld
    assert (payload["projection_sha256"] is None) is withheld
    assert payload["selection_end_draw_id"] == str(end)
    assert payload["progress"]["total_strategy_count"] == 221


@pytest.mark.parametrize(("path", "query", "last_draw", "count"), ONE_PER_SOURCE)
def test_source_is_shown_only_when_its_last_draw_is_within_the_end(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    query: dict[str, object],
    last_draw: int,
    count: int,
) -> None:
    _set_selection_end(monkeypatch, last_draw - 1)
    withheld = client.get(path, params=query).json()
    assert (withheld["total"], withheld["hidden_record_count"]) == (0, count)

    _set_selection_end(monkeypatch, last_draw)
    shown = client.get(path, params=query).json()
    assert (shown["total"], shown["hidden_record_count"]) == (count, 0)


def test_hidden_count_follows_the_query_filters(client: TestClient) -> None:
    query = {"ticket_count": 5, "window": "FULL", "q": "no-such-strategy"}
    payload = client.get(EXACT_NATIVE_PATH, params=query).json()
    assert (payload["total"], payload["hidden_record_count"]) == (0, 0)


@pytest.mark.parametrize("error", (OSError, ValueError, KeyError))
def test_unreadable_boundary_is_an_error(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    from lottolab.infrastructure import b649_packaged_record_bound

    def unreadable(lottery: str) -> int:
        raise error(lottery)

    monkeypatch.setattr(b649_packaged_record_bound, "read_selection_end", unreadable)
    assert client.get(SUMMARY_PATH).status_code == 503
    for path, query, _last_draw, _count in ONE_PER_SOURCE:
        assert client.get(path, params=query).status_code == 503


def test_unknown_projection_is_an_error() -> None:
    from lottolab.infrastructure.b649_packaged_record_bound import packaged_record_bound

    with pytest.raises(KeyError):
        packaged_record_bound("0" * 64)


def test_recorded_last_draws_match_the_packaged_files() -> None:
    from lottolab.infrastructure.b649_packaged_record_bound import PROJECTION_LAST_DRAW

    def load(name: str) -> dict[str, Any]:
        return json.loads(files("lottolab.strategies.data").joinpath(name).read_bytes())

    v1 = load("biglotto_multi_ticket_historical_records_v1.json")
    v2 = load("biglotto_multi_ticket_historical_records_v2.json")
    expected = {v2["projection_sha256"]: int(v2["dataset"]["cutoff_draw_number"])}
    # v1 names no draw. v2 was built from it and embeds the same records.
    assert v2["source_projection"]["projection_sha256"] == v1["projection_sha256"]
    assert v2["records"] == v1["records"]
    expected[v1["projection_sha256"]] = int(v2["windows"]["FULL"]["last_draw_number"])
    for k in (5, 10):
        native = load(f"biglotto_exact_native_k{k}_115000084_records_v1.json")
        last = {int(row["window_boundary"]["last_target"]) for row in native["records"]}
        assert len(last) == 1
        expected[native["projection_sha256"]] = last.pop()
    assert expected == PROJECTION_LAST_DRAW
