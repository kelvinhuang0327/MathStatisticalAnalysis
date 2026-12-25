"""Shared page fixtures must match the backend's current synthetic responses."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Protocol, cast

from fastapi.testclient import TestClient

from lottolab.interfaces.api.app import create_app

FIXTURE_DIR = Path(__file__).resolve().parents[2] / "frontend/src/api/fixtures"
ENDPOINTS = {
    "strategies": "/api/v1/strategies",
    "strategy-overview": "/api/v1/strategy-overview",
    "strategy-evidence": "/api/v1/strategy-evidence",
    "strategy-matrix-structural": "/api/v1/strategy-matrix/structural",
    "layout-daily-539": "/api/v1/layout-win-probability/table?lottery=DAILY_539",
    "layout-power-lotto": "/api/v1/layout-win-probability/table?lottery=POWER_LOTTO",
}


class _Response(Protocol):
    status_code: int

    def json(self) -> Any: ...


class _Client(Protocol):
    def get(self, url: str) -> _Response: ...


def _canonical_json(value: Any) -> str:
    round_tripped = json.loads(json.dumps(value, ensure_ascii=False))
    return json.dumps(round_tripped, ensure_ascii=False, sort_keys=True, indent=2) + "\n"


def test_shared_page_fixtures_equal_backend_responses() -> None:
    client = cast(_Client, TestClient(create_app()))
    for name, url in ENDPOINTS.items():
        response = client.get(url)
        assert response.status_code == 200, name
        expected = (FIXTURE_DIR / f"{name}.json").read_text(encoding="utf-8")
        assert _canonical_json(response.json()) == expected, (
            f"{name} backend response changed; regenerate with "
            "tools/msa_generate_page_api_fixtures.py"
        )
