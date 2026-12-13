"""Seeded Big Lotto K20..30 structural search. No draw history or database.

Run from the repository root with PYTHONPATH=src and Python 3.13:
    python -B -m lottolab.research.b649_k20_k30_layout_search_r2 > \
docs/research/b649-k20-k30-layout-search-r2.json

A seven-set represents seven equally weighted outcomes. PR #595 counts an
initial block directly. Its dense table has 8 * 3**K cells and stops at K=14.
For the rest we carry the same 0/1/2-hit loss constraints as bit sets, one
bit per four-subset, and condition on three fixed numbers. This also gives
exact differences for local moves without rebuilding the dense table.
"""

from __future__ import annotations

import hashlib
import json
import random
import sys
from collections import Counter
from collections.abc import Iterable
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from fractions import Fraction
from functools import cache
from itertools import combinations
from math import comb, exp
from pathlib import Path
from typing import Final

import numpy as np

from lottolab.application.biglotto_layout_catalog import (
    OFFICIAL_ANY_PRIZE,
    Tickets,
    best_known_layout,
    layout_candidates,
)
from lottolab.application.replay_official_ranking import ranking_draws
from lottolab.research import b649_any_prize_fast_dp as dp
from lottolab.research.b649_official_any_prize_exact import (
    all_main_draw_masks,
    evaluate_portfolio,
)
from lottolab.research.b649_official_ranked_prize_exact import official_ranked_prize

KS: Final = tuple(range(20, 31))
NUMBERS: Final = tuple(range(1, 50))
SETS: Final = comb(49, 7)
SEED: Final = 64920261212
PIN: Final = "a995fda343a7db9ef745153ee7ae28cdc4f97f76"
CATALOG_SHA: Final = "1508838d2c7346b5a0193b698ef0e7c6a1b2f600543316b0058988d11472be1c"
CERT_SHA: Final = "99633a4db5368c46767410d709b14b6349627fd9668dd9a2082f10e10890144b"
CERT: Final = Path("docs/research/matrix-native-results/b649-chained-upper-bounds-r1.json")


def digest(value: object) -> str:
    data = json.loads(json.dumps(value))
    return hashlib.sha256(json.dumps(data, separators=(",", ":")).encode()).hexdigest()


def bounds() -> dict[int, Fraction]:
    raw = (Path(__file__).resolve().parents[3] / CERT).read_bytes()
    if hashlib.sha256(raw).hexdigest() != CERT_SHA:
        raise ValueError("PR #593 certificate changed")
    rows = json.loads(raw)["payload"]["rows"]
    return {
        r["ticket_count"]: Fraction(r["upper_bound_probability"])
        for r in rows
        if r["ticket_count"] in KS
    }


def normalize(tickets: Iterable[Iterable[int]], k: int) -> Tickets:
    result = tuple(sorted(tuple(sorted(t)) for t in tickets))
    if len(set(result)) != k or len(result) != k or k < 1:
        raise ValueError("wrong count or duplicate ticket")
    for t in result:
        if (
            len(t) != 6
            or len(set(t)) != 6
            or any(type(n) is not int or not 1 <= n <= 49 for n in t)
        ):
            raise ValueError("illegal ticket")
    return result


@cache
def membership(size: int) -> tuple[int, ...]:
    """Bit i of entry n means subset i includes n. Index zero is unused."""
    subsets = ranking_draws() if size == 6 else all_main_draw_masks(49, size)
    return (
        0,
        *(
            int.from_bytes(
                np.packbits((subsets & (1 << i)) != 0, bitorder="little").tobytes(), "little"
            )
            for i in range(49)
        ),
    )


def ranked_probability(tickets: Tickets) -> Fraction:
    """Count losing main sets by conditioning on each special separately.

    A ticket loses with <=3 main hits, tightened to <=1 if it has the
    special. The special itself cannot be one of the six main numbers.
    """
    masks = membership(6)
    losses = (1 << comb(49, 6)) - 1
    at_most_one: list[int] = []
    for t in tickets:
        one = two = three = four = 0
        for n in t:
            bit = masks[n]
            four |= three & bit
            three |= two & bit
            two |= one & bit
            one |= bit
        losses &= ~four
        at_most_one.append(~two)
    lost = 0
    for n in NUMBERS:
        possible = losses & ~masks[n]
        for i, t in enumerate(tickets):
            if n in t:
                possible &= at_most_one[i]
        lost += possible.bit_count()
    return 1 - Fraction(lost, dp.BIG_LOTTO.outcome_count)


type Move = tuple[int, int, int, int | None]


class LossTable:
    """Four-set DP. Capacity masks are intersected when a fixed ball joins.

    lose requires <=2 hits everywhere. For each extra number n, safe[n]
    requires <=1 hit in every ticket holding n. Two extra numbers sharing
    a ticket tighten it to zero, and three sharing one invalidate the set.
    """

    def __init__(self, tickets: Tickets) -> None:
        self.tickets = tickets
        self.bits = membership(4)
        full = (1 << comb(49, 4)) - 1
        self.lose = full
        self.zero: list[int] = []
        self.one: list[int] = []
        self.safe = [full] * 50
        self.holders: list[set[int]] = [set() for _ in range(50)]
        for i, t in enumerate(tickets):
            one = two = three = 0
            for n in t:
                bit = self.bits[n]
                three |= two & bit
                two |= one & bit
                one |= bit
            self.zero.append(full ^ one)
            self.one.append(full ^ two)
            self.lose &= ~three
            for n in t:
                self.safe[n] &= self.one[i]
                self.holders[n].add(i)

    def extensions(self, a: int, b: int, c: int, base: int) -> int:
        """Surviving four-sets given three additional balls outside them."""
        ha, hb, hc = self.holders[a], self.holders[b], self.holders[c]
        both = ha & hb
        if both & hc:
            return 0
        valid = base & self.safe[a] & self.safe[b] & self.safe[c]
        for idx in both | ((ha | hb) & hc):
            valid &= self.zero[idx]
        return valid.bit_count()

    def added(self, ticket: dp.Ticket) -> int:
        """Count new wins once, by their first three hits on this ticket."""
        count = 0
        for pos in range(2, 6):
            base = self.lose
            for n in ticket[: pos + 1]:
                base &= ~self.bits[n]
            for a, b in combinations(ticket[:pos], 2):
                count += self.extensions(a, b, ticket[pos], base)
        return count

    def swing(self, i: int, x: int, y: int, j: int | None) -> int:
        """Net wins when i loses x and gains y, with the other ticket unsaturated.

        Only sets containing exactly one of x,y can change. Among the six
        remaining balls, ticket i must have exactly two hits. For an exchange,
        if both tickets have two, BOTH allocations already win. Hence require
        <=1 hit on j here and count the opposite case in the other swing.
        """
        base = self.lose & self.zero[i] & ~self.bits[y]
        plus = base & self.safe[y]
        minus = base & self.safe[x]
        hx = self.holders[x] - {i}
        hy = self.holders[y]
        if j is not None:
            minus &= self.one[j]
            hx.add(j)
        result = 0
        for a, b in combinations((n for n in self.tickets[i] if n != x), 2):
            ha, hb = self.holders[a], self.holders[b]
            both = (ha & hb) - {i}
            valid = self.safe[a] & self.safe[b]
            for idx in both:
                valid &= self.zero[idx]
            either = ha | hb
            if not both & hy:
                gained = plus & valid
                for idx in either & hy:
                    gained &= self.zero[idx]
                result += gained.bit_count()
            if not both & hx:
                lost = minus & valid
                for idx in either & hx:
                    lost &= self.zero[idx]
                result -= lost.bit_count()
        return result

    def delta(self, move: Move) -> int:
        i, x, y, j = move
        change = self.swing(i, x, y, j)
        if j is not None:
            change += self.swing(j, y, x, i)
        return change


def covered(tickets: Tickets) -> int:
    """PR #595 prefix plus the disjoint first-win increments, in seven-sets."""
    prefix = 7  # Keep the dense anchor small for repeated restarts.
    wins = dp.covered_outcomes(tickets[:prefix]) // dp.BIG_LOTTO.outcomes_per_set
    for i in range(prefix, len(tickets)):
        wins += LossTable(tickets[:i]).added(tickets[i])
    return wins


def moved(tickets: Tickets, move: Move) -> Tickets:
    i, x, y, j = move
    changed = list(tickets)
    changed[i] = tuple(sorted((set(tickets[i]) - {x}) | {y}))
    if j is not None:
        changed[j] = tuple(sorted((set(tickets[j]) - {y}) | {x}))
    return tuple(changed)


def balanced_start(k: int, rng: random.Random, split: int) -> Tickets:
    """Construct a linear design in the dual (a block lists holders of a ball).

    Assign either d or d+1 holders, six balls per ticket, initially separating
    the two groups of tickets as far as the degree sum allows. Repair repeated
    ticket pairs by exchanging holders. These exchanges keep all degrees fixed.
    """
    if k not in KS or not 4 <= split <= k - 4:
        raise ValueError("unsupported design dimensions")
    d, extra = divmod(6 * k, 49)
    sizes = [d] * (49 - extra) + [d + 1] * extra
    slots = [i for _ in range(6) for i in range(split)]
    slots.extend(i for _ in range(6) for i in range(split, k))
    blocks: list[list[int]] = []
    for size in sizes:
        blocks.append(slots[:size])
        slots = slots[size:]
    counts = Counter((min(i, j), max(i, j)) for block in blocks for i, j in combinations(block, 2))
    defects = sum(v - 1 for v in counts.values())
    # After repair, bias the remaining trades toward few cross-group pairs.
    for step in range(35_000):
        a, b = rng.sample(blocks, 2)
        x, y = rng.choice(a), rng.choice(b)
        if x in b or y in a:
            continue
        before: list[tuple[int, int]] = []
        after: list[tuple[int, int]] = []
        for group, old, new in ((a, x, y), (b, y, x)):
            for z in group:
                if z != old:
                    before.append((min(z, old), max(z, old)))
                    after.append((min(z, new), max(z, new)))
        for edge in before:
            counts[edge] -= 1
        change = sum(counts[e] > 0 for e in after) - sum(counts[e] > 0 for e in before)
        if change == 0 and (x < split) != (y < split):
            cut = sum((i < split) != (j < split) for i, j in after) - sum(
                (i < split) != (j < split) for i, j in before
            )
            if cut > 0 and (not defects or rng.randrange(30) != 0):
                counts.update(before)
                continue
        if change <= 0 or (defects and step % 2000 == 1999):
            defects += change
            a[a.index(x)] = y
            b[b.index(y)] = x
            counts.update(after)
        else:
            counts.update(before)
    if defects:
        raise RuntimeError("could not repair balanced design")
    return normalize(([n for n, b in enumerate(blocks, 1) if i in b] for i in range(k)), k)


def steiner_start(k: int) -> Tickets:
    """STS(13), punctured for K20, plus a disjoint eight-ticket component."""
    if k not in (20, 21):
        raise ValueError("Steiner start requires K20 or K21")
    blocks = [
        {i, (i + a) % 13, (i + b) % 13} & set(range(k - 8))
        for i in range(13)
        for a, b in ((1, 4), (2, 7))
    ]
    triples = [{13, 14, 15}, {16, 17, 18}]
    blocks.extend(triples)
    blocks.extend(
        {i, j}
        for i, j in combinations(range(13, 21), 2)
        if (i, j) != (19, 20) and not any({i, j} <= t for t in triples)
    )
    return normalize(
        ([n for n, b in enumerate(blocks, 1) if i in b] for i in (*range(k - 8), *range(13, 21))), k
    )


def candidates(table: LossTable, *, unrestricted: bool = False) -> Iterable[Move]:
    """All legal edits, or those that keep a balanced linear design linear.

    An exchange is emitted only once (i < j). The restricted neighborhood
    keeps single replacements from increasing frequency imbalance.
    """
    holders = table.holders
    ts = table.tickets
    # Other tickets that would still meet i after it drops x.
    adjacent = {
        (i, x): {j for n in t if n != x for j in holders[n] if j != i}
        for i, t in enumerate(ts)
        for x in t
    }
    for i, t in enumerate(ts):
        for x in t:
            for y in NUMBERS:
                if y in t:
                    continue
                conflict = adjacent[i, x] & holders[y]
                if (
                    unrestricted or (not conflict and len(holders[x]) > len(holders[y]))
                ) and not any(set(ts[j]) == (set(t) - {x}) | {y} for j in conflict):
                    yield i, x, y, None
                if not unrestricted and len(conflict) > 1:
                    continue
                for j in sorted(holders[y]):
                    if j <= i or j in holders[x]:
                        continue
                    if unrestricted:
                        if any(set(ts[other]) == (set(t) - {x}) | {y} for other in conflict - {j}):
                            continue
                        if any(
                            set(ts[other]) == (set(ts[j]) - {y}) | {x} for other in holders[x] - {i}
                        ):
                            continue
                    elif conflict - {j} or (adjacent[j, y] & holders[x]) - {i}:
                        continue
                    yield i, x, y, j


@dataclass
class Search:
    best: Tickets
    score: int
    upper: Fraction
    rng: random.Random
    singles: int = 0
    exchanges: int = 0
    starts: dict[str, int] = field(default_factory=dict[str, int])

    def check(self, score: int) -> None:
        if score * self.upper.denominator > SETS * self.upper.numerator:
            raise ArithmeticError("exceeds PR #593 bound")

    def improve(self, tickets: Tickets, score: int) -> None:
        self.check(score)
        if score > self.score:
            self.best = tickets
            self.score = score

    def evaluate(self, table: LossTable, score: int, move: Move) -> int:
        if move[-1] is None:
            self.singles += 1
        else:
            self.exchanges += 1
        new = score + table.delta(move)
        self.check(new)
        return new

    def sweep(self) -> None:
        """Unfiltered best improvement, including frequency-changing moves."""
        table = LossTable(self.best)
        start = self.score
        for move in candidates(table, unrestricted=True):
            score = self.evaluate(table, start, move)
            if score > self.score:
                self.improve(moved(table.tickets, move), score)

    def climb(self, name: str, tickets: Tickets, steps: int, heat: int) -> None:
        score = covered(tickets)
        self.starts[name] = score
        self.improve(tickets, score)
        table = LossTable(tickets)
        choices: list[Move] = []
        rebuild = True
        for step in range(steps):
            if rebuild:
                rebuild = False
                choices = list(candidates(table))
                self.rng.shuffle(choices)
            if not choices:
                break
            move = choices.pop()
            new = self.evaluate(table, score, move)
            temperature = heat * max(0, 1 - 1.5 * step / steps) ** 2
            if new > score or (
                temperature and self.rng.random() < exp((new - score) / temperature)
            ):
                tickets = moved(tickets, move)
                score = new
                self.improve(tickets, score)
                table = LossTable(tickets)
                rebuild = True
        if score != covered(tickets):
            raise ArithmeticError("incremental count drift")

    def kick(self, size: int) -> Tickets:
        tickets = self.best
        for _ in range(size):
            tickets = moved(tickets, self.rng.choice(list(candidates(LossTable(tickets)))))
        return tickets


def verify(tickets: Tickets, expected: Fraction, upper: Fraction) -> Fraction:
    """Cross-check both events under a nontrivial permutation, by two methods."""
    ts = normalize(tickets, len(tickets))
    if expected > upper:
        raise ArithmeticError("exceeds PR #593 bound")
    ranked = ranked_probability(ts)
    permuted = normalize(((1 + (17 * n + 5) % 49 for n in t) for t in ts), len(ts))
    draws = ranking_draws()
    for layout in (ts, permuted):
        exact = evaluate_portfolio(layout, draws=draws).official_any_prize
        if exact != expected or Fraction(covered(layout), SETS) != exact:
            raise ArithmeticError("any-prize cross-check failed")
        if official_ranked_prize(layout, draws=draws) != ranked:
            raise ArithmeticError("ranked-prize cross-check failed")
    return ranked


def run_one(k: int) -> dict[str, object]:
    upper = bounds()[k]
    choice = best_known_layout(k, OFFICIAL_ANY_PRIZE)
    if choice is None:
        raise ValueError(f"missing K{k} baseline")
    seed = SEED + k
    ts = normalize(choice.tickets, k)
    search = Search(ts, covered(ts), upper, random.Random(seed))
    if Fraction(search.score, SETS) != choice.probability:
        raise ArithmeticError("catalog count mismatch")
    search.check(search.score)
    search.sweep()
    search.climb("catalog", ts, 4500, 0)
    search.climb("catalog_kick", search.kick(5), 6000, 2500)
    if k in (20, 21):
        search.climb("steiner", steiner_start(k), 5500, 900)
    for r, split in enumerate((k - 13, k // 2, k - 12, k - 14)):
        design = balanced_start(k, search.rng, split)
        search.climb(f"balanced_{r}_split_{split}", design, 6000, 1800 if r % 2 else 0)
    for size in (2, 4, 7):
        search.climb(f"kick_{size}", search.kick(size), 6000, 1200)
    search.climb("polish", search.best, 8000, 0)
    before_sweep = search.score
    search.sweep()
    if search.score > before_sweep:
        # A final best-improvement edit can open another improving path.
        search.climb("follow_up", search.best, 30_000, 0)
    best = normalize(search.best, k)
    new = Fraction(search.score, SETS)
    if new < choice.probability or (new == choice.probability and best != ts):
        raise ArithmeticError("baseline not preserved")
    ranked = verify(best, new, upper)
    print(
        f"K={k} {choice.probability} -> {new} ({float(100 * (new - choice.probability)):+.8f} pp)"
        f" singles={search.singles} exchanges={search.exchanges}",
        file=sys.stderr,
        flush=True,
    )
    return {
        "k": k,
        "seed": seed,
        "baseline_source": choice.source,
        "baseline_sha256": digest(ts),
        "old_exact": str(choice.probability),
        "new_exact": str(new),
        "ranked_exact": str(ranked),
        "upper_bound": str(upper),
        "delta_pp": str(100 * (new - choice.probability)),
        "gap_pp": str(100 * (upper - new)),
        "status": "IMPROVED" if new > choice.probability else "NO_IMPROVEMENT",
        "tickets": best,
        "sha256": digest(best),
        "single_evaluations": search.singles,
        "exchange_evaluations": search.exchanges,
        "start_covered_sets": search.starts,
    }


def catalog_digest() -> str:
    return digest([[(x.source, x.tickets) for x in layout_candidates(k)] for k in KS])


def main() -> None:
    if catalog_digest() != CATALOG_SHA:
        raise ValueError(f"catalog differs from {PIN}")
    with ProcessPoolExecutor(max_workers=2) as workers:
        rows = list(workers.map(run_one, KS))
    report = {
        "catalog_commit": PIN,
        "catalog_sha256": CATALOG_SHA,
        "certificate": CERT.as_posix(),
        "certificate_sha256": CERT_SHA,
        "objective": OFFICIAL_ANY_PRIZE,
        "ranked_event": "OFFICIAL_RANKED_PRIZE",
        "outcomes": dp.BIG_LOTTO.outcome_count,
        "seven_sets": SETS,
        "improved_count": sum(row["status"] == "IMPROVED" for row in rows),
        "rows": rows,
    }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
