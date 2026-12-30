"""Read-only SQLite repository over a sealed T539 DAILY_539 database.

This vertical has no forwarding step and no shared migration-versioned
schema: it reads the frozen run's own flat tables directly
(``run_metadata``/``source_draws``/``strategy_coverage``/
``prediction_tickets``/``prediction_scores``/``failure_ledger``/
``target_completion``). The database is opened strictly read-only
(``mode=ro`` plus ``PRAGMA query_only = ON``) and is never created,
migrated, or written to by this module.

The static coverage ledger below (executed selection reasons and the full
blocked catalog) is transcribed from ``tools/run_daily539_t539_wave1.py``'s
strategy-set configurations, which is a task-owned runner script, not an
importable package module. Which catalog identities are actually blocked for
a given run is derived at read time against that run's own
``strategy_coverage`` rows, so one sealed database's blocked list shrinks as
later named configurations execute more of the catalog.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Generator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from queue import Empty, SimpleQueue
from typing import cast

from lottolab.application.t539_historical import (
    T539CoverageBlockedEntry,
    T539CoverageExecutedEntry,
    T539CoverageLedger,
    T539DrawPage,
    T539DrawRecord,
    T539HistoricalResultsUnavailableError,
    T539RankingPage,
    T539RankingRecord,
    T539ReplayPage,
    T539ReplayQuery,
    T539ReplayRecord,
    T539RunPage,
    T539RunSummary,
    T539StrategyMetrics,
    T539StrategyPage,
    T539StrategyRecord,
    T539TargetDetail,
    T539TicketRecord,
    t539_strategy_set_fingerprint,
)
from lottolab.domain.prize_evaluation import DAILY_FIVE39_PRIZE_RULE_CONTRACT
from lottolab.infrastructure.persistence.selection_bound import read_selection_end

BUSY_TIMEOUT_MS = 5_000
_READ_WORKERS = 8

REQUIRED_TABLES = frozenset(
    {
        "run_metadata",
        "source_draws",
        "strategy_coverage",
        "prediction_tickets",
        "prediction_scores",
        "failure_ledger",
        "target_completion",
    }
)

_TIER_ORDER_IDS: tuple[str, ...] = tuple(
    tier.tier_id.value for tier in DAILY_FIVE39_PRIZE_RULE_CONTRACT.tiers
)
_WINNING_HIT_VALUES: frozenset[int] = frozenset(
    match_count
    for match_count in range(6)
    if DAILY_FIVE39_PRIZE_RULE_CONTRACT.resolve(match_count=match_count) is not None
)

_HIT_VALUES = tuple(range(6))

_EXECUTED_SELECTION_REASONS: Mapping[str, str] = {
    "daily539_markov_cold": "Reuse the PR #85 main-ancestor adapter exactly as authorized.",
    "markov_1bet_539": "Complete deterministic P36 single-ticket source.",
    "acb_single_539": "Complete deterministic P36 single-ticket source.",
    "midfreq_acb_2bet": "Complete P128 native two-ticket output.",
    "midfreq_fourier_2bet": "Complete P128 native two-ticket output.",
    "acb_markov_midfreq_3bet": "Complete P128 Phase 2 native three-ticket output.",
    "daily539_f4cold_3bet": "Complete native first-three tickets from the P93 F4Cold source.",
    "daily539_f4cold_5bet": "Complete native five-ticket output from the P93 F4Cold source.",
    "daily539_f4cold": (
        "Wave 2 single-ticket coverage closure: equals native ticket 1 of the same "
        "complete F4Cold portfolio selected for the 3-bet and 5-bet identities."
    ),
    "acb_1bet": (
        "Wave 3 alias coverage closure: the P31A-retired donor (strategy_version "
        "v0.1-p31a) computes the identical ACB formula already exposed as "
        "acb_single_539's producer, so this identity reuses that one producer "
        "without duplicating the algorithm under a second name."
    ),
    "acb_markov_midfreq": (
        "Wave 4 batch coverage closure: standalone ACB+Markov midfreq-boosted "
        "fusion, a new distinct producer from the already-migrated "
        "acb_markov_midfreq_3bet family, donor-parity verified against real "
        "numpy execution."
    ),
    "zone_gap_3bet_539": (
        "Wave 4 batch coverage closure: a new distinct producer, bet-1 only -- no "
        "donor script anywhere in the archive implements a bet-2/bet-3 algorithm "
        "for this named 3-bet identity, so nothing was invented to fill that gap."
    ),
    "539_3bet_orthogonal": (
        "Wave 4 batch coverage closure: bet-1 is an exact alias of acb_single_539's "
        "producer -- the donor's own predict_acb_markov_fourier_bet1 is defined as "
        "exactly predict_acb_single -- so this identity reuses that one producer "
        "instead of duplicating the algorithm under a second name."
    ),
    "p0b_539_3bet_f_cold_fmid": (
        "Wave 4 batch coverage closure: a new distinct producer, bet-1 only -- no "
        "donor script anywhere in the archive implements a bet-2/bet-3 algorithm "
        "for this named 3-bet identity, so nothing was invented to fill that gap."
    ),
    "p0c_539_3bet_f_cold_x2": (
        "Wave 4 batch coverage closure: a new distinct producer, bet-1 only -- no "
        "donor script anywhere in the archive implements a bet-2/bet-3 algorithm "
        "for this named 3-bet identity, so nothing was invented to fill that gap."
    ),
}


def _selection_reason(strategy_id: str) -> str:
    """Return a stable explanation for legacy and R2 target identities."""

    configured = _EXECUTED_SELECTION_REASONS.get(strategy_id)
    if configured is not None:
        return configured
    if strategy_id.startswith("t539_biglotto_"):
        return (
            "BIGLOTTO68 R2 exhaustive closure: target-native DAILY_539 GameSpec "
            "port of a verified portable BIG_LOTTO donor family."
        )
    return ""


_ALL_BLOCKED_STRATEGIES: tuple[T539CoverageBlockedEntry, ...] = (
    T539CoverageBlockedEntry(
        strategy_id="daily539_f4cold",
        reason_code="WAVE1_SELECTION_CAP_DERIVED_DUPLICATE",
        reason=(
            "Deferred at the eight-strategy Wave 1 cap; its single ticket is the first "
            "ticket of the selected native F4Cold portfolio."
        ),
    ),
    T539CoverageBlockedEntry(
        strategy_id="acb_1bet",
        reason_code="SOURCE_PROVENANCE_INCOMPLETE",
        reason=(
            "Catalog row exists, but the authorized primary donor set does not contain "
            "a complete no-DB producer identity for this alias."
        ),
    ),
    T539CoverageBlockedEntry(
        strategy_id="acb_markov_midfreq",
        reason_code="SOURCE_PROVENANCE_INCOMPLETE",
        reason=(
            "Catalog row exists, but the authorized primary donor set does not contain "
            "a complete no-DB producer identity for this alias."
        ),
    ),
    T539CoverageBlockedEntry(
        strategy_id="zone_gap_3bet_539",
        reason_code="INCOMPLETE_NATIVE_TICKET_SOURCE",
        reason=(
            "P36 source exposes only bet 1 while the task requires the complete native "
            "three-ticket set."
        ),
    ),
    T539CoverageBlockedEntry(
        strategy_id="539_3bet_orthogonal",
        reason_code="INCOMPLETE_NATIVE_TICKET_SOURCE",
        reason=(
            "P36 source exposes only bet 1 while the task requires the complete native "
            "three-ticket set."
        ),
    ),
    T539CoverageBlockedEntry(
        strategy_id="p0b_539_3bet_f_cold_fmid",
        reason_code="INCOMPLETE_NATIVE_TICKET_SOURCE",
        reason=(
            "P36 source exposes only bet 1 and does not provide the complete native "
            "three-ticket variant."
        ),
    ),
    T539CoverageBlockedEntry(
        strategy_id="p0c_539_3bet_f_cold_x2",
        reason_code="INCOMPLETE_NATIVE_TICKET_SOURCE",
        reason=(
            "P36 source exposes only bet 1 and does not provide the complete native "
            "three-ticket variant."
        ),
    ),
)


@dataclass(frozen=True, slots=True)
class _RankingCandidate:
    """Internal, strictly-typed intermediate for one strategy's ranking inputs."""

    strategy_id: str
    strategy_version: str
    native_ticket_count: int
    eligible_target_count: int
    winning_target_count: int
    winning_target_rate: float
    total_ticket_count: int
    winning_ticket_count: int
    ticket_winning_rate: float
    prize_tier_counts: tuple[tuple[str, int], ...]
    highest_prize_tier_achieved: str | None
    first_eligible_draw: str | None
    last_eligible_draw: str | None


@dataclass(frozen=True, slots=True)
class _StoredTotals:
    """One strategy's stored counts up to the selection end."""

    ticket_count: int
    hit_distribution: tuple[tuple[int, int], ...]
    winning_target_count: int
    target_count: int
    successful_target_count: int
    first_target_draw_date: str | None
    last_target_draw_date: str | None

    @property
    def winning_ticket_count(self) -> int:
        return sum(count for hits, count in self.hit_distribution if hits in _WINNING_HIT_VALUES)


@contextmanager
def _read_only_connection(database: Path) -> Generator[sqlite3.Connection]:
    if not database.exists() or not database.is_file():
        raise T539HistoricalResultsUnavailableError("T539 Wave 1 database is unavailable")
    uri = f"{database.resolve().as_uri()}?mode=ro"
    try:
        connection = sqlite3.connect(
            uri, uri=True, timeout=BUSY_TIMEOUT_MS / 1_000, isolation_level=None
        )
    except sqlite3.Error as exc:
        raise T539HistoricalResultsUnavailableError(
            "cannot open the T539 Wave 1 database safely"
        ) from exc
    try:
        try:
            connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
            table_names = {
                str(row[0])
                for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            }
            if not REQUIRED_TABLES.issubset(table_names):
                raise T539HistoricalResultsUnavailableError(
                    "T539 Wave 1 database is missing required tables"
                )
            if "extension_lineage" in table_names:
                install_t539_extension_views(connection)
            connection.execute("PRAGMA query_only = ON")
        except sqlite3.Error as exc:
            raise T539HistoricalResultsUnavailableError(
                "cannot verify the T539 Wave 1 database safely"
            ) from exc
        yield connection
    finally:
        connection.close()


def install_t539_extension_views(connection: sqlite3.Connection) -> None:
    """Expose an extension and its parent as one logical run in memory only."""
    connection.execute("PRAGMA temp_store = MEMORY")
    for table in ("prediction_tickets", "prediction_scores", "failure_ledger", "target_completion"):
        columns = [str(row[1]) for row in connection.execute(f"PRAGMA main.table_info({table})")]
        if not columns or columns[0] != "run_id":
            raise T539HistoricalResultsUnavailableError("invalid T539 extension schema")
        rest = ", ".join(f'parent."{column}"' for column in columns[1:])
        connection.execute(
            f"CREATE TEMP VIEW {table} AS "
            f"SELECT * FROM main.{table} UNION ALL "
            f"SELECT lineage.run_id, {rest} FROM main.{table} parent "
            "JOIN main.extension_lineage lineage ON parent.run_id = lineage.parent_run_id"
        )
    connection.execute(
        """CREATE TEMP VIEW strategy_coverage AS
        SELECT coverage.* FROM main.strategy_coverage coverage
        WHERE NOT EXISTS (SELECT 1 FROM main.extension_lineage lineage
                          WHERE lineage.run_id = coverage.run_id)
        UNION ALL
        SELECT child.run_id, child.strategy_id, child.strategy_version, child.lottery_type,
               child.native_ticket_count, child.min_history, parent.first_eligible_target_draw_id,
               parent.expected_target_draw_count + child.expected_target_draw_count,
               parent.processed_target_draw_count + child.processed_target_draw_count,
               parent.successful_target_draw_count + child.successful_target_draw_count,
               parent.failed_target_draw_count + child.failed_target_draw_count,
               CASE WHEN parent.status = 'COMPLETE' AND child.status = 'COMPLETE'
                    THEN 'COMPLETE' ELSE 'PARTIAL' END
        FROM main.strategy_coverage child
        JOIN main.extension_lineage lineage ON child.run_id = lineage.run_id
        JOIN main.strategy_coverage parent ON parent.run_id = lineage.parent_run_id
          AND parent.strategy_id = child.strategy_id
          AND parent.strategy_version = child.strategy_version"""
    )


def t539_run_draw_boundary(connection: sqlite3.Connection, run_id: object) -> int:
    """Exclude draws appended after a parent run, including on its as-of date."""
    if not connection.execute(
        "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='extension_lineage'"
    ).fetchone():
        return 2**63 - 1
    row = connection.execute(
        "SELECT MIN(d.draw_order) FROM main.extension_lineage l "
        "JOIN main.strategy_coverage c ON c.run_id=l.run_id "
        "JOIN main.source_draws d ON d.draw_id=c.first_eligible_target_draw_id "
        "WHERE l.parent_run_id=?",
        (run_id,),
    ).fetchone()
    return int(row[0]) if row is not None and row[0] is not None else 2**63 - 1


def t539_stored_run_ids(connection: sqlite3.Connection, run_id: str) -> tuple[str, ...]:
    """Name the stored runs behind one logical run: itself, then an extension's parent.

    Reading them one by one from ``main`` gives the same rows as the temp views.
    SQLite cannot flatten those UNION ALL views into an aggregate, so a mere
    count through a view reads every column of every row.
    """
    if not connection.execute(
        "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='extension_lineage'"
    ).fetchone():
        return (run_id,)
    parents = connection.execute(
        "SELECT parent_run_id FROM main.extension_lineage WHERE run_id = ?", (run_id,)
    ).fetchall()
    return (run_id, *(_text(row[0]) for row in parents))


def t539_stored_identities(
    connection: sqlite3.Connection, run_ids: Sequence[str], table: str
) -> tuple[tuple[str, str], ...]:
    """List the (strategy_id, strategy_version) pairs in one table by index seeks alone.

    The next version and the next strategy are separate lookups because SQLite seeks
    a row-value comparison by its first column only, which would walk every ticket.
    """
    select = f"SELECT strategy_id, strategy_version FROM main.{table} WHERE run_id = ? AND "
    next_version = f"{select} strategy_id = ? AND strategy_version > ? ORDER BY 2 LIMIT 1"
    next_strategy = f"{select} strategy_id > ? ORDER BY 1, 2 LIMIT 1"
    found: set[tuple[str, str]] = set()
    for run_id in run_ids:
        row = connection.execute(next_strategy, (run_id, "")).fetchone()
        while row is not None:
            strategy_id, strategy_version = _text(row[0]), _text(row[1])
            found.add((strategy_id, strategy_version))
            row = (
                connection.execute(
                    next_version, (run_id, strategy_id, strategy_version)
                ).fetchone()
                or connection.execute(next_strategy, (run_id, strategy_id)).fetchone()
            )
    return tuple(sorted(found))


def t539_parallel_read[Item, Result](
    connect: Callable[[], AbstractContextManager[sqlite3.Connection]],
    read: Callable[[sqlite3.Connection, Item], Result],
    items: Sequence[Item],
) -> list[Result]:
    """Read each item over a few read-only connections and keep the item order.

    The sealed file interleaves its tables page by page, so a whole-run read is
    many small disk reads that mostly wait. Overlapping them hides that wait.
    """
    if not items:
        return []
    waiting: SimpleQueue[int] = SimpleQueue()
    for index in range(len(items)):
        waiting.put(index)
    results: dict[int, Result] = {}

    def read_waiting(_worker: int) -> None:
        with connect() as connection:
            while True:
                try:
                    index = waiting.get_nowait()
                except Empty:
                    return
                results[index] = read(connection, items[index])

    workers = min(_READ_WORKERS, len(items))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for _ in pool.map(read_waiting, range(workers)):
            pass
    return [results[index] for index in range(len(items))]


def verify_schema_read_only(database: Path) -> bool:
    """Return False for an absent DB; raise for an existing DB with a bad schema."""

    if not database.exists() or not database.is_file():
        return False
    with _read_only_connection(database):
        pass
    return True


def _scalar(connection: sqlite3.Connection, sql: str, params: Sequence[object] = ()) -> int:
    row = connection.execute(sql, params).fetchone()
    value = row[0] if row is not None else None
    if value is None:
        return 0
    if type(value) is not int:
        raise T539HistoricalResultsUnavailableError(
            "T539 Wave 1 database returned a non-integer count"
        )
    return value


def _db_int(value: object) -> int:
    if type(value) is not int:
        raise T539HistoricalResultsUnavailableError(
            "T539 Wave 1 database returned a non-integer value"
        )
    return value


def _text(value: object) -> str:
    if type(value) is not str:
        raise T539HistoricalResultsUnavailableError(
            "T539 Wave 1 database returned a non-text value"
        )
    return value


def _optional_text(value: object) -> str | None:
    if value is None:
        return None
    return _text(value)


def _strategy_set_fingerprint_from_json(value: object) -> str:
    """Decode the runner's canonical strategy payload without trusting its order."""

    raw = _text(value)
    try:
        decoded = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise T539HistoricalResultsUnavailableError(
            "T539 database has malformed strategy-set JSON"
        ) from exc
    if not isinstance(decoded, list):
        raise T539HistoricalResultsUnavailableError("T539 database strategy-set JSON is not a list")
    identities: list[str] = []
    items = cast(list[object], decoded)
    for raw_item in items:
        if not isinstance(raw_item, Mapping):
            raise T539HistoricalResultsUnavailableError(
                "T539 database strategy-set JSON has an invalid entry"
            )
        item = cast(Mapping[str, object], raw_item)
        strategy_id = item.get("strategy_id")
        strategy_version = item.get("strategy_version")
        if not isinstance(strategy_id, str) or not isinstance(strategy_version, str):
            raise T539HistoricalResultsUnavailableError(
                "T539 database strategy-set JSON has an invalid identity"
            )
        identities.append(f"{strategy_id}@{strategy_version}")
    return t539_strategy_set_fingerprint(identities)


def _decode_numbers_json(value: object) -> tuple[int, ...]:
    if type(value) is not str:
        raise T539HistoricalResultsUnavailableError(
            "T539 Wave 1 database has a non-text numbers column"
        )
    try:
        decoded = json.loads(value)
    except json.JSONDecodeError as exc:
        raise T539HistoricalResultsUnavailableError(
            "T539 Wave 1 database has malformed numbers JSON"
        ) from exc
    if not isinstance(decoded, list):
        raise T539HistoricalResultsUnavailableError(
            "T539 Wave 1 database numbers JSON is not an integer list"
        )
    items = cast(list[object], decoded)
    if not all(type(item) is int for item in items):
        raise T539HistoricalResultsUnavailableError(
            "T539 Wave 1 database numbers JSON is not an integer list"
        )
    return tuple(cast(list[int], items))


def _prize_tier_counts(
    hit_distribution: tuple[tuple[int, int], ...],
) -> tuple[tuple[str, int], ...]:
    counts = dict.fromkeys(_TIER_ORDER_IDS, 0)
    for hits, count in hit_distribution:
        tier = DAILY_FIVE39_PRIZE_RULE_CONTRACT.resolve(match_count=hits)
        if tier is not None:
            counts[tier.tier_id.value] += count
    return tuple((tier_id, counts[tier_id]) for tier_id in _TIER_ORDER_IDS)


def _parse_target_id(target_id: str) -> tuple[str, str, str] | None:
    parts = target_id.split(":")
    if len(parts) != 3 or not all(parts):
        return None
    strategy_id, strategy_version, target_draw_id = parts
    return strategy_id, strategy_version, target_draw_id


_STORED_STATUS_BY_FILTER: Mapping[str, str] = {
    "COMPLETE_CAUSAL_REPLAY": "SUCCESS",
    # Pre-eligibility cells are derived from coverage plus draws
    # and are intentionally not present in target_completion.
    "PRE_ELIGIBILITY": "__PRE_ELIGIBILITY_NOT_PERSISTED__",
}


def _stored_totals(
    connection: sqlite3.Connection,
    run_ids: Sequence[str],
    identity: tuple[str, str],
    selection_end: int,
) -> _StoredTotals:
    """Total one strategy in primary-key order, so no step needs a sort or a wide row.

    Target dates come from ``source_draws``, which the replay writer copies them from;
    the wide ticket rows are read for them only when a draw is missing there.
    """
    where = (
        "WHERE run_id = ? AND strategy_id = ? AND strategy_version = ? "
        "AND CAST(target_draw_id AS INTEGER) <= ?"
    )
    hit_columns = ", ".join(f"SUM(hits = {hits}) AS h{hits}" for hits in _HIT_VALUES)
    hit_sums = ", ".join(f"SUM(h{hits})" for hits in _HIT_VALUES)
    winning = ", ".join(str(hits) for hits in sorted(_WINNING_HIT_VALUES))
    ticket_count = winning_targets = target_count = successful_targets = 0
    hit_counts = dict.fromkeys(_HIT_VALUES, 0)
    dates: list[str] = []
    for run_id in run_ids:
        params = (run_id, *identity, selection_end)
        tickets, undated, first, last = connection.execute(
            "SELECT SUM(tickets), SUM(draw_date IS NULL), MIN(draw_date), MAX(draw_date) FROM ("
            "SELECT COUNT(*) AS tickets, (SELECT draw_date FROM main.source_draws "
            "WHERE draw_id = target_draw_id) AS draw_date "
            f"FROM main.prediction_tickets {where} GROUP BY target_draw_id)",
            params,
        ).fetchone()
        scores, winners, *by_hits = connection.execute(
            f"SELECT SUM(scores), SUM(won), {hit_sums} FROM ("
            f"SELECT COUNT(*) AS scores, MAX(hits IN ({winning})) AS won, {hit_columns} "
            f"FROM main.prediction_scores {where} GROUP BY target_draw_id)",
            params,
        ).fetchone()
        targets, successes = connection.execute(
            f"SELECT COUNT(*), SUM(status = 'SUCCESS') FROM main.target_completion {where}",
            params,
        ).fetchone()
        if undated:
            first, last = connection.execute(
                "SELECT MIN(target_draw_date), MAX(target_draw_date) "
                f"FROM main.prediction_tickets {where}",
                params,
            ).fetchone()
        if scores is not None:
            if sum(by_hits) != scores:
                raise T539HistoricalResultsUnavailableError("T539 score has an invalid hit count")
            winning_targets += _db_int(winners)
            for hits, count in zip(_HIT_VALUES, by_hits, strict=True):
                hit_counts[hits] += _db_int(count)
        if tickets is not None:
            ticket_count += _db_int(tickets)
            dates += (_text(first), _text(last))
        target_count += _db_int(targets)
        successful_targets += _db_int(successes or 0)
    return _StoredTotals(
        ticket_count=ticket_count,
        hit_distribution=tuple((hits, count) for hits, count in hit_counts.items() if count),
        winning_target_count=winning_targets,
        target_count=target_count,
        successful_target_count=successful_targets,
        first_target_draw_date=min(dates, default=None),
        last_target_draw_date=max(dates, default=None),
    )


def _stored_origins(
    connection: sqlite3.Connection, key: tuple[str, str, str, str]
) -> list[tuple[object, object, object]]:
    """Read one stored target's own date and cutoff, from its tickets or its failure."""
    where = (
        "WHERE run_id = ? AND strategy_id = ? AND strategy_version = ? AND target_draw_id = ?"
    )
    return (
        connection.execute(
            "SELECT DISTINCT target_draw_date, cutoff_draw_id, cutoff_draw_date "
            f"FROM main.prediction_tickets {where}",
            key,
        ).fetchall()
        or connection.execute(
            f"SELECT target_draw_date, cutoff_draw_id, NULL FROM main.failure_ledger {where}",
            key,
        ).fetchall()
    )


class SQLiteT539HistoricalQueryRepository:
    """Read-only :class:`T539HistoricalQueryRepository` over a sealed T539 DB."""

    def __init__(self, database: Path, *, selection_ends_path: Path | None = None) -> None:
        self._database = database
        self._selection_ends_path = selection_ends_path

    @property
    def database(self) -> Path:
        """The read-only source database path used to validate response cache entries."""
        return self._database

    @property
    def selection_end_draw_id(self) -> str:
        """The current fixed selection boundary used by this historical reader."""
        return str(self._selection_end())

    def _selection_end(self) -> int:
        try:
            return read_selection_end("DAILY_539", self._selection_ends_path)
        except (OSError, ValueError, KeyError) as exc:
            raise T539HistoricalResultsUnavailableError(
                "selection-end boundary is unavailable"
            ) from exc

    def _connect(self) -> AbstractContextManager[sqlite3.Connection]:
        return _read_only_connection(self._database)

    def _totals(
        self,
        run_ids: Sequence[str],
        identities: Sequence[tuple[str, str]],
        selection_end: int,
    ) -> list[_StoredTotals]:
        return t539_parallel_read(
            self._connect,
            lambda connection, identity: _stored_totals(
                connection, run_ids, identity, selection_end
            ),
            identities,
        )

    def _stored_row_counts(
        self, connection: sqlite3.Connection, run_ids: Sequence[str]
    ) -> dict[tuple[str, str], int]:
        """Count each table's rows per stored run, split by strategy to share the reads."""
        parts = [
            (table, run_id, identity)
            for table in ("target_completion", "prediction_tickets", "failure_ledger")
            for run_id in run_ids
            for identity in t539_stored_identities(connection, (run_id,), table)
        ]
        counts = t539_parallel_read(
            self._connect,
            lambda reader, part: _scalar(
                reader,
                f"SELECT COUNT(*) FROM main.{part[0]} "
                "WHERE run_id = ? AND strategy_id = ? AND strategy_version = ?",
                (part[1], *part[2]),
            ),
            parts,
        )
        totals: dict[tuple[str, str], int] = {}
        for (table, run_id, _), count in zip(parts, counts, strict=True):
            totals[table, run_id] = totals.get((table, run_id), 0) + count
        return totals

    def _hidden_draw_count(
        self, connection: sqlite3.Connection, run_id: str, selection_end: int
    ) -> int:
        return _scalar(
            connection,
            "SELECT COUNT(*) FROM source_draws WHERE draw_date <= "
            "(SELECT as_of_date FROM run_metadata WHERE run_id = ?) AND draw_order < ? "
            "AND CAST(draw_id AS INTEGER) > ?",
            (run_id, t539_run_draw_boundary(connection, run_id), selection_end),
        )

    def list_runs(self, *, limit: int, offset: int) -> T539RunPage:
        with _read_only_connection(self._database) as connection:
            total_count = _scalar(connection, "SELECT COUNT(*) FROM run_metadata")
            rows = connection.execute(
                "SELECT run_id, schema_version, lottery_type, source_endpoint, source_sha256, "
                "as_of_date, adapter_source_commit, status, strategy_set_json "
                "FROM run_metadata "
                "ORDER BY as_of_date DESC, run_id ASC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
            stored_runs = {
                run_id: t539_stored_run_ids(connection, run_id)
                for run_id in (_text(row[0]) for row in rows)
            }
            row_counts = self._stored_row_counts(
                connection, sorted({part for parts in stored_runs.values() for part in parts})
            )
            items = tuple(
                self._row_to_run_summary(connection, row, stored_runs[_text(row[0])], row_counts)
                for row in rows
            )
        return T539RunPage(items=items, total_count=total_count, limit=limit, offset=offset)

    def _row_to_run_summary(
        self,
        connection: sqlite3.Connection,
        row: Sequence[object],
        stored_run_ids: Sequence[str],
        row_counts: Mapping[tuple[str, str], int],
    ) -> T539RunSummary:
        (
            run_id,
            schema_version,
            lottery_type,
            source_endpoint,
            source_sha256,
            as_of_date,
            adapter_source_commit,
            status,
            strategy_set_json,
        ) = row
        strategy_count = _scalar(
            connection, "SELECT COUNT(*) FROM strategy_coverage WHERE run_id = ?", (run_id,)
        )
        boundary = t539_run_draw_boundary(connection, run_id)
        draw_count = _scalar(
            connection, "SELECT COUNT(*) FROM source_draws WHERE draw_date <= ? AND draw_order < ?",
            (as_of_date, boundary),
        )
        eligible_target_count, ticket_count, failure_count = (
            sum(row_counts.get((table, stored), 0) for stored in stored_run_ids)
            for table in ("target_completion", "prediction_tickets", "failure_ledger")
        )
        first = connection.execute(
            "SELECT draw_id, draw_date FROM source_draws WHERE draw_date <= ? AND draw_order < ? "
            "ORDER BY draw_order ASC LIMIT 1",
            (as_of_date, boundary),
        ).fetchone()
        last = connection.execute(
            "SELECT draw_id, draw_date FROM source_draws WHERE draw_date <= ? AND draw_order < ? "
            "ORDER BY draw_order DESC LIMIT 1",
            (as_of_date, boundary),
        ).fetchone()
        return T539RunSummary(
            run_id=_text(run_id),
            schema_version=_text(schema_version),
            lottery_type=_text(lottery_type),
            source_endpoint=_text(source_endpoint),
            source_sha256=_text(source_sha256),
            as_of_date=_text(as_of_date),
            adapter_source_commit=_text(adapter_source_commit),
            strategy_set_fingerprint=_strategy_set_fingerprint_from_json(strategy_set_json),
            status=_text(status),
            strategy_count=strategy_count,
            draw_count=draw_count,
            eligible_target_count=eligible_target_count,
            ticket_count=ticket_count,
            failure_count=failure_count,
            first_draw_id=_optional_text(first[0]) if first is not None else None,
            first_draw_date=_optional_text(first[1]) if first is not None else None,
            last_draw_id=_optional_text(last[0]) if last is not None else None,
            last_draw_date=_optional_text(last[1]) if last is not None else None,
        )

    def list_strategies(self, run_id: str, *, limit: int, offset: int) -> T539StrategyPage | None:
        selection_end = self._selection_end()
        with _read_only_connection(self._database) as connection:
            if (
                connection.execute(
                    "SELECT 1 FROM run_metadata WHERE run_id = ?", (run_id,)
                ).fetchone()
                is None
            ):
                return None
            total_count = _scalar(
                connection, "SELECT COUNT(*) FROM strategy_coverage WHERE run_id = ?", (run_id,)
            )
            rows = connection.execute(
                "SELECT strategy_id, strategy_version, native_ticket_count, min_history, "
                "first_eligible_target_draw_id, expected_target_draw_count, "
                "processed_target_draw_count, successful_target_draw_count, "
                "failed_target_draw_count, status FROM strategy_coverage WHERE run_id = ? "
                "ORDER BY strategy_id ASC, strategy_version ASC LIMIT ? OFFSET ?",
                (run_id, limit, offset),
            ).fetchall()
            totals = self._totals(
                t539_stored_run_ids(connection, run_id),
                [(_text(row[0]), _text(row[1])) for row in rows],
                selection_end,
            )
            items = tuple(
                self._row_to_strategy_record(run_id, row, total)
                for row, total in zip(rows, totals, strict=True)
            )
            hidden = self._hidden_draw_count(connection, run_id, selection_end)
        return T539StrategyPage(
            run_id=run_id,
            items=items,
            total_count=total_count,
            limit=limit,
            offset=offset,
            selection_end_draw_id=str(selection_end),
            hidden_draw_count=hidden,
        )

    def list_draws(self, run_id: str, *, limit: int, offset: int) -> T539DrawPage | None:
        selection_end = self._selection_end()
        with _read_only_connection(self._database) as connection:
            metadata = connection.execute(
                "SELECT as_of_date FROM run_metadata WHERE run_id = ?", (run_id,)
            ).fetchone()
            if metadata is None:
                return None
            boundary = t539_run_draw_boundary(connection, run_id)
            total_count = _scalar(
                connection,
                "SELECT COUNT(*) FROM source_draws WHERE draw_date <= ? AND draw_order < ? "
                "AND CAST(draw_id AS INTEGER) <= ?",
                (metadata[0], boundary, selection_end),
            )
            rows = connection.execute(
                "SELECT draw_id, draw_date, main_numbers_json FROM source_draws "
                "WHERE draw_date <= ? AND draw_order < ? AND CAST(draw_id AS INTEGER) <= ? "
                "ORDER BY draw_order ASC LIMIT ? OFFSET ?",
                (metadata[0], boundary, selection_end, limit, offset),
            ).fetchall()
            hidden = self._hidden_draw_count(connection, run_id, selection_end)
        return T539DrawPage(
            run_id=run_id,
            items=tuple(
                T539DrawRecord(
                    draw_id=_text(draw_id),
                    draw_date=_text(draw_date),
                    winning_numbers=_decode_numbers_json(numbers_json),
                )
                for draw_id, draw_date, numbers_json in rows
            ),
            total_count=total_count,
            limit=limit,
            offset=offset,
            selection_end_draw_id=str(selection_end),
            hidden_draw_count=hidden,
        )

    def get_draw(self, run_id: str, draw_id: str) -> T539DrawRecord | None:
        selection_end = self._selection_end()
        with _read_only_connection(self._database) as connection:
            metadata = connection.execute(
                "SELECT as_of_date FROM run_metadata WHERE run_id = ?", (run_id,)
            ).fetchone()
            if metadata is None:
                return None
            row = connection.execute(
                "SELECT draw_id, draw_date, main_numbers_json FROM source_draws "
                "WHERE draw_id = ? AND draw_date <= ? AND draw_order < ? "
                "AND CAST(draw_id AS INTEGER) <= ?",
                (draw_id, metadata[0], t539_run_draw_boundary(connection, run_id), selection_end),
            ).fetchone()
        if row is None:
            return None
        return T539DrawRecord(
            draw_id=_text(row[0]),
            draw_date=_text(row[1]),
            winning_numbers=_decode_numbers_json(row[2]),
        )

    def _row_to_strategy_record(
        self, run_id: str, row: Sequence[object], totals: _StoredTotals
    ) -> T539StrategyRecord:
        (
            strategy_id,
            strategy_version,
            native_ticket_count,
            min_history,
            first_eligible_target_draw_id,
            expected,
            processed,
            successful,
            failed,
            status,
        ) = row
        return T539StrategyRecord(
            run_id=run_id,
            strategy_id=_text(strategy_id),
            strategy_version=_text(strategy_version),
            native_ticket_count=_db_int(native_ticket_count),
            min_history=_db_int(min_history),
            first_eligible_target_draw_id=_optional_text(first_eligible_target_draw_id),
            expected_target_draw_count=_db_int(expected),
            processed_target_draw_count=_db_int(processed),
            successful_target_draw_count=_db_int(successful),
            failed_target_draw_count=_db_int(failed),
            status=_text(status),
            ticket_count=totals.ticket_count,
            winning_ticket_count=totals.winning_ticket_count,
            hit_distribution=totals.hit_distribution,
            first_target_draw_date=totals.first_target_draw_date,
            last_target_draw_date=totals.last_target_draw_date,
        )

    def list_replay(self, run_id: str, query: T539ReplayQuery) -> T539ReplayPage | None:
        selection_end = self._selection_end()
        with _read_only_connection(self._database) as connection:
            if (
                connection.execute(
                    "SELECT 1 FROM run_metadata WHERE run_id = ?", (run_id,)
                ).fetchone()
                is None
            ):
                return None
            run_ids = t539_stored_run_ids(connection, run_id)
            total_count, page = self._replay_page_targets(
                connection, run_ids, query, selection_end
            )
            items = tuple(
                record
                for records in t539_parallel_read(
                    self._connect,
                    lambda reader, target: self._stored_target_records(
                        reader, run_id, run_ids, *target
                    ),
                    page,
                )
                for record in records
            )
            hidden = self._hidden_draw_count(connection, run_id, selection_end)
        return T539ReplayPage(
            run_id=run_id,
            items=items,
            total_count=total_count,
            limit=query.limit,
            offset=query.offset,
            selection_end_draw_id=str(selection_end),
            hidden_draw_count=hidden,
        )

    def _replay_page_targets(
        self,
        connection: sqlite3.Connection,
        run_ids: Sequence[str],
        query: T539ReplayQuery,
        selection_end: int,
    ) -> tuple[int, list[tuple[str, str, str]]]:
        """Count the matching cells and name one page of them without reading ticket rows."""
        draw_dates = {
            _text(draw_id): _text(draw_date)
            for draw_id, draw_date in connection.execute(
                "SELECT draw_id, draw_date FROM main.source_draws "
                "WHERE CAST(draw_id AS INTEGER) <= ?",
                (selection_end,),
            )
        }
        identities = [
            identity
            for identity in t539_stored_identities(connection, run_ids, "target_completion")
            if query.strategy_id is None or identity[0] == query.strategy_id
        ]
        where = (
            "WHERE run_id = ? AND strategy_id = ? AND strategy_version = ? "
            "AND CAST(target_draw_id AS INTEGER) <= ?"
        )
        status: tuple[str, ...] = ()
        if query.status is not None:
            where += " AND status = ?"
            status = (_STORED_STATUS_BY_FILTER.get(query.status, query.status),)

        def read_targets(reader: sqlite3.Connection, identity: tuple[str, str]) -> list[str]:
            return [
                _text(row[0])
                for run_id in run_ids
                for row in reader.execute(
                    f"SELECT target_draw_id FROM main.target_completion {where}",
                    (run_id, *identity, selection_end, *status),
                )
            ]

        by_draw: dict[str, list[tuple[str, str]]] = {}
        for identity, targets in zip(
            identities, t539_parallel_read(self._connect, read_targets, identities), strict=True
        ):
            for target in targets:
                by_draw.setdefault(target, []).append(identity)
        for draw_id in by_draw.keys() - draw_dates.keys():
            origins = [
                origin
                for run_id in run_ids
                for origin in _stored_origins(connection, (run_id, *by_draw[draw_id][0], draw_id))
            ]
            if not origins:
                raise T539HistoricalResultsUnavailableError("T539 replay target has no date")
            draw_dates[draw_id] = _text(origins[0][0])
        ordered = sorted(
            (
                draw_id
                for draw_id in by_draw
                if (query.date_from is None or draw_dates[draw_id] >= query.date_from)
                and (query.date_to is None or draw_dates[draw_id] <= query.date_to)
            ),
            key=lambda draw_id: (draw_dates[draw_id], int(draw_id)),
        )
        cells = ((*identity, draw_id) for draw_id in ordered for identity in by_draw[draw_id])
        page = list(islice(cells, query.offset, query.offset + query.limit))
        return sum(len(by_draw[draw_id]) for draw_id in ordered), page

    def _stored_target_records(
        self,
        connection: sqlite3.Connection,
        run_id: str,
        run_ids: Sequence[str],
        strategy_id: str,
        strategy_version: str,
        target_draw_id: str,
    ) -> list[T539ReplayRecord]:
        """Read one replay cell by primary key: at most one record, none if not stored."""
        where = (
            "WHERE run_id = ? AND strategy_id = ? AND strategy_version = ? "
            "AND target_draw_id = ?"
        )
        records: list[T539ReplayRecord] = []
        for stored_run_id in run_ids:
            key = (stored_run_id, strategy_id, strategy_version, target_draw_id)
            completion = connection.execute(
                f"SELECT status, native_ticket_count FROM main.target_completion {where}", key
            ).fetchone()
            if completion is None:
                continue
            origins = _stored_origins(connection, key)
            if len(origins) > 1 or records:
                raise T539HistoricalResultsUnavailableError("T539 replay target is ambiguous")
            row = (
                strategy_id,
                strategy_version,
                target_draw_id,
                *completion,
                *(origins[0] if origins else (None, None, None)),
            )
            records.append(self._row_to_replay_record(connection, run_id, stored_run_id, row))
        return records

    def get_target(self, run_id: str, target_id: str) -> T539TargetDetail | None:
        parsed = _parse_target_id(target_id)
        if parsed is None:
            return None
        strategy_id, strategy_version, target_draw_id = parsed
        selection_end = self._selection_end()
        with _read_only_connection(self._database) as connection:
            if _scalar(connection, "SELECT CAST(? AS INTEGER)", (target_draw_id,)) > selection_end:
                return None
            records = self._stored_target_records(
                connection,
                run_id,
                t539_stored_run_ids(connection, run_id),
                strategy_id,
                strategy_version,
                target_draw_id,
            )
            if not records:
                strategy_row = connection.execute(
                    "SELECT strategy_id, strategy_version, native_ticket_count, min_history, "
                    "first_eligible_target_draw_id FROM strategy_coverage "
                    "WHERE run_id = ? AND strategy_id = ? AND strategy_version = ?",
                    (run_id, strategy_id, strategy_version),
                ).fetchone()
                draw_row = connection.execute(
                    "SELECT draw_id, draw_date, draw_order FROM source_draws WHERE draw_id = ?",
                    (target_draw_id,),
                ).fetchone()
                if strategy_row is None or draw_row is None:
                    return None
                first_eligible = strategy_row[4]
                first_eligible_row = connection.execute(
                    "SELECT draw_order FROM source_draws WHERE draw_id = ?",
                    (first_eligible,),
                ).fetchone()
                if first_eligible_row is None or int(draw_row[2]) >= int(first_eligible_row[0]):
                    return None
                cutoff = connection.execute(
                    "SELECT draw_id, draw_date FROM source_draws "
                    "WHERE draw_order < ? ORDER BY draw_order DESC LIMIT 1",
                    (draw_row[2],),
                ).fetchone()
                return T539ReplayRecord(
                    target_id=f"{strategy_id}:{strategy_version}:{target_draw_id}",
                    run_id=run_id,
                    strategy_id=_text(strategy_id),
                    strategy_version=_text(strategy_version),
                    target_draw_id=_text(target_draw_id),
                    target_draw_date=_text(draw_row[1]),
                    cutoff_draw_id=None if cutoff is None else _text(cutoff[0]),
                    cutoff_draw_date=None if cutoff is None else _text(cutoff[1]),
                    status="PRE_ELIGIBILITY",
                    native_ticket_count=_db_int(strategy_row[2]),
                    tickets=(),
                    history_length=int(draw_row[2]),
                    reason_type="INSUFFICIENT_CAUSAL_HISTORY",
                    reason=(
                        f"strategy requires {_db_int(strategy_row[3])} historical draws "
                        f"before this target"
                    ),
                )
            return records[0]

    def _row_to_replay_record(
        self,
        connection: sqlite3.Connection,
        run_id: str,
        stored_run_id: str,
        row: Sequence[object],
    ) -> T539ReplayRecord:
        (
            strategy_id,
            strategy_version,
            target_draw_id,
            status,
            native_ticket_count,
            target_draw_date,
            cutoff_draw_id,
            cutoff_draw_date,
        ) = row
        tickets: tuple[T539TicketRecord, ...] = ()
        if status == "SUCCESS":
            ticket_rows = connection.execute(
                "SELECT pt.ticket_position, pt.main_numbers_json, "
                "ps.actual_main_numbers_json, ps.hit_numbers_json, ps.hits "
                "FROM main.prediction_tickets pt JOIN main.prediction_scores ps "
                "ON ps.run_id = pt.run_id AND ps.strategy_id = pt.strategy_id "
                "AND ps.strategy_version = pt.strategy_version "
                "AND ps.target_draw_id = pt.target_draw_id "
                "AND ps.ticket_position = pt.ticket_position "
                "WHERE pt.run_id = ? AND pt.strategy_id = ? AND pt.strategy_version = ? "
                "AND pt.target_draw_id = ? ORDER BY pt.ticket_position ASC",
                (stored_run_id, strategy_id, strategy_version, target_draw_id),
            ).fetchall()
            tickets = tuple(self._row_to_ticket_record(r) for r in ticket_rows)
        return T539ReplayRecord(
            target_id=f"{strategy_id}:{strategy_version}:{target_draw_id}",
            run_id=run_id,
            strategy_id=_text(strategy_id),
            strategy_version=_text(strategy_version),
            target_draw_id=_text(target_draw_id),
            target_draw_date=_optional_text(target_draw_date),
            cutoff_draw_id=_optional_text(cutoff_draw_id),
            cutoff_draw_date=_optional_text(cutoff_draw_date),
            status=_text(status),
            native_ticket_count=_db_int(native_ticket_count),
            tickets=tickets,
            target_success=(
                any(ticket.is_winner for ticket in tickets) if status == "SUCCESS" else None
            ),
        )

    def _row_to_ticket_record(self, row: Sequence[object]) -> T539TicketRecord:
        ticket_position, main_numbers_json, actual_main_numbers_json, hit_numbers_json, hits = row
        predicted = _decode_numbers_json(main_numbers_json)
        actual = _decode_numbers_json(actual_main_numbers_json)
        hit_numbers = _decode_numbers_json(hit_numbers_json)
        hits_int = _db_int(hits)
        tier = DAILY_FIVE39_PRIZE_RULE_CONTRACT.resolve(match_count=hits_int)
        return T539TicketRecord(
            ticket_position=_db_int(ticket_position),
            predicted_numbers=predicted,
            actual_numbers=actual,
            hit_numbers=hit_numbers,
            hits=hits_int,
            is_winner=tier is not None,
            prize_tier=tier.tier_id.value if tier is not None else None,
            prize_tier_order=tier.tier_order if tier is not None else None,
            prize_amount=tier.prize_amount if tier is not None else None,
        )

    def get_metrics(
        self, run_id: str, *, strategy_id: str | None = None
    ) -> T539StrategyMetrics | None:
        selection_end = self._selection_end()
        with _read_only_connection(self._database) as connection:
            if (
                connection.execute(
                    "SELECT 1 FROM run_metadata WHERE run_id = ?", (run_id,)
                ).fetchone()
                is None
            ):
                return None
            if (
                strategy_id is not None
                and connection.execute(
                    "SELECT 1 FROM strategy_coverage WHERE run_id = ? AND strategy_id = ?",
                    (run_id, strategy_id),
                ).fetchone()
                is None
            ):
                return None

            run_ids = t539_stored_run_ids(connection, run_id)
            identities = sorted(
                {
                    identity
                    for table in ("target_completion", "prediction_tickets", "prediction_scores")
                    for identity in t539_stored_identities(connection, run_ids, table)
                    if strategy_id is None or identity[0] == strategy_id
                }
            )
            totals = self._totals(run_ids, identities, selection_end)
            hit_counts: dict[int, int] = {}
            for hits, count in (pair for total in totals for pair in total.hit_distribution):
                hit_counts[hits] = hit_counts.get(hits, 0) + count
            hit_distribution = tuple(sorted(hit_counts.items()))
            first_dates = [t.first_target_draw_date for t in totals if t.first_target_draw_date]
            last_dates = [t.last_target_draw_date for t in totals if t.last_target_draw_date]
            hidden = self._hidden_draw_count(connection, run_id, selection_end)
        return T539StrategyMetrics(
            run_id=run_id,
            strategy_id=strategy_id,
            target_count=sum(total.target_count for total in totals),
            ticket_count=sum(total.ticket_count for total in totals),
            winning_ticket_count=sum(total.winning_ticket_count for total in totals),
            winning_target_count=sum(total.winning_target_count for total in totals),
            hit_distribution=hit_distribution,
            prize_tier_counts=_prize_tier_counts(hit_distribution),
            first_target_draw_date=min(first_dates, default=None),
            last_target_draw_date=max(last_dates, default=None),
            selection_end_draw_id=str(selection_end),
            hidden_draw_count=hidden,
        )

    def list_rankings(self, run_id: str) -> T539RankingPage | None:
        selection_end = self._selection_end()
        with _read_only_connection(self._database) as connection:
            if (
                connection.execute(
                    "SELECT 1 FROM run_metadata WHERE run_id = ?", (run_id,)
                ).fetchone()
                is None
            ):
                return None
            strategy_rows = connection.execute(
                "SELECT strategy_id, strategy_version, native_ticket_count, "
                "successful_target_draw_count FROM strategy_coverage WHERE run_id = ? "
                "ORDER BY strategy_id ASC",
                (run_id,),
            ).fetchall()
            totals = self._totals(
                t539_stored_run_ids(connection, run_id),
                [(_text(row[0]), _text(row[1])) for row in strategy_rows],
                selection_end,
            )
            candidates = [
                self._ranking_candidate(row, total)
                for row, total in zip(strategy_rows, totals, strict=True)
            ]
            hidden = self._hidden_draw_count(connection, run_id, selection_end)

        def sort_key(candidate: _RankingCandidate) -> tuple[object, ...]:
            tier_vector = tuple(-count for _, count in candidate.prize_tier_counts)
            return (
                tier_vector,
                -candidate.ticket_winning_rate,
                -candidate.winning_target_count,
                -candidate.eligible_target_count,
                candidate.strategy_id,
            )

        ordered = sorted(candidates, key=sort_key)
        items = tuple(
            T539RankingRecord(
                run_id=run_id,
                rank=index + 1,
                strategy_id=candidate.strategy_id,
                strategy_version=candidate.strategy_version,
                native_ticket_count=candidate.native_ticket_count,
                eligible_target_count=candidate.eligible_target_count,
                winning_target_count=candidate.winning_target_count,
                winning_target_rate=candidate.winning_target_rate,
                total_ticket_count=candidate.total_ticket_count,
                winning_ticket_count=candidate.winning_ticket_count,
                ticket_winning_rate=candidate.ticket_winning_rate,
                prize_tier_counts=candidate.prize_tier_counts,
                highest_prize_tier_achieved=candidate.highest_prize_tier_achieved,
                first_eligible_draw=candidate.first_eligible_draw,
                last_eligible_draw=candidate.last_eligible_draw,
                prize_rule_version=DAILY_FIVE39_PRIZE_RULE_CONTRACT.schema_version,
                prize_rule_provenance=(
                    f"{DAILY_FIVE39_PRIZE_RULE_CONTRACT.source_locator} "
                    f"(sha256={DAILY_FIVE39_PRIZE_RULE_CONTRACT.source_sha256})"
                ),
            )
            for index, candidate in enumerate(ordered)
        )
        return T539RankingPage(
            run_id=run_id,
            items=items,
            selection_end_draw_id=str(selection_end),
            hidden_draw_count=hidden,
        )

    def _ranking_candidate(
        self, row: Sequence[object], totals: _StoredTotals
    ) -> _RankingCandidate:
        strategy_id, strategy_version, native_ticket_count, _eligible_target_count = row
        ticket_count = totals.ticket_count
        winning_ticket_count = totals.winning_ticket_count
        winning_target_count = totals.winning_target_count
        eligible_target_count = totals.successful_target_count
        prize_tier_counts = _prize_tier_counts(totals.hit_distribution)
        winning_target_rate = (
            winning_target_count / eligible_target_count if eligible_target_count else 0.0
        )
        ticket_winning_rate = winning_ticket_count / ticket_count if ticket_count else 0.0
        tier_counts_by_id = dict(prize_tier_counts)
        highest_tier = next(
            (tier_id for tier_id in _TIER_ORDER_IDS if tier_counts_by_id.get(tier_id, 0) > 0),
            None,
        )
        return _RankingCandidate(
            strategy_id=_text(strategy_id),
            strategy_version=_text(strategy_version),
            native_ticket_count=_db_int(native_ticket_count),
            eligible_target_count=eligible_target_count,
            winning_target_count=winning_target_count,
            winning_target_rate=winning_target_rate,
            total_ticket_count=ticket_count,
            winning_ticket_count=winning_ticket_count,
            ticket_winning_rate=ticket_winning_rate,
            prize_tier_counts=prize_tier_counts,
            highest_prize_tier_achieved=highest_tier,
            first_eligible_draw=totals.first_target_draw_date,
            last_eligible_draw=totals.last_target_draw_date,
        )

    def get_coverage_ledger(self, run_id: str) -> T539CoverageLedger | None:
        with _read_only_connection(self._database) as connection:
            if (
                connection.execute(
                    "SELECT 1 FROM run_metadata WHERE run_id = ?", (run_id,)
                ).fetchone()
                is None
            ):
                return None
            rows = connection.execute(
                "SELECT strategy_id, strategy_version, native_ticket_count, min_history "
                "FROM strategy_coverage WHERE run_id = ? ORDER BY strategy_id ASC",
                (run_id,),
            ).fetchall()
        executed = tuple(
            T539CoverageExecutedEntry(
                strategy_id=_text(strategy_id),
                strategy_version=_text(strategy_version),
                native_ticket_count=_db_int(native_ticket_count),
                min_history=_db_int(min_history),
                selection_reason=_selection_reason(_text(strategy_id)),
            )
            for strategy_id, strategy_version, native_ticket_count, min_history in rows
        )
        executed_ids = {entry.strategy_id for entry in executed}
        blocked = tuple(
            entry for entry in _ALL_BLOCKED_STRATEGIES if entry.strategy_id not in executed_ids
        )
        return T539CoverageLedger(
            run_id=run_id,
            executed=executed,
            blocked=blocked,
            coverage_complete=len(blocked) == 0,
        )
