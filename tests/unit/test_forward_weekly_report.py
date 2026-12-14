"""Read-only forward weekly report: hand-checked win rates, gaps and remaining draws."""

from __future__ import annotations

import ast
import hashlib
import inspect
import json
import sqlite3
from fractions import Fraction
from pathlib import Path
from typing import cast

import pytest
from tools import msa_forward_weekly_report as cli

from lottolab.application import forward_weekly_report as report_module
from lottolab.application.forward_weekly_report import (
    NO_DATA,
    SAMPLE_SIZE_PATH,
    ForwardReportError,
    build_report,
    load_observations,
    load_sample_size_table,
    settlement_sha256,
)

# 2026-12-01 (Tue) and 2026-12-04 (Fri) fall in ISO week 2026-W49 (Nov 30 - Dec 6);
# 2026-12-08 (Tue) and 2026-12-11 (Fri) fall in 2026-W50 (Dec 7 - Dec 13).
W49_TUE, W49_FRI, W50_TUE, W50_FRI = "2026-12-01", "2026-12-04", "2026-12-08", "2026-12-11"


def _record(
    lottery: str,
    target: str,
    *,
    draw_date: str,
    tickets: int,
    won: bool | None,
    probability: Fraction | None = None,
    stream: str = "native",
    version: int = 1,
) -> dict[str, object]:
    """A settlement record shaped like ``LiveForecastSettlement.to_dict``."""
    scored = won is not None
    record: dict[str, object] = {
        "key": {
            "lottery_type": lottery,
            "target_draw_number": target,
            "forecast_stream_id": stream,
            "version": version,
        },
        "status": "SCORED" if scored else "OUTCOME_UNAVAILABLE",
        "target_draw_date": draw_date,
        "run_id": f"run-{target}-{version}",
        "draw_date": draw_date if scored else None,
        "ticket_count": tickets,
        "repeated_ticket_count": 0,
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
    record["settlement_sha256"] = settlement_sha256(record)
    return record


def _write_jsonl(path: Path, records: list[dict[str, object]]) -> None:
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), "utf-8")


def _rows(value: object) -> list[dict[str, object]]:
    return cast(list[dict[str, object]], value)


def _cell(rows: object, lottery: str, count: int) -> dict[str, object]:
    for row in _rows(rows):
        if row["lottery_type"] == lottery and row["ticket_count"] == count:
            return row
    raise AssertionError(f"no row for {lottery} K={count}")


def _remaining(row: dict[str, object]) -> tuple[object, object]:
    entries = {e["gain_pp"]: e["remaining_draws"] for e in _rows(row["remaining"])}
    return entries[1], entries[2]


BIG_P1 = Fraction(7729, 249711)  # table p0, Big Lotto K=1


@pytest.fixture
def log_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "settlements"
    directory.mkdir()
    big = [
        # Case 1: Big Lotto K=1, 1 win in 4 draws over two weeks, record probability = p0.
        _record(
            "BIG_LOTTO", "115000101", draw_date=W49_TUE, tickets=1, won=True, probability=BIG_P1
        ),
        _record(
            "BIG_LOTTO", "115000102", draw_date=W49_FRI, tickets=1, won=False, probability=BIG_P1
        ),
        _record(
            "BIG_LOTTO", "115000103", draw_date=W50_TUE, tickets=1, won=False, probability=BIG_P1
        ),
        # Case 6: version 1 won, version 2 lost; only version 2 counts.
        _record(
            "BIG_LOTTO", "115000104", draw_date=W50_FRI, tickets=1, won=True, probability=BIG_P1
        ),
        _record(
            "BIG_LOTTO",
            "115000104",
            draw_date=W50_FRI,
            tickets=1,
            won=False,
            probability=BIG_P1,
            version=2,
        ),
        # Case 2: Big Lotto K=3 with its own exact probabilities 1/10, 1/5, 3/10.
        _record(
            "BIG_LOTTO",
            "115000101",
            draw_date=W49_TUE,
            tickets=3,
            won=True,
            probability=Fraction(1, 10),
            stream="k3",
        ),
        _record(
            "BIG_LOTTO",
            "115000102",
            draw_date=W49_FRI,
            tickets=3,
            won=False,
            probability=Fraction(1, 5),
            stream="k3",
        ),
        _record(
            "BIG_LOTTO",
            "115000103",
            draw_date=W50_TUE,
            tickets=3,
            won=True,
            probability=Fraction(3, 10),
            stream="k3",
        ),
        # Case 5: K=12 lies outside the table (K = 1..10).
        _record(
            "BIG_LOTTO",
            "115000101",
            draw_date=W49_TUE,
            tickets=12,
            won=True,
            probability=Fraction(3, 10),
            stream="k12",
        ),
        _record(
            "BIG_LOTTO",
            "115000103",
            draw_date=W50_TUE,
            tickets=12,
            won=False,
            probability=Fraction(3, 10),
            stream="k12",
        ),
        # Case 7: Big Lotto K=2, one record probability 1/20 and one falling back to p0.
        _record(
            "BIG_LOTTO",
            "115000101",
            draw_date=W49_TUE,
            tickets=2,
            won=True,
            probability=Fraction(1, 20),
            stream="k2",
        ),
        _record("BIG_LOTTO", "115000102", draw_date=W49_FRI, tickets=2, won=False, stream="k2"),
    ]
    # Case 3: 539 K=2 without record probabilities -> table p0 2034/9139; 2 wins in 5.
    daily = [
        _record("DAILY_539", f"11500030{i}", draw_date=day, tickets=2, won=won)
        for i, (day, won) in enumerate(
            [
                (W49_TUE, True),
                (W49_FRI, False),
                (W50_TUE, True),
                (W50_TUE, False),
                (W50_FRI, False),
            ],
            start=1,
        )
    ]
    # Case 4: Power Lotto K=5, 0 wins in 2 evaluated draws plus 1 OUTCOME_UNAVAILABLE.
    power = [
        _record("POWER_LOTTO", "115000097", draw_date=W49_TUE, tickets=5, won=False),
        _record("POWER_LOTTO", "115000098", draw_date=W49_FRI, tickets=5, won=False),
        _record("POWER_LOTTO", "115000099", draw_date=W50_TUE, tickets=5, won=None),
    ]
    _write_jsonl(directory / "big.jsonl", big)
    (directory / "nested").mkdir()
    (directory / "nested" / "daily.json").write_text(json.dumps(daily), "utf-8")
    _write_jsonl(directory / "power.jsonl", power)
    return directory


def _report(log_dir: Path) -> dict[str, object]:
    return build_report(load_observations(log_dir), load_sample_size_table())


def test_case1_big_lotto_k1_cumulative_and_weekly(log_dir: Path) -> None:
    report = _report(log_dir)
    weeks = _rows(report["weeks"])
    assert [w["week"] for w in weeks] == ["2026-W49", "2026-W50"]
    w49 = _cell(weeks[0]["rows"], "BIG_LOTTO", 1)
    # Hand: 1 win / 2 draws = 0.5; 0.5 - 0.030952 = 0.469048; 2105 - 2 = 2103, 590 - 2 = 588.
    assert (w49["wins"], w49["evaluated_draws"], w49["observed_rate"]) == (1, 2, 0.5)
    assert w49["theoretical_rate"] == 0.030952
    assert w49["gap"] == 0.469048
    assert _remaining(w49) == (2103, 588)
    w50 = _cell(weeks[1]["rows"], "BIG_LOTTO", 1)
    # Hand: cumulative 1/4 = 0.25; gap 0.25 - 0.030952 = 0.219048; 2101 and 586 remain.
    assert (w50["wins"], w50["evaluated_draws"], w50["observed_rate"]) == (1, 4, 0.25)
    assert (w50["week_wins"], w50["week_evaluated_draws"]) == (0, 2)
    assert w50["gap"] == 0.219048
    assert _remaining(w50) == (2101, 586)
    assert w50["gap_exact"] == "218795/998844"  # 1/4 - 7729/249711 = (249711 - 30916) / 998844


def test_case2_record_exact_probabilities_are_averaged(log_dir: Path) -> None:
    row = _cell(_report(log_dir)["summary"], "BIG_LOTTO", 3)
    # Hand: 2/3 = 0.666667; mean(1/10, 1/5, 3/10) = 1/5; gap 7/15 = 0.466667.
    assert row["observed_rate"] == 0.666667
    assert row["theoretical_rate_exact"] == "1/5"
    assert row["gap_exact"] == "7/15"
    assert row["gap"] == 0.466667
    assert row["theoretical_source"] == "record_exact"
    assert _remaining(row) == (5408 - 3, 1412 - 3)


def test_case3_missing_probability_uses_table_p0(log_dir: Path) -> None:
    row = _cell(_report(log_dir)["summary"], "DAILY_539", 2)
    # Hand: 2/5 = 0.4; p0 2034/9139 = 0.222563; gap 8108/45695 = 0.177437.
    assert (row["wins"], row["evaluated_draws"], row["observed_rate"]) == (2, 5, 0.4)
    assert row["theoretical_rate"] == 0.222563
    assert row["theoretical_source"] == "sample_size_table"
    assert row["gap_exact"] == "8108/45695"
    assert row["gap"] == 0.177437
    assert _remaining(row) == (10855, 2751)


def test_case4_outcome_unavailable_is_missing_not_evaluated(log_dir: Path) -> None:
    row = _cell(_report(log_dir)["summary"], "POWER_LOTTO", 5)
    # Hand: 0/2 = 0; p0 2997895/5521362 = 0.542963; gap -0.542963; 15318-2, 3825-2.
    assert (row["wins"], row["evaluated_draws"], row["missing_draws"]) == (0, 2, 1)
    assert row["observed_rate"] == 0.0
    assert row["gap"] == -0.542963
    assert _remaining(row) == (15316, 3823)


def test_case5_ticket_count_outside_table_has_no_remaining(log_dir: Path) -> None:
    row = _cell(_report(log_dir)["summary"], "BIG_LOTTO", 12)
    # Hand: 1/2 = 0.5; theoretical 3/10; gap 1/5 = 0.2; no table row for K=12.
    assert (row["observed_rate"], row["theoretical_rate"], row["gap"]) == (0.5, 0.3, 0.2)
    assert _remaining(row) == (None, None)
    assert "| BIG_LOTTO | 12 | 1/2 | 0 | 50.00% | 30.00% | +20.00pp | 表外 | 表外 |" in (
        report_module.render_markdown(_report(log_dir))
    )


def test_case6_only_latest_version_counts(log_dir: Path) -> None:
    report = _report(log_dir)
    assert report["superseded_versions"] == 1
    row = _cell(report["summary"], "BIG_LOTTO", 1)
    assert (row["wins"], row["evaluated_draws"]) == (1, 4)


def test_case7_mixed_probability_sources(log_dir: Path) -> None:
    row = _cell(_report(log_dir)["summary"], "BIG_LOTTO", 2)
    # Hand: (1/20 + 220923/3579191) / 2 = (0.05 + 0.061724) / 2 = 0.055862; gap 0.444138.
    assert row["theoretical_rate"] == 0.055862
    assert row["gap"] == 0.444138
    assert row["theoretical_source"] == "mixed"
    assert _remaining(row) == (3818, 1013)


def test_case8_remaining_draws_stop_at_zero(tmp_path: Path) -> None:
    records = [
        _record(
            "BIG_LOTTO",
            str(115001000 + i),
            draw_date=W49_TUE,
            tickets=1,
            won=i % 20 == 0,
            probability=BIG_P1,
        )
        for i in range(600)
    ]
    _write_jsonl(tmp_path / "many.jsonl", records)
    row = _cell(_report(tmp_path)["summary"], "BIG_LOTTO", 1)
    # Hand: 30 wins / 600 = 0.05; gap 0.05 - 0.030952 = 0.019048; 2105-600 = 1505, 590-600 -> 0.
    assert (row["wins"], row["evaluated_draws"], row["observed_rate"]) == (30, 600, 0.05)
    assert row["gap"] == 0.019048
    assert _remaining(row) == (1505, 0)


def test_markdown_and_json_outputs(log_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--log-dir", str(log_dir), "--format", "json"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert document["status"] == "DESCRIPTIVE_ONLY"
    assert document["records_used"] == 19  # 20 records, one superseded version
    assert len(document["summary"]) == 3 * 11  # K = 1..10 plus the K=12 seen in records
    assert cli.main(["--log-dir", str(log_dir)]) == 0
    markdown = capsys.readouterr().out
    assert markdown.startswith("# 前瞻追蹤週報")
    assert "## 2026-W49（2026-11-30 ~ 2026-12-06）" in markdown  # noqa: RUF001
    assert "| BIG_LOTTO | 1 | 1/4 | 0 | 0/2 | 25.00% | 3.10% | +21.90pp | 2101 | 586 |" in markdown
    assert "| POWER_LOTTO | 5 | 0/2 | 1 | 0.00% | 54.30% | -54.30pp | 15316 | 3823 |" in markdown


def test_no_records_show_no_data(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    only_big = tmp_path / "only_big"
    only_big.mkdir()
    _write_jsonl(
        only_big / "a.jsonl",
        [
            _record(
                "BIG_LOTTO",
                "115000101",
                draw_date=W49_TUE,
                tickets=1,
                won=False,
                probability=BIG_P1,
            )
        ],
    )
    report = _report(only_big)
    for lottery in ("DAILY_539", "POWER_LOTTO"):
        first_week = _rows(_rows(report["weeks"])[0]["rows"])
        week_row = next(r for r in first_week if r["lottery_type"] == lottery)
        assert week_row["display"] == NO_DATA
        for count in range(1, 11):
            assert _cell(report["summary"], lottery, count)["display"] == NO_DATA
    assert _cell(report["summary"], "BIG_LOTTO", 4)["display"] == NO_DATA
    assert cli.main(["--log-dir", str(only_big)]) == 0
    markdown = capsys.readouterr().out
    assert "| DAILY_539 | — | 尚無資料 |" in markdown
    assert "| POWER_LOTTO | 7 | 尚無資料 |" in markdown

    empty = tmp_path / "empty"
    empty.mkdir()
    for argv in (
        ["--log-dir", str(empty)],
        ["--log-dir", str(tmp_path / "absent"), "--format", "json"],
    ):
        assert cli.main(argv) == 0
    out = capsys.readouterr().out
    assert out.count(NO_DATA) >= 30


def test_only_missing_draws_show_no_data(tmp_path: Path) -> None:
    _write_jsonl(
        tmp_path / "m.jsonl",
        [_record("POWER_LOTTO", "115000099", draw_date=W50_TUE, tickets=3, won=None)],
    )
    row = _cell(_report(tmp_path)["summary"], "POWER_LOTTO", 3)
    assert (row["status"], row["display"], row["missing_draws"]) == ("ONLY_MISSING", NO_DATA, 1)
    assert "尚無資料（缺漏 1）" in report_module.render_markdown(_report(tmp_path))  # noqa: RUF001


def test_tampered_record_is_rejected(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    record = _record("BIG_LOTTO", "115000101", draw_date=W49_TUE, tickets=1, won=False)
    record["any_prize"] = True
    _write_jsonl(tmp_path / "t.jsonl", [record])
    with pytest.raises(ForwardReportError, match="hash mismatch"):
        load_observations(tmp_path)
    assert cli.main(["--log-dir", str(tmp_path)]) == 2
    assert "hash mismatch" in capsys.readouterr().err


def _snapshot(root: Path) -> dict[str, tuple[str, int]]:
    return {
        str(path.relative_to(root)): (
            hashlib.sha256(path.read_bytes()).hexdigest(),
            path.stat().st_mtime_ns,
        )
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_read_only_writes_no_database_or_file(
    log_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db = tmp_path / "forward.db"
    with sqlite3.connect(db) as connection:
        connection.execute("CREATE TABLE marker (value INTEGER)")
    connection.close()

    def refuse_connect(*_args: object, **_kwargs: object) -> sqlite3.Connection:
        raise AssertionError("the weekly report must not open a database")

    monkeypatch.setattr(sqlite3, "connect", refuse_connect)
    monkeypatch.chdir(tmp_path)
    before = _snapshot(tmp_path)
    table_before = SAMPLE_SIZE_PATH.read_bytes(), SAMPLE_SIZE_PATH.stat().st_mtime_ns
    for output_format in ("markdown", "json"):
        assert cli.main(["--log-dir", str(log_dir), "--format", output_format]) == 0
    assert capsys.readouterr().out
    assert _snapshot(tmp_path) == before
    assert (SAMPLE_SIZE_PATH.read_bytes(), SAMPLE_SIZE_PATH.stat().st_mtime_ns) == table_before
    assert not list(tmp_path.glob("*.db-*"))


def test_report_sources_have_no_write_or_database_calls() -> None:
    for module in (report_module, cli):
        tree = ast.parse(inspect.getsource(module))
        names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
        attributes = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
        assert "sqlite3" not in names
        assert not attributes & {"write_text", "write_bytes", "mkdir", "unlink", "connect"}
        opens = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "open"
        ]
        assert not opens
