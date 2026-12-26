"""Correlate one CI shard wrapper with its pytest count and duration records."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, cast

try:
    from tools.backend_shard_config import SHARD_IDS
    from tools.msa_pytest_counts_summary import summarize_envelope
except ModuleNotFoundError as exc:
    if exc.name != "tools":
        raise
    from backend_shard_config import SHARD_IDS
    from msa_pytest_counts_summary import summarize_envelope

WRAPPER_PREFIX = "MSA_SHARD_WRAPPER_JSON="
COUNT_PREFIX = "MSA_PYTEST_COUNTS_JSON="
DURATION_PREFIX = "MSA_BACKEND_TEST_DURATION_JSON="
WRAPPER_SOURCE = "msa_backend_test_shard_wrapper"
ENVELOPE_SOURCE = "msa_focused_pytest_dispatch"
SHA_PATTERN = re.compile(r"[0-9a-fA-F]{40}\Z")
LOG_TIMESTAMP_PREFIX = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z ")
SHARDS = frozenset(SHARD_IDS)
MISSING_PHASE_REASON_KEYS = frozenset(
    {"setup_skipped_call_missing", "setup_failed_call_missing", "unexplained"}
)


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


def _positive_integer(value: object) -> int | None:
    if not isinstance(value, str) or not value.isdecimal():
        return None
    number = int(value)
    return number if number > 0 else None


def _sha(value: object) -> str | None:
    if not isinstance(value, str) or SHA_PATTERN.fullmatch(value) is None:
        return None
    return value.lower()


def _pull_request_head(environ: dict[str, str]) -> tuple[str | None, str]:
    if environ.get("GITHUB_EVENT_NAME") != "pull_request":
        return None, "NOT_PULL_REQUEST"
    event_path = environ.get("GITHUB_EVENT_PATH")
    if not event_path:
        return None, "UNKNOWN"
    try:
        payload = json.loads(
            Path(event_path).read_text(encoding="utf-8"),
            object_pairs_hook=_unique_json_object,
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None, "UNKNOWN"
    if not isinstance(payload, dict):
        return None, "UNKNOWN"
    payload_object = cast(dict[str, Any], payload)
    pull_request = payload_object.get("pull_request")
    if not isinstance(pull_request, dict):
        return None, "UNKNOWN"
    pull_request_object = cast(dict[str, Any], pull_request)
    head = pull_request_object.get("head")
    if not isinstance(head, dict):
        return None, "UNKNOWN"
    head_object = cast(dict[str, Any], head)
    result = _sha(head_object.get("sha"))
    return (result, "PRESENT") if result is not None else (None, "UNKNOWN")


def build_wrapper_record(
    shard: str, return_code: int, environ: dict[str, str] | None = None
) -> dict[str, Any]:
    """Build a redacted record from the actual shard child return code."""
    source_environment = dict(environ if environ is not None else {})
    run_id = _positive_integer(source_environment.get("GITHUB_RUN_ID", ""))
    run_attempt = _positive_integer(source_environment.get("GITHUB_RUN_ATTEMPT", ""))
    job_key_value = source_environment.get("GITHUB_JOB")
    job_key = job_key_value if isinstance(job_key_value, str) and job_key_value else None
    test_sha = _sha(source_environment.get("GITHUB_SHA"))
    pr_head_sha, pr_head_status = _pull_request_head(source_environment)
    valid_shard = shard if shard in SHARDS else None
    valid_return_code = return_code if type(return_code) is int else None
    required_fields = {
        "run_id": run_id,
        "run_attempt": run_attempt,
        "job_key": job_key,
        "test_sha": test_sha,
        "shard": valid_shard,
        "return_code": valid_return_code,
    }
    missing = [name for name, value in required_fields.items() if value is None]
    if pr_head_status == "UNKNOWN":
        missing.append("pr_head_sha")
    execution_id = None
    if not missing:
        execution_id = f"{run_id}:{run_attempt}:{valid_shard}:{job_key}"
    return {
        "schema_version": 1,
        "source": WRAPPER_SOURCE,
        "status": "READY" if not missing else "UNKNOWN",
        "execution_id": execution_id,
        "run_id": run_id,
        "run_attempt": run_attempt,
        "job_key": job_key,
        "job_id": None,
        "shard": valid_shard,
        "return_code": valid_return_code,
        "test_sha": test_sha,
        "pr_head_sha": pr_head_sha,
        "pr_head_status": pr_head_status,
        "missing_fields": missing,
    }


def _safe_record(line: str) -> dict[str, Any] | None:
    try:
        value = json.loads(line, object_pairs_hook=_unique_json_object)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(value, dict):
        return None
    return cast(dict[str, Any], value)


def _valid_job_metadata(value: object) -> tuple[dict[str, Any] | None, list[str]]:
    if not isinstance(value, dict):
        return None, ["job_metadata_missing"]
    metadata = cast(dict[str, Any], value)
    issues: list[str] = []
    if type(metadata.get("run_id")) is not int or metadata["run_id"] < 1:
        issues.append("job_run_id_invalid")
    if type(metadata.get("run_attempt")) is not int or metadata["run_attempt"] < 1:
        issues.append("job_run_attempt_invalid")
    if not isinstance(metadata.get("job_key"), str) or not metadata["job_key"]:
        issues.append("job_key_invalid")
    if type(metadata.get("job_id")) is not int or metadata["job_id"] < 1:
        issues.append("numeric_job_id_missing")
    if _sha(metadata.get("test_sha")) is None:
        issues.append("job_test_sha_invalid")
    raw_head = metadata.get("pr_head_sha")
    if raw_head is not None and _sha(raw_head) is None:
        issues.append("job_pr_head_sha_invalid")
    return (None, issues) if issues else (metadata, issues)


def _summarize(
    wrapper: dict[str, Any],
    metadata: dict[str, Any],
    count_records: list[dict[str, Any]],
    duration_records: list[dict[str, Any]],
    records_ordered: bool,
) -> dict[str, Any]:
    issues: list[str] = []
    identity_fields = ("run_id", "run_attempt", "job_key", "test_sha", "pr_head_sha")
    for field in identity_fields:
        if wrapper.get(field) != metadata.get(field):
            issues.append(f"identity_mismatch:{field}")
    if wrapper.get("status") != "READY" or not wrapper.get("execution_id"):
        issues.append("wrapper_identity_incomplete")
    if wrapper.get("pr_head_status") == "UNKNOWN":
        issues.append("pr_head_unknown")
    if wrapper.get("source") != WRAPPER_SOURCE or wrapper.get("schema_version") != 1:
        issues.append("wrapper_schema_invalid")
    shard = wrapper.get("shard")
    wrapper_exit = wrapper.get("return_code")
    if shard not in SHARDS:
        issues.append("shard_invalid")
    if type(wrapper_exit) is not int or wrapper_exit < 0:
        issues.append("wrapper_exit_invalid")
    if not records_ordered:
        issues.append("record_order_unknown")

    count_values: list[dict[str, Any]] = []
    for record in count_records:
        if record.get("source") != "pytest_hooks" or record.get("schema_version") != 1:
            issues.append("count_record_invalid")
        count_values.append(record)
    group_count_values = {
        record.get("group_count")
        for record in count_values
        if type(record.get("group_count")) is int
    }
    group_indexes = [record.get("group_index") for record in count_values]
    count_record_ordered = all(type(index) is int for index in group_indexes) and cast(
        list[int], group_indexes
    ) == sorted(cast(list[int], group_indexes))
    if not count_record_ordered:
        issues.append("count_record_order_invalid")
    group_partition = (
        len(count_values) > 0
        and len(group_count_values) == 1
        and next(iter(group_count_values)) == len(count_values)
        and all(type(index) is int for index in group_indexes)
        and sorted(cast(list[int], group_indexes)) == list(range(len(count_values)))
    )
    if not group_partition:
        issues.append("count_group_partition_invalid")
    if len(duration_records) != len(count_records):
        issues.append("count_duration_record_count_mismatch")

    count_envelope = {
        "schema_version": 1,
        "source": ENVELOPE_SOURCE,
        "execution_id": wrapper.get("execution_id"),
        "wrapper_exit_code": wrapper_exit,
        "group_count": len(count_records),
        "groups": [
            {"execution_id": wrapper.get("execution_id"), "record": record}
            for record in count_values
        ],
    }
    counter_summary = summarize_envelope(count_envelope)
    counter_status = counter_summary.get("execution_status", "UNKNOWN")
    duration_issues: list[str] = []
    duration_groups: list[dict[str, Any]] = []
    if (
        records_ordered
        and count_record_ordered
        and group_partition
        and len(duration_records) == len(count_records)
    ):
        by_index = {cast(int, record["group_index"]): record for record in count_values}
        for index, duration in enumerate(duration_records):
            count = by_index[index]
            if (
                duration.get("source") != "pytest_runtest_logreport"
                or duration.get("schema_version") != 1
            ):
                duration_issues.append("duration_record_invalid")
            if duration.get("shard") != shard:
                duration_issues.append("duration_shard_mismatch")
            if type(duration.get("pytest_exit_code")) is not int:
                duration_issues.append("duration_exit_invalid")
            elif duration.get("pytest_exit_code") != count.get("exit_code"):
                duration_issues.append("duration_count_exit_mismatch")
            missing_phase_count = duration.get("missing_phase_count")
            missing_phase_reasons = duration.get("missing_phase_reason_counts")
            reasons = cast(dict[str, Any], missing_phase_reasons) if isinstance(
                missing_phase_reasons, dict
            ) else {}
            valid_reason_counts = (
                isinstance(missing_phase_reasons, dict)
                and set(reasons) == set(MISSING_PHASE_REASON_KEYS)
                and all(
                    type(reasons[key]) is int and cast(int, reasons[key]) >= 0
                    for key in MISSING_PHASE_REASON_KEYS
                )
            )
            valid_missing_phase_count = (
                type(missing_phase_count) is int
                and missing_phase_count >= 0
                and valid_reason_counts
                and missing_phase_count
                == sum(cast(list[int], list(reasons.values())))
            )
            duration_complete = valid_missing_phase_count
            if duration_complete:
                duration_complete = (
                    reasons["unexplained"] == 0 and reasons["setup_failed_call_missing"] == 0
                )
            if not valid_missing_phase_count:
                duration_issues.append("duration_missing_phase_count_invalid")
            if type(duration.get("complete")) is not bool:
                duration_issues.append("duration_complete_flag_invalid")
            elif duration.get("complete") is False and not (
                duration_complete
                and valid_reason_counts
                and reasons["setup_skipped_call_missing"] > 0
            ):
                duration_issues.append("duration_incomplete")
            if not duration_complete:
                duration_issues.append("duration_incomplete")
            for metric in ("invalid_report_count", "unknown_file_report_count"):
                if type(duration.get(metric)) is not int or duration[metric] != 0:
                    duration_issues.append(f"duration_{metric}_invalid")
            duration_groups.append(
                {
                    "group_index": index,
                    "pytest_exit_code": count.get("exit_code"),
                    "count_complete": count.get("complete"),
                    "duration_complete": duration_complete,
                }
            )
    else:
        duration_issues.append("ordered_group_pairing_unavailable")

    if duration_issues:
        issues.extend(duration_issues)
    if counter_status == "FAIL":
        final_status = "FAIL"
    elif issues or counter_status != "PASS":
        final_status = "UNKNOWN"
    else:
        final_status = "PASS"
    return {
        "schema_version": 1,
        "source": "msa_shard_evidence_summary",
        "status": final_status,
        "identity_status": "MATCH"
        if not any(issue.startswith("identity_mismatch:") for issue in issues)
        else "MISMATCH",
        "run_id": wrapper.get("run_id"),
        "run_attempt": wrapper.get("run_attempt"),
        "shard": shard,
        "job_key": wrapper.get("job_key"),
        "job_id": metadata.get("job_id"),
        "pr_head_sha": wrapper.get("pr_head_sha"),
        "test_sha": wrapper.get("test_sha"),
        "wrapper_exit_code": wrapper_exit,
        "pytest_status": counter_status,
        "wrapper_group_consistency": counter_summary.get("wrapper_group_consistency"),
        "duration_status": "PASS" if not duration_issues else "UNKNOWN",
        "group_count": len(count_records),
        "groups": duration_groups,
        "issues": sorted(set(issues)),
    }


def analyze_job_log(log_text: str, job_metadata: object) -> dict[str, Any]:
    """Analyze one ordered job log and its exact GitHub run/job metadata."""
    metadata, metadata_issues = _valid_job_metadata(job_metadata)
    if metadata is None:
        return {
            "schema_version": 1,
            "source": "msa_shard_evidence_summary",
            "status": "UNKNOWN",
            "identity_status": "UNKNOWN",
            "duration_status": "UNKNOWN",
            "issues": metadata_issues,
        }
    records: dict[str, list[dict[str, Any]]] = {
        WRAPPER_PREFIX: [],
        COUNT_PREFIX: [],
        DURATION_PREFIX: [],
    }
    parse_issues: list[str] = []
    for line in log_text.splitlines():
        timestamp_match = LOG_TIMESTAMP_PREFIX.match(line)
        if timestamp_match is not None:
            line = line[timestamp_match.end() :]
        for prefix in records:
            if line.startswith(prefix):
                item = _safe_record(line[len(prefix) :])
                if item is None:
                    parse_issues.append("structured_record_invalid")
                else:
                    records[prefix].append(item)
                break
    if len(records[WRAPPER_PREFIX]) != 1:
        parse_issues.append("wrapper_record_missing_or_duplicate")
    if parse_issues:
        return {
            "schema_version": 1,
            "source": "msa_shard_evidence_summary",
            "status": "UNKNOWN",
            "identity_status": "UNKNOWN",
            "duration_status": "UNKNOWN",
            "issues": sorted(set(parse_issues)),
        }
    return _summarize(
        records[WRAPPER_PREFIX][0],
        metadata,
        records[COUNT_PREFIX],
        records[DURATION_PREFIX],
        records_ordered=True,
    )


def main() -> int:
    try:
        request = json.load(sys.stdin, object_pairs_hook=_unique_json_object)
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        print(json.dumps({"status": "UNKNOWN", "issues": ["input_json_invalid"]}, sort_keys=True))
        return 2
    if not isinstance(request, dict):
        result = {"status": "UNKNOWN", "issues": ["input_shape_invalid"]}
    else:
        request_object = cast(dict[str, Any], request)
        log_text = request_object.get("log_text")
        if not isinstance(log_text, str):
            result = {"status": "UNKNOWN", "issues": ["input_shape_invalid"]}
        else:
            result = analyze_job_log(log_text, request_object.get("job_metadata"))
    print(json.dumps(result, sort_keys=True, separators=(",", ":"), allow_nan=False))
    return {"PASS": 0, "FAIL": 1, "UNKNOWN": 2}.get(str(result.get("status")), 2)


if __name__ == "__main__":
    raise SystemExit(main())
