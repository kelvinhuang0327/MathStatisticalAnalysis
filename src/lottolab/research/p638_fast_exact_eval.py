"""Fast exact incremental objective for Power Lotto layouts (task PWF).

Pure combinatorics: no draw history and no database access. The C helper
``p638_fast_exact_eval.c`` scores single-number moves, zone swaps and zone moves
exactly over all 8 * C(38, 6) = 22,085,448 draws, using per-4-set pair bitmaps
(cover count 0 / 1) and inclusion-exclusion tables instead of re-enumerating the
affected draws, and drives a full-neighbourhood tabu search. ``selftest`` checks
every delta against an independent direct full count; ``tabu`` re-counts directly
at every restart and at the end and exits 3 on any mismatch.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Final, cast

from lottolab.application.power_lotto_searched_layouts_r2 import current_best_power
from lottolab.research.p638_k10_k20_anneal_search_r3 import (
    PowerLayout,
    canonical,
    exact_losing_outcomes,
    format_layout_text,
    parse_layout_text,
)

SOURCE_PATH: Final = Path(__file__).with_suffix(".c")
RESULT_PATH: Final = (
    Path(__file__).resolve().parents[3] / "docs/certificates/p638-k10-k15-fast-eval-pwf.json"
)


def source_stamp() -> str:
    return hashlib.sha256(SOURCE_PATH.read_bytes()).hexdigest()


def compile_helper(directory: Path, *, native: bool = False) -> Path:
    """Build the helper; ``native=True`` enables AVX-512 where the host has it."""
    compiler = shutil.which("cc")
    if compiler is None:
        raise RuntimeError("a C compiler (cc) is required")
    binary = directory / ("p638_fast_exact_eval_native" if native else "p638_fast_exact_eval")
    flags = ["-O3", "-std=c11", "-Wall", "-Wextra", "-Wno-maybe-uninitialized"]
    if native:
        flags.append("-march=native")
    subprocess.run(
        [compiler, *flags, "-o", str(binary), str(SOURCE_PATH), "-lm"],
        check=True,
        capture_output=True,
        text=True,
    )
    return binary


def _run(binary: Path, args: Sequence[str]) -> str:
    done = subprocess.run(
        [str(binary), *args], stdin=subprocess.DEVNULL, check=True, capture_output=True, text=True
    )
    return done.stdout.strip().splitlines()[-1]


def _with_layout(layout: PowerLayout, directory: Path) -> Path:
    path = directory / f"layout_k{len(layout)}.txt"
    path.write_text(format_layout_text(canonical(layout)), encoding="utf-8")
    return path


def verify(binary: Path, layout: PowerLayout, directory: Path) -> int:
    """Exact losing outcomes by the helper's direct full count."""
    path = _with_layout(layout, directory)
    return int(_run(binary, ["verify", str(len(layout)), str(path)]))


def table_and_direct(binary: Path, layout: PowerLayout, directory: Path) -> tuple[int, int]:
    """Losing outcomes from the incremental tables and from the helper's direct count."""
    path = _with_layout(layout, directory)
    line = cast(dict[str, Any], json.loads(_run(binary, ["local", str(len(layout)), str(path)])))
    return int(line["loss"]), int(line["direct"])


def selftest(
    binary: Path, layout: PowerLayout, n: int, seed: int, directory: Path
) -> dict[str, Any]:
    """Random moves (half committed); every delta compared with a direct full count."""
    path = _with_layout(layout, directory)
    line = _run(binary, ["selftest", str(len(layout)), str(path), str(n), str(seed)])
    return cast(dict[str, Any], json.loads(line))


def tabu(
    binary: Path, layout: PowerLayout, cpu_seconds: float, seed: int, directory: Path
) -> tuple[dict[str, Any], PowerLayout]:
    """Run the tabu search; returns the summary and the best layout it saved."""
    path = _with_layout(layout, directory)
    out = directory / f"best_k{len(layout)}_{seed}.txt"
    line = _run(
        binary,
        ["tabu", str(len(layout)), str(path), str(cpu_seconds), str(seed), str(out), "free"],
    )
    return cast(dict[str, Any], json.loads(line)), parse_layout_text(
        out.read_text(encoding="utf-8"), len(layout)
    )


def current_layout(k: int) -> PowerLayout:
    best = current_best_power(k)
    if best is None:
        raise ValueError(f"no stored Power Lotto layout for K={k}")
    return canonical(best.tickets)


def check_results(path: Path = RESULT_PATH) -> list[str]:
    """Re-check the recorded NO_IMPROVEMENT rows against the stored layouts (Python exact)."""
    data = cast(dict[str, Any], json.loads(path.read_text(encoding="utf-8")))
    errors: list[str] = []
    if data.get("draw_data_used") is not False:
        errors.append("draw_data_used must be false")
    if data.get("helper_source_sha256") != source_stamp():
        errors.append("helper source hash differs from the recorded run")
    for row in cast(list[dict[str, Any]], data["results"]):
        k = int(row["K"])
        loss = exact_losing_outcomes(current_layout(k))
        if loss != int(row["losing_outcomes"]):
            errors.append(f"K={k}: stored layout loses {loss}, recorded {row['losing_outcomes']}")
        if row["status"] == "NO_IMPROVEMENT" and int(row["best_found_losing_outcomes"]) < loss:
            errors.append(f"K={k}: NO_IMPROVEMENT but search found fewer losing outcomes")
    return errors


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="re-check the recorded result file")
    parser.add_argument("--selftest", type=int, metavar="K", help="selftest on the stored layout")
    parser.add_argument("--n", type=int, default=200)
    parser.add_argument("--seed", type=int, default=1)
    args = parser.parse_args(argv)
    if args.check:
        errors = check_results()
        print("\n".join(errors) if errors else "OK")
        return 1 if errors else 0
    if args.selftest is not None:
        with tempfile.TemporaryDirectory() as tmp:
            binary = compile_helper(Path(tmp), native=True)
            layout = current_layout(args.selftest)
            print(json.dumps(selftest(binary, layout, args.n, args.seed, Path(tmp))))
        return 0
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
