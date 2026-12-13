from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Sequence
from datetime import UTC, date, datetime
from fractions import Fraction
from pathlib import Path

import pytest
from tools import msa_forward_scoreboard as scoreboard

from lottolab.application.biglotto_structural_variants import structural_variant
from lottolab.application.holdout.sequential_e_value import sequential_e_value
from lottolab.application.other_lottery_forward_variants import (
    power_forward_variant,
    t539_forward_variant,
)
from lottolab.application.structural_forward_log import (
    ForwardRecord,
    LoggedVariant,
    append_records,
    build_records,
    last_hash,
    read_log,
)
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw
from lottolab.infrastructure.persistence.draw_schema import (
    LocalDataPaths,
    initialize_schema,
)

_BIG_TICKET = ((1, 2, 3, 4, 5, 6),)
_BIG_VARIANT = structural_variant("synthetic", _BIG_TICKET)
_BIG_DRAWS = (
    ReplayDraw(
        LotteryType.BIG_LOTTO,
        "114000100",
        date(2025, 1, 7),
        (1, 2, 3, 4, 5, 6),
        49,
    ),
    ReplayDraw(
        LotteryType.BIG_LOTTO,
        "114000101",
        date(2025, 1, 10),
        (7, 8, 9, 10, 11, 12),
        48,
    ),
    ReplayDraw(
        LotteryType.BIG_LOTTO,
        "114000102",
        date(2025, 1, 14),
        (13, 14, 15, 16, 17, 18),
        47,
    ),
)


def _create_draw_database(path: Path, draws: Sequence[ReplayDraw]) -> None:
    initialize_schema(LocalDataPaths(path.parent, path))
    by_lottery: dict[LotteryType, list[ReplayDraw]] = {}
    for draw in draws:
        by_lottery.setdefault(draw.lottery_type, []).append(draw)

    with sqlite3.connect(path) as connection:
        for lottery_type, rows in by_lottery.items():
            ordered = sorted(rows, key=lambda draw: draw.draw_date)
            run_id = f"synthetic-{lottery_type.value}"
            connection.execute(
                """INSERT INTO ingestion_runs (
                    id, operation_type, status, lottery_type, source_filename, source_sha256,
                    parser_version, total_count, inserted_count, skipped_count, conflict_count,
                    failed_count, first_draw_number, last_draw_number, started_at, completed_at,
                    error_summary
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    run_id,
                    "TEST_IMPORT",
                    "SUCCEEDED",
                    lottery_type.value,
                    f"{run_id}.csv",
                    hashlib.sha256(run_id.encode()).hexdigest(),
                    "test-v1",
                    len(ordered),
                    len(ordered),
                    0,
                    0,
                    0,
                    ordered[0].draw_number,
                    ordered[-1].draw_number,
                    "2025-01-01T00:00:00Z",
                    "2025-01-01T00:00:00Z",
                    None,
                ),
            )
            connection.executemany(
                """INSERT INTO draws (
                    lottery_type, draw_number, draw_date, main_numbers_json,
                    special_numbers_json, normalized_record_hash, source_name, source_reference,
                    ingestion_run_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    (
                        draw.lottery_type.value,
                        draw.draw_number,
                        draw.draw_date.isoformat(),
                        json.dumps(draw.main_numbers),
                        json.dumps([] if draw.special_number is None else [draw.special_number]),
                        hashlib.sha256(
                            f"{draw.lottery_type.value}:{draw.draw_number}".encode()
                        ).hexdigest(),
                        "synthetic-test",
                        "synthetic-test",
                        run_id,
                        "2025-01-01T00:00:00Z",
                        "2025-01-01T00:00:00Z",
                    )
                    for draw in ordered
                ],
            )


def _append_record(
    log_path: Path,
    *,
    variant: LoggedVariant,
    strategy_version: str,
    target_draw_id: str,
    target_draw_date: date,
    history_last_draw_id: str,
    source_commit: str = "commit-a",
    lottery_type: LotteryType = LotteryType.BIG_LOTTO,
) -> ForwardRecord:
    records = build_records(
        [(variant, strategy_version)],
        target_draw_id=target_draw_id,
        target_draw_date=target_draw_date.isoformat(),
        history_last_draw_id=history_last_draw_id,
        source_commit=source_commit,
        recorded_at=datetime(
            target_draw_date.year,
            target_draw_date.month,
            target_draw_date.day,
            4,
            tzinfo=UTC,
        ),
        previous_hash=last_hash(read_log(log_path)),
        lottery_type=lottery_type.value,
    )
    append_records(log_path, records)
    return records[0]


def _make_three_period_logs(log_dir: Path) -> tuple[Path, Path]:
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "big-lotto.jsonl"
    for draw, version, commit in (
        (_BIG_DRAWS[0], "v1", "commit-a"),
        (_BIG_DRAWS[2], "v1", "commit-a"),
        (_BIG_DRAWS[1], "v1", "commit-b"),
    ):
        _append_record(
            log_path,
            variant=_BIG_VARIANT,
            strategy_version=version,
            source_commit=commit,
            target_draw_id=draw.draw_number,
            target_draw_date=draw.draw_date,
            history_last_draw_id=str(int(draw.draw_number) - 1),
        )
    return log_dir, log_path


def _invoke(log_dir: Path, database: Path, output_format: str = "json") -> int:
    return scoreboard.main(
        [
            "--log-dir",
            str(log_dir),
            "--db",
            str(database),
            "--format",
            output_format,
        ]
    )


def test_empty_log_directory_reports_no_settled_records(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log_dir = tmp_path / "empty"
    log_dir.mkdir()
    database = tmp_path / "lottolab.db"
    _create_draw_database(database, ())

    assert _invoke(log_dir, database) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "evaluated_draws": 0,
        "groups": [],
        "status": "NO_SETTLED_RECORDS",
    }


def test_versions_split_and_exact_summary_is_read_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log_dir, log_path = _make_three_period_logs(tmp_path / "logs")
    database = tmp_path / "lottolab.db"
    _create_draw_database(database, _BIG_DRAWS)
    before_hashes = {
        database: hashlib.sha256(database.read_bytes()).hexdigest(),
        log_path: hashlib.sha256(log_path.read_bytes()).hexdigest(),
    }

    assert _invoke(log_dir, database) == 0
    output = capsys.readouterr().out
    payload = json.loads(output)
    groups = payload["groups"]
    assert payload["status"] == "HAS_SETTLED_RECORDS"
    assert payload["evaluated_draws"] == 3
    assert len(groups) == 2

    by_hash = {item["strategy_version_hash"]: item for item in groups}
    version_a = next(item for item in groups if item["settled_draws"] == 2)
    version_b = next(item for item in groups if item["settled_draws"] == 1)
    assert version_a["strategy_id"] == version_b["strategy_id"] == "synthetic"
    assert version_a["strategy_version_hash"] != version_b["strategy_version_hash"]
    assert len(by_hash) == 2

    exact_probability = _BIG_VARIANT.structural_probability
    expected_e_value = sequential_e_value(
        [exact_probability, exact_probability],
        [True, False],
    ).e_value
    assert version_a["wins"] == 1
    assert version_a["settled_draws"] == 2
    assert version_a["missing_draws"] == 1
    assert version_a["observed_rate"] == 0.5
    assert version_a["mean_exact_expected_rate"] == float(exact_probability)
    assert version_a["predictive_delta"] == float(Fraction(1, 2) - exact_probability)
    assert version_a["shadow_e_value"] == float(expected_e_value)
    assert version_a["status_note"] == scoreboard.STATUS_NOTE
    assert version_b["wins"] == 0
    assert version_b["settled_draws"] == 1
    assert version_b["missing_draws"] == 0
    assert hashlib.sha256(database.read_bytes()).hexdigest() == before_hashes[database]
    assert hashlib.sha256(log_path.read_bytes()).hexdigest() == before_hashes[log_path]


def test_all_three_lotteries_are_scored_in_one_read_only_invocation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    big_draw = ReplayDraw(
        LotteryType.BIG_LOTTO,
        "114000100",
        date(2025, 1, 7),
        (1, 2, 3, 4, 5, 6),
        49,
    )
    t539_draw = ReplayDraw(
        LotteryType.DAILY_539,
        "114000001",
        date(2025, 1, 6),
        (1, 2, 3, 4, 5),
        None,
    )
    power_draw = ReplayDraw(
        LotteryType.POWER_LOTTO,
        "114000001",
        date(2025, 1, 9),
        (1, 2, 3, 4, 5, 6),
        1,
    )
    database = tmp_path / "lottolab.db"
    _create_draw_database(database, (big_draw, t539_draw, power_draw))

    _append_record(
        log_dir / "big.jsonl",
        variant=_BIG_VARIANT,
        strategy_version="v1",
        target_draw_id=big_draw.draw_number,
        target_draw_date=big_draw.draw_date,
        history_last_draw_id="114000099",
    )
    t539_variant = t539_forward_variant("daily", ((1, 2, 3, 4, 5),))
    _append_record(
        log_dir / "539.jsonl",
        variant=t539_variant,
        strategy_version="v1",
        target_draw_id=t539_draw.draw_number,
        target_draw_date=t539_draw.draw_date,
        history_last_draw_id="114000000",
        lottery_type=LotteryType.DAILY_539,
    )
    power_variant = power_forward_variant("power", [((1, 2, 3, 4, 5, 6), 1)])
    _append_record(
        log_dir / "power.jsonl",
        variant=power_variant,
        strategy_version="v1",
        target_draw_id=power_draw.draw_number,
        target_draw_date=power_draw.draw_date,
        history_last_draw_id="114000000",
        lottery_type=LotteryType.POWER_LOTTO,
    )

    assert _invoke(log_dir, database) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["evaluated_draws"] == 3
    assert {item["lottery_type"] for item in payload["groups"]} == {
        "BIG_LOTTO",
        "DAILY_539",
        "POWER_LOTTO",
    }
    assert all(item["settled_draws"] == 1 for item in payload["groups"])


def test_text_format_is_a_short_summary_table(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log_dir, _ = _make_three_period_logs(tmp_path / "logs")
    database = tmp_path / "lottolab.db"
    _create_draw_database(database, _BIG_DRAWS)

    assert _invoke(log_dir, database, "text") == 0
    output = capsys.readouterr().out
    assert "status: HAS_SETTLED_RECORDS" in output
    assert "strategy_version_hash" in output
    assert scoreboard.STATUS_NOTE in output
    assert len(output.splitlines()) < 35
