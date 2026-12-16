# pyright: reportPrivateUsage=false
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, cast

import pytest
from tools import msa_inventory_ranking_coverage as coverage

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
    ) -> tuple[tuple[Any, ...], dict[str, dict[str, str]]]:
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
    include_identities: bool = False,
) -> dict[str, object]:
    _install_inventory(monkeypatch, identities, statuses=statuses)
    return coverage._lottery_report(
        "BIG_LOTTO",
        cast(list[object], rows),
        False,
        snapshot_sha256="a" * 64,
        tool_revision="b" * 40,
        all_exclusions=exclusions,
        include_identities=include_identities,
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
        "BIG_LOTTO", cast(list[object], rows), False, snapshot_sha256="a" * 64,
        tool_revision="b" * 40, all_exclusions=(),
    )
    daily = coverage._lottery_report(
        "DAILY_539", cast(list[object], rows), False, snapshot_sha256="a" * 64,
        tool_revision="b" * 40, all_exclusions=(),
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
            "BIG_LOTTO", [], False, snapshot_sha256="a" * 64,
            tool_revision="b" * 40, all_exclusions=(exclusion,),
        )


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

    detailed = coverage.build_report(
        snapshot, raw_bytes, include_identities=True
    )
    assert all(
        cast(dict[str, object], row)["identity_dispositions"] == []
        for row in cast(dict[str, object], detailed["lotteries"]).values()
    )


def test_cli_identity_flag_is_opt_in(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    snapshot_path = tmp_path / "snapshot.json"
    snapshot_path.write_text('{"rankings":{}}', encoding="utf-8")
    include_values: list[bool] = []

    def fake_build_report(
        _snapshot: dict[str, object],
        _raw_bytes: bytes,
        _exclusions: object,
        *,
        include_identities: bool = False,
    ) -> dict[str, object]:
        include_values.append(include_identities)
        return {"include_identities": include_identities}

    monkeypatch.setattr(coverage, "build_report", fake_build_report)
    assert coverage.main(["--snapshot", str(snapshot_path)]) == 0
    assert json.loads(capsys.readouterr().out) == {"include_identities": False}
    assert coverage.main(["--snapshot", str(snapshot_path), "--include-identities"]) == 0
    assert json.loads(capsys.readouterr().out) == {"include_identities": True}
    assert include_values == [False, True]


def test_identity_output_is_opt_in_and_stably_sorted(monkeypatch: pytest.MonkeyPatch) -> None:
    identities = [("zeta", "v1"), ("alpha", "v2"), ("alpha", "v1")]
    rows = [_row("zeta"), _row("alpha", version="v1")]

    default = _report(monkeypatch, identities, rows)
    assert "identity_dispositions" not in default

    detailed = _report(monkeypatch, identities, rows, include_identities=True)
    detail_rows = cast(list[dict[str, object]], detailed["identity_dispositions"])
    assert [
        (row["lottery_type"], row["strategy_id"], row["strategy_version"])
        for row in detail_rows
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
    assert sum(
        count for key, count in dispositions.items() if key != "POLICY_EXCLUDED"
    ) == forward["policy_denominator"]
    assert len(details) == forward["executable_binding_denominator"]


def test_same_strategy_identity_is_scoped_to_each_lottery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    identities = [("shared", "v1")]
    rows = [_row("shared")]
    _install_inventory(monkeypatch, identities)

    big = coverage._lottery_report(
        "BIG_LOTTO", cast(list[object], rows), False, snapshot_sha256="a" * 64,
        tool_revision="b" * 40, all_exclusions=(), include_identities=True,
    )
    daily = coverage._lottery_report(
        "DAILY_539", cast(list[object], rows), False, snapshot_sha256="a" * 64,
        tool_revision="b" * 40, all_exclusions=(), include_identities=True,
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
