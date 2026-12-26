# pyright: reportPrivateUsage=false
"""Terminal-evidence chain mode (#759): only the terminal execution needs
selection-window evidence; earlier executions are retired identity-only."""

from __future__ import annotations

import hashlib
import io
import json
import sqlite3
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import TextIO, cast

import pytest
import tools.msa_merge as merge_module
from tests.msa_tool_version_support import stub_official_tool_version
from tools.msa_merge_lineage_chain import record_latest_complete_chains
from tools.msa_merge_lineage_terminal import (
    TerminalEvidencePlan,
    plan_terminal_evidence_chains,
    record_terminal_evidence_chains,
)

from lottolab.application.holdout import promotion
from lottolab.application.strategy_source_parity import load_strategy_source_parity
from lottolab.infrastructure.persistence.replay_backfill_lineage import (
    ExecutionLineageDecision,
    ExecutionLineageResolution,
    install_cell_lineage_schema,
    install_execution_lineage_schema,
    record_execution_lineage_decision,
    resolve_execution_lineage_groups,
    retired_execution_marker,
)
from lottolab.infrastructure.persistence.replay_backfill_store import (
    SCHEMA_CHECKSUM,
    SCHEMA_SQL,
    SCHEMA_VERSION,
)

COHORT = ("DAILY_539", "multi", "v1")
BIG_LOTTO_COHORT = ("BIG_LOTTO", "multi", "v1")


@pytest.fixture(autouse=True)
def synthetic_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_official_tool_version(monkeypatch, merge_module)
    monkeypatch.setattr(
        promotion,
        "load_boundaries",
        lambda: {
            "BIG_LOTTO": {"selection_end": "115000102"},
            "DAILY_539": {"selection_end": "115000102"},
            "POWER_LOTTO": {"selection_end": "115000102"},
        },
    )


def _connection() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.execute("PRAGMA foreign_keys=ON")
    connection.executescript(SCHEMA_SQL)
    connection.execute(
        "INSERT INTO replay_backfill_schema(version,checksum) VALUES(?,?)",
        (SCHEMA_VERSION, SCHEMA_CHECKSUM),
    )
    connection.commit()
    for install in (install_cell_lineage_schema, install_execution_lineage_schema):
        connection.execute("BEGIN IMMEDIATE")
        assert install(connection)
        connection.commit()
    return connection


def _seed_run(
    connection: sqlite3.Connection,
    *,
    run_id: str,
    created_at: str,
    execution_version: str,
    strategy_id: str = "multi",
    lottery_type: str = "DAILY_539",
    statuses: Sequence[str] = ("COMPLETE",),
    targets: Sequence[str] | None = None,
    valid_manifest: bool = True,
) -> None:
    draw_ids = (
        list(targets) if targets is not None else [str(115000001 + i) for i in range(len(statuses))]
    )
    manifest: dict[str, object] = (
        {
            "run_id": run_id,
            "lottery_type": lottery_type,
            "target_draw_ids": draw_ids,
            "strategies": [
                {
                    "strategy_id": strategy_id,
                    "strategy_version": "v1",
                    "execution_version": execution_version,
                }
            ],
        }
        if valid_manifest
        else {}
    )
    connection.execute(
        "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells,created_at) "
        "VALUES(?,?,?,?)",
        (run_id, json.dumps(manifest, separators=(",", ":")), len(statuses), created_at),
    )
    for index, status in enumerate(statuses):
        cell_identity = f"cell:{run_id}:{index}"
        connection.execute(
            "INSERT INTO replay_backfill_cells("
            "cell_identity,lottery_type,strategy_id,strategy_version,execution_version,"
            "dataset_identity,target_draw_id,target_draw_date,execution_status,result_identity,"
            "payload_json,attempts) VALUES(?,?,?,?,?,?,?,?,?,?,?,1)",
            (
                cell_identity,
                lottery_type,
                strategy_id,
                "v1",
                execution_version,
                f"dataset:{run_id}",
                draw_ids[index],
                "2026-01-01",
                status,
                f"result:{run_id}:{index}",
                "{}",
            ),
        )
        connection.execute(
            "INSERT INTO replay_backfill_run_cells(run_id,cell_identity) VALUES(?,?)",
            (run_id, cell_identity),
        )


def _seed_trusted_warmup_reason(connection: sqlite3.Connection, run_id: str) -> None:
    connection.execute(
        "UPDATE replay_backfill_cells SET payload_json=? WHERE execution_status='NOT_ELIGIBLE' "
        "AND cell_identity IN (SELECT cell_identity FROM replay_backfill_run_cells WHERE run_id=?)",
        (
            json.dumps(
                {
                    "source_history_provenance_status": "VERIFIED",
                    "error_reason": "InsufficientHistory: required causal history unavailable",
                }
            ),
            run_id,
        ),
    )


def _seed_ticket_faces(
    connection: sqlite3.Connection,
    run_id: str,
    tickets_by_draw: dict[str, tuple[tuple[tuple[int, ...], tuple[int, ...]], ...]],
) -> None:
    cells = connection.execute(
        "SELECT c.cell_identity,c.target_draw_id FROM replay_backfill_run_cells rc "
        "JOIN replay_backfill_cells c ON c.cell_identity=rc.cell_identity "
        "WHERE rc.run_id=? AND c.execution_status='COMPLETE'",
        (run_id,),
    )
    for cell_identity, draw_id in cells:
        for position, (main_numbers, special_numbers) in enumerate(tickets_by_draw[str(draw_id)]):
            connection.execute(
                "INSERT INTO replay_backfill_tickets("
                "cell_identity,ticket_position,main_numbers_json,special_numbers_json) "
                "VALUES(?,?,?,?)",
                (
                    cell_identity,
                    position,
                    json.dumps(main_numbers),
                    json.dumps(special_numbers),
                ),
            )


def _seed_undecided_ticket_versions(
    connection: sqlite3.Connection,
    *,
    strategy_id: str = "multi",
    new_targets: tuple[str, ...] = ("114999999", "115000001", "115000002"),
    new_statuses: tuple[str, ...] = ("NOT_ELIGIBLE", "COMPLETE", "COMPLETE"),
    changed_new_ticket: bool = False,
    trusted_warmup: bool = True,
) -> None:
    old_targets = ("115000001", "115000002")
    old_tickets = {
        "115000001": (((1, 2, 3, 4, 5, 6), (7,)),),
        "115000002": (((2, 3, 4, 5, 6, 7), (8,)),),
    }
    new_tickets = {
        "115000001": (((1, 2, 3, 4, 5, 6), (7,)),),
        "115000002": (((2, 3, 4, 5, 6, 7), (8,)),),
    }
    for index, (draw_id, status) in enumerate(zip(new_targets, new_statuses, strict=True)):
        if status == "COMPLETE" and draw_id not in new_tickets:
            first = (index % 30) + 1
            new_tickets[draw_id] = (
                (
                    (
                        first,
                        first + 1,
                        first + 2,
                        first + 3,
                        first + 4,
                        first + 5,
                    ),
                    ((first + 6) % 38 + 1,),
                ),
            )
    if changed_new_ticket:
        new_tickets["115000002"] = (((2, 3, 4, 5, 6, 9), (8,)),)
    _seed_run(
        connection,
        run_id="ticket-old-run",
        created_at="2026-01-01T00:00:00Z",
        execution_version="exec-old",
        strategy_id=strategy_id,
        targets=old_targets,
        statuses=("COMPLETE", "COMPLETE"),
    )
    _seed_run(
        connection,
        run_id="ticket-new-run",
        created_at="2026-02-01T00:00:00Z",
        execution_version="exec-new",
        strategy_id=strategy_id,
        targets=new_targets,
        statuses=new_statuses,
    )
    if trusted_warmup:
        _seed_trusted_warmup_reason(connection, "ticket-new-run")
    _seed_ticket_faces(connection, "ticket-old-run", old_tickets)
    _seed_ticket_faces(connection, "ticket-new-run", new_tickets)


def _seed_prior_and_terminal(
    connection: sqlite3.Connection,
    strategy_id: str = "multi",
    lottery_type: str = "DAILY_539",
) -> None:
    # Earlier execution ran into the holdout / has no usable manifest: exactly the
    # shape that made the default chain preview return 0 cohorts.
    _seed_run(
        connection,
        run_id=f"run-old-{strategy_id}",
        created_at="2026-01-01T00:00:00Z",
        execution_version="exec-old",
        strategy_id=strategy_id,
        lottery_type=lottery_type,
        targets=("115000101", "115000103"),
        statuses=("COMPLETE", "COMPLETE"),
        valid_manifest=False,
    )
    _seed_run(
        connection,
        run_id=f"run-new-{strategy_id}",
        created_at="2026-02-01T00:00:00Z",
        execution_version="exec-new",
        strategy_id=strategy_id,
        lottery_type=lottery_type,
    )


def _make_advanced_terminal_clone(target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    evidence = target.parent / "lineage-terminal-evidence"
    connection = _connection()
    try:
        _seed_prior_and_terminal(connection)
        connection.commit()
        connection.execute("BEGIN IMMEDIATE")
        record_terminal_evidence_chains(connection, evidence, decision_actor="test-owner")
        connection.commit()
        _seed_run(
            connection,
            run_id="run-later",
            created_at="2026-03-01T00:00:00Z",
            execution_version="exec-later",
        )
        connection.commit()
        destination = sqlite3.connect(target)
        try:
            connection.backup(destination)
        finally:
            destination.close()
    finally:
        connection.close()


def test_85_cohorts_preview_all_chainable(tmp_path: Path) -> None:
    """Acceptance: 85 multi-version cohorts preview as 85 plans, not 0."""
    connection = _connection()
    try:
        for index in range(85):
            _seed_prior_and_terminal(connection, strategy_id=f"strategy-{index:02d}")
        connection.commit()
        plan = plan_terminal_evidence_chains(connection, tmp_path / "evidence")
        assert len(plan.candidates) == 85
        assert not plan.skipped
        assert all(item.activate_terminal for item in plan.candidates)
        assert all(item.effective_execution_version == "exec-new" for item in plan.candidates)
        assert sum(len(item.priors) for item in plan.candidates) == 85
        assert not (tmp_path / "evidence").exists()  # preview writes nothing
    finally:
        connection.close()


def test_out_of_selection_incomplete_run_does_not_block_valid_terminal(
    tmp_path: Path,
) -> None:
    connection = _connection()
    try:
        _seed_run(
            connection,
            run_id="selection-run",
            created_at="2026-01-01T00:00:00Z",
            execution_version="exec-selection",
            targets=("115000001", "115000002"),
        )
        # B1-like full run: one target is beyond selection and a warmup cell is
        # NOT_ELIGIBLE, so this run cannot be terminal evidence.
        _seed_run(
            connection,
            run_id="full-period-run",
            created_at="2026-02-01T00:00:00Z",
            execution_version="exec-full-period",
            statuses=("COMPLETE", "NOT_ELIGIBLE"),
            targets=("115000001", "115000103"),
        )
        connection.commit()

        plan = plan_terminal_evidence_chains(connection, tmp_path / "evidence")

        assert len(plan.candidates) == 1
        candidate = plan.candidates[0]
        assert candidate.terminal.run_id == "selection-run"
        assert candidate.effective_execution_version == "exec-selection"
        assert [prior.execution_version for prior in candidate.priors] == ["exec-full-period"]
        assert not plan.skipped
    finally:
        connection.close()


def test_record_activates_terminal_and_retires_prior(tmp_path: Path) -> None:
    connection = _connection()
    evidence = tmp_path / "evidence"
    try:
        _seed_prior_and_terminal(connection)
        connection.commit()
        connection.execute("BEGIN IMMEDIATE")
        recorded = record_terminal_evidence_chains(
            connection, evidence, decision_actor="test-owner"
        )
        connection.commit()
        assert len(recorded.candidates) == 1

        rows = connection.execute(
            "SELECT decision_type,execution_version,replacement_execution_version,"
            "source_locator,source_sha256 FROM replay_backfill_execution_lineage "
            "ORDER BY decision_type"
        ).fetchall()
        assert [(row[0], row[1], row[2]) for row in rows] == [
            ("ACTIVATE", "exec-new", None),
            ("SUPERSEDE", "exec-old", retired_execution_marker("exec-old")),
        ]
        for row in rows:
            source_path = Path(cast(str, row[3]))
            assert source_path.is_file()
            assert hashlib.sha256(source_path.read_bytes()).hexdigest() == row[4]

        resolutions = {
            item.cohort_key: item for item in resolve_execution_lineage_groups(connection)
        }
        assert resolutions[COHORT].lineage_status == "RESOLVED"
        assert resolutions[COHORT].effective_execution_version == "exec-new"

        # Idempotent: a second pass plans nothing new.
        repeated = plan_terminal_evidence_chains(connection, evidence)
        assert not repeated.candidates
        assert [item.reason for item in repeated.skipped] == ["EXISTING_LINEAGE_DECISION"]
    finally:
        connection.close()


def test_existing_chain_keeps_decisions_and_retires_outside_version(
    tmp_path: Path,
) -> None:
    connection = _connection()
    evidence = tmp_path / "evidence"
    try:
        _seed_run(
            connection,
            run_id="run-a",
            created_at="2026-01-01T00:00:00Z",
            execution_version="exec-a",
        )
        _seed_run(
            connection,
            run_id="run-b",
            created_at="2026-03-01T00:00:00Z",
            execution_version="exec-b",
        )
        connection.commit()
        connection.execute("BEGIN IMMEDIATE")
        record_latest_complete_chains(connection, evidence, decision_actor="test-owner")
        connection.commit()
        before = connection.execute(
            "SELECT decision_id FROM replay_backfill_execution_lineage ORDER BY decision_id"
        ).fetchall()

        # A version outside the explicit chain appears (older, no usable manifest).
        _seed_run(
            connection,
            run_id="run-outside",
            created_at="2025-12-01T00:00:00Z",
            execution_version="exec-outside",
            valid_manifest=False,
        )
        connection.commit()

        plan = plan_terminal_evidence_chains(connection, evidence)
        assert len(plan.candidates) == 1
        candidate = plan.candidates[0]
        assert not candidate.activate_terminal
        assert candidate.effective_execution_version == "exec-b"
        assert [prior.execution_version for prior in candidate.priors] == ["exec-outside"]

        connection.execute("BEGIN IMMEDIATE")
        record_terminal_evidence_chains(connection, evidence, decision_actor="test-owner")
        connection.commit()
        after = connection.execute(
            "SELECT decision_id FROM replay_backfill_execution_lineage ORDER BY decision_id"
        ).fetchall()
        assert set(before) < set(after)  # existing rows kept, one retirement added
        assert len(after) == len(before) + 1
        resolutions = {
            item.cohort_key: item for item in resolve_execution_lineage_groups(connection)
        }
        assert resolutions[COHORT].lineage_status == "RESOLVED"
        assert resolutions[COHORT].effective_execution_version == "exec-b"
    finally:
        connection.close()


def test_existing_terminal_advances_without_reactivation_and_then_advances_again(
    tmp_path: Path,
) -> None:
    connection = _connection()
    evidence = tmp_path / "evidence"
    try:
        _seed_prior_and_terminal(connection)
        connection.commit()
        connection.execute("BEGIN IMMEDIATE")
        record_terminal_evidence_chains(connection, evidence, decision_actor="test-owner")
        connection.commit()
        original_rows = connection.execute(
            "SELECT decision_id,decision_type,execution_version,replacement_execution_version "
            "FROM replay_backfill_execution_lineage ORDER BY decision_id"
        ).fetchall()
        assert {(row[1], row[2], row[3]) for row in original_rows} == {
            ("ACTIVATE", "exec-new", None),
            ("SUPERSEDE", "exec-old", retired_execution_marker("exec-old")),
        }

        # An older outside execution is still retired, while a newer complete
        # execution advances the existing terminal with a real chain edge.
        _seed_run(
            connection,
            run_id="run-outside",
            created_at="2025-12-01T00:00:00Z",
            execution_version="exec-outside",
            valid_manifest=False,
        )
        _seed_run(
            connection,
            run_id="run-later",
            created_at="2026-03-01T00:00:00Z",
            execution_version="exec-later",
        )
        connection.commit()

        plan = plan_terminal_evidence_chains(connection, evidence)
        assert len(plan.candidates) == 1
        candidate = plan.candidates[0]
        assert not candidate.activate_terminal
        assert candidate.superseded_terminal == "exec-new"
        assert candidate.effective_execution_version == "exec-later"
        assert [prior.execution_version for prior in candidate.priors] == ["exec-outside"]

        connection.execute("BEGIN IMMEDIATE")
        record_terminal_evidence_chains(connection, evidence, decision_actor="test-owner")
        connection.commit()
        after_first_advance = connection.execute(
            "SELECT decision_id,decision_type,execution_version,replacement_execution_version "
            "FROM replay_backfill_execution_lineage ORDER BY decision_id"
        ).fetchall()
        assert set(original_rows).issubset(set(after_first_advance))
        new_rows = set(after_first_advance) - set(original_rows)
        assert {(row[1], row[2], row[3]) for row in new_rows} == {
            ("SUPERSEDE", "exec-new", "exec-later"),
            ("SUPERSEDE", "exec-outside", retired_execution_marker("exec-outside")),
        }
        resolutions = {
            item.cohort_key: item for item in resolve_execution_lineage_groups(connection)
        }
        resolution = resolutions[COHORT]
        assert resolution.lineage_status == "RESOLVED"
        assert resolution.lineage_execution_versions == ("exec-new", "exec-later")
        assert resolution.effective_execution_version == "exec-later"
        retired_rows = connection.execute(
            "SELECT execution_version,replacement_execution_version "
            "FROM replay_backfill_execution_lineage WHERE decision_type='SUPERSEDE' "
            "AND replacement_execution_version LIKE 'retired-before-terminal:%'"
        ).fetchall()
        assert set(retired_rows) == {
            ("exec-old", retired_execution_marker("exec-old")),
            ("exec-outside", retired_execution_marker("exec-outside")),
        }

        # Repeating the same input adds no decisions.
        before_repeat = set(after_first_advance)
        repeated = plan_terminal_evidence_chains(connection, evidence)
        assert not repeated.candidates
        assert (
            set(
                connection.execute(
                    "SELECT decision_id,decision_type,execution_version,"
                    "replacement_execution_version "
                    "FROM replay_backfill_execution_lineage"
                ).fetchall()
            )
            == before_repeat
        )

        # A subsequent qualified execution advances the same chain tip again.
        _seed_run(
            connection,
            run_id="run-final",
            created_at="2026-04-01T00:00:00Z",
            execution_version="exec-final",
        )
        connection.commit()
        second_plan = plan_terminal_evidence_chains(connection, evidence)
        assert len(second_plan.candidates) == 1
        assert second_plan.candidates[0].superseded_terminal == "exec-later"
        assert second_plan.candidates[0].effective_execution_version == "exec-final"

        connection.execute("BEGIN IMMEDIATE")
        record_terminal_evidence_chains(connection, evidence, decision_actor="test-owner")
        connection.commit()
        final_resolution = next(
            item
            for item in resolve_execution_lineage_groups(connection)
            if item.cohort_key == COHORT
        )
        assert final_resolution.lineage_status == "RESOLVED"
        assert final_resolution.lineage_execution_versions == (
            "exec-new",
            "exec-later",
            "exec-final",
        )
        assert final_resolution.effective_execution_version == "exec-final"
        final_rows = connection.execute(
            "SELECT decision_type,execution_version,replacement_execution_version "
            "FROM replay_backfill_execution_lineage"
        ).fetchall()
        assert final_rows.count(("SUPERSEDE", "exec-later", "exec-final")) == 1
    finally:
        connection.close()


def test_terminal_without_selection_evidence_is_skipped(tmp_path: Path) -> None:
    connection = _connection()
    try:
        _seed_run(
            connection,
            run_id="run-old",
            created_at="2026-01-01T00:00:00Z",
            execution_version="exec-old",
        )
        # Newest complete execution has no selection-window evidence: it cannot
        # become the terminal on identity evidence alone.
        _seed_run(
            connection,
            run_id="run-new",
            created_at="2026-02-01T00:00:00Z",
            execution_version="exec-new",
            valid_manifest=False,
        )
        connection.commit()
        plan = plan_terminal_evidence_chains(connection, tmp_path / "evidence")
        assert not plan.candidates
        assert [item.reason for item in plan.skipped] == ["NO_MATCHING_RUN_MANIFEST"]
    finally:
        connection.close()


def test_newer_incomplete_execution_does_not_advance_existing_terminal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    connection = _connection()
    evidence = tmp_path / "evidence"
    try:
        _seed_prior_and_terminal(connection)
        connection.commit()
        connection.execute("BEGIN IMMEDIATE")
        record_terminal_evidence_chains(connection, evidence, decision_actor="test-owner")
        connection.commit()
        before = connection.execute(
            "SELECT decision_id,decision_type,execution_version,replacement_execution_version "
            "FROM replay_backfill_execution_lineage ORDER BY decision_id"
        ).fetchall()

        _seed_run(
            connection,
            run_id="run-incomplete-newer",
            created_at="2026-03-01T00:00:00Z",
            execution_version="exec-incomplete",
            statuses=("FAILED",),
        )
        connection.commit()

        plan = plan_terminal_evidence_chains(connection, evidence)
        assert len(plan.candidates) == 1
        candidate = plan.candidates[0]
        assert not candidate.activate_terminal
        assert candidate.superseded_terminal is None
        assert candidate.effective_execution_version == "exec-new"
        assert [prior.execution_version for prior in candidate.priors] == ["exec-incomplete"]
        merge_module._print_terminal_plan(plan)
        rendered = capsys.readouterr().out
        assert "KEEP-EXISTING DAILY_539|multi|v1|exec-new" in rendered
        assert "EFFECTIVE DAILY_539|multi|v1|exec-new" in rendered
        assert "SUPERSEDE " not in rendered
        repeated = plan_terminal_evidence_chains(connection, evidence)
        assert merge_module._terminal_plan_identity(
            repeated
        ) == merge_module._terminal_plan_identity(plan)

        connection.execute("BEGIN IMMEDIATE")
        record_terminal_evidence_chains(connection, evidence, decision_actor="test-owner")
        connection.commit()
        resolution = next(
            item
            for item in resolve_execution_lineage_groups(connection)
            if item.cohort_key == COHORT
        )
        assert resolution.lineage_status == "RESOLVED"
        assert resolution.effective_execution_version == "exec-new"
        assert (
            resolution.reason == "EXPLICIT_CHAIN_AND_RETIRED_EXECUTIONS_COVER_OBSERVED_EXECUTIONS"
        )
        after = connection.execute(
            "SELECT decision_id,decision_type,execution_version,replacement_execution_version "
            "FROM replay_backfill_execution_lineage ORDER BY decision_id"
        ).fetchall()
        assert set(before).issubset(set(after))
        assert ("SUPERSEDE", "exec-incomplete", retired_execution_marker("exec-incomplete")) in {
            (row[1], row[2], row[3]) for row in after
        }
    finally:
        connection.close()


def test_newer_complete_execution_without_manifest_keeps_existing_terminal(
    tmp_path: Path,
) -> None:
    connection = _connection()
    evidence = tmp_path / "evidence"
    try:
        _seed_prior_and_terminal(connection)
        connection.commit()
        connection.execute("BEGIN IMMEDIATE")
        record_terminal_evidence_chains(connection, evidence, decision_actor="test-owner")
        connection.commit()
        before = connection.execute(
            "SELECT decision_id,decision_type,execution_version,replacement_execution_version "
            "FROM replay_backfill_execution_lineage ORDER BY decision_id"
        ).fetchall()

        _seed_run(
            connection,
            run_id="run-without-manifest",
            created_at="2026-03-01T00:00:00Z",
            execution_version="exec-without-manifest",
            valid_manifest=False,
        )
        connection.commit()

        plan = plan_terminal_evidence_chains(connection, evidence)
        assert not plan.candidates
        assert [item.reason for item in plan.skipped] == ["NO_MATCHING_RUN_MANIFEST"]
        assert (
            connection.execute(
                "SELECT decision_id,decision_type,execution_version,replacement_execution_version "
                "FROM replay_backfill_execution_lineage ORDER BY decision_id"
            ).fetchall()
            == before
        )
    finally:
        connection.close()


def test_prior_identity_evidence_has_counts_only(tmp_path: Path) -> None:
    connection = _connection()
    try:
        _seed_prior_and_terminal(connection)
        connection.commit()
        plan = plan_terminal_evidence_chains(connection, tmp_path / "evidence")
        prior = plan.candidates[0].priors[0]
        payload = json.loads(prior.evidence_bytes)
        assert payload["cells"] == 2
        assert payload["cells_within_selection"] == 1  # 115000103 is past the bound
        assert payload["has_selection_window_run_evidence"] is False
        text = prior.evidence_bytes.decode("utf-8")
        assert "115000103" not in text  # no holdout draw number leaks into evidence
        assert "score" not in text
        assert hashlib.sha256(prior.evidence_bytes).hexdigest() == prior.source_sha256
    finally:
        connection.close()


def test_resolver_output_without_retirement_edge_is_unchanged() -> None:
    connection = _connection()
    try:
        _seed_run(
            connection,
            run_id="run-old",
            created_at="2026-01-01T00:00:00Z",
            execution_version="exec-old",
        )
        _seed_run(
            connection,
            run_id="run-new",
            created_at="2026-02-01T00:00:00Z",
            execution_version="exec-new",
        )
        connection.commit()
        evidence_sha256 = hashlib.sha256(b"unchanged explicit lineage").hexdigest()
        connection.execute("BEGIN IMMEDIATE")
        for decision in (
            ExecutionLineageDecision(
                decision_id="activate-old",
                decision_type="ACTIVATE",
                lottery_type=COHORT[0],
                strategy_id=COHORT[1],
                strategy_version=COHORT[2],
                execution_version="exec-old",
                replacement_execution_version=None,
                decision_actor="test-owner",
                decision_basis="pre-existing explicit chain",
                source_locator="synthetic://activate-old",
                source_sha256=evidence_sha256,
            ),
            ExecutionLineageDecision(
                decision_id="supersede-old-new",
                decision_type="SUPERSEDE",
                lottery_type=COHORT[0],
                strategy_id=COHORT[1],
                strategy_version=COHORT[2],
                execution_version="exec-old",
                replacement_execution_version="exec-new",
                decision_actor="test-owner",
                decision_basis="pre-existing explicit chain",
                source_locator="synthetic://supersede-old-new",
                source_sha256=evidence_sha256,
            ),
        ):
            record_execution_lineage_decision(connection, decision)
        connection.commit()

        resolution = resolve_execution_lineage_groups(connection)

        assert resolution == (
            ExecutionLineageResolution(
                cohort_key=COHORT,
                observed_execution_versions=("exec-new", "exec-old"),
                lineage_execution_versions=("exec-old", "exec-new"),
                lineage_status="RESOLVED",
                effective_execution_version="exec-new",
                reason="EXPLICIT_SINGLE_ROOT_UNBRANCHED_CHAIN_COVERS_OBSERVED_EXECUTIONS",
            ),
        )
    finally:
        connection.close()


def test_activated_big_lotto_cohort_is_restored_after_late_version(
    tmp_path: Path,
) -> None:
    connection = _connection()
    evidence = tmp_path / "evidence"
    try:
        _seed_run(
            connection,
            run_id="active-selection-run",
            created_at="2026-01-01T00:00:00Z",
            execution_version="exec-active",
            lottery_type="BIG_LOTTO",
        )
        _seed_run(
            connection,
            run_id="late-full-period-run",
            created_at="2026-02-01T00:00:00Z",
            execution_version="exec-late",
            lottery_type="BIG_LOTTO",
            statuses=("COMPLETE", "NOT_ELIGIBLE"),
            targets=("115000001", "115000103"),
        )
        connection.commit()
        connection.execute("BEGIN IMMEDIATE")
        record_execution_lineage_decision(
            connection,
            ExecutionLineageDecision(
                decision_id="activate-existing-big-lotto",
                decision_type="ACTIVATE",
                lottery_type=BIG_LOTTO_COHORT[0],
                strategy_id=BIG_LOTTO_COHORT[1],
                strategy_version=BIG_LOTTO_COHORT[2],
                execution_version="exec-active",
                replacement_execution_version=None,
                decision_actor="test-owner",
                decision_basis="original single-version activation",
                source_locator="synthetic://active-selection-run",
                source_sha256=hashlib.sha256(b"active manifest").hexdigest(),
            ),
        )
        connection.commit()

        plan = plan_terminal_evidence_chains(connection, evidence)
        assert len(plan.candidates) == 1
        candidate = plan.candidates[0]
        assert candidate.cohort_key == BIG_LOTTO_COHORT
        assert not candidate.activate_terminal
        assert candidate.effective_execution_version == "exec-active"
        assert [prior.execution_version for prior in candidate.priors] == ["exec-late"]

        connection.execute("BEGIN IMMEDIATE")
        recorded = record_terminal_evidence_chains(
            connection, evidence, decision_actor="test-owner"
        )
        connection.commit()

        assert len(recorded.candidates) == 1
        rows = connection.execute(
            "SELECT decision_type,execution_version,replacement_execution_version "
            "FROM replay_backfill_execution_lineage WHERE lottery_type='BIG_LOTTO' "
            "ORDER BY decision_type"
        ).fetchall()
        assert rows == [
            ("ACTIVATE", "exec-active", None),
            ("SUPERSEDE", "exec-late", retired_execution_marker("exec-late")),
        ]
        resolved = {item.cohort_key: item for item in resolve_execution_lineage_groups(connection)}
        assert resolved[BIG_LOTTO_COHORT].lineage_status == "RESOLVED"
        assert resolved[BIG_LOTTO_COHORT].effective_execution_version == "exec-active"
    finally:
        connection.close()


def test_terminal_evidence_paths_never_read_official_draw_rows(tmp_path: Path) -> None:
    connection = _connection()
    evidence = tmp_path / "evidence"
    try:
        _seed_prior_and_terminal(connection)
        connection.commit()
        connection.execute("ATTACH DATABASE ':memory:' AS official")
        connection.execute(
            "CREATE TABLE official.draws(draw_id TEXT PRIMARY KEY, winning_numbers TEXT)"
        )
        connection.execute(
            "INSERT INTO official.draws(draw_id,winning_numbers) VALUES('115000103','secret')"
        )
        connection.commit()
        denied_reads: list[str] = []

        def deny_official_draw_reads(
            action: int,
            table_name: str | None,
            _column_name: str | None,
            database_name: str | None,
            _source: str | None,
        ) -> int:
            if action == sqlite3.SQLITE_READ and database_name == "official":
                denied_reads.append(f"{table_name}.{_column_name}")
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        connection.set_authorizer(deny_official_draw_reads)
        plan = plan_terminal_evidence_chains(connection, evidence)
        assert len(plan.candidates) == 1

        connection.execute("BEGIN IMMEDIATE")
        record_terminal_evidence_chains(connection, evidence, decision_actor="test-owner")
        connection.commit()
        resolved = {item.cohort_key: item for item in resolve_execution_lineage_groups(connection)}

        assert resolved[COHORT].lineage_status == "RESOLVED"
        assert resolved[COHORT].effective_execution_version == "exec-new"
        assert not denied_reads
    finally:
        connection.close()


def test_cli_preview_is_read_only_and_flag_requires_chain_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    connection = _connection()
    target = tmp_path / ".task-data" / "_scratch" / "formal-clone.sqlite3"
    target.parent.mkdir(parents=True)
    _seed_prior_and_terminal(connection)
    _seed_prior_and_terminal(connection, strategy_id="big-lotto", lottery_type="BIG_LOTTO")
    for run_id, created_at, version in (
        ("run-skip-old", "2026-01-01T00:00:00Z", "exec-skip-old"),
        ("run-skip-new", "2026-02-01T00:00:00Z", "exec-skip-new"),
    ):
        _seed_run(
            connection,
            run_id=run_id,
            created_at=created_at,
            execution_version=version,
            strategy_id="skip",
            valid_manifest=False,
        )
    connection.commit()
    destination = sqlite3.connect(target)
    try:
        connection.backup(destination)
    finally:
        destination.close()
        connection.close()

    def freshness_pass(
        _name: str,
        _argv: Sequence[str] | None = None,
        *,
        repo_path: Path | None = None,
        stdout: TextIO | None = None,
        stderr: TextIO | None = None,
    ) -> int:
        del _name, _argv, repo_path, stdout, stderr
        return 0

    monkeypatch.setattr(merge_module, "check_main_freshness", freshness_pass)
    monkeypatch.setattr(merge_module, "canonical_project_root", lambda: tmp_path)

    def scratch_target(_path: Path, _root: Path) -> bool:
        return True

    monkeypatch.setattr(merge_module, "is_project_scratch_database_boundary", scratch_target)
    monkeypatch.setattr(
        merge_module, "_registered_backfill_database", lambda: tmp_path / "formal.sqlite3"
    )

    result = merge_module.main(
        [
            "--chain-multi-version-cohorts",
            "--terminal-evidence-only",
            "--clone-target",
            str(target),
        ]
    )
    assert result == 0
    output = capsys.readouterr().out
    assert "Terminal-evidence lineage plans: 2" in output
    assert "LOTTERY BIG_LOTTO: will_chain=1, skipped=0, skip_reasons=none" in output
    assert (
        "LOTTERY DAILY_539: will_chain=1, skipped=1, skip_reasons=NO_MATCHING_RUN_MANIFEST:1"
    ) in output
    assert "RETIRE DAILY_539|multi|v1|exec-old" in output
    assert "EFFECTIVE DAILY_539|multi|v1|exec-new" in output
    assert "Preview only; no database or evidence files were written." in output
    assert not (target.parent / "lineage-terminal-evidence").exists()
    readback = sqlite3.connect(target)
    try:
        assert readback.execute(
            "SELECT COUNT(*) FROM replay_backfill_execution_lineage"
        ).fetchone() == (0,)
    finally:
        readback.close()

    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr("sys.stdin", Terminal("y\n"))
    monkeypatch.setattr("builtins.input", lambda _prompt="": "y")

    def no_space_reservation(_workload_bytes: int) -> int:
        return 0

    monkeypatch.setattr(merge_module, "clone_space_requirement", no_space_reservation)
    before_hash = merge_module._sha256(target)
    executed = merge_module.main(
        [
            "--chain-multi-version-cohorts",
            "--terminal-evidence-only",
            "--execute",
            "--clone-target",
            str(target),
        ]
    )
    assert executed == 0
    after_hash = merge_module._sha256(target)
    record = json.loads(
        (target.parent / "clone-merge-changelog.jsonl").read_text().splitlines()[-1]
    )
    assert record["operation"] == "chain_multi_version_cohorts_terminal_evidence"
    assert record["before_sha256"] == before_hash
    assert record["after_sha256"] == after_hash

    with pytest.raises(SystemExit):
        merge_module.main(["--terminal-evidence-only"])


def test_leading_warmup_named_different_strategy_is_refused_before_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / ".task-data" / "_scratch" / "terminal-source-different.sqlite3"
    target.parent.mkdir(parents=True)
    connection = _connection()
    try:
        _seed_undecided_ticket_versions(connection, strategy_id="source-different")
        connection.commit()
        destination = sqlite3.connect(target)
        try:
            connection.backup(destination)
        finally:
            destination.close()
    finally:
        connection.close()
    registry_path = tmp_path / "strategy_source_parity.json"
    registry_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "entries": [
                    {
                        "lottery_type": "DAILY_539",
                        "strategy_id": "source-different",
                        "strategy_version": "v1",
                        "conclusion": "DIFFERENT",
                        "compared_periods": 40,
                        "different_periods": 2,
                        "reason": "source parity differs",
                        "evidence_path": ".task-data/_scratch/parity/report.csv",
                        "repaired_strategy_id": "source-different__source_v1",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        merge_module,
        "load_strategy_source_parity",
        lambda: load_strategy_source_parity(registry_path),
    )
    def freshness_pass(
        _name: str,
        _argv: Sequence[str] | None = None,
        *,
        repo_path: Path | None = None,
        stdout: TextIO | None = None,
        stderr: TextIO | None = None,
    ) -> int:
        del _name, _argv, repo_path, stdout, stderr
        return 0

    def is_scratch(_path: Path, _root: Path) -> bool:
        return True

    monkeypatch.setattr(merge_module, "check_main_freshness", freshness_pass)
    monkeypatch.setattr(merge_module, "canonical_project_root", lambda: tmp_path)
    monkeypatch.setattr(merge_module, "is_project_scratch_database_boundary", is_scratch)
    monkeypatch.setattr(
        merge_module, "_registered_backfill_database", lambda: tmp_path / "formal.sqlite3"
    )
    before = hashlib.sha256(target.read_bytes()).hexdigest()

    result = merge_module.main(
        [
            "--chain-multi-version-cohorts",
            "--terminal-evidence-only",
            "--allow-leading-warmup",
            "--only-strategy",
            "source-different",
            "--execute",
            "--clone-target",
            str(target),
        ]
    )

    after = hashlib.sha256(target.read_bytes()).hexdigest()
    assert result == 1
    assert "source parity blocks explicit activation" in capsys.readouterr().err
    assert after == before


def test_cli_preview_displays_superseded_terminal_transition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / ".task-data" / "_scratch" / "formal-clone.sqlite3"
    _make_advanced_terminal_clone(target)

    def freshness_pass(
        _name: str,
        _argv: Sequence[str] | None = None,
        *,
        repo_path: Path | None = None,
        stdout: TextIO | None = None,
        stderr: TextIO | None = None,
    ) -> int:
        del _name, _argv, repo_path, stdout, stderr
        return 0

    monkeypatch.setattr(merge_module, "check_main_freshness", freshness_pass)
    monkeypatch.setattr(merge_module, "canonical_project_root", lambda: tmp_path)

    def allow_synthetic_scratch(_path: Path, _root: Path) -> bool:
        return True

    monkeypatch.setattr(
        merge_module, "is_project_scratch_database_boundary", allow_synthetic_scratch
    )
    monkeypatch.setattr(
        merge_module, "_registered_backfill_database", lambda: tmp_path / "formal.sqlite3"
    )

    result = merge_module.main(
        [
            "--chain-multi-version-cohorts",
            "--terminal-evidence-only",
            "--clone-target",
            str(target),
        ]
    )

    assert result == 0
    rendered = capsys.readouterr().out
    assert "SUPERSEDE DAILY_539|multi|v1|exec-new->exec-later|run=run-later|sha256=" in rendered
    assert "EFFECTIVE DAILY_539|multi|v1|exec-later" in rendered
    assert "Preview only; no database or evidence files were written." in rendered


def test_locked_plan_rejects_superseded_terminal_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / ".task-data" / "_scratch" / "formal-clone.sqlite3"
    _make_advanced_terminal_clone(target)
    actual_plan = merge_module.plan_terminal_evidence_chains
    identities: list[tuple[object, ...]] = []
    plan_options: list[dict[str, object]] = []
    calls = 0

    def plan_with_old_tip_drift(
        connection: sqlite3.Connection,
        evidence: Path,
        **options: object,
    ) -> TerminalEvidencePlan:
        nonlocal calls
        plan_options.append(options)
        # Keep a synthetic candidate while the new gate's real ticket evidence is
        # absent from this older clone fixture; the assertion below covers option
        # consistency across preview and post-confirmation replanning.
        plan = actual_plan(connection, evidence)
        if calls == 0:
            identities.append(merge_module._terminal_plan_identity(plan))
        else:
            changed = replace(plan.candidates[0], superseded_terminal="exec-drifted")
            plan = replace(plan, candidates=(changed, *plan.candidates[1:]))
            identities.append(merge_module._terminal_plan_identity(plan))
        calls += 1
        return plan

    monkeypatch.setattr(merge_module, "plan_terminal_evidence_chains", plan_with_old_tip_drift)
    monkeypatch.setattr(merge_module, "canonical_project_root", lambda: tmp_path)

    def allow_synthetic_scratch(_path: Path, _root: Path) -> bool:
        return True

    monkeypatch.setattr(
        merge_module, "is_project_scratch_database_boundary", allow_synthetic_scratch
    )
    monkeypatch.setattr(
        merge_module, "_registered_backfill_database", lambda: tmp_path / "formal.sqlite3"
    )

    def no_recovery_needed(_target: Path, _lease: Path | None = None) -> None:
        return None

    @contextmanager
    def no_lease(_path: Path, _task_id: str) -> Generator[None]:
        yield

    @contextmanager
    def no_writer_lock(_target: Path) -> Generator[None]:
        yield

    def backup_must_not_run(
        _target: Path,
        _backup: Path,
        *,
        workload_bytes: int = 0,
        preserve_failed: bool = False,
    ) -> merge_module.BackupArtifact:
        del _target, _backup, workload_bytes, preserve_failed
        pytest.fail("backup must not run after plan drift")

    class InteractiveInput(io.StringIO):
        def isatty(self) -> bool:
            return True

    def confirm_yes(_prompt: str = "") -> str:
        return "y"

    monkeypatch.setattr(merge_module, "_check_recovery_needed", no_recovery_needed)
    monkeypatch.setattr(merge_module, "_lease", no_lease)
    monkeypatch.setattr(merge_module, "_acquire_writer_lock", no_writer_lock)
    monkeypatch.setattr(merge_module.sys, "stdin", InteractiveInput())
    monkeypatch.setattr("builtins.input", confirm_yes)
    monkeypatch.setattr(merge_module, "_backup", backup_must_not_run)

    with pytest.raises(ValueError, match="terminal-evidence plan changed after confirmation"):
        merge_module._chain_terminal_evidence_cohorts(
            execute=True,
            clone_target=target,
            allow_leading_warmup=True,
            only_strategy=("multi",),
        )

    assert calls == 2
    assert plan_options == [
        {
            "allow_leading_warmup": True,
            "only_strategy": ("multi",),
            "verify_undecided_activation_compatibility": True,
        },
        {
            "allow_leading_warmup": True,
            "only_strategy": ("multi",),
            "verify_undecided_activation_compatibility": True,
        },
    ]
    assert len(identities) == 2
    assert identities[0] != identities[1]
    assert not list(target.parent.glob("*.pre-lineage-terminal.sqlite3"))


def test_mismatched_retirement_edge_is_refused() -> None:
    connection = _connection()
    try:
        connection.execute("BEGIN IMMEDIATE")
        with pytest.raises(ValueError, match="retirement edge must name"):
            record_execution_lineage_decision(
                connection,
                ExecutionLineageDecision(
                    decision_id="bad-retirement",
                    decision_type="SUPERSEDE",
                    lottery_type="DAILY_539",
                    strategy_id="multi",
                    strategy_version="v1",
                    execution_version="exec-old",
                    replacement_execution_version=retired_execution_marker("exec-other"),
                    decision_actor="test-owner",
                    decision_basis="test",
                    source_locator="test",
                ),
            )
        connection.rollback()
    finally:
        connection.close()


def _seed_existing_ab_chain(
    connection: sqlite3.Connection, evidence: Path, *, tip_draw: str = "115000001"
) -> None:
    _seed_run(
        connection,
        run_id="run-a",
        created_at="2026-01-01T00:00:00Z",
        execution_version="exec-a",
    )
    _seed_run(
        connection,
        run_id="run-b",
        created_at="2026-02-01T00:00:00Z",
        execution_version="exec-b",
        targets=(tip_draw,),
    )
    connection.commit()
    connection.execute("BEGIN IMMEDIATE")
    record_latest_complete_chains(connection, evidence, decision_actor="test-owner")
    connection.commit()


@pytest.mark.parametrize(
    ("warmup_count", "complete_count"),
    [(1, 2092), (300, 1793)],
)
def test_leading_warmup_version_requires_opt_in_and_advances_when_enabled(
    tmp_path: Path, warmup_count: int, complete_count: int
) -> None:
    connection = _connection()
    evidence = tmp_path / "evidence"
    try:
        _seed_existing_ab_chain(connection, evidence)
        total = warmup_count + complete_count
        statuses = ("NOT_ELIGIBLE",) * warmup_count + ("COMPLETE",) * complete_count
        # The last target is the draw the chain tip evaluates.
        targets = (*(str(110000001 + i) for i in range(total - 1)), "115000001")
        _seed_run(
            connection,
            run_id="run-c",
            created_at="2026-03-01T00:00:00Z",
            execution_version="exec-c",
            statuses=statuses,
            targets=targets,
        )
        _seed_trusted_warmup_reason(connection, "run-c")
        connection.commit()

        default_plan = plan_terminal_evidence_chains(connection, evidence)
        assert len(default_plan.candidates) == 1
        default_candidate = default_plan.candidates[0]
        assert default_candidate.superseded_terminal is None
        assert default_candidate.effective_execution_version == "exec-b"
        assert [prior.execution_version for prior in default_candidate.priors] == ["exec-c"]

        opt_in_plan = plan_terminal_evidence_chains(connection, evidence, allow_leading_warmup=True)
        assert len(opt_in_plan.candidates) == 1
        opt_in_candidate = opt_in_plan.candidates[0]
        assert not opt_in_candidate.activate_terminal
        assert opt_in_candidate.superseded_terminal == "exec-b"
        assert opt_in_candidate.effective_execution_version == "exec-c"
        assert not opt_in_candidate.priors

        connection.execute("BEGIN IMMEDIATE")
        record_terminal_evidence_chains(
            connection,
            evidence,
            decision_actor="test-owner",
            allow_leading_warmup=True,
        )
        connection.commit()
        resolution = next(
            item
            for item in resolve_execution_lineage_groups(connection)
            if item.cohort_key == COHORT
        )
        assert resolution.lineage_status == "RESOLVED"
        assert resolution.effective_execution_version == "exec-c"
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("statuses", "targets"),
    [
        (
            ("COMPLETE", "NOT_ELIGIBLE", "COMPLETE"),
            ("110000001", "110000002", "110000003"),
        ),
        (
            ("NOT_ELIGIBLE", "COMPLETE", "NOT_ELIGIBLE", "COMPLETE"),
            ("110000001", "110000002", "110000003", "110000004"),
        ),
        (
            ("COMPLETE", "COMPLETE", "NOT_ELIGIBLE"),
            ("110000001", "110000002", "110000003"),
        ),
    ],
)
def test_non_leading_not_eligible_still_retires_with_opt_in(
    tmp_path: Path, statuses: tuple[str, ...], targets: tuple[str, ...]
) -> None:
    connection = _connection()
    evidence = tmp_path / "evidence"
    try:
        _seed_existing_ab_chain(connection, evidence)
        _seed_run(
            connection,
            run_id="run-c",
            created_at="2026-03-01T00:00:00Z",
            execution_version="exec-c",
            statuses=statuses,
            targets=targets,
        )
        connection.commit()

        plan = plan_terminal_evidence_chains(connection, evidence, allow_leading_warmup=True)
        assert len(plan.candidates) == 1
        candidate = plan.candidates[0]
        assert candidate.superseded_terminal is None
        assert candidate.effective_execution_version == "exec-b"
        assert [prior.execution_version for prior in candidate.priors] == ["exec-c"]

        connection.execute("BEGIN IMMEDIATE")
        record_terminal_evidence_chains(
            connection,
            evidence,
            decision_actor="test-owner",
            allow_leading_warmup=True,
        )
        connection.commit()
        resolution = next(
            item
            for item in resolve_execution_lineage_groups(connection)
            if item.cohort_key == COHORT
        )
        assert resolution.effective_execution_version == "exec-b"
    finally:
        connection.close()


@pytest.mark.parametrize("bad_status", ["FAILED", "TYPED_CLOSURE"])
def test_failed_or_typed_closure_still_retires_with_opt_in(tmp_path: Path, bad_status: str) -> None:
    connection = _connection()
    evidence = tmp_path / "evidence"
    try:
        _seed_existing_ab_chain(connection, evidence)
        _seed_run(
            connection,
            run_id="run-c",
            created_at="2026-03-01T00:00:00Z",
            execution_version="exec-c",
            statuses=("NOT_ELIGIBLE", "COMPLETE", bad_status),
            targets=("110000001", "110000002", "110000003"),
        )
        connection.commit()

        plan = plan_terminal_evidence_chains(connection, evidence, allow_leading_warmup=True)
        assert len(plan.candidates) == 1
        candidate = plan.candidates[0]
        assert candidate.superseded_terminal is None
        assert candidate.effective_execution_version == "exec-b"
        assert [prior.execution_version for prior in candidate.priors] == ["exec-c"]
    finally:
        connection.close()


def test_zero_complete_all_not_eligible_still_retires_with_opt_in(tmp_path: Path) -> None:
    connection = _connection()
    evidence = tmp_path / "evidence"
    try:
        _seed_existing_ab_chain(connection, evidence)
        _seed_run(
            connection,
            run_id="run-c",
            created_at="2026-03-01T00:00:00Z",
            execution_version="exec-c",
            statuses=("NOT_ELIGIBLE", "NOT_ELIGIBLE", "NOT_ELIGIBLE"),
            targets=("110000001", "110000002", "110000003"),
        )
        connection.commit()

        plan = plan_terminal_evidence_chains(connection, evidence, allow_leading_warmup=True)
        assert len(plan.candidates) == 1
        candidate = plan.candidates[0]
        assert candidate.superseded_terminal is None
        assert candidate.effective_execution_version == "exec-b"
        assert [prior.execution_version for prior in candidate.priors] == ["exec-c"]
    finally:
        connection.close()


def test_undecided_cohort_activates_leading_warmup_terminal_when_enabled(
    tmp_path: Path,
) -> None:
    connection = _connection()
    evidence = tmp_path / "evidence"
    try:
        _seed_run(
            connection,
            run_id="run-old",
            created_at="2026-01-01T00:00:00Z",
            execution_version="exec-old",
            valid_manifest=False,
        )
        _seed_run(
            connection,
            run_id="run-new",
            created_at="2026-02-01T00:00:00Z",
            execution_version="exec-new",
            statuses=("NOT_ELIGIBLE", "COMPLETE"),
            targets=("99000001", "100000001"),
        )
        _seed_trusted_warmup_reason(connection, "run-new")
        connection.commit()

        default_plan = plan_terminal_evidence_chains(connection, evidence)
        assert not default_plan.candidates
        assert [item.reason for item in default_plan.skipped] == ["NO_MATCHING_RUN_MANIFEST"]

        opt_in_plan = plan_terminal_evidence_chains(connection, evidence, allow_leading_warmup=True)
        assert len(opt_in_plan.candidates) == 1
        candidate = opt_in_plan.candidates[0]
        assert candidate.activate_terminal
        assert candidate.effective_execution_version == "exec-new"
        assert [prior.execution_version for prior in candidate.priors] == ["exec-old"]
    finally:
        connection.close()


def test_named_leading_warmup_activation_checks_ticket_coverage_and_faces(
    tmp_path: Path,
) -> None:
    connection = _connection()
    try:
        _seed_undecided_ticket_versions(connection)
        connection.commit()

        plan = plan_terminal_evidence_chains(
            connection,
            tmp_path / "evidence",
            allow_leading_warmup=True,
            only_strategy=("multi",),
            verify_undecided_activation_compatibility=True,
        )

        assert len(plan.candidates) == 1
        assert plan.candidates[0].effective_execution_version == "exec-new"
        assert not plan.skipped
    finally:
        connection.close()


def test_named_terminal_selection_records_only_selected_method(
    tmp_path: Path,
) -> None:
    connection = _connection()
    evidence = tmp_path / "evidence"
    try:
        _seed_undecided_ticket_versions(connection)
        for run_id, created_at, execution_version in (
            ("other-old-run", "2026-01-01T00:00:00Z", "other-old"),
            ("other-new-run", "2026-02-01T00:00:00Z", "other-new"),
        ):
            _seed_run(
                connection,
                run_id=run_id,
                created_at=created_at,
                execution_version=execution_version,
                strategy_id="other",
            )
        connection.commit()

        plan = plan_terminal_evidence_chains(
            connection,
            evidence,
            allow_leading_warmup=True,
            only_strategy=("multi",),
            verify_undecided_activation_compatibility=True,
        )
        assert [candidate.cohort_key for candidate in plan.candidates] == [COHORT]

        connection.execute("BEGIN IMMEDIATE")
        recorded = record_terminal_evidence_chains(
            connection,
            evidence,
            decision_actor="test-owner",
            allow_leading_warmup=True,
            only_strategy=("multi",),
            verify_undecided_activation_compatibility=True,
        )
        connection.commit()

        assert [candidate.cohort_key for candidate in recorded.candidates] == [COHORT]
        decisions = connection.execute(
            "SELECT DISTINCT strategy_id FROM replay_backfill_execution_lineage"
        ).fetchall()
        assert decisions == [("multi",)]
    finally:
        connection.close()


def test_named_terminal_selection_rejects_unknown_method(tmp_path: Path) -> None:
    connection = _connection()
    try:
        _seed_undecided_ticket_versions(connection)
        connection.commit()
        with pytest.raises(ValueError, match="unknown strategy"):
            plan_terminal_evidence_chains(
                connection,
                tmp_path / "evidence",
                only_strategy=("typo",),
            )
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("new_targets", "new_statuses", "changed_ticket", "reason"),
    [
        (
            ("114999999", "115000001"),
            ("NOT_ELIGIBLE", "COMPLETE"),
            False,
            "COMPLETED_PERIODS_NOT_COVERED(prior=exec-old,old=2,new=1,missing=1)",
        ),
        (
            ("114999999", "115000001", "115000002"),
            ("NOT_ELIGIBLE", "COMPLETE", "COMPLETE"),
            True,
            "TICKET_FACE_MISMATCH(prior=exec-old,old=2,new=2,common=2,different=1)",
        ),
    ],
    ids=["shorter-version", "changed-ticket"],
)
def test_named_leading_warmup_activation_rejects_coverage_or_ticket_mismatch(
    tmp_path: Path,
    new_targets: tuple[str, ...],
    new_statuses: tuple[str, ...],
    changed_ticket: bool,
    reason: str,
) -> None:
    connection = _connection()
    try:
        _seed_undecided_ticket_versions(
            connection,
            new_targets=new_targets,
            new_statuses=new_statuses,
            changed_new_ticket=changed_ticket,
        )
        connection.commit()

        plan = plan_terminal_evidence_chains(
            connection,
            tmp_path / "evidence",
            allow_leading_warmup=True,
            only_strategy=("multi",),
            verify_undecided_activation_compatibility=True,
        )

        assert not plan.candidates
        assert [item.reason for item in plan.skipped] == [reason]
    finally:
        connection.close()


def test_named_leading_warmup_activation_rejects_middle_typed_closure(
    tmp_path: Path,
) -> None:
    connection = _connection()
    try:
        _seed_undecided_ticket_versions(
            connection,
            new_targets=("115000001", "115000002", "115000003"),
            new_statuses=("COMPLETE", "TYPED_CLOSURE", "COMPLETE"),
            trusted_warmup=False,
        )
        connection.execute(
            "UPDATE replay_backfill_runs SET manifest_json='{}' WHERE run_id='ticket-old-run'"
        )
        connection.commit()

        plan = plan_terminal_evidence_chains(
            connection,
            tmp_path / "evidence",
            allow_leading_warmup=True,
            only_strategy=("multi",),
            verify_undecided_activation_compatibility=True,
        )

        assert not plan.candidates
        assert len(plan.skipped) == 1
        assert plan.skipped[0].reason.startswith("TYPED_CLOSURE(")
        assert "typed_closure=1" in plan.skipped[0].reason
        assert "within_selection=3" in plan.skipped[0].reason
    finally:
        connection.close()


def test_named_leading_warmup_activation_rejects_untrusted_warmup_reason(
    tmp_path: Path,
) -> None:
    connection = _connection()
    try:
        _seed_undecided_ticket_versions(connection, trusted_warmup=False)
        connection.commit()

        plan = plan_terminal_evidence_chains(
            connection,
            tmp_path / "evidence",
            allow_leading_warmup=True,
            only_strategy=("multi",),
            verify_undecided_activation_compatibility=True,
        )

        assert not plan.candidates
        assert [item.reason for item in plan.skipped] == [
            "UNTRUSTED_LEADING_WARMUP_REASON"
        ]
    finally:
        connection.close()


def test_named_leading_warmup_requires_strategy_name_at_cli(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as error:
        merge_module.main(
            [
                "--chain-multi-version-cohorts",
                "--terminal-evidence-only",
                "--allow-leading-warmup",
            ]
        )
    assert error.value.code == 2
    assert "requires at least one --only-strategy NAME" in capsys.readouterr().err


def _roster_digest(summary: dict[str, object]) -> str:
    normalized = json.loads(json.dumps(summary))
    encoded = json.dumps(
        normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _roster_contract(
    targets: tuple[str, ...], *, contract_id: str = "roster-v1"
) -> dict[str, object]:
    summary: dict[str, object] = {
        "contract_id": contract_id,
        "lottery_type": "DAILY_539",
        "strategy_id": "multi",
        "strategy_version": "v1",
        "dataset_identity": "roster-dataset-v1",
        "target_draw_ids": list(targets),
        "precommitted_at": "2025-12-01T00:00:00Z",
        "selection_boundary": "115000102",
    }
    return {
        **summary,
        "precommitted": True,
        "source_summary_sha256": _roster_digest(summary),
    }


def _seed_roster_candidate(
    connection: sqlite3.Connection,
    contract: dict[str, object],
    *,
    run_id: str,
    targets: tuple[str, ...],
    statuses: tuple[str, ...] | None = None,
    row_dataset: str = "roster-dataset-v1",
    manifest_dataset: str = "roster-dataset-v1",
    source_hash: str | None = None,
    omit_source_hash: bool = False,
    duplicate_last_target: bool = False,
    warmup_payload: str | None = None,
) -> None:
    actual_statuses = statuses or ("COMPLETE",) * len(targets)
    _seed_run(
        connection,
        run_id=run_id,
        created_at="2026-02-01T00:00:00Z",
        execution_version="exec-new",
        targets=(*targets[:-1], "115000020") if duplicate_last_target else targets,
        statuses=actual_statuses,
    )
    if duplicate_last_target:
        connection.execute(
            "UPDATE replay_backfill_cells SET dataset_identity='duplicate-dataset', "
            "target_draw_id=? WHERE cell_identity=?",
            (targets[-1], f"cell:{run_id}:{len(targets) - 1}"),
        )
    manifest: dict[str, object] = {
        "run_id": run_id,
        "lottery_type": "DAILY_539",
        "target_draw_ids": list(targets),
        "dataset_identity": manifest_dataset,
        "selection_contract_id": contract["contract_id"],
        "strategies": [
            {
                "strategy_id": "multi",
                "strategy_version": "v1",
                "execution_version": "exec-new",
            }
        ],
    }
    if not omit_source_hash:
        manifest["source_summary_sha256"] = (
            contract["source_summary_sha256"] if source_hash is None else source_hash
        )
    connection.execute(
        "UPDATE replay_backfill_runs SET manifest_json=? WHERE run_id=?",
        (json.dumps(manifest), run_id),
    )
    if not duplicate_last_target:
        connection.execute(
            "UPDATE replay_backfill_cells SET dataset_identity=? WHERE cell_identity IN "
            "(SELECT cell_identity FROM replay_backfill_run_cells WHERE run_id=?)",
            (row_dataset, run_id),
        )
    if warmup_payload is not None:
        connection.execute(
            "UPDATE replay_backfill_cells SET payload_json=? WHERE execution_version=? "
            "AND execution_status='NOT_ELIGIBLE' AND cell_identity IN "
            "(SELECT cell_identity FROM replay_backfill_run_cells WHERE run_id=?)",
            (warmup_payload, "exec-new", run_id),
        )


@pytest.mark.parametrize(
    ("case", "accepted"),
    [
        ("full", True),
        ("half", False),
        ("wrong_ids", False),
        ("wrong_dataset", False),
        ("wrong_hash", False),
        ("missing_hash", False),
        ("duplicate", False),
        ("no_complete", False),
        ("sparse", True),
    ],
)
def test_independent_roster_opt_in_p5rt_cases(tmp_path: Path, case: str, accepted: bool) -> None:
    full = tuple(str(115000001 + index) for index in range(8))
    sparse = (full[1], full[3], full[7])
    targets = sparse if case == "sparse" else full
    contract = _roster_contract(targets, contract_id=f"{case}-contract")
    observed = targets
    statuses = None
    row_dataset = "roster-dataset-v1"
    manifest_dataset = "roster-dataset-v1"
    source_hash = None
    omit_source_hash = False
    duplicate_last_target = False
    if case == "half":
        observed = full[:4]
    elif case == "wrong_ids":
        observed = (*full[:-1], "115000099")
    elif case == "wrong_dataset":
        row_dataset = manifest_dataset = "other-dataset"
    elif case == "wrong_hash":
        source_hash = "f" * 64
    elif case == "missing_hash":
        omit_source_hash = True
    elif case == "duplicate":
        duplicate_last_target = True
    elif case == "no_complete":
        statuses = ("TYPED_CLOSURE",) * len(full)

    connection = _connection()
    evidence = tmp_path / "evidence"
    try:
        _seed_run(
            connection,
            run_id="run-old",
            created_at="2026-01-01T00:00:00Z",
            execution_version="exec-old",
            valid_manifest=False,
        )
        _seed_roster_candidate(
            connection,
            contract,
            run_id="run-new",
            targets=observed,
            statuses=statuses,
            row_dataset=row_dataset,
            manifest_dataset=manifest_dataset,
            source_hash=source_hash,
            omit_source_hash=omit_source_hash,
            duplicate_last_target=duplicate_last_target,
        )
        connection.commit()
        key = ("DAILY_539", "multi", "v1")
        plan = plan_terminal_evidence_chains(
            connection, evidence, independent_rosters={key: contract}
        )
        assert bool(plan.candidates) is accepted
        if accepted:
            assert plan.candidates[0].effective_execution_version == "exec-new"
        else:
            assert any(
                item.reason
                in {
                    "INDEPENDENT_ROSTER_MISMATCH",
                    "INDEPENDENT_ROSTER_UNKNOWN",
                    "NO_MATCHING_RUN_MANIFEST",
                    "NO_COMPLETE_EXECUTION",
                }
                for item in plan.skipped
            )
        assert not connection.in_transaction
    finally:
        connection.close()


def test_independent_roster_opt_in_missing_roster_is_unknown(tmp_path: Path) -> None:
    connection = _connection()
    try:
        _seed_prior_and_terminal(connection)
        connection.commit()
        plan = plan_terminal_evidence_chains(
            connection, tmp_path / "evidence", independent_rosters={}
        )
        assert plan.candidates == ()
        assert [item.reason for item in plan.skipped] == ["INDEPENDENT_ROSTER_UNKNOWN"]
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("case", "statuses", "complete_count", "excluded_count"),
    [
        ("all_complete", ("COMPLETE", "COMPLETE", "COMPLETE", "COMPLETE"), 4, 0),
        ("leading_not_eligible", ("NOT_ELIGIBLE", "COMPLETE", "COMPLETE", "COMPLETE"), 3, 1),
        ("middle_not_eligible", ("COMPLETE", "NOT_ELIGIBLE", "COMPLETE", "COMPLETE"), 3, 1),
        ("zero_complete", ("NOT_ELIGIBLE", "NOT_ELIGIBLE", "NOT_ELIGIBLE", "NOT_ELIGIBLE"), 0, 4),
    ],
)
@pytest.mark.parametrize("allow_leading_warmup", [False, True], ids=["warmup-off", "warmup-on"])
@pytest.mark.parametrize("use_full_roster", [False, True], ids=["roster-omitted", "full-roster"])
def test_terminal_joint_warmup_independent_roster_p5wx1_matrix(
    tmp_path: Path,
    case: str,
    statuses: tuple[str, ...],
    complete_count: int,
    excluded_count: int,
    allow_leading_warmup: bool,
    use_full_roster: bool,
) -> None:
    """Exercise the joint flags against one unchanged run and an existing B tip."""
    targets = tuple(str(115000001 + index) for index in range(len(statuses)))
    contract = _roster_contract(targets, contract_id=f"p5wx1-{case}-roster")
    connection = _connection()
    evidence = tmp_path / f"p5wx1-{case}-{allow_leading_warmup}-{use_full_roster}"
    try:
        # The tip evaluates a draw that survives a one-draw warm-up in the new run.
        _seed_existing_ab_chain(connection, evidence, tip_draw="115000002")
        before_resolution = next(
            item
            for item in resolve_execution_lineage_groups(connection)
            if item.cohort_key == COHORT
        )
        assert before_resolution.lineage_status == "RESOLVED"
        assert before_resolution.effective_execution_version == "exec-b"
        before_lineage_rows = connection.execute(
            "SELECT decision_type,execution_version,replacement_execution_version "
            "FROM replay_backfill_execution_lineage WHERE lottery_type=? AND strategy_id=? "
            "AND strategy_version=? ORDER BY decision_id",
            COHORT,
        ).fetchall()
        _seed_roster_candidate(
            connection,
            contract,
            run_id="run-new",
            targets=targets,
            statuses=statuses,
            warmup_payload=(
                json.dumps(
                    {
                        "source_history_provenance_status": "VERIFIED",
                        "error_reason": "InsufficientHistory: required causal history unavailable",
                    }
                )
                if case == "leading_not_eligible"
                else None
            ),
        )
        connection.commit()

        if use_full_roster:
            plan = plan_terminal_evidence_chains(
                connection,
                evidence,
                allow_leading_warmup=allow_leading_warmup,
                independent_rosters={COHORT: contract},
            )
        else:
            # Leave independent_rosters genuinely unprovided; None and {} differ.
            plan = plan_terminal_evidence_chains(
                connection,
                evidence,
                allow_leading_warmup=allow_leading_warmup,
            )

        assert complete_count == sum(status == "COMPLETE" for status in statuses)
        assert excluded_count == len(statuses) - complete_count
        assert len(plan.candidates) <= 1
        candidate = plan.candidates[0] if plan.candidates else None
        selected_version = candidate.effective_execution_version if candidate else None
        replaced_version = candidate.superseded_terminal if candidate else None
        skip_reasons = tuple(item.reason for item in plan.skipped)

        if case == "all_complete":
            expected = ("exec-new", "exec-b", ())
        elif case == "leading_not_eligible" and not use_full_roster:
            expected = ("exec-new", "exec-b", ()) if allow_leading_warmup else ("exec-b", None, ())
        elif case == "leading_not_eligible" and use_full_roster and allow_leading_warmup:
            expected = ("exec-new", "exec-b", ())
        elif use_full_roster:
            expected = (None, None, ("INDEPENDENT_ROSTER_UNKNOWN",))
        else:
            expected = ("exec-b", None, ())

        assert (selected_version, replaced_version, skip_reasons) == expected[:3]
        if selected_version == "exec-b":
            # A null superseded_terminal records no replacement of the old tip.
            assert replaced_version is None

        connection.execute("BEGIN IMMEDIATE")
        if use_full_roster:
            recorded = record_terminal_evidence_chains(
                connection,
                evidence,
                decision_actor="p5wx1-test",
                allow_leading_warmup=allow_leading_warmup,
                independent_rosters={COHORT: contract},
            )
        else:
            recorded = record_terminal_evidence_chains(
                connection,
                evidence,
                decision_actor="p5wx1-test",
                allow_leading_warmup=allow_leading_warmup,
            )
        connection.commit()
        assert recorded == plan

        after_resolution = next(
            item
            for item in resolve_execution_lineage_groups(connection)
            if item.cohort_key == COHORT
        )
        if selected_version is None:
            assert after_resolution.lineage_status == "AMBIGUOUS"
            assert after_resolution.effective_execution_version is None
            assert after_resolution.reason == "OBSERVED_EXECUTION_OUTSIDE_EXPLICIT_CHAIN"
            after_lineage_rows = connection.execute(
                "SELECT decision_type,execution_version,replacement_execution_version "
                "FROM replay_backfill_execution_lineage WHERE lottery_type=? AND strategy_id=? "
                "AND strategy_version=? ORDER BY decision_id",
                COHORT,
            ).fetchall()
            assert after_lineage_rows == before_lineage_rows
        else:
            assert after_resolution.lineage_status == "RESOLVED"
            assert after_resolution.effective_execution_version == selected_version
    finally:
        connection.close()


@pytest.mark.parametrize(
    "payload",
    [
        "{}",
        json.dumps(
            {
                "source_history_provenance_status": "UNKNOWN",
                "error_reason": "InsufficientHistory: required causal history unavailable",
            }
        ),
        json.dumps(
            {
                "source_history_provenance_status": "VERIFIED",
                "error_reason": "InsufficientHistory:   ",
            }
        ),
        '{"source_history_provenance_status":"UNKNOWN",'
        '"source_history_provenance_status":"VERIFIED",'
        '"error_reason":"InsufficientHistory: required causal history unavailable"}',
        "not-json",
    ],
    ids=[
        "missing-reason",
        "unverified-source",
        "empty-reason",
        "duplicate-provenance",
        "invalid-json",
    ],
)
def test_terminal_rejects_untrusted_leading_warmup_even_with_full_roster(
    tmp_path: Path, payload: str
) -> None:
    targets = tuple(str(115000001 + index) for index in range(4))
    contract = _roster_contract(targets, contract_id="p5wx2-untrusted-warmup")
    connection = _connection()
    evidence = tmp_path / "p5wx2-untrusted-warmup"
    try:
        _seed_existing_ab_chain(connection, evidence)
        before = connection.execute(
            "SELECT decision_type,execution_version,replacement_execution_version "
            "FROM replay_backfill_execution_lineage WHERE lottery_type=? AND strategy_id=? "
            "AND strategy_version=? ORDER BY decision_id",
            COHORT,
        ).fetchall()
        _seed_roster_candidate(
            connection,
            contract,
            run_id="run-new",
            targets=targets,
            statuses=("NOT_ELIGIBLE", "COMPLETE", "COMPLETE", "COMPLETE"),
            warmup_payload=payload,
        )
        connection.commit()
        plan = plan_terminal_evidence_chains(
            connection,
            evidence,
            allow_leading_warmup=True,
            independent_rosters={COHORT: contract},
        )
        assert plan.candidates == ()
        assert [item.reason for item in plan.skipped] == ["UNTRUSTED_LEADING_WARMUP_REASON"]

        connection.execute("BEGIN IMMEDIATE")
        recorded = record_terminal_evidence_chains(
            connection,
            evidence,
            decision_actor="p5wx2-test",
            allow_leading_warmup=True,
            independent_rosters={COHORT: contract},
        )
        connection.commit()
        assert recorded == plan
        after = connection.execute(
            "SELECT decision_type,execution_version,replacement_execution_version "
            "FROM replay_backfill_execution_lineage WHERE lottery_type=? AND strategy_id=? "
            "AND strategy_version=? ORDER BY decision_id",
            COHORT,
        ).fetchall()
        assert after == before
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("case", "expected_reason"),
    [
        ("empty_mapping", "INDEPENDENT_ROSTER_UNKNOWN"),
        ("deleted_first_draw", "INDEPENDENT_ROSTER_MISMATCH"),
        ("same_count_wrong_draw", "INDEPENDENT_ROSTER_MISMATCH"),
        ("wrong_summary", "INDEPENDENT_ROSTER_MISMATCH"),
        ("wrong_dataset", "INDEPENDENT_ROSTER_MISMATCH"),
        ("leading_warmup_excluded_from_roster", "INDEPENDENT_ROSTER_MISMATCH"),
    ],
)
def test_terminal_joint_warmup_independent_roster_p5wx1_invalid_contracts(
    tmp_path: Path, case: str, expected_reason: str
) -> None:
    targets = tuple(str(115000001 + index) for index in range(4))
    contract = _roster_contract(targets, contract_id=f"p5wx1-invalid-{case}")
    if case == "deleted_first_draw":
        contract = _roster_contract(targets[1:], contract_id="p5wx1-deleted-first")
    elif case == "same_count_wrong_draw":
        contract = _roster_contract(
            (*targets[:-1], "115000099"), contract_id="p5wx1-same-count-wrong-draw"
        )
    elif case == "leading_warmup_excluded_from_roster":
        contract = _roster_contract(targets[1:], contract_id="p5wx1-warmup-excluded")
    elif case == "wrong_summary":
        contract["source_summary_sha256"] = "f" * 64
    elif case == "wrong_dataset":
        contract["dataset_identity"] = "different-dataset"
        summary = {
            name: contract[name]
            for name in (
                "contract_id",
                "lottery_type",
                "strategy_id",
                "strategy_version",
                "dataset_identity",
                "target_draw_ids",
                "precommitted_at",
                "selection_boundary",
            )
        }
        contract["source_summary_sha256"] = _roster_digest(summary)

    connection = _connection()
    evidence = tmp_path / f"p5wx1-invalid-{case}"
    try:
        _seed_existing_ab_chain(connection, evidence)
        before_resolution = next(
            item
            for item in resolve_execution_lineage_groups(connection)
            if item.cohort_key == COHORT
        )
        assert before_resolution.lineage_status == "RESOLVED"
        assert before_resolution.effective_execution_version == "exec-b"
        before_lineage_rows = connection.execute(
            "SELECT decision_type,execution_version,replacement_execution_version "
            "FROM replay_backfill_execution_lineage WHERE lottery_type=? AND strategy_id=? "
            "AND strategy_version=? ORDER BY decision_id",
            COHORT,
        ).fetchall()
        valid_run_contract = _roster_contract(targets, contract_id="p5wx1-run-roster")
        _seed_roster_candidate(
            connection,
            (contract if case == "leading_warmup_excluded_from_roster" else valid_run_contract),
            run_id="run-new",
            targets=targets,
            statuses=(
                ("NOT_ELIGIBLE", "COMPLETE", "COMPLETE", "COMPLETE")
                if case == "leading_warmup_excluded_from_roster"
                else None
            ),
            warmup_payload=(
                json.dumps(
                    {
                        "source_history_provenance_status": "VERIFIED",
                        "error_reason": "InsufficientHistory: required causal history unavailable",
                    }
                )
                if case == "leading_warmup_excluded_from_roster"
                else None
            ),
        )
        connection.commit()
        if case == "empty_mapping":
            supplied: dict[tuple[str, str, str], dict[str, object]] = {}
        else:
            supplied = {COHORT: contract}
        plan = plan_terminal_evidence_chains(
            connection,
            evidence,
            allow_leading_warmup=True,
            independent_rosters=supplied,
        )
        assert plan.candidates == ()
        assert tuple(item.reason for item in plan.skipped) == (expected_reason,)

        connection.execute("BEGIN IMMEDIATE")
        recorded = record_terminal_evidence_chains(
            connection,
            evidence,
            decision_actor="p5wx1-test",
            allow_leading_warmup=True,
            independent_rosters=supplied,
        )
        connection.commit()
        assert recorded == plan
        after_resolution = next(
            item
            for item in resolve_execution_lineage_groups(connection)
            if item.cohort_key == COHORT
        )
        assert after_resolution.lineage_status == "AMBIGUOUS"
        assert after_resolution.effective_execution_version is None
        assert after_resolution.reason == "OBSERVED_EXECUTION_OUTSIDE_EXPLICIT_CHAIN"
        after_lineage_rows = connection.execute(
            "SELECT decision_type,execution_version,replacement_execution_version "
            "FROM replay_backfill_execution_lineage WHERE lottery_type=? AND strategy_id=? "
            "AND strategy_version=? ORDER BY decision_id",
            COHORT,
        ).fetchall()
        assert after_lineage_rows == before_lineage_rows
    finally:
        connection.close()


def _seed_window(
    connection: sqlite3.Connection,
    execution_version: str,
    created_at: str,
    draws: Sequence[int],
    *,
    strategy_id: str = "multi",
    warmup: int = 0,
) -> None:
    run_id = f"run-{execution_version}-{strategy_id}"
    _seed_run(
        connection,
        run_id=run_id,
        created_at=created_at,
        execution_version=execution_version,
        strategy_id=strategy_id,
        statuses=["NOT_ELIGIBLE"] * warmup + ["COMPLETE"] * (len(draws) - warmup),
        targets=[str(115000000 + draw) for draw in draws],
    )
    if warmup:
        _seed_trusted_warmup_reason(connection, run_id)


def _activate(connection: sqlite3.Connection, execution_version: str, strategy_id: str) -> None:
    connection.commit()
    connection.execute("BEGIN IMMEDIATE")
    record_execution_lineage_decision(
        connection,
        ExecutionLineageDecision(
            decision_id=f"activate-{execution_version}-{strategy_id}",
            decision_type="ACTIVATE",
            lottery_type="DAILY_539",
            strategy_id=strategy_id,
            strategy_version="v1",
            execution_version=execution_version,
            replacement_execution_version=None,
            decision_actor="test-owner",
            decision_basis="test chain root",
            source_locator="test",
            source_sha256="0" * 64,
            source_timestamp="2026-01-01T00:00:00Z",
        ),
    )
    connection.commit()


@pytest.mark.parametrize(
    ("draws", "warmup", "blocked"),
    [
        ((2,), 0, "current=2,new=1,missing=1"),
        ((1, 3), 0, "current=2,new=2,missing=1"),
        ((2, 3), 0, None),
        ((1, 2, 3, 4), 1, None),
        ((1, 2, 3), 0, None),
    ],
    ids=["shorter", "same-count-other-draws", "same-draws", "longer", "other-warmup"],
)
def test_existing_chain_advances_only_when_every_evaluated_draw_is_kept(
    tmp_path: Path, draws: tuple[int, ...], warmup: int, blocked: str | None
) -> None:
    connection = _connection()
    try:
        # The chain tip names draws 1 to 3 and evaluates 2 and 3 after one warm-up draw.
        _seed_window(connection, "tip", "2026-01-01T00:00:00Z", (1, 2, 3), warmup=1)
        _activate(connection, "tip", "multi")
        _seed_window(connection, "later", "2026-02-01T00:00:00Z", draws, warmup=warmup)
        connection.commit()

        plan = plan_terminal_evidence_chains(
            connection, tmp_path / "evidence", allow_leading_warmup=True
        )

        if blocked is None:
            assert not plan.skipped
            assert [item.superseded_terminal for item in plan.candidates] == ["tip"]
        else:
            assert not plan.candidates
            assert [item.reason for item in plan.skipped] == [
                f"SHORTER_EVALUATION_WINDOW({blocked})"
            ]
    finally:
        connection.close()


def test_blocked_cohort_writes_nothing_while_others_advance(tmp_path: Path) -> None:
    connection = _connection()
    try:
        for strategy_id, later in (("blocked", (1,)), ("grown", (1, 2, 3))):
            _seed_window(connection, "tip", "2026-01-01T00:00:00Z", (1, 2), strategy_id=strategy_id)
            _activate(connection, "tip", strategy_id)
            _seed_window(
                connection, "later", "2026-02-01T00:00:00Z", later, strategy_id=strategy_id
            )
        connection.commit()
        connection.execute("BEGIN IMMEDIATE")
        recorded = record_terminal_evidence_chains(
            connection, tmp_path / "evidence", decision_actor="test-owner"
        )
        connection.commit()

        assert [item.cohort_key[1] for item in recorded.candidates] == ["grown"]
        assert [(item.cohort_key[1], item.reason) for item in recorded.skipped] == [
            ("blocked", "SHORTER_EVALUATION_WINDOW(current=2,new=1,missing=1)")
        ]
        assert connection.execute(
            "SELECT COUNT(*) FROM replay_backfill_execution_lineage WHERE strategy_id='blocked'"
        ).fetchone() == (1,)
    finally:
        connection.close()


def test_undecided_cohort_still_activates_a_shorter_newest_version(tmp_path: Path) -> None:
    connection = _connection()
    try:
        _seed_window(connection, "full", "2026-01-01T00:00:00Z", (1, 2, 3))
        _seed_window(connection, "short", "2026-02-01T00:00:00Z", (3,))
        connection.commit()

        plan = plan_terminal_evidence_chains(connection, tmp_path / "evidence")

        assert not plan.skipped
        assert [
            (item.activate_terminal, item.effective_execution_version) for item in plan.candidates
        ] == [(True, "short")]
    finally:
        connection.close()
