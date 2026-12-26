#!/usr/bin/env python3
# pyright: reportPrivateUsage=false
"""Read-only one-screen summary of replay cohort chaining (before/after check).

Mac usage (from the main checkout, after ``tools/msa_update_main.py``)::

    .venv/bin/python tools/msa_chain_summary.py --snapshot-out /tmp/before.json
    # Owner runs the msa_merge chain preview/execute here.
    .venv/bin/python tools/msa_chain_summary.py --compare /tmp/before.json

Guarantees:
* The database is opened with SQLite ``mode=ro`` plus ``PRAGMA query_only``;
  this tool never writes the formal database. The only file it can write is
  the explicit ``--snapshot-out`` JSON.
* It reads only cohort identity columns (lottery/strategy/version/execution),
  ``execution_status`` counts, and lineage decision types. It never reads a
  target draw id, payload, ticket, or winning number, so it cannot touch the
  sealed holdout or any score.
* "Rank-eligible" means the cohort lineage resolves (``RESOLVED``): the
  official ranking reads only the effective execution of resolved cohorts and
  withholds every ambiguous cohort. This tool therefore verifies group counts
  and ranking membership (entered/dropped), not score order.
* Output is capped at 60 lines regardless of cohort count.
* ``--list-ambiguous PATH`` writes one TSV row per withheld (non-RESOLVED)
  cohort: identity, lineage reason, the verdict of the official bounded
  single-version activation planner (the same plan that
  ``msa_merge.py --activate-single-version-cohorts`` previews), and the
  registry entry. It records no decision and writes no evidence file; the
  planner's boundary filter runs inside SQLite, so no manifest that reaches
  past a selection end is returned to Python.

Ambiguous-cohort list (read-only, Mac)::

    .venv/bin/python tools/msa_chain_summary.py --list-ambiguous /tmp/ambiguous.tsv
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import cast

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lottolab.infrastructure.persistence import replay_backfill_lineage as lineage
from lottolab.infrastructure.persistence.replay_backfill_lineage import (
    resolve_execution_lineage_groups,
)

SNAPSHOT_SCHEMA = "msa-chain-summary/1"
DEFAULT_LOTTERIES = ("DAILY_539", "POWER_LOTTO")
ALL_LOTTERIES = ("BIG_LOTTO", "DAILY_539", "POWER_LOTTO")
MAX_LINES = 60
AMBIGUOUS_TSV_COLUMNS = (
    "lottery_type",
    "strategy_id",
    "strategy_version",
    "execution_version_count",
    "execution_versions",
    "lineage_reason",
    "activation_plan",
    "registry",
    "next_step",
)
NOT_REGISTERED = "NOT_REGISTERED"
# Reserved replacement prefix written by the terminal-evidence chain mode
# (#784). Read it from the lineage module when available so a rename there
# cannot silently desync this counter.
RETIRED_PREFIX = str(getattr(lineage, "RETIRED_EXECUTION_PREFIX", "retired-before-terminal:"))


@dataclass(frozen=True)
class LotterySummary:
    lottery_type: str
    cohorts: int
    multi_version: int
    resolved: int
    ambiguous: int
    ambiguous_reasons: tuple[tuple[str, int], ...]
    activate_edges: int
    retired_edges: int
    effective_cells_complete: int
    effective_cells_total: int
    eligible: tuple[str, ...]  # "strategy|version|effective_execution", sorted

    def to_dict(self) -> dict[str, object]:
        return {
            "lottery_type": self.lottery_type,
            "cohorts": self.cohorts,
            "multi_version": self.multi_version,
            "resolved": self.resolved,
            "ambiguous": self.ambiguous,
            "ambiguous_reasons": [list(pair) for pair in self.ambiguous_reasons],
            "activate_edges": self.activate_edges,
            "retired_edges": self.retired_edges,
            "effective_cells_complete": self.effective_cells_complete,
            "effective_cells_total": self.effective_cells_total,
            "eligible": list(self.eligible),
        }

    @classmethod
    def from_dict(cls, raw: object) -> LotterySummary:
        if not isinstance(raw, dict):
            raise ValueError("snapshot lottery entry must be an object")
        data = cast(dict[str, object], raw)

        def _int(name: str) -> int:
            value = data.get(name)
            if type(value) is not int or value < 0:
                raise ValueError(f"snapshot field {name} must be a non-negative integer")
            return value

        lottery = data.get("lottery_type")
        reasons_raw = data.get("ambiguous_reasons")
        eligible_raw = data.get("eligible")
        if not isinstance(lottery, str) or not lottery:
            raise ValueError("snapshot lottery_type must be a non-empty string")
        if not isinstance(reasons_raw, list) or not isinstance(eligible_raw, list):
            raise ValueError("snapshot reasons/eligible must be lists")
        reasons: list[tuple[str, int]] = []
        for pair in cast(list[object], reasons_raw):
            if (
                not isinstance(pair, list)
                or len(cast(list[object], pair)) != 2
                or not isinstance(cast(list[object], pair)[0], str)
                or type(cast(list[object], pair)[1]) is not int
            ):
                raise ValueError("snapshot ambiguous_reasons must be [reason, count] pairs")
            items = cast(list[object], pair)
            reasons.append((cast(str, items[0]), cast(int, items[1])))
        eligible = cast(list[object], eligible_raw)
        if not all(isinstance(item, str) for item in eligible):
            raise ValueError("snapshot eligible must be strings")
        return cls(
            lottery_type=lottery,
            cohorts=_int("cohorts"),
            multi_version=_int("multi_version"),
            resolved=_int("resolved"),
            ambiguous=_int("ambiguous"),
            ambiguous_reasons=tuple(reasons),
            activate_edges=_int("activate_edges"),
            retired_edges=_int("retired_edges"),
            effective_cells_complete=_int("effective_cells_complete"),
            effective_cells_total=_int("effective_cells_total"),
            eligible=tuple(sorted(cast(list[str], eligible))),
        )


@dataclass(frozen=True)
class Snapshot:
    lotteries: tuple[LotterySummary, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "schema": SNAPSHOT_SCHEMA,
            "lotteries": [item.to_dict() for item in self.lotteries],
        }

    @classmethod
    def from_dict(cls, raw: object) -> Snapshot:
        if not isinstance(raw, dict):
            raise ValueError("snapshot must be a JSON object")
        data = cast(dict[str, object], raw)
        if data.get("schema") != SNAPSHOT_SCHEMA:
            raise ValueError(f"snapshot schema must be {SNAPSHOT_SCHEMA}")
        entries = data.get("lotteries")
        if not isinstance(entries, list) or not entries:
            raise ValueError("snapshot lotteries must be a non-empty list")
        return cls(tuple(LotterySummary.from_dict(item) for item in cast(list[object], entries)))

    def by_lottery(self) -> dict[str, LotterySummary]:
        return {item.lottery_type: item for item in self.lotteries}


def open_read_only(database: Path) -> sqlite3.Connection:
    """Open an existing database so SQLite itself refuses every write."""
    resolved = database.expanduser().resolve(strict=True)
    connection = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)
    connection.execute("PRAGMA query_only=ON")
    return connection


def collect(connection: sqlite3.Connection, lotteries: tuple[str, ...]) -> Snapshot:
    """Summarise cohort counts and rank eligibility; reads no draw/score data."""
    wanted = set(lotteries)
    resolutions = [
        item
        for item in resolve_execution_lineage_groups(connection)
        if item.cohort_key[0] in wanted
    ]
    # Effective-execution cell counts only; identity/status columns, no draws.
    effective = {
        item.cohort_key: item.effective_execution_version
        for item in resolutions
        if item.lineage_status == "RESOLVED" and item.effective_execution_version
    }
    cells: Counter[tuple[str, str, str]] = Counter()
    complete: Counter[tuple[str, str, str]] = Counter()
    for lottery, strategy, version, execution, status, count in connection.execute(
        "SELECT lottery_type,strategy_id,strategy_version,execution_version,"
        "execution_status,COUNT(*) FROM replay_backfill_cells "
        "GROUP BY 1,2,3,4,5"
    ):
        key = (str(lottery), str(strategy), str(version))
        if effective.get(key) != str(execution):
            continue
        cells[key] += int(count)
        if str(status) == "COMPLETE":
            complete[key] += int(count)
    edges: Counter[tuple[str, str]] = Counter()
    for lottery, kind, replacement in connection.execute(
        "SELECT lottery_type,decision_type,replacement_execution_version "
        "FROM replay_backfill_execution_lineage"
    ):
        if str(kind) == "ACTIVATE":
            edges[(str(lottery), "activate")] += 1
        elif isinstance(replacement, str) and replacement.startswith(RETIRED_PREFIX):
            edges[(str(lottery), "retired")] += 1

    summaries: list[LotterySummary] = []
    for lottery in lotteries:
        mine = [item for item in resolutions if item.cohort_key[0] == lottery]
        resolved = [item for item in mine if item.lineage_status == "RESOLVED"]
        reasons = Counter(item.reason for item in mine if item.lineage_status != "RESOLVED")
        summaries.append(
            LotterySummary(
                lottery_type=lottery,
                cohorts=len(mine),
                multi_version=sum(1 for item in mine if len(item.observed_execution_versions) > 1),
                resolved=len(resolved),
                ambiguous=len(mine) - len(resolved),
                ambiguous_reasons=tuple(sorted(reasons.items(), key=lambda p: (-p[1], p[0]))),
                activate_edges=edges[(lottery, "activate")],
                retired_edges=edges[(lottery, "retired")],
                effective_cells_complete=sum(complete[item.cohort_key] for item in resolved),
                effective_cells_total=sum(cells[item.cohort_key] for item in resolved),
                eligible=tuple(
                    sorted(
                        f"{item.cohort_key[1]}|{item.cohort_key[2]}|"
                        f"{item.effective_execution_version}"
                        for item in resolved
                    )
                ),
            )
        )
    return Snapshot(tuple(summaries))


@dataclass(frozen=True)
class AmbiguousCohort:
    """One withheld cohort; identity and verdict text only, never draws or scores."""

    lottery_type: str
    strategy_id: str
    strategy_version: str
    execution_versions: tuple[str, ...]
    lineage_reason: str
    activation_plan: str
    registry: str
    next_step: str

    def tsv_row(self) -> str:
        values = (
            self.lottery_type,
            self.strategy_id,
            self.strategy_version,
            str(len(self.execution_versions)),
            ",".join(self.execution_versions),
            self.lineage_reason,
            self.activation_plan,
            self.registry,
            self.next_step,
        )
        return "\t".join(value.replace("\t", " ").replace("\n", " ") for value in values)


def next_step_for(lineage_reason: str, activation_plan: str, registry: str) -> str:
    """Advisory routing text for a withheld cohort; it never changes any verdict."""
    if lineage_reason != "NO_EXPLICIT_LINEAGE":
        if lineage_reason == "OBSERVED_EXECUTION_OUTSIDE_EXPLICIT_CHAIN":
            return "PREVIEW_EXTEND_EXISTING_CHAINS"
        return "INSPECT_EXISTING_LINEAGE_DECISIONS"
    if activation_plan == "ACTIVATE":
        return "PREVIEW_ACTIVATE_SINGLE_VERSION"
    if activation_plan == "MULTI_VERSION":
        return "PREVIEW_CHAIN_MULTI_VERSION_TERMINAL_EVIDENCE"
    if activation_plan == "SKIPPED:NO_MATCHING_RUN_MANIFEST":
        if registry.startswith("EXECUTABLE"):
            return "NEEDS_IN_WINDOW_REPLAY"
        return "NOT_REPLAYABLE_KEEP_WITHHELD"
    return "INSPECT_ACTIVATION_SKIP"


def load_registry_labels() -> dict[tuple[str, str, str], str]:
    """Map registry identities to ``CAPABILITY/SOURCE_KIND``; reads packaged metadata only."""
    from lottolab.application.replay_strategy_inventory import load_replay_strategy_inventory

    labels: dict[tuple[str, str, str], str] = {}
    for item in load_replay_strategy_inventory().items:
        lottery = str(getattr(item.lottery_type, "value", item.lottery_type))
        capability = str(getattr(item.execution_capability, "value", item.execution_capability))
        key = (lottery, item.strategy_id, item.strategy_version or "")
        label = f"{capability}/{item.source_kind}"
        previous = labels.get(key)
        # Several sources may register one identity; an executable binding wins.
        if previous is None or (
            not previous.startswith("EXECUTABLE") and label.startswith("EXECUTABLE")
        ):
            labels[key] = label
    return labels


def _registry_label(
    registry: dict[tuple[str, str, str], str] | None, key: tuple[str, str, str]
) -> str:
    if registry is None:
        return "NOT_LOADED"
    label = registry.get(key)
    if label is not None:
        return label
    if any(other[:2] == key[:2] for other in registry):
        return f"{NOT_REGISTERED}:OTHER_VERSION"
    return NOT_REGISTERED


def list_ambiguous(
    connection: sqlite3.Connection,
    lotteries: tuple[str, ...],
    registry: dict[tuple[str, str, str], str] | None = None,
) -> tuple[AmbiguousCohort, ...]:
    """List every non-RESOLVED cohort with the bounded activation plan's verdict.

    The activation planner is called exactly as the ``msa_merge`` preview calls
    it (experiment-mode selection bounds), so its verdicts match that preview.
    The evidence directory it is given is only used to build path strings;
    nothing is materialised.
    """
    from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound

    repository = str(Path(__file__).resolve().parents[1])
    if repository not in sys.path:
        sys.path.insert(0, repository)
    from tools.msa_merge_lineage_decisions import plan_single_version_activations

    wanted = set(lotteries)
    withheld = [
        item
        for item in resolve_execution_lineage_groups(connection)
        if item.cohort_key[0] in wanted and item.lineage_status != "RESOLVED"
    ]
    bounds = {
        lottery: cast(int, draw_upper_bound(lottery, DrawReadMode.EXPERIMENT))
        for lottery in lotteries
    }
    plan = plan_single_version_activations(
        connection,
        Path("lineage-evidence-not-written"),
        selection_bounds=bounds,
    )
    verdicts: dict[tuple[str, str, str], str] = {}
    for candidate in plan.candidates:
        verdicts[candidate.cohort_key] = "ACTIVATE"
    for multi in plan.multi_version_cohorts:
        verdicts[multi.cohort_key] = "MULTI_VERSION"
    for skipped in plan.skipped:
        verdicts[skipped.cohort_key] = f"SKIPPED:{skipped.reason}"
    rows: list[AmbiguousCohort] = []
    for item in withheld:
        key = item.cohort_key
        verdict = verdicts.get(key, "NOT_PLANNED")
        label = _registry_label(registry, key)
        rows.append(
            AmbiguousCohort(
                lottery_type=key[0],
                strategy_id=key[1],
                strategy_version=key[2],
                execution_versions=item.observed_execution_versions,
                lineage_reason=item.reason,
                activation_plan=verdict,
                registry=label,
                next_step=next_step_for(item.reason, verdict, label),
            )
        )
    return tuple(rows)


def render_ambiguous(rows: tuple[AmbiguousCohort, ...], path: Path) -> str:
    """At most 60 lines: counts per lottery/reason/plan/registry and per next step."""
    lines = [
        "MSA withheld-cohort list (read-only; no draw/score/holdout read)",
        f"TSV: {path} ({len(rows)} rows)",
        "",
        "lottery | lineage reason | activation plan | registry capability : cohorts",
    ]
    groups = Counter(
        (
            row.lottery_type,
            row.lineage_reason,
            row.activation_plan,
            row.registry.split("/", 1)[0],
        )
        for row in rows
    )
    steps = Counter((row.lottery_type, row.next_step) for row in rows)
    body = [
        f"  {lottery} | {reason} | {plan} | {registry} : {count}"
        for (lottery, reason, plan, registry), count in sorted(groups.items())
    ]
    step_lines = ["", "next step : cohorts"] + [
        f"  {lottery} {step} : {count}" for (lottery, step), count in sorted(steps.items())
    ]
    room = MAX_LINES - len(lines) - len(step_lines)
    if len(body) > room:
        body = [*body[: max(0, room - 1)], f"  ... {len(body) - room + 1} more groups in TSV"]
    output = [*lines, *body, *step_lines]
    if len(output) > MAX_LINES:
        output = [*output[: MAX_LINES - 1], f"... truncated to {MAX_LINES} lines"]
    return "\n".join(output)


def _signed(value: int) -> str:
    return f"{value:+d}"


def render(snapshot: Snapshot, compare: Snapshot | None = None, max_lines: int = MAX_LINES) -> str:
    """Render at most ``max_lines`` lines (hard-capped at 60)."""
    cap = max(10, min(max_lines, MAX_LINES))
    lines = [
        "MSA chain summary (read-only; no draw/score/holdout read)",
        "rank-eligible = RESOLVED cohort (official ranking reads only its "
        "effective execution)",
        "",
        f"{'lottery':<12} {'cohorts':>7} {'multi':>5} {'resolved':>8} "
        f"{'ambig':>5} {'retired':>7} {'eff.cells':>13}",
    ]
    for item in snapshot.lotteries:
        lines.append(
            f"{item.lottery_type:<12} {item.cohorts:>7} {item.multi_version:>5} "
            f"{item.resolved:>8} {item.ambiguous:>5} {item.retired_edges:>7} "
            f"{item.effective_cells_complete:>6}/{item.effective_cells_total:<6}"
        )
        if item.ambiguous_reasons:
            reasons = ", ".join(f"{name}={count}" for name, count in item.ambiguous_reasons[:3])
            lines.append(f"  ambiguous reasons: {reasons}")
    if compare is not None:
        before = compare.by_lottery()
        lines += ["", "change vs snapshot (after - before):"]
        entered_all: list[str] = []
        dropped_all: list[str] = []
        for item in snapshot.lotteries:
            old = before.get(item.lottery_type)
            if old is None:
                lines.append(f"  {item.lottery_type}: no baseline in snapshot")
                continue
            entered = sorted(set(item.eligible) - set(old.eligible))
            dropped = sorted(set(old.eligible) - set(item.eligible))
            entered_all += [f"{item.lottery_type} {name}" for name in entered]
            dropped_all += [f"{item.lottery_type} {name}" for name in dropped]
            lines.append(
                f"  {item.lottery_type}: cohorts {_signed(item.cohorts - old.cohorts)} "
                f"resolved {_signed(item.resolved - old.resolved)} "
                f"ambiguous {_signed(item.ambiguous - old.ambiguous)} "
                f"retired {_signed(item.retired_edges - old.retired_edges)} "
                f"entered-ranking {len(entered)} dropped {len(dropped)}"
            )
        # Budget: 2 section headers + verdict are mandatory; the rest is
        # split between entered/dropped names (each may add one "more" line).
        room = max(0, cap - len(lines) - 3)
        entered_room = min(len(entered_all), room // 2 if dropped_all else room)
        dropped_room = min(len(dropped_all), room - entered_room)
        entered_room = min(len(entered_all), room - dropped_room)
        for label, names, budget in (
            ("entered", entered_all, entered_room),
            ("dropped", dropped_all, dropped_room),
        ):
            shown = names[:budget]
            if len(names) > len(shown) and shown:
                shown = shown[:-1]  # the "more" line takes the last slot
            lines.append(f"  {label} ({len(names)}):")
            lines += [f"    {name}" for name in shown]
            if len(names) > len(shown) and budget:
                lines.append(f"    ... and {len(names) - len(shown)} more (see snapshot JSON)")
        net = sum(item.resolved for item in snapshot.lotteries) - sum(
            item.resolved for item in compare.lotteries
        )
        lines.append(f"verdict: rank-eligible cohorts {_signed(net)}; ambiguous "
                     f"{sum(item.ambiguous for item in snapshot.lotteries)} remain withheld")
    if len(lines) > cap:
        lines = [*lines[: cap - 1], f"... truncated to {cap} lines"]
    return "\n".join(lines)


def _default_database() -> Path:
    # Same registry resolution msa_merge uses; imported lazily so importing
    # this module (tests, --help) never touches the registry or FastAPI app.
    from lottolab.interfaces.cli.replay_backfill import _registered_backfill_database

    return _registered_backfill_database()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--db", type=Path, help="replay DB (default: registered formal DB, ro)")
    parser.add_argument(
        "--lottery", action="append", choices=ALL_LOTTERIES,
        help="repeatable; default DAILY_539 and POWER_LOTTO",
    )
    parser.add_argument("--snapshot-out", type=Path, help="write snapshot JSON (only write)")
    parser.add_argument("--compare", type=Path, help="earlier snapshot JSON to diff against")
    parser.add_argument("--max-lines", type=int, default=MAX_LINES, help="output cap, max 60")
    parser.add_argument(
        "--list-ambiguous",
        type=Path,
        metavar="TSV",
        help=(
            "write one TSV row per withheld cohort (default: all three lotteries) "
            "and print grouped counts; records nothing"
        ),
    )
    args = parser.parse_args(argv)
    if args.list_ambiguous is not None:
        if args.snapshot_out is not None or args.compare is not None:
            parser.error("--list-ambiguous cannot be combined with --snapshot-out/--compare")
        listed = tuple(dict.fromkeys(args.lottery or ALL_LOTTERIES))
        registry = load_registry_labels()
        connection = open_read_only(args.db if args.db is not None else _default_database())
        try:
            rows = list_ambiguous(connection, listed, registry)
        finally:
            connection.close()
        args.list_ambiguous.write_text(
            "\n".join(["\t".join(AMBIGUOUS_TSV_COLUMNS), *(row.tsv_row() for row in rows)])
            + "\n",
            encoding="utf-8",
        )
        print(render_ambiguous(rows, args.list_ambiguous))
        return 0
    lotteries = tuple(dict.fromkeys(args.lottery or DEFAULT_LOTTERIES))
    compare = None
    if args.compare is not None:
        compare = Snapshot.from_dict(json.loads(args.compare.read_text(encoding="utf-8")))
    connection = open_read_only(args.db if args.db is not None else _default_database())
    try:
        snapshot = collect(connection, lotteries)
    finally:
        connection.close()
    if args.snapshot_out is not None:
        args.snapshot_out.write_text(
            json.dumps(snapshot.to_dict(), ensure_ascii=False, indent=1) + "\n",
            encoding="utf-8",
        )
    print(render(snapshot, compare, args.max_lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
