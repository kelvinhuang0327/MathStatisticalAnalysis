from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from tools import msa_acceptance_report as report
from tools import msa_ranking_acceptance as acceptance

from lottolab.infrastructure.persistence import project_database_paths, replay_backfill_store


def _item(strategy: str, rank: int | None, **extra: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "strategy_id": strategy,
        "strategy_version": "v1",
        "ticket_count": 3,
        "rank": rank,
        "successes": 30,
        "evaluated": 200,
        "missing": 0,
        "rate": 0.15,
        "baseline": 0.0886,
        "delta": 0.0614,
        "exact_expectation": 0.09,
        "structural_gain": 0.0014,
        "predictive_gain": 0.06,
        "predictive_gain_p_holm": 0.012,
        "unknown_reason": None,
    }
    base.update(extra)
    return base


def _snapshot(*items: dict[str, Any]) -> dict[str, Any]:
    return {"rankings": {"BIG_LOTTO/FULL": list(items)}}


def test_ranking_row_has_the_required_columns() -> None:
    row = report.ranking_row(_item("a", 1))
    assert row == (
        "1 | a | 3 | 30/200 | 0 | 15.000% | 8.860% | +6.140 | 9.000% | +0.140 | +6.000 | 0.0120"
    )


def test_missing_values_render_as_dashes() -> None:
    row = report.ranking_row(
        _item(
            "b",
            None,
            successes=None,
            rate=None,
            baseline=None,
            delta=None,
            exact_expectation=None,
            structural_gain=None,
            predictive_gain=None,
            predictive_gain_p_holm=None,
            missing=4,
        )
    )
    assert row == "- | b | 3 | - | 4 | - | - | - | - | - | - | -"


def test_summary_counts() -> None:
    summary = report.summarize(
        "BIG_LOTTO/FULL",
        [_item("a", 1), _item("b", None, missing=2, delta=None), _item("c", 2, delta=-0.01)],
    )
    assert (summary.strategies, summary.ranked, summary.with_missing, summary.positive_delta) == (
        3,
        2,
        1,
        1,
    )


def test_report_lists_ranked_first_and_reasons_for_the_rest() -> None:
    text = report.build_report(
        database="/x/copy.db",
        snapshot=_snapshot(
            _item("late", None, unknown_reason="FAILED cells: 2"),
            _item("second", 2),
            _item("first", 1),
        ),
        structural=None,
        comparison=None,
    )
    table = [line for line in text.splitlines() if line.count(" | ") == 11]
    assert [line.split(" | ")[1] for line in table[2:]] == ["first", "second", "late"]
    assert "- late: FAILED cells: 2" in text
    assert "BIG_LOTTO/FULL | 3 | 2 | 0 | 3" in text


def test_report_includes_comparison_and_structural_tables() -> None:
    text = report.build_report(
        database="/x/copy.db",
        snapshot=_snapshot(_item("a", 1)),
        structural={
            "variants": [
                {
                    "strategy_id": "a_layout",
                    "ticket_count": 3,
                    "original_win_probability_percent": 8.9,
                    "structural_win_probability_percent": 9.1,
                    "random_win_probability_percent": 8.86,
                    "gain_percentage_points": 0.24,
                }
            ],
            "unsupported": [{"source_strategy_id": "big", "ticket_count": 80}],
        },
        comparison=(1, ["BIG_LOTTO/FULL: RANK ORDER CHANGED"]),
    )
    assert "結論:排名順序有變動" in text
    assert "a_layout | 3 | 8.9% | 9.1% | 8.86% | 0.24" in text
    assert "big | 80 | 無已知版面 | - | - | -" in text


def test_structural_payload_uses_selection_boundary(tmp_path: Path) -> None:
    database = tmp_path / "copy.db"
    with sqlite3.connect(database) as connection:
        connection.executescript(replay_backfill_store.SCHEMA_SQL)
        for draw in ("115000011", "115000012"):
            connection.execute(
                "INSERT INTO replay_backfill_cells(cell_identity, lottery_type, strategy_id, "
                "strategy_version, execution_version, dataset_identity, target_draw_id, "
                "target_draw_date, execution_status, result_identity, payload_json) "
                "VALUES (?, 'BIG_LOTTO', 'demo', 'v', 'e', 'd', ?, ?, 'COMPLETE', 'r', '{}')",
                (draw, draw, draw),
            )
            connection.execute(
                "INSERT INTO replay_backfill_tickets(cell_identity, ticket_position, "
                "main_numbers_json, special_numbers_json) VALUES (?, 0, ?, '[]')",
                (draw, json.dumps([1, 2, 3, 4, 5, 6])),
            )
    payload = report.structural_payload(database)
    assert payload is not None
    assert payload["run_id"] == "ALL_RUNS"
    assert payload["selection_end"] == "115000011"
    assert payload["variants"][0]["target_draw_id"] == "115000011"


class _Store:
    def __init__(self, *_: Any, **__: Any) -> None:
        pass


def _allow_copy(_: Path) -> None:
    pass


def _patch_store(monkeypatch: pytest.MonkeyPatch, snapshot: dict[str, Any]) -> None:
    monkeypatch.setattr(replay_backfill_store, "SQLiteBackfillStore", _Store)

    def fake_snapshot(*_: object) -> dict[str, Any]:
        return snapshot

    monkeypatch.setattr(acceptance, "take_snapshot", fake_snapshot)
    monkeypatch.setattr(acceptance, "_refuse_official_database", _allow_copy)


def test_main_writes_report_and_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database = tmp_path / "copy.db"
    database.write_bytes(b"")
    _patch_store(monkeypatch, _snapshot(_item("a", 1)))
    out = tmp_path / "out"
    code = report.main(["--db", str(database), "--out-dir", str(out), "--skip-structural"])
    assert code == 0
    assert (
        json.loads((out / "snapshot.json").read_text())["rankings"]["BIG_LOTTO/FULL"][0][
            "strategy_id"
        ]
        == "a"
    )
    assert "# 真實資料驗收報告" in (out / "report.md").read_text()
    assert "已產出\uff0c未比較" in (out / "report.md").read_text()


def test_strict_report_without_base_is_incomparable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "copy.db"
    database.touch()
    _patch_store(monkeypatch, _snapshot(_item("a", 1)))

    def fake_strict(*_: object) -> dict[str, Any]:
        return _snapshot(_item("a", 1))

    monkeypatch.setattr(acceptance, "take_strict_snapshot", fake_strict)
    out = tmp_path / "out"
    code = report.main(
        [
            "--db",
            str(database),
            "--out-dir",
            str(out),
            "--skip-structural",
            "--strict",
            "--window",
            "FULL",
        ]
    )
    assert code == 2
    assert "無法比較" in (out / "report.md").read_text()
    assert "已產出\uff0c未比較" in (out / "report.md").read_text()


def test_strict_report_uses_shared_regression_comparator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "copy.db"
    database.touch()
    rows = [
        _item(
            str(i),
            i + 1,
            execution_version="e",
            dataset_identity="d",
            run_id="r",
            scope_status="MANIFEST",
        )
        for i in range(6)
    ]
    before = _snapshot(*rows)
    before["provenance"] = {
        "version": 1,
        "revision": "a" * 40,
        "mode": "experiment",
        "bounds": {"BIG_LOTTO": 123},
        "fingerprints": {"BIG_LOTTO/FULL": "b" * 64},
    }
    after = json.loads(json.dumps(before))
    for row in after["rankings"]["BIG_LOTTO/FULL"][1:]:
        row.update(rank=None, rate=None, unknown_reason="synthetic withholding")
    base = tmp_path / "base.json"
    base.write_text(json.dumps(before))
    _patch_store(monkeypatch, after)

    def fake_strict(*_: object) -> dict[str, Any]:
        return after

    monkeypatch.setattr(acceptance, "take_strict_snapshot", fake_strict)
    out = tmp_path / "out"
    assert (
        report.main(
            [
                "--db",
                str(database),
                "--out-dir",
                str(out),
                "--skip-structural",
                "--strict",
                "--window",
                "FULL",
                "--base",
                str(base),
            ]
        )
        == 1
    )
    assert "FAIL:" in (out / "report.md").read_text()


def test_main_exit_code_follows_base_comparison(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "copy.db"
    database.write_bytes(b"")
    base = tmp_path / "base.json"
    base.write_text(json.dumps(_snapshot(_item("a", 1), _item("b", 2))))
    _patch_store(monkeypatch, _snapshot(_item("b", 1), _item("a", 2)))
    args = ["--db", str(database), "--out-dir", str(tmp_path / "o"), "--skip-structural"]
    assert report.main([*args, "--base", str(base)]) == 1
    _patch_store(monkeypatch, _snapshot(_item("a", 1), _item("b", 2)))
    assert report.main([*args, "--base", str(base)]) == 0
    base.write_text(json.dumps({"rankings": {"DAILY_539/FULL": []}}))
    assert report.main([*args, "--base", str(base)]) == 2


def test_main_rejects_missing_database_and_bad_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert report.main(["--db", str(tmp_path / "nope.db"), "--out-dir", str(tmp_path)]) == 2
    database = tmp_path / "copy.db"
    database.write_bytes(b"")
    monkeypatch.setattr(acceptance, "_refuse_official_database", _allow_copy)
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    assert report.main(["--db", str(database), "--out-dir", str(tmp_path), "--base", str(bad)]) == 2


def test_main_refuses_the_official_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    official = tmp_path / "official.db"
    official.write_bytes(b"")

    def registered(_: object) -> dict[str, str]:
        return {"LOTTOLAB_REPLAY_BACKFILL_DB": str(official)}

    monkeypatch.setattr(project_database_paths, "project_database_environment", registered)
    with pytest.raises(SystemExit, match="refusing the registered official database"):
        report.main(["--db", str(official), "--out-dir", str(tmp_path / "o")])


def _structural_database(path: Path, selection_end: str) -> None:
    import sqlite3

    from lottolab.infrastructure.persistence.replay_backfill_store import SCHEMA_SQL

    tickets = ((1, 2, 3, 4, 5, 6), (1, 2, 3, 4, 5, 7), (1, 2, 3, 4, 6, 7))
    with sqlite3.connect(path) as connection:
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_runs(run_id, manifest_json, expected_cells) "
            "VALUES ('run-1', '{}', 1)"
        )
        connection.execute(
            "INSERT INTO replay_backfill_cells(cell_identity, lottery_type, strategy_id, "
            "strategy_version, execution_version, dataset_identity, target_draw_id, "
            "target_draw_date, execution_status, result_identity, payload_json) "
            "VALUES ('c1', 'BIG_LOTTO', 'clustered', 'v1', 'e1', 'd1', ?, '2026-01-08', "
            "'COMPLETE', 'r', '{}')",
            (selection_end,),
        )
        connection.execute("INSERT INTO replay_backfill_run_cells VALUES ('run-1', 'c1')")
        for position, ticket in enumerate(tickets):
            connection.execute(
                "INSERT INTO replay_backfill_tickets(cell_identity, ticket_position, "
                "main_numbers_json, special_numbers_json) VALUES ('c1', ?, ?, '[]')",
                (position, json.dumps(list(ticket))),
            )


def test_structural_payload_reads_a_database_copy(tmp_path: Path) -> None:
    from tools import msa_structural_variants as variants_cli

    from lottolab.application.biglotto_layout_catalog import OFFICIAL_ANY_PRIZE

    selection_end = variants_cli.biglotto_selection_end()
    database = tmp_path / "copy.db"
    _structural_database(database, selection_end)
    before = database.read_bytes()

    payload = report.structural_payload(database)

    assert payload is not None
    assert payload["definition"] == OFFICIAL_ANY_PRIZE
    assert payload["selection_end"] == selection_end
    assert [item["strategy_id"] for item in payload["variants"]] == ["clustered_layout"]
    assert database.read_bytes() == before


def test_structural_payload_is_none_without_cells(tmp_path: Path) -> None:
    import sqlite3

    from lottolab.infrastructure.persistence.replay_backfill_store import SCHEMA_SQL

    database = tmp_path / "empty.db"
    with sqlite3.connect(database) as connection:
        connection.executescript(SCHEMA_SQL)

    assert report.structural_payload(database) is None
