from __future__ import annotations

import json
from pathlib import Path
from typing import cast

from tools import msa_progress as progress


def _identity(
    lottery_type: str, strategy_id: str, version: str = "v1"
) -> progress.Identity:
    return lottery_type, strategy_id, version


def _stage(
    identities: set[progress.Identity],
    tmp_path: Path,
    *,
    run_id: str = "synthetic-run",
) -> progress.StageSummary:
    return progress.StageSummary(
        tmp_path / f"{run_id}.json",
        "待匯入",
        frozenset({run_id}),
        frozenset(identities),
        {run_id: frozenset(identities)},
    )


def test_226_known_candidates_distinguish_no_original_and_exclude_blockers(
    tmp_path: Path,
) -> None:
    identities: set[progress.Identity] = {
        _identity("POWER_LOTTO", f"strategy-{index:03d}") for index in range(226)
    }
    ordered = sorted(identities)
    statuses = {
        **{identity: "SAME" for identity in ordered[:24]},
        **{identity: "NO_ORIGINAL" for identity in ordered[24:31]},
        **{identity: "UNRESOLVED" for identity in ordered[31:39]},
    }

    report = progress.build_report(
        main_commit="a" * 40,
        executable=identities,
        exclusions=set(),
        exclusion_entry_count=0,
        enabled_from_database=set(),
        imported_run_ids=set(),
        stage_summaries=[_stage(identities, tmp_path)],
        source_statuses=statuses,
    )
    row = cast(list[dict[str, object]], report["pending_files"])[0]
    assert row["source_status_counts"] == {
        "DIFFERENT": 0,
        "NO_ORIGINAL": 7,
        "SAME": 24,
        "TIE_ONLY": 0,
        "UNSEEDED": 0,
        "UNRESOLVED": 8,
        "UNREGISTERED": 187,
        "UNKNOWN": 0,
    }
    projection = cast(dict[str, object], report["pending_source_projection"])
    assert projection == {
        "status": "KNOWN_SOURCE_CONCLUSIONS_ONLY",
        "assumed_all_pending": 226,
        "registered_nonblocking_pending": 31,
        "source_blocked_pending": 8,
        "source_unregistered_pending": 187,
        "source_unknown_pending": 0,
        "imported_not_enabled": 0,
        "projected_enabled": 31,
        "projected_percent": 13.7,
        "projected_by_lottery": {
            "BIG_LOTTO": 0,
            "DAILY_539": 0,
            "POWER_LOTTO": 31,
        },
    }


def test_only_explicit_nonblocking_statuses_enter_projected_coverage(
    tmp_path: Path,
) -> None:
    identities: set[progress.Identity] = {
        _identity("BIG_LOTTO", name)
        for name in (
            "same",
            "no-original",
            "tie",
            "unseeded",
            "unknown",
            "unregistered",
            "different",
            "unresolved",
        )
    }
    statuses: dict[progress.Identity, str] = {
        _identity("BIG_LOTTO", "same"): "SAME",
        _identity("BIG_LOTTO", "no-original"): "NO_ORIGINAL",
        _identity("BIG_LOTTO", "tie"): "TIE_ONLY",
        _identity("BIG_LOTTO", "unseeded"): "UNSEEDED",
        _identity("BIG_LOTTO", "unknown"): "UNKNOWN_FROM_BAD_INPUT",
        _identity("BIG_LOTTO", "different"): "DIFFERENT",
        _identity("BIG_LOTTO", "unresolved"): "UNRESOLVED",
    }

    report = progress.build_report(
        main_commit="b" * 40,
        executable=identities,
        exclusions=set(),
        exclusion_entry_count=0,
        enabled_from_database=set(),
        imported_run_ids=set(),
        stage_summaries=[_stage(identities, tmp_path)],
        source_statuses=statuses,
    )
    row = cast(list[dict[str, object]], report["pending_files"])[0]
    counts = cast(dict[str, int], row["source_status_counts"])
    assert counts["UNKNOWN"] == 1
    assert counts["UNREGISTERED"] == 1
    assert row["source_registered_nonblocking_count"] == 4
    assert row["source_blocked_count"] == 2
    assert row["source_unregistered_count"] == 1
    assert row["source_unknown_count"] == 1
    projection = cast(dict[str, object], report["pending_source_projection"])
    assert projection["registered_nonblocking_pending"] == 4
    assert projection["projected_enabled"] == 4


def test_exclusions_enabled_duplicates_and_unknown_runs_stay_separate(
    tmp_path: Path,
) -> None:
    enabled = _identity("DAILY_539", "enabled")
    duplicate = _identity("DAILY_539", "duplicate")
    blocked = _identity("DAILY_539", "blocked")
    excluded = _identity("DAILY_539", "excluded")
    unknown_run = _identity("DAILY_539", "unknown-run")
    identities: set[progress.Identity] = {
        enabled,
        duplicate,
        blocked,
        excluded,
        unknown_run,
    }
    known = identities - {unknown_run}
    stages = [
        progress.StageSummary(
            tmp_path / "first.json",
            "待匯入",
            frozenset({"known-run"}),
            frozenset(known),
            {"known-run": frozenset(known)},
            created_at="2026-01-01T00:00:00Z",
        ),
        progress.StageSummary(
            tmp_path / "unknown.json",
            "待匯入",
            frozenset({"unknown-run-id"}),
            frozenset({unknown_run}),
            {"unknown-run-id": frozenset({unknown_run})},
            created_at="2026-01-02T00:00:00Z",
        ),
    ]
    statuses: dict[progress.Identity, str] = {
        enabled: "SAME",
        duplicate: "SAME",
        blocked: "DIFFERENT",
        excluded: "SAME",
        unknown_run: "SAME",
    }

    report = progress.build_report(
        main_commit="c" * 40,
        executable=identities,
        exclusions={excluded},
        exclusion_entry_count=1,
        enabled_from_database={enabled},
        imported_run_ids=set(),
        stage_summaries=stages,
        unknown_run_ids={"unknown-run-id"},
        source_statuses=statuses,
    )
    rows = cast(list[dict[str, object]], report["pending_files"])
    projection = cast(dict[str, object], report["pending_source_projection"])
    assert rows[0]["new_strategy_count"] == 2
    assert rows[0]["already_enabled_count"] == 1
    assert rows[0]["excluded_count"] == 1
    assert rows[1]["run_count_pending"] == 0
    assert projection["assumed_all_pending"] == 3
    assert projection["registered_nonblocking_pending"] == 2
    assert projection["source_blocked_pending"] == 1
    assert projection["projected_enabled"] == 2


def test_projected_union_deduplicates_by_full_identity_and_is_order_independent(
    tmp_path: Path,
) -> None:
    first = _identity("BIG_LOTTO", "same-name")
    second = _identity("BIG_LOTTO", "same-name", "v2")
    third = _identity("BIG_LOTTO", "other")
    first_stage = progress.StageSummary(
        tmp_path / "first.json",
        "待匯入",
        frozenset({"first"}),
        frozenset({first, second, third}),
        {"first": frozenset({first, second, third})},
        created_at="2026-01-01T00:00:00Z",
    )
    second_stage = progress.StageSummary(
        tmp_path / "second.json",
        "待匯入",
        frozenset({"second"}),
        frozenset({second, third}),
        {"second": frozenset({second, third})},
        created_at="2026-01-02T00:00:00Z",
    )
    source_statuses: dict[progress.Identity, str] = {
        first: "NO_ORIGINAL",
        second: "UNRESOLVED",
        third: "SAME",
    }

    def build(stages: list[progress.StageSummary]) -> dict[str, object]:
        return progress.build_report(
            main_commit="d" * 40,
            executable={first, second, third},
            exclusions=set(),
            exclusion_entry_count=0,
            enabled_from_database={third},
            imported_run_ids=set(),
            stage_summaries=stages,
            source_statuses=source_statuses,
        )

    forward = build([first_stage, second_stage])
    reverse = build([second_stage, first_stage])
    forward_projection = cast(dict[str, object], forward["pending_source_projection"])
    reverse_projection = cast(dict[str, object], reverse["pending_source_projection"])
    assert forward_projection == reverse_projection
    assert forward_projection["assumed_all_pending"] == 3
    assert forward_projection["registered_nonblocking_pending"] == 2
    assert forward_projection["source_blocked_pending"] == 1
    assert forward_projection["projected_enabled"] == 2


def test_missing_registry_does_not_project_unverified_pending_as_usable(
    tmp_path: Path,
) -> None:
    identity = _identity("POWER_LOTTO", "not-verified")
    report = progress.build_report(
        main_commit="e" * 40,
        executable={identity},
        exclusions=set(),
        exclusion_entry_count=0,
        enabled_from_database=set(),
        imported_run_ids=set(),
        stage_summaries=[_stage({identity}, tmp_path)],
        source_statuses=None,
    )

    projection = cast(dict[str, object], report["pending_source_projection"])
    assert projection["status"] == "UNKNOWN"
    assert projection["registered_nonblocking_pending"] == 0
    assert projection["projected_enabled"] == 0


def test_rendered_text_matches_json_source_status_projection(tmp_path: Path) -> None:
    same = _identity("BIG_LOTTO", "same")
    no_original = _identity("BIG_LOTTO", "no-original")
    blocked = _identity("BIG_LOTTO", "blocked")
    unregistered = _identity("BIG_LOTTO", "unregistered")
    identities = {same, no_original, blocked, unregistered}
    report = progress.build_report(
        main_commit="f" * 40,
        executable=identities,
        exclusions=set(),
        exclusion_entry_count=0,
        enabled_from_database={same},
        imported_run_ids=set(),
        stage_summaries=[_stage(identities, tmp_path)],
        source_statuses={
            same: "SAME",
            no_original: "NO_ORIGINAL",
            blocked: "UNRESOLVED",
        },
    )

    decoded = json.loads(json.dumps(report))
    text = progress.render_text(report)
    row = cast(list[dict[str, object]], decoded["pending_files"])[0]
    counts = cast(dict[str, int], row["source_status_counts"])
    projection = cast(dict[str, object], decoded["pending_source_projection"])
    assert counts["SAME"] == 1
    assert counts["NO_ORIGINAL"] == 1
    assert counts["UNRESOLVED"] == 1
    assert counts["UNREGISTERED"] == 1
    assert projection["assumed_all_pending"] == 4
    assert projection["registered_nonblocking_pending"] == 2
    assert projection["source_blocked_pending"] == 1
    assert projection["source_unregistered_pending"] == 1
    assert "NO_ORIGINAL 1" in text
    assert "UNRESOLVED 1" in text
    assert "UNREGISTERED 1" in text
    assert "有明確登記且不阻擋 2 組" in text
    assert "來源阻擋 1 組" in text
    assert "未登記 1 組" in text
    assert "不代表已啟用或可正式匯入" in text
