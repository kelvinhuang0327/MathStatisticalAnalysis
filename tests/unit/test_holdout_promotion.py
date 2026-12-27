from __future__ import annotations

import importlib.util
import itertools
import json
import os
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Sequence
from datetime import date
from fractions import Fraction
from math import prod
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from tests.msa_tool_version_support import stub_official_tool_version

from lottolab.application.holdout import promotion as h
from lottolab.research.b649_official_any_prize_exact import evaluate_portfolio

ROOT = Path(__file__).resolve().parents[2]
TODAY = date(2026, 12, 9)
SOURCE: dict[str, Any] = {"git_commit": "a" * 40, "parameters": {"size": 1}, "seed": 0}
HOLDOUT_ID = "2026-12-09"


def fake_probability(_portfolio: tuple[tuple[int, ...], ...]) -> Fraction:
    return Fraction(1, 10)


def confirm_yes(_prompt: str) -> str:
    return "y"


def confirm_no(_prompt: str) -> str:
    return "n"


def samples(win: bool = False) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    ids = h.load_boundaries()["BIG_LOTTO"]["holdout_draw_ids"]
    tickets = [{"draw_id": d, "tickets": [[1, 2, 3, 4, 5, 6]]} for d in ids]
    main = [1, 2, 3, 4, 5, 6] if win else [10, 11, 12, 13, 14, 15]
    draws = [{"draw_id": d, "main_numbers": main, "special_number": 20} for d in ids]
    return tickets, draws


def pin(monkeypatch: pytest.MonkeyPatch, draws: list[dict[str, Any]]) -> dict[str, Any]:
    """Pin the given synthetic outcomes in place of the real holdout hash."""

    bounds: dict[str, Any] = json.loads(json.dumps(h.load_boundaries()))
    bounds["BIG_LOTTO"]["holdout_outcome_sha256"] = h.canonical_sha256(draws)

    def pinned(_path: Path = h.BOUNDARIES) -> dict[str, Any]:
        return bounds

    monkeypatch.setattr(h, "load_boundaries", pinned)
    return bounds


def returning(value: dict[str, Any]) -> Callable[[], dict[str, Any]]:
    def get() -> dict[str, Any]:
        return value

    return get


def load_cli() -> ModuleType:
    spec = importlib.util.spec_from_file_location("msa_promote", ROOT / "tools/msa_promote.py")
    assert spec and spec.loader
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    return cli


def run_cli_without_live_version_check(
    arguments: Sequence[str],
) -> subprocess.CompletedProcess[str]:
    command = (
        "from tools import msa_promote; "
        "msa_promote.check_official_tool_version = lambda *_args, **_kwargs: 0; "
        "raise SystemExit(msa_promote.main())"
    )
    return subprocess.run(
        [sys.executable, "-B", "-c", command, *arguments],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )


def fresh_checkout(_tool_name: str, _args: Sequence[str] | None = None) -> int:
    """Stand in for the live origin/main check so CI merges cannot change results."""
    return 0


def stale_checkout(_tool_name: str, _args: Sequence[str] | None = None) -> int:
    raise AssertionError("freshness must not run before argument and terminal checks")


def test_poisson_binomial_brute_force() -> None:
    for n in range(1, 13):
        ps = [Fraction((i % 4) + 1, 5) for i in range(n)]
        for k in range(n + 1):
            brute = sum(
                (
                    prod(
                        (p if bit else 1 - p for p, bit in zip(ps, bits, strict=True)),
                        start=Fraction(1),
                    )
                    for bits in itertools.product((0, 1), repeat=n)
                    if sum(bits) >= k
                ),
                Fraction(0),
            )
            assert h.poisson_binomial_tail(ps, k) == brute


@pytest.mark.parametrize(
    "portfolio",
    [
        ((1, 2, 3, 4, 5, 6),),
        ((1, 2, 3, 4, 5, 6), (1, 2, 3, 7, 8, 9)),
        ((1, 2, 3, 4, 5, 6), (7, 8, 9, 10, 11, 12)),
    ],
)
def test_exact_probability_matches_existing(portfolio: tuple[tuple[int, ...], ...]) -> None:
    assert h.portfolio_probability(portfolio) == evaluate_portfolio(portfolio).official_any_prize


def test_boundaries_validate_and_hide_holdout(tmp_path: Path) -> None:
    bounds = h.load_boundaries()
    expected_deferred = {
        "BIG_LOTTO": ("115000112", "115000112", 1),
        "DAILY_539": ("115000203", "115000296", 94),
        "POWER_LOTTO": ("115000062", "115000098", 37),
    }
    assert isinstance(bounds["BIG_LOTTO"]["holdout_outcome_sha256"], str)
    for lottery, b in bounds.items():
        assert len(b["holdout_draw_ids"]) == 100
        deferred = b["deferred_selection_draw_ids"]
        assert (deferred[0], deferred[-1], len(deferred)) == expected_deferred[lottery]
        assert h.visible_history(lottery, [b["selection_end"]], h.DrawReadMode.EXPERIMENT) == [
            b["selection_end"]
        ]
        with pytest.raises(ValueError, match="deferred next-selection period"):
            h.visible_history(lottery, [deferred[0]], h.DrawReadMode.EXPERIMENT)
        for draw in b["holdout_draw_ids"]:
            with pytest.raises(ValueError, match="selection end"):
                h.visible_history(lottery, [draw], h.DrawReadMode.EXPERIMENT)
    for change in (
        "missing",
        "reverse",
        "gap",
        "end",
        "year_end",
        "hash",
        "missing_deferred",
        "deferred_gap",
    ):
        obj = json.loads(json.dumps(bounds))
        b = obj["POWER_LOTTO"]
        if change == "missing":
            b["holdout_draw_ids"].pop()
        if change == "reverse":
            b["holdout_draw_ids"].reverse()
        if change == "gap":
            b["holdout_draw_ids"][10] = b["holdout_draw_ids"][11]
        if change == "end":
            b["selection_end"] = "114000064"
        if change == "year_end":
            b["year_end_ids"] = {}
        if change == "hash":
            b["holdout_outcome_sha256"] = "not-a-sha256"
        if change == "missing_deferred":
            del b["deferred_selection_draw_ids"]
        if change == "deferred_gap":
            b["deferred_selection_draw_ids"].pop(1)
        path = tmp_path / "bounds.json"
        path.write_text(json.dumps(obj))
        with pytest.raises(ValueError):
            h.load_boundaries(path)


def test_threshold_is_fixed_and_family_rate_is_capped() -> None:
    b = h.load_boundaries()["BIG_LOTTO"]
    threshold = h.check_threshold(b)
    assert threshold == Fraction(1, 200)
    assert threshold * b["renew_at_checks"] == Fraction(1, 20)


def test_rejections_and_renewal(monkeypatch: pytest.MonkeyPatch) -> None:
    tickets, draws = samples()
    pin(monkeypatch, draws)

    def validate(
        strategy: str = "new_strategy",
        registered: str = "2026-12-09",
        source: dict[str, Any] = SOURCE,
        ts: list[dict[str, Any]] = tickets,
        ds: list[dict[str, Any]] = draws,
        k: int = 0,
        today: date = TODAY,
    ) -> None:
        h.validate_inputs(strategy, registered, source, ts, ds, today=today, completed_checks=k)

    validate()
    with pytest.raises(ValueError, match="舊策略只看前瞻追蹤"):
        validate(registered="2026-12-08")
    legacy = json.loads(h.LEGACY.read_text())["strategies"]["BIG_LOTTO"][0]
    with pytest.raises(ValueError, match="舊策略只看前瞻追蹤"):
        validate(strategy=legacy)
    with pytest.raises(ValueError, match="100 holdout"):
        validate(ts=tickets[:-1])
    with pytest.raises(ValueError, match="source requires"):
        validate(source={"seed": 0})
    with pytest.raises(ValueError, match="需換新"):
        validate(k=10)
    with pytest.raises(ValueError, match="需換新"):
        validate(today=date(2027, 12, 9))
    _, other_draws = samples(win=True)
    with pytest.raises(ValueError, match="pinned holdout hash"):
        validate(ds=other_draws)


def test_unpinned_outcomes_are_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    tickets, draws = samples()
    bounds = pin(monkeypatch, draws)
    del bounds["BIG_LOTTO"]["holdout_outcome_sha256"]
    with pytest.raises(ValueError, match="not pinned"):
        h.validate_inputs(
            "new_strategy", "2026-12-09", SOURCE, tickets, draws, today=TODAY, completed_checks=0
        )


def test_pass_fail_and_k(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(h, "portfolio_probability", fake_probability)
    for n, win in enumerate((True, False, False)):
        tickets, draws = samples(win)
        pin(monkeypatch, draws)
        record = h.check_promotion(
            "new_strategy", "2026-12-09", SOURCE, tickets, draws, today=TODAY, completed_checks=n
        )
        assert record["k"] == n + 1
        assert record["threshold"] == 0.005
        assert record["threshold_exact"] == "1/200"
        assert record["max_checks"] == 10
        assert record["evaluation_design"] == "frozen_100_draw_portfolio"
        assert record["draw_sha256"] == h.canonical_sha256(draws)
        assert record["passed"] == win
        assert record["status"] == (
            "凍結版未在保留期被推翻 (仍需前瞻追蹤)" if win else "凍結版保留期核對未通過"
        )


def chained(records: Sequence[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    tip = h.LEDGER_GENESIS
    for record in records:
        line = h.ledger_line(record, tip)
        lines.append(line)
        tip = h.line_sha256(line)
    return lines


def test_ledger_counts_per_holdout_and_detects_tampering() -> None:
    records: list[dict[str, Any]] = [
        {"lottery": "BIG_LOTTO", "holdout_id": HOLDOUT_ID, "k": 1, "passed": False},
        {"lottery": "DAILY_539", "holdout_id": HOLDOUT_ID, "k": 1, "passed": False},
        {"lottery": "BIG_LOTTO", "holdout_id": HOLDOUT_ID, "k": 2, "passed": True},
    ]
    lines = chained(records)
    raw = "".join(line + "\n" for line in lines)
    k, tip = h.count_checks(raw, lottery="BIG_LOTTO", holdout_id=HOLDOUT_ID)
    assert (k, tip) == (2, h.line_sha256(lines[-1]))
    assert h.count_checks("", lottery="BIG_LOTTO", holdout_id=HOLDOUT_ID) == (
        0,
        h.LEDGER_GENESIS,
    )

    edited = lines[0].replace('"passed": false', '"passed": true')
    assert edited != lines[0]
    with pytest.raises(ValueError, match="hash chain"):
        h.count_checks(
            "".join(line + "\n" for line in (edited, *lines[1:])),
            lottery="BIG_LOTTO",
            holdout_id=HOLDOUT_ID,
        )
    with pytest.raises(ValueError, match="hash chain"):
        h.count_checks(
            lines[0] + "\n" + lines[2] + "\n", lottery="BIG_LOTTO", holdout_id=HOLDOUT_ID
        )
    skipped = chained([records[0], {**records[2], "k": 3}])
    with pytest.raises(ValueError, match="sequence invalid"):
        h.count_checks(
            "".join(line + "\n" for line in skipped), lottery="BIG_LOTTO", holdout_id=HOLDOUT_ID
        )
    with pytest.raises(ValueError, match="incomplete"):
        h.count_checks(raw.rstrip("\n"), lottery="BIG_LOTTO", holdout_id=HOLDOUT_ID)
    with pytest.raises(ValueError, match="previous log hash"):
        h.ledger_line(records[0], "not-a-hash")


def test_noninteractive_rejected() -> None:
    run = run_cli_without_live_version_check(
        [
            "--strategy",
            "new",
            "--registration-date",
            "2026-12-09",
            "--source",
            "none",
            "--tickets",
            "none",
        ]
    )
    assert run.returncode == 2 and "需要互動終端" in run.stderr


@pytest.mark.parametrize("option", ["--log", "--draws"])
def test_caller_supplied_log_and_draws_are_refused(option: str) -> None:
    run = run_cli_without_live_version_check(
        [
            "--strategy",
            "new",
            "--registration-date",
            "2026-12-09",
            "--source",
            "none",
            "--tickets",
            "none",
            option,
            "anything.jsonl",
        ]
    )
    assert run.returncode == 2 and "unrecognized arguments" in run.stderr


def test_rejections_that_write_nothing_skip_the_freshness_check(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cli = load_cli()
    stub_official_tool_version(monkeypatch, cli)
    monkeypatch.setattr(cli, "check_main_freshness", stale_checkout)
    argv = [
        "msa_promote",
        "--strategy",
        "new",
        "--registration-date",
        "2026-12-09",
        "--source",
        "none",
        "--tickets",
        "none",
    ]
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert cli.main() == 2
    assert "需要互動終端" in capsys.readouterr().err
    monkeypatch.setattr(sys, "argv", [*argv, "--log", "anything.jsonl"])
    with pytest.raises(SystemExit) as raised:
        cli.main()
    assert raised.value.code == 2
    assert "unrecognized arguments" in capsys.readouterr().err


def test_ledger_is_shared_by_every_checkout() -> None:
    cli = load_cli()
    common = subprocess.run(
        ["git", "-C", str(ROOT), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert cli.ledger_path() == Path(common).parent / "data" / "holdout_promotion.jsonl"


def test_cli_append_and_confirmation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cli = load_cli()
    stub_official_tool_version(monkeypatch, cli)

    class FixedDate(date):
        @classmethod
        def today(cls) -> date:
            return TODAY

    current: dict[str, list[dict[str, Any]]] = {}
    commits: list[str] = []

    def fake_read(_ids: Sequence[str]) -> list[dict[str, Any]]:
        return current["draws"]

    def fake_verify(commit: str) -> None:
        commits.append(commit)

    log = tmp_path / "data" / "holdout_promotion.jsonl"
    log.parent.mkdir()
    monkeypatch.setattr(cli, "check_main_freshness", fresh_checkout)
    monkeypatch.setattr(cli, "date", FixedDate)
    monkeypatch.setattr(cli, "ledger_path", lambda: log)
    monkeypatch.setattr(cli, "read_holdout_draws", fake_read)
    monkeypatch.setattr(cli, "verify_source_commit", fake_verify)
    monkeypatch.setattr(h, "portfolio_probability", fake_probability)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", confirm_yes)
    source = tmp_path / "source.json"
    source.write_text(json.dumps(SOURCE))
    tickets_path = tmp_path / "tickets.jsonl"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "msa_promote",
            "--strategy",
            "new",
            "--registration-date",
            "2026-12-09",
            "--source",
            str(source),
            "--tickets",
            str(tickets_path),
        ],
    )
    original = ""
    for win in (True, False):
        tickets, draws = samples(win)
        monkeypatch.setattr(cli, "load_boundaries", returning(pin(monkeypatch, draws)))
        current["draws"] = draws
        tickets_path.write_text("".join(json.dumps(row) + "\n" for row in tickets))
        assert cli.main() == 0
        text = log.read_text()
        assert text.startswith(original)
        original = text
    lines = original.splitlines()
    rows = [json.loads(line) for line in lines]
    assert [(r["k"], r["passed"], r["threshold"]) for r in rows] == [
        (1, True, 0.005),
        (2, False, 0.005),
    ]
    assert rows[0]["prev_sha256"] == h.LEDGER_GENESIS
    assert rows[1]["prev_sha256"] == h.line_sha256(lines[0])
    assert commits == [SOURCE["git_commit"], SOURCE["git_commit"]]
    monkeypatch.setattr("builtins.input", confirm_no)
    assert cli.main() == 1
    assert log.read_text() == original

    log.write_text(original.replace('"passed": true', '"passed": false', 1))
    monkeypatch.setattr("builtins.input", confirm_yes)
    assert cli.main() == 2


def test_cli_refuses_missing_shared_log_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli = load_cli()
    stub_official_tool_version(monkeypatch, cli)
    tickets, draws = samples()

    def fake_read(_ids: Sequence[str]) -> list[dict[str, Any]]:
        return draws

    monkeypatch.setattr(cli, "check_main_freshness", fresh_checkout)
    monkeypatch.setattr(cli, "load_boundaries", returning(pin(monkeypatch, draws)))
    monkeypatch.setattr(cli, "ledger_path", lambda: tmp_path / "absent" / "log.jsonl")
    monkeypatch.setattr(cli, "read_holdout_draws", fake_read)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    source = tmp_path / "source.json"
    source.write_text(json.dumps(SOURCE))
    tickets_path = tmp_path / "tickets.jsonl"
    tickets_path.write_text("".join(json.dumps(row) + "\n" for row in tickets))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "msa_promote",
            "--strategy",
            "new",
            "--registration-date",
            "2026-12-09",
            "--source",
            str(source),
            "--tickets",
            str(tickets_path),
        ],
    )
    assert cli.main() == 2
    assert not (tmp_path / "absent").exists()


def draws_table(rows: Sequence[tuple[str, str, str, str]]) -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.execute(
        "CREATE TABLE draws (lottery_type TEXT, draw_number TEXT, "
        "main_numbers_json TEXT, special_numbers_json TEXT)"
    )
    connection.executemany("INSERT INTO draws VALUES (?, ?, ?, ?)", rows)
    return connection


def test_fetch_holdout_draws_reads_in_boundary_order() -> None:
    cli = load_cli()
    connection = draws_table(
        [
            ("BIG_LOTTO", "115000013", "[9,8,7,6,5,4]", "[1]"),
            ("BIG_LOTTO", "115000012", "[1,2,3,4,5,6]", "[7]"),
            ("DAILY_539", "115000012", "[1,2,3,4,5]", "[]"),
        ]
    )
    assert cli.fetch_holdout_draws(connection, ["115000012", "115000013"]) == [
        {"draw_id": "115000012", "main_numbers": [1, 2, 3, 4, 5, 6], "special_number": 7},
        {"draw_id": "115000013", "main_numbers": [4, 5, 6, 7, 8, 9], "special_number": 1},
    ]
    with pytest.raises(ValueError, match="missing 1 holdout draws"):
        cli.fetch_holdout_draws(connection, ["115000012", "115000014"])
    bad = draws_table([("BIG_LOTTO", "115000012", "[1,2,3,4,5,6]", "[7,8]")])
    with pytest.raises(ValueError, match="invalid draw record"):
        cli.fetch_holdout_draws(bad, ["115000012"])


def test_verify_source_commit_requires_origin_main_ancestor(tmp_path: Path) -> None:
    cli = load_cli()
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(tmp_path / "repo"), *args],
            capture_output=True,
            text=True,
            check=True,
            env=env,
        ).stdout.strip()

    (tmp_path / "repo").mkdir()
    git("init", "-q")
    identity = ("-c", "user.name=test", "-c", "user.email=test@example.invalid")
    git(*identity, "commit", "-q", "--allow-empty", "-m", "merged")
    merged = git("rev-parse", "HEAD")
    git("update-ref", "refs/remotes/origin/main", merged)
    git(*identity, "commit", "-q", "--allow-empty", "-m", "unmerged")
    unmerged = git("rev-parse", "HEAD")

    cli.verify_source_commit(merged, repo=tmp_path / "repo")
    for commit in (unmerged, "b" * 40):
        with pytest.raises(ValueError, match="not on origin/main"):
            cli.verify_source_commit(commit, repo=tmp_path / "repo")


def test_load_selection_ends_minimal_and_ignores_non_selection_fields(tmp_path: Path) -> None:
    minimal: dict[str, dict[str, Any]] = {
        "BIG_LOTTO": {"selection_end": "115000011"},
        "DAILY_539": {"selection_end": "115000102"},
        "POWER_LOTTO": {"selection_end": "114000065"},
    }
    path = tmp_path / "selection_only.json"
    path.write_text(json.dumps(minimal), encoding="utf-8")

    assert h.load_selection_ends(path) == {
        "BIG_LOTTO": "115000011",
        "DAILY_539": "115000102",
        "POWER_LOTTO": "114000065",
    }
    assert h.selection_upper_bound("BIG_LOTTO", path=path) == 115000011
    assert h.selection_upper_bound("DAILY_539", path=path) == 115000102
    assert h.selection_upper_bound("POWER_LOTTO", path=path) == 114000065
    with pytest.raises(ValueError, match="no selection end is configured"):
        h.selection_upper_bound("UNKNOWN", path=path)

    noisy = json.loads(json.dumps(minimal))
    noisy["BIG_LOTTO"].update(
        {
            "holdout_draw_ids": "ignored-invalid",
            "deferred_selection_draw_ids": 123,
            "holdout_outcome_sha256": "not-a-sha256",
            "pinned_date": "1999-01-01",
        }
    )
    noisy_path = tmp_path / "selection_with_extra.json"
    noisy_path.write_text(json.dumps(noisy), encoding="utf-8")
    assert h.load_selection_ends(noisy_path) == {
        "BIG_LOTTO": "115000011",
        "DAILY_539": "115000102",
        "POWER_LOTTO": "114000065",
    }
    assert h.selection_upper_bound("BIG_LOTTO", path=noisy_path) == 115000011


@pytest.mark.parametrize(
    "payload",
    [
        [],
        "not-a-dict",
        {"BIG_LOTTO": {"selection_end": "115000011"}, "DAILY_539": {"selection_end": "115000102"}},
        {
            "BIG_LOTTO": {"selection_end": "115000011"},
            "DAILY_539": {"selection_end": "115000102"},
            "POWER_LOTTO": {"selection_end": "114000065"},
            "EXTRA": {"selection_end": "115000001"},
        },
        {
            "BIG_LOTTO": "115000011",
            "DAILY_539": {"selection_end": "115000102"},
            "POWER_LOTTO": {"selection_end": "114000065"},
        },
        {
            "BIG_LOTTO": {},
            "DAILY_539": {"selection_end": "115000102"},
            "POWER_LOTTO": {"selection_end": "114000065"},
        },
        {
            "BIG_LOTTO": {"selection_end": 115000011},
            "DAILY_539": {"selection_end": "115000102"},
            "POWER_LOTTO": {"selection_end": "114000065"},
        },
        {
            "BIG_LOTTO": {"selection_end": "11500001"},
            "DAILY_539": {"selection_end": "115000102"},
            "POWER_LOTTO": {"selection_end": "114000065"},
        },
        {
            "BIG_LOTTO": {"selection_end": "1150000110"},
            "DAILY_539": {"selection_end": "115000102"},
            "POWER_LOTTO": {"selection_end": "114000065"},
        },
        {
            "BIG_LOTTO": {"selection_end": "11500001a"},
            "DAILY_539": {"selection_end": "115000102"},
            "POWER_LOTTO": {"selection_end": "114000065"},
        },
        {
            "BIG_LOTTO": {"selection_end": ""},
            "DAILY_539": {"selection_end": "115000102"},
            "POWER_LOTTO": {"selection_end": "114000065"},
        },
    ],
)
def test_load_selection_ends_rejects_invalid_documents(tmp_path: Path, payload: object) -> None:
    path = tmp_path / "bad_selection.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError):
        h.load_selection_ends(path)
