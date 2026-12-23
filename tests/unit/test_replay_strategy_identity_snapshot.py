from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest
from tools import msa_regen_snapshots as regen

pytestmark = pytest.mark.synthetic


def _identity(
    strategy_id: str, *, version: str = "v1", fingerprint: str | None = "a" * 64
) -> regen.InventoryIdentity:
    return {
        "lottery_type": "BIG_LOTTO",
        "strategy_id": strategy_id,
        "strategy_version": version,
        "fingerprint": fingerprint,
    }


def _assert_identity_records_match(
    expected: Sequence[regen.InventoryIdentity],
    actual: Sequence[regen.InventoryIdentity],
    *,
    expected_executable_ids: set[str],
    actual_executable_ids: set[str],
) -> None:
    duplicates = regen.duplicate_identity_keys(actual)
    assert not duplicates, f"duplicate strategy identities: {duplicates}"
    difference = regen.format_identity_diff(expected, actual)
    assert difference == "identity sets match", difference
    missing_executable = expected_executable_ids - actual_executable_ids
    extra_executable = actual_executable_ids - expected_executable_ids
    assert not missing_executable and not extra_executable, (
        "execution identity mismatch: "
        f"missing executable={sorted(missing_executable)}, "
        f"unexpected executable={sorted(extra_executable)}"
    )


@pytest.mark.parametrize(
    ("mutation", "expected_message"),
    [
        ("removed", "cnt1_synthetic_alpha"),
        ("duplicate", "cnt1_synthetic_alpha"),
        ("version", "cnt1_synthetic_alpha"),
        ("fingerprint", "cnt1_synthetic_alpha"),
        ("unexecutable", "cnt1_synthetic_alpha"),
    ],
)
def test_identity_guard_rejects_each_registration_mutation(
    mutation: str, expected_message: str
) -> None:
    alpha = _identity("cnt1_synthetic_alpha")
    baseline = [alpha, _identity("cnt1_synthetic_beta")]
    actual = list(baseline)
    expected_executable_ids = {row["strategy_id"] for row in baseline}
    actual_executable_ids = set(expected_executable_ids)
    if mutation == "removed":
        actual.remove(alpha)
    elif mutation == "duplicate":
        actual.append(alpha)
    elif mutation == "version":
        actual[0] = _identity(alpha["strategy_id"], version="v2")
    elif mutation == "fingerprint":
        actual[0] = _identity(alpha["strategy_id"], fingerprint="b" * 64)
    elif mutation == "unexecutable":
        actual_executable_ids.remove(alpha["strategy_id"])
        with pytest.raises(AssertionError, match=expected_message):
            _assert_identity_records_match(
                baseline,
                actual,
                expected_executable_ids=expected_executable_ids,
                actual_executable_ids=actual_executable_ids,
            )
        return
    else:
        pytest.fail(f"unknown mutation {mutation}")

    with pytest.raises(AssertionError, match=expected_message):
        _assert_identity_records_match(
            baseline,
            actual,
            expected_executable_ids=expected_executable_ids,
            actual_executable_ids=actual_executable_ids,
        )


@pytest.mark.parametrize(
    "mutation",
    ["removed", "duplicate", "version", "fingerprint", "unexecutable"],
)
def test_legacy_assertion_types_also_reject_each_mutation(mutation: str) -> None:
    """Model the former count, version, fingerprint, and executable assertions."""
    alpha = _identity("cnt1_synthetic_alpha")
    beta = _identity("cnt1_synthetic_beta", fingerprint="b" * 64)
    expected_rows = [alpha, beta]
    actual_rows = list(expected_rows)
    expected_executable = {row["strategy_id"] for row in expected_rows}
    actual_executable = set(expected_executable)

    if mutation == "removed":
        actual_rows.remove(alpha)
        actual_executable.remove(alpha["strategy_id"])
    elif mutation == "duplicate":
        actual_rows.append(alpha)
    elif mutation == "version":
        actual_rows[0] = _identity(alpha["strategy_id"], version="v2")
    elif mutation == "fingerprint":
        actual_rows[0] = _identity(alpha["strategy_id"], fingerprint="c" * 64)
    elif mutation == "unexecutable":
        actual_executable.remove(alpha["strategy_id"])

    old_count_failed = len(actual_rows) != len(expected_rows)
    old_version_failed = {
        (row["strategy_id"], row["strategy_version"]) for row in actual_rows
    } != {(row["strategy_id"], row["strategy_version"]) for row in expected_rows}
    actual_rows_round_tripped = json.loads(json.dumps(actual_rows))
    expected_rows_round_tripped = json.loads(json.dumps(expected_rows))
    old_fingerprint_failed = hashlib.sha256(
        json.dumps(actual_rows_round_tripped, sort_keys=True).encode()
    ).digest() != hashlib.sha256(
        json.dumps(expected_rows_round_tripped, sort_keys=True).encode()
    ).digest()
    old_execution_failed = actual_executable != expected_executable
    old_checks = {
        "removed": old_count_failed,
        "duplicate": old_count_failed,
        "version": old_version_failed,
        "fingerprint": old_fingerprint_failed,
        "unexecutable": old_execution_failed,
    }

    assert old_checks[mutation], f"legacy assertions missed {mutation}"


def test_duplicate_inventory_payload_reports_the_strategy_id() -> None:
    row = _identity("cnt1_duplicate_registration")
    payload: dict[str, object] = {
        "strategies": [
            {
                "lottery_type": row["lottery_type"],
                "strategy_id": row["strategy_id"],
                "strategy_version": row["strategy_version"],
                "backfill_native_binding_sources": [
                    {"source_locator": f"registry;fingerprint={row['fingerprint']}"}
                ],
            },
            {
                "lottery_type": row["lottery_type"],
                "strategy_id": row["strategy_id"],
                "strategy_version": row["strategy_version"],
                "backfill_native_binding_sources": [
                    {"source_locator": f"registry;fingerprint={row['fingerprint']}"}
                ],
            },
        ]
    }

    with pytest.raises(ValueError, match="cnt1_duplicate_registration"):
        regen.inventory_identity_records(payload)


def test_non_overlapping_strategy_lines_merge_from_two_local_branches(tmp_path: Path) -> None:
    git = shutil.which("git")
    if git is None:
        pytest.skip("git is unavailable; the merge regression requires a local Git executable")
    repository = tmp_path / "identity-merge"
    repository.mkdir()
    env = os.environ.copy()
    for key in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        env.pop(key, None)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull

    def run_git(*arguments: str) -> str:
        completed = subprocess.run(
            [
                git,
                "-c",
                "core.fsmonitor=false",
                "-c",
                "user.name=Identity Snapshot Test",
                "-c",
                "user.email=identity-snapshot@example.invalid",
                *arguments,
            ],
            cwd=repository,
            env=env,
            capture_output=True,
            check=False,
            text=True,
        )
        assert completed.returncode == 0, completed.stderr
        return completed.stdout

    seed = _identity("m_seed_identity")
    assert regen.sync_inventory_identities(repository, [seed], check=False) is False
    run_git("init", "--initial-branch=main")
    run_git("add", str(regen.INVENTORY_IDENTITIES))
    run_git("commit", "-m", "seed identity snapshot")
    baseline = run_git("rev-parse", "HEAD").strip()

    branch_rows = {
        "alpha-strategy": _identity("a_synthetic_strategy", fingerprint="1" * 64),
        "zeta-strategy": _identity("z_synthetic_strategy", fingerprint="9" * 64),
    }
    for branch, identity in branch_rows.items():
        run_git("switch", "--detach", baseline)
        run_git("switch", "-c", branch)
        source_path = repository / "registrations" / f"{branch}.jsonl"
        source_path.parent.mkdir(parents=True, exist_ok=True)
        source_path.write_text(regen.render_inventory_identities([identity]), encoding="utf-8")
        assert regen.sync_inventory_identities(
            repository, [seed, identity], check=False
        ) is False
        run_git("add", ".")
        run_git("commit", "-m", f"register {identity['strategy_id']}")

    run_git("switch", "--detach", baseline)
    run_git("switch", "-c", "integration")
    run_git("merge", "--no-edit", "alpha-strategy")
    run_git("merge", "--no-edit", "zeta-strategy")

    merged = regen.load_inventory_identity_snapshot(repository)
    registrations = [
        regen.parse_inventory_identity_lines(path.read_text(encoding="utf-8"))
        for path in sorted((repository / "registrations").glob("*.jsonl"))
    ]

    def sort_key(row: regen.InventoryIdentity) -> tuple[str, str, str, str]:
        return (
            row["lottery_type"],
            row["strategy_id"],
            row["strategy_version"] or "",
            row["fingerprint"] or "",
        )

    expected = sorted([seed, *(row for source in registrations for row in source)], key=sort_key)
    assert merged == expected, regen.format_identity_diff(expected, merged)
