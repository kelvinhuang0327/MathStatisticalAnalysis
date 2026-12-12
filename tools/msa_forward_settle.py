#!/usr/bin/env python
"""Read-only settlement for one archived live forecast version."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from lottolab.application.live_forecast_settlement import (
    ForecastSettlementError,
    ForecastVersionKey,
    LiveForecastSettlement,
    SettlementStatus,
    settle_live_forecast_version,
)
from lottolab.domain.draws import LotteryType
from lottolab.domain.research_live_forecast import NATIVE_STREAM
from lottolab.infrastructure.persistence.research_repository import SQLiteResearchRepository


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--research-db", required=True, type=Path)
    parser.add_argument("--draw-db", required=True, type=Path)
    parser.add_argument("--target-draw", required=True)
    parser.add_argument("--version", required=True, type=int)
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


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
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
