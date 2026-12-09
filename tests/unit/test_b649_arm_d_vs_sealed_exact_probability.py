"""Focused unit tests for b649_arm_d_vs_sealed_exact_probability module."""

from __future__ import annotations

import hashlib
import json
from fractions import Fraction
from pathlib import Path
from typing import cast
from unittest.mock import patch

import pytest

from lottolab.application.b649_sealed_geometry_portfolio import (
    SEALED_GEOMETRY_PORTFOLIOS,
    canonical_portfolio_sha256,
    verify_sealed_geometry_portfolio,
)
from lottolab.research import b649_arm_d_vs_sealed_exact_probability as research_module
from lottolab.research.b649_arm_d_vs_sealed_exact_probability import (
    EXPECTED_ARCHIVE_ROW_COUNT,
    EXPECTED_SEALED_PROBABILITY_K10,
    EXPECTED_SEALED_PROBABILITY_K20,
    FROZEN_V1_FRONTIER_LOCATOR,
    FROZEN_V1_FRONTIER_SHA256,
    FROZEN_V1_SOURCE_ID_K10,
    FROZEN_V1_SOURCE_ID_K20,
    FROZEN_V1_SOURCE_RECORDED_SHA256_K10,
    FROZEN_V1_SOURCE_RECORDED_SHA256_K20,
    LABEL_SUCCESS,
    PRIMARY_K,
    SEALED_INPUT_LOCATOR,
    SEALED_INPUT_SHA256,
    SECONDARY_K,
    TOTAL_OUTCOME_SPACE,
    InconclusiveGateError,
    default_frozen_v1_frontier_path,
    default_sealed_input_path,
    evaluate_arm_d_stream,
    generate_markdown_report,
    load_frozen_arm_d_archive,
    load_frozen_v1_portfolio,
    load_frozen_v1_source_identity,
    verify_evaluator_content_sha256,
    verify_frozen_v1_frontier_file,
    verify_production_sealed_portfolios,
    verify_sealed_input_file,
    verify_upstream_authority_file,
)
from lottolab.research.b649_official_any_prize_exact import DrawMasks, all_main_draw_masks


@pytest.fixture(scope="module")
def shared_draws() -> DrawMasks:
    return all_main_draw_masks(49, 6)


def _frontier_fixture_with_expected_sha(tmp_path: Path, raw: object) -> tuple[Path, str]:
    path = tmp_path / "frontier_reconciliation.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return path, digest


def test_frozen_v1_frontier_authority_exists_and_sha_matches() -> None:
    assert FROZEN_V1_FRONTIER_LOCATOR == (
        "docs/research/matrix-native-results/"
        "b649-official-any-prize-frontier-reconciliation-r1/frontier_reconciliation.json"
    )
    assert ".task-data" not in FROZEN_V1_FRONTIER_LOCATOR
    path = default_frozen_v1_frontier_path()
    assert path.is_file(), f"Frozen v1 frontier artifact absent: {path}"
    assert hashlib.sha256(path.read_bytes()).hexdigest() == FROZEN_V1_FRONTIER_SHA256
    assert verify_frozen_v1_frontier_file() == path


def test_frozen_v1_k10_source_identity_and_portfolio_are_exact() -> None:
    source = load_frozen_v1_source_identity(PRIMARY_K)
    assert source["SOURCE_ID"] == FROZEN_V1_SOURCE_ID_K10
    assert source["SOURCE_RECORDED_SHA256"] == FROZEN_V1_SOURCE_RECORDED_SHA256_K10
    tickets = cast(list[list[int]], source["SOURCE_TICKETS"])
    assert canonical_portfolio_sha256(tickets) == FROZEN_V1_SOURCE_RECORDED_SHA256_K10
    assert load_frozen_v1_portfolio(PRIMARY_K) == tuple(tuple(ticket) for ticket in tickets)


def test_frozen_v1_k20_source_identity_and_portfolio_are_exact() -> None:
    source = load_frozen_v1_source_identity(SECONDARY_K)
    assert source["SOURCE_ID"] == FROZEN_V1_SOURCE_ID_K20
    assert source["SOURCE_RECORDED_SHA256"] == FROZEN_V1_SOURCE_RECORDED_SHA256_K20
    tickets = cast(list[list[int]], source["SOURCE_TICKETS"])
    assert canonical_portfolio_sha256(tickets) == FROZEN_V1_SOURCE_RECORDED_SHA256_K20
    assert load_frozen_v1_portfolio(SECONDARY_K) == tuple(tuple(ticket) for ticket in tickets)


def test_frozen_v1_frontier_missing_authority_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(InconclusiveGateError, match="absent"):
        verify_frozen_v1_frontier_file(tmp_path / "missing.json")


def test_frozen_v1_frontier_tampered_sha_fails_closed(tmp_path: Path) -> None:
    tampered = tmp_path / "tampered.json"
    tampered.write_bytes(default_frozen_v1_frontier_path().read_bytes() + b"\n")
    with pytest.raises(InconclusiveGateError, match="mismatch"):
        verify_frozen_v1_frontier_file(tampered)


def test_frozen_v1_frontier_malformed_json_fails_closed(tmp_path: Path) -> None:
    tampered = tmp_path / "malformed.json"
    tampered.write_text("{", encoding="utf-8")
    digest = hashlib.sha256(tampered.read_bytes()).hexdigest()
    with (
        patch.object(research_module, "FROZEN_V1_FRONTIER_SHA256", digest),
        pytest.raises(InconclusiveGateError, match="Malformed"),
    ):
        load_frozen_v1_source_identity(PRIMARY_K, tampered)


def test_frozen_v1_frontier_missing_candidates_fails_closed(tmp_path: Path) -> None:
    raw = json.loads(default_frozen_v1_frontier_path().read_text(encoding="utf-8"))
    del raw["CANDIDATE_IDENTITIES"]
    frontier, digest = _frontier_fixture_with_expected_sha(tmp_path, raw)
    with (
        patch.object(research_module, "FROZEN_V1_FRONTIER_SHA256", digest),
        pytest.raises(InconclusiveGateError, match="CANDIDATE_IDENTITIES"),
    ):
        load_frozen_v1_source_identity(PRIMARY_K, frontier)


def test_frozen_v1_frontier_malformed_source_identities_fails_closed(tmp_path: Path) -> None:
    raw = json.loads(default_frozen_v1_frontier_path().read_text(encoding="utf-8"))
    raw["CANDIDATE_IDENTITIES"][0]["SOURCE_IDENTITIES"] = "not-a-list"
    frontier, digest = _frontier_fixture_with_expected_sha(tmp_path, raw)
    with (
        patch.object(research_module, "FROZEN_V1_FRONTIER_SHA256", digest),
        pytest.raises(InconclusiveGateError, match="SOURCE_IDENTITIES"),
    ):
        load_frozen_v1_source_identity(PRIMARY_K, frontier)


def test_frozen_v1_source_identity_non_unique_match_fails_closed(tmp_path: Path) -> None:
    raw = json.loads(default_frozen_v1_frontier_path().read_text(encoding="utf-8"))
    for candidate in raw["CANDIDATE_IDENTITIES"]:
        if candidate["K"] == PRIMARY_K:
            candidate["SOURCE_IDENTITIES"].append(
                dict(
                    next(
                        source
                        for source in candidate["SOURCE_IDENTITIES"]
                        if source.get("SOURCE_ID") == FROZEN_V1_SOURCE_ID_K10
                    )
                )
            )
            break
    frontier, digest = _frontier_fixture_with_expected_sha(tmp_path, raw)
    with (
        patch.object(research_module, "FROZEN_V1_FRONTIER_SHA256", digest),
        pytest.raises(InconclusiveGateError, match="must be unique"),
    ):
        load_frozen_v1_source_identity(PRIMARY_K, frontier)


@pytest.mark.parametrize("field", ["SOURCE_ID", "SOURCE_RECORDED_SHA256"])
def test_frozen_v1_wrong_source_identity_fails_closed(tmp_path: Path, field: str) -> None:
    raw = json.loads(default_frozen_v1_frontier_path().read_text(encoding="utf-8"))
    for candidate in raw["CANDIDATE_IDENTITIES"]:
        if candidate["K"] == PRIMARY_K:
            source = next(
                source
                for source in candidate["SOURCE_IDENTITIES"]
                if source.get("SOURCE_ID") == FROZEN_V1_SOURCE_ID_K10
            )
            source[field] = "0" * 64
            break
    frontier, digest = _frontier_fixture_with_expected_sha(tmp_path, raw)
    with (
        patch.object(research_module, "FROZEN_V1_FRONTIER_SHA256", digest),
        pytest.raises(InconclusiveGateError, match="matched 0 records"),
    ):
        load_frozen_v1_source_identity(PRIMARY_K, frontier)


def test_frozen_v1_baseline_does_not_follow_current_v7_portfolios() -> None:
    assert not hasattr(research_module, "SEALED_GEOMETRY_PORTFOLIOS")
    current_k10 = SEALED_GEOMETRY_PORTFOLIOS[PRIMARY_K]
    current_k20 = SEALED_GEOMETRY_PORTFOLIOS[SECONDARY_K]
    verify_sealed_geometry_portfolio(current_k10)
    verify_sealed_geometry_portfolio(current_k20)
    assert current_k10.portfolio_sha256 == (
        "13b1126d5b26ce44c9aba24670142eeab49f4a4b51aaf3bbabe7a7f1659ac673"
    )
    assert current_k20.portfolio_sha256 == (
        "eaed652900d101881b678a1515d2a366bff9de6723dbec2ec9c82fe0d0d7844c"
    )
    assert current_k10.official_any_prize_probability == Fraction(536005, 1827672)
    assert current_k20.official_any_prize_probability == Fraction(1864666, 3579191)
    assert current_k10.official_any_prize_probability != EXPECTED_SEALED_PROBABILITY_K10
    assert current_k20.official_any_prize_probability != EXPECTED_SEALED_PROBABILITY_K20


def test_default_sealed_input_exists_and_sha_matches() -> None:
    assert SEALED_INPUT_LOCATOR == (
        "docs/research/b649-arm-d-vs-sealed-outcome-free-exact-probability-r1-input.json"
    )
    path = default_sealed_input_path()
    assert path.is_file(), f"Default sealed input file absent: {path}"
    raw_bytes = path.read_bytes()
    computed = hashlib.sha256(raw_bytes).hexdigest()
    assert computed == SEALED_INPUT_SHA256
    # Also verify helper function directly
    verified_path = verify_sealed_input_file()
    assert verified_path == path
    # And backward compatibility alias
    assert verify_upstream_authority_file() == path


def test_verify_sealed_input_file_fails_on_missing(tmp_path: Path) -> None:
    with pytest.raises(InconclusiveGateError, match="absent"):
        verify_sealed_input_file(tmp_path / "nonexistent.json")


def test_verify_sealed_input_file_fails_on_tampered(tmp_path: Path) -> None:
    tampered = tmp_path / "tampered.json"
    tampered.write_text('{"bad": "data"}', encoding="utf-8")
    with pytest.raises(InconclusiveGateError, match="mismatch"):
        verify_sealed_input_file(tampered)


def test_verify_evaluator_content_sha256_success() -> None:
    verify_evaluator_content_sha256()
    assert research_module.evaluate_portfolio.__module__ == (
        "lottolab.research.b649_official_any_prize_exact_frozen"
    )


def test_verify_evaluator_content_sha256_fails_on_mismatch(tmp_path: Path) -> None:
    tampered = tmp_path / "eval.py"
    tampered.write_text("# tampered code\n", encoding="utf-8")
    with pytest.raises(InconclusiveGateError, match="mismatch"):
        verify_evaluator_content_sha256(tampered)


def test_verify_production_sealed_portfolios_reproduce_exact_probabilities(
    shared_draws: DrawMasks,
) -> None:
    probs = verify_production_sealed_portfolios(draws=shared_draws)
    assert probs[PRIMARY_K] == EXPECTED_SEALED_PROBABILITY_K10
    assert probs[SECONDARY_K] == EXPECTED_SEALED_PROBABILITY_K20


def test_load_frozen_arm_d_archive_contract() -> None:
    target_draws, portfolios = load_frozen_arm_d_archive()

    assert len(target_draws) == EXPECTED_ARCHIVE_ROW_COUNT
    assert len(portfolios[PRIMARY_K]) == EXPECTED_ARCHIVE_ROW_COUNT
    assert len(portfolios[SECONDARY_K]) == EXPECTED_ARCHIVE_ROW_COUNT

    # Validate structure of loaded portfolios
    for k in (PRIMARY_K, SECONDARY_K):
        for p in portfolios[k]:
            assert len(p) == k
            assert len(set(p)) == k
            for ticket in p:
                assert len(ticket) == 6
                assert sorted(ticket) == list(ticket)
                assert all(1 <= n <= 49 for n in ticket)
                assert len(set(ticket)) == 6


def test_target_sequences_match() -> None:
    target_draws, _ = load_frozen_arm_d_archive()
    assert len(target_draws) == EXPECTED_ARCHIVE_ROW_COUNT
    assert target_draws[0] == "97000098"
    assert target_draws[-1] == "115000089"
    assert all(isinstance(t, str) and len(t) > 0 for t in target_draws)


def test_load_frozen_arm_d_archive_fails_on_target_divergence(tmp_path: Path) -> None:
    raw = json.loads(default_sealed_input_path().read_text(encoding="utf-8"))
    # Corrupt target draws by dropping one row
    raw["target_draws"] = raw["target_draws"][:-1]

    tampered = tmp_path / "tampered.json"
    tampered.write_text(json.dumps(raw), encoding="utf-8")

    patch_target = (
        "lottolab.research.b649_arm_d_vs_sealed_exact_probability.verify_sealed_input_file"
    )
    with (
        patch(patch_target, return_value=tampered),
        pytest.raises(InconclusiveGateError, match=r"diverges|mismatch"),
    ):
        load_frozen_arm_d_archive(tampered)


def test_no_forbidden_outcome_fields_in_sealed_input() -> None:
    path = default_sealed_input_path()
    raw_bytes = path.read_bytes()
    raw = json.loads(raw_bytes.decode("utf-8"))

    assert set(raw.keys()) == {
        "schema_version",
        "task_id",
        "source_authority",
        "target_draws",
        "portfolios",
    }
    assert set(raw["source_authority"].keys()) == {
        "branch2_commit",
        "branch2_tree",
        "branch2_result_sha256",
    }
    assert set(raw["portfolios"].keys()) == {"10", "20"}

    # Exhaustive substring scan for forbidden outcome signals
    raw_text_lower = raw_bytes.decode("utf-8").lower()
    forbidden_terms = (
        "winning",
        "official_result",
        "hit_count",
        "winner",
        "prize",
        "payout",
        "tier",
        "recent_window",
        "profit",
        "score",
        "draw_result",
    )
    for term in forbidden_terms:
        assert term not in raw_text_lower, f"Forbidden term '{term}' found in sealed input"


def test_evaluate_arm_d_stream_memoization_and_exact_weighting() -> None:
    # 3 identical portfolios and 1 different portfolio
    p1 = (
        (1, 2, 3, 4, 5, 6),
        (7, 8, 9, 10, 11, 12),
        (13, 14, 15, 16, 17, 18),
        (19, 20, 21, 22, 23, 24),
        (25, 26, 27, 28, 29, 30),
        (31, 32, 33, 34, 35, 36),
        (37, 38, 39, 40, 41, 42),
        (43, 44, 45, 46, 47, 48),
        (1, 7, 13, 19, 25, 31),
        (2, 8, 14, 20, 26, 32),
    )
    p2 = (
        (2, 3, 4, 5, 6, 7),
        (8, 9, 10, 11, 12, 13),
        (14, 15, 16, 17, 18, 19),
        (20, 21, 22, 23, 24, 25),
        (26, 27, 28, 29, 30, 31),
        (32, 33, 34, 35, 36, 37),
        (38, 39, 40, 41, 42, 43),
        (44, 45, 46, 47, 48, 49),
        (3, 9, 15, 21, 27, 33),
        (4, 10, 16, 22, 28, 34),
    )

    portfolios = [p1] * 1760 + [p2]
    targets = list(range(1761))
    sealed_prob = Fraction(1095245, 3734808)

    result = evaluate_arm_d_stream(
        k=10,
        portfolios=portfolios,
        target_draws=targets,
        sealed_prob=sealed_prob,
        max_workers=1,
    )

    assert result.row_count == 1761
    assert result.unique_portfolio_count == 2
    assert result.cache_hit_count == 1759
    expected_sum = (
        1760 * result.row_evaluations[0].outcome_count + result.row_evaluations[-1].outcome_count
    )
    assert result.exact_sum_arm_d_outcomes == expected_sum
    assert result.exact_mean_arm_d_probability == Fraction(
        result.exact_sum_arm_d_outcomes, 1761 * TOTAL_OUTCOME_SPACE
    )
    assert result.exact_delta == result.exact_mean_arm_d_probability - sealed_prob


def test_generate_markdown_report_formatting() -> None:
    fake_result = {
        "task_id": "TEST_TASK",
        "method_version": "1.0.0",
        "authorities": {
            "sealed_input_locator": "docs/research/test-input.json",
            "sealed_input_sha256": "testsha123456",
            "branch2_upstream_commit": "abc1",
            "branch2_upstream_tree": "abc2",
            "branch2_upstream_sha256": "abc3",
            "production_authority_commit": "prod1",
            "evaluator_content_sha256": "eval1",
        },
        "model": {
            "model_identity": "BIG_LOTTO_UNIFORM_FAIR_DRAW",
            "outcome_space_exact_count": 601304088,
            "total_main_draws": 13983816,
            "special_count": 43,
            "event_definition": "OFFICIAL_ANY_PRIZE",
            "evaluation_method": "MAIN_DRAW_COLLAPSED_EXACT_SPECIAL_UNION",
        },
        "gates": {
            "primary_result_label": LABEL_SUCCESS,
            "secondary_k20_description": "EXACT_GEOMETRY_ADVANTAGE_AT_K20",
            "exact_tie": False,
            "k10_delta_positive": True,
            "k20_delta_positive": True,
            "all_identity_checks_passed": True,
            "reproduction_oracle_passed": True,
        },
        "k10": {
            "k": 10,
            "row_count": 1761,
            "unique_portfolio_count": 1761,
            "cache_hit_count": 0,
            "exact_production_probability": "1095245/3734808",
            "exact_sum_arm_d_outcomes": 123456789,
            "exact_mean_arm_d_probability": "123/456",
            "exact_delta": "1/1000",
            "decimal_production_probability": 0.2932,
            "decimal_mean_arm_d_probability": 0.2942,
            "decimal_delta": 0.001,
            "row_outcomes_sha256": "deadbeef",
        },
        "k20": {
            "k": 20,
            "row_count": 1761,
            "unique_portfolio_count": 1761,
            "cache_hit_count": 0,
            "exact_production_probability": "44615213/85900584",
            "exact_sum_arm_d_outcomes": 987654321,
            "exact_mean_arm_d_probability": "789/1011",
            "exact_delta": "2/1000",
            "decimal_production_probability": 0.5193,
            "decimal_mean_arm_d_probability": 0.5213,
            "decimal_delta": 0.002,
            "row_outcomes_sha256": "feedface",
        },
    }

    report = generate_markdown_report(fake_result)
    assert LABEL_SUCCESS in report
    assert "CONFIRMATORY_OOS_SUCCESS" in report
    assert "PREDICTIVE_EDGE" in report
    assert "1095245/3734808" in report
    assert "44615213/85900584" in report
    assert "docs/research/test-input.json" in report
    assert "testsha123456" in report
