"""CLI command for rearranging Power Lotto tickets into the best layout."""

from __future__ import annotations

from fractions import Fraction
from typing import Annotated

import typer

from lottolab.application.power_lotto_best_layout import remap_to_best_layout
from lottolab.application.power_lotto_exact import exact_power_success


def _parse_tickets(values: list[str]) -> tuple[tuple[tuple[int, ...], int], ...]:
    parsed: list[tuple[tuple[int, ...], int]] = []
    for index, value in enumerate(values, start=1):
        try:
            zone1_text, separator, zone2_text = value.partition(":")
            if not separator:
                raise ValueError
            zone1 = tuple(int(part.strip()) for part in zone1_text.split(","))
            zone2 = int(zone2_text.strip())
        except ValueError as exc:
            raise ValueError(f"ticket {index} must use zone1 numbers followed by :zone2") from exc
        parsed.append((zone1, zone2))
    return tuple(parsed)


def _format_probability(probability: Fraction) -> str:
    percentage = float(probability * 100)
    return f"{probability.numerator}/{probability.denominator} ({percentage:.6f}%)"


def _format_ticket(ticket: tuple[tuple[int, ...], int]) -> str:
    numbers, zone = ticket
    return f"{', '.join(str(number) for number in numbers)} | {zone}"


def power_lotto_best_layout_command(
    ticket: Annotated[
        list[str],
        typer.Option(
            "--ticket",
            help=(
                "One ticket as six zone 1 numbers and a zone 2 number, "
                "for example 1,2,3,4,5,6:7. Repeat for each ticket."
            ),
        ),
    ],
) -> None:
    """Rearrange a supported Power Lotto ticket set into its best layout."""
    try:
        original = _parse_tickets(ticket)
        rearranged = remap_to_best_layout(original)
        before_probability = exact_power_success(original)
        after_probability = exact_power_success(rearranged)
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="--ticket") from exc

    typer.echo("Original tickets:")
    for index, original_ticket in enumerate(original, start=1):
        typer.echo(f"  {index}: {_format_ticket(original_ticket)}")
    typer.echo("Rearranged tickets:")
    for index, rearranged_ticket in enumerate(rearranged, start=1):
        typer.echo(f"  {index}: {_format_ticket(rearranged_ticket)}")
    typer.echo(f"Exact success probability before: {_format_probability(before_probability)}")
    typer.echo(f"Exact success probability after:  {_format_probability(after_probability)}")
