"""Audit pending strategy-parameter sources and re-check their citations.

``apply`` classifies every ``PENDING_AUDIT`` row of
``config/strategy_parameter_sources.json`` from evidence in this repository at
one pinned commit and records each citation as ``path:line`` plus the quoted
text. Rows it cannot prove keep ``PENDING_AUDIT``. ``verify`` re-reads a random
sample of citations from Git objects and reports any text that differs.

Only parameter-source labels change; ranking numbers and ticket faces are never
read or written.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Iterable
from contextlib import AbstractContextManager, suppress
from dataclasses import dataclass, field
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


def apply(commit: str) -> JsonObject:
    document = cast(JsonObject, json.loads(REGISTRY.read_text(encoding="utf-8")))
    entries_list = cast(list[JsonObject], document["entries"])
    before = Counter(cast(str, e["category"]) for e in entries_list)
    failures = classify(document, commit)
    REGISTRY.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {
        "before": dict(before),
        "after": dict(Counter(cast(str, e["category"]) for e in entries_list)),
        "lookahead_after": dict(Counter(cast(str, e["lookahead_status"]) for e in entries_list)),
        "unresolved": failures,
    }


def verify(sample: int, seed: int, base: str) -> JsonObject:
    """Re-check quotes and re-derive sampled judgments from the pre-audit registry."""

    document = cast(JsonObject, json.loads(REGISTRY.read_text(encoding="utf-8")))
    audited = [
        e
        for e in cast(list[JsonObject], document["entries"])
        if AUDIT_KEY in cast(JsonObject, e.get("audit") or {})
    ]
    chosen = random.Random(seed).sample(audited, min(sample, len(audited)))
    differences: list[JsonObject] = []
    checked = 0
    first_audit = cast(JsonObject, cast(JsonObject, chosen[0]["audit"])[AUDIT_KEY])
    commit = cast(str, first_audit["evidence_commit"])
    base_registry = git_show(git_rev(base), "config/strategy_parameter_sources.json")
    rebuilt = cast(JsonObject, json.loads(base_registry))
    classify(rebuilt, commit)
    rebuilt_rows = {key_of(e): e for e in cast(list[JsonObject], rebuilt["entries"])}
    fields = ("category", "lookahead_status", "display_text", "reason", "group_id", "evidence")
    for entry in chosen:
        again = rebuilt_rows[key_of(entry)]
        for name in fields:
            if again.get(name) != entry.get(name):
                differences.append({"key": list(key_of(entry)), "field": name})
        for item in cast(list[Evidence], entry["evidence"]):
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


def main() -> NoReturn:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    apply_parser = sub.add_parser("apply")
    apply_parser.add_argument("--commit", required=True)
    verify_parser = sub.add_parser("verify")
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
    if args.command == "ranking-sha":
        result = ranking_sha(
            cast(Path, args.database), cast(str, args.base), cast(str, args.window)
        )
        identical = all(
            cast(JsonObject, value)["identical_without_labels"] for value in result.values()
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        raise SystemExit(0 if identical else 1)
    if args.command == "apply":
        result = apply(git_rev(cast(str, args.commit)))
        code = 0
    else:
        result = verify(cast(int, args.sample), cast(int, args.seed), cast(str, args.base))
        code = 1 if result["differences"] else 0
    print(json.dumps(result, ensure_ascii=False, indent=2))
    raise SystemExit(code)


if __name__ == "__main__":
    main()
