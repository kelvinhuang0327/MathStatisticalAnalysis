from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import plistlib
import sqlite3
import sys
import textwrap
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from tools import msa_cloud_archive as archive


def _make_record(path: Path, category: str, private_bytes: int) -> dict[str, Any]:
    stats = archive.walk_tree(path, space_check=lambda: 2 * archive.GIB)
    return {
        "path": str(path),
        "root_path": str(path.parent),
        "category": category,
        "private_bytes": private_bytes,
        "file_count": stats.file_count,
        "tar_member_count": stats.member_count,
        "latest_mtime_ns": stats.latest_mtime_ns,
        "tree_signature": stats.signature,
        "snapshot_commit": None,
        "rebuild_method": "rerun the synthetic test to recreate its cache"
        if category == "REGENERABLE"
        else None,
        "archive_filename": None,
        "sha256": None,
        "stream_bytes": None,
        "cloud_path": None,
        "restore_command": None,
        "upload_status": None,
        "verify_status": None,
    }


def _fake_rclone(tmp_path: Path) -> Path:
    binary = tmp_path / "bin" / "rclone"
    binary.parent.mkdir(parents=True, exist_ok=True)
    body = f"#!{sys.executable} -B\n" + textwrap.dedent(
        """\
        import os
        import shutil
        import sys
        from pathlib import Path

        store = Path(os.environ["FAKE_RCLONE_STORE"])
        args = sys.argv[1:]
        cleaned = []
        skip = False
        for value in args:
            if skip:
                skip = False
                continue
            if value == "--drive-root-folder-id":
                skip = True
                continue
            cleaned.append(value)
        command = cleaned[0]

        def local(remote):
            assert remote.startswith("msa-gdrive:")
            return store / remote.split(":", 1)[1].lstrip("/")

        if command == "lsf":
            destination = local(cleaned[1])
            if not destination.exists():
                raise SystemExit(3)
            dirs_only = "--dirs-only" in cleaned
            files_only = "--files-only" in cleaned
            for child in sorted(destination.iterdir()):
                if child.is_dir() and not files_only:
                    print(child.name + "/")
                elif child.is_file() and not dirs_only:
                    print(child.name)
        elif command == "mkdir":
            local(cleaned[1]).mkdir(parents=True, exist_ok=True)
        elif command == "rcat":
            destination = local(cleaned[1])
            destination.parent.mkdir(parents=True, exist_ok=True)
            fail_once = os.environ.get("FAKE_RCLONE_FAIL_ONCE")
            marker = store / ".failed-once"
            if fail_once and not marker.exists():
                destination.write_bytes(sys.stdin.buffer.read(64))
                marker.write_text("failed", encoding="utf-8")
                raise SystemExit(19)
            destination.write_bytes(sys.stdin.buffer.read())
        elif command == "cat":
            sys.stdout.buffer.write(local(cleaned[1]).read_bytes())
        elif command == "copyto":
            destination = local(cleaned[2])
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(cleaned[1], destination)
        else:
            raise SystemExit(f"unsupported fake rclone command: {command}")
        """
    )
    binary.write_text(body, encoding="utf-8")
    binary.chmod(0o755)
    return binary


def _disable_real_space_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(archive, "available_bytes", lambda: 2 * archive.GIB)
    monkeypatch.setattr(archive, "check_space", lambda: 2 * archive.GIB)


def test_classification_precedence_and_rebuildable_cache(tmp_path: Path) -> None:
    target = str(tmp_path / "old-task")
    cutoff = 1_000
    cases: list[tuple[str, dict[str, Any]]] = [
        ("PROTECTED", {"protected_by": str(tmp_path)}),
        ("REFERENCED", {"references": ["source.py"]}),
        ("ACTIVE", {"opened": True}),
        ("ACTIVE", {"latest_mtime_ns": cutoff}),
        ("CLONE_ONLY", {"private_bytes": archive.MIB - 1}),
        ("REGENERABLE", {"cache_only": True}),
        ("REGENERABLE", {"snapshot_commit": "a" * 40}),
        ("UNIQUE", {}),
    ]
    for category, overrides in cases:
        values: dict[str, Any] = {
            "path": target,
            "root_path": str(tmp_path),
            "private_bytes": archive.MIB + 1,
            "latest_mtime_ns": cutoff - 1,
            "opened": False,
            "protected_by": None,
            "references": [],
            "cache_only": False,
            "snapshot_commit": None,
            "cutoff_ns": cutoff,
        }
        values.update(overrides)
        observed, _reason = archive.classify_record(**values)
        assert observed == category

    cache = tmp_path / ".pytest_cache"
    cache.mkdir()
    (cache / "nodeids").write_text("[]", encoding="utf-8")
    stats = archive.walk_tree(cache, space_check=lambda: 2 * archive.GIB)
    assert stats.cache_only is True
    assert stats.file_count == 1
    assert archive.rebuild_method_for_record(stats, None).startswith("rerun the associated pytest")


def test_ignored_reference_source_only_suppresses_its_own_reference(
    tmp_path: Path,
) -> None:
    ignored_source = str(tmp_path / "cleanup-candidates.txt")
    ordinary_source = str(tmp_path / "task-report.md")
    arguments: dict[str, Any] = {
        "path": str(tmp_path / "old-task"),
        "root_path": str(tmp_path),
        "private_bytes": archive.MIB + 1,
        "latest_mtime_ns": 1,
        "opened": False,
        "protected_by": None,
        "references": [ignored_source],
        "cache_only": False,
        "snapshot_commit": None,
        "cutoff_ns": 10,
    }

    baseline = archive.classify_record(**arguments)
    assert baseline == ("REFERENCED", f"path appears in {ignored_source}")
    assert archive.classify_record(**arguments, ignored_reference_sources=[ignored_source]) == (
        "REFERENCED_BY_IGNORED_SOURCE",
        f"path appears only in ignored reference sources: {ignored_source}",
    )
    arguments["opened"] = True
    assert (
        archive.classify_record(**arguments, ignored_reference_sources=[ignored_source])[0]
        == "ACTIVE"
    )
    arguments["opened"] = False

    arguments["references"] = [ignored_source, ordinary_source]
    assert archive.classify_record(**arguments, ignored_reference_sources=[ignored_source]) == (
        "REFERENCED",
        f"path appears in {ignored_source}, {ordinary_source}",
    )
    assert archive.classify_record(**arguments) == (
        "REFERENCED",
        f"path appears in {ignored_source}, {ordinary_source}",
    )


def test_ignore_reference_source_cli_option_repeats_for_classify_and_recheck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ignored_sources = [tmp_path / "cleanup.txt", tmp_path / "task-report.md"]
    captured: dict[str, Any] = {}

    def fake_classify_roots(*args: Any, **kwargs: Any) -> dict[str, Any]:
        del args
        captured["classify"] = kwargs["ignore_reference_sources"]
        captured["archive_parent"] = kwargs["archive_parent"]
        captured["drive_root_folder_id"] = kwargs["drive_root_folder_id"]
        captured["batch_name_prefix"] = kwargs["batch_name_prefix"]
        return {}

    def fake_recheck_selection(*args: Any, **kwargs: Any) -> dict[str, Any]:
        del args
        captured["recheck"] = kwargs["ignore_reference_sources"]
        return {"passed_count": 1, "blocked_count": 0}

    monkeypatch.setattr(archive, "classify_roots", fake_classify_roots)
    monkeypatch.setattr(archive, "recheck_selection", fake_recheck_selection)
    common_flags = [
        "--ignore-reference-source",
        str(ignored_sources[0]),
        "--ignore-reference-source",
        str(ignored_sources[1]),
    ]
    classify_configuration = [
        "--batch-name-prefix",
        "MSATASKDATA-20261216 AR2R task-data archive",
        "--archive-parent",
        "msa-gdrive:AI-Agent-Archive/MSA",
    ]

    classify_result = archive.main(
        [
            "--output-dir",
            str(tmp_path / "output"),
            "classify",
            str(tmp_path / ".task-data"),
            "--repo",
            str(tmp_path),
            "--protected-file",
            str(tmp_path / "protected.txt"),
            "--launch-agents-dir",
            "",
            "--replay-db",
            str(tmp_path / "replay.sqlite3"),
            *classify_configuration,
            *common_flags,
        ]
    )
    recheck_result = archive.main(
        [
            "--output-dir",
            str(tmp_path / "output"),
            "recheck",
            "--batch",
            str(tmp_path / "batch.json"),
            "--index",
            str(tmp_path / "index.json"),
            "--repo",
            str(tmp_path),
            "--protected-file",
            str(tmp_path / "protected.txt"),
            "--launch-agents-dir",
            "",
            "--replay-db",
            str(tmp_path / "replay.sqlite3"),
            *common_flags,
        ]
    )

    assert classify_result == 0
    assert recheck_result == 0
    expected_sources = [str(path) for path in ignored_sources]
    assert captured == {
        "classify": expected_sources,
        "recheck": expected_sources,
        "archive_parent": "msa-gdrive:AI-Agent-Archive/MSA",
        "drive_root_folder_id": None,
        "batch_name_prefix": "MSATASKDATA-20261216 AR2R task-data archive",
    }


def test_reference_matcher_requires_path_boundaries(tmp_path: Path) -> None:
    target = str(tmp_path / "old task")
    matcher = archive.ReferenceMatcher({target: {target}})
    assert matcher.search(f'path = "{target}/result.json";') == {target}
    assert matcher.search(f'path = "{target}-copy";') == set()


def test_classify_index_bytes_are_unchanged_when_ignore_option_is_omitted_or_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_real_space_checks(monkeypatch)
    repo = tmp_path / "project"
    root = repo / ".task-data"
    candidate = root / "20261101"
    candidate.mkdir(parents=True)
    (candidate / "payload.txt").write_text("same input\n", encoding="utf-8")
    source_root = repo / "src"
    source_root.mkdir(parents=True)
    source = source_root / "reference.py"
    source.write_text("", encoding="utf-8")
    for name in ("tools", "config", "scripts", ".github", "data/databases"):
        (repo / name).mkdir(parents=True, exist_ok=True)
    protected_file = repo / "tools/protected_paths.txt"
    protected_file.write_text("", encoding="utf-8")
    stale_ns = 1_790_000_000_000_000_000
    os.utime(candidate / "payload.txt", ns=(stale_ns, stale_ns))
    os.utime(candidate, ns=(stale_ns, stale_ns))
    now_ns = 1_800_000_000_000_000_000

    class FixedDateTime(dt.datetime):
        @classmethod
        def now(cls, tz: dt.tzinfo | None = None) -> FixedDateTime:
            return cls(2026, 12, 16, 12, tzinfo=tz or dt.UTC)

    monkeypatch.setattr(archive.dt, "datetime", FixedDateTime)

    def fake_scan(path: Path, *, space_check: Any = None) -> dict[str, Any]:
        del space_check
        return {
            "errors": 0,
            "items": [
                {
                    "path": str(path),
                    "kind": "directory",
                    "is_root": True,
                    "private_bytes": archive.MIB + 1,
                    "logical_bytes": 12,
                }
            ],
        }

    def fake_references(
        records: Sequence[Mapping[str, Any]],
        *,
        repo: Path,
        launch_agents_dir: Path | None,
        replay_db: Path | None,
        excluded_scratch_roots: Sequence[Path] = (),
        now_ns: int | None = None,
    ) -> dict[str, list[str]]:
        del repo, launch_agents_dir, replay_db, excluded_scratch_roots, now_ns
        return {str(records[0]["path"]): [str(source)]}

    monkeypatch.setattr(archive, "scan_root", fake_scan)

    def no_worktrees(_repo: Path) -> list[Path]:
        return []

    def no_open_handles(_root: Path, _candidates: Sequence[Path], lsof: str = "lsof") -> set[str]:
        del lsof
        return set()

    def no_snapshot(_path: Path, _repo: Path) -> str | None:
        return None

    monkeypatch.setattr(archive, "_worktree_paths", no_worktrees)
    monkeypatch.setattr(archive, "_lsof_open_candidates", no_open_handles)
    monkeypatch.setattr(archive, "_snapshot_commit", no_snapshot)
    monkeypatch.setattr(archive, "collect_reference_matches", fake_references)

    omitted_dir = tmp_path / "omitted"
    empty_dir = tmp_path / "empty"

    def classify(output_dir: Path, *, ignored_sources: Sequence[Path] | None = None) -> None:
        if ignored_sources is None:
            archive.classify_roots(
                [root],
                repo=repo,
                output_dir=output_dir,
                protected_file=protected_file,
                launch_agents_dir=None,
                replay_db=None,
                now_ns=now_ns,
            )
        else:
            archive.classify_roots(
                [root],
                repo=repo,
                output_dir=output_dir,
                protected_file=protected_file,
                launch_agents_dir=None,
                replay_db=None,
                now_ns=now_ns,
                ignore_reference_sources=ignored_sources,
            )

    classify(omitted_dir)
    classify(empty_dir, ignored_sources=[])

    assert (omitted_dir / "index.json").read_bytes() == (empty_dir / "index.json").read_bytes()
    saved = archive.load_index(omitted_dir / "index.json")
    assert "ignored_reference_sources" not in saved
    assert saved["records"][0]["category"] == "REFERENCED"


def test_only_scoped_candidates_are_classified_and_references_are_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_real_space_checks(monkeypatch)
    repo = tmp_path / "project"
    root = repo / ".task-data"
    root.mkdir(parents=True)
    for directory in ("src", "tools", "config", "scripts", ".github", "data/databases"):
        (repo / directory).mkdir(parents=True, exist_ok=True)

    candidate_names = [
        "20261101",  # protected before traversal
        "20261102",  # product source reference
        "20261103",  # recent run-guard reference
        "20261104",  # related scratch reference
        "20261105",  # launch-agent reference
        "20261106",  # non-prompt .txt reference
        "20261107",  # lsof open
        "20261108",  # clone-only
        "20261110",  # database-locations reference
        "20261111",  # replay provenance reference
        "20261120",  # replay manifest reference
        "20261121",  # replay source locator reference
        "20261112",  # unique
        "20261118",  # README reference
        "20261119",  # markdown prompt reference
        "20261213",  # outside old-date scope
        "_archive",  # cache-only regenerable
    ]
    paths = {name: root / name for name in candidate_names}
    for name, path in paths.items():
        path.mkdir()
        if name != "_archive":
            (path / "payload.dat").write_text(name, encoding="utf-8")
    (paths["_archive"] / ".pytest_cache").mkdir()
    (paths["_archive"] / ".pytest_cache" / "nodeids").write_text("[]", encoding="utf-8")

    now_ns = 1_800_000_000_000_000_000
    stale_ns = now_ns - 8 * 24 * 60 * 60 * 1_000_000_000
    for name, path in paths.items():
        if name == "20261213":
            continue
        for child in path.rglob("*"):
            os.utime(child, ns=(stale_ns, stale_ns))
        os.utime(path, ns=(stale_ns, stale_ns))

    protected_file = repo / "tools/protected_paths.txt"
    protected_file.write_text(f"{paths['20261101']}\n", encoding="utf-8")
    (repo / "src/reference.py").write_text(f"DATA = {str(paths['20261102'])!r}\n", encoding="utf-8")
    (repo / "data/databases/database-locations.json").write_text(
        f'{{"path": {str(paths["20261110"])!r}}}', encoding="utf-8"
    )

    launch_agents = tmp_path / "launch-agents"
    launch_agents.mkdir()
    with (launch_agents / "job.plist").open("wb") as stream:
        plistlib.dump({"ProgramArguments": [str(paths["20261105"])]}, stream)

    scratch = root / "_scratch"
    next_round = scratch / "next-round-20261215"
    next_round.mkdir(parents=True)
    (next_round / "owner-not-prompt-named.txt").write_text(str(paths["20261106"]), encoding="utf-8")
    (next_round / "README.md").write_text(str(paths["20261118"]), encoding="utf-8")
    (next_round / "selection-notes.md").write_text(str(paths["20261119"]), encoding="utf-8")
    guard = scratch / "run-guard-20261215/task-a"
    guard.mkdir(parents=True)
    guard_record = guard / "guard.json"
    guard_record.write_text(str(paths["20261103"]), encoding="utf-8")
    recent_ns = now_ns - 24 * 60 * 60 * 1_000_000_000
    os.utime(guard_record, ns=(recent_ns, recent_ns))
    related = scratch / "task-a-20261215"
    related.mkdir()
    (related / "run-result.json").write_text(str(paths["20261104"]), encoding="utf-8")

    replay_db = tmp_path / "replay.sqlite3"
    with sqlite3.connect(replay_db) as connection:
        connection.execute(
            "CREATE TABLE run_records (manifest_json TEXT, provenance TEXT, source_locator TEXT)"
        )
        connection.execute(
            "INSERT INTO run_records VALUES (?, ?, ?)",
            (
                f'{{"artifact": "{paths["20261120"]}/run.json"}}',
                str(paths["20261111"]),
                str(paths["20261121"] / "artifact.jsonl"),
            ),
        )
        connection.execute(
            "INSERT INTO run_records VALUES (?, ?, ?)",
            (
                f"{paths['20261120']}ish",
                "ordinary provenance without a task-data path",
                "ordinary source locator",
            ),
        )

    private_sizes = {
        name: 2 * archive.MIB for name in candidate_names if name not in {"20261108", "20261213"}
    }
    private_sizes["20261108"] = archive.MIB - 1

    def fake_scan(path: Path, *, space_check: Any = None) -> dict[str, Any]:
        assert path.is_relative_to(repo)
        return {
            "errors": 0,
            "items": [
                {
                    "path": str(path),
                    "kind": "directory",
                    "is_root": True,
                    "private_bytes": private_sizes[path.name],
                    "logical_bytes": 10,
                }
            ],
        }

    monkeypatch.setattr(archive, "scan_root", fake_scan)

    def no_worktrees(_repo: Path) -> list[Path]:
        return []

    monkeypatch.setattr(archive, "_worktree_paths", no_worktrees)

    open_path = paths["20261107"] / "payload.dat"
    lsof = tmp_path / "bin" / "lsof"
    lsof.parent.mkdir()
    lsof.write_text(
        f"#!{sys.executable} -B\n"
        "import os, sys\n"
        "value = os.environ.get('FAKE_LSOF_OPEN')\n"
        "if value:\n"
        " print('p1234')\n"
        " print('n' + value)\n"
        " raise SystemExit(0)\n"
        "raise SystemExit(1)\n",
        encoding="utf-8",
    )
    lsof.chmod(0o755)
    monkeypatch.setenv("FAKE_LSOF_OPEN", str(open_path))

    index = archive.classify_roots(
        [root],
        repo=repo,
        output_dir=tmp_path / "output",
        protected_file=protected_file,
        launch_agents_dir=launch_agents,
        replay_db=replay_db,
        lsof=str(lsof),
        now_ns=now_ns,
        ignore_reference_sources=[next_round / "owner-not-prompt-named.txt"],
    )
    by_path = archive.record_map(index)
    assert by_path[str(paths["20261102"])]["category"] == "REFERENCED"
    assert by_path[str(paths["20261103"])]["category"] == "REFERENCED"
    assert by_path[str(paths["20261104"])]["category"] == "REFERENCED"
    assert by_path[str(paths["20261105"])]["category"] == "REFERENCED"
    assert by_path[str(paths["20261106"])]["category"] == "REFERENCED_BY_IGNORED_SOURCE"
    assert index["ignored_reference_sources"] == {
        str(next_round / "owner-not-prompt-named.txt"): [str(paths["20261106"])]
    }
    assert by_path[str(paths["20261107"])]["category"] == "ACTIVE"
    assert by_path[str(paths["20261108"])]["category"] == "CLONE_ONLY"
    assert by_path[str(paths["20261110"])]["category"] == "REFERENCED"
    assert by_path[str(paths["20261111"])]["category"] == "REFERENCED"
    assert by_path[str(paths["20261120"])]["category"] == "REFERENCED"
    assert by_path[str(paths["20261121"])]["category"] == "REFERENCED"
    assert by_path[str(paths["20261112"])]["category"] == "UNIQUE"
    assert by_path[str(paths["20261118"])]["category"] == "REFERENCED"
    assert by_path[str(paths["20261119"])]["category"] == "REFERENCED"
    assert by_path[str(paths["_archive"])]["category"] == "REGENERABLE"
    assert str(paths["20261101"]) not in by_path
    assert str(paths["20261213"]) not in by_path
    plan = (tmp_path / "output/batches/all-batches.json").read_text(encoding="utf-8")
    assert str(paths["20261101"]) not in plan
    assert str(paths["20261213"]) not in plan


def test_5gib_boundary_and_oversize_blocking(tmp_path: Path) -> None:
    first: dict[str, Any] = {
        "path": "/synthetic/large",
        "category": "REGENERABLE",
        "private_bytes": 3 * archive.GIB,
    }
    second: dict[str, Any] = {
        "path": "/synthetic/medium",
        "category": "UNIQUE",
        "private_bytes": 2 * archive.GIB,
    }
    third: dict[str, Any] = {"path": "/synthetic/small", "category": "UNIQUE", "private_bytes": 1}
    oversized: dict[str, Any] = {
        "path": "/synthetic/oversized",
        "category": "UNIQUE",
        "private_bytes": 5 * archive.GIB + 1,
    }
    records = [second, first, third, oversized]
    plans = archive.make_batch_plan(
        records,
        tmp_path / "scratch",
        batch_name_prefix="MSATASKDATA-20261216 AR2R task-data archive",
    )
    assert len(plans) == 2
    assert plans[0]["batch_name"].startswith("MSATASKDATA-20261216 AR2R")
    assert plans[0]["planned_private_bytes"] == 5 * archive.GIB
    assert plans[0]["paths"] == [first["path"], second["path"]]
    assert plans[1]["planned_private_bytes"] == 1
    assert plans[1]["planned_private_bytes"] <= archive.MAX_BATCH_BYTES
    assert oversized["upload_status"] == "BLOCKED_OVERSIZE"
    assert "分卷" in oversized["blocked_reason"]


def test_upload_verify_scopes_metadata_per_batch_and_rechecks_existing_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_real_space_checks(monkeypatch)
    store = tmp_path / "remote"
    store.mkdir()
    monkeypatch.setenv("FAKE_RCLONE_STORE", str(store))
    rclone = _fake_rclone(tmp_path)
    output = tmp_path / "scratch"
    output.mkdir()
    root = tmp_path / "source-root"
    unique = root / "unique-item"
    regenerable = root / "regenerable-item"
    for source, payload in ((unique, b"unique payload\n"), (regenerable, b"cache payload\n")):
        source.mkdir(parents=True)
        (source / "records.bin").write_bytes(payload)
    records = [
        _make_record(unique, "REFERENCED_BY_IGNORED_SOURCE", 4 * archive.GIB),
        _make_record(regenerable, "REGENERABLE", 2 * archive.GIB),
    ]
    plans = archive.make_batch_plan(records, output)
    assert len(plans) == 2
    index_path = output / "index.json"
    archive.write_json(
        index_path,
        {
            "schema_version": 2,
            "archive_parent": "msa-gdrive:AI-Agent-Archive/MSA",
            "drive_root_folder_id": None,
            "records": records,
            "exclusions": [],
        },
    )

    for plan in plans:
        selection = output / "batches" / f"{plan['batch_id']}.json"
        archive.upload_selection(
            selection,
            index_path=index_path,
            output_dir=output,
            rclone=str(rclone),
        )
        archive.verify_selection(
            selection,
            index_path=index_path,
            rclone=str(rclone),
            tar="tar",
            output_dir=output,
        )

    index = archive.load_index(index_path)
    saved = archive.record_map(index)
    for source in (unique, regenerable):
        record = saved[str(source)]
        assert record["verify_status"] == "PASS"
        assert record["upload_status"] == "VERIFIED"
        if source == unique:
            assert record["category"] == "REFERENCED_BY_IGNORED_SOURCE"
        assert record["stream_bytes"] > 0
        assert len(record["sha256"]) == 64
        assert record["file_count"] == 1
        assert record["tar_member_count"] == 2
        assert record["cloud_path"]
        assert record["restore_command"]
        assert "msa-gdrive:AI-Agent-Archive/MSA/" in record["restore_command"]
        assert "--drive-root-folder-id" not in record["restore_command"]
    batch_one = output / "batches/batch-01"
    batch_two = output / "batches/batch-02"
    assert (batch_one / "README.md").is_file()
    assert (batch_one / "CATALOG.csv").is_file()
    assert (batch_one / "SHA256SUMS").is_file()
    assert (batch_two / "README.md").is_file()
    assert (batch_two / "CATALOG.csv").is_file()
    assert (batch_two / "SHA256SUMS").is_file()
    assert str(unique) in (batch_one / "CATALOG.csv").read_text(encoding="utf-8")
    assert str(regenerable) in (batch_two / "CATALOG.csv").read_text(encoding="utf-8")
    assert str(unique) not in (batch_two / "CATALOG.csv").read_text(encoding="utf-8")
    assert str(regenerable) not in (batch_one / "CATALOG.csv").read_text(encoding="utf-8")
    cloud_root = store / "AI-Agent-Archive/MSA"
    assert (cloud_root / plans[0]["batch_name"] / "CATALOG.csv").is_file()
    assert (cloud_root / plans[1]["batch_name"] / "CATALOG.csv").is_file()

    first_selection = output / "batches/batch-01.json"
    archive.upload_selection(
        first_selection,
        index_path=index_path,
        output_dir=output,
        rclone=str(rclone),
    )
    updated = archive.record_map(archive.load_index(index_path))[str(unique)]
    assert updated["verify_status"] == "PASS"
    assert updated["upload_status"] == "VERIFIED_EXISTING"
    assert len(list((cloud_root / plans[0]["batch_name"] / "files").glob("*.tar"))) == 1


def test_interrupted_upload_retries_and_requires_fresh_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_real_space_checks(monkeypatch)
    store = tmp_path / "remote"
    store.mkdir()
    monkeypatch.setenv("FAKE_RCLONE_STORE", str(store))
    monkeypatch.setenv("FAKE_RCLONE_FAIL_ONCE", "1")
    rclone = _fake_rclone(tmp_path)
    output = tmp_path / "scratch"
    output.mkdir()
    source = tmp_path / "source-root/unique-item"
    source.mkdir(parents=True)
    (source / "payload.txt").write_text("retry me\n", encoding="utf-8")
    records = [_make_record(source, "UNIQUE", archive.MIB + 10)]
    plans = archive.make_batch_plan(records, output)
    index_path = output / "index.json"
    archive.write_json(index_path, {"records": records, "exclusions": []})
    selection = output / "batches/batch-01.json"

    with pytest.raises(archive.ArchiveError, match=r"串流上傳失敗|串流上傳中止"):
        archive.upload_selection(
            selection,
            index_path=index_path,
            output_dir=output,
            rclone=str(rclone),
        )
    failed = archive.record_map(archive.load_index(index_path))[str(source)]
    assert failed["verify_status"] is None
    assert failed["upload_status"] == "UPLOAD_FAILED"

    archive.upload_selection(
        selection,
        index_path=index_path,
        output_dir=output,
        rclone=str(rclone),
    )
    archive.verify_selection(
        selection,
        index_path=index_path,
        rclone=str(rclone),
        tar="tar",
        output_dir=output,
    )
    complete = archive.record_map(archive.load_index(index_path))[str(source)]
    assert complete["verify_status"] == "PASS"
    assert complete["upload_status"] == "VERIFIED"
    remote_files = list((store / plans[0]["batch_name"] / "files").glob("*.tar"))
    assert len(remote_files) == 2  # the interrupted object is left untouched; retry uses a new key


def test_batch_failure_invalidates_previously_verified_items(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_real_space_checks(monkeypatch)
    output = tmp_path / "scratch"
    output.mkdir()
    first = tmp_path / "source-root/first"
    second = tmp_path / "source-root/second"
    for source in (first, second):
        source.mkdir(parents=True)
        (source / "payload.txt").write_text(source.name, encoding="utf-8")
    records = [
        _make_record(first, "UNIQUE", 2 * archive.MIB),
        _make_record(second, "UNIQUE", 2 * archive.MIB),
    ]
    archive.make_batch_plan(records, output)
    index_path = output / "index.json"
    archive.write_json(index_path, {"records": records, "exclusions": []})
    selection = output / "batches/batch-01.json"
    calls = 0

    def no_remote_listing(_rclone: str, _remote: str) -> set[str]:
        return set()

    def no_batch_folder(_rclone: str, _batch_name: str, *, exists_ok: bool) -> None:
        del exists_ok

    def fake_upload(
        source_path: Path,
        _destination: str,
        *,
        rclone: str,
        tar: str,
        progress: archive.Progress,
    ) -> tuple[str, int]:
        del rclone, tar, progress
        nonlocal calls
        calls += 1
        if source_path == second:
            raise archive.ArchiveError("synthetic second-item upload failure")
        return "a" * 64, 23

    def fake_verify(
        _remote_path: str,
        *,
        rclone: str,
        tar: str,
        progress: archive.Progress,
    ) -> tuple[str, int, int, int]:
        del rclone, tar, progress
        return "a" * 64, 23, 1, 2

    monkeypatch.setattr(archive, "_remote_list", no_remote_listing)
    monkeypatch.setattr(archive, "_ensure_batch_folder", no_batch_folder)
    monkeypatch.setattr(archive, "_stream_to_rclone", fake_upload)
    monkeypatch.setattr(archive, "_verify_stream", fake_verify)

    with pytest.raises(archive.ArchiveError, match="synthetic second-item upload failure"):
        archive.upload_selection(
            selection,
            index_path=index_path,
            output_dir=output,
        )
    saved = archive.record_map(archive.load_index(index_path))
    assert calls == 2
    assert saved[str(first)]["verify_status"] == "BATCH_FAILED"
    assert saved[str(first)]["upload_status"] == "BATCH_FAILED"
    assert saved[str(second)]["verify_status"] is None
    assert saved[str(second)]["upload_status"] == "UPLOAD_FAILED"


def test_source_change_blocks_upload_and_never_enters_delete_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_real_space_checks(monkeypatch)
    store = tmp_path / "remote"
    store.mkdir()
    monkeypatch.setenv("FAKE_RCLONE_STORE", str(store))
    rclone = _fake_rclone(tmp_path)
    output = tmp_path / "scratch"
    output.mkdir()
    source = tmp_path / "source-root/unique-item"
    source.mkdir(parents=True)
    payload = source / "payload.txt"
    payload.write_text("before\n", encoding="utf-8")
    records = [_make_record(source, "UNIQUE", archive.MIB + 10)]
    archive.make_batch_plan(records, output)
    index_path = output / "index.json"
    archive.write_json(index_path, {"records": records, "exclusions": []})
    selection = output / "batches/batch-01.json"
    payload.write_text("changed after classification\n", encoding="utf-8")

    with pytest.raises(archive.ArchiveError, match="source changed since classification"):
        archive.upload_selection(
            selection,
            index_path=index_path,
            output_dir=output,
            rclone=str(rclone),
        )
    changed = archive.record_map(archive.load_index(index_path))[str(source)]
    assert changed["upload_status"] == "BLOCKED_SOURCE_CHANGED"
    assert changed["verify_status"] is None

    (output / "batches/all-batches.json").write_text(
        '{"paths": ["' + str(source) + '"]}', encoding="utf-8"
    )
    generated = archive.delete_lists(
        ["UNIQUE", "REGENERABLE"],
        batch_path=output / "batches/all-batches.json",
        index_path=index_path,
        output_dir=output,
    )
    assert generated == [output / "delete-list-all.txt"]
    assert generated[0].read_text(encoding="utf-8") == ""


def test_delete_recheck_requires_fresh_evidence_and_blocks_new_references(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_real_space_checks(monkeypatch)
    repo = tmp_path / "project"
    root = repo / ".task-data"
    source = root / "20261101"
    source.mkdir(parents=True)
    payload = source / "payload.txt"
    payload.write_text("preserved content\n", encoding="utf-8")
    stale_ns = 1_700_000_000_000_000_000
    os.utime(payload, ns=(stale_ns, stale_ns))
    os.utime(source, ns=(stale_ns, stale_ns))

    tree_stats = archive.walk_tree(source, space_check=None)
    private_bytes = 2 * archive.MIB

    def fake_scan(path: Path, *, space_check: Any = None) -> dict[str, Any]:
        assert path == source
        return {
            "errors": 0,
            "items": [
                {
                    "path": str(path),
                    "kind": "directory",
                    "is_root": True,
                    "private_bytes": private_bytes,
                }
            ],
        }

    monkeypatch.setattr(archive, "scan_root", fake_scan)

    def no_worktrees(_repo: Path) -> list[Path]:
        return []

    def no_open_handles(_root: Path, _candidates: Sequence[Path], lsof: str = "lsof") -> set[str]:
        del lsof
        return set()

    def no_snapshot(_path: Path, _repo: Path) -> str | None:
        return None

    monkeypatch.setattr(archive, "_worktree_paths", no_worktrees)
    monkeypatch.setattr(archive, "_lsof_open_candidates", no_open_handles)
    monkeypatch.setattr(archive, "_snapshot_commit", no_snapshot)
    references: dict[str, list[str]] = {}

    def fake_references(
        records: Sequence[Mapping[str, Any]],
        *,
        repo: Path,
        launch_agents_dir: Path | None,
        replay_db: Path | None,
        excluded_scratch_roots: Sequence[Path] = (),
        now_ns: int | None = None,
    ) -> dict[str, list[str]]:
        del records, repo, launch_agents_dir, replay_db, excluded_scratch_roots, now_ns
        return references

    monkeypatch.setattr(
        archive,
        "collect_reference_matches",
        fake_references,
    )

    record = _make_record(source, "UNIQUE", private_bytes)
    record.update(
        {
            "root_path": str(root),
            "file_count": tree_stats.file_count,
            "tar_member_count": tree_stats.member_count,
            "latest_mtime_ns": tree_stats.latest_mtime_ns,
            "tree_signature": tree_stats.signature,
            "snapshot_commit": None,
            "rebuild_method": None,
            "verify_status": "PASS",
            "upload_status": "VERIFIED",
        }
    )
    output = tmp_path / "scratch"
    archive.make_batch_plan([record], output)
    selection = output / "batches/all-batches.json"
    index_path = output / "index.json"
    archive.write_json(
        index_path,
        {
            "root": str(root),
            "records": [record],
            "exclusions": [],
        },
    )
    protected_file = repo / "tools/protected_paths.txt"
    protected_file.parent.mkdir(parents=True)
    protected_file.write_text("", encoding="utf-8")

    first_list = archive.delete_lists(
        ["UNIQUE"], batch_path=selection, index_path=index_path, output_dir=output
    )
    assert first_list[0].read_text(encoding="utf-8") == ""

    report = archive.recheck_selection(
        selection,
        index_path=index_path,
        output_dir=output,
        repo=repo,
        protected_file=protected_file,
        launch_agents_dir=None,
        replay_db=tmp_path / "replay.sqlite3",
    )
    assert report["passed_count"] == 1
    ignored_source = tmp_path / "cleanup-candidates.txt"
    ordinary_source = tmp_path / "completed-task-report.md"
    references[str(source)] = [str(ignored_source)]
    updated_index = archive.load_index(index_path)
    updated_index["records"][0]["category"] = "REFERENCED_BY_IGNORED_SOURCE"
    updated_index["ignored_reference_sources"] = {str(ignored_source): [str(source)]}
    archive.write_json(index_path, updated_index)
    report = archive.recheck_selection(
        selection,
        index_path=index_path,
        output_dir=output,
        repo=repo,
        protected_file=protected_file,
        launch_agents_dir=None,
        replay_db=tmp_path / "replay.sqlite3",
        ignore_reference_sources=[ignored_source],
    )
    assert report["passed_count"] == 1
    assert report["ignored_reference_sources"] == {str(ignored_source): [str(source)]}
    allowed_list = archive.delete_lists(
        ["REFERENCED_BY_IGNORED_SOURCE"],
        batch_path=selection,
        index_path=index_path,
        output_dir=output,
    )
    assert allowed_list[0].read_text(encoding="utf-8") == f"{source}\n"

    references[str(source)] = [str(ignored_source), str(ordinary_source)]
    report = archive.recheck_selection(
        selection,
        index_path=index_path,
        output_dir=output,
        repo=repo,
        protected_file=protected_file,
        launch_agents_dir=None,
        replay_db=tmp_path / "replay.sqlite3",
        ignore_reference_sources=[ignored_source],
    )
    assert report["blocked_count"] == 1
    blocked_list = archive.delete_lists(
        ["REFERENCED_BY_IGNORED_SOURCE"],
        batch_path=selection,
        index_path=index_path,
        output_dir=output,
    )
    assert blocked_list[0].read_text(encoding="utf-8") == ""


def test_excluded_categories_never_enter_upload_or_delete_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_real_space_checks(monkeypatch)
    store = tmp_path / "remote"
    store.mkdir()
    monkeypatch.setenv("FAKE_RCLONE_STORE", str(store))
    rclone = _fake_rclone(tmp_path)
    output = tmp_path / "scratch"
    output.mkdir()
    categories = ["PROTECTED", "REFERENCED", "ACTIVE", "CLONE_ONLY", "REGENERABLE", "UNIQUE"]
    paths: list[str] = []
    records: list[dict[str, Any]] = []
    for number, category in enumerate(categories):
        source = tmp_path / f"source-{number}"
        source.mkdir()
        (source / "payload.txt").write_text(category, encoding="utf-8")
        record = _make_record(source, category, archive.MIB + 1)
        record.update(
            {
                "batch_id": "batch-01",
                "batch_name": "test-batch",
                "verify_status": "PASS",
                "upload_status": "VERIFIED",
                "recheck_status": "PASS",
            }
        )
        paths.append(str(source))
        records.append(record)
    records[4]["rebuild_method"] = "rerun the producing synthetic pytest fixture"
    index_path = output / "index.json"
    archive.write_json(
        index_path,
        {
            "records": records,
            "exclusions": [{"path": paths[0], "reason": "protected"}],
        },
    )
    selection = output / "all-selected.json"
    archive.write_json(
        selection,
        {"batch_id": "batch-01", "batch_name": "test-batch", "paths": paths},
    )

    with pytest.raises(archive.ArchiveError, match=r"不允許|forbidden"):
        archive.upload_selection(
            selection,
            index_path=index_path,
            output_dir=output,
            rclone=str(rclone),
        )

    deletion_lists = archive.delete_lists(
        ["UNIQUE", "REGENERABLE"],
        batch_path=selection,
        index_path=index_path,
        output_dir=output,
    )
    rows = deletion_lists[0].read_text(encoding="utf-8").splitlines()
    assert rows == sorted([paths[4], paths[5]])
    assert not set(rows).intersection(paths[:4])
    assert archive.read_json(output / "delete-list-all.json")["excluded_intersection_count"] == 0


def _report_args(index: Path, output: Path) -> list[str]:
    return [
        "reference-report",
        "--index",
        str(index),
        "--expected-index-sha256",
        hashlib.sha256(index.read_bytes()).hexdigest(),
        "--output",
        str(output),
    ]


def test_reference_report_uses_full_list_offline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scratch = str(archive.MAIN_CHECKOUT) + "/.task-data/_scratch/"
    summary = scratch + "gzip-net-plan-20261213/summary.csv"
    plan = scratch + "run-guard-20261215/P0_SPACE_RECLAIM_20261215/dated-taskdata-candidates.txt"
    other = "/elsewhere/summary.csv"
    alias = summary.replace("/summary.csv", "/./summary.csv")
    records = [
        {
            "path": "/b",
            "reference_sources": [summary, plan, summary, other, alias],
            "reason": "first three only",
        },
        {"path": "/a", "reference_sources": [plan, summary]},
    ]
    index = tmp_path / "index.json"
    output = tmp_path / "out.json"
    observed = "2026-12-15T20:28:21+08:00"
    archive.write_json(
        index,
        {
            "observed_at": observed,
            "records": records,
            "missing_reference_source_roots": ["/missing"],
        },
    )
    args = _report_args(index, output)

    def forbidden(*args: Any, **kwargs: Any) -> None:
        pytest.fail("offline report attempted a scan or external access")

    for name in ("collect_reference_matches", "scan_root", "walk_tree", "classify_roots"):
        monkeypatch.setattr(archive, name, forbidden)
    monkeypatch.setattr("subprocess.Popen", forbidden)
    monkeypatch.setattr("sqlite3.connect", forbidden)
    monkeypatch.setattr("socket.socket", forbidden)
    original_read = Path.read_bytes

    def guarded_read(self: Path) -> bytes:
        assert self in (index, output, tmp_path / "again.json")
        return original_read(self)

    monkeypatch.setattr(Path, "read_bytes", guarded_read)
    assert archive.main(args) == 0
    report = archive.read_json(output)
    assert report["observed_at"] == observed
    assert report["missing_reference_source_roots"] == ["/missing"]
    assert report["coverage"] == "UNKNOWN"
    assert report["disposition"] == "NO_RELEASE_AUTHORIZED"
    assert report["index_sha256"] == args[4]
    a, b = report["candidates"]
    assert a["path"] == "/a"
    assert a["classification"] == "PLANNING_ONLY"
    assert b["path"] == "/b"
    assert b["classification"] == "HAS_OTHER_REFERENCES"
    assert b["reference_sources"] == sorted({summary, plan, other, alias})
    assert b["reference_source_count"] == 4
    assert b["other_sources"] == sorted([other, alias])
    assert b["beyond_first_three"] == sorted([other, alias])
    again = tmp_path / "again.json"
    assert archive.main(_report_args(index, again)) == 0
    assert again.read_bytes() == output.read_bytes()


def test_reference_report_preserves_uncertainty(tmp_path: Path) -> None:
    index = tmp_path / "index.json"
    output = tmp_path / "out.json"
    records: list[dict[str, object]] = [
        {"path": "/d", "reference_sources": ["/one"]},
        {"path": "/a", "reference_sources": []},
        {"path": "/c", "reference_sources": [None, "/real", ""]},
        {"path": "/b"},
        {"path": "/e", "reference_sources": "/file"},
        {"path": "/d", "reference_sources": ["/two"]},
    ]
    archive.write_json(index, {"records": records})
    assert archive.main(_report_args(index, output)) == 0
    report = archive.read_json(output)
    assert report["coverage"] == "UNKNOWN"
    assert report["observed_at"] is None
    assert report["missing_reference_source_roots"] is None
    assert report["disposition"] == "NO_RELEASE_AUTHORIZED"
    candidates = report["candidates"]
    assert len(candidates) == 5
    assert all(item["classification"] == "UNKNOWN" for item in candidates)
    assert candidates[2]["other_sources"] == ["/real"]
    assert candidates[3]["record_count"] == 2
    assert candidates[3]["reference_sources"] == ["/one", "/two"]
    assert "DUPLICATE_CANDIDATE" in candidates[3]["uncertainties"]
    again = tmp_path / "again.json"
    archive.write_json(index, {"records": list(reversed(records))})
    assert archive.main(_report_args(index, again)) == 0
    assert archive.read_json(again)["candidates"] == candidates


@pytest.mark.parametrize(
    "data",
    [
        "[]",
        "{}",
        '{"records": {}}',
        '{"records": [false]}',
        '{"records": [{"path": 1}]}',
        '{"records": [{}]}',
    ],
)
def test_reference_report_invalid_identity_has_no_output(tmp_path: Path, data: str) -> None:
    index = tmp_path / "index.json"
    output = tmp_path / "out.json"
    archive.write_json(index, json.loads(data))
    assert archive.main(_report_args(index, output)) == 1
    assert not output.exists()


def test_reference_report_pin_and_exclusive_output(tmp_path: Path) -> None:
    index = tmp_path / "index.json"
    output = tmp_path / "out.json"
    archive.write_json(index, {"records": []})
    args = _report_args(index, output)
    archive.write_json(index, {"records": [], "missing_reference_source_roots": []})
    assert archive.main(args) == 1
    assert not output.exists()
    assert archive.main(_report_args(index, output)) == 0
    assert archive.read_json(output)["disposition"] == "NO_RELEASE_AUTHORIZED"
    output.write_text("keep", encoding="utf-8")
    assert archive.main(_report_args(index, output)) == 1
    assert output.read_text(encoding="utf-8") == "keep"


def test_reference_report_rejects_index_change_before_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    index = tmp_path / "index.json"
    output = tmp_path / "out.json"
    archive.write_json(index, {"records": [{"path": "/x", "reference_sources": ["/file"]}]})
    args = _report_args(index, output)
    versions = iter([index.read_bytes(), b'{"records": []}'])

    def read_version(self: Path) -> bytes:
        assert self == index
        return next(versions)

    monkeypatch.setattr(Path, "read_bytes", read_version)
    assert archive.main(args) == 1
    assert not output.exists()


def _impact_sha(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def _impact_candidate(
    candidate_label: str,
    *,
    planning: list[str],
    other: list[str],
    beyond: list[str] | None = None,
    classification: str | None = None,
    uncertainties: list[str] | None = None,
) -> dict[str, Any]:
    refs = sorted(set(planning) | set(other))
    unresolved = [] if uncertainties is None else sorted(uncertainties)
    return {
        "candidate_path_sha256": _impact_sha(candidate_label),
        "record_count": 1,
        "reference_source_count": len(refs),
        "reference_sources_sha256": refs,
        "planning_sources_sha256": sorted(set(planning)),
        "other_sources_sha256": sorted(set(other)),
        "beyond_first_three_sha256": sorted(set(beyond or [])),
        "classification": classification
        or ("UNKNOWN" if unresolved else "HAS_OTHER_REFERENCES" if other else "PLANNING_ONLY"),
        "uncertainties": unresolved,
    }


def _impact_report(
    candidates: list[dict[str, Any]], *, missing_roots: list[str] | None = None
) -> dict[str, Any]:
    roots = [] if missing_roots is None else sorted(missing_roots)
    return {
        "scope": "INDEX_ONLY",
        "output_mode": "HASH_PATHS",
        "observed_at": "2026-12-17T09:00:00+08:00",
        "missing_reference_source_roots_sha256": roots,
        "coverage": "NO_MISSING_ROOTS_REPORTED" if not roots else "UNKNOWN",
        "index_sha256": _impact_sha("index"),
        "candidate_count": len(candidates),
        "candidates": sorted(candidates, key=lambda item: item["candidate_path_sha256"]),
        "disposition": "NO_RELEASE_AUTHORIZED",
    }


def _impact_args(report_path: Path, output: Path) -> list[str]:
    return [
        "reference-impact",
        "--report",
        str(report_path),
        "--report-sha256",
        hashlib.sha256(report_path.read_bytes()).hexdigest(),
        "--output",
        str(output),
    ]


def test_reference_impact_reverses_roles_and_preserves_unknown_without_release(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    planning = _impact_sha("planning source")
    shared = _impact_sha("source shared across roles")
    other = _impact_sha("other source beyond preview")
    missing_root = _impact_sha("missing source root")
    report = _impact_report(
        [
            _impact_candidate(
                "candidate-a",
                planning=[planning],
                other=[shared, other],
                beyond=[other],
            ),
            _impact_candidate("candidate-b", planning=[shared], other=[]),
        ],
        missing_roots=[missing_root],
    )
    report["candidates"].reverse()
    report_path = tmp_path / "masked-report.json"
    output = tmp_path / "impact.json"
    archive.write_json(report_path, report)

    def forbidden(*args: Any, **kwargs: Any) -> None:
        pytest.fail("reference-impact attempted external access")

    for name in ("collect_reference_matches", "scan_root", "walk_tree", "classify_roots"):
        monkeypatch.setattr(archive, name, forbidden)
    monkeypatch.setattr("subprocess.Popen", forbidden)
    monkeypatch.setattr("sqlite3.connect", forbidden)
    monkeypatch.setattr("socket.socket", forbidden)

    assert archive.main(_impact_args(report_path, output)) == 0
    impact = archive.read_json(output)
    assert impact["status"] == "UNKNOWN_SCOPE"
    assert impact["coverage"] == "UNKNOWN"
    assert impact["disposition"] == "NO_RELEASE_AUTHORIZED"
    assert impact["counts"] == {
        "candidate_count": 2,
        "unique_source_count": 3,
        "reference_association_count": 4,
        "planning_association_count": 2,
        "other_association_count": 2,
        "beyond_first_three_association_count": 1,
        "missing_reference_source_root_count": 1,
        "unknown_candidate_count": 0,
        "uncertainty_counts": {},
    }
    sources = {item["source_sha256"]: item for item in impact["source_impacts"]}
    assert sources[shared]["candidate_count"] == 2
    assert sources[shared]["planning_candidate_count"] == 1
    assert sources[shared]["other_candidate_count"] == 1
    assert sources[other]["beyond_first_three_candidate_count"] == 1
    assert impact["missing_reference_source_roots_sha256"] == [missing_root]
    assert impact["disposition"] == "NO_RELEASE_AUTHORIZED"

    reconstructed: dict[str, dict[str, set[str]]] = {}
    for source in impact["source_impacts"]:
        for role, field in (
            ("planning", "planning_candidate_path_sha256"),
            ("other", "other_candidate_path_sha256"),
        ):
            for candidate_hash in source[field]:
                reconstructed.setdefault(candidate_hash, {"planning": set(), "other": set()})[
                    role
                ].add(source["source_sha256"])
    for candidate in impact["candidates"]:
        rebuilt = reconstructed[candidate["candidate_path_sha256"]]
        assert sorted(rebuilt["planning"]) == candidate["planning_sources_sha256"]
        assert sorted(rebuilt["other"]) == candidate["other_sources_sha256"]
    assert b"candidate-a" not in output.read_bytes()
    assert b"source shared across roles" not in output.read_bytes()

    again = tmp_path / "impact-again.json"
    assert archive.main(_impact_args(report_path, again)) == 0
    assert again.read_bytes() == output.read_bytes()


@pytest.mark.parametrize(
    "mutate",
    [
        "duplicate_candidate",
        "duplicate_source",
        "bad_partition",
        "bad_count",
        "raw_field",
        "bad_digest",
        "unknown_uncertainty",
    ],
)
def test_reference_impact_rejects_invalid_or_unmasked_reports(tmp_path: Path, mutate: str) -> None:
    planning = _impact_sha("planning")
    other = _impact_sha("other")
    candidate = _impact_candidate("candidate", planning=[planning], other=[other])
    report = _impact_report([candidate])
    if mutate == "duplicate_candidate":
        report["candidates"].append(json.loads(json.dumps(candidate)))
        report["candidate_count"] += 1
    elif mutate == "duplicate_source":
        report["candidates"][0]["reference_sources_sha256"].append(planning)
        report["candidates"][0]["reference_source_count"] += 1
    elif mutate == "bad_partition":
        report["candidates"][0]["planning_sources_sha256"] = []
    elif mutate == "bad_count":
        report["candidate_count"] += 1
    elif mutate == "raw_field":
        report["candidates"][0]["raw_path"] = "/private/should-not-appear"
    elif mutate == "bad_digest":
        report["candidates"][0]["candidate_path_sha256"] = "not-a-digest"
    else:
        report["candidates"][0]["uncertainties"] = ["/private/free-text"]
        report["candidates"][0]["classification"] = "UNKNOWN"
    report_path = tmp_path / "report.json"
    output = tmp_path / "impact.json"
    archive.write_json(report_path, report)
    assert archive.main(_impact_args(report_path, output)) == 1
    assert not output.exists()


def test_reference_impact_rejects_duplicate_json_keys_and_existing_output(tmp_path: Path) -> None:
    report_path = tmp_path / "report.json"
    output = tmp_path / "impact.json"
    report_path.write_text('{"scope":"INDEX_ONLY","scope":"HASH_PATHS"}', encoding="utf-8")
    assert archive.main(_impact_args(report_path, output)) == 1
    assert not output.exists()

    archive.write_json(report_path, _impact_report([]))
    output.write_text("retain", encoding="utf-8")
    assert archive.main(_impact_args(report_path, output)) == 1
    assert output.read_text(encoding="utf-8") == "retain"


def test_reference_impact_rejects_symlink_report_and_detects_midread_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report_path = tmp_path / "report.json"
    output = tmp_path / "impact.json"
    target = tmp_path / "target.json"
    archive.write_json(target, _impact_report([]))
    report_path.symlink_to(target)
    assert archive.main(_impact_args(report_path, output)) == 1
    assert not output.exists()

    report_path.unlink()
    archive.write_json(report_path, _impact_report([]))
    original_read = os.read
    changed = False

    def mutate_after_first_read(fd: int, size: int) -> bytes:
        nonlocal changed
        result = original_read(fd, size)
        if not changed:
            changed = True
            report_path.write_bytes(report_path.read_bytes() + b" ")
        return result

    monkeypatch.setattr(archive.os, "read", mutate_after_first_read)
    assert archive.main(_impact_args(report_path, output)) == 1
    assert not output.exists()


def _write_source_gap_impact(
    tmp_path: Path,
    report: dict[str, Any],
    *,
    name: str = "masked-impact.json",
) -> tuple[Path, str, dict[str, Any]]:
    impact = archive.build_reference_impact(report, _impact_sha("fixed report"))
    impact_path = tmp_path / name
    archive.write_json(impact_path, impact)
    return impact_path, hashlib.sha256(impact_path.read_bytes()).hexdigest(), impact


def _source_evidence_entry(
    source_path_sha256: str,
    impact: dict[str, Any],
    candidates: list[str],
    *,
    source_content_sha256: str | None = None,
    observed_at: str = "2026-12-17T10:00:00+08:00",
) -> dict[str, Any]:
    return {
        "source_path_sha256": source_path_sha256,
        "source_content_sha256": source_content_sha256 or _impact_sha("source content"),
        "impact_sha256": "pending-impact-sha",
        "observed_at": observed_at,
        "scope": impact["scope"],
        "index_sha256": impact["index_sha256"],
        "candidate_path_sha256": candidates,
    }


def _source_evidence_args(
    impact_path: Path,
    impact_sha256: str,
    output: Path,
    *,
    evidence_path: Path | None = None,
    evidence_sha256: str | None = None,
) -> list[str]:
    args = [
        "reference-evidence",
        "--impact",
        str(impact_path),
        "--impact-sha256",
        impact_sha256,
        "--output",
        str(output),
    ]
    if evidence_path is not None:
        args.extend(["--evidence", str(evidence_path)])
    if evidence_sha256 is not None:
        args.extend(["--evidence-sha256", evidence_sha256])
    return args


def test_reference_evidence_without_proof_reports_pending_shared_sources_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared_a = _impact_sha("shared source a")
    shared_b = _impact_sha("shared source b")
    missing_root = _impact_sha("missing root")
    report = _impact_report(
        [
            _impact_candidate("candidate a", planning=[], other=[shared_a, shared_b]),
            _impact_candidate("candidate b", planning=[], other=[shared_a, shared_b]),
        ],
        missing_roots=[missing_root],
    )
    report["candidates"].reverse()
    impact_path, impact_sha256, _ = _write_source_gap_impact(tmp_path, report)
    output = tmp_path / "source-gaps.json"

    def forbidden(*args: Any, **kwargs: Any) -> None:
        pytest.fail("reference-evidence attempted scanning or external access")

    for name in ("collect_reference_matches", "scan_root", "walk_tree", "classify_roots"):
        monkeypatch.setattr(archive, name, forbidden)
    monkeypatch.setattr("subprocess.Popen", forbidden)
    monkeypatch.setattr("sqlite3.connect", forbidden)
    monkeypatch.setattr("socket.socket", forbidden)

    assert archive.main(_source_evidence_args(impact_path, impact_sha256, output)) == 0
    result = archive.read_json(output)
    assert result["status"] == "UNKNOWN_SCOPE"
    assert result["evidence_status"] == "NOT_PROVIDED"
    assert result["coverage"] == "UNKNOWN"
    assert result["disposition"] == "NO_RELEASE_AUTHORIZED"
    assert result["missing_reference_source_roots_sha256"] == [missing_root]
    assert result["counts"]["candidate_count"] == 2
    assert result["counts"]["reference_association_count"] == 4
    assert result["counts"]["shared_source_count"] == 2
    assert result["counts"]["shared_nonplanning_source_count"] == 2
    assert result["counts"]["pending_shared_source_count"] == 2
    assert result["counts"]["matched_shared_source_candidate_association_count"] == 0
    assert {item["source_path_sha256"] for item in result["common_source_gaps"]} == {
        shared_a,
        shared_b,
    }
    assert all(
        item["evidence_status"] == "PENDING_EVIDENCE" for item in result["common_source_gaps"]
    )
    payload = output.read_bytes()
    for private_label in (b"candidate a", b"candidate b", b"shared source a", b"shared source b"):
        assert private_label not in payload
    assert all(
        item["candidate_path_sha256"]
        == sorted([_impact_sha("candidate a"), _impact_sha("candidate b")])
        for item in result["common_source_gaps"]
    )


def test_reference_evidence_matches_source_ids_and_keeps_partial_gaps_and_hash_roles(
    tmp_path: Path,
) -> None:
    source_a = _impact_sha("source a")
    source_b = _impact_sha("source b")
    candidate_a = _impact_sha("candidate a")
    candidate_b = _impact_sha("candidate b")
    report = _impact_report(
        [
            _impact_candidate("candidate a", planning=[], other=[source_a, source_b]),
            _impact_candidate("candidate b", planning=[], other=[source_a, source_b]),
        ]
    )
    impact_path, impact_sha256, impact = _write_source_gap_impact(tmp_path, report)
    entries = [
        _source_evidence_entry(
            source_a,
            impact,
            [candidate_a, candidate_b],
            source_content_sha256=source_b,
        ),
        _source_evidence_entry(source_b, impact, [candidate_a]),
    ]
    for entry in entries:
        entry["impact_sha256"] = impact_sha256
    evidence_path = tmp_path / "independent-evidence.json"
    archive.write_json(evidence_path, {"schema_version": 1, "entries": list(reversed(entries))})
    evidence_sha256 = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
    output = tmp_path / "source-gaps.json"

    assert (
        archive.main(
            _source_evidence_args(
                impact_path,
                impact_sha256,
                output,
                evidence_path=evidence_path,
                evidence_sha256=evidence_sha256,
            )
        )
        == 0
    )
    result = archive.read_json(output)
    gaps = {item["source_path_sha256"]: item for item in result["common_source_gaps"]}
    assert result["evidence_status"] == "PENDING"
    assert result["disposition"] == "NO_RELEASE_AUTHORIZED"
    assert gaps[source_a]["evidence_status"] == "EVIDENCE_ALIGNED"
    assert gaps[source_a]["missing_candidate_path_sha256"] == []
    assert gaps[source_b]["evidence_status"] == "PARTIAL_EVIDENCE"
    assert gaps[source_b]["missing_candidate_path_sha256"] == [candidate_b]
    assert result["counts"]["matched_shared_source_candidate_association_count"] == 3
    assert result["counts"]["covered_candidate_count"] == 2
    evidence_by_path = {item["source_path_sha256"]: item for item in result["evidence_entries"]}
    assert evidence_by_path[source_a]["source_content_sha256"] == source_b
    assert evidence_by_path[source_a]["source_path_sha256"] == source_a
    assert evidence_by_path[source_a]["candidate_path_sha256"] == [candidate_a, candidate_b]
    assert (
        result["hash_semantics"]["source_content_sha256"]
        != result["hash_semantics"]["source_path_sha256"]
    )


@pytest.mark.parametrize(
    "mutation",
    [
        "bad_scope",
        "missing_timezone",
        "stale",
        "different_impact",
        "different_index",
        "unknown_source",
        "candidate_conflict",
        "duplicate_candidate",
        "duplicate_source",
        "bad_content_hash",
    ],
)
@pytest.mark.parametrize("coverage_args", [[], ["--candidate-coverage"]])
def test_reference_evidence_rejects_conflicting_or_stale_rows(
    tmp_path: Path, mutation: str, coverage_args: list[str]
) -> None:
    source = _impact_sha("source")
    report = _impact_report(
        [
            _impact_candidate("candidate a", planning=[], other=[source]),
            _impact_candidate("candidate b", planning=[], other=[source]),
        ]
    )
    impact_path, impact_sha256, impact = _write_source_gap_impact(tmp_path, report)
    candidates = sorted(item["candidate_path_sha256"] for item in impact["candidates"])
    entry = _source_evidence_entry(source, impact, candidates)
    entry["impact_sha256"] = impact_sha256
    entries = [entry]
    if mutation == "bad_scope":
        entry["scope"] = "FILE_SYSTEM"
    elif mutation == "missing_timezone":
        entry["observed_at"] = "2026-12-17T10:00:00"
    elif mutation == "stale":
        entry["observed_at"] = "2026-12-17T08:59:59+08:00"
    elif mutation == "different_impact":
        entry["impact_sha256"] = _impact_sha("different impact")
    elif mutation == "different_index":
        entry["index_sha256"] = _impact_sha("different index")
    elif mutation == "unknown_source":
        entry["source_path_sha256"] = _impact_sha("unknown source")
    elif mutation == "candidate_conflict":
        entry["candidate_path_sha256"] = sorted([*candidates, _impact_sha("outside")])
    elif mutation == "duplicate_candidate":
        entry["candidate_path_sha256"] = [candidates[0], candidates[0]]
    elif mutation == "duplicate_source":
        pass
    else:
        entry["source_content_sha256"] = "not-a-digest"
    if mutation == "duplicate_source":
        entries = [entry]
        duplicate = dict(entry)
        entries.append(duplicate)
    evidence_path = tmp_path / "evidence.json"
    archive.write_json(evidence_path, {"schema_version": 1, "entries": entries})
    evidence_sha256 = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
    output = tmp_path / "source-gaps.json"
    assert (
        archive.main(
            _source_evidence_args(
                impact_path,
                impact_sha256,
                output,
                evidence_path=evidence_path,
                evidence_sha256=evidence_sha256,
            )
            + coverage_args
        )
        == 1
    )
    assert not output.exists()


def test_reference_evidence_rejects_bad_hashes_duplicate_keys_and_existing_output(
    tmp_path: Path,
) -> None:
    source = _impact_sha("source")
    report = _impact_report(
        [
            _impact_candidate("candidate a", planning=[], other=[source]),
            _impact_candidate("candidate b", planning=[], other=[source]),
        ]
    )
    impact_path, impact_sha256, impact = _write_source_gap_impact(tmp_path, report)
    candidate_hashes = [item["candidate_path_sha256"] for item in impact["candidates"]]
    entry = _source_evidence_entry(source, impact, candidate_hashes)
    entry["impact_sha256"] = impact_sha256
    evidence_path = tmp_path / "evidence.json"
    archive.write_json(evidence_path, {"schema_version": 1, "entries": [entry]})
    evidence_sha256 = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
    output = tmp_path / "source-gaps.json"

    assert (
        archive.main(
            _source_evidence_args(
                impact_path,
                _impact_sha("wrong impact bytes"),
                output,
            )
        )
        == 1
    )
    assert (
        archive.main(
            _source_evidence_args(
                impact_path,
                impact_sha256,
                output,
                evidence_path=evidence_path,
                evidence_sha256=_impact_sha("wrong evidence bytes"),
            )
        )
        == 1
    )
    evidence_path.write_text('{"schema_version":1,"entries":[],"entries":[]}', encoding="utf-8")
    duplicate_evidence_sha256 = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
    assert (
        archive.main(
            _source_evidence_args(
                impact_path,
                impact_sha256,
                output,
                evidence_path=evidence_path,
                evidence_sha256=duplicate_evidence_sha256,
            )
        )
        == 1
    )

    archive.write_json(evidence_path, {"schema_version": 1, "entries": [entry]})
    evidence_sha256 = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
    output.write_text("retain", encoding="utf-8")
    assert (
        archive.main(
            _source_evidence_args(
                impact_path,
                impact_sha256,
                output,
                evidence_path=evidence_path,
                evidence_sha256=evidence_sha256,
            )
        )
        == 1
    )
    assert output.read_text(encoding="utf-8") == "retain"


def test_reference_evidence_rejects_symlink_inputs_and_accepts_reordered_evidence(
    tmp_path: Path,
) -> None:
    source_a = _impact_sha("source a")
    source_b = _impact_sha("source b")
    report = _impact_report(
        [
            _impact_candidate("candidate a", planning=[], other=[source_a, source_b]),
            _impact_candidate("candidate b", planning=[], other=[source_a, source_b]),
        ]
    )
    impact_path, impact_sha256, impact = _write_source_gap_impact(tmp_path, report)
    candidates = [item["candidate_path_sha256"] for item in impact["candidates"]]
    entries: list[dict[str, Any]] = []
    for source_id in (source_a, source_b):
        entry = _source_evidence_entry(source_id, impact, list(reversed(candidates)))
        entry["impact_sha256"] = impact_sha256
        entries.append(entry)
    evidence_path = tmp_path / "evidence.json"
    archive.write_json(evidence_path, {"schema_version": 1, "entries": list(reversed(entries))})
    evidence_sha256 = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
    output = tmp_path / "source-gaps.json"

    assert (
        archive.main(
            _source_evidence_args(
                impact_path,
                impact_sha256,
                output,
                evidence_path=evidence_path,
                evidence_sha256=evidence_sha256,
            )
        )
        == 0
    )
    result = archive.read_json(output)
    assert [item["source_path_sha256"] for item in result["evidence_entries"]] == sorted(
        [source_a, source_b]
    )
    assert all(
        item["candidate_path_sha256"] == sorted(candidates) for item in result["evidence_entries"]
    )

    link_impact = tmp_path / "impact-link.json"
    link_impact.symlink_to(impact_path)
    link_output = tmp_path / "link-output.json"
    assert archive.main(_source_evidence_args(link_impact, impact_sha256, link_output)) == 1
    assert not link_output.exists()

    link_evidence = tmp_path / "evidence-link.json"
    link_evidence.symlink_to(evidence_path)
    link_output_evidence = tmp_path / "link-output-evidence.json"
    assert (
        archive.main(
            _source_evidence_args(
                impact_path,
                impact_sha256,
                link_output_evidence,
                evidence_path=link_evidence,
                evidence_sha256=evidence_sha256,
            )
        )
        == 1
    )
    assert not link_output_evidence.exists()

    output_target = tmp_path / "existing-output.json"
    output_target.write_text("retain", encoding="utf-8")
    output_link = tmp_path / "output-link.json"
    output_link.symlink_to(output_target)
    assert archive.main(_source_evidence_args(impact_path, impact_sha256, output_link)) == 1
    assert output_target.read_text(encoding="utf-8") == "retain"


def test_reference_source_requests_prioritize_marginal_nonplanning_coverage_and_stay_masked(
    tmp_path: Path,
) -> None:
    source_a = _impact_sha("shared source a")
    source_b = _impact_sha("shared source b")
    source_planning = _impact_sha("planning source")
    source_other = _impact_sha("other source")
    candidate_names = [f"candidate {index}" for index in range(5)]
    report = _impact_report(
        [
            _impact_candidate(
                name,
                planning=[source_planning] if index >= 3 else [],
                other=[
                    *([source_a, source_b] if index < 3 else []),
                    *([source_other] if index >= 3 else []),
                ],
            )
            for index, name in enumerate(candidate_names)
        ],
        missing_roots=[_impact_sha("missing root")],
    )
    impact_path, impact_sha256, _ = _write_source_gap_impact(tmp_path, report)
    source_gaps = archive.build_reference_source_gaps(archive.read_json(impact_path), impact_sha256)
    requests = archive.build_reference_source_requests(source_gaps)

    ordered = requests["requests"]
    assert ordered[0]["source_path_sha256"] == min(source_a, source_b)
    assert ordered[0]["incremental_nonplanning_candidate_count"] == 3
    assert ordered[0]["incremental_candidate_count"] == 3
    assert ordered[0]["cumulative_unique_candidate_count"] == 3
    assert ordered[0]["remaining_candidate_association_count"] == 3
    assert ordered[1]["source_path_sha256"] == source_other
    assert ordered[1]["incremental_nonplanning_candidate_count"] == 2
    assert ordered[1]["cumulative_unique_candidate_count"] == 5
    assert ordered[2]["source_path_sha256"] == max(source_a, source_b)
    assert ordered[2]["incremental_candidate_count"] == 0
    assert ordered[2]["remaining_candidate_association_count"] == 3
    assert ordered[3]["source_path_sha256"] == source_planning
    assert ordered[3]["incremental_candidate_count"] == 0
    assert ordered[3]["remaining_candidate_association_count"] == 2
    assert requests["counts"]["incremental_candidate_count"] == 5
    assert requests["disposition"] == "NO_RELEASE_AUTHORIZED"
    assert requests["status"] == "UNKNOWN_SCOPE"
    payload = json.dumps(requests, ensure_ascii=False)
    assert all(name not in payload for name in [*candidate_names, "shared source a"])


def test_reference_source_requests_are_stable_and_preserve_per_source_responsibility() -> None:
    source_a = _impact_sha("shared source a")
    source_b = _impact_sha("shared source b")
    candidates = [f"candidate {index}" for index in range(32)]

    def build(names: list[str]) -> dict[str, Any]:
        report = _impact_report(
            [_impact_candidate(name, planning=[], other=[source_a, source_b]) for name in names]
        )
        impact = archive.build_reference_impact(report, _impact_sha("fixed report"))
        gaps = archive.build_reference_source_gaps(impact, "0" * 64)
        return archive.build_reference_source_requests(gaps)

    forward = build(candidates)
    reversed_result = build(list(reversed(candidates)))
    assert forward == reversed_result
    rows = forward["requests"]
    assert len(rows) == 2
    assert [row["source_path_sha256"] for row in rows] == sorted([source_a, source_b])
    assert [row["incremental_candidate_count"] for row in rows] == [32, 0]
    assert [row["cumulative_unique_candidate_count"] for row in rows] == [32, 32]
    assert [row["remaining_candidate_association_count"] for row in rows] == [32, 32]
    assert forward["counts"]["remaining_candidate_association_count"] == 64


def test_reference_source_requests_only_queue_partial_missing_hashes_and_reject_duplicates(
    tmp_path: Path,
) -> None:
    source_a = _impact_sha("source a")
    source_b = _impact_sha("source b")
    candidate_a = _impact_sha("candidate a")
    candidate_b = _impact_sha("candidate b")
    report = _impact_report(
        [
            _impact_candidate("candidate a", planning=[], other=[source_a, source_b]),
            _impact_candidate("candidate b", planning=[], other=[source_a, source_b]),
        ]
    )
    impact_path, impact_sha256, impact = _write_source_gap_impact(tmp_path, report)
    entries = [
        _source_evidence_entry(source_a, impact, [candidate_a, candidate_b]),
        _source_evidence_entry(source_b, impact, [candidate_a]),
    ]
    for entry in entries:
        entry["impact_sha256"] = impact_sha256
    gaps = archive.build_reference_source_gaps(
        archive.read_json(impact_path),
        impact_sha256,
        evidence={"schema_version": 1, "entries": entries},
        evidence_sha256=_impact_sha("fixed evidence"),
    )
    requests = archive.build_reference_source_requests(gaps)
    assert [row["source_path_sha256"] for row in requests["requests"]] == [source_b]
    assert requests["requests"][0]["missing_candidate_path_sha256"] == [candidate_b]
    assert requests["counts"]["incremental_candidate_count"] == 1

    malformed = json.loads(json.dumps(gaps))
    next(
        gap
        for gap in malformed["common_source_gaps"]
        if gap["evidence_status"] != "EVIDENCE_ALIGNED"
    )["missing_candidate_path_sha256"].append(candidate_b)
    with pytest.raises(archive.ArchiveError, match="duplicates"):
        archive.build_reference_source_requests(malformed)


def test_reference_source_requests_cli_writes_two_exclusive_outputs_and_reads_impact_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _impact_sha("shared source")
    report = _impact_report(
        [
            _impact_candidate("candidate a", planning=[], other=[source]),
            _impact_candidate("candidate b", planning=[], other=[source]),
        ],
        missing_roots=[_impact_sha("missing root")],
    )
    impact_path, impact_sha256, _ = _write_source_gap_impact(tmp_path, report)
    gaps_path = tmp_path / "source-gaps.json"
    requests_path = tmp_path / "source-requests.json"
    original_open = os.open
    input_reads = 0

    def count_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        nonlocal input_reads
        if os.fspath(path) == os.fspath(impact_path):
            input_reads += 1
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(archive.os, "open", count_open)
    args = _source_evidence_args(impact_path, impact_sha256, gaps_path)
    args.extend(["--requests-output", str(requests_path)])
    assert archive.main(args) == 0
    assert input_reads == 1
    gap_result = archive.read_json(gaps_path)
    queue_result = archive.read_json(requests_path)
    assert gap_result["status"] == queue_result["status"] == "UNKNOWN_SCOPE"
    assert gap_result["disposition"] == queue_result["disposition"] == "NO_RELEASE_AUTHORIZED"
    assert gap_result["counts"]["candidate_count"] == 2
    assert gap_result["counts"]["reference_association_count"] == 2
    assert gap_result["counts"]["shared_source_count"] == 1
    assert gap_result["counts"]["covered_candidate_count"] == 0
    assert queue_result["requests"][0]["remaining_candidate_association_count"] == 2
    combined = gaps_path.read_text(encoding="utf-8") + requests_path.read_text(encoding="utf-8")
    assert "candidate a" not in combined and "shared source" not in combined
    assert str(tmp_path) not in combined


def test_reference_source_requests_reject_wrong_sha_and_existing_second_output(
    tmp_path: Path,
) -> None:
    report = _impact_report([_impact_candidate("candidate a", planning=[], other=[])])
    impact_path, impact_sha256, _ = _write_source_gap_impact(tmp_path, report)
    gaps_path = tmp_path / "source-gaps.json"
    requests_path = tmp_path / "source-requests.json"
    args = _source_evidence_args(impact_path, "0" * 64, gaps_path)
    args.extend(["--requests-output", str(requests_path)])
    assert archive.main(args) == 1
    assert not gaps_path.exists() and not requests_path.exists()

    args = _source_evidence_args(impact_path, impact_sha256, gaps_path)
    args.extend(["--requests-output", str(requests_path)])
    requests_path.write_text("retain", encoding="utf-8")
    assert archive.main(args) == 1
    assert not gaps_path.exists()
    assert requests_path.read_text(encoding="utf-8") == "retain"

    empty_impact = archive.build_reference_impact(_impact_report([]), _impact_sha("empty"))
    empty_gaps = archive.build_reference_source_gaps(empty_impact, "0" * 64)
    assert archive.build_reference_source_requests(empty_gaps)["requests"] == []


def _complete_source_requests_args(
    impact_path: Path,
    impact_sha256: str,
    coverage_path: Path,
    coverage_sha256: str,
    output: Path,
) -> list[str]:
    return [
        "reference-evidence",
        "--impact",
        str(impact_path),
        "--impact-sha256",
        impact_sha256,
        "--candidate-coverage-input",
        str(coverage_path),
        "--candidate-coverage-sha256",
        coverage_sha256,
        "--complete-source-requests",
        "--output",
        str(output),
    ]


def test_complete_source_requests_cover_each_missing_pair_once_and_order_stably() -> None:
    source_a, source_b, source_c, source_d = [
        _impact_sha(name) for name in ("source a", "source b", "source c", "source d")
    ]
    candidate_a, candidate_b, candidate_c = [
        _impact_sha(name) for name in ("candidate a", "candidate b", "candidate c")
    ]
    impact = archive.build_reference_impact(
        _impact_report(
            [
                _impact_candidate("candidate a", planning=[], other=[source_a, source_c]),
                _impact_candidate("candidate b", planning=[], other=[source_a, source_b]),
                _impact_candidate("candidate c", planning=[], other=[source_d]),
            ],
            missing_roots=[_impact_sha("missing root")],
        ),
        _impact_sha("fixed report"),
    )
    coverage = archive.build_reference_source_gaps(
        impact, _impact_sha("fixed impact"), candidate_coverage=True
    )
    request_plan = archive.build_complete_reference_source_requests(coverage)

    expected_pairs = {
        (candidate_a, source_a),
        (candidate_a, source_c),
        (candidate_b, source_a),
        (candidate_b, source_b),
        (candidate_c, source_d),
    }
    actual_pairs: list[tuple[str, str]] = []
    for row in request_plan["requests"]:
        actual_pairs.extend(
            (candidate_id, row["source_path_sha256"])
            for candidate_id in row["missing_candidate_path_sha256"]
        )
    assert len(actual_pairs) == len(set(actual_pairs))
    assert set(actual_pairs) == expected_pairs
    assert request_plan["counts"]["singleton_source_count"] == 3
    assert request_plan["counts"]["unique_missing_source_count"] == 4
    request_sources = [row["source_path_sha256"] for row in request_plan["requests"]]
    assert len(request_sources) == len(set(request_sources))
    assert request_plan["requests"][0]["source_path_sha256"] == source_a
    tied_sources = sorted([source_b, source_c])
    assert [row["source_path_sha256"] for row in request_plan["requests"]] == [
        source_a,
        source_d,
        *tied_sources,
    ]
    assert request_plan["requests"][0]["newly_supplemented_candidate_count"] == 2
    assert request_plan["requests"][0]["cumulative_supplemented_candidate_count"] == 2
    assert request_plan["requests"][0]["assumed_newly_completed_candidate_count"] == 0
    assert request_plan["requests"][0]["assumed_cumulative_completed_candidate_count"] == 0
    assert request_plan["requests"][0]["remaining_source_candidate_count"] == 3
    assert request_plan["requests"][1]["assumed_newly_completed_candidate_count"] == 1
    assert request_plan["requests"][1]["assumed_cumulative_completed_candidate_count"] == 1
    assert request_plan["requests"][-1]["remaining_missing_association_count"] == 0
    assert request_plan["counts"]["remaining_candidate_count"] == 0
    assert request_plan["counts"]["originally_complete_candidate_count"] == 0
    assert request_plan["counts"]["originally_partial_candidate_count"] == 0
    assert request_plan["counts"]["originally_no_evidence_candidate_count"] == 3
    assert request_plan["counts"]["no_listed_source_candidate_count"] == 0
    assert request_plan["counts"]["assumed_newly_completed_candidate_count"] == 3
    assert request_plan["counts"]["assumed_total_completed_candidate_count"] == 3
    assert request_plan["counts"]["remaining_source_candidate_count"] == 0
    assert request_plan["disposition"] == "NO_RELEASE_AUTHORIZED"
    assert "規劃值" in request_plan["planning_assumption"]
    assert "全域最優" in request_plan["planning_assumption"]

    perturbed_coverage = json.loads(json.dumps(coverage))
    perturbed_coverage["candidates"].reverse()
    for row in perturbed_coverage["candidates"]:
        row["matched_source_path_sha256"].reverse()
        row["missing_source_path_sha256"].reverse()
    assert archive.build_complete_reference_source_requests(perturbed_coverage) == request_plan


def test_complete_source_requests_do_not_relist_partial_evidence() -> None:
    source_a, source_b = [_impact_sha(name) for name in ("source a", "source b")]
    candidate_a, candidate_b = [_impact_sha(name) for name in ("candidate a", "candidate b")]
    impact = archive.build_reference_impact(
        _impact_report(
            [
                _impact_candidate("candidate a", planning=[], other=[source_a, source_b]),
                _impact_candidate("candidate b", planning=[], other=[source_a, source_b]),
            ]
        ),
        _impact_sha("fixed report"),
    )
    impact_sha256 = _impact_sha("fixed impact")
    entries = [
        _source_evidence_entry(source_a, impact, [candidate_a, candidate_b]),
        _source_evidence_entry(source_b, impact, [candidate_a]),
    ]
    for entry in entries:
        entry["impact_sha256"] = impact_sha256
    coverage = archive.build_reference_source_gaps(
        impact,
        impact_sha256,
        evidence={"schema_version": 1, "entries": entries},
        evidence_sha256=_impact_sha("fixed evidence"),
        candidate_coverage=True,
    )

    request_plan = archive.build_complete_reference_source_requests(coverage)
    assert [row["source_path_sha256"] for row in request_plan["requests"]] == [source_b]
    assert request_plan["requests"][0]["missing_candidate_path_sha256"] == [candidate_b]
    assert request_plan["counts"]["missing_association_count"] == 1
    assert request_plan["counts"]["matched_association_count"] == 3
    assert request_plan["counts"]["originally_complete_candidate_count"] == 1
    assert request_plan["counts"]["originally_partial_candidate_count"] == 1
    assert request_plan["counts"]["originally_no_evidence_candidate_count"] == 0
    assert request_plan["requests"][0]["assumed_newly_completed_candidate_count"] == 1
    assert request_plan["requests"][0]["assumed_cumulative_completed_candidate_count"] == 1
    assert request_plan["requests"][0]["remaining_source_candidate_count"] == 0
    assert request_plan["counts"]["assumed_total_completed_candidate_count"] == 2


def test_complete_source_requests_keep_no_source_candidate_unresolved() -> None:
    impact = archive.build_reference_impact(
        _impact_report(
            [_impact_candidate("no source candidate", planning=[], other=[])],
            missing_roots=[_impact_sha("missing root")],
        ),
        _impact_sha("fixed report"),
    )
    coverage = archive.build_reference_source_gaps(
        impact, _impact_sha("fixed impact"), candidate_coverage=True
    )

    request_plan = archive.build_complete_reference_source_requests(coverage)
    assert request_plan["requests"] == []
    assert request_plan["counts"]["unrequestable_no_source_candidate_count"] == 1
    assert request_plan["counts"]["remaining_candidate_count"] == 1
    assert request_plan["counts"]["planned_supplemented_candidate_count"] == 0
    assert request_plan["counts"]["originally_complete_candidate_count"] == 0
    assert request_plan["counts"]["originally_partial_candidate_count"] == 0
    assert request_plan["counts"]["originally_no_evidence_candidate_count"] == 0
    assert request_plan["counts"]["no_listed_source_candidate_count"] == 1
    assert request_plan["counts"]["assumed_newly_completed_candidate_count"] == 0
    assert request_plan["counts"]["remaining_source_candidate_count"] == 0
    assert request_plan["unrequestable_no_source_candidate_path_sha256"] == [
        _impact_sha("no source candidate")
    ]
    assert request_plan["disposition"] == "NO_RELEASE_AUTHORIZED"


@pytest.mark.parametrize("mutation", ["duplicate_candidate", "duplicate_source", "bad_count"])
def test_complete_source_requests_reject_duplicate_keys_and_bad_counts(mutation: str) -> None:
    source = _impact_sha("source")
    coverage = archive.build_reference_source_gaps(
        archive.build_reference_impact(
            _impact_report([_impact_candidate("candidate", planning=[], other=[source])]),
            _impact_sha("fixed report"),
        ),
        _impact_sha("fixed impact"),
        candidate_coverage=True,
    )
    malformed = json.loads(json.dumps(coverage))
    if mutation == "duplicate_candidate":
        malformed["candidates"].append(json.loads(json.dumps(malformed["candidates"][0])))
        malformed["counts"]["candidate_count"] += 1
        malformed["counts"]["expected"] += 1
        malformed["counts"]["missing"] += 1
        malformed["counts"]["unique_source_count"] += 1
        malformed["counts"]["singleton_source_count"] += 1
    elif mutation == "duplicate_source":
        malformed["candidates"][0]["missing_source_path_sha256"].append(source)
        malformed["candidates"][0]["missing"] += 1
        malformed["candidates"][0]["expected"] += 1
        malformed["counts"]["expected"] += 1
        malformed["counts"]["missing"] += 1
    else:
        malformed["counts"]["missing"] += 1
    with pytest.raises(archive.ArchiveError):
        archive.build_complete_reference_source_requests(malformed)


def test_complete_source_requests_cli_verifies_pinned_inputs_and_independent_pairs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_ids = [_impact_sha(f"source {index}") for index in range(4)]
    candidate_names = [f"candidate {index}" for index in range(5)]
    report = _impact_report(
        [
            _impact_candidate(
                name,
                planning=[],
                other=[source_ids[index % len(source_ids)] for index in range(index % 3 + 1)],
            )
            for index, name in enumerate(candidate_names)
        ],
        missing_roots=[_impact_sha("missing root")],
    )
    impact_path, impact_sha256, impact = _write_source_gap_impact(tmp_path, report)
    coverage = archive.build_reference_source_gaps(
        archive.read_json(impact_path), impact_sha256, candidate_coverage=True
    )
    coverage_path = tmp_path / "candidate-coverage.json"
    archive.write_json(coverage_path, coverage)
    coverage_sha256 = hashlib.sha256(coverage_path.read_bytes()).hexdigest()
    output = tmp_path / "requests.json"

    def forbidden(*args: Any, **kwargs: Any) -> None:
        pytest.fail("complete source request mode attempted external access")

    for name in ("collect_reference_matches", "scan_root", "walk_tree", "classify_roots"):
        monkeypatch.setattr(archive, name, forbidden)
    monkeypatch.setattr("subprocess.Popen", forbidden)
    monkeypatch.setattr("sqlite3.connect", forbidden)
    monkeypatch.setattr("socket.socket", forbidden)

    args = _complete_source_requests_args(
        impact_path, impact_sha256, coverage_path, coverage_sha256, output
    )
    assert archive.main(args) == 0
    request_plan = archive.read_json(output)
    expected_pairs = {
        (row["candidate_path_sha256"], source_id)
        for row in coverage["candidates"]
        for source_id in row["missing_source_path_sha256"]
    }
    actual_pairs = [
        (candidate_id, row["source_path_sha256"])
        for row in request_plan["requests"]
        for candidate_id in row["missing_candidate_path_sha256"]
    ]
    assert len(actual_pairs) == len(set(actual_pairs))
    assert set(actual_pairs) == expected_pairs
    assert request_plan["candidate_coverage_sha256"] == coverage_sha256
    assert request_plan["counts"]["missing_association_count"] == coverage["counts"]["missing"]
    assert (
        request_plan["missing_reference_source_roots_sha256"]
        == impact["missing_reference_source_roots_sha256"]
    )
    payload = output.read_text(encoding="utf-8")
    assert all(name not in payload for name in candidate_names)
    assert "NO_RELEASE_AUTHORIZED" in payload


def test_complete_source_requests_cli_rejects_bad_hash_unknown_source_duplicate_key_and_overwrite(
    tmp_path: Path,
) -> None:
    source = _impact_sha("source")
    impact_path, impact_sha256, impact = _write_source_gap_impact(
        tmp_path,
        _impact_report([_impact_candidate("candidate", planning=[], other=[source])]),
    )
    coverage = archive.build_reference_source_gaps(impact, impact_sha256, candidate_coverage=True)
    coverage_path = tmp_path / "candidate-coverage.json"
    archive.write_json(coverage_path, coverage)
    coverage_sha256 = hashlib.sha256(coverage_path.read_bytes()).hexdigest()
    output = tmp_path / "requests.json"

    assert (
        archive.main(
            _complete_source_requests_args(
                impact_path, "0" * 64, coverage_path, coverage_sha256, output
            )
        )
        == 1
    )
    assert (
        archive.main(
            _complete_source_requests_args(
                impact_path, impact_sha256, coverage_path, "0" * 64, output
            )
        )
        == 1
    )
    assert not output.exists()

    changed_coverage = json.loads(json.dumps(coverage))
    changed_coverage["candidates"][0]["missing_source_path_sha256"] = [_impact_sha("unknown")]
    changed_coverage["candidates"][0]["missing"] = 1
    changed_coverage_path = tmp_path / "unknown-source-coverage.json"
    archive.write_json(changed_coverage_path, changed_coverage)
    changed_coverage_sha256 = hashlib.sha256(changed_coverage_path.read_bytes()).hexdigest()
    assert (
        archive.main(
            _complete_source_requests_args(
                impact_path,
                impact_sha256,
                changed_coverage_path,
                changed_coverage_sha256,
                output,
            )
        )
        == 1
    )
    assert not output.exists()

    coverage_path.write_text('{"scope":"INDEX_ONLY","scope":"INDEX_ONLY"}', encoding="utf-8")
    duplicate_key_sha256 = hashlib.sha256(coverage_path.read_bytes()).hexdigest()
    assert (
        archive.main(
            _complete_source_requests_args(
                impact_path, impact_sha256, coverage_path, duplicate_key_sha256, output
            )
        )
        == 1
    )
    assert not output.exists()

    archive.write_json(coverage_path, coverage)
    coverage_sha256 = hashlib.sha256(coverage_path.read_bytes()).hexdigest()
    output.write_text("retain", encoding="utf-8")
    assert (
        archive.main(
            _complete_source_requests_args(
                impact_path, impact_sha256, coverage_path, coverage_sha256, output
            )
        )
        == 1
    )
    assert output.read_text(encoding="utf-8") == "retain"


@pytest.mark.parametrize("mutation", ["stale", "wrong_impact_binding"])
def test_complete_source_requests_cli_rejects_stale_or_wrongly_bound_coverage(
    tmp_path: Path, mutation: str
) -> None:
    impact_path, impact_sha256, impact = _write_source_gap_impact(
        tmp_path,
        _impact_report(
            [_impact_candidate("candidate", planning=[], other=[_impact_sha("source")])]
        ),
    )
    coverage = archive.build_reference_source_gaps(impact, impact_sha256, candidate_coverage=True)
    changed_coverage = json.loads(json.dumps(coverage))
    if mutation == "stale":
        changed_coverage["observed_at"] = "2020-01-01T00:00:00+00:00"
    else:
        changed_coverage["input_impact_sha256"] = _impact_sha("different impact")
    coverage_path = tmp_path / "stale-or-misbound-coverage.json"
    archive.write_json(coverage_path, changed_coverage)
    coverage_sha256 = hashlib.sha256(coverage_path.read_bytes()).hexdigest()
    output = tmp_path / "requests.json"

    assert (
        archive.main(
            _complete_source_requests_args(
                impact_path, impact_sha256, coverage_path, coverage_sha256, output
            )
        )
        == 1
    )
    assert not output.exists()


def test_complete_source_requests_cli_rejects_changed_input_during_processing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    impact_path, impact_sha256, impact = _write_source_gap_impact(
        tmp_path,
        _impact_report(
            [_impact_candidate("candidate", planning=[], other=[_impact_sha("source")])]
        ),
    )
    coverage = archive.build_reference_source_gaps(impact, impact_sha256, candidate_coverage=True)
    coverage_path = tmp_path / "candidate-coverage.json"
    archive.write_json(coverage_path, coverage)
    coverage_sha256 = hashlib.sha256(coverage_path.read_bytes()).hexdigest()
    output = tmp_path / "requests.json"
    changed = False
    original_read = os.read
    coverage_inode = coverage_path.stat().st_ino

    def mutate_coverage_during_read(fd: int, size: int) -> bytes:
        nonlocal changed
        result = original_read(fd, size)
        if result and os.fstat(fd).st_ino == coverage_inode and not changed:
            coverage_path.write_bytes(coverage_path.read_bytes() + b" ")
            changed = True
        return result

    monkeypatch.setattr(archive.os, "read", mutate_coverage_during_read)
    assert (
        archive.main(
            _complete_source_requests_args(
                impact_path, impact_sha256, coverage_path, coverage_sha256, output
            )
        )
        == 1
    )
    assert changed
    assert not output.exists()


def test_candidate_coverage_counts_only_listed_pairs_and_preserves_unknown_scope(
    tmp_path: Path,
) -> None:
    shared, unique, solo = [_impact_sha(name) for name in ("shared", "unique", "solo")]
    root = _impact_sha("missing root")
    report = _impact_report(
        [
            _impact_candidate("a", planning=[shared], other=[unique]),
            _impact_candidate("b", planning=[shared], other=[]),
            _impact_candidate("c", planning=[], other=[solo]),
            _impact_candidate("empty", planning=[], other=[]),
        ],
        missing_roots=[root],
    )
    impact_path, digest, impact = _write_source_gap_impact(tmp_path, report)
    a, b, c, empty = [_impact_sha(name) for name in ("a", "b", "c", "empty")]
    entries = [
        _source_evidence_entry(shared, impact, [a]),
        _source_evidence_entry(solo, impact, [c]),
    ]
    for entry in entries:
        entry["impact_sha256"] = digest
    observed: list[list[dict[str, Any]]] = []
    evidence_path = tmp_path / "proof.json"
    for i, ordered in enumerate((entries, list(reversed(entries)))):
        archive.write_json(evidence_path, {"schema_version": 1, "entries": ordered})
        output = tmp_path / f"coverage-{i}.json"
        args = _source_evidence_args(
            impact_path,
            digest,
            output,
            evidence_path=evidence_path,
            evidence_sha256=hashlib.sha256(evidence_path.read_bytes()).hexdigest(),
        )
        assert archive.main([*args, "--candidate-coverage"]) == 0
        coverage = archive.read_json(output)
        preserved = output.read_bytes()
        assert archive.main([*args, "--candidate-coverage"]) == 1
        assert output.read_bytes() == preserved
        assert coverage["counts"] == {
            "candidate_count": 4,
            "unique_source_count": 3,
            "singleton_source_count": 2,
            "expected": 4,
            "matched": 2,
            "missing": 2,
            "missing_reference_source_root_count": 1,
        }
        assert coverage["missing_reference_source_roots_sha256"] == [root]
        assert coverage["status"] == "UNKNOWN_SCOPE"
        assert coverage["disposition"] == "NO_RELEASE_AUTHORIZED"
        rows = {row["candidate_path_sha256"]: row for row in coverage["candidates"]}
        assert rows[a]["missing_source_path_sha256"] == [unique]
        assert rows[a]["listed_status"] == "PARTIAL"
        assert rows[b]["missing_source_path_sha256"] == [shared]
        assert rows[b]["has_evidence"] is False
        assert rows[c]["listed_status"] == "ALL_LISTED_MATCHED"
        assert rows[c]["has_evidence"] is True
        assert rows[empty]["listed_status"] == "NO_LISTED_SOURCES"
        for row in rows.values():
            assert row["expected"] == row["matched"] + row["missing"]
            assert not set(row["matched_source_path_sha256"]).intersection(
                row["missing_source_path_sha256"]
            )
        observed.append(coverage["candidates"])
    assert observed[0] == observed[1]
    entries[0]["source_content_sha256"] = unique
    with pytest.raises(archive.ArchiveError, match="路徑識別碼混用"):
        archive.build_reference_source_gaps(
            impact,
            digest,
            evidence={"schema_version": 1, "entries": entries},
            evidence_sha256=_impact_sha("evidence"),
            candidate_coverage=True,
        )


def test_candidate_coverage_empty_index_and_invalid_count_type() -> None:
    impact = archive.build_reference_impact(_impact_report([]), _impact_sha("empty"))
    result = archive.build_reference_source_gaps(impact, "0" * 64, candidate_coverage=True)
    assert result["candidates"] == []
    assert result["counts"]["expected"] == 0
    impact["counts"]["reference_association_count"] = False
    with pytest.raises(archive.ArchiveError):
        archive.build_reference_source_gaps(impact, "0" * 64, candidate_coverage=True)
