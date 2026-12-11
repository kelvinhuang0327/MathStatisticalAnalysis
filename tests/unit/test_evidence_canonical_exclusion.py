"""Canonical-evidence exclusion: non-recomputable / unseeded strategies.

Ledger-replay ML whose formula, features, or hyperparameters are not in the
repo, and unseeded donor adapters whose output cannot be reproduced, must
never enter canonical evidence. Unknown facts fail closed.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from lottolab.evidence.canonical_exclusion import (
    CanonicalEvidenceExclusionError,
    CanonicalExclusionReason,
    StrategyReproducibilityDeclaration,
    assess_canonical_eligibility,
    declaration_from_inventory_item,
    require_canonical_evidence_eligible,
)


def _declaration(
    **overrides: object,
) -> StrategyReproducibilityDeclaration:
    fields: dict[str, object] = {
        "strategy_id": "example_strategy",
        "strategy_version": "v1",
        "source_kind": "native",
        "formula_in_repo": True,
        "features_declared": True,
        "hyperparameters_declared": True,
        "deterministic_or_seeded": True,
        "seed_policy": "fixed seed 42; hash tie-breaking",
    }
    fields.update(overrides)
    return StrategyReproducibilityDeclaration(**fields)  # pyright: ignore[reportArgumentType]


def test_fully_declared_recomputable_seeded_strategy_is_eligible() -> None:
    verdict = require_canonical_evidence_eligible(_declaration())
    assert verdict.eligible
    assert verdict.reasons == ()
    assert verdict.marker == "CANONICAL_EVIDENCE_ELIGIBLE"


def test_ledger_ml_without_formula_in_repo_is_excluded() -> None:
    verdict = assess_canonical_eligibility(
        _declaration(
            source_kind="ledger_replay",
            formula_in_repo=False,
            features_declared=False,
            hyperparameters_declared=False,
        )
    )
    assert not verdict.eligible
    assert CanonicalExclusionReason.FORMULA_NOT_IN_REPO in verdict.reasons
    assert (
        CanonicalExclusionReason.FEATURES_OR_HYPERPARAMETERS_NOT_DECLARED
        in verdict.reasons
    )
    assert verdict.marker.startswith("EXCLUDED_FROM_CANONICAL_EVIDENCE:")
    with pytest.raises(CanonicalEvidenceExclusionError, match="FORMULA_NOT_IN_REPO"):
        require_canonical_evidence_eligible(
            _declaration(source_kind="ledger_replay", formula_in_repo=False)
        )


def test_unseeded_donor_strategy_is_excluded_as_nonreproducible() -> None:
    verdict = assess_canonical_eligibility(
        _declaration(
            source_kind="donor_adapter",
            deterministic_or_seeded=False,
            seed_policy=None,
        )
    )
    assert verdict.reasons == (CanonicalExclusionReason.UNSEEDED_NONREPRODUCIBLE,)


def test_unknown_facts_fail_closed() -> None:
    verdict = assess_canonical_eligibility(
        _declaration(formula_in_repo=None, deterministic_or_seeded=None, seed_policy=None)
    )
    assert CanonicalExclusionReason.RECOMPUTABILITY_UNKNOWN in verdict.reasons
    assert CanonicalExclusionReason.REPRODUCIBILITY_UNKNOWN in verdict.reasons
    assert not verdict.eligible


def test_reproducibility_claim_without_seed_policy_fails_closed() -> None:
    verdict = assess_canonical_eligibility(_declaration(seed_policy=None))
    assert verdict.reasons == (CanonicalExclusionReason.REPRODUCIBILITY_UNKNOWN,)


def test_undeclared_features_or_hyperparameters_are_excluded() -> None:
    for overrides in ({"features_declared": False}, {"hyperparameters_declared": False}):
        verdict = assess_canonical_eligibility(_declaration(**overrides))
        assert verdict.reasons == (
            CanonicalExclusionReason.FEATURES_OR_HYPERPARAMETERS_NOT_DECLARED,
        )


@dataclass(frozen=True)
class _InventoryItem:
    strategy_id: str = "ledger_ml_wave64"
    strategy_version: str | None = None
    source_kind: str = "ledger_replay"
    reconstructable: bool | None = False


def test_non_reconstructable_inventory_item_cannot_be_overridden() -> None:
    declaration = declaration_from_inventory_item(_InventoryItem())
    verdict = assess_canonical_eligibility(declaration)
    assert CanonicalExclusionReason.FORMULA_NOT_IN_REPO in verdict.reasons
    with pytest.raises(ValueError, match="non-reconstructable"):
        declaration_from_inventory_item(_InventoryItem(), formula_in_repo=True)


def test_inventory_item_without_declarations_is_excluded_by_default() -> None:
    item = _InventoryItem(reconstructable=None)
    verdict = assess_canonical_eligibility(declaration_from_inventory_item(item))
    assert not verdict.eligible
    assert CanonicalExclusionReason.RECOMPUTABILITY_UNKNOWN in verdict.reasons
    assert CanonicalExclusionReason.REPRODUCIBILITY_UNKNOWN in verdict.reasons


def test_blank_identity_fields_are_rejected() -> None:
    with pytest.raises(ValueError, match="strategy_id"):
        _declaration(strategy_id="  ")
    with pytest.raises(ValueError, match="seed_policy"):
        _declaration(seed_policy="")
