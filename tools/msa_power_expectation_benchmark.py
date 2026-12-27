#!/usr/bin/env python3
"""Measure cold and cached Power Lotto expectation and independent enumeration."""

from __future__ import annotations

import argparse
import json
import resource
import subprocess
import sys
import time
from pathlib import Path

from lottolab.application.power_exact_expectation import brute_force_numerator, exact_expectation
from lottolab.application.power_lotto_best_layout import BEST_LAYOUT_TICKETS


def tickets(count: int) -> tuple[tuple[tuple[int, ...], int], ...]:
    if count in BEST_LAYOUT_TICKETS:
        rows = BEST_LAYOUT_TICKETS[count]
    else:
        rows = tuple(
            (tuple(sorted({(i * 7 + j * 5) % 38 + 1 for j in range(6)})), i % 8 + 1)
            for i in range(count)
        )
    if count in (2, 16):
        return tuple((numbers, 1) for numbers, _ in rows)
    return rows


def measure(count: int, brute: bool) -> dict[str, object]:
    rows = tickets(count)
    started = time.perf_counter()
    result = exact_expectation(rows)
    cold = time.perf_counter() - started
    started = time.perf_counter()
    cached = exact_expectation(rows)
    cached_time = time.perf_counter() - started
    row: dict[str, object] = {
        "tickets": count,
        "numerator": result.numerator,
        "cold_seconds": cold,
        "cached_seconds": cached_time,
    }
    assert result == cached
    if brute:
        started = time.perf_counter()
        observed = brute_force_numerator(rows)
        duration = time.perf_counter() - started
        row.update(
            {
                "enumerated_numerator": observed,
                "enumeration_seconds": duration,
                "speedup": duration / cold,
                "difference": result.numerator - observed,
            }
        )
    row["peak_rss_bytes"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return row


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path)
    parser.add_argument("--worker", type=int)
    parser.add_argument("--brute", action="store_true")
    args = parser.parse_args()
    if args.worker is not None:
        print(json.dumps(measure(args.worker, args.brute)))
        return
    if args.output is None:
        parser.error("--output is required")
    results: list[object] = []
    for count in range(1, 21):
        command = [sys.executable, "-B", __file__, "--worker", str(count)]
        if count in (1, 2, 3, 5, 8, 10, 16, 20):
            command.append("--brute")
        result = subprocess.run(command, check=True, capture_output=True, text=True)
        row = json.loads(result.stdout)
        results.append(row)
        args.output.write_text(json.dumps({"results": results}, indent=2) + "\n", encoding="utf-8")
        if row.get("difference", 0) != 0:
            raise SystemExit(f"enumeration mismatch at {count} tickets")


if __name__ == "__main__":
    main()
