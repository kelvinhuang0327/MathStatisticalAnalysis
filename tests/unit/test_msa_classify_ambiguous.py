"""Synthetic-only tests for ``tools/msa_classify_ambiguous.py`` (BLC1).

All inputs are text files built in ``tmp_path``. No database, laptop path,
home directory or git config is read; the home-directory API is made to fail.
"""

from __future__ import annotations

import itertools
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

import pytest
import tools.msa_chain_summary as chain_summary
import tools.msa_classify_ambiguous as tool
from tools.msa_classify_ambiguous import (
    AMBIGUOUS_TSV_COLUMNS,
    FUTURE_DATA_IDS,
    HISTSEED_PREFIX,
    KNOWN_NEXT_STEPS,
    L8G5_COVERED_IDS,
    MAX_LINES,
    main,
)

BL = "BIG_LOTTO"
EXE = "EXECUTABLE/NATIVE_BACKFILL_ENGINE"
UNAVAILABLE = "UNAVAILABLE/REPLAY_BACKFILL_IMPORTED_RESULT"
NMRM = "SKIPPED:NO_MATCHING_RUN_MANIFEST"
NO_LINK = "NO_EXPLICIT_LINEAGE"
OUTSIDE = "OBSERVED_EXECUTION_OUTSIDE_EXPLICIT_CHAIN"


@pytest.fixture(autouse=True)
def no_home(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse() -> Path:
        raise AssertionError("the home directory must not be read")

    monkeypatch.setattr(Path, "home", staticmethod(refuse))


def row(
    strategy: str,
    *,
    lottery: str = BL,
    versions: tuple[str, ...] = ("e1",),
    reason: str = NO_LINK,
    plan: str = NMRM,
    registry: str = EXE,
) -> tuple[str, ...]:
    step = chain_summary.next_step_for(reason, plan, registry)
    return (
        lottery, strategy, "v1", str(len(versions)), ",".join(versions),
        reason, plan, registry, step,
    )


def write_tsv(
    path: Path, rows: list[tuple[str, ...]], header: tuple[str, ...] | None = None
) -> Path:
    lines = ["\t".join(header or AMBIGUOUS_TSV_COLUMNS), *("\t".join(r) for r in rows)]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def write_preview(
    path: Path,
    candidates: Sequence[str] = (),
    skipped: Sequence[tuple[str, str]] = (),
    parity: Sequence[str] = (),
) -> Path:
    lines = [
        "Target: /synthetic/replay.sqlite3",
        f"Terminal-evidence lineage plans: {len(candidates)}",
        f"Skipped multi-version cohorts: {len(skipped)}",
        f"LOTTERY {BL}: will_chain={len(candidates)}, skipped={len(skipped)}, skip_reasons=x",
    ]
    lines += [f"SKIPPED {BL}|{name}|v1|{why}" for name, why in skipped]
    for name in candidates:
        lines += [
            f"ACTIVATE {BL}|{name}|v1|e2|run=r|sha256={'0' * 64}",
            f"RETIRE {BL}|{name}|v1|e1|cells=1|within_selection=1|earliest_in_selection=yes|"
            f"latest_in_selection=yes|sha256={'0' * 64}",
            f"EFFECTIVE {BL}|{name}|v1|e2",
        ]
    lines.append(f"Skipped by source parity: {len(parity)}")
    lines += [f"SKIPPED_SOURCE_PARITY {BL}|{name}|v1|MISMATCH|r|repair=none" for name in parity]
    lines.append("Preview only; no database or evidence files were written.")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def run(
    tmp_path: Path, rows: list[tuple[str, ...]], *extra: str, preview: Path | None = None
) -> tuple[int, dict[str, str]]:
    tsv = write_tsv(tmp_path / "ambiguous.tsv", rows)
    out = tmp_path / "classified.tsv"
    argv = ["--ambiguous", str(tsv), "--out", str(out), *extra]
    if preview is not None:
        argv += ["--chain-preview", str(preview)]
    code = main(argv)
    classes: dict[str, str] = {}
    if out.exists():
        body = out.read_text(encoding="utf-8").splitlines()
        assert tuple(body[0].split("\t")) == tool.CLASSIFIED_TSV_COLUMNS
        for line in body[1:]:
            fields = line.split("\t")
            assert len(fields) == len(tool.CLASSIFIED_TSV_COLUMNS)
            assert fields[1] not in classes, "each cohort appears exactly once"
            classes[fields[1]] = fields[-2]
    return code, classes


def test_contract_matches_chain_summary() -> None:
    assert AMBIGUOUS_TSV_COLUMNS == chain_summary.AMBIGUOUS_TSV_COLUMNS
    reasons = (NO_LINK, OUTSIDE, "EXISTING_DECISION_AMBIGUOUS")
    plans = ("ACTIVATE", "MULTI_VERSION", NMRM, "SKIPPED:OTHER", "NOT_PLANNED")
    registries = (EXE, UNAVAILABLE, "NOT_REGISTERED")
    produced = {
        chain_summary.next_step_for(a, b, c)
        for a, b, c in itertools.product(reasons, plans, registries)
    }
    assert produced == KNOWN_NEXT_STEPS


def test_fixed_exclusion_constants() -> None:
    assert len(L8G5_COVERED_IDS) == 40
    assert len(FUTURE_DATA_IDS) == 2
    assert not L8G5_COVERED_IDS & FUTURE_DATA_IDS
    assert not any(name.startswith(HISTSEED_PREFIX) for name in L8G5_COVERED_IDS | FUTURE_DATA_IDS)


def test_every_class_and_conservation(tmp_path: Path) -> None:
    l8g5 = sorted(L8G5_COVERED_IDS)[0]
    rows = [
        row("outside", versions=("e1", "e2"), reason=OUTSIDE, plan="NOT_PLANNED"),
        row("act", plan="ACTIVATE"),
        row("chain", versions=("e1", "e2"), plan="MULTI_VERSION"),
        row("rerun_single"),
        row("rerun_multi", versions=("e1", "e2"), plan="MULTI_VERSION"),
        row(l8g5),
        row("bl77_orig"),
        row(f"{HISTSEED_PREFIX}0001"),
        row(sorted(FUTURE_DATA_IDS)[0]),
        row("not_exec", registry=UNAVAILABLE),
        row("tied", versions=("e1", "e2"), plan="MULTI_VERSION"),
        row("parity", versions=("e1", "e2"), plan="MULTI_VERSION"),
        row("other_skip", plan="SKIPPED:NO_EXPERIMENT_BOUNDARY"),
        row("power", lottery="POWER_LOTTO"),
    ]
    preview = write_preview(
        tmp_path / "chain.txt",
        candidates=["chain"],
        skipped=[("rerun_multi", "NO_COMPLETE_EXECUTION"), ("tied", "LATEST_COMPLETE_RUN_TIED")],
        parity=["parity"],
    )
    covered = tmp_path / "bl77.txt"
    covered.write_text("# BL77 v2 originals\nbl77_orig\n", encoding="utf-8")
    code, classes = run(tmp_path, rows, "--covered", f"BL77v2={covered}", preview=preview)
    assert code == 0
    assert classes == {
        "outside": "EXTEND_ONLY",
        "act": "ACTIVATE_ONLY",
        "chain": "CHAIN_ONLY",
        "rerun_single": "RERUN",
        "rerun_multi": "RERUN",
        l8g5: "COVERED:l8g5",
        "bl77_orig": "COVERED:BL77v2",
        f"{HISTSEED_PREFIX}0001": "EXCLUDED:HISTSEED_RANDOM_CONTROL",
        sorted(FUTURE_DATA_IDS)[0]: "EXCLUDED:FUTURE_DATA_971",
        "not_exec": "EXCLUDED:NOT_EXECUTABLE",
        "tied": "EXCLUDED:CHAIN_SKIPPED:LATEST_COMPLETE_RUN_TIED",
        "parity": "EXCLUDED:SOURCE_PARITY",
        "other_skip": "EXCLUDED:INSPECT_ACTIVATION_SKIP",
    }
    assert "power" not in classes  # other lotteries are not classified
    assert len(classes) == sum(1 for r in rows if r[0] == BL)


@pytest.mark.parametrize(
    ("strategy", "expected"),
    [
        *((name, "COVERED:l8g5") for name in sorted(L8G5_COVERED_IDS)),
        *((name, "EXCLUDED:FUTURE_DATA_971") for name in sorted(FUTURE_DATA_IDS)),
        (f"{HISTSEED_PREFIX}seed_7", "EXCLUDED:HISTSEED_RANDOM_CONTROL"),
    ],
)
def test_each_fixed_exclusion_blocks_rerun(tmp_path: Path, strategy: str, expected: str) -> None:
    rows = [row(strategy), row(strategy + "_multi_twin", versions=("a", "b"), plan="MULTI_VERSION")]
    preview = write_preview(
        tmp_path / "chain.txt", skipped=[(strategy + "_multi_twin", "NO_MATCHING_RUN_MANIFEST")]
    )
    code, classes = run(tmp_path, rows, preview=preview)
    assert code == 0
    assert classes[strategy] == expected


def test_multi_version_rerun_path_respects_exclusions(tmp_path: Path) -> None:
    l8g5 = sorted(L8G5_COVERED_IDS)[1]
    future = sorted(FUTURE_DATA_IDS)[1]
    rows = [
        row(l8g5, versions=("a", "b"), plan="MULTI_VERSION"),
        row(future, versions=("a", "b"), plan="MULTI_VERSION"),
        row("ne", versions=("a", "b"), plan="MULTI_VERSION", registry=UNAVAILABLE),
    ]
    preview = write_preview(
        tmp_path / "chain.txt",
        skipped=[(l8g5, "NO_MATCHING_RUN_MANIFEST"), (future, "NO_COMPLETE_EXECUTION"),
                 ("ne", "NO_MATCHING_RUN_MANIFEST")],
    )
    _, classes = run(tmp_path, rows, preview=preview)
    assert classes == {
        l8g5: "COVERED:l8g5",
        future: "EXCLUDED:FUTURE_DATA_971",
        "ne": "EXCLUDED:NOT_EXECUTABLE",
    }


def test_multi_version_without_preview_is_not_rerun(tmp_path: Path) -> None:
    _, classes = run(tmp_path, [row("m", versions=("a", "b"), plan="MULTI_VERSION")])
    assert classes == {"m": "EXCLUDED:CHAIN_PREVIEW_NOT_GIVEN"}


@pytest.mark.parametrize(
    "header",
    [
        AMBIGUOUS_TSV_COLUMNS[:-1],
        (*AMBIGUOUS_TSV_COLUMNS[:-1], "nextstep"),
        ("strategy_id", "lottery_type", *AMBIGUOUS_TSV_COLUMNS[2:]),
    ],
)
def test_header_drift_fails(
    tmp_path: Path, header: tuple[str, ...], capsys: pytest.CaptureFixture[str]
) -> None:
    tsv = write_tsv(tmp_path / "a.tsv", [], header=header)
    out = tmp_path / "o.tsv"
    assert main(["--ambiguous", str(tsv), "--out", str(out)]) == 2
    assert "header does not match" in capsys.readouterr().err
    assert not out.exists()


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ("BIG_LOTTO\tx\tv1\t1\te1", "fields"),
        ("BIG_LOTTO\tx\tv1\tone\te1\tR\tP\tEXE\tNEEDS_IN_WINDOW_REPLAY", "not a number"),
        ("BIG_LOTTO\tx\tv1\t1\te1\tR\tP\tEXE\tSOMETHING_NEW", "unknown next_step"),
    ],
)
def test_bad_rows_fail(
    tmp_path: Path, line: str, message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    tsv = tmp_path / "a.tsv"
    tsv.write_text("\t".join(AMBIGUOUS_TSV_COLUMNS) + "\n" + line + "\n", encoding="utf-8")
    assert main(["--ambiguous", str(tsv), "--out", str(tmp_path / "o.tsv")]) == 2
    assert message in capsys.readouterr().err


def test_duplicate_cohort_and_bad_inputs_fail(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tsv = write_tsv(tmp_path / "a.tsv", [row("x"), row("x")])
    out = str(tmp_path / "o.tsv")
    assert main(["--ambiguous", str(tsv), "--out", out]) == 2
    assert "duplicate cohort" in capsys.readouterr().err
    good = write_tsv(tmp_path / "g.tsv", [row("x")])
    broken = tmp_path / "broken.txt"
    broken.write_text("Traceback (most recent call last):\nValueError: x\n", encoding="utf-8")
    assert main(["--ambiguous", str(good), "--out", out, "--chain-preview", str(broken)]) == 2
    assert "did the read-only preview fail" in capsys.readouterr().err
    lying = tmp_path / "lying.txt"
    lying.write_text(
        "Terminal-evidence lineage plans: 2\nSkipped multi-version cohorts: 0\n", encoding="utf-8"
    )
    assert main(["--ambiguous", str(good), "--out", out, "--chain-preview", str(lying)]) == 2
    assert "counts disagree" in capsys.readouterr().err
    empty = tmp_path / "empty.txt"
    empty.write_text("# nothing\n", encoding="utf-8")
    for spec in ("nolabel", f"l8g5={empty}", f"bad label={empty}", f"X={empty}",
                 f"X={tmp_path / 'missing.txt'}"):
        assert main(["--ambiguous", str(good), "--out", out, "--covered", spec]) == 2
        assert "--covered" in capsys.readouterr().err
    assert main(["--ambiguous", str(good), "--out", str(good)]) == 2
    assert "must not overwrite" in capsys.readouterr().err


def test_output_is_capped_at_60_lines(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rows = [row(f"r{index:03d}") for index in range(200)]
    code, classes = run(tmp_path, rows)
    assert code == 0 and Counter(classes.values()) == {"RERUN": 200}
    printed = capsys.readouterr().out.splitlines()
    assert len(printed) <= MAX_LINES
    assert any("more in TSV" in line for line in printed)


def synthetic_1225_rows() -> tuple[list[tuple[str, ...]], list[str]]:
    """Big Lotto shape from the 12-25 activation preview (1,065 withheld rows).

    ACTIVATE 14; NO_MATCHING_RUN_MANIFEST 1,047 = 1,000 histseed + 40 l8g5 +
    2 #971 + 2 BL77 v2 originals + 2 not executable + 1 to re-run; multi-version
    without a decision 3 (1 chain candidate, 1 NO_COMPLETE_EXECUTION, 1 tied);
    OUTSIDE_CHAIN 1. Five Power Lotto rows must be ignored. The split of the
    47 non-histseed rows is a synthetic assumption, not the Mac's real list.
    """
    rows = [row(f"act_{i:02d}", plan="ACTIVATE") for i in range(14)]
    rows += [row(f"{HISTSEED_PREFIX}{i:04d}") for i in range(1000)]
    rows += [row(name) for name in sorted(L8G5_COVERED_IDS)]
    rows += [row(name) for name in sorted(FUTURE_DATA_IDS)]
    rows += [row("bl77_orig_a"), row("bl77_orig_b")]
    rows += [
        row("legacy_ne_a", registry=UNAVAILABLE),
        row("legacy_ne_b", registry="NOT_REGISTERED"),
    ]
    rows += [row("legacy_rerun_single")]
    rows += [
        row(name, versions=("a", "b"), plan="MULTI_VERSION")
        for name in ("multi_chain", "multi_rerun", "multi_tied")
    ]
    rows += [row("outside_chain", versions=("a", "b", "c"), reason=OUTSIDE, plan="NOT_PLANNED")]
    rows += [row(f"power_{i}", lottery="POWER_LOTTO") for i in range(5)]
    return rows, ["bl77_orig_a", "bl77_orig_b"]


EXPECTED_1225 = {
    "ACTIVATE_ONLY": 14,
    "CHAIN_ONLY": 1,
    "COVERED:BL77v2": 2,
    "COVERED:l8g5": 40,
    "EXCLUDED:CHAIN_SKIPPED:LATEST_COMPLETE_RUN_TIED": 1,
    "EXCLUDED:FUTURE_DATA_971": 2,
    "EXCLUDED:HISTSEED_RANDOM_CONTROL": 1000,
    "EXCLUDED:NOT_EXECUTABLE": 2,
    "EXTEND_ONLY": 1,
    "RERUN": 2,
}


def test_synthetic_1225_counts(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rows, bl77 = synthetic_1225_rows()
    assert sum(1 for r in rows if r[0] == BL) == 1065
    assert Counter(r[6] for r in rows if r[0] == BL) == {
        "ACTIVATE": 14, NMRM: 1047, "MULTI_VERSION": 3, "NOT_PLANNED": 1,
    }
    covered = tmp_path / "bl77.txt"
    covered.write_text("\n".join(bl77) + "\n", encoding="utf-8")
    preview = write_preview(
        tmp_path / "chain.txt",
        candidates=["multi_chain"],
        skipped=[
            ("multi_rerun", "NO_COMPLETE_EXECUTION"),
            ("multi_tied", "LATEST_COMPLETE_RUN_TIED"),
        ],
    )
    code, classes = run(tmp_path, rows, "--covered", f"BL77v2={covered}", preview=preview)
    assert code == 0
    assert dict(Counter(classes.values())) == EXPECTED_1225
    assert sum(EXPECTED_1225.values()) == len(classes) == 1065
    assert {k for k, v in classes.items() if v == "RERUN"} == {"legacy_rerun_single", "multi_rerun"}
    printed = capsys.readouterr().out
    assert "row conservation: BIG_LOTTO in=1065 out=1065 OK" in printed
    assert "other lotteries ignored=5" in printed
    assert len(printed.splitlines()) <= MAX_LINES
