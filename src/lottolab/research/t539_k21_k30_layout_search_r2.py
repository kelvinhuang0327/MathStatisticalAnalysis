"""Fixed-seed DAILY_539 search for a strictly increasing K=21..30 series.

Run with python -B -m lottolab.research.t539_k21_k30_layout_search_r2.
Scores count outcomes, never historical draws. The joint constraint matters:
a separate 23-ticket witness already covers every outcome. The series is a
heuristic, with no claim of individual optimality or predictive performance.
"""

from __future__ import annotations

import json
import random
from collections.abc import Iterator
from fractions import Fraction
from itertools import combinations
from pathlib import Path
from typing import TypedDict

from lottolab.application.t539_best_layout import exact_t539_success_probability
from lottolab.research.t539_k10_k20_layout_search_r2 import (
    OUTCOMES,
    SINGLE,
    Layout,
    balanced_start,
    canonical,
    digest,
    score,
)

RESEARCH = Path(__file__).resolve().parents[3] / "docs/research"
DESTINATION = RESEARCH / "t539-k21-k30-layout-search-r2.json"
BOUNDS = RESEARCH / "matrix-native-results/other-lottery-bounds-r1.json"
SEED = 20261213
LAST_K = 30
ATTEMPTS = 1500
BALANCED_STARTS = 2


class ResultRow(TypedDict):
    k: int
    tickets: Layout
    tickets_sha256: str
    probability: str
    iid: str
    structural_gain: str
    uncovered_5_cliques: int
    upper_bound: str | None


def pr658_layout() -> Layout:
    """Use the committed result directly, independent of catalog updates."""
    source = RESEARCH / "t539-k10-k20-layout-search-r2.json"
    rows = json.loads(source.read_text(encoding="utf-8"))["results"]
    (row,) = (r for r in rows if r["k"] == 20)
    layout = canonical(row["tickets"])
    if (
        len(layout) != 20
        or digest(layout) != row["tickets_sha256"]
        or Fraction(row["probability"]) != Fraction(score(layout), OUTCOMES)
        or Fraction(row["probability"]) != Fraction(187981, 191919)
    ):
        raise ValueError("unexpected PR #658 starting layout")
    return layout


def upper_bounds(source: Path = BOUNDS) -> dict[int, Fraction]:
    games = json.loads(source.read_text(encoding="utf-8"))["payload"]["games"]
    return {
        row["ticket_count"]: Fraction(row["upper_bound_probability"])
        for row in games["DAILY_539"]["upper_bounds"]
    }


# Split eight numbers into four pairs. Each of the three partitions into
# two pairs of pairs gets a new number on both tickets. Only the three
# pairs within {9, 10, 11} are missing from this 11-number block.
_OPEN_ELEVEN: Layout = (
    (1, 2, 3, 4, 9),
    (5, 6, 7, 8, 9),
    (1, 2, 5, 6, 10),
    (3, 4, 7, 8, 10),
    (1, 2, 7, 8, 11),
    (3, 4, 5, 6, 11),
)


def _block_start(k: int) -> Layout:
    """High-coverage starts complement the globally balanced random starts."""
    if k == 21:
        # Three open blocks and a covered six. Each spare slot links a
        # different block to four of the six numbers.
        blocks = [tuple(n + shift for n in t) for shift in (0, 11, 22) for t in _OPEN_ELEVEN]
        return canonical(
            [
                *blocks,
                (9, 34, 35, 36, 37),
                (20, 34, 35, 38, 39),
                (31, 36, 37, 38, 39),
            ]
        )
    # Cover the pairs inside 12..22, 23..32 and 33..39. The spare slots
    # cover (10, 11) and link 9 to 33..36. Every miss must then contain
    # 9, one of 10..11, one of 15..22, one of 23..32 and one of 37..39.
    return canonical(
        (
            *_OPEN_ELEVEN,
            (10, 11, 12, 13, 14),
            (12, 15, 16, 19, 20),
            (12, 17, 18, 21, 22),
            (13, 15, 17, 19, 21),
            (13, 16, 18, 20, 22),
            (14, 15, 18, 19, 22),
            (14, 16, 17, 20, 21),
            (23, 24, 28, 31, 32),
            (23, 24, 27, 29, 30),
            (23, 25, 26, 28, 30),
            (24, 25, 26, 29, 31),
            (26, 27, 28, 29, 32),
            (25, 27, 30, 31, 32),
            (9, 33, 34, 35, 36),
            (33, 34, 37, 38, 39),
            (35, 36, 37, 38, 39),
        )
    )


def full_cover() -> Layout:
    """Cover all remaining misses. Any distinct extra tickets preserve coverage."""
    return canonical((*_block_start(22), (9, 10, 37, 38, 39)))


def uncovered(layout: Layout) -> Iterator[tuple[int, ...]]:
    """Enumerate cliques of uncovered pairs in increasing vertex order."""
    forward = [set(range(n + 1, 40)) for n in range(40)]
    for ticket in layout:
        for a, b in combinations(sorted(ticket), 2):
            forward[a].discard(b)

    def visit(prefix: tuple[int, ...], tail: set[int]) -> Iterator[tuple[int, ...]]:
        if len(prefix) == 5:
            yield prefix
        elif len(prefix) + len(tail) >= 5:
            for n in sorted(tail):
                yield from visit((*prefix, n), tail & forward[n])

    yield from visit((), forward[0])


def best_extension(previous: Layout) -> Layout:
    """Find an exact best feasible addition, with lexicographic tie breaking.

    One bit per uncovered draw. A ticket wins a draw once two of its
    numbers belong to the draw. Existing tickets have zero gain.
    """
    masks = [0] * 40
    count = 0
    for draw in uncovered(previous):
        for n in draw:
            masks[n] |= 1 << count
        count += 1
    if OUTCOMES - count != score(previous):
        raise ValueError("uncovered clique enumeration disagrees with score")
    remaining_rows = LAST_K - (len(previous) + 1)
    max_gain = count - remaining_rows
    if max_gain <= 0:
        raise ValueError("insufficient misses for strict increases")
    best_gain = 0
    addition = None
    for ticket in combinations(range(1, 40), 5):
        seen = wins = 0
        for n in ticket:
            wins |= seen & masks[n]
            seen |= masks[n]
        gain = wins.bit_count()
        if best_gain < gain <= max_gain:
            best_gain, addition = gain, ticket
            if gain == max_gain:
                break
    if addition is None:
        raise ValueError("no strictly improving feasible extension")
    result = canonical((*previous, addition))
    if score(result) != OUTCOMES - count + best_gain:
        raise ValueError("extension gain disagrees with score")
    return result


def _neighbor(layout: Layout, rng: random.Random, *, swap: bool) -> Layout | None:
    rows = list(layout)
    i, j = rng.sample(range(len(rows)), 2)
    a = rng.choice(rows[i])
    b = rng.choice(rows[j]) if swap else rng.randint(1, 39)
    if b in rows[i] or (swap and a in rows[j]):
        return None
    rows[i] = tuple(sorted((set(rows[i]) - {a}) | {b}))
    if swap:
        rows[j] = tuple(sorted((set(rows[j]) - {b}) | {a}))
    if len(set(rows)) != len(rows):
        return None
    return tuple(sorted(rows))


def search(previous: Layout, *, seed: int, attempts: int = ATTEMPTS) -> Layout:
    """Climb independently from the best feasible extension and fresh starts.

    Strict increases cost at least one outcome per remaining row. Discard
    moves exceeding that integer ceiling, even when they reach full coverage.
    """
    previous = canonical(previous)
    k = len(previous) + 1
    if not 21 <= k <= LAST_K or attempts < 1:
        raise ValueError("expected K=21..30 and positive attempts")
    rng = random.Random(seed)
    ceiling = OUTCOMES - (LAST_K - k)
    best = best_extension(previous)
    best_score = score(best)
    starts = [best]
    if k in (21, 22):
        starts.append(_block_start(k))
    starts.extend(balanced_start(k, rng) for _ in range(BALANCED_STARTS))
    for current in starts:
        value = score(current)
        if value > ceiling:
            continue
        for step in range(attempts):
            if value == ceiling:
                break
            candidate = _neighbor(current, rng, swap=bool(step % 2))
            if candidate is None:
                continue
            wins = score(candidate)
            if value < wins <= ceiling:
                current, value = candidate, wins
        if value > best_score:
            best, best_score = current, value
    return best


def result_row(layout: Layout, bound: Fraction | None) -> ResultRow:
    """Cross-check the exact result before serializing any probability."""
    layout = canonical(layout)
    k = len(layout)
    wins = score(layout)
    p = Fraction(wins, OUTCOMES)
    iid = 1 - (1 - SINGLE) ** k
    if p != exact_t539_success_probability(layout):
        raise ValueError(f"independent Fraction mismatch for K={k}")
    if bound is not None and p > bound:
        raise ValueError(f"upper bound exceeded for K={k}")
    renamed = tuple(tuple(40 - n for n in t) for t in layout)
    if score(renamed) != wins:
        raise ValueError(f"relabeling changed coverage for K={k}")
    return {
        "k": k,
        "tickets": layout,
        "tickets_sha256": digest(layout),
        "probability": str(p),
        "iid": str(iid),
        "structural_gain": str(p - iid),
        "uncovered_5_cliques": OUTCOMES - wins,
        "upper_bound": str(bound) if bound is not None else None,
    }


def build_results() -> dict[str, object]:
    bounds = upper_bounds()
    previous = pr658_layout()
    starting_hash = digest(previous)
    rows: list[ResultRow] = []
    print("K | p_iid % | p_layout | p_layout % | gain pp | uncovered_5_cliques | tickets_sha256")
    for k in range(21, LAST_K + 1):
        layout = search(previous, seed=SEED + k)
        row = result_row(layout, bounds.get(k))
        iid = Fraction(row["iid"])
        p = Fraction(row["probability"])
        if row["k"] != k or p <= Fraction(score(previous), OUTCOMES):
            raise ValueError(f"invalid sequence at K={k}")
        rows.append(row)
        previous = layout
        print(
            f"{k} | {100 * iid:.6f} | {p} | {100 * p:.6f} | {100 * (p - iid):+.6f} | "
            f"{row['uncovered_5_cliques']} | {row['tickets_sha256']}",
            flush=True,
        )
    witness = result_row(full_cover(), bounds.get(23))
    if witness["k"] != 23 or witness["uncovered_5_cliques"] != 0:
        raise ValueError("invalid full cover")
    print("Fraction_error=0 strict_monotonicity=PASS relabeling=PASS legality=PASS")
    print(f"matching_bounds={len(bounds.keys() & set(range(21, LAST_K + 1)))}")
    print(
        f"full_cover_k={witness['k']} p={witness['probability']} "
        f"tickets_sha256={witness['tickets_sha256']}"
    )
    return {
        "game": "DAILY_539",
        "event": "any ticket matches at least two",
        "outcomes": OUTCOMES,
        "single": str(SINGLE),
        "method": "fixed-seed hill climbing with exact independent five-set counts",
        "constraint": "strict increase from K=20 through K=30, not per-K optima",
        "pr658_k20_sha256": starting_hash,
        "seed": f"{SEED} + K",
        "extension": "exact best feasible single ticket, lexicographic tie breaking",
        "balanced_starts": BALANCED_STARTS,
        "move_attempts_per_start": ATTEMPTS,
        "draws_read": 0,
        "scratch_db_copies": 0,
        "results": rows,
        "unconstrained_full_cover": witness,
    }


if __name__ == "__main__":
    DESTINATION.write_text(json.dumps(build_results(), indent=2) + "\n", encoding="utf-8")
