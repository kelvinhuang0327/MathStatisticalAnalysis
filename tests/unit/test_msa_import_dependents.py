from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
import tools.msa_import_dependents as analyzer  # pyright: ignore[reportMissingTypeStubs]
from tools.msa_import_dependents import (  # pyright: ignore[reportMissingTypeStubs]
    ImportGraphError,
    affected_files,
)


def _git(repository: Path, *arguments: str) -> str:
    environment = os.environ.copy()
    environment["GIT_CONFIG_NOSYSTEM"] = "1"
    environment["GIT_CONFIG_GLOBAL"] = os.devnull
    result = subprocess.run(
        [
            "git",
            "-c",
            "user.name=Import analyzer test",
            "-c",
            "user.email=test@example.invalid",
            *arguments,
        ],
        cwd=repository,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"git {arguments!r} failed: {result.stderr}"
    return result.stdout.strip()


def _repository(tmp_path: Path) -> Path:
    repository = tmp_path / "repo"
    repository.mkdir()
    _git(repository, "init")
    _git(repository, "checkout", "-B", "main")
    return repository


def _write(root: Path, relative: str, source: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")


def _commit(repository: Path) -> None:
    _git(repository, "add", "-A")
    _git(repository, "commit", "-m", "fixture")


def test_tracks_transitive_relative_imports_package_exports_and_try_paths(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _write(repository, "src/pkg/__init__.py", "from .engine import calculate\n")
    _write(repository, "src/pkg/engine.py", "def calculate() -> int: return 1\n")
    _write(repository, "src/pkg/bridge.py", "from . import engine\n")
    _write(
        repository,
        "src/client.py",
        "from pkg import calculate\n"
        "try:\n from pkg import bridge\n"
        "except ImportError:\n from pkg import engine\n",
    )
    _commit(repository)

    assert affected_files(repository, ["src/pkg/engine.py"], cache_dir=tmp_path / "cache") == {
        "src/pkg/engine.py",
        "src/pkg/__init__.py",
        "src/pkg/bridge.py",
        "src/client.py",
    }
    assert (
        affected_files(
            repository,
            ["src/pkg/engine.py"],
            transitive=False,
            cache_dir=tmp_path / "cache",
        )
        == {
            "src/pkg/engine.py",
            "src/pkg/__init__.py",
            "src/pkg/bridge.py",
            "src/client.py",
        }
    )


def test_from_package_import_module_resolves_child_module(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _write(repository, "src/pkg/__init__.py", "")
    _write(repository, "src/pkg/child.py", "VALUE = 1\n")
    _write(repository, "src/consumer.py", "from pkg import child\n")
    _commit(repository)

    assert affected_files(repository, ["src/pkg/child.py"], cache_dir=tmp_path / "cache") == {
        "src/pkg/child.py",
        "src/consumer.py",
    }


def test_conftest_affects_tests_in_its_directory_tree_only(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _write(repository, "tests/conftest.py", "VALUE = 1\n")
    _write(repository, "tests/unit/conftest.py", "VALUE = 2\n")
    _write(repository, "tests/unit/test_one.py", "def test_one(): pass\n")
    _write(repository, "tests/integration/test_two.py", "def test_two(): pass\n")
    _write(repository, "tools/test_script.py", "VALUE = 3\n")
    _commit(repository)

    assert affected_files(
        repository, ["tests/unit/conftest.py"], cache_dir=tmp_path / "cache"
    ) == {"tests/unit/conftest.py", "tests/unit/test_one.py"}
    assert affected_files(repository, ["tests/conftest.py"], cache_dir=tmp_path / "cache") == {
        "tests/conftest.py",
        "tests/unit/conftest.py",
        "tests/unit/test_one.py",
        "tests/integration/test_two.py",
    }


def test_reads_committed_head_blobs_not_worktree_contents(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _write(repository, "src/library.py", "def value() -> int: return 1\n")
    _write(repository, "src/client.py", "from library import value\n")
    _commit(repository)
    _write(repository, "src/client.py", "VALUE = 2\n")

    assert affected_files(
        repository, ["src/library.py"], cache_dir=tmp_path / "cache"
    ) == {"src/library.py", "src/client.py"}


def test_cache_is_keyed_by_blob_and_parses_each_new_blob_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = _repository(tmp_path)
    _write(repository, "src/library.py", "VALUE = 1\n")
    _write(repository, "src/client.py", "from library import VALUE\n")
    _commit(repository)
    cache = tmp_path / "cache"
    parse = analyzer._parse_import_records  # pyright: ignore[reportPrivateUsage]
    parsed: list[str] = []

    def counted(source: bytes, filename: str) -> list[analyzer.ImportRecord]:
        parsed.append(filename)
        return parse(source, filename)

    monkeypatch.setattr(analyzer, "_parse_import_records", counted)
    expected = {"src/library.py", "src/client.py"}
    assert affected_files(repository, ["src/library.py"], cache_dir=cache) == expected
    first_parse_count = len(parsed)
    assert first_parse_count == 2
    assert affected_files(repository, ["src/library.py"], cache_dir=cache) == expected
    assert len(parsed) == first_parse_count

    _write(repository, "src/new_module.py", "VALUE = 2\n")
    _commit(repository)
    assert affected_files(repository, ["src/library.py"], cache_dir=cache) == expected
    assert len(parsed) == first_parse_count + 1

    object_id = _git(repository, "rev-parse", "HEAD:src/library.py")
    cache_entry = cache / "import-lists-v1.json"
    payload = json.loads(cache_entry.read_text(encoding="utf-8"))
    assert payload["version"] == analyzer.CACHE_FORMAT_VERSION
    assert object_id in payload["blobs"]
    assert list(cache.iterdir()) == [cache_entry]


@pytest.mark.parametrize("invalid_cache", ["corrupt", "old-version"])
def test_invalid_cache_is_reparsed_and_replaced(
    tmp_path: Path, invalid_cache: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = _repository(tmp_path)
    _write(repository, "src/library.py", "VALUE = 1\n")
    _write(repository, "src/client.py", "from library import VALUE\n")
    _commit(repository)
    cache = tmp_path / "cache"
    expected = {"src/library.py", "src/client.py"}
    assert affected_files(repository, ["src/library.py"], cache_dir=cache) == expected
    cache_entry = cache / "import-lists-v1.json"
    if invalid_cache == "corrupt":
        cache_entry.write_text("not-json\n", encoding="utf-8")
    else:
        cache_entry.write_text(
            json.dumps(
                {"version": analyzer.CACHE_FORMAT_VERSION - 1, "blobs": {}}
            ),
            encoding="utf-8",
        )
    parse = analyzer._parse_import_records  # pyright: ignore[reportPrivateUsage]
    parsed: list[str] = []

    def counted(source: bytes, filename: str) -> list[analyzer.ImportRecord]:
        parsed.append(filename)
        return parse(source, filename)

    monkeypatch.setattr(analyzer, "_parse_import_records", counted)
    assert affected_files(repository, ["src/library.py"], cache_dir=cache) == expected
    assert set(parsed) == {"src/library.py", "src/client.py"}
    repaired = json.loads(cache_entry.read_text(encoding="utf-8"))
    assert repaired["version"] == analyzer.CACHE_FORMAT_VERSION
    assert len(repaired["blobs"]) == 2


def test_unwritable_cache_path_reparses_without_changing_result(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _write(repository, "src/library.py", "VALUE = 1\n")
    _write(repository, "src/client.py", "from library import VALUE\n")
    _commit(repository)
    cache_file = tmp_path / "not-a-directory"
    cache_file.write_text("keep this file\n", encoding="utf-8")

    assert affected_files(
        repository, ["src/library.py"], cache_dir=cache_file
    ) == {"src/library.py", "src/client.py"}
    assert cache_file.read_text(encoding="utf-8") == "keep this file\n"


def test_unparseable_python_fails_closed(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _write(repository, "src/broken.py", "def broken(:\n")
    _commit(repository)

    with pytest.raises(ImportGraphError, match=r"cannot parse src/broken.py"):
        affected_files(repository, ["src/broken.py"], cache_dir=tmp_path / "cache")


def test_missing_changed_file_fails_closed(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    _write(repository, "src/good.py", "VALUE = 1\n")
    _commit(repository)

    with pytest.raises(ImportGraphError, match="missing from HEAD"):
        affected_files(repository, ["src/missing.py"], cache_dir=tmp_path / "cache")
