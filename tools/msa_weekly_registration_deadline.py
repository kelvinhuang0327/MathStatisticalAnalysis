"""Shared date-only helper for the weekly registration deadline."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date, timedelta


def next_unregistered_week(registered_weeks: Iterable[date], plan_week: date) -> date:
    """Return the first Monday at or after ``plan_week`` without registration."""
    registered = set(registered_weeks)
    next_week = plan_week
    while next_week in registered:
        next_week += timedelta(days=7)
    return next_week
