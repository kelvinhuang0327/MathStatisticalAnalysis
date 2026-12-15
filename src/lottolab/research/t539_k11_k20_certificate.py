"""Exact checks, upper bounds, local search and history check for 539 K11-K20.

Win: at least one ticket matches two or more of the five drawn numbers (any
prize, 普獎 included). A draw loses exactly when no two of its numbers share a
ticket, i.e. it is an independent 5-set of the graph whose edges are the pairs
inside tickets.

Upper bounds, valid for every K-ticket set (duplicates allowed):

* ``turan``: PR #716. Turan's theorem and double counting over subsets.
* ``deletion``: each independent 5-set of an s-vertex graph survives deleting
  any of the other s - 5 vertices, and deletions keep (s - 2) e / s edges on
  average. With a convex lower bound g_{s-1}, Jensen gives
  ``i_s(e) >= ceil(s / (s - 5) * g_{s-1}((s - 2) e / s))``; g_s is the lower
  convex hull of these integers, from ``i_5 = [e == 0]`` up to 39 vertices.
  K tickets give at most 10 K edges, and fewer edges never lose fewer draws.
* ``chain``: the removal step of ``other_lottery_bounds_r1`` chained from the
  exhaustively proven K=10 optimum (``t539_k8_k10_exhaustive_optimum_r1``).

The reported bound is the smallest of the three. Local search is single-number
replacement hill climbing with random kicks (iterated local search), resumable
from per-start checkpoints. The history check replays the R1 selection reader.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
from collections.abc import Sequence
from fractions import Fraction
from functools import cache
from itertools import combinations, pairwise
from math import ceil, comb, floor
from pathlib import Path
from typing import Any, Final, cast

import numpy as np
import numpy.typing as npt

from lottolab.application.other_lottery_layout_search import best_known_t539
from lottolab.application.t539_best_layout import exact_t539_success_probability
from lottolab.research.other_lottery_bounds_r1 import T539, step_bound

OUTCOMES: Final = comb(39, 5)
COUNTS: Final = tuple(range(11, 21))
REPO_ROOT: Final = Path(__file__).resolve().parents[3]
DESTINATION: Final = REPO_ROOT / "docs/research/t539-k11-k20-certificate.json"
K10_CERTIFICATE: Final = (
    REPO_ROOT / "docs/research/matrix-native-results/t539-k8-k10-exhaustive-optimum-r1.json"
)
SEARCH_STARTS: Final = 4

type Bools = npt.NDArray[np.bool_]


def guaranteed_losing_draws(vertices: int, edge_limit: int, subset_size: int) -> int:
    """Lower bound independent 5-sets from Turan's theorem and double counting.

    A graph without an independent 5-set has at least the edges of four
    balanced cliques. Count vertex subsets with fewer edges than that, using
    the maximum total edge incidences across all subsets. Each independent
    5-set occurs in exactly C(vertices-5, subset_size-5) such subsets.
    """
    if not 5 <= subset_size <= vertices or not 0 <= edge_limit <= comb(vertices, 2):
        raise ValueError("invalid graph size, edge limit, or subset size")
    q, r = divmod(subset_size, 4)
    threshold = r * comb(q + 1, 2) + (4 - r) * comb(q, 2)
    bad = edge_limit * comb(vertices - 2, subset_size - 2) // threshold
    good = max(0, comb(vertices, subset_size) - bad)
    containing = comb(vertices - 5, subset_size - 5)
    return (good + containing - 1) // containing


def turan_upper_bound(k: int) -> tuple[int, int]:
    """PR #716 bound: winning draws and the witness subset size."""
    if not 1 <= k <= 20:
        raise ValueError("expected K from 1 to 20")
    edges = min(10 * k, comb(39, 2))
    lower, size = max((guaranteed_losing_draws(39, edges, s), s) for s in range(5, 40))
    return OUTCOMES - lower, size


def lower_hull(values: Sequence[Fraction]) -> tuple[Fraction, ...]:
    """Largest convex function below ``values`` at 0..n, as its values there."""
    hull: list[tuple[int, Fraction]] = []
    for x, y in enumerate(values):
        while len(hull) >= 2:
            (x1, y1), (x2, y2) = hull[-2], hull[-1]
            if (y2 - y1) * (x - x1) >= (y - y1) * (x2 - x1):
                hull.pop()
            else:
                break
        hull.append((x, y))
    out = [Fraction(0)] * len(values)
    for (x1, y1), (x2, y2) in pairwise(hull):
        for x in range(x1, x2 + 1):
            out[x] = y1 + (y2 - y1) * (x - x1) / (x2 - x1)
    out[hull[-1][0]] = hull[-1][1]
    return tuple(out)


def _interpolate(values: Sequence[Fraction], x: Fraction) -> Fraction:
    low = floor(x)
    if low >= len(values) - 1:
        return values[-1]
    return values[low] + (values[low + 1] - values[low]) * (x - low)


@cache
def deletion_minorant(vertices: int = 39) -> tuple[Fraction, ...]:
    """Convex lower bound on independent 5-sets of a graph with e = 0.. edges."""
    if not 5 <= vertices <= 39:
        raise ValueError("expected 5 to 39 vertices")
    bound = tuple(Fraction(int(e == 0)) for e in range(comb(5, 2) + 1))
    for s in range(6, vertices + 1):
        raw = [
            Fraction(ceil(Fraction(s, s - 5) * _interpolate(bound, Fraction((s - 2) * e, s))))
            for e in range(comb(s, 2) + 1)
        ]
        bound = lower_hull(raw)
    return bound


def deletion_upper_bound(k: int) -> int:
    """Winning draws bound from the vertex-deletion recursion at 10 K edges."""
    if not 1 <= k <= 20:
        raise ValueError("expected K from 1 to 20")
    lower = deletion_minorant()[min(10 * k, comb(39, 2))]
    return OUTCOMES - ceil(lower)


def k10_optimum_wins() -> int:
    """Proven K=10 optimum from the committed exhaustive certificate."""
    data = cast(dict[str, Any], json.loads(K10_CERTIFICATE.read_text(encoding="utf-8")))
    counts = cast(dict[str, Any], data["payload"]["counts"])
    return int(counts["10"]["optimum"]["winning_draws"])


@cache
def chain_upper_bounds() -> dict[int, int]:
    """Removal bounds chained from the proven K=10 optimum while below 100%."""
    rows: dict[int, int] = {}
    previous = k10_optimum_wins()
    for k in COUNTS:
        bound, _ = step_bound(T539, k, previous)
        if bound >= OUTCOMES:
            break
        rows[k] = previous = bound
    return rows


def upper_bound(k: int) -> tuple[int, str]:
    """Smallest of the three valid bounds and the method that gives it.

    Ties keep PR #716's Turan bound, so a new method is named only when it helps.
    """
    candidates = {
        "turan": turan_upper_bound(k)[0],
        "deletion": deletion_upper_bound(k),
        "chain": chain_upper_bounds().get(k, OUTCOMES),
    }
    method = min(candidates, key=candidates.__getitem__)
    return candidates[method], method


def enumerate_wins(tickets: Sequence[Sequence[int]]) -> int:
    """Visit all 575,757 draws, independently of the recursive exact scorer."""
    masks = tuple(sum(1 << (n - 1) for n in ticket) for ticket in tickets)
    total = 0
    for draw in combinations(range(39), 5):
        mask = sum(1 << n for n in draw)
        total += any((mask & ticket).bit_count() >= 2 for ticket in masks)
    return total


# --- local search -----------------------------------------------------------------


@cache
def _draw_table() -> npt.NDArray[np.int8]:
    return np.array(list(combinations(range(39), 5)), dtype=np.int8)


def _hits(ticket: frozenset[int]) -> Bools:
    member = np.zeros(39, dtype=np.int8)
    member[sorted(ticket)] = 1
    return member[_draw_table()].sum(axis=1) >= 2


class SearchState:
    """Tickets on numbers 0..38 with per-draw counts of winning tickets."""

    def __init__(self, tickets: Sequence[frozenset[int]]) -> None:
        self.tickets = list(tickets)
        self.hit = [_hits(t) for t in self.tickets]
        self.count = np.sum(np.stack(self.hit), axis=0, dtype=np.int16)

    def value(self) -> int:
        return int(np.count_nonzero(self.count))

    def replace(self, index: int, ticket: frozenset[int]) -> None:
        new = _hits(ticket)
        self.count -= self.hit[index]
        self.count += new
        self.hit[index] = new
        self.tickets[index] = ticket

    def best_move(self, index: int) -> tuple[int, int, int, int]:
        """(value, neighbours evaluated, out, in) of the best one-number change."""
        others = (self.count - self.hit[index]) > 0
        base = int(np.count_nonzero(others))
        open_draws = _draw_table()[~others]
        ticket = self.tickets[index]
        best = (-1, -1, -1)
        evaluated = 0
        for out in sorted(ticket):
            member = np.zeros(39, dtype=np.int8)
            member[sorted(ticket - {out})] = 1
            matched = member[open_draws].sum(axis=1)
            two = int(np.count_nonzero(matched >= 2))
            one = np.bincount(open_draws[matched == 1].ravel(), minlength=39)
            for new in range(39):
                if new not in ticket:
                    evaluated += 1
                    value = base + two + int(one[new])
                    if value > best[0]:
                        best = (value, out, new)
        return best[0], evaluated, best[1], best[2]


def _random_layout(k: int, rng: random.Random) -> list[frozenset[int]]:
    while True:
        slots = list(range(39)) + [rng.randrange(39) for _ in range(5 * k - 39)]
        rng.shuffle(slots)
        tickets = [frozenset(slots[5 * j : 5 * j + 5]) for j in range(k)]
        if all(len(t) == 5 for t in tickets) and len(set(tickets)) == k:
            return tickets


def climb(state: SearchState, rng: random.Random) -> int:
    """Hill-climb to a local optimum; return the number of neighbours evaluated."""
    evaluated = 0
    improved = True
    while improved:
        improved = False
        current = state.value()
        order = list(range(len(state.tickets)))
        rng.shuffle(order)
        for index in order:
            value, count, out, new = state.best_move(index)
            evaluated += count
            if value > current:
                state.replace(index, (state.tickets[index] - {out}) | {new})
                current = value
                improved = True
    return evaluated


def swap_search(k: int, start: int, seconds: float, checkpoint: Path) -> dict[str, Any]:
    """Iterated local search; start 0 is the catalog layout, others are random.

    Resumes from ``checkpoint`` and stops after ``seconds`` of total run time.
    """
    record: dict[str, Any] = {}
    if checkpoint.exists():
        record = cast(dict[str, Any], json.loads(checkpoint.read_text(encoding="utf-8")))
        if record.get("done"):
            return record
    sessions = int(record.get("sessions", 0)) + 1
    rng = random.Random(1_000_003 * k + 7919 * start + sessions)
    catalog = best_known_t539(k)
    if catalog is None:
        raise ValueError(f"missing catalog entry K={k}")
    if record.get("best_tickets"):
        saved = cast(list[list[int]], record["best_tickets"])
        tickets = [frozenset(n - 1 for n in t) for t in saved]
    elif start == 0:
        tickets = [frozenset(n - 1 for n in t) for t in catalog.tickets]
    else:
        tickets = _random_layout(k, rng)
    state = SearchState(tickets)
    best_value, best_tickets = state.value(), list(state.tickets)
    evaluated = int(record.get("evaluated", 0))
    climbs = int(record.get("climbs", 0))
    start_value = int(record.get("start_value", best_value))
    began = time.monotonic() - float(record.get("seconds", 0.0))
    saved_at = time.monotonic()

    def save(done: bool) -> dict[str, Any]:
        result: dict[str, Any] = {
            "k": k,
            "start": start,
            "start_kind": "catalog" if start == 0 else "random",
            "start_value": start_value,
            "best_value": best_value,
            "best_tickets": [sorted(n + 1 for n in t) for t in best_tickets],
            "evaluated": evaluated,
            "climbs": climbs,
            "seconds": round(time.monotonic() - began, 1),
            "sessions": sessions,
            "done": done,
        }
        checkpoint.write_text(json.dumps(result) + "\n", encoding="utf-8")
        return result

    while time.monotonic() - began < seconds:
        evaluated += climb(state, rng)
        climbs += 1
        if state.value() >= best_value:
            best_value, best_tickets = state.value(), list(state.tickets)
        else:
            state = SearchState(best_tickets)
        for _ in range(rng.randint(2, 4)):
            index = rng.randrange(k)
            ticket = state.tickets[index]
            out = rng.choice(sorted(ticket))
            new = rng.choice([n for n in range(39) if n not in ticket])
            candidate = (ticket - {out}) | {new}
            if candidate not in state.tickets:
                state.replace(index, candidate)
        if time.monotonic() - saved_at > 20:
            saved_at = time.monotonic()
            save(False)
    return save(True)


def collect_search(directory: Path) -> dict[str, Any]:
    """Summarise finished per-start checkpoints of ``swap_search``."""
    keys = ("start_kind", "start_value", "best_value", "evaluated", "climbs", "seconds")
    per_k: list[dict[str, Any]] = []
    for k in COUNTS:
        starts = [
            cast(dict[str, Any], json.loads((directory / f"k{k}_s{s}.json").read_text()))
            for s in range(SEARCH_STARTS)
        ]
        if not all(start["done"] for start in starts):
            raise ValueError(f"search for K={k} has unfinished starts")
        per_k.append(
            {
                "k": k,
                "starts": [{key: start[key] for key in keys} for start in starts],
                "evaluated": sum(int(start["evaluated"]) for start in starts),
                "seconds": round(sum(float(start["seconds"]) for start in starts), 1),
                "best_value": max(int(start["best_value"]) for start in starts),
            }
        )
    return {
        "move": "replace one number of one ticket; best move per ticket in random "
        "ticket order; 2-4 random replacements after each local optimum",
        "starts_per_k": SEARCH_STARTS,
        "processes": 2,
        "evaluated": sum(int(row["evaluated"]) for row in per_k),
        "seconds": round(sum(float(row["seconds"]) for row in per_k), 1),
        "results": per_k,
    }


# --- history ----------------------------------------------------------------------


def history_check(database: Path) -> dict[str, Any]:
    """Full R1 selection: observed vs exact theory, two-sided exact, Holm over K11-K20."""
    from lottolab.research.t539_full_history_best_known_backtest_r2 import wins
    from lottolab.research.t539_full_history_layout_backtest_r1 import (
        exact_binomial,
        holm,
        load_selection,
    )

    draws, summary = load_selection(database)
    rows: list[dict[str, Any]] = []
    raw: list[Fraction] = []
    for k in COUNTS:
        best = best_known_t539(k)
        if best is None:
            raise ValueError(f"missing catalog entry K={k}")
        successes = sum(wins(best.tickets, draw) for draw in draws)
        tails = exact_binomial(successes, len(draws), best.probability)
        raw.append(tails.two_sided)
        rows.append(
            {
                "k": k,
                "success_periods": successes,
                "evaluation_periods": len(draws),
                "probability_exact": str(best.probability),
                "observed_minus_theory_pp": round(
                    float(100 * (Fraction(successes, len(draws)) - best.probability)), 6
                ),
                "p_two_sided": float(tails.two_sided),
            }
        )
    for row, adjusted in zip(rows, holm(raw), strict=True):
        row["p_holm"] = float(adjusted)
        row["holm_rejects_at_5pct"] = adjusted <= Fraction(1, 20)
    return {"dataset_summary": summary, "family": "K11-K20 two-sided exact, Holm", "results": rows}


# --- certificate ------------------------------------------------------------------


def _percent(value: Fraction) -> float:
    return round(float(100 * value), 6)


def build_certificate(
    history: dict[str, Any] | None, search: dict[str, Any] | None
) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for k in COUNTS:
        best = best_known_t539(k)
        if best is None:
            raise ValueError(f"missing catalog entry K={k}")
        wins = enumerate_wins(best.tickets)
        probability = Fraction(wins, OUTCOMES)
        if probability != best.probability or probability != exact_t539_success_probability(
            best.tickets
        ):
            raise ValueError(f"enumeration differs from catalog K={k}")
        bound, method = upper_bound(k)
        old_bound, subset_size = turan_upper_bound(k)
        if wins > bound:
            raise ValueError(f"catalog exceeds bound K={k}")
        rows.append(
            {
                "k": k,
                "tickets": best.tickets,
                "catalog_source": best.source,
                "enumerated_draws": OUTCOMES,
                "winning_draws": wins,
                "probability_exact": str(probability),
                "probability_percent": _percent(probability),
                "upper_bound_winning_draws": bound,
                "upper_bound_method": method,
                "upper_bound_exact": str(Fraction(bound, OUTCOMES)),
                "upper_bound_percent": _percent(Fraction(bound, OUTCOMES)),
                "gap_pp_exact": str(Fraction(100 * (bound - wins), OUTCOMES)),
                "gap_pp": _percent(Fraction(bound - wins, OUTCOMES)),
                "chain_upper_bound": chain_upper_bounds().get(k),
                "deletion_upper_bound": deletion_upper_bound(k),
                "pr716_upper_bound_winning_draws": old_bound,
                "pr716_witness_subset_size": subset_size,
                "pr716_gap_pp": _percent(Fraction(old_bound - wins, OUTCOMES)),
                "global_optimality": "proved" if bound == wins else "not proved",
            }
        )
    return {
        "event": "at least one ticket matches two or more drawn numbers",
        "method": "Exhaust all C(39,5) draws; upper bound is the smallest of the "
        "Turan double count (PR #716), the vertex-deletion recursion and the "
        "removal chain from the proven K=10 optimum.",
        "edge_limit": "At most 10 distinct pair edges per ticket.",
        "upper_bound_scope": "All K-ticket sets, including duplicates; not tight.",
        "k10_optimum_winning_draws": k10_optimum_wins(),
        "results": rows,
        "local_search": search,
        "full_history": history,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("search", help="run or resume local search checkpoints")
    run.add_argument("directory", type=Path)
    run.add_argument("--seconds", type=float, default=300.0)
    run.add_argument("--k", type=int, nargs="+", default=list(COUNTS))
    write = sub.add_parser("write", help="rebuild the certificate JSON")
    write.add_argument("--database", type=Path, help="read-only draw DB snapshot")
    write.add_argument("--search", type=Path, help="finished search checkpoint directory")
    args = parser.parse_args(argv)
    if args.command == "search":
        directory = cast(Path, args.directory)
        directory.mkdir(parents=True, exist_ok=True)
        for k in cast(list[int], args.k):
            for start in range(SEARCH_STARTS):
                result = swap_search(
                    k, start, cast(float, args.seconds), directory / f"k{k}_s{start}.json"
                )
                print(f"K={k} start={start} best={result['best_value']}", flush=True)
        return 0
    previous: dict[str, Any] = {}
    if DESTINATION.exists():
        previous = cast(dict[str, Any], json.loads(DESTINATION.read_text(encoding="utf-8")))
    database = cast(Path | None, args.database)
    search_dir = cast(Path | None, args.search)
    history = history_check(database) if database else previous.get("full_history")
    search = collect_search(search_dir) if search_dir else previous.get("local_search")
    payload = build_certificate(history, search)
    DESTINATION.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
