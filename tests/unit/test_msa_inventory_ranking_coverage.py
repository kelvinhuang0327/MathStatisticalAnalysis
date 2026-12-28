# pyright: reportPrivateUsage=false
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from tools import msa_inventory_ranking_coverage as coverage

from lottolab.application.native_replay_inventory import SELECTION_LAYOUT_EXCLUDED_STRATEGY_IDS
from lottolab.application.selection_ledger_replay import CAUSALITY_REJECTED
from lottolab.domain.draws import LotteryType


def _binding(strategy_id: str, version: str = "v1") -> Any:
    return SimpleNamespace(
        strategy=SimpleNamespace(strategy_id=strategy_id, strategy_version=version)
    )


def _row(
    strategy_id: str,
    *,
    version: str = "v1",
    successes: int = 1,
    evaluated: int = 10,
    warmup_excluded: int = 0,
    inapplicable: int = 0,
    missing: int = 0,
    failed: int = 0,
    unknown: int = 0,
    rate: object | None = None,
    rank: int | None = 1,
    registered: bool = True,
    exclusion: str | None = None,
    execution: str | None = "exec-v1",
    dataset: str | None = "dataset-v1",
    run_id: str | None = "run-v1",
) -> dict[str, object]:
    return {
        "strategy_id": strategy_id,
        "strategy_version": version,
        "registered": registered,
        "rank": rank,
        "rate": successes / evaluated if rate is None and evaluated > 0 else rate,
        "evaluated": evaluated,
        "warmup_excluded_count": warmup_excluded,
        "not_eligible_count": inapplicable,
        "missing": missing,
        "failed_count": failed,
        "unknown": unknown,
        "successes": successes,
        "ranking_exclusion_reason": exclusion,
        "execution_version": execution,
        "dataset_identity": dataset,
        "run_id": run_id,
    }


def _install_inventory(
    monkeypatch: pytest.MonkeyPatch,
    identities: list[tuple[str, str]],
    *,
    statuses: dict[str, str] | None = None,
) -> None:
    status_by_id = statuses or {}
    bindings = tuple(_binding(strategy_id, version) for strategy_id, version in identities)
    accounts = {
        strategy_id: {
            "status": status_by_id.get(strategy_id, "EXECUTABLE"),
            "strategy_version": version,
        }
        for strategy_id, version in identities
    }
    for strategy_id, status in status_by_id.items():
        if strategy_id not in accounts:
            accounts[strategy_id] = {"status": status, "strategy_version": "v1"}

    def fake_native_inventory(
        _lottery: LotteryType,
        *,
        include_explicit_k5_research: bool = False,
    ) -> tuple[tuple[Any, ...], dict[str, dict[str, str]]]:
        assert include_explicit_k5_research
        return bindings, accounts

    def fake_catalog_list(**_kwargs: Any) -> list[int]:
        return [1, 2]

    monkeypatch.setattr(coverage, "native_strategy_inventory", fake_native_inventory)
    monkeypatch.setattr(
        coverage, "production_catalog", lambda: SimpleNamespace(list=fake_catalog_list)
    )


def _report(
    monkeypatch: pytest.MonkeyPatch,
    identities: list[tuple[str, str]],
    rows: list[dict[str, object]],
    exclusions: tuple[coverage.Exclusion, ...] = (),
    *,
    statuses: dict[str, str] | None = None,
    visible_draws: int | None = None,
    include_identities: bool = False,
    include_blockers: bool = False,
    include_conflict_fields: bool = False,
) -> dict[str, object]:
    _install_inventory(monkeypatch, identities, statuses=statuses)
    return coverage._lottery_report(
        "BIG_LOTTO",
        cast(list[object], rows),
        False,
        snapshot_sha256="a" * 64,
        tool_revision="b" * 40,
        all_exclusions=exclusions,
        visible_draws=visible_draws,
        include_identities=include_identities,
        include_blockers=include_blockers,
        include_conflict_fields=include_conflict_fields,
    )


def test_40_identities_one_excluded_duplicate_and_wrong_version_do_not_overcount(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    identities = [(f"strategy-{index}", "v1") for index in range(40)]
    rows = [_row(f"strategy-{index}") for index in range(38)]
    rows.append(dict(rows[0]))
    rows.append(_row("strategy-38", version="v2"))

    result = _report(
        monkeypatch,
        identities,
        rows,
        statuses={"strategy-39": "EXCLUDED"},
    )

    assert result["executable_binding_denominator"] == 39
    assert result["account_status_counts"] == {"EXECUTABLE": 39, "EXCLUDED": 1}
    assert result["policy_excluded_count"] == 0
    assert result["policy_denominator"] == 39
    assert result["valid_covered_identities"] == 38
    assert result["duplicate_groups"] == 1
    assert result["duplicate_rows_beyond_first"] == 1
    dispositions = cast(dict[str, int], result["denominator_dispositions"])
    assert dispositions["VERSION_MISMATCH"] == 1
    assert dispositions["NO_SNAPSHOT_ROW"] == 0


def test_zero_success_with_consistent_zero_rate_is_valid(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _report(monkeypatch, [("zero", "v1")], [_row("zero", successes=0, rate=0.0)])

    assert result["valid_covered_identities"] == 1
    assert result["coverage_rate"] == 1.0


def test_same_group_with_conflicting_values_is_not_arbitrarily_selected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [_row("conflict"), _row("conflict", successes=2, rate=0.2)]
    result = _report(monkeypatch, [("conflict", "v1")], rows)

    assert result["valid_covered_identities"] == 0
    assert result["conflicting_groups"] == 1
    assert result["conflicting_rows"] == 2
    assert cast(dict[str, int], result["denominator_dispositions"])["CONFLICTING"] == 1


def test_conflicting_fields_are_opt_in_sorted_and_do_not_change_disposition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        _row("conflict", registered=True, rank=1, successes=1, evaluated=10),
        _row("conflict", registered=False, rank=2, successes=2, evaluated=20),
    ]
    default = _report(monkeypatch, [("conflict", "v1")], rows, include_identities=True)
    detailed = _report(
        monkeypatch,
        [("conflict", "v1")],
        rows,
        include_identities=True,
        include_conflict_fields=True,
    )
    reversed_rows = _report(
        monkeypatch,
        [("conflict", "v1")],
        list(reversed(rows)),
        include_identities=True,
        include_conflict_fields=True,
    )

    default_row = cast(list[dict[str, object]], default["identity_dispositions"])[0]
    detail_row = cast(list[dict[str, object]], detailed["identity_dispositions"])[0]
    reverse_row = cast(list[dict[str, object]], reversed_rows["identity_dispositions"])[0]
    assert "conflicting_groups" not in default_row
    assert detail_row["disposition"] == default_row["disposition"] == "CONFLICTING"
    assert detail_row["failure_reasons"] == default_row["failure_reasons"]
    assert (
        detail_row["conflicting_groups"]
        == reverse_row["conflicting_groups"]
        == [
            {
                "execution_version": "exec-v1",
                "dataset_identity": "dataset-v1",
                "run_id": "run-v1",
                "row_count": 2,
                "differing_fields": ["registered", "rank", "evaluated", "successes"],
            }
        ]
    )
    encoded = json.dumps(detail_row["conflicting_groups"])
    assert '"rate"' not in encoded
    assert "payload" not in encoded


def test_conflicting_fields_ignore_duplicates_and_keep_distinct_runs_separate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        _row("multi"),
        _row("multi"),
        _row("multi", successes=2, rate=0.2),
        _row("multi", execution="exec-v2", dataset="dataset-v2", run_id="run-v2"),
    ]
    result = _report(
        monkeypatch,
        [("multi", "v1")],
        rows,
        include_identities=True,
        include_conflict_fields=True,
    )
    detail = cast(list[dict[str, object]], result["identity_dispositions"])[0]

    assert result["duplicate_groups"] == 1
    assert result["conflicting_groups"] == 1
    assert detail["valid_result_group_count"] == 1
    assert detail["conflicting_groups"] == [
        {
            "execution_version": "exec-v1",
            "dataset_identity": "dataset-v1",
            "run_id": "run-v1",
            "row_count": 3,
            "differing_fields": ["rate", "successes"],
        }
    ]


def test_conflicting_fields_are_empty_for_empty_snapshot_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _report(
        monkeypatch,
        [("empty", "v1")],
        [],
        include_identities=True,
        include_conflict_fields=True,
    )
    detail = cast(list[dict[str, object]], result["identity_dispositions"])[0]

    assert detail["disposition"] == "NO_SNAPSHOT_ROW"
    assert detail["conflicting_groups"] == []


def test_conflicting_fields_preserve_missing_and_null_signature_semantics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    missing = _row("same-null")
    missing.pop("ranking_exclusion_reason")
    explicit_null = _row("same-null")
    result = _report(
        monkeypatch,
        [("same-null", "v1")],
        [missing, explicit_null],
        include_identities=True,
        include_conflict_fields=True,
    )
    detail = cast(list[dict[str, object]], result["identity_dispositions"])[0]

    assert result["conflicting_groups"] == 0
    assert result["duplicate_groups"] == 1
    assert detail["disposition"] == "INVALID_OR_INCOMPLETE"
    assert detail["conflicting_groups"] == []


def test_multiple_distinct_result_groups_count_the_identity_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = _row("multi")
    second = _row("multi", execution="exec-v2", dataset="dataset-v2", run_id="run-v2")
    result = _report(monkeypatch, [("multi", "v1")], [first, second])

    assert result["valid_result_groups"] == 2
    assert result["identities_with_multiple_result_groups"] == 1
    assert result["additional_result_groups_beyond_first"] == 1
    assert result["valid_covered_identities"] == 1


@pytest.mark.parametrize(
    ("row", "expected_disposition"),
    [
        (_row("missing", rate=0.9), "INVALID_OR_INCOMPLETE"),
        (_row("no-value", rank=None, rate=None), "NO_RANK_OR_RATE"),
        (_row("excluded", registered=False), "RANKING_EXCLUDED"),
        (_row("reason-excluded", exclusion="SOURCE_UNKNOWN"), "RANKING_EXCLUDED"),
        (_row("arithmetic", successes=3, rate=0.4), "INVALID_OR_INCOMPLETE"),
        (_row("out-of-range", successes=1, rate=1.2), "INVALID_OR_INCOMPLETE"),
        (_row("wrong-type", successes=1, rate="0.1"), "INVALID_OR_INCOMPLETE"),
    ],
)
def test_invalid_missing_excluded_and_null_rows_are_not_covered(
    monkeypatch: pytest.MonkeyPatch,
    row: dict[str, object],
    expected_disposition: str,
) -> None:
    row = dict(row)
    identity = str(row["strategy_id"])
    if expected_disposition == "INVALID_OR_INCOMPLETE":
        if identity == "missing":
            row.pop("successes")
        elif identity == "arithmetic":
            row["rate"] = 0.4
    result = _report(monkeypatch, [(identity, "v1")], [row])

    assert result["valid_covered_identities"] == 0
    assert cast(dict[str, int], result["denominator_dispositions"])[expected_disposition] == 1


def test_same_strategy_id_across_lotteries_is_scoped_independently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    identities = [("shared", "v1")]
    rows = [_row("shared")]
    _install_inventory(monkeypatch, identities)
    big = coverage._lottery_report(
        "BIG_LOTTO",
        cast(list[object], rows),
        False,
        snapshot_sha256="a" * 64,
        tool_revision="b" * 40,
        all_exclusions=(),
    )
    daily = coverage._lottery_report(
        "DAILY_539",
        cast(list[object], rows),
        False,
        snapshot_sha256="a" * 64,
        tool_revision="b" * 40,
        all_exclusions=(),
    )

    assert big["lottery_type"] == "BIG_LOTTO"
    assert daily["lottery_type"] == "DAILY_539"
    assert big["valid_covered_identities"] == daily["valid_covered_identities"] == 1


def test_zero_denominator_and_missing_lottery_are_explicit(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _report(monkeypatch, [], [])
    assert result["executable_binding_denominator"] == 0
    assert result["coverage_rate"] is None
    _, missing = coverage._read_full_rows({"rankings": {"BIG_LOTTO/FULL": []}})
    assert set(missing) == {"DAILY_539", "POWER_LOTTO"}


def test_executable_binding_without_snapshot_row_is_not_covered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _report(monkeypatch, [("no-row", "v1")], [])

    assert result["executable_binding_denominator"] == 1
    assert result["valid_covered_identities"] == 0
    assert cast(dict[str, int], result["denominator_dispositions"])["NO_SNAPSHOT_ROW"] == 1


def test_separate_750_period_rows_are_not_added_to_make_full_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        _row("split", evaluated=750, run_id="first"),
        _row("split", evaluated=750, run_id="second"),
    ]
    result = _report(
        monkeypatch,
        [("split", "v1")],
        rows,
        visible_draws=1500,
        include_identities=True,
    )

    depth = cast(dict[str, object], result["history_depth"])
    assert depth["full_coverage_count"] == 0
    assert depth["short_history_count"] == 1
    assert depth["unfilled_period_distribution"] == [
        {"periods": 750, "category": "SHORT_HISTORY", "strategy_count": 1}
    ]
    identity = cast(list[dict[str, object]], result["identity_dispositions"])[0]
    identity_depth = cast(dict[str, object], identity["history_depth"])
    assert identity_depth["longest_row_periods"] == 750
    assert identity_depth["longest_row_category"] == "SHORT_HISTORY"


def test_short_history_without_warmup_record_is_not_inferred_as_full(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = _row("research_cwmc_example", evaluated=1342)
    row.pop("warmup_excluded_count")
    result = _report(
        monkeypatch,
        [("research_cwmc_example", "v1")],
        [row],
        visible_draws=2093,
        include_identities=True,
    )

    depth = cast(dict[str, object], result["history_depth"])
    assert depth["full_coverage_count"] == 0
    assert depth["short_history_count"] == 1
    identity = cast(list[dict[str, object]], result["identity_dispositions"])[0]
    identity_depth = cast(dict[str, object], identity["history_depth"])
    assert identity_depth["longest_row_periods"] == 1342
    assert identity_depth["longest_row_warmup_excluded_periods"] == 0
    assert identity_depth["longest_row_category"] == "SHORT_HISTORY"


@pytest.mark.parametrize("gap_field", ["missing", "failed", "unknown"])
def test_missing_failed_or_unknown_periods_prevent_full_coverage(
    monkeypatch: pytest.MonkeyPatch,
    gap_field: str,
) -> None:
    row = _row("gap", evaluated=750)
    field_name = {"missing": "missing", "failed": "failed_count", "unknown": "unknown"}[
        gap_field
    ]
    row[field_name] = 1
    result = _report(
        monkeypatch,
        [("gap", "v1")],
        [row],
        visible_draws=750,
    )

    depth = cast(dict[str, object], result["history_depth"])
    assert depth["full_coverage_count"] == 0
    assert depth["has_gaps_count"] == 1
    assert depth["short_history_count"] == 0
    assert depth["unfilled_period_distribution"] == [
        {"periods": 750, "category": "HAS_GAPS", "strategy_count": 1}
    ]


def test_any_single_full_row_covers_a_strategy_even_with_another_gapped_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _report(
        monkeypatch,
        [("one-full-row", "v1")],
        [
            _row("one-full-row", evaluated=750, run_id="complete"),
            _row("one-full-row", evaluated=750, missing=1, run_id="gapped"),
        ],
        visible_draws=750,
        include_identities=True,
    )

    depth = cast(dict[str, object], result["history_depth"])
    assert depth["full_coverage_count"] == 1
    assert depth["has_gaps_count"] == 0
    identity = cast(list[dict[str, object]], result["identity_dispositions"])[0]
    identity_depth = cast(dict[str, object], identity["history_depth"])
    assert identity_depth["category"] == "FULLY_COVERED"
    assert identity_depth["fully_covered_by_any_row"] is True


def test_warmup_and_inapplicable_periods_count_toward_visible_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _report(
        monkeypatch,
        [("warmup", "v1")],
        [_row("warmup", evaluated=740, warmup_excluded=5, inapplicable=5)],
        visible_draws=750,
    )

    depth = cast(dict[str, object], result["history_depth"])
    assert depth["full_coverage_count"] == 1
    assert depth["full_coverage_rate"] == 1.0


def test_visible_draw_count_less_than_evaluated_periods_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValueError, match="fewer than evaluated periods"):
        _report(
            monkeypatch,
            [("too-long", "v1")],
            [_row("too-long", evaluated=751)],
            visible_draws=750,
        )


def test_partial_visible_draw_counts_leave_other_lotteries_and_total_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_inventory(monkeypatch, [])
    snapshot: dict[str, object] = {
        "rankings": {f"{lottery}/FULL": [] for lottery in coverage.LOTTERIES}
    }
    result = coverage.build_report(snapshot, b"{}", visible_draws={"BIG_LOTTO": 2093})
    lotteries = cast(dict[str, dict[str, object]], result["lotteries"])
    total_depth = cast(
        dict[str, object], cast(dict[str, object], result["totals"])["history_depth"]
    )

    assert cast(dict[str, object], lotteries["BIG_LOTTO"]["history_depth"])["status"] == "KNOWN"
    assert cast(dict[str, object], lotteries["DAILY_539"]["history_depth"])["status"] == "UNKNOWN"
    assert total_depth["status"] == "UNKNOWN"
    assert total_depth["unknown_lotteries"] == ["DAILY_539", "POWER_LOTTO"]
    assert total_depth["full_coverage_count"] is None


@pytest.mark.parametrize(
    ("values", "expected", "message"),
    [
        (["BIG_LOTTO=2093", "DAILY_539=5846"], {"BIG_LOTTO": 2093, "DAILY_539": 5846}, ""),
        (["UNKNOWN=10"], None, "invalid visible draw count"),
        (["BIG_LOTTO=0"], None, "must be positive"),
        (["BIG_LOTTO=10", "BIG_LOTTO=20"], None, "duplicate visible draw count"),
    ],
)
def test_visible_draw_count_cli_values_are_validated(
    values: list[str], expected: dict[str, int] | None, message: str
) -> None:
    if expected is None:
        with pytest.raises(ValueError, match=message):
            coverage.parse_visible_draws(values)
    else:
        assert coverage.parse_visible_draws(values) == expected


def test_account_already_excluded_is_not_subtracted_again(monkeypatch: pytest.MonkeyPatch) -> None:
    exclusion = coverage.Exclusion("BIG_LOTTO", "catalog-only", "v1", "already excluded")
    result = _report(
        monkeypatch,
        [],
        [],
        (exclusion,),
        statuses={"catalog-only": "EXCLUDED"},
    )

    assert result["executable_binding_denominator"] == 0
    assert result["policy_excluded_count"] == 0
    assert result["already_excluded_account_count"] == 1
    assert result["policy_denominator"] == 0


def test_duplicate_exclusions_and_unbound_exclusions_are_rejected() -> None:
    duplicate = [
        {"lottery_type": "BIG_LOTTO", "strategy_id": "x", "strategy_version": "v1", "reason": "a"},
        {"lottery_type": "BIG_LOTTO", "strategy_id": "x", "strategy_version": "v1", "reason": "b"},
    ]
    with pytest.raises(ValueError, match="duplicate exclusion"):
        coverage.parse_exclusions(duplicate)


def test_policy_exclusion_must_match_exact_account_id_and_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exclusion = coverage.Exclusion("BIG_LOTTO", "unbound", "v1", "Owner policy")
    _install_inventory(monkeypatch, [("bound", "v1")])

    with pytest.raises(ValueError, match="does not match"):
        coverage._lottery_report(
            "BIG_LOTTO",
            [],
            False,
            snapshot_sha256="a" * 64,
            tool_revision="b" * 40,
            all_exclusions=(exclusion,),
        )


def test_exclusion_uses_the_binding_version_when_the_account_has_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_native_inventory(
        _lottery: LotteryType, *, include_explicit_k5_research: bool = False
    ) -> tuple[tuple[Any, ...], dict[str, dict[str, str]]]:
        assert include_explicit_k5_research
        return (
            (_binding("ledger", "source-1"), _binding("covered", "v1")),
            {
                "ledger": {"status": "EXECUTABLE", "source": "selection ledger"},
                "covered": {"status": "EXECUTABLE", "strategy_version": "v1"},
            },
        )

    monkeypatch.setattr(coverage, "native_strategy_inventory", fake_native_inventory)

    def report(version: str) -> dict[str, object]:
        return coverage._lottery_report(
            "BIG_LOTTO",
            [_row("covered")],
            False,
            snapshot_sha256="a" * 64,
            tool_revision="b" * 40,
            all_exclusions=(coverage.Exclusion("BIG_LOTTO", "ledger", version, "Owner policy"),),
        )

    result = report("source-1")
    assert result["policy_excluded_count"] == 1
    assert result["policy_denominator"] == result["valid_covered_identities"] == 1
    with pytest.raises(ValueError, match="does not match"):
        report("source-2")


def test_explicit_policy_exclusion_reduces_only_the_denominator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exclusion = coverage.Exclusion("BIG_LOTTO", "excluded-by-policy", "v1", "Owner policy")
    result = _report(
        monkeypatch,
        [("covered", "v1"), ("excluded-by-policy", "v1")],
        [_row("covered")],
        (exclusion,),
    )

    assert result["executable_binding_denominator"] == 2
    assert result["policy_excluded_count"] == 1
    assert result["policy_denominator"] == 1
    assert result["valid_covered_identities"] == 1


def test_build_report_is_aggregate_only(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(*_args: Any, **_kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(stdout="b" * 40)

    def fake_lottery_report(
        lottery: str,
        _rows: list[object],
        _missing: bool,
        include_identities: bool = False,
        **_kwargs: Any,
    ) -> dict[str, object]:
        result: dict[str, object] = {
            "lottery_type": lottery,
            "executable_binding_denominator": 0,
            "policy_excluded_count": 0,
            "policy_denominator": 0,
            "valid_covered_identities": 0,
            "history_depth": {
                "status": "UNKNOWN",
                "visible_draws": None,
                "full_coverage_count": None,
                "full_coverage_rate": None,
                "short_history_count": None,
                "has_gaps_count": None,
                "unknown_depth_count": None,
                "unfilled_period_distribution": None,
            },
        }
        if include_identities:
            result["identity_dispositions"] = []
        return result

    monkeypatch.setattr(
        coverage.subprocess,
        "run",
        fake_run,
    )
    monkeypatch.setattr(
        coverage,
        "_lottery_report",
        fake_lottery_report,
    )
    rankings: dict[str, object] = {f"{lottery}/FULL": [] for lottery in coverage.LOTTERIES}
    snapshot: dict[str, object] = {"rankings": rankings}
    raw_bytes = json.dumps(snapshot).encode()

    report = coverage.build_report(snapshot, raw_bytes)

    encoded = json.dumps(report)
    assert "target_ids" not in encoded
    assert "tickets" not in encoded
    assert report["snapshot_binding"] == (
        "SUPPLIED_SNAPSHOT_ONLY; does not prove current serving identity"
    )
    assert all(
        "identity_dispositions" not in cast(dict[str, object], row)
        for row in cast(dict[str, object], report["lotteries"]).values()
    )

    detailed = coverage.build_report(snapshot, raw_bytes, include_identities=True)
    assert all(
        cast(dict[str, object], row)["identity_dispositions"] == []
        for row in cast(dict[str, object], detailed["lotteries"]).values()
    )


POLICY_FILE = Path(coverage.__file__).resolve().parents[1] / coverage.EXCLUSION_POLICY_PATH


def _cli_report(capsys: pytest.CaptureFixture[str]) -> dict[str, object]:
    report = cast(dict[str, object], json.loads(capsys.readouterr().out))
    assert report.pop("exclusion_policy") == {
        "path": "config/ranking_coverage_exclusions.json",
        "sha256": hashlib.sha256(POLICY_FILE.read_bytes()).hexdigest(),
    }
    return report


def test_repository_policy_matches_the_real_inventory_exactly() -> None:
    rows, _sha256 = coverage.load_exclusion_policy(POLICY_FILE)
    exclusions = coverage.parse_exclusions(rows)
    excluded_ids = {item.strategy_id for item in exclusions if item.lottery_type == "BIG_LOTTO"}
    parents = {strategy_id for strategy_id in excluded_ids if not strategy_id.endswith("_layout")}

    assert len(exclusions) == 60
    power_resolutions = {
        item.strategy_id: item
        for item in exclusions
        if item.lottery_type == "POWER_LOTTO"
        and item.strategy_id
        in {
            "power_biglotto_core_satellite_12bet",
            "power_biglotto_high_prize_trend_7bet",
            "power_biglotto_attention_replay_1bet",
            "power_biglotto_must_hit_top6_1bet",
            "power_biglotto_two_bet_final_2bet",
            "power_biglotto_two_bet_final_2bet_layout",
        }
    }
    assert len(power_resolutions) == 6
    assert all(item.reason and "若" in item.reason for item in power_resolutions.values())
    assert len(excluded_ids) == 24
    # Their ticket count depends on how much future data the source was given.
    assert parents >= {
        "legacy_biglotto__backtest_diversified_3bet__03acff1d1bf7",
        "legacy_biglotto__test_5bet_optimization__987f6c374c09",
        "legacy_biglotto__research_cluster_enhancements__7b28a7881270",
        "legacy_biglotto__predict_consensus_ensemble__3ceb975a355c",
        "legacy_biglotto__historical_audit_rigorous__bfb679104f60",
    }

    report = coverage._lottery_report(
        "BIG_LOTTO",
        [],
        False,
        snapshot_sha256="a" * 64,
        tool_revision="b" * 40,
        all_exclusions=exclusions,
        include_identities=True,
    )
    dispositions = {
        cast(str, row["strategy_id"]): row["disposition"]
        for row in cast(list[dict[str, object]], report["identity_dispositions"])
    }

    # A parent and its layout variant leave together; some parents have no variant.
    registered_layouts = {f"{p}_layout" for p in parents} & dispositions.keys()
    assert excluded_ids == parents | registered_layouts

    # The two non-causal ledgers are no longer bound, so they are already outside the
    # denominator; the policy still names them and must keep matching them.
    assert report["already_non_executable_account_count"] == 2
    assert report["policy_excluded_count"] == 22
    assert report["policy_denominator"] == len(dispositions) - 22
    assert {key for key, value in dispositions.items() if value == "POLICY_EXCLUDED"} == (
        excluded_ids - CAUSALITY_REJECTED.keys()
    )
    # The opt-in K5 research strategies are runnable, so they stay in the denominator.
    assert dispositions.keys() >= SELECTION_LAYOUT_EXCLUDED_STRATEGY_IDS


def test_replaced_wrong_versions_leave_only_after_their_correction_is_registered() -> None:
    rows, _sha256 = coverage.load_exclusion_policy(POLICY_FILE)
    replaced = {
        (item.lottery_type, item.strategy_id): item
        for item in coverage.parse_exclusions(rows)
        if "已由修正版" in item.reason
    }
    assert len(replaced) == 33

    for lottery_type, expected in (("BIG_LOTTO", 3), ("POWER_LOTTO", 30)):
        report = coverage._lottery_report(
            lottery_type,
            [],
            False,
            snapshot_sha256="a" * 64,
            tool_revision="b" * 40,
            all_exclusions=tuple(coverage.parse_exclusions(rows)),
            include_identities=True,
        )
        dispositions = {
            cast(str, row["strategy_id"]): row["disposition"]
            for row in cast(list[dict[str, object]], report["identity_dispositions"])
        }
        leaving = {name for lottery, name in replaced if lottery == lottery_type}
        assert len(leaving) == expected
        for strategy_id in leaving:
            match = re.search(r"已由修正版 (\S+) 取代", replaced[lottery_type, strategy_id].reason)
            assert match is not None
            assert dispositions[strategy_id] == "POLICY_EXCLUDED"
            # The corrected version must stay in the denominator, or progress would be hidden.
            assert dispositions[match.group(1)] != "POLICY_EXCLUDED"


def test_excluded_strategy_that_gains_a_valid_rank_is_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exclusion = coverage.Exclusion("BIG_LOTTO", "excluded", "v1", "Owner policy")
    identities = [("covered", "v1"), ("excluded", "v1")]

    ranked = _report(monkeypatch, identities, [_row("covered"), _row("excluded")], (exclusion,))
    unranked = _report(monkeypatch, identities, [_row("covered")], (exclusion,))

    assert ranked["policy_excluded_with_valid_rank"] == 1
    assert unranked["policy_excluded_with_valid_rank"] == 0
    assert ranked["valid_covered_identities"] == unranked["valid_covered_identities"] == 1
    assert ranked["policy_denominator"] == unranked["policy_denominator"] == 1


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("[]", "root must be an object"),
        ('{"schema":"other","exclusions":[]}', "schema must be"),
        ('{"schema":"msa-ranking-coverage-exclusions/1"}', "needs an exclusions list"),
    ],
)
def test_malformed_policy_file_is_rejected(tmp_path: Path, content: str, message: str) -> None:
    path = tmp_path / "policy.json"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(ValueError, match=message):
        coverage.load_exclusion_policy(path)


def test_cli_adds_extra_exclusions_to_the_policy_and_rejects_repeats(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    snapshot_path = tmp_path / "snapshot.json"
    snapshot_path.write_text('{"rankings":{}}', encoding="utf-8")
    rows, _sha256 = coverage.load_exclusion_policy(POLICY_FILE)
    extra = {
        "lottery_type": "BIG_LOTTO",
        "strategy_id": "extra",
        "strategy_version": "v1",
        "reason": "one run only",
    }
    received: list[object] = []

    def fake_build_report(
        _snapshot: dict[str, object], _raw_bytes: bytes, exclusions: object, **_kwargs: Any
    ) -> dict[str, object]:
        coverage.parse_exclusions(exclusions)
        received.append(exclusions)
        return {}

    monkeypatch.setattr(coverage, "build_report", fake_build_report)
    command = ["--snapshot", str(snapshot_path)]

    assert coverage.main(command) == 0
    assert coverage.main([*command, "--exclude-json", json.dumps([extra])]) == 0
    assert received == [rows, [*rows, extra]]
    capsys.readouterr()

    assert coverage.main([*command, "--exclude-json", json.dumps([rows[0]])]) == 2
    assert "duplicate exclusion identity" in capsys.readouterr().err
    assert coverage.main([*command, "--exclude-json", "{}"]) == 2
    assert "must be a list" in capsys.readouterr().err


def test_cli_identity_flag_is_opt_in(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    snapshot_path = tmp_path / "snapshot.json"
    snapshot_path.write_text('{"rankings":{}}', encoding="utf-8")
    include_values: list[tuple[bool, bool, bool]] = []
    visible_values: list[dict[str, int]] = []

    def fake_build_report(
        _snapshot: dict[str, object],
        _raw_bytes: bytes,
        _exclusions: object,
        *,
        visible_draws: dict[str, int] | None = None,
        include_identities: bool = False,
        include_blockers: bool = False,
        include_conflict_fields: bool = False,
    ) -> dict[str, object]:
        include_values.append((include_identities, include_blockers, include_conflict_fields))
        visible_values.append(dict(visible_draws or {}))
        return {
            "include_identities": include_identities,
            "include_blockers": include_blockers,
            "include_conflict_fields": include_conflict_fields,
        }

    monkeypatch.setattr(coverage, "build_report", fake_build_report)
    assert coverage.main(["--snapshot", str(snapshot_path)]) == 0
    assert _cli_report(capsys) == {
        "include_identities": False,
        "include_blockers": False,
        "include_conflict_fields": False,
    }
    assert coverage.main(["--snapshot", str(snapshot_path), "--include-identities"]) == 0
    assert _cli_report(capsys) == {
        "include_identities": True,
        "include_blockers": False,
        "include_conflict_fields": False,
    }
    assert (
        coverage.main(
            ["--snapshot", str(snapshot_path), "--include-identities", "--include-conflict-fields"]
        )
        == 0
    )
    assert _cli_report(capsys) == {
        "include_identities": True,
        "include_blockers": False,
        "include_conflict_fields": True,
    }
    assert (
        coverage.main(
            ["--snapshot", str(snapshot_path), "--visible-draws", "BIG_LOTTO=2093"]
        )
        == 0
    )
    assert _cli_report(capsys) == {
        "include_identities": False,
        "include_blockers": False,
        "include_conflict_fields": False,
    }
    assert include_values == [
        (False, False, False),
        (True, False, False),
        (True, False, True),
        (False, False, False),
    ]
    assert visible_values == [{}, {}, {}, {"BIG_LOTTO": 2093}]


def test_conflict_fields_require_identity_output(
    tmp_path: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    snapshot_path = tmp_path / "snapshot.json"
    snapshot_path.write_text('{"rankings":{}}', encoding="utf-8")

    with pytest.raises(SystemExit) as error:
        coverage.main(["--snapshot", str(snapshot_path), "--include-conflict-fields"])

    assert error.value.code == 2
    assert "--include-conflict-fields requires --include-identities" in capsys.readouterr().err


def test_blocker_details_are_opt_in_and_codes_are_allowlisted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    identity = "blocked"
    first = _row(identity, exclusion="SOURCE_UNKNOWN")
    first["reason_codes_json"] = json.dumps(
        [
            "NO_MANIFEST",
            "NO_MANIFEST",
            "RANK_QUALIFICATION_PRIZE_RULE_VERSION_MISSING",
            "RAW_SECRET",
        ]
    )
    first["unknown_reason"] = (
        "RANK_QUALIFICATION_PRIZE_RULE_VERSION_MISSING; do not expose this detail"
    )
    first["scope_status"] = "MANIFEST"
    second = _row(identity, run_id=None, execution=None, dataset=None)
    second["reason_codes_json"] = "not-json"
    second["unknown_reason"] = "arbitrary private message"

    default = _report(monkeypatch, [(identity, "v1")], [first, second], include_identities=True)
    default_row = cast(list[dict[str, object]], default["identity_dispositions"])[0]
    assert "blockers" not in default_row

    detailed = _report(
        monkeypatch,
        [(identity, "v1")],
        [first, second],
        include_identities=True,
        include_blockers=True,
    )
    detail = cast(list[dict[str, object]], detailed["identity_dispositions"])[0]
    blockers = cast(dict[str, object], detail["blockers"])
    assert blockers["raw_row_count"] == 2
    assert blockers["identified_group_count"] == 1
    assert blockers["unidentified_group_row_count"] == 1
    groups = cast(list[dict[str, object]], blockers["identified_groups"])
    assert groups == [
        {
            "execution_version": "exec-v1",
            "dataset_identity": "dataset-v1",
            "run_id": "run-v1",
            "raw_row_count": 1,
            "reason_codes": [
                "NO_MANIFEST",
                "RANK_QUALIFICATION_PRIZE_RULE_VERSION_MISSING",
                "SOURCE_UNKNOWN",
            ],
            "unclassified_reason_row_count": 1,
        }
    ]
    counts = cast(list[dict[str, object]], blockers["reason_counts"])
    assert counts == [
        {"code": "NO_MANIFEST", "raw_row_count": 1, "identified_group_count": 1},
        {
            "code": "RANK_QUALIFICATION_PRIZE_RULE_VERSION_MISSING",
            "raw_row_count": 1,
            "identified_group_count": 1,
        },
        {"code": "SOURCE_UNKNOWN", "raw_row_count": 1, "identified_group_count": 1},
        {"code": "UNKNOWN", "raw_row_count": 2, "identified_group_count": 1},
    ]
    encoded = json.dumps(detailed)
    assert "RAW_SECRET" not in encoded
    assert "private message" not in encoded
    assert "do not expose this detail" not in encoded


def test_cutoff_unknown_is_exact_allowlisted_and_near_codes_are_redacted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cutoff_unknown = _row("cutoff", rank=None, exclusion="CUTOFF_UNKNOWN")
    cutoff_unknown["reason_codes_json"] = '["CUTOFF_UNKNOWN"]'
    cutoff_unknown["unknown_reason"] = "CUTOFF_UNKNOWN; private draw id 115000123"
    near_code = _row("near-code", rank=None, exclusion="CUTOFF_UNKNOWN_DETAIL")
    near_code["reason_codes_json"] = '["CUTOFF_UNKNOWN_DETAIL"]'
    near_code["unknown_reason"] = "CUTOFF_UNKNOWN_DETAIL; private source note"

    result = _report(
        monkeypatch,
        [("cutoff", "v1"), ("near-code", "v1")],
        [cutoff_unknown, near_code],
        include_identities=True,
        include_blockers=True,
    )
    identities = cast(list[dict[str, object]], result["identity_dispositions"])
    by_id = {cast(str, row["strategy_id"]): row for row in identities}

    cutoff_counts = cast(
        list[dict[str, object]],
        cast(dict[str, object], by_id["cutoff"]["blockers"])["reason_counts"],
    )
    assert cutoff_counts == [
        {"code": "CUTOFF_UNKNOWN", "raw_row_count": 1, "identified_group_count": 1},
        {"code": "UNKNOWN", "raw_row_count": 1, "identified_group_count": 1},
    ]
    near_counts = cast(
        list[dict[str, object]],
        cast(dict[str, object], by_id["near-code"]["blockers"])["reason_counts"],
    )
    assert near_counts == [{"code": "UNKNOWN", "raw_row_count": 1, "identified_group_count": 1}]

    encoded = json.dumps(result)
    assert "CUTOFF_UNKNOWN_DETAIL" not in encoded
    assert "private draw id 115000123" not in encoded
    assert "private source note" not in encoded


@pytest.mark.parametrize(
    "value",
    [
        "prefixCUTOFF_UNKNOWN",
        "CUTOFF_UNKNOWNish",
        "xNO_MANIFESTerror",
        "éNO_MANIFEST",
        "nonexecution lineage withheld",
    ],
)
def test_unknown_reason_requires_complete_token_boundaries(value: str) -> None:
    codes, unclassified = coverage._blocker_evidence({"unknown_reason": value})

    assert codes == ()
    assert unclassified is True


def test_blockers_keep_run_dataset_and_version_groups_separate_and_sorted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    one = _row("same", run_id="run-a", execution="exec-a", dataset="dataset-a")
    two = _row("same", run_id="run-a", execution="exec-a", dataset="dataset-b")
    three = _row("same", version="v2", run_id="run-a", execution="exec-a", dataset="dataset-a")
    one["reason_codes_json"] = '["NO_EXPLICIT_LINEAGE"]'
    two["reason_codes_json"] = '["NO_MANIFEST"]'
    three["reason_codes_json"] = '["SOURCE_UNKNOWN"]'

    result = _report(
        monkeypatch,
        [("same", "v1"), ("same", "v2")],
        [two, three, one],
        include_identities=True,
        include_blockers=True,
    )
    identities = cast(list[dict[str, object]], result["identity_dispositions"])
    by_version = {cast(str, row["strategy_version"]): row for row in identities}
    v1_groups = cast(
        list[dict[str, object]],
        cast(dict[str, object], by_version["v1"]["blockers"])["identified_groups"],
    )
    assert [(row["dataset_identity"], row["run_id"]) for row in v1_groups] == [
        ("dataset-a", "run-a"),
        ("dataset-b", "run-a"),
    ]
    assert cast(dict[str, object], by_version["v1"]["blockers"])["identified_group_count"] == 2
    assert cast(dict[str, object], by_version["v2"]["blockers"])["reason_counts"] == [
        {"code": "SOURCE_UNKNOWN", "raw_row_count": 1, "identified_group_count": 1}
    ]
    reversed_result = _report(
        monkeypatch,
        [("same", "v1"), ("same", "v2")],
        [one, three, two],
        include_identities=True,
        include_blockers=True,
    )
    assert result == reversed_result


def test_blockers_preserve_valid_and_excluded_dispositions_and_prefix_codes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    valid = _row("valid")
    valid["unknown_reason"] = "execution lineage withheld: NO_EXPLICIT_LINEAGE"
    excluded = _row("excluded", registered=False, exclusion="SOURCE_UNKNOWN")
    excluded["reason_codes_json"] = '["SOURCE_UNKNOWN"]'
    result = _report(
        monkeypatch,
        [("valid", "v1"), ("excluded", "v1")],
        [excluded, valid],
        include_identities=True,
        include_blockers=True,
    )
    rows = cast(list[dict[str, object]], result["identity_dispositions"])
    by_id = {cast(str, row["strategy_id"]): row for row in rows}
    assert by_id["valid"]["disposition"] == "COVERED"
    assert by_id["excluded"]["disposition"] == "RANKING_EXCLUDED"
    valid_reasons = cast(
        list[dict[str, object]],
        cast(dict[str, object], by_id["valid"]["blockers"])["reason_counts"],
    )
    assert valid_reasons == [
        {"code": "EXECUTION_LINEAGE_WITHHELD", "raw_row_count": 1, "identified_group_count": 1},
        {"code": "NO_EXPLICIT_LINEAGE", "raw_row_count": 1, "identified_group_count": 1},
    ]
    assert (
        cast(
            list[dict[str, object]],
            cast(dict[str, object], by_id["valid"]["blockers"])["reason_counts"],
        )[-1]["code"]
        != "UNKNOWN"
    )


def test_blockers_require_identity_flag_and_do_not_change_dispositions(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _install_inventory(monkeypatch, [("excluded", "v1"), ("missing", "v1")])
    rows = [_row("excluded", registered=False, exclusion="SOURCE_UNKNOWN")]
    baseline = coverage._lottery_report(
        "BIG_LOTTO",
        cast(list[object], rows),
        False,
        snapshot_sha256="a" * 64,
        tool_revision="b" * 40,
        all_exclusions=(),
    )
    detailed = coverage._lottery_report(
        "BIG_LOTTO",
        cast(list[object], rows),
        False,
        snapshot_sha256="a" * 64,
        tool_revision="b" * 40,
        all_exclusions=(),
        include_identities=True,
        include_blockers=True,
    )
    for key, value in baseline.items():
        assert detailed[key] == value
    snapshot_path = tmp_path / "snapshot.json"
    snapshot_path.write_text('{"rankings":{}}', encoding="utf-8")
    with pytest.raises(SystemExit) as error:
        coverage.main(["--snapshot", str(snapshot_path), "--include-blockers"])
    assert error.value.code == 2
    assert "requires --include-identities" in capsys.readouterr().err


def test_identity_output_is_opt_in_and_stably_sorted(monkeypatch: pytest.MonkeyPatch) -> None:
    identities = [("zeta", "v1"), ("alpha", "v2"), ("alpha", "v1")]
    rows = [_row("zeta"), _row("alpha", version="v1")]

    default = _report(monkeypatch, identities, rows)
    assert "identity_dispositions" not in default

    detailed = _report(monkeypatch, identities, rows, include_identities=True)
    detail_rows = cast(list[dict[str, object]], detailed["identity_dispositions"])
    assert [
        (row["lottery_type"], row["strategy_id"], row["strategy_version"]) for row in detail_rows
    ] == [
        ("BIG_LOTTO", "alpha", "v1"),
        ("BIG_LOTTO", "alpha", "v2"),
        ("BIG_LOTTO", "zeta", "v1"),
    ]
    assert [row["disposition"] for row in detail_rows] == [
        "COVERED",
        "VERSION_MISMATCH",
        "COVERED",
    ]
    assert [row["valid_result_group_count"] for row in detail_rows] == [1, 0, 1]
    assert detail_rows[1]["failure_reasons"] == ["VERSION_MISMATCH"]


def test_identity_rows_are_independent_of_snapshot_input_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    identities = [("a", "v1"), ("b", "v1"), ("c", "v1")]
    rows = [_row("a"), _row("b", rank=None, rate=None), _row("c", version="v2")]

    forward = _report(monkeypatch, identities, rows, include_identities=True)
    reverse = _report(monkeypatch, identities, list(reversed(rows)), include_identities=True)

    assert forward == reverse
    details = cast(list[dict[str, object]], forward["identity_dispositions"])
    dispositions = cast(dict[str, int], forward["denominator_dispositions"])
    assert sum(dispositions.values()) == forward["executable_binding_denominator"]
    assert (
        sum(count for key, count in dispositions.items() if key != "POLICY_EXCLUDED")
        == forward["policy_denominator"]
    )
    assert len(details) == forward["executable_binding_denominator"]


def test_same_strategy_identity_is_scoped_to_each_lottery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    identities = [("shared", "v1")]
    rows = [_row("shared")]
    _install_inventory(monkeypatch, identities)

    big = coverage._lottery_report(
        "BIG_LOTTO",
        cast(list[object], rows),
        False,
        snapshot_sha256="a" * 64,
        tool_revision="b" * 40,
        all_exclusions=(),
        include_identities=True,
    )
    daily = coverage._lottery_report(
        "DAILY_539",
        cast(list[object], rows),
        False,
        snapshot_sha256="a" * 64,
        tool_revision="b" * 40,
        all_exclusions=(),
        include_identities=True,
    )

    big_row = cast(list[dict[str, object]], big["identity_dispositions"])[0]
    daily_row = cast(list[dict[str, object]], daily["identity_dispositions"])[0]
    assert big_row["lottery_type"] == "BIG_LOTTO"
    assert daily_row["lottery_type"] == "DAILY_539"
    assert big_row["strategy_id"] == daily_row["strategy_id"] == "shared"


def test_policy_exclusion_wrong_version_empty_input_and_zero_success_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exclusion = coverage.Exclusion("BIG_LOTTO", "excluded", "v1", "Owner policy")
    identities = [("excluded", "v1"), ("zero", "v1"), ("wrong", "v1")]
    rows = [_row("zero", successes=0, rate=0.0), _row("wrong", version="v2")]
    result = _report(
        monkeypatch,
        identities,
        rows,
        (exclusion,),
        include_identities=True,
    )
    detail_rows = cast(list[dict[str, object]], result["identity_dispositions"])
    by_id = {cast(str, row["strategy_id"]): row for row in detail_rows}

    assert by_id["excluded"]["disposition"] == "POLICY_EXCLUDED"
    assert by_id["excluded"]["failure_reasons"] == ["POLICY_EXCLUDED"]
    assert by_id["zero"]["disposition"] == "COVERED"
    assert by_id["zero"]["valid_result_group_count"] == 1
    assert by_id["wrong"]["disposition"] == "VERSION_MISMATCH"
    assert by_id["wrong"]["failure_reasons"] == ["VERSION_MISMATCH"]

    empty = _report(
        monkeypatch,
        [("empty", "v1")],
        [],
        include_identities=True,
    )
    empty_row = cast(list[dict[str, object]], empty["identity_dispositions"])[0]
    assert empty_row["disposition"] == "NO_SNAPSHOT_ROW"
    assert empty_row["valid_result_group_count"] == 0
    assert empty_row["failure_reasons"] == ["NO_SNAPSHOT_ROW"]


def test_conflicting_group_and_another_valid_group_cover_identity_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        _row("mixed"),
        _row("mixed", successes=2, rate=0.2),
        _row("mixed", execution="exec-v2", dataset="dataset-v2", run_id="run-v2"),
    ]
    result = _report(monkeypatch, [("mixed", "v1")], rows, include_identities=True)

    assert result["valid_covered_identities"] == 1
    assert result["conflicting_groups"] == 1
    row = cast(list[dict[str, object]], result["identity_dispositions"])[0]
    assert row["disposition"] == "COVERED"
    assert row["valid_result_group_count"] == 1
    assert row["result_group_count"] == 2
    assert row["failure_reasons"] == ["CONFLICTING_GROUP_VALUES"]


def test_distinct_ticket_sequences_are_separate_from_coverage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = _row("first")
    second = _row("second")
    first["ticket_sequence_fingerprint"] = second["ticket_sequence_fingerprint"] = "same"
    identities = [("first", "v1"), ("second", "v1")]
    result = _report(monkeypatch, identities, [first, second])
    assert result["valid_covered_identities"] == 2
    assert result["distinct_ticket_sequences"] == 1
    second.pop("ticket_sequence_fingerprint")
    result = _report(monkeypatch, identities, [first, second])
    assert result["valid_covered_identities"] == 2
    assert result["distinct_ticket_sequences"] is None
    assert result["ranked_rows_without_ticket_fingerprint"] == 1
