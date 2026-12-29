"""Every draw-reading entry point goes through the holdout read guard or is allow-listed.

AGENTS.md (封存保留期): only ``tools/msa_promote.py`` may read holdout draws;
experiment reads stop at the selection end, and ``deferred_selection_draw_ids``
stay unreadable this round. ``test_experiment_draw_reads_capped.py`` checks
each SQL statement's cap; this test checks the import graph one level up:

* a *loader* is a ``src/lottolab`` module whose own SQL reads a draw-outcome
  table. Each loader is guarded (calls ``visible_history``/``guard_draw_read``/
  ``assert_no_reserved_draws`` and has a test in ``_GUARD_TESTS`` proving a
  holdout read fails), delegates to a guarded loader, or is allow-listed with a
  reason;
* an *entry point* is a ``tools/*.py`` script, a ``lottolab.interfaces.cli``
  module or another ``src`` module runnable with ``python -m``. One that reads
  draw tables itself or imports (directly or transitively) an allow-listed
  loader must be listed below,
  either as guarded (its own guard call plus a test) or allow-listed with a
  reason. One that reads draws only through guarded loaders is guarded by them.

A new reader therefore fails here until someone decides which it is.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_GUARD_TESTS = "tests/unit/test_holdout_read_guard.py"
_PROMOTION_ENTRY_POINT = "tools/msa_promote.py"

_DRAW_TABLE = re.compile(
    r"\b(?:FROM|JOIN)\s+(?:\w+\.)?(?:draws|source_draws|historical_draw_snapshot|lottery_draw"
    r"|lottery_draw_number|research_draw_bindings|draws_big_lotto_canonical_main)\b"
)
_GUARD_CALL = re.compile(r"\b(?:visible_history|guard_draw_read|assert_no_reserved_draws)\(")
_PROMOTION_REQUEST = re.compile(
    r"mode\s*=\s*DrawReadMode\.PROMOTION\b|DrawReadMode\(\s*[\"']promotion[\"']\s*\)"
)

_FORWARD = (
    "forward pipeline: issues, seals or settles pre-draw forecasts for draws after the "
    "switch date from published history; not a research or report read"
)
_INGEST = (
    "draw-data maintenance (official ingestion, reconciliation, integrity or migration): "
    "must compare every stored draw with its source; produces no strategy results"
)
_SCHEDULE = "draw schedule / future-draw identity authority: draw IDs and dates, not outcomes"
_ARCHIVE = (
    "read-only view of sealed, archived standard replays for the product's history and "
    "ranking pages; the current boundary of these archives was kept by the Owner (#699 "
    "option D)"
)

# Schema modules mention draw tables in DDL and migrations only.
_SCHEMA_ONLY = frozenset(
    {
        "lottolab.infrastructure.persistence.draw_schema",
        "lottolab.infrastructure.persistence.historical_schema",
        "lottolab.infrastructure.persistence.research_schema",
    }
)

_GUARDED_LOADERS: dict[str, str] = {
    "lottolab.application.holdout.forward_export_draws": (
        "test_forward_export_draw_loader_refuses_reserved_ids_before_sql"
    ),
    "lottolab.application.live_forecast_settlement": (
        "test_live_forecast_settlement_refuses_reserved_targets"
    ),
    "lottolab.application.use_cases.replay_exact_native_targets": (
        "test_exact_native_authoritative_draws_holdout_read_fails"
    ),
    "lottolab.infrastructure.persistence.ordered_candidate_materialization_reader": (
        "test_ordered_candidate_reader_holdout_read_fails"
    ),
    "lottolab.infrastructure.persistence.replay_backfill_store": (
        "test_load_draw_snapshot_holdout_read_fails"
    ),
    "lottolab.infrastructure.persistence.replay_history_reader": (
        "test_replay_history_reader_holdout_read_fails"
    ),
    "lottolab.infrastructure.persistence.replay_target_outcome_reader": (
        "test_replay_target_outcome_reader_holdout_read_fails"
    ),
    "lottolab.infrastructure.persistence.repositories": "test_draw_repository_holdout_read_fails",
    "lottolab.infrastructure.persistence.research_repository": (
        "test_research_draw_bindings_holdout_read_fails"
    ),
    "lottolab.infrastructure.replay_backed_batch_import": (
        "test_replay_backed_batch_import_holdout_read_fails"
    ),
    "lottolab.interfaces.cli.replay_backfill": (
        "test_replay_backfill_cli_provenance_holdout_read_fails"
    ),
    "lottolab.research.b649_eh02_dataset": "test_eh02_dataset_holdout_read_fails",
    "lottolab.research.b649_full_history_layout_backtest_r1": (
        "test_layout_backtest_loaders_holdout_read_fails"
    ),
    "lottolab.research.other_lottery_layout_historical_backtest_r1": (
        "test_layout_backtest_loaders_holdout_read_fails"
    ),
    "lottolab.research.p638_full_history_layout_backtest_r1": (
        "test_layout_backtest_loaders_holdout_read_fails"
    ),
    "lottolab.research.p638_k10_k20_layout_search_r1": (
        "test_layout_backtest_loaders_holdout_read_fails"
    ),
    "lottolab.research.powerlotto_wave1": "test_powerlotto_wave1_holdout_read_fails",
    "lottolab.research.t539_full_history_layout_backtest_r1": (
        "test_layout_backtest_loaders_holdout_read_fails"
    ),
    "lottolab.research.weekly_budget_backtest": "test_weekly_budget_history_holdout_read_fails",
}

# Loaders whose draw rows reach callers only through a guarded loader's read mode.
_DELEGATING_LOADERS: dict[str, tuple[str, str]] = {
    f"lottolab.infrastructure.persistence.p638_{name}_ranking_forwarder": (
        "lottolab.research.powerlotto_wave1",
        "run_replay(..., mode=DrawReadMode.STANDARD) filters and checks the draws",
    )
    for name in ("current", "all10", "all23")
}

_ALLOWED_LOADERS: dict[str, str] = {
    "lottolab.infrastructure.b649_consensus_candidate_authority": _FORWARD,
    "lottolab.infrastructure.b649_consensus_promotion": _FORWARD,
    "lottolab.infrastructure.b649_live_forecast": _FORWARD,
    "lottolab.infrastructure.forward_auto_cycle_operational": _FORWARD,
    "lottolab.infrastructure.pre_outcome_target_operational": _FORWARD,
    "lottolab.infrastructure.downloaded_draw_archive": _INGEST,
    "lottolab.infrastructure.persistence.draw_data_integrity_reader": _INGEST,
    "lottolab.infrastructure.persistence.powerlotto_draw_archive": _INGEST,
    "lottolab.infrastructure.persistence.future_draw_identity_repository": _SCHEDULE,
    "lottolab.infrastructure.persistence.historical_prefix_success_window_reader": _ARCHIVE,
    "lottolab.infrastructure.persistence.historical_replay_candidates": _ARCHIVE,
    "lottolab.infrastructure.persistence.historical_replay_sources": _ARCHIVE,
    "lottolab.infrastructure.persistence.historical_repositories": _ARCHIVE,
    "lottolab.infrastructure.persistence.multiwindow_success_windows_repositories": _ARCHIVE,
    "lottolab.infrastructure.persistence.p638_base_data_repositories": _ARCHIVE,
    "lottolab.infrastructure.persistence.p638_historical_forwarder": _ARCHIVE,
    "lottolab.infrastructure.persistence.p638_historical_repositories": _ARCHIVE,
    "lottolab.infrastructure.persistence.t539_historical_repositories": _ARCHIVE,
    **{module: "schema DDL and migrations only" for module in _SCHEMA_ONLY},
}

# Entry points with their own guard call (own draw SQL or an allow-listed loader).
_GUARDED_ENTRIES: dict[str, str] = {
    "tools/msa_independent_prize_recount.py": "test_independent_prize_recount_holdout_read_fails",
    "tools/msa_ticket_family_audit.py": "test_ticket_family_audit_holdout_read_fails",
    "tools/msa_biglotto_selection_evidence.py": "test_selection_evidence_holdout_read_fails",
    "tools/msa_forward_scoreboard.py": "test_forward_scoreboard_holdout_read_fails",
    "tools/msa_replay_source.py": "test_replay_source_holdout_read_fails",
    "tools/msa_forward_final_test.py": "test_forward_final_test_holdout_read_fails",
    "tools/msa_forecast_due.py": "test_forecast_due_holdout_read_fails",
    "tools/msa_weekly_forward_sources.py": (
        "test_weekly_forward_sources_draw_through_refuses_holdout_ids"
    ),
    "tools/forward_weekly_report_sources.py": "test_weekly_forward_report_holdout_read_fails",
    "tools/run_t539_p638_multiwindow_null_benchmark.py": (
        "test_multiwindow_benchmark_holdout_read_fails"
    ),
    "src/lottolab/interfaces/cli/replay_backfill.py": (
        "test_replay_backfill_cli_provenance_holdout_read_fails"
    ),
    **{
        f"src/lottolab/research/{name}.py": "test_layout_backtest_loaders_holdout_read_fails"
        for name in (
            "b649_full_history_layout_backtest_r1",
            "other_lottery_layout_historical_backtest_r1",
            "p638_full_history_layout_backtest_r1",
            "p638_k10_k20_layout_search_r1",
            "t539_full_history_layout_backtest_r1",
        )
    },
}

_ALLOWED_ENTRIES: dict[str, str] = {
    "tools/msa_ranking_warm_cache.py": (
        "warms only the official ranking API, which applies the configured selection cutoff "
        "and holdout read guard before accessing replay data"
    ),
    _PROMOTION_ENTRY_POINT: (
        "the promotion command: the only reader of holdout draws (AGENTS.md 封存保留期)"
    ),
    "tools/msa_sync_draws.py": _INGEST,
    "tools/msa_fetch_official_draws.py": _INGEST,
    "tools/msa_verify_draw_history.py": _INGEST,
    "tools/msa_check_draws.py": _INGEST,
    "tools/migrate_powerlotto_draws_from_replay_db.py": _INGEST,
    "tools/audit_downloaded_lottery_archives.py": _INGEST,
    "src/lottolab/interfaces/cli/draw_data_integrity.py": _INGEST,
    "src/lottolab/interfaces/cli/b649_canonical_schedule_authority_sync.py": _SCHEDULE,
    "src/lottolab/interfaces/cli/t539_p638_schedule_certificate.py": _SCHEDULE,
    "src/lottolab/interfaces/cli/future_draw_identity.py": _SCHEDULE,
    "tools/rehearse_t539_p638_stage_a_c_e_pipeline.py": (
        "fixture-only rehearsal of the forward Stage A/C/E pipeline; " + _SCHEDULE
    ),
    "tools/b649_goalc_local_scheduler.py": _FORWARD,
    "tools/b649_k235_predict.py": _FORWARD,
    "tools/b649_operational_prediction_loop.py": _FORWARD,
    "tools/b649_prospective_campaign_seal.py": _FORWARD,
    "tools/b649_pair_rule_forward_shadow.py": _FORWARD,
    "tools/b649_promote_consensus_candidate.py": _FORWARD,
    "tools/b649_forward_auto_cycle_adapter.py": _FORWARD,
    "tools/p638_forward_auto_cycle_adapter.py": _FORWARD,
    "tools/t539_forward_auto_cycle_adapter.py": _FORWARD,
    "tools/auto_cycle.py": _FORWARD,
    "tools/msa_forward_issue.py": _FORWARD,
    "tools/msa_frozen_candidates_forward.py": _FORWARD,
    "tools/t539_p638_stage_c_prediction_seal.py": _FORWARD,
    "src/lottolab/interfaces/cli/pre_outcome_target.py": _FORWARD,
    "tools/msa_regen_snapshots.py": (
        "imports the API app only to regenerate the OpenAPI and inventory snapshots; it "
        "queries no draw table"
    ),
    "tools/msa_generate_page_api_fixtures.py": (
        "generates deterministic API fixtures with synthetic repository dependencies and "
        "an isolated temporary data directory; its only draw-history response follows "
        "a synthetic draw committed to that temporary database"
    ),
    "tools/msa_chain_summary.py": (
        "read-only cohort chaining summary: queries only cohort identity, "
        "execution_status and lineage decision types from the replay DB "
        "(mode=ro); it queries no draw table and reads no target draw id, "
        "payload, ticket or winning number. --list-ambiguous also runs the "
        "official single-version activation planner, whose SQL filter returns "
        "only run manifests whose targets all lie within the pinned selection_end"
    ),
    "tools/msa_prediction_placebo.py": (
        "read-only research CLI over caller-supplied SQLite clones; every draw and "
        "replay target query binds the lottery's pinned selection_end, so holdout and "
        "deferred-selection draws are never queried"
    ),
    "src/lottolab/interfaces/cli/main.py": (
        "root CLI dispatcher with no draw SQL of its own; every draw-reading subcommand "
        "module is classified on its own in this file"
    ),
    "src/lottolab/interfaces/cli/historical_import.py": _ARCHIVE,
    "src/lottolab/interfaces/cli/p638_historical_forward.py": _ARCHIVE,
    # Reproduce archived standard replays through a pinned historical producer;
    # the CLI path cannot import this worktree's guard without shadowing the
    # producer. Their research/extension paths use the worktree selection end.
    "tools/msa_extend_p638_replay.py": (
        "CLI reconstructs an archived standard P638 replay with a pinned producer; " + _ARCHIVE
    ),
    "tools/msa_extend_t539_historical.py": (
        "CLI reconstructs an archived standard T539 replay with a pinned producer; " + _ARCHIVE
    ),
}


@dataclass(frozen=True)
class _EntryPoint:
    path: str
    status: str
    detail: str


def _module_name(path: Path, root: Path) -> str:
    parts = list(path.relative_to(root / "src").with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _source_modules(root: Path) -> dict[str, Path]:
    return {
        _module_name(path, root): path for path in sorted((root / "src/lottolab").rglob("*.py"))
    }


def _imports(path: Path, root: Path, modules: dict[str, Path]) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    package = ""
    if path.is_relative_to(root / "src"):
        package = _module_name(path, root)
        if path.name != "__init__.py":
            package = package.rpartition(".")[0]
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                anchor = package.split(".")
                anchor = anchor[: len(anchor) - node.level + 1]
                base = ".".join([*anchor, base] if base else anchor)
            found.add(base)
            found.update(f"{base}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif (
            isinstance(node, ast.Call)
            and ast.unparse(node.func).endswith("import_module")
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            found.add(node.args[0].value)
    return {name for name in found if name in modules}


def _reachable(start: set[str], graph: dict[str, set[str]]) -> set[str]:
    """Every ``lottolab`` module imported directly or transitively."""

    seen: set[str] = set()
    pending = list(start)
    while pending:
        name = pending.pop()
        if name not in seen:
            seen.add(name)
            pending.extend(graph.get(name, ()))
    return seen


def _loaders(root: Path) -> set[str]:
    return {
        name
        for name, path in _source_modules(root).items()
        if _DRAW_TABLE.search(path.read_text(encoding="utf-8"))
    }


def _entry_paths(root: Path) -> list[Path]:
    paths = sorted((root / "tools").glob("*.py"))
    paths += sorted((root / "src/lottolab/interfaces/cli").glob("*.py"))
    paths += [
        path
        for path in sorted((root / "src/lottolab").rglob("*.py"))
        if "interfaces/cli" not in path.as_posix()
        and '__name__ == "__main__"' in path.read_text(encoding="utf-8")
    ]
    return paths


def classify_entry_points(root: Path = _ROOT) -> tuple[list[_EntryPoint], list[str]]:
    """Return every draw-reading entry point with its status, and any problems."""

    modules = _source_modules(root)
    loaders = _loaders(root)
    guarded_loaders = set(_GUARDED_LOADERS) | set(_DELEGATING_LOADERS)
    graph = {name: _imports(path, root, modules) for name, path in modules.items()}
    entries: list[_EntryPoint] = []
    problems: list[str] = []
    for path in _entry_paths(root):
        relative = path.relative_to(root).as_posix()
        source = path.read_text(encoding="utf-8")
        own_sql = bool(_DRAW_TABLE.search(source))
        reached = (_reachable(_imports(path, root, modules), graph) & loaders) - _SCHEMA_ONLY
        if not own_sql and not reached:
            continue
        unguarded = sorted(reached - guarded_loaders)
        if relative in _ALLOWED_ENTRIES:
            entries.append(_EntryPoint(relative, "allow-listed", _ALLOWED_ENTRIES[relative]))
        elif relative in _GUARDED_ENTRIES:
            if not _GUARD_CALL.search(source):
                problems.append(f"{relative}: listed as guarded but calls no read guard")
            entries.append(_EntryPoint(relative, "guarded", _GUARDED_ENTRIES[relative]))
        elif own_sql or unguarded:
            reason = "reads draw tables itself" if own_sql else f"reaches {', '.join(unguarded)}"
            problems.append(
                f"{relative}: {reason}; route it through "
                "lottolab.application.holdout.read_guard or allow-list it with a reason"
            )
        else:
            tests = sorted(
                _GUARDED_LOADERS.get(m) or _GUARDED_LOADERS[_DELEGATING_LOADERS[m][0]]
                for m in reached
            )
            tests = sorted(set(tests))
            entries.append(_EntryPoint(relative, "guarded", "via " + ", ".join(tests)))
        if relative != _PROMOTION_ENTRY_POINT and _PROMOTION_REQUEST.search(source):
            problems.append(f"{relative}: requests promotion read mode")
    listed = {entry.path for entry in entries}
    for stale in sorted((set(_ALLOWED_ENTRIES) | set(_GUARDED_ENTRIES)) - listed):
        problems.append(f"{stale}: listed but no longer reads draws (remove the entry)")
    return entries, problems


def test_every_draw_loader_is_classified() -> None:
    found = _loaders(_ROOT)
    listed = set(_GUARDED_LOADERS) | set(_DELEGATING_LOADERS) | set(_ALLOWED_LOADERS)
    assert sorted(found - listed) == [], "new draw loader: guard it or allow-list it"
    assert sorted(listed - found) == [], "listed module no longer reads draws"
    for groups in ((_GUARDED_LOADERS, _DELEGATING_LOADERS), (_GUARDED_LOADERS, _ALLOWED_LOADERS)):
        assert set(groups[0]).isdisjoint(groups[1])


def test_guarded_loaders_call_the_guard_and_delegates_use_a_guarded_loader() -> None:
    modules = _source_modules(_ROOT)
    for module in _GUARDED_LOADERS:
        assert _GUARD_CALL.search(modules[module].read_text(encoding="utf-8")), module
    for module, (target, _how) in _DELEGATING_LOADERS.items():
        assert target in _GUARDED_LOADERS, module
        assert target in _imports(modules[module], _ROOT, modules), module


def test_every_draw_reading_entry_point_is_guarded_or_allow_listed() -> None:
    entries, problems = classify_entry_points()
    assert problems == []
    assert entries, "the scan found no draw-reading entry points"
    assert any(e.path == _PROMOTION_ENTRY_POINT and e.status == "allow-listed" for e in entries)


def test_every_guarded_path_names_an_existing_holdout_test() -> None:
    source = (_ROOT / _GUARD_TESTS).read_text(encoding="utf-8")
    names = {*_GUARDED_LOADERS.values(), *_GUARDED_ENTRIES.values()}
    missing = sorted(name for name in names if f"def {name}(" not in source)
    assert missing == []


def test_scan_flags_a_new_unguarded_reader(tmp_path: Path) -> None:
    (tmp_path / "src/lottolab/interfaces/cli").mkdir(parents=True)
    (tmp_path / "src/lottolab/reader.py").write_text(
        'SQL = "SELECT * FROM draws"\n', encoding="utf-8"
    )
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "msa_new_report.py").write_text(
        'rows = db.execute("SELECT main_numbers_json FROM draws").fetchall()\n', encoding="utf-8"
    )
    (tools / "msa_new_research.py").write_text(
        "from lottolab.reader import SQL\n", encoding="utf-8"
    )
    (tools / "msa_sneaky.py").write_text(
        "from lottolab.reader import SQL\nmode=DrawReadMode.PROMOTION\n", encoding="utf-8"
    )
    _entries, problems = classify_entry_points(tmp_path)
    assert [problem.split(":")[0] for problem in problems] == [
        "tools/msa_new_report.py",
        "tools/msa_new_research.py",
        "tools/msa_sneaky.py",
        "tools/msa_sneaky.py",
        *sorted(set(_ALLOWED_ENTRIES) | set(_GUARDED_ENTRIES)),
    ]
    assert "requests promotion read mode" in problems[3]


@pytest.mark.parametrize("entry", sorted(_ALLOWED_ENTRIES))
def test_allow_listed_entries_give_a_reason(entry: str) -> None:
    assert len(_ALLOWED_ENTRIES[entry]) > 20
    assert (_ROOT / entry).is_file()
