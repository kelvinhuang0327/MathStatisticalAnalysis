# ruff: noqa: RUF001 -- Traditional Chinese is used in user-facing reasons.
from __future__ import annotations

from pathlib import Path
from typing import Any

from tools.msa_ledger_resources import build_resources


def _chain(
    code: str = "t1",
    *,
    outcome: str = "COMPLETED",
    next_step: str = "",
    next_by: str | None = None,
    output: str = "/repo/.task-data/_scratch/t1/out",
    review: list[str] | None = None,
) -> dict[str, Any]:
    done: dict[str, object] = {
        "outcome": outcome,
        "result": output,
        "next_step": next_step,
        "next_by": next_by,
    }
    if review is not None:
        done["review_paths"] = review
    return {
        "code": code,
        "status": outcome,
        "members": [{"code": code, "owner": {"output_root_path": output}, "done": done}],
    }


def _item(path: str, category: str = "SCRATCH_DELETE_NOW") -> dict[str, object]:
    return {"path": path, "category": category, "logical_bytes": 120, "private_bytes": 80}


def test_exact_completed_scratch_path_is_preview_only(tmp_path: Path) -> None:
    row = build_resources(
        [_chain(output=str(tmp_path / "out"))],
        [_item(str(tmp_path / "out"))],
        scratch_root=tmp_path,
        trusted=True,
    )[0]
    assert row == {
        "code": "t1",
        "path": str(tmp_path / "out"),
        "status": "PREVIEW_ONLY",
        "category": "SCRATCH_DELETE_NOW",
        "reason": "路徑精確且任務完成；仍須 Owner 確認",
        "reason_code": "OWNER_CONFIRMATION_REQUIRED",
        "required_release_evidence": ["Owner 對精確路徑與指定動作的直接確認"],
        "logical_bytes": 120,
        "private_bytes": 80,
    }


def test_malformed_completed_followup_keeps_exact_path_on_hold(tmp_path: Path) -> None:
    invalid_values: list[object] = [{"next": "work"}, ["work"], True, 1, 1.5]

    for index, next_step in enumerate(invalid_values):
        path = tmp_path / f"out-{index}"
        chain = _chain(output=str(path))
        chain["members"][0]["done"]["next_step"] = next_step
        row = build_resources(
            [chain],
            [_item(str(path))],
            scratch_root=tmp_path,
            trusted=True,
        )[0]

        assert row["status"] == "HOLD"
        assert row["reason_code"] == "TASK_CHAIN_INCOMPLETE"
        assert row["required_release_evidence"]


def test_valid_empty_completed_followup_remains_preview_only(tmp_path: Path) -> None:
    values: list[object] = [None, "", "   ", "none", "無", "無下一步", "completed"]

    for index, next_step in enumerate(values):
        path = tmp_path / f"out-{index}"
        chain = _chain(output=str(path))
        if next_step is None:
            chain["members"][0]["done"].pop("next_step")
        else:
            chain["members"][0]["done"]["next_step"] = next_step
        row = build_resources(
            [chain],
            [_item(str(path))],
            scratch_root=tmp_path,
            trusted=True,
        )[0]

        assert row["status"] == "PREVIEW_ONLY"
        assert row["reason_code"] == "OWNER_CONFIRMATION_REQUIRED"


def test_malformed_followup_on_any_member_holds_every_exact_member_path(tmp_path: Path) -> None:
    first_path = tmp_path / "first"
    second_path = tmp_path / "second"
    chain = _chain(output=str(first_path))
    chain["members"].append(
        {
            "code": "t1-second",
            "owner": {"output_root_path": str(second_path)},
            "done": {"outcome": "COMPLETED", "next_step": []},
        }
    )

    rows = build_resources(
        [chain],
        [_item(str(first_path)), _item(str(second_path))],
        scratch_root=tmp_path,
        trusted=True,
    )

    assert len(rows) == 2
    assert all(row["status"] == "HOLD" for row in rows)
    assert all(row["reason_code"] == "TASK_CHAIN_INCOMPLETE" for row in rows)


def test_missing_path_link_untrusted_plan_and_active_task_are_held(tmp_path: Path) -> None:
    items = [
        _item(str(tmp_path / "undeclared")),
        _item(str(tmp_path / "out")),
        _item(str(tmp_path / "out")),
    ]
    chains = [
        _chain(output=str(tmp_path / "other")),
        _chain(outcome="PARTIAL", output=str(tmp_path / "out")),
        _chain(output=str(tmp_path / "out")),
    ]
    rows = build_resources(chains, items, scratch_root=tmp_path, trusted=False)
    assert all(row["status"] == "HOLD" for row in rows)


def test_active_followup_requires_save_first_or_hold(tmp_path: Path) -> None:
    rows = build_resources(
        [_chain(output=str(tmp_path / "out"), next_step="finish follow-up", next_by="owner")],
        [_item(str(tmp_path / "out"), "SALVAGE_NOW")],
        scratch_root=tmp_path,
        trusted=True,
    )
    assert rows[0]["status"] == "SAVE_FIRST"
    assert rows[0]["reason_code"] == "SAVE_BEFORE_CLEANUP"
    assert rows[0]["required_release_evidence"]


def test_completed_default_agent_is_not_a_pending_followup(tmp_path: Path) -> None:
    chain = _chain(output=str(tmp_path / "out"))
    chain["members"][0]["done"]["next_by"] = "agent"
    rows = build_resources(
        [chain], [_item(str(tmp_path / "out"))], scratch_root=tmp_path, trusted=True
    )
    assert rows[0]["status"] == "PREVIEW_ONLY"


def test_review_path_under_scratch_is_held_even_without_plan_item(tmp_path: Path) -> None:
    chain = _chain(output="/outside/ignored", review=[str(tmp_path / "review-output")])
    rows = build_resources([chain], [], scratch_root=tmp_path, trusted=True)
    assert len(rows) == 1
    assert rows[0]["status"] == "HOLD"
    assert rows[0]["reason"] == "已宣告暫存路徑不在回收盤點中"
    assert rows[0]["reason_code"] == "DECLARED_PATH_NOT_IN_INVENTORY"
    assert rows[0]["required_release_evidence"]


def test_member_identity_issue_blocks_preview(tmp_path: Path) -> None:
    chain = _chain(output=str(tmp_path / "out"))
    chain["members"][0]["record_issue"] = "conflicting owner records"
    rows = build_resources(
        [chain], [_item(str(tmp_path / "out"))], scratch_root=tmp_path, trusted=True
    )
    assert rows[0]["status"] == "HOLD"
    assert rows[0]["reason_code"] == "TASK_RECORD_IDENTITY_CONFLICT"
    assert rows[0]["required_release_evidence"]


def test_duplicate_plan_rows_and_overlapping_declared_paths_are_held(tmp_path: Path) -> None:
    root = tmp_path / "out"
    child = root / "nested"
    chain = _chain(output=str(root))
    chain["members"].append(
        {
            "code": "t1-child",
            "owner": {"output_root_path": str(child)},
            "done": {"outcome": "COMPLETED"},
        }
    )
    rows = build_resources(
        [chain],
        [_item(str(root)), _item(str(root))],
        scratch_root=tmp_path,
        trusted=True,
    )
    assert len(rows) == 3
    assert all(row["status"] == "HOLD" for row in rows)
    assert rows[0]["reason_code"] == "DUPLICATE_INVENTORY_PATH"
    assert all(row["required_release_evidence"] for row in rows)


def test_absolute_review_path_is_retained_without_plan_item(tmp_path: Path) -> None:
    review = tmp_path / "review-copy"
    chain = _chain(output="/outside/ignored", review=[str(review)])
    rows = build_resources([chain], [], scratch_root=tmp_path, trusted=True)
    assert rows[0]["path"] == str(review)
    assert rows[0]["status"] == "HOLD"
    assert rows[0]["reason_code"] == "DECLARED_PATH_NOT_IN_INVENTORY"


def test_absolute_path_outside_scratch_is_not_a_source_declaration(tmp_path: Path) -> None:
    chain = _chain(output="/outside/ignored", review=["/repo/src/module.py"])
    rows = build_resources([chain], [], scratch_root=tmp_path, trusted=True)
    assert not rows


def test_exact_worktree_branch_is_for_attribution_only(tmp_path: Path) -> None:
    chain = {**_chain(output="/outside/ignored"), "branch": "codex/topic"}
    for category, expected in (("SALVAGE_NOW", "SAVE_FIRST"), ("DELETE_NOW", "HOLD")):
        rows = build_resources(
            [chain],
            [_item("/work/task", category)],
            scratch_root=tmp_path,
            trusted=True,
            worktrees={"/work/task": "codex/topic"},
        )
        assert rows[0]["code"] == "t1" and rows[0]["status"] == expected


def test_declared_path_without_matching_plan_item_is_hold(tmp_path: Path) -> None:
    path = tmp_path / "declared-but-not-scanned"
    rows = build_resources([_chain(output=str(path))], [], scratch_root=tmp_path, trusted=True)
    assert len(rows) == 1
    assert rows[0]["path"] == str(path)
    assert rows[0]["status"] == "HOLD"
    assert rows[0]["reason_code"] == "DECLARED_PATH_NOT_IN_INVENTORY"


def test_untrusted_empty_inventory_does_not_claim_declared_paths_are_missing(
    tmp_path: Path,
) -> None:
    path = tmp_path / "declared-but-unverified"
    rows = build_resources(
        [_chain(output=str(path))],
        [],
        scratch_root=tmp_path,
        trusted=False,
    )

    assert len(rows) == 1
    assert rows[0]["path"] == str(path)
    assert rows[0]["status"] == "HOLD"
    assert rows[0]["reason"] == "回收盤點來源未確認"
    assert rows[0]["reason_code"] == "INVENTORY_SOURCE_UNVERIFIED"
    assert rows[0]["required_release_evidence"]


def test_untrusted_matching_inventory_candidate_remains_held_as_unverified(
    tmp_path: Path,
) -> None:
    path = tmp_path / "declared-and-listed"
    rows = build_resources(
        [_chain(output=str(path))],
        [_item(str(path))],
        scratch_root=tmp_path,
        trusted=False,
    )

    assert len(rows) == 1
    assert rows[0]["status"] == "HOLD"
    assert rows[0]["reason_code"] == "INVENTORY_SOURCE_UNVERIFIED"
    assert rows[0]["status"] != "PREVIEW_ONLY"


def test_unsafe_paths_are_not_associated_and_review_paths_are_review_only(tmp_path: Path) -> None:
    chain = _chain(output=str(tmp_path / "../outside"), review=["src/module.py", "../secret"])
    rows = build_resources(
        [chain],
        [_item(str(tmp_path / "outside"))],
        scratch_root=tmp_path,
        trusted=True,
    )
    assert rows[0]["status"] == "HOLD"
    assert rows[1]["status"] == "CODE_REVIEW"
    assert rows[1]["path"] == "src/module.py"
