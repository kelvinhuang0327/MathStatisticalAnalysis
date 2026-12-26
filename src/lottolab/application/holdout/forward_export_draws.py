"""Read only the explicitly selected draws used by forward export."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import cast

from lottolab.application.holdout.promotion import DrawReadMode
from lottolab.application.holdout.read_guard import assert_no_reserved_draws, guard_draw_read

_ENTRY_POINT = "lottolab.application.holdout.forward_export_draws"


def load_forward_export_draws(
    database: Path, draw_ids: list[str]
) -> dict[str, dict[str, object]]:
    """Load an exact ID set after checking both protected windows before SQL."""
    if not draw_ids:
        return {}
    if any(not value.isascii() or not value.isdecimal() for value in draw_ids):
        raise ValueError("forward export draw IDs must be ASCII decimal strings")
    ids = sorted(set(draw_ids))
    guard_draw_read(
        "BIG_LOTTO", ids, entry_point=_ENTRY_POINT, mode=DrawReadMode.STANDARD
    )
    assert_no_reserved_draws("BIG_LOTTO", ids, entry_point=_ENTRY_POINT)

    resolved = database.expanduser().resolve(strict=True)
    connection = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)
    try:
        connection.execute("PRAGMA query_only=ON")
        marks = ",".join("?" for _ in ids)
        rows = connection.execute(
            "SELECT draw_number, draw_date, main_numbers_json, special_numbers_json "
            f"FROM draws WHERE lottery_type=? AND draw_number IN ({marks})",
            ("BIG_LOTTO", *ids),
        ).fetchall()
    finally:
        connection.close()

    result: dict[str, dict[str, object]] = {}
    for number, draw_date, main, special in rows:
        main_values = json.loads(main) if isinstance(main, str) else list(main)
        special_values = json.loads(special) if isinstance(special, str) else list(special)
        result[str(number)] = {
            "draw_date": str(draw_date),
            "main": cast(list[object], main_values),
            "special": special_values[0] if special_values else None,
        }
    return result
