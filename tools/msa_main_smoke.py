"""Bounded read-only smoke checks for official tools after a main update."""

# ruff: noqa: RUF001

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

try:
    from tools import msa_import_dependents
except ModuleNotFoundError:
    import msa_import_dependents  # type: ignore[no-redef]


CHECKS = (
    "msa_merge_status",
    "msa_stage_rerun_check",
    "msa_stage_rank_preview",
    "msa_ranking_acceptance",
    "msa_progress",
)
STATUS_NORMAL = "正常"
STATUS_SLOW = "變慢"
STATUS_READ = "讀太多"
STATUS_DIFFERENT = "結果不同"
STATUS_INPUT_CHANGED = "資料輸入已變"
STATUS_UNKNOWN = "無法判斷"
STATUS_DEFERRED = "延後"
STATUSES = {
    STATUS_NORMAL,
    STATUS_SLOW,
    STATUS_READ,
    STATUS_DIFFERENT,
    STATUS_INPUT_CHANGED,
    STATUS_UNKNOWN,
    STATUS_DEFERRED,
}
GIB = 1024**3
GB = 1_000_000_000
SCHEMA_VERSION = 1
DEFAULT_CONFIG_PATH = "config/msa_main_smoke.json"
LEASE_RELATIVE_PATH = "data/databases/locks/replay-backfill.sqlite3.lease.json"
TOOL_PATHS = {
    name: f"tools/{name}.py"
    for name in (
        "msa_progress",
        "msa_merge",
        "msa_stage_rerun_check",
        "msa_stage_rank_preview",
        "msa_ranking_acceptance",
    )
}
_TRANSIENT_KEY = re.compile(
    r"(?:^|_)(?:commit|revision|timestamp|created_at|updated_at|elapsed|duration|pid|"
    r"started_at|finished_at|observed_at|generated_at|run_id)(?:$|_)",
    re.IGNORECASE,
)
_TRANSIENT_TEXT = re.compile(
    r"(?im)^\s*(?:PID|進入時間|耗時|來源|commit|revision|timestamp|elapsed_seconds)"
    r"\s*[:=].*$"
)
_PR_NUMBER = re.compile(r"Merge pull request #(\d+)", re.IGNORECASE)


def _signal_interrupt(_signum: int, _frame: Any) -> None:
    raise KeyboardInterrupt


class SmokeError(RuntimeError):
    """Raised when the smoke run cannot preserve its safety limits."""


@dataclass(frozen=True)
class ProcessUsage:
    read_bytes: int
    cpu_seconds: float


@dataclass(frozen=True)
class CommandOutcome:
    started_at: str
    elapsed_seconds: float
    read_bytes: int | None
    cpu_seconds: float | None
    exit_code: int | None
    timed_out: bool = False
    read_limit_hit: bool = False
    output_limit_hit: bool = False
    stop_reason: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class MergeChange:
    commit: str
    parent: str
    subject: str
    changed_paths: tuple[str, ...]
    pr: str | None


@dataclass(frozen=True)
class DependencyImpact:
    by_check: dict[str, tuple[str, ...]]
    changed_checks: tuple[str, ...]
    uncertain: tuple[str, ...]


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _git(repo_root: Path, *arguments: str, check: bool = True) -> str:
    result = subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            *arguments,
        ],
        cwd=repo_root,
        check=False,
        capture_output=True,
        text=True,
    )
    if check and result.returncode != 0:
        raise SmokeError(result.stderr.strip() or f"git {arguments[0]} failed")
    return result.stdout.strip()


def _resolve_commit(repo_root: Path, revision: str = "HEAD") -> str:
    return _git(repo_root, "rev-parse", "--verify", f"{revision}^{{commit}}")


def _config(repo_root: Path, config_path: Path | None = None) -> dict[str, Any]:
    path = config_path if config_path is not None else repo_root / DEFAULT_CONFIG_PATH
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise SmokeError(f"invalid smoke config: {path}")
    typed_value = cast(dict[str, Any], value)
    if typed_value.get("schema_version") != SCHEMA_VERSION:
        raise SmokeError(f"invalid smoke config: {path}")
    return cast(dict[str, Any], json.loads(json.dumps(typed_value)))


def _read_bytes_for_pid(pid: int) -> ProcessUsage | None:
    """Read exact macOS process I/O and CPU counters from rusage_info_v4."""
    if sys.platform != "darwin":
        return None
    try:
        library = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        function = cast(Any, library.proc_pid_rusage)
        function.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
        function.restype = ctypes.c_int
        buffer = ctypes.create_string_buffer(512)
        if function(pid, 4, ctypes.cast(buffer, ctypes.c_void_p)) != 0:
            return None
        user_ns = int.from_bytes(buffer.raw[16:24], "little")
        system_ns = int.from_bytes(buffer.raw[24:32], "little")
        read_bytes = int.from_bytes(buffer.raw[144:152], "little")
        return ProcessUsage(read_bytes, (user_ns + system_ns) / 1_000_000_000)
    except (OSError, AttributeError, ValueError):
        return None


def _process_group_pids(group_id: int) -> set[int] | None:
    result = subprocess.run(
        ["ps", "-axo", "pid=,pgid="],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return None
    matches: set[int] = set()
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) != 2:
            continue
        try:
            pid, pgid = int(fields[0]), int(fields[1])
        except ValueError:
            continue
        if pgid == group_id:
            matches.add(pid)
    return matches


def _kill_group(process: subprocess.Popen[bytes], *, grace_seconds: float = 0.5) -> None:
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    try:
        process.wait(timeout=grace_seconds)
    except subprocess.TimeoutExpired:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        with suppress(subprocess.TimeoutExpired):
            process.wait(timeout=2)
    pids = _process_group_pids(process.pid)
    if pids:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            remaining = _process_group_pids(process.pid)
            if not remaining or remaining == {process.pid}:
                break
            time.sleep(0.05)


def _lease_path(repo_root: Path) -> Path:
    return repo_root / LEASE_RELATIVE_PATH


def _preflight_blocker(repo_root: Path, config: Mapping[str, Any]) -> str | None:
    if _lease_path(repo_root).exists():
        return "正式庫匯入租約存在"
    try:
        usage = shutil.disk_usage(repo_root)
    except OSError as exc:
        return f"無法判斷可用空間：{type(exc).__name__}"
    minimum = int(cast(Mapping[str, Any], config["limits"])["minimum_free_bytes"])
    full_percent = float(cast(Mapping[str, Any], config["limits"])["full_percent"])
    used_percent = (usage.total - usage.free) / usage.total * 100 if usage.total else 100.0
    if usage.free < minimum:
        return f"可用空間 {usage.free} bytes，低於 {minimum} bytes"
    if used_percent >= full_percent:
        return f"磁碟容量使用率 {used_percent:.1f}%"
    try:
        disk = subprocess.run(
            ["iostat", "-d", "-w", "1", "-c", "2"],
            check=False,
            capture_output=True,
            text=True,
            timeout=3,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"無法判斷磁碟負載：{type(exc).__name__}"
    samples: list[float] = []
    if disk.returncode == 0:
        for line in disk.stdout.splitlines():
            fields = line.split()
            if len(fields) < 3:
                continue
            try:
                numbers = [float(field) for field in fields]
            except ValueError:
                continue
            if len(numbers) % 3 == 0:
                samples.append(sum(numbers[index] for index in range(2, len(numbers), 3)))
    required_samples = int(cast(Mapping[str, Any], config["limits"])["disk_samples"])
    if disk.returncode != 0 or len(samples) < required_samples:
        return "無法判斷磁碟負載"
    saturated_limit = float(
        cast(Mapping[str, Any], config["limits"])["disk_saturated_mbps"]
    )
    if all(sample >= saturated_limit for sample in samples[-required_samples:]):
        return (
            f"磁碟連續 {required_samples} 秒讀取量達 "
            f"{max(samples[-required_samples:]):.0f} MB/s"
        )
    return None


def _runtime_blocker(repo_root: Path, config: Mapping[str, Any]) -> str | None:
    if _lease_path(repo_root).exists():
        return "正式庫匯入租約存在"
    try:
        usage = shutil.disk_usage(repo_root)
    except OSError as exc:
        return f"無法判斷可用空間：{type(exc).__name__}"
    minimum = int(cast(Mapping[str, Any], config["limits"])["minimum_free_bytes"])
    if usage.free < minimum:
        return f"可用空間 {usage.free} bytes，低於 {minimum} bytes"
    full_percent = float(cast(Mapping[str, Any], config["limits"])["full_percent"])
    used_percent = (usage.total - usage.free) / usage.total * 100 if usage.total else 100.0
    if used_percent >= full_percent:
        return f"磁碟容量使用率 {used_percent:.1f}%"
    return None


def _input_fingerprint(
    check: str,
    repo_root: Path,
    stage_db: Path | None,
    ranking_db: Path | None,
) -> dict[str, object]:
    paths: list[Path] = []
    if check == "msa_progress":
        paths.append(ranking_db or repo_root / "data/databases/lottolab.db")
    elif check in {"msa_stage_rerun_check", "msa_stage_rank_preview"} and stage_db:
        paths.append(stage_db)
    elif check == "msa_ranking_acceptance" and ranking_db:
        paths.append(ranking_db)
    result: dict[str, object] = {}
    for path in paths:
        try:
            metadata = path.stat()
        except OSError as exc:
            result[str(path)] = {"error": type(exc).__name__}
        else:
            result[str(path)] = {
                "size": metadata.st_size,
                "mtime_ns": metadata.st_mtime_ns,
                "device": metadata.st_dev,
                "inode": metadata.st_ino,
            }
    return cast(dict[str, object], json.loads(json.dumps(result)))


def _merge_changes(repo_root: Path, base: str, head: str) -> list[MergeChange]:
    ancestry = subprocess.run(
        ["git", "merge-base", "--is-ancestor", base, head],
        cwd=repo_root,
        check=False,
        capture_output=True,
    )
    if ancestry.returncode != 0:
        raise SmokeError("baseline commit is not an ancestor of the current commit")
    commits = _git(
        repo_root, "rev-list", "--first-parent", "--reverse", f"{base}..{head}"
    ).splitlines()
    changes: list[MergeChange] = []
    for commit in commits:
        parent_result = _git(repo_root, "rev-parse", f"{commit}^1", check=False)
        if not parent_result:
            continue
        subject = _git(repo_root, "show", "-s", "--format=%s", commit)
        raw = _git(repo_root, "diff", "--name-only", "-z", parent_result, commit)
        paths = tuple(path for path in raw.split("\0") if path)
        match = _PR_NUMBER.search(subject)
        changes.append(
            MergeChange(
                commit=commit,
                parent=parent_result,
                subject=subject,
                changed_paths=paths,
                pr=match.group(1) if match else None,
            )
        )
    return changes


def dependency_impact(
    repo_root: Path, base: str, head: str, *, cache_dir: Path
) -> DependencyImpact:
    by_check: dict[str, set[str]] = {check: set() for check in CHECKS}
    changed_checks: set[str] = set()
    uncertain: list[str] = []
    changes = _merge_changes(repo_root, base, head)
    python_paths = {
        path
        for change in changes
        for path in change.changed_paths
        if path.endswith(".py") and path.startswith(("src/", "tools/"))
    }
    reverse: Mapping[str, set[str]] = {}
    if python_paths:
        try:
            reverse, _direct = msa_import_dependents.build_import_graph(
                repo_root, cache_dir=cache_dir
            )
        except (OSError, RuntimeError, ValueError, msa_import_dependents.ImportGraphError) as exc:
            return DependencyImpact(
                {name: () for name in CHECKS},
                CHECKS,
                (f"import graph: {type(exc).__name__}",),
            )

    for change in changes:
        config_changed = any(
            path.startswith(("config/", "data/")) for path in change.changed_paths
        )
        if config_changed:
            changed_checks.update(CHECKS)
            if change.pr:
                for name in CHECKS:
                    by_check[name].add(change.pr)
        relevant = {
            path
            for path in change.changed_paths
            if path.endswith(".py") and path.startswith(("src/", "tools/"))
        }
        if not relevant:
            if any(path.startswith(("config/", "data/")) for path in change.changed_paths):
                continue
            continue
        relevant = {path for path in relevant if path in reverse}
        if not relevant:
            continue
        affected = set(relevant)
        pending = list(relevant)
        while pending:
            dependency = pending.pop()
            for importer in reverse.get(dependency, ()):
                if importer not in affected:
                    affected.add(importer)
                    pending.append(importer)
        if "tools/msa_main_smoke.py" in affected:
            changed_checks.update(CHECKS)
            for name in CHECKS:
                if change.pr:
                    by_check[name].add(change.pr)
        for name, tool_path in TOOL_PATHS.items():
            if tool_path in affected:
                check_name = "msa_merge_status" if name == "msa_merge" else name
                changed_checks.add(check_name)
                if change.pr:
                    by_check[check_name].add(change.pr)
    return DependencyImpact(
        {name: tuple(sorted(prs, key=int)) for name, prs in by_check.items()},
        tuple(sorted(changed_checks)),
        tuple(uncertain),
    )


def _historical_runner_source() -> str:
    return r'''
import importlib.abc
from importlib.resources.readers import FileReader
import importlib.util
import io
import subprocess
import sys
import tarfile
import tempfile
from types import SimpleNamespace
from pathlib import Path

repo = Path(sys.argv[1]).resolve()
revision = sys.argv[2]
relative = sys.argv[3]
tool_args = sys.argv[4:]
sys.path.insert(0, str(repo / "tools"))
sys.path.insert(0, str(repo))

archive_bytes = subprocess.run(
    ["git", "archive", "--format=tar", revision, "src/lottolab", "tools", "config"],
    cwd=repo, check=True, capture_output=True,
).stdout
historical_temp = tempfile.TemporaryDirectory(prefix="msa-historical-")
historical_root = Path(historical_temp.name).resolve()
historical_sources = {}
with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:") as archive:
    archive.extractall(path=historical_root, filter="data")
    for member in archive.getmembers():
        if member.isfile() and member.name.endswith(".py"):
            stream = archive.extractfile(member)
            if stream is not None:
                historical_sources[member.name] = stream.read()
historical_directories = {
    "/".join(path.split("/")[:index])
    for path in historical_sources
    for index in range(1, len(path.split("/")))
}

class GitLoader(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def find_spec(self, fullname, path=None, target=None):
        if fullname != "lottolab" and not fullname.startswith("lottolab."):
            if fullname != "tools" and not fullname.startswith("tools.") and "." in fullname:
                return None
        candidates = []
        module_path = fullname.replace(".", "/")
        roots = (
            ("src/", "")
            if fullname == "tools" or fullname.startswith("tools.")
            else ("src/",)
        )
        if "." not in fullname and fullname not in {"lottolab", "tools"}:
            roots = ("tools/",)
        for root in roots:
            candidates.extend((root + module_path + ".py", root + module_path + "/__init__.py"))
        for candidate in candidates:
            if candidate in historical_sources:
                is_package = candidate.endswith("/__init__.py")
                spec = importlib.util.spec_from_loader(fullname, self, is_package=is_package)
                if spec is not None:
                    spec.loader_state = candidate
                return spec
        for root in roots:
            directory = root + module_path
            if directory in historical_directories:
                spec = importlib.util.spec_from_loader(fullname, self, is_package=True)
                if spec is not None:
                    spec.loader_state = directory + "/"
                return spec
        if fullname == "lottolab" or fullname.startswith("lottolab."):
            raise ModuleNotFoundError("module absent from historical revision: " + fullname)
        return None

    def exec_module(self, module):
        candidate = module.__spec__.loader_state
        if candidate.endswith("/"):
            module.__file__ = str(historical_root / candidate)
            module.__path__ = [str(historical_root / candidate)]
            return
        source = historical_sources[candidate]
        module.__file__ = str(historical_root / candidate)
        if module.__spec__.submodule_search_locations is not None:
            module.__path__ = [str((historical_root / candidate).parent)]
        exec(compile(source, module.__file__, "exec"), module.__dict__)
        if module.__name__ == "lottolab.infrastructure.persistence.project_database_paths":
            module.PROJECT_ROOT = repo

    def get_resource_reader(self, fullname):
        module = sys.modules.get(fullname)
        package_paths = getattr(module, "__path__", None)
        if not package_paths:
            return None
        return FileReader(SimpleNamespace(path=str(Path(package_paths[0]) / "__init__.py")))

sys.meta_path.insert(0, GitLoader())
source = subprocess.run(
    ["git", "show", revision + ":" + relative],
    cwd=repo, check=True, capture_output=True,
).stdout
script_path = repo / relative
sys.argv = [str(script_path), *tool_args]
namespace = {"__name__": "__main__", "__file__": str(script_path), "__package__": None}
exec(compile(source, str(script_path), "exec"), namespace, namespace)
'''


def _command(
    check: str,
    repo_root: Path,
    *,
    stage_db: Path | None,
    ranking_db: Path | None,
    snapshot_path: Path,
    tool_ref: str | None,
) -> list[str] | None:
    script_name = "tools/msa_merge.py" if check == "msa_merge_status" else TOOL_PATHS[check]
    arguments: list[str]
    if check == "msa_progress":
        arguments = ["--json"]
    elif check == "msa_merge_status":
        arguments = ["--status"]
    elif check in {"msa_stage_rerun_check", "msa_stage_rank_preview"}:
        if stage_db is None:
            return None
        arguments = ["--json", str(stage_db)]
    else:
        if ranking_db is None:
            return None
        arguments = [
            "snapshot",
            "--db",
            str(ranking_db),
            "--out",
            str(snapshot_path),
            "--lottery",
            "POWER_LOTTO",
            "--window",
            "RECENT_50",
            "--strict",
        ]
    if tool_ref is None:
        return [sys.executable, "-B", str(repo_root / script_name), *arguments]
    return [
        sys.executable,
        "-B",
        "-c",
        _historical_runner_source(),
        str(repo_root),
        tool_ref,
        script_name,
        *arguments,
    ]


def _process_guard(repo_root: Path, config: Mapping[str, Any]) -> str | None:
    return _runtime_blocker(repo_root, config)


def run_command(
    command: Sequence[str],
    *,
    repo_root: Path,
    config: Mapping[str, Any],
    stdout_path: Path,
    stderr_path: Path,
    max_seconds: float,
    max_read_bytes: int,
    max_output_bytes: int,
    env_overrides: Mapping[str, str] | None = None,
    poll_seconds: float = 0.1,
    usage_reader: Callable[[int], ProcessUsage | None] = _read_bytes_for_pid,
    process_group_reader: Callable[[int], set[int] | None] = _process_group_pids,
) -> CommandOutcome:
    started_at = _now()
    started = time.monotonic()
    totals: dict[int, ProcessUsage] = {}
    return_code: int | None = None
    timed_out = False
    read_limit_hit = False
    output_limit_hit = False
    stop_reason: str | None = None
    error: str | None = None
    try:
        stdout_path.parent.mkdir(parents=True, exist_ok=True)
        with stdout_path.open("wb") as stdout_file, stderr_path.open("wb") as stderr_file:
            process = subprocess.Popen(
                list(command),
                cwd=repo_root,
                env={
                    **os.environ,
                    "PYTHONPATH": str(repo_root / "src"),
                    "PYTHONHASHSEED": "0",
                    **(env_overrides or {}),
                },
                stdout=stdout_file,
                stderr=stderr_file,
                start_new_session=True,
            )
            try:
                while True:
                    pids = process_group_reader(process.pid)
                    if pids is None:
                        error = "無法列出子程序，為保護讀取上限已停止"
                        stop_reason = "meter"
                        break
                    for pid in pids:
                        usage = usage_reader(pid)
                        if usage is None:
                            refreshed = process_group_reader(process.pid)
                            if refreshed is not None and pid not in refreshed:
                                continue
                            error = "proc_pid_rusage 無法讀取程序計量，為保護讀取上限已停止"
                            stop_reason = "meter"
                            break
                        prior = totals.get(pid)
                        if prior is None or usage.read_bytes > prior.read_bytes:
                            totals[pid] = ProcessUsage(
                                usage.read_bytes,
                                max(usage.cpu_seconds, prior.cpu_seconds if prior else 0.0),
                            )
                        elif usage.cpu_seconds > prior.cpu_seconds:
                            totals[pid] = ProcessUsage(prior.read_bytes, usage.cpu_seconds)
                    if stop_reason is not None:
                        break
                    read_total = sum(item.read_bytes for item in totals.values())
                    if read_total >= max_read_bytes:
                        read_limit_hit = True
                        stop_reason = "read-limit"
                        break
                    if stdout_path.stat().st_size + stderr_path.stat().st_size > max_output_bytes:
                        output_limit_hit = True
                        stop_reason = "output-limit"
                        break
                    blocker = _process_guard(repo_root, config)
                    if blocker is not None:
                        stop_reason = blocker
                        break
                    if time.monotonic() - started >= max_seconds:
                        timed_out = True
                        stop_reason = "time-limit"
                        break
                    if process.poll() is not None:
                        return_code = process.returncode
                        break
                    time.sleep(poll_seconds)
            except (KeyboardInterrupt, InterruptedError):
                stop_reason = "interrupted"
            finally:
                remaining_pids = process_group_reader(process.pid)
                has_live_child = (
                    remaining_pids is None
                    or bool(remaining_pids - {process.pid})
                )
                if process.poll() is None or has_live_child or stop_reason is not None:
                    _kill_group(process)
                if return_code is None:
                    return_code = process.poll()
            final_group = process_group_reader(process.pid)
            if final_group:
                for pid in final_group:
                    usage = usage_reader(pid)
                    if usage is not None:
                        prior = totals.get(pid)
                        totals[pid] = ProcessUsage(
                            max(usage.read_bytes, prior.read_bytes if prior else 0),
                            max(usage.cpu_seconds, prior.cpu_seconds if prior else 0.0),
                        )
    except OSError as exc:
        error = f"{type(exc).__name__}: {exc}"
    read_total = sum(item.read_bytes for item in totals.values()) if totals else None
    cpu_total = sum(item.cpu_seconds for item in totals.values()) if totals else None
    return CommandOutcome(
        started_at=started_at,
        elapsed_seconds=round(time.monotonic() - started, 3),
        read_bytes=read_total,
        cpu_seconds=None if cpu_total is None else round(cpu_total, 6),
        exit_code=return_code,
        timed_out=timed_out,
        read_limit_hit=read_limit_hit,
        output_limit_hit=output_limit_hit,
        stop_reason=stop_reason,
        error=error,
    )


def _normalize_value(value: object) -> object:
    if isinstance(value, dict):
        raw_map = cast(dict[str, object], value)
        normalized: dict[str, object] = {}
        for key, item in raw_map.items():
            key_text = key
            if _TRANSIENT_KEY.search(key_text):
                continue
            normalized[key_text] = _normalize_value(item)
        return normalized
    if isinstance(value, list):
        raw_list = cast(list[object], value)
        return [_normalize_value(item) for item in raw_list]
    if isinstance(value, str):
        return _TRANSIENT_TEXT.sub("", value).strip()
    return value


def _canonical_summary(
    stdout_path: Path,
    stderr_path: Path,
    artifact_path: Path | None = None,
) -> object:
    outputs: dict[str, object] = {}
    for label, path in (("stdout", stdout_path), ("stderr", stderr_path)):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        stripped = text.strip()
        if not stripped:
            outputs[label] = ""
            continue
        try:
            outputs[label] = _normalize_value(json.loads(stripped))
        except json.JSONDecodeError:
            outputs[label] = _TRANSIENT_TEXT.sub("", stripped)
    if artifact_path is not None:
        try:
            data = json.loads(artifact_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            outputs["artifact"] = "unavailable"
        else:
            outputs["artifact"] = _normalize_value(data)
    return cast(object, json.loads(json.dumps(outputs, ensure_ascii=False, allow_nan=False)))


def _summary_hash(summary: object) -> str:
    encoded = json.dumps(
        json.loads(json.dumps(summary, ensure_ascii=False, allow_nan=False)),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _value_preview(value: object, *, limit: int = 180) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return raw if len(raw) <= limit else raw[: limit - 1] + "…"


def field_differences(before: object, after: object, *, limit: int = 24) -> list[dict[str, str]]:
    differences: list[dict[str, str]] = []

    def walk(left: object, right: object, path: str) -> None:
        if len(differences) >= limit:
            return
        if isinstance(left, dict) and isinstance(right, dict):
            left_map = cast(dict[str, object], left)
            right_map = cast(dict[str, object], right)
            for key in sorted(set(left_map) | set(right_map)):
                next_path = f"{path}.{key}" if path else key
                if key not in left_map or key not in right_map:
                    differences.append(
                        {
                            "field": next_path,
                            "before": _value_preview(left_map.get(key, "<missing>")),
                            "after": _value_preview(right_map.get(key, "<missing>")),
                        }
                    )
                else:
                    walk(left_map[key], right_map[key], next_path)
                if len(differences) >= limit:
                    return
            return
        if isinstance(left, list) and isinstance(right, list):
            left_list = cast(list[object], left)
            right_list = cast(list[object], right)
            if len(left_list) != len(right_list):
                differences.append(
                    {
                        "field": f"{path}.length",
                        "before": str(len(left_list)),
                        "after": str(len(right_list)),
                    }
                )
                if len(differences) >= limit:
                    return
            for index, (left_item, right_item) in enumerate(
                zip(left_list, right_list, strict=False)
            ):
                walk(left_item, right_item, f"{path}[{index}]")
                if len(differences) >= limit:
                    return
            return
        if left != right:
            differences.append(
                {
                    "field": path or "$",
                    "before": _value_preview(cast(object, left)),
                    "after": _value_preview(right),
                }
            )

    walk(before, after, "")
    return differences


def _ratio_exceeded(
    current: float,
    previous: float,
    *,
    ratio: float,
    minimum_delta: float,
) -> bool:
    return current > previous * ratio and current - previous >= minimum_delta


def classify(
    check: str,
    outcome: CommandOutcome,
    summary: object,
    previous: Mapping[str, object] | None,
    thresholds: Mapping[str, Any],
    input_fingerprint: Mapping[str, object] | None = None,
) -> tuple[str, str, list[dict[str, str]]]:
    if outcome.stop_reason == "interrupted":
        return STATUS_UNKNOWN, "主程序收到中斷訊號；子程序已停止", []
    if outcome.stop_reason == "正式庫匯入租約存在":
        return STATUS_DEFERRED, outcome.stop_reason, []
    if outcome.stop_reason and outcome.stop_reason.startswith("可用空間"):
        return STATUS_DEFERRED, outcome.stop_reason, []
    if outcome.stop_reason and outcome.stop_reason.startswith("磁碟容量"):
        return STATUS_DEFERRED, outcome.stop_reason, []
    if outcome.read_limit_hit:
        return STATUS_READ, "讀取量達到本項安全上限，已停止", []
    if outcome.timed_out:
        if previous is not None and outcome.read_bytes is not None:
            old_read = previous.get("read_bytes")
            read_cfg = cast(Mapping[str, Any], thresholds["read"])
            if isinstance(old_read, int) and _ratio_exceeded(
                float(outcome.read_bytes),
                float(old_read),
                ratio=float(read_cfg["ratio"]),
                minimum_delta=float(read_cfg["minimum_delta_bytes"]),
            ):
                return (
                    STATUS_READ,
                    f"讀取量 {old_read} → {outcome.read_bytes} bytes；"
                    "到達時間上限前已跨過讀取量回歸門檻",
                    [],
                )
        return STATUS_SLOW, "達到本項時間上限，已停止", []
    if (
        outcome.output_limit_hit
        or outcome.error
        or outcome.read_bytes is None
        or outcome.cpu_seconds is None
    ):
        return STATUS_UNKNOWN, outcome.error or "缺少可信的讀取量或 CPU 計量", []
    if outcome.stop_reason and outcome.stop_reason.startswith("無法判斷"):
        return STATUS_UNKNOWN, outcome.stop_reason, []
    if outcome.exit_code is None or outcome.exit_code < 0:
        return STATUS_UNKNOWN, "工具被信號中止或沒有退出碼", []
    hard_limit = int(cast(Mapping[str, Any], thresholds["hard_read_bytes"])[check])
    if outcome.read_bytes > hard_limit:
        return STATUS_READ, f"讀取 {outcome.read_bytes} bytes，超過 {hard_limit} bytes 門檻", []
    if previous is None:
        return STATUS_UNKNOWN, "沒有上一次通過或人工確認的基準", []

    old_read = previous.get("read_bytes")
    old_cpu = previous.get("cpu_seconds")
    old_elapsed = previous.get("elapsed_seconds")
    read_cfg = cast(Mapping[str, Any], thresholds["read"])
    cpu_cfg = cast(Mapping[str, Any], thresholds["cpu"])
    elapsed_cfg = cast(Mapping[str, Any], thresholds["elapsed"])
    if isinstance(old_read, int) and _ratio_exceeded(
        float(outcome.read_bytes),
        float(old_read),
        ratio=float(read_cfg["ratio"]),
        minimum_delta=float(read_cfg["minimum_delta_bytes"]),
    ):
        return STATUS_READ, f"讀取量 {old_read} → {outcome.read_bytes} bytes", []
    if isinstance(old_cpu, (int, float)) and _ratio_exceeded(
        float(outcome.cpu_seconds),
        float(old_cpu),
        ratio=float(cpu_cfg["ratio"]),
        minimum_delta=float(cpu_cfg["minimum_delta_seconds"]),
    ):
        return STATUS_SLOW, f"CPU {old_cpu} → {outcome.cpu_seconds} 秒", []
    if isinstance(old_elapsed, (int, float)) and _ratio_exceeded(
        float(outcome.elapsed_seconds),
        float(old_elapsed),
        ratio=float(elapsed_cfg["ratio"]),
        minimum_delta=float(elapsed_cfg["minimum_delta_seconds"]),
    ):
        return STATUS_SLOW, (
            f"經過時間 {old_elapsed} → {outcome.elapsed_seconds} 秒"
            "；讀取量與 CPU 未達變慢門檻"
        ), []
    previous_fingerprint = previous.get("input_fingerprint")
    if (
        input_fingerprint is not None
        and isinstance(previous_fingerprint, dict)
        and previous_fingerprint != input_fingerprint
    ):
        return (
            STATUS_INPUT_CHANGED,
            "資料庫或其他宣告輸入的指紋已變；本次結果不能直接和舊基準判為工具變壞或正常",
            [],
        )
    old_summary = previous.get("summary")
    differences = field_differences(
        old_summary,
        summary,
        limit=1000 if check == "msa_ranking_acceptance" else 24,
    )
    if outcome.exit_code != previous.get("exit_code") or differences:
        detail = "退出碼改變" if outcome.exit_code != previous.get("exit_code") else (
            f"輸出有 {len(differences)} 個欄位差異"
        )
        return STATUS_DIFFERENT, detail, differences
    return STATUS_NORMAL, "輸出、退出碼與資源用量都在基準範圍", []


def _read_baseline(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"schema_version": SCHEMA_VERSION, "items": {}}
    except (OSError, json.JSONDecodeError) as exc:
        raise SmokeError(f"baseline cannot be read: {type(exc).__name__}") from exc
    if not isinstance(value, dict):
        raise SmokeError("baseline schema is invalid")
    typed_value = cast(dict[str, Any], value)
    if typed_value.get("schema_version") != SCHEMA_VERSION:
        raise SmokeError("baseline schema is invalid")
    return cast(dict[str, Any], json.loads(json.dumps(typed_value)))


def _atomic_json(path: Path, value: object) -> None:
    safe_value = json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(safe_value, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False)
        + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)


def _append_jsonl(path: Path, value: object) -> None:
    safe_value = json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(safe_value, ensure_ascii=False, sort_keys=True, allow_nan=False))
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())


def _result_status(results: Sequence[Mapping[str, object]]) -> str:
    priorities = (
        STATUS_READ,
        STATUS_SLOW,
        STATUS_DIFFERENT,
        STATUS_INPUT_CHANGED,
        STATUS_DEFERRED,
        STATUS_UNKNOWN,
    )
    statuses = {str(item.get("status")) for item in results}
    for status in priorities:
        if status in statuses:
            return status
    return STATUS_NORMAL


def _conclusion(results: Sequence[Mapping[str, object]]) -> str:
    if not results:
        return "無法判斷：沒有執行任何檢查。"
    status = _result_status(results)
    if status == STATUS_DEFERRED:
        item = next(item for item in results if item.get("status") == STATUS_DEFERRED)
        name = item.get("name", item.get("check"))
        detail = item.get("detail", "環境條件不允許執行")
        return f"延後：{name}，{detail}。"
    if status == STATUS_READ:
        item = next(item for item in results if item.get("status") == STATUS_READ)
        prs = item.get("affected_prs", [])
        pr_text = (
            "；期間合併的 PR "
            + ", ".join(f"#{value}" for value in cast(list[str], prs))
            + " 改到相依檔"
            if prs
            else "；未能確認是哪個 PR 改到相依檔"
        )
        read_bytes = item.get("read_bytes")
        read_text = (
            "讀取量未知"
            if not isinstance(read_bytes, int)
            else f"讀取 {read_bytes / GB:.2f} GB"
        )
        return (
            f"{item.get('check')} {read_text}，{item.get('detail', '超過門檻')}"
            f"{pr_text}。"
        )
    if status == STATUS_SLOW:
        item = next(item for item in results if item.get("status") == STATUS_SLOW)
        return f"變慢：{item.get('check')}，{item.get('detail', '超過基準門檻')}。"
    if status == STATUS_DIFFERENT:
        item = next(item for item in results if item.get("status") == STATUS_DIFFERENT)
        first = cast(list[dict[str, str]], item.get("differences", []))
        field_text = first[0]["field"] if first else "退出碼"
        return f"結果不同：{item.get('check')}，第一個差異欄位是 {field_text}；請由人判斷。"
    if status == STATUS_INPUT_CHANGED:
        item = next(item for item in results if item.get("status") == STATUS_INPUT_CHANGED)
        return (
            f"資料輸入已變：{item.get('check')}，"
            f"{item.get('detail', '需以相同資料重跑後比較工具結果')}。"
        )
    if status == STATUS_UNKNOWN:
        item = next(item for item in results if item.get("status") == STATUS_UNKNOWN)
        return f"無法判斷：{item.get('check')}，{item.get('detail', '缺少基準或計量')}。"
    skipped = sum(bool(item.get("skipped")) for item in results)
    return f"正常：{len(results)} 項檢查通過，{skipped} 項因相依檔與輸入未變而略過。"


def _format_table(results: Sequence[Mapping[str, object]]) -> list[str]:
    lines = ["工具 | 結果 | 秒 | 讀取 GB | CPU 秒 | 退出碼"]
    lines.append("--- | --- | ---: | ---: | ---: | ---:")
    for item in results:
        read_bytes = item.get("read_bytes")
        cpu = item.get("cpu_seconds")
        exit_code = item.get("exit_code")
        lines.append(
            f"{item.get('check')} | {item.get('status')} | "
            f"{item.get('elapsed_seconds', '—')} | "
            f"{'—' if not isinstance(read_bytes, int) else f'{read_bytes / GB:.3f}'} | "
            f"{'—' if not isinstance(cpu, (int, float)) else f'{cpu:.3f}'} | "
            f"{'—' if exit_code is None else exit_code}"
        )
    return lines


def run_smoke(
    repo_root: Path,
    *,
    state_dir: Path,
    stage_db: Path | None = None,
    ranking_db: Path | None = None,
    selected: Iterable[str] = CHECKS,
    tool_ref: str | None = None,
    force: bool = False,
    max_seconds: float | None = None,
    max_read_bytes: int | None = None,
    item_time_caps: Mapping[str, float] | None = None,
    item_read_caps: Mapping[str, int] | None = None,
    accept_note: str | None = None,
    task_code: str | None = None,
    config_path: Path | None = None,
    usage_reader: Callable[[int], ProcessUsage | None] = _read_bytes_for_pid,
) -> dict[str, Any]:
    repo_root = repo_root.resolve()
    state_dir = state_dir.resolve()
    scratch_roots = {(repo_root / ".task-data" / "_scratch").resolve()}
    git_common = Path(
        _git(repo_root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    )
    if git_common.name == ".git":
        scratch_roots.add((git_common.parent / ".task-data" / "_scratch").resolve())
    if not any(
        state_dir.is_relative_to(scratch_root) and state_dir != scratch_root
        for scratch_root in scratch_roots
    ):
        raise SmokeError("state directory must be under .task-data/_scratch")
    if "b649" in str(state_dir).casefold() or any(
        part.casefold() == "lotterynew" for part in state_dir.parts
    ):
        raise SmokeError("state directory uses a forbidden scratch path")
    if accept_note is not None and not accept_note.strip():
        raise SmokeError("--accept-current-baseline requires a non-empty note")
    config = _config(repo_root, config_path)
    limits = cast(dict[str, Any], config["limits"])
    thresholds = cast(dict[str, Any], config["thresholds"])
    total_seconds = float(limits["seconds"] if max_seconds is None else max_seconds)
    total_read_cap = int(limits["read_bytes"] if max_read_bytes is None else max_read_bytes)
    if total_seconds <= 0 or total_seconds > float(limits["seconds"]):
        raise SmokeError("max seconds must be positive and no greater than the configured limit")
    if total_read_cap <= 0 or total_read_cap > int(limits["read_bytes"]):
        raise SmokeError("max read bytes must be positive and no greater than the configured limit")
    chosen = tuple(dict.fromkeys(selected))
    if not chosen or any(check not in CHECKS for check in chosen):
        raise SmokeError("selected checks contain an unknown tool")
    if stage_db is not None:
        stage_db = stage_db.expanduser().resolve()
    if ranking_db is not None:
        ranking_db = ranking_db.expanduser().resolve()

    baseline_path = state_dir / "baseline.json"
    baseline = _read_baseline(baseline_path)
    baseline_items = cast(dict[str, Any], baseline.get("items", {}))
    current_commit = _resolve_commit(repo_root)
    effective_ref = tool_ref or current_commit
    effective_commit = _resolve_commit(repo_root, effective_ref)
    impact_cache = state_dir / "import-cache"
    impacts: dict[str, tuple[str, ...]] = {check: () for check in CHECKS}
    changed_checks: set[str] = set()
    uncertain: list[str] = []
    impact_by_base: dict[str, DependencyImpact] = {}
    for check in chosen:
        previous_value: object = baseline_items.get(check)
        previous = (
            cast(dict[str, object], previous_value)
            if isinstance(previous_value, dict)
            else None
        )
        previous_commit = previous.get("source_commit") if previous is not None else None
        checked_commit = (
            previous.get("dependency_checked_through", previous_commit) if previous else None
        )
        if isinstance(checked_commit, str) and checked_commit != effective_commit:
            impact = impact_by_base.get(checked_commit)
            if impact is None:
                try:
                    impact = dependency_impact(
                        repo_root, checked_commit, effective_commit, cache_dir=impact_cache
                    )
                except (OSError, SmokeError, ValueError) as exc:
                    uncertain.append(f"dependency analysis: {type(exc).__name__}")
                else:
                    impact_by_base[checked_commit] = impact
            if impact is not None:
                impacts[check] = impact.by_check.get(check, ())
                changed_checks.update(impact.changed_checks)
                uncertain.extend(impact.uncertain)
    uncertain = list(dict.fromkeys(uncertain))

    run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ") + "-" + current_commit[:8]
    run_dir = state_dir / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    results: list[dict[str, object]] = []
    run_started = time.monotonic()
    total_read = 0
    blocker = _preflight_blocker(repo_root, config)
    if blocker is not None:
        blocker_status = STATUS_UNKNOWN if blocker.startswith("無法判斷") else STATUS_DEFERRED
        for check in chosen:
            results.append(
                {
                    "check": check,
                    "status": blocker_status,
                    "detail": blocker,
                    "started_at": _now(),
                    "elapsed_seconds": 0.0,
                    "read_bytes": 0,
                    "cpu_seconds": 0.0,
                    "exit_code": None,
                    "affected_prs": list(impacts.get(check, ())),
                }
            )
    else:
        for index, check in enumerate(chosen):
            previous_raw = baseline_items.get(check)
            previous = (
                cast(Mapping[str, object], previous_raw)
                if isinstance(previous_raw, dict)
                else None
            )
            input_fingerprint = _input_fingerprint(check, repo_root, stage_db, ranking_db)
            if check == "msa_merge_status":
                input_fingerprint = {"always_run": True}
            has_input = (
                check not in {"msa_stage_rerun_check", "msa_stage_rank_preview"}
                or stage_db is not None
            ) and (check != "msa_ranking_acceptance" or ranking_db is not None)
            if not has_input:
                results.append(
                    {
                        "check": check,
                        "status": STATUS_UNKNOWN,
                        "detail": "缺少 --stage-db 或 --ranking-db，無法執行",
                        "started_at": _now(),
                        "elapsed_seconds": 0.0,
                        "read_bytes": None,
                        "cpu_seconds": None,
                        "exit_code": None,
                        "affected_prs": list(impacts.get(check, ())),
                    }
                )
                continue
            if (
                not force
                and previous is not None
                and previous.get("input_fingerprint") == input_fingerprint
                and check not in changed_checks
                and check != "msa_merge_status"
            ):
                results.append(
                    {
                        "check": check,
                        "status": STATUS_NORMAL,
                        "detail": "source commit and declared inputs unchanged; skipped",
                        "started_at": _now(),
                        "elapsed_seconds": 0.0,
                        "read_bytes": 0,
                        "cpu_seconds": 0.0,
                        "exit_code": previous.get("exit_code"),
                        "summary": previous.get("summary"),
                        "summary_sha256": previous.get("summary_sha256"),
                        "affected_prs": list(impacts.get(check, ())),
                        "skipped": True,
                    }
                )
                continue
            if uncertain:
                results.append(
                    {
                        "check": check,
                        "status": STATUS_UNKNOWN,
                        "detail": "; ".join(uncertain),
                        "started_at": _now(),
                        "elapsed_seconds": 0.0,
                        "read_bytes": None,
                        "cpu_seconds": None,
                        "exit_code": None,
                        "affected_prs": list(impacts.get(check, ())),
                    }
                )
                continue
            elapsed_global = time.monotonic() - run_started
            seconds_left = total_seconds - elapsed_global
            bytes_left = total_read_cap - total_read
            if seconds_left <= 0 or bytes_left <= 0:
                for remaining in chosen[index:]:
                    results.append(
                        {
                            "check": remaining,
                            "status": STATUS_DEFERRED,
                            "detail": "本輪總時間或讀取量上限已用完",
                            "started_at": _now(),
                            "elapsed_seconds": 0.0,
                            "read_bytes": 0,
                            "cpu_seconds": 0.0,
                            "exit_code": None,
                            "affected_prs": list(impacts.get(remaining, ())),
                        }
                    )
                break
            snapshot_path = run_dir / "ranking-acceptance-snapshot.json"
            command = _command(
                check,
                repo_root,
                stage_db=stage_db,
                ranking_db=ranking_db,
                snapshot_path=snapshot_path,
                tool_ref=tool_ref,
            )
            if command is None:
                raise SmokeError(f"no command configured for {check}")
            per_item_time = float(
                (item_time_caps or {}).get(
                    check, float(cast(Mapping[str, Any], limits["item_seconds"])[check])
                )
            )
            per_item_read = int(
                (item_read_caps or {}).get(
                    check, int(cast(Mapping[str, Any], limits["item_read_bytes"])[check])
                )
            )
            effective_time = min(per_item_time, seconds_left)
            effective_read = min(per_item_read, bytes_left)
            stdout_path = run_dir / f"{check}.stdout"
            stderr_path = run_dir / f"{check}.stderr"
            outcome = run_command(
                command,
                repo_root=repo_root,
                config=config,
                stdout_path=stdout_path,
                stderr_path=stderr_path,
                max_seconds=effective_time,
                max_read_bytes=effective_read,
                max_output_bytes=int(limits["output_bytes"]),
                env_overrides=(
                    {
                        "LOTTOLAB_REPLAY_BACKFILL_DB": str(ranking_db),
                        **({"MSA_TASK_CODE": task_code} if task_code else {}),
                    }
                    if check == "msa_progress" and ranking_db is not None
                    else None
                ),
                usage_reader=usage_reader,
            )
            artifact = snapshot_path if check == "msa_ranking_acceptance" else None
            summary = _canonical_summary(stdout_path, stderr_path, artifact)
            total_read += outcome.read_bytes or 0
            old_for_classification = previous
            status, detail, differences = classify(
                check,
                outcome,
                summary,
                old_for_classification,
                thresholds,
                input_fingerprint,
            )
            if (
                status == STATUS_NORMAL
                and previous is not None
                and outcome.exit_code != previous.get("exit_code")
            ):
                status = STATUS_DIFFERENT
            if outcome.stop_reason == "read-limit" or outcome.stop_reason == "time-limit":
                detail = (
                    "讀取量達到本項安全上限，已停止"
                    if outcome.stop_reason == "read-limit"
                    else "達到本項時間上限，已停止"
                )
            result_item: dict[str, object] = {
                "check": check,
                "started_at": outcome.started_at,
                "elapsed_seconds": outcome.elapsed_seconds,
                "read_bytes": outcome.read_bytes,
                "cpu_seconds": outcome.cpu_seconds,
                "exit_code": outcome.exit_code,
                "summary": summary,
                "summary_sha256": _summary_hash(summary),
                "input_fingerprint": input_fingerprint,
                "source_commit": effective_commit,
                        "dependency_checked_through": effective_commit,
                "status": status,
                "detail": detail,
                "differences": differences,
                "affected_prs": list(impacts.get(check, ())),
                "stopped": outcome.stop_reason is not None,
            }
            if outcome.error:
                result_item["error"] = outcome.error
            if outcome.stop_reason:
                result_item["stop_reason"] = outcome.stop_reason
            results.append(result_item)

            if check == "msa_merge_status":
                try:
                    status_text = stdout_path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    status_text = ""
                active = "程序: 已結束" not in status_text and bool(
                    re.search(
                        r"程序:\s*(?:RUNNING|執行中|正在執行|進行中)",
                        status_text,
                        re.IGNORECASE,
                    )
                )
                if outcome.exit_code != 0 or outcome.error is not None:
                    results[-1]["status"] = STATUS_UNKNOWN
                    results[-1]["detail"] = "msa_merge --status 未能成功確認匯入狀態"
                    for remaining in chosen[index + 1 :]:
                        results.append(
                            {
                                "check": remaining,
                                "status": STATUS_UNKNOWN,
                                "detail": "無法確認正式庫匯入狀態",
                                "started_at": _now(),
                                "elapsed_seconds": 0.0,
                                "read_bytes": None,
                                "cpu_seconds": None,
                                "exit_code": None,
                                "affected_prs": list(impacts.get(remaining, ())),
                            }
                        )
                    break
                if active:
                    results[-1]["status"] = STATUS_DEFERRED
                    results[-1]["detail"] = "msa_merge --status 顯示匯入程序仍在執行"
                    for remaining in chosen[index + 1 :]:
                        results.append(
                            {
                                "check": remaining,
                                "status": STATUS_DEFERRED,
                                "detail": "Owner 正在匯入，停止本輪其他檢查",
                                "started_at": _now(),
                                "elapsed_seconds": 0.0,
                                "read_bytes": 0,
                                "cpu_seconds": 0.0,
                                "exit_code": None,
                                "affected_prs": list(impacts.get(remaining, ())),
                            }
                        )
                    break
            if outcome.stop_reason is not None:
                for remaining in chosen[index + 1 :]:
                    results.append(
                        {
                            "check": remaining,
                            "status": STATUS_DEFERRED,
                            "detail": f"前一項停止：{outcome.stop_reason}",
                            "started_at": _now(),
                            "elapsed_seconds": 0.0,
                            "read_bytes": 0,
                            "cpu_seconds": 0.0,
                            "exit_code": None,
                            "affected_prs": list(impacts.get(remaining, ())),
                        }
                    )
                break

    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "started_at": _now(),
        "head_commit": current_commit,
        "source_commit": effective_commit,
        "tool_ref": tool_ref,
        "overall": _result_status(results),
        "limits": {
            "seconds": total_seconds,
            "read_bytes": total_read_cap,
            "measured_read_bytes": total_read,
        },
        "dependency_analysis_uncertain": list(uncertain),
        "changed_dependency_checks": sorted(changed_checks),
        "checks": results,
        "conclusion": _conclusion(results),
    }
    _atomic_json(run_dir / "result.json", record)
    _append_jsonl(state_dir / "history.jsonl", record)
    updated_items = dict(baseline_items)
    advanced: list[str] = []
    for result in results:
        if result.get("status") != STATUS_NORMAL:
            continue
        check = str(result["check"])
        if result.get("skipped"):
            prior_value: object = updated_items.get(check)
            if isinstance(prior_value, dict):
                prior_item = dict(cast(dict[str, Any], prior_value))
                prior_item["dependency_checked_through"] = effective_commit
                updated_items[check] = prior_item
                advanced.append(check)
            continue
        if result.get("summary") is None or result.get("exit_code") is None:
            continue
        updated_items[check] = {
            "source_commit": effective_commit,
            "dependency_checked_through": effective_commit,
            "accepted_at": _now(),
            "exit_code": result.get("exit_code"),
            "read_bytes": result.get("read_bytes"),
            "cpu_seconds": result.get("cpu_seconds"),
            "elapsed_seconds": result.get("elapsed_seconds"),
            "summary": result.get("summary"),
            "summary_sha256": result.get("summary_sha256"),
            "input_fingerprint": result.get("input_fingerprint"),
        }
        advanced.append(check)
    if advanced:
        automatic_update = dict(baseline)
        automatic_update["items"] = updated_items
        automatic_update["last_pass"] = {
            "at": _now(),
            "source_commit": effective_commit,
            "run_id": run_id,
            "checks": sorted(set(advanced)),
        }
        _atomic_json(baseline_path, automatic_update)
        _append_jsonl(
            state_dir / "baseline-events.jsonl",
            {
                "at": _now(),
                "action": "normal-pass",
                "source_commit": effective_commit,
                "run_id": run_id,
                "checks": sorted(set(advanced)),
            },
        )
    if accept_note is not None:
        new_items = dict(updated_items)
        accepted = 0
        for result in results:
            check = str(result["check"])
            if (
                result.get("summary") is None
                or result.get("exit_code") != 0
                or result.get("stopped")
                or result.get("error") is not None
            ):
                continue
            new_items[check] = {
                "source_commit": effective_commit,
                "dependency_checked_through": effective_commit,
                "accepted_at": _now(),
                "accept_note": accept_note.strip(),
                "exit_code": result.get("exit_code"),
                "read_bytes": result.get("read_bytes"),
                "cpu_seconds": result.get("cpu_seconds"),
                "elapsed_seconds": result.get("elapsed_seconds"),
                "summary": result.get("summary"),
                "summary_sha256": result.get("summary_sha256"),
                "input_fingerprint": result.get("input_fingerprint"),
            }
            accepted += 1
        if accepted == 0:
            raise SmokeError("no completed check can be accepted as a baseline")
        baseline_update = {
            "schema_version": SCHEMA_VERSION,
            "items": new_items,
            "last_acceptance": {
                "at": _now(),
                "note": accept_note.strip(),
                "source_commit": effective_commit,
                "run_id": run_id,
                "accepted_checks": accepted,
            },
        }
        _atomic_json(baseline_path, baseline_update)
        _append_jsonl(
            state_dir / "baseline-events.jsonl",
            {
                "at": _now(),
                "action": "accept-current",
                "note": accept_note.strip(),
                "source_commit": effective_commit,
                "run_id": run_id,
                "accepted_checks": accepted,
            },
        )
    return cast(dict[str, Any], json.loads(json.dumps(record, ensure_ascii=False)))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage-db", type=Path, help="small existing scratch replay database")
    parser.add_argument(
        "--ranking-db",
        type=Path,
        help="read-only APFS clone created by msa_scratch_clone_guard.py",
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        help="persistent state directory under .task-data/_scratch",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        help="repository whose official tools and revision history are checked",
    )
    parser.add_argument("--only", choices=CHECKS, action="append")
    parser.add_argument("--tool-ref", help="run the selected official tools from this git commit")
    parser.add_argument(
        "--force", action="store_true", help="run when code and inputs did not change"
    )
    parser.add_argument("--accept-current-baseline", metavar="NOTE")
    parser.add_argument("--task-code", help="task code bound to the managed replay clone")
    parser.add_argument("--max-seconds", type=float)
    parser.add_argument("--max-read-bytes", type=int)
    parser.add_argument(
        "--item-time-cap",
        action="append",
        default=[],
        metavar="CHECK=SECONDS",
    )
    parser.add_argument(
        "--item-read-cap",
        action="append",
        default=[],
        metavar="CHECK=BYTES",
    )
    parser.add_argument("--json", action="store_true", help="emit the full machine-readable record")
    return parser


def _parse_caps(
    values: Sequence[str], *, numeric: type[float] | type[int]
) -> dict[str, float] | dict[str, int]:
    parsed: dict[str, float] | dict[str, int] = {}
    for item in values:
        name, separator, raw = item.partition("=")
        if not separator or name not in CHECKS:
            raise SmokeError(f"invalid item cap: {item}")
        try:
            value = numeric(raw)
        except ValueError as exc:
            raise SmokeError(f"invalid item cap: {item}") from exc
        if value <= 0:
            raise SmokeError(f"item cap must be positive: {item}")
        parsed[name] = value
    return parsed


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    repo_root = (
        args.repo_root.expanduser().resolve()
        if args.repo_root is not None
        else Path(__file__).resolve().parents[1]
    )
    config_path = Path(__file__).resolve().parents[1] / DEFAULT_CONFIG_PATH
    state_dir = (
        args.state_dir
        if args.state_dir is not None
        else repo_root / ".task-data" / "_scratch" / "msa-main-smoke"
    )
    previous_term_handler = signal.signal(signal.SIGTERM, _signal_interrupt)
    try:
        item_time_caps = _parse_caps(args.item_time_cap, numeric=float)
        item_read_caps = _parse_caps(args.item_read_cap, numeric=int)
        record = run_smoke(
            repo_root,
            state_dir=state_dir,
            stage_db=args.stage_db,
            ranking_db=args.ranking_db,
            selected=args.only or CHECKS,
            tool_ref=args.tool_ref,
            force=args.force,
            max_seconds=args.max_seconds,
            max_read_bytes=args.max_read_bytes,
            item_time_caps=cast(Mapping[str, float], item_time_caps),
            item_read_caps=cast(Mapping[str, int], item_read_caps),
            accept_note=args.accept_current_baseline,
            task_code=args.task_code,
            config_path=config_path,
        )
    except (OSError, SmokeError, ValueError) as exc:
        record: dict[str, object] = {
            "overall": STATUS_UNKNOWN,
            "conclusion": f"無法判斷：{type(exc).__name__}: {exc}。",
            "checks": [],
        }
        if args.json:
            print(json.dumps(record, ensure_ascii=False, indent=2))
        else:
            print(record["conclusion"])
        return 2
    except KeyboardInterrupt:
        record = {
            "overall": STATUS_UNKNOWN,
            "conclusion": "無法判斷：主程序收到中斷訊號。",
            "checks": [],
        }
        if args.json:
            print(json.dumps(record, ensure_ascii=False, indent=2))
        else:
            print(record["conclusion"])
        return 130
    finally:
        signal.signal(signal.SIGTERM, previous_term_handler)
    if args.json:
        print(json.dumps(record, ensure_ascii=False, indent=2, allow_nan=False))
    else:
        for line in _format_table(cast(list[Mapping[str, object]], record["checks"])):
            print(line)
        for item in cast(list[dict[str, object]], record["checks"]):
            if item.get("differences"):
                for difference in cast(list[dict[str, str]], item.get("differences", []))[:8]:
                    print(
                        f"差異 {item['check']} {difference['field']}: "
                        f"{difference['before']} → {difference['after']}"
                    )
            prs = cast(list[str], item.get("affected_prs", []))
            if prs and item.get("status") != STATUS_NORMAL:
                print(f"相依變更 PR {item['check']}: " + ", ".join(f"#{pr}" for pr in prs))
        print(str(record["conclusion"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
