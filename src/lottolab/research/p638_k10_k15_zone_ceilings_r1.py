"""Power Lotto K=10..15: tighter upper bounds from the zones' ticket degrees (PWC1, R1).

Win: some ticket hits three or more first-zone numbers, or one or two of them
together with its zone number. The full proof is in
``docs/research/p638-k10-k15-zone-ceilings-r1.md``; in short:

1. By the zone and compression lemmas of ``p638_k7_k9_optimality_r1`` some best
   layout uses all eight zones and all 38 numbers.
2. Zone ``w`` holds ``m`` tickets covering ``38 - n`` numbers, ``e`` of their
   ``6 m`` places being repeats. It loses the six-sets ``D`` of the other ``n``
   numbers that give every other ticket at most two hits. Let ``B_k`` be ticket
   ``k`` cut down to those ``n`` numbers, ``r_k = |B_k|`` and ``h_k = 6 - r_k``.
   Every one of the ``n`` numbers is on some ``B_k``, so ``sum r_k >= n``.
3. ``A_k`` is the set of ``D`` with three or more in ``B_k``. A draw lies in at
   most ``t = floor(Q / 3)`` of them, where ``Q`` is the sum of the six largest
   numbers of blocks on one point (blocks with ``r_k >= 3`` only). Therefore
   ``|U A_k| <= S1 - (2 / t) S2`` with ``S1 = sum |A_k|`` and
   ``S2 = sum_{k<l} |A_k & A_l|``.
4. ``sum_{k<l} |B_k & B_l| = sum_v C(d_v, 2)``, which is at least its value for
   the most even degrees ``d`` with the same ``Q``. ``|A_k & A_l|`` depends only
   on ``r_k``, ``r_l`` and ``|B_k & B_l|``; the lower convex envelope in the
   last one gives an exact greedy floor for ``S2``.
5. With ``z_v`` the number of zones using number ``v``, the hits ``H_w = sum
   h_k`` of all zones add to ``sum_v (|E_v| z_v - |E_v|) >= sum_v z_v (z_v - 1)``
   and ``sum_v z_v = 6 K - sum_w e_w``.

The bound is the smallest total of zone floors over every ``(m, e, H)`` per
zone that meets step 5. It is valid for every layout, not only the ones the
argument can realise, and it is not claimed to be tight. Integers only.
"""

from __future__ import annotations

import argparse
import itertools
import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from functools import cache
from math import comb, lcm
from pathlib import Path
from typing import Any, Final


@dataclass(frozen=True, slots=True)
class Game:
    """``pick`` of ``numbers`` are drawn and played; ``need`` hits win without the zone."""

    numbers: int
    pick: int
    need: int
    zones: int

    @property
    def outcomes(self) -> int:
        return self.zones * comb(self.numbers, self.pick)

    @property
    def scale(self) -> int:
        """Makes every slope of the convex envelope an integer."""
        return lcm(*range(1, self.pick + 1))


@dataclass(frozen=True, slots=True)
class Zone:
    """One zone of the minimising case."""

    tickets: int
    repeated: int
    hits: int
    block_sizes: tuple[int, ...]
    floor: int


POWER: Final = Game(numbers=38, pick=6, need=3, zones=8)
COUNTS: Final = range(10, 16)


@cache
def block_draws(game: Game, universe: int, size: int) -> int:
    """Draws from ``universe`` numbers with ``need`` or more in a fixed ``size``-set."""
    return sum(
        comb(size, j) * comb(universe - size, game.pick - j)
        for j in range(game.need, min(size, game.pick) + 1)
    )


@cache
def pair_draws(game: Game, universe: int, r: int, s: int, common: int) -> int:
    """Draws with ``need`` or more in both of two blocks sharing ``common`` numbers."""
    rest = universe - r - s + common
    total = 0
    for x in range(min(common, game.pick) + 1):
        for y in range(min(r - common, game.pick - x) + 1):
            for z in range(min(s - common, game.pick - x - y) + 1):
                w = game.pick - x - y - z
                if w > rest or x + y < game.need or x + z < game.need:
                    continue
                total += comb(common, x) * comb(r - common, y) * comb(s - common, z) * comb(rest, w)
    return total


@cache
def pair_steps(
    game: Game, universe: int, r: int, s: int
) -> tuple[int, int, tuple[tuple[int, int], ...]]:
    """Forced shared numbers, scaled draws there, and the envelope as (slope, length)."""
    low = max(0, r + s - universe)
    values = [
        game.scale * pair_draws(game, universe, r, s, common)
        for common in range(low, min(r, s) + 1)
    ]
    hull: list[tuple[int, int]] = []
    for before, after in itertools.pairwise(values):
        total, length = after - before, 1
        while hull and hull[-1][0] * length >= total * hull[-1][1]:
            earlier_total, earlier_length = hull.pop()
            total, length = total + earlier_total, length + earlier_length
        hull.append((total, length))
    return low, values[0], tuple((total // length, length) for total, length in hull)


def least_pair_sum(game: Game, universe: int, sizes: Sequence[int], common: int) -> int:
    """Scaled floor of ``S2`` when the block pairs share at least ``common`` numbers in all."""
    counts = [sizes.count(size) for size in range(game.pick + 1)]
    total = 0
    margins: list[tuple[int, int]] = []
    for r in range(game.need, game.pick + 1):
        for s in range(r, game.pick + 1):
            pairs = comb(counts[r], 2) if r == s else counts[r] * counts[s]
            if not pairs:
                continue
            low, value, steps = pair_steps(game, universe, r, s)
            total += pairs * value
            common -= pairs * low
            margins += [(slope, length * pairs) for slope, length in steps]
    for slope, length in sorted(margins):
        take = length if slope < 0 else max(0, min(length, common))
        total += slope * take
        common -= take
    return total


def balanced_pairs(total: int, places: int) -> int:
    """Least ``sum C(d, 2)`` over ``places`` degrees adding to ``total``."""
    if places == 0:
        return 0
    degree, extra = divmod(total, places)
    return extra * comb(degree + 1, 2) + (places - extra) * comb(degree, 2)


def zone_floor(game: Game, universe: int, sizes: Sequence[int]) -> int:
    """Fewest draws from ``universe`` numbers with under ``need`` hits on every block."""
    if universe < game.pick:
        return 0
    plain = comb(universe, game.pick) - sum(block_draws(game, universe, r) for r in sizes)
    big = [r for r in sizes if r >= game.need]
    if len(big) < 2:
        return max(0, plain)
    total = sum(big)
    head = min(game.pick, universe)
    degree, extra = divmod(total, universe)
    even_top = head * degree + min(extra, head)
    best: int | None = None
    for together in range(min(len(big), even_top // game.need), len(big) + 1):
        top = max(even_top, game.need * together)
        if top > min(total, head * len(big)):
            break
        value = plain
        if together >= 2:
            common = balanced_pairs(top, head) + balanced_pairs(total - top, universe - head)
            pair_sum = least_pair_sum(game, universe, big, common)
            value = plain - (-2 * pair_sum // (together * game.scale))
        best = value if best is None else min(best, value)
    return max(0, plain if best is None else best)


@cache
def zone_table(game: Game, universe: int, others: int) -> dict[int, tuple[int, tuple[int, ...]]]:
    """``hits -> (floor, block sizes)`` over every multiset of the other tickets' blocks."""
    table: dict[int, tuple[int, tuple[int, ...]]] = {}
    for sizes in itertools.combinations_with_replacement(
        range(min(game.pick, universe) + 1), others
    ):
        if sum(sizes) < universe:
            continue
        hits = game.pick * others - sum(sizes)
        floor = zone_floor(game, universe, sizes)
        if hits not in table or floor < table[hits][0]:
            table[hits] = floor, sizes
    return table


def cross_hits_needed(game: Game, ticket_count: int, repeated: int) -> int:
    """Least ``sum_w H_w`` when the zones hold ``repeated`` repeats inside themselves."""
    uses = game.pick * ticket_count - repeated
    zones_per_number, extra = divmod(uses, game.numbers)
    squares = extra * (zones_per_number + 1) ** 2 + (game.numbers - extra) * zones_per_number**2
    return squares - uses


def _zone_choices(game: Game, ticket_count: int) -> list[Zone]:
    """Per ``(tickets, repeated)``, the zones no other one beats on both hits and floor."""
    spare = game.pick * ticket_count - game.numbers
    choices: list[Zone] = []
    for tickets in range(1, ticket_count - game.zones + 2):
        fewest = max(0, game.pick * tickets - game.numbers)
        for repeated in range(fewest, min(game.pick * (tickets - 1), spare) + 1):
            universe = game.numbers - game.pick * tickets + repeated
            table = zone_table(game, universe, ticket_count - tickets)
            lowest: int | None = None
            for hits in sorted(table, reverse=True):
                floor, sizes = table[hits]
                if lowest is None or floor < lowest:
                    choices.append(Zone(tickets, repeated, hits, sizes, floor))
                    lowest = floor
    return choices


@cache
def lost_floor(game: Game, ticket_count: int) -> tuple[int, tuple[Zone, ...]]:
    """Fewest lost outcomes any ``ticket_count``-ticket layout can have, with its zones."""
    if ticket_count < game.zones or game.pick * ticket_count <= game.numbers:
        raise ValueError("needs a ticket per zone and more places than numbers")
    spare = game.pick * ticket_count - game.numbers
    cap = cross_hits_needed(game, ticket_count, 0)
    choices = _zone_choices(game, ticket_count)
    states: dict[tuple[int, int, int], tuple[int, tuple[Zone, ...]]] = {(0, 0, 0): (0, ())}
    for index in range(game.zones):
        room = ticket_count - (game.zones - 1 - index)
        following: dict[tuple[int, int, int], tuple[int, tuple[Zone, ...]]] = {}
        for (used, repeated, hits), (lost, zones) in states.items():
            for zone in choices:
                key = (
                    used + zone.tickets,
                    repeated + zone.repeated,
                    min(cap, hits + zone.hits),
                )
                if key[0] > room or key[1] > spare:
                    continue
                value = lost + zone.floor
                if key not in following or value < following[key][0]:
                    following[key] = value, (*zones, zone)
        states = following
    return min(
        (
            state
            for (used, repeated, hits), state in states.items()
            if used == ticket_count and hits >= cross_hits_needed(game, ticket_count, repeated)
        ),
        key=lambda state: state[0],
    )


def upper_bound(ticket_count: int, game: Game = POWER) -> Fraction:
    """Upper bound on the any-prize probability of every ``ticket_count``-ticket layout."""
    return Fraction(game.outcomes - lost_floor(game, ticket_count)[0], game.outcomes)


REPO_ROOT = Path(__file__).resolve().parents[3]
CERTIFICATE_PATH = (
    REPO_ROOT / "docs/research/matrix-native-results/p638-k10-k15-zone-ceilings-r1.json"
)
CHECK_COMMAND: Final = (
    "PYTHONPATH=src python -m lottolab.research.p638_k10_k15_zone_ceilings_r1 --check"
)
INDEPENDENT_CHECK_COMMAND: Final = "python tools/msa_check_p638_zone_ceilings.py"


def _percent(value: Fraction) -> str:
    return f"{float(value) * 100:.4f}"


def result_row(ticket_count: int) -> dict[str, Any]:
    from lottolab.application.other_lottery_layout_search import BestKnown, best_known_power
    from lottolab.application.power_lotto_searched_layouts_r2 import POWER_LAYOUTS_R2
    from lottolab.research.p638_k10_k20_layout_search_r2 import quota_bound

    # Recompute against the R2 baseline that was current when the R1 certificate was frozen.
    best = best_known_power(ticket_count)
    r2 = POWER_LAYOUTS_R2.get(ticket_count)
    if r2 is not None and (best is None or r2[1] > best.probability):
        best = BestKnown(r2[0], r2[1], "search")
    if best is None:
        raise ValueError(f"no catalog layout at K={ticket_count}")
    lost, zones = lost_floor(POWER, ticket_count)
    bound, previous = upper_bound(ticket_count), quota_bound(ticket_count)
    if not best.probability <= bound <= previous:
        raise AssertionError(f"K={ticket_count}: expected best known <= new <= previous")
    return {
        "ticket_count": ticket_count,
        "best_known_probability": str(best.probability),
        "best_known_percent": _percent(best.probability),
        "previous_upper_bound_probability": str(previous),
        "previous_upper_bound_percent": _percent(previous),
        "lost_outcomes_floor": lost,
        "upper_bound_probability": str(bound),
        "upper_bound_percent": _percent(bound),
        "previous_gap_pp": _percent(previous - best.probability),
        "gap_pp": _percent(bound - best.probability),
        "tightened_pp": _percent(previous - bound),
        "minimising_zones": [
            {
                "tickets": zone.tickets,
                "repeated_inside": zone.repeated,
                "hits_by_others": zone.hits,
                "block_sizes": list(zone.block_sizes),
                "lost_floor": zone.floor,
            }
            for zone in sorted(zones, key=lambda z: (z.tickets, z.repeated, z.hits))
        ],
    }


def certificate_payload() -> dict[str, Any]:
    return {
        "schema": "p638-k10-k15-zone-ceilings-r1",
        "check_command": CHECK_COMMAND,
        "independent_check_command": INDEPENDENT_CHECK_COMMAND,
        "outcomes": POWER.outcomes,
        "results": [result_row(ticket_count) for ticket_count in COUNTS],
    }


def check_certificate(path: Path = CERTIFICATE_PATH) -> list[str]:
    """Recompute the certificate and list the differing keys (empty means it checks)."""
    stored: Any = json.loads(path.read_text(encoding="utf-8"))
    fresh: Any = json.loads(json.dumps(certificate_payload()))
    return [key for key in sorted(set(stored) | set(fresh)) if stored.get(key) != fresh.get(key)]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true")
    mode.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    if args.write:
        CERTIFICATE_PATH.write_text(
            json.dumps(certificate_payload(), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        print(f"wrote {CERTIFICATE_PATH.relative_to(REPO_ROOT)}")
        return 0
    mismatches = check_certificate()
    for key in mismatches:
        print(f"mismatch: {key}")
    print("OK" if not mismatches else "FAILED")
    return 1 if mismatches else 0


if __name__ == "__main__":
    sys.exit(main())
