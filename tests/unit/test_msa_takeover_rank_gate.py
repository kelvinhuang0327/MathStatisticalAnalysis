# pyright: reportPrivateUsage=false
from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Iterable
from pathlib import Path

import pytest
from tools import msa_merge
from tools import msa_takeover_rank_gate as gate


def _ranked_candidate(
    _target: Path, _items: Iterable[gate.RankLoss]
) -> set[tuple[str, str, str]]:
    return {("BIG_LOTTO", "candidate", "v1")}


def _no_rank(_target: Path, _items: Iterable[gate.RankLoss]) -> set[tuple[str, str, str]]:
    return set()


def _db(path: Path) -> None:
    connection = sqlite3.connect(path)
    connection.executescript(
        "CREATE TABLE replay_backfill_cells (cell_identity TEXT, lottery_type TEXT, "
        "strategy_id TEXT, strategy_version TEXT, target_draw_id TEXT, "
        "execution_status TEXT);"
        "CREATE TABLE replay_backfill_tickets (cell_identity TEXT, ticket_position INTEGER);"
        "CREATE TABLE replay_backfill_execution_lineage (lottery_type TEXT, "
        "strategy_id TEXT, strategy_version TEXT);"
        "INSERT INTO replay_backfill_execution_lineage VALUES('BIG_LOTTO','candidate','v1');"
    )
    connection.commit()
    connection.close()


def _stage(path: Path, rows: tuple[tuple[str, str, int], ...]) -> None:
    _db(path)
    connection = sqlite3.connect(path)
    for index, (draw_id, status, ticket_count) in enumerate(rows):
        cell_id = f"cell-{index}"
        connection.execute(
            "INSERT INTO replay_backfill_cells VALUES(?,?,?,?,?,?)",
            (cell_id, "BIG_LOTTO", "candidate", "v1", draw_id, status),
        )
        connection.executemany(
            "INSERT INTO replay_backfill_tickets VALUES(?,?)",
            ((cell_id, position) for position in range(ticket_count)),
        )
    connection.commit()
    connection.close()


def _hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize(
    ("rows", "expected_reason"),
    [
        ((("100", "COMPLETE", 1), ("101", "COMPLETE", 2)), "票數不一致"),
        ((("100", "COMPLETE", 1), ("101", "FAILED", 1)), "中間缺期"),
    ],
)
def test_ranked_strategy_with_stage_gap_is_refused_without_target_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rows: tuple[tuple[str, str, int], ...],
    expected_reason: str,
) -> None:
    target = tmp_path / "target.sqlite3"
    source = tmp_path / "stage.sqlite3"
    _db(target)
    _stage(source, rows)
    before = _hash(target)
    monkeypatch.setattr(gate, "_currently_ranked", _ranked_candidate)

    with pytest.raises(ValueError, match=expected_reason):
        gate.check_takeover_rank_loss(target, source)

    assert _hash(target) == before


def test_leading_warmup_is_ignored_and_rankless_strategy_is_unaffected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "target.sqlite3"
    source = tmp_path / "stage.sqlite3"
    _db(target)
    _stage(source, (("100", "NOT_ELIGIBLE", 0), ("101", "COMPLETE", 1)))
    monkeypatch.setattr(gate, "_currently_ranked", _no_rank)

    gate.check_takeover_rank_loss(target, source)


def test_all_warmup_can_be_reported_without_changing_takeover_checks(tmp_path: Path) -> None:
    source = tmp_path / "stage.sqlite3"
    _stage(source, (("100", "NOT_ELIGIBLE", 0), ("101", "NOT_ELIGIBLE", 0)))
    keys = {("BIG_LOTTO", "candidate", "v1")}
    assert gate._stage_losses(source, keys) == ()
    losses = gate._stage_losses(source, keys, include_no_evaluation=True)
    assert [(loss.reason, loss.draw_ids) for loss in losses] == [
        ("沒有可評估期", ("100", "101"))
    ]


def test_ticket_counts_for_duplicate_groups_are_combined(tmp_path: Path) -> None:
    source = tmp_path / "stage.sqlite3"
    _stage(source, (("100", "COMPLETE", 1), ("101", "COMPLETE", 2)))
    with sqlite3.connect(source) as connection:
        connection.execute(
            "INSERT INTO replay_backfill_cells VALUES(?,?,?,?,?,?)",
            ("duplicate", "BIG_LOTTO", "candidate", "v1", "100", "COMPLETE"),
        )
        connection.execute("INSERT INTO replay_backfill_tickets VALUES(?,?)", ("duplicate", 0))
    keys = {("BIG_LOTTO", "candidate", "v1")}
    assert gate._stage_losses(source, keys) == ()


def test_missing_target_strategy_is_unaffected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "target.sqlite3"
    source = tmp_path / "stage.sqlite3"
    _db(target)
    _stage(source, (("100", "COMPLETE", 1), ("101", "COMPLETE", 2)))
    monkeypatch.setattr(gate, "_currently_ranked", _no_rank)

    gate.check_takeover_rank_loss(target, source)


def test_unknown_current_rank_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "target.sqlite3"
    source = tmp_path / "stage.sqlite3"
    _db(target)
    _stage(source, (("100", "COMPLETE", 1), ("101", "COMPLETE", 2)))

    def unknown(_target: Path, _items: object) -> set[tuple[str, str, str]]:
        raise sqlite3.DatabaseError("ranking snapshot unavailable")

    monkeypatch.setattr(gate, "_currently_ranked", unknown)
    with pytest.raises(ValueError, match="cannot determine current official ranking"):
        gate.check_takeover_rank_loss(target, source)


def test_one_bad_strategy_in_a_batch_blocks_the_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "target.sqlite3"
    source = tmp_path / "stage.sqlite3"
    _db(target)
    _stage(source, (("100", "COMPLETE", 1), ("101", "COMPLETE", 2)))
    connection = sqlite3.connect(source)
    connection.executemany(
        "INSERT INTO replay_backfill_cells VALUES(?,?,?,?,?,?)",
        (
            ("safe-100", "BIG_LOTTO", "safe", "v1", "100", "COMPLETE"),
            ("safe-101", "BIG_LOTTO", "safe", "v1", "101", "COMPLETE"),
        ),
    )
    connection.executemany(
        "INSERT INTO replay_backfill_tickets VALUES(?,?)",
        (("safe-100", 0), ("safe-101", 0)),
    )
    connection.commit()
    connection.close()
    before = _hash(target)
    monkeypatch.setattr(gate, "_currently_ranked", _ranked_candidate)

    with pytest.raises(ValueError, match="先移除這些策略再入庫"):
        gate.check_takeover_rank_loss(target, source)

    assert _hash(target) == before


def test_merge_preflight_without_takeover_does_not_install_rank_gate() -> None:
    hooks = msa_merge._source_preflight_hooks(take_over_lineage=False)

    assert hooks.takeover is None


def test_confirmed_future_strategy_without_rank_is_not_a_takeover_loss() -> None:
    """A listed strategy has no official rank, so losing its matrix is not import-caused."""
    listed = gate.RankLoss(
        "BIG_LOTTO",
        "legacy_biglotto__predict_biglotto_elite7__eb46a9856446",
        "v0.1",
        "中間缺期",
        ("100",),
    )
    unlisted_connection = None  # never touched: the registry check returns first
    assert gate._candidate_has_current_rank(unlisted_connection, listed) is False  # type: ignore[arg-type]
