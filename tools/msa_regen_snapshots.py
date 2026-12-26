#!/usr/bin/env python3
"""Regenerate or check the committed API contract snapshots in one command.

Writes ``contracts/openapi.json`` from ``create_app().openapi()`` in the exact
committed format (two-space indent, UTF-8, trailing newline), regenerates
``frontend/src/api/generated/openapi.d.ts`` with the frontend generator, and
rewrites the sorted line-oriented replay strategy identity snapshot. Each
identity occupies one JSON line, so separate strategy additions can merge
without editing a shared summary row.

Sealed b649 artifact hashes are deliberately not regenerated here: they pin
frozen evidence, and a mismatch there means the evidence changed.

Usage:
    msa_regen_snapshots.py            # rewrite every snapshot
    msa_regen_snapshots.py --check    # exit 1 if any snapshot is stale
    msa_regen_snapshots.py --shards   # also verify the CI test shard assignment
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Protocol, TypedDict, cast

try:
    from tools.msa_write_guard import require_safe_write_root
except ModuleNotFoundError as exc:
    if exc.name != "tools":
        raise
    from msa_write_guard import require_safe_write_root

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = Path("contracts/openapi.json")
GENERATOR = Path("frontend/scripts/generate-openapi-types.mjs")
SHARDS = Path("tools/backend_test_shards.py")
INVENTORY_IDENTITIES = Path("tests/snapshots/replay_strategy_inventory_identities.jsonl")
# Compatibility for the existing unit-test injection seam. The CLI does not
# write this aggregate snapshot; its default inventory path uses identity rows.
INVENTORY_COUNTS = Path("tests/fixtures/snapshots/replay_strategy_inventory_counts.json")
REGEN_COMMAND = "PYTHONPATH=src python tools/msa_regen_snapshots.py"


class InventoryIdentity(TypedDict):
    lottery_type: str
    strategy_id: str
    strategy_version: str | None
    fingerprint: str | None


IdentityKey = tuple[str, str, str | None]


def render_contract(document: dict[str, object]) -> str:
    return json.dumps(document, indent=2, ensure_ascii=False) + "\n"


def inventory_counts(payload: Mapping[str, object]) -> dict[str, object]:
    """Normalize legacy injected inventory totals for isolated unit tests."""
    counts: dict[str, object] = {}
    for key, value in sorted(payload.items()):
        if type(value) is int:
            counts[key] = value
        elif isinstance(value, dict) and all(
            type(item) is int for item in cast(dict[str, object], value).values()
        ):
            counts[key] = dict(sorted(cast(dict[str, int], value).items()))
    return cast(dict[str, object], json.loads(json.dumps(counts)))


def _check_package_root() -> None:
    import lottolab

    package_root = Path(lottolab.__file__).resolve().parent
    expected = (ROOT / "src" / "lottolab").resolve()
    if package_root != expected:
        raise RuntimeError(
            f"lottolab is imported from {package_root}, not this checkout's {expected}; "
            "run with PYTHONPATH=src"
        )


def _default_document() -> dict[str, object]:
    from lottolab.interfaces.api.app import create_app

    _check_package_root()
    return create_app().openapi()


def _identity_record(value: object) -> InventoryIdentity:
    if not isinstance(value, Mapping):
        raise ValueError("inventory identity row must be an object")
    fields = cast(Mapping[str, object], value)
    lottery_type = fields.get("lottery_type")
    strategy_id = fields.get("strategy_id")
    strategy_version = fields.get("strategy_version")
    fingerprint = fields.get("fingerprint")
    if not isinstance(lottery_type, str) or not lottery_type:
        raise ValueError("inventory identity lottery_type must be a non-empty string")
    if not isinstance(strategy_id, str) or not strategy_id:
        raise ValueError("inventory identity strategy_id must be a non-empty string")
    if strategy_version is not None and not isinstance(strategy_version, str):
        raise ValueError(f"{strategy_id}: strategy_version must be a string or null")
    if fingerprint is not None and not isinstance(fingerprint, str):
        raise ValueError(f"{strategy_id}: fingerprint must be a string or null")
    return {
        "lottery_type": lottery_type,
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        "fingerprint": fingerprint,
    }


def _identity_sort_key(row: InventoryIdentity) -> tuple[str, str, str, str]:
    return (
        row["lottery_type"],
        row["strategy_id"],
        row["strategy_version"] or "",
        row["fingerprint"] or "",
    )


def _identity_key(row: InventoryIdentity) -> IdentityKey:
    return row["lottery_type"], row["strategy_id"], row["strategy_version"]


def _fingerprint_from_sources(value: object, strategy_id: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError(f"{strategy_id}: binding sources must be a list")
    sources = cast(list[object], value)
    fingerprints: set[str] = set()
    marker = "fingerprint="
    for source in sources:
        if not isinstance(source, Mapping):
            raise ValueError(f"{strategy_id}: binding source must be an object")
        fields = cast(Mapping[str, object], source)
        locator = fields.get("source_locator")
        if not isinstance(locator, str):
            raise ValueError(f"{strategy_id}: binding source locator must be a string")
        if marker in locator:
            fingerprints.add(locator.split(marker, 1)[1].split(";", 1)[0])
    if len(fingerprints) > 1:
        found = ", ".join(sorted(fingerprints))
        raise ValueError(f"{strategy_id}: multiple native binding fingerprints: {found}")
    return next(iter(fingerprints), None)


def inventory_identity_records(payload: Mapping[str, object]) -> list[InventoryIdentity]:
    """Extract one sorted identity row per strategy and reject duplicate registrations."""
    strategies = payload.get("strategies")
    if not isinstance(strategies, list):
        raise ValueError("inventory payload strategies must be a list")
    strategy_rows = cast(list[object], strategies)
    rows: list[InventoryIdentity] = []
    for value in strategy_rows:
        if not isinstance(value, Mapping):
            raise ValueError("inventory strategy row must be an object")
        fields = cast(Mapping[str, object], value)
        strategy_id = fields.get("strategy_id")
        record = _identity_record(
            {
                "lottery_type": fields.get("lottery_type"),
                "strategy_id": strategy_id,
                "strategy_version": fields.get("strategy_version"),
                "fingerprint": _fingerprint_from_sources(
                    fields.get("backfill_native_binding_sources"),
                    strategy_id if isinstance(strategy_id, str) else "<unknown>",
                ),
            }
        )
        rows.append(record)
    duplicates = duplicate_identity_keys(rows)
    if duplicates:
        rendered = ", ".join(_identity_key_label(key) for key in duplicates)
        raise ValueError(f"duplicate inventory identities: {rendered}")
    return sorted(rows, key=_identity_sort_key)


def duplicate_identity_keys(rows: Sequence[InventoryIdentity]) -> list[IdentityKey]:
    counts = Counter(_identity_key(row) for row in rows)
    return sorted((key for key, count in counts.items() if count > 1), key=_key_sort_key)


def _key_sort_key(key: IdentityKey) -> tuple[str, str, str]:
    return key[0], key[1], key[2] or ""


def _identity_key_label(key: IdentityKey) -> str:
    lottery_type, strategy_id, strategy_version = key
    return f"{lottery_type} {strategy_id} version={strategy_version or '<none>'}"


def render_inventory_identities(rows: Sequence[InventoryIdentity]) -> str:
    duplicates = duplicate_identity_keys(rows)
    if duplicates:
        rendered = ", ".join(_identity_key_label(key) for key in duplicates)
        raise ValueError(f"duplicate inventory identities: {rendered}")
    normalized = json.loads(json.dumps(sorted(rows, key=_identity_sort_key)))
    return "".join(
        json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
        for row in normalized
    )


def parse_inventory_identity_lines(contents: str) -> list[InventoryIdentity]:
    rows: list[InventoryIdentity] = []
    for line_number, line in enumerate(contents.splitlines(), start=1):
        if not line.strip():
            raise ValueError(f"identity snapshot has a blank line at {line_number}")
        try:
            value = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"identity snapshot has invalid JSON at line {line_number}") from exc
        rows.append(_identity_record(value))
    duplicates = duplicate_identity_keys(rows)
    if duplicates:
        rendered = ", ".join(_identity_key_label(key) for key in duplicates)
        raise ValueError(f"duplicate inventory identities: {rendered}")
    if rows != sorted(rows, key=_identity_sort_key):
        raise ValueError("identity snapshot rows are not sorted")
    return rows


def load_inventory_identity_snapshot(root: Path) -> list[InventoryIdentity]:
    path = root / INVENTORY_IDENTITIES
    return parse_inventory_identity_lines(path.read_text(encoding="utf-8"))


def format_identity_diff(
    expected: Sequence[InventoryIdentity], actual: Sequence[InventoryIdentity]
) -> str:
    expected_by_key = {_identity_key(row): row for row in expected}
    actual_by_key = {_identity_key(row): row for row in actual}
    missing_keys = set(expected_by_key) - set(actual_by_key)
    extra_keys = set(actual_by_key) - set(expected_by_key)
    changed: list[str] = []

    for key in set(expected_by_key) & set(actual_by_key):
        expected_row = expected_by_key[key]
        actual_row = actual_by_key[key]
        if expected_row["fingerprint"] != actual_row["fingerprint"]:
            changed.append(
                f"fingerprint {_identity_key_label(key)}: "
                f"{expected_row['fingerprint'] or '<none>'} -> "
                f"{actual_row['fingerprint'] or '<none>'}"
            )

    expected_by_id: dict[tuple[str, str], list[InventoryIdentity]] = {}
    actual_by_id: dict[tuple[str, str], list[InventoryIdentity]] = {}
    for row in expected:
        expected_by_id.setdefault((row["lottery_type"], row["strategy_id"]), []).append(row)
    for row in actual:
        actual_by_id.setdefault((row["lottery_type"], row["strategy_id"]), []).append(row)
    for identity in set(expected_by_id) & set(actual_by_id):
        expected_versions = expected_by_id[identity]
        actual_versions = actual_by_id[identity]
        if len(expected_versions) == len(actual_versions) == 1:
            expected_version = expected_versions[0]["strategy_version"]
            actual_version = actual_versions[0]["strategy_version"]
            if expected_version != actual_version:
                label = f"{identity[0]} {identity[1]}"
                changed.append(
                    f"version {label}: {expected_version or '<none>'} -> "
                    f"{actual_version or '<none>'}"
                )
                missing_keys.discard(_identity_key(expected_versions[0]))
                extra_keys.discard(_identity_key(actual_versions[0]))

    details: list[str] = []
    for key in sorted(missing_keys, key=_key_sort_key):
        row = expected_by_key[key]
        details.append(
            f"missing {_identity_key_label(key)} fingerprint={row['fingerprint'] or '<none>'}"
        )
    for key in sorted(extra_keys, key=_key_sort_key):
        row = actual_by_key[key]
        details.append(
            f"extra {_identity_key_label(key)} fingerprint={row['fingerprint'] or '<none>'}"
        )
    details.extend(sorted(changed))
    return "identity sets match" if not details else "\n".join(details)


def sync_inventory_identities(
    root: Path, identities: Sequence[InventoryIdentity], *, check: bool
) -> bool:
    """Keep a line-oriented identity snapshot whose independent edits merge cleanly."""
    path = root / INVENTORY_IDENTITIES
    rendered = render_inventory_identities(identities)
    current = path.read_text(encoding="utf-8") if path.is_file() else None
    if current == rendered:
        return True
    if not check:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(rendered, encoding="utf-8")
    return False


def sync_inventory_counts(root: Path, counts: dict[str, object], *, check: bool) -> bool:
    """Support only the test-injected legacy inventory callback."""
    path = root / INVENTORY_COUNTS
    rendered = render_contract(counts)
    current = path.read_text(encoding="utf-8") if path.is_file() else None
    if current == rendered:
        return True
    if not check:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(rendered, encoding="utf-8")
    return False


class _JsonResponse(Protocol):
    def raise_for_status(self) -> object: ...
    def json(self) -> object: ...


class _JsonClient(Protocol):
    def get(self, url: str) -> _JsonResponse: ...


def _default_inventory() -> dict[str, object]:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from lottolab.interfaces.api.replay_strategy_inventory import (
        create_replay_strategy_inventory_router,
    )

    _check_package_root()
    app = FastAPI()
    app.include_router(create_replay_strategy_inventory_router())
    client = cast(_JsonClient, TestClient(app))
    response = client.get("/api/v1/replay-strategy-inventory")
    response.raise_for_status()
    return cast(dict[str, object], response.json())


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
    inventory: Callable[[], dict[str, object]] = _default_inventory,
    find_node: Callable[[], str | None] = lambda: shutil.which("node"),
) -> int:
    parser = argparse.ArgumentParser(description="Regenerate or check API contract snapshots")
    parser.add_argument(
        "--root",
        type=Path,
        default=root,
        help="checkout whose generated snapshots are checked or updated",
    )
    parser.add_argument("--check", action="store_true", help="only report stale snapshots")
    parser.add_argument("--shards", action="store_true", help="also run the shard check")
    parser.add_argument(
        "--allow-main-checkout",
        action="store_true",
        help="explicitly allow generated snapshots to be written in the primary checkout",
    )
    args = parser.parse_args(argv)
    root = args.root
    check = bool(args.check)
    if not check:
        try:
            require_safe_write_root(root, allow_main_checkout=args.allow_main_checkout)
        except RuntimeError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    shards_ok = True
    identity_records: list[InventoryIdentity] | None = None

    try:
        contract_current = sync_contract(root, document(), check=check)
        payload = inventory()
        if inventory is _default_inventory:
            identity_records = inventory_identity_records(payload)
            inventory_current = sync_inventory_identities(root, identity_records, check=check)
            inventory_path = INVENTORY_IDENTITIES
        else:
            inventory_current = sync_inventory_counts(root, payload, check=check)
            inventory_path = INVENTORY_COUNTS
    except (RuntimeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    action = "is stale" if check else "was rewritten"
    print(f"{CONTRACT}: {'current' if contract_current else action}")
    print(f"{inventory_path}: {'current' if inventory_current else action}")
    if check and not inventory_current and identity_records is not None:
        path = root / INVENTORY_IDENTITIES
        try:
            expected = parse_inventory_identity_lines(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"inventory identity snapshot: {exc}", file=sys.stderr)
        else:
            print(format_identity_diff(expected, identity_records), file=sys.stderr)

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
        current = contract_current and inventory_current and declaration_ok and shards_ok
        if not current:
            print(f"to regenerate, run: {REGEN_COMMAND}", file=sys.stderr)
        return 0 if current else 1
    return 0 if declaration_ok and shards_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
