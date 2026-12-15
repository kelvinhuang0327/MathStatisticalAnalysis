"""The retired ``msa_weekly_forward_report`` (#739) is an alias of ``msa_forward_weekly_report``.

Both commands must print the same stdout for the same arguments, in Markdown and JSON;
the alias only adds a one-line deprecation notice on stderr.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from fractions import Fraction
from pathlib import Path
from typing import cast

import pytest
from tools import forward_weekly_report_sources as sources
from tools import msa_forward_weekly_report as kept
from tools import msa_weekly_forward_report as alias

from lottolab.application.forward_weekly_report import settlement_sha256

REPO_ROOT = Path(__file__).resolve().parents[2]


def _record(
    lottery: str,
    target: str,
    draw_date: str,
    *,
    tickets: int,
    won: bool | None,
    probability: Fraction | None,
    version: int = 1,
) -> dict[str, object]:
    scored = won is not None
    record: dict[str, object] = {
        "key": {
            "lottery_type": lottery,
            "target_draw_number": target,
            "forecast_stream_id": "native",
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
            else {"numerator": probability.numerator, "denominator": probability.denominator}
        ),
        "any_prize": won,
        "tickets": [],
    }
    record["settlement_sha256"] = settlement_sha256(record)
    return record


RECORDS = [
    _record("BIG_LOTTO", "115000101", "2026-12-01", tickets=1, won=True, probability=None),
    _record(
        "BIG_LOTTO", "115000102", "2026-12-04", tickets=1, won=False, probability=Fraction(1, 30)
    ),
    _record("BIG_LOTTO", "115000103", "2026-12-08", tickets=3, won=True, probability=None),
    _record(
        "BIG_LOTTO", "115000103", "2026-12-08", tickets=3, won=False, probability=None, version=2
    ),
    _record("DAILY_539", "115000301", "2026-12-01", tickets=2, won=True, probability=None),
    _record("DAILY_539", "115000302", "2026-12-09", tickets=2, won=False, probability=None),
    _record("POWER_LOTTO", "115000098", "2026-12-04", tickets=5, won=False, probability=None),
    _record("POWER_LOTTO", "115000099", "2026-12-08", tickets=5, won=None, probability=None),
]


@pytest.fixture
def log_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "logs"
    directory.mkdir()
    (directory / "a.jsonl").write_text(
        "".join(json.dumps(record) + "\n" for record in RECORDS), "utf-8"
    )
    return directory


@pytest.fixture
def verified_argv(log_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    research, draws = tmp_path / "research.db", tmp_path / "draws.db"
    with sqlite3.connect(research) as connection:
        connection.execute(
            "CREATE TABLE research_live_forecast_versions (lottery_type TEXT, "
            "target_draw_number TEXT, forecast_stream_id TEXT, version INTEGER, "
            "target_draw_date TEXT, committed_at TEXT)"
        )
        for record in RECORDS:
            key = cast(dict[str, object], record["key"])
            connection.execute(
                "INSERT INTO research_live_forecast_versions VALUES (?, ?, ?, ?, ?, ?)",
                (
                    key["lottery_type"],
                    key["target_draw_number"],
                    key["forecast_stream_id"],
                    key["version"],
                    record["target_draw_date"],
                    f"{record['target_draw_date']}T09:00:00Z",
                ),
            )
    connection.close()
    with sqlite3.connect(draws) as connection:
        connection.execute("CREATE TABLE draws (lottery_type TEXT, draw_number TEXT)")
        connection.executemany(
            "INSERT INTO draws VALUES (?, ?)",
            [("BIG_LOTTO", "115000103"), ("DAILY_539", "115000302"), ("POWER_LOTTO", "115000099")],
        )
    connection.close()

    def wide_bound(_lottery: str) -> int:
        return 999_999_999

    monkeypatch.setattr(sources, "draw_upper_bound", wide_bound)
    # The synthetic draw ids reuse real reserved (holdout) ids. This test checks that the
    # alias and the kept command print the same output; the holdout guard has its own test
    # in tests/unit/test_holdout_read_guard.py.
    monkeypatch.setattr(sources, "assert_no_reserved_draws", _skip_reserved_check)
    return ["--log-dir", str(log_dir), "--research-db", str(research), "--draw-db", str(draws)]


def _skip_reserved_check(*_args: object, **_kwargs: object) -> None:
    return None


def _run_both(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[str, str, str, str]:
    assert kept.main(argv) == 0
    kept_out = capsys.readouterr()
    assert alias.main(argv) == 0
    alias_out = capsys.readouterr()
    return kept_out.out, kept_out.err, alias_out.out, alias_out.err


@pytest.mark.parametrize("output_format", ["markdown", "json"])
def test_alias_prints_identical_stdout_for_settlement_logs(
    log_dir: Path, output_format: str, capsys: pytest.CaptureFixture[str]
) -> None:
    kept_out, kept_err, alias_out, alias_err = _run_both(
        ["--log-dir", str(log_dir), "--format", output_format], capsys
    )
    assert kept_out == alias_out
    assert kept_err == ""
    assert alias_err == alias.DEPRECATION_NOTICE + "\n"
    assert "msa_forward_weekly_report.py" in alias_err
    if output_format == "json":
        document = json.loads(alias_out)
        assert (document["records_used"], document["superseded_versions"]) == (7, 1)
    else:
        assert alias_out.startswith("# 前瞻追蹤週報")


@pytest.mark.parametrize("output_format", ["markdown", "json"])
def test_alias_prints_identical_stdout_for_verified_logs(
    verified_argv: list[str], output_format: str, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = [
        *verified_argv,
        "--power-results",
        str(REPO_ROOT / "docs/research/forward-power-sample-size-r1.json"),
    ]
    kept_out, _, alias_out, alias_err = _run_both([*argv, "--format", output_format], capsys)
    assert kept_out == alias_out
    assert alias_err.count("\n") == 1
    if output_format == "json":
        assert json.loads(alias_out)["input_source"] == "settlement_logs_verified"


def test_alias_passes_errors_through_unchanged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "bad.json").write_text("{", "utf-8")
    assert kept.main(["--log-dir", str(tmp_path)]) == 2
    kept_err = capsys.readouterr().err
    assert alias.main(["--log-dir", str(tmp_path)]) == 2
    alias_err = capsys.readouterr().err
    assert alias_err == alias.DEPRECATION_NOTICE + "\n" + kept_err


@pytest.mark.parametrize("output_format", ["markdown", "json"])
def test_scripts_print_identical_stdout(log_dir: Path, tmp_path: Path, output_format: str) -> None:
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    outputs: list[subprocess.CompletedProcess[str]] = [
        subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "tools" / script),
                "--log-dir",
                str(log_dir),
                "--format",
                output_format,
            ],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        for script in ("msa_forward_weekly_report.py", "msa_weekly_forward_report.py")
    ]
    kept_run, alias_run = outputs
    assert (kept_run.returncode, alias_run.returncode) == (0, 0), alias_run.stderr
    assert kept_run.stdout == alias_run.stdout
    assert kept_run.stdout
    assert alias_run.stderr.strip() == alias.DEPRECATION_NOTICE
