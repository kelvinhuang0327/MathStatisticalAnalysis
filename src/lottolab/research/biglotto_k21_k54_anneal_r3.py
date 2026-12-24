"""Run and verify the Big Lotto K21-K54 exact annealing search (R3).

This research tool reads only explicit ticket JSON supplied on the command
line. It never opens draw data or a database. The C engine anneals on a seeded
uniform sample of 2**22 seven-number outcomes and exactly scores the final
portfolio over C(49, 7).
"""
from __future__ import annotations

import argparse
import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from lottolab.application.biglotto_layout_catalog import OFFICIAL_ANY_PRIZE, exact_win_probability

TOTAL = 85_900_584
OFFICIAL_TOTAL = 601_304_088
C_SOURCE = Path(__file__).with_suffix(".c")


def _run_c(
    tickets: tuple[tuple[int, ...], ...],
    seconds: float,
    seed: int,
    checkpoint: Path | None = None,
) -> dict[str, Any]:
    if not 21 <= len(tickets) <= 54:
        raise ValueError("ticket count must be 21..54")
    if any(
        len(ticket) != 6 or len(set(ticket)) != 6 or min(ticket) < 1 or max(ticket) > 49
        for ticket in tickets
    ):
        raise ValueError("each ticket must contain six distinct numbers in 1..49")
    with tempfile.TemporaryDirectory(prefix="bgs2-") as temporary:
        executable = Path(temporary) / "big_k21_k54"
        subprocess.run(
            ["cc", "-O3", "-mcpu=native", str(C_SOURCE), "-lm", "-o", str(executable)],
            check=True,
            capture_output=True,
            text=True,
        )
        command = [str(executable), str(len(tickets)), str(seconds), str(seed), "0", "25", "2"]
        command.extend(str(number) for ticket in tickets for number in ticket)
        environment = None
        if checkpoint is not None:
            import os

            environment = os.environ.copy()
            environment["BGS2_CHECKPOINT"] = str(checkpoint)
        completed = subprocess.run(
            command, check=True, capture_output=True, text=True, env=environment
        )
    line = completed.stdout.strip()
    prefix, ticket_text = line.split(" tickets=", 1)
    fields: dict[str, Any] = {}
    for item in prefix.split():
        if "=" in item:
            key, value = item.split("=", 1)
            fields[key] = value
    values = ticket_text.split()
    fields["tickets"] = [
        list(map(int, values[index : index + 6])) for index in range(0, len(values), 6)
    ]
    fields["cpu_seconds"] = float(fields.pop("cpu"))
    fields["seed"] = int(fields["seed"])
    fields["old_losing"] = int(fields["old_losing"])
    fields["new_losing"] = int(fields["new_losing"])
    return fields


def check_certificate(path: Path) -> int:
    payload = json.loads(path.read_text(encoding="utf-8"))
    checked = 0
    for raw in payload["layouts"].values():
        tickets = tuple(tuple(ticket) for ticket in raw["tickets"])
        probability = exact_win_probability(tickets, OFFICIAL_ANY_PRIZE)
        seven_set_losing = TOTAL - int(probability * TOTAL)
        if seven_set_losing != int(raw["seven_set_losing_outcomes"]):
            raise SystemExit(f"Python exact mismatch for K={len(tickets)}: {probability}")
        result = _run_c(tickets, 0, int(raw["seeds"][0]))
        if result["new_losing"] != seven_set_losing:
            raise SystemExit(f"C exact mismatch for K={len(tickets)}: {result['new_losing']}")
        if int(probability * OFFICIAL_TOTAL) != int(raw["winning_outcomes"]):
            raise SystemExit(f"official outcome count mismatch for K={len(tickets)}")
        checked += 1
    print(f"checked={checked} layouts; Python and C exact losing counts agree")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", action="store_true")
    parser.add_argument("--check", type=Path)
    parser.add_argument("--tickets", type=Path)
    parser.add_argument("--seconds", type=float, default=300)
    parser.add_argument("--seed", type=int, default=20261224)
    parser.add_argument("--checkpoint", type=Path)
    args = parser.parse_args()
    if args.check is not None:
        return check_certificate(args.check)
    if not args.run or args.tickets is None:
        parser.error("use --check CERTIFICATE or --run --tickets JSON")
    raw_tickets = json.loads(args.tickets.read_text(encoding="utf-8"))
    tickets = tuple(tuple(ticket) for ticket in raw_tickets)
    result = _run_c(tickets, args.seconds, args.seed, args.checkpoint)
    print(json.dumps(result, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
