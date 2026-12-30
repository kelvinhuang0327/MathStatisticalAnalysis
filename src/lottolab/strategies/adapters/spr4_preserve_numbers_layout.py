"""Rearrange a portfolio without adding or removing first-zone numbers."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence


def preserve_source_numbers(
    tickets: Sequence[Sequence[int]],
) -> tuple[tuple[int, ...], ...]:
    """Spread the exact parent number set across the same number of tickets."""

    original = tuple(tuple(ticket) for ticket in tickets)
    if not original:
        raise ValueError("a portfolio needs at least one ticket")
    ticket_size = len(original[0])
    if not ticket_size or any(
        len(ticket) != ticket_size or len(set(ticket)) != ticket_size for ticket in original
    ):
        raise ValueError("all parent tickets must have the same distinct-number count")
    frequencies = Counter(number for ticket in original for number in ticket)
    first_seen = tuple(dict.fromkeys(number for ticket in original for number in ticket))
    priority = {number: index for index, number in enumerate(first_seen)}
    ordered = sorted(first_seen, key=lambda n: (-frequencies[n], priority[n]))
    rows: list[list[int]] = [[] for _ in original]
    for index, number in enumerate(ordered):
        rows[index % len(rows)].append(number)
    usage = Counter(number for row in rows for number in row)
    for row in rows:
        while len(row) < ticket_size:
            choices = (number for number in ordered if number not in row)
            chosen = min(choices, key=lambda n: (usage[n], priority[n]))
            row.append(chosen)
            usage[chosen] += 1
    return tuple(tuple(sorted(row)) for row in rows)
