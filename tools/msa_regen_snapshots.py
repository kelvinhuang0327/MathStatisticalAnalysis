#!/usr/bin/env python3
"""Regenerate or check the committed API contract snapshots in one command.

Writes ``contracts/openapi.json`` from ``create_app().openapi()`` in the exact
committed format (two-space indent, UTF-8, trailing newline), then regenerates
``frontend/src/api/generated/openapi.d.ts`` with the frontend generator.

Usage:
    msa_regen_snapshots.py            # rewrite both snapshots
    msa_regen_snapshots.py --check    # exit 1 if either snapshot is stale
    msa_regen_snapshots.py --shards   # also verify the CI test shard assignment
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = Path("contracts/openapi.json")
GENERATOR = Path("frontend/scripts/generate-openapi-types.mjs")
SHARDS = Path("tools/backend_test_shards.py")


def render_contract(document: dict[str, object]) -> str:
    return json.dumps(document, indent=2, ensure_ascii=False) + "\n"


def _default_document() -> dict[str, object]:
    import lottolab
    from lottolab.interfaces.api.app import create_app

    package_root = Path(lottolab.__file__).resolve().parent
    expected = (ROOT / "src" / "lottolab").resolve()
    if package_root != expected:
        raise RuntimeError(
            f"lottolab is imported from {package_root}, not this checkout's {expected}; "
            "run with PYTHONPATH=src"
        )
    return create_app().openapi()


def sync_contract(root: Path, document: dict[str, object], *, check: bool) -> bool:
    """Return True when the committed contract already matches."""
    path = root / CONTRACT
    rendered = render_contract(document)
    current = path.read_text(encoding="utf-8") if path.is_file() else None
    if current == rendered:
        return True
    if not check:
        path.write_text(rendered, encoding="utf-8")
    return False


def sync_declaration(root: Path, *, check: bool, node: str | None) -> bool | None:
    """Run the frontend generator; None when Node.js is not installed."""
    if node is None:
        return None
    command = [node, str(root / GENERATOR)]
    if check:
        command.append("--check")
    completed = subprocess.run(command, cwd=root / "frontend", check=False)
    return completed.returncode == 0


def check_shards(root: Path, python: str) -> bool:
    completed = subprocess.run([python, str(root / SHARDS), "--check"], cwd=root, check=False)
    return completed.returncode == 0


def main(
    argv: Sequence[str] | None = None,
    *,
    root: Path = ROOT,
    document: Callable[[], dict[str, object]] = _default_document,
    find_node: Callable[[], str | None] = lambda: shutil.which("node"),
) -> int:
    parser = argparse.ArgumentParser(description="Regenerate or check API contract snapshots")
    parser.add_argument("--check", action="store_true", help="only report stale snapshots")
    parser.add_argument("--shards", action="store_true", help="also run the shard check")
    args = parser.parse_args(argv)
    check = bool(args.check)
    shards_ok = True

    try:
        contract_current = sync_contract(root, document(), check=check)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    action = "is stale" if check else "was rewritten"
    print(f"{CONTRACT}: {'current' if contract_current else action}")

    declaration_current = sync_declaration(root, check=check, node=find_node())
    if declaration_current is None:
        print("frontend declaration: skipped (node not found)", file=sys.stderr)
    else:
        status = "current" if declaration_current else ("is stale" if check else "failed")
        print(f"frontend declaration: {status}")

    if args.shards:
        shards_ok = check_shards(root, sys.executable)
        print(f"test shards: {'consistent' if shards_ok else 'inconsistent'}")

    declaration_ok = declaration_current is not False
    if check:
        return 0 if contract_current and declaration_ok and shards_ok else 1
    return 0 if declaration_ok and shards_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
