# pyright: reportPrivateUsage=false

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import cast

import pytest
from tools.msa_execution_identity_impact import _identity_specs, analyze_commits

IDENTITY_PATH = "src/lottolab/interfaces/cli/replay_backfill.py"


def _run_git(repo: Path, *args: str) -> bytes:
    environment = os.environ.copy()
    for variable in (
        "GIT_DIR",
        "GIT_COMMON_DIR",
        "GIT_WORK_TREE",
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG_PARAMETERS",
    ):
        environment.pop(variable, None)
    environment["GIT_CONFIG_NOSYSTEM"] = "1"
    environment["GIT_CONFIG_SYSTEM"] = os.devnull
    environment["GIT_CONFIG_GLOBAL"] = os.devnull
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=False,
        capture_output=True,
        env=environment,
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
    return result.stdout


def _write(repo: Path, relative_path: str, contents: bytes) -> Path:
    target = repo / relative_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(contents)
    return target


def _identity_source(*, helper: bool = False, glob_rule: str = 'rglob("*.py")') -> bytes:
    if helper:
        source = f'''import hashlib
from pathlib import Path

def execution_source_files() -> tuple[Path, ...]:
    package = Path(__file__).resolve().parents[2]
    files = [
        *(package / "domain").{glob_rule},
        *(package / "strategies").{glob_rule},
        package / "application/historical_replay_adapters.py",
        package / "application/native_replay_inventory.py",
        package / "application/use_cases/historical_replay_controller.py",
        package / "application/use_cases/replay_backfill.py",
        package / "infrastructure/persistence/replay_backfill_store.py",
        Path(__file__),
    ]
    return tuple(sorted(set(files)))

def execution_source_identity() -> str:
    package = Path(__file__).resolve().parents[2]
    digest = hashlib.sha256()
    for file in execution_source_files():
        digest.update(str(file.relative_to(package)).encode() + b"\\x00" + file.read_bytes())
    return digest.hexdigest()
'''
    else:
        source = f'''import hashlib
from pathlib import Path

def execution_source_identity() -> str:
    package = Path(__file__).resolve().parents[2]
    files = [
        *(package / "domain").{glob_rule},
        *(package / "strategies").{glob_rule},
        package / "application/historical_replay_adapters.py",
        package / "application/native_replay_inventory.py",
        package / "application/use_cases/historical_replay_controller.py",
        package / "application/use_cases/replay_backfill.py",
        package / "infrastructure/persistence/replay_backfill_store.py",
        Path(__file__),
    ]
    digest = hashlib.sha256()
    for file in sorted(set(files)):
        digest.update(str(file.relative_to(package)).encode() + b"\\x00" + file.read_bytes())
    return digest.hexdigest()
'''
    return source.encode("utf-8")


def _native_identity_source() -> bytes:
    return b'''import hashlib
from pathlib import Path
from lottolab.application.native_source_replay import native_source_specs

def execution_source_files() -> tuple[Path, ...]:
    package = Path(__file__).resolve().parents[2]
    files = [
        *(package / "application").glob("native_*.py"),
        *(package / "application" / f"{spec.module}.py" for spec in native_source_specs()),
        package / "application/native_source_replay.py",
        package / "strategies/data/l8a1_native_source_manifest_v1.json",
        Path(__file__),
    ]
    return tuple(sorted(set(files)))

def execution_source_identity() -> str:
    package = Path(__file__).resolve().parents[2]
    digest = hashlib.sha256()
    for file in execution_source_files():
        digest.update(str(file.relative_to(package)).encode() + b"\\x00" + file.read_bytes())
    return digest.hexdigest()
'''


def _write_native_source_support(repo: Path) -> None:
    manifest = b'[{"module":"native_demo"}]\n'
    digest = hashlib.sha256(manifest).hexdigest()
    native_source_module = f'''from functools import lru_cache
import hashlib
import json
from importlib.resources import files
from typing import Any, cast

class NativeSourceSpec:
    module: str

_MANIFEST = "l8a1_native_source_manifest_v1.json"
_MANIFEST_SHA256 = "{digest}"

@lru_cache(maxsize=1)
def native_source_specs() -> tuple[NativeSourceSpec, ...]:
    raw = files("lottolab.strategies.data").joinpath(_MANIFEST).read_bytes()
    if hashlib.sha256(raw).hexdigest() != _MANIFEST_SHA256:
        raise ValueError("native source manifest checksum mismatch")
    return tuple(NativeSourceSpec(**row) for row in cast(list[dict[str, Any]], json.loads(raw)))
'''
    _write(repo, IDENTITY_PATH, _native_identity_source())
    _write(repo, "src/lottolab/application/native_source_replay.py", native_source_module.encode())
    _write(repo, "src/lottolab/application/native_demo.py", b"NATIVE = 1\n")
    _write(
        repo,
        "src/lottolab/strategies/data/l8a1_native_source_manifest_v1.json",
        manifest,
    )


def _new_repo(tmp_path: Path, *, helper: bool = False) -> tuple[Path, str]:
    repo = tmp_path / "synthetic-repository"
    repo.mkdir()
    _run_git(repo, "init", "--quiet", "--initial-branch=main")

    _write(repo, IDENTITY_PATH, _identity_source(helper=helper))
    _write(repo, "src/lottolab/domain/core.py", b"CORE = 1\n")
    _write(repo, "src/lottolab/strategies/strategy.py", b"STRATEGY = 1\n")
    _write(repo, "src/lottolab/application/historical_replay_adapters.py", b"ADAPTER = 1\n")
    _write(repo, "src/lottolab/application/native_replay_inventory.py", b"INVENTORY = 1\n")
    _write(
        repo,
        "src/lottolab/application/use_cases/historical_replay_controller.py",
        b"CONTROLLER = 1\n",
    )
    _write(repo, "src/lottolab/application/use_cases/replay_backfill.py", b"WORKER = 1\n")
    _write(repo, "src/lottolab/infrastructure/persistence/replay_backfill_store.py", b"STORE = 1\n")
    _run_git(repo, "add", "--all")
    _run_git(
        repo,
        "-c",
        "user.name=Identity Test",
        "-c",
        "user.email=identity-test@example.invalid",
        "commit",
        "--quiet",
        "-m",
        "base",
    )
    base = _run_git(repo, "rev-parse", "HEAD").decode("ascii").strip()
    return repo, base


def _commit(repo: Path, message: str) -> str:
    _run_git(repo, "add", "--all")
    _run_git(
        repo,
        "-c",
        "user.name=Identity Test",
        "-c",
        "user.email=identity-test@example.invalid",
        "commit",
        "--quiet",
        "-m",
        message,
    )
    return _run_git(repo, "rev-parse", "HEAD").decode("ascii").strip()


def _identity_paths(report: dict[str, object]) -> list[str]:
    paths = report["direct_identity_paths"]
    assert isinstance(paths, list)
    result: list[str] = []
    for path in cast(list[object], paths):
        assert isinstance(path, str)
        result.append(path)
    return result


@pytest.mark.parametrize(
    ("change", "expected_status"),
    [
        ("add", "CHANGED"),
        ("move", "CHANGED"),
        ("delete", "CHANGED"),
        ("content", "CHANGED"),
        ("unrelated", "UNCHANGED"),
        ("whitespace_and_workflow_command", "CHANGED"),
    ],
)
def test_git_tree_source_changes_are_reported(
    tmp_path: Path, change: str, expected_status: str
) -> None:
    repo, base = _new_repo(tmp_path)
    if change == "add":
        _write(repo, "src/lottolab/domain/new.py", b"NEW = 1\n")
    elif change == "move":
        old_path = repo / "src/lottolab/domain/core.py"
        new_path = repo / "src/lottolab/domain/core moved.py"
        old_path.rename(new_path)
    elif change == "delete":
        (repo / "src/lottolab/domain/core.py").unlink()
    elif change == "content":
        _write(repo, "src/lottolab/domain/core.py", b"CORE = 2\n")
    elif change == "unrelated":
        _write(repo, "tests/unrelated.py", b"NOT_AN_IDENTITY_SOURCE = True\n")
    else:
        _write(
            repo,
            "src/lottolab/domain/name with space\n::error::injected.py",
            b"SPECIAL = True\n",
        )

    head = _commit(repo, change)
    report = analyze_commits(repo, base, head)

    assert report["status"] == expected_status
    assert report["merge_base"] == base
    assert report["pr_head"] == head
    if change == "unrelated":
        assert report["direct_identity_paths"] == []
    elif change == "move":
        paths = _identity_paths(report)
        assert "src/lottolab/domain/core.py" in paths
        assert "src/lottolab/domain/core moved.py" in paths
    elif change == "whitespace_and_workflow_command":
        report_line = json.dumps(report, ensure_ascii=True, separators=(",", ":"))
        assert "\n" not in report_line
        assert report_line.startswith("{")
        assert "src/lottolab/domain/name with space\\n::error::injected.py" in report_line


def test_execution_source_files_helper_is_recognized(tmp_path: Path) -> None:
    repo, base = _new_repo(tmp_path, helper=True)
    _write(repo, "src/lottolab/domain/core.py", b"CORE = 2\n")
    head = _commit(repo, "helper source changed")

    report = analyze_commits(repo, base, head)

    assert report["status"] == "CHANGED"
    assert "src/lottolab/domain/core.py" in _identity_paths(report)


def test_native_source_manifest_and_direct_glob_sources_are_recognized(
    tmp_path: Path,
) -> None:
    repo, base = _new_repo(tmp_path)
    _write_native_source_support(repo)
    _commit(repo, "add a native source manifest")

    _write(repo, "src/lottolab/application/native_demo.py", b"NATIVE = 2\n")
    head = _commit(repo, "change a native source module")
    report = analyze_commits(repo, base, head)

    assert report["status"] == "CHANGED"
    paths = _identity_paths(report)
    assert "src/lottolab/application/native_demo.py" in paths
    assert "src/lottolab/application/native_source_replay.py" in paths
    assert "src/lottolab/strategies/data/l8a1_native_source_manifest_v1.json" in paths
    relative_sources = (
        "application/native_demo.py",
        "application/native_replay_inventory.py",
        "application/native_source_replay.py",
        "interfaces/cli/replay_backfill.py",
        "strategies/data/l8a1_native_source_manifest_v1.json",
    )
    expected_digest = hashlib.sha256()
    package = repo / "src/lottolab"
    for relative_path in sorted(relative_sources):
        expected_digest.update(
            relative_path.encode("utf-8")
            + b"\x00"
            + (package / relative_path).read_bytes()
        )
    assert report["pr_head_digest"] == expected_digest.hexdigest()


def test_native_source_manifest_checksum_mismatch_is_unknown(tmp_path: Path) -> None:
    repo, base = _new_repo(tmp_path)
    _write_native_source_support(repo)
    _commit(repo, "add a native source manifest")
    _write(
        repo,
        "src/lottolab/strategies/data/l8a1_native_source_manifest_v1.json",
        b'[{"module":"unverified_source"}]\n',
    )
    head = _commit(repo, "change a native source manifest without its pin")

    report = analyze_commits(repo, base, head)

    assert report["status"] == "UNKNOWN"
    assert report["reason"] == "unsupported_native_source_manifest_binding"


def test_direct_file_glob_source_rule_is_recognized(tmp_path: Path) -> None:
    repo, base = _new_repo(tmp_path)
    _write(repo, IDENTITY_PATH, _identity_source(glob_rule='glob("*.py")'))
    _write(repo, "src/lottolab/domain/native_demo.py", b"NATIVE = 1\n")
    head = _commit(repo, "direct file glob source added")

    report = analyze_commits(repo, base, head)

    assert report["status"] == "CHANGED"
    assert "src/lottolab/domain/native_demo.py" in _identity_paths(report)


def test_selection_data_file_globs_are_expanded(tmp_path: Path) -> None:
    repo, base = _new_repo(tmp_path)
    source = _identity_source().decode("utf-8").replace(
        '*(package / "domain").rglob("*.py"),',
        '*(package / "strategies/data").glob("selection_*.json"),',
    )
    _write(repo, IDENTITY_PATH, source.encode("utf-8"))
    _write(repo, "src/lottolab/strategies/data/selection_a.json", b'{"a":1}\n')
    _write(repo, "src/lottolab/strategies/data/selection_b.json", b'{"b":2}\n')
    head = _commit(repo, "selection data glob added")

    report = analyze_commits(repo, base, head)

    assert report["status"] == "CHANGED"
    assert "src/lottolab/strategies/data/selection_a.json" in _identity_paths(report)
    assert "src/lottolab/strategies/data/selection_b.json" in _identity_paths(report)


def test_native_source_manifest_generator_is_recognized() -> None:
    source = _identity_source(helper=True).decode("utf-8")
    source = source.replace(
        "from pathlib import Path\n",
        "from pathlib import Path\n"
        "from lottolab.application.native_source_replay import native_source_specs\n",
    )
    source = source.replace(
        '        package / "application/native_replay_inventory.py",\n',
        '        package / "application/native_replay_inventory.py",\n'
        '        package / "application/native_source_replay.py",\n'
        '        package / "strategies/data/l8a1_native_source_manifest_v1.json",\n',
    )
    source = source.replace(
        '        *(package / "strategies").rglob("*.py"),\n',
        '        *(package / "strategies").rglob("*.py"),\n'
        '        *(package / "application" / f"{spec.module}.py" for spec in '\
        'native_source_specs()),\n',
    )

    specs = _identity_specs(source.encode("utf-8"))

    assert any(spec.kind == "native_source_manifest" for spec in specs)


def test_unsupported_dynamic_source_rule_is_unknown(tmp_path: Path) -> None:
    repo, base = _new_repo(tmp_path)
    _write(repo, IDENTITY_PATH, _identity_source(glob_rule='glob("**/*.py")'))
    head = _commit(repo, "unsupported dynamic source rule")

    report = analyze_commits(repo, base, head)

    assert report["status"] == "UNKNOWN"
    assert report["reason"] == "unsupported_source_expression"


def test_symlink_in_identity_source_tree_is_unknown(tmp_path: Path) -> None:
    repo, base = _new_repo(tmp_path)
    link = repo / "src/lottolab/domain/link.py"
    try:
        link.symlink_to("core.py")
    except OSError as exc:
        pytest.skip(f"symlink creation unavailable: {exc}")
    head = _commit(repo, "symlink identity source")

    report = analyze_commits(repo, base, head)

    assert report["status"] == "UNKNOWN"
    assert report["reason"] == "symlink_identity_source:src/lottolab/domain/link.py"


def test_disconnected_git_histories_are_unknown(tmp_path: Path) -> None:
    repo, base = _new_repo(tmp_path)
    tree = _run_git(repo, "rev-parse", f"{base}^{{tree}}").decode("ascii").strip()
    disconnected = _run_git(
        repo,
        "-c",
        "user.name=Identity Test",
        "-c",
        "user.email=identity-test@example.invalid",
        "commit-tree",
        tree,
        "-m",
        "disconnected root",
    ).decode("ascii").strip()

    report = analyze_commits(repo, base, disconnected)

    assert report["status"] == "UNKNOWN"
    assert report["reason"] == "no_common_merge_base"


def test_report_distinguishes_event_base_merge_base_and_current_base(
    tmp_path: Path,
) -> None:
    repo, event_base = _new_repo(tmp_path)
    _run_git(repo, "branch", "pr-head", event_base)

    _write(repo, "src/lottolab/domain/base_drift.py", b"BASE_DRIFT = True\n")
    current_base = _commit(repo, "advance current base")

    _run_git(repo, "checkout", "--quiet", "pr-head")
    _write(repo, "tests/pr-only.py", b"PR_ONLY = True\n")
    pr_head = _commit(repo, "advance pr head")

    report = analyze_commits(repo, current_base, pr_head, event_base)

    assert report["status"] == "UNCHANGED"
    assert report["current_base"] == current_base
    assert report["event_base"] == event_base
    assert report["base_changed_since_event"] is True
    assert report["merge_base"] == event_base
    assert report["base_drift_paths"] == ["src/lottolab/domain/base_drift.py"]


def test_missing_git_commit_is_unknown(tmp_path: Path) -> None:
    repo, base = _new_repo(tmp_path)

    report = analyze_commits(repo, base, "missing-commit")

    assert report["status"] == "UNKNOWN"
    assert report["reason"] == "pr_head_must_be_a_full_commit_sha"
