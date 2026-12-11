"""CLI command for rearranging Power Lotto tickets onto a best-known layout."""

from __future__ import annotations

from fractions import Fraction
from typing import Annotated

import typer

from lottolab.application.power_lotto_best_layout import (
    BEST_LAYOUT_PROVEN_OPTIMAL_TICKET_COUNTS,
    BEST_LAYOUT_UPPER_BOUNDS,
    has_known_best_layout,
    remap_to_best_layout,
)
from lottolab.application.power_lotto_exact import exact_power_success


def _parse_tickets(values: list[str]) -> tuple[tuple[tuple[int, ...], int], ...]:
    parsed: list[tuple[tuple[int, ...], int]] = []
    for index, value in enumerate(values, start=1):
        try:
            numbers = tuple(int(part.strip()) for part in value.split(","))
        except ValueError as exc:
            raise ValueError(
                f"ticket {index} must contain seven comma-separated integers"
            ) from exc
        if len(numbers) != 7:
            raise ValueError(
                f"ticket {index} must contain six zone-1 numbers and one zone-2 number"
            )
        parsed.append((numbers[:6], numbers[6]))
    return tuple(parsed)


def _format_probability(probability: Fraction) -> str:
    percentage = float(probability * 100)
    return f"{probability.numerator}/{probability.denominator} ({percentage:.6f}%)"


def _format_ticket(numbers: tuple[int, ...], zone: int) -> str:
    first_zone = ", ".join(str(number) for number in numbers)
    return f"{first_zone}; zone 2: {zone}"


def power_lotto_best_layout_command(
    ticket: Annotated[
        list[str],
        typer.Option(
            "--ticket",
            help=(
                "One ticket as six zone-1 numbers and one zone-2 number, "
                "for example 1,2,3,4,5,6,1. Repeat for each ticket."
            ),
        ),
    ],
) -> None:
    """Rearrange Power Lotto tickets into the best-known layout, if available."""
    try:
        original = _parse_tickets(ticket)
        rearranged = remap_to_best_layout(original)
        before_probability = exact_power_success(original)
        after_probability = exact_power_success(rearranged)
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="--ticket") from exc

    ticket_count = len(original)
    if not has_known_best_layout(ticket_count):
        typer.echo(
            "Known layout: unavailable for "
            f"{ticket_count} tickets; original tickets returned unchanged."
        )
    elif ticket_count in BEST_LAYOUT_PROVEN_OPTIMAL_TICKET_COUNTS:
        typer.echo(
            f"Known layout: globally optimal (proven) for {ticket_count} tickets."
        )
    else:
        typer.echo(
            f"Known layout: best found; global optimum unproven for {ticket_count} tickets."
        )
        upper_bound = BEST_LAYOUT_UPPER_BOUNDS.get(ticket_count)
        if upper_bound is not None:
            typer.echo(f"Research upper bound: {_format_probability(upper_bound)}")

    typer.echo("Original tickets:")
    for index, (numbers, zone) in enumerate(original, start=1):
        typer.echo(f"  {index}: {_format_ticket(numbers, zone)}")
    typer.echo("Rearranged tickets:")
    for index, (numbers, zone) in enumerate(rearranged, start=1):
        typer.echo(f"  {index}: {_format_ticket(numbers, zone)}")
    typer.echo(f"Exact success probability before: {_format_probability(before_probability)}")
    typer.echo(f"Exact success probability after:  {_format_probability(after_probability)}")
