from __future__ import annotations

import csv
import json
import sqlite3
from pathlib import Path

import pytest
from tools import msa_independent_prize_recount as recount

FixtureRecord = tuple[
    str, str, str, list[int], list[int], list[int], list[int], int, int, str, str, str
]


@pytest.fixture
def isolated_roots(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = tmp_path / "project"
    monkeypatch.setattr(recount, "PROJECT_ROOT", root)
    monkeypatch.setattr(recount, "CANONICAL_MAIN_ROOT", root)

    selection_ends = {
        "BIG_LOTTO": 103000081,
        "DAILY_539": 115000102,
        "POWER_LOTTO": 114000065,
    }

    def experiment_bound(lottery: str, mode: recount.DrawReadMode) -> int:
        assert mode is recount.DrawReadMode.EXPERIMENT
        return selection_ends[lottery]

    monkeypatch.setattr(recount, "draw_upper_bound", experiment_bound)
    return root


def _fixture(isolated_roots: Path, *, mutation: str | None = None) -> tuple[Path, Path, Path, Path]:
    data_dir = isolated_roots / "data" / "databases"
    scratch = isolated_roots / ".task-data" / "_scratch" / "dtw1-test"
    data_dir.mkdir(parents=True)
    scratch.mkdir(parents=True)
    replay_source = data_dir / "replay-backfill.sqlite3"
    draws_source = data_dir / "lottolab.db"
    replay_clone = scratch / "replay.sqlite3"
    draws_clone = scratch / "draws.sqlite3"

    replay = sqlite3.connect(replay_source)
    replay.executescript(
        """
        CREATE TABLE replay_backfill_cells(
            cell_identity TEXT PRIMARY KEY, lottery_type TEXT, strategy_id TEXT,
            strategy_version TEXT, execution_version TEXT, dataset_identity TEXT,
            target_draw_id TEXT, target_draw_date TEXT, execution_status TEXT, payload_json TEXT
        );
        CREATE TABLE replay_backfill_run_cells(run_id TEXT, cell_identity TEXT);
        CREATE TABLE replay_backfill_targets(
            run_id TEXT, lottery_type TEXT, target_draw_id TEXT, target_draw_date TEXT,
            actual_main_numbers_json TEXT, actual_special_numbers_json TEXT, source_identity TEXT
        );
        CREATE TABLE replay_backfill_tickets(
            cell_identity TEXT, ticket_position INTEGER, main_numbers_json TEXT,
            special_numbers_json TEXT, main_hit_count INTEGER, special_hit INTEGER, prize_tier TEXT
        );
        """
    )
    records: list[FixtureRecord] = [
        (
            "BIG_LOTTO",
            "103000081",
            "2020-01-01",
            [1, 2, 3, 4, 5, 6],
            [7],
            [1, 2, 7, 8, 9, 10],
            [],
            2,
            1,
            "SEVENTH",
            "r-big",
            "c-big",
        ),
        (
            "DAILY_539",
            "115000102",
            "2020-01-02",
            [1, 2, 3, 4, 5],
            [],
            [1, 2, 6, 7, 8],
            [],
            2,
            0,
            "FOURTH",
            "r-539",
            "c-539",
        ),
        (
            "POWER_LOTTO",
            "114000065",
            "2020-01-03",
            [1, 2, 3, 4, 5, 6],
            [4],
            [1, 7, 8, 9, 10, 11],
            [4],
            1,
            1,
            "GENERAL",
            "r-power",
            "c-power",
        ),
    ]
    if mutation == "wrong-prize":
        records[0] = (*records[0][:9], "FIRST", *records[0][10:])
    if mutation == "wrong-zone":
        records[2] = (*records[2][:6], [5], *records[2][7:])
    for (
        lottery,
        draw_id,
        draw_date,
        draw_main,
        draw_special,
        ticket_main,
        ticket_special,
        hits,
        special_hit,
        tier,
        run_id,
        cell_id,
    ) in records:
        replay.execute(
            "INSERT INTO replay_backfill_cells VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                cell_id,
                lottery,
                f"s-{lottery}",
                "v1",
                "exec1",
                f"dataset-{lottery}",
                draw_id,
                draw_date,
                "COMPLETE",
                "{}",
            ),
        )
        replay.execute("INSERT INTO replay_backfill_run_cells VALUES(?,?)", (run_id, cell_id))
        replay.execute(
            "INSERT INTO replay_backfill_targets VALUES(?,?,?,?,?,?,?)",
            (
                run_id,
                lottery,
                draw_id,
                draw_date,
                json.dumps(draw_main),
                json.dumps(draw_special),
                f"source-{lottery}",
            ),
        )
        replay.execute(
            "INSERT INTO replay_backfill_tickets VALUES(?,?,?,?,?,?,?)",
            (
                cell_id,
                1,
                json.dumps(ticket_main),
                json.dumps(ticket_special),
                hits,
                special_hit,
                tier,
            ),
        )
    if mutation == "warmup":
        replay.execute(
            "INSERT INTO replay_backfill_cells VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                "c-big-warmup",
                "BIG_LOTTO",
                "s-BIG_LOTTO",
                "v1",
                "exec1",
                "dataset-BIG_LOTTO",
                "103000080",
                "2019-12-31",
                "NOT_ELIGIBLE",
                "{}",
            ),
        )
        replay.execute("INSERT INTO replay_backfill_run_cells VALUES('r-big','c-big-warmup')")
    if mutation == "ticket-position":
        replay.execute(
            "UPDATE replay_backfill_tickets SET ticket_position=2 WHERE cell_identity='c-big'"
        )
    if mutation == "missing-period":
        replay.execute("DELETE FROM replay_backfill_run_cells WHERE run_id='r-big'")
    if mutation == "duplicate-cell":
        replay.execute(
            "INSERT INTO replay_backfill_cells VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                "c-big-duplicate",
                "BIG_LOTTO",
                "s-BIG_LOTTO",
                "v1",
                "exec1",
                "dataset-BIG_LOTTO",
                "103000081",
                "2020-01-01",
                "COMPLETE",
                "{}",
            ),
        )
        replay.execute("INSERT INTO replay_backfill_run_cells VALUES('r-big','c-big-duplicate')")
        replay.execute(
            "INSERT INTO replay_backfill_tickets VALUES(?,?,?,?,?,?,?)",
            ("c-big-duplicate", 1, json.dumps([1, 2, 7, 8, 9, 10]), "[]", 2, 1, "SEVENTH"),
        )
    replay.commit()
    replay.close()

    draws = sqlite3.connect(draws_source)
    draws.execute(
        "CREATE TABLE draws("
        "lottery_type TEXT,draw_number TEXT,draw_date TEXT,"
        "main_numbers_json TEXT,special_numbers_json TEXT)"
    )
    for lottery, draw_id, draw_date, draw_main, draw_special, *_ in records:
        draws.execute(
            "INSERT INTO draws VALUES(?,?,?,?,?)",
            (lottery, draw_id, draw_date, json.dumps(draw_main), json.dumps(draw_special)),
        )
    draws.commit()
    draws.close()

    snapshot_path = isolated_roots / "snapshot.json"
    rankings: dict[str, list[dict[str, object]]] = {}
    for lottery, draw_id, _draw_date, *_rest, run_id, _cell_id in records:
        ticket_count = 1
        row = {
            "rank": 1,
            "run_id": run_id,
            "strategy_id": f"s-{lottery}",
            "strategy_version": "v1",
            "execution_version": "exec1",
            "dataset_identity": f"dataset-{lottery}",
            "ticket_count": ticket_count,
            "target_ids": [draw_id],
            "successes": 1,
            "evaluated": 1,
            "warmup_excluded_count": 0,
            "rate": 1.0,
        }
        if mutation == "warmup" and lottery == "BIG_LOTTO":
            row["target_ids"] = ["103000080", draw_id]
            row["warmup_excluded_count"] = 1
        rankings[f"{lottery}/FULL"] = [dict(row)]
        rankings[f"{lottery}/RECENT_50"] = [dict(row)]
    snapshot_path.write_text(
        json.dumps(
            {
                "rankings": rankings,
                "provenance": {
                    "mode": "experiment",
                    "boundary_isolation": "selection_end_only",
                    "bounds": {
                        "BIG_LOTTO": 103000081,
                        "DAILY_539": 115000102,
                        "POWER_LOTTO": 114000065,
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    boundary_path = isolated_roots / "boundaries.json"
    boundary_path.write_text(
        json.dumps(
            {
                "BIG_LOTTO": {"selection_end": "103000081"},
                "DAILY_539": {"selection_end": "115000102"},
                "POWER_LOTTO": {"selection_end": "114000065"},
            }
        ),
        encoding="utf-8",
    )
    import shutil

    shutil.copyfile(replay_source, replay_clone)
    shutil.copyfile(draws_source, draws_clone)
    for clone, source in ((replay_clone, replay_source), (draws_clone, draws_source)):
        clone.chmod(0o444)
        Path(f"{clone}.holder.json").write_text(
            json.dumps(
                {
                    "holder": "dtw1-test",
                    "source_path": str(source),
                    "source_size_bytes": source.stat().st_size,
                }
            ),
            encoding="utf-8",
        )
    return replay_clone, draws_clone, snapshot_path, boundary_path


def _run(root: Path, args: tuple[Path, Path, Path, Path], out: str = "output") -> int:
    replay_db, draw_db, snapshot, boundaries = args
    return recount.main(
        [
            "--replay-db",
            str(replay_db),
            "--draw-db",
            str(draw_db),
            "--snapshot",
            str(snapshot),
            "--boundaries",
            str(boundaries),
            "--output-dir",
            str(root / out),
            "--holder",
            "dtw1-test",
        ]
    )


def test_frozen_big_lotto_boundary_and_three_match_rule() -> None:
    draw_main = (1, 2, 3, 4, 5, 6)
    draw_special = (7,)
    two_plus_special = (1, 2, 7, 8, 9, 10)
    three_without_special = (1, 2, 3, 8, 9, 10)
    assert (
        recount.independent_ticket_prize(
            "BIG_LOTTO", 103000080, two_plus_special, (), draw_main, draw_special
        )[2]
        is None
    )
    assert (
        recount.independent_ticket_prize(
            "BIG_LOTTO", 103000081, two_plus_special, (), draw_main, draw_special
        )[2]
        == "SEVENTH"
    )
    for draw_id in (103000080, 103000081):
        assert (
            recount.independent_ticket_prize(
                "BIG_LOTTO", draw_id, three_without_special, (), draw_main, draw_special
            )[2]
            == "GENERAL"
        )


@pytest.mark.parametrize("hits", range(6))
def test_daily_539_covers_every_prize_hit_count(hits: int) -> None:
    draw = (1, 2, 3, 4, 5)
    ticket = tuple([*range(1, hits + 1), *range(10, 15 - hits)])
    expected = {2: "FOURTH", 3: "THIRD", 4: "SECOND", 5: "FIRST"}.get(hits)
    assert (
        recount.independent_ticket_prize("DAILY_539", 115000102, ticket, (), draw, ())[2]
        == expected
    )


@pytest.mark.parametrize("hits", range(7))
@pytest.mark.parametrize("second_zone_hit", [False, True])
def test_power_lotto_covers_all_main_and_second_zone_signatures(
    hits: int, second_zone_hit: bool
) -> None:
    draw = (1, 2, 3, 4, 5, 6)
    ticket = tuple([*range(1, hits + 1), *range(10, 16 - hits)])
    special = (1 if second_zone_hit else 2,)
    expected = {
        (6, True): "FIRST",
        (6, False): "SECOND",
        (5, True): "THIRD",
        (5, False): "FOURTH",
        (4, True): "FIFTH",
        (4, False): "SIXTH",
        (3, True): "SEVENTH",
        (2, True): "EIGHTH",
        (3, False): "NINTH",
        (1, True): "GENERAL",
    }.get((hits, second_zone_hit))
    assert (
        recount.independent_ticket_prize("POWER_LOTTO", 114000065, ticket, special, draw, (1,))[2]
        == expected
    )


def test_real_shape_fixture_recounts_all_six_cells_and_reuses_periods(
    isolated_roots: Path,
) -> None:
    inputs = _fixture(isolated_roots)
    assert _run(isolated_roots, inputs) == 0
    with (isolated_roots / "output" / "recount.csv").open(
        encoding="utf-8-sig", newline=""
    ) as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 6
    assert all(row["mismatch_count"] == "0" for row in rows)
    assert sum(int(row["logical_period_checks"]) for row in rows) == 6
    assert sum(int(row["actual_period_calculations"]) for row in rows) == 3
    assert sum(int(row["cache_reused_periods"]) for row in rows) == 3


def test_warmup_period_is_validated_but_not_scored(isolated_roots: Path) -> None:
    inputs = _fixture(isolated_roots, mutation="warmup")
    assert _run(isolated_roots, inputs, "warmup") == 0
    with (isolated_roots / "warmup" / "recount.csv").open(
        encoding="utf-8-sig", newline=""
    ) as stream:
        big_rows = [row for row in csv.DictReader(stream) if row["lottery"] == "BIG_LOTTO"]
    assert len(big_rows) == 2
    assert all(row["warmup_excluded_periods"] == "1" for row in big_rows)
    assert all(row["logical_period_checks"] == "1" for row in big_rows)


@pytest.mark.parametrize(
    "mutation",
    ["wrong-prize", "wrong-zone", "missing-period", "duplicate-cell", "ticket-position"],
)
def test_injected_prize_zone_missing_and_duplicate_errors_fail(
    isolated_roots: Path, mutation: str
) -> None:
    inputs = _fixture(isolated_roots, mutation=mutation)
    expected_exit = 2 if mutation == "ticket-position" else 1
    assert _run(isolated_roots, inputs, mutation) == expected_exit
    if mutation == "ticket-position":
        return
    payload = json.loads(
        (isolated_roots / mutation / "mismatches.json").read_text(encoding="utf-8")
    )
    assert payload


def test_after_selection_boundary_is_rejected_before_database_access(
    isolated_roots: Path,
) -> None:
    replay_db, draw_db, snapshot, boundaries = _fixture(isolated_roots)
    payload = json.loads(snapshot.read_text(encoding="utf-8"))
    payload["rankings"]["BIG_LOTTO/FULL"][0]["target_ids"] = ["103000082"]
    snapshot.write_text(json.dumps(payload), encoding="utf-8")
    assert (
        recount.main(
            [
                "--replay-db",
                str(replay_db),
                "--draw-db",
                str(draw_db),
                "--snapshot",
                str(snapshot),
                "--boundaries",
                str(boundaries),
                "--output-dir",
                str(isolated_roots / "late"),
                "--holder",
                "dtw1-test",
            ]
        )
        == 2
    )
    assert not (isolated_roots / "late" / "recount.csv").exists()


def test_evidence_read_refuses_a_bound_above_experiment_selection_end(
    isolated_roots: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inputs = _fixture(isolated_roots)

    def shorter_experiment_bound(lottery: str, mode: recount.DrawReadMode) -> int:
        assert mode is recount.DrawReadMode.EXPERIMENT
        return {
            "BIG_LOTTO": 103000080,
            "DAILY_539": 115000102,
            "POWER_LOTTO": 114000065,
        }[lottery]

    monkeypatch.setattr(recount, "draw_upper_bound", shorter_experiment_bound)
    assert _run(isolated_roots, inputs, "bound-mismatch") == 2
    assert not (isolated_roots / "bound-mismatch" / "recount.csv").exists()
