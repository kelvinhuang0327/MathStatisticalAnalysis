#!/usr/bin/env python3
"""FWT1: pre-registered forward final test over the 100 draws after the freeze.

HR1 option A preparation only. The Owner has not decided to renew the holdout;
this tool changes no boundary, threshold or frozen hash. Three subcommands:

* ``prepare`` (Owner's Mac, read-only): apply the P5 candidate rule to a strict
  FULL ranking snapshot, freeze each candidate's 10 tickets from history at or
  before ``selection_end`` only, infer the start draw from the latest stored
  draw identity, and write a filled registration to a scratch path;
* ``verify``: check a registration's content and method hashes;
* ``score``: verify hashes, then read only draws at or after each start draw and
  report cumulative successes, the frozen tickets' exact expectation and the
  predictive gain. Before 100 draws it reports ``NOT_YET`` and no p-value.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction
from pathlib import Path
from typing import Any, Final, cast
from zoneinfo import ZoneInfo

from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound
from lottolab.application.holdout.read_guard import (
    assert_no_reserved_draws,
    guard_draw_read,
    reserved_draw_window,
)

type JsonObject = dict[str, Any]
type Tickets = tuple[tuple[int, ...], ...]

ROOT: Final = Path(__file__).resolve().parents[1]
REGISTRATION: Final = ROOT / "docs/research/forward-final-test-r1.json"
ENTRY_POINT: Final = "tools/msa_forward_final_test.py"
LOTTERIES: Final = ("BIG_LOTTO", "DAILY_539", "POWER_LOTTO")
TICKET_COUNT: Final = 10
PERIODS: Final = 100
ALPHA: Final = Fraction(5, 1000)
POWER_TARGET: Final = 0.8
PENDING: Final = "待 Mac 唯讀執行後填入"
NOT_YET: Final = "尚未達 100 期，不作結論"  # noqa: RUF001
LAYOUT_SUFFIX: Final = "_layout"
EXCLUDED_STRATEGY_MARKERS: Final = ("evolution_engine",)
TAIPEI: Final = ZoneInfo("Asia/Taipei")
# Python weekday numbers (Monday = 0) of the regular draw days.
DRAW_WEEKDAYS: Final[Mapping[str, frozenset[int]]] = {
    "BIG_LOTTO": frozenset({1, 4}),
    "DAILY_539": frozenset({0, 1, 2, 3, 4, 5}),
    "POWER_LOTTO": frozenset({0, 3}),
}
_PLACEHOLDER_OUTCOME: Final[Mapping[str, tuple[tuple[int, ...], int | None]]] = {
    "BIG_LOTTO": ((1, 2, 3, 4, 5, 6), 7),
    "DAILY_539": ((1, 2, 3, 4, 5), None),
    "POWER_LOTTO": ((1, 2, 3, 4, 5, 6), 1),
}


class FinalTestError(RuntimeError):
    """The registration, snapshot or draw database cannot support the step."""


# --------------------------------------------------------------------------- hashes


def _canonical_bytes(value: object) -> bytes:
    normalized = json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))
    return json.dumps(
        normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def content_sha256(document: Mapping[str, Any]) -> str:
    """Hash every registration field except the embedded digest."""
    unsigned = {key: value for key, value in document.items() if key != "content_sha256"}
    return hashlib.sha256(_canonical_bytes(unsigned)).hexdigest()


def method_sha256(document: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical_bytes(document["method"])).hexdigest()


def tickets_sha256(tickets: Sequence[Sequence[int]], specials: Sequence[int]) -> str:
    return hashlib.sha256(
        _canonical_bytes({"tickets": [list(t) for t in tickets], "specials": list(specials)})
    ).hexdigest()


def seal(document: JsonObject) -> JsonObject:
    sealed = cast(JsonObject, json.loads(json.dumps(document, ensure_ascii=False)))
    sealed["method_sha256"] = method_sha256(sealed)
    sealed["content_sha256"] = content_sha256(sealed)
    return sealed


def verify_registration(document: Mapping[str, Any]) -> None:
    """Raise unless both embedded hashes and every frozen ticket hash match."""
    if document.get("content_sha256") != content_sha256(document):
        raise FinalTestError("registration content hash mismatch")
    if document.get("method_sha256") != method_sha256(document):
        raise FinalTestError("registration method hash mismatch")
    for lottery, candidate in cast(Mapping[str, Any], document["candidates"]).items():
        record = cast(Mapping[str, Any], candidate)
        if record.get("status") != "FROZEN":
            continue
        frozen = cast(Mapping[str, Any], record["frozen_tickets"])
        actual = tickets_sha256(frozen["tickets"], frozen["specials"])
        if actual != frozen["sha256"]:
            raise FinalTestError(f"{lottery}: frozen ticket hash mismatch")


def load_registration(path: Path = REGISTRATION) -> JsonObject:
    document = cast(JsonObject, json.loads(path.read_text(encoding="utf-8")))
    verify_registration(document)
    return document


# ------------------------------------------------------------------------ statistics


def tail_probabilities(probabilities: Sequence[Fraction]) -> list[Fraction]:
    """Exact Poisson-binomial ``P(X >= x)`` for x = 0..n."""
    distribution = [Fraction(1)]
    for p in probabilities:
        nxt = [Fraction(0)] * (len(distribution) + 1)
        for count, mass in enumerate(distribution):
            nxt[count] += mass * (1 - p)
            nxt[count + 1] += mass * p
        distribution = nxt
    tails = [Fraction(0)] * (len(distribution) + 1)
    for count in range(len(distribution) - 1, -1, -1):
        tails[count] = tails[count + 1] + distribution[count]
    return tails


def critical_successes(probabilities: Sequence[Fraction], alpha: Fraction = ALPHA) -> int | None:
    """Fewest successes whose one-sided p-value is below alpha (None if unreachable)."""
    tails = tail_probabilities(probabilities)
    for count, tail in enumerate(tails[: len(probabilities) + 1]):
        if tail < alpha:
            return count
    return None


def _binomial_tail_float(p: float, n: int, critical: int) -> float:
    from math import comb

    return sum(comb(n, k) * p**k * (1 - p) ** (n - k) for k in range(critical, n + 1))


def power_plan(p0: Fraction, n: int = PERIODS) -> JsonObject:
    """Critical count, size, and the minimum detectable per-draw gain at 80% power."""
    critical = critical_successes([p0] * n)
    if critical is None:
        return {"critical_successes": None, "note": "alpha unreachable in n draws"}
    size = float(tail_probabilities([p0] * n)[critical])
    low, high = float(p0), 1.0
    for _ in range(60):
        middle = (low + high) / 2
        if _binomial_tail_float(middle, n, critical) >= POWER_TARGET:
            high = middle
        else:
            low = middle
    return {
        "null_per_draw_probability": float(p0),
        "critical_successes": critical,
        "actual_size": size,
        "power_target": POWER_TARGET,
        "mde_per_draw_probability": high,
        "mde_predictive_gain": high - float(p0),
    }


# ---------------------------------------------------------------------- start draw


def _draw_days(lottery: str, after: date, through: date) -> list[date]:
    days: list[date] = []
    current = after + timedelta(days=1)
    while current <= through:
        if current.weekday() in DRAW_WEEKDAYS[lottery]:
            days.append(current)
        current += timedelta(days=1)
    return days


def _next_id(draw_id: int, previous_day: date, day: date) -> int:
    if day.year != previous_day.year:
        return (day.year - 1911) * 1_000_000 + 1
    return draw_id + 1


def infer_start_draw(
    lottery: str, latest_id: str, latest_day: date, freeze_day: date
) -> tuple[str, str]:
    """First regular draw on a Taipei calendar day after the freeze day.

    The draw database must hold every regular draw day before the freeze day,
    otherwise the count of unsynced draws is unknown and this refuses.
    """
    if latest_day > freeze_day:
        raise FinalTestError(f"{lottery}: latest stored draw is after the freeze day")
    missing = _draw_days(lottery, latest_day, freeze_day - timedelta(days=1))
    if missing:
        raise FinalTestError(
            f"{lottery}: draw database lacks {len(missing)} regular draw day(s) before the "
            "freeze day; sync draws with tools/msa_sync_draws.py first"
        )
    number, day = int(latest_id), latest_day
    if freeze_day.weekday() in DRAW_WEEKDAYS[lottery] and latest_day < freeze_day:
        number, day = _next_id(number, day, freeze_day), freeze_day
    start_day = _draw_days(lottery, freeze_day, freeze_day + timedelta(days=7))[0]
    start = _next_id(number, day, start_day)
    explanation = (
        f"latest stored {latest_id} ({latest_day.isoformat()}); freeze day "
        f"{freeze_day.isoformat()} (Asia/Taipei); first regular draw day after it "
        f"{start_day.isoformat()} -> {start}"
    )
    return str(start), explanation


def contiguous_forward_ids(start: str, ids: Sequence[str]) -> tuple[list[str], int]:
    """IDs that continue the start without a gap, and how many gaps stop the run."""
    expected = int(start)
    taken: list[str] = []
    for draw_id in ids:
        number = int(draw_id)
        rollover = (number // 1_000_000 > expected // 1_000_000) and number % 1_000_000 == 1
        if number != expected and not (taken and rollover):
            return taken, 1
        taken.append(draw_id)
        expected = number + 1
    return taken, 0


def reject_pre_start(lottery: str, start: str, draw_id: str) -> None:
    """Refuse a draw before the start or inside the reserved windows."""
    assert_no_reserved_draws(lottery, [draw_id], entry_point=ENTRY_POINT)
    if int(draw_id) < int(start):
        raise FinalTestError(f"{lottery}: draw before the registered start is not readable")


def _check_start_is_forward(lottery: str, start: str) -> None:
    if not start.isascii() or not start.isdecimal():
        raise FinalTestError(f"{lottery}: start draw must be a decimal draw ID")
    assert_no_reserved_draws(lottery, [start], entry_point=ENTRY_POINT)
    bound = draw_upper_bound(lottery, mode=DrawReadMode.EXPERIMENT)
    if bound is None or int(start) <= bound:
        raise FinalTestError(f"{lottery}: start draw is not after the selection end")


# ------------------------------------------------------------------------- DB reads


@dataclass(frozen=True, slots=True)
class DrawRow:
    draw_id: str
    draw_date: date
    mains: tuple[int, ...]
    special: int | None


def _connect(database: Path) -> Any:
    import sqlite3

    resolved = database.expanduser().resolve(strict=True)
    connection = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)
    connection.execute("PRAGMA query_only=ON")
    return connection


def _decode(rows: Iterable[tuple[Any, ...]]) -> list[DrawRow]:
    decoded: list[DrawRow] = []
    for number, draw_date, mains_json, specials_json in rows:
        specials = cast(list[int], json.loads(specials_json))
        decoded.append(
            DrawRow(
                str(number),
                date.fromisoformat(str(draw_date)),
                tuple(cast(list[int], json.loads(mains_json))),
                specials[0] if specials else None,
            )
        )
    return decoded


def read_selection_history(database: Path, lottery: str) -> list[DrawRow]:
    """Every draw at or before the selection end, refused past it by the guard."""
    bound = draw_upper_bound(lottery, mode=DrawReadMode.EXPERIMENT)
    connection = _connect(database)
    try:
        rows = connection.execute(
            "SELECT draw_number, draw_date, main_numbers_json, special_numbers_json "
            "FROM draws WHERE lottery_type = ? AND CAST(draw_number AS INTEGER) <= ? "
            "ORDER BY draw_date, CAST(draw_number AS INTEGER)",
            (lottery, bound),
        ).fetchall()
    finally:
        connection.close()
    draws = _decode(cast(list[tuple[Any, ...]], rows))
    guard_draw_read(
        lottery, [d.draw_id for d in draws], entry_point=ENTRY_POINT, mode=DrawReadMode.EXPERIMENT
    )
    return draws


def read_latest_identity(database: Path, lottery: str) -> tuple[str, date]:
    """Latest stored draw ID and date only; outcomes are never selected."""
    connection = _connect(database)
    try:
        row = connection.execute(
            "SELECT draw_number, draw_date FROM draws WHERE lottery_type = ? "
            "ORDER BY CAST(draw_number AS INTEGER) DESC LIMIT 1",
            (lottery,),
        ).fetchone()
    finally:
        connection.close()
    if row is None:
        raise FinalTestError(f"{lottery}: draw database holds no draws")
    draw_id, draw_date = str(row[0]), date.fromisoformat(str(row[1]))
    if reserved_draw_window(lottery, draw_id) is not None:
        raise FinalTestError(
            f"{lottery}: draw database ends inside the reserved windows; sync draws first"
        )
    return draw_id, draw_date


def read_forward_draws(database: Path, lottery: str, start: str) -> list[DrawRow]:
    """Up to 100 draws at or after the start; earlier IDs are never selected."""
    _check_start_is_forward(lottery, start)
    connection = _connect(database)
    try:
        rows = connection.execute(
            "SELECT draw_number, draw_date, main_numbers_json, special_numbers_json "
            "FROM draws WHERE lottery_type = ? AND CAST(draw_number AS INTEGER) >= ? "
            "ORDER BY CAST(draw_number AS INTEGER) LIMIT ?",
            (lottery, int(start), PERIODS),
        ).fetchall()
    finally:
        connection.close()
    draws = _decode(cast(list[tuple[Any, ...]], rows))
    assert_no_reserved_draws(lottery, [d.draw_id for d in draws], entry_point=ENTRY_POINT)
    for draw in draws:
        reject_pre_start(lottery, start, draw.draw_id)
    return draws


# ------------------------------------------------------------------------ selection


def _row_problem(row: Mapping[str, Any], selection_end: str, full_size: int) -> str | None:
    strategy = str(row.get("strategy_id", ""))
    if not strategy.endswith(LAYOUT_SUFFIX):
        return "not a structural layout strategy"
    if any(marker in strategy for marker in EXCLUDED_STRATEGY_MARKERS):
        return "evolution_engine excluded by Owner decision 2026-12-15"
    if row.get("ticket_count") != TICKET_COUNT:
        return "ticket count is not 10"
    if type(row.get("rank")) is not int or row.get("ranking_exclusion_reason") is not None:
        return "not visible in the official ranking"
    if row.get("registered") is not True or row.get("merged_into") is not None:
        return "not registered in replay_strategy_inventory"
    if row.get("scope_status") != "MANIFEST":
        return "not a run-manifest row"
    if any(
        row.get(key, 0) != 0
        for key in ("missing", "unknown", "failed_count", "not_eligible_count")
    ):
        return "selection replay incomplete"
    targets = cast(list[str], row.get("target_ids") or [])
    if not targets or any(int(t) > int(selection_end) for t in targets):
        return "selection replay reads past selection_end"
    if targets[-1] != selection_end or len(targets) != full_size:
        return "does not cover the complete selection window"
    for key in ("structural_gain", "rate", "successes", "evaluated"):
        if not isinstance(row.get(key), (int, float)) or isinstance(row.get(key), bool):
            return f"no numeric {key}"
    return None


def select_candidate(
    rows: Sequence[Mapping[str, Any]],
    selection_end: str,
    runtime: Mapping[str, tuple[str, str]],
) -> JsonObject:
    """Apply the P5 rule to one lottery's FULL ranking rows.

    ``runtime`` maps a strategy ID to (version, behavior) in the pinned repo.
    """
    full_size = max(
        (
            len(cast(list[str], row.get("target_ids") or []))
            for row in rows
            if type(row.get("rank")) is int and row.get("scope_status") == "MANIFEST"
        ),
        default=0,
    )
    eligible: list[Mapping[str, Any]] = []
    excluded: list[JsonObject] = []
    for row in rows:
        strategy = str(row.get("strategy_id", ""))
        if not strategy.endswith(LAYOUT_SUFFIX) or row.get("ticket_count") != TICKET_COUNT:
            continue
        problem = _row_problem(row, selection_end, full_size)
        pinned = runtime.get(strategy)
        if problem is None and (pinned is None or pinned[0] != row.get("strategy_version")):
            problem = "version not reproducible at the pinned commit"
        if problem is None and pinned is not None and pinned[1] != "DETERMINISTIC":
            problem = "not deterministic and no seed contract in this tool"
        if problem is None:
            eligible.append(row)
        else:
            excluded.append(
                {"strategy_id": strategy, "run_id": row.get("run_id"), "reason": problem}
            )
    eligible.sort(
        key=lambda r: (
            -Fraction(str(r["structural_gain"])),
            -Fraction(int(r["successes"]), int(r["evaluated"])),
            str(r["strategy_id"]),
            str(r.get("strategy_version")),
            str(r.get("run_id")),
        )
    )
    order = [
        {"strategy_id": r["strategy_id"], "run_id": r.get("run_id"),
         "structural_gain": r["structural_gain"], "rate": r["rate"]}
        for r in eligible
    ]
    return {
        "selected": dict(eligible[0]) if eligible else None,
        "eligible_order": order,
        "excluded": excluded,
        "full_window_target_count": full_size,
    }


# ------------------------------------------------------------------------- freezing


@dataclass(frozen=True, slots=True)
class FrozenTickets:
    tickets: Tickets
    specials: tuple[int, ...]
    history_count: int
    history_last_id: str
    synthetic_target_id: str


def freeze_tickets(
    lottery: str, binding: Any, history: Sequence[DrawRow], selection_end: str
) -> FrozenTickets:
    """Run the strategy once on selection-window history; no later draw is passed."""
    from lottolab.application.historical_replay_adapters import (
        BigLottoReplayAdapter,
        Daily539ReplayAdapter,
        PowerLottoReplayAdapter,
    )
    from lottolab.domain.draws import LotteryType
    from lottolab.domain.historical_replay import ReplayDraw

    kind = LotteryType(lottery)
    usable = [d for d in history if int(d.draw_id) <= int(selection_end)]
    if len(usable) != len(history):
        raise FinalTestError(f"{lottery}: history extends past selection_end")
    replay_history = tuple(
        ReplayDraw(kind, d.draw_id, d.draw_date, d.mains, d.special) for d in usable
    )
    strategy = binding.strategy
    if len(replay_history) < strategy.min_history:
        raise FinalTestError(f"{lottery}: history shorter than the strategy minimum")
    mains, special = _PLACEHOLDER_OUTCOME[lottery]
    target_id = str(int(selection_end) + 1)
    target = ReplayDraw(
        kind, target_id, usable[-1].draw_date + timedelta(days=1), mains, special
    )
    adapter: Any
    if kind is LotteryType.DAILY_539:
        adapter = Daily539ReplayAdapter((binding,))
    elif kind is LotteryType.POWER_LOTTO:
        adapter = PowerLottoReplayAdapter((binding,))
    else:
        adapter = BigLottoReplayAdapter((binding,))
    generated = adapter.generate(strategy, replay_history, target)
    tickets = tuple(tuple(int(n) for n in ticket.main_numbers) for ticket in generated)
    specials = tuple(
        int(t.special_number) for t in generated if lottery == "POWER_LOTTO"
        and t.special_number is not None
    )
    if len(tickets) != TICKET_COUNT or (lottery == "POWER_LOTTO" and len(specials) != len(tickets)):
        raise FinalTestError(f"{lottery}: strategy did not produce 10 complete tickets")
    return FrozenTickets(tickets, specials, len(usable), usable[-1].draw_id, target_id)


def portfolio_probability(lottery: str, tickets: Tickets, specials: Sequence[int]) -> Fraction:
    from lottolab.application.replay_official_ranking import (
        exact_daily_539_portfolio_probability,
        exact_portfolio_probability,
        exact_power_lotto_portfolio_probability,
    )

    if lottery == "DAILY_539":
        return exact_daily_539_portfolio_probability(tickets)
    if lottery == "POWER_LOTTO":
        return exact_power_lotto_portfolio_probability(
            tuple((t, z) for t, z in zip(tickets, specials, strict=True))
        )
    return exact_portfolio_probability(tickets, rule_o=False)


def random_baseline(lottery: str) -> Fraction:
    from lottolab.application.replay_official_ranking import iid_period_probability

    value = iid_period_probability(lottery, TICKET_COUNT)
    if value is None:
        raise FinalTestError(f"{lottery}: no random baseline")
    return value


def _source_files(binding: Any) -> list[str]:
    import inspect

    paths: set[str] = {ENTRY_POINT}
    implementation = binding.implementation
    for obj in (implementation, getattr(implementation, "_parent", None)):
        if obj is None:
            continue
        cls: type[object] = type(cast(object, obj))
        source = inspect.getsourcefile(cls)
        if source is not None and Path(source).resolve().is_relative_to(ROOT):
            paths.add(Path(source).resolve().relative_to(ROOT).as_posix())
    paths.update(str(p) for p in getattr(implementation, "source_paths", ()) or ())
    return sorted(paths)


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=ROOT, check=True, capture_output=True, text=True
    ).stdout.strip()


def pinned_program(binding: Any) -> JsonObject:
    """Commit and file hashes of the ticket program; refuse a dirty or unmerged tree."""
    files = _source_files(binding)
    commit = _git("rev-parse", "HEAD")
    if _git("status", "--porcelain", "--", *files):
        raise FinalTestError("ticket program files differ from the commit")
    try:
        _git("merge-base", "--is-ancestor", commit, "origin/main")
    except subprocess.CalledProcessError as exc:
        raise FinalTestError("program commit is not an ancestor of origin/main") from exc
    return {
        "program_commit": commit,
        "program_files_sha256": {
            path: hashlib.sha256((ROOT / path).read_bytes()).hexdigest() for path in files
        },
    }


# -------------------------------------------------------------------------- prepare


def _runtime_bindings(lottery: str) -> dict[str, Any]:
    from lottolab.application.native_replay_inventory import native_strategy_inventory
    from lottolab.domain.draws import LotteryType

    bindings, _ = native_strategy_inventory(LotteryType(lottery))
    return {b.strategy.strategy_id: b for b in bindings}


def _selection_end(lottery: str) -> str:
    bound = draw_upper_bound(lottery, mode=DrawReadMode.EXPERIMENT)
    if bound is None:
        raise FinalTestError(f"{lottery}: no selection end")
    return str(bound)


def load_strict_snapshot(path: Path) -> dict[str, list[JsonObject]]:
    """FULL rankings of a ``msa_ranking_acceptance.py snapshot --strict`` output."""
    snapshot = cast(JsonObject, json.loads(path.read_text(encoding="utf-8")))
    provenance = cast(JsonObject, snapshot.get("provenance") or {})
    if provenance.get("mode") != "experiment":
        raise FinalTestError("snapshot must be a strict experiment-mode snapshot")
    rankings = cast(dict[str, list[JsonObject]], snapshot["rankings"])
    result: dict[str, list[JsonObject]] = {}
    for lottery in LOTTERIES:
        rows = rankings.get(f"{lottery}/FULL")
        if rows is None:
            raise FinalTestError(f"snapshot lacks {lottery}/FULL")
        observed = cast(dict[str, Any], provenance.get("max_observed_draw_ids") or {})
        latest = observed.get(f"{lottery}/FULL")
        if latest is not None and int(str(latest)) > int(_selection_end(lottery)):
            raise FinalTestError(f"{lottery}: snapshot reads past selection_end")
        result[lottery] = rows
    return result


def prepare(
    template: Mapping[str, Any],
    rankings: Mapping[str, Sequence[Mapping[str, Any]]],
    draw_db: Path,
    freeze_time: datetime,
    *,
    bindings_for: Callable[[str], Mapping[str, Any]] = _runtime_bindings,
    program_for: Callable[[Any], JsonObject] = pinned_program,
    probability_for: Callable[[str, Tickets, Sequence[int]], Fraction] = portfolio_probability,
    snapshot_sha256: str | None = None,
) -> JsonObject:
    """Fill the candidate fields of the method-frozen registration."""
    verify_registration(template)
    document = cast(JsonObject, json.loads(json.dumps(template, ensure_ascii=False)))
    freeze_local = freeze_time.astimezone(TAIPEI)
    candidates: JsonObject = {}
    for lottery in LOTTERIES:
        selection_end = _selection_end(lottery)
        bindings = bindings_for(lottery)
        runtime = {
            sid: (b.strategy.strategy_version, b.strategy.behavior.value)
            for sid, b in bindings.items()
        }
        decision = select_candidate(rankings[lottery], selection_end, runtime)
        row = cast(JsonObject | None, decision["selected"])
        if row is None:
            candidates[lottery] = {
                "status": "NO_ELIGIBLE_CANDIDATE",
                "selection": {k: v for k, v in decision.items() if k != "selected"},
            }
            continue
        binding = bindings[str(row["strategy_id"])]
        history = read_selection_history(draw_db, lottery)
        frozen = freeze_tickets(lottery, binding, history, selection_end)
        p0 = probability_for(lottery, frozen.tickets, frozen.specials)
        baseline = random_baseline(lottery)
        latest_id, latest_day = read_latest_identity(draw_db, lottery)
        start, how = infer_start_draw(lottery, latest_id, latest_day, freeze_local.date())
        candidates[lottery] = {
            "status": "FROZEN",
            "strategy_id": row["strategy_id"],
            "strategy_version": row["strategy_version"],
            "strategy_fingerprint": binding.strategy.fingerprint,
            "ticket_count": TICKET_COUNT,
            "selection_evidence": {
                key: row.get(key)
                for key in (
                    "run_id", "dataset_identity", "execution_version", "rank", "successes",
                    "evaluated", "missing", "rate", "baseline", "exact_expectation",
                    "structural_gain", "predictive_gain",
                )
            }
            | {
                "max_target_draw_id": cast(list[str], row["target_ids"])[-1],
                "target_count": len(cast(list[str], row["target_ids"])),
                "predictive_gain_note": "記錄用，不作判定",  # noqa: RUF001
            },
            "selection": {k: v for k, v in decision.items() if k != "selected"},
            "ticket_program": program_for(binding),
            "freeze": {
                "history_through_draw_id": frozen.history_last_id,
                "history_draw_count": frozen.history_count,
                "synthetic_target_draw_id": frozen.synthetic_target_id,
                "rule": "same 10 tickets for every forward draw",
            },
            "frozen_tickets": {
                "tickets": [list(t) for t in frozen.tickets],
                "specials": list(frozen.specials),
                "sha256": tickets_sha256(frozen.tickets, frozen.specials),
            },
            "exact_success_probability": {
                "fraction": f"{p0.numerator}/{p0.denominator}", "float": float(p0)
            },
            "random_baseline": float(baseline),
            "structural_gain_frozen": float(p0 - baseline),
            "power": power_plan(p0),
            "start_draw_id": start,
            "start_draw_inference": how,
            "start_draw_confirmed_by_owner": False,
            "periods": PERIODS,
        }
    document["candidates"] = candidates
    document["status"] = "CANDIDATES_FROZEN_AWAITING_OWNER_CONFIRMATION"
    document["frozen_at"] = freeze_local.isoformat(timespec="seconds")
    document["inputs"] = {
        "ranking_snapshot_sha256": snapshot_sha256,
        "method_registration_content_sha256": template["content_sha256"],
    }
    return seal(document)


# ---------------------------------------------------------------------------- score


def score_candidate(
    lottery: str, candidate: Mapping[str, Any], draws: Sequence[DrawRow]
) -> JsonObject:
    from lottolab.application.replay_official_ranking import score_period

    start = str(candidate["start_draw_id"])
    frozen = cast(Mapping[str, Any], candidate["frozen_tickets"])
    tickets: Tickets = tuple(tuple(int(n) for n in t) for t in frozen["tickets"])
    specials = tuple(int(z) for z in frozen["specials"])
    p0 = Fraction(str(cast(Mapping[str, Any], candidate["exact_success_probability"])["fraction"]))
    for draw in draws:
        reject_pre_start(lottery, start, draw.draw_id)
    taken, gaps = contiguous_forward_ids(start, [d.draw_id for d in draws])
    by_id = {d.draw_id: d for d in draws}
    successes = evaluated = unscorable = 0
    for draw_id in taken[:PERIODS]:
        draw = by_id[draw_id]
        won = score_period(
            lottery, tickets, draw.mains, draw.special,
            specials if lottery == "POWER_LOTTO" else None,
        )
        if won is None:
            unscorable += 1
            continue
        evaluated += 1
        successes += int(won)
    result: JsonObject = {
        "strategy_id": candidate["strategy_id"],
        "start_draw_id": start,
        "cumulative_draws": evaluated,
        "successes": successes,
        "exact_expectation": float(p0),
        "expected_successes": float(p0 * evaluated),
        "observed_rate": successes / evaluated if evaluated else None,
        "predictive_gain": successes / evaluated - float(p0) if evaluated else None,
        "gap_stops": gaps,
        "unscorable": unscorable,
    }
    if evaluated < PERIODS:
        result["conclusion"] = NOT_YET
        result["p_value"] = None
        return result
    p_value = tail_probabilities([p0] * PERIODS)[successes]
    result["p_value"] = float(p_value)
    result["conclusion"] = "通過（p < 0.005）" if p_value < ALPHA else "未通過"  # noqa: RUF001
    return result


def score(
    document: Mapping[str, Any],
    draw_db: Path,
    *,
    reader: Callable[[Path, str, str], Sequence[DrawRow]] = read_forward_draws,
) -> JsonObject:
    verify_registration(document)
    report: JsonObject = {
        "registration_content_sha256": document["content_sha256"],
        "owner_status": document["owner_status"],
        "candidates": {},
    }
    for lottery in LOTTERIES:
        candidate = cast(Mapping[str, Any], document["candidates"][lottery])
        if candidate.get("status") != "FROZEN":
            report["candidates"][lottery] = {
                "status": candidate.get("status"), "conclusion": "候選尚未凍結，不計分"  # noqa: RUF001
            }
            continue
        draws = reader(draw_db, lottery, str(candidate["start_draw_id"]))
        report["candidates"][lottery] = score_candidate(lottery, candidate, draws)
    report["secondary_hypotheses"] = document["method"]["secondary_hypotheses"]
    return report


# ------------------------------------------------------------------------------ CLI


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    commands = parser.add_subparsers(dest="command", required=True)
    prep = commands.add_parser("prepare", help="select and freeze candidates (read-only)")
    prep.add_argument("--snapshot", type=Path, required=True)
    prep.add_argument("--draw-db", type=Path, required=True)
    prep.add_argument("--out", type=Path, required=True)
    prep.add_argument("--registration", type=Path, default=REGISTRATION)
    check = commands.add_parser("verify", help="verify registration hashes")
    check.add_argument("--registration", type=Path, default=REGISTRATION)
    scoring = commands.add_parser("score", help="read-only forward score")
    scoring.add_argument("--draw-db", type=Path, required=True)
    scoring.add_argument("--registration", type=Path, default=REGISTRATION)
    args = parser.parse_args(argv)
    try:
        if args.command == "verify":
            document = load_registration(args.registration)
            print(f"OK content_sha256={document['content_sha256']} status={document['status']}")
            return 0
        if args.command == "prepare":
            out = cast(Path, args.out).expanduser().resolve()
            if out.is_relative_to((ROOT / "docs").resolve()) or out.exists():
                raise FinalTestError("write the filled registration to a new scratch path")
            draw_db = cast(Path, args.draw_db)
            before = _sha256_file(draw_db)
            filled = prepare(
                load_registration(args.registration),
                load_strict_snapshot(args.snapshot),
                draw_db,
                datetime.now(UTC),
                snapshot_sha256=_sha256_file(args.snapshot),
            )
            if _sha256_file(draw_db) != before:
                raise FinalTestError("draw database changed during the read-only run")
            out.write_text(json.dumps(filled, ensure_ascii=False, indent=2) + "\n", "utf-8")
            print(f"wrote {out} content_sha256={filled['content_sha256']}")
            return 0
        draw_db = cast(Path, args.draw_db)
        before = _sha256_file(draw_db)
        result = score(load_registration(args.registration), draw_db)
        if _sha256_file(draw_db) != before:
            raise FinalTestError("draw database changed during the read-only run")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (FinalTestError, OSError, ValueError, KeyError) as exc:
        print(f"FWT1 refused: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
