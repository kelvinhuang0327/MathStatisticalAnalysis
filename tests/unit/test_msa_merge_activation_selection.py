# pyright: reportPrivateUsage=false

from __future__ import annotations

import hashlib
import io
import json
import sqlite3
from pathlib import Path
from typing import Literal

import pytest
import tools.msa_merge as merge_module
from tests.unit.test_msa_merge_lineage_decisions import _connection, _seed_run
from tools.msa_merge_lineage_decisions import (
    _observed_execution_versions,
    plan_single_version_activations,
)
from tools.msa_merge_lineage_extend import (
    ExtensionCandidate,
    ExtensionDecision,
    ExtensionPlan,
)
from tools.msa_merge_lineage_takeover import (
    TakeoverBatchPlan,
    TakeoverCohort,
    TakeoverPlan,
)

from lottolab.application.strategy_source_parity import load_strategy_source_parity

BOUND = 115000102


class Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


def _add_run(connection: sqlite3.Connection, run_id: str, strategy_id: str, draw: str) -> None:
    """A run that declares DAILY_539/strategy_id/v1 without linking any cell."""
    manifest = {
        "run_id": run_id,
        "lottery_type": "DAILY_539",
        "execution_version": "exec",
        "target_draw_ids": [draw],
        "strategies": [{"strategy_id": strategy_id, "strategy_version": "v1"}],
    }
    connection.execute(
        "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells) VALUES(?,?,1)",
        (run_id, json.dumps(manifest)),
    )


def _link(connection: sqlite3.Connection, run_id: str, cell_run_id: str) -> None:
    connection.execute(
        "INSERT INTO replay_backfill_run_cells(run_id,cell_identity) VALUES(?,?)",
        (run_id, f"cell:{cell_run_id}"),
    )


def test_planner_picks_the_lowest_safe_run_that_declares_and_links(tmp_path: Path) -> None:
    connection = _connection()
    try:
        _seed_run(
            connection, run_id="d-run", strategy_id="s", strategy_version="v1",
            execution_version="exec",
        )
        _add_run(connection, "a-declares-only", "s", "115000001")
        _add_run(connection, "b-unsafe", "s", str(BOUND + 1))
        _link(connection, "b-unsafe", "d-run")
        _add_run(connection, "c-safe", "s", "115000002")
        _link(connection, "c-safe", "d-run")
        connection.commit()

        bounded = plan_single_version_activations(
            connection, tmp_path, selection_bounds={"DAILY_539": BOUND}
        )
        assert [item.run_id for item in bounded.candidates] == ["c-safe"]
        stored = connection.execute(
            "SELECT manifest_json FROM replay_backfill_runs WHERE run_id='c-safe'"
        ).fetchone()[0]
        assert bounded.candidates[0].manifest_bytes == stored.encode()
        assert bounded.candidates[0].source_sha256 == hashlib.sha256(stored.encode()).hexdigest()

        unbounded = plan_single_version_activations(connection, tmp_path)
        assert [item.run_id for item in unbounded.candidates] == ["b-unsafe"]

        none_eligible = plan_single_version_activations(
            connection, tmp_path, selection_bounds={"DAILY_539": BOUND}, eligible_run_ids=set()
        )
        assert [item.reason for item in none_eligible.skipped] == ["NO_MATCHING_RUN_MANIFEST"]
        only_d = plan_single_version_activations(
            connection, tmp_path, selection_bounds={"DAILY_539": BOUND},
            eligible_run_ids={"d-run"},
        )
        assert [item.run_id for item in only_d.candidates] == ["d-run"]
        other_lottery = plan_single_version_activations(
            connection, tmp_path, selection_bounds={"BIG_LOTTO": BOUND}
        )
        assert [item.reason for item in other_lottery.skipped] == ["NO_EXPERIMENT_BOUNDARY"]
    finally:
        connection.close()


def test_version_listing_equals_a_full_group_by() -> None:
    connection = _connection()
    try:
        for index, (strategy, version, execution) in enumerate(
            (("b", "v2", "x"), ("a", "v1", "y"), ("a", "v1", "x"), ("a", "v10", "x"),
             ("a|z", "v1", "x"), ("中文", "v1", "x"))
        ):
            for repeat in range(3):
                _seed_run(
                    connection, run_id=f"run-{index}-{repeat}", strategy_id=strategy,
                    strategy_version=version, execution_version=execution,
                )
        expected: dict[tuple[str, str, str], set[str]] = {}
        for lottery, strategy, version, execution in connection.execute(
            "SELECT lottery_type,strategy_id,strategy_version,execution_version "
            "FROM replay_backfill_cells GROUP BY 1,2,3,4"
        ):
            expected.setdefault((lottery, strategy, version), set()).add(execution)
        assert _observed_execution_versions(connection) == expected
    finally:
        connection.close()


@pytest.fixture
def clone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Clone target with three pending, one multi-version and one unmatched cohort."""
    target = tmp_path / ".task-data" / "_scratch" / "clone.sqlite3"
    target.parent.mkdir(parents=True)
    connection = _connection()
    for name in ("alpha", "beta", "gamma"):
        _seed_run(
            connection, run_id=f"run-{name}", strategy_id=name, strategy_version="v1",
            execution_version="exec",
        )
    for execution in ("old", "new"):
        _seed_run(
            connection, run_id=f"multi-{execution}", strategy_id="multi",
            strategy_version="v1", execution_version=execution,
        )
    _seed_run(
        connection, run_id="unmatched-run", strategy_id="unmatched", strategy_version="v1",
        execution_version="exec",
    )
    connection.execute(
        "UPDATE replay_backfill_runs SET manifest_json='{}' WHERE run_id='unmatched-run'"
    )
    connection.commit()
    destination = sqlite3.connect(target)
    try:
        connection.backup(destination)
    finally:
        destination.close()
        connection.close()

    def fresh(*_args: object, **_kwargs: object) -> int:
        return 0

    def scratch(_path: Path, _root: Path) -> bool:
        return True

    def bound(*_args: object) -> int:
        return BOUND

    def no_space(_bytes: int) -> int:
        return 0

    monkeypatch.setattr(merge_module, "check_main_freshness", fresh)
    monkeypatch.setattr(merge_module, "draw_upper_bound", bound)
    monkeypatch.setattr(merge_module, "canonical_project_root", lambda: tmp_path)
    monkeypatch.setattr(merge_module, "is_project_scratch_database_boundary", scratch)
    monkeypatch.setattr(
        merge_module, "_registered_backfill_database", lambda: tmp_path / "formal.sqlite3"
    )
    monkeypatch.setattr(merge_module, "clone_space_requirement", no_space)
    monkeypatch.setattr("sys.stdin", Terminal())
    monkeypatch.setattr("builtins.input", lambda _prompt="": "y")
    return target


def _activate(target: Path, *extra: str) -> int:
    return merge_module.main(
        ["--activate-single-version-cohorts", "--clone-target", str(target), *extra]
    )


def _decisions(target: Path) -> dict[str, tuple[str, str]]:
    with sqlite3.connect(target) as connection:
        rows = connection.execute(
            "SELECT strategy_id,execution_version,source_sha256 "
            "FROM replay_backfill_execution_lineage"
        ).fetchall()
    return {strategy: (execution, digest) for strategy, execution, digest in rows}


def _expected_decisions(target: Path) -> dict[str, tuple[str, str]]:
    with sqlite3.connect(target) as connection:
        plan = plan_single_version_activations(
            connection, target.parent, selection_bounds={"DAILY_539": BOUND}
        )
    return {
        item.cohort_key[1]: (item.execution_version, item.source_sha256)
        for item in plan.candidates
    }


def _install_source_parity_registry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, entries: list[dict[str, object]]
) -> None:
    path = tmp_path / "strategy_source_parity.json"
    path.write_text(
        json.dumps({"schema_version": 1, "entries": entries}, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        merge_module, "load_strategy_source_parity", lambda: load_strategy_source_parity(path)
    )


def _parity_entry(
    strategy_id: str, conclusion: str, *, different_periods: int
) -> dict[str, object]:
    return {
        "lottery_type": "DAILY_539",
        "strategy_id": strategy_id,
        "strategy_version": "v1",
        "conclusion": conclusion,
        "compared_periods": 10,
        "different_periods": different_periods,
        "reason": "對票顯示來源行為不同",
        "evidence_path": ".task-data/_scratch/parity/report.csv",
        "repaired_strategy_id": f"{strategy_id}__source_v1",
    }


def test_preview_lists_chosen_and_excluded_names_without_writing(
    clone: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    before = clone.read_bytes()

    assert _activate(clone, "--exclude-strategy", "beta") == 0

    output = capsys.readouterr().out
    assert "Single-version ACTIVATE candidates: 2" in output
    assert "ACTIVATE DAILY_539|alpha|v1|exec|" in output
    assert "ACTIVATE DAILY_539|gamma|v1|exec|" in output
    assert "ACTIVATE DAILY_539|beta|v1|" not in output
    assert "Excluded by selection (not activated): 1\nEXCLUDED DAILY_539|beta|v1\n" in output
    assert clone.read_bytes() == before


def test_batch_preview_skips_different_strategy_and_shows_repair(
    clone: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _install_source_parity_registry(
        monkeypatch,
        tmp_path,
        [
            _parity_entry("alpha", "DIFFERENT", different_periods=2),
            _parity_entry("beta", "SAME", different_periods=0),
        ],
    )
    before = clone.read_bytes()

    assert _activate(clone) == 0

    output = capsys.readouterr().out
    assert "Single-version ACTIVATE candidates: 2" in output
    assert "ACTIVATE DAILY_539|alpha|v1|exec|" not in output
    assert "ACTIVATE DAILY_539|beta|v1|exec|" in output
    assert (
        "SKIPPED_SOURCE_PARITY DAILY_539|alpha|v1|DIFFERENT|"
        "對票顯示來源行為不同|repair=alpha__source_v1"
    ) in output
    assert clone.read_bytes() == before


def test_explicit_mismatch_rejects_without_allow_and_records_allow_list(
    clone: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _install_source_parity_registry(
        monkeypatch, tmp_path, [_parity_entry("alpha", "DIFFERENT", different_periods=2)]
    )
    before = clone.read_bytes()

    assert _activate(clone, "--execute", "--only-strategy", "alpha") == 1
    assert clone.read_bytes() == before
    assert "source parity blocks explicit activation" in capsys.readouterr().err

    assert (
        _activate(
            clone,
            "--execute",
            "--only-strategy",
            "alpha",
            "--allow-source-mismatch",
            "alpha",
        )
        == 0
    )
    log = json.loads((clone.parent / "clone-merge-changelog.jsonl").read_text().splitlines()[-1])
    assert log["source_parity_allowed"] == ["DAILY_539|alpha|v1"]
    assert log["source_parity_skipped"] == []


def test_explicit_run_mismatch_requires_allow_and_records_it(
    clone: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _install_source_parity_registry(
        monkeypatch, tmp_path, [_parity_entry("alpha", "DIFFERENT", different_periods=2)]
    )
    before = clone.read_bytes()
    selection = [
        "--activate-run",
        "run-alpha",
        "--lottery-type",
        "DAILY_539",
        "--execute",
        "--clone-target",
        str(clone),
    ]

    assert merge_module.main(selection) == 1
    assert "source parity blocks explicit activation" in capsys.readouterr().err
    assert clone.read_bytes() == before

    assert merge_module.main([*selection, "--allow-source-mismatch", "alpha"]) == 0
    record = json.loads((clone.parent / "clone-merge-changelog.jsonl").read_text().splitlines()[-1])
    assert record["source_parity_allowed"] == ["DAILY_539|alpha|v1"]


def test_already_activated_different_strategy_keeps_status_and_cell_count(
    clone: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_source_parity_registry(
        monkeypatch, tmp_path, [_parity_entry("alpha", "DIFFERENT", different_periods=2)]
    )
    assert (
        _activate(
            clone,
            "--execute",
            "--only-strategy",
            "alpha",
            "--allow-source-mismatch",
            "alpha",
        )
        == 0
    )
    with sqlite3.connect(clone) as connection:
        before = connection.execute(
            "SELECT l.decision_type,l.execution_version,COUNT(c.cell_identity) "
            "FROM replay_backfill_execution_lineage l "
            "JOIN replay_backfill_cells c ON c.lottery_type=l.lottery_type "
            "AND c.strategy_id=l.strategy_id AND c.strategy_version=l.strategy_version "
            "WHERE l.strategy_id='alpha' GROUP BY 1,2"
        ).fetchall()

    assert _activate(clone, "--execute") == 0

    with sqlite3.connect(clone) as connection:
        after = connection.execute(
            "SELECT l.decision_type,l.execution_version,COUNT(c.cell_identity) "
            "FROM replay_backfill_execution_lineage l "
            "JOIN replay_backfill_cells c ON c.lottery_type=l.lottery_type "
            "AND c.strategy_id=l.strategy_id AND c.strategy_version=l.strategy_version "
            "WHERE l.strategy_id='alpha' GROUP BY 1,2"
        ).fetchall()
    assert after == before


@pytest.mark.parametrize(
    ("payload", "missing"),
    [
        (None, True),
        ("{broken", False),
        (
            json.dumps(
                {
                    "schema_version": 1,
                    "entries": [_parity_entry("alpha", "UNKNOWN", different_periods=1)],
                }
            ),
            False,
        ),
        (
            json.dumps(
                {
                    "schema_version": 1,
                    "entries": [
                        _parity_entry("alpha", "DIFFERENT", different_periods=1)
                    ]
                    * 2,
                }
            ),
            False,
        ),
    ],
)
def test_invalid_parity_registry_refuses_before_database_write(
    clone: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    payload: str | None,
    missing: bool,
) -> None:
    path = tmp_path / "strategy_source_parity.json"
    if not missing:
        path.write_text(payload or "", encoding="utf-8")
    monkeypatch.setattr(
        merge_module, "load_strategy_source_parity", lambda: load_strategy_source_parity(path)
    )
    before = clone.read_bytes()

    assert _activate(clone, "--execute") == 1

    assert "strategy source parity registry" in capsys.readouterr().err
    assert clone.read_bytes() == before


def _registry_for_test(tmp_path: Path, entries: list[dict[str, object]]):
    path = tmp_path / "strategy_source_parity.json"
    path.write_text(
        json.dumps({"schema_version": 1, "entries": entries}, ensure_ascii=False),
        encoding="utf-8",
    )
    return load_strategy_source_parity(path)


def _extension_candidate(
    tmp_path: Path, strategy_id: str, action: Literal["SUPERSEDE", "RETIRE"]
) -> ExtensionCandidate:
    key = ("DAILY_539", strategy_id, "v1")
    decision = ExtensionDecision(
        cohort_key=key,
        chain_tip="old",
        execution_version="new",
        action=action,
        replacement_execution_version="new",
        reason="test extension",
        source_bytes=b"{}",
        source_path=tmp_path / f"{strategy_id}.json",
        source_sha256="a" * 64,
        manifest_run_id="run-new",
        latest_complete_run=("run-new", "new"),
    )
    return ExtensionCandidate(key, "old", (decision,))


def test_existing_chain_extension_skips_source_mismatch_only_when_advancing(
    tmp_path: Path,
) -> None:
    registry = _registry_for_test(
        tmp_path, [_parity_entry("alpha", "DIFFERENT", different_periods=2)]
    )
    plan = ExtensionPlan(
        candidates=(
            _extension_candidate(tmp_path, "alpha", "SUPERSEDE"),
            _extension_candidate(tmp_path, "beta", "SUPERSEDE"),
            _extension_candidate(tmp_path, "gamma", "RETIRE"),
        ),
        skipped=(),
    )

    guarded, result = merge_module._guard_source_parity_plan(
        plan,
        registry,
        allow_names=(),
        batch=True,
        should_guard=lambda candidate: any(
            decision.action == "SUPERSEDE" for decision in candidate.decisions
        ),
    )

    assert [item.cohort_key[1] for item in guarded.candidates] == ["beta", "gamma"]
    assert result.skipped_keys == ["DAILY_539|alpha|v1"]


def test_lineage_takeover_requires_exact_allow_for_source_mismatch(tmp_path: Path) -> None:
    registry = _registry_for_test(
        tmp_path, [_parity_entry("alpha", "DIFFERENT", different_periods=2)]
    )
    cohort = TakeoverCohort(("DAILY_539", "alpha", "v1"), "old", 40, 0, 40)
    run = TakeoverPlan(
        run_id="run-new",
        execution_version="new",
        manifest_bytes=b"{}",
        source_path=tmp_path / "manifest.json",
        source_sha256="b" * 64,
        first_target="115000001",
        last_target="115000040",
        target_count=40,
        cohorts=(cohort,),
    )
    plan = TakeoverBatchPlan((run,))

    with pytest.raises(ValueError, match="source parity blocks explicit activation"):
        merge_module._guard_takeover_source_parity_plan(
            plan, registry, allow_names=()
        )

    allowed = merge_module._guard_takeover_source_parity_plan(
        plan, registry, allow_names=("alpha",)
    )
    assert allowed.allowed_keys == ["DAILY_539|alpha|v1"]
    assert allowed.skipped_keys == []


@pytest.mark.parametrize(
    ("arguments", "chosen"),
    [
        (("--only-strategy", "beta"), {"beta"}),
        (("--only-strategy", "DAILY_539|alpha|v1", "--only-strategy", "gamma"),
         {"alpha", "gamma"}),
        (("--exclude-strategy", "beta"), {"alpha", "gamma"}),
        ((), {"alpha", "beta", "gamma"}),
    ],
)
def test_execute_activates_exactly_the_selection(
    clone: Path, arguments: tuple[str, ...], chosen: set[str]
) -> None:
    expected = _expected_decisions(clone)

    assert _activate(clone, "--execute", *arguments) == 0

    assert _decisions(clone) == {name: expected[name] for name in chosen}
    record = json.loads(
        (clone.parent / "clone-merge-changelog.jsonl").read_text().splitlines()[-1]
    )
    assert record["activated_cohorts"] == len(chosen)
    assert ("excluded_by_selection" in record) is bool(arguments)
    if arguments:
        assert record["excluded_by_selection"] == sorted(
            f"DAILY_539|{name}|v1" for name in {"alpha", "beta", "gamma"} - chosen
        )


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (("--only-strategy", "alhpa"), "alhpa: unknown strategy"),
        (("--exclude-strategy", "beta", "--exclude-strategy", "beta"), "beta: repeats beta"),
        (("--only-strategy", "beta", "--only-strategy", "DAILY_539|beta|v1"), "repeats beta"),
        (("--only-strategy", "multi"), "multi: not waiting for activation (has several"),
        (("--exclude-strategy", "unmatched"), "NO_MATCHING_RUN_MANIFEST"),
    ],
)
def test_bad_names_are_refused_before_any_write(
    clone: Path, capsys: pytest.CaptureFixture[str], arguments: tuple[str, ...], message: str
) -> None:
    before = clone.read_bytes()

    assert _activate(clone, "--execute", *arguments) == 1

    assert message in capsys.readouterr().err
    assert clone.read_bytes() == before
    assert not (clone.parent / "clone.sqlite3.lease.json").exists()


def test_already_activated_name_is_refused(
    clone: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _activate(clone, "--execute", "--only-strategy", "alpha") == 0

    assert _activate(clone, "--only-strategy", "alpha") == 1

    assert "EXISTING_LINEAGE_DECISION" in capsys.readouterr().err


def test_plan_change_after_confirmation_stops_even_outside_the_selection(
    clone: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def confirm_after_new_work(_prompt: str = "") -> str:
        with sqlite3.connect(clone) as connection:
            _seed_run(
                connection, run_id="run-late", strategy_id="late", strategy_version="v1",
                execution_version="exec",
            )
        return "y"

    monkeypatch.setattr("builtins.input", confirm_after_new_work)

    assert _activate(clone, "--execute", "--only-strategy", "alpha") == 1

    assert "plan changed after confirmation" in capsys.readouterr().err
    assert _decisions(clone) == {}


def test_selection_options_require_single_version_activation(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as refusal:
        merge_module.main(["--recover-check", "--only-strategy", "alpha"])
    assert refusal.value.code == 2


@pytest.mark.parametrize("moment", ["after_check", "under_lock"])
def test_target_that_no_longer_matches_the_checked_hash_is_not_activated(
    clone: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], moment: str
) -> None:
    def tamper() -> None:
        with sqlite3.connect(clone) as connection:
            connection.execute("PRAGMA user_version=7")

    if moment == "after_check":
        original_check = merge_module.verify_database_integrity

        def check_then_tamper(target: Path) -> object:
            evidence = original_check(target)
            tamper()
            return evidence

        monkeypatch.setattr(merge_module, "verify_database_integrity", check_then_tamper)
    else:
        original_backup = merge_module._backup

        def tamper_then_backup(*args: object, **kwargs: object) -> object:
            tamper()
            return original_backup(*args, **kwargs)  # pyright: ignore[reportArgumentType]

        monkeypatch.setattr(merge_module, "_backup", tamper_then_backup)

    assert _activate(clone, "--execute") == 1

    assert "target changed after integrity check" in capsys.readouterr().err
    assert _decisions(clone) == {}


def test_activation_announces_its_wait_only_with_execute(
    clone: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _activate(clone) == 0
    assert "正在檢查正式庫" not in "".join(capsys.readouterr())
    assert _activate(clone, "--execute") == 0
    assert "正在檢查正式庫" in capsys.readouterr().err
