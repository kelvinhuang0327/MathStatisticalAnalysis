from __future__ import annotations

import hashlib
import importlib.util
import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from tools import msa_forward_issue

from lottolab.application.live_forecast_issuance import (
    PreDrawIssuanceRejected,
    issue_live_forecast_pre_draw,
    preflight_live_forecast_issuance,
    recompute_witness_digest_sha256,
)
from lottolab.domain.research_live_forecast import LiveForecastInput
from lottolab.infrastructure import b649_live_forecast
from lottolab.infrastructure.b649_v6_native_input_adapter_candidate import adapt_native_input
from lottolab.infrastructure.imports.csv_draws import parse_draw_csv
from lottolab.infrastructure.persistence.draw_schema import (
    LocalDataPaths,
)
from lottolab.infrastructure.persistence.draw_schema import (
    initialize_schema as initialize_draw_schema,
)
from lottolab.infrastructure.persistence.draw_schema import (
    open_database as open_draw_database,
)
from lottolab.infrastructure.persistence.repositories import SQLiteDrawDataRepository
from lottolab.infrastructure.persistence.research_repository import SQLiteResearchRepository
from lottolab.infrastructure.persistence.research_schema import (
    RESEARCH_DATABASE_FILENAME,
    ResearchDataPaths,
)
from lottolab.infrastructure.persistence.research_schema import (
    open_database as open_research_database,
)
from lottolab.infrastructure.pre_outcome_target_operational import (
    OFFICIAL_DRAW_PROVIDER_ID,
    OFFICIAL_DRAW_PROVIDER_VERSION,
    SQLiteOfficialOutcomePresenceProbe,
)

_NOW = datetime(2030, 1, 5, 11, 0, tzinfo=UTC)


def _forecast() -> LiveForecastInput:
    fixture_path = Path(__file__).with_name("test_b649_v6_native_service_adapter.py")
    spec = importlib.util.spec_from_file_location("msa_v6_synthetic_fixture", fixture_path)
    if spec is None or spec.loader is None:
        raise RuntimeError("synthetic v6 fixture could not be loaded")
    fixture_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture_module)
    builder_value = vars(fixture_module).get("_build_synthetic_fixture")
    if not callable(builder_value):
        raise RuntimeError("synthetic v6 fixture builder is unavailable")
    build_fixture = cast(Callable[[], tuple[dict[str, Any], dict[str, Any]]], builder_value)
    native, provenance = build_fixture()
    forecast = adapt_native_input(native, provenance)
    binder_value = vars(b649_live_forecast).get("_bind_native_input_to_store")
    if not callable(binder_value):
        raise RuntimeError("synthetic v6 store binder is unavailable")
    bind_for_store = cast(Callable[[LiveForecastInput], LiveForecastInput], binder_value)
    return bind_for_store(forecast)


def _draw_paths(tmp_path: Path, forecast: LiveForecastInput) -> LocalDataPaths:
    directory = tmp_path / "synthetic-draws"
    paths = LocalDataPaths(directory, directory / "lottolab.db")
    initialize_draw_schema(paths)
    target = forecast.target
    target_date = str(target["target_draw_date"])
    run_id = "synthetic-official-absence-audit"
    completed = "2030-01-05T10:30:00.000000Z"
    with open_draw_database(paths, read_only=False) as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            """
            INSERT INTO ingestion_runs (
                id, operation_type, status, lottery_type, source_filename,
                source_sha256, parser_version, total_count, inserted_count,
                skipped_count, conflict_count, failed_count, first_draw_number,
                last_draw_number, started_at, completed_at, error_summary
            ) VALUES (?, 'MANUAL_SYNC', 'SUCCESS', 'BIG_LOTTO', ?, ?, ?, 0, 0, 0, 0, 0,
                      NULL, NULL, ?, ?, NULL)
            """,
            (
                run_id,
                "synthetic-presence-audit.json",
                hashlib.sha256(run_id.encode()).hexdigest(),
                "synthetic-v1",
                completed,
                completed,
            ),
        )
        connection.execute(
            """
            INSERT INTO ingestion_run_context (
                ingestion_run_id, trigger, provider, provider_version,
                requested_start, requested_end, resolved_start, resolved_end,
                fetched_count
            ) VALUES (?, 'MANUAL_SYNC', ?, ?, ?, ?, NULL, NULL, 0)
            """,
            (
                run_id,
                OFFICIAL_DRAW_PROVIDER_ID,
                OFFICIAL_DRAW_PROVIDER_VERSION,
                target_date,
                target_date,
            ),
        )
        connection.commit()
    return paths


def _research_repository(tmp_path: Path) -> tuple[SQLiteResearchRepository, ResearchDataPaths]:
    directory = tmp_path / "synthetic-research"
    paths = ResearchDataPaths(directory, directory / RESEARCH_DATABASE_FILENAME)
    return SQLiteResearchRepository(paths), paths


def _research_live_counts(paths: ResearchDataPaths) -> dict[str, int]:
    with open_research_database(paths, read_only=True) as connection:
        return {
            table: int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in (
                "research_live_forecast_versions",
                "research_live_forecast_current_pointer",
                "research_runs",
            )
        }


def _insert_target_outcome(paths: LocalDataPaths, forecast: LiveForecastInput) -> None:
    target = forecast.target
    draw_number = str(target["target_draw_number"])
    draw_date = str(target["target_draw_date"])
    content = (
        "LOTTERY_TYPE,DRAW_NUMBER,DRAW_DATE,MAIN_NUMBERS,SPECIAL_NUMBERS,SOURCE_NAME\n"
        f"BIG_LOTTO,{draw_number},{draw_date},1|2|3|4|5|6,7,synthetic\n"
    )
    parsed = parse_draw_csv(content, filename="synthetic-outcome.csv")
    assert parsed.is_valid, parsed.errors
    result = SQLiteDrawDataRepository(paths).apply_valid_import(parsed)
    assert result.inserted_count == 1


def test_schema_v6_predraw_commit_emits_offline_recomputable_witness(tmp_path: Path) -> None:
    forecast = _forecast()
    draw_paths = _draw_paths(tmp_path, forecast)
    probe = SQLiteOfficialOutcomePresenceProbe(draw_paths)
    repository, research_paths = _research_repository(tmp_path)
    issued = issue_live_forecast_pre_draw(
        forecast,
        repository=repository,
        presence_probe=probe,
        clock=lambda: _NOW,
    )

    assert issued.commit.version == 1
    assert issued.commit.idempotent is False
    witness = issued.witness
    assert witness.generation_started_at == "2030-01-05T10:00:00.000000Z"
    assert witness.committed_at == "2030-01-05T11:00:00.000000Z"
    assert witness.pre_draw_cutoff_verified is True
    assert witness.witness_level == "LOCAL_DB_SEALED_PRE_DRAW"
    assert recompute_witness_digest_sha256(witness) == witness.witness_digest_sha256
    with open_research_database(research_paths, read_only=True) as connection:
        row = connection.execute(
            """SELECT version, run_id, generation_started_at, committed_at,
                      provenance_envelope_sha256
               FROM research_live_forecast_versions"""
        ).fetchone()
    assert row == (
        witness.version,
        witness.run_id,
        witness.generation_started_at,
        witness.committed_at,
        witness.provenance_envelope_sha256,
    )


@pytest.mark.parametrize("failure", ["outcome_present", "at_cutoff"])
def test_present_outcome_and_cutoff_reject_without_research_rows(
    tmp_path: Path,
    failure: str,
) -> None:
    forecast = _forecast()
    draw_paths = _draw_paths(tmp_path, forecast)
    if failure == "outcome_present":
        _insert_target_outcome(draw_paths, forecast)

        def issue_clock() -> datetime:
            return _NOW

    else:

        def issue_clock() -> datetime:
            return datetime.fromisoformat(
                str(forecast.target["scheduled_at"]).replace("Z", "+00:00")
            ).astimezone(UTC)
    probe = SQLiteOfficialOutcomePresenceProbe(draw_paths)
    repository, research_paths = _research_repository(tmp_path)

    with pytest.raises(PreDrawIssuanceRejected):
        issue_live_forecast_pre_draw(
            forecast,
            repository=repository,
            presence_probe=probe,
            clock=issue_clock,
        )

    assert _research_live_counts(research_paths) == {
        "research_live_forecast_versions": 0,
        "research_live_forecast_current_pointer": 0,
        "research_runs": 0,
    }


def _forecast_document(forecast: LiveForecastInput) -> dict[str, object]:
    original: dict[str, object] = {}
    for key, value in forecast.original.items():
        if key.endswith("_at"):
            original[key] = value
        else:
            original[key] = json.loads(cast(str, value))
    return {
        "request_id": forecast.request_id,
        "request_sha256": forecast.request_sha256,
        "source_locator": forecast.source_locator,
        "target": forecast.target,
        "payload": json.loads(forecast.payload_bytes),
        "original": original,
        "missing_provenance": json.loads(forecast.missing_provenance_json),
    }


def test_cli_dry_run_validates_without_creating_research_database(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    forecast = _forecast()
    draw_paths = _draw_paths(tmp_path, forecast)
    request_path = tmp_path / "forecast.json"
    request_path.write_text(json.dumps(_forecast_document(forecast)), encoding="utf-8")
    research_path = tmp_path / "must-not-exist.db"

    code = msa_forward_issue.main(
        [
            "--forecast",
            str(request_path),
            "--draw-data-dir",
            str(draw_paths.data_directory),
            "--research-db",
            str(research_path),
            "--dry-run",
        ],
        clock=lambda: _NOW,
    )

    captured = capsys.readouterr()
    assert code == 0, captured.err
    output = json.loads(captured.out)
    assert output["mode"] == "DRY_RUN"
    assert output["write_performed"] is False
    assert output["preflight"]["canonical_ticket_count"] > 0
    assert not research_path.exists()


def test_cli_rejects_formal_data_write_without_confirmation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    project_root = tmp_path / "project"
    formal_database = project_root / "data" / "databases" / "lottolab_research.db"
    monkeypatch.setattr(msa_forward_issue, "canonical_project_root", lambda: project_root)

    code = msa_forward_issue.main(
        [
            "--forecast",
            str(tmp_path / "not-read.json"),
            "--draw-data-dir",
            str(tmp_path / "not-opened-draw-data"),
            "--research-db",
            str(formal_database),
            "--issue",
        ]
    )

    result = json.loads(capsys.readouterr().err)
    assert code == 2
    assert "formal data/" in result["reason"]
    assert not formal_database.exists()


def test_preflight_rejects_missing_absence_evidence_without_writes(tmp_path: Path) -> None:
    forecast = _forecast()
    draw_paths = tmp_path / "missing-evidence"
    draw_paths.mkdir()
    paths = LocalDataPaths(draw_paths, draw_paths / "lottolab.db")
    probe = SQLiteOfficialOutcomePresenceProbe(paths)

    with pytest.raises(RuntimeError):
        preflight_live_forecast_issuance(forecast, presence_probe=probe, clock=lambda: _NOW)
