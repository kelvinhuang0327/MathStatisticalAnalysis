"""Reject official write commands from an outdated checkout."""

from __future__ import annotations

import argparse
import ast
import os
import shlex
import subprocess
import sys
from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path
from typing import TextIO

MAIN_CHECKOUT = "/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis"
MAIN_PYTHON = f"{MAIN_CHECKOUT}/.venv/bin/python"
MAIN_CHECKOUT_COMMAND = f"cd {MAIN_CHECKOUT} && {MAIN_PYTHON} tools/msa_update_main.py"
ORIGIN_MAIN = "refs/remotes/origin/main"
MERGE_PREFLIGHT_OPTIONS = {
    "--check",
    "--take-over-lineage",
    "--allow-identical-overlap",
    "--accept-activated-holds",
}
OFFICIAL_TOOL_PATHS: dict[str, tuple[str, ...]] = {
    "msa_merge": (
        "tools/msa_merge.py",
        "tools/msa_merge_runtime.py",
        "tools/msa_main_freshness.py",
        "tools/msa_merge_lineage_chain.py",
        "tools/msa_merge_lineage_decisions.py",
        "tools/msa_merge_lineage_extend.py",
        "tools/msa_merge_lineage_takeover.py",
        "tools/msa_merge_lineage_terminal.py",
        "tools/msa_merge_preflight.py",
        "tools/msa_merge_safety.py",
        "tools/msa_merge_space.py",
        "tools/msa_repair_delta.py",
        "tools/msa_run_guard.py",
        "tools/msa_scratch_clone_guard.py",
        "tools/msa_space_lease.py",
        "tools/msa_space_snapshot.py",
        "tools/msa_stale_clones.py",
    ),
    "msa_delete": (
        "tools/msa_delete.py",
        "tools/msa_stage_superseded.py",
        "tools/msa_main_freshness.py",
        "tools/msa_scratch_clone_guard.py",
        "tools/msa_space_snapshot.py",
        "tools/msa_stale_clones.py",
    ),
    "msa_backup_retention": (
        "tools/msa_backup_retention.py",
        "tools/msa_delete.py",
        "tools/msa_stage_superseded.py",
        "tools/msa_main_freshness.py",
        "tools/msa_scratch_clone_guard.py",
        "tools/msa_space_snapshot.py",
        "tools/msa_stale_clones.py",
    ),
    "msa_promote": (
        "tools/msa_promote.py",
        "tools/msa_main_freshness.py",
    ),
    "msa_backfill_resume": (
        "tools/msa_backfill_resume.py",
        "tools/msa_main_freshness.py",
    ),
    "msa_merge_marker_retire": (
        "tools/msa_merge_marker_retire.py",
        "tools/msa_main_freshness.py",
        "tools/msa_space_snapshot.py",
    ),
    "msa_space_lease": (
        "tools/msa_space_lease.py",
        "tools/msa_main_freshness.py",
        "tools/msa_run_guard.py",
        "tools/msa_space_snapshot.py",
    ),
    "msa_independent_recount": (
        "tools/msa_independent_recount.py",
        "tools/msa_independent_recount_reference.py",
        "tools/msa_stage_rank_preview.py",
        "tools/msa_main_freshness.py",
    ),
    "msa_independent_recount_reference": (
        "tools/msa_independent_recount_reference.py",
        "tools/msa_stage_rank_preview.py",
        "tools/msa_main_freshness.py",
    ),
    "msa_worktree_salvage": (
        "tools/msa_worktree_salvage.py",
        "tools/msa_delete.py",
        "tools/msa_stage_superseded.py",
        "tools/msa_stale_clones.py",
        "tools/msa_main_freshness.py",
    ),
    "msa_worktree_share_blocks": (
        "tools/msa_worktree_share_blocks.py",
        "tools/msa_delete.py",
        "tools/msa_worktree_new.py",
        "tools/msa_main_freshness.py",
    ),
    "msa_sync_draws": (
        "tools/msa_sync_draws.py",
        "tools/msa_main_freshness.py",
    ),
    "msa_weekly_cycle": (
        "tools/msa_weekly_cycle.py",
        "tools/msa_forward_next.py",
        "tools/msa_forward_structural_log.py",
        "tools/msa_sync_draws.py",
        "tools/msa_scratch_clone_guard.py",
        "tools/msa_fetch_official_draws.py",
        "tools/msa_forward_settle.py",
        "tools/msa_weekly_purchase_plan.py",
        "tools/msa_forward_weekly_report.py",
        "tools/msa_main_freshness.py",
    ),
}
TOOL_VERSION_GIT_TIMEOUT_SECONDS = 0.75
MERGE_RUNTIME_DATA_PATHS = (
    "config/holdout_boundaries.json",
    "config/strategy_source_parity.json",
    "config/strategy_parameter_sources.json",
    "src/lottolab/strategies/data/__init__.py",
    "src/lottolab/strategies/data/biglotto_full_strategy_catalog_v1.json",
)

# Repository files each tool reads at run time, besides its imported modules.
TOOL_RUNTIME_DATA_PATHS: dict[str, tuple[str, ...]] = {
    "msa_merge": MERGE_RUNTIME_DATA_PATHS,
    "msa_delete": ("tools/protected_paths.txt",),
    "msa_merge_marker_retire": ("config", "src/lottolab/strategies/data"),
    "msa_backup_retention": (),
    "msa_import_queue": MERGE_RUNTIME_DATA_PATHS,
}
# The import queue runs msa_merge, whose closure loads strategies dynamically.
MERGE_CLOSURE_TOOLS = frozenset({"msa_merge", "msa_import_queue"})
# Tools whose outdated primary checkout is judged by their own dependencies.
UNRELATED_ADVANCE_TOOL_LABELS = {
    "msa_delete": "刪除工具",
    "msa_merge_marker_retire": "標記改名工具",
    "msa_backup_retention": "備份清理工具",
    "msa_import_queue": "匯入佇列",
}


def _git(args: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=False
    )


def _version_git(args: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    """Read local Git objects with a short timeout and no remote access."""
    return subprocess.run(
        ["git", "-c", "core.fsmonitor=false", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        timeout=TOOL_VERSION_GIT_TIMEOUT_SECONDS,
    )


def _has_option(args: Sequence[str], option: str) -> bool:
    return any(argument == option or argument.startswith(f"{option}=") for argument in args)


def _version_check_is_write_action(tool_name: str, args: Sequence[str]) -> bool:
    """Classify actions before their parsers or databases are entered."""
    if tool_name == "msa_merge":
        # This mode imports stage data and records activation decisions. The
        # parser accepts --check alongside it, but that flag does not make the
        # combined action read-only.
        if "--and-activate-single-version-cohorts" in args:
            return True
        if "--check" in args or "--recover-check" in args:
            return False
        if "--clean-stale-previews" in args:
            return "--execute" in args
        return any(
            _has_option(args, flag)
            for flag in (
                "--execute",
                "--source",
                "--install-lineage-schema",
                "--activate-run",
                "--and-activate-single-version-cohorts",
            )
        )
    if tool_name == "msa_delete":
        return "--execute" in args and "--files-only-preview" not in args
    if tool_name == "msa_space_lease":
        return bool(args) and args[0] in {"acquire", "check", "release", "wait"}
    if tool_name in {"msa_backup_retention", "msa_merge_marker_retire"}:
        return "--execute" in args
    if tool_name == "msa_backfill_resume":
        return "--run" in args
    if tool_name == "msa_promote":
        required = ("--strategy", "--registration-date", "--source", "--tickets")
        return "--print-outcome-hash" not in args and all(
            _has_option(args, option) for option in required
        )
    if tool_name == "msa_independent_recount":
        return _has_option(args, "--output-dir")
    if tool_name == "msa_independent_recount_reference":
        return _has_option(args, "--output-json")
    if tool_name == "msa_worktree_salvage":
        return "--execute" in args or any(arg in {"prepare", "restore"} for arg in args)
    if tool_name == "msa_worktree_share_blocks":
        return "--execute" in args
    if tool_name == "msa_sync_draws":
        return "--execute" in args or "--apply" in args
    if tool_name == "msa_weekly_cycle":
        return "--write" in args
    return False


def _tool_version_command(main_checkout: Path, tool_name: str, args: Sequence[str]) -> str:
    python = main_checkout / ".venv" / "bin" / "python"
    command = [str(python), f"tools/{tool_name}.py", *args]
    return f"cd {shlex.quote(str(main_checkout))} && {shlex.join(command)}"


def check_official_tool_version(
    tool_name: str,
    args: Sequence[str] | None = None,
    *,
    tool_path: Path | None = None,
    main_checkout: Path | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Refuse stale official tools in linked worktrees before doing any work.

    The check compares only the selected CLI and its declared ``tools/msa_*``
    imports. It reads local Git metadata only; it never fetches or scans a tree.
    """
    if tool_name not in OFFICIAL_TOOL_PATHS:
        return 0
    # Unit tests set this via tests/unit/conftest.py without importing the
    # official tools (importing them pollutes certificate source-closure
    # checks). Only honored inside pytest and only on the production CLI
    # path (main_checkout unset); direct guard tests pass main_checkout
    # explicitly and still exercise the real check.
    if (
        main_checkout is None
        and os.environ.get("MSA_OFFICIAL_TOOL_VERSION_CHECK") == "off"
        and "PYTEST_CURRENT_TEST" in os.environ
    ):
        return 0

    output = stdout or sys.stdout
    errors = stderr or sys.stderr
    action_args = list(args if args is not None else sys.argv[1:])
    writes = _version_check_is_write_action(tool_name, action_args)
    official_checkout = Path(main_checkout or MAIN_CHECKOUT).resolve()
    source = tool_path or Path(__file__).resolve().parent.parent / "tools" / f"{tool_name}.py"
    source_path = Path(source).resolve()
    tool_checkout = source_path.parent.parent

    # The primary checkout keeps its existing freshness behavior and messages.
    if tool_checkout == official_checkout:
        return 0

    official_paths = OFFICIAL_TOOL_PATHS[tool_name]
    if tool_name == "msa_merge" and "--clean-stale-previews" in action_args and not writes:
        # This read-only mode only inspects preview files. Keep its freshness check
        # to the CLI and checker it actually runs so unrelated merge dependencies
        # do not block or slow down a preview.
        official_paths = ("tools/msa_merge.py", "tools/msa_main_freshness.py")

    try:
        compared = _version_git(
            [
                "diff",
                "--quiet",
                "--merge-base",
                "--no-ext-diff",
                "HEAD",
                ORIGIN_MAIN,
                "--",
                *official_paths,
            ],
            tool_checkout,
        )
        if compared.returncode not in {0, 1}:
            detail = compared.stderr.strip() or f"git exited {compared.returncode}"
            raise ValueError(detail)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        message = f"msa tool version warning: cannot verify {tool_name} against origin/main: {exc}."
        if writes:
            print(f"{message} Refusing write.", file=errors)
            return 2
        print(f"{message} Continuing read-only action.", file=output)
        return 0

    if compared.returncode == 0:
        return 0

    if tool_name == "msa_merge" and "--clean-stale-previews" in action_args and not writes:
        # Listing stale preview files has no write path. It may run with an older
        # merge dependency so the operator can inspect leftovers before updating.
        return 0

    command = _tool_version_command(official_checkout, tool_name, action_args)
    print(
        f"msa tool version refusal: {tool_name} or one of its tools/msa_* dependencies "
        "differs from origin/main.",
        file=errors,
    )
    print(f"Run the main checkout version with: {command}", file=errors)
    return 2


def _primary_worktree(repo_path: Path) -> tuple[Path, Path]:
    top_result = _git(["rev-parse", "--show-toplevel"], repo_path)
    if top_result.returncode != 0:
        raise ValueError(top_result.stderr.strip() or "not inside a Git worktree")
    top = Path(top_result.stdout.strip()).resolve()

    common_result = _git(
        ["rev-parse", "--path-format=absolute", "--git-common-dir"], repo_path
    )
    if common_result.returncode != 0:
        raise ValueError(common_result.stderr.strip() or "cannot find the Git common dir")
    common_dir = Path(common_result.stdout.strip()).resolve()

    worktrees = subprocess.run(
        ["git", f"--git-dir={common_dir}", "worktree", "list", "--porcelain"],
        cwd=repo_path,
        capture_output=True,
        text=True,
        check=False,
    )
    if worktrees.returncode == 0:
        for line in worktrees.stdout.splitlines():
            if line.startswith("worktree "):
                return top, Path(line.removeprefix("worktree ")).resolve()
    if common_dir.name == ".git":
        return top, common_dir.parent.resolve()
    raise ValueError("cannot identify the primary checkout from the Git common dir")


def _is_write_action(tool_name: str, args: Sequence[str]) -> bool:
    if tool_name == "msa_merge":
        return not (
            _source_check_command(args) is not None
            or set(args) == {"--install-lineage-schema", "--check"}
        )
    if tool_name in {
        "msa_delete",
        "msa_backup_retention",
        "msa_import_queue",
        "msa_merge_marker_retire",
    }:
        return "--execute" in args
    # Every valid promotion run can append a holdout check to the ledger.
    return tool_name == "msa_promote"


def _source_check_command(args: Sequence[str]) -> str | None:
    """Build a read-only source preflight command only for known arguments."""
    source: str | None = None
    enabled_options: set[str] = set()
    index = 0
    while index < len(args):
        argument = args[index]
        if argument == "--source":
            if source is not None or index + 1 >= len(args):
                return None
            source = args[index + 1]
            index += 2
            continue
        if argument.startswith("--source="):
            if source is not None:
                return None
            source = argument.partition("=")[2]
            index += 1
            continue
        if argument in MERGE_PREFLIGHT_OPTIONS:
            if argument in enabled_options:
                return None
            enabled_options.add(argument)
            index += 1
            continue
        if argument == "--check":
            index += 1
            continue
        return None

    if "--check" not in enabled_options:
        return None
    if source is None or not source or any(not character.isprintable() for character in source):
        return None
    source_path = Path(source)
    if not source_path.is_absolute() or ".." in source_path.parts:
        return None

    command = [
        MAIN_PYTHON,
        "tools/msa_merge.py",
        f"--source={source}",
        "--check",
    ]
    command.extend(
        option
        for option in (
            "--take-over-lineage",
            "--allow-identical-overlap",
            "--accept-activated-holds",
        )
        if option in enabled_options
    )
    return f"{shlex.join(['cd', MAIN_CHECKOUT])} && {shlex.join(command)}"


def _is_dynamic_import(node: ast.AST) -> bool:
    """Module loading that static analysis cannot follow.

    importlib.resources and importlib.metadata read data, not modules.
    """
    if isinstance(node, ast.Import):
        return any(alias.name in {"importlib", "importlib.util", "runpy"} for alias in node.names)
    if isinstance(node, ast.ImportFrom):
        return node.module in {"importlib", "importlib.util", "runpy"}
    return isinstance(node, ast.Name) and node.id == "__import__"


@lru_cache(maxsize=8)
def tool_dependency_paths(repo_root: str, tool_name: str) -> frozenset[str] | None:
    """Resolve a tool's Python import closure and audited runtime data files.

    The closure is derived from the code. None means it cannot be proven
    complete, so callers must keep refusing an outdated checkout.
    """
    root = Path(repo_root)
    roots = (root, root / "src")
    data_paths = TOOL_RUNTIME_DATA_PATHS.get(tool_name)
    if data_paths is None:
        return None
    pending = [root / "tools" / f"{tool_name}.py", root / "tools" / "msa_main_freshness.py"]
    found: set[Path] = set()
    # Package initializers that do not exist yet still matter when main adds them.
    initializers: set[Path] = set()
    while pending:
        unresolved = pending.pop()
        try:
            path = unresolved.resolve(strict=True)
            if not path.is_file():
                return None
        except OSError:
            return None
        if path in found:
            continue
        for base in roots:
            try:
                relative_parts = path.relative_to(base).parts
            except ValueError:
                continue
            for parent_length in range(1, len(relative_parts)):
                initializer = base.joinpath(*relative_parts[:parent_length], "__init__.py")
                initializers.add(initializer)
                try:
                    if initializer.is_file() and initializer not in found:
                        pending.append(initializer)
                except OSError:
                    return None
        found.add(path)
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            return None
        for node in ast.walk(tree):
            # msa_merge keeps PR 1233's rule; its closure loads strategies dynamically.
            if tool_name not in MERGE_CLOSURE_TOOLS and _is_dynamic_import(node):
                return None
            modules: list[str] = []
            if isinstance(node, ast.Import):
                modules.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if any(alias.name == "*" for alias in node.names):
                    return None
                if node.level:
                    current_package: tuple[str, ...] | None = None
                    for base in reversed(roots):
                        try:
                            current_package = path.relative_to(base).parts[:-1]
                            break
                        except ValueError:
                            continue
                    if current_package is None or node.level > len(current_package):
                        return None
                    prefix = current_package[: len(current_package) - node.level + 1]
                    if node.module:
                        modules.append(".".join((*prefix, *node.module.split("."))))
                    else:
                        modules.extend(
                            ".".join((*prefix, alias.name)) for alias in node.names
                        )
                elif node.module:
                    modules.append(node.module)
            for module in modules:
                # Scripts in tools/ may also import a sibling by its bare name.
                if module.startswith("msa_") and (root / "tools" / f"{module}.py").is_file():
                    module = f"tools.{module}"
                if module not in {"tools", "lottolab"} and not (
                    module.startswith("tools.") or module.startswith("lottolab.")
                ):
                    continue
                relative = Path(*module.split("."))
                resolved = False
                for base in roots:
                    candidate = base / (str(relative) + ".py")
                    package = base / relative / "__init__.py"
                    try:
                        if candidate.is_file():
                            pending.append(candidate)
                            resolved = True
                            break
                        if package.is_file():
                            pending.append(package)
                            if isinstance(node, ast.ImportFrom):
                                submodules = [
                                    base / relative / f"{alias.name}.py"
                                    for alias in node.names
                                    if alias.name != "*"
                                ]
                                subpackages = [
                                    base / relative / alias.name / "__init__.py"
                                    for alias in node.names
                                    if alias.name != "*"
                                ]
                                pending.extend(
                                    module_path
                                    for module_path in (*submodules, *subpackages)
                                    if module_path.is_file()
                                )
                            resolved = True
                            break
                        if (base / relative).is_dir() and isinstance(node, ast.ImportFrom):
                            submodules = [
                                base / relative / f"{alias.name}.py"
                                for alias in node.names
                                if alias.name != "*"
                            ]
                            existing = [
                                module_path for module_path in submodules if module_path.is_file()
                            ]
                            if existing:
                                pending.extend(existing)
                                resolved = True
                                break
                    except OSError:
                        return None
                if not resolved:
                    return None
    runtime_data = {root / relative for relative in data_paths}
    try:
        if any(not path.exists() for path in runtime_data):
            return None
    except OSError:
        return None
    listed = found if tool_name == "msa_merge" else found | initializers
    return frozenset(path.relative_to(root).as_posix() for path in listed) | frozenset(
        data_paths
    )


def merge_dependency_paths(repo_root: str) -> frozenset[str] | None:
    """Resolve msa_merge's Python import closure and audited runtime data files."""
    return tool_dependency_paths(repo_root, "msa_merge")


def tool_dependency_change_report(
    repo_path: Path, tool_name: str, *, since: str = "HEAD"
) -> tuple[int, tuple[str, ...]] | None:
    """Return dependency count and changed paths between a commit and origin/main."""
    dependency_paths = tool_dependency_paths(str(repo_path.resolve()), tool_name)
    if dependency_paths is None:
        return None
    base = _git(
        ["rev-parse", "--verify", "--end-of-options", f"{since}^{{commit}}"], repo_path
    )
    remote = _git(
        ["rev-parse", "--verify", "--end-of-options", f"{ORIGIN_MAIN}^{{commit}}"],
        repo_path,
    )
    if base.returncode != 0 or remote.returncode != 0:
        return None
    result = _git(
        [
            "diff",
            "--name-only",
            base.stdout.strip(),
            remote.stdout.strip(),
            "--",
            *sorted(dependency_paths),
        ],
        repo_path,
    )
    if result.returncode != 0:
        return None
    changed = tuple(line for line in result.stdout.splitlines() if line)
    return len(dependency_paths), changed


def merge_dependency_change_report(
    repo_path: Path, *, since: str = "HEAD"
) -> tuple[int, tuple[str, ...]] | None:
    """Return msa_merge's dependency count and changed paths."""
    return tool_dependency_change_report(repo_path, "msa_merge", since=since)


def merge_dependency_change_status(repo_path: Path, *, since: str = "HEAD") -> str:
    report = merge_dependency_change_report(repo_path, since=since)
    if report is None:
        return "無法判斷"
    _, changed_paths = report
    return "有變" if changed_paths else "沒變"


def _ref_timestamp(repo_path: Path) -> str:
    reflog = _git(["reflog", "show", "-1", "--format=%gI", ORIGIN_MAIN], repo_path)
    if reflog.returncode == 0 and reflog.stdout.strip():
        return f"{reflog.stdout.strip()} (ref reflog)"
    commit = _git(["show", "-s", "--format=%cI", ORIGIN_MAIN], repo_path)
    if commit.returncode == 0 and commit.stdout.strip():
        return f"{commit.stdout.strip()} (origin/main commit)"
    return "unavailable"


def check_main_freshness(
    tool_name: str,
    args: Sequence[str] | None = None,
    *,
    repo_path: Path | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Return 2 only when an outdated primary checkout attempts a write."""
    output = stdout or sys.stdout
    errors = stderr or sys.stderr
    action_args = list(args if args is not None else sys.argv[1:])
    writes = _is_write_action(tool_name, action_args)
    checkout = (repo_path or Path(__file__).resolve().parent.parent).resolve()

    try:
        current_worktree, primary_worktree = _primary_worktree(checkout)
    except (OSError, ValueError) as exc:
        print(f"msa freshness warning: cannot identify checkout: {exc}", file=errors)
        return 2 if writes else 0

    fetched = _git(["fetch", "origin"], current_worktree)
    if fetched.returncode != 0:
        print(
            "msa freshness warning: git fetch origin failed; using local "
            f"{ORIGIN_MAIN} (time: {_ref_timestamp(current_worktree)}). "
            f"{fetched.stderr.strip() or 'no error details'}",
            file=errors,
        )

    remote = _git(["rev-parse", "--verify", ORIGIN_MAIN], current_worktree)
    if remote.returncode != 0:
        print(
            f"msa freshness warning: {ORIGIN_MAIN} is unavailable; freshness is unknown.",
            file=errors,
        )
        return 2 if writes else 0
    remote_head = remote.stdout.strip()
    head_result = _git(["rev-parse", "HEAD"], current_worktree)
    if head_result.returncode != 0:
        print("msa freshness warning: cannot read checkout HEAD.", file=errors)
        return 2 if writes else 0
    head = head_result.stdout.strip()

    incorporated = _git(
        ["merge-base", "--is-ancestor", remote_head, head], current_worktree
    )
    if incorporated.returncode == 0:
        return 0

    behind_result = _git(
        ["rev-list", "--count", f"HEAD..{ORIGIN_MAIN}"], current_worktree
    )
    ahead_result = _git(
        ["rev-list", "--count", f"{ORIGIN_MAIN}..HEAD"], current_worktree
    )
    behind = behind_result.stdout.strip() if behind_result.returncode == 0 else "unknown"
    ahead = ahead_result.stdout.strip() if ahead_result.returncode == 0 else "unknown"

    if current_worktree != primary_worktree:
        print(
            "msa freshness warning: this worktree does not contain origin/main "
            f"(origin/main ahead by {behind} commit(s); local ahead by {ahead}).",
            file=errors,
        )
        return 0

    if writes and tool_name == "msa_merge":
        tracked_diff = _git(["diff", "--quiet", "HEAD", "--"], current_worktree)
        dependency_report = merge_dependency_change_report(current_worktree)
        if (
            fetched.returncode == 0
            and tracked_diff.returncode == 0
            and ahead == "0"
            and behind.isdigit()
            and int(behind) > 0
            and dependency_report is not None
            and not dependency_report[1]
        ):
            dependency_count, _ = dependency_report
            print(
                "msa_merge stale import allowed: "
                f"main 落後 {behind} 個提交; 相依檔 {dependency_count} 個; 沒變。",
                file=output,
            )
            return 0

    label = UNRELATED_ADVANCE_TOOL_LABELS.get(tool_name)
    changed_dependencies = ""
    if writes and label is not None:
        tracked_diff = _git(["diff", "--quiet", "HEAD", "--"], current_worktree)
        report = tool_dependency_change_report(current_worktree, tool_name)
        if report is None:
            changed_dependencies = f"無法判斷{label}的相依檔。"
        elif report[1]:
            changed_dependencies = f"{label}的相依檔有變：{'、'.join(report[1])}"  # noqa: RUF001
        elif fetched.returncode != 0:
            changed_dependencies = "git fetch origin 失敗，無法確認最新的 origin/main。"  # noqa: RUF001
        elif tracked_diff.returncode != 0:
            changed_dependencies = "主 checkout 有已追蹤檔案的修改。"
        elif ahead == "0" and behind.isdigit() and int(behind) > 0:
            print(f"main 前進 {behind} 個提交，與{label}無關", file=output)  # noqa: RUF001
            return 0

    message = (
        "msa freshness warning: the main checkout does not contain origin/main "
        f"(origin/main ahead by {behind} commit(s); local ahead by {ahead}). "
        f"Run: {MAIN_CHECKOUT_COMMAND}"
    )
    source_check = _source_check_command(action_args) if tool_name == "msa_merge" else None
    if source_check is not None and not writes:
        dependency_status = merge_dependency_change_status(current_worktree)
        print(message, file=output)
        print(
            f"msa_merge readonly check: origin/main ahead by {behind} commit(s); "
            f"msa_merge dependency files: {dependency_status}.",
            file=output,
        )
        if dependency_status != "沒變":
            print(
                "This result cannot be used as an intake basis; sync the main checkout "
                "and rerun the check.",
                file=output,
            )
        return 0
    if writes and tool_name == "msa_merge":
        source_check = _source_check_command([*action_args, "--check"])
        if source_check is not None:
            message += (
                "\nAfter the update completes, rerun the read-only source preflight with: "
                f"{source_check}"
            )
    print(message, file=errors if writes else output)
    if changed_dependencies:
        print(changed_dependencies, file=errors)
    if writes:
        print("refusing write because the main checkout is outdated", file=errors)
        return 2
    return 0


def main(
    argv: Sequence[str] | None = None,
    *,
    repo_path: Path | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Report msa_merge dependency changes since a commit without changing Git state."""
    output = stdout or sys.stdout
    errors = stderr or sys.stderr
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--since", required=True, help="commit to compare with origin/main")
    args = parser.parse_args(argv)
    checkout = (repo_path or Path(__file__).resolve().parent.parent).resolve()
    report = merge_dependency_change_report(checkout, since=args.since)
    if report is None:
        print("msa_main_freshness: cannot determine msa_merge dependency changes.", file=errors)
        return 2
    dependency_count, changed_paths = report
    print(f"origin/main 相依檢查起點: {args.since}", file=output)
    print(f"相依檔案數: {dependency_count}", file=output)
    if changed_paths:
        print("狀態: 有變", file=output)
        print("變更檔案:", file=output)
        for path in changed_paths:
            print(path, file=output)
        return 3
    print("狀態: 沒變", file=output)
    print("變更檔案: 無", file=output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
