"""Upper bounds and gaps for Big Lotto K=1..10 under OFFICIAL_ANY_PRIZE (普獎 included).

For each ticket count K=1..10 this module puts three numbers side by side:

* the exact win probability of the catalog's best-known layout
  (``biglotto_layout_catalog.best_known_layout``);
* a certified upper bound on every K-ticket portfolio, all under
  ``OFFICIAL_ANY_PRIZE`` (any prize, 普獎 included);
* the gap between them, in percentage points.

Win definition. An outcome is a main draw plus a special. A ticket wins any
prize when it has 3+ main hits, or 2 main hits plus the special. With
``m + s`` the hits in the seven-number set ``D`` = main draw + special, that is
``m + s >= 3``. So an outcome's result depends only on ``D``, every ``D`` is
reached by 7 outcomes, and union coverage is 7 x (seven-sets in which some
ticket holds 3+ members). ``any_prize_rule_matches_official_evaluator``
checks this rule against ``evaluate_lottery_prize`` for every (m, s).

Where each bound comes from:

* K=1..8: ``b649_k1_k8_global_optimality``. Exchange lemma: with at most 47
  labels used, a repeated label can move to an unused one without losing
  coverage, so a pairwise-disjoint portfolio is optimal, and its value is the
  closed form ``K S1 - C(K, 2) S2``. This module recomputes ``S1`` and ``S2``
  from binomials on its own.
* K=9: ``b649_k9_min_mass_and_global_bound_r1`` record (mass-5 census plus a
  Bonferroni ceiling for mass >= 6); the module reads it and checks that it is
  for ``OFFICIAL_ANY_PRIZE`` and closed with zero gap.
* K=10: ``b649-k10-global-optimum-proof-certificate-r1.json``; the module
  checks its payload hash, every pinned authority file hash (the exact
  evaluator included) and its event name.

A second, self-contained column gives the removal-averaging bound from the
certified K-1 value (``b649_k11_upper_bound_r1`` Lemmas 1-3). It needs no
census and shows how much the K9 and K10 certificates are worth.

``independent_union_counts`` recounts each layout's coverage by enumerating
every seven-set with numpy bitmasks. It shares no code with the repository's
evaluator and is the independent Fraction check of the exact column.
Nothing here reads draw history.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from math import comb, floor
from pathlib import Path
from typing import Any, Final, cast

import numpy as np
import numpy.typing as npt

from lottolab.application.b649_sealed_geometry_portfolio import canonical_portfolio_sha256
from lottolab.application.biglotto_layout_catalog import OFFICIAL_ANY_PRIZE, best_known_layout
from lottolab.domain.draws import LotteryType
from lottolab.domain.prize_evaluation import evaluate_lottery_prize
from lottolab.research.b649_k1_k8_global_optimality import (
    MAX_CERTIFIED_TICKET_COUNT,
    OFFICIAL_ANY_PRIZE_DENOMINATOR,
    OFFICIAL_ANY_PRIZE_DISJOINT_PAIR_OUTCOMES,
    OFFICIAL_ANY_PRIZE_SINGLE_OUTCOMES,
    PrizeEvent,
    TheoremStatus,
    global_upper_bound,
)
from lottolab.research.b649_k11_upper_bound_r1 import (
    BIG_LOTTO_ANY_PRIZE,
    max_cover_multiplicity,
    removal_upper_bound,
)

type Ticket = tuple[int, ...]
type Tickets = tuple[Ticket, ...]
type MaskArray = npt.NDArray[np.uint64]

TASK_ID: Final = "B649_K1_K10_ANY_PRIZE_BOUND_TABLE_R1"
EVENT: Final = "OFFICIAL_ANY_PRIZE"
REPO_ROOT: Final = Path(__file__).resolve().parents[3]
RESULTS: Final = "docs/research/matrix-native-results"
RESULT_PATH: Final = REPO_ROOT / RESULTS / "b649-k1-k10-any-prize-bound-table-r1.json"
K9_RECORD: Final = f"{RESULTS}/b649-k9-min-mass-and-global-bound-r1.json"
K10_CERTIFICATE: Final = f"{RESULTS}/b649-k10-global-optimum-proof-certificate-r1.json"
CHECK_COMMAND: Final = (
    "PYTHONPATH=src python -m lottolab.research.b649_k1_k10_any_prize_bound_table_r1 --check"
)

POOL_SIZE: Final = 49
TICKET_SIZE: Final = 6
DRAW_SIZE: Final = 6
OUTCOME_SIZE: Final = DRAW_SIZE + 1
THRESHOLD: Final = 3
FIRST_TICKET_COUNT: Final = 1
LAST_TICKET_COUNT: Final = 10
OUTCOME_COUNT: Final = comb(POOL_SIZE, OUTCOME_SIZE) * OUTCOME_SIZE
# Gaps at or below this many percentage points are not searched further (task P3).
SEARCH_GAP_THRESHOLD_PP: Final = Fraction(1, 10)


class BoundTableError(ValueError):
    """A certificate or record no longer supports the bound it is used for."""


@dataclass(frozen=True, slots=True)
class BoundRow:
    """One ticket count: best-known exact value, certified bound and their gap."""

    ticket_count: int
    catalog_source: str
    tickets: Tickets
    exact_outcomes: int
    bound_outcomes: int
    bound_source: str
    removal_bound_outcomes: int | None

    @property
    def exact_probability(self) -> Fraction:
        return Fraction(self.exact_outcomes, OUTCOME_COUNT)

    @property
    def bound_probability(self) -> Fraction:
        return Fraction(self.bound_outcomes, OUTCOME_COUNT)

    @property
    def gap_outcomes(self) -> int:
        return self.bound_outcomes - self.exact_outcomes

    @property
    def gap_pp(self) -> Fraction:
        """Bound minus exact, in percentage points."""
        return Fraction(100 * self.gap_outcomes, OUTCOME_COUNT)

    @property
    def needs_search(self) -> bool:
        return self.gap_pp > SEARCH_GAP_THRESHOLD_PP

    @property
    def layout_sha256(self) -> str:
        return canonical_portfolio_sha256(self.tickets)


# --- win definition -------------------------------------------------------


def any_prize_rule_matches_official_evaluator() -> bool:
    """``m + s >= 3`` equals ``evaluate_lottery_prize(...).is_winner`` for every (m, s)."""
    ticket = (1, 2, 3, 4, 5, 6)
    outside = tuple(range(40, 50))
    for main_hits in range(TICKET_SIZE + 1):
        for special_hit in (False, True):
            if main_hits + int(special_hit) > TICKET_SIZE:
                continue
            main = ticket[:main_hits] + outside[: DRAW_SIZE - main_hits]
            special = ticket[main_hits] if special_hit else outside[DRAW_SIZE - main_hits]
            result = evaluate_lottery_prize(
                lottery_type=LotteryType.BIG_LOTTO,
                predicted_main_numbers=ticket,
                predicted_special_number=None,
                winning_main_numbers=tuple(sorted(main)),
                winning_special_number=special,
            )
            if result.is_winner != (main_hits + int(special_hit) >= THRESHOLD):
                return False
    return True


# --- closed forms for K=1..8 ----------------------------------------------


def single_ticket_outcomes() -> int:
    """``S1``: outcomes one ticket wins; 7 x seven-sets holding 3+ of its numbers."""
    rest = POOL_SIZE - TICKET_SIZE
    sets = sum(
        comb(TICKET_SIZE, hits) * comb(rest, OUTCOME_SIZE - hits)
        for hits in range(THRESHOLD, TICKET_SIZE + 1)
    )
    return OUTCOME_SIZE * sets


def disjoint_pair_outcomes() -> int:
    """``S2``: outcomes two disjoint tickets both win (3+3 plus one other, or 3+4)."""
    rest = POOL_SIZE - 2 * TICKET_SIZE
    sets = 0
    for first in range(THRESHOLD, TICKET_SIZE + 1):
        for second in range(THRESHOLD, TICKET_SIZE + 1):
            other = OUTCOME_SIZE - first - second
            if other >= 0:
                sets += comb(TICKET_SIZE, first) * comb(TICKET_SIZE, second) * comb(rest, other)
    return OUTCOME_SIZE * sets


def disjoint_closed_form_outcomes(ticket_count: int) -> int:
    """``K S1 - C(K, 2) S2``; three disjoint tickets cannot all win one seven-set."""
    if not FIRST_TICKET_COUNT <= ticket_count <= MAX_CERTIFIED_TICKET_COUNT:
        raise ValueError(f"closed form covers K=1..{MAX_CERTIFIED_TICKET_COUNT}")
    return ticket_count * single_ticket_outcomes() - comb(ticket_count, 2) * (
        disjoint_pair_outcomes()
    )


def _k1_k8_bound(ticket_count: int) -> int:
    theorem = global_upper_bound(PrizeEvent.OFFICIAL_ANY_PRIZE, ticket_count)
    if theorem.status is not TheoremStatus.GLOBAL_OPTIMUM_CERTIFIED:
        raise BoundTableError(f"K={ticket_count} is not certified by the exchange lemma")
    if theorem.denominator != OUTCOME_COUNT or theorem.numerator is None:
        raise BoundTableError("K1-K8 theorem uses another outcome space")
    if theorem.numerator != disjoint_closed_form_outcomes(ticket_count):
        raise BoundTableError(f"K={ticket_count} theorem disagrees with the closed form")
    return theorem.numerator


# --- certificates for K=9 and K=10 ----------------------------------------


def _file_sha256(relative: str) -> str:
    return hashlib.sha256((REPO_ROOT / relative).read_bytes()).hexdigest()


def _canonical_sha256(payload: dict[str, Any]) -> str:
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _read_json_object(relative: str) -> dict[str, Any]:
    loaded: object = json.loads((REPO_ROOT / relative).read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise BoundTableError(f"{relative} is not a JSON object")
    return cast(dict[str, Any], loaded)


def _k9_bound() -> int:
    record = _read_json_object(K9_RECORD)
    expected = {
        "event": EVENT,
        "ticket_count": 9,
        "GLOBAL_OPTIMUM_STATUS": "PROVEN",
        "REMAINING_GAP": 0,
        "TASK_STATUS": "COMPLETE",
    }
    for key, value in expected.items():
        if record.get(key) != value:
            raise BoundTableError(f"K9 record field {key} is {record.get(key)!r}")
    optimum = record["MASS5_OPTIMUM_COUNT"]
    ceiling = record["residual_bonferroni_ceiling"]
    bound = record["MASS_GE6_BOUND"]
    if not all(type(value) is int for value in (optimum, ceiling, bound)):
        raise BoundTableError("K9 record counts are not integers")
    if bound != max(optimum, ceiling) or ceiling > optimum:
        raise BoundTableError("K9 record bound does not close on the mass-5 optimum")
    witness_counts = [entry["official_any_prize_outcome_count"] for entry in record["classes"]]
    if max(witness_counts) != optimum:
        raise BoundTableError("K9 record optimum is not its best mass-5 class")
    return cast(int, bound)


def _file_references(value: object) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if isinstance(value, dict):
        mapping = cast(dict[str, Any], value)
        if isinstance(mapping.get("path"), str) and isinstance(mapping.get("sha256"), str):
            found.append(mapping)
        for child in mapping.values():
            found.extend(_file_references(child))
    elif isinstance(value, list):
        for child in cast(list[object], value):
            found.extend(_file_references(child))
    return found


def _k10_bound() -> int:
    certificate = _read_json_object(K10_CERTIFICATE)
    payload = cast(dict[str, Any], certificate["payload"])
    if certificate.get("payload_sha256") != _canonical_sha256(payload):
        raise BoundTableError("K10 certificate payload hash does not match")
    if payload.get("K10_GLOBAL_OPTIMUM_STATUS") != "PROVEN":
        raise BoundTableError("K10 certificate is not PROVEN")
    if cast(dict[str, Any], payload["event"]).get("name") != EVENT:
        raise BoundTableError("K10 certificate is for another event")
    for reference in _file_references(payload):
        if _file_sha256(cast(str, reference["path"])) != reference["sha256"]:
            raise BoundTableError(f"K10 authority changed: {reference['path']}")
    incumbent = cast(dict[str, Any], payload["incumbent"])
    count = incumbent["outcome_count"]
    if type(count) is not int:
        raise BoundTableError("K10 incumbent count is not an integer")
    if Fraction(cast(str, incumbent["official_any_prize_probability"])) != Fraction(
        count, OUTCOME_COUNT
    ):
        raise BoundTableError("K10 incumbent probability does not match its count")
    return count


def certified_bound(ticket_count: int) -> tuple[int, str]:
    """Upper bound in outcomes on every ``ticket_count``-ticket portfolio, and its source."""
    if ticket_count <= MAX_CERTIFIED_TICKET_COUNT:
        return _k1_k8_bound(ticket_count), "b649_k1_k8_global_optimality (exchange lemma)"
    if ticket_count == 9:
        return _k9_bound(), "b649-k9-min-mass-and-global-bound-r1.json"
    if ticket_count == LAST_TICKET_COUNT:
        return _k10_bound(), "b649-k10-global-optimum-proof-certificate-r1.json"
    raise ValueError(f"ticket_count must be in {FIRST_TICKET_COUNT}..{LAST_TICKET_COUNT}")


def removal_bound(ticket_count: int) -> int | None:
    """Self-contained bound from the certified ``K-1`` value (no census); None for K=1."""
    if ticket_count == FIRST_TICKET_COUNT:
        return None
    previous, _ = certified_bound(ticket_count - 1)
    k_max = max_cover_multiplicity(BIG_LOTTO_ANY_PRIZE, ticket_count)
    bound = removal_upper_bound(ticket_count, previous, single_ticket_outcomes(), k_max)
    return floor(bound)


# --- independent exact recount ---------------------------------------------


def _ticket_mask(ticket: Sequence[int]) -> np.uint64:
    mask = 0
    for number in ticket:
        mask |= 1 << (number - 1)
    return np.uint64(mask)


def independent_union_counts(
    layouts: Sequence[Sequence[Sequence[int]]],
    *,
    pool_size: int = POOL_SIZE,
    outcome_size: int = OUTCOME_SIZE,
    threshold: int = THRESHOLD,
) -> tuple[int, ...]:
    """Seven-sets (``outcome_size``-sets) in which some ticket holds ``threshold``+ members.

    Every ``outcome_size``-subset of ``1..pool_size`` is visited once, grouped by
    its smallest member ``a``: ``{a}`` plus each ``(outcome_size-1)``-subset of
    ``a+1..pool_size``. The suffix subsets are grown from the top label down.
    Multiply by ``outcome_size`` for main-draw-plus-special outcomes.
    """
    if not 1 <= outcome_size <= pool_size <= 64:
        raise ValueError("need 1 <= outcome_size <= pool_size <= 64")
    ticket_masks = [[_ticket_mask(ticket) for ticket in layout] for layout in layouts]
    counts = [0] * len(layouts)
    tail = outcome_size - 1
    # suffix[k] = masks of every k-subset of the labels above the current one.
    suffix: list[MaskArray] = [np.zeros(1, dtype=np.uint64)] + [
        np.zeros(0, dtype=np.uint64) for _ in range(tail)
    ]
    for label in range(pool_size, 0, -1):
        bit = np.uint64(1 << (label - 1))
        if suffix[tail].size:
            chunk = suffix[tail] | bit
            for index, masks in enumerate(ticket_masks):
                covered = np.zeros(chunk.size, dtype=np.bool_)
                for mask in masks:
                    covered |= np.bitwise_count(chunk & mask) >= threshold
                counts[index] += int(np.count_nonzero(covered))
        if label == 1:
            break
        for size in range(tail, 0, -1):
            suffix[size] = np.concatenate((suffix[size - 1] | bit, suffix[size]))
    return tuple(counts)


# --- table ---------------------------------------------------------------


def bound_table() -> tuple[BoundRow, ...]:
    """One row per K=1..10, all under ``OFFICIAL_ANY_PRIZE``."""
    if not any_prize_rule_matches_official_evaluator():
        raise BoundTableError("seven-set rule disagrees with evaluate_lottery_prize")
    if OFFICIAL_ANY_PRIZE_DENOMINATOR != OUTCOME_COUNT:
        raise BoundTableError("outcome space differs from the K1-K8 theorem")
    if single_ticket_outcomes() != OFFICIAL_ANY_PRIZE_SINGLE_OUTCOMES:
        raise BoundTableError("S1 differs from the K1-K8 theorem")
    if disjoint_pair_outcomes() != OFFICIAL_ANY_PRIZE_DISJOINT_PAIR_OUTCOMES:
        raise BoundTableError("S2 differs from the K1-K8 theorem")
    rows: list[BoundRow] = []
    for ticket_count in range(FIRST_TICKET_COUNT, LAST_TICKET_COUNT + 1):
        choice = best_known_layout(ticket_count, OFFICIAL_ANY_PRIZE)
        if choice is None:
            raise BoundTableError(f"catalog has no K={ticket_count} layout")
        exact = choice.probability * OUTCOME_COUNT
        if exact.denominator != 1:
            raise BoundTableError(f"K={ticket_count} exact value is not whole outcomes")
        bound, source = certified_bound(ticket_count)
        rows.append(
            BoundRow(
                ticket_count=ticket_count,
                catalog_source=choice.source,
                tickets=choice.tickets,
                exact_outcomes=int(exact),
                bound_outcomes=bound,
                bound_source=source,
                removal_bound_outcomes=removal_bound(ticket_count),
            )
        )
    return tuple(rows)


def _percent(value: Fraction) -> str:
    return f"{float(value) * 100:.6f}"


def _row_payload(row: BoundRow, recount: int | None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "ticket_count": row.ticket_count,
        "catalog_source": row.catalog_source,
        "layout_sha256": row.layout_sha256,
        "tickets": [list(ticket) for ticket in row.tickets],
        "exact_outcomes": row.exact_outcomes,
        "exact_probability": str(row.exact_probability),
        "exact_percent": _percent(row.exact_probability),
        "bound_outcomes": row.bound_outcomes,
        "bound_probability": str(row.bound_probability),
        "bound_percent": _percent(row.bound_probability),
        "bound_source": row.bound_source,
        "gap_outcomes": row.gap_outcomes,
        "gap_pp": str(row.gap_pp),
        "needs_search": row.needs_search,
        "improved": False,
        "new_exact_probability": str(row.exact_probability),
        "removal_bound_outcomes": row.removal_bound_outcomes,
        "removal_gap_pp": (
            None
            if row.removal_bound_outcomes is None
            else _percent(Fraction(row.removal_bound_outcomes - row.exact_outcomes, OUTCOME_COUNT))
        ),
    }
    if recount is not None:
        payload["independent_recount_outcomes"] = recount
        payload["independent_recount_matches"] = recount == row.exact_outcomes
    return payload


def result_payload(*, recount: bool) -> dict[str, Any]:
    """The table; ``recount`` adds the independent seven-set enumeration (about a minute)."""
    rows = bound_table()
    recounts: tuple[int | None, ...] = (None,) * len(rows)
    if recount:
        sets = independent_union_counts([row.tickets for row in rows])
        recounts = tuple(OUTCOME_SIZE * count for count in sets)
    return {
        "task_id": TASK_ID,
        "event": EVENT,
        "outcome_count": OUTCOME_COUNT,
        "single_ticket_outcomes": single_ticket_outcomes(),
        "disjoint_pair_outcomes": disjoint_pair_outcomes(),
        "search_gap_threshold_pp": str(SEARCH_GAP_THRESHOLD_PP),
        "rule_matches_evaluate_lottery_prize": any_prize_rule_matches_official_evaluator(),
        "authorities": {
            "k9_record": {"path": K9_RECORD, "sha256": _file_sha256(K9_RECORD)},
            "k10_certificate": {"path": K10_CERTIFICATE, "sha256": _file_sha256(K10_CERTIFICATE)},
        },
        "rows": [_row_payload(row, value) for row, value in zip(rows, recounts, strict=True)],
        "max_gap_pp": str(max(row.gap_pp for row in rows)),
        "ticket_counts_needing_search": [row.ticket_count for row in rows if row.needs_search],
        "check_command": CHECK_COMMAND,
    }


def build_result() -> dict[str, Any]:
    payload = result_payload(recount=True)
    return {"payload": payload, "payload_sha256": _canonical_sha256(payload)}


def check_result(path: Path = RESULT_PATH) -> list[str]:
    """Recompute everything except the slow recount; list every difference."""
    stored = json.loads(path.read_text(encoding="utf-8"))
    payload = cast(dict[str, Any], stored.get("payload"))
    problems: list[str] = []
    if stored.get("payload_sha256") != _canonical_sha256(payload):
        problems.append("payload_sha256 does not match the payload")
    fresh = result_payload(recount=False)
    for key, value in fresh.items():
        if key == "rows":
            continue
        if payload.get(key) != value:
            problems.append(f"{key} differs from a fresh recomputation")
    for old, new in zip(cast(list[dict[str, Any]], payload["rows"]), fresh["rows"], strict=True):
        for key, value in cast(dict[str, Any], new).items():
            if old.get(key) != value:
                problems.append(f"K={old.get('ticket_count')} {key} differs")
        if old.get("independent_recount_matches") is not True:
            problems.append(f"K={old.get('ticket_count')} independent recount did not match")
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true", help="recompute and compare")
    group.add_argument("--write", action="store_true", help="recount and write the result")
    args = parser.parse_args(argv)
    if args.write:
        text = json.dumps(build_result(), indent=2) + "\n"
        RESULT_PATH.write_text(text, encoding="utf-8")
        print(f"wrote {RESULT_PATH.relative_to(REPO_ROOT)}")
        return 0
    for row in bound_table():
        print(
            f"K={row.ticket_count:>2} exact {_percent(row.exact_probability)}%"
            f"  bound {_percent(row.bound_probability)}%  gap {_percent(row.gap_pp / 100)}pp"
        )
    problems = check_result()
    for problem in problems:
        print(f"FAIL: {problem}", file=sys.stderr)
    print("OK" if not problems else "FAILED")
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())
