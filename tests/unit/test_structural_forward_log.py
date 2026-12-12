from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from tools.msa_forward_structural_log import (
    InputError,
    Portfolio,
    next_target,
    refuse_protected_log,
    run_record,
    run_score,
)

from lottolab.application.biglotto_structural_variants import structural_variant
from lottolab.application.structural_forward_log import (
    GENESIS_HASH,
    DrawOutcome,
    ForwardLogError,
    append_records,
    build_records,
    last_hash,
    new_variants,
    read_log,
    score_log,
)
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw

TWO = ((1, 2, 3, 4, 5, 6), (1, 2, 3, 4, 5, 7))
EARLY = datetime(2026, 12, 11, 4, 0, tzinfo=UTC)  # 12:00 Taipei


def _variants() -> list[tuple[object, str]]:
    return [
        (structural_variant("beta", TWO), "v2"),
        (structural_variant("alpha", ((1, 2, 3, 4, 5, 6),)), "v1"),
    ]


def _records(previous: str = GENESIS_HASH, when: datetime = EARLY):
    return build_records(
        _variants(),  # pyright: ignore[reportArgumentType]
        target_draw_id="115000100",
        target_draw_date="2026-12-11",
        history_last_draw_id="115000099",
        source_commit="abc",
        recorded_at=when,
        previous_hash=previous,
    )


def test_records_are_chained_sorted_and_structural_first(tmp_path: Path) -> None:
    records = _records()
    assert [r.strategy_id for r in records] == ["alpha", "beta"]
    assert records[0].previous_hash == GENESIS_HASH
    assert records[1].previous_hash == records[0].record_hash
    beta = records[1]
    assert beta.original_tickets == TWO
    assert beta.structural_tickets != TWO
    log = tmp_path / "forward.jsonl"
    append_records(log, records)
    assert read_log(log) == records


def test_tampered_or_removed_line_breaks_the_chain(tmp_path: Path) -> None:
    log = tmp_path / "forward.jsonl"
    append_records(log, _records())
    lines = log.read_text().splitlines()
    edited = json.loads(lines[0])
    edited["structural_tickets"] = [[1, 2, 3, 4, 5, 8]]
    log.write_text(json.dumps(edited) + "\n" + lines[1] + "\n")
    with pytest.raises(ForwardLogError, match="hash mismatch"):
        read_log(log)
    log.write_text(lines[1] + "\n")
    with pytest.raises(ForwardLogError, match="chain broken"):
        read_log(log)


def test_lines_at_or_after_the_cutoff_are_refused() -> None:
    cutoff = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)  # 20:00 Taipei
    with pytest.raises(ForwardLogError, match="cutoff"):
        _records(when=cutoff)
    assert _records(when=cutoff - timedelta(seconds=1))


def test_append_must_extend_the_current_chain(tmp_path: Path) -> None:
    log = tmp_path / "forward.jsonl"
    append_records(log, _records())
    with pytest.raises(ForwardLogError, match="extend"):
        append_records(log, _records())
    more = _records(previous=last_hash(read_log(log)))
    append_records(log, more)
    assert len(read_log(log)) == 4


def test_first_line_for_a_draw_counts() -> None:
    existing = _records()
    fresh = new_variants(existing, _variants(), "115000100")  # pyright: ignore[reportArgumentType]
    assert fresh == ()
    assert len(new_variants(existing, _variants(), "115000101")) == 2  # pyright: ignore[reportArgumentType]


def test_score_counts_only_pre_draw_lines() -> None:
    records = _records()
    outcomes = {"115000100": DrawOutcome("115000100", (1, 2, 3, 40, 41, 42), 49)}
    scores, late = score_log(records, outcomes)
    assert late == 0
    alpha = next(s for s in scores if s.strategy_id == "alpha")
    assert alpha.periods == 1
    assert alpha.original_successes == 1  # three main numbers is 普獎
    assert 0 < alpha.random_baseline < 1
    assert alpha.structural_minus_random == alpha.structural_rate - alpha.random_baseline
    assert score_log(records, {}) == ((), 0)


def _draws(count: int) -> list[ReplayDraw]:
    start = date(2026, 1, 1)
    return [
        ReplayDraw(
            LotteryType.BIG_LOTTO,
            str(115000000 + i),
            start + timedelta(days=3 * i),
            (1 + i % 40, 2 + i % 40, 3 + i % 40, 4 + i % 40, 5 + i % 40, 6 + i % 40),
            49,
        )
        for i in range(1, count + 1)
    ]


def test_next_target_redacts_and_refuses_drawn_or_late_history() -> None:
    draws = _draws(5)
    history, target = next_target(draws, "115000006", "2026-01-19")
    assert len(history) == 5 and target.main_numbers == (0,)
    with pytest.raises(InputError, match="already drawn"):
        next_target(draws, "115000005", "2026-01-19")
    with pytest.raises(InputError, match="on or after"):
        next_target(draws, "115000006", "2026-01-10")


def test_protected_log_paths_are_refused(tmp_path: Path) -> None:
    db = tmp_path / "copy.db"
    with pytest.raises(InputError):
        refuse_protected_log(db, db)
    with pytest.raises(InputError):
        refuse_protected_log(tmp_path / "data" / "log.jsonl", db)
    with pytest.raises(InputError):
        refuse_protected_log(tmp_path / "log.txt", db)
    refuse_protected_log(tmp_path / "_scratch" / "log.jsonl", db)


def _fake_generator(
    history: tuple[ReplayDraw, ...], target: ReplayDraw
) -> tuple[dict[str, Portfolio], dict[str, str]]:
    assert target.main_numbers == (0,)
    many = tuple((n, n + 1, n + 2, n + 3, n + 4, n + 5) for n in range(1, 12))
    return {"beta": (TWO, "v2"), "wide": (many, "v1")}, {"broken": "產生失敗: ValueError"}


def test_record_then_score_end_to_end(tmp_path: Path) -> None:
    log = tmp_path / "_scratch" / "forward.jsonl"
    draws = _draws(5)
    kwargs = {
        "draws": draws,
        "generator": _fake_generator,
        "log": log,
        "target_draw_id": "115000006",
        "target_draw_date": "2026-01-19",
        "strategy_ids": None,
        "now": datetime(2026, 1, 19, 1, 0, tzinfo=UTC),
        "commit": "abc",
    }
    text, code = run_record(write=False, **kwargs)  # pyright: ignore[reportArgumentType]
    assert code == 0 and not log.exists()
    assert "結構版(預設)" in text and "wide: 11 注" in text and "broken" in text
    text, _ = run_record(write=True, **kwargs)  # pyright: ignore[reportArgumentType]
    assert "已寫入 1 行" in text
    text, _ = run_record(write=True, **kwargs)  # pyright: ignore[reportArgumentType]
    assert "已寫入 0 行" in text and "略過" in text
    drawn = [
        *draws,
        ReplayDraw(LotteryType.BIG_LOTTO, "115000006", date(2026, 1, 19), (1, 2, 3, 4, 5, 6), 7),
    ]
    text, _ = run_score(draws=drawn, log=log, as_json=False)
    assert "| beta | 1 | 1 |" in text
    payload = json.loads(run_score(draws=drawn, log=log, as_json=True)[0])
    assert payload["strategies"][0]["structural_successes"] == 1
