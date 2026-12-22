"""Offline verification of selection-only extracts against pinned original ledgers.

Run this maintenance tool outside experiment mode. It reads the complete original
ledger resources but emits only verification counts, never ticket values.
"""

from __future__ import annotations

import gzip
import hashlib
import importlib
import json
from collections import defaultdict
from pathlib import Path
from typing import Any, cast

from lottolab.application.selection_ledger_replay import LedgerSpec, ledger_specs

_DATA = Path(__file__).resolve().parents[1] / "src/lottolab/strategies/data"
_END = 115000011


def main() -> None:
    grouped: dict[str, list[LedgerSpec]] = defaultdict(list)
    for spec in ledger_specs():
        grouped[spec.resource].append(spec)
    for resource, specs in grouped.items():
        module_name = resource.removeprefix("l8a1_selection_").removesuffix(".json.gz")
        module = importlib.import_module("lottolab.application.legacy_" + module_name)
        raw = (_DATA / module.LEDGER_RESOURCE_NAME).read_bytes()
        if hashlib.sha256(raw).hexdigest() != module.LEDGER_FILE_SHA256:
            raise ValueError(f"original checksum mismatch: {resource}")
        if any(spec.source_ledger_sha256 != module.LEDGER_FILE_SHA256 for spec in specs):
            raise ValueError(f"manifest original checksum mismatch: {resource}")
        document = cast(dict[str, Any], json.loads(raw))
        targets = cast(list[str], document.get("target_draw_numbers", document.get("targets")))
        contexts = cast(
            list[Any],
            document.get("context_numbers_sha256_by_target", document.get("context_sha256")),
        )
        raw_tickets = document.get("tickets_by_method", document.get("tickets"))
        tickets: dict[str, list[Any]] = (
            cast(dict[str, list[Any]], raw_tickets)
            if isinstance(raw_tickets, dict)
            else {cast(str, document["legacy_method_id"]): cast(list[Any], raw_tickets)}
        )
        positions = [i for i, number in enumerate(targets) if int(number) <= _END]
        extracted = {
            "selection_end": str(_END),
            "targets": [targets[i] for i in positions],
            "contexts": [contexts[i] for i in positions],
            "tickets": {
                spec.source_path: [tickets[spec.source_path][i] for i in positions]
                for spec in specs
            },
        }
        extracted = json.loads(json.dumps(extracted))
        encoded = json.dumps(extracted, sort_keys=True, separators=(",", ":")).encode()
        actual = gzip.decompress((_DATA / resource).read_bytes())
        if actual != encoded:
            raise ValueError(f"selection extract differs from original: {resource}")
        if hashlib.sha256((_DATA / resource).read_bytes()).hexdigest() != specs[0].resource_sha256:
            raise ValueError(f"selection checksum mismatch: {resource}")
    print(f"verified_resources={len(grouped)} verified_strategies={len(ledger_specs())}")


if __name__ == "__main__":
    main()
