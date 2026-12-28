"""Canonical JSON hashing for weekly pre-draw records."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping


def weekly_record_sha256(record: Mapping[str, object]) -> str:
    """Hash a weekly record without its self-referential digest field."""
    unsigned = {key: value for key, value in record.items() if key != "settlement_sha256"}
    try:
        normalized = json.loads(json.dumps(unsigned, allow_nan=False))
        canonical = json.dumps(
            normalized,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as error:
        raise ValueError("record contains a non-JSON value") from error
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
