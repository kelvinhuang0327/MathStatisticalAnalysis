"""Generate deterministic frontend contract fixtures from synthetic backend APIs."""

from __future__ import annotations

import argparse
import hashlib
import json
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, cast
from unittest.mock import patch
from uuid import UUID

from fastapi.testclient import TestClient

from lottolab.application.p638_historical import P638RunPage, P638RunSummary
from lottolab.application.ports import (
    P638HistoricalQueryRepository,
    T539HistoricalQueryRepository,
)
from lottolab.application.t539_historical import T539RunPage, T539RunSummary
from lottolab.infrastructure.imports.csv_draws import PARSER_VERSION
from lottolab.infrastructure.persistence.draw_schema import (
    DATA_DIRECTORY_ENV,
    LocalDataPaths,
    resolve_local_data_paths,
)
from lottolab.infrastructure.persistence.replay_backfill_store import SQLiteBackfillStore
from lottolab.interfaces.api.app import create_app

ENDPOINTS = {
    "strategies": "/api/v1/strategies",
    "strategy-overview": "/api/v1/strategy-overview",
    "strategy-evidence": "/api/v1/strategy-evidence",
    "strategy-matrix-structural": "/api/v1/strategy-matrix/structural",
}
REPLAY_BACKFILL_ENDPOINT = (
    "replay-backfill-strategies",
    "/api/v1/replay-backfill/strategies?lottery_type=BIG_LOTTO&limit=1",
)
P638_RUNS_ENDPOINT = ("p638-runs", "/api/v1/p638-historical/runs?limit=1&offset=0")
T539_RUNS_ENDPOINT = ("t539-runs", "/api/v1/t539-historical/runs?limit=1&offset=0")
DRAW_HISTORY_ENDPOINT = ("draws", "/api/v1/draws?lottery_type=BIG_LOTTO&page=1&page_size=1")

DEFAULT_OUTPUT_DIR = Path(__file__).resolve().parents[1] / "frontend/src/api/__fixtures__"


class _Response(Protocol):
    status_code: int

    def json(self) -> Any: ...


class _Client(Protocol):
    def get(self, url: str) -> _Response: ...

    def post(self, url: str, *, json: Any) -> _Response: ...


def _canonical_json(value: Any) -> str:
    round_tripped = json.loads(json.dumps(value, ensure_ascii=False))
    return json.dumps(
        round_tripped, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ) + "\n"


def _fixture_p638_run() -> P638RunSummary:
    return P638RunSummary(
        run_id="synthetic-p638-run",
        import_identity_sha256="1" * 64,
        manifest_sha256="2" * 64,
        contract_version="p638-fixture-v1",
        source_run_id="synthetic-source-run",
        source_replay_sha256="3" * 64,
        source_draw_db_sha256="4" * 64,
        source_commit_oid="synthetic-commit",
        source_content_sha256="5" * 64,
        second_zone_ssot_version="synthetic-zone-v1",
        status="COMPLETE",
        started_at="2026-01-01T00:00:00Z",
        completed_at="2026-01-01T00:00:01Z",
        strategy_count=1,
        draw_count=1,
        complete_target_count=1,
        excluded_target_count=0,
        failed_target_count=0,
        ticket_count=1,
        first_draw_number="900000001",
        first_draw_date="2020-01-01",
        last_draw_number="900000001",
        last_draw_date="2020-01-01",
    )


class _P638RunRepository:
    def list_runs(self, *, limit: int, offset: int) -> P638RunPage:
        return P638RunPage((_fixture_p638_run(),), 1, limit, offset)


def _p638_factory() -> P638HistoricalQueryRepository:
    return cast(P638HistoricalQueryRepository, _P638RunRepository())


def _fixture_t539_run() -> T539RunSummary:
    return T539RunSummary(
        run_id="synthetic-t539-run",
        schema_version="t539-fixture-v1",
        lottery_type="DAILY_539",
        source_endpoint="synthetic-fixture",
        source_sha256="6" * 64,
        as_of_date="2026-01-01",
        adapter_source_commit="synthetic-commit",
        strategy_set_fingerprint="7" * 64,
        status="COMPLETE",
        strategy_count=1,
        draw_count=1,
        eligible_target_count=1,
        ticket_count=1,
        failure_count=0,
        first_draw_id="900000001",
        first_draw_date="2020-01-01",
        last_draw_id="900000001",
        last_draw_date="2020-01-01",
    )


class _T539RunRepository:
    def list_runs(self, *, limit: int, offset: int) -> T539RunPage:
        return T539RunPage((_fixture_t539_run(),), 1, limit, offset)


def _t539_factory() -> T539HistoricalQueryRepository:
    return cast(T539HistoricalQueryRepository, _T539RunRepository())


def backend_payloads() -> dict[str, Any]:
    """Capture stable, small responses through the real FastAPI route handlers."""
    payloads: dict[str, Any] = {}
    with TestClient(create_app()) as raw_client:
        client = cast(_Client, raw_client)
        for name, url in ENDPOINTS.items():
            response = client.get(url)
            if response.status_code != 200:
                raise RuntimeError(f"{name} returned HTTP {response.status_code}")
            payloads[name] = response.json()

    replay_store = cast(SQLiteBackfillStore, object())
    with TestClient(create_app(replay_backfill_store=replay_store)) as raw_client:
        replay_response = cast(_Client, raw_client).get(REPLAY_BACKFILL_ENDPOINT[1])
        if replay_response.status_code != 200:
            raise RuntimeError(
                f"{REPLAY_BACKFILL_ENDPOINT[0]} returned HTTP {replay_response.status_code}"
            )
        payloads[REPLAY_BACKFILL_ENDPOINT[0]] = replay_response.json()

    with TestClient(
        create_app(p638_historical_query_repository_factory=_p638_factory)
    ) as raw_client:
        response = cast(_Client, raw_client).get(P638_RUNS_ENDPOINT[1])
        if response.status_code != 200:
            raise RuntimeError(f"{P638_RUNS_ENDPOINT[0]} returned HTTP {response.status_code}")
        payloads[P638_RUNS_ENDPOINT[0]] = response.json()

    with TestClient(
        create_app(t539_historical_query_repository_factory=_t539_factory)
    ) as raw_client:
        response = cast(_Client, raw_client).get(T539_RUNS_ENDPOINT[1])
        if response.status_code != 200:
            raise RuntimeError(f"{T539_RUNS_ENDPOINT[0]} returned HTTP {response.status_code}")
        payloads[T539_RUNS_ENDPOINT[0]] = response.json()

    with tempfile.TemporaryDirectory(prefix="page-api-synthetic-") as temporary_root:
        paths: LocalDataPaths = resolve_local_data_paths(
            environ={DATA_DIRECTORY_ENV: str(Path(temporary_root).resolve() / "data")}
        )
        with TestClient(create_app(data_paths_provider=lambda: paths)) as raw_client:
            client = cast(_Client, raw_client)
            content = (
                "lottery_type,draw_number,draw_date,main_numbers,special_numbers,source\n"
                "BIG_LOTTO,900000001,2020-01-01,1|2|3|4|5|6,7,synthetic-fixture\n"
            )
            request = {
                "filename": "synthetic.csv",
                "csv_text": content,
                "expected_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                "parser_version": PARSER_VERSION,
                "conflict_policy": "REJECT",
            }
            with patch(
                "lottolab.infrastructure.persistence.repositories.uuid.uuid4",
                return_value=UUID("00000000-0000-0000-0000-000000000001"),
            ), patch(
                "lottolab.infrastructure.persistence.repositories._utc_now",
                return_value=datetime(2026, 1, 1, tzinfo=UTC),
            ):
                committed = client.post("/api/v1/draw-imports/commit", json=request)
            if committed.status_code != 200:
                raise RuntimeError(f"synthetic draw commit returned HTTP {committed.status_code}")
            response = client.get(DRAW_HISTORY_ENDPOINT[1])
            if response.status_code != 200:
                raise RuntimeError(
                    f"{DRAW_HISTORY_ENDPOINT[0]} returned HTTP {response.status_code}"
                )
            payloads[DRAW_HISTORY_ENDPOINT[0]] = response.json()
    return payloads


def main(output_dir: Path = DEFAULT_OUTPUT_DIR) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    for name, payload in backend_payloads().items():
        (output_dir / f"{name}.json").write_text(_canonical_json(payload), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output_dir", type=Path, nargs="?", default=DEFAULT_OUTPUT_DIR)
    main(parser.parse_args().output_dir)
