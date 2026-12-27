"""Frozen, paired Big Lotto ticket-shape experiment for the F4COV study.

The freeze phase reads only selected-period replay metadata and predicted
tickets. The evaluate phase first verifies that those inputs are unchanged,
then reads the same selected-period draw results and scores the frozen tickets.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from fractions import Fraction
from functools import cache
from math import comb
from pathlib import Path
from typing import cast

from lottolab.application.biglotto_layout_catalog import (
    OFFICIAL_ANY_PRIZE,
    exact_win_probability,
    random_win_probability,
    remap_to_best_known_layout,
)
from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound
from lottolab.application.replay_official_ranking import (
    configure_exact_expectation_cache,
    portfolio_geometry_key,
    ranking_draws,
    representative_tickets_from_geometry_key,
)
from lottolab.domain import era_scorer
from lottolab.research.b649_official_any_prize_exact import evaluate_portfolio

type Ticket = tuple[int, ...]
type Tickets = tuple[Ticket, ...]
type JsonObject = dict[str, object]

LOTTERY = "BIG_LOTTO"
FREEZE_FORMAT = "f4cov-frozen-candidates-v1"
RESULT_FORMAT = "f4cov-paired-evaluation-v1"
SUCCESS_DEFINITION = "ERA_AWARE_OFFICIAL_BIG_LOTTO_PRIZE"
CANDIDATE_RULE = (
    "remap each period's original ticket portfolio to the repository's best-known "
    "exact-any-prize layout at the same ticket count; no draw outcomes or tuning"
)


@cache
def _historical_three_main_geometry_probability(
    key: tuple[tuple[int, int], ...], ticket_count: int
) -> Fraction:
    tickets = representative_tickets_from_geometry_key(key, ticket_count)
    return evaluate_portfolio(tickets, draws=ranking_draws()).m3_plus


@cache
def _historical_three_main_random_probability(ticket_count: int) -> Fraction:
    total = comb(49, 6)
    single = Fraction(
        sum(comb(6, hits) * comb(43, 6 - hits) for hits in range(3, 7)), total
    )
    return 1 - (1 - single) ** ticket_count


def historical_portfolio_wins(
    tickets: Sequence[Sequence[int]],
    target_draw_id: str,
    winning_main: Sequence[int],
    winning_special: int,
) -> bool:
    """Score a portfolio with the historical Big Lotto rule for its draw."""
    return any(
        era_scorer.score_ticket(
            target_draw_id, ticket, winning_main, winning_special
        )["is_winner"]
        for ticket in tickets
    )


def historical_exact_win_probability(
    tickets: Sequence[Sequence[int]], target_draw_id: str
) -> Fraction:
    """Exact portfolio probability for the target draw's rule era."""
    if int(target_draw_id) < era_scorer.BOUNDARY:
        normalized = tuple(tuple(ticket) for ticket in tickets)
        return _historical_three_main_geometry_probability(
            portfolio_geometry_key(normalized), len(normalized)
        )
    return exact_win_probability(tickets, OFFICIAL_ANY_PRIZE)


def historical_random_win_probability(target_draw_id: str, ticket_count: int) -> Fraction:
    """Exact same-cost random baseline under the target draw's rule era."""
    if int(target_draw_id) < era_scorer.BOUNDARY:
        return _historical_three_main_random_probability(ticket_count)
    return random_win_probability(OFFICIAL_ANY_PRIZE, ticket_count)


@dataclass(frozen=True, slots=True)
class StrategySpec:
    strategy_id: str
    label: str
    ticket_count: int
    warmup_periods: int
    expected_periods: int
    expected_original_successes: int


STRATEGIES: tuple[StrategySpec, ...] = (
    StrategySpec(
        "legacy_biglotto__auto_discovery_biglotto__06bcb164db84",
        "Auto Discovery",
        54,
        50,
        2043,
        1094,
    ),
    StrategySpec(
        "legacy_biglotto__backtest_apriori__2abb53765703",
        "Apriori",
        13,
        150,
        1943,
        469,
    ),
    StrategySpec(
        "legacy_biglotto__covering_strategy_research__214ecc206fc9",
        "Covering",
        40,
        200,
        1893,
        1112,
    ),
)
_STRATEGY_BY_ID = {spec.strategy_id: spec for spec in STRATEGIES}


class ExperimentInputError(ValueError):
    """Raised when source rows cannot support a fail-closed experiment."""


@dataclass(frozen=True, slots=True)
class SourceCell:
    strategy_id: str
    strategy_version: str
    target_draw_id: str
    cell_identity: str
    tickets: Tickets


def _canonical_json(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )


def _sha256(value: object) -> str:
    return hashlib.sha256(_canonical_json(value)).hexdigest()


def _parse_numbers(raw: object, label: str) -> tuple[int, ...]:
    try:
        parsed: object = json.loads(str(raw))
    except json.JSONDecodeError as error:
        raise ExperimentInputError(f"{label} is not valid JSON") from error
    if not isinstance(parsed, list) or any(
        type(number) is not int for number in cast(list[object], parsed)
    ):
        raise ExperimentInputError(f"{label} must be an array of integers")
    return tuple(cast(list[int], parsed))


def open_read_only(path: Path) -> sqlite3.Connection:
    """Open a stage database read-only and enforce SQLite query-only mode."""
    resolved = path.resolve(strict=True)
    connection = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)
    connection.execute("PRAGMA query_only=ON")
    return connection


def _selected_cells(
    connection: sqlite3.Connection, specs: Sequence[StrategySpec] = STRATEGIES
) -> dict[str, list[SourceCell]]:
    selection_end = draw_upper_bound(LOTTERY, DrawReadMode.EXPERIMENT)
    if selection_end is None:
        raise ExperimentInputError("Big Lotto selection boundary is not configured")
    metadata_sql = """
        SELECT cell_identity, strategy_id, strategy_version, target_draw_id, execution_status
        FROM replay_backfill_cells
        WHERE lottery_type=? AND strategy_id=?
          AND typeof(target_draw_id) IN ('text','integer')
          AND length(target_draw_id) IN (8,9)
          AND instr(target_draw_id, char(0))=0
          AND target_draw_id NOT GLOB '*[^0-9]*'
          AND CAST(target_draw_id AS INTEGER) <= ?
        ORDER BY CAST(target_draw_id AS INTEGER), cell_identity
    """
    ticket_sql = """
        SELECT main_numbers_json FROM replay_backfill_tickets
        WHERE cell_identity=? ORDER BY ticket_position
    """
    output: dict[str, list[SourceCell]] = {}
    for spec in specs:
        rows = connection.execute(
            metadata_sql, (LOTTERY, spec.strategy_id, selection_end)
        ).fetchall()
        if not rows:
            raise ExperimentInputError(f"no selection-period cells for {spec.label}")
        statuses = Counter(str(row[4]) for row in rows)
        if statuses != Counter(
            {"COMPLETE": spec.expected_periods, "NOT_ELIGIBLE": spec.warmup_periods}
        ):
            raise ExperimentInputError(
                f"{spec.label} status counts {dict(statuses)} do not match its locked sample"
            )
        versions = {str(row[2]) for row in rows}
        if len(versions) != 1:
            raise ExperimentInputError(f"{spec.label} contains several strategy versions")
        seen_draws: set[int] = set()
        cells: list[SourceCell] = []
        for cell_identity, strategy_id, version, draw_id, status in rows:
            draw_text = str(draw_id)
            if not re.fullmatch(r"\d{8,9}", draw_text):
                raise ExperimentInputError(f"invalid selected target draw id {draw_text!r}")
            draw_number = int(draw_text)
            if draw_number in seen_draws:
                raise ExperimentInputError(
                    f"duplicate selected target {draw_text} for {spec.label}"
                )
            seen_draws.add(draw_number)
            if status != "COMPLETE":
                continue
            tickets = tuple(
                _parse_numbers(ticket_row[0], "main_numbers_json")
                for ticket_row in connection.execute(ticket_sql, (str(cell_identity),))
            )
            if len(tickets) != spec.ticket_count:
                raise ExperimentInputError(
                    f"{spec.label} target {draw_text} has {len(tickets)} tickets, "
                    f"expected {spec.ticket_count}"
                )
            for ticket in tickets:
                if (
                    len(ticket) != 6
                    or len(set(ticket)) != 6
                    or any(type(number) is not int or not 1 <= number <= 49 for number in ticket)
                ):
                    raise ExperimentInputError(
                        f"{spec.label} target {draw_text} contains an invalid ticket"
                    )
            cells.append(
                SourceCell(str(strategy_id), str(version), draw_text, str(cell_identity), tickets)
            )
        if len(cells) != spec.expected_periods:
            raise ExperimentInputError(f"{spec.label} complete sample has a gap")
        if max(int(cell.target_draw_id) for cell in cells) != selection_end:
            raise ExperimentInputError(f"{spec.label} does not reach the selection boundary")
        output[spec.strategy_id] = cells
    return output


def ticket_shape(tickets: Sequence[Sequence[int]]) -> JsonObject:
    """Describe number coverage, duplicate paid tickets and pair intersections."""
    normalized = tuple(tuple(ticket) for ticket in tickets)
    frequencies = Counter(number for ticket in normalized for number in ticket)
    duplicate_counts = Counter(normalized)
    intersections = Counter(
        len(set(normalized[left]) & set(normalized[right]))
        for left in range(len(normalized))
        for right in range(left + 1, len(normalized))
    )
    return {
        "blank_numbers": [number for number in range(1, 50) if frequencies[number] == 0],
        "number_frequency": {str(number): frequencies[number] for number in range(1, 50)},
        "duplicate_paid_ticket_excess": sum(count - 1 for count in duplicate_counts.values()),
        "unique_ticket_patterns": len(duplicate_counts),
        "pairwise_intersection_histogram": {str(size): intersections[size] for size in range(7)},
    }


def _input_rows(cells: Mapping[str, Sequence[SourceCell]]) -> list[JsonObject]:
    rows: list[JsonObject] = []
    for strategy_id in sorted(cells):
        for cell in cells[strategy_id]:
            rows.append(
                {
                    "cell_identity": cell.cell_identity,
                    "strategy_id": cell.strategy_id,
                    "strategy_version": cell.strategy_version,
                    "target_draw_id": cell.target_draw_id,
                    "tickets": [list(ticket) for ticket in cell.tickets],
                }
            )
    return rows


def freeze_candidates(
    database: Path,
    output: Path,
    *,
    specs: Sequence[StrategySpec] = STRATEGIES,
) -> JsonObject:
    """Write a one-time candidate freeze without selecting or reading draw results."""
    if output.exists():
        raise ExperimentInputError(f"freeze output already exists: {output}")
    with open_read_only(database) as connection:
        cells = _selected_cells(connection, specs)
    candidate_rows: list[JsonObject] = []
    shape_before: dict[str, JsonObject] = {}
    shape_after: dict[str, JsonObject] = {}
    for spec in specs:
        strategy_cells = cells[spec.strategy_id]
        candidate_portfolios: list[Tickets] = []
        shape_before[spec.strategy_id] = _merge_shapes(cell.tickets for cell in strategy_cells)
        for cell in strategy_cells:
            candidate = remap_to_best_known_layout(cell.tickets, OFFICIAL_ANY_PRIZE)
            if len(candidate) != len(cell.tickets):
                raise ExperimentInputError("candidate changed the paid ticket count")
            candidate_portfolios.append(candidate)
            candidate_rows.append(
                {
                    "cell_identity": cell.cell_identity,
                    "strategy_id": cell.strategy_id,
                    "strategy_version": cell.strategy_version,
                    "target_draw_id": cell.target_draw_id,
                    "original_tickets": [list(ticket) for ticket in cell.tickets],
                    "candidate_tickets": [list(ticket) for ticket in candidate],
                }
            )
        shape_after[spec.strategy_id] = _merge_shapes(candidate_portfolios)
    source_rows = _input_rows(cells)
    selection_end = draw_upper_bound(LOTTERY, DrawReadMode.EXPERIMENT)
    payload: JsonObject = {
        "format": FREEZE_FORMAT,
        "lottery_type": LOTTERY,
        "selection_end": str(selection_end),
        "definition": OFFICIAL_ANY_PRIZE,
        "candidate_rule": CANDIDATE_RULE,
        "seed": None,
        "tie_break": "repository layout catalog source order, then fixed ticket and number order",
        "created_at_utc": datetime.now(UTC).isoformat(),
        "input_sha256": _sha256(source_rows),
        "candidate_rows": candidate_rows,
        "shape_before": shape_before,
        "shape_after": shape_after,
    }
    payload["freeze_sha256"] = _sha256(payload)
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf-8") as stream:
        json.dump(payload, stream, ensure_ascii=False, sort_keys=True, indent=2)
        stream.write("\n")
    return payload


def _merge_shapes(portfolios: Iterable[Sequence[Sequence[int]]]) -> JsonObject:
    materialized = tuple(tuple(tuple(ticket) for ticket in portfolio) for portfolio in portfolios)
    total: Counter[str] = Counter()
    blank_counts: Counter[str] = Counter()
    duplicate_excess = 0
    unique_patterns = 0
    for portfolio in materialized:
        shape = ticket_shape(portfolio)
        for key, count in cast(dict[str, int], shape["number_frequency"]).items():
            total[key] += count
        for number in cast(list[int], shape["blank_numbers"]):
            blank_counts[str(number)] += 1
        duplicate_excess += cast(int, shape["duplicate_paid_ticket_excess"])
        unique_patterns += cast(int, shape["unique_ticket_patterns"])
    pair_total: Counter[str] = Counter()
    for portfolio in materialized:
        shape = ticket_shape(portfolio)
        pair_total.update(cast(dict[str, int], shape["pairwise_intersection_histogram"]))
    return {
        "periods": len(materialized),
        "blank_number_periods": {str(number): blank_counts[str(number)] for number in range(1, 50)},
        "number_appearances": {str(number): total[str(number)] for number in range(1, 50)},
        "duplicate_paid_ticket_excess": duplicate_excess,
        "unique_ticket_patterns_sum": unique_patterns,
        "pairwise_intersection_histogram": {str(size): pair_total[str(size)] for size in range(7)},
    }


def _verify_freeze(payload: JsonObject) -> None:
    if payload.get("format") != FREEZE_FORMAT:
        raise ExperimentInputError("unsupported frozen candidate format")
    expected_hash = payload.get("freeze_sha256")
    unsigned = dict(payload)
    unsigned.pop("freeze_sha256", None)
    if not isinstance(expected_hash, str) or expected_hash != _sha256(unsigned):
        raise ExperimentInputError("frozen candidate checksum does not match")
    if payload.get("definition") != OFFICIAL_ANY_PRIZE:
        raise ExperimentInputError("frozen candidate uses an unexpected success definition")
    if payload.get("candidate_rule") != CANDIDATE_RULE:
        raise ExperimentInputError("frozen candidate uses an unexpected transformation rule")


def _read_freeze(path: Path) -> JsonObject:
    value: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ExperimentInputError("frozen candidate artifact must be a JSON object")
    payload = cast(JsonObject, value)
    _verify_freeze(payload)
    return payload


def _tickets_from(value: object, *, spec: StrategySpec, label: str) -> Tickets:
    if not isinstance(value, list):
        raise ExperimentInputError(f"candidate row missing {label}")
    parsed: list[Ticket] = []
    for raw_ticket in cast(list[object], value):
        if not isinstance(raw_ticket, list):
            raise ExperimentInputError(f"invalid {label}")
        numbers = cast(list[object], raw_ticket)
        if any(type(number) is not int for number in numbers):
            raise ExperimentInputError(f"invalid {label}")
        ticket = tuple(cast(list[int], raw_ticket))
        if (
            len(ticket) != 6
            or len(set(ticket)) != 6
            or any(not 1 <= number <= 49 for number in ticket)
        ):
            raise ExperimentInputError(f"invalid {label} for {spec.label}")
        parsed.append(ticket)
    if len(parsed) != spec.ticket_count:
        raise ExperimentInputError(f"invalid {label} for {spec.label}")
    return tuple(parsed)


def _cells_from_freeze(
    payload: JsonObject, specs: Sequence[StrategySpec] = STRATEGIES
) -> dict[str, list[JsonObject]]:
    raw = payload.get("candidate_rows")
    if not isinstance(raw, list):
        raise ExperimentInputError("freeze artifact has no candidate rows")
    selection_end_raw = payload.get("selection_end")
    if not isinstance(selection_end_raw, str) or not re.fullmatch(r"\d{8,9}", selection_end_raw):
        raise ExperimentInputError("freeze artifact has an invalid selection boundary")
    selection_end = int(selection_end_raw)
    grouped: dict[str, list[JsonObject]] = {spec.strategy_id: [] for spec in specs}
    for item in cast(list[object], raw):
        if not isinstance(item, dict):
            raise ExperimentInputError("invalid candidate row")
        row = cast(JsonObject, item)
        strategy_id = str(row.get("strategy_id"))
        if strategy_id not in grouped:
            raise ExperimentInputError(f"unexpected strategy in freeze: {strategy_id}")
        target_draw_id = row.get("target_draw_id")
        if (
            not isinstance(target_draw_id, str)
            or not re.fullmatch(r"\d{8,9}", target_draw_id)
            or int(target_draw_id) > selection_end
        ):
            raise ExperimentInputError("freeze includes a target outside the selection period")
        spec = next(
            (candidate for candidate in specs if candidate.strategy_id == strategy_id), None
        )
        if spec is None:
            raise ExperimentInputError(f"unexpected strategy in freeze: {strategy_id}")
        original = _tickets_from(row.get("original_tickets"), spec=spec, label="original_tickets")
        candidate = _tickets_from(
            row.get("candidate_tickets"), spec=spec, label="candidate_tickets"
        )
        if candidate != remap_to_best_known_layout(original, OFFICIAL_ANY_PRIZE):
            raise ExperimentInputError("frozen candidate does not match the locked layout rule")
        grouped[strategy_id].append(row)
    for spec in specs:
        rows = grouped[spec.strategy_id]
        if len(rows) != spec.expected_periods:
            raise ExperimentInputError(f"freeze has the wrong period count for {spec.label}")
        if len({str(row.get("target_draw_id")) for row in rows}) != len(rows):
            raise ExperimentInputError(f"freeze repeats a target for {spec.label}")
    return grouped


def _draw_results(
    connection: sqlite3.Connection, rows: Sequence[JsonObject]
) -> dict[str, tuple[Ticket, int]]:
    selection_end = draw_upper_bound(LOTTERY, DrawReadMode.EXPERIMENT)
    if selection_end is None:
        raise ExperimentInputError("Big Lotto selection boundary is not configured")
    output: dict[str, tuple[Ticket, int]] = {}
    query = """
        SELECT actual_main_numbers_json, actual_special_numbers_json
        FROM replay_backfill_targets
        WHERE lottery_type=? AND target_draw_id=?
          AND typeof(target_draw_id) IN ('text','integer')
          AND length(target_draw_id) IN (8,9)
          AND instr(target_draw_id, char(0))=0
          AND target_draw_id NOT GLOB '*[^0-9]*'
          AND CAST(target_draw_id AS INTEGER) <= ?
    """
    for row in rows:
        target_id = str(row["target_draw_id"])
        result_rows = connection.execute(query, (LOTTERY, target_id, selection_end)).fetchall()
        if len(result_rows) != 1:
            raise ExperimentInputError(f"target draw result count is not one for {target_id}")
        main = _parse_numbers(result_rows[0][0], "actual_main_numbers_json")
        special = _parse_numbers(result_rows[0][1], "actual_special_numbers_json")
        if len(main) != 6 or len(set(main)) != 6 or len(special) != 1:
            raise ExperimentInputError(f"target draw result is incomplete for {target_id}")
        output[target_id] = (main, special[0])
    return output


def evaluate_frozen(
    database: Path,
    frozen_path: Path,
    output: Path,
    *,
    specs: Sequence[StrategySpec] = STRATEGIES,
) -> JsonObject:
    """Verify frozen inputs before any target draw result is queried."""
    freeze = _read_freeze(frozen_path)
    frozen_cells = _cells_from_freeze(freeze, specs)
    if output.exists():
        raise ExperimentInputError(f"evaluation output already exists: {output}")
    with open_read_only(database) as connection:
        current_cells = _selected_cells(connection, specs)
        current_hash = _sha256(_input_rows(current_cells))
        if current_hash != freeze.get("input_sha256"):
            raise ExperimentInputError("source ticket inputs changed after candidate freeze")
        for spec in specs:
            current = {
                (cell.cell_identity, cell.target_draw_id): cell.tickets
                for cell in current_cells[spec.strategy_id]
            }
            for row in frozen_cells[spec.strategy_id]:
                key = (str(row["cell_identity"]), str(row["target_draw_id"]))
                expected = _tickets_from(
                    row.get("original_tickets"), spec=spec, label="original_tickets"
                )
                if current.get(key) != expected:
                    raise ExperimentInputError(
                        "frozen original tickets differ from the source stage"
                    )
        # This is the first target-outcome query, after checksum and all source-ticket checks.
        all_rows = [row for spec in specs for row in frozen_cells[spec.strategy_id]]
        results = _draw_results(connection, all_rows)

    strategy_results: list[JsonObject] = []
    for spec in specs:
        rows = frozen_cells[spec.strategy_id]
        both = original_only = candidate_only = 0
        original_success = candidate_success = 0
        pre_boundary_periods = 0
        current_rule_periods = 0
        original_expected = Fraction()
        candidate_expected = Fraction()
        for row in rows:
            original = _tickets_from(
                row.get("original_tickets"), spec=spec, label="original_tickets"
            )
            candidate = _tickets_from(
                row.get("candidate_tickets"), spec=spec, label="candidate_tickets"
            )
            target_draw_id = str(row["target_draw_id"])
            winning_main, winning_special = results[target_draw_id]
            if int(target_draw_id) < era_scorer.BOUNDARY:
                pre_boundary_periods += 1
            else:
                current_rule_periods += 1
            original_won = historical_portfolio_wins(
                original, target_draw_id, winning_main, winning_special
            )
            candidate_won = historical_portfolio_wins(
                candidate, target_draw_id, winning_main, winning_special
            )
            original_success += original_won
            candidate_success += candidate_won
            both += original_won and candidate_won
            original_only += original_won and not candidate_won
            candidate_only += candidate_won and not original_won
            original_expected += historical_exact_win_probability(original, target_draw_id)
            candidate_expected += historical_exact_win_probability(candidate, target_draw_id)
        denominator = len(rows)
        pre_boundary_baseline = historical_random_win_probability(
            str(era_scorer.BOUNDARY - 1), spec.ticket_count
        )
        current_rule_baseline = historical_random_win_probability(
            str(era_scorer.BOUNDARY), spec.ticket_count
        )
        baseline = (
            pre_boundary_baseline * pre_boundary_periods
            + current_rule_baseline * current_rule_periods
        ) / denominator
        original_rate = Fraction(original_success, denominator)
        candidate_rate = Fraction(candidate_success, denominator)
        expected_original_rate = original_expected / denominator
        expected_candidate_rate = candidate_expected / denominator
        strategy_results.append(
            {
                "strategy_id": spec.strategy_id,
                "label": spec.label,
                "ticket_count": spec.ticket_count,
                "warmup_periods": spec.warmup_periods,
                "periods": denominator,
                "missing_periods": 0,
                "pre_boundary_periods": pre_boundary_periods,
                "current_rule_periods": current_rule_periods,
                "expected_original_successes_from_handoff": spec.expected_original_successes,
                "original_successes": original_success,
                "candidate_successes": candidate_success,
                "original_rate": _fraction_json(original_rate),
                "candidate_rate": _fraction_json(candidate_rate),
                "random_baseline": _fraction_json(baseline),
                "original_vs_random_pp": _percentage_points_json(
                    (original_rate - baseline) * 100
                ),
                "candidate_vs_random_pp": _percentage_points_json(
                    (candidate_rate - baseline) * 100
                ),
                "paired": {
                    "both_won": both,
                    "original_only_won": original_only,
                    "candidate_only_won": candidate_only,
                    "candidate_net_wins": candidate_only - original_only,
                },
                "random_baseline_by_era": {
                    "pre_boundary": _fraction_json(pre_boundary_baseline),
                    "current_rule": _fraction_json(current_rule_baseline),
                },
                "exact_expectation": {
                    "original_mean": _fraction_json(expected_original_rate),
                    "candidate_mean": _fraction_json(expected_candidate_rate),
                    "original_structural_gain_vs_random_pp": _percentage_points_json(
                        (expected_original_rate - baseline) * 100
                    ),
                    "candidate_structural_gain_vs_random_pp": _percentage_points_json(
                        (expected_candidate_rate - baseline) * 100
                    ),
                    "original_predictive_gain_pp": _percentage_points_json(
                        (original_rate - expected_original_rate) * 100
                    ),
                    "candidate_predictive_gain_pp": _percentage_points_json(
                        (candidate_rate - expected_candidate_rate) * 100
                    ),
                },
                "actual_gain_pp": _percentage_points_json(
                    (candidate_rate - original_rate) * 100
                ),
                "replay_matches_handoff": original_success == spec.expected_original_successes,
            }
        )
    payload: JsonObject = {
        "format": RESULT_FORMAT,
        "freeze_sha256": freeze["freeze_sha256"],
        "input_sha256": freeze["input_sha256"],
        "lottery_type": LOTTERY,
        "selection_end": freeze["selection_end"],
        "success_definition": SUCCESS_DEFINITION,
        "historical_rule_boundary": era_scorer.BOUNDARY,
        "pre_boundary_success_event": "at least 3 main-number matches",
        "current_rule_success_event": "any current official prize, including 2 main + special",
        "candidate_rule": freeze["candidate_rule"],
        "strategies": strategy_results,
    }
    payload["evaluation_sha256"] = _sha256(payload)
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf-8") as stream:
        json.dump(payload, stream, ensure_ascii=False, sort_keys=True, indent=2)
        stream.write("\n")
    return payload


def _fraction_json(value: Fraction) -> JsonObject:
    return {
        "numerator": value.numerator,
        "denominator": value.denominator,
        "percent": float(value * 100),
    }


def _percentage_points_json(value: Fraction) -> JsonObject:
    return {
        "numerator": value.numerator,
        "denominator": value.denominator,
        "percentage_points": float(value),
    }


def configure_expectation_cache(path: Path | None) -> None:
    """Configure the repository's validated read-only exact probability cache."""
    configure_exact_expectation_cache(None if path is None else str(path))
