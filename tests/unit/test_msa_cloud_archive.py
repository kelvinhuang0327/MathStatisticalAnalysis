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
