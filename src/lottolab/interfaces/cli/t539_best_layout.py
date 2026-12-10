"""CLI command for rearranging DAILY_539 tickets onto a best-known layout."""

from __future__ import annotations

from fractions import Fraction
from typing import Annotated

import typer

from lottolab.application.t539_best_layout import (
    exact_t539_success_probability,
    remap_to_best_layout,
)


def _parse_tickets(values: list[str]) -> tuple[tuple[int, ...], ...]:
    parsed: list[tuple[int, ...]] = []
    for index, value in enumerate(values, start=1):
        try:
            parsed.append(tuple(int(part.strip()) for part in value.split(",")))
        except ValueError as exc:
            raise ValueError(f"ticket {index} must be comma-separated integers") from exc
    return tuple(parsed)


def _format_probability(probability: Fraction) -> str:
    percentage = float(probability * 100)
    return f"{probability.numerator}/{probability.denominator} ({percentage:.6f}%)"


def t539_best_layout_command(
    ticket: Annotated[
        list[str],
        typer.Option(
            "--ticket",
            help="One five-number ticket, for example 1,2,3,4,5. Repeat for each ticket.",
        ),
    ],
) -> None:
    """Rearrange supported DAILY_539 ticket sets into the best known layout."""
    try:
        original = _parse_tickets(ticket)
        rearranged = remap_to_best_layout(original)
        before_probability = exact_t539_success_probability(original)
        after_probability = exact_t539_success_probability(rearranged)
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="--ticket") from exc

    typer.echo("Original tickets:")
    for index, original_ticket in enumerate(original, start=1):
        typer.echo(f"  {index}: {', '.join(str(number) for number in original_ticket)}")
    typer.echo("Rearranged tickets:")
    for index, rearranged_ticket in enumerate(rearranged, start=1):
        typer.echo(f"  {index}: {', '.join(str(number) for number in rearranged_ticket)}")
    typer.echo(f"Exact success probability before: {_format_probability(before_probability)}")
    typer.echo(f"Exact success probability after:  {_format_probability(after_probability)}")
