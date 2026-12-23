from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from typing import cast

import pytest
import tools.msa_fetch_official_draws as fetcher
from tools.msa_fetch_official_draws import (
    EXPECTED_DRAW_COLUMNS,
    GAP_STARTS,
    LOTTERY_ORDER,
    LOTTERY_RULES,
    PR511_BIG_LOTTO,
    DatabaseSnapshot,
    Draw,
    StageValidationError,
    load_database_snapshot,
    run_staging,
)

from lottolab.application.draw_automation import ProviderDrawRecord, ProviderFetchResult
from lottolab.domain.draws import LotteryType
from lottolab.infrastructure.persistence.draw_schema import MIGRATION_STATEMENTS
from lottolab.infrastructure.taiwan_lottery_draw_provider import (
    PROVIDER_ID,
    PROVIDER_VERSION,
)

AS_OF = date(2026, 12, 9)
ANCHORS = {
    LotteryType.DAILY_539: (date(2026, 8, 20), "115000202"),
    LotteryType.POWER_LOTTO: (date(2026, 8, 20), "115000067"),
    LotteryType.BIG_LOTTO: (date(2026, 10, 30), "115000101"),
}


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FakeProvider:
    def __init__(
        self,
        baseline: dict[LotteryType, tuple[Draw, ...]],
        gaps: dict[LotteryType, tuple[Draw, ...]],
        clock: FakeClock,
        historical: dict[LotteryType, tuple[Draw, ...]] | None = None,
    ) -> None:
        self.baseline = baseline
        self.gaps = gaps
        self.historical = historical or {}
        self.clock = clock
        self.calls: list[tuple[LotteryType, date, date]] = []
        self.request_times: list[float] = []

    def fetch_draws(
        self,
        *,
        lottery_type: LotteryType,
        date_from: date,
        date_to: date,
    ) -> ProviderFetchResult:
        self.calls.append((lottery_type, date_from, date_to))
        self.request_times.append(self.clock.monotonic())
        baseline_dates = tuple(row.draw_date for row in self.baseline[lottery_type])
        if min(baseline_dates) <= date_from and date_to <= max(baseline_dates):
            source = self.baseline[lottery_type]
        elif date_to < GAP_STARTS[lottery_type]:
            source = self.historical.get(lottery_type, ())
        else:
            source = self.gaps[lottery_type]
        records = tuple(
            ProviderDrawRecord(
                lottery_type=row.lottery_type,
                draw_number=row.draw_number,
                draw_date=row.draw_date,
                main_numbers=row.main_numbers,
                special_numbers=row.special_numbers,
                source_reference=f"fake:{row.draw_number}",
            )
            for row in source
            if date_from <= row.draw_date <= date_to
        )
        return ProviderFetchResult(
            provider_id=PROVIDER_ID,
            provider_version=PROVIDER_VERSION,
            records=records,
        )


def _draw_dates(end: date, count: int, weekdays: frozenset[int]) -> tuple[date, ...]:
    values: list[date] = []
    current = end
    while len(values) < count:
        if current.weekday() in weekdays:
            values.append(current)
        current -= timedelta(days=1)
    return tuple(reversed(values))


def _draw_days(start: date, end: date, weekdays: frozenset[int]) -> tuple[date, ...]:
    values: list[date] = []
    current = start
    while current <= end:
        if current.weekday() in weekdays:
            values.append(current)
        current += timedelta(days=1)
    return tuple(values)


def _make_draw(
    lottery_type: LotteryType,
    draw_number: str,
    draw_date: date,
    *,
    main: tuple[int, ...] | None = None,
    special: tuple[int, ...] | None = None,
) -> Draw:
    if main is None:
        main = tuple(range(1, LOTTERY_RULES[lottery_type].main_count + 1))
    if special is None:
        special = (
            (8,)
            if lottery_type is LotteryType.POWER_LOTTO
            else (7,)
            if lottery_type is LotteryType.BIG_LOTTO
            else ()
        )
    return Draw(lottery_type, draw_number, draw_date, main, special, "fake")


def _test_data() -> tuple[
    DatabaseSnapshot,
    dict[LotteryType, tuple[Draw, ...]],
    dict[LotteryType, tuple[Draw, ...]],
]:
    baseline: dict[LotteryType, tuple[Draw, ...]] = {}
    gaps: dict[LotteryType, tuple[Draw, ...]] = {}
    for lottery_type in LOTTERY_ORDER:
        anchor_date, anchor_number = ANCHORS[lottery_type]
        weekdays = LOTTERY_RULES[lottery_type].draw_weekdays
        dates = _draw_dates(anchor_date, 30, weekdays)
        first_number = int(anchor_number) - 29
        baseline[lottery_type] = tuple(
            _make_draw(
                lottery_type,
                f"{first_number + index:09d}",
                draw_date,
            )
            for index, draw_date in enumerate(dates)
        )

        gap_dates = _draw_days(GAP_STARTS[lottery_type], AS_OF, weekdays)
        if lottery_type is LotteryType.BIG_LOTTO:
            gaps[lottery_type] = tuple(
                _make_draw(
                    lottery_type,
                    draw_number,
                    draw_date,
                    main=main,
                    special=special,
                )
                for draw_number, (draw_date, main, special) in PR511_BIG_LOTTO.items()
            )
        else:
            gaps[lottery_type] = tuple(
                _make_draw(
                    lottery_type,
                    f"{int(anchor_number) + index + 1:09d}",
                    draw_date,
                )
                for index, draw_date in enumerate(gap_dates)
            )

    snapshot = DatabaseSnapshot(
        known_last_30=baseline,
        baseline_json={
            (kind, row.draw_number): (json.dumps(row.main_numbers), json.dumps(row.special_numbers))
            for kind, rows in baseline.items() for row in rows
        },
        existing_gap_draw_numbers={
            lottery_type: frozenset() for lottery_type in LOTTERY_ORDER
        },
        source_sha256="a" * 64,
        journal_mode="delete",
        draws_create_sql=MIGRATION_STATEMENTS[2].strip(),
        ingestion_runs_create_sql=MIGRATION_STATEMENTS[1].strip(),
        draws_columns=EXPECTED_DRAW_COLUMNS,
    )
    return snapshot, baseline, gaps


def _run(
    provider: FakeProvider,
    snapshot: DatabaseSnapshot,
    output_dir: Path,
    clock: FakeClock,
    history_start_dates: dict[LotteryType, date] | None = None,
) -> dict[str, object]:
    return run_staging(
        provider,
        snapshot,
        database_path=Path("/unused/lottolab.db"),
        output_dir=output_dir,
        today=AS_OF,
        history_start_dates=history_start_dates,
        end_hash_reader=lambda _path: snapshot.source_sha256,
        sleep_fn=clock.sleep,
        monotonic_fn=clock.monotonic,
    )


def test_baseline_mismatch_stops_before_gap_requests(tmp_path: Path) -> None:
    snapshot, baseline, gaps = _test_data()
    broken = dict(baseline)
    first = baseline[LotteryType.DAILY_539][0]
    broken[LotteryType.DAILY_539] = (
        replace(first, main_numbers=(6, 7, 8, 9, 10)),
        *baseline[LotteryType.DAILY_539][1:],
    )
    clock = FakeClock()
    provider = FakeProvider(broken, gaps, clock)
    output_dir = tmp_path / "scratch" / "official-draws-stage"

    with pytest.raises(StageValidationError, match="last-30 baseline") as exc_info:
        _run(
            provider,
            snapshot,
            output_dir,
            clock,
            history_start_dates={
                LotteryType.DAILY_539: date(2007, 1, 1),
                LotteryType.POWER_LOTTO: date(2008, 1, 1),
            },
        )

    assert len(provider.calls) == 1
    assert any(
        anomaly["kind"] == "baseline_draw_mismatch"
        for anomaly in exc_info.value.anomalies
    )
    assert not (output_dir / "staged_draws.sqlite3").exists()


def test_historical_options_fetch_from_each_requested_start_date(tmp_path: Path) -> None:
    snapshot, baseline, gaps = _test_data()
    historical = {
        LotteryType.DAILY_539: (
            _make_draw(LotteryType.DAILY_539, "114000315", date(2025, 12, 28)),
            _make_draw(LotteryType.DAILY_539, "114000316", date(2025, 12, 30)),
        ),
        LotteryType.POWER_LOTTO: (
            _make_draw(LotteryType.POWER_LOTTO, "114000103", date(2025, 12, 25)),
            _make_draw(LotteryType.POWER_LOTTO, "114000104", date(2025, 12, 29)),
        ),
    }
    clock = FakeClock()
    provider = FakeProvider(baseline, gaps, clock, historical)
    start_dates = {
        LotteryType.DAILY_539: date(2025, 12, 1),
        LotteryType.POWER_LOTTO: date(2025, 12, 1),
    }

    summary = _run(
        provider,
        snapshot,
        tmp_path / "scratch" / "official-draws-stage",
        clock,
        history_start_dates=start_dates,
    )

    historical_calls = [
        call
        for call in provider.calls
        if call[1] < min(row.draw_date for row in baseline[call[0]])
    ]
    assert historical_calls == [
        (LotteryType.DAILY_539, date(2025, 12, 1), date(2025, 12, 31)),
        (LotteryType.POWER_LOTTO, date(2025, 12, 1), date(2025, 12, 31)),
    ]
    lotteries = cast(dict[str, dict[str, object]], summary["lotteries"])
    assert lotteries[LotteryType.DAILY_539.value]["fetched_count"] == 2
    assert lotteries[LotteryType.POWER_LOTTO.value]["fetched_count"] == 2
    assert lotteries[LotteryType.POWER_LOTTO.value]["draw_date_range"] is None
    assert all(
        later - earlier >= 1.0
        for earlier, later in zip(
            provider.request_times, provider.request_times[1:], strict=False
        )
    )


def test_cli_passes_historical_start_dates_to_staging(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    snapshot, baseline, gaps = _test_data()
    provider = FakeProvider(baseline, gaps, FakeClock())
    captured: dict[str, object] = {}

    def fake_run_staging(
        _provider: fetcher.DrawProvider,
        _snapshot: DatabaseSnapshot,
        *,
        database_path: Path,
        output_dir: Path,
        today: date,
        history_start_dates: Mapping[LotteryType, date] | None = None,
    ) -> dict[str, object]:
        captured["history_start_dates"] = history_start_dates
        return {"staged": True}

    def fake_validate_cli_paths(_database: Path, _output: Path) -> None:
        return None

    def fake_load_snapshot(_database: Path) -> DatabaseSnapshot:
        return snapshot

    monkeypatch.setattr(fetcher, "_validate_cli_paths", fake_validate_cli_paths)
    monkeypatch.setattr(fetcher, "load_database_snapshot", fake_load_snapshot)
    monkeypatch.setattr(fetcher, "TaiwanLotteryDrawProvider", lambda: provider)
    monkeypatch.setattr(fetcher, "run_staging", fake_run_staging)

    result = fetcher.main(
        [
            "--database",
            str(tmp_path / "lottolab.db"),
            "--output-dir",
            str(tmp_path / ".task-data" / "_scratch" / "official-draws-stage"),
            "--as-of",
            AS_OF.isoformat(),
            "--daily-539-start-date",
            "2007-01-01",
            "--power-lotto-start-date",
            "2008-01-01",
        ]
    )

    assert result == 0
    assert captured["history_start_dates"] == {
        LotteryType.DAILY_539: date(2007, 1, 1),
        LotteryType.POWER_LOTTO: date(2008, 1, 1),
    }


def test_missing_issue_number_stops_before_staging(tmp_path: Path) -> None:
    snapshot, baseline, gaps = _test_data()
    broken = dict(gaps)
    broken[LotteryType.DAILY_539] = (
        *gaps[LotteryType.DAILY_539][:12],
        *gaps[LotteryType.DAILY_539][13:],
    )
    clock = FakeClock()
    provider = FakeProvider(baseline, broken, clock)
    output_dir = tmp_path / "scratch" / "official-draws-stage"

    with pytest.raises(StageValidationError, match="gap data") as exc_info:
        _run(provider, snapshot, output_dir, clock)

    assert any(anomaly["kind"] == "non_continuous_period" for anomaly in exc_info.value.anomalies)
    assert not (output_dir / "staged_draws.sqlite3").exists()


def test_duplicate_draw_is_rejected(tmp_path: Path) -> None:
    snapshot, baseline, gaps = _test_data()
    broken = dict(gaps)
    broken[LotteryType.DAILY_539] = (
        *gaps[LotteryType.DAILY_539],
        gaps[LotteryType.DAILY_539][0],
    )
    clock = FakeClock()
    provider = FakeProvider(baseline, broken, clock)

    with pytest.raises(StageValidationError) as exc_info:
        _run(provider, snapshot, tmp_path / "scratch", clock)

    kinds = {anomaly["kind"] for anomaly in exc_info.value.anomalies}
    assert "duplicate_draw_number" in kinds
    assert "duplicate_draw_date" in kinds


def test_number_outside_lottery_range_is_rejected(tmp_path: Path) -> None:
    snapshot, baseline, gaps = _test_data()
    broken = dict(gaps)
    first = gaps[LotteryType.POWER_LOTTO][0]
    broken[LotteryType.POWER_LOTTO] = (
        replace(first, main_numbers=(33, 34, 35, 36, 37, 39)),
        *gaps[LotteryType.POWER_LOTTO][1:],
    )
    clock = FakeClock()
    provider = FakeProvider(baseline, broken, clock)

    with pytest.raises(StageValidationError) as exc_info:
        _run(provider, snapshot, tmp_path / "scratch", clock)

    invalid = [
        anomaly
        for anomaly in exc_info.value.anomalies
        if anomaly["kind"] == "invalid_numbers"
    ]
    assert invalid
    assert invalid[0]["fields"] == ["main_range"]


def test_power_special_number_may_match_a_main_number(tmp_path: Path) -> None:
    snapshot, baseline, gaps = _test_data()
    power = gaps[LotteryType.POWER_LOTTO]
    gaps[LotteryType.POWER_LOTTO] = (replace(power[0], special_numbers=(1,)), *power[1:])
    clock = FakeClock()
    _run(FakeProvider(baseline, gaps, clock), snapshot, tmp_path, clock)


def test_valid_results_write_schema_compatible_staging_files(tmp_path: Path) -> None:
    snapshot, baseline, gaps = _test_data()
    clock = FakeClock()
    provider = FakeProvider(baseline, gaps, clock)
    output_dir = tmp_path / "scratch" / "official-draws-stage"

    summary = _run(provider, snapshot, output_dir, clock)

    staged_database = output_dir / "staged_draws.sqlite3"
    summary_path = output_dir / "summary.json"
    assert staged_database.is_file()
    assert summary_path.is_file()
    baseline_summary = cast(dict[str, object], summary["baseline_validation"])
    assert baseline_summary["mismatch_count"] == 0
    assert summary["big_lotto_pr511_comparison"] == {
        "expected_periods": 11,
        "matched_periods": 11,
        "period_range": ["115000102", "115000112"],
    }
    assert summary["anomalies"] == []
    assert json.loads(summary_path.read_text(encoding="utf-8"))["source_database"]["unchanged"]

    connection = sqlite3.connect(f"{staged_database.resolve().as_uri()}?mode=ro", uri=True)
    try:
        columns = tuple(row[1] for row in connection.execute("PRAGMA table_info(draws)"))
        assert columns == EXPECTED_DRAW_COLUMNS
        staged_counts = {
            LotteryType(row[0]): int(row[1])
            for row in connection.execute(
                "SELECT lottery_type, COUNT(*) FROM draws GROUP BY lottery_type"
            )
        }
        assert staged_counts == {
            lottery_type: 30 + len(gaps[lottery_type]) for lottery_type in LOTTERY_ORDER
        }
        for (kind, number), expected in snapshot.baseline_json.items():
            actual = connection.execute(
                "SELECT main_numbers_json, special_numbers_json FROM draws "
                "WHERE lottery_type=? AND draw_number=?",
                (kind.value, number),
            ).fetchone()
            assert actual == expected
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        connection.close()

    assert len(provider.calls) == 6
    assert all(
        later - earlier >= 1.0
        for earlier, later in zip(
            provider.request_times, provider.request_times[1:], strict=False
        )
    )


def test_last_thirty_are_selected_by_date_not_period_text(tmp_path: Path) -> None:
    snapshot, baseline, gaps = _test_data()
    clock = FakeClock()
    _run(FakeProvider(baseline, gaps, clock), snapshot, tmp_path, clock)
    source = tmp_path / "lottolab.db"
    staged = tmp_path / "staged_draws.sqlite3"
    connection = sqlite3.connect(source)
    try:
        with sqlite3.connect(f"{staged.as_uri()}?mode=ro", uri=True) as existing:
            existing.backup(connection)
        row = connection.execute(
            "SELECT * FROM draws WHERE lottery_type='BIG_LOTTO' LIMIT 1"
        ).fetchone()
        assert row is not None
        values = list(row)
        values[0] = None
        values[2] = "99000105"
        values[3] = "2010-01-05"
        connection.execute("INSERT INTO draws VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", values)
        connection.commit()
    finally:
        connection.close()
    actual = load_database_snapshot(source).known_last_30[LotteryType.BIG_LOTTO]
    assert len(actual) == 30
    assert all(draw.draw_number != "99000105" for draw in actual)
    assert actual[-1].draw_number == "115000112"


def test_current_gap_accepts_identical_database_rows_and_checks_the_next_period() -> None:
    anchor = _make_draw(
        LotteryType.DAILY_539,
        "115000300",
        date(2026, 12, 15),
    )
    next_draw = _make_draw(
        LotteryType.DAILY_539,
        "115000301",
        date(2026, 12, 16),
    )
    checks, anomalies = fetcher.validate_gap_records(
        LotteryType.DAILY_539,
        (anchor, next_draw),
        anchor=anchor,
        date_from=anchor.draw_date,
        date_to=next_draw.draw_date,
        existing_database_numbers=frozenset({anchor.draw_number}),
        existing_database_draws={anchor.draw_number: anchor},
    )

    assert anomalies == []
    assert checks["matching_database_records"] == 1
    assert checks["database_overlaps"] == 0
    assert checks["periods_continuous"] is True


def test_current_gap_stops_on_same_period_content_conflict() -> None:
    anchor = _make_draw(
        LotteryType.DAILY_539,
        "115000300",
        date(2026, 12, 15),
    )
    official_conflict = replace(anchor, main_numbers=(1, 2, 3, 4, 6))
    next_draw = _make_draw(
        LotteryType.DAILY_539,
        "115000301",
        date(2026, 12, 16),
    )
    _checks, anomalies = fetcher.validate_gap_records(
        LotteryType.DAILY_539,
        (official_conflict, next_draw),
        anchor=anchor,
        date_from=anchor.draw_date,
        date_to=next_draw.draw_date,
        existing_database_numbers=frozenset({anchor.draw_number}),
        existing_database_draws={anchor.draw_number: anchor},
    )

    assert any(
        anomaly["kind"] == "database_draw_conflict"
        and anomaly["draw_number"] == anchor.draw_number
        for anomaly in anomalies
    )


def test_current_gap_allows_verified_later_big_lotto_draws_after_pr511_window() -> None:
    pr511 = tuple(
        _make_draw(
            LotteryType.BIG_LOTTO,
            draw_number,
            draw_date,
            main=main,
            special=special,
        )
        for draw_number, (draw_date, main, special) in PR511_BIG_LOTTO.items()
    )
    draw_113 = _make_draw(
        LotteryType.BIG_LOTTO,
        "115000113",
        date(2026, 12, 11),
    )
    draw_114 = _make_draw(
        LotteryType.BIG_LOTTO,
        "115000114",
        date(2026, 12, 15),
    )
    draw_115 = _make_draw(
        LotteryType.BIG_LOTTO,
        "115000115",
        date(2026, 12, 18),
    )
    records = (*pr511, draw_113, draw_114, draw_115)
    checks, anomalies = fetcher.validate_gap_records(
        LotteryType.BIG_LOTTO,
        records,
        anchor=draw_114,
        date_from=date(2026, 11, 3),
        date_to=date(2026, 12, 18),
        existing_database_numbers=frozenset({draw_113.draw_number, draw_114.draw_number}),
        existing_database_draws={
            draw_113.draw_number: draw_113,
            draw_114.draw_number: draw_114,
        },
    )

    assert anomalies == []
    assert checks["pr511_matched_draws"] == len(PR511_BIG_LOTTO)
    assert checks["matching_database_records"] == 2
    assert checks["periods_continuous"] is True


def test_current_gap_rejects_noncontinuous_periods_even_with_existing_rows() -> None:
    anchor = _make_draw(
        LotteryType.DAILY_539,
        "115000300",
        date(2026, 12, 15),
    )
    wrong_next = _make_draw(
        LotteryType.DAILY_539,
        "115000302",
        date(2026, 12, 16),
    )
    _checks, anomalies = fetcher.validate_gap_records(
        LotteryType.DAILY_539,
        (anchor, wrong_next),
        anchor=anchor,
        date_from=anchor.draw_date,
        date_to=wrong_next.draw_date,
        existing_database_numbers=frozenset({anchor.draw_number}),
        existing_database_draws={anchor.draw_number: anchor},
    )

    assert any(anomaly["kind"] == "non_continuous_period" for anomaly in anomalies)
