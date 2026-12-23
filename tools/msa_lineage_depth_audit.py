#!/usr/bin/env python3
# pyright: reportPrivateUsage=false
"""List strategy versions whose counted execution is shorter than another stored one.

Two lists, both per (lottery, strategy, strategy version):

* ``effective_shorter``: the version at the end of the explicit lineage chain
  evaluates fewer selection draws than some other stored execution version.
* ``undecided_shorter``: the cohort has no lineage decision yet, and the
  terminal-evidence planner would pick a version that evaluates fewer selection
  draws than some other one.

A draw is evaluated when its cell is ``COMPLETE`` and its number is inside the
experiment selection. The database is opened with SQLite ``mode=ro`` and
``PRAGMA query_only=ON``. Cell payloads, tickets, draw results, winning numbers
and hits are not read.

    python tools/msa_lineage_depth_audit.py REPLAY_DB --json OUTPUT.json

Without ``--json`` the JSON goes to stdout and the summary to stderr.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import cast

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from lottolab.application.holdout.promotion import (  # noqa: E402
    DrawReadMode,
    draw_upper_bound,
)
from lottolab.infrastructure.persistence.replay_backfill_lineage import (  # noqa: E402
    ExecutionCohortKey,
    RawExecutionDecisionRow,
    _resolve_execution_group,
    retired_execution_marker,
    verify_execution_lineage_schema,
)
from tools.msa_merge_lineage_extend import _evaluated_draws  # noqa: E402
from tools.msa_merge_lineage_terminal import plan_terminal_evidence_chains  # noqa: E402

SCHEMA = "msa-lineage-depth-audit/1"


def audit_lineage_depth(connection: sqlite3.Connection) -> dict[str, object]:
    """Both lists from one read snapshot."""
    connection.execute("BEGIN")
    try:
        return _audit_in_snapshot(connection)
    finally:
        connection.execute("ROLLBACK")


def _audit_in_snapshot(connection: sqlite3.Connection) -> dict[str, object]:
    verify_execution_lineage_schema(connection)
    versions_by_cohort: dict[ExecutionCohortKey, set[str]] = {}
    for lottery, strategy, version, execution in connection.execute(
        "SELECT DISTINCT lottery_type,strategy_id,strategy_version,execution_version "
        "FROM replay_backfill_cells"
    ):
        key = cast(ExecutionCohortKey, (lottery, strategy, version))
        versions_by_cohort.setdefault(key, set()).add(cast(str, execution))
    decisions: dict[ExecutionCohortKey, list[RawExecutionDecisionRow]] = {}
    for row in connection.execute(
        "SELECT decision_type,execution_version,replacement_execution_version,decision_actor,"
        "decision_basis,source_locator,source_sha256,lottery_type,strategy_id,strategy_version "
        "FROM replay_backfill_execution_lineage"
    ):
        key = cast(ExecutionCohortKey, tuple(row[7:10]))
        decisions.setdefault(key, []).append(cast(RawExecutionDecisionRow, tuple(row[:7])))

    multi = {key: found for key, found in versions_by_cohort.items() if len(found) > 1}
    bounds: dict[str, int] = {}
    for lottery in sorted({key[0] for key in multi}):
        bound = draw_upper_bound(lottery, DrawReadMode.EXPERIMENT)
        if bound is None:
            raise ValueError(f"no selection end is configured for {lottery}")
        bounds[lottery] = bound

    effective_shorter: list[dict[str, object]] = []
    undecided: dict[ExecutionCohortKey, dict[str, set[str]]] = {}
    unresolved_chains: list[dict[str, object]] = []
    for key, versions in sorted(multi.items()):
        rows = decisions.get(key, [])
        effective: str | None = None
        if rows:
            chain = _resolve_execution_group(key, set(), rows)
            effective = chain.effective_execution_version
            if chain.lineage_status != "RESOLVED" or effective is None:
                unresolved_chains.append({**_identity(key), "reason": chain.reason})
                continue
        draws = {
            version: _evaluated_draws(connection, key, version, bounds[key[0]])
            for version in {*versions, *([effective] if effective else [])}
        }
        if effective is None:
            if len({len(found) for found in draws.values()}) > 1:
                undecided[key] = draws
            continue
        entry = _shorter_entry(key, effective, draws)
        if entry is None:
            continue
        observed = _resolve_execution_group(key, versions, rows)
        retired = {
            str(row[1])
            for row in rows
            if row[0] == "SUPERSEDE" and row[2] == retired_execution_marker(str(row[1]))
        }
        for longer in cast(list[dict[str, object]], entry["longer_versions"]):
            longer["retired"] = longer["execution_version"] in retired
        entry["ranking_withheld_reason"] = (
            None if observed.lineage_status == "RESOLVED" else observed.reason
        )
        effective_shorter.append(entry)

    undecided_shorter: list[dict[str, object]] = []
    if undecided:
        # Planning writes nothing; the directory only names where evidence would go.
        plan = plan_terminal_evidence_chains(connection, Path("unused-evidence-directory"))
        for candidate in plan.candidates:
            draws = undecided.get(candidate.cohort_key)
            if draws is None or not candidate.activate_terminal:
                continue
            entry = _shorter_entry(
                candidate.cohort_key, candidate.effective_execution_version, draws
            )
            if entry is not None:
                undecided_shorter.append(entry)

    return {
        "schema": SCHEMA,
        "selection_end": bounds,
        "multi_version_cohorts": len(multi),
        "effective_shorter": effective_shorter,
        "undecided_shorter": undecided_shorter,
        "unresolved_chains": unresolved_chains,
    }


def _identity(key: ExecutionCohortKey) -> dict[str, object]:
    return {"lottery_type": key[0], "strategy_id": key[1], "strategy_version": key[2]}


def _shorter_entry(
    key: ExecutionCohortKey, chosen: str, draws: dict[str, set[str]]
) -> dict[str, object] | None:
    """Describe ``chosen`` when another version evaluates more draws than it does."""
    mine = draws.get(chosen, set())
    longer = sorted(
        (version for version, found in draws.items() if len(found) > len(mine)),
        key=lambda version: (-len(draws[version]), version),
    )
    if not longer:
        return None
    return {
        **_identity(key),
        "execution_version": chosen,
        "periods": len(mine),
        "longest_periods": len(draws[longer[0]]),
        "longer_versions": [
            {
                "execution_version": version,
                "periods": len(draws[version]),
                # Draws this version evaluates and the chosen one does not.
                "missing_from_chosen": len(draws[version] - mine),
            }
            for version in longer
        ],
    }


def summary_lines(report: dict[str, object]) -> list[str]:
    lines = [f"multi-version cohorts: {report['multi_version_cohorts']}"]
    for name in ("effective_shorter", "undecided_shorter", "unresolved_chains"):
        entries = cast(list[dict[str, object]], report[name])
        by_lottery = Counter(str(entry["lottery_type"]) for entry in entries)
        detail = ", ".join(f"{lottery}={count}" for lottery, count in sorted(by_lottery.items()))
        lines.append(f"{name}: {len(entries)}" + (f" ({detail})" if detail else ""))
    return lines


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("database", type=Path, help="replay database, normally a read-only clone")
    parser.add_argument("--json", type=Path, help="write the JSON report to this new file")
    args = parser.parse_args(argv)
    try:
        database = args.database.resolve(strict=True)
        connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
        try:
            connection.execute("PRAGMA query_only=ON")
            report = {"database": str(database), **audit_lineage_depth(connection)}
        finally:
            connection.close()
        encoded = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        if args.json is None:
            sys.stdout.write(encoded)
        else:
            with args.json.open("x", encoding="utf-8") as stream:
                stream.write(encoded)
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"REJECTED: {exc}", file=sys.stderr)
        return 2
    print("\n".join(summary_lines(report)), file=sys.stderr if args.json is None else sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
