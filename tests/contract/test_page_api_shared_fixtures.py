"""Shared page fixtures must match the backend's current synthetic responses."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Protocol, cast

from fastapi.testclient import TestClient
from tools.msa_generate_page_api_fixtures import ENDPOINTS, backend_payloads

from lottolab.interfaces.api.app import create_app

FIXTURE_DIR = Path(__file__).resolve().parents[2] / "frontend/src/api/__fixtures__"
EXPECTED_PAGE_FIXTURES = {
    *ENDPOINTS,
    "replay-backfill-strategies",
    "p638-runs",
    "t539-runs",
    "draws",
    "multiwindow-success-windows",
    "replay-portfolio-rankings",
    "replay-scoring-overall-aggregate",
    "b649-multi-ticket-records",
    "b649-canonical-forecast",
    "b649-native-forecast",
    "b649-research-backtest-summary",
    "historical-imports",
    "historical-result-strategies",
    "historical-prefix-analytics-rankings",
    "live-zone-split-bets",
}
LAYOUT_FIXTURE = FIXTURE_DIR / "layout-decision-table-responses.json"
LAYOUT_ENDPOINTS = {
    "DAILY_539": "/api/v1/layout-win-probability/table?lottery=DAILY_539",
    "POWER_LOTTO": "/api/v1/layout-win-probability/table?lottery=POWER_LOTTO",
}


class _Response(Protocol):
    status_code: int

    def json(self) -> Any: ...


class _Client(Protocol):
    def get(self, url: str) -> _Response: ...


def _canonical_json(value: Any) -> str:
    round_tripped = json.loads(json.dumps(value, ensure_ascii=False))
    return json.dumps(
        round_tripped, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ) + "\n"


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(
        character in "0123456789abcdef" for character in value
    )


def _native_forecast_comparison_payload(value: Any) -> Any:
    normalized_value = json.loads(json.dumps(value, ensure_ascii=False))
    if not isinstance(normalized_value, dict):
        return normalized_value
    normalized = cast(dict[str, Any], normalized_value)

    request_identity_value = normalized.get("request_identity")
    if isinstance(request_identity_value, dict):
        request_identity = cast(dict[str, Any], request_identity_value)
    else:
        request_identity = None
    if request_identity is not None and _is_sha256(request_identity.get("payload_sha256")):
        # The content hash includes confidence intervals whose libm results vary
        # by a few ULP between macOS and Linux. Validate its shape separately.
        request_identity["payload_sha256"] = "0" * 64

    def normalize_confidence_limits(item: Any) -> None:
        if isinstance(item, dict):
            item_dict = cast(dict[str, Any], item)
            for key, child in item_dict.items():
                if key in {"predictive_gain_ci_low", "predictive_gain_ci_high"} and isinstance(
                    child, float
                ):
                    item_dict[key] = round(child, 12)
                else:
                    normalize_confidence_limits(child)
        elif isinstance(item, list):
            for child in cast(list[Any], item):
                normalize_confidence_limits(child)

    normalize_confidence_limits(normalized)
    return normalized


def test_shared_page_fixtures_equal_backend_responses() -> None:
    payloads = backend_payloads()
    assert set(payloads) == EXPECTED_PAGE_FIXTURES
    for name, payload in payloads.items():
        expected = (FIXTURE_DIR / f"{name}.json").read_text(encoding="utf-8")
        expected_payload = json.loads(expected)
        if name == "b649-native-forecast":
            for label, response in (("backend", payload), ("fixture", expected_payload)):
                assert isinstance(response, dict), label
                response_dict = cast(dict[str, Any], response)
                identity = response_dict.get("request_identity")
                assert isinstance(identity, dict) and _is_sha256(
                    cast(dict[str, Any], identity).get("payload_sha256")
                ), f"{label} native forecast must include a SHA-256 request identity"
            payload = _native_forecast_comparison_payload(payload)
            expected_payload = _native_forecast_comparison_payload(expected_payload)
        assert _canonical_json(payload) == _canonical_json(expected_payload), (
            f"{name} backend response changed; regenerate with "
            "tools/msa_generate_page_api_fixtures.py"
        )
    client = cast(_Client, TestClient(create_app()))
    layout_fixtures = json.loads(LAYOUT_FIXTURE.read_text(encoding="utf-8"))
    for lottery, url in LAYOUT_ENDPOINTS.items():
        response = client.get(url)
        assert response.status_code == 200, lottery
        assert _canonical_json(response.json()) == _canonical_json(layout_fixtures[lottery]), (
            f"{lottery} layout fixture changed; regenerate with "
            "tools/generate_layout_decision_table_fixtures.py"
        )
