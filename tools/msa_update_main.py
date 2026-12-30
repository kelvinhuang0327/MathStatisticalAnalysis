#!/usr/bin/env python3
"""Fast-forward the primary checkout to origin/main after safety checks."""

from __future__ import annotations

import fcntl
import json
import os
import re
import select
import shlex
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TextIO, cast

DEFAULT_CONFIRMATION_TIMEOUT_SECONDS = 10 * 60
DEFAULT_REMOVE_LIMIT = 25
REMOVE_SCAN_WORKERS = 64
REMOVE_RECENT_USE_WORKERS = 8


def send_macos_notification(message: str) -> None:
    """Load the shared notification helper in package and direct-script modes."""
    if __package__:
        from .msa_merge_runtime import send_macos_notification as send_notification
    else:
        try:
            from msa_merge_runtime import send_macos_notification as send_notification
        except ModuleNotFoundError as exc:
            if exc.name != "msa_merge_runtime":
                raise
            from tools.msa_merge_runtime import send_macos_notification as send_notification
    send_notification(message)


def _run(args: Sequence[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, check=False)


def _git(args: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return _run(["git", *args], cwd=cwd)


def find_main_checkout(script_path: Path | None = None) -> Path:
    """Find the primary worktree by following this checkout's common Git dir."""
    script = (script_path or Path(__file__)).resolve()
    repo_hint = script.parent.parent if script.is_file() else script
    common = _git(["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=repo_hint)
    if common.returncode != 0:
        raise ValueError(common.stderr.strip() or "cannot find the Git common dir")
    common_dir = Path(common.stdout.strip()).resolve()
    listing = _run(
        ["git", f"--git-dir={common_dir}", "worktree", "list", "--porcelain"],
        cwd=repo_hint,
    )
    if listing.returncode == 0:
        for line in listing.stdout.splitlines():
            if line.startswith("worktree "):
                return Path(line.removeprefix("worktree ")).resolve()
    if common_dir.name == ".git":
        return common_dir.parent.resolve()
    raise ValueError("cannot identify the primary checkout from the Git common dir")


def _is_inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True


def _process_kind(comm: str, command_line: str) -> str | None:
    executable_names = [Path(comm).name.lower()]
    command_executable = command_line.split(maxsplit=1)
    if command_executable:
        executable_names.append(Path(command_executable[0]).name.lower())
    if any(
        re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", executable) for executable in executable_names
    ):
        return "python"
    names = {Path(token).name.lower() for token in command_line.split()[:3]}
    if "pytest" in names or any(name.startswith("pytest-") for name in names):
        return "pytest"
    if "uvicorn" in names or any(name.startswith("uvicorn-") for name in names):
        return "uvicorn"
    return None


def _parse_ps_column(output: str) -> dict[int, str]:
    values: dict[int, str] = {}
    for line in output.splitlines():
        fields = line.strip().split(maxsplit=1)
        if not fields:
            continue
        try:
            pid = int(fields[0])
        except ValueError:
            continue
        values[pid] = fields[1] if len(fields) == 2 else ""
    return values


@dataclass(frozen=True)
class ProcessAssessment:
    pid: int
    kind: str
    category: str
    reason: str
    files: tuple[str, ...] = ()
    legacy_blocked: bool = False
    elapsed: str = ""
    import_tool: str = ""


def _import_tool(command: str, cwd: Path | None, root: Path) -> str:
    """Only recognize the Python entry point, never a script mentioned as data."""
    if "msa_import_queue" not in command and "msa_merge" not in command:
        return ""
    script, module, detail = _script_and_module(command, cwd or root)
    if detail == "cannot parse process command":
        return ""
    tokens = shlex.split(command)
    if any(
        arg.split("=")[0] in {"--clone-target", "--check", "--status", "--help"} for arg in tokens
    ):
        return ""
    for name in ("msa_import_queue", "msa_merge"):
        if module == f"tools.{name}" and cwd == root:
            args = tokens[tokens.index("-m") + 2 :]
        elif script == root / "tools" / f"{name}.py":
            entry = next(
                (i for i, arg in enumerate(tokens) if Path(arg).name == f"{name}.py"), None
            )
            if entry is None:
                return ""
            args = tokens[entry + 1 :]
        else:
            continue
        if name == "msa_import_queue" and args[:1] == ["run"]:
            return name
        if name == "msa_merge" and "--execute" in args:
            return name
    return ""


def _process_environment_value(output: str) -> str | None:
    matches = re.findall(r"(?:^|\s)PYTHONPATH=([^\s]+)", output)
    if not matches:
        return ""
    match = re.search(r"(?:^|\s)PYTHONPATH=([^\s]+)", output)
    assert match is not None
    if "\\" in match.group(1):
        return None
    return matches[-1]


def _parse_cwd_listing(output: str) -> dict[int, Path]:
    paths: dict[int, Path] = {}
    current_pid: int | None = None
    for line in output.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            current_pid = int(line[1:])
        elif line.startswith("n") and current_pid is not None:
            paths[current_pid] = Path(line[1:])
    return paths


def _ancestor_checkouts(path: Path, checkouts: set[Path]) -> set[Path]:
    try:
        candidate = path.resolve()
    except OSError:
        return set()
    matches: set[Path] = set()
    for parent in (candidate, *candidate.parents):
        if parent in checkouts:
            matches.add(parent)
    return matches


def _module_file(module: str, roots: Sequence[Path]) -> Path | None:
    if not module or not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", module):
        return None
    relative = Path(*module.split("."))
    for root in roots:
        for candidate in (root / relative.with_suffix(".py"), root / relative / "__init__.py"):
            if candidate.is_file():
                return candidate.resolve()
    return None


def _pth_project_path(main_checkout: Path, executable: str) -> Path | None:
    executable_path = Path(executable).resolve()
    venv = main_checkout / ".venv"
    if not _is_inside(executable_path, venv):
        return None
    site_packages = venv / "lib"
    try:
        pth_files = sorted(site_packages.glob("python*/site-packages/lottolab.pth"))
    except OSError:
        return None
    for pth_file in pth_files:
        try:
            lines = pth_file.read_text(encoding="utf-8").splitlines()
        except OSError:
            return None
        for raw in lines:
            value = raw.strip()
            if not value or value.startswith("#") or value.startswith("import "):
                continue
            path = Path(value)
            if not path.is_absolute():
                path = pth_file.parent / path
            return path.resolve()
    return None


def _script_and_module(command_line: str, cwd: Path) -> tuple[Path | None, str | None, str]:
    try:
        tokens = shlex.split(command_line)
    except ValueError:
        return None, None, "cannot parse process command"
    if not tokens:
        return None, None, "process command is empty"
    script: Path | None = None
    module: str | None = None
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token == "--app-dir" and index + 1 < len(tokens):
            index += 2
            continue
        if token == "-m" and index + 1 < len(tokens):
            module = tokens[index + 1]
            break
        if token == "-c":
            source = tokens[index + 1] if index + 1 < len(tokens) else ""
            imports = re.findall(r"(?:^|[;\n])\s*(?:from|import)\s+([A-Za-z_]\w*)", source)
            dynamic = re.search(r"import_module|__import__|exec\s*\(|eval\s*\(", source)
            if imports and not dynamic and all(name in sys.stdlib_module_names for name in imports):
                return None, None, "inline code imports standard-library modules only"
            return None, None, "inline Python source; imported files cannot be enumerated"
        if token.startswith("-"):
            index += 1
            continue
        candidate = Path(token)
        if candidate.suffix == ".py" or "/" in token or candidate.exists():
            script = candidate if candidate.is_absolute() else cwd / candidate
            return script.resolve(), None, "script path resolved from process cwd"
        break
    return None, module, "module invocation" if module else "entry point is not identifiable"


def classify_process(
    pid: int,
    kind: str,
    command_line: str,
    main_checkout: Path,
    cwd: Path | None,
    pythonpath: str | None,
    *,
    block_working_directory: bool = False,
) -> ProcessAssessment:
    root = main_checkout.resolve()
    if cwd is None:
        return ProcessAssessment(pid, kind, "不明", "無法讀取工作目錄")
    if block_working_directory and _is_inside(cwd, root):
        return ProcessAssessment(
            pid, kind, "在用主 checkout 的程式", f"工作目錄在主 checkout: {cwd.resolve()}"
        )
    script, module, detail = _script_and_module(command_line, cwd)
    if pythonpath is None:
        return ProcessAssessment(pid, kind, "不明", "無法讀取 PYTHONPATH; " + detail)
    roots = [Path(item).resolve() for item in pythonpath.split(os.pathsep) if item]
    roots.append(cwd.resolve())
    executable = command_line.split(maxsplit=1)[0] if command_line else ""
    pth_path = _pth_project_path(root, executable) if not pythonpath else None
    if pth_path is not None:
        roots.append(pth_path)

    if script is not None:
        if _is_inside(script, root):
            return ProcessAssessment(
                pid,
                kind,
                "在用主 checkout 的程式",
                f"腳本實際路徑在主 checkout: {script}",
                (str(script),),
            )
        if _is_inside(script, root.parent):
            if any(_is_inside(path, root) for path in roots):
                return ProcessAssessment(
                    pid,
                    kind,
                    "在用主 checkout 的程式",
                    f"腳本在其他工作樹,Python 搜尋路徑包含主 checkout: {script}",
                    (str(script),),
                )
            if pth_path is not None and _is_inside(pth_path, root):
                return ProcessAssessment(
                    pid,
                    kind,
                    "在用主 checkout 的程式",
                    f"主 checkout 的 lottolab.pth 指向 {pth_path}",
                    (str(script), str(pth_path)),
                )
            return ProcessAssessment(
                pid,
                kind,
                "只用到虛擬環境或資料夾路徑",
                f"腳本在其他工作樹,PYTHONPATH 未指向主 checkout: {script}",
                (str(script),),
            )
        if any(_is_inside(path, root) for path in roots):
            return ProcessAssessment(
                pid, kind, "在用主 checkout 的程式", f"Python 搜尋路徑包含主 checkout; {detail}"
            )
        if pth_path is not None and _is_inside(pth_path, root):
            return ProcessAssessment(
                pid,
                kind,
                "在用主 checkout 的程式",
                f"未設 PYTHONPATH,lottolab.pth 後備路徑為 {pth_path}",
                (str(pth_path),),
            )
        return ProcessAssessment(
            pid,
            kind,
            "只用到虛擬環境或資料夾路徑",
            f"可辨識的腳本不在主 checkout,Python 搜尋路徑也不在主 checkout: {script}",
            (str(script),),
        )

    if kind == "uvicorn":
        try:
            tokens = shlex.split(command_line)
        except ValueError:
            tokens = []
        for index, token in enumerate(tokens[:-1]):
            if token == "--app-dir":
                app_dir = Path(tokens[index + 1])
                if not app_dir.is_absolute():
                    app_dir = cwd / app_dir
                app_dir = app_dir.resolve()
                if _is_inside(app_dir, root):
                    return ProcessAssessment(
                        pid,
                        kind,
                        "不明",
                        f"uvicorn --app-dir 指向主 checkout: {app_dir}; app module 檔案無法列出",
                    )
                return ProcessAssessment(
                    pid,
                    kind,
                    "只用到虛擬環境或資料夾路徑",
                    f"uvicorn --app-dir 不在主 checkout: {app_dir}",
                    (str(app_dir),),
                )

    if module is not None:
        module_path = _module_file(module, roots)
        if module_path is not None and _is_inside(module_path, root):
            via_pth = pth_path is not None and _is_inside(module_path, pth_path)
            origin = f" via lottolab.pth ({pth_path})" if via_pth else ""
            return ProcessAssessment(
                pid,
                kind,
                "在用主 checkout 的程式",
                f"-m {module} 解析為主 checkout 檔案 {module_path}{origin}",
                (str(module_path),),
            )
        if module_path is not None:
            return ProcessAssessment(
                pid,
                kind,
                "只用到虛擬環境或資料夾路徑",
                f"-m {module} 解析為 {module_path};未載入主 checkout 檔案",
                (str(module_path),),
            )
        if any(_is_inside(path, root) for path in roots) or (
            pth_path is not None and _is_inside(pth_path, root)
        ):
            return ProcessAssessment(
                pid, kind, "不明", f"-m {module} 搜尋路徑涵蓋主 checkout,但無法確認實際模組檔"
            )
        return ProcessAssessment(
            pid, kind, "只用到虛擬環境或資料夾路徑", f"-m {module} 搜尋路徑沒有主 checkout"
        )

    if detail == "inline code imports standard-library modules only":
        return ProcessAssessment(pid, kind, "只用到虛擬環境或資料夾路徑", detail)
    if detail == "inline Python source; imported files cannot be enumerated":
        if any(_is_inside(path, root) for path in roots) or (
            pth_path is not None and _is_inside(pth_path, root)
        ):
            return ProcessAssessment(
                pid, kind, "不明", "inline Python 搜尋路徑涵蓋主 checkout,匯入檔案無法列出"
            )
        return ProcessAssessment(
            pid, kind, "只用到虛擬環境或資料夾路徑", "inline Python 搜尋路徑沒有主 checkout"
        )
    if pth_path is not None and _is_inside(pth_path, root):
        return ProcessAssessment(
            pid,
            kind,
            "在用主 checkout 的程式",
            f"未設 PYTHONPATH,lottolab.pth 後備路徑為 {pth_path}",
            (str(pth_path),),
        )
    if "uvicorn" in kind and cwd.resolve() == root:
        return ProcessAssessment(
            pid, kind, "不明", "uvicorn 在主 checkout 工作目錄,無法確認 app module 實際來源"
        )
    return ProcessAssessment(pid, kind, "不明", f"無法列出實際載入檔案; {detail}")


def inspect_processes_by_checkout(
    checkouts: Sequence[Path],
) -> dict[Path, list[ProcessAssessment]]:
    """Classify relevant processes against several checkouts from one ps scan."""
    roots = tuple(dict.fromkeys(path.resolve() for path in checkouts))
    found_by_root: dict[Path, list[ProcessAssessment]] = {root: [] for root in roots}
    if not roots:
        return found_by_root
    scan_root = roots[0]
    process_names = _run(["ps", "-axo", "pid=,comm="], cwd=scan_root)
    if process_names.returncode != 0:
        raise OSError(process_names.stderr.strip() or "cannot inspect running processes")
    command_lines = _run(["ps", "-axo", "pid=,args="], cwd=scan_root)
    if command_lines.returncode != 0:
        raise OSError(command_lines.stderr.strip() or "cannot inspect running processes")
    elapsed_lines = _run(["ps", "-axo", "pid=,etime="], cwd=scan_root)
    if elapsed_lines.returncode != 0:
        raise OSError(elapsed_lines.stderr.strip() or "cannot inspect process elapsed time")
    names_by_pid = _parse_ps_column(process_names.stdout)
    commands_by_pid = _parse_ps_column(command_lines.stdout)
    elapsed_by_pid = _parse_ps_column(elapsed_lines.stdout)
    own_pid = os.getpid()
    if own_pid not in names_by_pid or own_pid not in commands_by_pid:
        raise OSError("cannot parse process listing: current process is missing")
    candidates: dict[int, tuple[str, str]] = {}
    for pid, command_line in commands_by_pid.items():
        if pid == os.getpid():
            continue
        comm = names_by_pid.get(pid, "")
        kind = _process_kind(comm, command_line)
        if kind is None:
            continue
        candidates[pid] = (kind, command_line)
    if not candidates:
        return found_by_root
    process_ids = ",".join(str(pid) for pid in candidates)
    environment_lines = _run(["ps", "eww", "-p", process_ids], cwd=scan_root)
    if environment_lines.returncode != 0:
        raise OSError(environment_lines.stderr.strip() or "cannot inspect process environments")
    cwd_listing = _run(["lsof", "-a", "-d", "cwd", "-Fn", "-p", process_ids], cwd=scan_root)
    if cwd_listing.returncode not in {0, 1}:
        raise OSError(cwd_listing.stderr.strip() or "cannot inspect process working directories")
    cwd_by_pid = _parse_cwd_listing(cwd_listing.stdout)
    environment_by_pid = _parse_ps_column(environment_lines.stdout)
    root_set = set(roots)
    for pid, (kind, command_line) in candidates.items():
        elapsed = elapsed_by_pid.get(pid)
        if not elapsed:
            continue  # The process ended after the command snapshot.
        cwd = cwd_by_pid.get(pid)
        environment_line = environment_by_pid.get(pid)
        pythonpath = (
            None if environment_line is None else _process_environment_value(environment_line)
        )
        if cwd is None or pythonpath is None:
            relevant_roots = roots
        else:
            script, module, detail = _script_and_module(command_line, cwd)
            related_paths = [Path(item) for item in pythonpath.split(os.pathsep) if item]
            related_paths.append(cwd)
            if script is not None:
                related_paths.append(script)
            tokens = shlex.split(command_line) if detail != "cannot parse process command" else []
            if tokens and ("/" in tokens[0] or Path(tokens[0]).is_absolute()):
                related_paths.append(Path(tokens[0]))
            if module is not None:
                module_roots = [
                    Path(item).resolve() for item in pythonpath.split(os.pathsep) if item
                ]
                module_roots.append(cwd.resolve())
                module_path = _module_file(module, module_roots)
                if module_path is not None:
                    related_paths.append(module_path)
            for index, token in enumerate(tokens[:-1]):
                if token == "--app-dir":
                    app_dir = Path(tokens[index + 1])
                    related_paths.append(app_dir if app_dir.is_absolute() else cwd / app_dir)
            relevant: set[Path] = set()
            for related_path in related_paths:
                relevant.update(_ancestor_checkouts(related_path, root_set))
            relevant_roots = tuple(root for root in roots if root in relevant)
        for root in relevant_roots:
            assessment = classify_process(
                pid,
                kind,
                command_line,
                root,
                cwd,
                pythonpath,
                block_working_directory=True,
            )
            assessment = replace(
                assessment, elapsed=elapsed,
                import_tool=_import_tool(command_line, cwd, root) if kind == "python" else "",
            )
            legacy_blocked = (cwd is not None and _is_inside(cwd, root)) or (
                str(root) in command_line
            )
            found_by_root[root].append(replace(assessment, legacy_blocked=legacy_blocked))
    return found_by_root


def inspect_processes(main_checkout: Path) -> list[ProcessAssessment]:
    """Classify Python, pytest, and uvicorn processes using checkout code."""
    return inspect_processes_by_checkout((main_checkout,))[main_checkout.resolve()]


def list_relevant_processes(main_checkout: Path) -> list[str]:
    """Return only processes that use or may use files from the primary checkout."""
    return [
        f"pid={item.pid} type={item.kind} 類別={item.category} 理由={item.reason}"
        for item in inspect_processes(main_checkout)
        if item.category != "只用到虛擬環境或資料夾路徑"
    ]


def compare_process_files(
    assessments: list[ProcessAssessment], main_checkout: Path, changed_files: Sequence[str]
) -> list[ProcessAssessment]:
    changed = set(changed_files)
    root = main_checkout.resolve()
    compared: list[ProcessAssessment] = []
    for item in assessments:
        if item.category != "在用主 checkout 的程式":
            compared.append(item)
            continue
        if not item.files:
            compared.append(
                replace(item, category="不明", reason=item.reason + "; 無法列出實際載入檔案")
            )
            continue
        relative_files: list[str] = []
        for raw_path in item.files:
            path = Path(raw_path)
            if not path.is_file() or not _is_inside(path, root):
                relative_files = []
                break
            relative_files.append(path.resolve().relative_to(root).as_posix())
        if not relative_files:
            compared.append(
                replace(item, category="不明", reason=item.reason + "; 實際載入檔案無法完整列出")
            )
            continue
        matches = sorted(set(relative_files) & changed)
        if matches:
            compared.append(
                replace(item, reason=item.reason + "; 本次更新有改動: " + ", ".join(matches))
            )
        else:
            compared.append(
                replace(
                    item,
                    category="只用到虛擬環境或資料夾路徑",
                    reason=item.reason
                    + "; 比對更新檔案: "
                    + ", ".join(sorted(set(relative_files)))
                    + "; 本次更新未改動",
                )
            )
    return compared


def _git_output(args: Sequence[str], main_checkout: Path) -> str:
    result = _git(args, main_checkout)
    if result.returncode != 0:
        raise ValueError(result.stderr.strip() or f"git {' '.join(args)} failed")
    return result.stdout.strip()


def _clean_checkout(main_checkout: Path) -> bool:
    status = _git(
        [
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "status",
            "--porcelain",
            "--untracked-files=all",
            "-z",
        ],
        main_checkout,
    )
    if status.returncode != 0:
        print(
            f"refusing fast-forward: cannot inspect main checkout: {status.stderr.strip()}",
            file=sys.stderr,
        )
        return False
    entries = _parse_porcelain_status(status.stdout)
    if entries:
        print(
            "refusing fast-forward: main checkout has modified or untracked files; "
            "no changes were made",
            file=sys.stderr,
        )
        all_found = True
        sources: list[tuple[str, str] | None] = []
        for state, relative in entries:
            source = _committed_content_source(main_checkout, relative)
            sources.append(source)
            if source is None:
                all_found = False
                content = "內容只在這裡 (沒有 ref 可還原)"
            else:
                commit, branch = source
                content = f"內容已在提交 {commit[:12]} (分支 {branch})"
            print(f"  {relative}: 狀態 {state}; {content}", file=sys.stderr)
        if all_found:
            print("Safe restore commands (content matches a reachable commit):", file=sys.stderr)
            for (_state, relative), source in zip(entries, sources, strict=True):
                assert source is not None
                commit, _branch = source
                print(
                    f"  git restore --source={commit[:12]} -- {shlex.quote(relative)}",
                    file=sys.stderr,
                )
        else:
            print(
                "No restore or deletion commands printed because at least one file has "
                "content only here.",
                file=sys.stderr,
            )
        return False
    return True


def _parse_porcelain_status(output: str) -> list[tuple[str, str]]:
    """Parse NUL-delimited porcelain status, including paths with whitespace."""
    entries: list[tuple[str, str]] = []
    fields = output.split("\0")
    index = 0
    while index < len(fields):
        field = fields[index]
        index += 1
        if not field:
            continue
        if len(field) < 4:
            continue
        state, path = field[:2], field[3:]
        entries.append((state, path))
        if "R" in state or "C" in state:
            index += 1
    return entries


def _committed_content_source(main_checkout: Path, relative: str) -> tuple[str, str] | None:
    path = main_checkout / relative
    if path.is_file():
        hashed = _git(["hash-object", "--no-filters", "--", relative], main_checkout)
        blob = hashed.stdout.strip() if hashed.returncode == 0 else ""
    else:
        indexed = _git(["rev-parse", f"HEAD:{relative}"], main_checkout)
        blob = indexed.stdout.strip() if indexed.returncode == 0 else ""
    if not blob:
        return None
    commits = _git(["log", "--all", "--format=%H", "--", relative], main_checkout)
    if commits.returncode != 0:
        return None
    for commit in commits.stdout.splitlines():
        committed_blob = _git(["rev-parse", "--verify", f"{commit}:{relative}"], main_checkout)
        if committed_blob.returncode != 0 or committed_blob.stdout.strip() != blob:
            continue
        branches = _git(
            ["branch", "-a", "--contains", commit, "--format=%(refname:short)"], main_checkout
        )
        branch = next(
            (line.strip() for line in branches.stdout.splitlines() if line.strip()),
            "<reachable ref>",
        )
        return commit, branch
    return None


def _can_fast_forward(main_checkout: Path) -> bool:
    try:
        head = _git_output(["rev-parse", "HEAD"], main_checkout)
        remote = _git_output(["rev-parse", "--verify", "refs/remotes/origin/main"], main_checkout)
    except ValueError as exc:
        print(f"refusing fast-forward: {exc}; no changes were made", file=sys.stderr)
        return False
    result = _git(["merge-base", "--is-ancestor", head, remote], main_checkout)
    if result.returncode == 0:
        return True
    print(
        "refusing fast-forward: main checkout HEAD is not an ancestor of origin/main; "
        "no changes were made",
        file=sys.stderr,
    )
    return False


def _pending_update(main_checkout: Path, target: str) -> tuple[int, list[str]] | None:
    commit_count = int(
        _git_output(["rev-list", "--count", f"HEAD..{target}"], main_checkout)
    )
    if commit_count == 0:
        return None
    changed_files = _git_output(
        ["diff", "--name-only", "HEAD", target], main_checkout
    ).splitlines()
    return commit_count, changed_files


def _print_pending_update(
    pending_update: tuple[int, list[str]], stdout: TextIO, *, warn_processes: bool = True
) -> None:
    commit_count, changed_files = pending_update
    category_files: dict[str, list[str]] = {
        "src/": [],
        "tools/": [],
        "tests/": [],
        "docs/": [],
        "其他": [],
    }
    for filename in changed_files:
        category = next(
            (name for name in ("src/", "tools/", "tests/", "docs/") if filename.startswith(name)),
            "其他",
        )
        category_files[category].append(filename)

    print(
        f"Pending origin/main updates: commits={commit_count} changed_files={len(changed_files)}",
        file=stdout,
    )
    print("Changed files by top-level directory:", file=stdout)
    for category, filenames in category_files.items():
        print(f"  {category}: {len(filenames)}", file=stdout)

    for category in ("src/", "其他"):
        filenames = category_files[category]
        if not filenames:
            continue
        print(f"  {category} files (up to 20):", file=stdout)
        for filename in filenames[:20]:
            print(f"    {filename}", file=stdout)
        if len(filenames) > 20:
            print(f"    ... and {len(filenames) - 20} more", file=stdout)

    if not warn_processes:
        return
    src_count = len(category_files["src/"])
    if src_count:
        print(
            f"src/ 有 {src_count} 個檔案改動：背景程序之後若載入新模組，"  # noqa: RUF001
            "可能混用新舊程式碼",
            file=stdout,
        )
    else:
        print(
            "src/ 未改動：列出的程序不會載入新的 lottolab 程式碼",  # noqa: RUF001
            file=stdout,
        )


def _parse_worktrees(output: str) -> list[dict[str, str | bool]]:
    worktrees: list[dict[str, str | bool]] = []
    current: dict[str, str | bool] = {}
    for line in output.splitlines():
        if not line:
            if current:
                worktrees.append(current)
                current = {}
            continue
        key, _, value = line.partition(" ")
        if key == "locked":
            current["locked"] = True
        elif key == "prunable":
            current["prunable"] = True
        elif key in {"worktree", "HEAD"}:
            current[key] = value
    if current:
        worktrees.append(current)
    return worktrees


def _recent_merge_second_parents(main_checkout: Path) -> set[str]:
    main_ref = "refs/remotes/origin/main"
    cutoff = int((datetime.now(UTC) - timedelta(days=30)).timestamp())
    merges = _git_output(
        ["log", "--merges", f"--since=@{cutoff}", "--format=%ct %H %P", main_ref],
        main_checkout,
    )
    second_parents: set[str] = set()
    for line in merges.splitlines():
        fields = line.split()
        if len(fields) < 4:
            continue
        try:
            commit_time = int(fields[0])
        except ValueError:
            continue
        if commit_time >= cutoff:
            second_parents.add(fields[3])

    return second_parents


def _load_msa_delete_module() -> Any:
    if __package__:
        from . import msa_delete
    else:
        tools_dir = Path(__file__).resolve().parent
        if not (tools_dir / "msa_delete.py").is_file():
            raise ImportError(f"cannot find {tools_dir / 'msa_delete.py'}")
        sys.path.insert(0, str(tools_dir.parent))
        from tools import msa_delete
    return msa_delete


def _merged_clean_worktrees(main_checkout: Path, *, workers: int = 1) -> list[Path]:
    del workers  # Safety and worktree state are assessed once by msa_delete's batch scan.
    listing = _git_output(["worktree", "list", "--porcelain"], main_checkout)
    # A worktree is merged whenever its HEAD is reachable from origin/main.
    # Looking only at recent merge second parents misses mainline HEADs and
    # older merged commits, which can remain parked indefinitely.
    merged_commits = set(_git_output(["rev-list", "origin/main"], main_checkout).splitlines())
    primary = main_checkout.resolve()
    candidates: list[Path] = []
    for record in _parse_worktrees(listing):
        raw_path = record.get("worktree")
        head = record.get("HEAD")
        if not isinstance(raw_path, str) or not isinstance(head, str):
            continue
        path = Path(raw_path).resolve()
        if path == primary:
            continue
        if not path.is_dir():
            continue
        if record.get("locked") or record.get("prunable"):
            continue
        if head not in merged_commits:
            continue
        candidates.append(path)
    return sorted(candidates, key=str)


def _worktree_groups(main_checkout: Path, candidates: list[Path]) -> dict[str, list[Path]]:
    """Split recently merged branch tips from older/mainline parked worktrees."""
    second_parents = _recent_merge_second_parents(main_checkout)
    records = _parse_worktrees(_git_output(["worktree", "list", "--porcelain"], main_checkout))
    heads: dict[Path, str] = {}
    for record in records:
        raw_path = record.get("worktree")
        head = record.get("HEAD")
        if isinstance(raw_path, str) and isinstance(head, str):
            heads[Path(raw_path).resolve()] = head
    groups: dict[str, list[Path]] = {"branch-tip": [], "parked-merged": []}
    for path in candidates:
        group = "branch-tip" if heads.get(path) in second_parents else "parked-merged"
        groups[group].append(path)
    return groups


def _write_reclaim_list(main_checkout: Path, candidates: list[Path]) -> Path:
    reclaim_root = main_checkout / ".task-data" / "_scratch" / "post-merge-reclaim"
    reclaim_root.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    output_dir = reclaim_root / timestamp
    output_dir.mkdir(exist_ok=False)
    listing = output_dir / "worktrees-delete.txt"
    listing.write_text("".join(f"{path}\n" for path in candidates), encoding="utf-8")
    return listing


def _print_reclaim_hint(main_checkout: Path, stdout: TextIO) -> None:
    preview_started = time.monotonic()
    candidates = _merged_clean_worktrees(main_checkout)
    discovery_seconds = time.monotonic() - preview_started
    if not candidates:
        print("Reclaim hint: candidates=0; no clean merged worktrees are eligible.", file=stdout)
        return
    msa_delete = _load_msa_delete_module()
    runtime = msa_delete.default_runtime()
    command_runner = runtime.command_runner or msa_delete._default_command_runner
    open_pr_query = [
        "gh",
        "pr",
        "list",
        "--state",
        "open",
        "--json",
        "headRefName",
        "--limit",
        "1000",
    ]
    open_pr_result: subprocess.CompletedProcess[str] | None = None
    open_pr_result_at = 0.0
    open_pr_lock = threading.Lock()

    def run_preview_command(
        argv: list[str], *, cwd: Path | None = None, timeout: int = 30
    ) -> subprocess.CompletedProcess[str]:
        nonlocal open_pr_result, open_pr_result_at
        if argv == open_pr_query:
            with open_pr_lock:
                result = open_pr_result
                if (
                    result is None
                    or time.monotonic() - open_pr_result_at
                    >= msa_delete.PROTECTION_SNAPSHOT_MAX_AGE_SECONDS
                ):
                    result = command_runner(argv, cwd=cwd, timeout=timeout)
                    open_pr_result = result
                    open_pr_result_at = time.monotonic()
                return result
        return command_runner(argv, cwd=cwd, timeout=timeout)

    # This hint is advisory; its separate Owner command runs msa_delete again
    # and performs fresh checks after confirmation.
    runtime = replace(runtime, command_runner=run_preview_command)
    manager = msa_delete.DeleteManager(runtime, msa_delete._capture_execution_guard(runtime))
    manager._batch_cache_enabled = True
    manager._superseded_batch = list(candidates)
    manager._collect_protections()
    manager._processes_using_worktree(candidates[0])
    setup_seconds = time.monotonic() - preview_started - discovery_seconds
    allowed: list[Path] = []
    estimated_bytes: dict[Path, int | None] = {}
    blocked: dict[str, int] = {}
    process_snapshot = manager._worktree_process_assessments
    recent_candidates: list[Path] = []
    for path in candidates:
        if process_snapshot is not None and process_snapshot.get(path.resolve()):
            blocked["程序使用中"] = blocked.get("程序使用中", 0) + 1
        else:
            recent_candidates.append(path)
    manager.prepare_recent_conversation_paths([str(path) for path in recent_candidates])

    def assess(path: Path) -> Any:
        return msa_delete.assess_recent_use(manager, str(path))

    with ThreadPoolExecutor(
        max_workers=max(1, min(REMOVE_RECENT_USE_WORKERS, len(recent_candidates)))
    ) as executor:
        assessments = list(executor.map(assess, recent_candidates))
    recent_seconds = time.monotonic() - preview_started - discovery_seconds - setup_seconds
    idle: list[Path] = []
    for path, assessment in zip(recent_candidates, assessments, strict=True):
        manager.cache_recent_use_assessment(str(path), assessment)
        if assessment.recent or assessment.error:
            category = "24 小時內使用" if assessment.recent else "無法確認近期使用狀態"
            blocked[category] = blocked.get(category, 0) + 1
        else:
            idle.append(path)
    with ThreadPoolExecutor(max_workers=REMOVE_SCAN_WORKERS) as executor:
        def evaluate_reclaim_hint(path: Path) -> Any:
            return manager.evaluate(str(path), reclaim_hint=True)

        decisions = list(executor.map(evaluate_reclaim_hint, idle))
    decision_seconds = (
        time.monotonic() - preview_started - discovery_seconds - setup_seconds - recent_seconds
    )
    for path, decision in zip(idle, decisions, strict=True):
        if decision.allowed:
            allowed.append(path)
            estimated_bytes[path] = decision.size_bytes
        else:
            reason = decision.reason
            if "未提交" in reason or "dirty" in reason.lower():
                category = "未提交改動"
            elif "未推送" in reason:
                category = "未推送提交"
            elif "近期" in reason or "最近" in reason:
                category = "24 小時內使用"
            elif "程序" in reason or "PID" in reason:
                category = "程序使用中"
            elif "任務" in reason or "工作" in reason or "holder" in reason.lower():
                category = "任務/重工作引用"
            elif "保護" in reason:
                category = "受保護路徑"
            else:
                category = "其他安全檢查"
            blocked[category] = blocked.get(category, 0) + 1
    size_seconds = 0.0
    unknown_count = sum(size is None for size in estimated_bytes.values())
    listing = _write_reclaim_list(main_checkout, allowed) if allowed else None
    root = main_checkout.resolve()
    groups = _worktree_groups(main_checkout, allowed)
    size_by_path = {path: size or 0 for path, size in estimated_bytes.items()}
    print(
        f"Reclaim hint: candidates={len(allowed)} branch-tip={len(groups['branch-tip'])} "
        f"estimated_bytes={sum(size_by_path[path] for path in groups['branch-tip'])} "
        f"parked-merged={len(groups['parked-merged'])} "
        f"estimated_bytes={sum(size_by_path[path] for path in groups['parked-merged'])} "
        f"blocked={sum(blocked.values())} size_unknown={unknown_count}",
        file=stdout,
    )
    print(f"Blocked reasons: {blocked or 'none'}", file=stdout)
    print(
        "提示大小使用 apparent-size 估算 (含目錄項與區塊取整); Owner 確認後會重新完整量測。",
        file=stdout,
    )
    print(
        f"Preview timing: discovery={discovery_seconds:.2f}s setup={setup_seconds:.2f}s "
        f"recent={recent_seconds:.2f}s decisions={decision_seconds:.2f}s "
        f"private-size={size_seconds:.2f}s total={time.monotonic() - preview_started:.2f}s",
        file=stdout,
    )
    if listing is not None:
        command = " ".join(
            [
                shlex.quote(str(root / ".venv/bin/python")),
                "-B",
                shlex.quote(str(root / "tools/msa_delete.py")),
                "--execute",
                "--from-list",
                shlex.quote(str(listing.resolve())),
            ]
        )
        print(f"List: {listing.resolve()}", file=stdout)
        print(f"Owner command: {command}", file=stdout)
        print(
            "msa_delete 會在 y 前重新預覽，被擋的項目會自動略過；執行期間不要合併 PR；"  # noqa: RUF001
            "y 要在同一分頁輸入。",
            file=stdout,
        )


def _safe_print_reclaim_hint(main_checkout: Path, stdout: TextIO) -> None:
    try:
        _print_reclaim_hint(main_checkout, stdout)
    except Exception as exc:
        print(f"WARN: reclaim hint failed: {exc}", file=sys.stderr)


def _hint_only(main_checkout: Path | None, stdout: TextIO) -> int:
    if main_checkout is None:
        try:
            main_checkout = find_main_checkout()
        except Exception as exc:
            print(f"WARN: reclaim hint failed: {exc}", file=sys.stderr)
            return 0
    _safe_print_reclaim_hint(main_checkout, stdout)
    return 0


class _ConfirmationInput:
    """Pass the confirmation through and note free space when it arrives."""

    def __init__(self, stream: TextIO, volume: Path) -> None:
        self.stream = stream
        self.volume = volume
        self.free_at_confirmation: int | None = None

    def isatty(self) -> bool:
        return self.stream.isatty()

    def readline(self) -> str:
        line = self.stream.readline()
        self.free_at_confirmation = shutil.disk_usage(self.volume).free
        return line


def _ranked_by_private_size(msa_delete: Any, candidates: list[Path]) -> list[tuple[Path, Any]]:
    with ThreadPoolExecutor(max_workers=REMOVE_SCAN_WORKERS) as executor:
        sizes = list(executor.map(msa_delete.measure_private_size, candidates))
    return sorted(
        zip(candidates, sizes, strict=True),
        key=lambda item: (-(item[1].bytes or 0), str(item[0])),
    )


def _remove_merged_locked(
    msa_delete: Any,
    main_checkout: Path,
    runtime: Any,
    guard: Any,
    *,
    limit: int,
    stdin: TextIO,
    stdout: TextIO,
) -> None:
    candidates = _merged_clean_worktrees(main_checkout, workers=REMOVE_SCAN_WORKERS)
    if not candidates:
        print("沒有已合併且乾淨的工作樹可移除。", file=stdout)
        return
    print(f"檢查已合併且乾淨的工作樹: {len(candidates)} 棵...", file=stdout, flush=True)

    # Same judgments as an msa_delete preview: shared protection data may be
    # reused here, and every item is checked again after the confirmation.
    manager = msa_delete.DeleteManager(runtime, guard)
    manager._batch_cache_enabled = True
    names = [str(path) for path in candidates]
    manager._superseded_batch = list(candidates)
    targets: list[str] = []
    decisions: list[Any] = []
    blocked = 0
    blocked_reasons: dict[str, int] = {}

    def assess(name: str) -> Any:
        return msa_delete.assess_recent_use(manager, name)

    def judge(item: tuple[Path, Any]) -> Any:
        return manager.evaluate(str(item[0]))

    # These scans only read, and none of them removes anything. Collect the
    # process inventory once, then avoid recent-use and size scans for blocked
    # worktrees. The recheck after the confirmation stays one at a time.
    manager._collect_protections()
    manager._processes_using_worktree(candidates[0])
    process_snapshot = manager._worktree_process_assessments
    recent_candidates: list[tuple[Path, str]] = []
    for path, name in zip(candidates, names, strict=True):
        if process_snapshot is not None and process_snapshot.get(path.resolve()):
            blocked += 1
            blocked_reasons["程序使用中"] = blocked_reasons.get("程序使用中", 0) + 1
        else:
            recent_candidates.append((path, name))
    with ThreadPoolExecutor(max_workers=REMOVE_SCAN_WORKERS) as executor:
        manager.prepare_recent_conversation_paths([name for _, name in recent_candidates])
        assessments = executor.map(assess, (name for _, name in recent_candidates))
        idle: list[Path] = []
        for (path, name), assessment in zip(recent_candidates, assessments, strict=True):
            manager.cache_recent_use_assessment(name, assessment)
            # Recently used ones are certain to be blocked: do not measure them.
            if assessment.recent or assessment.error:
                blocked += 1
                category = "24 小時內使用" if assessment.recent else "無法確認近期使用狀態"
                blocked_reasons[category] = blocked_reasons.get(category, 0) + 1
            else:
                idle.append(path)
        ranked = _ranked_by_private_size(msa_delete, idle)
        for start in range(0, len(ranked), REMOVE_SCAN_WORKERS):
            if len(targets) >= limit:
                break
            group = ranked[start : start + REMOVE_SCAN_WORKERS]
            judged = executor.map(judge, group)
            for (path, size), decision in zip(group, judged, strict=True):
                if len(targets) >= limit:
                    break
                target = str(path)
                manager.private_sizes[target] = size
                result = "PREVIEW_ONLY" if decision.allowed else "BLOCKED"
                if manager.record(decision, result) == 2:
                    print("WARN: 刪除紀錄寫入失敗; 沒有移除任何工作樹", file=sys.stderr)
                    return
                if decision.allowed:
                    targets.append(target)
                    decisions.append(decision)
                else:
                    blocked += 1
                    reason = decision.reason
                    category = (
                        "未提交改動" if "未提交" in reason else
                        "未推送提交" if "未推送" in reason else
                        "24 小時內使用" if "近期" in reason or "最近" in reason else
                        "程序使用中" if "程序" in reason or "PID" in reason else
                        "受保護路徑" if "保護" in reason else
                        "任務/重工作引用" if "任務" in reason or "holder" in reason.lower() else
                        "其他安全檢查"
                    )
                    blocked_reasons[category] = blocked_reasons.get(category, 0) + 1

    if not targets:
        print(f"沒有可移除的工作樹 (安全判斷擋下 {blocked} 棵)。", file=stdout)
        print(f"擋下原因: {blocked_reasons or '無'}", file=stdout)
        return

    files: dict[tuple[int, int], int] = {}
    for target in targets:
        files.update(manager.private_sizes[target].files or {})
    print(
        f"可移除 {len(targets)} 棵 (一次最多 {limit} 棵; 本次檢查另擋下 {blocked} 棵), "
        f"預期至少釋出 {msa_delete._format_size(sum(files.values()))}",
        file=stdout,
    )
    groups = _worktree_groups(main_checkout, [Path(target) for target in targets])
    group_bytes: dict[str, int] = {"branch-tip": 0, "parked-merged": 0}
    for group_name, group_paths in groups.items():
        group_bytes[group_name] = sum(
            sum(
                cast(
                    dict[tuple[int, int], int],
                    manager.private_sizes[str(path)].files or {},
                ).values()
            )
            for path in group_paths
        )
    print(
        f"類別: 近期分支終點 {len(groups['branch-tip'])} 棵 / "
        f"{msa_delete._format_size(group_bytes['branch-tip'])}; "
        f"停在已合併提交 {len(groups['parked-merged'])} 棵 / "
        f"{msa_delete._format_size(group_bytes['parked-merged'])}; "
        f"擋下原因: {blocked_reasons or '無'}",
        file=stdout,
    )
    print("獨占空間前 10 大:", file=stdout)
    for target in targets[:10]:
        size = manager.private_sizes[target].bytes
        print(f"  {msa_delete._format_size(size)}  {target}", file=stdout)

    listing = _write_reclaim_list(main_checkout, [Path(target) for target in targets])
    print(f"List: {listing}", file=stdout)
    snapshot, _ = msa_delete._snapshot_target_list(listing)
    manager._batch_cache_enabled = False
    manager._superseded_hashes.clear()
    confirmation = _ConfirmationInput(stdin, main_checkout)
    try:
        msa_delete._execute_batch(
            manager, listing, snapshot, targets, decisions, confirmation, stdout
        )
    finally:
        removed = sum(1 for target in targets if not os.path.lexists(target))
        before = confirmation.free_at_confirmation
        released = 0 if before is None else shutil.disk_usage(main_checkout).free - before
        listed = _git_output(["worktree", "list", "--porcelain"], main_checkout)
        linked = len(_parse_worktrees(listed))
        print(
            f"實際移除 {removed} 棵; df 可用量差值 {released:+d} B; "
            f"已合併且乾淨的還剩 {len(candidates) - removed} 棵, "
            f"工作樹共剩 {linked - 1} 棵",
            file=stdout,
        )


def _remove_merged_worktrees(
    main_checkout: Path, *, limit: int, stdin: TextIO, stdout: TextIO
) -> None:
    msa_delete = _load_msa_delete_module()
    runtime = msa_delete.default_runtime()
    action = ["--execute", "--from-list"]
    if msa_delete.check_official_tool_version(
        "msa_delete",
        action,
        tool_path=Path(msa_delete.__file__),
        stdout=stdout,
        stderr=stdout,
    ):
        return
    guard = msa_delete._capture_execution_guard(runtime)
    if msa_delete.check_main_freshness(
        "msa_delete", action, repo_path=main_checkout, stdout=stdout, stderr=stdout
    ):
        return
    runtime.log_root.mkdir(parents=True, exist_ok=True)
    lock_path = runtime.log_root / "msa_delete.execute.lock"
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("另一份 msa_delete --execute 正在執行; 這次不移除工作樹。", file=stdout)
            return
        lock_file.seek(0)
        lock_file.truncate()
        lock_file.write(f"pid={os.getpid()}, 開始時間={datetime.now(UTC).isoformat()}")
        lock_file.flush()
        previous = os.environ.get("GIT_OPTIONAL_LOCKS")
        os.environ["GIT_OPTIONAL_LOCKS"] = "0"
        try:
            _remove_merged_locked(
                msa_delete,
                main_checkout,
                runtime,
                guard,
                limit=limit,
                stdin=stdin,
                stdout=stdout,
            )
        finally:
            if previous is None:
                os.environ.pop("GIT_OPTIONAL_LOCKS", None)
            else:
                os.environ["GIT_OPTIONAL_LOCKS"] = previous


def _after_update(
    main_checkout: Path,
    *,
    remove_limit: int | None,
    no_reclaim_hint: bool,
    stdin: TextIO,
    stdout: TextIO,
) -> None:
    """Run the optional cleanup or the hint; neither changes the update result."""
    if remove_limit is not None and stdin.isatty() and stdout.isatty():
        try:
            _remove_merged_worktrees(main_checkout, limit=remove_limit, stdin=stdin, stdout=stdout)
        except KeyboardInterrupt:
            print("WARN: worktree removal interrupted", file=sys.stderr)
        except Exception as exc:
            print(f"WARN: worktree removal failed: {exc}", file=sys.stderr)
    elif not no_reclaim_hint:
        _safe_print_reclaim_hint(main_checkout, stdout)


def _format_confirmation_timeout(timeout_seconds: int) -> str:
    minutes, seconds = divmod(timeout_seconds, 60)
    if minutes and seconds:
        return f"{minutes} 分鐘 {seconds} 秒 ({timeout_seconds} 秒)"
    if minutes:
        return f"{minutes} 分鐘 ({timeout_seconds} 秒)"
    return f"{seconds} 秒"


def _read_confirmation_line(stdin: TextIO, timeout_seconds: int) -> str | None:
    """Wait at most the requested time for one line from a real terminal."""
    try:
        descriptor = stdin.fileno()
    except (AttributeError, OSError, ValueError):
        # In-memory streams are used by unit tests and callers that inject an
        # already-buffered answer. The CLI uses sys.stdin, which has a file descriptor.
        return stdin.readline()

    readable, _, _ = select.select([descriptor], [], [], timeout_seconds)
    if not readable:
        return None
    return stdin.readline()


@dataclass(frozen=True)
class ImportStatus:
    pid: int
    tool: str
    started: str
    phase: str
    progress: str
    written: str
    elapsed: str = field(compare=False)

    @property
    def must_wait(self) -> bool:
        return self.phase in {"RUNNING", "寫入中"} or self.written != "否"


def _process_start_token(pid: int) -> str:
    # Same lstart format, locale and time zone as msa_import_queue._process_start_token.
    result = subprocess.run(
        ["ps", "-p", str(pid), "-o", "lstart="],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
        env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
    )
    if result.returncode or not result.stdout.strip():
        raise ValueError("無法核對程序啟動時間")
    return result.stdout.strip()


def _read_status(file: Path) -> dict[str, Any]:
    value = json.loads(file.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or type(cast(dict[str, Any], value).get("pid")) is not int:
        raise ValueError("匯入狀態格式錯誤")
    return cast(dict[str, Any], value)


def _queue_status(runs: Path, pid: int, started: str) -> tuple[str, str, str]:
    # latest.json is not written until RUNNING. Several preflights can coexist.
    matches: list[dict[str, Any]] = []
    for directory in runs.iterdir():
        if not re.fullmatch(r"[0-9a-f]{32}", directory.name):
            continue
        state = _read_status(directory / "state.json")
        if state["pid"] != pid or state.get("pid_start") != started:
            continue
        if state.get("run_id") != directory.name:
            raise ValueError("匯入批次不符")
        matches.append(state)
    if len(matches) != 1:
        raise ValueError("找不到唯一符合 PID 和啟動時間的狀態")
    state = matches[0]
    phase, total, current = state.get("phase"), state.get("total_items"), state.get("current_item")
    if phase not in ("PREFLIGHT", "WAITING_OWNER", "WAITING_SPACE", "RUNNING"):
        raise ValueError("無法確認匯入階段")
    if (
        type(total) is not int
        or total < 1
        or (current is not None and (type(current) is not int or not 1 <= current <= total))
    ):
        raise ValueError("匯入份數錯誤")
    items = state.get("items")
    if not isinstance(items, list):
        raise ValueError("匯入項目格式錯誤")
    entries = cast(list[Any], items)
    if len(entries) != total and not (phase == "PREFLIGHT" and not entries):
        raise ValueError("匯入項目不完整")
    written = "否"
    for item in entries:
        if not isinstance(item, dict):
            raise ValueError("無法判斷寫入狀態")
        label = cast(dict[str, Any], item).get("state")
        if label in ("完成", "已寫入，待整批檢查"):  # noqa: RUF001
            written = "是"
        elif label == "進行中":
            if written == "否":
                written = "進行中 (尚未確認)"
        elif label not in ("等空間", "未開始"):
            raise ValueError("無法判斷寫入狀態")
    if phase in {"PREFLIGHT", "WAITING_OWNER"} and (current is not None or written != "否"):
        raise ValueError("匯入階段與寫入狀態不符")
    if phase == "WAITING_SPACE" and current is None:
        raise ValueError("等待空間的份數不明")
    if current is not None and current > 1 and written != "是":
        raise ValueError("無法核實先前寫入狀態")
    progress = f"{current}/{total}" if current else f"尚未開始 (共 {total} 份)"
    return phase, progress, written


def _import_status(root: Path, process: ProcessAssessment) -> ImportStatus:
    scratch = root / ".task-data" / "_scratch"
    pid = process.pid
    started = _process_start_token(pid)
    if process.import_tool == "msa_import_queue":
        phase, progress, written = _queue_status(scratch / "msa-import-queue/runs", pid, started)
    else:
        # Single merges record stage entry, not pid_start. A newer process
        # cannot own a status written before it started.
        state = _read_status(scratch / "msa_merge_status/latest.json")
        entered = datetime.fromisoformat(state["entered_at"])
        birth = datetime.strptime(started, "%a %b %d %H:%M:%S %Y").replace(tzinfo=UTC)
        if state["pid"] != pid or entered < birth or entered > datetime.now(UTC):
            raise ValueError("單檔狀態與程序啟動時間不符")
        phase = state.get("stage")
        if phase not in ("預覽中", "等 y", "寫入中"):
            raise ValueError("無法確認單檔匯入階段")
        progress = "1/1"
        written = "進行中 (尚未確認)" if phase == "寫入中" else "否"
    return ImportStatus(
        pid, process.import_tool, started, phase, progress, written, process.elapsed
    )


def _import_dependencies(root: Path, *, queue: bool) -> tuple[frozenset[str], bool]:
    if __package__:
        from . import msa_main_freshness as freshness
    else:
        import msa_main_freshness as freshness
    merge = freshness.merge_dependency_paths(str(root))
    # Retention imports msa_delete. Its other imports (including the late
    # project_database_paths import) and the queue's are in these two closures.
    delete = freshness.tool_dependency_paths(str(root), "msa_delete")
    if not merge or not delete:
        raise ValueError("無法列出匯入相依檔")
    # _post_merge_reclaim_hint launches both tools in fresh interpreters.
    required = {
        "tools/msa_backup_retention.py",
        "tools/msa_scratch_clone_guard.py",
        "src/lottolab/infrastructure/persistence/project_database_paths.py",
    }
    if queue:
        required.add("tools/msa_import_queue.py")
    if not all((root / name).is_file() for name in required):
        raise ValueError("匯入相依檔不完整")
    # strategy_descriptors uses iter_modules/import_module, including new files.
    dependencies = (
        merge
        | delete
        | required
        | {
            "src/lottolab/application/strategy_descriptors",
            "src/lottolab/strategies/adapters",
        }
    )
    return dependencies, "msa_backup_retention" in freshness.UNRELATED_ADVANCE_TOOL_LABELS


def _check_imports(
    root: Path, imports: list[ImportStatus], before: str, target: str, stdout: TextIO
) -> bool:
    queue = any(item.tool == "msa_import_queue" for item in imports)
    try:
        deps, permits_stale = _import_dependencies(root, queue=queue)
        result = _git(
            ["diff", "--no-renames", "--name-only", "-z", before, target, "--", *sorted(deps)], root
        )
        if result.returncode:
            raise ValueError("無法比對匯入相依檔")
        changed = [name for name in result.stdout.split("\0") if name]
    except (ImportError, OSError, ValueError, RuntimeError) as exc:
        print(f"等匯入結束。無法確認相依檔 ({exc})", file=stdout)
        return False
    if changed:
        if any(item.must_wait for item in imports):
            print("等匯入結束。已進入寫入流程。", file=stdout)
        else:
            windows = "、".join(f"{item.tool}.py (PID {item.pid})" for item in imports)
            print(f"先停止匯入再更新。請回到 {windows} 的終端機取消匯入。", file=stdout)
        print("匯入相依檔有變: " + "、".join(changed), file=stdout)
        return False
    print("可以更新。匯入相依檔沒變。", file=stdout)
    if queue:
        if permits_stale:
            print("不更新也不會因本次 main 前進而停在清舊備份。", file=stdout)
        else:
            print("不更新時清舊備份會因 main 落後而停止 (freshness 退出 2)。", file=stdout)
    else:
        print("單檔匯入只預覽舊備份。不更新不會停在清舊備份。", file=stdout)
    return True


def _confirm_idle_processes(
    main_checkout: Path,
    stdin: TextIO,
    stdout: TextIO,
    *,
    assessments: list[ProcessAssessment],
    pending_update: tuple[int, list[str]],
    has_import: bool,
    confirmation_timeout_seconds: int = DEFAULT_CONFIRMATION_TIMEOUT_SECONDS,
) -> bool:
    changed_files = pending_update[1]
    assessments = compare_process_files(assessments, main_checkout, changed_files)
    blockers = [item for item in assessments if item.category != "只用到虛擬環境或資料夾路徑"]
    counts = {
        "在用主 checkout 的程式": sum(
            item.category == "在用主 checkout 的程式" for item in assessments
        ),
        "只用到虛擬環境或資料夾路徑": sum(
            item.category == "只用到虛擬環境或資料夾路徑" for item in assessments
        ),
        "不明": sum(item.category == "不明" for item in assessments),
    }
    print(
        f"真的在用 {counts['在用主 checkout 的程式']} 個、"
        f"無關 {counts['只用到虛擬環境或資料夾路徑']} 個、"
        f"不明 {counts['不明']} 個",
        file=stdout,
    )
    for item in assessments:
        print(
            f"  pid={item.pid} type={item.kind} 類別={item.category} 理由={item.reason}",
            file=stdout,
        )
    if not blockers and not has_import:
        return True
    print("Processes using the main checkout:", file=stdout)
    _print_pending_update(pending_update, stdout, warn_processes=bool(blockers))
    if not stdin.isatty() or not stdout.isatty():
        print(
            "refusing fast-forward: an interactive terminal is required to continue",
            file=sys.stderr,
        )
        return False
    timeout_text = _format_confirmation_timeout(confirmation_timeout_seconds)
    try:
        send_macos_notification(
            "主 checkout 有 origin/main 更新; 請回終端機確認,"
            f"最多等待 {timeout_text}。"
        )
    except Exception as exc:
        print(f"WARN: confirmation notification failed: {exc}", file=sys.stderr)
    print(
        "Continue with fast-forward? [y/N] "
        f"(最多等待 {timeout_text}; 逾時拒絕) ",
        end="",
        file=stdout,
        flush=True,
    )
    try:
        response = _read_confirmation_line(stdin, confirmation_timeout_seconds)
    except (KeyboardInterrupt, OSError, ValueError) as exc:
        detail = "interrupted" if isinstance(exc, KeyboardInterrupt) else "input failed"
        print(
            f"refusing fast-forward: confirmation {detail}; no changes were made",
            file=sys.stderr,
        )
        return False
    if response is None:
        print(
            "refusing fast-forward: confirmation timed out after "
            f"{timeout_text}; no changes were made",
            file=sys.stderr,
        )
        return False
    if not response:
        print(
            "refusing fast-forward: confirmation ended at EOF; no changes were made",
            file=sys.stderr,
        )
        return False
    return response.strip() == "y"


def main(
    argv: Sequence[str] | None = None,
    *,
    script_path: Path | None = None,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    confirmation_timeout_seconds: int = DEFAULT_CONFIRMATION_TIMEOUT_SECONDS,
) -> int:
    input_stream = stdin or sys.stdin
    output_stream = stdout or sys.stdout
    arguments = list(argv or ())
    usage = (
        "usage: msa_update_main.py [-h] [--no-reclaim-hint | --reclaim-hint-only] "
        "[--remove-merged [--remove-limit N]] "
        "[--confirmation-timeout-seconds SECONDS] "
        "(default: 600 seconds / 10 minutes)"
    )
    timeout_positions = [
        index
        for index, argument in enumerate(arguments)
        if argument == "--confirmation-timeout-seconds"
    ]
    parse_error: str | None = None
    if len(timeout_positions) > 1:
        parse_error = "error: --confirmation-timeout-seconds may be supplied only once"
    elif timeout_positions:
        timeout_index = timeout_positions[0]
        if timeout_index + 1 >= len(arguments):
            parse_error = "error: --confirmation-timeout-seconds requires a positive integer"
        else:
            raw_timeout = arguments[timeout_index + 1]
            try:
                confirmation_timeout_seconds = int(raw_timeout)
            except ValueError:
                confirmation_timeout_seconds = 0
            if (
                confirmation_timeout_seconds <= 0
                or str(confirmation_timeout_seconds) != raw_timeout
            ):
                parse_error = "error: --confirmation-timeout-seconds requires a positive integer"
            else:
                del arguments[timeout_index : timeout_index + 2]
    remove_limit: int | None = None
    if parse_error is None and "--remove-limit" in arguments:
        limit_index = arguments.index("--remove-limit")
        raw_limit = arguments[limit_index + 1] if limit_index + 1 < len(arguments) else ""
        if not re.fullmatch(r"[1-9][0-9]*", raw_limit):
            parse_error = "error: --remove-limit requires a positive integer"
        elif "--remove-merged" not in arguments:
            parse_error = "error: --remove-limit requires --remove-merged"
        else:
            remove_limit = int(raw_limit)
            del arguments[limit_index : limit_index + 2]
    if "--remove-merged" in arguments and remove_limit is None:
        remove_limit = DEFAULT_REMOVE_LIMIT
    no_reclaim_hint = "--no-reclaim-hint" in arguments
    reclaim_hint_only = "--reclaim-hint-only" in arguments
    if parse_error is not None:
        print(parse_error, file=sys.stderr)
        print(usage, file=sys.stderr)
        return 2
    if arguments:
        if len(arguments) == 1 and arguments[0] in {"-h", "--help"}:
            print(usage, file=output_stream)
            return 0
        unknown = [
            argument
            for argument in arguments
            if argument
            not in {"--no-reclaim-hint", "--reclaim-hint-only", "--remove-merged"}
        ]
        if (
            unknown
            or len(arguments) != len(set(arguments))
            or (reclaim_hint_only and (no_reclaim_hint or remove_limit is not None))
        ):
            message = (
                f"error: unrecognized arguments: {' '.join(unknown)}"
                if unknown
                else "error: reclaim hint options cannot be combined or repeated"
            )
            print(message, file=sys.stderr)
            print(usage, file=sys.stderr)
            return 2

    if reclaim_hint_only:
        try:
            main_checkout = find_main_checkout(script_path)
        except Exception as exc:
            print(f"WARN: reclaim hint failed: {exc}", file=sys.stderr)
            return 0
        return _hint_only(main_checkout, output_stream)

    try:
        main_checkout = find_main_checkout(script_path)
    except (OSError, ValueError) as exc:
        print(f"refusing fast-forward: cannot find main checkout: {exc}", file=sys.stderr)
        return 1

    if not _clean_checkout(main_checkout):
        return 1
    if not _can_fast_forward(main_checkout):
        return 1
    before = _git_output(["rev-parse", "HEAD"], main_checkout)
    approved: tuple[str, list[ImportStatus]] | None = None
    while True:
        fetched = _git(["fetch", "origin"], main_checkout)
        if fetched.returncode != 0:
            print(
                f"refusing fast-forward: git fetch origin failed: {fetched.stderr.strip()}",
                file=sys.stderr,
            )
            return 1
        if not _clean_checkout(main_checkout) or not _can_fast_forward(main_checkout):
            return 1
        try:
            target = _git_output(
                ["rev-parse", "--verify", "refs/remotes/origin/main"], main_checkout
            )
            pending_update = _pending_update(main_checkout, target)
        except ValueError as exc:
            print(f"refusing fast-forward: {exc}; no changes were made", file=sys.stderr)
            return 1
        if pending_update is None:
            print(f"已是最新: HEAD={before} origin/main={target}", file=output_stream)
            _after_update(
                main_checkout,
                remove_limit=remove_limit,
                no_reclaim_hint=no_reclaim_hint,
                stdin=input_stream,
                stdout=output_stream,
            )
            return 0

        assessments = inspect_processes(main_checkout)
        imports: list[ImportStatus] = []
        for process in sorted(assessments, key=lambda item: item.pid):
            if not process.import_tool:
                continue
            try:
                imports.append(_import_status(main_checkout, process))
            except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
                print(
                    f"PID {process.pid} {process.import_tool}.py 階段無法核實 ({exc})。"
                    "等匯入結束。",
                    file=output_stream,
                )
                return 1
        # Re-read the process identity and phase after every confirmation.
        # Bind approval to the exact commit, never a moving remote ref.
        if approved == (target, imports):
            if _git_output(["rev-parse", "HEAD"], main_checkout) != before:
                print("主 checkout 的 HEAD 已改變。請重新執行更新。", file=sys.stderr)
                return 1
            break
        for item in imports:
            print(
                f"正式匯入 PID {item.pid} 階段 {item.phase} 進度 {item.progress} "
                f"已執行 {item.elapsed} 已寫入 {item.written} ({item.tool}.py)",
                file=output_stream,
            )
        if imports and not _check_imports(main_checkout, imports, before, target, output_stream):
            return 1
        if not _confirm_idle_processes(
            main_checkout,
            input_stream,
            output_stream,
            assessments=[item for item in assessments if not item.import_tool],
            pending_update=pending_update,
            has_import=bool(imports),
            confirmation_timeout_seconds=confirmation_timeout_seconds,
        ):
            return 1
        if not _clean_checkout(main_checkout) or not _can_fast_forward(main_checkout):
            return 1
        approved = target, imports

    merged = _git(["merge", "--ff-only", target], main_checkout)
    if merged.returncode != 0:
        print(
            f"fast-forward failed: {merged.stderr.strip() or merged.stdout.strip()}",
            file=sys.stderr,
        )
        return 1
    after = _git_output(["rev-parse", "HEAD"], main_checkout)
    changed = _git(["diff", "--name-only", before, after], main_checkout)
    if changed.returncode != 0:
        print(
            f"fast-forward completed, but changed-file count failed: {changed.stderr.strip()}",
            file=sys.stderr,
        )
        return 1
    changed_count = len([line for line in changed.stdout.splitlines() if line])
    print(
        f"Fast-forward complete: before={before} after={after} changed_files={changed_count}",
        file=output_stream,
    )
    _after_update(
        main_checkout,
        remove_limit=remove_limit,
        no_reclaim_hint=no_reclaim_hint,
        stdin=input_stream,
        stdout=output_stream,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
