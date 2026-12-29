#!/usr/bin/env python3
"""Compare period-bound ticket projections without promoting product output to source truth."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from lottolab.application.holdout.promotion import selection_upper_bound
from lottolab.domain.draws import LotteryType

SUMMARY_PATTERN = re.compile(r"可見 (\d+) 列 \| 隱藏 (\d+) 列 \| 判斷不出 (\d+) 列")
POWER_BALLS = 6
POWER_MAXIMUM = 38
MAX_ROWS = 5000
Reader = Callable[[Path, str, str, str], str]


class TicketReferenceError(ValueError):
    """A fail-closed input or bounded-reader validation error."""


@dataclass(frozen=True, slots=True)
class TicketRow:
    draw_id: str
    tickets: tuple[tuple[int, ...], ...]


@dataclass(frozen=True, slots=True)
class Projection:
    rows: tuple[TicketRow, ...]
    digest: str
    locator: str


@dataclass(frozen=True, slots=True)
class Provenance:
    donor_commit: str = ""
    donor_source_sha256: str = ""
    invocation_sha256: str = ""
    parameters_sha256: str = ""
    seed: str = ""
    output_sha256: str = ""


def _parse_ticket_list(value: object) -> tuple[tuple[int, ...], ...]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise TicketReferenceError("ticket field is not valid JSON") from exc
    if not isinstance(value, list) or not value:
        raise TicketReferenceError("ticket field must be a non-empty list")
    tickets: list[tuple[int, ...]] = []
    for ticket in cast(list[object], value):
        if not isinstance(ticket, list):
            raise TicketReferenceError("each ticket must contain exactly six first-area numbers")
        values = cast(list[object], ticket)
        if len(values) != POWER_BALLS:
            raise TicketReferenceError("each ticket must contain exactly six first-area numbers")
        if any(isinstance(n, bool) or not isinstance(n, int) for n in values):
            raise TicketReferenceError("ticket number must be an integer")
        numbers = cast(list[int], values)
        if any(n < 1 or n > POWER_MAXIMUM for n in numbers):
            raise TicketReferenceError("first-area number is outside 1..38")
        if len(set(numbers)) != POWER_BALLS:
            raise TicketReferenceError("ticket contains repeated first-area numbers")
        tickets.append(tuple(numbers))
    return tuple(tickets)


def normalise_rows(
    raw_rows: Sequence[object],
    *,
    cutoff: int,
    draw_field: str = "target",
    ticket_field: str = "tickets",
) -> tuple[TicketRow, ...]:
    parsed: list[TicketRow] = []
    seen: set[str] = set()
    for raw in raw_rows:
        if not isinstance(raw, Mapping):
            raise TicketReferenceError("bounded reader returned a non-object row")
        row = cast(Mapping[str, object], raw)
        draw = row.get(draw_field)
        draw_id = str(draw).strip()
        if not re.fullmatch(r"\d+", draw_id):
            raise TicketReferenceError("period is not an integer draw id")
        if int(draw_id) > cutoff:
            raise TicketReferenceError("period exceeds the fixed selection cutoff")
        if draw_id in seen:
            raise TicketReferenceError(f"duplicate period {draw_id}")
        seen.add(draw_id)
        parsed.append(TicketRow(draw_id, _parse_ticket_list(row.get(ticket_field))))
    if not parsed:
        raise TicketReferenceError("no period rows were returned")
    return tuple(sorted(parsed, key=lambda row: int(row.draw_id)))


def _projection_digest(rows: Sequence[TicketRow]) -> str:
    serialisable = [[row.draw_id, [list(ticket) for ticket in row.tickets]] for row in rows]
    round_tripped = json.loads(json.dumps(serialisable, ensure_ascii=False))
    payload = json.dumps(round_tripped, ensure_ascii=False, separators=(",", ":")).encode()
    return hashlib.sha256(payload).hexdigest()


def _main_checkout_root(worktree_root: Path) -> Path:
    completed = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=worktree_root,
        capture_output=True,
        check=False,
        text=True,
        timeout=5,
    )
    if completed.returncode:
        raise TicketReferenceError("cannot locate the main checkout Git common directory")
    common = Path(completed.stdout.strip()).resolve(strict=True)
    main_root = common.parent
    if not (main_root / "tools" / "msa_bounded_read.py").is_file():
        raise TicketReferenceError("main checkout bounded reader is unavailable")
    return main_root


def parse_bounded_output(
    output: str,
    *,
    cutoff: int,
    locator: str,
    draw_field: str = "target",
    ticket_field: str = "tickets",
) -> Projection:
    rows: list[object] = []
    summary: tuple[int, int, int] | None = None
    for line in output.splitlines():
        match = SUMMARY_PATTERN.search(line)
        if match:
            if summary is not None:
                raise TicketReferenceError("bounded reader returned duplicate summaries")
            visible_count, hidden_count, unknown_count = (
                int(value) for value in match.groups()
            )
            summary = (visible_count, hidden_count, unknown_count)
            continue
        if not line.strip():
            continue
        if line.startswith("欄位名稱:"):
            raise TicketReferenceError("bounded reader could not identify the required fields")
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError as exc:
            raise TicketReferenceError(
                "bounded reader output contained an unexpected line"
            ) from exc
    if summary is None:
        raise TicketReferenceError("bounded reader summary is missing")
    visible, hidden, unknown = summary
    if hidden or unknown or visible != len(rows):
        raise TicketReferenceError(
            "cutoff check failed "
            f"visible={visible} hidden={hidden} unknown={unknown} rows={len(rows)}"
        )
    normalised = normalise_rows(
        rows, cutoff=cutoff, draw_field=draw_field, ticket_field=ticket_field
    )
    return Projection(normalised, _projection_digest(normalised), locator)


def run_bounded_reader(
    path: Path,
    *,
    lottery: LotteryType,
    draw_field: str,
    ticket_field: str = "tickets",
    project_root: Path,
    reader: Reader | None = None,
) -> Projection:
    resolved = path.resolve(strict=True)
    main_root = _main_checkout_root(project_root)
    task_root = (main_root / ".task-data" / "_scratch").resolve(strict=True)
    if not resolved.is_relative_to(task_root):
        raise TicketReferenceError("research inputs must be under project .task-data/_scratch")
    cutoff = selection_upper_bound(lottery)
    if reader is None:
        helper = main_root / "tools" / "msa_bounded_read.py"
        command = [
            sys.executable,
            "-B",
            str(helper),
            str(resolved),
            "--lottery",
            lottery.value,
            "--draw-field",
            draw_field,
            "--columns",
            f"{draw_field},{ticket_field}",
            "--limit",
            str(MAX_ROWS),
        ]
        env = os.environ.copy()
        env["PYTHONPATH"] = os.pathsep.join(
            (str(main_root / "src"), str(main_root), env.get("PYTHONPATH", ""))
        ).rstrip(os.pathsep)
        completed = subprocess.run(
            command,
            cwd=main_root,
            env=env,
            capture_output=True,
            check=False,
            text=True,
            timeout=60,
        )
        if completed.returncode != 0:
            raise TicketReferenceError(
                "official bounded reader failed: "
                + (
                    completed.stderr.strip()
                    or completed.stdout.strip()
                    or str(completed.returncode)
                )
            )
        output = completed.stdout
    else:
        output = reader(resolved, lottery.value, draw_field, ticket_field)
    return parse_bounded_output(
        output,
        cutoff=cutoff,
        locator=str(resolved),
        draw_field=draw_field,
        ticket_field=ticket_field,
    )


EMPTY_PROVENANCE = Provenance()


def compare_projections(
    left: Projection,
    right: Projection,
    *,
    left_role: str,
    right_role: str,
    provenance: Provenance = EMPTY_PROVENANCE,
) -> dict[str, object]:
    left_rows = {row.draw_id: row.tickets for row in left.rows}
    right_rows = {row.draw_id: row.tickets for row in right.rows}
    common = sorted(left_rows.keys() & right_rows.keys(), key=int)
    left_only = sorted(left_rows.keys() - right_rows.keys(), key=int)
    right_only = sorted(right_rows.keys() - left_rows.keys(), key=int)
    same = [draw for draw in common if left_rows[draw] == right_rows[draw]]
    different = [draw for draw in common if left_rows[draw] != right_rows[draw]]
    required = {
        "donor_commit": provenance.donor_commit,
        "donor_source_sha256": provenance.donor_source_sha256,
        "invocation_sha256": provenance.invocation_sha256,
        "parameters_sha256": provenance.parameters_sha256,
        "seed": provenance.seed,
        "output_sha256": provenance.output_sha256,
    }
    missing = [key for key, value in required.items() if not value]
    candidate_match = bool(common) and not different and not left_only and not right_only
    left_counts: dict[int, int] = {}
    right_counts: dict[int, int] = {}
    for tickets in left_rows.values():
        left_counts[len(tickets)] = left_counts.get(len(tickets), 0) + 1
    for tickets in right_rows.values():
        right_counts[len(tickets)] = right_counts.get(len(tickets), 0) + 1
    return {
        "lottery": LotteryType.POWER_LOTTO.value,
        "selection_cutoff": selection_upper_bound(LotteryType.POWER_LOTTO),
        "target": selection_upper_bound(LotteryType.POWER_LOTTO),
        "comparison_scope": "ordered first-area tickets only; special-area parity is not assessed",
        "left": {
            "locator": left.locator,
            "role": left_role,
            "rows": len(left.rows),
            "projection_sha256": left.digest,
        },
        "right": {
            "locator": right.locator,
            "role": right_role,
            "rows": len(right.rows),
            "projection_sha256": right.digest,
        },
        "common_periods": len(common),
        "left_only_periods": left_only,
        "right_only_periods": right_only,
        "same_first_area_ordered_tickets": len(same),
        "different_first_area_ordered_tickets": len(different),
        "different_period_ids": different,
        "different_periods": [{"target": draw} for draw in different],
        "left_ticket_count_distribution": {
            str(count): periods for count, periods in sorted(left_counts.items())
        },
        "right_ticket_count_distribution": {
            str(count): periods for count, periods in sorted(right_counts.items())
        },
        "candidate_projection": "EXACT_MATCH" if candidate_match else "DIFFERENT_OR_INCOMPLETE",
        "original_frozen_source": "UNRESOLVED",
        "missing_provenance": missing,
        "provenance_completeness": (
            "INCOMPLETE" if missing else "FIELDS_PRESENT_BUT_NOT_AUTHENTICATED"
        ),
        "provenance_rule": (
            "Candidate or product projection equality does not prove the frozen donor "
            "invocation or its original output."
        ),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--left", type=Path, required=True)
    parser.add_argument("--left-column", required=True, help="usually tickets, source, or product")
    parser.add_argument(
        "--left-role",
        choices=("source_candidate", "product_output", "stage_candidate"),
        required=True,
    )
    parser.add_argument("--right", type=Path, required=True)
    parser.add_argument("--right-column", required=True)
    parser.add_argument(
        "--right-role",
        choices=("source_candidate", "product_output", "stage_candidate"),
        required=True,
    )
    parser.add_argument("--lottery", choices=(LotteryType.POWER_LOTTO.value,), required=True)
    parser.add_argument("--draw-field", default="target")
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parents[1]
    lottery = LotteryType(args.lottery)
    def load(path: Path, column: str) -> Projection:
        projection = run_bounded_reader(
            path,
            lottery=lottery,
            draw_field=args.draw_field,
            ticket_field=column,
            project_root=root,
        )
        return projection

    left = load(args.left, args.left_column)
    right = load(args.right, args.right_column)
    report = compare_projections(
        left, right, left_role=args.left_role, right_role=args.right_role
    )
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, subprocess.SubprocessError, TicketReferenceError, ValueError) as exc:
        print(f"msa_ticket_reference_check error: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
