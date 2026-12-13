"""Replay fixed Big Lotto K=1..20 portfolios on the full R1 selection.

Run with --database PATH and redirect stdout to a research JSON file.
Every period uses the same OFFICIAL_ANY_PRIZE definition, including 普獎.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections.abc import Sequence
from contextlib import closing
from datetime import date
from fractions import Fraction
from pathlib import Path

from lottolab.application import biglotto_layout_catalog as catalog
from lottolab.application.holdout.promotion import (
    DrawReadMode,
    canonical_sha256,
    draw_upper_bound,
    visible_history,
)
from lottolab.domain.draws import LotteryType
from lottolab.domain.prize_evaluation import evaluate_lottery_prize
from lottolab.research import biglotto_layout_catalog_r1 as r1_catalog
from lottolab.research.b649_official_any_prize_exact import evaluate_single_ticket_closed_form
from lottolab.research.other_lottery_layout_historical_backtest_r1 import (
    DrawRecord,
    open_readonly_database,
    summarize_dataset,
)
from lottolab.research.t539_full_history_layout_backtest_r1 import exact_binomial, holm

_GAME = LotteryType.BIG_LOTTO
_R1_END = 115000011
# Last serial in each ROC year 96..115, from a separate bounded inventory.
# Annual numbering resets and extra draws make a weekday calendar insufficient.
_R1_YEAR_ENDS = (
    104, 105, 104, 105, 104, 104, 108, 108, 109, 111,
    108, 108, 112, 112, 114, 114, 116, 118, 118, 11,
)
_SOURCE_SHA256 = "e42955c98d1257cb3a210a509b70e2dac46c301ef283ad0b32e54db8c3282b27"
_CATALOG_SHA256 = "79067a3c9bc1b5f5fbb51413e3e10a9ebb8e28a3cafe8145fffdc7fd9261d0e7"
_SINGLE = evaluate_single_ticket_closed_form()


def fixed_layouts() -> tuple[catalog.LayoutChoice, ...]:
    """Pin both the catalog code and the actual tickets from its imported sources."""
    if hashlib.sha256(Path(catalog.__file__).read_bytes()).hexdigest() != _SOURCE_SHA256:
        raise ValueError("R1 catalog source changed")
    layouts: list[catalog.LayoutChoice] = []
    for k in range(1, 21):
        choice = r1_catalog.best_known_layout(k, catalog.OFFICIAL_ANY_PRIZE)
        if choice is None or choice.ticket_count != k or len(choice.tickets) != k:
            raise ValueError(f"missing or invalid R1 layout at K={k}")
        layouts.append(choice)
    tickets = {choice.ticket_count: choice.tickets for choice in layouts}
    if canonical_sha256(json.loads(json.dumps(tickets))) != _CATALOG_SHA256:
        raise ValueError("R1 catalog tickets changed")
    return tuple(layouts)


def load_selection(database: Path) -> tuple[tuple[DrawRecord, ...], dict[str, object]]:
    end = draw_upper_bound(_GAME.value, DrawReadMode.EXPERIMENT)
    if end != _R1_END:
        raise ValueError("R1 requires the original BIG_LOTTO selection end")
    # The shared opener enforces mode=ro, immutable=1 and PRAGMA query_only=ON.
    with closing(open_readonly_database(database)) as db:
        before = db.total_changes
        # CAST accepts numeric prefixes. GLOB alone stops at an embedded NUL.
        rows = db.execute(
            """
            SELECT draw_number, draw_date, main_numbers_json, special_numbers_json
            FROM draws
            WHERE lottery_type = ? AND CAST(draw_number AS INTEGER) <= ?
              AND typeof(draw_number) = 'text' AND length(draw_number) IN (8, 9)
              AND instr(draw_number, char(0)) = 0 AND draw_number NOT GLOB '*[^0-9]*'
              AND substr(draw_number, 1, 1) <> '0' AND substr(draw_number, -6) <> '000000'
            ORDER BY CAST(draw_number AS INTEGER)
            """,
            (_GAME.value, end),
        ).fetchall()
        changes = db.total_changes - before

    issues = [str(row["draw_number"]) for row in rows]
    visible_history(_GAME.value, issues, DrawReadMode.EXPERIMENT)
    if len(set(issues)) != len(issues):
        raise ValueError("duplicate BIG_LOTTO issue")
    expected = {
        f"{year}{serial:06d}"
        for year, last in enumerate(_R1_YEAR_ENDS, start=96)
        for serial in range(1, last + 1)
    }
    missing = len(expected.difference(issues))
    if missing or len(issues) != len(expected):
        raise ValueError(f"incomplete or unexpected R1 BIG_LOTTO history ({missing} missing)")

    records: list[DrawRecord] = []
    for issue, row in zip(issues, rows, strict=True):
        day = row["draw_date"]
        parsed = date.fromisoformat(day)
        if (
            parsed.isoformat() != day
            or parsed.year != int(issue[:-6]) + 1911
            or (records and records[-1].draw_date >= day)
        ):
            raise ValueError(f"invalid or nonchronological date at {issue}")
        main: list[int] = json.loads(row["main_numbers_json"])
        special: list[int] = json.loads(row["special_numbers_json"])
        if type(main) is not list or type(special) is not list or len(special) != 1:
            raise ValueError(f"invalid BIG_LOTTO number arrays at {issue}")
        # The domain scorer checks all six main numbers and the distinct special.
        records.append(DrawRecord(issue, day, tuple(main), special[0]))
    return tuple(records), {
        **summarize_dataset(_GAME, records),
        "read_mode": DrawReadMode.EXPERIMENT.value,
        "selection_end": str(end),
        "expected_periods": len(expected),
        "sql_rows_returned": len(rows),
        "holdout_or_later_rows_read": sum(int(issue) > end for issue in issues),
        "formal_db_writes": changes,
    }


def wins(tickets: catalog.Tickets, draw: DrawRecord) -> bool:
    """Count a period once, even when several tickets win."""
    return any(
        evaluate_lottery_prize(
            lottery_type=_GAME,
            predicted_main_numbers=ticket,
            predicted_special_number=None,
            winning_main_numbers=draw.main_numbers,
            winning_special_number=draw.special_number,
        ).is_winner
        for ticket in tickets
    )


def results_table(
    layouts: Sequence[catalog.LayoutChoice], draws: Sequence[DrawRecord]
) -> list[dict[str, int | float]]:
    rows: list[dict[str, int | float]] = []
    raw: list[Fraction] = []
    n = len(draws)
    for choice in layouts:
        k = choice.ticket_count
        iid = 1 - (1 - _SINGLE) ** k
        layout = choice.probability  # Exact enumeration by best_known_layout.
        hits = sum(wins(choice.tickets, draw) for draw in draws)
        rate = Fraction(hits, n)
        p = exact_binomial(hits, n, layout).two_sided
        raw.append(p)
        rows.append(
            {
                "K": k,
                "p_iid": float(iid),
                "p_layout": float(layout),
                "structure_gain": float(layout - iid),
                "structure_gain_pp": float(100 * (layout - iid)),
                "success_periods": hits,
                "evaluation_periods": n,
                "actual_success_rate": float(rate),
                "actual_minus_iid": float(rate - iid),
                "prediction_gain": float(rate - layout),
                "prediction_gain_pp": float(100 * (rate - layout)),
                "p_two_sided": float(p),
            }
        )
    for row, adjusted in zip(rows, holm(raw), strict=True):
        row["p_holm"] = float(adjusted)
    return rows


def build_report(database: Path) -> dict[str, object]:
    layouts = fixed_layouts()
    draws, summary = load_selection(database)
    return {
        "schema_version": 1,
        "dataset_summary": summary,
        "catalog_source_sha256": _SOURCE_SHA256,
        "catalog_sha256": _CATALOG_SHA256,
        "p_single_exact": str(_SINGLE),
        "p_layout_exact": {str(c.ticket_count): str(c.probability) for c in layouts},
        "success": "At least one of K fixed tickets wins OFFICIAL_ANY_PRIZE (including 普獎).",
        "baseline": "1 - (1 - p_single)^K, independent uniform tickets with replacement",
        "inference": "Exact two-sided binomial under p_layout, probability ordering with ties. "
        "One Holm family for K=1..20 on the full selection.",
        "results_table": results_table(layouts, draws),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    report = build_report(parser.parse_args().database)
    print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
