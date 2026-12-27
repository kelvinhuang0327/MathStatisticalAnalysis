#!/usr/bin/env python3
"""Benchmark the independent 539 engine without accessing any database."""
from __future__ import annotations

import argparse
import json
import resource
import statistics
import sys
import time
import tracemalloc
from pathlib import Path

from lottolab.application import t539_exact_expectation as engine
from lottolab.application.t539_best_layout import BEST_LAYOUT_TICKETS


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    rows: list[dict[str, object]] = []
    for count in range(1, 26):
        tickets = BEST_LAYOUT_TICKETS[25][:count]
        engine.clear_expectation_cache()
        start = time.perf_counter_ns()
        result = engine.exact_expectation(tickets)
        cold_ns = time.perf_counter_ns() - start
        warm: list[int] = []
        for _ in range(20):
            start = time.perf_counter_ns()
            assert engine.exact_expectation(tickets) == result
            warm.append(time.perf_counter_ns() - start)
        start = time.perf_counter_ns()
        brute = engine.enumerate_draws(tickets)
        brute_ns = time.perf_counter_ns() - start
        if result.winning_draws != brute:
            raise AssertionError(f"count {count}: inconsistent numerator")
        engine.clear_expectation_cache()
        tracemalloc.start()
        measured = engine.exact_expectation(tickets)
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        assert measured == result
        rows.append({"tickets": count, "winning_draws": result.winning_draws,
                     "method": result.method, "cold_ms": cold_ns / 1e6,
                     "warm_median_ms": statistics.median(warm) / 1e6,
                     "warm_max_ms": max(warm) / 1e6, "brute_ms": brute_ns / 1e6,
                     "peak_traced_bytes": peak,
                     "process_peak_rss_bytes": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
                     * (1 if sys.platform == "darwin" else 1024)})
        print(json.dumps(rows[-1]), flush=True)
    args.output.write_text(json.dumps({"results": rows}, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
