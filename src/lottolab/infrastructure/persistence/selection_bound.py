"""Fail-closed access to a lottery's selection end for the read-only result pages."""

from __future__ import annotations

from pathlib import Path

from lottolab.application.holdout.promotion import load_selection_ends


def read_selection_end(lottery: str, path: Path | None = None) -> int:
    """Return the last selectable draw number, or raise; there is never "no limit"."""
    ends = load_selection_ends() if path is None else load_selection_ends(path)
    return int(ends[lottery])
