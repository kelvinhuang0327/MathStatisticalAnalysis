"""Read-only SQLite implementation of Replay's causal draw history port.

Ordering contract (load-bearing, mirrors :attr:`lottolab.domain.draws.Draw.sort_key`):
``draw_number`` is stored as TEXT and must never be ordered or compared
lexicographically. Every comparison and ordering here goes through
``draw_date`` first, then ``CAST(draw_number AS INTEGER)`` — never a plain
string comparison of ``draw_number``.

Special-number decoding is per-lottery: the authoritative
:class:`~lottolab.domain.lottery_rules.LotteryRuleContract` resolved for the
requested ``lottery_type`` determines whether a stored row must decode to
exactly one special number (e.g. BIG_LOTTO, POWER_LOTTO) or none at all
(e.g. DAILY_539) — never a hardcoded BIG_LOTTO assumption.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date
from typing import cast

from lottolab.application.holdout.promotion import (
    DrawReadMode,
    draw_exclusion_clause,
    draw_upper_bound,
    visible_history,
)
from lottolab.application.ports import TargetDrawNotFoundError
from lottolab.domain.draws import LotteryType
from lottolab.domain.lottery_rules import LOTTERY_RULE_CONTRACTS, resolve_lottery_rule_contract
from lottolab.domain.replay_history import ReplayCausalDrawRow
from lottolab.infrastructure.persistence.draw_schema import (
    LocalDataPaths,
    open_database,
    verify_schema_read_only,
)

_COLUMNS = "draw_number, draw_date, main_numbers_json, special_numbers_json"

_BASE_PREDICATE = """
    lottery_type = ?
    AND (
        draw_date < ?
        OR (draw_date = ? AND CAST(draw_number AS INTEGER) < ?)
    )
"""


class ReplayHistoryStorageError(RuntimeError):
    """A stored draw row cannot be decoded into a Replay domain history row."""


class SQLiteDrawHistoryReader:
    """Read-only causal draw history reader bound to one local database.

    Implements :class:`lottolab.application.ports.DrawHistoryReader`.
    """

    def __init__(
        self,
        paths: LocalDataPaths,
        *,
        mode: DrawReadMode = DrawReadMode.EXPERIMENT,
    ) -> None:
        self._paths = paths
        self._mode = DrawReadMode(mode)
        if self._mode is DrawReadMode.PROMOTION:
            raise ValueError("promotion mode is reserved for the promotion command")

    def read_causal_history(
        self,
        lottery_type: LotteryType,
        target_draw_number: str,
        *,
        maximum_history_draws: int | None = None,
    ) -> tuple[ReplayCausalDrawRow, ...]:
        if maximum_history_draws is not None and maximum_history_draws <= 0:
            raise ValueError("maximum_history_draws must be positive when provided")

        visible_history(lottery_type.value, [target_draw_number], self._mode)
        upper_bound = draw_upper_bound(lottery_type.value, self._mode)

        if verify_schema_read_only(self._paths) is False:
            raise TargetDrawNotFoundError(
                f"no {lottery_type.value} draw matches draw_number={target_draw_number!r}"
            )

        with open_database(self._paths, read_only=True) as connection:
            target_date_text, target_numeric = self._resolve_target(
                connection,
                lottery_type,
                target_draw_number,
                upper_bound=upper_bound,
                mode=self._mode,
            )
            rows = self._select_rows_before_target(
                connection,
                lottery_type=lottery_type,
                target_date_text=target_date_text,
                target_numeric=target_numeric,
                maximum_history_draws=maximum_history_draws,
                upper_bound=upper_bound,
                mode=self._mode,
            )
        visible_history(
            lottery_type.value,
            [cast(str, row[0]) for row in rows],
            self._mode,
        )
        return tuple(_decode_row(row, lottery_type) for row in rows)

    @staticmethod
    def _resolve_target(
        connection: sqlite3.Connection,
        lottery_type: LotteryType,
        target_draw_number: str,
        *,
        upper_bound: int | None,
        mode: DrawReadMode,
    ) -> tuple[str, int]:
        bound_clause = "" if upper_bound is None else " AND CAST(draw_number AS INTEGER) <= ?"
        exclusion_clause, exclusion_parameters = draw_exclusion_clause(
            lottery_type.value, mode
        )
        parameters: tuple[object, ...] = (lottery_type.value, target_draw_number)
        if upper_bound is not None:
            parameters = (*parameters, upper_bound)
        parameters = (*parameters, *exclusion_parameters)
        target = connection.execute(
            "SELECT draw_date, draw_number FROM draws WHERE lottery_type = ? AND draw_number = ?"
            f"{bound_clause}{exclusion_clause}",
            parameters,
        ).fetchone()
        if target is None:
            raise TargetDrawNotFoundError(
                f"no {lottery_type.value} draw matches draw_number={target_draw_number!r}"
            )
        target_date_text, target_number_text = target
        if not isinstance(target_date_text, str):
            raise ReplayHistoryStorageError("draw_date is not text")
        return target_date_text, _numeric_draw_number(target_number_text)

    @staticmethod
    def _select_rows_before_target(
        connection: sqlite3.Connection,
        *,
        lottery_type: LotteryType,
        target_date_text: str,
        target_numeric: int,
        maximum_history_draws: int | None,
        upper_bound: int | None,
        mode: DrawReadMode,
    ) -> list[tuple[object, ...]]:
        base_predicate = _BASE_PREDICATE
        base_parameters: tuple[object, ...] = (
            lottery_type.value,
            target_date_text,
            target_date_text,
            target_numeric,
        )
        if upper_bound is not None:
            base_predicate += " AND CAST(draw_number AS INTEGER) <= ?"
            base_parameters = (*base_parameters, upper_bound)
        exclusion_clause, exclusion_parameters = draw_exclusion_clause(
            lottery_type.value, mode
        )
        base_predicate += exclusion_clause
        base_parameters = (*base_parameters, *exclusion_parameters)

        if maximum_history_draws is None:
            query = f"""
                SELECT {_COLUMNS}
                FROM draws
                WHERE {base_predicate}
                ORDER BY draw_date ASC, CAST(draw_number AS INTEGER) ASC
            """
            return connection.execute(query, base_parameters).fetchall()

        query = f"""
            SELECT {_COLUMNS}
            FROM (
                SELECT {_COLUMNS}
                FROM draws
                WHERE {base_predicate}
                ORDER BY draw_date DESC, CAST(draw_number AS INTEGER) DESC
                LIMIT ?
            )
            ORDER BY draw_date ASC, CAST(draw_number AS INTEGER) ASC
        """
        return connection.execute(query, (*base_parameters, maximum_history_draws)).fetchall()


def _numeric_draw_number(value: object) -> int:
    if not isinstance(value, str):
        raise ReplayHistoryStorageError("draw_number is not text")
    try:
        return int(value)
    except ValueError as exc:
        raise ReplayHistoryStorageError(f"draw_number is not numeric: {value!r}") from exc


def _decode_row(row: tuple[object, ...], lottery_type: LotteryType) -> ReplayCausalDrawRow:
    draw_number, draw_date_text, main_numbers_json, special_numbers_json = row
    if not isinstance(draw_number, str) or not draw_number:
        raise ReplayHistoryStorageError("draw_number is invalid")
    if not isinstance(draw_date_text, str):
        raise ReplayHistoryStorageError("draw_date is not text")
    try:
        draw_date_value = date.fromisoformat(draw_date_text)
    except ValueError as exc:
        raise ReplayHistoryStorageError("draw_date is invalid") from exc

    rule = resolve_lottery_rule_contract(lottery_type, LOTTERY_RULE_CONTRACTS)
    if rule is None:
        raise ReplayHistoryStorageError(
            f"no authoritative rule contract for lottery_type={lottery_type.value}"
        )

    main_numbers = _decode_int_list(main_numbers_json, "main_numbers_json")
    special_numbers = _decode_int_list(special_numbers_json, "special_numbers_json")
    expected_special_count = 1 if rule.special_number_required else 0
    if len(special_numbers) != expected_special_count:
        raise ReplayHistoryStorageError(
            f"special_numbers_json must decode to exactly {expected_special_count} "
            f"integer(s) for {lottery_type.value}"
        )

    return ReplayCausalDrawRow(
        lottery_type=lottery_type,
        draw_number=draw_number,
        draw_date=draw_date_value,
        main_numbers=tuple(main_numbers),
        special_number=special_numbers[0] if rule.special_number_required else None,
    )


def _decode_int_list(value: object, label: str) -> list[int]:
    if not isinstance(value, str):
        raise ReplayHistoryStorageError(f"{label} is not text")
    try:
        decoded = cast(object, json.loads(value))
    except (json.JSONDecodeError, TypeError) as exc:
        raise ReplayHistoryStorageError(f"{label} is invalid JSON") from exc
    if not isinstance(decoded, list) or any(
        type(item) is not int for item in cast("list[object]", decoded)
    ):
        raise ReplayHistoryStorageError(f"{label} must decode to a list of integers")
    return cast("list[int]", decoded)


__all__ = ["ReplayHistoryStorageError", "SQLiteDrawHistoryReader"]
