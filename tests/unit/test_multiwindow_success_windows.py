# pyright: reportUnknownMemberType=false
# pyright: reportUnknownParameterType=false
# pyright: reportUnknownVariableType=false

from __future__ import annotations

import base64
import gzip
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from threading import Lock
from time import sleep
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Response as HttpResponse

from lottolab.application.historical_success_random_baseline import (
    HistoricalSuccessExactRational,
    binomial_upper_tail,
)
from lottolab.application.multiwindow_success_windows import (
    ExactRational,
    MultiWindowSource,
    MultiWindowSuccessQueryError,
    MultiWindowSuccessResultsUnavailableError,
    StrategySource,
    TargetOutcome,
    WindowKind,
    WindowStatus,
    analyze_multiwindow_success_windows,
    exact_binomial_upper_tail,
    source_with_default_null_contract,
)
from lottolab.infrastructure.persistence.multiwindow_success_windows_repositories import (
    SQLiteMultiWindowSuccessSourceReader,
)
from lottolab.infrastructure.persistence.multiwindow_success_windows_result_cache import (
    MultiWindowSuccessWindowsResultCache,
)
from lottolab.interfaces.api.app import create_app
from lottolab.interfaces.api.multiwindow_success_windows import (
    create_multiwindow_success_windows_router,
)


def _source(
    lottery_type: str,
    observation_count: int,
    *,
    native_ticket_count: int = 1,
    winning_positions: frozenset[int] = frozenset(),
):
    observations = tuple(
        TargetOutcome(
            target_id=str(index + 1),
            target_date=f"2020-01-{(index % 28) + 1:02d}",
            cutoff_draw_id=None if index == 0 else str(index),
            cutoff_draw_date=None if index == 0 else "2020-01-01",
            target_order=index,
            cutoff_order=None if index == 0 else index - 1,
            native_ticket_count=native_ticket_count,
            ticket_count=native_ticket_count,
            winning_ticket_count=1 if index in winning_positions else 0,
            tier_counts=(
                (("THIRD", 3, 1),)
                if lottery_type == "DAILY_539" and index in winning_positions
                else (("EIGHTH", 8, 1),)
                if lottery_type == "POWER_LOTTO" and index in winning_positions
                else ()
            ),
        )
        for index in range(observation_count)
    )
    strategy = StrategySource(
        strategy_id="test_strategy",
        strategy_version="v1",
        native_ticket_count=native_ticket_count,
        min_history=0,
        observations=observations,
    )
    source = source_with_default_null_contract(
        lottery_type=lottery_type,
        run_id="TEST_RUN",
        schema_version="test-schema",
        source_sha256="source-sha",
        source_commit="source-commit",
        strategy_set_fingerprint="strategy-fingerprint",
        status="COMPLETE",
        draw_count=observation_count,
        strategies=(strategy,),
        source_authority="TEST_READ_ONLY_SOURCE",
    )
    selection_end = "115000102" if lottery_type == "DAILY_539" else "114000065"
    return replace(source, selection_end_draw_id=selection_end)


def _selection_ends(path: Path) -> Path:
    path.write_text(
        json.dumps(
            {
                "BIG_LOTTO": {"selection_end": "115000011"},
                "DAILY_539": {"selection_end": "115000102"},
                "POWER_LOTTO": {"selection_end": "114000065"},
            }
        ),
        encoding="utf-8",
    )
    return path


def test_null_oracles_match_exact_game_combinatorics() -> None:
    t539 = analyze_multiwindow_success_windows(_source("DAILY_539", 1)).null_contract
    p638 = analyze_multiwindow_success_windows(_source("POWER_LOTTO", 1)).null_contract

    assert (t539.legal_ticket_count, t539.any_prize_ticket_count) == (575_757, 65_621)
    assert (
        t539.single_ticket_any_prize_probability.numerator,
        t539.single_ticket_any_prize_probability.denominator,
    ) == (65_621, 575_757)
    assert (p638.legal_ticket_count, p638.any_prize_ticket_count) == (22_085_448, 2_602_320)
    assert (
        p638.single_ticket_any_prize_probability.numerator,
        p638.single_ticket_any_prize_probability.denominator,
    ) == (15_490, 131_461)


def test_recurrence_tail_is_exactly_equal_to_reference_tail() -> None:
    for observation_count in range(1, 16):
        for observed_success_count in range(observation_count + 1):
            probability = Fraction(3, 11)
            optimized = exact_binomial_upper_tail(
                observation_count,
                observed_success_count,
                ExactRational.from_fraction(probability),
            )
            reference = binomial_upper_tail(
                observation_count,
                observed_success_count,
                HistoricalSuccessExactRational.from_fraction(probability),
            )
            assert optimized.as_fraction() == reference.as_fraction()


def test_windows_use_latest_targets_and_mark_short_history_explicitly() -> None:
    analysis = analyze_multiwindow_success_windows(
        _source("DAILY_539", 800, winning_positions=frozenset({799}))
    )
    rows = {row.window_kind: row for row in analysis.rows}

    assert analysis.family_size == 4
    assert rows[WindowKind.FULL_HISTORY].actual_target_count == 800
    assert rows[WindowKind.LONG_750].actual_target_count == 750
    assert rows[WindowKind.MEDIUM_300].actual_target_count == 300
    assert rows[WindowKind.SHORT_50].actual_target_count == 50
    assert rows[WindowKind.SHORT_50].first_target_id == "751"
    assert rows[WindowKind.SHORT_50].last_target_id == "800"
    assert rows[WindowKind.SHORT_50].status is WindowStatus.COMPLETE
    assert rows[WindowKind.SHORT_50].observed_winning_target_count == 1
    assert all(row.by_adjusted_p_value is not None for row in analysis.rows)

    short_history = analyze_multiwindow_success_windows(_source("DAILY_539", 40))
    short_rows = {row.window_kind: row for row in short_history.rows}
    assert short_rows[WindowKind.FULL_HISTORY].status is WindowStatus.COMPLETE
    assert short_rows[WindowKind.LONG_750].status is WindowStatus.INSUFFICIENT_WINDOW_HISTORY
    assert short_rows[WindowKind.MEDIUM_300].status is WindowStatus.INSUFFICIENT_WINDOW_HISTORY
    assert short_rows[WindowKind.SHORT_50].status is WindowStatus.INSUFFICIENT_WINDOW_HISTORY
    assert short_rows[WindowKind.SHORT_50].raw_p_value is None
    assert short_rows[WindowKind.SHORT_50].by_adjusted_p_value is not None
    assert all(item.relation.value == "UNAVAILABLE" for item in short_history.stability)


class _FakeReader:
    def __init__(self, source: MultiWindowSource) -> None:
        self.source = source

    def load_source(self, run_id: str) -> MultiWindowSource | None:
        return self.source if run_id == self.source.run_id else None


def test_api_exposes_lazy_200_404_and_503_routes() -> None:
    source = _source("DAILY_539", 55)
    app = create_app(
        t539_multiwindow_success_source_reader_factory=lambda: _FakeReader(source),
    )
    client = TestClient(app)

    response = client.get("/api/v1/t539-historical/runs/TEST_RUN/success-windows")
    assert response.status_code == 200
    payload = cast(dict[str, Any], response.json())
    assert payload["event"] == "OFFICIAL_ANY_PRIZE_TARGET_SUCCESS"
    assert payload["family_size"] == 4
    assert payload["promotion_allowed"] is False
    assert payload["rows"][0]["status"] == "COMPLETE"
    assert payload["rows"][0]["null_portfolio_probability"]["numerator"] is None
    assert payload["rows"][0]["null_portfolio_probability"]["denominator"] is None
    assert isinstance(payload["rows"][0]["null_portfolio_probability"]["decimal_18"], str)

    exact_response = client.get(
        "/api/v1/t539-historical/runs/TEST_RUN/success-windows?exact=true"
    )
    assert exact_response.status_code == 200
    exact_payload = cast(dict[str, Any], exact_response.json())
    assert isinstance(exact_payload["rows"][0]["null_portfolio_probability"]["numerator"], str)
    assert isinstance(exact_payload["rows"][0]["null_portfolio_probability"]["denominator"], str)
    assert exact_payload["rows"][0]["null_portfolio_probability"]["decimal_18"] == payload[
        "rows"
    ][0]["null_portfolio_probability"]["decimal_18"]
    assert response.headers["content-encoding"] == "gzip"
    assert "displayed_exact_rational_binary" in payload
    exact_fields = (
        ("observed_winning_target_rate", "observed_winning_target_rate_exact_ref"),
        ("observed_ticket_winning_rate", "observed_ticket_winning_rate_exact_ref"),
        ("null_single_ticket_probability", "null_single_ticket_probability_exact_ref"),
        ("null_portfolio_probability", "null_portfolio_probability_exact_ref"),
        ("by_adjusted_p_value", "by_adjusted_p_value_exact_ref"),
    )
    for field_name, reference_name in exact_fields:
        packed_row = next(row for row in payload["rows"] if row[reference_name] is not None)
        exact_row = next(
            row
            for row in exact_payload["rows"]
            if (row["strategy_id"], row["strategy_version"], row["window_kind"])
            == (
                packed_row["strategy_id"],
                packed_row["strategy_version"],
                packed_row["window_kind"],
            )
        )
        numerator, denominator = payload["displayed_exact_rational_binary"][
            packed_row[reference_name]
        ]
        assert packed_row[field_name]["numerator"] is None
        assert packed_row[field_name]["denominator"] is None
        assert int.from_bytes(base64.b64decode(numerator), "big") == int(
            exact_row[field_name]["numerator"]
        )
        assert int.from_bytes(base64.b64decode(denominator), "big") == int(
            exact_row[field_name]["denominator"]
        )
    assert "displayed_exact_rational_binary" not in exact_payload
    assert all(
        reference_name not in row
        for row in exact_payload["rows"]
        for _, reference_name in exact_fields
    )
    assert len(cast(bytes, response.content)) < 100_000

    assert (
        client.get("/api/v1/t539-historical/runs/UNKNOWN/success-windows").status_code == 404
    )
    assert (
        TestClient(create_app())
        .get("/api/v1/p638-historical/current-runs/TEST_RUN/success-windows")
        .status_code
        == 503
    )


def test_compact_and_exact_api_keep_tiny_and_missing_p_values_unambiguous() -> None:
    tiny_source = _source(
        "DAILY_539", 800, winning_positions=frozenset(range(800))
    )
    tiny_app = create_app(
        t539_multiwindow_success_source_reader_factory=lambda: _FakeReader(tiny_source)
    )
    tiny_client = TestClient(tiny_app)
    compact = tiny_client.get("/api/v1/t539-historical/runs/TEST_RUN/success-windows")
    exact = tiny_client.get(
        "/api/v1/t539-historical/runs/TEST_RUN/success-windows?exact=true"
    )
    assert compact.status_code == exact.status_code == 200
    compact_rows = cast(dict[str, Any], compact.json())["rows"]
    exact_rows = cast(dict[str, Any], exact.json())["rows"]
    compact_row = next(row for row in compact_rows if row["window_kind"] == "FULL_HISTORY")
    exact_row = next(row for row in exact_rows if row["window_kind"] == "FULL_HISTORY")
    assert compact_row["raw_p_value"]["numerator"] is None
    assert compact_row["raw_p_value"]["denominator"] is None
    assert exact_row["raw_p_value"]["numerator"] != "0"
    assert exact_row["raw_p_value"]["decimal_18"] == "0.000000000000000000"

    empty_source = _source("DAILY_539", 0)
    empty_app = create_app(
        t539_multiwindow_success_source_reader_factory=lambda: _FakeReader(empty_source)
    )
    empty = TestClient(empty_app).get("/api/v1/t539-historical/runs/TEST_RUN/success-windows")
    assert empty.status_code == 200
    empty_rows = empty.json()["rows"]
    assert all(row["raw_p_value"] is None for row in empty_rows)
    assert all(
        row["by_adjusted_p_value"] is None
        or (
            row["by_adjusted_p_value"]["numerator"] is None
            and row["by_adjusted_p_value"]["denominator"] is None
        )
        for row in empty_rows
    )


def test_cached_and_uncached_response_bytes_match_and_concurrent_request_computes_once(
    tmp_path: Path,
) -> None:
    database = tmp_path / "replay.sqlite"
    database.write_bytes(b"SQLite format 3\x00" + b"\x00" * 84)
    source = _source("DAILY_539", 1)
    count_lock = Lock()
    load_count = 0

    ends_path = _selection_ends(tmp_path / "holdout-boundaries.json")

    class _CacheableReader(_FakeReader):
        def __init__(
            self, selected_source: MultiWindowSource, database_path: Path, ends_file: Path
        ) -> None:
            super().__init__(selected_source)
            self.database = database_path
            self.lottery_type = "DAILY_539"
            self.selection_ends_path = ends_file

        def load_source(self, run_id: str) -> MultiWindowSource | None:
            nonlocal load_count
            with count_lock:
                load_count += 1
            sleep(0.05)
            return super().load_source(run_id)

    def reader_factory() -> _CacheableReader:
        return _CacheableReader(source, database, ends_path)
    cache = MultiWindowSuccessWindowsResultCache(
        tmp_path / "saved-results",
        program_digest=lambda: "test-program",
    )
    baseline_app = FastAPI()
    baseline_app.include_router(
        create_multiwindow_success_windows_router(
            reader_factory, None, cache_enabled=False
        )
    )
    cached_app = FastAPI()
    cached_app.include_router(
        create_multiwindow_success_windows_router(reader_factory, None, result_cache=cache)
    )
    path = "/api/v1/t539-historical/runs/TEST_RUN/success-windows"
    baseline = TestClient(baseline_app).get(path)
    assert baseline.status_code == 200
    baseline_body = cast(bytes, baseline.content)
    load_count = 0

    client = TestClient(cached_app)

    def send_request(url: str) -> HttpResponse:
        return cast(HttpResponse, client.get(url))

    with ThreadPoolExecutor(max_workers=6) as executor:
        futures = [executor.submit(send_request, path) for _index in range(6)]
        responses = tuple(future.result() for future in futures)

    assert all(response.status_code == 200 for response in responses)
    assert all(response.content == baseline_body for response in responses)
    assert load_count == 1
    assert len(tuple((tmp_path / "saved-results").glob("mwsw2-*.json"))) == 1
    compact_paths = tuple((tmp_path / "saved-results").glob("mwsw-compact1-*.gz"))
    assert len(compact_paths) == 1
    compact_bytes = compact_paths[0].read_bytes()
    assert gzip.decompress(compact_bytes) == baseline_body
    compact_paths[0].write_bytes(b"broken gzip")
    repaired = client.get(path)
    assert repaired.status_code == 200
    assert repaired.content == baseline_body
    assert gzip.decompress(compact_paths[0].read_bytes()) == baseline_body
    assert load_count == 1

    exact_baseline = client.get(f"{path}?exact=true")
    exact_cached = client.get(f"{path}?exact=true")
    assert exact_baseline.status_code == exact_cached.status_code == 200
    assert exact_baseline.content == exact_cached.content
    assert isinstance(exact_baseline.json()["rows"][0]["raw_p_value"]["numerator"], str)


def test_404_422_and_503_responses_are_not_saved(tmp_path: Path) -> None:
    database = tmp_path / "replay.sqlite"
    database.write_bytes(b"SQLite format 3\x00" + b"\x00" * 84)
    cache_dir = tmp_path / "saved-results"
    cache = MultiWindowSuccessWindowsResultCache(
        cache_dir,
        program_digest=lambda: "test-program",
    )
    mode = ["not-found"]
    ends_path = _selection_ends(tmp_path / "holdout-boundaries.json")

    class _CacheableErrorReader:
        def __init__(self, database_path: Path, ends_file: Path) -> None:
            self.database = database_path
            self.lottery_type = "DAILY_539"
            self.selection_ends_path = ends_file

        def load_source(self, run_id: str) -> MultiWindowSource | None:
            if mode[0] == "unavailable":
                raise MultiWindowSuccessQueryError("reader unavailable")
            return None

    app = FastAPI()
    app.include_router(
        create_multiwindow_success_windows_router(
            lambda: _CacheableErrorReader(database, ends_path), None, result_cache=cache
        )
    )
    client = TestClient(app)
    base = "/api/v1/t539-historical/runs"

    assert client.get(f"{base}/MISSING/success-windows").status_code == 404
    mode[0] = "unavailable"
    assert client.get(f"{base}/UNAVAILABLE/success-windows").status_code == 503
    assert client.get(f"{base}/{'x' * 129}/success-windows").status_code == 422
    assert not cache_dir.exists() or not tuple(cache_dir.glob("mwsw2-*.json"))


def test_openapi_declares_both_success_window_paths_without_calling_factories() -> None:
    def fail_factory():
        raise AssertionError("reader factory must stay lazy")

    app = create_app(
        t539_multiwindow_success_source_reader_factory=fail_factory,
        p638_multiwindow_success_source_reader_factory=fail_factory,
    )
    paths = app.openapi()["paths"]
    assert "/api/v1/t539-historical/runs/{run_id}/success-windows" in paths
    assert "/api/v1/p638-historical/current-runs/{run_id}/success-windows" in paths


def test_reader_fails_closed_when_selection_boundary_is_missing(tmp_path: Path) -> None:
    reader = SQLiteMultiWindowSuccessSourceReader(
        tmp_path / "unused.sqlite",
        "DAILY_539",
        selection_ends_path=tmp_path / "missing-boundaries.json",
    )

    with pytest.raises(MultiWindowSuccessResultsUnavailableError):
        reader.load_source("TEST_RUN")
