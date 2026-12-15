"""Ranking reads stay outside the replay execution identity; replay writes stay byte-stable.

The golden digests below were computed on origin/main 7cd384d5 before the
official-ranking reads moved out of ``replay_backfill_store.py``. A change to
these values means the replay write path changed what it persists.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import date, timedelta
from pathlib import Path

import pytest

import lottolab.application.replay_official_ranking as ranking_aggregation
import lottolab.infrastructure.persistence.replay_backfill_store as replay_store
import lottolab.infrastructure.persistence.replay_official_ranking_reads as ranking_reads
from lottolab.application.historical_replay_adapters import (
    BigLottoReplayAdapter,
    Daily539ReplayAdapter,
    PowerLottoReplayAdapter,
    ReplayStrategyBinding,
)
from lottolab.application.use_cases.replay_backfill import (
    BackfillSelection,
    ReplayBackfill,
    identity,
)
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayBehavior, ReplayDraw, ReplayStrategy
from lottolab.infrastructure.persistence.replay_backfill_store import SQLiteBackfillStore
from lottolab.interfaces.cli.replay_backfill import (
    execution_source_files,
    execution_source_identity,
)
from lottolab.strategies.adapters.base import CausalDrawRow

GOLDEN_WRITE_DIGESTS: dict[LotteryType, tuple[int, str, str]] = {
    # lottery: (cell count, persisted cell/ticket rows SHA-256, result_identity SHA-256)
    LotteryType.BIG_LOTTO: (
        3,
        "248b912a6e26a3bda37b9b4ea45b1da01b98e2f4261afdd0c08db624f5217138",
        "b2d78ba9b876073f1d2d327b26a025d87a02276fa460431033d652aac03884fd",
    ),
    LotteryType.DAILY_539: (
        3,
        "955953a1c5c3ec78b47aeeb83f262c52de96bc048f6dcf057d956bf30503f5aa",
        "26fe03c861ec028c1474633dd467adddeaf08c68d803003549752b614c72aefc",
    ),
    LotteryType.POWER_LOTTO: (
        3,
        "353b27f6b1eb0287a7a9d3561b17f932d5ae242b6e10d7319e313ad0bb336433",
        "90bfd368ccbabb686e54676d7f4f4e0144a5f495d61890c2799c5eb45414317d",
    ),
}


class _TwoTicketBigLotto:
    strategy_id = "synthetic-big-two"

    def get_bets(
        self, history: tuple[CausalDrawRow, ...], lottery_type: LotteryType
    ) -> tuple[tuple[int, ...], ...]:
        return ((1, 2, 3, 4, 5, 6), (1, 2, 3, 4, 5, 7))


class _OneTicket:
    strategy_id = "synthetic-one"

    def get_one_bet(
        self, history: tuple[CausalDrawRow, ...], lottery_type: LotteryType
    ) -> tuple[tuple[int, ...], int | None]:
        if lottery_type is LotteryType.DAILY_539:
            return (1, 2, 3, 4, 5), None
        return (1, 2, 3, 4, 5, 6), 2


def _synthetic_replay(lottery: LotteryType, store: SQLiteBackfillStore) -> ReplayBackfill:
    first = date(2025, 1, 1)
    if lottery is LotteryType.BIG_LOTTO:
        strategy = ReplayStrategy(
            _TwoTicketBigLotto.strategy_id,
            "synthetic two-ticket",
            "v1",
            ReplayBehavior.DETERMINISTIC,
            2,
            2,
            fingerprint="synthetic-source-v1",
        )
        adapter = BigLottoReplayAdapter((ReplayStrategyBinding(strategy, _TwoTicketBigLotto()),))
        draws = tuple(
            ReplayDraw(
                lottery,
                str(114000001 + n),
                first + timedelta(days=n),
                (1, 2, 3, 4 + n, 20 + n, 40 - n),
                49 - n,
            )
            for n in range(6)
        )
    else:
        strategy = ReplayStrategy(
            _OneTicket.strategy_id,
            "synthetic one-ticket",
            "v1",
            ReplayBehavior.DETERMINISTIC,
            1,
            1,
            fingerprint="synthetic-source-v1",
        )
        binding = ReplayStrategyBinding(strategy, _OneTicket())
        if lottery is LotteryType.DAILY_539:
            adapter = Daily539ReplayAdapter((binding,))
            draws = tuple(
                ReplayDraw(
                    lottery,
                    str(114000001 + n),
                    first + timedelta(days=n),
                    (1, 2, 3 + n, 20 + n, 39 - n),
                    None,
                )
                for n in range(4)
            )
        else:
            adapter = PowerLottoReplayAdapter((binding,))
            draws = tuple(
                ReplayDraw(
                    lottery,
                    str(114000001 + n),
                    first + timedelta(days=n),
                    (1, 2, 3 + n, 10 + n, 20 + n, 38 - n),
                    1 + n,
                )
                for n in range(4)
            )
    return ReplayBackfill(
        adapter=adapter,
        strategies=(strategy,),
        draws=draws,
        source_identity="synthetic-identity-split-v1",
        store=store,
        execution_version="synthetic-execution-v1",
        source_history_provenance_status="VERIFIED",
    )


def _persisted_write_digests(database: Path) -> tuple[int, str, str]:
    with sqlite3.connect(database) as connection:
        cells = connection.execute(
            "SELECT cell_identity,result_identity,payload_json FROM replay_backfill_cells "
            "ORDER BY cell_identity"
        ).fetchall()
        tickets = connection.execute(
            "SELECT cell_identity,ticket_position,main_numbers_json,special_numbers_json,"
            "main_hit_count,special_hit,prize_tier FROM replay_backfill_tickets "
            "ORDER BY cell_identity,ticket_position"
        ).fetchall()
    rows = hashlib.sha256()
    results = hashlib.sha256()
    for cell_identity, result_identity, payload_json in cells:
        rows.update(f"cell\x00{cell_identity}\x00{result_identity}\x00{payload_json}\n".encode())
        results.update(f"{result_identity}\n".encode())
    for ticket in tickets:
        rows.update(("ticket\x00" + "\x00".join(str(value) for value in ticket) + "\n").encode())
    return len(cells), rows.hexdigest(), results.hexdigest()


@pytest.mark.parametrize("lottery", list(GOLDEN_WRITE_DIGESTS))
def test_replay_write_path_persists_byte_identical_cells(
    tmp_path: Path, lottery: LotteryType
) -> None:
    database = tmp_path / f"{lottery.value.lower()}-identity-split.sqlite3"
    store = SQLiteBackfillStore(database)

    summary = _synthetic_replay(lottery, store).execute(BackfillSelection(latest=3))

    assert summary["valid_result_cells"] == 3
    with sqlite3.connect(database) as connection:
        for result_identity, payload_json in connection.execute(
            "SELECT result_identity,payload_json FROM replay_backfill_cells"
        ):
            body = {k: v for k, v in json.loads(payload_json).items() if k != "result_identity"}
            assert identity(body) == result_identity
    assert _persisted_write_digests(database) == GOLDEN_WRITE_DIGESTS[lottery]


def test_execution_identity_files_exclude_official_ranking_reads() -> None:
    files = {path.resolve() for path in execution_source_files()}

    assert Path(replay_store.__file__).resolve() in files
    assert Path(ranking_reads.__file__).resolve() not in files
    assert Path(ranking_aggregation.__file__).resolve() not in files
    store_source = Path(replay_store.__file__).read_text(encoding="utf-8")
    assert "def _official_ranking_snapshot(" not in store_source
    assert "lottolab.application.replay_official_ranking" not in store_source


@pytest.mark.parametrize(
    ("module_file", "identity_changes"),
    [(ranking_reads.__file__, False), (replay_store.__file__, True)],
    ids=["ranking-reads-edit", "store-edit-control"],
)
def test_execution_identity_ignores_ranking_only_edits(
    monkeypatch: pytest.MonkeyPatch, module_file: str, identity_changes: bool
) -> None:
    baseline = execution_source_identity()
    edited_path = Path(module_file).resolve()
    original_read_bytes = Path.read_bytes

    def read_bytes_with_edit(path: Path) -> bytes:
        data = original_read_bytes(path)
        return data + b"\n# simulated edit\n" if path.resolve() == edited_path else data

    monkeypatch.setattr(Path, "read_bytes", read_bytes_with_edit)

    assert (execution_source_identity() != baseline) is identity_changes
