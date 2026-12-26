#!/usr/bin/env python3
"""Read-only classifier for withheld Big Lotto cohorts (BLR3 step 3).

Input is the TSV written by ``tools/msa_chain_summary.py --list-ambiguous``
and, optionally, the text of the read-only chain preview
``tools/msa_merge.py --chain-multi-version-cohorts --terminal-evidence-only``.
Every row of the chosen lottery gets exactly one class:

* ``EXTEND_ONLY``  lineage reason ``OBSERVED_EXECUTION_OUTSIDE_EXPLICIT_CHAIN``.
* ``ACTIVATE_ONLY`` activation plan ``ACTIVATE``.
* ``CHAIN_ONLY``   the chain preview already lists it as a chain candidate.
* ``RERUN``        ``next_step=NEEDS_IN_WINDOW_REPLAY``, or a multi-version
  cohort that the chain preview skipped with ``NO_MATCHING_RUN_MANIFEST`` /
  ``NO_COMPLETE_EXECUTION`` and whose registry entry is ``EXECUTABLE``; and
  not excluded or covered.
* ``COVERED:<label>`` would be ``RERUN`` but is on a covered list
  (``l8g5`` built in; others only through ``--covered``).
* ``EXCLUDED:<reason>`` everything else.

Guarantees: it reads only the given text files. It never opens a database,
never reads a draw, ticket or score, records no decision and writes no
evidence file; the only file it writes is ``--out``. Output is at most 60
lines.

Mac usage (clean worktree at origin/main)::

    .venv/bin/python -B tools/msa_classify_ambiguous.py --ambiguous ambiguous.tsv \
        --chain-preview chain-preview.txt --covered BL77v2=bl77v2-ids.txt \
        --out classified.tsv
"""

from __future__ import annotations

import argparse
import re
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

MAX_LINES = 60
# Must equal tools/msa_chain_summary.AMBIGUOUS_TSV_COLUMNS (a unit test pins it).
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
CLASSIFIED_TSV_COLUMNS = (*AMBIGUOUS_TSV_COLUMNS, "classification", "basis")
# Every value tools/msa_chain_summary.next_step_for can return (a unit test pins it).
KNOWN_NEXT_STEPS = frozenset(
    {
        "PREVIEW_EXTEND_EXISTING_CHAINS",
        "INSPECT_EXISTING_LINEAGE_DECISIONS",
        "PREVIEW_ACTIVATE_SINGLE_VERSION",
        "PREVIEW_CHAIN_MULTI_VERSION_TERMINAL_EVIDENCE",
        "NEEDS_IN_WINDOW_REPLAY",
        "NOT_REPLAYABLE_KEEP_WITHHELD",
        "INSPECT_ACTIVATION_SKIP",
    }
)
OUTSIDE_CHAIN_REASON = "OBSERVED_EXECUTION_OUTSIDE_EXPLICIT_CHAIN"
# Chain-preview skip reasons that mean "no usable in-window execution yet".
RERUN_CHAIN_SKIPS = frozenset({"NO_MATCHING_RUN_MANIFEST", "NO_COMPLETE_EXECUTION"})

# Source: MERGE_CHANGELOG entry 23 (l8g5, 2026-12-24): these 40 Big Lotto
# strategies already have full in-window history merged; never re-run them.
L8G5_COVERED_LABEL = "l8g5"
L8G5_COVERED_IDS = frozenset(
    {
        "biglotto__test_ecp__c9d5ac6decdd__rank_successor",
        "biglotto_deviation_2bet",
        "biglotto_social_wisdom_anti_popularity",
        "biglotto_wave2_neighbor_ad_cooccurrence_transition_pairs",
        "biglotto_wave2_social_ad_negative_consensus_remove",
        "biglotto_wave2_sum_range_ad_structural_sum_regression",
        "biglotto_zone_split_3bet_bet1",
        "biglotto_zone_split_3bet_bet2",
        "biglotto_zone_split_3bet_bet3",
        "legacy_biglotto__anti_consensus_strategy__a454ddd26cef",
        "legacy_biglotto__attention_replay_predictor__a811e2eb8215",
        "legacy_biglotto__auto_discovery_biglotto__06bcb164db84",
        "legacy_biglotto__backtest_10bet_biglotto__054e85b088be",
        "legacy_biglotto__backtest_apriori__2abb53765703",
        "legacy_biglotto__backtest_big_lotto_orthogonal_5bet__c4dff46c5a5e",
        "legacy_biglotto__backtest_biglotto_coldpool_15__2a80423e3cf5",
        "legacy_biglotto__backtest_biglotto_markov_4bet__aefb54eb345b",
        "legacy_biglotto__backtest_must_hit__909c91fd2fd0",
        "legacy_biglotto__backtest_strategy_1__41ed79a6de62",
        "legacy_biglotto__backtest_sum_constraint__acb3b118300d",
        "legacy_biglotto__big_lotto_exhaustive_audit__694d353b7ca2",
        "legacy_biglotto__biglotto_2bet_optimizer_v2__783226366ac3",
        "legacy_biglotto__high_prize_trend_optimizer__0fc72409150e",
        "legacy_biglotto__high_prize_trend_optimizer__0fc72409150e__disjoint_repair_v1",
        "legacy_biglotto__hot_cooccurrence_analyzer__48121f27d7ee",
        "legacy_biglotto__hpsb_optimizer__cf5cd7d971e8",
        "legacy_biglotto__minimal_dual_bet_strategy__3c9657df7ff4",
        "legacy_biglotto__moderate_rank_predict__9e89f2b41add",
        "legacy_biglotto__optimized_ensemble__e05e0fde22d7",
        "legacy_biglotto__orthogonal_2bet_optimizer__aa51b0e5e4a4",
        "legacy_biglotto__power_fourier_rhythm__cb75e72e4c94",
        "legacy_biglotto__predict_5me_115000004__8a1c06ce1bdd",
        "legacy_biglotto__predict_big_lotto_smart_2bet__7acdaab1bd0a",
        "legacy_biglotto__predict_biglotto_115000002_zone_balance__8febca575f5d",
        "legacy_biglotto__predict_biglotto_115000002_zone_balance__8febca575f5d__disjoint_repair_v1",
        "legacy_biglotto__predict_biglotto_echo_2bet__59c20b25b1fa",
        "legacy_biglotto__predict_biglotto_echo_phase2__51c44b5c13d4",
        "legacy_biglotto__predict_biglotto_echo_phase2__51c44b5c13d4__disjoint_repair_v1",
        "legacy_biglotto__predict_biglotto_elite7__eb46a9856446",
        "legacy_biglotto__predict_biglotto_triple_strike__dad1c50d1504",
    }
)
# Source: PR #971 — these two read future draws (look-ahead); never re-run them.
FUTURE_DATA_REASON = "FUTURE_DATA_971"
FUTURE_DATA_IDS = frozenset(
    {
        "legacy_biglotto__backtest_diversified_3bet__03acff1d1bf7",
        "legacy_biglotto__test_5bet_optimization__987f6c374c09",
    }
)
# Source: BLR3 (2026-12-25) — k30 historical-seed random controls; their
# window lies in the holdout and they must never rank.
HISTSEED_REASON = "HISTSEED_RANDOM_CONTROL"
HISTSEED_PREFIX = "research_biglotto__k30_histseed_"
NOT_EXECUTABLE_REASON = "NOT_EXECUTABLE"

_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,39}")
_PREVIEW_HEADER = "Terminal-evidence lineage plans: "
_PREVIEW_SKIPPED_COUNT = "Skipped multi-version cohorts: "

CohortKey = tuple[str, str, str]


class InputError(ValueError):
    """A malformed or mismatched input file; reported with exit code 2."""


@dataclass(frozen=True)
class ChainPreview:
    candidates: frozenset[CohortKey]
    skipped: dict[CohortKey, str]
    source_parity_skipped: frozenset[CohortKey]


@dataclass(frozen=True)
class Classified:
    values: tuple[str, ...]
    classification: str
    basis: str

    @property
    def strategy_id(self) -> str:
        return self.values[1]

    def tsv_row(self) -> str:
        return "\t".join((*self.values, self.classification, self.basis))


def read_ambiguous(path: Path) -> list[tuple[str, ...]]:
    """Parse the --list-ambiguous TSV; refuse any header or row drift."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as error:
        raise InputError(f"cannot read --ambiguous {path}: {error}") from error
    if not lines:
        raise InputError(f"--ambiguous {path} is empty (no header)")
    header = tuple(lines[0].split("\t"))
    if header != AMBIGUOUS_TSV_COLUMNS:
        missing = [name for name in AMBIGUOUS_TSV_COLUMNS if name not in header]
        extra = [name for name in header if name not in AMBIGUOUS_TSV_COLUMNS]
        raise InputError(
            "--ambiguous header does not match msa_chain_summary --list-ambiguous: "
            f"missing={missing or 'none'} unexpected={extra or 'none'} "
            f"expected={'|'.join(AMBIGUOUS_TSV_COLUMNS)}"
        )
    rows: list[tuple[str, ...]] = []
    seen: set[CohortKey] = set()
    for number, line in enumerate(lines[1:], start=2):
        if not line.strip():
            continue
        values = tuple(line.split("\t"))
        if len(values) != len(AMBIGUOUS_TSV_COLUMNS):
            raise InputError(
                f"--ambiguous line {number}: {len(values)} fields, "
                f"expected {len(AMBIGUOUS_TSV_COLUMNS)}"
            )
        if not values[0] or not values[1]:
            raise InputError(f"--ambiguous line {number}: empty lottery_type or strategy_id")
        if not values[3].isdigit():
            raise InputError(f"--ambiguous line {number}: execution_version_count is not a number")
        if values[8] not in KNOWN_NEXT_STEPS:
            raise InputError(f"--ambiguous line {number}: unknown next_step {values[8]!r}")
        key = (values[0], values[1], values[2])
        if key in seen:
            raise InputError(f"--ambiguous line {number}: duplicate cohort {'|'.join(key)}")
        seen.add(key)
        rows.append(values)
    return rows


def _preview_key(text: str, number: int) -> CohortKey:
    parts = text.split("|")
    if len(parts) < 3 or not parts[0] or not parts[1]:
        raise InputError(f"--chain-preview line {number}: cannot read cohort from {text!r}")
    return (parts[0], parts[1], parts[2])


def _count(text: str, number: int) -> int:
    if not text.strip().isdigit():
        raise InputError(f"--chain-preview line {number}: count is not a number")
    return int(text.strip())


def read_chain_preview(path: Path) -> ChainPreview:
    """Parse msa_merge terminal-evidence preview text and check its own counts."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as error:
        raise InputError(f"cannot read --chain-preview {path}: {error}") from error
    planned: int | None = None
    skipped_total: int | None = None
    candidates: set[CohortKey] = set()
    skipped: dict[CohortKey, str] = {}
    parity: set[CohortKey] = set()
    for number, line in enumerate(lines, start=1):
        if line.startswith(_PREVIEW_HEADER):
            planned = _count(line[len(_PREVIEW_HEADER):], number)
        elif line.startswith(_PREVIEW_SKIPPED_COUNT):
            skipped_total = _count(line[len(_PREVIEW_SKIPPED_COUNT):], number)
        elif line.startswith("SKIPPED_SOURCE_PARITY "):
            parity.add(_preview_key(line.split(" ", 1)[1], number))
        elif line.startswith("SKIPPED "):
            body = line.split(" ", 1)[1]
            key = _preview_key(body, number)
            parts = body.split("|")
            if len(parts) != 4 or not parts[3]:
                raise InputError(f"--chain-preview line {number}: SKIPPED needs a reason")
            skipped[key] = parts[3]
        elif line.startswith(("ACTIVATE ", "KEEP-EXISTING ")):
            candidates.add(_preview_key(line.split(" ", 1)[1], number))
    if planned is None or skipped_total is None:
        raise InputError(
            "--chain-preview has no 'Terminal-evidence lineage plans' / 'Skipped multi-version "
            "cohorts' lines; did the read-only preview fail? Check the file."
        )
    if planned != len(candidates) or skipped_total != len(skipped):
        raise InputError(
            f"--chain-preview counts disagree: header plans={planned} skipped={skipped_total}, "
            f"listed plans={len(candidates)} skipped={len(skipped)}"
        )
    return ChainPreview(frozenset(candidates), skipped, frozenset(parity))


def read_covered(specs: list[str]) -> dict[str, frozenset[str]]:
    """Parse repeatable LABEL=FILE; FILE has one strategy_id per line (# comments)."""
    covered: dict[str, frozenset[str]] = {}
    for spec in specs:
        label, sep, raw_path = spec.partition("=")
        if not sep or not raw_path:
            raise InputError(f"--covered {spec!r}: expected LABEL=FILE")
        if not _LABEL.fullmatch(label):
            raise InputError(f"--covered label {label!r}: use letters, digits, _ . - (max 40)")
        if label == L8G5_COVERED_LABEL or label in covered:
            raise InputError(f"--covered label {label!r} is already defined")
        try:
            text = Path(raw_path).read_text(encoding="utf-8")
        except OSError as error:
            raise InputError(f"cannot read --covered {label} file {raw_path}: {error}") from error
        ids = frozenset(
            line.split()[0]
            for line in text.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        )
        if not ids:
            raise InputError(f"--covered {label} file {raw_path} lists no strategy_id")
        covered[label] = ids
    return covered


def _fixed_exclusion(strategy_id: str) -> str | None:
    if strategy_id in FUTURE_DATA_IDS:
        return FUTURE_DATA_REASON
    if strategy_id.startswith(HISTSEED_PREFIX):
        return HISTSEED_REASON
    return None


def classify_row(
    values: tuple[str, ...],
    preview: ChainPreview | None,
    covered: dict[str, frozenset[str]],
) -> Classified:
    """Apply BLR3 step 3 in a fixed order; exactly one class per row."""
    key = (values[0], values[1], values[2])
    strategy_id = values[1]
    reason, plan, registry, step = values[5], values[6], values[7], values[8]
    executable = registry.startswith("EXECUTABLE")

    def done(classification: str, basis: str) -> Classified:
        return Classified(values, classification, basis)

    if reason == OUTSIDE_CHAIN_REASON:
        return done("EXTEND_ONLY", f"lineage_reason={reason}")
    if plan == "ACTIVATE":
        return done("ACTIVATE_ONLY", "activation_plan=ACTIVATE")
    if preview is not None and key in preview.candidates:
        return done("CHAIN_ONLY", "chain_preview=candidate")

    chain_skip = preview.skipped.get(key) if preview is not None else None
    if step == "NEEDS_IN_WINDOW_REPLAY":
        rerun_basis = f"next_step={step}"
    elif plan == "MULTI_VERSION" and chain_skip in RERUN_CHAIN_SKIPS and executable:
        rerun_basis = f"chain_preview=SKIPPED:{chain_skip}"
    else:
        rerun_basis = None

    fixed = _fixed_exclusion(strategy_id)
    if fixed is not None:
        return done(f"EXCLUDED:{fixed}", "fixed exclusion constant")
    if rerun_basis is not None:
        if not executable:  # defensive: NEEDS_IN_WINDOW_REPLAY already implies it
            return done(f"EXCLUDED:{NOT_EXECUTABLE_REASON}", f"registry={registry}")
        if strategy_id in L8G5_COVERED_IDS:
            return done(f"COVERED:{L8G5_COVERED_LABEL}", rerun_basis)
        for label, ids in covered.items():
            if strategy_id in ids:
                return done(f"COVERED:{label}", rerun_basis)
        return done("RERUN", rerun_basis)

    if not executable:
        return done(f"EXCLUDED:{NOT_EXECUTABLE_REASON}", f"registry={registry}")
    if plan == "MULTI_VERSION":
        if preview is None:
            return done("EXCLUDED:CHAIN_PREVIEW_NOT_GIVEN", "pass --chain-preview to decide")
        if key in preview.source_parity_skipped:
            return done("EXCLUDED:SOURCE_PARITY", "chain_preview=SKIPPED_SOURCE_PARITY")
        if chain_skip is not None:
            return done(
                f"EXCLUDED:CHAIN_SKIPPED:{chain_skip}", f"chain_preview=SKIPPED:{chain_skip}"
            )
        return done("EXCLUDED:NOT_IN_CHAIN_PREVIEW", "multi-version cohort absent from preview")
    return done(f"EXCLUDED:{step}", f"next_step={step} activation_plan={plan}")


def classify(
    rows: list[tuple[str, ...]],
    lottery: str,
    preview: ChainPreview | None,
    covered: dict[str, frozenset[str]],
) -> list[Classified]:
    return [classify_row(values, preview, covered) for values in rows if values[0] == lottery]


def render(
    *,
    lottery: str,
    rows_in: int,
    lottery_rows: int,
    result: list[Classified],
    covered: dict[str, frozenset[str]],
    preview: ChainPreview | None,
    out: Path,
) -> str:
    counts = Counter(item.classification for item in result)
    present = {item.strategy_id for item in result}
    lines = [
        "MSA withheld-cohort classification (read-only; no database opened)",
        f"input rows={rows_in} {lottery} rows={lottery_rows} "
        f"other lotteries ignored={rows_in - lottery_rows}",
        f"chain preview: {'given' if preview is not None else 'NOT GIVEN'}",
        f"covered {L8G5_COVERED_LABEL} (built in): ids={len(L8G5_COVERED_IDS)} "
        f"in input={len(L8G5_COVERED_IDS & present)}",
    ]
    lines += [
        f"covered {label} (--covered): ids={len(ids)} in input={len(ids & present)}"
        for label, ids in covered.items()
    ]
    lines += ["", "classification : cohorts"]
    lines += [f"  {name} : {count}" for name, count in sorted(counts.items())]
    conserved = len(result) == lottery_rows
    lines += [
        "",
        f"row conservation: {lottery} in={lottery_rows} out={len(result)} "
        f"{'OK' if conserved else 'MISMATCH'}",
        f"TSV: {out}",
    ]
    rerun = [item.strategy_id for item in result if item.classification == "RERUN"]
    if not rerun:
        lines.append("RERUN=0: no remaining in-window replay (BLR3 F can be withdrawn)")
    else:
        room = MAX_LINES - len(lines) - 1
        shown = rerun if len(rerun) <= room else rerun[: max(0, room - 1)]
        lines.append(f"RERUN ({len(rerun)}):")
        lines += [f"  {name}" for name in shown]
        if len(shown) < len(rerun):
            lines.append(f"  ... {len(rerun) - len(shown)} more in TSV")
    if len(lines) > MAX_LINES:
        lines = [*lines[: MAX_LINES - 1], f"... truncated to {MAX_LINES} lines"]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--ambiguous", type=Path, required=True, help="--list-ambiguous TSV")
    parser.add_argument("--chain-preview", type=Path, help="terminal-evidence preview text")
    parser.add_argument(
        "--covered", action="append", default=[], metavar="LABEL=FILE",
        help="repeatable; FILE lists strategy_ids (one per line) handled by another line",
    )
    parser.add_argument("--lottery", default="BIG_LOTTO", help="lottery to classify")
    parser.add_argument("--out", type=Path, required=True, help="classified TSV (only write)")
    args = parser.parse_args(argv)
    inputs = [args.ambiguous, *([args.chain_preview] if args.chain_preview else [])]
    try:
        if any(args.out.resolve() == path.resolve() for path in inputs):
            raise InputError("--out must not overwrite an input file")
        rows = read_ambiguous(args.ambiguous)
        preview = read_chain_preview(args.chain_preview) if args.chain_preview else None
        covered = read_covered(args.covered)
    except InputError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    lottery_rows = sum(1 for values in rows if values[0] == args.lottery)
    result = classify(rows, args.lottery, preview, covered)
    args.out.write_text(
        "\n".join(["\t".join(CLASSIFIED_TSV_COLUMNS), *(item.tsv_row() for item in result)])
        + "\n",
        encoding="utf-8",
    )
    print(
        render(
            lottery=args.lottery,
            rows_in=len(rows),
            lottery_rows=lottery_rows,
            result=result,
            covered=covered,
            preview=preview,
            out=args.out,
        )
    )
    return 0 if len(result) == lottery_rows else 1


if __name__ == "__main__":
    raise SystemExit(main())
