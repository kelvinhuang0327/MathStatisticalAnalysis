import gc
import hashlib
import json
import sqlite3
import time
import tracemalloc
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import date, timedelta
from fractions import Fraction
from itertools import permutations
from math import comb
from pathlib import Path
from typing import cast

import pytest

from lottolab.application import replay_official_ranking as ranking
from lottolab.application.holdout.promotion import DrawReadMode
from lottolab.application.replay_official_ranking import (
    JsonObject,
    RankingPeriod,
    iid_period_probability,
    ranking_eligibility_summary,
    ranking_exclusion_reason,
    score_period,
    single_ticket_probability,
    summarize_periods,
)
from lottolab.domain.prize_evaluation import POWER_LOTTO_PRIZE_RULE_CONTRACT
from lottolab.infrastructure.persistence import (
    replay_backfill_lineage,
)
from lottolab.infrastructure.persistence import (
    replay_official_ranking_reads as ranking_reads,
)
from lottolab.infrastructure.persistence.replay_backfill_store import (
    SCHEMA_SQL,
    SQLiteBackfillStore,
)


def test_big_lotto_seventh_prize_and_no_prize():
    draw = (1, 2, 3, 4, 5, 6)
    assert score_period("BIG_LOTTO", ((1, 2, 7, 8, 9, 10),), draw, 7) is True
    assert score_period("BIG_LOTTO", ((1, 2, 8, 9, 10, 11),), draw, 7) is False
    assert score_period("BIG_LOTTO", ((1, 2, 7, 8, 9, 10),), draw) is None
    assert score_period("BIG_LOTTO", ((1, 2, 7, 8, 9, 10), (1, 1, 2, 3, 4, 5)), draw, 7) is None


def test_daily_539_lowest_prize_and_invalid_evidence():
    draw = (1, 2, 3, 4, 5)
    assert score_period("DAILY_539", ((1, 2, 6, 7, 8),), draw) is True
    assert score_period("DAILY_539", ((1, 6, 7, 8, 9),), draw) is False
    assert score_period("DAILY_539", ((1, 1, 6, 7, 8),), draw) is None


def test_exact_probability_and_replacement():
    p = single_ticket_probability("DAILY_539")
    assert p is not None
    assert p == Fraction(sum(comb(5, h) * comb(34, 5 - h) for h in range(2, 6)), comb(39, 5))
    assert iid_period_probability("DAILY_539", 3) == 1 - (1 - p) ** 3
    assert single_ticket_probability("BIG_LOTTO") == Fraction(
        sum(
            comb(6, h) * comb(42, 6 - h - s)
            for h in range(7)
            for s in range(2)
            if 0 <= 6 - h - s <= 42 and (h >= 3 or (h == 2 and s == 1))
        ),
        comb(49, 6),
    )
    assert (
        single_ticket_probability("BIG_LOTTO")
        == Fraction(432824, 13983816)
        == Fraction(7729, 249711)
    )
    assert iid_period_probability("BIG_LOTTO", 2) == Fraction(3800295197, 62355583521)
    assert single_ticket_probability("POWER_LOTTO") == Fraction(15490, 131461)
    assert iid_period_probability("POWER_LOTTO", 1) == Fraction(15490, 131461)
    assert score_period("POWER_LOTTO", (), (), None) is None
    with pytest.raises(ValueError):
        iid_period_probability("DAILY_539", 0)
    with pytest.raises(ValueError):
        iid_period_probability("DAILY_539", True)


def test_ticket_evidence_digest_interning_reuses_values_and_caps_entries():
    cache: dict[bytes, bytes] = {}
    intern_name = "_intern_ticket_evidence_digest"
    max_entries_name = "_MAX_INTERNED_TICKET_EVIDENCE_DIGESTS"
    intern = cast(
        Callable[[bytes, dict[bytes, bytes]], bytes],
        getattr(ranking, intern_name),
    )
    max_entries = cast(int, getattr(ranking, max_entries_name))
    first = hashlib.sha256(b"first-ticket-evidence").digest()
    first_interned = intern(first, cache)
    repeated = bytes(bytearray(first))
    repeated_interned = intern(repeated, cache)
    assert repeated_interned == first
    assert repeated_interned is first_interned

    for value in range(max_entries):
        digest = hashlib.sha256(f"unique-{value}".encode("ascii")).digest()
        assert intern(digest, cache) == digest
    assert len(cache) == max_entries

    overflow = bytes(bytearray(hashlib.sha256(b"overflow").digest()))
    before = len(cache)
    assert intern(overflow, cache) == overflow
    assert len(cache) == before


def test_strategy_representatives_compare_compact_outcomes_without_expansion():
    rows: list[JsonObject] = [
        {
            "rank": 1,
            "strategy_id": "s",
            "strategy_version": "v1",
            "execution_version": "e1",
            "ticket_count": 2,
            "run_id": "larger",
            "dataset_identity": "d1",
        },
        {
            "rank": 2,
            "strategy_id": "s",
            "strategy_version": "v1",
            "execution_version": "e1",
            "ticket_count": 2,
            "run_id": "smaller",
            "dataset_identity": "d2",
        },
        {
            "rank": 3,
            "strategy_id": "s",
            "strategy_version": "v1",
            "execution_version": "e1",
            "ticket_count": 2,
            "run_id": "conflict",
            "dataset_identity": "d3",
        },
    ]
    compact: dict[int, tuple[tuple[str, ...], bytes]] = {
        id(rows[0]): (("01", "02"), bytes((0, 1))),
        id(rows[1]): (("01",), bytes((0,))),
        id(rows[2]): (("02", "03"), bytes((0, 1))),
    }
    ranking.annotate_strategy_representatives(rows, compact)
    assert rows[0]["run_outcome_conflict"] is True
    assert rows[1]["run_outcome_conflict"] is False
    assert rows[1]["represented_by_run_id"] is None
    assert rows[2]["run_outcome_conflict"] is True


def test_strategy_representatives_keep_legacy_mapping_evidence():
    rows: list[JsonObject] = [
        {
            "rank": 1,
            "strategy_id": "s",
            "strategy_version": "v1",
            "execution_version": "e1",
            "ticket_count": 2,
            "run_id": "larger",
            "dataset_identity": "d1",
        },
        {
            "rank": 2,
            "strategy_id": "s",
            "strategy_version": "v1",
            "execution_version": "e1",
            "ticket_count": 2,
            "run_id": "smaller",
            "dataset_identity": "d2",
        },
        {
            "rank": 3,
            "strategy_id": "s",
            "strategy_version": "v1",
            "execution_version": "e1",
            "ticket_count": 2,
            "run_id": "conflict",
            "dataset_identity": "d3",
        },
    ]
    evidence = {
        id(rows[0]): {"01": False, "02": True},
        id(rows[1]): {"01": False},
        id(rows[2]): {"02": False, "03": True},
    }
    ranking.annotate_strategy_representatives(rows, evidence)
    assert rows[0]["run_outcome_conflict"] is True
    assert rows[1]["run_outcome_conflict"] is False
    assert rows[1]["represented_by_run_id"] is None
    assert rows[2]["run_outcome_conflict"] is True


def test_compact_outcome_draw_ids_must_be_sorted():
    rows: list[JsonObject] = [
        {
            "rank": 1,
            "strategy_id": "s",
            "strategy_version": "v1",
            "execution_version": "e1",
            "ticket_count": 2,
            "run_id": "unsorted",
            "dataset_identity": "d1",
        },
        {
            "rank": 2,
            "strategy_id": "s",
            "strategy_version": "v1",
            "execution_version": "e1",
            "ticket_count": 2,
            "run_id": "other",
            "dataset_identity": "d2",
        },
    ]
    with pytest.raises(ValueError, match="must be sorted"):
        ranking.annotate_strategy_representatives(
            rows,
            {
                id(rows[0]): (("02", "01"), bytes((1, 0))),
                id(rows[1]): {"01": False},
            },
        )


def test_window_summary_preserves_incomplete_counts_and_suppresses_partial_rates():
    periods = [
        RankingPeriod(f"{i:03}", f"2026-01-{i:03}", "EVALUATED", i % 2 == 0, 2)
        for i in range(1, 52)
    ]
    periods[1] = RankingPeriod("002", "2026-01-002", "UNKNOWN")
    periods[2] = RankingPeriod("003", "2026-01-003", "MISSING")
    result = summarize_periods("DAILY_539", list(reversed(periods)), "RECENT_50")
    assert result["target_ids"][0] == "002"
    assert (result["evaluated"], result["unknown"], result["missing"]) == (48, 1, 1)
    assert result["successes"] == 24
    assert 0 <= result["successes"] <= result["evaluated"]
    assert (result["rate"], result["baseline"], result["delta"]) == (None, None, None)


def test_full_window_excludes_only_a_leading_warmup_from_all_rate_denominators():
    warmup = [
        RankingPeriod(f"{i:04}", "2026-01-01", "NOT_ELIGIBLE", ticket_count=None)
        for i in range(1, 31)
    ]
    evaluated = [
        RankingPeriod(
            f"{i + 31:04}",
            "2026-01-01",
            "EVALUATED",
            i % 10 == 0,
            1,
        )
        for i in range(1_803)
    ]

    result = summarize_periods("DAILY_539", [*warmup, *evaluated], "FULL")

    successes = sum(period.success is True for period in evaluated)
    assert (result["warmup_excluded_count"], result["not_eligible_count"]) == (30, 0)
    assert (result["successes"], result["evaluated"], result["rate"]) == (
        successes,
        1_803,
        Fraction(successes, 1_803),
    )
    assert result["baseline"] == single_ticket_probability("DAILY_539")
    assert result["exact_expectation"] is None


def test_exact_and_predictive_statistics_use_only_evaluated_periods():
    result = summarize_periods(
        "DAILY_539",
        [
            RankingPeriod("1", "2026-01-01", "NOT_ELIGIBLE"),
            RankingPeriod(
                "2", "2026-01-02", "EVALUATED", True, 1, exact_expectation=Fraction(1, 4)
            ),
            RankingPeriod(
                "3", "2026-01-03", "EVALUATED", False, 1, exact_expectation=Fraction(3, 4)
            ),
        ],
        "FULL",
    )

    assert (result["warmup_excluded_count"], result["evaluated"], result["successes"]) == (1, 2, 1)
    assert result["rate"] == Fraction(1, 2)
    assert result["baseline"] == single_ticket_probability("DAILY_539")
    assert result["exact_expectation"] == Fraction(1, 2)
    assert result["structural_gain"] == Fraction(1, 2) - result["baseline"]
    assert result["predictive_gain"] == 0


def test_not_eligible_after_evaluation_remains_incomplete():
    result = summarize_periods(
        "DAILY_539",
        [
            RankingPeriod("1", "2026-01-01", "EVALUATED", True, 1),
            RankingPeriod("2", "2026-01-02", "NOT_ELIGIBLE"),
            RankingPeriod("3", "2026-01-03", "EVALUATED", False, 1),
        ],
        "FULL",
    )

    assert (result["warmup_excluded_count"], result["not_eligible_count"]) == (0, 1)
    assert (result["evaluated"], result["rate"], result["baseline"]) == (2, None, None)


def test_warmup_does_not_make_a_window_complete_when_an_evaluated_target_is_missing():
    result = summarize_periods(
        "DAILY_539",
        [
            RankingPeriod("1", "2026-01-01", "NOT_ELIGIBLE"),
            RankingPeriod("2", "2026-01-02", "NOT_ELIGIBLE"),
            RankingPeriod("3", "2026-01-03", "EVALUATED", True, 1),
            RankingPeriod("4", "2026-01-04", "MISSING"),
        ],
        "FULL",
    )

    assert (result["warmup_excluded_count"], result["evaluated"], result["missing"]) == (2, 1, 1)
    assert (result["rate"], result["baseline"], result["exact_expectation"]) == (None, None, None)


@pytest.mark.parametrize("window", ["RECENT_750", "RECENT_300", "RECENT_50"])
def test_recent_window_is_unchanged_when_it_does_not_include_the_warmup(window: str):
    warmup = [
        RankingPeriod(f"{i:04}", "2026-01-01", "NOT_ELIGIBLE") for i in range(1, 11)
    ]
    evaluated = [
        RankingPeriod(f"{i + 10:04}", "2026-01-01", "EVALUATED", i % 2 == 0, 1)
        for i in range(1, 751)
    ]

    with_warmup = summarize_periods("DAILY_539", [*warmup, *evaluated], window)
    without_warmup = summarize_periods("DAILY_539", evaluated, window)

    assert with_warmup["warmup_excluded_count"] == 0
    assert with_warmup == without_warmup


def test_no_not_eligible_periods_preserve_the_existing_summary_golden():
    expected_baseline = single_ticket_probability("DAILY_539")
    assert expected_baseline is not None
    result = summarize_periods(
        "DAILY_539",
        [
            RankingPeriod("1", "2026-01-01", "EVALUATED", True, 1),
            RankingPeriod("2", "2026-01-02", "EVALUATED", False, 1),
        ],
        "FULL",
    )

    assert result == {
        "target_ids": ["1", "2"],
        "start_date": "2026-01-01",
        "end_date": "2026-01-02",
        "successes": 1,
        "evaluated": 2,
        "missing": 0,
        "unknown": 0,
        "failed_count": 0,
        "not_eligible_count": 0,
        "warmup_excluded_count": 0,
        "status_reasons": [],
        "rate": Fraction(1, 2),
        "baseline": expected_baseline,
        "delta": Fraction(1, 2) - expected_baseline,
        "exact_expectation": None,
        "structural_gain": None,
        "predictive_gain": None,
        "predictive_gain_reliability": None,
    }


def test_no_not_eligible_aggregate_matches_the_prechange_row_golden():
    target = {
        "run_id": "r",
        "target_draw_id": "1",
        "target_draw_date": "2026-01-01",
        "main": "[1,2,3,4,5]",
        "special": "[]",
    }
    cell = {
        "run_id": "r",
        "target_draw_id": "1",
        "target_draw_date": "2026-01-01",
        "strategy_id": "daily",
        "strategy_version": "v",
        "execution_version": "e",
        "dataset_identity": "d",
        "execution_status": "COMPLETE",
        "ticket_count": 1,
        "ticket_evidence_valid": True,
        "source_history_provenance_status": "VERIFIED",
        "tickets": [(1, "[1,2,6,7,8]", "[]")],
    }
    expected_before_change = json.loads(
        """{"baseline":0.11397342976290345,"conflicting_target_evidence":0,"dataset_identity":"d","delta":0.8860265702370965,"end_date":"2026-01-01","evaluated":1,"exact_expectation":0.11397342976290345,"execution_version":"e","failed_count":0,"merged_into":null,"minimum_detectable_gain":0.7901494721287147,"missing":0,"missing_target_evidence":0,"not_eligible_count":0,"original_evaluated":null,"original_rate":null,"predictive_gain":0.8860265702370965,"predictive_gain_ci_high":0.8860265702370965,"predictive_gain_ci_low":-0.08897342976290348,"predictive_gain_p_holm":0.11397342976290345,"predictive_gain_p_value":0.11397342976290345,"predictive_gain_shrunk":0.7720531404741932,"rank":1,"ranking_exclusion_reason":null,"rate":1.0,"registered":false,"run_id":"r","scope_status":"MANIFEST","start_date":"2026-01-01","strategy_id":"daily","strategy_name":"daily","strategy_version":"v","structural_gain":0.0,"structural_parent_id":null,"structural_variant_id":null,"successes":1,"target_ids":["1"],"ticket_count":1,"unknown":0,"unknown_reason":null,"zero_predictive_gain":false}"""
    )

    row = ranking.aggregate_ranking("DAILY_539", "FULL", [target], [cell], {})[0]

    json_safe_row = json.loads(json.dumps(row))
    assert json_safe_row.pop("warmup_excluded_count") == 0
    assert json_safe_row["ticket_sequence_fingerprint"] == (
        "eff89860edd475777385e379ee2c4de6d765bdf3366559e2a8dac0fb7ee124ae"
    )
    assert json_safe_row["same_tickets_as"] is None
    assert json_safe_row.pop("represented_by_run_id") is None
    assert json_safe_row.pop("run_outcome_conflict") is False
    json_safe_row.pop("ticket_sequence_fingerprint")
    comparison = {key: json_safe_row.pop(key) for key in ranking.COMPARISON_FIELDS}
    assert comparison == {
        **dict.fromkeys(ranking.COMPARISON_FIELDS),
        "comparison_group_size": 1,
        "comparison_note": "SINGLE_ROW_GROUP",
    }
    assert json_safe_row == expected_before_change


def test_ticket_sequence_fingerprint_stays_sorted_when_cells_arrive_reversed():
    targets = [
        {
            "run_id": "r",
            "target_draw_id": "2",
            "target_draw_date": "2026-01-02",
            "main": "[6,7,8,9,10]",
            "special": "[]",
        },
        {
            "run_id": "r",
            "target_draw_id": "1",
            "target_draw_date": "2026-01-01",
            "main": "[1,2,3,4,5]",
            "special": "[]",
        },
    ]
    cells = [
        {
            "run_id": "r",
            "target_draw_id": "2",
            "target_draw_date": "2026-01-02",
            "strategy_id": "daily",
            "strategy_version": "v",
            "execution_version": "e",
            "dataset_identity": "d",
            "execution_status": "COMPLETE",
            "ticket_count": 1,
            "ticket_evidence_valid": True,
            "source_history_provenance_status": "VERIFIED",
            "tickets": [(1, "[1,2,3,4,5]", "[]")],
        },
        {
            "run_id": "r",
            "target_draw_id": "1",
            "target_draw_date": "2026-01-01",
            "strategy_id": "daily",
            "strategy_version": "v",
            "execution_version": "e",
            "dataset_identity": "d",
            "execution_status": "COMPLETE",
            "ticket_count": 1,
            "ticket_evidence_valid": True,
            "source_history_provenance_status": "VERIFIED",
            "tickets": [(1, "[1,2,6,7,8]", "[]")],
        },
    ]

    row = ranking.aggregate_ranking("DAILY_539", "FULL", targets, cells, {})[0]
    reversed_row = ranking.aggregate_ranking(
        "DAILY_539", "FULL", list(reversed(targets)), list(reversed(cells)), {}
    )[0]

    assert row["ticket_sequence_fingerprint"] == (
        "e4169b5c5f8bba05952b76145011c5e1958b335d8eef6653fdf71bbc85967f61"
    )
    assert row["ticket_sequence_fingerprint"] == reversed_row["ticket_sequence_fingerprint"]


def test_summary_rejects_mixed_tickets_duplicates_and_unknown_scoring():
    first = RankingPeriod("1", "2026-01-01", "EVALUATED", True, 1)
    with pytest.raises(ValueError, match="ticket counts"):
        summarize_periods(
            "BIG_LOTTO", [first, RankingPeriod("2", "2026-01-02", "EVALUATED", False, 2)], "FULL"
        )
    with pytest.raises(ValueError, match="duplicate"):
        summarize_periods("BIG_LOTTO", [first, first], "FULL")
    power = summarize_periods("POWER_LOTTO", [first], "FULL")
    assert (power["successes"], power["evaluated"], power["rate"]) == (1, 1, 1.0)
    assert power["baseline"] == Fraction(15490, 131461)
    unknown = summarize_periods(
        "POWER_LOTTO", [RankingPeriod("1", "2026-01-01", "UNKNOWN")], "FULL"
    )
    assert (unknown["unknown"], unknown["rate"], unknown["baseline"], unknown["delta"]) == (
        1,
        None,
        None,
        None,
    )


def test_default_ranking_eligibility_counts_versions_and_exclusion_reasons():
    rows: list[JsonObject] = [
        {"strategy_id": "ranked", "strategy_version": "v1", "scope_status": "MANIFEST", "rank": 1},
        {
            "strategy_id": "unlinked",
            "strategy_version": "v1",
            "scope_status": "UNLINKED",
            "rank": None,
        },
        {
            "strategy_id": "cutoff",
            "strategy_version": "v1",
            "scope_status": "WINDOW_UNDETERMINED",
            "rank": None,
        },
        {
            "strategy_id": "source",
            "strategy_version": "v1",
            "scope_status": "MANIFEST",
            "target_ids": ["115000001"],
            "start_date": "2026-01-01",
            "end_date": "2026-01-01",
            "unknown_reason": "RANK_QUALIFICATION_SOURCE_HISTORY_PROVENANCE_UNKNOWN",
            "rank": None,
        },
        {
            "strategy_id": "same-version",
            "strategy_version": "v1",
            "scope_status": "UNLINKED",
            "rank": None,
        },
        {
            "strategy_id": "same-version",
            "strategy_version": "v1",
            "scope_status": "MANIFEST",
            "rank": 2,
        },
    ]
    assert ranking_exclusion_reason(rows[1]) == "NO_MANIFEST"
    assert ranking_exclusion_reason(rows[2]) == "CUTOFF_UNKNOWN"
    assert ranking_exclusion_reason(rows[3]) == "SOURCE_UNKNOWN"
    assert ranking_exclusion_reason(
        {
            "strategy_id": "legacy-lineage",
            "strategy_version": "v1",
            "scope_status": "MANIFEST",
            "target_ids": ["115000001"],
            "start_date": "2026-01-01",
            "end_date": "2026-01-01",
            "unknown_reason": "execution lineage withheld: NO_EXPLICIT_LINEAGE",
            "rank": None,
        }
    ) == "SOURCE_UNKNOWN"
    assert ranking_eligibility_summary(rows) == {
        "strategy_versions": 5,
        "included": 2,
        "excluded": 3,
        "excluded_by_reason": {
            "NO_MANIFEST": 1,
            "CUTOFF_UNKNOWN": 1,
            "SOURCE_UNKNOWN": 1,
            "CONFIRMED_FUTURE_PARAMETERS": 0,
        },
    }
def test_big_lotto_general_prize_counts_as_success():
    assert score_period("BIG_LOTTO", ((1, 2, 3, 8, 9, 10),), (1, 2, 3, 4, 5, 6), 7) is True


def test_big_lotto_two_main_hits_without_the_special_is_a_failure():
    assert score_period("BIG_LOTTO", ((1, 2, 8, 9, 10, 11),), (1, 2, 3, 4, 5, 6), 7) is False


@pytest.mark.parametrize(
    ("zone1_hits", "zone2_hit"),
    [(tier.zone1_hits, tier.zone2_hit) for tier in POWER_LOTTO_PRIZE_RULE_CONTRACT.tiers],
)
def test_power_lotto_each_official_prize_counts_as_success(
    zone1_hits: int, zone2_hit: bool
) -> None:
    draw: tuple[int, ...] = (1, 2, 3, 4, 5, 6)
    ticket = (*draw[:zone1_hits], *range(7, 7 + (6 - zone1_hits)))
    ticket_special = 7 if zone2_hit else 8
    assert (
        score_period("POWER_LOTTO", (ticket,), draw, 7, (ticket_special,)) is True
    )


@pytest.mark.parametrize(
    ("zone1_hits", "zone2_hit"), [(0, True), (0, False), (1, False), (2, False)]
)
def test_power_lotto_non_prize_signatures_are_failures(
    zone1_hits: int, zone2_hit: bool
) -> None:
    draw: tuple[int, ...] = (1, 2, 3, 4, 5, 6)
    ticket = (*draw[:zone1_hits], *range(7, 7 + (6 - zone1_hits)))
    ticket_special = 7 if zone2_hit else 8
    assert (
        score_period("POWER_LOTTO", (ticket,), draw, 7, (ticket_special,)) is False
    )


def test_power_lotto_multiple_tickets_use_each_ticket_second_zone_number():
    draw = (1, 2, 3, 4, 5, 6)
    one_main_hit = (*draw[:1], *range(7, 12))
    two_main_hits = (*draw[:2], *range(7, 11))
    assert score_period(
        "POWER_LOTTO", (two_main_hits, one_main_hit), draw, 7, (8, 7)
    ) is True
    assert score_period(
        "POWER_LOTTO", (one_main_hit, two_main_hits), draw, 7, (8, 8)
    ) is False


@pytest.mark.parametrize(
    ("tickets", "winning_main", "winning_special", "ticket_specials"),
    [
        (((1, 2, 3, 4, 5, 6),), (1, 2, 3, 4, 5, 6), 7, None),
        (((1, 2, 3, 4, 5, 6),), (1, 2, 3, 4, 5, 6), 7, (9,)),
        (((1, 2, 3, 4, 5, 6),), (1, 2, 3, 4, 5, 6), None, (7,)),
        (((1, 2, 3, 4, 5),), (1, 2, 3, 4, 5, 6), 7, (7,)),
        (((1, 1, 2, 3, 4, 5),), (1, 2, 3, 4, 5, 6), 7, (7,)),
        (((1, 2, 3, 4, 5, 39),), (1, 2, 3, 4, 5, 6), 7, (7,)),
        (((1, 2, 3, 4, 5, 6),), (1, 2, 3, 4, 5), 7, (7,)),
        (((1, 2, 3, 4, 5, 6),), (1, 1, 2, 3, 4, 5), 7, (7,)),
        (((1, 2, 3, 4, 5, 6),), (1, 2, 3, 4, 5, 39), 7, (7,)),
        (((1, 2, 3, 4, 5, 6),), (1, 2, 3, 4, 5, 6), 9, (7,)),
    ],
)
def test_power_lotto_invalid_zone_evidence_stays_unknown(
    tickets: tuple[tuple[int, ...], ...],
    winning_main: tuple[int, ...],
    winning_special: int | None,
    ticket_specials: tuple[int, ...] | None,
) -> None:
    assert (
        score_period(
            "POWER_LOTTO", tickets, winning_main, winning_special, ticket_specials
        )
        is None
    )


def test_aggregate_requires_complete_saved_evidence_and_valid_power_specials():
    import json

    from lottolab.application.replay_official_ranking import aggregate_ranking

    target = {
        "run_id": "r",
        "target_draw_id": "1",
        "target_draw_date": "2026-01-01",
        "main": "[1,2,3,4,5,6]",
        "special": "[7]",
    }
    payload = {
        "expected_native_ticket_count": 1,
        "predicted_tickets": [
            {"ticket_position": 1, "main_numbers": [1, 2, 3, 8, 9, 10], "special_number": None}
        ],
        "winning_numbers": {"main_numbers": [1, 2, 3, 4, 5, 6], "special_number": 7},
    }
    cell = {
        "run_id": "r",
        "target_draw_id": "1",
        "target_draw_date": "2026-01-01",
        "strategy_id": "s",
        "strategy_version": "v",
        "execution_version": "e",
        "dataset_identity": "d",
        "execution_status": "COMPLETE",
        "expected_ticket_count": 1,
        "ticket_evidence_valid": True,
        "source_history_provenance_status": "VERIFIED",
        "payload_json": json.dumps(payload),
        "tickets": [(1, "[1,2,3,8,9,10]", "[]")],
    }
    row = aggregate_ranking("BIG_LOTTO", "FULL", [target], [cell], {})[0]
    # Three main numbers without the special is 普獎, which counts as a win.
    assert (row["successes"], row["evaluated"], row["rank"], row["registered"], row["rate"]) == (
        1,
        1,
        1,
        False,
        1.0,
    )
    row = aggregate_ranking("BIG_LOTTO", "FULL", [target], [{**cell, "tickets": []}], {})[0]
    assert (row["unknown"], row["rate"], row["rank"]) == (1, None, None)
    power_payload = {
        **payload,
        "predicted_tickets": [
            {"ticket_position": 1, "main_numbers": [1, 2, 8, 9, 10, 11], "special_number": 7}
        ],
    }
    power_cell = {
        **cell,
        "payload_json": json.dumps(power_payload),
        "tickets": [(1, "[1,2,8,9,10,11]", "[7]")],
    }
    row = aggregate_ranking("POWER_LOTTO", "FULL", [target], [power_cell], {})[0]
    assert (row["successes"], row["evaluated"], row["rank"], row["rate"]) == (1, 1, 1, 1.0)
    assert row["baseline"] == float(Fraction(15490, 131461))
    assert (row["exact_expectation"], row["structural_gain"], row["predictive_gain"]) == (
        float(Fraction(15490, 131461)),
        0.0,
        float(1 - Fraction(15490, 131461)),
    )
    missing_power_zone2 = {
        **power_cell,
        "tickets": [(1, "[1,2,8,9,10,11]", "[]")],
    }
    row = aggregate_ranking("POWER_LOTTO", "FULL", [target], [missing_power_zone2], {})[0]
    assert (row["unknown"], row["rate"], row["baseline"], row["delta"], row["rank"]) == (
        1,
        None,
        None,
        None,
        None,
    )
    assert (row["exact_expectation"], row["structural_gain"], row["predictive_gain"]) == (
        None,
        None,
        None,
    )


def test_aggregate_separates_other_ticket_counts_and_execution_cohorts():
    import json

    from lottolab.application.replay_official_ranking import aggregate_ranking

    targets = [
        {
            "run_id": "r",
            "target_draw_id": str(i),
            "target_draw_date": f"2026-01-0{i}",
            "main": "[1,2,3,4,5,6]",
            "special": "[7]",
        }
        for i in (1, 2, 3)
    ]

    def cell(strategy: str, execution: str, draw: int, count: int) -> dict[str, object]:
        tickets = [
            {"ticket_position": i, "main_numbers": [1, 2, 3, 8, 9, 10], "special_number": None}
            for i in range(1, count + 1)
        ]
        payload = {
            "expected_native_ticket_count": count,
            "predicted_tickets": tickets,
            "winning_numbers": {"main_numbers": [1, 2, 3, 4, 5, 6], "special_number": 7},
        }
        return {
            "run_id": "r",
            "target_draw_id": str(draw),
            "target_draw_date": f"2026-01-0{draw}",
            "strategy_id": strategy,
            "strategy_version": "v",
            "execution_version": execution,
            "dataset_identity": "d",
            "execution_status": "COMPLETE",
            "expected_ticket_count": count,
            "ticket_evidence_valid": True,
            "source_history_provenance_status": "VERIFIED",
            "payload_json": json.dumps(payload),
            "tickets": [(i, "[1,2,3,8,9,10]", "[]") for i in range(1, count + 1)],
        }

    mixed = aggregate_ranking(
        "BIG_LOTTO", "FULL", targets, [cell("s", "e", 1, 1), cell("s", "e", 2, 2)], {}
    )
    one = next(row for row in mixed if row["ticket_count"] == 1)
    two = next(row for row in mixed if row["ticket_count"] == 2)
    assert (one["target_ids"], one["evaluated"], one["missing"]) == (["1", "2", "3"], 1, 2)
    assert (two["target_ids"], two["evaluated"], two["missing"]) == (["1", "2", "3"], 1, 2)
    ranked = aggregate_ranking(
        "BIG_LOTTO",
        "FULL",
        targets[:1],
        [cell("s1", "e1", 1, 1), cell("s2", "e1", 1, 1), cell("s3", "e2", 1, 1)],
        {},
    )
    assert {row["strategy_id"]: row["rank"] for row in ranked} == {"s1": 1, "s2": 2, "s3": 1}


def test_aggregate_merges_leading_countless_warmup_into_the_only_ticket_count_group():
    from lottolab.application.replay_official_ranking import aggregate_ranking

    targets = [
        {
            "run_id": "r",
            "target_draw_id": str(i),
            "target_draw_date": f"2026-01-0{i}",
            "main": "[1,2,3,4,5,6]",
            "special": "[7]",
        }
        for i in range(1, 5)
    ]
    common = {
        "run_id": "r",
        "strategy_id": "s",
        "strategy_version": "v",
        "execution_version": "e",
        "dataset_identity": "d",
        "source_history_provenance_status": "VERIFIED",
    }
    warmup_cells: list[JsonObject] = [
        {
            **common,
            "target_draw_id": str(i),
            "target_draw_date": f"2026-01-0{i}",
            "execution_status": "NOT_ELIGIBLE",
            "ticket_count": None,
            "ticket_evidence_valid": False,
            "tickets": [],
        }
        for i in range(1, 3)
    ]
    evaluated_cells: list[JsonObject] = [
        {
            **common,
            "target_draw_id": str(i),
            "target_draw_date": f"2026-01-0{i}",
            "execution_status": "COMPLETE",
            "ticket_count": 1,
            "ticket_evidence_valid": True,
            "tickets": [
                (1, "[1,2,3,8,9,10]", "[]")
                if i == 3
                else (1, "[20,21,22,23,24,25]", "[]")
            ],
        }
        for i in range(3, 5)
    ]

    rows = aggregate_ranking("BIG_LOTTO", "FULL", targets, [*warmup_cells, *evaluated_cells], {})

    assert len(rows) == 1
    row = rows[0]
    assert (row["ticket_count"], row["successes"], row["evaluated"], row["rank"]) == (1, 1, 2, 1)
    assert (row["warmup_excluded_count"], row["not_eligible_count"], row["missing"]) == (2, 0, 0)
    assert row["rate"] == 0.5
    assert row["unknown_reason"] is None


def test_aggregate_keeps_countless_periods_when_multiple_ticket_counts_exist():
    from lottolab.application.replay_official_ranking import aggregate_ranking

    targets = [
        {
            "run_id": "r",
            "target_draw_id": str(i),
            "target_draw_date": f"2026-01-0{i}",
            "main": "[1,2,3,4,5,6]",
            "special": "[7]",
        }
        for i in range(1, 4)
    ]
    common = {
        "run_id": "r",
        "strategy_id": "s",
        "strategy_version": "v",
        "execution_version": "e",
        "dataset_identity": "d",
        "source_history_provenance_status": "VERIFIED",
    }
    cells: list[JsonObject] = [
        {
            **common,
            "target_draw_id": "1",
            "target_draw_date": "2026-01-01",
            "execution_status": "NOT_ELIGIBLE",
            "ticket_count": None,
            "ticket_evidence_valid": False,
            "tickets": [],
        },
        *[
            {
                **common,
                "target_draw_id": str(ticket_count + 1),
                "target_draw_date": f"2026-01-0{ticket_count + 1}",
                "execution_status": "COMPLETE",
                "ticket_count": ticket_count,
                "ticket_evidence_valid": True,
                "tickets": [
                    (index, "[1,2,3,8,9,10]", "[]")
                    for index in range(1, ticket_count + 1)
                ],
            }
            for ticket_count in (1, 2)
        ],
    ]

    rows = aggregate_ranking("BIG_LOTTO", "FULL", targets, cells, {})

    assert {row["ticket_count"] for row in rows} == {None, 1, 2}
    uncounted = next(row for row in rows if row["ticket_count"] is None)
    assert (uncounted["warmup_excluded_count"], uncounted["not_eligible_count"]) == (0, 1)
    assert "NOT_ELIGIBLE cells: 1" in uncounted["unknown_reason"]


def test_aggregate_ranks_rows_only_with_the_same_evaluated_target_set():
    from lottolab.application.replay_official_ranking import aggregate_ranking

    targets = [
        {
            "run_id": "r",
            "target_draw_id": str(i),
            "target_draw_date": f"2026-01-0{i}",
            "main": "[1,2,3,4,5,6]",
            "special": "[7]",
        }
        for i in range(1, 6)
    ]
    cells: list[JsonObject] = []
    for strategy, warmup_count in (("a", 1), ("b", 2)):
        for i in range(1, 6):
            warmup = i <= warmup_count
            cells.append(
                {
                    "run_id": "r",
                    "target_draw_id": str(i),
                    "target_draw_date": f"2026-01-0{i}",
                    "strategy_id": strategy,
                    "strategy_version": "v",
                    "execution_version": "e",
                    "dataset_identity": "d",
                    "execution_status": "NOT_ELIGIBLE" if warmup else "COMPLETE",
                    "ticket_count": None if warmup else 1,
                    "ticket_evidence_valid": not warmup,
                    "source_history_provenance_status": "VERIFIED",
                    "tickets": [] if warmup else [(1, "[1,2,3,8,9,10]", "[]")],
                }
            )

    rows = aggregate_ranking("BIG_LOTTO", "FULL", targets, cells, {})

    by_strategy = {row["strategy_id"]: row for row in rows}
    assert (by_strategy["a"]["warmup_excluded_count"], by_strategy["a"]["evaluated"]) == (1, 4)
    assert (by_strategy["b"]["warmup_excluded_count"], by_strategy["b"]["evaluated"]) == (2, 3)
    assert (by_strategy["a"]["rank"], by_strategy["b"]["rank"]) == (1, 1)


def test_numeric_draw_tiebreak_at_recent_window_boundary():
    tied = [RankingPeriod(i, "2024-01-01", "EVALUATED", i == "31", 1) for i in ("9", "10", "31")]
    later = [
        RankingPeriod(str(100 + i), f"2024-02-{i:02}", "EVALUATED", False, 1) for i in range(1, 50)
    ]
    result = summarize_periods("BIG_LOTTO", list(reversed(tied + later)), "RECENT_50")
    assert [i for i in result["target_ids"] if i in ("9", "10", "31")] == ["31"]
    assert (result["successes"], result["evaluated"]) == (1, 50)


def test_draw_order_dates_leading_zero_and_non_ascii_or_nonnumeric():
    ids = ["x", "10", "09", "9", "31", "\uff19", "A"]
    periods = [RankingPeriod(i, "2024-01-01", "UNKNOWN") for i in ids]
    periods += [RankingPeriod("0", "2024-01-02", "UNKNOWN")]
    result = summarize_periods("BIG_LOTTO", periods, "FULL")
    assert result["target_ids"] == ["09", "9", "10", "31", "A", "x", "\uff19", "0"]


def _ranking_cell(
    strategy_id: str,
    ticket_main: tuple[int, ...] | None,
) -> dict[str, object]:
    tickets = [] if ticket_main is None else [(1, json.dumps(ticket_main), "[]")]
    return {
        "run_id": "r",
        "target_draw_id": "103000081",
        "target_draw_date": "2026-01-01",
        "strategy_id": strategy_id,
        "strategy_version": "v1",
        "execution_version": "e1",
        "dataset_identity": "d1",
        "execution_status": "COMPLETE",
        "ticket_count": 1,
        "ticket_evidence_valid": ticket_main is not None,
        "source_history_provenance_status": "VERIFIED",
        "tickets": tickets,
    }


def test_aggregate_ranking_orders_float_collision_by_exact_rate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evaluated = 18_014_398_509_481_984
    synthetic_summaries = iter(
        (
            ("a-low", 9_007_199_254_740_992),
            ("z-high", 9_007_199_254_740_993),
        )
    )

    def synthetic_summary(
        _lottery_type: str,
        _periods: list[RankingPeriod],
        _window: str,
    ) -> JsonObject:
        _strategy_id, successes = next(synthetic_summaries)
        rate = Fraction(successes, evaluated)
        return {
            "target_ids": ["1"],
            "start_date": "2026-01-01",
            "end_date": "2026-01-01",
            "successes": successes,
            "evaluated": evaluated,
            "missing": 0,
            "unknown": 0,
            "rate": rate,
            "baseline": Fraction(1, 4),
            "delta": rate - Fraction(1, 4),
        }

    monkeypatch.setattr(ranking, "summarize_periods", synthetic_summary)
    rows = ranking.aggregate_ranking(
        "BIG_LOTTO",
        "FULL",
        [],
        [_ranking_cell("a-low", None), _ranking_cell("z-high", None)],
        {},
    )

    low = next(row for row in rows if row["strategy_id"] == "a-low")
    high = next(row for row in rows if row["strategy_id"] == "z-high")
    assert Fraction(low["successes"], low["evaluated"]) == Fraction(1, 2)
    assert Fraction(high["successes"], high["evaluated"]) > Fraction(1, 2)
    assert low["rate"] == high["rate"] == 0.5
    assert (high["rank"], low["rank"]) == (1, 2)
    assert json.loads(json.dumps(rows))[0]["rate"] == 0.5


def test_aggregate_ranking_uses_exact_rate_then_strategy_id_for_real_cohort():
    from lottolab.application.replay_official_ranking import aggregate_ranking

    targets = [
        {
            "run_id": "r",
            "target_draw_id": "103000081",
            "target_draw_date": "2026-01-01",
            "main": "[1,2,3,4,5,6]",
            "special": "[7]",
        }
    ]
    rows = aggregate_ranking(
        "BIG_LOTTO",
        "FULL",
        targets,
        [
            _ranking_cell("a-low", (1, 2, 8, 9, 10, 11)),
            _ranking_cell("z-high", (1, 2, 7, 8, 9, 10)),
            _ranking_cell("m-high", (1, 2, 7, 8, 9, 10)),
        ],
        {},
    )

    ranked = sorted(rows, key=lambda row: row["rank"])
    assert [(row["strategy_id"], row["rank"]) for row in ranked] == [
        ("m-high", 1),
        ("z-high", 2),
        ("a-low", 3),
    ]
    assert [(row["successes"], row["evaluated"], row["rate"]) for row in ranked] == [
        (1, 1, 1.0),
        (1, 1, 1.0),
        (0, 1, 0.0),
    ]
    assert json.loads(json.dumps(rows))


@pytest.mark.parametrize(
    ("ticket", "won"),
    [
        ((1, 2, 3, 8, 9, 10), True),  # 普獎
        ((1, 2, 7, 8, 9, 10), True),  # two main plus the special
        ((1, 2, 8, 9, 10, 11), False),
    ],
)
def test_big_lotto_scores_every_ticket_permutation(ticket: tuple[int, ...], won: bool) -> None:
    for order in permutations(ticket):
        assert score_period("BIG_LOTTO", (order,), (1, 2, 3, 4, 5, 6), 7) is won


@pytest.mark.parametrize(
    "invalid",
    [
        (7, 1, 2, 1, 4, 5),
        (7, True, 2, 3, 4, 5),
        (7, 0, 2, 3, 4, 5),
        (50, 1, 2, 3, 4, 5),
        (7, 1, 2, 3, 4),
    ],
)
def test_big_lotto_requires_every_ticket_to_be_valid(invalid: tuple[int, ...]) -> None:
    draw = (1, 2, 3, 4, 5, 6)
    assert score_period("BIG_LOTTO", (draw, invalid), draw, 7) is None


def test_big_lotto_only_normalizes_ticket_order() -> None:
    tickets = ((7, 1, 2, 3, 4, 5),)
    assert score_period("BIG_LOTTO", tickets, (2, 1, 3, 4, 5, 6), 7) is None
    assert score_period("BIG_LOTTO", tickets, (1, 2, 3, 4, 5, 6), None) is None
    assert score_period("BIG_LOTTO", tickets, (1, 2, 3, 4, 5, 6), 7, (8,)) is None


def _big_lotto_target() -> JsonObject:
    return {
        "run_id": "r",
        "target_draw_id": "103000081",
        "target_draw_date": "2026-01-01",
        "main": "[1,2,3,4,5,6]",
        "special": "[7]",
    }


def test_verified_scoring_copy_preserves_ticket_positions_cost_and_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The caller has verified evidence here. A store rejection must still be respected.
    first = (11, 12, 13, 14, 15, 16)
    second = (1, 2, 3, 8, 9, 10)
    canonical = (first, second, first)
    unsorted = (first[::-1], (8, 1, 2, 9, 3, 10), first)
    seen: list[tuple[tuple[int, ...], ...]] = []
    exact = ranking.exact_portfolio_probability

    def capture(tickets: tuple[tuple[int, ...], ...], *, rule_o: bool) -> Fraction:
        seen.append(tickets)
        return exact(tickets, rule_o=rule_o)

    monkeypatch.setattr(ranking, "exact_portfolio_probability", capture)

    def aggregate(tickets: tuple[tuple[int, ...], ...]) -> JsonObject:
        cell = _ranking_cell("s", first)
        cell["ticket_count"] = len(tickets)
        cell["tickets"] = [(i, json.dumps(t), "[]") for i, t in enumerate(tickets, 1)]
        target = _big_lotto_target()
        before = json.loads(json.dumps([cell, target]))
        row = ranking.aggregate_ranking("BIG_LOTTO", "FULL", [target], [cell], {})[0]
        assert json.loads(json.dumps([cell, target])) == before
        return row

    expected = aggregate(canonical)
    actual = aggregate(unsorted)
    assert seen == [canonical, canonical]
    assert json.loads(json.dumps(actual)) == json.loads(json.dumps(expected))
    assert (actual["ticket_count"], actual["evaluated"], actual["successes"]) == (3, 1, 1)
    assert (actual["rate"], actual["rank"], actual["unknown"]) == (1.0, 1, 0)
    assert actual["exact_expectation"] == float(exact((first, second)))
    baseline = iid_period_probability("BIG_LOTTO", 3)
    assert baseline is not None and actual["baseline"] == float(baseline)


@pytest.mark.parametrize(
    "changes",
    [
        {"ticket_evidence_valid": False},
        {"ticket_evidence_valid": "true"},
        {"source_history_provenance_status": "UNKNOWN"},
        {"source_history_provenance_status": "UNVERIFIED"},
        {"lineage_withheld_reason": "UNRESOLVED"},
        {"ticket_count": 2},
        {"ticket_count": True},
        {"tickets": [(True, "[8,1,2,3,9,10]", "[]")]},
        {"tickets": [(2, "[8,1,2,3,9,10]", "[]")]},
        {"tickets": [(1, "[8,1,2,3,9,10]", "{}")]},
        {"tickets": [(1, "[8,1,2,3,9,10]", "[7]")]},
        {"tickets": [(1, "[8,1,2,3,9,9]", "[]")]},
        {"tickets": [(1, "[8,true,2,3,9,10]", "[]")]},
        {"tickets": [(1, "[8,1,2,3,9,50]", "[]")]},
    ],
)
def test_aggregate_withholds_invalid_big_lotto_evidence(changes: JsonObject) -> None:
    cell = {**_ranking_cell("s", (8, 1, 2, 3, 9, 10)), **changes}
    row = ranking.aggregate_ranking("BIG_LOTTO", "FULL", [_big_lotto_target()], [cell], {})[0]
    assert (row["unknown"], row["evaluated"], row["successes"]) == (1, 0, 0)
    assert row["rank"] is row["rate"] is row["exact_expectation"] is None


@pytest.mark.parametrize(
    "changes", [{"special": "[]"}, {"target_unverified": True}, {"main": "[2,1,3,4,5,6]"}]
)
def test_aggregate_does_not_repair_draw_evidence(changes: JsonObject) -> None:
    target = {**_big_lotto_target(), **changes}
    cell = _ranking_cell("s", (8, 1, 2, 3, 9, 10))
    row = ranking.aggregate_ranking("BIG_LOTTO", "FULL", [target], [cell], {})[0]
    assert (row["unknown"], row["evaluated"], row["rate"]) == (1, 0, None)



_BOUND = 100_001_600
_LARGE_RUN_DRAWS = 1_450  # more than two 700-target chunks


def _draw(index: int) -> tuple[str, str]:
    return str(100_000_000 + index), (date(2000, 1, 1) + timedelta(days=index)).isoformat()


class _RankingDatabase:
    """A small replay store whose cell_identity order differs from insert order."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    def cell(
        self,
        strategy: str,
        draw_id: str,
        draw_date: str,
        *,
        runs: tuple[str, ...] = (),
        execution: str = "e1",
        lottery: str = "BIG_LOTTO",
        saved: int = 1,
        expected: int = 1,
        payload: str | None = None,
        label: str = "",
    ) -> str:
        identity = hashlib.sha256(
            f"{lottery}|{strategy}|{execution}|{draw_id}|{label}".encode()
        ).hexdigest()
        numbers = [
            1 + (len(draw_id) + int(identity[:2], 16) + offset * 7) % 49 for offset in range(6)
        ]
        numbers = sorted(set(numbers))
        tickets = [
            {"ticket_position": position, "main_numbers": numbers, "special_number": None}
            for position in range(1, expected + 1)
        ]
        body = json.dumps(
            {
                "predicted_tickets": tickets,
                "expected_native_ticket_count": expected,
                "winning_numbers": {"main": numbers, "special": [49]},
                "source_history_provenance_status": "VERIFIED",
            }
        )
        self.connection.execute(
            "INSERT INTO replay_backfill_cells VALUES(?,?,?,'v1',?,'d1',?,?,'COMPLETE',?,?,1)",
            (
                identity,
                lottery,
                strategy,
                execution,
                draw_id,
                draw_date,
                identity,
                body if payload is None else payload,
            ),
        )
        for position in range(1, saved + 1):
            self.connection.execute(
                "INSERT INTO replay_backfill_tickets VALUES(?,?,?,'[]',0,0,NULL)",
                (identity, position, json.dumps(numbers)),
            )
        for run_id in runs:
            self.link(run_id, identity)
        return identity

    def link(self, run_id: str, identity: str) -> None:
        self.connection.execute(
            "INSERT INTO replay_backfill_run_cells VALUES(?,?)", (run_id, identity)
        )

    def run(
        self,
        run_id: str,
        draws: list[tuple[str, str]],
        strategies: tuple[str, ...],
        *,
        execution: str = "e1",
        listed_ids: list[str] | None = None,
    ) -> None:
        ids = [draw_id for draw_id, _ in draws] if listed_ids is None else listed_ids
        expected = len(set(ids)) * len(strategies)
        manifest = {
            "lottery_type": "BIG_LOTTO",
            "target_draw_ids": ids,
            "targets": [{"draw_number": i, "draw_date": d} for i, d in draws],
            "strategies": [{"strategy_id": s, "strategy_version": "v1"} for s in strategies],
            "execution_version": execution,
            "dataset_identity": "d1",
            "expected_cells": expected,
        }
        self.connection.execute(
            "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells) VALUES(?,?,?)",
            (run_id, json.dumps(manifest), max(expected, 1)),
        )
        for strategy in strategies:
            self.connection.execute(
                "INSERT INTO replay_backfill_strategy_inventory VALUES"
                "(?,'BIG_LOTTO',?,'v1',?,'ONLINE','OK','TEST',1,?,'NONE','source')",
                (run_id, strategy, strategy, len(draws)),
            )
        for draw_id, draw_date in draws:
            self.connection.execute(
                "INSERT OR IGNORE INTO replay_backfill_targets VALUES"
                "(?,'BIG_LOTTO',?,?,'[1,2,3,4,5,6]','[7]','source')",
                (run_id, draw_id, draw_date),
            )


def _build_ranking_database(path: Path) -> None:
    connection = sqlite3.connect(path)
    connection.executescript(SCHEMA_SQL)
    database = _RankingDatabase(connection)
    draws = [_draw(index) for index in range(1, _LARGE_RUN_DRAWS + 1)]
    database.run("large", draws, ("s1", "s2"))
    database.run("shared", draws[:40], ("s1",))  # links the same cells as "large"
    database.run("rerun", draws[:30], ("s1",), execution="e2")  # repeats the same draws
    database.run("repeated", draws[50:53], ("s1",), listed_ids=[draws[50][0]] * 2)
    database.run("undetermined", [], ("s1",), listed_ids=[])
    database.run("over-bound", [_draw(1_700)], ("s1",))
    for index, (draw_id, draw_date) in enumerate(draws):
        first = database.cell(
            "s1",
            draw_id,
            draw_date,
            runs=("large", "shared") if index < 40 else ("large",),
            saved=0 if index % 97 == 0 else 1,  # missing every ticket
            expected=2 if index % 89 == 0 else 1,  # missing one of two tickets
            payload="[]" if index == 3 else None,
        )
        database.cell("s2", draw_id, draw_date, runs=("large",))
        if index in (50, 51, 52):
            database.link("repeated", first)
        if index < 30:
            database.cell("s1", draw_id, draw_date, runs=("rerun",), execution="e2")
        if index % 400 == 0:
            database.cell("s1", draw_id, draw_date, execution="e3", label=f"unlinked-{index}")
    # Outside the manifest: unknown strategy, unknown draw, other lottery, over the bound.
    database.cell("s9", *draws[5], runs=("large",))
    database.cell("s1", *_draw(1_500), runs=("large",))
    database.cell("s1", *draws[6], runs=("large",), lottery="DAILY_539")
    database.cell("s1", *_draw(1_700), runs=("large", "over-bound"))
    database.cell("s1", "not-a-number", "2001-01-01", runs=("large",))
    database.cell("s1", *draws[7], runs=("undetermined",), execution="e4")
    database.cell("s1", *_draw(1_800), label="unlinked-over-bound")
    database.cell("s1", *draws[8], lottery="DAILY_539", label="unlinked-other-lottery")
    database.link("large", "no-such-cell")
    connection.commit()
    connection.close()


class _RankingStore:
    def __init__(self, path: Path, mode: DrawReadMode) -> None:
        self.path = path
        self.ranking_read_mode = mode

    @contextmanager
    def read_connection(self) -> Generator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)
        try:
            yield connection
        finally:
            connection.close()


def _read_ranking_stream(
    path: Path, mode: DrawReadMode, *, lineage: bool
) -> tuple[list[JsonObject], list[JsonObject]]:
    store = cast(SQLiteBackfillStore, _RankingStore(path, mode))
    if lineage:
        with ranking_reads.official_ranking_snapshot(store, "BIG_LOTTO") as (targets, cells, _):
            return targets, list(cells)
    with ranking_reads.official_ranking_data(store, "BIG_LOTTO") as (targets, cells):
        return targets, list(cells)


def _stream_digest(stream: tuple[list[JsonObject], list[JsonObject]]) -> str:
    round_trip = json.loads(json.dumps({"targets": stream[0], "cells": stream[1]}))
    return hashlib.sha256(json.dumps(round_trip, sort_keys=True).encode()).hexdigest()


@pytest.fixture(scope="module")
def ranking_database(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("ranking-reads") / "replay.sqlite3"
    _build_ranking_database(path)
    return path


@pytest.fixture
def bounded_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    def bound(_lottery: str, _mode: DrawReadMode) -> int:
        return _BOUND

    def no_lineage(_connection: sqlite3.Connection) -> tuple[()]:
        return ()

    monkeypatch.setattr(ranking_reads, "draw_upper_bound", bound)
    monkeypatch.setattr(replay_backfill_lineage, "resolve_execution_lineage_groups", no_lineage)


# SHA-256 of targets+cells, in order, produced by the reader as of 1ec698d3 (one
# cell_identity-ordered SQL statement per run and 700 targets) on this database.
_PREVIOUS_READER_DIGESTS = {
    (
        DrawReadMode.EXPERIMENT,
        True,
    ): "32f60bd6f5013e848e6b79a929aa820df84480946885cc55c8633c2e51b01a01",
    (
        DrawReadMode.EXPERIMENT,
        False,
    ): "5dbca8dcc60a8604fa5c364690e3ab038f62324664863950b4388c93c9632fea",
    (
        DrawReadMode.STANDARD,
        True,
    ): "76ab93c5818fceddd43c7ffac40a5a506e96fbea8fb8a1c0a56d83f54d34503e",
    (
        DrawReadMode.STANDARD,
        False,
    ): "63429144e9ff488d6bc2a1dfa92a32af87a8f6c160048785d751c903cdd7eb0d",
}


@pytest.mark.parametrize("batched", [False, True], ids=["default-batches", "tiny-batches"])
@pytest.mark.parametrize(("mode", "lineage"), list(_PREVIOUS_READER_DIGESTS))
def test_ranking_stream_is_identical_to_the_previous_reader(
    ranking_database: Path,
    bounded_reads: None,
    monkeypatch: pytest.MonkeyPatch,
    mode: DrawReadMode,
    lineage: bool,
    batched: bool,
) -> None:
    if batched:
        monkeypatch.setattr(ranking_reads, "_ROWIDS_PER_STATEMENT", 3)
        monkeypatch.setattr(ranking_reads, "_CELLS_PER_BATCH", 7)

    stream = _read_ranking_stream(ranking_database, mode, lineage=lineage)

    assert _stream_digest(stream) == _PREVIOUS_READER_DIGESTS[(mode, lineage)]


def test_ranking_stream_order_and_evidence(ranking_database: Path, bounded_reads: None) -> None:
    targets, cells = _read_ranking_stream(ranking_database, DrawReadMode.EXPERIMENT, lineage=True)
    with sqlite3.connect(ranking_database) as connection:
        unlinked_in_insert_order = [
            str(row[0])
            for row in connection.execute(
                "SELECT cell_identity FROM replay_backfill_cells WHERE lottery_type='BIG_LOTTO' "
                "AND CAST(target_draw_id AS INTEGER)<=? AND cell_identity NOT IN "
                "(SELECT cell_identity FROM replay_backfill_run_cells) ORDER BY rowid",
                (_BOUND,),
            )
        ]
    unlinked = [c["cell_identity"] for c in cells if c.get("scope_status") == "UNLINKED"]
    assert unlinked == unlinked_in_insert_order and len(unlinked) == 4

    large = [c for c in cells if c.get("run_id") == "large"]
    evaluated = [c for c in large if "ticket_evidence_valid" in c]
    position = {
        t["target_draw_id"]: index
        for index, t in enumerate(t for t in targets if t["run_id"] == "large")
    }
    keys = [(position[c["target_draw_id"]] // 700, c["cell_identity"]) for c in evaluated]
    assert keys == sorted(keys) and {chunk for chunk, _ in keys} == {0, 1, 2}
    assert len(evaluated) == 2 * _LARGE_RUN_DRAWS
    assert sum(not c["ticket_evidence_valid"] for c in evaluated) > 20  # missing tickets
    outside = [c for c in large if c.get("scope_status") == "OUTSIDE_MANIFEST"]
    assert [c["cell_identity"] for c in outside] == sorted(c["cell_identity"] for c in outside)
    assert {(c["strategy_id"], c["target_draw_id"]) for c in outside} == {
        ("s9", _draw(6)[0]),
        ("s1", _draw(1_500)[0]),
    }
    assert all(int(c["target_draw_id"]) <= _BOUND for c in cells if c.get("target_draw_id"))
    assert "over-bound" not in {c.get("run_id") for c in cells}
    assert any(c.get("scope_status") == "WINDOW_UNDETERMINED" for c in cells)


def _build_unlinked_memory_database(path: Path, cell_count: int) -> None:
    connection = sqlite3.connect(path)
    connection.executescript(SCHEMA_SQL)
    connection.executemany(
        "INSERT INTO replay_backfill_cells "
        "(cell_identity,lottery_type,strategy_id,strategy_version,execution_version,"
        "dataset_identity,target_draw_id,target_draw_date,execution_status,result_identity,"
        "payload_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (
            (
                f"unlinked-{index:08d}",
                "BIG_LOTTO",
                "synthetic",
                "v1",
                "e1",
                "d1",
                str(100_000_000 + index),
                "2026-01-01",
                "COMPLETE",
                f"result-{index:08d}",
                '{"source_history_provenance_status":"VERIFIED"}',
            )
            for index in range(cell_count)
        ),
    )
    connection.commit()
    connection.close()


def _measure_unlinked_stream(path: Path) -> tuple[int, int, float]:
    store = cast(SQLiteBackfillStore, _RankingStore(path, DrawReadMode.STANDARD))
    gc.collect()
    tracemalloc.start()
    started = time.perf_counter()
    try:
        with ranking_reads.official_ranking_data(store, "BIG_LOTTO") as (_targets, cells):
            count = sum(1 for _cell in cells)
        _current, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return count, peak_bytes, time.perf_counter() - started


def test_unlinked_ranking_read_peak_memory_is_bounded_as_cells_quadruple(
    tmp_path: Path, bounded_reads: None
) -> None:
    small_count = 2_000
    small_path = tmp_path / "unlinked-small.sqlite3"
    large_path = tmp_path / "unlinked-large.sqlite3"
    _build_unlinked_memory_database(small_path, small_count)
    _build_unlinked_memory_database(large_path, small_count * 4)

    small_rows, small_peak, small_seconds = _measure_unlinked_stream(small_path)
    large_rows, large_peak, large_seconds = _measure_unlinked_stream(large_path)

    assert (small_rows, large_rows) == (small_count, small_count * 4)
    assert large_peak < small_peak * 1.5, (
        f"4x cells grew traced peak from {small_peak} to {large_peak} bytes; "
        f"read time {small_seconds:.3f}s to {large_seconds:.3f}s"
    )


def test_unlinked_membership_temp_store_is_private_and_read_only(
    tmp_path: Path, bounded_reads: None
) -> None:
    path = tmp_path / "temp-store-isolation.sqlite3"
    _build_unlinked_memory_database(path, 8)
    external = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    external_before = (
        external.execute("PRAGMA temp_store").fetchone()[0],
        external.execute("PRAGMA temp.cache_size").fetchone()[0],
    )
    database_before = hashlib.sha256(path.read_bytes()).hexdigest()

    class _ObservedStore(_RankingStore):
        temp_store_after: int | None = None
        temp_cache_size_after: int | None = None

        @contextmanager
        def read_connection(self) -> Generator[sqlite3.Connection]:
            connection = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)
            try:
                yield connection
            finally:
                self.temp_store_after = int(
                    connection.execute("PRAGMA temp_store").fetchone()[0]
                )
                self.temp_cache_size_after = int(
                    connection.execute("PRAGMA temp.cache_size").fetchone()[0]
                )
                connection.close()

    observed_store = _ObservedStore(path, DrawReadMode.STANDARD)
    store = cast(SQLiteBackfillStore, observed_store)
    try:
        with ranking_reads.official_ranking_data(store, "BIG_LOTTO") as (_targets, cells):
            assert sum(1 for _cell in cells) == 8
        assert observed_store.temp_store_after == 1
        assert observed_store.temp_cache_size_after == -1_024
        assert (
            external.execute("PRAGMA temp_store").fetchone()[0],
            external.execute("PRAGMA temp.cache_size").fetchone()[0],
        ) == external_before
        assert hashlib.sha256(path.read_bytes()).hexdigest() == database_before
    finally:
        external.close()
