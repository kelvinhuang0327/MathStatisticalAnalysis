from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from subprocess import CompletedProcess
from typing import Any, cast

import pytest
import tools.msa_cloud_verified_delete as cloud_delete
from tools import msa_backup_retention
from tools.msa_cloud_verified_delete import (
    Decision,
    OpenCoverageProbe,
    OpenObservation,
    Runtime,
    build_plan,
    main,
)


class FakeRunner:
    def __init__(self) -> None:
        self.catalogs: dict[str, str] = {}
        self.manifests: dict[str, str] = {}
        self.objects: dict[str, list[dict[str, object]]] = {}
        self.open_paths: set[str] = set()
        self.reference_paths: set[str] = set()
        self.reference_lines: list[tuple[str, str]] = []
        self.calls: list[list[str]] = []
        self.lsof_response: tuple[int, str, str] | None = None
        self.after_lsof: Callable[[], None] | None = None

    def __call__(
        self,
        argv: list[str],
        *,
        cwd: Path | None = None,
        timeout: int = 30,
    ) -> CompletedProcess[str]:
        del timeout
        self.calls.append(list(argv))
        if argv[0] == "rclone":
            action = argv[1]
            remote = next(
                (item for item in argv if item.startswith("msa-gdrive:")),
                "",
            )
            batch_and_child = remote.removeprefix("msa-gdrive:")
            batch, _, child = batch_and_child.partition("/")
            if action == "lsjson":
                return CompletedProcess(
                    argv,
                    0,
                    json.dumps(self.objects.get(batch, [])),
                    "",
                )
            if action == "cat":
                if child.startswith("01 CATALOG "):
                    value = self.catalogs.get(batch)
                elif child.startswith("03 SHA256SUMS "):
                    value = self.manifests.get(batch)
                else:
                    value = None
                if value is None:
                    return CompletedProcess(argv, 1, "", "missing")
                return CompletedProcess(argv, 0, value, "")
        if argv[0].endswith("lsof") or argv[0] == "lsof":
            if "-F0pcfn" in argv:
                paths = argv[argv.index("--") + 1 :]
                if self.lsof_response is not None:
                    code, stdout, stderr = self.lsof_response
                    result = CompletedProcess(argv, code, stdout, stderr)
                else:
                    opened: set[str] = set()
                    for target in paths:
                        if target in self.open_paths:
                            opened.add(target)
                            continue
                        try:
                            target_info = Path(target).stat()
                        except OSError:
                            continue
                        for handle in self.open_paths:
                            try:
                                handle_info = Path(handle).stat()
                            except OSError:
                                continue
                            if (target_info.st_dev, target_info.st_ino) == (
                                handle_info.st_dev,
                                handle_info.st_ino,
                            ):
                                opened.add(handle)
                    lsof_output = ""
                    if opened:
                        lsof_output = (
                            f"p{os.getpid()}\0\ncpytest\0\n"
                            + "".join(
                                f"f3r\0\nn{path}\0\n" for path in sorted(opened)
                            )
                        )
                    result = CompletedProcess(argv, 0 if opened else 1, lsof_output, "")
                if self.after_lsof is not None:
                    self.after_lsof()
                return result
            target = argv[-1]
            if target in self.open_paths:
                return CompletedProcess(argv, 0, f"python {target}\n", "")
            return CompletedProcess(argv, 1, "", "")
        if argv[0] == "rg":
            output: list[str] = []
            reference_lines = [
                ("src/reference.txt", target) for target in sorted(self.reference_paths)
            ]
            reference_lines.extend(self.reference_lines)
            for source, target in reference_lines:
                pattern_file = Path(argv[argv.index("-f") + 1])
                patterns = set(pattern_file.read_text(encoding="utf-8").splitlines())
                match = next((pattern for pattern in patterns if pattern in target), "")
                if not match:
                    continue
                output.append(
                    json.dumps(
                        {
                            "type": "match",
                            "data": {
                                "path": {"text": source},
                                "lines": {"text": target},
                                "line_number": 17,
                                "submatches": [{"match": {"text": match}}],
                            },
                        }
                    )
                )
            return CompletedProcess(argv, 0 if output else 1, "\n".join(output), "")
        return CompletedProcess(argv, 127, "", "unexpected command")


class Prompt(io.StringIO):
    def __init__(
        self,
        value: str,
        before_read: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(value)
        self.before_read = before_read

    def isatty(self) -> bool:
        return True

    def readline(self, size: int = -1) -> str:
        if self.before_read is not None:
            self.before_read()
        return super().readline(size)


def _synthetic_complete_coverage_probe(
    executable: str,
    paths: Sequence[Path],
    argv: Sequence[str],
    result: CompletedProcess[str],
    identities: Mapping[str, tuple[int, int, int, int]],
) -> object:
    return cloud_delete._OpenCoverageEvidence(  # pyright: ignore[reportPrivateUsage]
        executable=executable,
        paths=tuple(str(path) for path in paths),
        argv=tuple(argv),
        returncode=result.returncode,
        identities=tuple(sorted(identities.items())),
        stdout_sha256=hashlib.sha256(result.stdout.encode("utf-8")).hexdigest(),
        output_complete=True,
        all_processes_visible=True,
        target_scope_complete=True,
        permission_errors_absent=True,
    )


def _runtime(tmp_path: Path, runner: FakeRunner, *, attest_coverage: bool = False) -> Runtime:
    root = tmp_path / "repo"
    for name in ("src", "tools", "config", "scripts", ".github"):
        (root / name).mkdir(parents=True, exist_ok=True)
    database_root = root / "data" / "databases"
    for name in ("legacy", "imported", "backups"):
        (database_root / name).mkdir(parents=True, exist_ok=True)
    (database_root / "MERGE_CHANGELOG.jsonl").write_text("", encoding="utf-8")
    protected_file = root / "tools" / "protected_paths.txt"
    protected_file.write_text(f"{root / 'data'}/\n", encoding="utf-8")
    registry = database_root / "database-locations.json"
    registry.write_text(
        json.dumps({"read_databases": {}, "writable_databases": []}),
        encoding="utf-8",
    )
    home = tmp_path / "home"
    (home / "Library" / "LaunchAgents").mkdir(parents=True)
    return Runtime(
        repo=root,
        home=home,
        trash=home / ".Trash",
        log_root=tmp_path / "msa_delete_log",
        protected_file=protected_file,
        database_locations_file=registry,
        command_runner=runner,
        private_size=lambda path: path.stat().st_size,
        now=lambda: datetime(2026, 12, 14, tzinfo=UTC),
        cloud_root_ids=(None,),
        lsof_executable="fake-lsof",
        open_coverage_probe=(
            cast(OpenCoverageProbe, _synthetic_complete_coverage_probe) if attest_coverage else None
        ),
    )


def _catalog_row(
    path: Path,
    runtime: Runtime,
    *,
    archive_member: str = "",
    drive_name: str | None = None,
) -> tuple[dict[str, str], str, str, dict[str, object]]:
    relative = str(path.relative_to(runtime.databases_root))
    raw_sha = hashlib.sha256(path.read_bytes()).hexdigest()
    archive_bytes = b"fake-zstd-object"
    archive_sha = hashlib.sha256(archive_bytes).hexdigest()
    name = drive_name or f"{path.name}.zst"
    row = {
        "drive_file_name": name,
        "keeper_relpath": relative,
        "raw_bytes": str(path.stat().st_size),
        "raw_sha256": raw_sha,
        "zst_bytes": str(len(archive_bytes)),
        "zst_sha256": archive_sha,
        "archive_member": archive_member,
    }
    object_item: dict[str, object] = {
        "Path": f"files/{name}",
        "Size": len(archive_bytes),
        "Hashes": {"sha256": archive_sha},
    }
    return row, raw_sha, archive_sha, object_item


def _add_cloud(
    runner: FakeRunner,
    batch: str,
    rows: list[tuple[dict[str, str], str, str, dict[str, object]]],
    *,
    remote_sha_override: str | None = None,
) -> None:
    catalog_rows: list[dict[str, str]] = []
    manifest_lines: list[str] = []
    object_items: list[dict[str, object]] = []
    for row, raw_sha, archive_sha, item in rows:
        catalog_rows.append(row)
        manifest_lines.append(f"{raw_sha} RAW {row['keeper_relpath']}")
        manifest_lines.append(f"{archive_sha} ZST files/{row['drive_file_name']}")
        remote_item = dict(item)
        if remote_sha_override is not None:
            remote_item["Hashes"] = {"sha256": remote_sha_override}
        object_items.append(remote_item)
    catalog_name = f"01 CATALOG {batch}.csv"
    sums_name = f"03 SHA256SUMS {batch}.txt"
    object_items.extend(
        [
            {"Path": catalog_name, "Size": 100, "Hashes": {}},
            {"Path": sums_name, "Size": 100, "Hashes": {}},
        ]
    )
    runner.catalogs[batch] = (
        "\ufeffdrive_file_name,keeper_relpath,raw_bytes,raw_sha256,zst_bytes,"
        "zst_sha256,archive_member\n"
        + "\n".join(
            ",".join(
                row.get(key, "")
                for key in (
                    "drive_file_name",
                    "keeper_relpath",
                    "raw_bytes",
                    "raw_sha256",
                    "zst_bytes",
                    "zst_sha256",
                    "archive_member",
                )
            )
            for row in catalog_rows
        )
        + "\n"
    )
    runner.manifests[batch] = "\n".join(manifest_lines) + "\n"
    runner.objects[batch] = object_items


def _write_evidence(path: Path, records: list[dict[str, object]]) -> None:
    path.write_text(
        "".join(json.dumps(record, sort_keys=True) + "\n" for record in records),
        encoding="utf-8",
    )


def _record(path: Path, runtime: Runtime, batch: str = "MSADBBK-20261214") -> dict[str, object]:
    relative = str(path.relative_to(runtime.databases_root))
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return {
        "path": str(path),
        "relative_path": relative,
        "kind": path.relative_to(runtime.databases_root).parts[0],
        "logical_bytes": path.stat().st_size,
        "sha256": digest,
        "active": False,
        "referenced": False,
        "decision_category": "可回收",
        "cloud_status": "CLOUD_VERIFIED",
        "cloud_matches": [{"batch": batch, "keeper_relpath": relative}],
    }


def _candidate(
    tmp_path: Path,
    runtime: Runtime,
    runner: FakeRunner,
    *,
    relative: str = "legacy/group/sample.sqlite3",
    category: str = "可回收",
    remote_sha_override: str | None = None,
) -> tuple[Path, Path]:
    path = runtime.databases_root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"synthetic database payload")
    row = _catalog_row(path, runtime)
    _add_cloud(runner, "MSADBBK-20261214", [row], remote_sha_override=remote_sha_override)
    record = _record(path, runtime)
    record["decision_category"] = category
    evidence = tmp_path / f"evidence-{uuid.uuid4().hex}.jsonl"
    _write_evidence(evidence, [record])
    return path, evidence


def _candidate_batch(
    tmp_path: Path,
    runtime: Runtime,
    runner: FakeRunner,
    relatives: Sequence[str],
) -> tuple[list[Path], Path]:
    paths: list[Path] = []
    rows: list[tuple[dict[str, str], str, str, dict[str, object]]] = []
    records: list[dict[str, object]] = []
    for relative in relatives:
        path = runtime.databases_root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(relative.encode("utf-8"))
        paths.append(path)
        rows.append(_catalog_row(path, runtime))
        records.append(_record(path, runtime))
    _add_cloud(runner, "MSADBBK-20261214", rows)
    evidence = tmp_path / f"evidence-{uuid.uuid4().hex}.jsonl"
    _write_evidence(evidence, records)
    return paths, evidence


def _decisions(runtime: Runtime, evidence: Path, category: str) -> tuple[Decision, ...]:
    return build_plan(runtime, evidence, category).decisions


def _open_observations(runtime: Runtime, paths: Sequence[Path]) -> dict[str, OpenObservation]:
    observations, _error = cloud_delete._open_reasons(  # pyright: ignore[reportPrivateUsage]
        runtime, paths
    )
    return observations


def _synthetic_file(tmp_path: Path, name: str = "candidate.sqlite3") -> Path:
    path = tmp_path / name
    path.write_bytes(b"synthetic database")
    return path


def test_lsof_parsers_accept_single_record_separator_and_report_processes() -> None:
    backup_single = "p123\0\nf3\0n/tmp/one.sqlite3\0\n"
    backup_two_processes = (
        "p123\0\ncworker\0\nf3r\0\nn/tmp/one.sqlite3\0\n"
        "p456\0\ncmigrator\0\nf4r\0\nn/tmp/two.sqlite3\0\n"
    )
    backup_two_files = (
        "p123\0\ncworker\0\nf3r\0\nn/tmp/one.sqlite3\0\n"
        "f4r\0\nn/tmp/two.sqlite3\0\n"
    )
    backup_single_records = msa_backup_retention._parse_lsof_names(  # pyright: ignore[reportPrivateUsage]
        backup_single
    )
    assert backup_single_records is not None
    assert backup_single_records == (
        (123, None, "/tmp/one.sqlite3"),
    )
    assert "PID 123" in msa_backup_retention._format_lsof_open_reason(  # pyright: ignore[reportPrivateUsage]
        backup_single_records
    )
    assert "worker" not in msa_backup_retention._format_lsof_open_reason(  # pyright: ignore[reportPrivateUsage]
        backup_single_records
    )
    assert msa_backup_retention._parse_lsof_names(backup_two_processes) == (  # pyright: ignore[reportPrivateUsage]
        (123, "worker", "/tmp/one.sqlite3"),
        (456, "migrator", "/tmp/two.sqlite3"),
    )
    assert msa_backup_retention._parse_lsof_names(backup_two_files) == (  # pyright: ignore[reportPrivateUsage]
        (123, "worker", "/tmp/one.sqlite3"),
        (123, "worker", "/tmp/two.sqlite3"),
    )

    cloud_single = "p123\0\nf3\0n/tmp/one.sqlite3\0\n"
    cloud_two_processes = (
        "p123\0\ncworker\0\nf3r\0\nn/tmp/one.sqlite3\0\n"
        "p456\0\ncmigrator\0\nf4r\0\nn/tmp/two.sqlite3\0\n"
    )
    cloud_two_files = (
        "p123\0\ncworker\0\nf3r\0\nn/tmp/one.sqlite3\0\n"
        "f4r\0\nn/tmp/two.sqlite3\0\n"
    )
    cloud_single_records = cloud_delete._parse_lsof_names(  # pyright: ignore[reportPrivateUsage]
        cloud_single
    )
    assert cloud_single_records is not None
    assert cloud_single_records == (
        (123, None, "/tmp/one.sqlite3"),
    )
    assert "PID 123" in cloud_delete._format_lsof_open_reason(  # pyright: ignore[reportPrivateUsage]
        cloud_single_records
    )
    assert "worker" not in cloud_delete._format_lsof_open_reason(  # pyright: ignore[reportPrivateUsage]
        cloud_single_records
    )
    assert cloud_delete._parse_lsof_names(cloud_two_processes) == (  # pyright: ignore[reportPrivateUsage]
        (123, "worker", "/tmp/one.sqlite3"),
        (456, "migrator", "/tmp/two.sqlite3"),
    )
    assert cloud_delete._parse_lsof_names(cloud_two_files) == (  # pyright: ignore[reportPrivateUsage]
        (123, "worker", "/tmp/one.sqlite3"),
        (123, "worker", "/tmp/two.sqlite3"),
    )


@pytest.mark.parametrize(
    "output",
    [
        "p123\0\ncworker\0\nf3r\0\nn/tmp/one.sqlite3",  # truncated
        "cworker\0\nf3r\0\nn/tmp/one.sqlite3\0\n",  # no PID
        "p123\0\ncworker\0\nn/tmp/one.sqlite3\0\n",  # no FD
        "p123\0\ncworker\0\nf3r\0\nn/tmp/name\ncontinued\0\n",
        "p123\0\ncworker\0\nf3r\0\nn/tmp/one.sqlite3\0\n\n",
        "p123\0\nxunknown\0\nf3r\0\nn/tmp/one.sqlite3\0\n",
    ],
)
def test_backup_lsof_parser_rejects_incomplete_or_unsafe_fields(output: str) -> None:
    assert msa_backup_retention._parse_lsof_names(output) is None  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize(
    "output",
    [
        "p123\0\ncworker\0\nf3r\0\nn/tmp/one.sqlite3",  # truncated
        "cworker\0\nn/tmp/one.sqlite3\0\n",  # no PID
        "p123\0\ncworker\0\n",  # no file name
        "p123\0\ncworker\0\nn/tmp/name\ncontinued\0\n",
        "p123\0\ncworker\0\nn/tmp/one.sqlite3\0\n\n",
        "p123\0\nxunknown\0\nn/tmp/one.sqlite3\0\n",
    ],
)
def test_cloud_lsof_parser_rejects_incomplete_or_unsafe_fields(output: str) -> None:
    assert cloud_delete._parse_lsof_names(output) is None  # pyright: ignore[reportPrivateUsage]


def test_real_lsof_parsers_report_current_pid_while_file_is_open(tmp_path: Path) -> None:
    lsof = shutil.which("lsof")
    if lsof is None:
        pytest.skip("lsof is not installed; real descriptor visibility cannot be checked")

    path = _synthetic_file(tmp_path)
    pid = os.getpid()
    with path.open("rb"):
        backup_result = subprocess.run(
            [lsof, "-nP", "-F0pcfn", "--", str(path)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        cloud_result = subprocess.run(
            [lsof, "-nP", "-F0pcfn", "--", str(path)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert backup_result.returncode == 0 and backup_result.stderr == ""
        assert cloud_result.returncode == 0 and cloud_result.stderr == ""
        backup_records = msa_backup_retention._parse_lsof_names(  # pyright: ignore[reportPrivateUsage]
            backup_result.stdout
        )
        cloud_records = cloud_delete._parse_lsof_names(  # pyright: ignore[reportPrivateUsage]
            cloud_result.stdout
        )
        assert backup_records is not None and any(
            record[0] == pid and record[2] == str(path) for record in backup_records
        )
        assert cloud_records is not None and any(
            record[0] == pid and record[2] == str(path) for record in cloud_records
        )

    backup_closed = subprocess.run(
        [lsof, "-nP", "-F0pcfn", "--", str(path)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    cloud_closed = subprocess.run(
        [lsof, "-nP", "-F0pcfn", "--", str(path)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert backup_closed.returncode == 1 and backup_closed.stderr == ""
    assert cloud_closed.returncode == 1 and cloud_closed.stderr == ""
    assert msa_backup_retention._parse_lsof_names(  # pyright: ignore[reportPrivateUsage]
        backup_closed.stdout
    ) == ()
    assert cloud_delete._parse_lsof_names(cloud_closed.stdout) is None  # pyright: ignore[reportPrivateUsage]


def _incomplete_coverage_probe(
    executable: str,
    paths: Sequence[Path],
    argv: Sequence[str],
    result: CompletedProcess[str],
    identities: Mapping[str, tuple[int, int, int, int]],
) -> object:
    evidence: Any = _synthetic_complete_coverage_probe(executable, paths, argv, result, identities)
    return replace(evidence, all_processes_visible=False)


@pytest.mark.parametrize(
    ("returncode", "stdout", "stderr", "reason"),
    [
        (1, "", "", "exit 1"),
        (1, "n/synthetic/candidate.sqlite3\0", "", "exit 1"),
        (0, "", "", "格式無效"),
        (0, "n/synthetic/candidate.sqlite3", "", "遭截斷"),
        (0, "broken\0", "", "格式無效"),
        (0, "", "warning: incomplete scan", "stderr"),
        (0, "x" * (1_048_577), "", "安全上限"),
    ],
)
def test_incomplete_lsof_results_are_unknown(
    tmp_path: Path, returncode: int, stdout: str, stderr: str, reason: str
) -> None:
    runner = FakeRunner()
    runtime = _runtime(tmp_path, runner)
    path = _synthetic_file(tmp_path)
    runner.lsof_response = (returncode, stdout, stderr)

    observation = _open_observations(runtime, [path])[str(path)]

    assert observation.state == "UNKNOWN"
    assert reason in observation.reason


def test_missing_lsof_is_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = FakeRunner()
    runtime = replace(_runtime(tmp_path, runner), lsof_executable=None)
    path = _synthetic_file(tmp_path)

    def no_lsof(_name: str) -> str | None:
        return None

    monkeypatch.setattr(cloud_delete.shutil, "which", no_lsof)

    observation = _open_observations(runtime, [path])[str(path)]

    assert observation.state == "UNKNOWN"
    assert "找不到 lsof" in observation.reason
    assert runner.calls == []


def test_no_match_is_unknown_without_complete_independent_coverage(
    tmp_path: Path,
) -> None:
    runner = FakeRunner()
    runtime = _runtime(tmp_path, runner)
    path = _synthetic_file(tmp_path)

    observation = _open_observations(runtime, [path])[str(path)]

    assert observation.state == "UNKNOWN"
    assert "exit 1" in observation.reason
    assert runner.calls[0][0] == "fake-lsof"


def test_incomplete_coverage_attestation_cannot_clear_candidate(
    tmp_path: Path,
) -> None:
    runner = FakeRunner()
    runtime = replace(
        _runtime(tmp_path, runner, attest_coverage=True),
        open_coverage_probe=cast(OpenCoverageProbe, _incomplete_coverage_probe),
    )
    paths = [
        _synthetic_file(tmp_path, "candidate.sqlite3"),
        _synthetic_file(tmp_path, "anchor.sqlite3"),
    ]
    runner.open_paths.add(str(paths[1]))

    observation = _open_observations(runtime, paths)[str(paths[0])]

    assert observation.state == "UNKNOWN"
    assert "完整涵蓋證據" in observation.reason


def test_open_file_record_preserves_whitespace_newline_and_non_ascii(
    tmp_path: Path,
) -> None:
    runner = FakeRunner()
    runtime = _runtime(tmp_path, runner)
    path = _synthetic_file(tmp_path, "資料 庫\n候選.sqlite3")
    runner.open_paths.add(str(path))

    observation = _open_observations(runtime, [path])[str(path)]

    assert observation.state == "UNKNOWN"
    assert "格式無效" in observation.reason


def test_hardlink_alias_is_classified_as_open(tmp_path: Path) -> None:
    runner = FakeRunner()
    runtime = _runtime(tmp_path, runner)
    path = _synthetic_file(tmp_path)
    alias = tmp_path / "hardlink alias.sqlite3"
    os.link(path, alias)
    runner.open_paths.add(str(alias))

    observation = _open_observations(runtime, [path])[str(path)]

    assert observation.state == "OPEN"


def test_similar_prefix_path_does_not_match_candidate(tmp_path: Path) -> None:
    runner = FakeRunner()
    runtime = _runtime(tmp_path, runner, attest_coverage=True)
    candidate = _synthetic_file(tmp_path, "backup.sqlite3")
    anchor = _synthetic_file(tmp_path, "open-anchor.sqlite3")
    prefix = _synthetic_file(tmp_path, "backup.sqlite3.old")
    runner.open_paths.update({str(anchor), str(prefix)})

    observations = _open_observations(runtime, [candidate, anchor])

    assert observations[str(candidate)].state == "CLEAR"
    assert observations[str(anchor)].state == "OPEN"


def test_lsof_query_detects_file_replacement_during_observation(tmp_path: Path) -> None:
    runner = FakeRunner()
    runtime = _runtime(tmp_path, runner)
    path = _synthetic_file(tmp_path)
    replacement = _synthetic_file(tmp_path, "replacement.sqlite3")
    runner.open_paths.add(str(path))

    def replace_target() -> None:
        os.replace(replacement, path)

    runner.after_lsof = replace_target
    observation = _open_observations(runtime, [path])[str(path)]

    assert observation.state == "UNKNOWN"
    assert "身分或狀態改變" in observation.reason


def test_occupancy_batching_keeps_each_256_path_boundary(tmp_path: Path) -> None:
    runner = FakeRunner()
    runtime = _runtime(tmp_path, runner, attest_coverage=True)
    paths = [_synthetic_file(tmp_path, f"candidate-{index:03}.sqlite3") for index in range(258)]
    runner.open_paths.update({str(paths[0]), str(paths[-1])})

    observations = _open_observations(runtime, paths)

    lsof_calls = [call for call in runner.calls if "-F0pcfn" in call]
    assert len(lsof_calls) == 2
    assert len(lsof_calls[0][lsof_calls[0].index("--") + 1 :]) == 256
    assert len(lsof_calls[1][lsof_calls[1].index("--") + 1 :]) == 2
    assert observations[str(paths[0])].state == "OPEN"
    assert observations[str(paths[1])].state == "CLEAR"
    assert observations[str(paths[256])].state == "CLEAR"
    assert observations[str(paths[-1])].state == "OPEN"


def test_unknown_occupancy_never_moves_synthetic_candidate(tmp_path: Path) -> None:
    runner = FakeRunner()
    runtime = _runtime(tmp_path, runner)
    path, evidence = _candidate(tmp_path, runtime, runner)

    result = main(
        ["--evidence", str(evidence), "--category", "可回收", "--execute"],
        runtime=runtime,
        input_stream=Prompt("y\n"),
        output=io.StringIO(),
    )

    assert result == 1
    assert path.exists()
    assert not runtime.trash.exists()


def test_execute_reports_open_pid_and_does_not_move_candidate(tmp_path: Path) -> None:
    runner = FakeRunner()
    runtime = _runtime(tmp_path, runner)
    path, evidence = _candidate(tmp_path, runtime, runner)
    runner.open_paths.add(str(path))
    output = io.StringIO()

    result = main(
        ["--evidence", str(evidence), "--category", "可回收", "--execute"],
        runtime=runtime,
        input_stream=Prompt("y\n"),
        output=output,
    )

    assert result == 1
    assert path.exists()
    assert not runtime.trash.exists()
    assert f"PID {os.getpid()}" in output.getvalue()
    assert "pytest" in output.getvalue()
    assert "等它結束後重跑" in output.getvalue()


@pytest.mark.parametrize(
    "case",
    [
        "truncated",
        "missing_pid",
        "missing_fd",
        "filename_newline",
        "extra_newline",
        "stderr",
        "unknown_field",
    ],
)
def test_execute_never_moves_candidate_when_lsof_is_incomplete(
    tmp_path: Path, case: str
) -> None:
    runner = FakeRunner()
    runtime = _runtime(tmp_path, runner)
    path, evidence = _candidate(tmp_path, runtime, runner)
    valid = f"p123\0\ncworker\0\nf3r\0\nn{path}\0\n"
    outputs = {
        "truncated": valid[:-2],
        "missing_pid": f"cworker\0\nf3r\0\nn{path}\0\n",
        "missing_fd": f"p123\0\ncworker\0\nn{path}\0\n",
        "filename_newline": f"p123\0\ncworker\0\nf3r\0\nn{path}\ncontinued\0\n",
        "extra_newline": f"p123\0\ncworker\0\nf3r\0\nn{path}\0\n\n",
        "stderr": valid,
        "unknown_field": f"p123\0\nxunknown\0\nf3r\0\nn{path}\0\n",
    }
    runner.lsof_response = (
        0,
        outputs[case],
        "lsof: warning" if case == "stderr" else "",
    )
    output = io.StringIO()

    result = main(
        ["--evidence", str(evidence), "--category", "可回收", "--execute"],
        runtime=runtime,
        input_stream=Prompt("y\n"),
        output=output,
    )

    assert result == 1
    assert path.exists()
    assert not runtime.trash.exists()


def test_file_opened_after_cloud_verification_is_blocked_before_move(
    tmp_path: Path,
) -> None:
    runner = FakeRunner()
    runtime = _runtime(tmp_path, runner, attest_coverage=True)
    paths, evidence = _candidate_batch(
        tmp_path,
        runtime,
        runner,
        ["legacy/group/sample.sqlite3", "legacy/group/open-anchor.sqlite3"],
    )
    path, anchor = paths
    runner.open_paths.add(str(anchor))

    def open_target_after_preview() -> None:
        runner.open_paths.add(str(path))

    output = io.StringIO()
    result = main(
        ["--evidence", str(evidence), "--category", "可回收", "--execute"],
        runtime=runtime,
        input_stream=Prompt("y\n", before_read=open_target_after_preview),
        output=output,
    )

    assert result == 1
    assert path.exists()
    assert not runtime.trash.exists()
    assert "重驗擋下" in output.getvalue()


def test_eligible_cloud_verified_file_is_allowed(tmp_path: Path) -> None:
    runner = FakeRunner()
    runtime = _runtime(tmp_path, runner, attest_coverage=True)
    paths, evidence = _candidate_batch(
        tmp_path,
        runtime,
        runner,
        ["legacy/group/sample.sqlite3", "legacy/group/open-anchor.sqlite3"],
    )
    path, anchor = paths
    runner.open_paths.add(str(anchor))

    decisions = _decisions(runtime, evidence, "可回收")

    assert len(decisions) == 2
    assert decisions[0].allowed is True
    assert decisions[0].path == path
    assert decisions[1].allowed is False
    assert "lsof 顯示" in decisions[1].reason


def test_preview_batches_lsof_for_selected_files(tmp_path: Path) -> None:
    runner = FakeRunner()
    runtime = _runtime(tmp_path, runner, attest_coverage=True)
    records: list[dict[str, object]] = []
    catalog_rows: list[tuple[dict[str, str], str, str, dict[str, object]]] = []
    for name in ("first.sqlite3", "second.sqlite3"):
        path = runtime.databases_root / "legacy" / "group" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(name.encode("utf-8"))
        catalog_rows.append(_catalog_row(path, runtime))
        records.append(_record(path, runtime))
    _add_cloud(runner, "MSADBBK-20261214", catalog_rows)
    runner.open_paths.add(str(runtime.databases_root / "legacy" / "group" / "first.sqlite3"))
    evidence = tmp_path / "two-candidates.jsonl"
    _write_evidence(evidence, records)

    decisions = _decisions(runtime, evidence, "可回收")

    lsof_calls = [
        call for call in runner.calls if call[0].endswith("lsof") and "-F0pcfn" in call
    ]
    assert len(decisions) == 2
    assert decisions[0].allowed is False
    assert "lsof 顯示" in decisions[0].reason
    assert decisions[1].allowed is True
    assert len(lsof_calls) == 1
    assert set(lsof_calls[0][lsof_calls[0].index("--") + 1 :]) == {
        str(runtime.databases_root / "legacy" / "group" / "first.sqlite3"),
        str(runtime.databases_root / "legacy" / "group" / "second.sqlite3"),
    }


def test_preview_can_search_current_worktree_sources(tmp_path: Path) -> None:
    runner = FakeRunner()
    base_runtime = _runtime(tmp_path, runner, attest_coverage=True)
    code_root = tmp_path / "current-code"
    (code_root / "src").mkdir(parents=True)
    runtime = replace(base_runtime, reference_root=code_root)
    paths, evidence = _candidate_batch(
        tmp_path,
        runtime,
        runner,
        ["legacy/group/sample.sqlite3", "legacy/group/open-anchor.sqlite3"],
    )
    runner.open_paths.add(str(paths[1]))

    decisions = _decisions(runtime, evidence, "可回收")

    reference_call = next(call for call in runner.calls if call[0] == "rg")
    assert decisions[0].allowed
    assert str(code_root / "src") in reference_call
    assert str(runtime.database_locations_file) in reference_call


@pytest.mark.parametrize(
    ("case", "expected_reason"),
    [
        ("evidence_sha", "本機 SHA-256 與證據不同"),
        ("cloud_missing", "批次缺少唯一的 CATALOG"),
        ("cloud_hash", "雲端物件大小或 SHA-256"),
        ("reference", "引用搜尋命中"),
        ("open", "lsof 顯示"),
        ("wal", "WAL 檔非空"),
        ("database_root", "不在 legacy/imported/backups"),
        ("protected", "protected_paths.txt"),
        ("registered", "database-locations.json"),
    ],
)
def test_unsafe_candidate_is_blocked(
    tmp_path: Path,
    case: str,
    expected_reason: str,
) -> None:
    runner = FakeRunner()
    relative = "data-root.sqlite3" if case == "database_root" else "legacy/group/sample.sqlite3"
    runtime = _runtime(tmp_path, runner, attest_coverage=True)
    paths, evidence = _candidate_batch(
        tmp_path,
        runtime,
        runner,
        [relative, "legacy/group/open-anchor.sqlite3"],
    )
    path, anchor = paths
    runner.open_paths.add(str(anchor))
    records = [json.loads(line) for line in evidence.read_text(encoding="utf-8").splitlines()]
    record = records[0]
    assert isinstance(record, dict)
    if case == "evidence_sha":
        record["sha256"] = "0" * 64
    elif case == "cloud_missing":
        runner.objects.clear()
    elif case == "reference":
        runner.reference_paths.add(str(path))
    elif case == "open":
        runner.open_paths.add(str(path))
    elif case == "wal":
        Path(f"{path}-wal").write_bytes(b"active WAL")
    elif case == "database_root":
        record["kind"] = "database_root"
        record["relative_path"] = path.name
    elif case == "protected":
        with runtime.protected_file.open("a", encoding="utf-8") as stream:
            stream.write(f"{path}\n")
    elif case == "registered":
        runtime.database_locations_file.write_text(
            json.dumps({"read_databases": {"active": str(path)}, "writable_databases": []}),
            encoding="utf-8",
        )
    records[0] = record
    _write_evidence(evidence, records)
    if case == "cloud_hash":
        runner.objects["MSADBBK-20261214"] = [
            {**item, "Hashes": {"sha256": "f" * 64}}
            if str(item.get("Path", "")).startswith("files/")
            else item
            for item in runner.objects["MSADBBK-20261214"]
        ]

    decisions = _decisions(runtime, evidence, "可回收")

    assert len(decisions) == 2
    assert decisions[0].allowed is False
    assert expected_reason in decisions[0].reason


def test_unknown_clone_occupancy_blocks_backup_cleanup(tmp_path: Path) -> None:
    runner = FakeRunner()
    runtime = _runtime(tmp_path, runner)
    backup_root = runtime.databases_root / "backups"
    older = backup_root / f"replay.sqlite3.20261213T120000Z.{uuid.uuid4().hex}.sqlite3"
    newest = backup_root / f"replay.sqlite3.20261214T120000Z.{uuid.uuid4().hex}.sqlite3"
    older.write_bytes(b"older clone")
    newest.write_bytes(b"newest clone")
    rows = [_catalog_row(older, runtime), _catalog_row(newest, runtime)]
    _add_cloud(runner, "MSADBBK-20261214", rows)
    changelog = runtime.databases_root / "MERGE_CHANGELOG.jsonl"
    changelog.write_text(
        "\n".join(
            json.dumps(
                {
                    "backup": str(path),
                    "backup_kind": "apfs_clone",
                    "time_utc": time,
                }
            )
            for path, time in (
                (older, "2026-12-13T12:00:00+00:00"),
                (newest, "2026-12-14T12:00:00+00:00"),
            )
        )
        + "\n",
        encoding="utf-8",
    )
    evidence = tmp_path / "clones.jsonl"
    _write_evidence(
        evidence,
        [_record(older, runtime), _record(newest, runtime)],
    )

    decisions = _decisions(runtime, evidence, "可回收")

    assert [decision.allowed for decision in decisions] == [False, False]
    assert all("完整程序占用狀態" in decision.reason for decision in decisions)


def test_execute_declines_value_other_than_lowercase_y(tmp_path: Path) -> None:
    runner = FakeRunner()
    runtime = _runtime(tmp_path, runner, attest_coverage=True)
    paths, evidence = _candidate_batch(
        tmp_path,
        runtime,
        runner,
        ["legacy/group/sample.sqlite3", "legacy/group/open-anchor.sqlite3"],
    )
    path, anchor = paths
    runner.open_paths.add(str(anchor))
    output = io.StringIO()

    result = main(
        ["--evidence", str(evidence), "--category", "可回收", "--execute"],
        runtime=runtime,
        input_stream=Prompt("Y\n"),
        output=output,
    )

    assert result == 1
    assert path.exists()
    assert not runtime.trash.exists()
    assert "未輸入小寫 y" in output.getvalue()


def test_second_execute_stops_when_lock_exists(tmp_path: Path) -> None:
    runner = FakeRunner()
    runtime = _runtime(tmp_path, runner)
    evidence = tmp_path / "empty.jsonl"
    evidence.write_text("", encoding="utf-8")
    runtime.log_root.mkdir(parents=True)
    runtime.execute_lock.write_text("held\n", encoding="ascii")
    output = io.StringIO()

    result = main(
        ["--evidence", str(evidence), "--category", "可回收", "--execute"],
        runtime=runtime,
        input_stream=Prompt("y\n"),
        output=output,
    )

    assert result == 1
    assert "另一個 --execute 正在執行" in output.getvalue()
    assert runner.calls == []


def test_file_changed_after_confirmation_is_skipped(tmp_path: Path) -> None:
    runner = FakeRunner()
    runtime = _runtime(tmp_path, runner, attest_coverage=True)
    paths, evidence = _candidate_batch(
        tmp_path,
        runtime,
        runner,
        ["legacy/group/sample.sqlite3", "legacy/group/open-anchor.sqlite3"],
    )
    path, anchor = paths
    runner.open_paths.add(str(anchor))

    def change_file() -> None:
        path.write_bytes(b"changed after the preview")

    output = io.StringIO()
    result = main(
        ["--evidence", str(evidence), "--category", "可回收", "--execute"],
        runtime=runtime,
        input_stream=Prompt("y\n", before_read=change_file),
        output=output,
    )

    assert result == 1
    assert path.read_bytes() == b"changed after the preview"
    assert not runtime.trash.exists()
    assert "本機 SHA-256 與證據不同" in output.getvalue()


def test_lowercase_y_moves_file_and_writes_restore_receipt(tmp_path: Path) -> None:
    runner = FakeRunner()
    runtime = _runtime(tmp_path, runner, attest_coverage=True)
    paths, evidence = _candidate_batch(
        tmp_path,
        runtime,
        runner,
        ["legacy/group/sample.sqlite3", "legacy/group/open-anchor.sqlite3"],
    )
    path, anchor = paths
    runner.open_paths.add(str(anchor))
    output = io.StringIO()

    result = main(
        ["--evidence", str(evidence), "--category", "可回收", "--execute"],
        runtime=runtime,
        input_stream=Prompt("y\n"),
        output=output,
    )

    assert result == 0
    assert not path.exists()
    trashed = list(runtime.trash.glob(f"{path.name}.msa-delete-*"))
    assert len(trashed) == 1
    receipts = list(runtime.log_root.glob("cloud_verified_delete_*.json"))
    assert len(receipts) == 1
    receipt = json.loads(receipts[0].read_text(encoding="utf-8"))
    assert "rclone cat" in receipt["items"][0]["restore_command"]
    assert "zstd -dc" in receipt["items"][0]["restore_command"]


def _index_keeper(runtime: Runtime, keeper: Path, original: Path) -> None:
    index = {"original_path_lookup": {str(original): {"keeper_path": str(keeper)}}}
    (runtime.databases_root / "legacy" / "INDEX.json").write_text(
        json.dumps(index), encoding="utf-8"
    )


@pytest.mark.parametrize(
    ("name", "line"),
    [
        ("backfill.db", "replay-backfill.db"),
        ("historical.sqlite3", "t539-historical.sqlite3"),
        ("research.db", "lottolab_research.db"),
    ],
)
def test_filename_substrings_do_not_block(tmp_path: Path, name: str, line: str) -> None:
    runner = FakeRunner()
    runtime = _runtime(tmp_path, runner, attest_coverage=True)
    paths, evidence = _candidate_batch(
        tmp_path,
        runtime,
        runner,
        [f"imported/group/{name}", "imported/group/open-anchor.sqlite3"],
    )
    runner.open_paths.add(str(paths[1]))
    runner.reference_lines.append(("src/reference.txt", line))
    assert _decisions(runtime, evidence, "可回收")[0].allowed


def test_legacy_same_name_other_directory_is_not_a_reference(tmp_path: Path) -> None:
    runner = FakeRunner()
    runtime = _runtime(tmp_path, runner, attest_coverage=True)
    paths, evidence = _candidate_batch(
        tmp_path,
        runtime,
        runner,
        ["legacy/abcdef/lottolab_research.db", "legacy/abcdef/open-anchor.sqlite3"],
    )
    keeper = paths[0]
    runner.open_paths.add(str(paths[1]))
    _index_keeper(runtime, keeper, tmp_path / "old" / keeper.name)
    runner.reference_lines.append(("src/reference.txt", "data/databases/lottolab_research.db"))
    assert _decisions(runtime, evidence, "可回收")[0].allowed


@pytest.mark.parametrize("reference", ["original", "keeper", "hash"])
def test_indexed_legacy_exact_references_block(tmp_path: Path, reference: str) -> None:
    runner = FakeRunner()
    runtime = _runtime(tmp_path, runner)
    keeper, evidence = _candidate(
        tmp_path, runtime, runner, relative="legacy/abcdef/sample.sqlite3"
    )
    original = tmp_path / "old" / keeper.name
    _index_keeper(runtime, keeper, original)
    line = {"original": str(original), "keeper": str(keeper), "hash": "legacy / abcdef"}[reference]
    runner.reference_lines.append(("src/reference.txt", line))
    assert "引用搜尋命中" in _decisions(runtime, evidence, "可回收")[0].reason


def test_split_python_original_path_blocks(tmp_path: Path) -> None:
    runner = FakeRunner()
    runtime = _runtime(tmp_path, runner)
    keeper, evidence = _candidate(
        tmp_path, runtime, runner, relative="legacy/abcdef/sample.sqlite3"
    )
    original = tmp_path / "old" / keeper.name
    _index_keeper(runtime, keeper, original)
    source = runtime.repo / "src" / "reference.py"
    source.write_text(
        f"db = (\n    {(str(original.parent) + '/')!r}\n    {keeper.name!r}\n)\n", encoding="utf-8"
    )
    runner.reference_lines.append((str(source), f'    "{keeper.name}"'))
    assert "引用搜尋命中" in _decisions(runtime, evidence, "可回收")[0].reason


def test_indexed_legacy_bare_name_is_visible_but_does_not_block(tmp_path: Path) -> None:
    runner = FakeRunner()
    runtime = _runtime(tmp_path, runner, attest_coverage=True)
    paths, evidence = _candidate_batch(
        tmp_path,
        runtime,
        runner,
        ["legacy/abcdef/sample.sqlite3", "legacy/abcdef/open-anchor.sqlite3"],
    )
    keeper = paths[0]
    runner.open_paths.add(str(paths[1]))
    _index_keeper(runtime, keeper, tmp_path / "old" / keeper.name)
    runner.reference_lines.append(("src/reference.txt", f'output = "{keeper.name}"'))
    plan = build_plan(runtime, evidence, "可回收")
    output = io.StringIO()
    from tools.msa_cloud_verified_delete import _print_plan  # pyright: ignore[reportPrivateUsage]

    _print_plan(plan, output)
    assert plan.decisions[0].allowed
    assert "僅檔名、不擋：src/reference.txt:17" in output.getvalue()  # noqa: RUF001


def test_imported_bare_name_still_blocks(tmp_path: Path) -> None:
    runner = FakeRunner()
    runtime = _runtime(tmp_path, runner)
    path, evidence = _candidate(tmp_path, runtime, runner, relative="imported/group/sample.sqlite3")
    runner.reference_lines.append(("src/reference.txt", f'output = "{path.name}"'))
    assert "引用搜尋命中" in _decisions(runtime, evidence, "可回收")[0].reason


@pytest.mark.parametrize("relative_to_databases", [True, False])
def test_relative_keeper_path_blocks(tmp_path: Path, relative_to_databases: bool) -> None:
    runner = FakeRunner()
    runtime = _runtime(tmp_path, runner)
    keeper, evidence = _candidate(
        tmp_path, runtime, runner, relative="legacy/abcdef/sample.sqlite3"
    )
    _index_keeper(runtime, keeper, tmp_path / "old" / keeper.name)
    base = runtime.databases_root if relative_to_databases else runtime.repo
    runner.reference_lines.append(("src/reference.txt", str(keeper.relative_to(base))))
    assert "引用搜尋命中" in _decisions(runtime, evidence, "可回收")[0].reason


def test_invalid_index_fails_closed(tmp_path: Path) -> None:
    runner = FakeRunner()
    runtime = _runtime(tmp_path, runner)
    _, evidence = _candidate(tmp_path, runtime, runner)
    (runtime.databases_root / "legacy" / "INDEX.json").write_text("{", encoding="utf-8")
    decision = _decisions(runtime, evidence, "可回收")[0]
    assert not decision.allowed
    assert "INDEX" in decision.reason


def test_binary_rg_line_is_not_silently_ignored(tmp_path: Path) -> None:
    import base64

    class BinaryLineRunner(FakeRunner):
        def __call__(
            self, argv: list[str], *, cwd: Path | None = None, timeout: int = 30
        ) -> CompletedProcess[str]:
            if argv[0] == "rg":
                line = b"\xff sample.sqlite3\x00"
                event = {
                    "type": "match",
                    "data": {
                        "path": {"text": "src/reference.bin"},
                        "lines": {"bytes": base64.b64encode(line).decode()},
                        "line_number": 1,
                    },
                }
                return CompletedProcess(argv, 0, json.dumps(event), "")
            return super().__call__(argv, cwd=cwd, timeout=timeout)

    runner = BinaryLineRunner()
    runtime = _runtime(tmp_path, runner)
    _, evidence = _candidate(tmp_path, runtime, runner, relative="imported/group/sample.sqlite3")
    assert "引用搜尋命中" in _decisions(runtime, evidence, "可回收")[0].reason


def test_original_path_with_spaces_blocks(tmp_path: Path) -> None:
    runner = FakeRunner()
    runtime = _runtime(tmp_path, runner)
    keeper, evidence = _candidate(
        tmp_path, runtime, runner, relative="legacy/abcdef/sample.sqlite3"
    )
    original = tmp_path / "original directory" / keeper.name
    _index_keeper(runtime, keeper, original)
    runner.reference_lines.append(("src/reference.txt", f'path = "{original}"'))
    assert "引用搜尋命中" in _decisions(runtime, evidence, "可回收")[0].reason
