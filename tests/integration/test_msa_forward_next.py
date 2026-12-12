from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Sequence
from datetime import date, datetime, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from tools import msa_forward_structural_log
from tools.msa_forward_next import main

from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw
from lottolab.infrastructure.persistence.draw_schema import (
    LocalDataPaths,
    initialize_schema,
)

TAIPEI = ZoneInfo("Asia/Taipei")
NOW = datetime(2025, 1, 8, 12, tzinfo=TAIPEI)


class FixedDateTime(datetime):
    @classmethod
    def now(cls, tz: tzinfo | None = None) -> FixedDateTime:
        if tz is None:
            return cls(2025, 1, 8, 4)
        fixed = NOW.astimezone(tz)
        return cls(
            fixed.year,
            fixed.month,
            fixed.day,
            fixed.hour,
            fixed.minute,
            fixed.second,
            fixed.microsecond,
            tzinfo=fixed.tzinfo,
        )


def _create_draw_copy(path: Path, draws: Sequence[ReplayDraw]) -> None:
    initialize_schema(LocalDataPaths(path.parent, path))
    with sqlite3.connect(path) as connection:
        first, last = draws[0], draws[-1]
        connection.execute(
            """INSERT INTO ingestion_runs (
                id, operation_type, status, lottery_type, source_filename, source_sha256,
                parser_version, total_count, inserted_count, skipped_count, conflict_count,
                failed_count, first_draw_number, last_draw_number, started_at, completed_at,
                error_summary
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "synthetic-run",
                "TEST_IMPORT",
                "SUCCEEDED",
                LotteryType.BIG_LOTTO.value,
                "synthetic.csv",
                hashlib.sha256(b"synthetic draws").hexdigest(),
                "test-v1",
                len(draws),
                len(draws),
                0,
                0,
                0,
                first.draw_number,
                last.draw_number,
                "2025-01-08T04:00:00Z",
                "2025-01-08T04:00:00Z",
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
                    json.dumps([draw.special_number]),
                    hashlib.sha256(draw.draw_number.encode()).hexdigest(),
                    "synthetic-test",
                    "synthetic-test",
                    "synthetic-run",
                    "2025-01-08T04:00:00Z",
                    "2025-01-08T04:00:00Z",
                )
                for draw in draws
            ],
        )


def test_synthetic_database_record_is_read_back_by_score(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    database = tmp_path / "lottolab.db"
    log = tmp_path / "forward.jsonl"
    history = (
        ReplayDraw(LotteryType.BIG_LOTTO, "114000098", date(2025, 1, 3), (1, 2, 3, 4, 5, 6), 49),
        ReplayDraw(LotteryType.BIG_LOTTO, "114000099", date(2025, 1, 7), (1, 2, 3, 4, 5, 7), 48),
    )
    monkeypatch.setattr(
        "lottolab.infrastructure.persistence.draw_schema._utc_now",
        lambda: "2025-01-08T04:00:00Z",
    )
    monkeypatch.setattr(msa_forward_structural_log, "datetime", FixedDateTime)

    def synthetic_generator(
        _history: tuple[ReplayDraw, ...], _target: ReplayDraw
    ) -> tuple[dict[str, msa_forward_structural_log.Portfolio], dict[str, str]]:
        return {"synthetic": (((1, 2, 3, 4, 5, 6),), "v1")}, {}

    monkeypatch.setattr(msa_forward_structural_log, "native_generator", synthetic_generator)

    _create_draw_copy(database, history)
    before_hash = hashlib.sha256(database.read_bytes()).hexdigest()

    def invoke_structural_record(command: Sequence[str]) -> None:
        assert command[2] == "record"
        assert command[-1] == "--write"
        assert msa_forward_structural_log.main(command[2:]) == 0

    result = main(
        ["--db", str(database), "--log", str(log)],
        now=NOW,
        record_runner=invoke_structural_record,
    )
    assert result == 0
    assert capsys.readouterr().out.startswith("目標期 114000100(2025-01-10)")
    assert len(msa_forward_structural_log.read_log(log)) == 1
    assert hashlib.sha256(database.read_bytes()).hexdigest() == before_hash

    with sqlite3.connect(database) as connection:
        connection.execute(
            """INSERT INTO draws (
                lottery_type, draw_number, draw_date, main_numbers_json,
                special_numbers_json, normalized_record_hash, source_name, source_reference,
                ingestion_run_id, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                LotteryType.BIG_LOTTO.value,
                "114000100",
                "2025-01-10",
                "[1,2,3,4,5,6]",
                "[49]",
                hashlib.sha256(b"target draw").hexdigest(),
                "synthetic-test",
                "synthetic-test",
                "synthetic-run",
                "2025-01-10T04:00:00Z",
                "2025-01-10T04:00:00Z",
            ),
        )

    score_code = msa_forward_structural_log.main(
        ["score", "--db", str(database), "--log", str(log), "--json"]
    )
    assert score_code == 0
    score_payload = json.loads(capsys.readouterr().out)
    assert score_payload["late_lines"] == 0
    assert score_payload["strategies"][0]["strategy_id"] == "synthetic"
    assert score_payload["strategies"][0]["periods"] == 1
