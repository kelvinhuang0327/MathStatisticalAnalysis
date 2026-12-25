"""Tighter Big Lotto OFFICIAL_ANY_PRIZE ceilings for 16-20 tickets (R3).

R1 (``biglotto_overlap_lp_upper_bounds_r1``) bounds the union of winning 7-sets
by a linear program over number degrees, pair overlaps and ticket-triple types.
Its optimum for 16-19 tickets spreads the triple overlaps in a way no
portfolio can: it ignores how the overlaps sit on each ticket. R3 adds one
count per ticket and keeps every R1 row, so each R3 program is the R1 program
with more constraints.

For a ticket ``A`` let ``o_A = sum over B != A of |A & B| = sum over x in A of
(d_x - 1)``, where ``d_x`` is the number of tickets holding ``x``. The new
variables ``q_o`` count tickets with ``o_A = o``. They satisfy:

* ``sum q_o = K`` and ``sum o q_o = sum d (d - 1) n_d``.
* For a triple with pairwise overlaps ``t1, t2, t3`` let
  ``sym = t1 t2 + t1 t3 + t2 t3``. Summing ``|A & B| |A & C|`` over every
  ticket ``A`` and pair ``B, C`` of other tickets gives
  ``2 sum_types sym y = sum o^2 q_o - 2 sum t^2 P_t``.
* For any ``s >= 0``, ``6 s - o_A = sum_{x in A} (s + 1 - d_x)``, so
  ``sum (6 s - o)+ q_o <= sum d (s + 1 - d)+ n_d``; likewise
  ``sum (o - 6 s)+ q_o <= sum d (d - 1 - s)+ n_d``.
* Range. ``o_A`` is at most the sum of ``high_i - 1`` over the box's six
  largest degrees. With top degree ``top >= 2`` at most
  ``h = floor((49 top - 6 K) / (top - 1))`` numbers have degree 1 (every
  number is on 1..top tickets and the degrees add up to ``6 K``), every other
  number of ``A`` adds at least 1 to ``o_A``, so ``o_A >= 6 - min(6, h)``.
  ``q_o`` exists only inside this range.

The certificate format, the weak-duality check and the branch and bound over
degree boxes are R1's. K16 starts from R1's K15 bound (``max_overlap`` only
needs a valid bound one ticket smaller); later rows chain on R3's own bounds.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Sequence
from math import comb
from pathlib import Path
from typing import Any, Final

from lottolab.research import biglotto_overlap_lp_upper_bounds_r1 as r1
from lottolab.research.b649_k11_upper_bound_r1 import BIG_LOTTO_ANY_PRIZE, Instance

CERTIFICATE_PATH = (
    r1.REPO_ROOT / "docs/research/matrix-native-results/biglotto-overlap-lp-upper-bounds-r3.json"
)
CHECK_COMMAND = (
    "PYTHONPATH=src python -m lottolab.research.biglotto_overlap_lp_upper_bounds_r3 --check"
)
TASK_ID: Final = "BIGLOTTO_OVERLAP_LP_UPPER_BOUNDS_R3"
FIRST_TICKET_COUNT: Final = 16
LAST_TICKET_COUNT: Final = 20

# Upper bounds in (main draw, special) outcomes, recomputed by ``--check``.
CERTIFIED_BOUND_OUTCOMES: Final[dict[int, int]] = {
    16: 264_496_456,
    17: 277_438_336,
    18: 289_759_456,
    19: 302_074_724,
    20: 314_799_870,
}


def ticket_overlap_range(instance: Instance, ticket_count: int, box: r1.Box) -> range:
    """Values ``o_A`` can take for a full-support portfolio inside ``box``."""
    size = instance.ticket_size
    highs = [box[min(i, len(box) - 1)][1] for i in range(size)]
    top = highs[0]
    most = sum(high - 1 for high in highs)
    if top < 2:
        return range(0, most + 1)
    singles = (instance.pool * top - ticket_count * size) // (top - 1)
    least = size - min(size, max(0, singles))
    return range(least, most + 1)


def build_model(instance: Instance, ticket_count: int, box: r1.Box, overlap_cap: int) -> r1.Model:
    """R1's program for ``box`` plus the per-ticket overlap rows."""
    base = r1.build_model(instance, ticket_count, box, overlap_cap)
    k, size = ticket_count, instance.ticket_size
    top = box[0][1]
    degrees = range(1, top + 1)
    values = ticket_overlap_range(instance, k, box)
    q = {o: f"q{o}" for o in values}
    upper = dict(base.upper)
    upper.update(dict.fromkeys(q.values(), k))
    types = [name for name in base.upper if name.startswith("y")]
    rows = list(base.rows)

    def add(label: str, equality: bool, coefficients: dict[str, int], rhs: int = 0) -> None:
        kept = {variable: value for variable, value in coefficients.items() if value}
        rows.append(r1.Row(label, equality, kept, rhs))

    add("tickets", True, {q[o]: 1 for o in values}, k)
    add(
        "ticket_overlap_sum",
        True,
        {**{q[o]: o for o in values}, **{f"n{d}": -d * (d - 1) for d in degrees}},
    )
    square: dict[str, int] = {}
    for name in types:
        t1, t2, t3 = (int(char) for char in name[1:4])
        square[name] = 2 * (t1 * t2 + t1 * t3 + t2 * t3)
    for o in values:
        square[q[o]] = -o * o
    for t in range(overlap_cap + 1):
        square[f"P{t}"] = 2 * t * t
    add("ticket_square", True, square)
    for s in range(top + 1):
        add(
            f"ticket_low_{s}",
            False,
            {
                **{q[o]: max(0, size * s - o) for o in values},
                **{f"n{d}": -d * max(0, s + 1 - d) for d in degrees},
            },
        )
        add(
            f"ticket_high_{s}",
            False,
            {
                **{q[o]: max(0, o - size * s) for o in values},
                **{f"n{d}": -d * max(0, d - 1 - s) for d in degrees},
            },
        )
    return r1.Model(tuple(rows), upper, base.objective)


def _previous_bounds_sets(ticket_count: int, computed: dict[int, int]) -> int:
    if ticket_count == FIRST_TICKET_COUNT:
        return r1.CERTIFIED_BOUND_OUTCOMES[FIRST_TICKET_COUNT - 1] // 7
    return computed[ticket_count - 1]


def build_certificate(*, max_nodes: int = 100_000, progress: Path | None = None) -> dict[str, Any]:
    instance = BIG_LOTTO_ANY_PRIZE
    computed: dict[int, int] = {}
    rows: list[dict[str, Any]] = []
    for k in range(FIRST_TICKET_COUNT, LAST_TICKET_COUNT + 1):
        started = time.monotonic()
        previous = _previous_bounds_sets(k, computed)
        leaves = r1.search_leaves(instance, k, previous, max_nodes=max_nodes, builder=build_model)
        computed[k] = r1.bound_sets(leaves)
        rows.append(
            {
                "ticket_count": k,
                "max_overlap": r1.max_overlap(instance, previous),
                "upper_bound_outcomes": computed[k] * instance.outcome_size,
                "leaves": [
                    {"box": [list(pair) for pair in leaf.box], "duals": leaf.duals}
                    for leaf in sorted(leaves, key=lambda leaf: leaf.box)
                ],
            }
        )
        line = (
            f"K={k} bound {computed[k] * instance.outcome_size} "
            f"({computed[k] / comb(49, 7):.4%}) leaves {len(leaves)} "
            f"seconds {time.monotonic() - started:.0f}"
        )
        print(line, flush=True)
        if progress is not None:
            with progress.open("a", encoding="utf-8") as handle:
                handle.write(f"- {line}\n")
    payload: dict[str, Any] = {
        "task_id": TASK_ID,
        "event": "OFFICIAL_ANY_PRIZE",
        "status": "UPPER_BOUNDS_PROVEN_OPTIMA_OPEN",
        "dual_scale": r1.DUAL_SCALE,
        "degree_depth": r1.DEGREE_DEPTH,
        "k15_bound_outcomes": r1.CERTIFIED_BOUND_OUTCOMES[FIRST_TICKET_COUNT - 1],
        "rows": rows,
        "check_command": CHECK_COMMAND,
    }
    return {"payload": payload, "payload_sha256": r1._canonical_sha256(payload)}  # pyright: ignore[reportPrivateUsage]


def recompute_bounds(payload: dict[str, Any]) -> tuple[dict[int, int], list[str]]:
    """Bounds in outcomes recomputed from the stored multipliers, plus any problems."""
    instance = BIG_LOTTO_ANY_PRIZE
    computed: dict[int, int] = {}
    problems: list[str] = []
    rows = payload["rows"]
    expected = list(range(FIRST_TICKET_COUNT, LAST_TICKET_COUNT + 1))
    if [row["ticket_count"] for row in rows] != expected:
        return {}, ["rows do not list every ticket count in order"]
    for row in rows:
        k = row["ticket_count"]
        overlap_cap = r1.max_overlap(instance, _previous_bounds_sets(k, computed))
        boxes: list[r1.Box] = [tuple((a, b) for a, b in leaf["box"]) for leaf in row["leaves"]]
        if not r1.covers_every_degree_vector(instance, k, boxes):
            problems.append(f"K={k} boxes miss some degree vector")
        worst = max(
            r1.certified_value(build_model(instance, k, box, overlap_cap), leaf["duals"])
            for box, leaf in zip(boxes, row["leaves"], strict=True)
        )
        computed[k] = worst.numerator // worst.denominator
        if row["upper_bound_outcomes"] != computed[k] * instance.outcome_size:
            problems.append(f"K={k} bound differs from the recomputation")
    return {k: v * instance.outcome_size for k, v in computed.items()}, problems


def check_certificate(path: Path = CERTIFICATE_PATH) -> list[str]:
    """Recompute the certificate and list every difference (empty means it checks)."""
    stored = json.loads(path.read_text(encoding="utf-8"))
    payload = stored.get("payload")
    if not isinstance(payload, dict):
        return ["certificate has no payload"]
    problems: list[str] = []
    if stored.get("payload_sha256") != r1._canonical_sha256(payload):  # pyright: ignore[reportPrivateUsage, reportUnknownArgumentType]
        problems.append("payload_sha256 does not match the payload")
    bounds, found = recompute_bounds(payload)  # pyright: ignore[reportUnknownArgumentType]
    problems += found
    if bounds != CERTIFIED_BOUND_OUTCOMES:
        problems.append("CERTIFIED_BOUND_OUTCOMES differs from the certificate")
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true", help="recompute and compare")
    group.add_argument("--write", action="store_true", help="write the certificate (OR-Tools)")
    parser.add_argument("--output", type=Path, default=CERTIFICATE_PATH)
    parser.add_argument("--max-nodes", type=int, default=100_000)
    parser.add_argument("--progress", type=Path)
    args = parser.parse_args(argv)
    if args.write:
        certificate = build_certificate(max_nodes=args.max_nodes, progress=args.progress)
        text = json.dumps(certificate, separators=(",", ":"), ensure_ascii=False) + "\n"
        args.output.write_text(text, encoding="utf-8")
        return 0
    problems = check_certificate(args.output)
    for problem in problems:
        print(f"FAIL: {problem}", file=sys.stderr)
    print("OK" if not problems else "FAILED")
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())
