from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from tools import msa_task_owner


def _write_owner(
    root: Path,
    name: str,
    code: str,
    output_root: Path,
    *,
    created_at: str = "2026-01-01T00:00:00+08:00",
) -> Path:
    owner_dir = root / name
    owner_dir.mkdir(parents=True)
    path = owner_dir / "owner.json"
    path.write_text(
        json.dumps(
            {
                "code": code,
                "created_at": created_at,
                "output_root_path": str(output_root),
            }
        ),
        encoding="utf-8",
    )
    return path


def _snapshot(root: Path) -> msa_task_owner.RegistrationSnapshot:
    return msa_task_owner.load_registration_snapshot((root,))


def test_exact_code_match_takes_precedence_over_another_task_path(tmp_path: Path) -> None:
    root = tmp_path / "run-guard-20260101"
    root.mkdir()
    expected_output = tmp_path / "expected"
    other_output = tmp_path / "other"
    _write_owner(root, "expected-task", "expected-task", expected_output)
    _write_owner(root, "other-task", "other-task", other_output)

    match = msa_task_owner.resolve_owner(
        _snapshot(root), "expected-task", [other_output / "file.json"]
    )

    assert match.method == "code"
    assert match.task is not None and match.task.code == "expected-task"


def test_unique_output_root_path_resolves_a_mismatched_code(tmp_path: Path) -> None:
    root = tmp_path / "run-guard-20260101"
    root.mkdir()
    output = tmp_path / "registered-output"
    _write_owner(root, "task", "registered-task", output)

    match = msa_task_owner.resolve_owner(
        _snapshot(root), "short-id", [output / "clone.sqlite3"]
    )

    assert match.method == "output_root_path"
    assert match.task is not None and match.task.code == "registered-task"
    assert msa_task_owner.mismatch_warning(match, "short-id", "--holder") == (
        "WARNING --holder short-id maps by output_root_path to registered-task; "
        "use --holder registered-task"
    )


def test_overlapping_output_roots_are_ambiguous(tmp_path: Path) -> None:
    root = tmp_path / "run-guard-20260101"
    root.mkdir()
    outer = tmp_path / "output"
    inner = outer / "nested"
    _write_owner(root, "outer-task", "outer-task", outer)
    _write_owner(root, "inner-task", "inner-task", inner)

    match = msa_task_owner.resolve_owner(
        _snapshot(root), "short-id", [inner / "clone.sqlite3"]
    )

    assert match.method == "ambiguous"
    assert match.candidate_codes == ("inner-task", "outer-task")


def test_unreadable_registration_fails_closed(tmp_path: Path) -> None:
    root = tmp_path / "run-guard-20260101"
    owner_dir = root / "broken-task"
    owner_dir.mkdir(parents=True)
    (owner_dir / "owner.json").write_text("{broken", encoding="utf-8")

    match = msa_task_owner.resolve_owner(_snapshot(root), "short-id", [tmp_path / "file"])

    assert match.method == "unreadable"
    assert match.reason is not None and "registration cannot be read" in match.reason


def test_relative_output_root_is_malformed_and_fails_closed(tmp_path: Path) -> None:
    root = tmp_path / "run-guard-20260101"
    owner_dir = root / "broken-task"
    owner_dir.mkdir(parents=True)
    (owner_dir / "owner.json").write_text(
        json.dumps({"code": "broken-task", "output_root_path": "relative/output"}),
        encoding="utf-8",
    )

    match = msa_task_owner.resolve_owner(_snapshot(root), "broken-task", [])

    assert match.method == "unreadable"
    assert match.reason is not None and "must be an absolute path" in match.reason


def test_unmatched_identifier_has_no_prefix_guess(tmp_path: Path) -> None:
    root = tmp_path / "run-guard-20260101"
    root.mkdir()
    _write_owner(root, "actual-task", "actual-task", tmp_path / "registered")

    match = msa_task_owner.resolve_owner(
        _snapshot(root), "actual-task-suffix", [tmp_path / "unrelated" / "file"]
    )

    assert match.method == "none"
    assert match.task is None


def test_snapshot_roots_use_taipei_day_and_seven_day_window(tmp_path: Path) -> None:
    now = datetime.fromisoformat("2026-01-01T00:30:00+08:00")

    roots = msa_task_owner.registration_roots(tmp_path, now, days=7)

    assert roots[0] == tmp_path / "run-guard-20260101"
    assert roots[-2] == tmp_path / "run-guard-20251226"
    assert len(roots) == 14
