#!/usr/bin/env python3
"""Count valid FULL ranking rows against current executable replay bindings.

This read-only report consumes an existing ``msa_ranking_acceptance`` snapshot.
It never opens a database, calls the API, or computes rankings.

Strategies listed in ``config/ranking_coverage_exclusions.json`` (Owner decision)
always leave the denominator; ``--exclude-json`` adds more for a single run.

    .venv/bin/python tools/msa_inventory_ranking_coverage.py --snapshot after.json
    .venv/bin/python tools/msa_inventory_ranking_coverage.py --snapshot after.json \\
        --exclude-json '[{"lottery_type":"BIG_LOTTO","strategy_id":"...",'
        '"strategy_version":"v1","reason":"Owner policy"}]'
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import subprocess
import sys
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.domain.draws import LotteryType
from lottolab.strategies.catalog import production_catalog

SCHEMA = "msa-inventory-ranking-coverage/1"
EXCLUSION_POLICY_SCHEMA = "msa-ranking-coverage-exclusions/1"
EXCLUSION_POLICY_PATH = "config/ranking_coverage_exclusions.json"
LOTTERIES: tuple[str, ...] = (
    LotteryType.DAILY_539.value,
    LotteryType.BIG_LOTTO.value,
    LotteryType.POWER_LOTTO.value,
)
REQUIRED_FIELDS = (
    "strategy_id",
    "strategy_version",
    "registered",
    "rank",
    "rate",
    "evaluated",
    "successes",
    "ranking_exclusion_reason",
)
GROUP_FIELDS = ("execution_version", "dataset_identity", "run_id")
SIGNATURE_FIELDS = (*REQUIRED_FIELDS, *GROUP_FIELDS)
VALID_EPSILON = 1e-9
BLOCKER_CODES = frozenset(
    {
        "NO_MANIFEST",
        "CUTOFF_UNKNOWN",
        "NO_EXPLICIT_LINEAGE",
        "EXECUTION_LINEAGE_WITHHELD",
        "RANK_QUALIFICATION_HISTORICAL_RULE_METADATA_MISSING",
        "RANK_QUALIFICATION_SCORER_IDENTITY_MISSING",
        "RANK_QUALIFICATION_PRIZE_RULE_VERSION_MISSING",
        "RANK_QUALIFICATION_INCOMPLETE_WINDOW",
        "SOURCE_UNKNOWN",
    }
)
_BLOCKER_CODE_PATTERN = re.compile(
    r"(?<!\w)(?:"
    + "|".join(
        re.escape(code) for code in sorted(BLOCKER_CODES, key=lambda code: (-len(code), code))
    )
    + r")(?!\w)"
)
_EXECUTION_LINEAGE_PREFIX_PATTERN = re.compile(
    r"^\s*execution lineage withheld(?=$|\W)", flags=re.IGNORECASE
)

Identity = tuple[str, str, str]
GroupKey = tuple[str | int | None, ...]


@dataclass(frozen=True)
class Exclusion:
    lottery_type: str
    strategy_id: str
    strategy_version: str
    reason: str

    @property
    def identity(self) -> Identity:
        return (self.lottery_type, self.strategy_id, self.strategy_version)


@dataclass(frozen=True)
class ParsedRow:
    identity: Identity
    group: GroupKey
    signature: tuple[object, ...]
    issue: str | None
    blocker_codes: tuple[str, ...]
    unclassified_blocker: bool


def _nonempty_string(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def parse_exclusions(raw: object) -> tuple[Exclusion, ...]:
    """Validate exact id/version exclusion syntax and reject duplicate entries."""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError("exclude JSON must be a list of exact exclusion objects")
    result: list[Exclusion] = []
    seen: set[Identity] = set()
    for index, item in enumerate(cast(list[object], raw)):
        if not isinstance(item, dict):
            raise ValueError(f"exclusion {index} must be an object")
        row = cast(dict[str, object], item)
        lottery = row.get("lottery_type")
        strategy_id = row.get("strategy_id")
        strategy_version = row.get("strategy_version")
        reason = row.get("reason")
        if lottery not in LOTTERIES or not _nonempty_string(strategy_id):
            raise ValueError(f"exclusion {index} needs a supported lottery and strategy_id")
        if not _nonempty_string(strategy_version) or not _nonempty_string(reason):
            raise ValueError(f"exclusion {index} needs strategy_version and reason")
        exclusion = Exclusion(
            lottery_type=cast(str, lottery),
            strategy_id=cast(str, strategy_id),
            strategy_version=cast(str, strategy_version),
            reason=cast(str, reason),
        )
        if exclusion.identity in seen:
            raise ValueError(f"duplicate exclusion identity at row {index}")
        seen.add(exclusion.identity)
        result.append(exclusion)
    return tuple(result)


def load_exclusion_policy(path: Path) -> tuple[list[object], str]:
    """Return the Owner's exclusion rows and the SHA-256 of the file holding them."""
    raw_bytes = path.read_bytes()
    raw = json.loads(raw_bytes)
    if not isinstance(raw, dict):
        raise ValueError("exclusion policy root must be an object")
    policy = cast(dict[str, object], raw)
    if policy.get("schema") != EXCLUSION_POLICY_SCHEMA:
        raise ValueError(f"exclusion policy schema must be {EXCLUSION_POLICY_SCHEMA}")
    rows = policy.get("exclusions")
    if not isinstance(rows, list):
        raise ValueError("exclusion policy needs an exclusions list")
    return cast(list[object], rows), hashlib.sha256(raw_bytes).hexdigest()


def _row_issue(row: Mapping[str, object]) -> str | None:
    missing = [field for field in REQUIRED_FIELDS if field not in row]
    if missing:
        return "MISSING_REQUIRED_FIELDS"
    if row["registered"] is not True:
        return "NOT_REGISTERED"
    if row["ranking_exclusion_reason"] not in (None, ""):
        return "RANKING_EXCLUDED"
    rank, rate = row["rank"], row["rate"]
    if rank is None or rate is None:
        return "NO_RANK_OR_RATE"
    if type(rank) is not int or rank < 1:
        return "INVALID_RANK"
    if type(rate) not in (int, float):
        return "INVALID_RATE"
    numeric_rate = float(cast(int | float, rate))
    if not math.isfinite(numeric_rate):
        return "INVALID_RATE"
    if not 0 <= numeric_rate <= 1:
        return "INVALID_RATE"
    evaluated, successes = row["evaluated"], row["successes"]
    if type(evaluated) is not int or evaluated <= 0:
        return "INVALID_EVALUATED"
    if type(successes) is not int or successes < 0 or successes > evaluated:
        return "INVALID_SUCCESSES"
    if not math.isclose(
        numeric_rate, successes / evaluated, rel_tol=VALID_EPSILON, abs_tol=VALID_EPSILON
    ):
        return "RATE_ARITHMETIC_MISMATCH"
    return None


def _blocker_evidence(row: Mapping[str, object]) -> tuple[tuple[str, ...], bool]:
    """Read only recognized reason codes; never return source text or payloads."""
    found: set[str] = set()
    unclassified = False
    for field in ("ranking_exclusion_reason", "scope_status"):
        value = row.get(field)
        if isinstance(value, str) and value:
            if value in BLOCKER_CODES:
                found.add(value)
            elif field == "ranking_exclusion_reason":
                unclassified = True

    raw_codes = row.get("reason_codes_json")
    if isinstance(raw_codes, str) and raw_codes:
        try:
            decoded = json.loads(raw_codes)
        except json.JSONDecodeError:
            decoded = None
        if isinstance(decoded, list):
            for value in cast(list[object], decoded):
                if isinstance(value, str) and value in BLOCKER_CODES:
                    found.add(value)
                else:
                    unclassified = True
        else:
            unclassified = True
    elif isinstance(row.get("reason_codes"), list):
        for value in cast(list[object], row["reason_codes"]):
            if isinstance(value, str) and value in BLOCKER_CODES:
                found.add(value)
            else:
                unclassified = True

    value = row.get("unknown_reason")
    if isinstance(value, str) and value:
        # Support complete codes and the existing EXECUTION_LINEAGE_WITHHELD
        # prefix form. Any remaining text is represented only as UNKNOWN.
        if _EXECUTION_LINEAGE_PREFIX_PATTERN.search(value):
            found.add("EXECUTION_LINEAGE_WITHHELD")
        found.update(_BLOCKER_CODE_PATTERN.findall(value))
        residual = value
        residual = _EXECUTION_LINEAGE_PREFIX_PATTERN.sub("", residual, count=1)
        residual = _BLOCKER_CODE_PATTERN.sub("", residual)
        if re.sub(r"[\W_]+", "", residual, flags=re.UNICODE):
            unclassified = True

    return tuple(sorted(found)), unclassified


def _blocker_diagnostics(rows: Sequence[ParsedRow]) -> dict[str, object]:
    """Aggregate blocker codes without merging rows missing a complete Run key."""
    identified: dict[GroupKey, list[ParsedRow]] = defaultdict(list)
    anonymous: list[ParsedRow] = []
    row_counts: Counter[str] = Counter()
    group_counts: Counter[str] = Counter()
    unclassified_rows = 0
    unclassified_groups = 0

    for row in rows:
        for code in row.blocker_codes:
            row_counts[code] += 1
        if row.unclassified_blocker:
            unclassified_rows += 1
        run_id, execution_version, dataset_identity = row.group[2], row.group[0], row.group[1]
        if not all(
            isinstance(value, str) and value.strip()
            for value in (run_id, execution_version, dataset_identity)
        ):
            anonymous.append(row)
            continue
        identified[row.group].append(row)

    groups: list[dict[str, object]] = []
    for key, group_rows in sorted(
        identified.items(), key=lambda item: tuple(str(v) for v in item[0])
    ):
        codes = sorted({code for row in group_rows for code in row.blocker_codes})
        for code in codes:
            group_counts[code] += 1
        if any(row.unclassified_blocker for row in group_rows):
            unclassified_groups += 1
        groups.append(
            {
                "execution_version": key[0],
                "dataset_identity": key[1],
                "run_id": key[2],
                "raw_row_count": len(group_rows),
                "reason_codes": codes,
                "unclassified_reason_row_count": sum(
                    row.unclassified_blocker for row in group_rows
                ),
            }
        )

    reason_counts = [
        {
            "code": code,
            "raw_row_count": row_counts[code],
            "identified_group_count": group_counts[code],
        }
        for code in sorted(set(row_counts) | set(group_counts))
    ]
    if unclassified_rows or unclassified_groups:
        reason_counts.append(
            {
                "code": "UNKNOWN",
                "raw_row_count": unclassified_rows,
                "identified_group_count": unclassified_groups,
            }
        )
    return {
        "raw_row_count": len(rows),
        "identified_group_count": len(identified),
        "unidentified_group_row_count": len(anonymous),
        "reason_counts": reason_counts,
        "identified_groups": groups,
    }


def _conflicting_group_diagnostics(
    grouped_rows: Mapping[GroupKey, Sequence[ParsedRow]],
) -> list[dict[str, object]]:
    """Report differing signature field names without exposing their values."""
    conflicts: list[dict[str, object]] = []
    for key, group_rows in sorted(
        grouped_rows.items(), key=lambda item: tuple(str(value) for value in item[0])
    ):
        if len({row.signature for row in group_rows}) <= 1:
            continue
        differing_fields = [
            field
            for index, field in enumerate(SIGNATURE_FIELDS)
            if len({row.signature[index] for row in group_rows}) > 1
        ]
        conflicts.append(
            {
                "execution_version": key[0],
                "dataset_identity": key[1],
                "run_id": key[2],
                "row_count": len(group_rows),
                "differing_fields": differing_fields,
            }
        )
    return conflicts


def _parse_row(lottery: str, window: str, raw: object) -> ParsedRow | str:
    if not isinstance(raw, dict):
        return "MALFORMED_ROW"
    row = cast(dict[str, object], raw)
    row_lottery = row.get("lottery_type", lottery)
    row_window = row.get("window", window)
    strategy_id, version = row.get("strategy_id"), row.get("strategy_version")
    if row_lottery != lottery or row_window != window:
        return "SCOPE_MISMATCH"
    if not _nonempty_string(strategy_id) or not _nonempty_string(version):
        return "MISSING_IDENTITY"
    identity = (lottery, cast(str, strategy_id), cast(str, version))
    group_values: list[str | int | None] = []
    for field in GROUP_FIELDS:
        value = row.get(field)
        if value is not None and type(value) not in (str, int):
            return "INVALID_GROUP_IDENTITY"
        group_values.append(cast(str | int | None, value))
    signature = tuple(
        json.dumps(row.get(field), sort_keys=True, separators=(",", ":"))
        for field in SIGNATURE_FIELDS
    )
    blocker_codes, unclassified_blocker = _blocker_evidence(row)
    return ParsedRow(
        identity,
        tuple(group_values),
        signature,
        _row_issue(row),
        blocker_codes,
        unclassified_blocker,
    )


def _read_full_rows(snapshot: object) -> tuple[dict[str, list[object]], list[object]]:
    if not isinstance(snapshot, dict):
        raise ValueError("snapshot must be a JSON object")
    payload = cast(dict[str, object], snapshot)
    rankings = payload.get("rankings")
    if not isinstance(rankings, dict):
        raise ValueError("snapshot is missing rankings")
    rows_by_lottery: dict[str, list[object]] = {name: [] for name in LOTTERIES}
    missing_scopes: list[object] = []
    for raw_name, raw_rows in cast(dict[object, object], rankings).items():
        if not isinstance(raw_name, str):
            raise ValueError("ranking scope names must be strings")
        lottery, separator, window = raw_name.partition("/")
        if not separator or not lottery or not window or "/" in window:
            raise ValueError(f"invalid ranking scope: {raw_name!r}")
        if lottery not in LOTTERIES or window != "FULL":
            continue
        if not isinstance(raw_rows, list):
            raise ValueError(f"ranking scope {raw_name} must contain a list")
        rows_by_lottery[lottery].extend(cast(list[object], raw_rows))
    for lottery in LOTTERIES:
        if f"{lottery}/FULL" not in cast(dict[str, object], rankings):
            missing_scopes.append(lottery)
    return rows_by_lottery, missing_scopes


def _lottery_report(
    lottery: str,
    rows: list[object],
    missing_snapshot_scope: bool,
    *,
    snapshot_sha256: str,
    tool_revision: str,
    all_exclusions: tuple[Exclusion, ...],
    include_identities: bool = False,
    include_blockers: bool = False,
    include_conflict_fields: bool = False,
) -> dict[str, object]:
    lottery_type = LotteryType(lottery)
    # Match the replay registry, which also runs the opt-in K5 research strategies.
    bindings, account_values = native_strategy_inventory(
        lottery_type, include_explicit_k5_research=True
    )
    accounts = {
        key: cast(Mapping[str, object], value)
        for key, value in account_values.items()
        if isinstance(value, Mapping)
    }
    exclusions = tuple(item for item in all_exclusions if item.lottery_type == lottery)

    bound_identities: set[Identity] = set()
    bound_versions: dict[str, set[str]] = defaultdict(set)
    seen_binding_ids: set[Identity] = set()
    duplicate_binding_count = 0
    for binding in bindings:
        strategy = binding.strategy
        identity = (lottery, strategy.strategy_id, strategy.strategy_version)
        if identity in seen_binding_ids:
            duplicate_binding_count += 1
        seen_binding_ids.add(identity)
        bound_versions[strategy.strategy_id].add(strategy.strategy_version)
        account = accounts.get(strategy.strategy_id)
        if account is not None and account.get("status") == "EXECUTABLE":
            bound_identities.add(identity)

    policy_excluded: set[Identity] = set()
    already_excluded_count = 0
    already_not_executable_count = 0
    for exclusion in exclusions:
        account = accounts.get(exclusion.strategy_id)
        # Ledger and native-source accounts carry no version; their binding does.
        versions = (
            {account["strategy_version"]}
            if account is not None and "strategy_version" in account
            else bound_versions.get(exclusion.strategy_id, set())
        )
        if account is None or exclusion.strategy_version not in versions:
            raise ValueError(
                f"policy exclusion does not match {lottery} native inventory id/version: "
                f"{exclusion.strategy_id} {exclusion.strategy_version}"
            )
        if exclusion.identity in bound_identities:
            policy_excluded.add(exclusion.identity)
        elif account.get("status") == "EXCLUDED":
            already_excluded_count += 1
        else:
            already_not_executable_count += 1
    policy_denominator = len(bound_identities) - len(policy_excluded)

    grouped: dict[Identity, dict[GroupKey, list[ParsedRow]]] = defaultdict(
        lambda: defaultdict(list)
    )
    observed_versions: dict[str, set[str]] = defaultdict(set)
    malformed_rows: Counter[str] = Counter()
    for raw in rows:
        parsed = _parse_row(lottery, "FULL", raw)
        if isinstance(parsed, str):
            malformed_rows[parsed] += 1
            continue
        observed_versions[parsed.identity[1]].add(parsed.identity[2])
        grouped[parsed.identity][parsed.group].append(parsed)

    duplicate_groups = 0
    duplicate_rows = 0
    conflicting_groups = 0
    conflicting_rows = 0
    result_group_count = sum(len(groups) for groups in grouped.values())
    multi_group_identities = sum(1 for groups in grouped.values() if len(groups) > 1)
    additional_groups = sum(max(0, len(groups) - 1) for groups in grouped.values())
    valid_group_total = 0
    valid_group_count: Counter[Identity] = Counter()
    issue_group_count: Counter[tuple[Identity, str]] = Counter()
    exact_rows_by_identity: Counter[Identity] = Counter()
    for identity, groups in grouped.items():
        for group_rows in groups.values():
            exact_rows_by_identity[identity] += len(group_rows)
            if len(group_rows) > 1:
                duplicate_groups += 1
                duplicate_rows += len(group_rows) - 1
            signatures = {item.signature for item in group_rows}
            if len(signatures) > 1:
                conflicting_groups += 1
                conflicting_rows += len(group_rows)
                issue_group_count[(identity, "CONFLICTING_GROUP_VALUES")] += 1
                continue
            issue = group_rows[0].issue
            if issue is None:
                valid_group_count[identity] += 1
                valid_group_total += 1
            else:
                issue_group_count[(identity, issue)] += 1

    dispositions: Counter[str] = Counter()
    valid_identities = 0
    identity_rows: list[dict[str, object]] = []
    for identity in sorted(bound_identities):
        identity_groups = grouped.get(identity, {})
        failure_reasons = sorted(
            issue
            for (group_identity, issue), count in issue_group_count.items()
            if group_identity == identity and count > 0
        )
        if identity in policy_excluded:
            disposition = "POLICY_EXCLUDED"
            failure_reasons = ["POLICY_EXCLUDED"]
        elif valid_group_count[identity] > 0:
            disposition = "COVERED"
            valid_identities += 1
        elif exact_rows_by_identity[identity] > 0:
            issue_names = set(failure_reasons)
            if "CONFLICTING_GROUP_VALUES" in issue_names:
                disposition = "CONFLICTING"
            elif "RANKING_EXCLUDED" in issue_names or "NOT_REGISTERED" in issue_names:
                disposition = "RANKING_EXCLUDED"
            elif "NO_RANK_OR_RATE" in issue_names:
                disposition = "NO_RANK_OR_RATE"
            else:
                disposition = "INVALID_OR_INCOMPLETE"
        else:
            if observed_versions.get(identity[1]):
                disposition = "VERSION_MISMATCH"
                failure_reasons = ["VERSION_MISMATCH"]
            else:
                disposition = "NO_SNAPSHOT_ROW"
                failure_reasons = ["NO_SNAPSHOT_ROW"]
                if missing_snapshot_scope:
                    failure_reasons.append("MISSING_SNAPSHOT_SCOPE")

        dispositions[disposition] += 1
        if include_identities:
            identity_row: dict[str, object] = {
                "lottery_type": identity[0],
                "strategy_id": identity[1],
                "strategy_version": identity[2],
                "disposition": disposition,
                "valid_result_group_count": valid_group_count[identity],
                "result_group_count": len(identity_groups),
                "failure_reasons": sorted(set(failure_reasons)),
            }
            if include_blockers:
                identity_row["blockers"] = _blocker_diagnostics(
                    tuple(row for group_rows in identity_groups.values() for row in group_rows)
                )
            if include_conflict_fields:
                identity_row["conflicting_groups"] = _conflicting_group_diagnostics(identity_groups)
            identity_rows.append(identity_row)

    bound_ids_by_id: dict[str, set[str]] = defaultdict(set)
    for identity in bound_identities:
        bound_ids_by_id[identity[1]].add(identity[2])
    snapshot_identities = set(grouped)
    unregistered_snapshot_identities = sum(
        1
        for identity in snapshot_identities
        if identity[1] not in bound_ids_by_id and identity[1] not in accounts
    )
    non_executable_snapshot_identities = sum(
        1
        for identity in snapshot_identities
        if identity[1] in accounts and accounts[identity[1]].get("status") != "EXECUTABLE"
    )
    version_mismatch_snapshot_identities = sum(
        1
        for identity in snapshot_identities
        if identity[1] in bound_ids_by_id and identity[2] not in bound_ids_by_id[identity[1]]
    )

    catalog_count = len(production_catalog().list(lottery_type=lottery_type))
    account_status_counts = Counter(
        str(account.get("status", "MISSING")) for account in accounts.values()
    )
    denominator = len(bound_identities)
    report: dict[str, object] = {
        "lottery_type": lottery,
        "window": "FULL",
        "snapshot_scope_present": not missing_snapshot_scope,
        "snapshot_sha256": snapshot_sha256,
        "tool_revision": tool_revision,
        "catalog_descriptor_count_separate_from_denominator": catalog_count,
        "native_binding_rows": len(bindings),
        "duplicate_native_binding_identities": duplicate_binding_count,
        "account_status_counts": dict(sorted(account_status_counts.items())),
        "executable_binding_denominator": denominator,
        "policy_excluded_count": len(policy_excluded),
        "policy_excluded_with_valid_rank": sum(
            1 for identity in policy_excluded if valid_group_count[identity] > 0
        ),
        "already_excluded_account_count": already_excluded_count,
        "already_non_executable_account_count": already_not_executable_count,
        "policy_denominator": policy_denominator,
        "valid_covered_identities": valid_identities,
        "coverage_rate": valid_identities / policy_denominator if policy_denominator else None,
        "coverage_status": "NO_EXECUTABLE_BINDINGS"
        if denominator == 0
        else ("INCOMPLETE_SNAPSHOT" if missing_snapshot_scope else "CLASSIFIED"),
        "snapshot_raw_rows": len(rows),
        "snapshot_unique_identities": len(snapshot_identities),
        "result_groups": result_group_count,
        "identities_with_multiple_result_groups": multi_group_identities,
        "additional_result_groups_beyond_first": additional_groups,
        "valid_result_groups": valid_group_total,
        "duplicate_groups": duplicate_groups,
        "duplicate_rows_beyond_first": duplicate_rows,
        "conflicting_groups": conflicting_groups,
        "conflicting_rows": conflicting_rows,
        "snapshot_identities_not_in_executable_bindings": {
            "unregistered": unregistered_snapshot_identities,
            "account_not_executable": non_executable_snapshot_identities,
            "version_mismatch": version_mismatch_snapshot_identities,
        },
        "denominator_dispositions": {
            key: dispositions.get(key, 0)
            for key in (
                "COVERED",
                "POLICY_EXCLUDED",
                "RANKING_EXCLUDED",
                "NO_RANK_OR_RATE",
                "CONFLICTING",
                "INVALID_OR_INCOMPLETE",
                "VERSION_MISMATCH",
                "NO_SNAPSHOT_ROW",
            )
        },
        "malformed_snapshot_rows": dict(sorted(malformed_rows.items())),
    }
    if include_identities:
        report["identity_dispositions"] = identity_rows
    return report


def build_report(
    snapshot: Mapping[str, object],
    snapshot_bytes: bytes,
    exclusions: object = None,
    *,
    include_identities: bool = False,
    include_blockers: bool = False,
    include_conflict_fields: bool = False,
) -> dict[str, object]:
    """Build aggregate coverage; optionally add stable per-binding dispositions."""
    parsed_exclusions = parse_exclusions(exclusions)
    if include_conflict_fields and not include_identities:
        raise ValueError("--include-conflict-fields requires --include-identities")
    rows_by_lottery, missing = _read_full_rows(dict(snapshot))
    revision = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    digest = hashlib.sha256(snapshot_bytes).hexdigest()
    results: dict[str, object] = {}
    for lottery in LOTTERIES:
        results[lottery] = _lottery_report(
            lottery,
            rows_by_lottery[lottery],
            lottery in missing,
            snapshot_sha256=digest,
            tool_revision=revision,
            all_exclusions=parsed_exclusions,
            include_identities=include_identities,
            include_blockers=include_blockers,
            include_conflict_fields=include_conflict_fields,
        )
    totals: Counter[str] = Counter()
    for result in results.values():
        row = cast(dict[str, object], result)
        for field in (
            "executable_binding_denominator",
            "policy_excluded_count",
            "policy_denominator",
            "valid_covered_identities",
        ):
            totals[field] += cast(int, row[field])
    policy_denominator = totals["policy_denominator"]
    return {
        "schema": SCHEMA,
        "snapshot_sha256": digest,
        "tool_revision": revision,
        "snapshot_binding": "SUPPLIED_SNAPSHOT_ONLY; does not prove current serving identity",
        "scope": "FULL per supported lottery; no claim about current served UI",
        "totals": {
            **totals,
            "coverage_rate": totals["valid_covered_identities"] / policy_denominator
            if policy_denominator
            else None,
        },
        "lotteries": results,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument(
        "--snapshot", type=Path, required=True, help="existing ranking snapshot JSON"
    )
    parser.add_argument(
        "--exclude-json",
        help=(
            "optional JSON array of exact "
            "{lottery_type,strategy_id,strategy_version,reason} exclusions, "
            "added to the Owner policy file"
        ),
    )
    parser.add_argument(
        "--include-identities",
        action="store_true",
        help="include sorted per-binding dispositions and group counts",
    )
    parser.add_argument(
        "--include-blockers",
        action="store_true",
        help="include recognized blocker reason codes; requires --include-identities",
    )
    parser.add_argument(
        "--include-conflict-fields",
        action="store_true",
        help="include per-group conflicting signature field names; requires --include-identities",
    )
    args = parser.parse_args(argv)
    if args.include_blockers and not args.include_identities:
        parser.error("--include-blockers requires --include-identities")
    if args.include_conflict_fields and not args.include_identities:
        parser.error("--include-conflict-fields requires --include-identities")
    try:
        raw_bytes = args.snapshot.read_bytes()
        raw_snapshot = json.loads(raw_bytes)
        if not isinstance(raw_snapshot, dict):
            raise ValueError("snapshot root must be an object")
        policy_rows, policy_sha256 = load_exclusion_policy(
            Path(__file__).resolve().parents[1] / EXCLUSION_POLICY_PATH
        )
        extra_rows: object = json.loads(args.exclude_json) if args.exclude_json is not None else []
        if not isinstance(extra_rows, list):
            raise ValueError("exclude JSON must be a list of exact exclusion objects")
        report = build_report(
            cast(dict[str, object], raw_snapshot),
            raw_bytes,
            [*policy_rows, *cast(list[object], extra_rows)],
            include_identities=args.include_identities,
            include_blockers=args.include_blockers,
            include_conflict_fields=args.include_conflict_fields,
        )
        report["exclusion_policy"] = {"path": EXCLUSION_POLICY_PATH, "sha256": policy_sha256}
    except (
        OSError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        ValueError,
        subprocess.SubprocessError,
    ) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, sort_keys=True, separators=(",", ":"), allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
