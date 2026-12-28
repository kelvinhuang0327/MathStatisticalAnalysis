from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from tools import msa_ci_select_tests as selector
from tools import msa_ci_shard_gate as gate
from tools import msa_shard_evidence as evidence
from tools.backend_shard_config import SHARD_IDS


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_AUTHOR_NAME"] = "Test"
    env["GIT_AUTHOR_EMAIL"] = "test@example.invalid"
    env["GIT_COMMITTER_NAME"] = "Test"
    env["GIT_COMMITTER_EMAIL"] = "test@example.invalid"
    return env


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env=_git_env(),
    )
    return result.stdout.strip()


def _write(repo: Path, rel: str, content: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _commit_all(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _init_sample_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init")
    _write(repo, "AGENTS.md", "# Rules\n")
    _write(repo, "config/settings.json", '{"v": 1}\n')
    _write(repo, "src/pkg/__init__.py", "")
    _write(repo, "src/pkg/shared.py", "def value() -> int:\n    return 1\n")
    _write(
        repo,
        "src/pkg/caller.py",
        "from pkg.shared import value\n\ndef double() -> int:\n    return value() * 2\n",
    )
    _write(repo, "src/pkg/dynamic_mod.py", "FLAG = 1\n")
    _write(repo, "tools/small_tool.py", "def greet() -> str:\n    return 'hi'\n")
    _write(repo, "tests/conftest.py", "")
    _write(repo, "tests/fixtures/sample.json", '{"x": 1}\n')
    _write(repo, "tests/architecture/test_arch.py", "def test_arch() -> None:\n    assert True\n")
    _write(
        repo,
        "tests/unit/test_agents_doc.py",
        "from pathlib import Path\n\ndef test_agents() -> None:\n    assert 'AGENTS.md'\n",
    )
    _write(
        repo,
        "tests/unit/test_caller.py",
        "from pkg.caller import double\n\ndef test_double() -> None:\n    assert double() == 2\n",
    )
    _write(
        repo,
        "tests/unit/test_dynamic.py",
        (
            "import importlib\n\n"
            "def test_dyn() -> None:\n"
            "    assert importlib.import_module('pkg.dynamic_mod').FLAG == 1\n"
        ),
    )
    _write(
        repo,
        "tests/unit/test_small_tool.py",
        (
            "from tools.small_tool import greet\n\n"
            "def test_greet() -> None:\n"
            "    assert greet() == 'hi'\n"
        ),
    )
    _write(repo, "tests/unit/test_unrelated.py", "def test_unrelated() -> None:\n    assert True\n")
    timings = {
        "timings_seconds": {
            "tests/architecture/test_arch.py": 1.0,
            "tests/unit/test_agents_doc.py": 1.0,
            "tests/unit/test_caller.py": 1.0,
            "tests/unit/test_dynamic.py": 1.0,
            "tests/unit/test_small_tool.py": 1.0,
            "tests/unit/test_unrelated.py": 1.0,
        },
        "defaulted_seconds": {},
    }
    _write(repo, "tools/backend_test_timings.json", json.dumps(timings) + "\n")
    base = _commit_all(repo, "base")
    return repo, base


def _select(
    monkeypatch: pytest.MonkeyPatch,
    repo: Path,
    base: str,
    head: str,
    *,
    full_ci: bool = False,
) -> dict[str, Any]:
    monkeypatch.setattr(selector, "REPO_ROOT", repo)
    return selector.select_tests(base, head, full_ci=full_ci)


def test_agents_md_change_selects_referencing_and_architecture_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _init_sample_repo(tmp_path)
    _write(repo, "AGENTS.md", "# Rules\n- updated\n")
    head = _commit_all(repo, "update agents")

    report = _select(monkeypatch, repo, base, head)
    paths = {row["path"] for row in report["tests"]}

    assert report["run_all"] is False
    assert paths == {"tests/unit/test_agents_doc.py", "tests/architecture/test_arch.py"}
    assert "tests/unit/test_unrelated.py" not in paths


def test_agents_md_change_falls_back_when_no_test_mentions_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _base = _init_sample_repo(tmp_path)
    _write(repo, "tests/unit/test_agents_doc.py", "def test_nothing() -> None:\n    assert True\n")
    base = _commit_all(repo, "remove reference")
    _write(repo, "AGENTS.md", "# Rules\n- second update\n")
    head = _commit_all(repo, "update agents without reader")

    report = _select(monkeypatch, repo, base, head)

    assert report["run_all"] is True
    assert "AGENTS.md" in report["reason"]


def test_k4_counterexamples_config_fixture_delete_dynamic_conftest_shared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Config file change -> full-suite fallback
    repo, base = _init_sample_repo(tmp_path / "c1")
    _write(repo, "config/settings.json", '{"v": 2}\n')
    head = _commit_all(repo, "edit config")
    r_cfg = _select(monkeypatch, repo, base, head)
    assert r_cfg["run_all"] is True
    assert "config/settings.json" in r_cfg["reason"]

    # 2. Test fixture/sample change -> full-suite fallback
    repo, base = _init_sample_repo(tmp_path / "c2")
    _write(repo, "tests/fixtures/sample.json", '{"x": 2}\n')
    head = _commit_all(repo, "edit fixture")
    r_fix = _select(monkeypatch, repo, base, head)
    assert r_fix["run_all"] is True
    assert "tests/fixtures/sample.json" in r_fix["reason"]

    # 3. Deleted module -> full-suite fallback
    repo, base = _init_sample_repo(tmp_path / "c3")
    (repo / "tools/small_tool.py").unlink()
    head = _commit_all(repo, "delete module")
    r_del = _select(monkeypatch, repo, base, head)
    assert r_del["run_all"] is True
    assert "deleted or renamed" in r_del["reason"]

    # 4. Dynamically loaded module -> selects test mentioning module string
    repo, base = _init_sample_repo(tmp_path / "c4")
    _write(repo, "src/pkg/dynamic_mod.py", "FLAG = 2\n")
    head = _commit_all(repo, "edit dynamic module")
    r_dyn = _select(monkeypatch, repo, base, head)
    assert r_dyn["run_all"] is False
    assert {row["path"] for row in r_dyn["tests"]} == {
        "tests/unit/test_dynamic.py",
        "tests/architecture/test_arch.py",
    }

    # 5. conftest.py change -> full-suite fallback
    repo, base = _init_sample_repo(tmp_path / "c5")
    _write(repo, "tests/conftest.py", "# changed\n")
    head = _commit_all(repo, "edit conftest")
    r_conf = _select(monkeypatch, repo, base, head)
    assert r_conf["run_all"] is True
    assert "conftest" in r_conf["reason"]

    # 6. Shared module change -> transitive dependent test selected
    repo, base = _init_sample_repo(tmp_path / "c6")
    _write(repo, "src/pkg/shared.py", "def value() -> int:\n    return 999\n")
    head = _commit_all(repo, "break shared module")
    r_shared = _select(monkeypatch, repo, base, head)
    assert r_shared["run_all"] is False
    assert {row["path"] for row in r_shared["tests"]} == {
        "tests/unit/test_caller.py",
        "tests/architecture/test_arch.py",
    }


def test_full_ci_flag_forces_full_suite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _init_sample_repo(tmp_path)
    _write(repo, "tools/small_tool.py", "def greet() -> str:\n    return 'hello'\n")
    head = _commit_all(repo, "edit small tool")

    report = _select(monkeypatch, repo, base, head, full_ci=True)

    assert report["run_all"] is True
    assert "tests/unit/test_unrelated.py" in {row["path"] for row in report["tests"]}
    assert "tests/conftest.py" not in {row["path"] for row in report["tests"]}


def _node_digest(node_ids: list[str]) -> str:
    return hashlib.sha256("\0".join(sorted(node_ids)).encode("utf-8")).hexdigest()


def _k5_fixture(omit_from_shard_1: bool = False) -> tuple[dict[str, Any], dict[str, str]]:
    run_id = 999
    run_attempt = 1
    test_sha = "c" * 40
    shard1_nodes = [
        "tests/unit/test_a.py::test_one",
        "tests/unit/test_a.py::test_two",
    ]
    cert_path = "tests/unit/test_cert.py"
    cert_nodes = [f"{cert_path}::test_cert"]
    manifest = {
        "schema_version": 1,
        "collected_node_count": len(shard1_nodes) + len(cert_nodes),
        "certificate_node_count": len(cert_nodes),
        "certificate_files": [
            {
                "test_file": cert_path,
                "collected_node_count": len(cert_nodes),
                "collected_node_ids_sha256": _node_digest(cert_nodes),
            }
        ],
        "shards": [
            {
                "shard": shard,
                "collected_node_count": len(shard1_nodes) if shard == "shard-1" else 0,
                "assigned_file_count": 1 if shard == "shard-1" else 0,
                "collected_node_ids_sha256": _node_digest(
                    shard1_nodes if shard == "shard-1" else []
                ),
            }
            for shard in SHARD_IDS
        ],
    }
    actual_shard1 = shard1_nodes[:-1] if omit_from_shard_1 else shard1_nodes
    count_record: dict[str, Any] = {
        "schema_version": 1,
        "source": "pytest_hooks",
        "group_index": 0,
        "group_count": 1,
        "group_key": "shard-1",
        "certificate_group": False,
        "exit_code": 0,
        "collected": len(actual_shard1),
        "collected_node_count": len(actual_shard1),
        "collected_node_ids_sha256": _node_digest(actual_shard1),
        "selected": len(actual_shard1),
        "started": len(actual_shard1),
        "completed": len(actual_shard1),
        "passed": len(actual_shard1),
        "failed": 0,
        "skipped": 0,
        "errors": 0,
        "collection_errors": 0,
        "xfailed": 0,
        "xpassed": 0,
        "complete": True,
        "incomplete_reasons": [],
    }
    duration = {
        "schema_version": 1,
        "source": "pytest_runtest_logreport",
        "shard": "shard-1",
        "pytest_exit_code": 0,
        "complete": True,
        "missing_phase_count": 0,
        "missing_phase_reason_counts": {
            "setup_skipped_call_missing": 0,
            "setup_failed_call_missing": 0,
            "unexplained": 0,
        },
        "invalid_report_count": 0,
        "unknown_file_report_count": 0,
    }
    wrapper: dict[str, Any] = {
        "schema_version": 1,
        "source": evidence.WRAPPER_SOURCE,
        "status": "READY",
        "execution_id": f"{run_id}:{run_attempt}:shard-1:backend-shard-1",
        "run_id": run_id,
        "run_attempt": run_attempt,
        "job_key": "backend-shard-1",
        "job_id": None,
        "shard": "shard-1",
        "return_code": 0,
        "test_sha": test_sha,
        "pr_head_sha": None,
        "pr_head_status": "NOT_PULL_REQUEST",
        "missing_fields": [],
    }
    cert_record: dict[str, Any] = {
        **count_record,
        "group_key": f"certificate:{cert_path}",
        "certificate_group": True,
        "collected": len(cert_nodes),
        "collected_node_count": len(cert_nodes),
        "collected_node_ids_sha256": _node_digest(cert_nodes),
        "selected": len(cert_nodes),
        "started": len(cert_nodes),
        "completed": len(cert_nodes),
        "passed": len(cert_nodes),
    }
    names = ["backend-integrity", "backend-certificates", *gate.SHARD_JOBS]
    jobs = {
        "total_count": len(names),
        "jobs": [
            {
                "id": run_id + idx,
                "run_id": run_id,
                "head_sha": test_sha,
                "name": name,
                "status": "completed",
                "conclusion": "success",
            }
            for idx, name in enumerate(names)
        ],
    }
    logs: dict[str, str] = {
        "backend-integrity": "\n".join(
            [
                "SHARD_INTEGRITY=PASS",
                gate.MANIFEST_PREFIX + json.dumps(manifest, sort_keys=True, separators=(",", ":")),
            ]
        ),
        "backend-certificates": gate.COUNT_PREFIX
        + json.dumps(cert_record, sort_keys=True, separators=(",", ":")),
        "backend-shard-1": "\n".join(
            [
                evidence.COUNT_PREFIX
                + json.dumps(count_record, sort_keys=True, separators=(",", ":")),
                evidence.DURATION_PREFIX
                + json.dumps(duration, sort_keys=True, separators=(",", ":")),
                evidence.WRAPPER_PREFIX
                + json.dumps(wrapper, sort_keys=True, separators=(",", ":")),
            ]
        ),
    }
    for shard in SHARD_IDS[1:]:
        logs[f"backend-{shard}"] = gate.EMPTY_SHARD_PREFIX + json.dumps(
            {"schema_version": 1, "shard": shard, "selected_file_count": 0},
            sort_keys=True,
            separators=(",", ":"),
        )
    return jobs, logs


def test_k5_gate_accepts_empty_shards_and_rejects_missing_selected_test() -> None:
    jobs_ok, logs_ok = _k5_fixture(omit_from_shard_1=False)
    code_ok, lines_ok = gate.evaluate_gate(
        jobs_ok, logs_ok, {}, run_id=999, run_attempt=1, test_sha="c" * 40
    )
    assert code_ok == 0, lines_ok
    assert lines_ok[-1] == "CI_SHARD_EVIDENCE_GATE=PASS"

    jobs_missing, logs_missing = _k5_fixture(omit_from_shard_1=True)
    code_missing, lines_missing = gate.evaluate_gate(
        jobs_missing, logs_missing, {}, run_id=999, run_attempt=1, test_sha="c" * 40
    )
    assert code_missing == 1
    assert any("collected_count_mismatch" in line for line in lines_missing)
    assert lines_missing[-1] == "CI_SHARD_EVIDENCE_GATE=FAIL"
