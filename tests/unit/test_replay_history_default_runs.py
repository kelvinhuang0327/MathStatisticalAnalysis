from __future__ import annotations

from lottolab.infrastructure.persistence.replay_history_default_runs import (
    ACTIVE_RULE,
    NEWEST_RULE,
    resolve_default_runs,
)


def test_resolves_active_execution_and_latest_run_without_decision() -> None:
    candidates = [
        ("active", "strategy-a", "v1", "2026-01-01", "execution-1"),
        ("newer", "strategy-a", "v1", "2026-02-01", "execution-2"),
        ("old", "strategy-b", "v2", "2026-01-01", "execution-3"),
        ("new", "strategy-b", "v2", "2026-02-01", "execution-4"),
    ]
    decisions = [
        ("strategy-a", "v1", "ACTIVATE", "execution-1", None),
    ]

    result = resolve_default_runs(candidates, decisions)

    assert result == {
        ("strategy-a", "v1"): ("active", ACTIVE_RULE),
        ("strategy-b", "v2"): ("new", NEWEST_RULE),
    }


def test_retired_prefix_is_not_treated_as_an_execution_version() -> None:
    candidates = [("run", "strategy", "v1", "2026-01-01", "old")]
    decisions = [
        ("strategy", "v1", "ACTIVATE", "old", None),
        ("strategy", "v1", "SUPERSEDE", "old", "retired-before-terminal:old"),
    ]

    assert resolve_default_runs(candidates, decisions) == {}
