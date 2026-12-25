"""Audit pending strategy-parameter sources and re-check their citations.

``apply`` classifies every ``PENDING_AUDIT`` row of
``config/strategy_parameter_sources.json`` from evidence in this repository at
one pinned commit and records each citation as ``path:line`` plus the quoted
text. Rows it cannot prove keep ``PENDING_AUDIT``. ``verify`` re-reads a random
sample of citations from Git objects and reports any text that differs.

``apply --round src2`` re-audits the PRV1 ``SOURCE_UNKNOWN`` rows: draw-free code,
documented backtest choices, donor values fixed on or before the selection-end
draw date, DAILY_539 ports of BIG_LOTTO producers, and layouts of judged
parents.  Rows still unproven record what evidence is missing.  ``donor-lines``
(read-only, Owner's Mac) blames matching donor lines at the frozen donor commit
so a rerun with ``--donor-lines`` can settle more rows.

Only parameter-source labels change; ranking numbers and ticket faces are never
read or written.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, NoReturn, Protocol, cast

ROOT: Final = Path(__file__).resolve().parents[1]
REGISTRY: Final = ROOT / "config" / "strategy_parameter_sources.json"
REPOSITORY: Final = "MathStatisticalAnalysis"
AUDIT_KEY: Final = "psa1"
BIG_SELECTION_END: Final = "115000011"

FIXED_REGISTRATION: Final = "src/lottolab/application/fixed_layout_reference_registration.py"
FLR2_REGISTRATION: Final = "src/lottolab/application/fixed_layout_flr2_registration.py"
BIG_LAYOUT: Final = "src/lottolab/application/biglotto_structural_variants.py"
BIG_LEDGER_LAYOUT: Final = "src/lottolab/application/biglotto_ledger_layout_variants.py"
OTHER_LAYOUT: Final = "src/lottolab/application/other_lottery_layout_replay.py"
POWER_MODULES: Final = tuple(
    f"src/lottolab/strategies/adapters/{name}.py"
    for name in (
        "powerlotto_wave3",
        "powerlotto_wave4",
        "powerlotto_wave5",
        "powerlotto_wave6",
        "powerlotto_source_fft",
    )
)

TEXT: Final = {
    "RULES_OR_MATH": "參數：依遊戲規則或精確數學搜尋決定",  # noqa: RUF001
    "SOURCE_UNKNOWN": "參數：來源不明",  # noqa: RUF001
}

JsonObject = dict[str, object]
Evidence = dict[str, object]


class AuditError(Exception):
    """A citation could not be located, so the row is not classified."""


@dataclass
class Source:
    commit: str
    cache: dict[str, list[str]] = field(default_factory=dict[str, list[str]])

    def lines(self, path: str) -> list[str]:
        if path not in self.cache:
            self.cache[path] = git_show(self.commit, path).splitlines()
        return self.cache[path]

    def cite(self, path: str, needle: str, *, after: int = 0) -> Evidence:
        for number, text in enumerate(self.lines(path), start=1):
            if number > after and needle in text:
                return {
                    "repository": REPOSITORY,
                    "commit": self.commit,
                    "path": path,
                    "line": number,
                    "quote": text.strip(),
                }
        raise AuditError(f"{needle!r} not found in {path}")

    def find_module(self, needle: str, prefix: str = "src/lottolab") -> str:
        result = subprocess.run(
            ["git", "-C", str(ROOT), "grep", "-l", "-F", needle, self.commit, "--", prefix],
            check=False,
            capture_output=True,
            text=True,
        )
        paths = sorted(
            line.split(":", 1)[1] for line in result.stdout.splitlines() if line.endswith(".py")
        )
        if not paths:
            raise AuditError(f"{needle!r} not found under {prefix}")
        return paths[0]


def git_show(commit: str, path: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(ROOT), "show", f"{commit}:{path}"],
        check=False,
        capture_output=True,
    )
    if result.returncode != 0:
        raise AuditError(f"cannot read {path} at {commit}")
    return result.stdout.decode("utf-8")


def key_of(entry: JsonObject) -> tuple[str, str, str]:
    return (
        cast(str, entry["lottery_type"]),
        cast(str, entry["strategy_id"]),
        cast(str, entry["strategy_version"]),
    )


@dataclass(frozen=True)
class Judgment:
    category: str
    lookahead: str
    text: str
    reason: str
    rule: str
    evidence: list[Evidence]
    parent: tuple[str, str, str] | None = None
    group_id: str | None = None
    selection_end: str | None = None


def _inherit(
    parent: JsonObject, rule: str, reason: str, evidence: list[Evidence], *, suffix: str = ""
) -> Judgment:
    category = cast(str, parent["category"])
    if category == "PENDING_AUDIT":
        raise AuditError("parent is still pending")
    return Judgment(
        category=category,
        lookahead=cast(str, parent["lookahead_status"]),
        text=cast(str, parent["display_text"]) + suffix,
        reason=reason,
        rule=rule,
        evidence=evidence,
        parent=key_of(parent),
        group_id=cast(str | None, parent.get("group_id")),
    )


def _fixed_layout(source: Source, entry: JsonObject) -> Judgment:
    strategy_id = cast(str, entry["strategy_id"])
    path = (
        FLR2_REGISTRATION if "FLR2" in cast(str, entry["strategy_version"]) else FIXED_REGISTRATION
    )
    quote_mark = '"' if path == FLR2_REGISTRATION else "'"
    spec = source.cite(path, f"strategy_id={quote_mark}{strategy_id}")
    evidence = [
        spec,
        source.cite(path, "exact_probability=Fraction(", after=cast(int, spec["line"])),
        source.cite(FIXED_REGISTRATION, "not predictions; they never inspect the replay history."),
        source.cite(FIXED_REGISTRATION, "del history"),
    ]
    if path == FLR2_REGISTRATION:
        evidence.append(
            source.cite(FLR2_REGISTRATION, "implementation = FixedLayoutReferenceImplementation(")
        )
    return Judgment(
        "RULES_OR_MATH",
        "CONFIRMED_NO_FUTURE",
        TEXT["RULES_OR_MATH"],
        "Stored fixed ticket faces chosen by exact win probability; "
        "the replay implementation discards draw history.",
        "FIXED_LAYOUT_EXACT_PROBABILITY",
        evidence,
    )


def _power_parent(provenance: str) -> str | None:
    match = re.search(r"successor_of:([A-Za-z0-9_]+)", provenance)
    if match:
        return match.group(1)
    match = re.search(r"port of (?:BIG_LOTTO strategy )?([A-Za-z0-9_]+)", provenance)
    return match.group(1) if match else None


def _power_specs() -> dict[str, tuple[str, str]]:
    """Map POWER strategy ids to (module path, provenance) from the live specs."""

    sys.path.insert(0, str(ROOT / "src"))
    from importlib import import_module

    specs: dict[str, tuple[str, str]] = {}
    for path in POWER_MODULES:
        module = import_module(path.removeprefix("src/").removesuffix(".py").replace("/", "."))
        for value in vars(module).values():
            items = cast(tuple[object, ...], value) if isinstance(value, tuple) else (value,)
            for item in items:
                strategy_id = getattr(item, "strategy_id", None)
                provenance = getattr(item, "provenance", None)
                if isinstance(strategy_id, str) and isinstance(provenance, str):
                    specs.setdefault(strategy_id, (path, provenance))
    return specs


def _power_port(
    source: Source,
    entry: JsonObject,
    entries: dict[tuple[str, str, str], JsonObject],
    specs: dict[str, tuple[str, str]],
) -> Judgment:
    strategy_id = cast(str, entry["strategy_id"])
    path, provenance = specs[strategy_id]
    parent_id = _power_parent(provenance)
    if parent_id is None:
        raise AuditError(f"no parent in provenance of {strategy_id}")
    if "successor_of:" in provenance:
        candidates = [e for k, e in entries.items() if k[0] == "POWER_LOTTO" and k[1] == parent_id]
        rule = "POWER_SOURCE_FFT_SUCCESSOR"
        reason = f"Same parameters as {parent_id}; only the FFT routine was made source-exact."
        suffix = ""
    else:
        candidates = [e for k, e in entries.items() if k[0] == "BIG_LOTTO" and k[1] == parent_id]
        rule = "POWER_PORT_OF_BIG_LOTTO"
        reason = (
            f"Cross-lottery port of BIG_LOTTO {parent_id} with only pool/pick game constants "
            "switched; parameter source follows that parent."
        )
        suffix = "（沿用大樂透原策略）"  # noqa: RUF001
    if len(candidates) != 1:
        raise AuditError(f"parent {parent_id} matches {len(candidates)} rows")
    evidence = [source.cite(path, f'"{strategy_id}"'), source.cite(path, parent_id)]
    if rule == "POWER_PORT_OF_BIG_LOTTO":
        evidence.append(
            source.cite(
                "src/lottolab/strategies/adapters/powerlotto_wave3.py", "switched from BIG_LOTTO's"
            )
        )
    return _inherit(candidates[0], rule, reason, evidence, suffix=suffix)


def _layout(
    source: Source, entry: JsonObject, entries: dict[tuple[str, str, str], JsonObject]
) -> Judgment:
    audit = cast(JsonObject, entry["audit"])
    raw_parent = audit.get("parent_key")
    if not isinstance(raw_parent, list):
        strategy_id = cast(str, entry["strategy_id"]).removesuffix("_layout")
        version = cast(str, entry["strategy_version"]).removesuffix("+layout_v1")
        parent_key = (cast(str, entry["lottery_type"]), strategy_id, version)
    else:
        parent_key = cast(tuple[str, str, str], tuple(cast(list[str], raw_parent)))
    parent = entries[parent_key]
    if parent_key[0] == "BIG_LOTTO":
        evidence = [
            source.cite(BIG_LAYOUT, "The structural variant keeps the strategy's preferred numbers")
        ]
        with suppress(AuditError):
            evidence.append(source.cite(BIG_LEDGER_LAYOUT, f'"{parent_key[1]}"'))
    else:
        evidence = [source.cite(OTHER_LAYOUT, "variant of a strategy keeps the numbers the parent")]
    return _inherit(
        parent,
        "LAYOUT_OF_PARENT",
        "Layout variant reuses the parent's numbers on a draw-free best-known layout; "
        "parameters are the parent's.",
        evidence,
    )


def _legacy_source(source: Source, entry: JsonObject, method: str) -> Judgment:
    module = source.find_module(f'"{method}"')
    evidence = [source.cite(module, f'"{method}"')]
    with suppress(AuditError):
        evidence.append(source.cite(module, "49a25effa62fc24f40789c16be6f11bdfb41a4a9"))
    if method == "tools/predict_biglotto_radical.py":
        wave31 = "src/lottolab/infrastructure/legacy_source_native_batch_import_wave31.py"
        evidence.append(source.cite(wave31, "explicitly uses the outcome of draw 115000007"))
        return Judgment(
            "BACKTEST_SELECTED",
            "UNDETERMINED",
            "參數：參考 115000007 開獎結果設計，成績偏樂觀",  # noqa: RUF001
            "The frozen rule explicitly uses the outcome of draw 115000007; "
            "its earliest recorded source is 2026-02-24.",
            "LEGACY_OUTCOME_INFORMED",
            evidence,
            selection_end="115000007",
        )
    reason = (
        "Frozen donor script replayed unchanged from number-pattern-research 49a25eff; "
        "this repository holds no parameter derivation and not the donor text."
    )
    if "115000019" in method:
        reason += (
            f" The script name cites draw 115000019, after selection end {BIG_SELECTION_END};"
            " donor text is needed to confirm."
        )
    return Judgment(
        "SOURCE_UNKNOWN",
        "UNDETERMINED",
        TEXT["SOURCE_UNKNOWN"],
        reason,
        "LEGACY_DONOR_SCRIPT",
        evidence,
    )


def _manual(
    source: Source, entry: JsonObject, entries: dict[tuple[str, str, str], JsonObject]
) -> Judgment:
    strategy_id = cast(str, entry["strategy_id"])
    adapters = "src/lottolab/strategies/adapters/"
    if strategy_id == "biglotto__test_4bet_dcb__3c7e3e661ad8__rank_successor":
        path = adapters + "biglotto_dcb_rank_successor.py"
        evidence = [
            source.cite(path, "This successor keeps the frozen pool and its order"),
            source.cite(path, "1.5 / 1.5 weights"),
            source.cite(path, "_DCB_RANK_WEIGHT = 1.5"),
        ]
        parent = entries[("BIG_LOTTO", "legacy_biglotto__test_4bet_dcb__3c7e3e661ad8", "v0.1")]
        return _inherit(
            parent,
            "SUCCESSOR_KEEPS_PARENT_PARAMETERS",
            "Successor keeps the frozen DCB pool, order and DCB's own 1.5/1.5 weights.",
            evidence,
        )
    if strategy_id == "research_biglotto__radical_recorded_causal_successor_v1":
        path = "src/lottolab/application/biglotto_radical_recorded_successor.py"
        wave31 = "src/lottolab/infrastructure/legacy_source_native_batch_import_wave31.py"
        return Judgment(
            "BACKTEST_SELECTED",
            "UNDETERMINED",
            "參數：參考 115000007 開獎結果設計，成績偏樂觀",  # noqa: RUF001
            "Runs the frozen radical rule, which explicitly uses the outcome of draw 115000007.",
            "LEGACY_OUTCOME_INFORMED",
            [
                source.cite(path, "Outcome-informed radical rule"),
                source.cite(path, "RECORDED_DESIGN_DATE = date(2026, 2, 24)"),
                source.cite(wave31, "explicitly uses the outcome of draw 115000007"),
            ],
            selection_end="115000007",
        )
    if strategy_id.startswith("research_cwmc_"):
        path = (
            "src/lottolab/application/biglotto_tail_blocks_k5.py"
            if "interleaved" in strategy_id
            else "src/lottolab/application/biglotto_consensus_k5.py"
        )
        commit = "30d79a7b" if "interleaved" in strategy_id else "84829b00"
        pr = "#1023" if "interleaved" in strategy_id else "#1022"
        evidence = [source.cite(path, f'"{strategy_id}"')]
        evidence.append(
            {
                "repository": REPOSITORY,
                "commit": git_rev(commit),
                "pull_request": pr,
                "summary": (
                    "PR text: experiment interval 103000018–115000011, 1,342 targets; "  # noqa: RUF001
                    "design kept after comparing K5 variants"
                ),
            }
        )
        return Judgment(
            "BACKTEST_SELECTED",
            "UNDETERMINED",
            "參數：用 103000018–115000011 回測比較後挑選，成績偏樂觀",  # noqa: RUF001
            "Design fixed after comparing K5 variants on experiment-mode replay "
            "through selection end 115000011.",
            "RESEARCH_BACKTEST_SELECTED",
            evidence,
            selection_end=BIG_SELECTION_END,
        )
    if strategy_id.startswith("research_causal_weighted_subset_odds_"):
        path = adapters + "biglotto_causal_weighted_subset_odds.py"
        return Judgment(
            "RULES_OR_MATH",
            "CONFIRMED_NO_FUTURE",
            TEXT["RULES_OR_MATH"],
            "Odds weights use a Beta(6, 43) prior equal to the 6-of-49 draw rule; "
            "ties break by a fixed hash.",
            "RULE_DERIVED_PRIOR",
            [
                source.cite(path, "_ALPHA = 6"),
                source.cite(path, "_BETA = 43"),
                source.cite(
                    path, "weights = tuple((count + _ALPHA) / (history_count - count + _BETA)"
                ),
            ],
        )
    if strategy_id.startswith("research_causal_hypergeometric_transition_"):
        path = adapters + "biglotto_causal_hypergeometric_transition.py"
        return Judgment(
            "SOURCE_UNKNOWN",
            "UNDETERMINED",
            TEXT["SOURCE_UNKNOWN"],
            "Hypergeometric base rates are exact, but the prior strength 100 "
            "has no recorded derivation.",
            "UNDERIVED_HYPERPARAMETER",
            [source.cite(path, "_P0 = tuple("), source.cite(path, "+ 100 * _P0[m]")],
        )
    if strategy_id.startswith("research_bocpd_conditional_portfolio_"):
        path = adapters + "biglotto_bocpd_conditional_portfolio.py"
        return Judgment(
            "SOURCE_UNKNOWN",
            "UNDETERMINED",
            TEXT["SOURCE_UNKNOWN"],
            "Hazard 1/100 and prior strength 100 have no recorded derivation.",
            "UNDERIVED_HYPERPARAMETER",
            [
                source.cite(path, "_HAZARD = 1 / 100"),
                source.cite(path, "_ALPHA = tuple(100 * p for p in _P0)"),
            ],
        )
    if strategy_id == "legacy_biglotto__evolution_engine__3df019c31ce4":
        return Judgment(
            "SOURCE_UNKNOWN",
            "UNDETERMINED",
            TEXT["SOURCE_UNKNOWN"],
            "Candidate selection is chronological, but population 80, 10 generations, "
            "seed 42 and the 50-draw validation are donor defaults without derivation.",
            "UNDERIVED_HYPERPARAMETER",
            [
                source.cite(
                    "src/lottolab/strategies/catalog.py",
                    "training:LEGACY_EVOLUTION_80_POPULATION_10_GENERATIONS_SEED_42",
                ),
                source.cite(adapters + "biglotto_evolution_causal.py", "_HOLDOUT_SIZE = 50"),
            ],
        )
    if strategy_id == "legacy_biglotto__test_cluster_cover__5b43959e7c55":
        path = adapters + "biglotto_wave9.py"
        return Judgment(
            "SOURCE_UNKNOWN",
            "UNDETERMINED",
            TEXT["SOURCE_UNKNOWN"],
            "Window and weights are hard-coded donor values with no derivation range.",
            "UNDERIVED_HYPERPARAMETER",
            [
                source.cite(path, "_COOCCURRENCE_WINDOW = 200"),
                source.cite(path, "((deviation, 2.0), (markov, 1.5), (statistical, 1.0))"),
            ],
            group_id="PRV1-G093",
        )
    if strategy_id == "legacy_biglotto__zone_momentum_predict__9e89f2b41add":
        path = adapters + "biglotto_batch15.py"
        return Judgment(
            "SOURCE_UNKNOWN",
            "UNDETERMINED",
            TEXT["SOURCE_UNKNOWN"],
            "Zone size and window are donor values; the donor docstring cites review "
            "draws 115000006 and 115000050 without saying which values came from them.",
            "UNDERIVED_HYPERPARAMETER",
            [
                source.cite(path, "(``115000006``, ``115000050``)"),
                source.cite(path, "``window_size=10``"),
            ],
            group_id="PRV1-G101",
        )
    raise AuditError(f"no rule for {strategy_id}")


def git_rev(revision: str) -> str:
    return subprocess.run(
        ["git", "-C", str(ROOT), "rev-parse", revision], check=True, capture_output=True, text=True
    ).stdout.strip()


def judge(
    source: Source,
    entry: JsonObject,
    entries: dict[tuple[str, str, str], JsonObject],
    specs: dict[str, tuple[str, str]],
    methods: dict[tuple[str, str], str],
) -> Judgment:
    strategy_id = cast(str, entry["strategy_id"])
    version = cast(str, entry["strategy_version"])
    if version.startswith("FIXED_BEST_KNOWN_LAYOUT"):
        return _fixed_layout(source, entry)
    if version.endswith("+layout_v1"):
        return _layout(source, entry, entries)
    if entry["lottery_type"] == "POWER_LOTTO" and strategy_id in specs:
        return _power_port(source, entry, entries, specs)
    if version.startswith("legacy-source-"):
        return _legacy_source(source, entry, methods[(strategy_id, version)])
    return _manual(source, entry, entries)


def _catalog_methods() -> dict[tuple[str, str], str]:
    path = ROOT / "src/lottolab/strategies/data/biglotto_full_strategy_catalog_v1.json"
    records = cast(list[JsonObject], json.loads(path.read_text(encoding="utf-8"))["records"])
    return {
        (cast(str, r["strategy_id"]), cast(str, r["strategy_version"])): cast(str, r["source_path"])
        for r in records
    }


def refresh_counts(document: JsonObject) -> None:
    entries = cast(list[JsonObject], document["entries"])
    order = ("SOURCE_UNKNOWN", "PENDING_AUDIT", "PORTED_ONLY", "BACKTEST_SELECTED", "RULES_OR_MATH")
    totals = Counter(cast(str, e["category"]) for e in entries)
    document["category_counts"] = {name: totals[name] for name in order}
    by_lottery: dict[str, dict[str, int]] = {}
    for lottery in sorted({cast(str, e["lottery_type"]) for e in entries}):
        counts = Counter(cast(str, e["category"]) for e in entries if e["lottery_type"] == lottery)
        by_lottery[lottery] = {name: counts[name] for name in order if counts[name]}
    document["category_counts_by_lottery"] = by_lottery


def classify(document: JsonObject, commit: str) -> dict[str, str]:
    """Classify pending rows of ``document`` in place; return unresolved reasons."""

    entries_list = cast(list[JsonObject], document["entries"])
    entries = {key_of(e): e for e in entries_list}
    source = Source(commit)
    specs = _power_specs()
    methods = _catalog_methods()
    failures: dict[str, str] = {}
    for _ in range(4):  # parents resolve before their layouts and ports
        for entry in entries_list:
            if entry["category"] != "PENDING_AUDIT":
                continue
            try:
                result = judge(source, entry, entries, specs, methods)
            except (AuditError, KeyError) as error:
                failures["|".join(key_of(entry))] = str(error)
                continue
            failures.pop("|".join(key_of(entry)), None)
            audit = cast(JsonObject, entry.get("audit") or {})
            audit[AUDIT_KEY] = {
                "rule": result.rule,
                "evidence_commit": commit,
                "parent_key": list(result.parent) if result.parent else None,
                "selection_end": result.selection_end,
            }
            entry.update(
                category=result.category,
                lookahead_status=result.lookahead,
                display_text=result.text,
                reason=result.reason,
                group_id=result.group_id or entry.get("group_id"),
                audit=audit,
                evidence=result.evidence,
            )
    refresh_counts(document)
    return failures


def _classifier(
    key: str, extra: list[DonorLine] | None = None
) -> Callable[[JsonObject, str], dict[str, str]]:
    if key == SRC2_KEY:
        return lambda document, commit: classify_unknown(document, commit, extra or [])
    return classify


def apply(commit: str, key: str = AUDIT_KEY, extra: list[DonorLine] | None = None) -> JsonObject:
    document = cast(JsonObject, json.loads(REGISTRY.read_text(encoding="utf-8")))
    entries_list = cast(list[JsonObject], document["entries"])
    before = Counter(cast(str, e["category"]) for e in entries_list)
    failures = _classifier(key, extra)(document, commit)
    REGISTRY.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {
        "before": dict(before),
        "after": dict(Counter(cast(str, e["category"]) for e in entries_list)),
        "lookahead_after": dict(Counter(cast(str, e["lookahead_status"]) for e in entries_list)),
        "unresolved": failures,
    }


def verify(
    sample: int,
    seed: int,
    base: str,
    key: str = AUDIT_KEY,
    extra: list[DonorLine] | None = None,
) -> JsonObject:
    """Re-check quotes and re-derive sampled judgments from the pre-audit registry.

    MSA citations are re-read from Git objects; donor citations, whose repository
    is not in this checkout, are matched against the PRV1 records in ``base``.
    """

    document = cast(JsonObject, json.loads(REGISTRY.read_text(encoding="utf-8")))
    audited = [
        e
        for e in cast(list[JsonObject], document["entries"])
        if key in cast(JsonObject, e.get("audit") or {})
    ]
    chosen = random.Random(seed).sample(audited, min(sample, len(audited)))
    differences: list[JsonObject] = []
    checked = 0
    first_audit = cast(JsonObject, cast(JsonObject, chosen[0]["audit"])[key])
    commit = cast(str, first_audit["evidence_commit"])
    base_registry = git_show(git_rev(base), "config/strategy_parameter_sources.json")
    rebuilt = cast(JsonObject, json.loads(base_registry))
    donors = {
        (d.path, d.line, d.quote, d.commit, d.date, d.recorded_in)
        for lines in donor_index(rebuilt, extra or []).values()
        for d in lines
    }
    _classifier(key, extra)(rebuilt, commit)
    rebuilt_rows = {key_of(e): e for e in cast(list[JsonObject], rebuilt["entries"])}
    fields = ("category", "lookahead_status", "display_text", "reason", "group_id", "evidence")
    for entry in chosen:
        again = rebuilt_rows[key_of(entry)]
        for name in fields:
            if again.get(name) != entry.get(name):
                differences.append({"key": list(key_of(entry)), "field": name})
        audit = cast(JsonObject, cast(JsonObject, entry["audit"])[key])
        if again.get("audit") and cast(JsonObject, again["audit"]).get(key) != audit:
            differences.append({"key": list(key_of(entry)), "field": f"audit.{key}"})
        for item in cast(list[Evidence], entry["evidence"]):
            if item.get("repository") == DONOR_REPOSITORY:
                checked += 1
                record = tuple(
                    item[name]
                    for name in ("path", "line", "quote", "commit", "date", "recorded_in")
                )
                if record not in donors:
                    differences.append({"key": list(key_of(entry)), "donor": item["path"]})
                continue
            if "line" not in item:
                git_rev(cast(str, item["commit"]))
                checked += 1
                continue
            text = git_show(cast(str, item["commit"]), cast(str, item["path"])).splitlines()
            line = cast(int, item["line"])
            checked += 1
            if not (0 < line <= len(text)) or cast(str, item["quote"]) not in text[line - 1]:
                differences.append({"key": list(key_of(entry)), "path": item["path"], "line": line})
    return {
        "sampled_rows": [list(key_of(e)) for e in chosen],
        "judgments_rederived": len(chosen),
        "citations_checked": checked,
        "differences": differences,
    }


# ─── SRC2: second-round audit of the PRV1 "source unknown" rows ──────────────

SRC2_KEY: Final = "src2"
# Selection-end draw and its draw date per lottery (dates read from the draw table,
# rows at or before each selection end only).  A parameter fixed on or before that
# date cannot have seen any later draw.
SELECTION_END: Final = {
    "BIG_LOTTO": ("115000011", "2026-02-06"),
    "DAILY_539": ("115000102", "2026-04-25"),
    "POWER_LOTTO": ("114000065", "2025-08-14"),
}
DONOR_REPOSITORY: Final = "number-pattern-research"
_ADAPTERS: Final = "src/lottolab/strategies/adapters/"
_APPLICATION: Final = "src/lottolab/application/"

# Rows whose code has no tunable value: every constant is the game rule (pool,
# pick count, half of the pick count) or the full history.  key -> (path, needles)
_NO_TUNABLE: Final[dict[tuple[str, str], tuple[str, tuple[str, ...], str]]] = {
    ("BIG_LOTTO", "legacy_biglotto__frontend_bayesian_strategy__baa3045817fb"): (
        _ADAPTERS + "biglotto_frontend_bayesian.py",
        ("_PICK = 6", "probabilities[i] = prior_prob[i] * (1.0 + likelihood_score)"),
        "Full-history frequency prior times first-order transition likelihood; "
        "the only constants are the 6-of-49 rule.",
    ),
    ("BIG_LOTTO", "legacy_biglotto__frontend_frequency_strategy__2e3e8febb5f1"): (
        _ADAPTERS + "biglotto_frontend_frequency.py",
        ("_PICK_COUNT: Final = 6", "key=lambda item: (-item[1], item[0]),"),
        "Full-history frequency ranking; the only constants are the 6-of-49 rule.",
    ),
    ("BIG_LOTTO", "legacy_biglotto__frontend_hot_cold_mix_strategy__92e0540fac02"): (
        _ADAPTERS + "biglotto_frontend_hot_cold.py",
        ("hot_count = (_PICK_COUNT + 1) // 2", "selected = [*hot_pool[:hot_count]"),
        "Full-history hottest half and coldest half of the pick count; the 10-number "
        "pools are never cut below three, so they do not change the ticket.",
    ),
    ("BIG_LOTTO", "legacy_biglotto__frontend_markov_strategy__2fc1cafea55c"): (
        _ADAPTERS + "biglotto_frontend_markov.py",
        ("_PICK = 6", "transition_matrix[current_number][next_number] += 1"),
        "Full-history first-order transition counts; the only constants are the 6-of-49 rule.",
    ),
    ("BIG_LOTTO", "legacy_biglotto__frontend_odd_even_balance_strategy__5b7f125437d0"): (
        _ADAPTERS + "biglotto_frontend_odd_even.py",
        ("_PICK_COUNT: Final = 6", "if (number % 2 != 0) is target_parity_is_odd"),
        "Full-history frequency within the more frequent parity; the only constants "
        "are the 6-of-49 rule.",
    ),
    ("BIG_LOTTO", "legacy_biglotto__pure_cold_predict__9e89f2b41add"): (
        _ADAPTERS + "biglotto_batch15.py",
        ("def _pure_cold_predict(", "predicted = [number for number, _gap in sorted_by_gap[:6]]"),
        "The pick-count numbers with the longest current gap; no other constant.",
    ),
    ("DAILY_539", "t539_biglotto_pure_cold_1bet"): (
        _ADAPTERS + "biglotto_batch15_cross_lottery_core.py",
        (
            "def pure_cold_predict(",
            "return _ticket([number for number, _gap in ranked[: game.pick_count]], game)",
        ),
        "The pick-count numbers with the longest current gap; no other constant.",
    ),
    ("BIG_LOTTO", "research_cwmc_fixed_k5"): (
        _APPLICATION + "biglotto_marginal_coverage.py",
        ('strategy_id = "research_cwmc_fixed_k5"', "return BEST_LAYOUT_TICKETS[5]"),
        "Always returns the draw-free best-known five-ticket layout chosen by exact "
        "win probability.",
    ),
    ("BIG_LOTTO", "research_cwmc_fixed_disjoint_k5_r2"): (
        _APPLICATION + "biglotto_wide_marginal_coverage.py",
        ('strategy_id = "research_cwmc_fixed_disjoint_k5_r2"', "return BEST_LAYOUT_TICKETS[5]"),
        "Always returns the draw-free best-known five-ticket layout chosen by exact "
        "win probability.",
    ),
}

# CWMC K5 research modules -> the PR that compared the variants on the
# 103000018-115000011 experiment interval (holdout not read).
_CWMC_PRS: Final[dict[str, tuple[str, str]]] = {
    _APPLICATION + "biglotto_marginal_coverage.py": ("5841e3fb", "#912"),
    _APPLICATION + "biglotto_wide_marginal_coverage.py": ("031c091b", "#916"),
    _APPLICATION + "biglotto_swap_k5.py": ("8ce92bca", "#924"),
    _APPLICATION + "biglotto_rank30_k5.py": ("f54342ab", "#923"),
    _APPLICATION + "biglotto_cross_k5.py": ("7e9207fd", "#936"),
    _APPLICATION + "biglotto_front12_k5.py": ("6c67eb7d", "#934"),
}

# DAILY_539 Batch-15 wrappers -> their BIG_LOTTO producer (same donor function).
_T539_BATCH15: Final[dict[str, str]] = {
    "t539_biglotto_cold_hunter_1bet": "legacy_biglotto__cold_hunter_predict__9e89f2b41add",
    "t539_biglotto_short_window_deviation_1bet": (
        "legacy_biglotto__short_window_deviation_predict__9e89f2b41add"
    ),
    "t539_biglotto_rebound_aware_1bet": "legacy_biglotto__rebound_aware_predict__9e89f2b41add",
    "t539_biglotto_zone_momentum_1bet": "legacy_biglotto__zone_momentum_predict__9e89f2b41add",
    "t539_biglotto_pure_cold_1bet": "legacy_biglotto__pure_cold_predict__9e89f2b41add",
    "t539_biglotto_moderate_rank_1bet": "legacy_biglotto__moderate_rank_predict__9e89f2b41add",
    "t539_biglotto_gap_pressure_1bet": "legacy_biglotto__gap_pressure_scorer__5e862ef27ee6",
    "t539_biglotto_dm_dms_2bet": "legacy_biglotto__test_dm_dms_biglotto__bad71858012d",
    "t539_biglotto_dms_1bet": "legacy_biglotto__test_dms_biglotto__10e39919c3a1",
}

_NUMBER: Final = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?(?![\w.])")
_WORD: Final = re.compile(r"[a-z]{3,}")
_GENERIC: Final = frozenset(
    (
        "history",
        "return",
        "float",
        "number",
        "numbers",
        "range",
        "sorted",
        "items",
        "lambda",
        "item",
        "value",
        "values",
        "count",
        "self",
        "final",
        "tuple",
        "list",
        "dict",
        "none",
        "true",
        "false",
        "print",
        "score",
        "scores",
        "draw",
        "draws",
        "strict",
        "enumerate",
        "index",
        "reverse",
        "for",
        "int",
        "len",
        "min",
        "max",
        "sum",
        "set",
        "num",
        "nums",
        "abs",
        "not",
        "and",
        "the",
        "def",
        "key",
        "get",
    )
)


def _t539_parents() -> dict[str, str]:
    sys.path.insert(0, str(ROOT / "src"))
    from lottolab.strategies.adapters.daily539_biglotto_portable import (
        DAILY539_BIGLOTTO_PORTABLE_SPECS,
    )

    parents = {
        spec.strategy_id: spec.source_strategy_id for spec in DAILY539_BIGLOTTO_PORTABLE_SPECS
    }
    parents.update(_T539_BATCH15)
    return parents


def _words(text: str) -> set[str]:
    return {w for w in _WORD.findall(text.lower().replace("_", " ")) if w not in _GENERIC}


def code_line(text: str) -> bool:
    stripped = text.strip()
    if re.match(r"""^(['"])[^'"]*\1\s*:""", stripped):  # a dict entry such as 'gap': 0.10,
        return True
    return not (
        stripped.startswith(("#", '"', "'", "-", "*"))
        or "print(" in stripped
        or re.match(r"^\d+\.\s", stripped) is not None
    )


def _msa_block(source: Source, path: str, line: int) -> list[tuple[int, str]]:
    """The cited MSA line plus, for an open literal, the lines up to its end."""

    lines = source.lines(path)
    block = [(line, lines[line - 1])]
    if lines[line - 1].rstrip().endswith(("{", "(", "[")):
        for number in range(line + 1, min(line + 30, len(lines)) + 1):
            if lines[number - 1].strip().startswith((")", "}", "]")):
                break
            block.append((number, lines[number - 1]))
    return block


@dataclass(frozen=True)
class DonorLine:
    path: str
    line: int
    quote: str
    commit: str
    date: str
    recorded_in: str = "PRV1 d_parameter_audit"

    def evidence(self) -> Evidence:
        return {
            "repository": DONOR_REPOSITORY,
            "commit": self.commit,
            "date": self.date,
            "path": self.path,
            "line": self.line,
            "quote": self.quote,
            "recorded_in": self.recorded_in,
        }


def donor_index(
    document: JsonObject, extra: Iterable[DonorLine] = ()
) -> dict[str, list[DonorLine]]:
    """Every donor line PRV1 recorded at a parameter value's first appearance.

    ``extra`` lines (``git blame`` at the frozen donor commit, from ``donor-lines``)
    replace a PRV1 record of the same line: blame dates the line's current text.
    """

    index: dict[str, dict[tuple[int, str], DonorLine]] = {}
    for group in cast(list[JsonObject], document.get("parameter_groups", [])):
        audit = cast(JsonObject, group.get("d_parameter_audit") or {})
        for record in cast(list[JsonObject], audit.get("parameter_value_first_appearances", [])):
            path = cast(str, record["path"])
            for hit in cast(list[JsonObject], record["line_hits"]):
                key = (cast(int, hit["line"]), cast(str, hit["quote"]))
                candidate = DonorLine(
                    path, key[0], key[1], cast(str, record["commit"]), cast(str, record["date"])
                )
                known = index.setdefault(path, {}).get(key)
                if known is None or candidate.date < known.date:
                    index[path][key] = candidate
    for line in extra:
        index.setdefault(line.path, {})[(line.line, line.quote)] = line
    return {
        path: sorted(lines.values(), key=lambda d: (d.date, d.line))
        for path, lines in index.items()
    }


def donor_paths_by_msa_file(document: JsonObject) -> dict[str, set[str]]:
    """Donor files that PRV1 found referenced from each MSA implementation file."""

    result: dict[str, set[str]] = {}
    for group in cast(list[JsonObject], document.get("parameter_groups", [])):
        for candidate in cast(list[JsonObject], group.get("source_candidates", [])):
            msa = candidate.get("msa_path")
            if isinstance(msa, str):
                result.setdefault(msa, set()).add(cast(str, candidate["path"]))
    return result


def _parameter_values(
    source: Source, group: JsonObject
) -> Iterable[tuple[str, int, str, str, set[str], set[str]]]:
    """Each non-trivial number on every cited MSA parameter line, with its context."""

    for position in cast(list[JsonObject], group.get("evidence", [])):
        path, line = cast(str, position["path"]), cast(int, position["line"])
        block = _msa_block(source, path, line)
        text = " ".join(t for _, t in block)
        names, numbers = _words(text), set(_NUMBER.findall(text))
        for number, line_text in block:
            for value in _NUMBER.findall(line_text.split("#")[0]):
                if value not in ("0", "1", "-1"):
                    yield path, number, line_text, value, names, numbers


def donor_matches(quote: str, value: str, names: set[str], numbers: set[str]) -> bool:
    """Same number on a donor code line, plus a shared name or two shared numbers."""

    found = set(_NUMBER.findall(quote))
    if value not in found or not code_line(quote):
        return False
    return bool(_words(quote) & names) or len(found & numbers) >= 2


def donor_fixed(
    source: Source,
    group: JsonObject,
    index: dict[str, list[DonorLine]],
    donors_of: dict[str, set[str]],
) -> tuple[str, list[Evidence]] | list[str]:
    """Latest date by which every cited parameter value was in the donor.

    Each non-trivial number on every cited MSA parameter line must match a donor
    code line (same number, plus a shared name or two shared numbers) in one of
    the group's donor paths.  Returns the date and citations, or what is missing.
    """

    audit = cast(JsonObject, group.get("d_parameter_audit") or {})
    own = {cast(str, c["path"]) for c in cast(list[JsonObject], group.get("source_candidates", []))}
    own |= {
        cast(str, r["path"])
        for r in cast(list[JsonObject], audit.get("parameter_value_first_appearances", []))
    }
    missing: list[str] = []
    evidence: list[Evidence] = []
    dates: list[str] = []
    for path, number, line_text, value, names, numbers in _parameter_values(source, group):
        paths = own | donors_of.get(path, set())
        matches = [
            donor
            for donor_path in sorted(paths)
            for donor in index.get(donor_path, [])
            if donor_matches(donor.quote, value, names, numbers)
        ]
        if not matches:
            missing.append(f"{path}:{number} value {value}")
            continue
        best = max(matches, key=lambda d: (d.date, d.path, d.line))  # latest = conservative
        dates.append(best.date)
        evidence.append(source.cite(path, line_text.strip(), after=number - 1))
        evidence.append(best.evidence())
    if missing or not dates:
        return missing or ["no parameter value recorded for the group"]
    unique: list[Evidence] = []
    for item in evidence:
        if item not in unique:
            unique.append(item)
    return max(dates), unique


def _timing(lottery: str, fixed: tuple[str, list[Evidence]], suffix: str = "") -> Judgment | None:
    date, evidence = fixed
    end, end_date = SELECTION_END[lottery]
    if date > end_date:
        return None
    return Judgment(
        "BACKTEST_SELECTED",
        "CONFIRMED_NO_FUTURE",
        f"參數：最晚 {date} 已固定，早於挑選期終點 {end}；推導未記錄，按回測挑選看待"  # noqa: RUF001
        + suffix,
        f"Every parameter value was in the donor by {date}, on or before the "
        f"{end} selection-end draw date {end_date}; any data-driven choice could "
        "only use draws inside the selection period.",
        "DONOR_FIXED_BEFORE_SELECTION_END",
        evidence,
        selection_end=f"<= {date}",
    )


def _unknown(
    missing: list[str], rule: str = "STILL_UNKNOWN", evidence: list[Evidence] | None = None
) -> Judgment:
    return Judgment(
        "SOURCE_UNKNOWN",
        "UNDETERMINED",
        TEXT["SOURCE_UNKNOWN"],
        "Missing: " + "; ".join(missing[:6]) + (" ..." if len(missing) > 6 else ""),
        rule,
        evidence or [],
    )


def _positions(source: Source, group: JsonObject | None) -> list[Evidence]:
    """Re-cite the group's MSA parameter lines that still lack a derivation."""

    if group is None:
        return []
    return [
        source.cite(cast(str, p["path"]), cast(str, p["quote"]), after=cast(int, p["line"]) - 1)
        for p in cast(list[JsonObject], group.get("evidence", []))
    ]


def _port_evidence(source: Source, strategy_id: str, parent_id: str) -> list[Evidence]:
    if strategy_id in _T539_BATCH15:
        path = _ADAPTERS + "daily539_biglotto_batch15.py"
        core = _ADAPTERS + "biglotto_batch15_cross_lottery_core.py"
        return [
            source.cite(path, f'strategy_id = "{strategy_id}"'),
            source.cite(core, "keeps the same donor control flow while taking the"),
        ]
    path = _ADAPTERS + "daily539_biglotto_portable.py"
    parent = source.cite(path, f'"{parent_id}",')
    return [parent, source.cite(path, f'"{strategy_id}",', after=cast(int, parent["line"]))]


def judge_unknown(
    source: Source,
    entry: JsonObject,
    entries: dict[tuple[str, str, str], JsonObject],
    groups: dict[str, JsonObject],
    index: dict[str, list[DonorLine]],
    t539: dict[str, str],
    donors_of: dict[str, set[str]],
) -> Judgment:
    lottery = cast(str, entry["lottery_type"])
    strategy_id = cast(str, entry["strategy_id"])
    version = cast(str, entry["strategy_version"])
    if version.endswith("+layout_v1"):
        result = _layout(source, entry, entries)
        if result.category == "SOURCE_UNKNOWN":
            raise AuditError("parent still unknown")
        return result
    if (lottery, strategy_id) in _NO_TUNABLE:
        path, needles, reason = _NO_TUNABLE[(lottery, strategy_id)]
        evidence = [source.cite(path, needle) for needle in needles]
        if "BEST_LAYOUT_TICKETS" in needles[-1]:
            layout = _APPLICATION + "biglotto_best_layout.py"
            evidence.append(source.cite(layout, "best-known layouts for Big Lotto tickets"))
        return Judgment(
            "RULES_OR_MATH",
            "CONFIRMED_NO_FUTURE",
            TEXT["RULES_OR_MATH"],
            reason,
            "NO_TUNABLE_PARAMETER",
            evidence,
        )
    if strategy_id.startswith("research_cwmc_"):
        for path, (commit, pr) in _CWMC_PRS.items():
            try:
                definition = source.cite(path, f'strategy_id = "{strategy_id}"')
            except AuditError:
                continue
            return Judgment(
                "BACKTEST_SELECTED",
                "UNDETERMINED",
                "參數：用 103000018–115000011 回測比較後挑選，成績偏樂觀",  # noqa: RUF001
                "K5 variant fixed after comparing variants on experiment-mode replay "
                "103000018-115000011 (holdout not read).",
                "RESEARCH_BACKTEST_SELECTED",
                [
                    definition,
                    {
                        "repository": REPOSITORY,
                        "commit": git_rev(commit),
                        "pull_request": pr,
                        "summary": "PR text: BIG_LOTTO K5 experiment 103000018–115000011, "  # noqa: RUF001
                        "1,342 targets; variants compared; holdout not read",
                    },
                ],
                selection_end=BIG_SELECTION_END,
            )
    if lottery == "DAILY_539" and strategy_id in t539:
        parent_key = ("BIG_LOTTO", t539[strategy_id], "v0.1")
        parent = entries.get(parent_key)
        if parent is None:
            raise AuditError(f"port parent {parent_key} not in registry")
        port = _port_evidence(source, strategy_id, parent_key[1])
        if parent["category"] != "SOURCE_UNKNOWN":
            return _inherit(
                parent,
                "DAILY539_PORT_OF_BIG_LOTTO",
                f"Cross-lottery port of BIG_LOTTO {parent_key[1]}; parameter source follows "
                "that parent.",
                port,
                suffix="（沿用大樂透原策略）",  # noqa: RUF001
            )
        group = groups.get(cast(str, parent.get("group_id") or ""))
        fixed = (
            donor_fixed(source, group, index, donors_of) if group else ["parent has no PRV1 group"]
        )
        if isinstance(fixed, tuple):
            judged = _timing(lottery, (fixed[0], port + fixed[1]), "（沿用大樂透原策略）")  # noqa: RUF001
            if judged is not None:
                return judged
            fixed = [f"parent values fixed {fixed[0]}, after 539 selection end"]
        return _unknown(
            [f"BIG_LOTTO parent {parent_key[1]}: " + m for m in fixed],
            evidence=port + _positions(source, group),
        )
    group = groups.get(cast(str, entry.get("group_id") or ""))
    if group is None:
        return _unknown(["no PRV1 parameter group; donor derivation not recorded"])
    fixed = donor_fixed(source, group, index, donors_of)
    if isinstance(fixed, tuple):
        judged = _timing(lottery, fixed)
        if judged is not None:
            return judged
        end, end_date = SELECTION_END[lottery]
        fixed = [
            f"donor values first recorded {fixed[0]}, after {end} ({end_date}); "
            "earlier donor history or derivation needed"
        ]
    return _unknown(fixed, evidence=_positions(source, group))


def classify_unknown(
    document: JsonObject, commit: str, extra: Iterable[DonorLine] = ()
) -> dict[str, str]:
    """Second-round audit of PRV1 ``SOURCE_UNKNOWN`` rows that PSA1 did not touch."""

    entries_list = cast(list[JsonObject], document["entries"])
    entries = {key_of(e): e for e in entries_list}
    groups = {
        cast(str, g["group_id"]): g for g in cast(list[JsonObject], document["parameter_groups"])
    }
    index = donor_index(document, extra)
    donors_of = donor_paths_by_msa_file(document)
    source = Source(commit)
    t539 = _t539_parents()
    targets = [e for e in entries_list if e["category"] == "SOURCE_UNKNOWN" and _open(e)]
    pending = {key_of(e) for e in targets}
    failures: dict[str, str] = {}
    for _ in range(3):  # parents resolve before their layouts
        for entry in targets:
            if key_of(entry) not in pending:
                continue
            try:
                result = judge_unknown(source, entry, entries, groups, index, t539, donors_of)
            except (AuditError, KeyError) as error:
                failures["|".join(key_of(entry))] = str(error)
                continue
            failures.pop("|".join(key_of(entry)), None)
            pending.discard(key_of(entry))
            _record(entry, result, commit, SRC2_KEY)
    for entry in targets:  # layouts whose parent stayed unknown
        if key_of(entry) in pending:
            reason = failures.pop("|".join(key_of(entry)), "parent still unknown")
            parent = cast(JsonObject, entry["audit"]).get("parent_key")
            _record(entry, _unknown([reason], "LAYOUT_PARENT_UNKNOWN"), commit, SRC2_KEY, parent)
    _follow_relabelled_parents(entries_list, entries, commit)
    refresh_counts(document)
    return failures


def _open(entry: JsonObject) -> bool:
    """Not judged yet, or judged unknown before (a rerun with donor lines may settle it)."""

    audit = cast(JsonObject, entry.get("audit") or {})
    if AUDIT_KEY in audit:
        return False
    previous = cast(JsonObject | None, audit.get(SRC2_KEY))
    return previous is None or previous.get("rule") in ("STILL_UNKNOWN", "LAYOUT_PARENT_UNKNOWN")


def _follow_relabelled_parents(
    entries_list: list[JsonObject], entries: dict[tuple[str, str, str], JsonObject], commit: str
) -> None:
    """PSA1 rows that inherit from a row SRC2 relabelled take the new label too."""

    changed = True
    while changed:
        changed = False
        for entry in entries_list:
            audit = cast(JsonObject, entry.get("audit") or {})
            psa1 = cast(JsonObject | None, audit.get(AUDIT_KEY))
            if psa1 is None or not psa1.get("parent_key"):
                continue
            parent = entries[cast(tuple[str, str, str], tuple(cast(list[str], psa1["parent_key"])))]
            if SRC2_KEY not in cast(JsonObject, parent["audit"]):
                continue
            if parent["category"] == entry["category"] and (
                parent["lookahead_status"] == entry["lookahead_status"]
            ):
                continue
            suffix = "（沿用大樂透原策略）" if psa1["rule"] == "POWER_PORT_OF_BIG_LOTTO" else ""  # noqa: RUF001
            result = _inherit(
                parent,
                "FOLLOWS_RELABELLED_PARENT",
                cast(str, entry["reason"]),
                cast(list[Evidence], entry["evidence"]),
                suffix=suffix,
            )
            _record(entry, result, commit, SRC2_KEY)
            changed = True


def _record(
    entry: JsonObject,
    result: Judgment,
    commit: str,
    key: str,
    parent: object = None,
) -> None:
    audit = cast(JsonObject, entry.get("audit") or {})
    audit[key] = {
        "rule": result.rule,
        "evidence_commit": commit,
        "parent_key": list(result.parent) if result.parent else parent,
        "selection_end": result.selection_end,
    }
    if result.category == "SOURCE_UNKNOWN":
        cast(JsonObject, audit[key])["missing"] = result.reason
        entry["audit"] = audit
        if result.evidence:
            entry["evidence"] = result.evidence
        return
    entry.update(
        category=result.category,
        lookahead_status=result.lookahead,
        display_text=result.text,
        reason=result.reason,
        group_id=result.group_id or entry.get("group_id"),
        audit=audit,
        evidence=result.evidence,
    )


def _donor_git(repository: Path, *args: str) -> str:
    environment = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    result = subprocess.run(
        ["git", "-C", str(repository), *args],
        check=False,
        capture_output=True,
        env=environment,
    )
    if result.returncode != 0:
        raise AuditError(f"donor git {args[0]} failed")
    return result.stdout.decode("utf-8", errors="replace")


def blame_line(repository: Path, commit: str, path: str, line: int) -> tuple[str, str]:
    """The commit that gave the line its current text, and that commit's local date."""

    porcelain = _donor_git(
        repository, "blame", "--porcelain", "-L", f"{line},{line}", commit, "--", path
    )
    sha = porcelain.split(" ", 1)[0]
    fields = dict(
        row.split(" ", 1)
        for row in porcelain.splitlines()[1:]
        if " " in row and not row.startswith("\t")
    )
    stamp = int(fields["committer-time"])
    zone = fields.get("committer-tz", "+0000")
    offset = (1 if zone[0] == "+" else -1) * (int(zone[1:3]) * 60 + int(zone[3:5]))
    moment = datetime.fromtimestamp(stamp, tz=UTC) + timedelta(minutes=offset)
    return sha, moment.date().isoformat()


def donor_lines(
    document: JsonObject, commit: str, repository: Path, donor_commit: str
) -> list[DonorLine]:
    """Read-only: blame every donor line that matches a still-unknown parameter value.

    Only the donor files PRV1 linked to each MSA file are read, at ``donor_commit``.
    """

    source = Source(commit)
    groups = {
        cast(str, g["group_id"]): g for g in cast(list[JsonObject], document["parameter_groups"])
    }
    entries = {key_of(e): e for e in cast(list[JsonObject], document["entries"])}
    donors_of = donor_paths_by_msa_file(document)
    t539 = _t539_parents()
    wanted: set[str] = set()
    for entry in entries.values():
        audit = cast(JsonObject, cast(JsonObject, entry.get("audit") or {}).get(SRC2_KEY) or {})
        if audit.get("rule") != "STILL_UNKNOWN":
            continue
        strategy_id = cast(str, entry["strategy_id"])
        if entry["lottery_type"] == "DAILY_539" and strategy_id in t539:
            entry = entries.get(("BIG_LOTTO", t539[strategy_id], "v0.1"), entry)
        if isinstance(entry.get("group_id"), str):
            wanted.add(cast(str, entry["group_id"]))
    texts: dict[str, list[str]] = {}
    found: dict[tuple[str, int], DonorLine] = {}
    for group_id in sorted(wanted & set(groups)):
        group = groups[group_id]
        own = {
            cast(str, c["path"]) for c in cast(list[JsonObject], group.get("source_candidates", []))
        }
        for path, _number, _text, value, names, numbers in _parameter_values(source, group):
            for donor_path in sorted(own | donors_of.get(path, set())):
                if donor_path not in texts:
                    try:
                        texts[donor_path] = _donor_git(
                            repository, "show", f"{donor_commit}:{donor_path}"
                        ).splitlines()
                    except AuditError:
                        texts[donor_path] = []
                for number, quote in enumerate(texts[donor_path], start=1):
                    key = (donor_path, number)
                    if key in found or not donor_matches(quote.strip(), value, names, numbers):
                        continue
                    sha, date = blame_line(repository, donor_commit, donor_path, number)
                    found[key] = DonorLine(
                        donor_path, number, quote.strip(), sha, date, f"git blame at {donor_commit}"
                    )
    return sorted(found.values(), key=lambda d: (d.path, d.line))


def load_donor_lines(path: Path | None) -> list[DonorLine]:
    if path is None:
        return []
    rows = cast(list[JsonObject], json.loads(path.read_text(encoding="utf-8")))
    return [
        DonorLine(
            cast(str, r["path"]),
            cast(int, r["line"]),
            cast(str, r["quote"]),
            cast(str, r["commit"]),
            cast(str, r["date"]),
            cast(str, r["recorded_in"]),
        )
        for r in rows
    ]


LOTTERIES: Final = ("BIG_LOTTO", "POWER_LOTTO", "DAILY_539")


def _digest(value: object) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class RankingStore(Protocol):
    def official_ranking_snapshot(
        self, lottery_type: str, window: str = "FULL"
    ) -> AbstractContextManager[tuple[list[JsonObject], Iterable[JsonObject], Iterable[object]]]:
        """Read-only ranking rows of one lottery and window."""
        ...


def ranking_digests(
    store: RankingStore, registries: dict[str, object], window: str = "FULL"
) -> JsonObject:
    """Hash each lottery's ranking rows with every registry; only labels may differ.

    ``store`` is a read-only ``SQLiteBackfillStore``; ``registries`` maps a label
    to a ``StrategyParameterSourceRegistry``.
    """

    sys.path.insert(0, str(ROOT / "src"))
    from lottolab.application.replay_official_ranking import aggregate_ranking
    from lottolab.application.strategy_parameter_sources import (
        StrategyParameterSourceRegistry,
        source_fields_for_row,
    )

    result: JsonObject = {}
    for lottery in LOTTERIES:
        with store.official_ranking_snapshot(lottery, window) as (targets, cells, lineage):
            rows = aggregate_ranking(
                lottery, window, targets, cells, {}, lineage_resolutions=lineage
            )
        rows = cast(list[JsonObject], json.loads(json.dumps(rows)))
        by_label: JsonObject = {}
        for label, registry in registries.items():
            typed = cast(StrategyParameterSourceRegistry, registry)
            annotated = [
                {
                    **row,
                    **source_fields_for_row(
                        typed,
                        lottery_type=lottery,
                        strategy_id=str(row.get("strategy_id", "")),
                        strategy_version=str(row.get("strategy_version", "")),
                    ),
                }
                for row in rows
            ]
            stripped = [
                {k: v for k, v in row.items() if not k.startswith("parameter_")}
                for row in annotated
            ]
            ranked = [row for row in annotated if row.get("rank") is not None]
            by_label[label] = {
                "rows_without_labels_sha256": _digest(stripped),
                "ranked_rows": len(ranked),
                "ranked_by_lookahead": dict(
                    Counter(str(row["parameter_lookahead_status"]) for row in ranked)
                ),
            }
        digests = {
            cast(JsonObject, value)["rows_without_labels_sha256"] for value in by_label.values()
        }
        result[lottery] = {
            "window": window,
            "ranking_rows_sha256": _digest(rows),
            "registries": by_label,
            "identical_without_labels": len(digests) == 1,
        }
    return result


def ranking_sha(database: Path, base: str, window: str) -> JsonObject:
    sys.path.insert(0, str(ROOT / "src"))
    import tempfile

    from lottolab.application.strategy_parameter_sources import load_strategy_parameter_sources
    from lottolab.infrastructure.persistence.replay_backfill_store import SQLiteBackfillStore

    with tempfile.TemporaryDirectory() as folder:
        base_path = Path(folder) / "base.json"
        base_path.write_text(
            git_show(git_rev(base), "config/strategy_parameter_sources.json"), encoding="utf-8"
        )
        registries: dict[str, object] = {
            "base": load_strategy_parameter_sources(base_path),
            "current": load_strategy_parameter_sources(REGISTRY),
        }
        store = SQLiteBackfillStore(database, read_only=True)
        return ranking_digests(store, registries, window)


def cli_path(value: Path) -> Path:
    """Anchor a relative command-line path at the current directory.

    No ``resolve()``: symlinks and ``..`` stay visible, so the store's own path
    checks (absolute, no symlinks, project boundary) still see every part.
    """

    return value if value.is_absolute() else Path.cwd() / value


def ranking_database(value: Path) -> Path:
    """The ``--database`` file as an absolute path; ``ValueError`` explains a refusal."""

    database = cli_path(value)
    if not database.is_file():
        raise ValueError(f"database file not found: {database}")
    sys.path.insert(0, str(ROOT / "src"))
    from lottolab.infrastructure.persistence.replay_backfill_store import (
        validate_database_path,
    )

    validate_database_path(database)
    return database


def _input_path(parser: argparse.ArgumentParser, option: str, value: Path, *, folder: bool) -> Path:
    path = cli_path(value)
    if not (path.is_dir() if folder else path.is_file()):
        kind = "directory" if folder else "file"
        parser.error(f"{option} {kind} not found: {path} (from {value} in {Path.cwd()})")
    return path


def main() -> NoReturn:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    apply_parser = sub.add_parser("apply")
    apply_parser.add_argument("--commit", required=True)
    apply_parser.add_argument(
        "--round",
        choices=(AUDIT_KEY, SRC2_KEY),
        default=AUDIT_KEY,
        help="psa1: pending rows; src2: PRV1 source-unknown rows",
    )
    apply_parser.add_argument("--donor-lines", type=Path, help="output of donor-lines (src2)")
    verify_parser = sub.add_parser("verify")
    verify_parser.add_argument("--round", choices=(AUDIT_KEY, SRC2_KEY), default=AUDIT_KEY)
    verify_parser.add_argument("--donor-lines", type=Path)
    lines_parser = sub.add_parser(
        "donor-lines", help="read-only: git blame donor lines for still-unknown values"
    )
    lines_parser.add_argument("--donor-repo", type=Path, required=True)
    lines_parser.add_argument("--donor-commit", default="49a25effa62fc24f40789c16be6f11bdfb41a4a9")
    lines_parser.add_argument("--commit", default="HEAD")
    lines_parser.add_argument("--out", type=Path, required=True)
    verify_parser.add_argument("--sample", type=int, default=20)
    verify_parser.add_argument("--seed", type=int, default=20261225)
    verify_parser.add_argument(
        "--base", default="origin/main", help="revision with the pre-audit registry"
    )
    sha_parser = sub.add_parser("ranking-sha", help="read-only ranking digest check")
    sha_parser.add_argument("--database", type=Path, required=True)
    sha_parser.add_argument("--base", default="origin/main")
    sha_parser.add_argument("--window", default="FULL")
    args = parser.parse_args()
    if getattr(args, "donor_lines", None) is not None:
        args.donor_lines = _input_path(
            parser, "--donor-lines", cast(Path, args.donor_lines), folder=False
        )
    if args.command == "ranking-sha":
        try:
            database = ranking_database(cast(Path, args.database))
        except ValueError as error:
            parser.error(f"--database {args.database}: {error}")
        result = ranking_sha(database, cast(str, args.base), cast(str, args.window))
        identical = all(
            cast(JsonObject, value)["identical_without_labels"] for value in result.values()
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        raise SystemExit(0 if identical else 1)
    if args.command == "donor-lines":
        repository = _input_path(parser, "--donor-repo", cast(Path, args.donor_repo), folder=True)
        out = cli_path(cast(Path, args.out))
        if not out.parent.is_dir():
            parser.error(f"--out folder not found: {out.parent}")
        document = cast(JsonObject, json.loads(REGISTRY.read_text(encoding="utf-8")))
        lines = donor_lines(
            document,
            git_rev(cast(str, args.commit)),
            repository,
            cast(str, args.donor_commit),
        )
        rows = [{**line.evidence(), "repository": DONOR_REPOSITORY} for line in lines]
        out.write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n")
        print(json.dumps({"donor_lines": len(rows), "out": str(out)}))
        raise SystemExit(0)
    if args.command == "apply":
        extra = load_donor_lines(cast(Path | None, args.donor_lines))
        result = apply(git_rev(cast(str, args.commit)), cast(str, args.round), extra)
        code = 0
    else:
        result = verify(
            cast(int, args.sample),
            cast(int, args.seed),
            cast(str, args.base),
            cast(str, args.round),
            load_donor_lines(cast(Path | None, args.donor_lines)),
        )
        code = 1 if result["differences"] else 0
    print(json.dumps(result, ensure_ascii=False, indent=2))
    raise SystemExit(code)


if __name__ == "__main__":
    main()
