"""Forward weekly report: tests moved from the retired ``msa_weekly_forward_report`` (#739).

The hand-calculated weekly numbers, database sources and pre-draw checks that #739 tested
now run against ``lottolab.application.forward_weekly_report``, the database adapters in
``tools/forward_weekly_report_sources.py`` and the kept command
``tools/msa_forward_weekly_report.py``. #739's per-week (non-cumulative) rates are the
report's ``week_*`` fields; its ``OUTCOME_UNAVAILABLE`` cell status is ``ONLY_MISSING``.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterator
from fractions import Fraction
from pathlib import Path
from typing import cast

import pytest
from tools import forward_weekly_report_sources as sources
from tools import msa_forward_weekly_report as cli

from lottolab.application import forward_weekly_report as report_module
from lottolab.application.forward_weekly_report import (
    NO_DATA,
    SAMPLE_SIZE_TASK_ID,
    ForwardReportError,
    build_report,
    load_observations,
    load_sample_size_table,
)
from lottolab.application.live_forecast_settlement import (
    ForecastVersionKey,
    LiveForecastSettlement,
)

Targets = dict[tuple[str, int, int], int]


def _settlement(
    *,
    lottery_type: str,
    draw_number: str,
    draw_date: str,
    ticket_count: int,
    won: bool | None,
    probability: Fraction | None,
    stream_id: str = "fixture-stream",
    version: int = 1,
) -> dict[str, object]:
    scored = won is not None
    record: dict[str, object] = {
        "key": {
            "lottery_type": lottery_type,
            "target_draw_number": draw_number,
            "forecast_stream_id": stream_id,
            "version": version,
        },
        "status": "SCORED" if scored else "OUTCOME_UNAVAILABLE",
        "target_draw_date": draw_date,
        "run_id": f"fixture-{draw_number}-v{version}",
        "provenance_class": "NATIVE_GENERATED",
        "original_execution_provenance_status": "COMPLETE",
        "payload_sha256": "a" * 64,
        "source_payload_sha256": "b" * 64,
        "provenance_envelope_sha256": "c" * 64,
        "execution_source_identity": {"source_commit_oid": "fixture"},
        "forecast_snapshot_sha256": "d" * 64,
        "draw_date": draw_date if scored else None,
        "winning_main_numbers": [1, 2, 3, 4, 5, 6] if scored else None,
        "winning_special_number": 49 if scored else None,
        "ticket_count": ticket_count,
        "repeated_ticket_count": 0,
        "archived_tickets": [{"strategy_id": "fixture", "main_numbers": [1, 2, 3, 4, 5, 6]}],
        "exact_portfolio_probability": (
            None
            if probability is None
            else {
                "numerator": str(probability.numerator),
                "denominator": str(probability.denominator),
            }
        ),
        "any_prize": won,
        "tickets": [],
    }
    record["settlement_sha256"] = report_module.settlement_sha256(record)
    return record


def _sample_file(tmp_path: Path, targets: Targets) -> Path:
    """A hash-valid sample-size result holding only the given n_exact targets."""
    rows: dict[str, list[dict[str, object]]] = {lottery: [] for lottery in report_module.LOTTERIES}
    for (lottery_type, ticket_count, gain_pp), n_exact in targets.items():
        row: dict[str, object] | None = next(
            (item for item in rows[lottery_type] if item["ticket_count"] == ticket_count), None
        )
        if row is None:
            row = {"ticket_count": ticket_count, "p0": "1/10", "gains": []}
            rows[lottery_type].append(row)
        cast(list[dict[str, object]], row["gains"]).append(
            {"gain_pp": gain_pp, "n_exact": n_exact, "n_exact_stable": n_exact}
        )
    payload: dict[str, object] = {"task_id": SAMPLE_SIZE_TASK_ID, "lotteries": rows}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    document = {
        "payload": payload,
        "payload_sha256": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
    }
    path = tmp_path / "sample.json"
    path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    return path


def _write_jsonl(path: Path, records: list[dict[str, object]]) -> None:
    path.write_text(
        "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in records),
        encoding="utf-8",
    )


def _read_jsonl(path: Path) -> list[dict[str, object]]:
    return [
        cast(dict[str, object], json.loads(line))
        for line in path.read_text(encoding="utf-8").splitlines()
    ]


SYNTHETIC_TARGETS: Targets = {
    ("BIG_LOTTO", 1, 1): 10,
    ("BIG_LOTTO", 1, 2): 6,
    ("BIG_LOTTO", 2, 1): 40,
    ("BIG_LOTTO", 2, 2): 20,
    ("DAILY_539", 2, 1): 20,
    ("DAILY_539", 2, 2): 10,
    ("POWER_LOTTO", 1, 1): 30,
    ("POWER_LOTTO", 1, 2): 15,
}


@pytest.fixture
def synthetic_settlements(tmp_path: Path) -> Iterator[tuple[Path, Path]]:
    log_dir = tmp_path / "settlements"
    log_dir.mkdir()
    records = [
        _settlement(
            lottery_type="BIG_LOTTO",
            draw_number="115000001",
            draw_date="2026-01-06",
            ticket_count=1,
            won=True,
            probability=Fraction(1, 4),
        ),
        _settlement(
            lottery_type="BIG_LOTTO",
            draw_number="115000002",
            draw_date="2026-01-09",
            ticket_count=1,
            won=False,
            probability=Fraction(1, 2),
        ),
        _settlement(
            lottery_type="BIG_LOTTO",
            draw_number="115000003",
            draw_date="2026-01-13",
            ticket_count=1,
            won=False,
            probability=Fraction(1, 4),
        ),
        _settlement(
            lottery_type="DAILY_539",
            draw_number="115000001",
            draw_date="2026-01-07",
            ticket_count=2,
            won=True,
            probability=Fraction(1, 5),
        ),
        _settlement(
            lottery_type="POWER_LOTTO",
            draw_number="115000001",
            draw_date="2026-01-08",
            ticket_count=1,
            won=False,
            probability=Fraction(1, 10),
        ),
        _settlement(
            lottery_type="BIG_LOTTO",
            draw_number="115000004",
            draw_date="2026-01-08",
            ticket_count=2,
            won=None,
            probability=None,
        ),
    ]
    _write_jsonl(log_dir / "settlements.jsonl", records)
    yield log_dir, _sample_file(tmp_path, SYNTHETIC_TARGETS)


def _report(log_dir: Path, sample: Path) -> dict[str, object]:
    return build_report(load_observations(log_dir), load_sample_size_table(sample))


def _week_row(
    payload: dict[str, object], week: str, lottery_type: str, ticket_count: int
) -> dict[str, object]:
    weeks = cast(list[dict[str, object]], payload["weeks"])
    week_entry = next(item for item in weeks if item["week"] == week)
    rows = cast(list[dict[str, object]], week_entry["rows"])
    return next(
        item
        for item in rows
        if item["lottery_type"] == lottery_type and item["ticket_count"] == ticket_count
    )


def _summary_row(payload: dict[str, object], lottery_type: str, count: int) -> dict[str, object]:
    rows = cast(list[dict[str, object]], payload["summary"])
    return next(r for r in rows if r["lottery_type"] == lottery_type and r["ticket_count"] == count)


def _remaining(row: dict[str, object]) -> tuple[object, object]:
    entries = cast(list[dict[str, object]], row["remaining"])
    by_gain = {entry["gain_pp"]: entry["remaining_draws"] for entry in entries}
    return by_gain[1], by_gain[2]


def _skip_reserved_check(*_args: object, **_kwargs: object) -> None:
    return None


def _wide_draw_bound(_lottery: str) -> int:
    return 999_999_999


def test_big_lotto_weekly_rate_gap_and_remaining_match_hand_calculation(
    synthetic_settlements: tuple[Path, Path],
) -> None:
    row = _week_row(_report(*synthetic_settlements), "2026-W02", "BIG_LOTTO", 1)
    # Hand: W02 has 1 win in 2; mean(1/4, 1/2) = 3/8; gap 1/8; 10-2 = 8, 6-2 = 4.
    assert (row["week_wins"], row["week_evaluated_draws"]) == (1, 2)
    assert row["week_observed_rate"] == 0.5
    assert row["week_theoretical_rate"] == 0.375
    assert row["week_gap"] == 0.125
    assert _remaining(row) == (8, 4)


def test_cumulative_remaining_is_updated_for_the_following_week(
    synthetic_settlements: tuple[Path, Path],
) -> None:
    row = _week_row(_report(*synthetic_settlements), "2026-W03", "BIG_LOTTO", 1)
    # Hand: W03 alone 0/1, theoretical 1/4, gap -1/4; cumulative 3 draws -> 7 and 3 remain.
    assert (row["week_wins"], row["week_evaluated_draws"]) == (0, 1)
    assert row["week_observed_rate"] == 0.0
    assert row["week_theoretical_rate"] == 0.25
    assert row["week_gap"] == -0.25
    assert row["evaluated_draws"] == 3
    assert _remaining(row) == (7, 3)


def test_daily_539_weekly_statistics_match_hand_calculation(
    synthetic_settlements: tuple[Path, Path],
) -> None:
    row = _week_row(_report(*synthetic_settlements), "2026-W02", "DAILY_539", 2)
    assert (row["week_wins"], row["week_evaluated_draws"]) == (1, 1)
    assert (row["week_observed_rate"], row["week_theoretical_rate"]) == (1.0, 0.2)
    assert row["week_gap"] == 0.8
    assert _remaining(row) == (19, 9)


def test_power_lotto_weekly_statistics_match_hand_calculation(
    synthetic_settlements: tuple[Path, Path],
) -> None:
    row = _week_row(_report(*synthetic_settlements), "2026-W02", "POWER_LOTTO", 1)
    assert (row["week_wins"], row["week_evaluated_draws"]) == (0, 1)
    assert (row["week_observed_rate"], row["week_theoretical_rate"]) == (0.0, 0.1)
    assert row["week_gap"] == -0.1
    assert _remaining(row) == (29, 14)


def test_missing_lottery_and_ticket_count_show_no_data_and_do_not_fail(
    synthetic_settlements: tuple[Path, Path],
) -> None:
    payload = _report(*synthetic_settlements)
    row = _summary_row(payload, "POWER_LOTTO", 2)
    assert (row["status"], row["display"]) == ("NO_DATA", NO_DATA)
    assert "observed_rate" not in row and "gap" not in row
    assert _remaining(row) == (None, None)  # no #706 target for this cell
    assert NO_DATA in report_module.render_markdown(payload)


def test_outcome_unavailable_does_not_increment_period_progress(
    synthetic_settlements: tuple[Path, Path],
) -> None:
    row = _week_row(_report(*synthetic_settlements), "2026-W02", "BIG_LOTTO", 2)
    assert row["status"] == "ONLY_MISSING"
    assert (row["settled_draws"], row["missing_draws"], row["week_missing_draws"]) == (1, 1, 1)
    assert row["evaluated_draws"] == 0
    assert row["observed_rate"] is None
    assert _remaining(row) == (40, 20)


def test_json_and_markdown_render_the_same_statistics(
    synthetic_settlements: tuple[Path, Path],
) -> None:
    payload = _report(*synthetic_settlements)
    json_payload = cast(dict[str, object], json.loads(report_module.render_json(payload)))
    markdown = report_module.render_markdown(payload)
    assert _week_row(json_payload, "2026-W02", "BIG_LOTTO", 1)["week_gap"] == 0.125
    assert "## 2026-W02" in markdown
    assert "0.50%" not in markdown
    # W02 Big Lotto K=1: cumulative 1/2, 50% vs 37.5%; the week alone is the same.
    assert (
        "| BIG_LOTTO | 1 | 1/2 | 0 | 1/2 | 50.00% | 37.50% | +12.50pp | 8 | 4 "
        "| 50.00% | 37.50% | +12.50pp |"
    ) in markdown


def _create_versions_table(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE research_live_forecast_versions (
            lottery_type TEXT NOT NULL,
            target_draw_number TEXT NOT NULL,
            forecast_stream_id TEXT NOT NULL,
            version INTEGER NOT NULL,
            target_draw_date TEXT NOT NULL,
            committed_at TEXT NOT NULL
        )
        """
    )


def test_database_source_is_read_only_and_settles_archived_versions(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    database = tmp_path / "synthetic.db"
    draw_number = "114000100"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE draws (lottery_type TEXT NOT NULL, draw_number TEXT NOT NULL)"
        )
        connection.execute("INSERT INTO draws VALUES (?, ?)", ("BIG_LOTTO", draw_number))
        _create_versions_table(connection)
        connection.executemany(
            "INSERT INTO research_live_forecast_versions VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("BIG_LOTTO", draw_number, "fixture-stream", 1, "2025-01-07", "2025-01-07T10:00Z"),
                # Committed after the 20:00 Taipei (12:00Z) cutoff: never settled.
                ("BIG_LOTTO", draw_number, "fixture-stream", 2, "2025-01-07", "2025-01-07T12:30Z"),
            ],
        )
    connection.close()
    database_hash = hashlib.sha256(database.read_bytes()).hexdigest()
    settlement = _settlement(
        lottery_type="BIG_LOTTO",
        draw_number=draw_number,
        draw_date="2025-01-07",
        ticket_count=1,
        won=True,
        probability=Fraction(1, 4),
    )

    class SettlementStub:
        def to_dict(self) -> dict[str, object]:
            return settlement

    def settle_stub(
        *, forecast_repository: object, draw_db: str | Path, key: ForecastVersionKey
    ) -> LiveForecastSettlement:
        del forecast_repository, draw_db
        assert key.target_draw_number == draw_number
        assert key.version == 1
        return cast(LiveForecastSettlement, SettlementStub())

    monkeypatch.setattr(sources, "settle_live_forecast_version", settle_stub)
    sample_file = _sample_file(tmp_path, {("BIG_LOTTO", 1, 1): 10, ("BIG_LOTTO", 1, 2): 6})
    argv = ["--db", str(database), "--power-results", str(sample_file)]

    assert cli.main([*argv, "--format", "json"]) == 0
    payload = cast(dict[str, object], json.loads(capsys.readouterr().out))
    assert (payload["input_source"], payload["pre_draw_verified"]) == ("database", True)
    row = _week_row(payload, "2025-W02", "BIG_LOTTO", 1)
    assert (row["wins"], row["evaluated_draws"], row["observed_rate"]) == (1, 1, 1.0)
    assert row["theoretical_rate"] == 0.25
    assert _remaining(row) == (9, 5)

    assert cli.main([*argv, "--format", "markdown"]) == 0
    assert "+75.00pp" in capsys.readouterr().out
    assert hashlib.sha256(database.read_bytes()).hexdigest() == database_hash


def _research_and_draw_databases(
    tmp_path: Path, records: list[dict[str, object]], committed_time: str
) -> tuple[Path, Path]:
    research_database = tmp_path / "research.db"
    draw_database = tmp_path / "draws.db"
    with sqlite3.connect(research_database) as connection:
        _create_versions_table(connection)
        for record in records:
            key = cast(dict[str, object], record["key"])
            connection.execute(
                "INSERT INTO research_live_forecast_versions VALUES (?, ?, ?, ?, ?, ?)",
                (
                    key["lottery_type"],
                    key["target_draw_number"],
                    key["forecast_stream_id"],
                    key["version"],
                    record["target_draw_date"],
                    f"{record['target_draw_date']}T{committed_time}",
                ),
            )
    connection.close()
    with sqlite3.connect(draw_database) as connection:
        connection.execute(
            "CREATE TABLE draws (lottery_type TEXT NOT NULL, draw_number TEXT NOT NULL)"
        )
        for record in records:
            key = cast(dict[str, object], record["key"])
            connection.execute(
                "INSERT INTO draws VALUES (?, ?)", (key["lottery_type"], key["target_draw_number"])
            )
    connection.close()
    return research_database, draw_database


def _hashes(paths: tuple[Path, ...]) -> dict[Path, str]:
    return {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}


def test_logged_settlements_verify_pre_draw_versions_and_cover_all_lotteries(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    synthetic_settlements: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    log_dir, sample = synthetic_settlements
    log_records = _read_jsonl(log_dir / "settlements.jsonl")
    log_records.insert(
        0,
        _settlement(
            lottery_type="BIG_LOTTO",
            draw_number="115000001",
            draw_date="2026-01-06",
            ticket_count=1,
            won=None,
            probability=None,
        ),
    )
    _write_jsonl(log_dir / "settlements.jsonl", log_records)
    databases = _research_and_draw_databases(tmp_path, log_records, "10:00:00Z")
    monkeypatch.setattr(sources, "draw_upper_bound", _wide_draw_bound)
    # Synthetic draw ids overlap real reserved ids; the guard is tested in
    # tests/unit/test_holdout_read_guard.py.
    monkeypatch.setattr(sources, "assert_no_reserved_draws", _skip_reserved_check)
    before = _hashes(databases)

    argv = ["--log-dir", str(log_dir), "--research-db", str(databases[0])]
    argv += ["--draw-db", str(databases[1]), "--power-results", str(sample), "--format", "json"]
    assert cli.main(argv) == 0
    payload = cast(dict[str, object], json.loads(capsys.readouterr().out))
    assert (payload["input_source"], payload["pre_draw_verified"]) == (
        "settlement_logs_verified",
        True,
    )
    daily_row = _week_row(payload, "2026-W02", "DAILY_539", 2)
    power_row = _week_row(payload, "2026-W02", "POWER_LOTTO", 1)
    assert (daily_row["week_observed_rate"], daily_row["week_theoretical_rate"]) == (1.0, 0.2)
    assert (power_row["week_observed_rate"], power_row["week_theoretical_rate"]) == (0.0, 0.1)
    # The SCORED settlement of Big Lotto 115000001 v1 supersedes its OUTCOME_UNAVAILABLE copy.
    big_row = _week_row(payload, "2026-W02", "BIG_LOTTO", 1)
    assert (big_row["week_wins"], big_row["week_evaluated_draws"]) == (1, 2)
    assert _hashes(databases) == before


def test_logged_settlements_skip_draws_past_the_readable_bound(
    monkeypatch: pytest.MonkeyPatch,
    synthetic_settlements: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    log_dir, _sample = synthetic_settlements
    records = _read_jsonl(log_dir / "settlements.jsonl")
    research_database, draw_database = _research_and_draw_databases(tmp_path, records, "10:00Z")

    def bound(_lottery: str) -> int:
        return 115000002

    monkeypatch.setattr(sources, "draw_upper_bound", bound)
    # Synthetic draw ids overlap real reserved ids; the guard is tested in
    # tests/unit/test_holdout_read_guard.py.
    monkeypatch.setattr(sources, "assert_no_reserved_draws", _skip_reserved_check)
    observations = sources.read_logged_observations(log_dir, research_database, draw_database)
    # Big Lotto 115000003 and 115000004 lie past the readable bound and are left out.
    assert sorted((o.lottery_type, o.target_draw_number) for o in observations) == [
        ("BIG_LOTTO", "115000001"),
        ("BIG_LOTTO", "115000002"),
        ("DAILY_539", "115000001"),
        ("POWER_LOTTO", "115000001"),
    ]


def test_logged_settlements_reject_forecasts_committed_after_draw_cutoff(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    log_dir = tmp_path / "settlements"
    log_dir.mkdir()
    record = _settlement(
        lottery_type="BIG_LOTTO",
        draw_number="115000001",
        draw_date="2026-01-06",
        ticket_count=1,
        won=True,
        probability=Fraction(1, 4),
    )
    _write_jsonl(log_dir / "settlements.jsonl", [record])
    research_database, draw_database = _research_and_draw_databases(tmp_path, [record], "12:00:00Z")
    monkeypatch.setattr(sources, "draw_upper_bound", _wide_draw_bound)
    # Synthetic draw ids overlap real reserved ids; the guard is tested in
    # tests/unit/test_holdout_read_guard.py.
    monkeypatch.setattr(sources, "assert_no_reserved_draws", _skip_reserved_check)
    sample = _sample_file(tmp_path, {("BIG_LOTTO", 1, 1): 10, ("BIG_LOTTO", 1, 2): 6})
    argv = ["--log-dir", str(log_dir), "--research-db", str(research_database)]
    argv += ["--draw-db", str(draw_database), "--power-results", str(sample), "--format", "json"]
    assert cli.main(argv) == 2
    assert "committed after its draw cutoff" in capsys.readouterr().err


def test_empty_report_lists_missing_combinations_without_error(tmp_path: Path) -> None:
    table = load_sample_size_table(
        _sample_file(tmp_path, {("BIG_LOTTO", 1, 1): 10, ("BIG_LOTTO", 1, 2): 6})
    )
    payload = build_report((), table)
    output = report_module.render_markdown(payload)
    assert output.count(NO_DATA) >= 30
    row = _summary_row(payload, "BIG_LOTTO", 1)
    assert row["status"] == "NO_DATA"
    assert _remaining(row) == (10, 6)
    # Remaining draws, then the #706 n_exact targets.
    assert f"| BIG_LOTTO | 1 | {NO_DATA} |  |  |  |  | 10 | 6 | 10 | 6 |" in output


# ---------------------------------------------------------------------------
# #739 features carried into the kept report
# ---------------------------------------------------------------------------


def test_ticket_probability_is_used_when_the_record_has_none(tmp_path: Path) -> None:
    record = _settlement(
        lottery_type="BIG_LOTTO",
        draw_number="115000001",
        draw_date="2026-01-06",
        ticket_count=1,
        won=False,
        probability=None,
    )
    _write_jsonl(tmp_path / "a.jsonl", [record])
    payload = build_report(load_observations(tmp_path), load_sample_size_table())
    row = _summary_row(payload, "BIG_LOTTO", 1)
    # One Big Lotto ticket has the same exact any-prize probability as the K=1 table p0.
    assert row["theoretical_rate_exact"] == "7729/249711"
    assert row["theoretical_source"] == "record_tickets"


def test_power_lotto_ticket_without_zone_two_is_rejected(tmp_path: Path) -> None:
    record = _settlement(
        lottery_type="POWER_LOTTO",
        draw_number="115000001",
        draw_date="2026-01-06",
        ticket_count=1,
        won=False,
        probability=None,
    )
    _write_jsonl(tmp_path / "a.jsonl", [record])
    with pytest.raises(ForwardReportError, match="zone 2"):
        load_observations(tmp_path)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("draw_date", "2026-01-07", "does not match target_draw_date"),
        ("target_draw_date", "20260106", "YYYY-MM-DD"),
    ],
)
def test_scored_record_dates_are_checked(
    tmp_path: Path, field: str, value: str, message: str
) -> None:
    record = _settlement(
        lottery_type="BIG_LOTTO",
        draw_number="115000001",
        draw_date="2026-01-06",
        ticket_count=1,
        won=True,
        probability=Fraction(1, 4),
    )
    record[field] = value
    record["settlement_sha256"] = report_module.settlement_sha256(record)
    _write_jsonl(tmp_path / "a.jsonl", [record])
    with pytest.raises(ForwardReportError, match=message):
        load_observations(tmp_path)


def test_unavailable_record_with_a_result_is_rejected(tmp_path: Path) -> None:
    record = _settlement(
        lottery_type="BIG_LOTTO",
        draw_number="115000001",
        draw_date="2026-01-06",
        ticket_count=1,
        won=None,
        probability=None,
    )
    record["any_prize"] = False
    record["settlement_sha256"] = report_module.settlement_sha256(record)
    _write_jsonl(tmp_path / "a.jsonl", [record])
    with pytest.raises(ForwardReportError, match="must not contain a scored result"):
        load_observations(tmp_path)


def test_two_streams_on_one_cell_need_a_stream_filter(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    records = [
        _settlement(
            lottery_type="BIG_LOTTO",
            draw_number="115000001",
            draw_date="2026-01-06",
            ticket_count=1,
            won=won,
            probability=Fraction(1, 4),
            stream_id=stream,
        )
        for stream, won in (("stream-a", True), ("stream-b", False))
    ]
    _write_jsonl(tmp_path / "a.jsonl", records)
    assert cli.main(["--log-dir", str(tmp_path)]) == 2
    assert "select one with --forecast-stream-id" in capsys.readouterr().err

    argv = ["--log-dir", str(tmp_path), "--forecast-stream-id", "stream-b", "--format", "json"]
    assert cli.main(argv) == 0
    payload = cast(dict[str, object], json.loads(capsys.readouterr().out))
    assert payload["forecast_stream_id"] == "stream-b"
    row = _summary_row(payload, "BIG_LOTTO", 1)
    assert (row["wins"], row["evaluated_draws"]) == (0, 1)


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--db", "x.db", "--research-db", "r.db", "--draw-db", "d.db"],
        ["--db", "x.db", "--log-dir", "logs"],
        ["--research-db", "r.db"],
        ["--log-dir", "logs", "--draw-db", "d.db"],
    ],
)
def test_invalid_source_combinations_exit_with_usage_error(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        cli.main(argv)
    assert raised.value.code == 2
