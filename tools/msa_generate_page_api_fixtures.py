"""Generate deterministic frontend contract fixtures from synthetic backend APIs."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Protocol, cast

from fastapi.testclient import TestClient

from lottolab.interfaces.api.app import create_app

ENDPOINTS = {
    "strategies": "/api/v1/strategies",
    "strategy-overview": "/api/v1/strategy-overview",
    "strategy-evidence": "/api/v1/strategy-evidence",
    "strategy-matrix-structural": "/api/v1/strategy-matrix/structural",
    "layout-daily-539": "/api/v1/layout-win-probability/table?lottery=DAILY_539",
    "layout-power-lotto": "/api/v1/layout-win-probability/table?lottery=POWER_LOTTO",
}


class _Response(Protocol):
    def raise_for_status(self) -> None: ...

    def json(self) -> Any: ...


class _Client(Protocol):
    def get(self, url: str) -> _Response: ...


def main(output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    client = cast(_Client, TestClient(create_app()))
    for name, url in ENDPOINTS.items():
        response = client.get(url)
        response.raise_for_status()
        payload = json.loads(json.dumps(response.json(), ensure_ascii=False))
        (output_dir / f"{name}.json").write_text(
            json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )


if __name__ == "__main__":
    main(Path(sys.argv[1]))
