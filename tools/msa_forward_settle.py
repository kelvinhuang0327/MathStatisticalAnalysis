#!/usr/bin/env python
"""Read-only settlement of forward forecasts.

Default mode settles one archived live forecast version from ``--research-db``.

``--records LOG.jsonl`` settles the weekly purchase list's pre-draw records
(``msa_weekly_purchase_plan.py --format record --write``) against ``--draw-db``,
a read-only draw database copy. It prints one ``SCORED`` JSON line per record whose
draw is in the copy (``--output`` writes them to a .jsonl file instead, replacing
it); records still waiting for their draw are counted on stderr. Records made at or
after 20:00 Taipei time on their draw date are refused.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import cast

if not __package__:
    _ROOT = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(_ROOT), str(_ROOT / "src")]
    import msa_forward_structural_log
else:
    from . import msa_forward_structural_log

from lottolab.application.live_forecast_settlement import (
    ForecastSettlementError,
    ForecastVersionKey,
    LiveForecastSettlement,
    SettlementStatus,
    settle_live_forecast_version,
)
from lottolab.application.weekly_plan_settlement import (
    SCHEDULE_PROJECTED,
    DrawnNumbers,
    SettlementInputError,
    mark_projected_number_mismatch,
    read_pre_draw_record,
    settle_record,
)
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw
from lottolab.domain.research_live_forecast import NATIVE_STREAM
from lottolab.infrastructure.persistence.draw_schema import LocalDataError
from lottolab.infrastructure.persistence.research_repository import SQLiteResearchRepository

type DrawLoader = Callable[[Path, LotteryType], tuple[ReplayDraw, ...]]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--research-db", type=Path, help="research DB (version mode)")
    parser.add_argument("--draw-db", required=True, type=Path)
    parser.add_argument("--target-draw", help="target draw number (version mode)")
    parser.add_argument("--version", type=int, help="forecast version (version mode)")
    parser.add_argument(
        "--records",
        type=Path,
        help="weekly purchase list pre-draw records (.jsonl) to settle instead",
    )
    parser.add_argument("--lottery-type", default=LotteryType.BIG_LOTTO.value)
    parser.add_argument("--forecast-stream-id", default=NATIVE_STREAM)
    parser.add_argument("--json", action="store_true", help="write the full result as JSON")
    parser.add_argument("--output", type=Path, help="optional output file; default is stdout")
    return parser


def _render_text(result: LiveForecastSettlement) -> str:
    lines = [
        f"status: {result.status.value}",
        "version: "
        f"{result.key.lottery_type}/{result.key.target_draw_number}/"
        f"{result.key.forecast_stream_id}/v{result.key.version}",
        f"run_id: {result.run_id}",
        f"provenance_envelope_sha256: {result.provenance_envelope_sha256}",
        f"forecast_snapshot_sha256: {result.forecast_snapshot_sha256}",
        f"ticket_count: {result.ticket_count}",
        f"repeated_ticket_count: {result.repeated_ticket_count}",
    ]
    if result.status is SettlementStatus.OUTCOME_UNAVAILABLE:
        lines.append("outcome: unavailable")
    else:
        probability = result.exact_portfolio_probability
        lines.extend(
            (
                f"draw_date: {result.draw_date}",
                f"any_prize: {result.any_prize}",
                f"exact_portfolio_probability: {probability.numerator}/{probability.denominator}"
                if probability is not None
                else "exact_portfolio_probability: unavailable",
            )
        )
    lines.append(f"settlement_sha256: {result.settlement_sha256}")
    return "\n".join(lines) + "\n"


def _read_records(path: Path) -> list[object]:
    documents: list[object] = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            documents.append(json.loads(line))
        except json.JSONDecodeError as error:
            raise SettlementInputError(f"invalid JSON at {path}:{line_number}") from error
    return documents


def settle_records(
    records: Path, draw_db: Path, loader: DrawLoader
) -> tuple[list[dict[str, object]], int]:
    """Settled records for every pre-draw record whose draw is in the copy, and the rest."""
    pending = [
        read_pre_draw_record(document, f"{records}:{index}")
        for index, document in enumerate(_read_records(records), start=1)
    ]
    draws: dict[LotteryType, tuple[ReplayDraw, ...]] = {}
    settled: list[dict[str, object]] = []
    waiting = 0
    for pre in pending:
        lottery = pre.lottery_type
        if lottery not in draws:
            draws[lottery] = loader(draw_db, lottery)
        number_matches = [d for d in draws[lottery] if d.draw_number == pre.target_draw_number]
        date_matches = [d for d in draws[lottery] if d.draw_date == pre.target_draw_date]
        if pre.numbering_basis == SCHEDULE_PROJECTED:
            exact_matches = [d for d in number_matches if d.draw_date == pre.target_draw_date]
            if exact_matches:
                draw = exact_matches[0]
                settled.append(
                    settle_record(
                        pre,
                        DrawnNumbers(
                            lottery,
                            draw.draw_number,
                            draw.draw_date,
                            tuple(draw.main_numbers),
                            draw.special_number,
                        ),
                    )
                )
                continue
            candidates = {
                (d.draw_number, d.draw_date): d for d in (*number_matches, *date_matches)
            }
            if not candidates:
                later_draws = [d for d in draws[lottery] if d.draw_date > pre.target_draw_date]
                if later_draws:
                    nearest_later = min(later_draws, key=lambda d: d.draw_date)
                    candidates[(nearest_later.draw_number, nearest_later.draw_date)] = nearest_later
            if candidates:
                settled.append(
                    mark_projected_number_mismatch(
                        pre,
                        tuple(
                            DrawnNumbers(
                                lottery,
                                draw.draw_number,
                                draw.draw_date,
                                tuple(draw.main_numbers),
                                draw.special_number,
                            )
                            for draw in candidates.values()
                        ),
                    )
                )
                continue
            waiting += 1
            continue
        match = number_matches
        if not match:
            if date_matches:
                raise SettlementInputError(
                    f"{lottery.value} {pre.target_draw_date} was drawn as "
                    f"{date_matches[0].draw_number}, the record expects {pre.target_draw_number}"
                )
            waiting += 1
            continue
        draw = match[0]
        settled.append(
            settle_record(
                pre,
                DrawnNumbers(
                    lottery,
                    draw.draw_number,
                    draw.draw_date,
                    tuple(draw.main_numbers),
                    draw.special_number,
                ),
            )
        )
    return settled, waiting


def _main_records(args: argparse.Namespace, loader: DrawLoader) -> int:
    records = cast(Path, args.records)
    output = cast(Path | None, args.output)
    try:
        if output is not None:
            msa_forward_structural_log.refuse_protected_log(output, args.draw_db)
            if output.resolve() == records.resolve():
                raise SettlementInputError("--output must not replace the pre-draw records")
        settled, waiting = settle_records(records, args.draw_db.resolve(), loader)
    except (msa_forward_structural_log.InputError, LocalDataError, OSError, ValueError) as exc:
        print(f"settlement error: {exc}", file=sys.stderr)
        return 2
    text = "".join(
        json.dumps(record, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n"
        for record in settled
    )
    if output is None:
        sys.stdout.write(text)
    else:
        output.write_text(text, encoding="utf-8")
    print(f"settled {len(settled)} records; {waiting} still wait for their draw", file=sys.stderr)
    return 0


def main(argv: Sequence[str] | None = None, *, draw_loader: DrawLoader | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.records is not None:
        if args.research_db is not None or args.target_draw is not None or args.version is not None:
            print("settlement error: --records excludes the version-mode options", file=sys.stderr)
            return 2
        return _main_records(args, draw_loader or msa_forward_structural_log.load_draws)
    if args.research_db is None or args.target_draw is None or args.version is None:
        print(
            "settlement error: --research-db, --target-draw and --version are required",
            file=sys.stderr,
        )
        return 2
    try:
        forecast_repository = SQLiteResearchRepository.for_existing_database(args.research_db)
        key = ForecastVersionKey(
            lottery_type=args.lottery_type,
            target_draw_number=args.target_draw,
            forecast_stream_id=args.forecast_stream_id,
            version=args.version,
        )
        result = settle_live_forecast_version(
            forecast_repository=forecast_repository,
            draw_db=args.draw_db,
            key=key,
        )
    except (ForecastSettlementError, OSError, ValueError) as exc:
        print(f"settlement error: {exc}", file=sys.stderr)
        return 2

    if args.json:
        output = json.dumps(result.to_dict(), ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    else:
        output = _render_text(result)
    if args.output is None:
        sys.stdout.write(output)
    else:
        args.output.write_text(output, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
