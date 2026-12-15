"""Read-only SQLite sources for the forward weekly report (``msa_forward_weekly_report``).

``lottolab.application.forward_weekly_report`` reads settlement JSON/JSONL logs only.
These adapters add the two database-backed sources the report also accepts:

* ``read_logged_observations``: settlement logs checked against the immutable
  forecast versions in a research database (each version must exist, have the same
  target date and have been committed before its draw cutoff) and against an official
  draw database (records whose target draw is past the latest readable draw are
  skipped).
* ``read_database_observations``: settles every eligible immutable forecast version
  straight from the research and draw databases.

Both open the databases with ``mode=ro`` and ``PRAGMA query_only``; nothing is written.
Draws are read only up to ``draw_upper_bound`` for each lottery, so hold-out draws stay
unreadable. This lives under ``tools`` because production ``src`` code may run research
SQL only inside the research schema and repository modules, and the repository needs a
migrated research database.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

from lottolab.application.forward_weekly_report import (
    LOTTERIES,
    ForwardObservation,
    ForwardReportError,
    load_observations,
    observation_from_record,
)
from lottolab.application.holdout.promotion import draw_upper_bound
from lottolab.application.holdout.read_guard import HoldoutReadError, assert_no_reserved_draws
from lottolab.application.live_forecast_settlement import (
    ForecastSettlementError,
    ForecastVersionKey,
    LiveForecastSettlement,
    settle_live_forecast_version,
)
from lottolab.application.structural_forward_log import draw_cutoff
from lottolab.infrastructure.persistence.research_repository import SQLiteResearchRepository

_VERSION_COLUMNS = (
    "lottery_type, target_draw_number, forecast_stream_id, version, target_draw_date, committed_at"
)


def _text(value: object, field: str) -> str:
    if type(value) is not str or not value:
        raise ForwardReportError(f"{field} must be a non-empty string")
    return value


def _connect_read_only(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only = ON")
    connection.execute("BEGIN")
    return connection


def _resolve(path: Path, option: str) -> Path:
    try:
        return path.expanduser().resolve(strict=True)
    except OSError as error:
        raise ForwardReportError(f"{option} must be an existing SQLite database") from error


def was_committed_before_draw(committed_at: object, target_draw_date: object) -> bool:
    timestamp = _text(committed_at, "committed_at")
    try:
        committed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        cutoff = draw_cutoff(_text(target_draw_date, "target_draw_date"))
    except ValueError as error:
        raise ForwardReportError("forecast commit or target date is invalid") from error
    if committed.tzinfo is None or committed.utcoffset() is None:
        raise ForwardReportError("committed_at must include a timezone")
    return committed < cutoff


def latest_draw_by_lottery(draw_database: Path) -> dict[str, int]:
    """Latest readable draw number per lottery, bounded by ``draw_upper_bound``."""
    connection: sqlite3.Connection | None = None
    latest: dict[str, int] = {}
    try:
        connection = _connect_read_only(_resolve(draw_database, "--draw-db"))
        for lottery_type in LOTTERIES:
            upper_bound = draw_upper_bound(lottery_type)
            if upper_bound is None:
                raise ForwardReportError(f"--draw-db has no draw bound for {lottery_type}")
            rows = connection.execute(
                """
                SELECT lottery_type, draw_number
                FROM draws
                WHERE lottery_type = ? AND CAST(draw_number AS INTEGER) <= ?
                """,
                (lottery_type, upper_bound),
            ).fetchall()
            try:
                assert_no_reserved_draws(
                    lottery_type,
                    [row["draw_number"] for row in rows],
                    entry_point="tools/forward_weekly_report_sources.py",
                )
            except HoldoutReadError as error:
                raise ForwardReportError(str(error)) from error
            for row in rows:
                lottery_value: object = row["lottery_type"]
                draw_value: object = row["draw_number"]
                if type(lottery_value) is not str or type(draw_value) is not str:
                    raise ForwardReportError("draws contains an invalid lottery/draw identity")
                try:
                    draw_number = int(draw_value)
                except ValueError as error:
                    raise ForwardReportError("draws contains a non-numeric draw number") from error
                latest[lottery_value] = max(draw_number, latest.get(lottery_value, -1))
    except (sqlite3.Error, OSError) as error:
        raise ForwardReportError("--draw-db must contain readable draw records") from error
    finally:
        if connection is not None:
            connection.close()
    return latest


def _forecast_versions(research_path: Path) -> list[tuple[str, str, str, int, str, object]]:
    connection: sqlite3.Connection | None = None
    try:
        connection = _connect_read_only(research_path)
        rows = connection.execute(
            f"SELECT {_VERSION_COLUMNS} FROM research_live_forecast_versions "
            "ORDER BY lottery_type, target_draw_number, forecast_stream_id, version"
        ).fetchall()
    except (sqlite3.Error, OSError) as error:
        raise ForwardReportError(
            "--research-db must contain immutable forecast-version records"
        ) from error
    finally:
        if connection is not None:
            connection.close()
    versions: list[tuple[str, str, str, int, str, object]] = []
    for row in rows:
        version: object = row["version"]
        if type(version) is not int:
            raise ForwardReportError("research forecast version must be an integer")
        versions.append(
            (
                _text(row["lottery_type"], "research forecast lottery_type"),
                _text(row["target_draw_number"], "research forecast target_draw_number"),
                _text(row["forecast_stream_id"], "research forecast forecast_stream_id"),
                version,
                _text(row["target_draw_date"], "research forecast target_draw_date"),
                row["committed_at"],
            )
        )
    return versions


def read_logged_observations(
    log_dir: Path, research_database: Path, draw_database: Path
) -> list[ForwardObservation]:
    """Settlement logs whose forecast versions are verified as committed before the draw."""
    observations = load_observations(log_dir)
    research_path = _resolve(research_database, "--research-db")
    metadata = {
        (lottery, draw, stream, version): (target_date, committed_at)
        for lottery, draw, stream, version, target_date, committed_at in _forecast_versions(
            research_path
        )
    }
    latest_draws = latest_draw_by_lottery(draw_database)
    verified: list[ForwardObservation] = []
    for item in observations:
        found = metadata.get(
            (item.lottery_type, item.target_draw_number, item.forecast_stream_id, item.version)
        )
        if found is None:
            raise ForwardReportError(
                "settlement log does not match an immutable forecast version: "
                f"{item.lottery_type}/{item.target_draw_number}/v{item.version}"
            )
        target_date, committed_at = found
        if target_date != item.draw_date.isoformat():
            raise ForwardReportError("settlement target date does not match its forecast version")
        if not was_committed_before_draw(committed_at, target_date):
            raise ForwardReportError(
                "settlement log references a forecast committed after its draw cutoff"
            )
        latest = latest_draws.get(item.lottery_type)
        if latest is None or int(item.target_draw_number) > latest:
            continue
        verified.append(item)
    return verified


def read_database_observations(
    research_database: Path, draw_database: Path | None = None
) -> list[ForwardObservation]:
    """Settle every pre-draw immutable forecast version whose draw is readable.

    ``draw_database`` defaults to the research database (one file holding both).
    """
    research_path = _resolve(research_database, "--research-db")
    draw_path = research_path if draw_database is None else _resolve(draw_database, "--draw-db")
    latest_draws = latest_draw_by_lottery(draw_path)
    keys: list[ForecastVersionKey] = []
    for lottery, draw, stream, version, target_date, committed_at in _forecast_versions(
        research_path
    ):
        if not was_committed_before_draw(committed_at, target_date):
            continue
        latest = latest_draws.get(lottery)
        if latest is None:
            continue
        try:
            if int(draw) > latest:
                continue
            keys.append(
                ForecastVersionKey(
                    lottery_type=lottery,
                    target_draw_number=draw,
                    forecast_stream_id=stream,
                    version=version,
                )
            )
        except ValueError as error:
            raise ForwardReportError("research forecast key is malformed") from error
    if not keys:
        return []
    try:
        repository = SQLiteResearchRepository.for_existing_database(research_path)
    except (OSError, ValueError) as error:
        raise ForwardReportError("could not open immutable forecast records") from error
    observations: list[ForwardObservation] = []
    for key in keys:
        try:
            settlement: LiveForecastSettlement = settle_live_forecast_version(
                forecast_repository=repository, draw_db=draw_path, key=key
            )
        except (ForecastSettlementError, OSError, ValueError) as error:
            raise ForwardReportError(
                f"could not settle {key.lottery_type}/{key.target_draw_number}/v{key.version}"
            ) from error
        observations.append(observation_from_record(settlement.to_dict(), "--db settlement"))
    return observations
