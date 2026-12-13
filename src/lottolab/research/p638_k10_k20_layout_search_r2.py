"""Seeded Power Lotto structure search for K=10..20, with no draw inputs.

Run with python -m lottolab.research.p638_k10_k20_layout_search_r2.
The objective is an exact count. The search is heuristic, not an optimality proof.
"""

from __future__ import annotations

import hashlib
import json
import random
import time
from dataclasses import dataclass
from fractions import Fraction
from functools import cache
from itertools import combinations
from math import comb
from pathlib import Path
from typing import Any

from lottolab.application.power_lotto_exact import exact_power_success

type Ticket = tuple[tuple[int, ...], int]
type Layout = tuple[Ticket, ...]
type Row = dict[str, Any]

DOCS = Path(__file__).resolve().parents[3] / "docs/research"
BASELINE = DOCS / "p638-k10-k20-layout-search-r1.json"
BOUNDS = DOCS / "matrix-native-results/other-lottery-bounds-r1.json"
OUTPUT = DOCS / "p638-k10-k20-layout-search-r2.json"
K_VALUES = range(10, 21)
NUMBERS = range(1, 39)
ZONES = range(1, 9)
OUTCOMES = 8 * comb(38, 6)
SEED = 63820261213
PASSES = 5
KICKS = (4, 9)
BASE_COMMIT = "2dac0ab13f541ff9ce0f96f2c5472548f3cbc8ba"
R1_SHA256 = "6d5762376f5de9fa91cb02920cd0091902e490cfb2581841e49e34b4c8385351"
CERT_SHA256 = "6b20632f6b0130d5f620be1c2d97164460878e37ce9be434d632dc8eec7925e0"


def canonical(layout: Layout) -> Layout:
    ordered = tuple(sorted((tuple(sorted(nums)), z) for nums, z in layout))
    if not ordered or len(set(ordered)) != len(ordered):
        raise ValueError("empty layout or duplicate tickets")
    for nums, z in ordered:
        if (
            len(nums) != 6
            or len(set(nums)) != 6
            or any(type(n) is not int or n not in NUMBERS for n in nums)
        ):
            raise ValueError("expected six distinct integers in 1..38")
        if type(z) is not int or z not in ZONES:
            raise ValueError("expected zone in 1..8")
    return ordered


def digest(value: object) -> str:
    normalized = json.loads(json.dumps(value))
    data = json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(data.encode()).hexdigest()


def tickets(row: Row) -> Layout:
    return canonical(tuple((tuple(t["zone1"]), t["zone2"]) for t in row["tickets"]))


def baselines() -> dict[int, Layout]:
    rows = json.loads(BASELINE.read_bytes())["results"]
    projection = [
        {"K": r["K"], "tickets": r["tickets"], "p_layout": r["p_layout"]["exact"]} for r in rows
    ]
    if digest(projection) != R1_SHA256:
        raise ValueError("R1 ticket and probability pin mismatch")
    result: dict[int, Layout] = {}
    for row in rows:
        k = row["K"]
        layout = tickets(row)
        if len(layout) != k or digest(row["tickets"]) != row["layout_sha256"]:
            raise ValueError(f"invalid R1 layout for K={k}")
        if probability(layout) != Fraction(row["p_layout"]["exact"]):
            raise ValueError(f"incorrect R1 score for K={k}")
        result[k] = layout
    if list(result) != list(K_VALUES):
        raise ValueError("expected R1 results for K=10..20")
    return result


@cache
def masks(size: int) -> tuple[int, ...]:
    """Incidence bitsets in colex order, indexed by 1-based main number.

    Append the subsets containing n after the subsets omitting n. Their lower
    labels follow the order of the (r-1)-subsets of 1..n-1.
    """
    rows = [[0] * 39 for _ in range(size + 1)]
    for n in NUMBERS:
        for r in range(min(n, size), 0, -1):
            offset = comb(n - 1, r)
            rows[r][n] = ((1 << comb(n - 1, r - 1)) - 1) << offset
            for i in range(1, n):
                rows[r][i] |= rows[r - 1][i] << offset
    return tuple(rows[size])


def _hits(nums: tuple[int, ...], size: int) -> tuple[int, int, int]:
    one = two = three = 0
    numbers = masks(size)
    for n in nums:
        bitset = numbers[n]
        three |= two & bitset
        two |= one & bitset
        one |= bitset
    return one, two, three


@dataclass(frozen=True)
class Coverage:
    main: int
    losses: tuple[int, ...]

    @property
    def wins(self) -> int:
        return OUTCOMES - sum(self.losses)

    @property
    def zone2(self) -> int:
        return self.wins - self.main


def coverage(layout: Layout) -> Coverage:
    """A loss for z has no three-hit ticket and misses every ticket tagged z."""
    any_three = 0
    by_zone = [0] * 9
    for nums, z in canonical(layout):
        one, _, three = _hits(nums, 6)
        any_three |= three
        by_zone[z] |= one
    count = comb(38, 6)
    losses = tuple(count - (any_three | by_zone[z]).bit_count() for z in ZONES)
    return Coverage(8 * any_three.bit_count(), losses)


def probability(layout: Layout) -> Fraction:
    return Fraction(coverage(layout).wins, OUTCOMES)


class Exchanges:
    """Score changing the placement of labels x and y using only five-sets.

    Six-sets containing both or neither are unaffected. For F avoiding x,y,
    F + x loses iff F already loses and every ticket containing x has
    fewer than two matches on F and a different zone. This criterion also
    applies after a move: all intersections with F are unchanged.
    """

    def __init__(self, layout: Layout) -> None:
        self.layout = layout
        self.incident: list[list[int]] = [[] for _ in range(39)]
        self.below_two: list[int] = []
        by_zone = [0] * 9
        full = (1 << comb(38, 5)) - 1
        safe = full
        for i, (nums, z) in enumerate(layout):
            for n in nums:
                self.incident[n].append(i)
            one, two, three = _hits(nums, 5)
            self.below_two.append(full ^ two)
            by_zone[z] |= one
            safe &= full ^ three
        self.safe = safe
        self.miss = [safe & (full ^ hit) for hit in by_zone]

    def losses(self, allowed: int, indices: list[int]) -> int:
        blocked = 0
        for i in indices:
            allowed &= self.below_two[i]
            blocked |= 1 << self.layout[i][1]
        return sum((allowed & self.miss[z]).bit_count() for z in ZONES if not blocked & (1 << z))

    def best_move(self, x: int, y: int) -> tuple[int, Layout]:
        """Try both replacement directions and every cross-ticket swap."""
        left, right = self.incident[x], self.incident[y]
        only_x = [i for i in left if i not in right]
        only_y = [i for i in right if i not in left]
        if not only_x and not only_y:
            return 0, self.layout
        numbers = masks(5)
        allowed = self.safe & ~(numbers[x] | numbers[y])
        before = self.losses(allowed, left) + self.losses(allowed, right)
        best, candidate = 0, self.layout
        for i in [*only_x, None]:
            for j in [*only_y, None]:
                if i is None and j is None:
                    continue
                new_x = [idx for idx in left if idx != i]
                new_y = [idx for idx in right if idx != j]
                if i is not None:
                    new_y.append(i)
                if j is not None:
                    new_x.append(j)
                gain = before - self.losses(allowed, new_x) - self.losses(allowed, new_y)
                if gain > best:
                    changed = list(self.layout)
                    for idx in (i, j):
                        if idx is not None:
                            nums, z = changed[idx]
                            changed[idx] = (tuple(sorted(set(nums) ^ {x, y})), z)
                    if len(set(changed)) == len(changed):
                        best, candidate = gain, tuple(changed)
        return best, candidate


def best_zone_move(layout: Layout) -> tuple[int, Layout]:
    """Change one quota or swap two zone tags, holding all main sets fixed."""
    any_three = 0
    ones: list[int] = []
    for nums, _ in layout:
        one, _, three = _hits(nums, 6)
        any_three |= three
        ones.append(one)
    groups = [tuple(i for i, (_, zone) in enumerate(layout) if zone == z) for z in range(9)]

    @cache
    def covered(group: tuple[int, ...]) -> int:
        hit = any_three
        for idx in group:
            hit |= ones[idx]
        return hit.bit_count()

    best, candidate = 0, layout
    for i, (nums, z) in enumerate(layout):
        rest = tuple(idx for idx in groups[z] if idx != i)
        for w in ZONES:
            if z == w:
                continue
            before = covered(groups[z]) + covered(groups[w])
            for j in (None, *groups[w]):
                if j is not None and j < i:
                    continue
                first = rest if j is None else (*rest, j)
                second = tuple(idx for idx in groups[w] if idx != j)
                gain = covered(first) + covered((*second, i)) - before
                if gain > best:
                    changed = list(layout)
                    changed[i] = nums, w
                    if j is not None:
                        changed[j] = layout[j][0], z
                    if len(set(changed)) == len(changed):
                        best, candidate = gain, tuple(changed)
    return best, candidate


def climb(layout: Layout, rng: random.Random, passes: int) -> tuple[int, Layout]:
    wins = coverage(layout).wins
    pairs = list(combinations(NUMBERS, 2))
    for _ in range(passes):
        start = wins
        gain, layout = best_zone_move(layout)
        wins += gain
        rng.shuffle(pairs)
        state = Exchanges(layout)
        seen: set[tuple[tuple[int, ...], tuple[int, ...]]] = set()
        for x, y in pairs:
            # Equal incidence columns are interchangeable until the next gain.
            a, b = tuple(state.incident[x]), tuple(state.incident[y])
            if a == b or (a, b) in seen or (b, a) in seen:
                continue
            seen.add((a, b))
            gain, layout = state.best_move(x, y)
            if gain:
                wins += gain
                state = Exchanges(layout)
                seen.clear()
        if wins == start:
            break
    if wins != coverage(layout).wins:
        raise AssertionError("incremental and complete coverage differ")
    return wins, canonical(layout)


def clustered_start(k: int, rng: random.Random) -> Layout:
    """Group similarly sized zones, sharing labels but varying ticket partitions."""
    counts = [k // 8 + int(i < k % 8) for i in range(8)]
    blocks: list[Ticket] = []
    # Start from three near-equal pools, with the largest quotas first.
    pools = [list(range(1, 14)), list(range(14, 27)), list(range(27, 39))]
    for i, quota in enumerate(counts):
        pool = pools[min(2, i // 3)]
        chosen = rng.sample(pool, min(len(pool), 6 * quota))
        if len(chosen) < 6 * quota:
            other = [n for n in NUMBERS if n not in chosen]
            chosen.extend(rng.sample(other, 6 * quota - len(chosen)))
            rng.shuffle(chosen)
        for j in range(quota):
            blocks.append((tuple(sorted(chosen[6 * j : 6 * j + 6])), i + 1))
    return canonical(tuple(blocks))


def perturb(layout: Layout, rng: random.Random, swaps: int) -> Layout:
    """Escape a local optimum by exchanging main labels across zones."""
    changed = list(layout)
    for _ in range(swaps):
        i, j = rng.sample(range(len(changed)), 2)
        a, z = changed[i]
        b, w = changed[j]
        if z == w or a == b:
            continue
        x = rng.choice([n for n in a if n not in b])
        y = rng.choice([n for n in b if n not in a])
        new_i = tuple(sorted(set(a) ^ {x, y})), z
        new_j = tuple(sorted(set(b) ^ {x, y})), w
        if new_i not in changed and new_j not in changed:
            changed[i], changed[j] = new_i, new_j
    return canonical(tuple(changed))


def search(baseline: Layout) -> Layout:
    """Fixed budgets per K. Retain R1 on ties, even after restarts."""
    rng = random.Random(SEED + len(baseline))
    best = canonical(baseline)
    wins = coverage(best).wins
    for start in (baseline, clustered_start(len(baseline), rng)):
        score, candidate = climb(start, rng, PASSES)
        if score > wins:
            wins, best = score, candidate
    for swaps in KICKS:
        score, candidate = climb(perturb(best, rng, swaps), rng, PASSES)
        if score > wins:
            wins, best = score, candidate
    return best


def certified_bounds() -> dict[int, Fraction]:
    """Check the published certificate. Its Power Lotto rows stop at K=9."""
    cert = json.loads(BOUNDS.read_bytes())
    if digest(cert["payload"]) != CERT_SHA256 or cert["payload_sha256"] != CERT_SHA256:
        raise ValueError("upper bound certificate pin mismatch")
    game = cert["payload"]["games"]["POWER_LOTTO"]
    if game["outcome_count"] != OUTCOMES:
        raise ValueError("incompatible outcome space")
    return {r["ticket_count"]: Fraction(r["upper_bound_probability"]) for r in game["upper_bounds"]}


def quota_bound(k: int) -> Fraction:
    """Bound all layouts, including unbalanced ones, by conditional union bounds.

    For a zone with m tickets choose n=max(0,38-6m) labels missed by all m.
    Within this n-set only a three-hit on one of k-m other tickets can win.
    Padding each restricted ticket to six labels can only increase coverage.
    Subtract the union bound from C(n,6) and minimize the sum of these loss
    floors over all eight quotas. A zero floor gives only the trivial bound 1.
    """
    floors: list[int] = []
    for m in range(k + 1):
        n = max(0, 38 - 6 * m)
        single = sum(comb(6, i) * comb(n - 6, 6 - i) for i in range(3, 7)) if n >= 6 else 0
        floors.append(max(0, comb(n, 6) - (k - m) * single))
    costs = floors
    for _ in range(7):
        costs = [min(costs[t - m] + floors[m] for m in range(t + 1)) for t in range(k + 1)]
    return Fraction(OUTCOMES - costs[k], OUTCOMES)


def relabel(layout: Layout) -> Layout:
    return canonical(tuple((tuple(39 - n for n in nums), 9 - z) for nums, z in layout))


def result_row(baseline: Layout, candidate: Layout, bound: Fraction) -> Row:
    """Choose by total coverage alone and audit the retained tickets."""
    k = len(baseline)
    if len(candidate) != k:
        raise ValueError("ticket budget changed")
    old, new = coverage(baseline), coverage(candidate)
    improved = new.wins > old.wins
    if not improved:
        candidate, new = baseline, old
    p = Fraction(new.wins, OUTCOMES)
    if p != exact_power_success(candidate) or p > bound:
        raise AssertionError(f"K={k} exact score or upper bound mismatch")
    renamed = relabel(candidate)
    if (
        coverage(renamed) != Coverage(new.main, new.losses[::-1])
        or exact_power_success(renamed) != p
    ):
        raise AssertionError(f"K={k} relabeling changed coverage")

    single_main = sum(comb(6, i) * comb(32, 6 - i) for i in range(3, 7))
    single = Fraction(7 * single_main + comb(38, 6) - comb(32, 6), OUTCOMES)
    iid = 1 - (1 - single) ** k
    iid_main = 1 - (1 - Fraction(single_main, comb(38, 6))) ** k
    main = Fraction(new.main, OUTCOMES)
    zone = Fraction(new.zone2, OUTCOMES)
    main_gain = main - iid_main
    zone_gain = zone - (iid - iid_main)
    if main + zone != p or main_gain + zone_gain != p - iid:
        raise AssertionError("inconsistent decomposition")
    data = [{"zone1": nums, "zone2": z} for nums, z in canonical(candidate)]
    return {
        "K": k,
        "status": "IMPROVED" if improved else "NO_IMPROVEMENT",
        "tickets": data,
        "layout_sha256": digest(data),
        "zone2_counts": [sum(tag == z for _, tag in candidate) for z in ZONES],
        "losing_outcomes_by_zone": new.losses,
        "r1_exact": str(Fraction(old.wins, OUTCOMES)),
        "p_layout": str(p),
        "delta": str(Fraction(new.wins - old.wins, OUTCOMES)),
        "delta_main": str(Fraction(new.main - old.main, OUTCOMES)),
        "delta_zone2": str(Fraction(new.zone2 - old.zone2, OUTCOMES)),
        "main_zone_only": str(main),
        "zone2_increment": str(zone),
        "p_iid": str(iid),
        "structure_gain": str(p - iid),
        "main_structure_gain": str(main_gain),
        "zone2_structure_gain": str(zone_gain),
        "proven_upper_bound": str(bound),
        "gap_to_upper_bound": str(bound - p),
        "bound_source": "conditional_union" if bound < 1 else "probability_cap",
    }


def build_report(layouts: dict[int, Layout]) -> Row:
    r1 = baselines()
    cert = certified_bounds()
    if set(layouts) != set(K_VALUES):
        raise ValueError("expected K=10..20")
    rows: list[Row] = []
    previous = Fraction(0)
    for k in K_VALUES:
        row = result_row(r1[k], layouts[k], min(cert.get(k, Fraction(1)), quota_bound(k)))
        current = Fraction(row["p_layout"])
        if current <= previous:
            raise AssertionError(f"non-increasing probability at K={k}")
        rows.append(row)
        previous = current
    return json.loads(
        json.dumps(
            {
                "schema_version": OUTPUT.stem,
                "lottery_type": "POWER_LOTTO",
                "event": "main >= 3 or (main >= 1 and zone2 matches) on any ticket",
                "outcomes": OUTCOMES,
                "base_commit": BASE_COMMIT,
                "r1_layouts_and_scores_sha256": R1_SHA256,
                "bounds_payload_sha256": CERT_SHA256,
                "certificate_upper_bound_K": sorted(cert),
                "method": "exact integer hill climb from R1 and clustered pools, then perturb best",
                "seed_plus_K": SEED,
                "passes_per_start": PASSES,
                "perturbation_attempts": KICKS,
                "improved_count": sum(r["status"] == "IMPROVED" for r in rows),
                "results": rows,
            }
        )
    )


def serialize(report: Row) -> bytes:
    data = (json.dumps(report, sort_keys=True, indent=2) + "\n").encode()
    if len(data) >= 250_000 or b"/Users/" in data:
        raise ValueError("invalid research artifact")
    return data


def summary(report: Row) -> None:
    print("| K | R1 | R2 | Δ pp | 主區 / 二區增益 pp (vs IID) | 狀態 | SHA-256 |")
    print("|---:|---:|---:|---:|---:|---|---|")
    for row in report["results"]:
        old = Fraction(row["r1_exact"])
        p = Fraction(row["p_layout"])
        main = Fraction(row["main_structure_gain"])
        zone = Fraction(row["zone2_structure_gain"])
        print(
            f"| {row['K']} | {old} ({old:.6%}) | {p} ({p:.6%}) | {100 * (p - old):+.6f} "
            f"| {100 * main:+.6f} / {100 * zone:+.6f} | {row['status']} | "
            f"`{row['layout_sha256']}` |"
        )
    print(f"\nimproved_count={report['improved_count']} / {len(K_VALUES)}")
    for row in report["results"]:
        if row["K"] in (16, 18):
            print(
                f"K={row['K']} Δwins={OUTCOMES * Fraction(row['delta'])} "
                f"Δmain_pp={100 * Fraction(row['delta_main']):+.6f} "
                f"Δzone2_pp={100 * Fraction(row['delta_zone2']):+.6f} "
                f"Δtotal_pp={100 * Fraction(row['delta']):+.6f}"
            )


def main() -> None:
    start = time.monotonic()
    layouts: dict[int, Layout] = {}
    for k, baseline in baselines().items():
        layouts[k] = search(baseline)
        print(f"K={k} elapsed={time.monotonic() - start:.2f}s", flush=True)
    report = build_report(layouts)
    data = serialize(report)
    OUTPUT.write_bytes(data)
    summary(report)
    print(f"elapsed_seconds={time.monotonic() - start:.3f} bytes={len(data)}")


if __name__ == "__main__":
    main()
