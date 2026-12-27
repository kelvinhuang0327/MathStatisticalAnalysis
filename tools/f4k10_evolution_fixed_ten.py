"""Freeze and score the F4K10 fixed-ten-ticket prefix experiment."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from fractions import Fraction
from pathlib import Path
from typing import cast

MAIN = Path("/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis")
ROOT = Path(__file__).resolve().parents[1]
SCRATCH = MAIN / ".task-data" / "_scratch"
EXPECTED_SELECTION_PERIODS = 1542
FROZEN_SAMPLE_UPPER_BOUND = "101000096"
FROZEN_STAGE_VISIBLE_ROWS = 618
FROZEN_STAGE_WARMUP_ROWS = 551
FROZEN_EXCLUDED_TARGET_IDS = ("101000030",)
FROZEN_SOURCE_TICKET_DIGEST = "ec961a7da0b0ca62a96eb1a96c4bc98892054302d2dc75418a80b1d9c260cf9e"
FROZEN_TICKET_DIGEST = "389678a8395a41a9f2fd7ff021a42f5acafe689187cb3340f0215730bd34433e"
sys.path.insert(0, str(ROOT / "src"))

from lottolab.application import replay_official_ranking as ranking  # noqa: E402
from lottolab.application.geometry_class_probability import (  # noqa: E402
    geometry_class_composition_count,
    geometry_class_expectations,
)
from lottolab.application.holdout.promotion import selection_upper_bound  # noqa: E402
from lottolab.domain import era_scorer  # noqa: E402
from lottolab.domain.prize_evaluation import HISTORICAL_BIG_LOTTO_SCORER_VERSION  # noqa: E402
from lottolab.research.biglotto_fixed_ten_completion import (  # noqa: E402
    CANDIDATE_COUNT,
    DEFAULT_SEED,
    EXPERIMENT_ID,
    FixedTenCompletionError,
    freeze_prefix_portfolios,
    historical_probability_for_target,
    uses_pre_rule_o,
)


def _load_json_lines(path: Path) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise FixedTenCompletionError(f"cannot read bounded input: {path}") from exc
    for line in lines:
        try:
            value: object = json.loads(line)
        except (json.JSONDecodeError, RecursionError) as exc:
            if line.lstrip().startswith(("{", "[")):
                raise FixedTenCompletionError("bounded input contains malformed JSON") from exc
            continue  # msa_bounded_read writes one human-readable summary after its JSON rows.
        if not isinstance(value, dict):
            raise FixedTenCompletionError("bounded input contains a non-object JSON row")
        raw_mapping = cast(dict[object, object], value)
        if any(not isinstance(key, str) for key in raw_mapping):
            raise FixedTenCompletionError("bounded input contains a non-object JSON row")
        rows.append(cast(dict[str, object], value))
    return rows


def _canonical_json(value: object) -> str:
    try:
        round_tripped: object = json.loads(json.dumps(value, ensure_ascii=False, sort_keys=True))
        return json.dumps(round_tripped, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError, RecursionError) as exc:
        raise FixedTenCompletionError("experiment evidence is not JSON serializable") from exc


def validate_frozen_source(
    bounded_records: list[dict[str, object]], frozen: dict[str, object]
) -> None:
    """Rebuild frozen tickets from outcome-blind source before reading any outcome."""
    if frozen.get("experiment_id") != EXPERIMENT_ID:
        raise FixedTenCompletionError("frozen portfolio experiment identity changed")
    if frozen.get("source_strategy_id") != "legacy_biglotto__evolution_engine__3df019c31ce4":
        raise FixedTenCompletionError("frozen source strategy identity changed")
    if frozen.get("source_strategy_version") != "v0.5":
        raise FixedTenCompletionError("frozen source strategy version changed")
    seed = frozen.get("seed")
    if not isinstance(seed, str) or seed != DEFAULT_SEED:
        raise FixedTenCompletionError("frozen experiment seed changed")
    cap = frozen.get("sample_upper_bound")
    visible = frozen.get("source_stage_visible_rows")
    warmup = frozen.get("source_stage_warmup_rows")
    excluded = frozen.get("pre_freeze_excluded_target_ids")
    if not isinstance(cap, str):
        raise FixedTenCompletionError("frozen selection cap is invalid")
    if cap != FROZEN_SAMPLE_UPPER_BOUND:
        raise FixedTenCompletionError("frozen selection cap changed")
    if type(visible) is not int or type(warmup) is not int or not 0 <= warmup <= visible:
        raise FixedTenCompletionError("frozen stage roster counts are invalid")
    if visible != FROZEN_STAGE_VISIBLE_ROWS or warmup != FROZEN_STAGE_WARMUP_ROWS:
        raise FixedTenCompletionError("frozen stage roster boundary changed")
    if not isinstance(excluded, list):
        raise FixedTenCompletionError("frozen exposed-period roster is invalid")
    excluded_values = cast(list[object], excluded)
    if any(not isinstance(item, str) for item in excluded_values):
        raise FixedTenCompletionError("frozen exposed-period roster is invalid")
    excluded_ids = cast(list[str], excluded_values)
    if excluded_ids != sorted(set(excluded_ids)):
        raise FixedTenCompletionError("frozen exposed-period roster is duplicated or unordered")
    if tuple(excluded_ids) != FROZEN_EXCLUDED_TARGET_IDS:
        raise FixedTenCompletionError("frozen exposed-period roster changed")
    if frozen.get("source_ticket_digest") != FROZEN_SOURCE_TICKET_DIGEST:
        raise FixedTenCompletionError("frozen source-ticket digest changed")
    if frozen.get("frozen_ticket_digest") != FROZEN_TICKET_DIGEST:
        raise FixedTenCompletionError("frozen ticket digest changed")
    expected = freeze_prefix_portfolios(
        bounded_records,
        sample_upper_bound=cap,
        source_stage_visible_rows=visible,
        source_stage_warmup_rows=warmup,
        excluded_target_ids=excluded_ids,
        seed=seed,
    )
    if _canonical_json(expected) != _canonical_json(frozen):
        raise FixedTenCompletionError("frozen source digest, ticket roster, or parameters changed")
    raw_periods = frozen.get("periods")
    if not isinstance(raw_periods, list):
        raise FixedTenCompletionError("frozen period roster is invalid")
    periods = cast(list[object], raw_periods)
    if visible - warmup - len(excluded_ids) != len(periods):
        raise FixedTenCompletionError("frozen period count does not match stage roster")


def validate_selection_period_denominator(periods: int) -> None:
    """Keep the frozen experiment's selection-period denominator pinned."""
    if periods != EXPECTED_SELECTION_PERIODS:
        raise FixedTenCompletionError("fixed-ten selection-period denominator changed")


def _write_json(path: Path, value: object) -> None:
    resolved = path.resolve()
    if SCRATCH.resolve() not in resolved.parents:
        raise FixedTenCompletionError("experiment outputs must stay under project scratch")
    resolved.parent.mkdir(parents=True, exist_ok=True)
    canonical: object = json.loads(json.dumps(value, ensure_ascii=False, sort_keys=True))
    resolved.write_text(json.dumps(canonical, ensure_ascii=False, sort_keys=True, indent=2) + "\n")


def _read_payload(record: dict[str, object]) -> dict[str, object]:
    raw = record.get("payload_json")
    if not isinstance(raw, str):
        raise FixedTenCompletionError("source cell has no payload_json")
    try:
        value: object = json.loads(raw)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise FixedTenCompletionError("source payload is invalid JSON") from exc
    if not isinstance(value, dict):
        raise FixedTenCompletionError("source payload is not an object")
    return cast(dict[str, object], value)


def _tickets(
    period: dict[str, object], field: str, *, expected_count: int | None = 10
) -> tuple[tuple[int, ...], ...]:
    raw = period.get(field)
    if not isinstance(raw, list):
        raise FixedTenCompletionError(f"frozen {field} is invalid")
    raw_tickets = cast(list[object], raw)
    tickets: list[tuple[int, ...]] = []
    for raw_ticket in raw_tickets:
        if not isinstance(raw_ticket, list):
            raise FixedTenCompletionError(f"frozen {field} contains an invalid ticket")
        raw_numbers = cast(list[object], raw_ticket)
        if any(type(number) is not int for number in raw_numbers):
            raise FixedTenCompletionError(f"frozen {field} contains an invalid ticket")
        tickets.append(tuple(cast(int, number) for number in raw_numbers))
    if expected_count is not None and len(tickets) != expected_count:
        raise FixedTenCompletionError(f"frozen {field} has the wrong ticket count")
    if not 1 <= len(tickets) <= 10:
        raise FixedTenCompletionError(f"frozen {field} is outside one through ten tickets")
    return tuple(tickets)


def _score_one(
    tickets: tuple[tuple[int, ...], ...],
    winning_main: tuple[int, ...],
    winning_special: int,
    target_draw_id: str,
) -> bool:
    return any(
        era_scorer.score_ticket(target_draw_id, ticket, winning_main, winning_special)[
            "is_winner"
        ]
        for ticket in tickets
    )


def _required_int(value: object, field: str) -> int:
    if type(value) is not int:
        raise FixedTenCompletionError(f"{field} is invalid")
    return value


def _cached_expectation(
    connection: sqlite3.Connection | None,
    geometry: tuple[tuple[int, int], ...],
) -> ranking.BigLottoExpectations | None:
    if connection is None:
        return None
    geometry_text = ranking.portfolio_geometry_key_json(geometry)
    row = connection.execute(
        f"SELECT rule_o,current,checksum FROM {ranking.EXACT_EXPECTATION_CACHE_TABLE} "
        "WHERE ticket_count=? AND geometry_key=?",
        (10, geometry_text),
    ).fetchone()
    if row is None:
        return None
    return ranking.BigLottoExpectations.from_cache(10, geometry_text, *row)


def _score_frozen(
    bounded_records: list[dict[str, object]],
    frozen: dict[str, object],
    *,
    exact_cache: Path | None,
    expected_selection_periods: int,
) -> dict[str, object]:
    validate_frozen_source(bounded_records, frozen)
    validate_selection_period_denominator(expected_selection_periods)
    raw_periods = frozen.get("periods")
    if not isinstance(raw_periods, list) or not raw_periods:
        raise FixedTenCompletionError("frozen experiment has no periods")
    frozen_periods = cast(list[object], raw_periods)
    source_by_cell: dict[str, dict[str, object]] = {}
    for record in bounded_records:
        cell = record.get("cell_identity")
        if isinstance(cell, str):
            if cell in source_by_cell:
                raise FixedTenCompletionError("bounded source contains a duplicate cell identity")
            source_by_cell[cell] = record
    cache_connection = (
        ranking.open_exact_expectation_cache_read_only(exact_cache)
        if exact_cache is not None and exact_cache.is_file()
        else None
    )

    fixed_successes = 0
    random_successes = 0
    original_successes = 0
    fixed_exact_total = Fraction()
    random_exact_total = Fraction()
    direct_exact_by_geometry: dict[
        tuple[tuple[int, int], ...], tuple[Fraction, Fraction]
    ] = {}
    direct_exact_max_states = 0
    iid_total = Fraction()
    fixed_cache_hits = 0
    fixed_cache_misses = 0
    random_cache_hits = 0
    random_cache_misses = 0
    fixed_beats_random = 0
    random_beats_fixed = 0
    paired_ties = 0
    target_dates: list[str] = []
    ticket_count_distribution: Counter[int] = Counter()
    evaluated = 0

    for raw_period in frozen_periods:
        if not isinstance(raw_period, dict):
            raise FixedTenCompletionError("frozen period is invalid")
        period = cast(dict[str, object], raw_period)
        cell_identity = period.get("cell_identity")
        target_draw_id = period.get("target_draw_id")
        if not isinstance(cell_identity, str) or not isinstance(target_draw_id, str):
            raise FixedTenCompletionError("frozen period identity is invalid")
        source = source_by_cell.get(cell_identity)
        if source is None or source.get("target_draw_id") != target_draw_id:
            raise FixedTenCompletionError("frozen period does not match bounded source")
        payload = _read_payload(source)
        actual_raw = payload.get("winning_numbers")
        if not isinstance(actual_raw, dict):
            raise FixedTenCompletionError("bounded source has no scoring outcome")
        actual = cast(dict[str, object], actual_raw)
        winning_main_raw = actual.get("main_numbers")
        winning_special_raw = actual.get("special_number")
        if not isinstance(winning_main_raw, list) or type(winning_special_raw) is not int:
            raise FixedTenCompletionError("bounded target winning numbers are invalid")
        winning_main_values = cast(list[object], winning_main_raw)
        if any(type(number) is not int for number in winning_main_values):
            raise FixedTenCompletionError("bounded target winning numbers are invalid")
        winning_main = tuple(cast(int, number) for number in winning_main_values)
        winning_special = winning_special_raw
        original_ticket_count = _required_int(
            period.get("original_ticket_count"), "frozen original ticket count"
        )
        fixed = _tickets(period, "deterministic_tickets")
        random_control = _tickets(period, "random_control_tickets")
        original = _tickets(
            period,
            "original_tickets",
            expected_count=original_ticket_count,
        )
        if len(original) != original_ticket_count:
            raise FixedTenCompletionError("frozen original ticket count changed")
        fixed_won = _score_one(fixed, winning_main, winning_special, target_draw_id)
        random_won = _score_one(random_control, winning_main, winning_special, target_draw_id)
        original_won = _score_one(original, winning_main, winning_special, target_draw_id)
        fixed_successes += int(fixed_won)
        random_successes += int(random_won)
        original_successes += int(original_won)
        fixed_beats_random += int(fixed_won and not random_won)
        random_beats_fixed += int(random_won and not fixed_won)
        paired_ties += int(fixed_won == random_won)
        evaluated += 1
        ticket_count_distribution[len(original)] += 1
        target_date = period.get("target_draw_date")
        if isinstance(target_date, str):
            target_dates.append(target_date)

        old_rule = uses_pre_rule_o(target_draw_id)
        iid_probability = ranking.iid_period_probability("BIG_LOTTO", 10, rule_o=old_rule)
        if iid_probability is None:
            raise FixedTenCompletionError("official random-ten baseline is unavailable")
        iid_total += iid_probability
        fixed_geometry = ranking.portfolio_geometry_key(fixed)
        fixed_exact = _cached_expectation(cache_connection, fixed_geometry)
        if fixed_exact is None:
            fixed_cache_misses += 1
            if fixed_geometry not in direct_exact_by_geometry:
                states = geometry_class_composition_count(fixed_geometry, 10)
                direct_exact_max_states = max(direct_exact_max_states, states)
                direct_exact_by_geometry[fixed_geometry] = geometry_class_expectations(
                    fixed_geometry, 10
                )
            fixed_rule_o, fixed_current = direct_exact_by_geometry[fixed_geometry]
            fixed_exact_total += historical_probability_for_target(
                target_draw_id, rule_o=fixed_rule_o, current=fixed_current
            )
        else:
            fixed_cache_hits += 1
            fixed_exact_total += historical_probability_for_target(
                target_draw_id,
                rule_o=fixed_exact.rule_o,
                current=fixed_exact.current,
            )

        random_geometry = ranking.portfolio_geometry_key(random_control)
        random_exact = _cached_expectation(cache_connection, random_geometry)
        if random_exact is None:
            random_cache_misses += 1
            if random_geometry not in direct_exact_by_geometry:
                states = geometry_class_composition_count(random_geometry, 10)
                direct_exact_max_states = max(direct_exact_max_states, states)
                direct_exact_by_geometry[random_geometry] = geometry_class_expectations(
                    random_geometry, 10
                )
            random_rule_o, random_current = direct_exact_by_geometry[random_geometry]
            random_exact_total += historical_probability_for_target(
                target_draw_id, rule_o=random_rule_o, current=random_current
            )
        else:
            random_cache_hits += 1
            random_exact_total += historical_probability_for_target(
                target_draw_id,
                rule_o=random_exact.rule_o,
                current=random_exact.current,
            )

    if cache_connection is not None:
        cache_connection.close()
    if evaluated == 0:
        raise FixedTenCompletionError("frozen experiment has no scorable periods")
    iid_mean = iid_total / evaluated
    fixed_rate = Fraction(fixed_successes, evaluated)
    random_rate = Fraction(random_successes, evaluated)
    original_rate = Fraction(original_successes, evaluated)
    fixed_exact_mean: Fraction | None = (
        fixed_exact_total / evaluated
        if fixed_cache_hits + fixed_cache_misses == evaluated
        else None
    )
    random_exact_mean: Fraction | None = (
        random_exact_total / evaluated
        if random_cache_hits + random_cache_misses == evaluated
        else None
    )

    def gain(value: Fraction | None, actual_rate: Fraction) -> dict[str, object]:
        if value is None:
            return {"structural_gain": "UNKNOWN", "predictive_gain": "UNKNOWN"}
        return {
            "structural_gain": float(value - iid_mean),
            "predictive_gain": float(actual_rate - value),
        }

    stage_visible = _required_int(
        frozen.get("source_stage_visible_rows"), "stage visible rows"
    )
    stage_warmup = _required_int(
        frozen.get("source_stage_warmup_rows"), "stage warmup rows"
    )
    exposed_ids = frozen.get("pre_freeze_excluded_target_ids", [])
    if not isinstance(exposed_ids, list):
        raise FixedTenCompletionError("pre-freeze exclusion list is invalid")
    exposed_target_ids = cast(list[object], exposed_ids)
    expected_frozen_periods = stage_visible - stage_warmup - len(exposed_target_ids)
    missing_frozen = expected_frozen_periods - evaluated
    missing = expected_selection_periods - evaluated
    if missing_frozen < 0 or missing < 0:
        raise FixedTenCompletionError("scored period count exceeds its frozen denominator")
    result: dict[str, object] = {
        "experiment_id": EXPERIMENT_ID,
        "status": "PREFIX_EXPERIMENT_ONLY",
        "lottery_type": "BIG_LOTTO",
        "sample_upper_bound": frozen.get("sample_upper_bound"),
        "sample_start_draw_id": frozen.get("sample_start_draw_id"),
        "sample_end_draw_id": frozen.get("sample_end_draw_id"),
        "sample_dates": {
            "first": min(target_dates) if target_dates else None,
            "last": max(target_dates) if target_dates else None,
        },
        "source_stage_counts": {
            "visible_rows": stage_visible,
            "warmup_excluded": stage_warmup,
            "complete_rows": stage_visible - stage_warmup,
            "pre_freeze_outcome_exposed_excluded": len(exposed_target_ids),
        },
        "expected_selection_periods": expected_selection_periods,
        "evaluated_periods": evaluated,
        "missing_periods_from_full_selection": missing,
        "missing_periods_in_frozen_scored_prefix": missing_frozen,
        "success_definition": (
            "any official Big Lotto prize on any paid ticket under the target draw era"
        ),
        "frozen_method": {
            "seed": frozen.get("seed"),
            "candidate_count_per_added_ticket": CANDIDATE_COUNT,
            "deterministic_rule": (
                "preserve source order and duplicates; choose from a seeded candidate pool "
                "by lowest combined number frequency, with maximum overlap at most three "
                "when feasible, then lower total overlap and seeded order"
            ),
            "random_control_rule": (
                "preserve the same source tickets and fill each missing position with a "
                "uniform seeded six-number sample from 1..49"
            ),
        },
        "scorer": {
            "implementation": "lottolab.domain.era_scorer.score_ticket",
            "version": HISTORICAL_BIG_LOTTO_SCORER_VERSION,
            "iid_baseline_implementation": (
                "lottolab.application.replay_official_ranking.iid_period_probability"
            ),
        },
        "cost": {"fixed_and_random_control_tickets_per_period": 10},
        "original_legacy_ticket_count_distribution": dict(ticket_count_distribution),
        "original_legacy_before_fill_at_native_cost": {
            "ticket_count_distribution": dict(ticket_count_distribution),
            "successes": original_successes,
            "evaluated_periods": evaluated,
            "rate": float(original_rate),
            "comparison_note": (
                "descriptive reference only; native ticket counts vary from six to ten"
            ),
        },
        "deterministic_fill": {
            "successes": fixed_successes,
            "evaluated_periods": evaluated,
            "rate": float(fixed_rate),
            "difference_vs_random_fill_successes": fixed_successes - random_successes,
            "difference_vs_random_fill_rate": float(fixed_rate - random_rate),
            "paired_wins": fixed_beats_random,
            "paired_losses": random_beats_fixed,
            "paired_ties": paired_ties,
        },
        "fixed_seed_random_fill_control": {
            "successes": random_successes,
            "evaluated_periods": evaluated,
            "rate": float(random_rate),
        },
        "random_ten_ticket_iid_baseline": {
            "expected_successes": float(iid_total),
            "evaluated_periods": evaluated,
            "mean_success_probability": float(iid_mean),
            "difference_vs_deterministic_fill_rate": float(fixed_rate - iid_mean),
            "difference_vs_random_fill_rate": float(random_rate - iid_mean),
        },
        "exact_expectation_cache": {
            "path_available": exact_cache is not None and exact_cache.is_file(),
            "path": str(exact_cache) if exact_cache is not None else None,
            "deterministic_hits": fixed_cache_hits,
            "deterministic_misses": fixed_cache_misses,
            "random_control_hits": random_cache_hits,
            "random_control_misses": random_cache_misses,
            "status": (
                "CACHED"
                if fixed_cache_misses == 0 and random_cache_misses == 0
                else "CACHE_MISS_DIRECT_EXACT_COMPUTED"
            ),
        },
        "direct_exact_evaluation": {
            "method": "lottolab.application.geometry_class_probability.geometry_class_expectations",
            "status": "COMPUTED",
            "unique_portfolio_geometries": len(direct_exact_by_geometry),
            "maximum_class_composition_states": direct_exact_max_states,
            "writes_cache": False,
        },
        "deterministic_gain_decomposition": gain(fixed_exact_mean, fixed_rate),
        "random_control_gain_decomposition": gain(random_exact_mean, random_rate),
        "portfolio_exact_expectations": {
            "deterministic_mean_probability": (
                float(fixed_exact_mean) if fixed_exact_mean is not None else "UNKNOWN"
            ),
            "random_control_mean_probability": (
                float(random_exact_mean) if random_exact_mean is not None else "UNKNOWN"
            ),
        },
        "frozen_ticket_digest": frozen.get("frozen_ticket_digest"),
        "continuation": {
            "next_action": (
                "resume only from the next eligible selection-period cell after the frozen cap"
            ),
            "sample_cap_is_immutable": True,
        },
        "claim_limit": "The 66-period prefix does not establish full-period strategy advantage.",
    }
    return cast(dict[str, object], json.loads(json.dumps(result, sort_keys=True)))


def main() -> int:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    freeze_parser = subparsers.add_parser("freeze")
    freeze_parser.add_argument("--input", type=Path, required=True)
    freeze_parser.add_argument("--output", type=Path, required=True)
    freeze_parser.add_argument("--sample-upper-bound", required=True)
    freeze_parser.add_argument("--stage-visible-rows", type=int, required=True)
    freeze_parser.add_argument("--stage-warmup-rows", type=int, required=True)
    freeze_parser.add_argument("--exclude-target", action="append", default=[])
    freeze_parser.add_argument("--seed", default=DEFAULT_SEED)

    score_parser = subparsers.add_parser("score")
    score_parser.add_argument("--input", type=Path, required=True)
    score_parser.add_argument("--frozen", type=Path, required=True)
    score_parser.add_argument("--output", type=Path, required=True)
    score_parser.add_argument("--exact-cache", type=Path)
    score_parser.add_argument("--expected-selection-periods", type=int, default=1542)
    arguments = parser.parse_args()

    try:
        if arguments.command == "freeze":
            cap = int(arguments.sample_upper_bound)
            if cap > selection_upper_bound("BIG_LOTTO"):
                raise FixedTenCompletionError("sample cap exceeds the official selection boundary")
            bounded_rows = _load_json_lines(arguments.input)
            frozen = freeze_prefix_portfolios(
                bounded_rows,
                sample_upper_bound=arguments.sample_upper_bound,
                source_stage_visible_rows=arguments.stage_visible_rows,
                source_stage_warmup_rows=arguments.stage_warmup_rows,
                excluded_target_ids=tuple(arguments.exclude_target),
                seed=arguments.seed,
            )
            _write_json(arguments.output, frozen)
            print(
                json.dumps(
                    {
                        "experiment_id": frozen["experiment_id"],
                        "periods": len(cast(list[object], frozen["periods"])),
                        "sample_upper_bound": frozen["sample_upper_bound"],
                        "source_ticket_digest": frozen["source_ticket_digest"],
                        "frozen_ticket_digest": frozen["frozen_ticket_digest"],
                        "output": str(arguments.output),
                    },
                    sort_keys=True,
                )
            )
            return 0

        if arguments.expected_selection_periods <= 0:
            raise FixedTenCompletionError("expected selection period count must be positive")
        raw_frozen: object = json.loads(arguments.frozen.read_text(encoding="utf-8"))
        if not isinstance(raw_frozen, dict):
            raise FixedTenCompletionError("frozen portfolio file is not an object")
        report = _score_frozen(
            _load_json_lines(arguments.input),
            cast(dict[str, object], raw_frozen),
            exact_cache=arguments.exact_cache,
            expected_selection_periods=arguments.expected_selection_periods,
        )
        _write_json(arguments.output, report)
        print(
            json.dumps(
                {
                    "experiment_id": report["experiment_id"],
                    "evaluated_periods": report["evaluated_periods"],
                    "missing_periods_from_full_selection": report[
                        "missing_periods_from_full_selection"
                    ],
                    "exact_expectation_status": cast(
                        dict[str, object], report["exact_expectation_cache"]
                    )["status"],
                    "output": str(arguments.output),
                },
                sort_keys=True,
            )
        )
        return 0
    except (OSError, TypeError, ValueError, FixedTenCompletionError) as exc:
        print(f"F4K10 experiment failed closed: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
