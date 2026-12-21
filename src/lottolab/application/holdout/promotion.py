"""Standalone G4 checks. Inputs must come from trusted, independently kept records.

The success event is the selected lottery's official any-prize event. Exact fair-draw
probabilities are conditional on the supplied portfolios; the one-sided test
assumes the complete 100-draw portfolio was fixed before any holdout outcome.

Every check uses the same threshold, 0.05 divided by the number of checks a
holdout allows, so all checks on one holdout together keep the false-pass rate
at or below 0.05. Draw outcomes must match the hash pinned in the boundary file,
and the shared check log is hash-chained so an edited record is detected.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from typing import Any, cast

from lottolab.application.holdout.sequential_e_value import shadow_report
from lottolab.application.replay_official_ranking import (
    exact_daily_539_portfolio_probability,
    exact_power_lotto_portfolio_probability,
)
from lottolab.research.b649_official_any_prize_exact import evaluate_portfolio

ROOT = Path(__file__).resolve().parents[4]
BOUNDARIES = ROOT / "config/holdout_boundaries.json"
LEGACY = ROOT / "config/holdout_legacy_strategies.json"
CUTOVER = date(2026, 12, 9)
FAMILY_ALPHA = Fraction(1, 20)
LEDGER_GENESIS = "0" * 64
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


PROMOTION_ENTRY_POINT = "tools/msa_promote.py"


class HoldoutReadError(ValueError):
    """A read would expose holdout or deferred draws outside the promotion command."""


class DrawReadMode(StrEnum):
    """Visibility scope for reads used by backtests and research."""

    EXPERIMENT = "experiment"
    PROMOTION = "promotion"
    STANDARD = "standard"


def _draw_id(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"\d{9}", value):
        raise ValueError("draw_id must be a nine-digit string")
    return value


def _successor(left: str, right: str, year_ends: Mapping[str, str]) -> bool:
    if left[:3] == right[:3]:
        return int(right[3:]) == int(left[3:]) + 1
    return (
        int(right[:3]) == int(left[:3]) + 1
        and right[3:] == "000001"
        and year_ends.get(left[:3]) == left
    )


_EXPECTED_LOTTERIES = frozenset({"BIG_LOTTO", "DAILY_539", "POWER_LOTTO"})


@dataclass(frozen=True, slots=True)
class SelectionBoundProjection:
    """An explicit selection-end bound carried to ranking SQL without trust claims."""

    lottery_type: str
    selection_end_draw_id: str

    def verified_upper_bound(self, lottery_type: str) -> int:
        if lottery_type not in _EXPECTED_LOTTERIES or self.lottery_type != lottery_type:
            raise ValueError("selection projection lottery mismatch")
        selection_end = _draw_id(self.selection_end_draw_id)
        upper_bound = int(selection_end)
        if upper_bound <= 0:
            raise ValueError("selection projection upper bound is invalid")
        return upper_bound


def build_selection_bound_projection(
    *, lottery_type: str, selection_end_draw_id: str
) -> SelectionBoundProjection:
    """Build the mechanical opt-in bound passed from strict acceptance to Store SQL."""
    projection = SelectionBoundProjection(
        lottery_type=lottery_type,
        selection_end_draw_id=selection_end_draw_id,
    )
    projection.verified_upper_bound(lottery_type)
    return projection


def load_selection_ends(path: Path = BOUNDARIES) -> dict[str, str]:
    """Load and validate only each lottery's ``selection_end`` draw ID.

    This entry point never reads, validates, or retains holdout, deferred, or
    outcome-hash fields from the boundary file.
    """
    raw: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("boundary lotteries invalid")
    data = cast(dict[str, Any], raw)
    missing_lotteries = _EXPECTED_LOTTERIES - set(data)
    if missing_lotteries:
        missing = ", ".join(sorted(missing_lotteries))
        raise ValueError(f"selection end is not configured for lottery: {missing}")
    if set(data) - _EXPECTED_LOTTERIES:
        raise ValueError("boundary lotteries invalid")
    selection_ends: dict[str, str] = {}
    for lottery in sorted(_EXPECTED_LOTTERIES):
        raw_boundary = data[lottery]
        if not isinstance(raw_boundary, dict):
            raise ValueError("invalid boundary")
        boundary = cast(dict[str, Any], raw_boundary)
        selection_end = boundary.get("selection_end")
        if not isinstance(selection_end, str):
            raise ValueError(f"selection end is not configured for lottery: {lottery}")
        selection_ends[lottery] = _draw_id(selection_end)
    return selection_ends


def selection_upper_bound(lottery: str, *, path: Path = BOUNDARIES) -> int:
    """Return the final selectable draw number without loading holdout fields."""
    selection_end = load_selection_ends(path).get(lottery)
    if selection_end is None:
        raise ValueError(
            f"experiment mode is unavailable: no selection end is configured "
            f"for lottery {lottery!r}"
        )
    return int(_draw_id(selection_end))


@lru_cache(maxsize=8)
def load_boundaries(path: Path = BOUNDARIES) -> dict[str, Any]:
    raw: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("boundary lotteries invalid")
    data = cast(dict[str, Any], raw)
    expected_lotteries = {"BIG_LOTTO", "DAILY_539", "POWER_LOTTO"}
    missing_lotteries = expected_lotteries - set(data)
    if missing_lotteries:
        missing = ", ".join(sorted(missing_lotteries))
        raise ValueError(f"selection end is not configured for lottery: {missing}")
    if set(data) != expected_lotteries:
        raise ValueError("boundary lotteries invalid")
    for lottery, raw_boundary in data.items():
        if not isinstance(raw_boundary, dict):
            raise ValueError("invalid boundary")
        boundary = cast(dict[str, Any], raw_boundary)
        if not isinstance(boundary.get("selection_end"), str):
            raise ValueError(f"selection end is not configured for lottery: {lottery}")
        ids = boundary.get("holdout_draw_ids")
        year_ends = boundary.get("year_end_ids")
        if not isinstance(ids, list) or not isinstance(year_ends, dict):
            raise ValueError("holdout must have 100 draws and year-end data")
        if len(cast(list[Any], ids)) != 100:
            raise ValueError("holdout must have 100 draws and year-end data")
        ordered = [
            _draw_id(boundary.get("selection_end")),
            *(_draw_id(x) for x in cast(list[Any], ids)),
        ]
        ends = cast(dict[str, str], year_ends)
        if any(not _successor(a, b, ends) for a, b in itertools.pairwise(ordered)):
            raise ValueError("boundary must be contiguous, oldest first, after selection end")
        deferred = boundary.get("deferred_selection_draw_ids")
        if not isinstance(deferred, list) or not deferred:
            raise ValueError("deferred next-selection draws must be configured")
        deferred_ids = [_draw_id(x) for x in cast(list[Any], deferred)]
        if any(
            not _successor(a, b, ends) for a, b in itertools.pairwise([ordered[-1], *deferred_ids])
        ):
            raise ValueError("deferred next-selection draws must follow the holdout contiguously")
        if (
            boundary.get("pinned_date") != "2026-12-09"
            or boundary.get("renew_at_checks") != 10
            or boundary.get("renew_after_years") != 1
        ):
            raise ValueError("invalid pinned date or renewal policy")
        outcome_hash = boundary.get("holdout_outcome_sha256")
        if outcome_hash is not None and (
            not isinstance(outcome_hash, str) or not _SHA256_RE.fullmatch(outcome_hash)
        ):
            raise ValueError(f"invalid holdout outcome hash for lottery: {lottery}")
    return data


def canonical_sha256(value: object) -> str:
    """SHA-256 of the canonical JSON text used for every G4 digest."""

    text = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


def check_threshold(boundary: Mapping[str, Any]) -> Fraction:
    """One-sided p-value threshold shared by every check on this holdout."""

    return FAMILY_ALPHA / int(boundary["renew_at_checks"])


def line_sha256(line: str) -> str:
    return hashlib.sha256(line.encode()).hexdigest()


def count_checks(raw: str, *, lottery: str, holdout_id: str) -> tuple[int, str]:
    """Verify the whole shared log; return this holdout's check count and the chain tip."""

    if raw and not raw.endswith("\n"):
        raise ValueError("incomplete promotion log; manual recovery required")
    k = 0
    tip = LEDGER_GENESIS
    for line in raw.splitlines():
        value: object = json.loads(line)
        if not isinstance(value, dict):
            raise ValueError("invalid promotion record")
        record = cast(dict[str, Any], value)
        if record.get("prev_sha256") != tip:
            raise ValueError("promotion log hash chain is broken; manual recovery required")
        if record.get("lottery") == lottery and record.get("holdout_id") == holdout_id:
            k += 1
            if record.get("k") != k or type(record.get("passed")) is not bool:
                raise ValueError("promotion log sequence invalid")
        tip = line_sha256(line)
    return k, tip


def ledger_line(record: Mapping[str, Any], prev_sha256: str) -> str:
    """The JSON line to append for one check, linked to the previous line."""

    if not _SHA256_RE.fullmatch(prev_sha256):
        raise ValueError("invalid previous log hash")
    return json.dumps({**record, "prev_sha256": prev_sha256}, ensure_ascii=False, sort_keys=True)


def draw_upper_bound(
    lottery: str,
    mode: DrawReadMode = DrawReadMode.EXPERIMENT,
) -> int | None:
    """Return the final draw number readable in a mode, or ``None`` for standard reads."""

    try:
        resolved_mode = DrawReadMode(mode)
    except ValueError as exc:
        raise ValueError(f"unsupported draw read mode: {mode!r}") from exc
    bounds = load_boundaries()
    boundary_obj = bounds.get(lottery)
    if not isinstance(boundary_obj, dict):
        raise ValueError(
            f"{resolved_mode.value} mode is unavailable: no selection end is configured "
            f"for lottery {lottery!r}"
        )
    boundary = cast(dict[str, Any], boundary_obj)
    selection_end = boundary.get("selection_end")
    if not isinstance(selection_end, str):
        raise ValueError(
            f"{resolved_mode.value} mode is unavailable: no selection end is configured "
            f"for lottery {lottery!r}"
        )
    _draw_id(selection_end)
    if resolved_mode is DrawReadMode.EXPERIMENT:
        return int(selection_end)
    if resolved_mode is DrawReadMode.STANDARD:
        return None

    holdout_ids = boundary.get("holdout_draw_ids")
    if not isinstance(holdout_ids, list) or not holdout_ids:
        raise ValueError(f"promotion mode has no retention draws configured for {lottery!r}")
    last_holdout = _draw_id(cast(list[object], holdout_ids)[-1])
    return int(last_holdout)


def draw_excluded_ids(
    lottery: str,
    mode: DrawReadMode,
) -> tuple[str, ...]:
    """Return reserved holdout IDs that standard readers must omit."""

    resolved_mode = DrawReadMode(mode)
    if resolved_mode is not DrawReadMode.STANDARD:
        return ()
    bounds = load_boundaries()
    boundary_obj = bounds.get(lottery)
    if not isinstance(boundary_obj, dict):
        raise ValueError(
            f"{resolved_mode.value} mode is unavailable: no selection end is configured "
            f"for lottery {lottery!r}"
        )
    holdout_ids = cast(dict[str, Any], boundary_obj).get("holdout_draw_ids")
    if not isinstance(holdout_ids, list) or not holdout_ids:
        raise ValueError(
            f"{resolved_mode.value} mode has no retention draws configured for {lottery!r}"
        )
    return tuple(_draw_id(draw) for draw in cast(list[object], holdout_ids))


def draw_exclusion_clause(
    lottery: str,
    mode: DrawReadMode,
    *,
    column: str = "draw_number",
) -> tuple[str, tuple[object, ...]]:
    """Build a SQL predicate excluding reserved IDs in standard mode."""

    ids = draw_excluded_ids(lottery, mode)
    if not ids:
        return "", ()
    placeholders = ",".join("?" for _ in ids)
    clause = f" AND CAST({column} AS INTEGER) NOT IN ({placeholders})"
    return clause, tuple(int(draw) for draw in ids)


def reserved_draw_ids(lottery: str) -> tuple[frozenset[int], frozenset[int]]:
    """Return ``(holdout IDs, deferred next-selection IDs)`` for one lottery.

    Read guards use this to refuse both windows outside the promotion command.
    """

    boundary_obj = load_boundaries().get(lottery)
    if not isinstance(boundary_obj, dict):
        raise HoldoutReadError(
            f"no holdout boundary is configured for lottery {lottery!r}; refusing the read"
        )
    boundary = cast(dict[str, Any], boundary_obj)
    holdout = cast(list[object], boundary.get("holdout_draw_ids") or [])
    deferred = cast(list[object], boundary.get("deferred_selection_draw_ids") or [])
    return (
        frozenset(int(_draw_id(draw)) for draw in holdout),
        frozenset(int(_draw_id(draw)) for draw in deferred),
    )


def visible_history(
    lottery: str,
    draws: Sequence[str],
    mode: DrawReadMode = DrawReadMode.EXPERIMENT,
) -> list[str]:
    """Validate which draw IDs a reader may return in the selected mode.

    Pass only the requested draw IDs, not an unfiltered whole source. Promotion
    reads stop at the pinned retention end. Standard reads are available only
    when their caller explicitly selects that mode.
    """
    resolved_mode = DrawReadMode(mode)
    upper_bound = draw_upper_bound(lottery, resolved_mode)
    if upper_bound is None:
        result = list(draws)
        excluded = {int(draw) for draw in draw_excluded_ids(lottery, resolved_mode)}
        for draw in result:
            try:
                draw_number = int(draw)
            except (TypeError, ValueError):
                # Readers also pass missing caller-supplied IDs through this
                # guard before querying. Let the repository return its normal
                # not-found result for those IDs.
                continue
            if draw_number in excluded:
                raise HoldoutReadError(
                    f"requested draw belongs to the reserved holdout period: {lottery} {draw}; "
                    f"only {PROMOTION_ENTRY_POINT} may read holdout draws"
                )
        return result
    result = list(draws)
    for draw in result:
        try:
            draw_number = int(draw)
        except (TypeError, ValueError):
            # Missing caller-supplied IDs are queried after this guard and
            # must retain the repository's normal not-found behavior.
            continue
        if draw_number > upper_bound:
            if resolved_mode is DrawReadMode.EXPERIMENT:
                boundary = cast(dict[str, Any], load_boundaries()[lottery])
                deferred_ids = {
                    int(draw_id)
                    for draw_id in cast(list[str], boundary["deferred_selection_draw_ids"])
                }
                if draw_number in deferred_ids:
                    raise HoldoutReadError(
                        "requested draw belongs to the deferred next-selection period; "
                        f"it is unavailable until holdout renewal: {lottery} {draw}"
                    )
                raise HoldoutReadError(
                    f"requested draw exceeds selection end {upper_bound}: {lottery} {draw}; "
                    "experiment reads stop at the selection end and only "
                    f"{PROMOTION_ENTRY_POINT} may read holdout draws"
                )
            raise HoldoutReadError(
                f"requested draw exceeds promotion retention end {upper_bound}: {lottery} {draw}"
            )
    return result


def poisson_binomial_tail(probabilities: Sequence[Fraction], successes: int) -> Fraction:
    """Exact P[X >= successes], using rational dynamic programming."""
    if type(successes) is not int or not 0 <= successes <= len(probabilities):
        raise ValueError("invalid observed success count")
    dist = [Fraction(1)]
    for probability in probabilities:
        if not 0 <= probability <= 1:
            raise ValueError("probabilities must be fractions in [0,1]")
        nxt = [Fraction(0)] * (len(dist) + 1)
        for i, mass in enumerate(dist):
            nxt[i] += mass * (1 - probability)
            nxt[i + 1] += mass * probability
        dist = nxt
    return sum(dist[successes:], Fraction(0))


@lru_cache(maxsize=128)
def portfolio_probability(portfolio: tuple[tuple[int, ...], ...]) -> Fraction:
    return evaluate_portfolio(portfolio).official_any_prize


def _numbers(value: object, size: int = 6, maximum: int = 49) -> tuple[int, ...]:
    message = "invalid six-number set" if (size, maximum) == (6, 49) else "invalid number set"
    if not isinstance(value, list):
        raise ValueError(message)
    numbers = cast(list[Any], value)
    if (
        len(numbers) != size
        or any(type(x) is not int or not 1 <= x <= maximum for x in numbers)
        or len(set(numbers)) != size
    ):
        raise ValueError(message)
    return tuple(sorted(cast(list[int], numbers)))


def _tickets(value: object, lottery: str = "BIG_LOTTO") -> tuple[tuple[int, ...], ...]:
    if not isinstance(value, list) or not value:
        raise ValueError("tickets must be a nonempty list")
    result: list[tuple[int, ...]] = []
    for ticket in cast(list[object], value):
        if lottery == "POWER_LOTTO":
            if not isinstance(ticket, list):
                raise ValueError("invalid power ticket")
            power_ticket = cast(list[object], ticket)
            if len(power_ticket) != 7:
                raise ValueError("power ticket must have six zone-1 numbers and one zone-2 number")
            zone = power_ticket[6]
            if type(zone) is not int or not 1 <= zone <= 8:
                raise ValueError("invalid zone-2 number")
            result.append((*_numbers(power_ticket[:6], 6, 38), zone))
        else:
            result.append(_numbers(ticket, 5, 39) if lottery == "DAILY_539" else _numbers(ticket))
    return tuple(sorted(result))


def canonical_outcomes(draws: Sequence[Mapping[str, Any]], lottery: str) -> list[dict[str, Any]]:
    """Validate and normalize outcomes identically for hash printing and checking."""
    normalized: list[dict[str, Any]] = []
    for row in draws:
        size, maximum = (
            (5, 39) if lottery == "DAILY_539" else (6, 38 if lottery == "POWER_LOTTO" else 49)
        )
        main = _numbers(row.get("main_numbers"), size, maximum)
        special = row.get("special_number")
        if lottery == "DAILY_539":
            if special is not None:
                raise ValueError("invalid draw outcome")
        elif (
            type(special) is not int
            or not 1 <= special <= (8 if lottery == "POWER_LOTTO" else 49)
            or (lottery == "BIG_LOTTO" and special in main)
        ):
            raise ValueError("invalid draw outcome")
        normalized.append(
            {
                "draw_id": _draw_id(row.get("draw_id")),
                "main_numbers": list(main),
                "special_number": special,
            }
        )
    return normalized


def validate_inputs(
    strategy: str,
    registration_date: str,
    source: Mapping[str, Any],
    tickets: Sequence[Mapping[str, Any]],
    draws: Sequence[Mapping[str, Any]],
    *,
    today: date,
    completed_checks: int,
    lottery: str = "BIG_LOTTO",
) -> tuple[dict[str, Any], list[tuple[tuple[int, ...], ...]], list[bool]]:
    if not strategy.strip():
        raise ValueError("strategy required")
    if type(completed_checks) is not int or completed_checks < 0:
        raise ValueError("invalid completed check count")
    b = load_boundaries()[lottery]
    if completed_checks >= b["renew_at_checks"] or today >= date(2027, 12, 9):
        raise ValueError("需換新")
    if today < CUTOVER:
        raise ValueError("date before cutover")
    try:
        registered = date.fromisoformat(registration_date)
    except (TypeError, ValueError) as exc:
        raise ValueError("valid registration date required") from exc
    legacy: Any = json.loads(LEGACY.read_text(encoding="utf-8"))
    if registered < CUTOVER or strategy in legacy["strategies"][lottery]:
        raise ValueError("舊策略只看前瞻追蹤")
    if registered > today:
        raise ValueError("registration date is in the future")
    if (
        not isinstance(source.get("git_commit"), str)
        or not re.fullmatch(r"[0-9a-fA-F]{40}", source["git_commit"])
        or not isinstance(source.get("parameters"), dict)
        or not source["parameters"]
        or type(source.get("seed")) is not int
    ):
        raise ValueError("source requires full git commit, parameters, and integer seed")
    expected: list[str] = b["holdout_draw_ids"]
    if len(tickets) != 100 or [_draw_id(row.get("draw_id")) for row in tickets] != expected:
        raise ValueError("ticket file must cover exactly the 100 holdout draws in order")
    if len(draws) != 100 or [_draw_id(row.get("draw_id")) for row in draws] != expected:
        raise ValueError("draw file must cover exactly the 100 holdout draws in order")
    portfolios = [_tickets(row.get("tickets"), lottery) for row in tickets]
    canonical_draws = canonical_outcomes(draws, lottery)
    pinned = b.get("holdout_outcome_sha256")
    if not isinstance(pinned, str):
        raise ValueError(f"holdout outcomes are not pinned for {lottery}")
    if canonical_sha256(json.loads(json.dumps(canonical_draws))) != pinned:
        raise ValueError("draw outcomes do not match the pinned holdout hash")
    outcomes: list[bool] = []
    for row, portfolio in zip(canonical_draws, portfolios, strict=True):
        main_set = set(row["main_numbers"])
        special = row["special_number"]
        if lottery == "DAILY_539":
            win = any(len(main_set.intersection(t)) >= 2 for t in portfolio)
        elif lottery == "POWER_LOTTO":
            win = any(
                (hits := len(main_set.intersection(t[:6]))) >= 3 or (hits >= 1 and special == t[6])
                for t in portfolio
            )
        else:
            win = any(
                (hits := len(main_set.intersection(t))) >= 3 or (hits == 2 and special in t)
                for t in portfolio
            )
        outcomes.append(win)
    return b, portfolios, outcomes


def check_promotion(
    strategy: str,
    registration_date: str,
    source: Mapping[str, Any],
    tickets: Sequence[Mapping[str, Any]],
    draws: Sequence[Mapping[str, Any]],
    *,
    today: date,
    completed_checks: int,
    lottery: str = "BIG_LOTTO",
) -> dict[str, Any]:
    b, portfolios, outcomes = validate_inputs(
        strategy,
        registration_date,
        source,
        tickets,
        draws,
        today=today,
        completed_checks=completed_checks,
        lottery=lottery,
    )
    if lottery == "DAILY_539":
        probs = [exact_daily_539_portfolio_probability(p) for p in portfolios]
    elif lottery == "POWER_LOTTO":
        probs = [
            exact_power_lotto_portfolio_probability(tuple((t[:6], t[6]) for t in p))
            for p in portfolios
        ]
    else:
        probs = [portfolio_probability(p) for p in portfolios]
    pvalue = poisson_binomial_tail(probs, sum(outcomes))
    k = completed_checks + 1
    threshold = check_threshold(b)

    return {
        "lottery": lottery,
        "holdout_id": b["pinned_date"],
        "k": k,
        "strategy": strategy,
        "registration_date": registration_date,
        "source": dict(source),
        "checked_on": today.isoformat(),
        "success_definition": "official_any_prize",
        "evaluation_design": "frozen_100_draw_portfolio",
        "successes": sum(outcomes),
        "draw_count": len(outcomes),
        "p_value": float(pvalue),
        "p_value_exact": f"{pvalue.numerator}/{pvalue.denominator}",
        "threshold": float(threshold),
        "threshold_exact": f"{threshold.numerator}/{threshold.denominator}",
        "max_checks": b["renew_at_checks"],
        "passed": pvalue < threshold,
        "status": (
            "凍結版未在保留期被推翻 (仍需前瞻追蹤)"
            if pvalue < threshold
            else "凍結版保留期核對未通過"
        ),
        "ticket_sha256": canonical_sha256(list(tickets)),
        "draw_sha256": b["holdout_outcome_sha256"],
        "probabilities": [f"{p.numerator}/{p.denominator}" for p in probs],
        "shadow_sequential_e_value": shadow_report(probs, outcomes),
    }
