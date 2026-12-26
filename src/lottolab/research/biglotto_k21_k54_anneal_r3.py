"""Run and verify the Big Lotto K16-K54 exact annealing search (R3).

K16-K20 were added by BGX1; the engine and its defaults are unchanged for
K21-K54. ``--exchange PERMILLE`` mixes in degree-preserving exchanges of one
number between two tickets (off by default).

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
from functools import cache
from pathlib import Path
from threading import Lock
from typing import Any, cast

from lottolab.application.biglotto_layout_catalog import OFFICIAL_ANY_PRIZE, exact_win_probability

TOTAL = 85_900_584
OFFICIAL_TOTAL = 601_304_088
C_SOURCE = Path(__file__).with_suffix(".c")
_BUILD_LOCK = Lock()


@cache
def _build_worker() -> tempfile.TemporaryDirectory[str]:
    """Keep one private build alive across all seeds in this process."""
    build = tempfile.TemporaryDirectory(prefix="bgs2-")
    executable = Path(build.name) / "big_k21_k54"
    subprocess.run(
        ["cc", "-O3", "-mcpu=native", str(C_SOURCE), "-lm", "-o", str(executable)],
        check=True,
        capture_output=True,
        text=True,
    )
    return build


def _parse_tickets(text: str, count: int) -> list[list[int]]:
    numbers = [int(number) for number in text.split()]
    tickets = [numbers[i : i + 6] for i in range(0, len(numbers), 6)]
    if len(numbers) != 6 * count or any(
        len(set(ticket)) != 6 or min(ticket) < 1 or max(ticket) > 49 for ticket in tickets
    ):
        raise ValueError("invalid ticket data from search worker")
    return tickets


FIRST_TICKET_COUNT = 16
LAST_TICKET_COUNT = 54


def capture_search(command: list[str], count: int, checkpoint: Path | None) -> str:
    if checkpoint is not None:
        command = [*command, "--progress"]
    result = ""
    with subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    ) as worker:
        assert worker.stdout is not None
        try:
            for line in worker.stdout:
                if line.startswith("best ") and checkpoint is not None:
                    _, elapsed, data = line.split(maxsplit=2)
                    tickets = _parse_tickets(data, count)
                    # Persist a complete snapshot before replacing the last good one.
                    payload = {"cpu_seconds": float(elapsed), "tickets": tickets}
                    with tempfile.NamedTemporaryFile(
                        mode="w", dir=checkpoint.parent, delete=False, encoding="utf-8"
                    ) as output:
                        json.dump(payload, output, separators=(",", ":"))
                        output.write("\n")
                    Path(output.name).replace(checkpoint)
                elif line.startswith("K="):
                    result = line.strip()
                else:
                    raise ValueError(f"unexpected output from search worker: {line[:200]!r}")
        except BaseException:
            worker.terminate()
            raise
        if worker.wait():
            raise subprocess.CalledProcessError(worker.returncode, command)
    if not result:
        raise ValueError("search worker did not report a result")
    return result


def _run_c(
    tickets: tuple[tuple[int, ...], ...],
    seconds: float,
    seed: int,
    checkpoint: Path | None = None,
    exchange_permille: int = 0,
) -> dict[str, Any]:
    if not FIRST_TICKET_COUNT <= len(tickets) <= LAST_TICKET_COUNT:
        raise ValueError(f"ticket count must be {FIRST_TICKET_COUNT}..{LAST_TICKET_COUNT}")
    if not 0 <= exchange_permille <= 1000:
        raise ValueError("exchange_permille must be 0..1000")
    if any(
        len(ticket) != 6 or len(set(ticket)) != 6 or min(ticket) < 1 or max(ticket) > 49
        for ticket in tickets
    ):
        raise ValueError("each ticket must contain six distinct numbers in 1..49")
    with _BUILD_LOCK:
        executable = Path(_build_worker().name) / "big_k21_k54"
    command = [str(executable), str(len(tickets)), str(seconds), str(seed), "0", "25", "2"]
    command.extend(str(number) for ticket in tickets for number in ticket)
    if exchange_permille:
        command.extend(["--exchange", str(exchange_permille)])
    line = capture_search(command, len(tickets), checkpoint)
    prefix, ticket_text = line.split(" tickets=", 1)
    fields: dict[str, Any] = {}
    for item in prefix.split():
        if "=" in item:
            key, value = item.split("=", 1)
            fields[key] = value
    fields["tickets"] = _parse_tickets(ticket_text, len(tickets))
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
    parser.add_argument("--exchange", type=int, default=0, help="exchange moves per 1000")
    args = parser.parse_args()
    if args.check is not None:
        return check_certificate(args.check)
    if not args.run or args.tickets is None:
        parser.error("use --check CERTIFICATE or --run --tickets JSON")
    raw_tickets = json.loads(args.tickets.read_text(encoding="utf-8"))
    if isinstance(raw_tickets, dict):
        raw_tickets = cast(dict[str, Any], raw_tickets)["tickets"]
    tickets = tuple(tuple(ticket) for ticket in raw_tickets)
    result = _run_c(tickets, args.seconds, args.seed, args.checkpoint, args.exchange)
    print(json.dumps(result, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
