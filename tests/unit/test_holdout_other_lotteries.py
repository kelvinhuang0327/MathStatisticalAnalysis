from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from lottolab.application.holdout import promotion as h


@pytest.mark.parametrize(
    ("lottery", "ticket", "main", "special", "won"),
    [
        ("DAILY_539", [1, 2, 3, 4, 5], [1, 2, 10, 11, 12], None, True),
        ("DAILY_539", [1, 2, 3, 4, 5], [1, 10, 11, 12, 13], None, False),
        ("POWER_LOTTO", [1, 2, 3, 4, 5, 6, 7], [1, 10, 11, 12, 13, 14], 7, True),
        ("POWER_LOTTO", [1, 2, 3, 4, 5, 6, 7], [1, 10, 11, 12, 13, 14], 8, False),
        ("POWER_LOTTO", [1, 2, 3, 4, 5, 6, 7], [1, 2, 3, 10, 11, 12], 8, True),
    ],
)
def test_synthetic_outcomes(
    monkeypatch: pytest.MonkeyPatch,
    lottery: str,
    ticket: list[int],
    main: list[int],
    special: int | None,
    won: bool,
) -> None:
    bounds = json.loads(json.dumps(h.load_boundaries()))
    ids = bounds[lottery]["holdout_draw_ids"]
    tickets = [{"draw_id": d, "tickets": [ticket]} for d in ids]
    draws: list[dict[str, Any]] = [
        {"draw_id": d, "main_numbers": main, "special_number": special} for d in ids
    ]
    bounds[lottery]["holdout_outcome_sha256"] = h.canonical_sha256(draws)
    monkeypatch.setattr(h, "load_boundaries", lambda: bounds)
    _, _, outcomes = h.validate_inputs(
        "new_synthetic_strategy",
        "2026-12-09",
        {"git_commit": "a" * 40, "parameters": {"x": 1}, "seed": 1},
        tickets,
        draws,
        lottery=lottery,
        today=date(2026, 12, 16),
        completed_checks=0,
    )
    assert outcomes == [won] * 100


@pytest.mark.parametrize("lottery", ["DAILY_539", "POWER_LOTTO"])
def test_exact_promotion_and_hash_rejection(lottery: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from fractions import Fraction

    bounds = json.loads(json.dumps(h.load_boundaries()))
    ids = bounds[lottery]["holdout_draw_ids"]
    ticket = [1, 2, 3, 4, 5] if lottery == "DAILY_539" else [1, 2, 3, 4, 5, 6, 7]
    main = [1, 2, 10, 11, 12] if lottery == "DAILY_539" else [1, 10, 11, 12, 13, 14]
    special = None if lottery == "DAILY_539" else 7
    tickets = [{"draw_id": d, "tickets": [ticket]} for d in ids]
    draws = [{"draw_id": d, "main_numbers": main, "special_number": special} for d in ids]
    bounds[lottery]["holdout_outcome_sha256"] = h.canonical_sha256(draws)
    monkeypatch.setattr(h, "load_boundaries", lambda: bounds)
    fn = (
        "exact_daily_539_portfolio_probability"
        if lottery == "DAILY_539"
        else "exact_power_lotto_portfolio_probability"
    )

    def fake_probability(_portfolio: object) -> Fraction:
        return Fraction(1, 10)

    monkeypatch.setattr(h, fn, fake_probability)
    source = {"git_commit": "a" * 40, "parameters": {"x": 1}, "seed": 1}
    result = h.check_promotion(
        "new_synthetic_strategy",
        "2026-12-09",
        source,
        tickets,
        draws,
        lottery=lottery,
        today=date(2026, 12, 16),
        completed_checks=2,
    )
    assert result["successes"] == 100
    assert result["lottery"] == lottery
    assert result["k"] == 3
    assert result["p_value_exact"] == f"1/{10**100}"
    assert result["passed"] is True
    draws[0] = {
        **draws[0],
        "main_numbers": [20, 21, 22, 23, 24] if special is None else [20, 21, 22, 23, 24, 25],
    }
    with pytest.raises(ValueError, match="pinned holdout hash"):
        h.check_promotion(
            "new_synthetic_strategy",
            "2026-12-09",
            source,
            tickets,
            draws,
            lottery=lottery,
            today=date(2026, 12, 16),
            completed_checks=0,
        )


def test_hash_mode_uses_shared_normalization_without_ledger_or_tty(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import importlib.util
    import sys
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "msa_promote_hash_test", Path(__file__).resolve().parents[2] / "tools/msa_promote.py"
    )
    assert spec and spec.loader
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    ids = h.load_boundaries()["DAILY_539"]["holdout_draw_ids"]
    rows = [{"draw_id": d, "main_numbers": [5, 3, 1, 4, 2], "special_number": None} for d in ids]

    def fake_read(_supplied: object, _lottery: object) -> list[dict[str, Any]]:
        return rows

    monkeypatch.setattr(cli, "read_holdout_draws", fake_read)
    monkeypatch.setattr(cli, "ledger_path", lambda: pytest.fail("ledger was accessed"))
    monkeypatch.setattr(
        sys, "argv", ["msa_promote", "--print-outcome-hash", "--lottery", "DAILY_539"]
    )
    assert cli.main() == 0
    output = capsys.readouterr()
    assert output.out == h.canonical_sha256(h.canonical_outcomes(rows, "DAILY_539")) + "\n"
    assert output.err == ""


@pytest.mark.parametrize("lottery", ["DAILY_539", "POWER_LOTTO"])
def test_promotion_cli_forwards_lottery_without_writing_before_confirmation(
    lottery: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib.util
    import sys
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "msa_promote_synthetic_test", Path(__file__).resolve().parents[2] / "tools/msa_promote.py"
    )
    assert spec and spec.loader
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    bounds = json.loads(json.dumps(h.load_boundaries()))
    ids = bounds[lottery]["holdout_draw_ids"]
    ticket = [1, 2, 3, 4, 5] if lottery == "DAILY_539" else [1, 2, 3, 4, 5, 6, 7]
    main = [1, 2, 10, 11, 12] if lottery == "DAILY_539" else [1, 10, 11, 12, 13, 14]
    special = None if lottery == "DAILY_539" else 7
    tickets = [{"draw_id": d, "tickets": [ticket]} for d in ids]
    draws = [{"draw_id": d, "main_numbers": main, "special_number": special} for d in ids]
    bounds[lottery]["holdout_outcome_sha256"] = h.canonical_sha256(draws)
    monkeypatch.setattr(h, "load_boundaries", lambda: bounds)
    monkeypatch.setattr(cli, "load_boundaries", lambda: bounds)
    seen: list[str] = []

    def fake_read(supplied: list[str], game: str) -> list[dict[str, Any]]:
        assert supplied == ids
        seen.append(game)
        return draws

    monkeypatch.setattr(cli, "read_holdout_draws", fake_read)

    def fresh(_name: str) -> int:
        return 0

    def verify(_commit: str) -> None:
        pass

    def cancel(_prompt: str) -> str:
        return "n"

    class FixedDate(date):
        @classmethod
        def today(cls) -> date:
            return date(2026, 12, 16)

    monkeypatch.setattr(cli, "date", FixedDate)
    monkeypatch.setattr(cli, "check_main_freshness", fresh)
    monkeypatch.setattr(cli, "verify_source_commit", verify)
    monkeypatch.setattr(cli, "ledger_path", lambda: tmp_path / "ledger")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", cancel)
    source = tmp_path / "source.json"
    source.write_text(json.dumps({"git_commit": "a" * 40, "parameters": {"x": 1}, "seed": 1}))
    ticket_file = tmp_path / "tickets.jsonl"
    ticket_file.write_text("".join(json.dumps(row) + "\n" for row in tickets))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "msa_promote",
            "--lottery",
            lottery,
            "--strategy",
            "new_synthetic_strategy",
            "--registration-date",
            "2026-12-09",
            "--source",
            str(source),
            "--tickets",
            str(ticket_file),
        ],
    )
    assert cli.main() == 1
    assert seen == [lottery]
    assert not (tmp_path / "ledger").exists()
