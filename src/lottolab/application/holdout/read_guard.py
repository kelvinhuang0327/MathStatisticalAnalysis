"""One fail-closed check for every draw read outside the promotion command.

AGENTS.md (封存保留期): only ``tools/msa_promote.py`` may read holdout draws,
experiment reads stop at the selection end, and the configured
``deferred_selection_draw_ids`` stay unreadable for this round's experiments.
The boundaries come only from the promotion gate
(:func:`lottolab.application.holdout.promotion.reserved_draw_ids` and
:func:`~lottolab.application.holdout.promotion.visible_history`); this module
adds no boundary of its own.

Loaders should keep bounding their SQL as before, then pass the draw IDs they
actually read to :func:`guard_draw_read` (mode-aware) or
:func:`assert_no_reserved_draws` (forward/report reads whose valid range is
after the switch date). Either raises :class:`HoldoutReadError` naming the
entry point, the draw and the reason, so a missed SQL bound fails loudly
instead of returning reserved outcomes.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Literal

from lottolab.application.holdout.promotion import (
    PROMOTION_ENTRY_POINT,
    DrawReadMode,
    HoldoutReadError,
    reserved_draw_ids,
    visible_history,
)

__all__ = [
    "PROMOTION_ENTRY_POINT",
    "HoldoutReadError",
    "assert_no_reserved_draws",
    "guard_draw_read",
    "reserved_draw_window",
]

ReservedWindow = Literal["holdout", "deferred"]


def reserved_draw_window(lottery: str, draw: object) -> ReservedWindow | None:
    """Return which reserved window a draw ID falls in, or ``None``."""

    try:
        draw_number = int(str(draw))
    except ValueError:
        return None
    holdout, deferred = reserved_draw_ids(lottery)
    if draw_number in holdout:
        return "holdout"
    if draw_number in deferred:
        return "deferred"
    return None


def _refuse(entry_point: str, lottery: str, draw: object, window: ReservedWindow) -> None:
    if window == "holdout":
        raise HoldoutReadError(
            f"{entry_point} refused to read {lottery} draw {draw}: it is a holdout draw; "
            f"only {PROMOTION_ENTRY_POINT} may read holdout draws"
        )
    raise HoldoutReadError(
        f"{entry_point} refused to read {lottery} draw {draw}: it is in the deferred "
        "next-selection window (deferred_selection_draw_ids), unreadable until holdout renewal"
    )


def assert_no_reserved_draws(
    lottery: str,
    draws: Iterable[object],
    *,
    entry_point: str,
) -> None:
    """Raise if any draw ID is a holdout or deferred draw, whatever the mode."""

    holdout, deferred = reserved_draw_ids(lottery)
    for draw in draws:
        try:
            draw_number = int(str(draw))
        except ValueError:
            continue
        if draw_number in holdout:
            _refuse(entry_point, lottery, draw, "holdout")
        if draw_number in deferred:
            _refuse(entry_point, lottery, draw, "deferred")


def guard_draw_read(
    lottery: str,
    draws: Iterable[object],
    *,
    entry_point: str,
    mode: DrawReadMode = DrawReadMode.EXPERIMENT,
) -> list[str]:
    """Check the draw IDs an entry point read against its read mode.

    * every mode: holdout draws are refused, and promotion mode is refused
      unless the caller is the promotion command;
    * experiment: nothing after the selection end, so the deferred window too;
    * standard (explicit opt-in): holdout refused; later draws as pinned by
      ``tests/unit/test_draw_read_modes.py``.
    """

    resolved_mode = DrawReadMode(mode)
    ids = [str(draw) for draw in draws]
    if resolved_mode is DrawReadMode.PROMOTION and entry_point != PROMOTION_ENTRY_POINT:
        raise HoldoutReadError(
            f"{entry_point} refused promotion read mode; only {PROMOTION_ENTRY_POINT} may read "
            "holdout draws"
        )
    if entry_point != PROMOTION_ENTRY_POINT:
        holdout, _deferred = reserved_draw_ids(lottery)
        for draw in ids:
            try:
                draw_number = int(draw)
            except ValueError:
                continue
            if draw_number in holdout:
                _refuse(entry_point, lottery, draw, "holdout")
    try:
        return visible_history(lottery, ids, resolved_mode)
    except HoldoutReadError as exc:
        raise HoldoutReadError(f"{entry_point}: {exc}") from exc
