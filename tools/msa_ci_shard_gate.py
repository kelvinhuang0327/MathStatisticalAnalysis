"""Require same-run shard evidence and exact pytest node collection coverage."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, cast

try:
    from tools.backend_shard_config import SHARD_IDS
    from tools.msa_shard_evidence import analyze_job_log
except ModuleNotFoundError as exc:
    if exc.name != "tools":
        raise
    from backend_shard_config import SHARD_IDS
    from msa_shard_evidence import analyze_job_log

SHARD_NAMES = SHARD_IDS
SHARD_JOBS = {f"backend-{shard}": shard for shard in SHARD_NAMES}
REQUIRED_JOB_NAMES = (
    "backend-integrity",
    "backend-certificates",
    *SHARD_JOBS,
)
MANIFEST_PREFIX = "BACKEND_TEST_NODE_MANIFEST_JSON="
COUNT_PREFIX = "MSA_PYTEST_COUNTS_JSON="
EMPTY_SHARD_PREFIX = "MSA_EMPTY_SHARD_JSON="
SHA256_PATTERN = re.compile(r"[0-9a-f]{64}\Z")
LOG_TIMESTAMP_PREFIX = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z ")
LOG_READ_ATTEMPTS = 8


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


def _object(value: object) -> dict[str, Any] | None:
    return cast(dict[str, Any], value) if isinstance(value, dict) else None


def _records(log_text: str, prefix: str) -> tuple[list[dict[str, Any]], bool]:
    records: list[dict[str, Any]] = []
    malformed = False
    for raw_line in log_text.splitlines():
        timestamp_match = LOG_TIMESTAMP_PREFIX.match(raw_line)
        line = raw_line[timestamp_match.end() :] if timestamp_match is not None else raw_line
        if not line.startswith(prefix):
            continue
        try:
            value = json.loads(line[len(prefix) :], object_pairs_hook=_unique_json_object)
        except (json.JSONDecodeError, ValueError):
            malformed = True
            continue
        record = _object(value)
        if record is None:
            malformed = True
        else:
            records.append(record)
    return records, malformed


def _integer(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _valid_hash(value: object) -> bool:
    return isinstance(value, str) and SHA256_PATTERN.fullmatch(value) is not None


def normalize_gh_run_log(log_text: str, job_name: str) -> str:
    """Remove gh's job/step columns while preserving raw timestamped log lines."""
    normalized: list[str] = []
    prefix = f"{job_name}\t"
    for line in log_text.splitlines():
        if line.startswith(prefix):
            fields = line.split("\t", maxsplit=2)
            if len(fields) == 3:
                normalized.append(fields[2])
                continue
        normalized.append(line)
    return "\n".join(normalized)


def _valid_collection_record(
    record: dict[str, Any], *, expected_group_key: str, certificate: bool
) -> tuple[int | None, str | None, str | None]:
    if record.get("schema_version") != 1 or record.get("source") != "pytest_hooks":
        return None, None, "pytest_count_record_schema_invalid"
    if record.get("exit_code") != 0 or record.get("complete") is not True:
        return None, None, "pytest_count_record_incomplete_or_failed"
    if record.get("group_index") != 0 or record.get("group_count") != 1:
        return None, None, "pytest_group_partition_invalid"
    count = _integer(record.get("collected_node_count"))
    recorded_collected = _integer(record.get("collected"))
    digest = record.get("collected_node_ids_sha256")
    if count is None or recorded_collected != count:
        return None, None, "collected_count_missing_or_inconsistent"
    if _integer(record.get("selected")) != count:
        return None, None, "selected_count_mismatch"
    if _integer(record.get("completed")) != count:
        return None, None, "completed_count_mismatch"
    if not _valid_hash(digest):
        return None, None, "collected_node_ids_sha256_missing_or_invalid"
    if record.get("group_key") != expected_group_key:
        return None, None, "collection_group_key_mismatch"
    if record.get("certificate_group") is not certificate:
        return None, None, "certificate_group_flag_mismatch"
    return count, cast(str, digest), None


def _parse_manifest(log_text: str) -> tuple[dict[str, Any] | None, str | None]:
    if "SHARD_INTEGRITY=PASS" not in log_text:
        return None, "backend_integrity_check_missing_or_failed"
    records, malformed = _records(log_text, MANIFEST_PREFIX)
    if malformed:
        return None, "backend_node_manifest_invalid_json"
    if len(records) != 1:
        return None, "backend_node_manifest_missing_or_duplicate"
    return records[0], None


def _normalize_manifest(
    value: dict[str, Any],
) -> tuple[
    dict[str, dict[str, Any]] | None,
    dict[str, dict[str, Any]] | None,
    int | None,
    str | None,
]:
    if value.get("schema_version") != 1:
        return None, None, None, "backend_node_manifest_schema_invalid"
    total = _integer(value.get("collected_node_count"))
    certificate_total = _integer(value.get("certificate_node_count"))
    raw_shards = value.get("shards")
    raw_certificates = value.get("certificate_files")
    if total is None or certificate_total is None:
        return None, None, None, "backend_node_manifest_totals_invalid"
    if not isinstance(raw_shards, list) or not isinstance(raw_certificates, list):
        return None, None, None, "backend_node_manifest_groups_invalid"

    shard_map: dict[str, dict[str, Any]] = {}
    for item in cast(list[object], raw_shards):
        row = _object(item)
        if row is None:
            return None, None, None, "backend_node_manifest_shard_invalid"
        shard = row.get("shard")
        count = _integer(row.get("collected_node_count"))
        assigned_file_count = _integer(row.get("assigned_file_count"))
        if assigned_file_count is None and count is not None:
            assigned_file_count = 1 if count > 0 else 0
        digest = row.get("collected_node_ids_sha256")
        if (
            not isinstance(shard, str)
            or shard not in SHARD_NAMES
            or shard in shard_map
            or count is None
            or assigned_file_count is None
            or not _valid_hash(digest)
        ):
            return None, None, None, "backend_node_manifest_shard_invalid"
        shard_map[shard] = row
    if set(shard_map) != set(SHARD_NAMES):
        return None, None, None, "backend_node_manifest_shard_partition_invalid"

    certificate_map: dict[str, dict[str, Any]] = {}
    for item in cast(list[object], raw_certificates):
        row = _object(item)
        if row is None:
            return None, None, None, "backend_node_manifest_certificate_invalid"
        path = row.get("test_file")
        count = _integer(row.get("collected_node_count"))
        digest = row.get("collected_node_ids_sha256")
        if (
            not isinstance(path, str)
            or not path.startswith("tests/")
            or path in certificate_map
            or count is None
            or not _valid_hash(digest)
        ):
            return None, None, None, "backend_node_manifest_certificate_invalid"
        certificate_map[path] = row
    if not certificate_map:
        return None, None, None, "backend_node_manifest_certificate_partition_empty"

    shard_total = sum(cast(int, shard_map[shard]["collected_node_count"]) for shard in SHARD_NAMES)
    actual_certificate_total = sum(
        cast(int, row["collected_node_count"]) for row in certificate_map.values()
    )
    if actual_certificate_total != certificate_total or shard_total + certificate_total != total:
        return None, None, None, "backend_node_manifest_partition_total_mismatch"
    return shard_map, certificate_map, total, None


def evaluate_gate(
    jobs: object,
    logs: dict[str, str],
    read_errors: dict[str, str],
    *,
    run_id: int,
    run_attempt: int,
    test_sha: str,
    pr_head_sha: str | None = None,
) -> tuple[int, list[str]]:
    """Validate job identity, shard evidence, certificate groups and node totals."""
    output: list[str] = []
    failed = False
    expected_job_head_sha = pr_head_sha if pr_head_sha is not None else test_sha

    def error(message: str) -> None:
        nonlocal failed
        failed = True
        output.append(f"::error::{message}")

    raw_jobs = _object(jobs)
    job_rows = raw_jobs.get("jobs") if raw_jobs is not None else None
    total_count = _integer(raw_jobs.get("total_count")) if raw_jobs is not None else None
    if not isinstance(job_rows, list):
        error("CI_SHARD_EVIDENCE_GATE job_api_response_incomplete")
        typed_job_rows: list[object] = []
    else:
        typed_job_rows = cast(list[object], job_rows)
        if total_count != len(typed_job_rows):
            error("CI_SHARD_EVIDENCE_GATE job_api_response_incomplete")

    by_name: dict[str, list[dict[str, Any]]] = {}
    for item in typed_job_rows:
        row = _object(item)
        if row is None:
            continue
        name = row.get("name")
        if isinstance(name, str) and name in REQUIRED_JOB_NAMES:
            by_name.setdefault(name, []).append(row)

    unique_jobs: dict[str, dict[str, Any]] = {}
    for name in REQUIRED_JOB_NAMES:
        matches = by_name.get(name, [])
        if len(matches) != 1:
            error(f"CI_SHARD_EVIDENCE_GATE job={name} missing_or_duplicate_job")
            continue
        job = matches[0]
        unique_jobs[name] = job
        if job.get("run_id") != run_id:
            error(f"CI_SHARD_EVIDENCE_GATE job={name} run_id_mismatch")
        if job.get("head_sha") != expected_job_head_sha:
            error(f"CI_SHARD_EVIDENCE_GATE job={name} run_head_sha_mismatch")

    manifest: dict[str, Any] | None = None
    manifest_error: str | None = None
    integrity_job = unique_jobs.get("backend-integrity")
    integrity_log = logs.get("backend-integrity")
    if integrity_job is None:
        manifest_error = "backend_integrity_job_missing"
    elif integrity_job.get("run_id") != run_id:
        manifest_error = "backend_integrity_run_id_mismatch"
    elif integrity_job.get("head_sha") != expected_job_head_sha:
        manifest_error = "backend_integrity_run_head_sha_mismatch"
    elif integrity_job.get("conclusion") != "success":
        manifest_error = f"backend_integrity_result_{integrity_job.get('conclusion', 'missing')}"
    elif "backend-integrity" in read_errors:
        manifest_error = "backend_integrity_log_read_failed"
    elif integrity_log is None:
        manifest_error = "backend_integrity_log_missing"
    else:
        manifest, manifest_error = _parse_manifest(integrity_log)
    shard_manifest: dict[str, dict[str, Any]] | None = None
    certificate_manifest: dict[str, dict[str, Any]] | None = None
    expected_total: int | None = None
    if manifest is not None:
        shard_manifest, certificate_manifest, expected_total, manifest_error = _normalize_manifest(
            manifest
        )
    if manifest_error is not None:
        error(f"CI_SHARD_EVIDENCE_GATE backend-integrity reason={manifest_error}")

    actual_shard_counts: dict[str, int] = {}
    actual_certificate_counts: dict[str, int] = {}
    for job_name, shard in SHARD_JOBS.items():
        job = unique_jobs.get(job_name)
        log_text = logs.get(job_name)
        reason: str | None = None
        evidence_status = "UNKNOWN"
        count: int | None = None
        digest: str | None = None
        raw_job_id = job.get("id") if job is not None else None
        job_id = raw_job_id if type(raw_job_id) is int and raw_job_id > 0 else None
        if job is None:
            reason = "job_missing_or_duplicate"
        elif job.get("run_id") != run_id:
            reason = "job_run_id_mismatch"
        elif job.get("head_sha") != expected_job_head_sha:
            reason = "job_run_head_sha_mismatch"
        elif job.get("conclusion") != "success":
            reason = f"job_result_{job.get('conclusion', 'missing')}"
        elif job_name in read_errors:
            reason = "evidence_read_failed"
        elif log_text is None:
            reason = "evidence_log_missing"
        else:
            expected = shard_manifest.get(shard) if shard_manifest is not None else None
            if expected is not None and expected.get("assigned_file_count") == 0:
                empty_records, malformed = _records(log_text, EMPTY_SHARD_PREFIX)
                if malformed or len(empty_records) != 1:
                    reason = "empty_shard_record_missing_duplicate_or_malformed"
                elif empty_records[0] != {
                    "schema_version": 1,
                    "shard": shard,
                    "selected_file_count": 0,
                }:
                    reason = "empty_shard_record_mismatch"
                else:
                    count = 0
                    empty_digest = hashlib.sha256(b"").hexdigest()
                    digest = empty_digest
                    expected_count = cast(int, expected["collected_node_count"])
                    expected_digest = cast(str, expected["collected_node_ids_sha256"])
                    if expected_count != count or expected_digest != digest:
                        reason = "empty_shard_manifest_mismatch"
                    else:
                        actual_shard_counts[shard] = 0
                        output.append(
                            f"SHARD_EVIDENCE={shard} STATUS=PASS RUN_ID={run_id} "
                            f"ATTEMPT={run_attempt} TEST_SHA={test_sha} JOB_ID={job_id} "
                            "COLLECTED=0 NODE_IDS_SHA256=" + empty_digest + " EMPTY=YES"
                        )
                        continue
            if reason is not None:
                error(f"SHARD_EVIDENCE={shard} STATUS=FAIL REASON={reason}")
                continue
            metadata = {
                "run_id": run_id,
                "run_attempt": run_attempt,
                "job_key": job_name,
                "job_id": job_id,
                "test_sha": test_sha,
                "pr_head_sha": pr_head_sha,
            }
            summary = analyze_job_log(log_text, metadata)
            evidence_status = str(summary.get("status", "UNKNOWN"))
            if evidence_status != "PASS":
                issue_list = summary.get("issues")
                issue_text = ",".join(str(issue) for issue in issue_list) if isinstance(
                    issue_list, list
                ) else "evidence_unknown"
                reason = f"msa_shard_evidence_{evidence_status.lower()}:{issue_text}"
            else:
                count_records, malformed = _records(log_text, COUNT_PREFIX)
                if malformed or len(count_records) != 1:
                    reason = "count_record_missing_duplicate_or_malformed"
                else:
                    count, digest, reason = _valid_collection_record(
                        count_records[0], expected_group_key=shard, certificate=False
                    )
                expected = shard_manifest.get(shard) if shard_manifest is not None else None
                if reason is None and expected is None:
                    reason = "expected_collection_manifest_missing"
                if reason is None and expected is not None:
                    expected_count = cast(int, expected["collected_node_count"])
                    expected_digest = cast(str, expected["collected_node_ids_sha256"])
                    if count != expected_count:
                        reason = f"collected_count_mismatch:{count}_expected_{expected_count}"
                    elif digest != expected_digest:
                        reason = "collected_node_ids_sha256_mismatch"
                    else:
                        if count is not None:
                            actual_shard_counts[shard] = count
        if reason is None and count is not None and digest is not None:
            output.append(
                f"SHARD_EVIDENCE={shard} STATUS=PASS RUN_ID={run_id} ATTEMPT={run_attempt} "
                f"TEST_SHA={test_sha} JOB_ID={job_id} COLLECTED={count} "
                f"NODE_IDS_SHA256={digest}"
            )
        else:
            error(
                f"SHARD_EVIDENCE={shard} STATUS=FAIL "
                f"REASON={reason or 'collection_verification_failed'}"
            )

    certificate_job = unique_jobs.get("backend-certificates")
    certificate_log = logs.get("backend-certificates")
    certificate_reason: str | None = None
    certificate_records: list[dict[str, Any]] = []
    if certificate_job is None:
        certificate_reason = "certificate_job_missing_or_duplicate"
    elif certificate_job.get("run_id") != run_id:
        certificate_reason = "certificate_job_run_id_mismatch"
    elif certificate_job.get("head_sha") != expected_job_head_sha:
        certificate_reason = "certificate_job_run_head_sha_mismatch"
    elif certificate_job.get("conclusion") != "success":
        conclusion = certificate_job.get("conclusion", "missing")
        certificate_reason = f"certificate_job_result_{conclusion}"
    elif "backend-certificates" in read_errors:
        certificate_reason = "certificate_evidence_read_failed"
    elif certificate_log is None:
        certificate_reason = "certificate_evidence_log_missing"
    else:
        certificate_records, malformed = _records(certificate_log, COUNT_PREFIX)
        if malformed:
            certificate_reason = "certificate_count_record_malformed"
    if certificate_reason is not None:
        error(f"CERTIFICATE_COLLECTION STATUS=FAIL REASON={certificate_reason}")
    else:
        expected_certificates = certificate_manifest or {}
        actual_by_key: dict[str, list[dict[str, Any]]] = {}
        for record in certificate_records:
            group_key = record.get("group_key")
            if isinstance(group_key, str):
                actual_by_key.setdefault(group_key, []).append(record)
        expected_keys = {f"certificate:{path}" for path in expected_certificates}
        if set(actual_by_key) != expected_keys:
            missing = sorted(expected_keys - set(actual_by_key))
            extra = sorted(set(actual_by_key) - expected_keys)
            error(
                "CERTIFICATE_COLLECTION STATUS=FAIL "
                "REASON=certificate_group_partition_mismatch:"
                f"MISSING={','.join(missing) or 'NONE'}:"
                f"EXTRA={','.join(extra) or 'NONE'}"
            )
        for path, expected in expected_certificates.items():
            group_key = f"certificate:{path}"
            records = actual_by_key.get(group_key, [])
            reason = None
            count: int | None = None
            digest: str | None = None
            if len(records) != 1:
                reason = "certificate_count_record_missing_or_duplicate"
            else:
                count, digest, reason = _valid_collection_record(
                    records[0], expected_group_key=group_key, certificate=True
                )
            expected_count = cast(int, expected["collected_node_count"])
            expected_digest = cast(str, expected["collected_node_ids_sha256"])
            if reason is None and count != expected_count:
                reason = f"collected_count_mismatch:{count}_expected_{expected_count}"
            if reason is None and digest != expected_digest:
                reason = "collected_node_ids_sha256_mismatch"
            if reason is None and count is not None and digest is not None:
                actual_certificate_counts[path] = count
                output.append(
                    f"CERTIFICATE_COLLECTION={path} STATUS=PASS COLLECTED={count} "
                    f"NODE_IDS_SHA256={digest}"
                )
            else:
                error(f"CERTIFICATE_COLLECTION={path} STATUS=FAIL REASON={reason or 'unknown'}")

    if (
        expected_total is not None
        and len(actual_shard_counts) == len(SHARD_NAMES)
        and certificate_manifest is not None
        and set(actual_certificate_counts) == set(certificate_manifest)
    ):
        shard_total = sum(actual_shard_counts[shard] for shard in SHARD_NAMES)
        certificate_total = sum(actual_certificate_counts.values())
        actual_total = shard_total + certificate_total
        equation = "+".join(str(actual_shard_counts[shard]) for shard in SHARD_NAMES)
        if actual_total != expected_total:
            error(
                f"BACKEND_NODE_RECONCILIATION=FAIL SHARDS={equation} "
                f"CERTIFICATES={certificate_total} "
                f"TOTAL={actual_total} CHECK_TOTAL={expected_total}"
            )
        else:
            output.append(
                f"BACKEND_NODE_RECONCILIATION=PASS SHARDS={equation}={shard_total} "
                f"CERTIFICATES={certificate_total} TOTAL={actual_total} "
                f"CHECK_TOTAL={expected_total}"
            )
    else:
        error("BACKEND_NODE_RECONCILIATION=FAIL reason=collection_groups_incomplete")

    output.append(f"CI_SHARD_EVIDENCE_GATE={'FAIL' if failed else 'PASS'}")
    return (1 if failed else 0), output


def _run(command: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, capture_output=True, check=False, text=True)


def _log_read_error(result: subprocess.CompletedProcess[str]) -> tuple[str, bool]:
    if result.returncode == 0:
        return "empty_response", True
    detail = f"{result.stdout}\n{result.stderr}".lower()
    status_match = re.search(r"\bhttp\s+(\d{3})\b", detail)
    if status_match is not None:
        status = int(status_match.group(1))
        return f"http_{status}", status in (404, 408, 429) or 500 <= status < 600
    if any(
        marker in detail
        for marker in (
            "timed out",
            "timeout",
            "connection reset",
            "connection refused",
            "failed to connect",
            "temporarily unavailable",
            "temporary failure",
            "network is unreachable",
            "could not resolve host",
            "unable to resolve host",
        )
    ):
        return "transient_network_error", True
    raw_detail = result.stderr.strip() or result.stdout.strip()
    raw_detail = re.sub(r"https?://[^\s)]+", "<url>", raw_detail)
    safe_detail = re.sub(r"\s+", " ", raw_detail).strip()
    safe_detail = re.sub(r"[^A-Za-z0-9_.:/ <>-]", "?", safe_detail)[:120]
    suffix = f"_{safe_detail}" if safe_detail else "_no_error_text"
    return f"gh_exit_{result.returncode}{suffix}", False


def read_job_log(repo: str, job_id: int) -> tuple[str | None, str | None]:
    command = [
        "gh",
        "api",
        "--allow-escape-sequences",
        f"repos/{repo}/actions/jobs/{job_id}/logs",
    ]
    for attempt in range(LOG_READ_ATTEMPTS):
        result = _run(command)
        if "unknown flag: --allow-escape-sequences" in result.stderr:
            command.remove("--allow-escape-sequences")
            result = _run(command)
        if result.returncode == 0 and result.stdout:
            return result.stdout, None
        error, transient = _log_read_error(result)
        if not transient or attempt + 1 == LOG_READ_ATTEMPTS:
            return None, f"log_read_{error}"
        time.sleep(min(2**attempt, 8))
    return None, "log_read_retry_exhausted"


def main() -> int:
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    test_sha = os.environ.get("GITHUB_SHA", "")
    pr_head_sha = os.environ.get("EXPECTED_PR_HEAD_SHA") or None
    run_id_text = os.environ.get("GITHUB_RUN_ID", "")
    run_attempt_text = os.environ.get("GITHUB_RUN_ATTEMPT", "")
    try:
        run_id = int(run_id_text)
        run_attempt = int(run_attempt_text)
    except ValueError:
        print("::error::CI_SHARD_EVIDENCE_GATE run_identity_invalid")
        return 1
    if not repo or run_id < 1 or run_attempt < 1 or not re.fullmatch(r"[0-9a-fA-F]{40}", test_sha):
        print("::error::CI_SHARD_EVIDENCE_GATE run_identity_invalid")
        return 1

    endpoint = (
        f"repos/{repo}/actions/runs/{run_id}/attempts/{run_attempt}/jobs?per_page=100"
    )
    api = _run(["gh", "api", endpoint])
    if api.returncode != 0:
        print(f"::error::CI_SHARD_EVIDENCE_GATE job_api_read_failed exit={api.returncode}")
        return 1
    try:
        jobs_value = json.loads(api.stdout, object_pairs_hook=_unique_json_object)
    except (json.JSONDecodeError, ValueError):
        print("::error::CI_SHARD_EVIDENCE_GATE job_api_json_invalid")
        return 1
    jobs = _object(jobs_value)
    rows = jobs.get("jobs") if jobs is not None else None
    if not isinstance(rows, list):
        print("::error::CI_SHARD_EVIDENCE_GATE job_api_jobs_missing")
        return 1

    logs: dict[str, str] = {}
    read_errors: dict[str, str] = {}
    log_requests: dict[str, int] = {}
    job_by_name: dict[str, list[dict[str, Any]]] = {}
    for item in cast(list[object], rows):
        row = _object(item)
        if row is None or not isinstance(row.get("name"), str):
            continue
        name = cast(str, row["name"])
        if name in REQUIRED_JOB_NAMES:
            job_by_name.setdefault(name, []).append(row)
    for name in REQUIRED_JOB_NAMES:
        matches = job_by_name.get(name, [])
        if len(matches) != 1:
            continue
        job_id = matches[0].get("id")
        if type(job_id) is not int or job_id < 1:
            read_errors[name] = "job_id_missing"
            continue
        log_requests[name] = job_id

    with ThreadPoolExecutor(max_workers=len(REQUIRED_JOB_NAMES)) as executor:
        log_futures = {
            name: executor.submit(read_job_log, repo, job_id)
            for name, job_id in log_requests.items()
        }
        for name in REQUIRED_JOB_NAMES:
            future = log_futures.get(name)
            if future is None:
                continue
            log_text, read_error = future.result()
            if read_error is not None:
                read_errors[name] = read_error
            elif log_text is not None:
                logs[name] = normalize_gh_run_log(log_text, name)

    exit_code, lines = evaluate_gate(
        jobs_value,
        logs,
        read_errors,
        run_id=run_id,
        run_attempt=run_attempt,
        test_sha=test_sha.lower(),
        pr_head_sha=pr_head_sha.lower() if pr_head_sha is not None else None,
    )
    for name in REQUIRED_JOB_NAMES:
        if name in read_errors:
            print(
                f"CI_SHARD_EVIDENCE_GATE job={name} log_read_error={read_errors[name]}",
                flush=True,
            )
    for line in lines:
        print(line, flush=True)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
