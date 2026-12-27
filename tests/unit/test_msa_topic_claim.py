from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

TOOL = Path(__file__).parents[2] / "tools" / "msa_topic_claim.py"


def run(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(TOOL), "--root", str(root), *args],
        capture_output=True,
        check=False,
        text=True,
    )


def test_duplicate_code_and_normalized_goal_block(tmp_path: Path) -> None:
    root = tmp_path / "claims"
    first = run(root, "claim", "--claimant", "A", "ABC|Owner|Move 47 items into replay")
    second = run(root, "claim", "--claimant", "B", "abc|Other|A different target")
    third = run(root, "claim", "--claimant", "B", "XYZ|Owner|move 47 ITEMS into replay")
    assert first.returncode == 0
    assert second.returncode == 2 and "owner=A" in second.stdout
    assert third.returncode == 2 and "owner=A" in third.stdout


def test_similar_goal_warns_and_release_is_owner_only(tmp_path: Path) -> None:
    root = tmp_path / "claims"
    run(root, "claim", "--claimant", "A", "ONE|P1|Finish exact replay test")
    similar = run(root, "claim", "--claimant", "B", "TWO|P2|Finish exact replay tests")
    denied = run(root, "release", "--claimant", "B", "ONE")
    released = run(root, "release", "--claimant", "A", "ONE")
    assert similar.returncode == 0 and "WARNING=similar-goal" in similar.stdout
    assert denied.returncode == 2 and "DENIED" in denied.stdout
    assert released.returncode == 0


def test_expired_claim_is_reclaimable_and_corrupt_json_ignored(tmp_path: Path) -> None:
    root = tmp_path / "claims"
    run(root, "claim", "--claimant", "A", "OLD|P1|A distinct task")
    path = next(root.glob("*.json"))
    data = json.loads(path.read_text())
    data["events"][0]["time"] = (datetime(2025, 1, 1, tzinfo=UTC) - timedelta(hours=25)).isoformat()
    path.write_text(json.dumps(data))
    (root / "partial.json").write_text('{"events": [')
    new = run(root, "claim", "--claimant", "B", "OLD|P1|A distinct task")
    assert new.returncode == 0 and "CLAIMED" in new.stdout
    assert len(json.loads(path.read_text())["events"]) == 2


def test_list_reports_run_guard_state(tmp_path: Path) -> None:
    root = tmp_path / "claims"
    guard = tmp_path / "run-guard-20261224" / "one"
    run(root, "claim", "--claimant", "A", "ONE|P1|A distinct topic")
    guard.mkdir(parents=True)
    (guard / "owner.json").write_text(json.dumps({"code": "ONE"}))
    listed = run(root, "--run-guard-root", str(tmp_path), "list")
    assert "run=registered" in listed.stdout
    (guard / "DONE").write_text("{}")
    finished = run(root, "--run-guard-root", str(tmp_path), "list")
    assert "run=finished" in finished.stdout
