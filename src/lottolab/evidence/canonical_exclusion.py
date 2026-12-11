"""Canonical-evidence exclusion rule for non-recomputable strategies.

A strategy may enter canonical strategy-evaluation evidence only when its
output can be recomputed from this repository and reproduced exactly:

- the formula (method implementation) lives in the repo,
- the feature definition and hyperparameters are declared, and
- the computation is deterministic or runs under a declared fixed seed
  policy (unseeded donor randomness such as ``Math.random`` is excluded).

Ledger-replay ML strategies whose formula, features, or hyperparameters are
not in the repo (only retained outputs/hashes can be checked) and unseeded
donor adapters therefore stay descriptive-only: they are marked
``EXCLUDED_FROM_CANONICAL_EVIDENCE:<reasons>`` and must not be registered as
canonical evidence. Unknown recomputability or reproducibility is treated
the same way (fail-closed); eligibility has to be declared explicitly, it
is never inferred from retained outputs alone.

This module only classifies declarations. It creates no evidence, changes
no strategy semantics, and deletes nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol


class CanonicalExclusionReason(StrEnum):
    """Why a strategy is barred from canonical evidence."""

    FORMULA_NOT_IN_REPO = "FORMULA_NOT_IN_REPO"
    FEATURES_OR_HYPERPARAMETERS_NOT_DECLARED = (
        "FEATURES_OR_HYPERPARAMETERS_NOT_DECLARED"
    )
    UNSEEDED_NONREPRODUCIBLE = "UNSEEDED_NONREPRODUCIBLE"
    RECOMPUTABILITY_UNKNOWN = "RECOMPUTABILITY_UNKNOWN"
    REPRODUCIBILITY_UNKNOWN = "REPRODUCIBILITY_UNKNOWN"


class CanonicalEvidenceExclusionError(ValueError):
    """Raised when excluded strategy output is offered as canonical evidence."""


def _require_non_blank(value: str, field_name: str) -> None:
    if type(value) is not str or not value.strip():
        raise ValueError(f"{field_name} must be a non-blank string")


def _require_bool_or_none(value: bool | None, field_name: str) -> None:
    if value is not None and type(value) is not bool:
        raise ValueError(f"{field_name} must be a bool or None for UNKNOWN")


@dataclass(frozen=True, slots=True)
class StrategyReproducibilityDeclaration:
    """Explicit recomputability/reproducibility facts for one strategy version.

    ``None`` means UNKNOWN and fails closed. ``seed_policy`` names the fixed
    seed / hash tie-breaking rule, or states that the computation uses no
    randomness at all; it is required whenever reproducibility is claimed.
    """

    strategy_id: str
    strategy_version: str | None
    source_kind: str
    formula_in_repo: bool | None
    features_declared: bool
    hyperparameters_declared: bool
    deterministic_or_seeded: bool | None
    seed_policy: str | None = None

    def __post_init__(self) -> None:
        _require_non_blank(self.strategy_id, "strategy_id")
        _require_non_blank(self.source_kind, "source_kind")
        if self.strategy_version is not None:
            _require_non_blank(self.strategy_version, "strategy_version")
        _require_bool_or_none(self.formula_in_repo, "formula_in_repo")
        _require_bool_or_none(self.deterministic_or_seeded, "deterministic_or_seeded")
        for field_name in ("features_declared", "hyperparameters_declared"):
            if type(getattr(self, field_name)) is not bool:
                raise ValueError(f"{field_name} must be a bool")
        if self.seed_policy is not None:
            _require_non_blank(self.seed_policy, "seed_policy")


@dataclass(frozen=True, slots=True)
class CanonicalEligibility:
    """Exclusion verdict for one strategy version; descriptive, never a ranking."""

    strategy_id: str
    strategy_version: str | None
    reasons: tuple[CanonicalExclusionReason, ...]

    @property
    def eligible(self) -> bool:
        return not self.reasons

    @property
    def marker(self) -> str:
        if self.eligible:
            return "CANONICAL_EVIDENCE_ELIGIBLE"
        joined = ",".join(reason.value for reason in self.reasons)
        return f"EXCLUDED_FROM_CANONICAL_EVIDENCE:{joined}"


def assess_canonical_eligibility(
    declaration: StrategyReproducibilityDeclaration,
) -> CanonicalEligibility:
    """Classify a declaration; anything not explicitly proven is excluded."""
    reasons: list[CanonicalExclusionReason] = []
    if declaration.formula_in_repo is False:
        reasons.append(CanonicalExclusionReason.FORMULA_NOT_IN_REPO)
    elif declaration.formula_in_repo is None:
        reasons.append(CanonicalExclusionReason.RECOMPUTABILITY_UNKNOWN)
    if not (declaration.features_declared and declaration.hyperparameters_declared):
        reasons.append(
            CanonicalExclusionReason.FEATURES_OR_HYPERPARAMETERS_NOT_DECLARED
        )
    if declaration.deterministic_or_seeded is False:
        reasons.append(CanonicalExclusionReason.UNSEEDED_NONREPRODUCIBLE)
    elif declaration.deterministic_or_seeded is None or declaration.seed_policy is None:
        # A reproducibility claim without a named seed/determinism policy is
        # unverifiable, so it fails closed exactly like an unknown.
        reasons.append(CanonicalExclusionReason.REPRODUCIBILITY_UNKNOWN)
    return CanonicalEligibility(
        strategy_id=declaration.strategy_id,
        strategy_version=declaration.strategy_version,
        reasons=tuple(reasons),
    )


def require_canonical_evidence_eligible(
    declaration: StrategyReproducibilityDeclaration,
) -> CanonicalEligibility:
    """Return the verdict, or raise if the strategy is excluded."""
    verdict = assess_canonical_eligibility(declaration)
    if not verdict.eligible:
        raise CanonicalEvidenceExclusionError(
            f"{declaration.strategy_id} is {verdict.marker}; non-recomputable or "
            "non-reproducible strategy output must not enter canonical evidence"
        )
    return verdict


class ReplayInventoryFacts(Protocol):
    """Structural subset of a replay-inventory item used by this rule."""

    @property
    def strategy_id(self) -> str: ...

    @property
    def strategy_version(self) -> str | None: ...

    @property
    def source_kind(self) -> str: ...

    @property
    def reconstructable(self) -> bool | None: ...


def declaration_from_inventory_item(
    item: ReplayInventoryFacts,
    *,
    formula_in_repo: bool | None = None,
    features_declared: bool = False,
    hyperparameters_declared: bool = False,
    deterministic_or_seeded: bool | None = None,
    seed_policy: str | None = None,
) -> StrategyReproducibilityDeclaration:
    """Build a declaration from inventory facts plus explicit declarations.

    Retained replay outputs never prove recomputability: an inventory item
    known to be non-reconstructable (for example ledger-replay ML whose
    formula is outside the repo) cannot be overridden into eligibility.
    """
    if item.reconstructable is False:
        if formula_in_repo is True:
            raise ValueError(
                "a non-reconstructable inventory item cannot declare "
                "formula_in_repo=True; retained outputs are not recomputable"
            )
        formula_in_repo = False
    return StrategyReproducibilityDeclaration(
        strategy_id=item.strategy_id,
        strategy_version=item.strategy_version,
        source_kind=item.source_kind,
        formula_in_repo=formula_in_repo,
        features_declared=features_declared,
        hyperparameters_declared=hyperparameters_declared,
        deterministic_or_seeded=deterministic_or_seeded,
        seed_policy=seed_policy,
    )
