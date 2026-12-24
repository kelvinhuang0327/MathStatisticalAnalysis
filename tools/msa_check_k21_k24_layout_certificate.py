#!/usr/bin/env python3
"""Verify exact K21-K24 layout certificates with an independent draw enumerator."""

from __future__ import annotations

import argparse
import itertools
import json
import sys
from pathlib import Path
from typing import Any, cast

from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.application.t539_best_layout import exact_t539_success_probability

DEFAULT_CERTIFICATE = (
    Path(__file__).resolve().parents[1]
    / "docs"
    / "certificates"
    / "t539-power-k21-k24-layouts.json"
)


def _bitmask(numbers: list[int]) -> int:
    return sum(1 << (number - 1) for number in numbers)


def _independent_539_loss(tickets: list[list[int]]) -> int:
    masks = tuple(_bitmask(ticket) for ticket in tickets)
    return sum(
        all((draw_mask & ticket).bit_count() < 2 for ticket in masks)
        for draw_mask in (
            sum(1 << (number - 1) for number in draw)
            for draw in itertools.combinations(range(1, 40), 5)
        )
    )


def _independent_power_loss(tickets: list[dict[str, Any]]) -> int:
    masks = tuple(
        (_bitmask(cast(list[int], ticket["main"])), int(ticket["second_zone"]))
        for ticket in tickets
    )
    loss = 0
    for draw_values in itertools.combinations(range(38), 6):
        draw = sum(1 << number for number in draw_values)
        hit_three = False
        hit_one_by_zone = [False] * 8
        for main, zone in masks:
            matched = (draw & main).bit_count()
            if matched >= 3:
                hit_three = True
                break
            if matched >= 1:
                hit_one_by_zone[zone - 1] = True
        if not hit_three:
            loss += sum(not hit for hit in hit_one_by_zone)
    return loss


def check_certificate(path: Path = DEFAULT_CERTIFICATE) -> list[str]:
    """Return validation errors; empty means all repo and independent counts match."""
    payload = cast(dict[str, Any], json.loads(path.read_text(encoding="utf-8")))
    errors: list[str] = []
    entries = cast(list[dict[str, Any]], payload.get("layouts", []))
    if len(entries) != 8:
        return [f"expected 8 layouts, found {len(entries)}"]
    for entry in entries:
        lottery = str(entry["lottery"])
        count = int(entry["ticket_count"])
        tickets = cast(list[dict[str, Any]], entry["tickets"])
        if count not in range(21, 25) or len(tickets) != count:
            errors.append(f"{lottery} K{count}: ticket count mismatch")
            continue
        search = cast(dict[str, Any], entry.get("search", {}))
        seeds = [int(seed) for seed in cast(list[Any], search.get("seeds", []))]
        seconds_by_seed = cast(dict[str, Any], search.get("cpu_seconds_by_seed", {}))
        under_budget = any(
            float(seconds_by_seed.get(str(seed), 0)) < 1200 for seed in seeds
        )
        if len(set(seeds)) < 3 or under_budget:
            errors.append(f"{lottery} K{count}: search needs 3 seeds and 1200 CPU seconds")
        if (
            lottery == "DAILY_539"
            and count == 24
            and float(search.get("low_temperature_cpu_seconds", 0)) < 1800
        ):
            errors.append("DAILY_539 K24: low-temperature search needs 1800 CPU seconds")
        if lottery == "DAILY_539":
            main = [cast(list[int], ticket["main"]) for ticket in tickets]
            if len({tuple(ticket) for ticket in main}) != count:
                errors.append(f"{lottery} K{count}: duplicate tickets")
            if any(len(ticket) != 5 or len(set(ticket)) != 5 for ticket in main):
                errors.append(f"{lottery} K{count}: malformed ticket")
            if any(number < 1 or number > 39 for ticket in main for number in ticket):
                errors.append(f"{lottery} K{count}: number outside 1..39")
            repo_probability = exact_t539_success_probability(main)
            independent_loss = _independent_539_loss(main)
            denominator = 575_757
        elif lottery == "POWER_LOTTO":
            pairs = [
                (cast(list[int], ticket["main"]), int(ticket["second_zone"]))
                for ticket in tickets
            ]
            if len({(tuple(main), zone) for main, zone in pairs}) != count:
                errors.append(f"{lottery} K{count}: duplicate tickets")
            if any(
                len(main) != 6 or len(set(main)) != 6 or not 1 <= zone <= 8
                for main, zone in pairs
            ):
                errors.append(f"{lottery} K{count}: malformed ticket")
            if any(number < 1 or number > 38 for main, _zone in pairs for number in main):
                errors.append(f"{lottery} K{count}: first-zone number outside 1..38")
            repo_probability = exact_power_success(pairs)
            independent_loss = _independent_power_loss(tickets)
            denominator = 22_085_448
        else:
            errors.append(f"unsupported lottery {lottery}")
            continue
        recorded_loss = int(entry["losing_outcomes"])
        repo_loss = (
            denominator
            - repo_probability.numerator * denominator // repo_probability.denominator
        )
        if repo_probability.denominator == denominator:
            repo_loss = denominator - repo_probability.numerator
        if repo_loss != recorded_loss:
            errors.append(f"{lottery} K{count}: repo loss {repo_loss} != recorded {recorded_loss}")
        if independent_loss != recorded_loss:
            errors.append(
                f"{lottery} K{count}: independent loss {independent_loss} "
                f"!= recorded {recorded_loss}"
            )
        probability_text = f"{repo_probability.numerator}/{repo_probability.denominator}"
        if entry.get("probability") != probability_text:
            errors.append(
                f"{lottery} K{count}: recorded exact probability does not match repo scorer"
            )
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="verify all eight exact layouts")
    parser.add_argument("--certificate", type=Path, default=DEFAULT_CERTIFICATE)
    args = parser.parse_args(argv)
    if not args.check:
        parser.error("--check is required")
    errors = check_certificate(args.certificate)
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    print(f"PASS: checked 8 layouts in {args.certificate}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
