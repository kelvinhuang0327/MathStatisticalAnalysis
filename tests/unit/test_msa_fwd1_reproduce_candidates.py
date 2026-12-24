from __future__ import annotations

import json
from pathlib import Path
from typing import cast

import pytest
from tools.msa_fwd1_reproduce_candidates import (
    Fwd1EvidenceError,
    load_manifest,
    verify_manifest,
)

_MANIFEST_PATH = (
    Path(__file__).resolve().parents[2]
    / "docs/research/fwd1-near-significant-candidates-v1.json"
)


def test_frozen_candidate_manifest_matches_full_snapshot_selection() -> None:
    manifest = load_manifest(_MANIFEST_PATH)
    candidates = cast(list[dict[str, object]], manifest["candidates"])
    snapshot = cast(dict[str, object], manifest["snapshot"])
    input_files = cast(list[dict[str, object]], snapshot["input_files"])

    assert manifest["candidate_count"] == len(candidates) == 9
    assert {
        cast(str, item["lottery_type"]): item["selected_row_count"] for item in input_files
    } == {"BIG_LOTTO": 0, "DAILY_539": 8, "POWER_LOTTO": 1}
    assert {
        lottery: sum(candidate["lottery_type"] == lottery for candidate in candidates)
        for lottery in ("BIG_LOTTO", "DAILY_539", "POWER_LOTTO")
    } == {"BIG_LOTTO": 0, "DAILY_539": 8, "POWER_LOTTO": 1}
    source_commit = cast(
        dict[str, object], manifest["reproduction_contract"]
    )["program_commit"]
    selection_ends = cast(dict[str, object], manifest["selection_end_draw_ids"])
    assert all(candidate["program_commit"] == source_commit for candidate in candidates)
    assert all(candidate["seed"] is None for candidate in candidates)
    for candidate in candidates:
        selection = cast(dict[str, object], candidate["selection"])
        lottery_type = cast(str, candidate["lottery_type"])
        adjusted_p = selection["within_group_adjusted_p"]
        assert selection["source_ranking_scope"] == "FULL"
        assert isinstance(adjusted_p, (int, float)) and adjusted_p < 0.05
        assert selection["selection_end_draw_id"] == selection_ends[lottery_type]
        assert candidate["strategy_id"]
        assert candidate["strategy_version"]
        ticket_count = candidate["ticket_count"]
        assert isinstance(ticket_count, int) and ticket_count >= 1
        assert candidate["parameters"]
        assert candidate["success_definition"]
        assert candidate["exact_random_baseline"]


def test_manifest_content_hash_rejects_a_changed_candidate_field() -> None:
    original = load_manifest(_MANIFEST_PATH)
    changed = json.loads(json.dumps(original, ensure_ascii=False, allow_nan=False))
    changed_candidates = cast(list[dict[str, object]], changed["candidates"])
    first_parameters = cast(dict[str, object], changed_candidates[0]["parameters"])
    minimum_history_draws = first_parameters["minimum_history_draws"]
    assert isinstance(minimum_history_draws, int)
    first_parameters["minimum_history_draws"] = minimum_history_draws + 1

    with pytest.raises(Fwd1EvidenceError, match="content_sha256 mismatch"):
        verify_manifest(changed)
