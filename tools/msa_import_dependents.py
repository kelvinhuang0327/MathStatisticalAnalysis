"""Find Python files that can be affected by changes to imported modules."""

from __future__ import annotations

import argparse
import ast
import sys
from collections import defaultdict, deque
from collections.abc import Iterable
from pathlib import Path

SEARCH_ROOTS = ("src", "tests", "tools")


class ImportGraphError(RuntimeError):
    """Raised when the import graph cannot be built safely."""


def _module_name(path: Path, root: str) -> str:
    relative = path.relative_to(root).with_suffix("")
    parts = list(relative.parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _module_aliases(path: Path) -> set[str]:
    root = path.parts[0]
    logical = _module_name(path, root)
    if not logical:
        return set()
    aliases = {logical}
    if root in {"tests", "tools"}:
        aliases.add(f"{root}.{logical}")
        if root == "tools":
            aliases.add(f"tools.{logical}")
    return aliases


def _package_name(path: Path) -> str:
    root = path.parts[0]
    module = _module_name(path, root)
    if root in {"tests", "tools"}:
        module = f"{root}.{module}" if module else root
    if path.name == "__init__.py":
        return module
    return module.rpartition(".")[0]


def _ancestor_modules(name: str) -> Iterable[str]:
    parts = name.split(".") if name else []
    for stop in range(len(parts), 0, -1):
        yield ".".join(parts[:stop])


def _imports(path: Path, tree: ast.AST) -> set[str]:
    package = _package_name(path)
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                package_parts = package.split(".") if package else []
                up = node.level - 1
                if up > len(package_parts):
                    continue
                parent = package_parts[: len(package_parts) - up]
                if node.module:
                    parent.extend(node.module.split("."))
                base = ".".join(parent)
            else:
                base = node.module or ""
            if base:
                found.add(base)
            for alias in node.names:
                if alias.name != "*" and base:
                    found.add(f"{base}.{alias.name}")
    return found


def _is_test(path: str) -> bool:
    return path.startswith("tests/") and (path.endswith(".py"))


def _conftest_affects(conftest: str, target: str) -> bool:
    if not conftest.endswith("conftest.py") or not _is_test(target):
        return False
    directory = conftest.rpartition("/")[0]
    return target.startswith(f"{directory}/") if directory else target.startswith("tests/")


def build_import_graph(repository: Path) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Return reverse edges and direct-importer edges keyed by repository paths."""
    files = sorted(
        relative
        for root in SEARCH_ROOTS
        for path in (repository / root).rglob("*.py")
        if not path.is_symlink()
        for relative in [path.relative_to(repository).as_posix()]
    )
    modules: dict[str, set[str]] = defaultdict(set)
    trees: dict[str, ast.AST] = {}
    for relative in files:
        path = repository / relative
        try:
            tree = ast.parse(path.read_bytes(), filename=relative)
        except (OSError, SyntaxError, UnicodeError) as error:
            raise ImportGraphError(f"cannot parse {relative}: {error}") from error
        trees[relative] = tree
        for alias in _module_aliases(Path(relative)):
            modules[alias].add(relative)

    direct: dict[str, set[str]] = {relative: set() for relative in files}
    for importer, tree in trees.items():
        for imported_name in _imports(Path(importer), tree):
            for candidate_name in _ancestor_modules(imported_name):
                direct[importer].update(modules.get(candidate_name, ()))

    # Pytest loads each applicable conftest for tests below its directory.
    conftests = [path for path in files if Path(path).name == "conftest.py"]
    for conftest in conftests:
        for target in files:
            if _conftest_affects(conftest, target):
                direct[target].add(conftest)

    reverse: dict[str, set[str]] = {relative: set() for relative in files}
    for importer, imported in direct.items():
        for target in imported:
            if target != importer:
                reverse.setdefault(target, set()).add(importer)
    return reverse, direct


def affected_files(
    repository: Path, changed_paths: Iterable[str], *, transitive: bool = True
) -> set[str]:
    reverse, _direct = build_import_graph(repository)
    changed = set(changed_paths)
    unknown = changed - set(reverse)
    if unknown:
        raise ImportGraphError(f"changed Python file(s) missing from checkout: {sorted(unknown)}")
    result = set(changed)
    if not transitive:
        for path in changed:
            result.update(reverse.get(path, ()))
        return result
    pending = deque(changed)
    while pending:
        target = pending.popleft()
        for importer in reverse.get(target, ()):
            if importer not in result:
                result.add(importer)
                pending.append(importer)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, required=True)
    parser.add_argument("--changed-paths-file", type=Path, required=True)
    parser.add_argument("--direct-only", action="store_true")
    args = parser.parse_args(argv)
    try:
        raw_paths = args.changed_paths_file.read_bytes().split(b"\0")
        paths = [item.decode("utf-8") for item in raw_paths if item]
        affected = affected_files(args.repo_root, paths, transitive=not args.direct_only)
    except (OSError, UnicodeError, ImportGraphError) as error:
        print(f"ERROR: import-dependency analysis failed: {error}", file=sys.stderr)
        return 2
    for path in sorted(affected):
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
