"""Find Python files that can be affected by changes to imported modules."""

from __future__ import annotations

import argparse
import ast
import json
import os
import subprocess
import sys
import tempfile
from collections import defaultdict, deque
from collections.abc import Iterable
from contextlib import suppress
from pathlib import Path
from typing import cast

SEARCH_ROOTS = ("src", "tests", "tools")
CACHE_FORMAT_VERSION = 1
ImportRecord = tuple[str, str | None, int, tuple[str, ...]]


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


def _parse_import_records(source: bytes, filename: str) -> list[ImportRecord]:
    tree = ast.parse(source, filename=filename)
    records: list[ImportRecord] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            records.extend(("import", alias.name, 0, ()) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            records.append(
                (
                    "from",
                    node.module,
                    node.level,
                    tuple(alias.name for alias in node.names if alias.name != "*"),
                )
            )
    return records


def _resolve_imports(path: Path, records: list[ImportRecord]) -> set[str]:
    package = _package_name(path)
    found: set[str] = set()
    for kind, module, level, names in records:
        if kind == "import":
            if module:
                found.add(module)
            continue

        if level:
            package_parts = package.split(".") if package else []
            up = level - 1
            if up > len(package_parts):
                continue
            parent = package_parts[: len(package_parts) - up]
            if module:
                parent.extend(module.split("."))
            base = ".".join(parent)
        else:
            base = module or ""
        if base:
            found.add(base)
            found.update(f"{base}.{name}" for name in names)
    return found


def _git_bytes(repository: Path, *arguments: str, input_bytes: bytes | None = None) -> bytes:
    try:
        result = subprocess.run(
            ["git", "-C", str(repository), *arguments],
            input=input_bytes,
            check=False,
            capture_output=True,
        )
    except OSError as error:
        raise ImportGraphError(f"could not run git {' '.join(arguments)}: {error}") from error
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise ImportGraphError(
            f"git {' '.join(arguments)} failed with exit code {result.returncode}: {detail}"
        )
    return result.stdout


def _head_python_blobs(repository: Path, treeish: str = "HEAD") -> dict[str, str]:
    output = _git_bytes(
        repository, "ls-tree", "-rz", "--full-tree", treeish, "--", *SEARCH_ROOTS
    )
    blobs: dict[str, str] = {}
    for entry in output.split(b"\0"):
        if not entry:
            continue
        metadata, separator, raw_path = entry.partition(b"\t")
        if not separator:
            raise ImportGraphError("git ls-tree returned a malformed tree entry")
        try:
            mode, object_type, object_id = metadata.decode("ascii").split()
            relative = raw_path.decode("utf-8")
        except (UnicodeError, ValueError) as error:
            raise ImportGraphError(f"git ls-tree returned an invalid entry: {error}") from error
        if object_type != "blob" or mode == "120000" or not relative.endswith(".py"):
            continue
        root = relative.partition("/")[0]
        if root in SEARCH_ROOTS:
            blobs[relative] = object_id
    return blobs


def _read_git_blobs(repository: Path, object_ids: set[str]) -> dict[str, bytes]:
    if not object_ids:
        return {}
    input_bytes = b"".join(f"{object_id}\n".encode("ascii") for object_id in sorted(object_ids))
    output = _git_bytes(repository, "cat-file", "--batch", input_bytes=input_bytes)
    result: dict[str, bytes] = {}
    position = 0
    for requested_id in sorted(object_ids):
        newline = output.find(b"\n", position)
        if newline < 0:
            raise ImportGraphError("git cat-file returned a truncated object header")
        header = output[position:newline].split()
        position = newline + 1
        if len(header) != 3 or header[1] != b"blob":
            raise ImportGraphError(f"git cat-file could not read blob {requested_id}")
        try:
            object_id = header[0].decode("ascii")
            size = int(header[2])
        except (UnicodeError, ValueError) as error:
            raise ImportGraphError(
                f"git cat-file returned an invalid blob header: {error}"
            ) from error
        end = position + size
        if size < 0 or end >= len(output) or output[end : end + 1] != b"\n":
            raise ImportGraphError(f"git cat-file returned a truncated blob {requested_id}")
        if object_id != requested_id:
            raise ImportGraphError(f"git cat-file returned unexpected blob {object_id}")
        result[object_id] = output[position:end]
        position = end + 1
    if position != len(output):
        raise ImportGraphError("git cat-file returned unexpected trailing data")
    return result


def _decode_records(value: object) -> list[ImportRecord] | None:
    if not isinstance(value, list):
        return None
    records: list[ImportRecord] = []
    raw_records = cast(list[object], value)
    for raw_record in raw_records:
        if not isinstance(raw_record, list):
            return None
        record_values = cast(list[object], raw_record)
        if len(record_values) != 4:
            return None
        kind, module, level, raw_names = record_values
        if (
            not isinstance(kind, str)
            or kind not in {"from", "import"}
            or (module is not None and not isinstance(module, str))
            or not isinstance(level, int)
            or isinstance(level, bool)
            or level < 0
            or not isinstance(raw_names, list)
        ):
            return None
        names = cast(list[object], raw_names)
        string_names = [name for name in names if isinstance(name, str)]
        if len(string_names) != len(names):
            return None
        if kind == "import" and (module is None or level != 0 or names):
            return None
        records.append((kind, module, level, tuple(string_names)))
    return records


def _read_cache(cache_path: Path) -> dict[str, list[ImportRecord]]:
    try:
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    cache_payload = cast(dict[object, object], payload)
    version = cache_payload.get("version")
    raw_blobs = cache_payload.get("blobs")
    if (
        type(version) is not int
        or version != CACHE_FORMAT_VERSION
        or not isinstance(raw_blobs, dict)
    ):
        return {}
    blobs = cast(dict[object, object], raw_blobs)
    records_by_blob: dict[str, list[ImportRecord]] = {}
    for object_id, raw_records in blobs.items():
        if not isinstance(object_id, str) or len(object_id) not in {40, 64}:
            continue
        if not all(character in "0123456789abcdef" for character in object_id):
            continue
        records = _decode_records(raw_records)
        if records is not None:
            records_by_blob[object_id] = records
    return records_by_blob


def _write_cache(cache_path: Path, records_by_blob: dict[str, list[ImportRecord]]) -> None:
    payload = {
        "version": CACHE_FORMAT_VERSION,
        "blobs": {
            object_id: [
                [kind, module, level, list(names)] for kind, module, level, names in records
            ]
            for object_id, records in sorted(records_by_blob.items())
        },
    }
    # Round-trip before writing JSON so the persisted comparison value has JSON types.
    json_payload = json.loads(json.dumps(payload))
    temporary_path: Path | None = None
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        file_descriptor, temporary_name = tempfile.mkstemp(
            prefix=".import-lists.", suffix=".tmp", dir=cache_path.parent
        )
        temporary_path = Path(temporary_name)
        with os.fdopen(file_descriptor, "w", encoding="utf-8") as stream:
            json.dump(json_payload, stream, separators=(",", ":"), sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_path, cache_path)
    except OSError:
        if temporary_path is not None:
            with suppress(OSError):
                temporary_path.unlink(missing_ok=True)


def _default_cache_directory(repository: Path) -> Path:
    common_dir = _git_bytes(
        repository, "rev-parse", "--path-format=absolute", "--git-common-dir"
    ).decode("utf-8").strip()
    return Path(common_dir).parent / ".task-data" / "_scratch" / "import-dependents-cache"


def build_import_graph(
    repository: Path, *, cache_dir: Path | None = None, treeish: str = "HEAD"
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Return reverse and direct import edges keyed by committed repository paths."""
    blobs = _head_python_blobs(repository, treeish)
    selected_cache = cache_dir if cache_dir is not None else _default_cache_directory(repository)
    cache_path = selected_cache / "import-lists-v1.json"
    records_by_blob = _read_cache(cache_path)
    paths_by_blob: dict[str, list[str]] = defaultdict(list)
    for relative, object_id in blobs.items():
        paths_by_blob[object_id].append(relative)
    missing_blobs = set(paths_by_blob) - set(records_by_blob)

    blob_contents = _read_git_blobs(repository, missing_blobs)
    for object_id in missing_blobs:
        relative = paths_by_blob[object_id][0]
        try:
            records = _parse_import_records(blob_contents[object_id], relative)
        except (OSError, SyntaxError, UnicodeError) as error:
            raise ImportGraphError(f"cannot parse {relative}: {error}") from error
        records_by_blob[object_id] = records
    if missing_blobs:
        _write_cache(cache_path, records_by_blob)

    modules: dict[str, set[str]] = defaultdict(set)
    for relative in blobs:
        for alias in _module_aliases(Path(relative)):
            modules[alias].add(relative)

    direct: dict[str, set[str]] = {relative: set() for relative in blobs}
    for importer, object_id in blobs.items():
        for imported_name in _resolve_imports(Path(importer), records_by_blob[object_id]):
            for candidate_name in _ancestor_modules(imported_name):
                direct[importer].update(modules.get(candidate_name, ()))

    # Pytest loads each applicable conftest for tests below its directory.
    conftests = [path for path in blobs if Path(path).name == "conftest.py"]
    for conftest in conftests:
        for target in blobs:
            if _conftest_affects(conftest, target):
                direct[target].add(conftest)

    reverse: dict[str, set[str]] = {relative: set() for relative in blobs}
    for importer, imported in direct.items():
        for target in imported:
            if target != importer:
                reverse.setdefault(target, set()).add(importer)
    return reverse, direct


def _is_test(path: str) -> bool:
    return path.startswith("tests/") and path.endswith(".py")


def _conftest_affects(conftest: str, target: str) -> bool:
    if not conftest.endswith("conftest.py") or not _is_test(target):
        return False
    directory = conftest.rpartition("/")[0]
    return target.startswith(f"{directory}/") if directory else target.startswith("tests/")


def affected_files(
    repository: Path,
    changed_paths: Iterable[str],
    *,
    transitive: bool = True,
    cache_dir: Path | None = None,
    treeish: str = "HEAD",
) -> set[str]:
    reverse, _direct = build_import_graph(repository, cache_dir=cache_dir, treeish=treeish)
    changed = set(changed_paths)
    unknown = changed - set(reverse)
    if unknown:
        raise ImportGraphError(f"changed Python file(s) missing from HEAD: {sorted(unknown)}")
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
    parser.add_argument("--cache-dir", type=Path)
    parser.add_argument("--direct-only", action="store_true")
    args = parser.parse_args(argv)
    try:
        raw_paths = args.changed_paths_file.read_bytes().split(b"\0")
        paths = [item.decode("utf-8") for item in raw_paths if item]
        affected = affected_files(
            args.repo_root,
            paths,
            transitive=not args.direct_only,
            cache_dir=args.cache_dir,
        )
    except (OSError, UnicodeError, ImportGraphError) as error:
        print(f"ERROR: import-dependency analysis failed: {error}", file=sys.stderr)
        return 2
    for path in sorted(affected):
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
