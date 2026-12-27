#!/usr/bin/env python3
"""Claude Code and Codex PreToolUse guard for protected MSA operations."""

from __future__ import annotations

import json
import os
import re
import shlex
import stat
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

DELETE_COMMANDS = {"rm", "rmdir", "mv", "trash"}
SHELL_COMMANDS = {"bash", "sh", "zsh", "dash", "ksh"}
DB_PATH_RE = re.compile(
    r"(?i)(?:file:)?(?:[a-z0-9_~.$-]+/)*data/databases/"
    r"[a-z0-9_~./-]+\.(?:sqlite3|db)(?:\?[a-z0-9_=&%+-]*)?"
)
MODE_RO_RE = re.compile(r"(?:^|[?&])mode=ro(?:&|$)", re.IGNORECASE)
ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
WRAPPER_VALUE_OPTIONS = {
    "sudo": {
        "-u",
        "--user",
        "-g",
        "--group",
        "-h",
        "--host",
        "-p",
        "--prompt",
        "-C",
        "--close-from",
        "-D",
        "--chdir",
        "-R",
        "--chroot",
        "-T",
        "--command-timeout",
        "-r",
        "--role",
        "-t",
        "--type",
    },
    "env": {"-u", "--unset", "-C", "--chdir"},
    "xargs": {"-I", "--replace", "-n", "--max-args", "-d", "--delimiter", "-P", "--max-procs"},
}
GIT_VALUE_OPTIONS = {
    "-C",
    "-c",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--config-env",
    "--exec-path",
}
GIT_BOOLEAN_OPTIONS = {
    "--no-pager",
    "--paginate",
    "--no-replace-objects",
    "--literal-pathspecs",
    "--glob-pathspecs",
    "--noglob-pathspecs",
    "--no-optional-locks",
}
PUSH_VALUE_OPTIONS = {"-o", "--push-option", "--receive-pack", "--exec"}


def _is_within(path: Path, base: Path) -> bool:
    return path == base or base in path.parents


def _split_commands(command: str) -> list[list[str]]:
    lexer = shlex.shlex(
        command.replace("\r\n", "\n").replace("\n", " ; "), posix=True, punctuation_chars=";&|()"
    )
    lexer.whitespace_split = True
    lexer.commenters = "#"
    tokens = list(lexer)
    segments: list[list[str]] = []
    current: list[str] = []
    separators = {";", "&&", "||", "|", "&", "(", ")", ";;", ";&", "|&"}
    for token in tokens:
        if token in separators:
            if current:
                segments.append(current)
                current = []
        else:
            current.append(token)
    if current:
        segments.append(current)
    return segments


def _unwrap(tokens: Sequence[str]) -> tuple[str | None, list[str]]:
    args = list(tokens)
    index = 0
    while index < len(args) and ASSIGNMENT_RE.match(args[index]):
        index += 1
    while index < len(args):
        name = Path(args[index]).name
        if name not in {"sudo", "command", "builtin", "nohup", "env", "time", "stdbuf"}:
            break
        index += 1
        while index < len(args) and args[index].startswith("-"):
            option = args[index]
            if option == "--":
                index += 1
                break
            if option in WRAPPER_VALUE_OPTIONS.get(name, set()):
                index += 2
            elif option.startswith("--") and "=" in option:
                index += 1
            else:
                index += 1
        while index < len(args) and name == "env" and ASSIGNMENT_RE.match(args[index]):
            index += 1
    if index >= len(args):
        return None, []
    return Path(args[index]).name, args[index + 1 :]


class LookupUnavailable(Exception):
    """A repository fact needed for a decision could not be read."""


def _read_metadata(path: Path) -> str:
    return os.fsdecode(path.read_bytes()).rstrip()


def _common_dir(git_dir: Path) -> Path:
    try:
        value = _read_metadata(git_dir / "commondir")
    except FileNotFoundError:
        return git_dir.resolve(strict=False)
    if not value:
        raise OSError(f"empty {git_dir / 'commondir'}")
    return (git_dir / value).resolve(strict=False)


def _repository_at(start: Path) -> Path | None:
    """Return the shared Git directory for `start`, or None outside any repository."""
    for directory in (start, *start.parents):
        dot_git = directory / ".git"
        try:
            mode = dot_git.stat().st_mode
        except (FileNotFoundError, NotADirectoryError):
            # A bare repository, or a directory inside `.git`, is its own Git directory.
            if all((directory / name).exists() for name in ("HEAD", "objects", "refs")):
                return _common_dir(directory)
            continue
        if stat.S_ISDIR(mode):
            if (dot_git / "HEAD").exists():
                return _common_dir(dot_git)
            continue
        content = _read_metadata(dot_git)
        git_dir = directory / content[len("gitdir: ") :]
        if not content.startswith("gitdir: ") or not (git_dir / "HEAD").exists():
            raise OSError(f"invalid {dot_git}")
        return _common_dir(git_dir)
    return None


def _override_dir(cwd: Path) -> Path | None:
    """Git honours these overrides, so the repository they name is protected as well."""
    common = os.environ.get("GIT_COMMON_DIR")
    if common:
        return (cwd / common).resolve(strict=False)
    git_dir = os.environ.get("GIT_DIR")
    return _common_dir(cwd / git_dir) if git_dir else None


def _registered_worktree(entry: Path) -> Path | None:
    """Return the worktree one registration names, or None if it is not a registration."""
    if not entry.is_dir():
        return None
    try:
        recorded = _read_metadata(entry / "gitdir")
    except FileNotFoundError:
        if not entry.is_dir():  # removed while listing
            return None
        raise
    if not recorded.endswith("/.git") or "\n" in recorded or "\0" in recorded:
        raise OSError(f"damaged worktree registration {entry}")
    return (entry / recorded[: -len("/.git")]).resolve(strict=False)


def _registered_worktrees(common_dir: Path) -> list[Path]:
    """Return what `git worktree list` reports, main checkout first, without running Git."""
    # Imported here so that commands which delete nothing do not pay for it.
    from concurrent.futures import ThreadPoolExecutor

    main_checkout = common_dir.parent if common_dir.name == ".git" else common_dir
    registry = common_dir / "worktrees"
    try:
        names = os.listdir(registry)
    except FileNotFoundError:
        names = []
    # Opening hundreds of small files one by one takes seconds on a busy machine.
    with ThreadPoolExecutor(max_workers=32) as pool:
        found = list(pool.map(_registered_worktree, [registry / name for name in names]))
    linked = sorted((path for path in found if path is not None), key=str)
    return [main_checkout, *linked]


def _unreadable_worktree_list(exc: Exception) -> LookupUnavailable:
    return LookupUnavailable(
        "Blocked because the worktree list could not be read; this may be temporary, "
        f"so retry the command ({exc})."
    )


def _worktree_roots(cwd: Path) -> list[Path]:
    roots: list[Path] = []
    try:
        discovered = _repository_at(cwd)
        if discovered is None:
            # Outside any repository: protect the directory itself and every project worktree.
            project = os.environ.get("CLAUDE_PROJECT_DIR")
            roots.append(Path(project or str(cwd)).resolve(strict=False))
            project = project or str(Path(__file__).resolve().parents[2])
            discovered = _repository_at(Path(project).resolve(strict=False))
        if discovered is None:
            raise OSError("no Git repository found")
        roots.extend(_registered_worktrees(discovered))
        override = _override_dir(cwd)
        if override is not None:
            roots.extend(_registered_worktrees(override))
    except (OSError, RuntimeError, ValueError) as exc:
        raise _unreadable_worktree_list(exc) from exc
    return list(dict.fromkeys(roots))


def _protected_roots(cwd: Path) -> list[Path]:
    """Worktrees of the cwd's repository and of the project this guard belongs to."""
    roots = _worktree_roots(cwd)
    try:
        configured = os.environ.get("CLAUDE_PROJECT_DIR")
        project = Path(configured or Path(__file__).resolve().parents[2]).resolve(strict=False)
        if project in roots:  # already covered; do not read the same registry twice
            return roots
        repository = _repository_at(project)
        if repository is None:
            raise OSError(f"no Git repository found at {project}")
        return list(dict.fromkeys([*roots, *_registered_worktrees(repository)]))
    except (OSError, RuntimeError, ValueError) as exc:
        raise _unreadable_worktree_list(exc) from exc


def _git_answer(cwd: Path, fact: str, args: Sequence[str]) -> str:
    unavailable = (
        f"Blocked because the {fact} could not be determined; this may be temporary, so retry, "
        "or name the task branch explicitly (`git push origin <branch>`)."
    )
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=2,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise LookupUnavailable(unavailable) from exc
    if result.returncode != 0:
        raise LookupUnavailable(unavailable)
    return result.stdout.strip()


def _current_branch(cwd: Path) -> str | None:
    """Return the checked-out branch, or None for a detached HEAD."""
    return _git_answer(cwd, "current Git branch", ["branch", "--show-current"]) or None


def _upstream_branch(cwd: Path, branch: str) -> str | None:
    """Return the last component of the upstream of `branch`, or None if it has none."""
    upstream = _git_answer(
        cwd, "push upstream", ["for-each-ref", "--format=%(upstream)", f"refs/heads/{branch}"]
    )
    return upstream.rsplit("/", 1)[-1] or None


class _RepoFacts:
    """Repository facts for one evaluation, looked up only when a rule needs them."""

    def __init__(self, cwd: Path, roots: list[Path] | None, current_branch: str | None) -> None:
        self._cwd = cwd
        self._roots = roots
        self._given_branch = current_branch
        self._branches: dict[Path, str | None] = {}

    def roots(self) -> list[Path]:
        if self._roots is None:
            self._roots = _protected_roots(self._cwd)
        return self._roots

    def _checked_out(self, cwd: Path) -> str | None:
        if cwd not in self._branches:
            self._branches[cwd] = _current_branch(cwd)
        return self._branches[cwd]

    def current_branch(self, cwd: Path) -> str | None:
        if cwd == self._cwd and self._given_branch is not None:
            return self._given_branch
        return self._checked_out(cwd)

    def upstream_branch(self, cwd: Path) -> str | None:
        branch = self._checked_out(cwd)
        return None if branch is None else _upstream_branch(cwd, branch)


def _normalize_path(raw: str, cwd: Path) -> Path | None:
    value = raw.strip().strip("\"'")
    if not value or value in {".", ".."}:
        value = value or "."
    if value.startswith("file:"):
        value = value[len("file:") :]
    value = value.split("?", 1)[0].split("#", 1)[0]
    value = value.replace("\\", "/")
    project_dir = os.environ.get("CLAUDE_PROJECT_DIR")
    value = value.replace("${PWD}", str(cwd)).replace("$PWD", str(cwd))
    if project_dir:
        value = value.replace("${CLAUDE_PROJECT_DIR}", project_dir).replace(
            "$CLAUDE_PROJECT_DIR", project_dir
        )
    value = os.path.expandvars(value)
    unknown_variable_base = project_dir or str(cwd)
    value = re.sub(r"\$\{[^}]+\}|\$[A-Za-z_][A-Za-z0-9_]*", unknown_variable_base, value)
    if value.startswith("~/"):
        value = str(Path.home() / value[2:])
    path = Path(value)
    if not path.is_absolute():
        path = cwd / path
    try:
        return path.resolve(strict=False)
    except OSError:
        return Path(os.path.abspath(str(path)))


def _target_paths(args: Sequence[str], cwd: Path) -> list[Path]:
    paths: list[Path] = []
    after_options = False
    for arg in args:
        if arg == "--":
            after_options = True
            continue
        candidates = [arg]
        if arg.startswith("--") and "=" in arg:
            candidates = [arg.split("=", 1)[1]]
        elif not after_options and arg.startswith("-"):
            continue
        for candidate in candidates:
            normalized = _normalize_path(candidate, cwd)
            if normalized is not None:
                paths.append(normalized)
    return paths


def _protected_path_reason(path: Path, roots: Sequence[Path]) -> str | None:
    for root in roots:
        for protected_name, label in (("data", "data/"), (".task-data", ".task-data/")):
            protected = root / protected_name
            if _is_within(path, protected) or _is_within(protected, path):
                return label
        if path == root or _is_within(root, path):
            return "a worktree root or one of its parent directories"
    return None


def _deletion_block(args: Sequence[str], facts: _RepoFacts, cwd: Path) -> str | None:
    for path in _target_paths(args, cwd):
        protected = _protected_path_reason(path, facts.roots())
        if protected:
            return (
                f"Blocked destructive command on {protected}. Use `tools/msa_delete.py` "
                "to preview; only execute after the Owner confirms `y` in the terminal."
            )
    return None


def _git_subcommand(args: Sequence[str], cwd: Path) -> tuple[str | None, list[str], Path]:
    index = 0
    effective_cwd = cwd
    while index < len(args):
        token = args[index]
        if token in GIT_VALUE_OPTIONS and index + 1 < len(args):
            value = args[index + 1]
            if token == "-C":
                candidate = Path(value)
                effective_cwd = (
                    candidate if candidate.is_absolute() else effective_cwd / candidate
                ).resolve(strict=False)
            index += 2
        elif token in GIT_BOOLEAN_OPTIONS or (token.startswith("--") and "=" in token):
            index += 1
        elif token.startswith("-C") and len(token) > 2:
            candidate = Path(token[2:])
            effective_cwd = (
                candidate if candidate.is_absolute() else effective_cwd / candidate
            ).resolve(strict=False)
            index += 1
        elif (token.startswith("-c") and len(token) > 2) or token.startswith("-"):
            index += 1
        else:
            return token, list(args[index + 1 :]), effective_cwd
    return None, [], effective_cwd


def _is_main_ref(refspec: str) -> bool:
    destination = refspec.rsplit(":", 1)[-1].lstrip("+")
    if not destination:
        return False
    destination = destination.removeprefix("refs/heads/")
    return destination == "main"


def _push_positionals(args: Sequence[str]) -> list[str]:
    positionals: list[str] = []
    after_options = False
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--":
            after_options = True
            index += 1
            continue
        if not after_options and token.startswith("-"):
            if token in PUSH_VALUE_OPTIONS:
                index += 2
            else:
                index += 1
            continue
        positionals.append(token)
        index += 1
    return positionals


def _git_block(args: Sequence[str], cwd: Path, facts: _RepoFacts) -> str | None:
    subcommand, subargs, effective_cwd = _git_subcommand(args, cwd)
    if subcommand == "worktree" and subargs and subargs[0] in {"remove", "prune"}:
        return (
            f"Blocked `git worktree {subargs[0]}`. Use `tools/msa_delete.py` to preview "
            "worktree removal; the Owner confirms execution with `y` in the terminal."
        )
    if subcommand == "clean":
        return (
            "Blocked `git clean` because it can erase untracked task artifacts. "
            "Use `tools/msa_delete.py <absolute path>` for a preview and Owner-confirmed cleanup."
        )
    if subcommand == "branch" and any(
        arg == "-D" or (arg.startswith("-") and not arg.startswith("--") and "D" in arg)
        for arg in subargs
    ):
        return (
            "Blocked `git branch -D` because it force-deletes a branch. Preserve it for review; "
            "use `tools/msa_delete.py` only when removing an approved worktree."
        )
    if subcommand == "push":
        force = any(
            arg in {"-f", "--force"}
            or arg.startswith("--force=")
            or arg.startswith("--force-with-lease")
            for arg in subargs
        )
        if force:
            return "Blocked force push. Push the task branch normally; use a PR for `main`."
        positionals = _push_positionals(subargs)
        main_target = any(_is_main_ref(ref) for ref in positionals[1:])
        pushes_all = "--all" in subargs or "--mirror" in subargs
        names_no_branch = len(positionals) <= 1
        if (
            main_target
            or pushes_all
            or (
                (names_no_branch or positionals[-1] == "HEAD")
                and facts.current_branch(effective_cwd) == "main"
            )
        ):
            return "Blocked push to `main`. Push a task branch and open a PR for Owner review."
        if names_no_branch and facts.upstream_branch(effective_cwd) == "main":
            return "Blocked push whose upstream is `main`. Push a task branch and open a PR."
    return None


def _gh_block(args: Sequence[str]) -> str | None:
    for index in range(len(args) - 1):
        if args[index : index + 2] == ["pr", "merge"]:
            return "Blocked `gh pr merge`, including `--auto`. The Owner merges after review."
    return None


def _python_command(command_name: str) -> bool:
    return re.fullmatch(r"(?:python(?:[0-9.]*)?|pypy(?:[0-9.]*)?)", command_name) is not None


def _is_msa_script(args: Sequence[str]) -> bool:
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "-c":
            return False
        if arg == "-m":
            return (
                index + 1 < len(args)
                and re.fullmatch(r"tools\.msa_[A-Za-z0-9_]+", args[index + 1]) is not None
            )
        if arg in {"-W", "-X"}:
            index += 2
            continue
        if arg.startswith("-"):
            index += 1
            continue
        return re.search(r"(?:^|[/\\])tools[/\\]msa_[A-Za-z0-9_]+\.py$", arg) is not None

    return False


def _database_reference_reason(text: str) -> str | None:
    for match in DB_PATH_RE.finditer(text):
        reference = match.group(0)
        query = reference.split("?", 1)[1] if "?" in reference else ""
        if not MODE_RO_RE.search("?" + query if query else ""):
            return (
                "Blocked direct access to a database under `data/databases/` without `mode=ro`. "
                "Use a read-only SQLite URI with `?mode=ro` or an approved "
                "`tools/msa_*.py` command."
            )
    return None


def _python_source_text(args: Sequence[str], cwd: Path) -> str:
    parts = list(args)
    for index, arg in enumerate(parts):
        if arg == "-c" and index + 1 < len(parts):
            return " ".join(parts[index + 1 :])
        if arg == "-m" and index + 1 < len(parts):
            return " ".join(parts[index + 1 :])
    for arg in parts:
        if arg.endswith(".py"):
            script = Path(arg)
            if not script.is_absolute():
                script = cwd / script
            try:
                return script.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                continue
    return " ".join(parts)


def _python_database_block(args: Sequence[str], cwd: Path) -> str | None:
    if _is_msa_script(args):
        return None
    source_text = _python_source_text(args, cwd)
    command_text = " ".join(args)
    combined_text = command_text + "\n" + source_text
    if not DB_PATH_RE.search(combined_text):
        return None
    # Printing or passing a path is not opening it. Check for common direct-open
    # APIs in Python code when the database reference is embedded in -c or a file.
    has_open_call = re.search(
        r"(?i)(?:sqlite\w*\s*\.\s*connect|\bconnect\s*\(|\bopen\s*\(|\.open\s*\(|create_engine\s*\(|apsw\s*\.\s*connection)",
        source_text,
    )
    if "-c" in args and not has_open_call:
        return None
    if not has_open_call and any(arg.endswith(".py") for arg in args):
        # If a script is unavailable to inspect, fail closed when it is handed
        # a protected database path. Existing scripts are checked by source.
        script_args = [arg for arg in args if arg.endswith(".py")]
        if script_args and not any(
            (Path(arg) if Path(arg).is_absolute() else cwd / arg).is_file() for arg in script_args
        ):
            return _database_reference_reason(command_text)
        return None
    return _database_reference_reason(combined_text)


def _inspect_segment(
    tokens: Sequence[str],
    cwd: Path,
    facts: _RepoFacts,
    depth: int = 0,
) -> str | None:
    if not tokens or depth > 5:
        return None
    command_name, args = _unwrap(tokens)
    if command_name is None:
        return None
    if command_name in SHELL_COMMANDS:
        for index, arg in enumerate(args):
            if arg in {"-c", "--command"} and index + 1 < len(args):
                return _inspect_command(args[index + 1], cwd, facts, depth + 1)
            if (
                arg.startswith("-")
                and not arg.startswith("--")
                and "c" in arg[1:]
                and index + 1 < len(args)
            ):
                return _inspect_command(args[index + 1], cwd, facts, depth + 1)
    if command_name in DELETE_COMMANDS:
        reason = _deletion_block(args, facts, cwd)
        if reason:
            return reason
    if command_name == "git":
        reason = _git_block(args, cwd, facts)
        if reason:
            return reason
    if command_name == "gh":
        reason = _gh_block(args)
        if reason:
            return reason
    if command_name == "xargs":
        index = 0
        while index < len(args) and args[index].startswith("-"):
            option = args[index]
            index += 2 if option in WRAPPER_VALUE_OPTIONS["xargs"] and index + 1 < len(args) else 1
        nested = _inspect_segment(args[index:], cwd, facts, depth + 1)
        if nested:
            return nested
    if command_name in {"find", "find.exe"}:
        for index, arg in enumerate(args):
            if arg in {"-exec", "-execdir"}:
                nested = _inspect_segment(args[index + 1 :], cwd, facts, depth + 1)
                if nested:
                    return nested
    if command_name == "sqlite3":
        return _database_reference_reason(" ".join(args))
    if _python_command(command_name):
        return _python_database_block(args, cwd)
    return None


def _inspect_command(
    command: str,
    cwd: Path,
    facts: _RepoFacts,
    depth: int = 0,
) -> str | None:
    try:
        segments = _split_commands(command)
    except ValueError:
        if re.search(r"(?i)\b(rm|rmdir|mv|trash|sqlite3|python[0-9.]*)\b", command):
            return (
                "Blocked because a command with a protected operation could not be parsed safely."
            )
        return None
    for segment in segments:
        reason = _inspect_segment(segment, cwd, facts, depth)
        if reason:
            return reason
    return None


def check_command(
    command: str,
    cwd: str,
    worktree_roots: Sequence[str] | None = None,
    current_branch: str | None = None,
) -> str | None:
    working_directory = Path(cwd).resolve(strict=False)
    roots = (
        [Path(root).resolve(strict=False) for root in worktree_roots]
        if worktree_roots is not None
        else None
    )
    facts = _RepoFacts(working_directory, roots, current_branch)
    try:
        return _inspect_command(command, working_directory, facts)
    except LookupUnavailable as exc:
        return str(exc)


def evaluate_payload(payload: Any) -> str | None:
    if not isinstance(payload, dict) or payload.get("tool_name") != "Bash":
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    command = tool_input.get("command")
    if not isinstance(command, str):
        return None
    cwd_value = payload.get("cwd")
    cwd = cwd_value if isinstance(cwd_value, str) and cwd_value else os.getcwd()
    return check_command(command, cwd)


def main() -> int:
    try:
        payload: Any = json.load(sys.stdin)
    except Exception:  # Bad JSON, bad encoding, nesting too deep, I/O errors.
        print("Blocked because hook input was unreadable.", file=sys.stderr)
        return 2
    try:
        reason = evaluate_payload(payload)
    except Exception as exc:  # Fail closed if policy evaluation itself breaks.
        print(
            f"Blocked because hook evaluation failed ({type(exc).__name__}).",
            file=sys.stderr,
        )
        return 2
    if reason:
        print(reason, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
