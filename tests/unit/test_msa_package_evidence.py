from __future__ import annotations

import csv
import hashlib
import json
import os
import socket
import subprocess
from pathlib import Path
from typing import Any

import pytest
from tools import msa_package_evidence as evidence

EXPECTED_FIELDS = [
    "package_number",
    "archive_name_sha256",
    "member_set_sha256",
    "member_count",
    "historical_archive_bytes",
    "historical_archive_content_sha256",
    "historical_archive_name_sha256",
]


def sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


EXPECTED_DESTINATION_SHA256 = sha("one destination")
EXPECTED_BATCH_SHA256 = sha("one batch")
EXPECTED_SOURCE_EVIDENCE_SHA256 = sha("source evidence")


def row_values(
    *,
    package_number: int = 1,
    history_size: int | None = 10,
    history_hash: str | None = None,
    no_history_hash: bool = False,
) -> dict[str, str]:
    if history_hash is None and history_size is not None and not no_history_hash:
        history_hash = sha("historic archive")
    return {
        "package_number": str(package_number),
        "archive_name_sha256": sha(f"expected archive name {package_number}"),
        "member_set_sha256": sha("expected member set"),
        "member_count": "2",
        "historical_archive_bytes": "" if history_size is None else str(history_size),
        "historical_archive_content_sha256": history_hash or "",
        "historical_archive_name_sha256": sha(f"expected archive name {package_number}"),
    }


def write_expected(path: Path, rows: list[dict[str, str]]) -> str:
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=EXPECTED_FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def observation(row: dict[str, str]) -> dict[str, Any]:
    destination = EXPECTED_DESTINATION_SHA256
    batch = EXPECTED_BATCH_SHA256
    return {
        "schema_version": 1,
        "expected_csv_sha256": "",
        "destination_sha256": destination,
        "observed_at": "2026-12-16T12:00:00Z",
        "batch_sha256": batch,
        "scope": {
            "kind": "single_destination_expected_package_inventory",
            "complete": True,
            "destination_sha256": destination,
            "expected_csv_sha256": "",
        },
        "source": {
            "kind": "independent_readonly_observation",
            "evidence_sha256": EXPECTED_SOURCE_EVIDENCE_SHA256,
            "independent_of_uploader": True,
        },
        "objects": [
            {
                "package_number": int(row["package_number"]),
                "archive_name_sha256": row["archive_name_sha256"],
                "batch_sha256": batch,
                "physical_object_sha256": sha("physical object"),
                "presence": "PRESENT",
                "size_bytes": 10,
                "stream_sha256": row["historical_archive_content_sha256"],
                "member_count": 2,
                "member_set_sha256": row["member_set_sha256"],
                "evidence_sources": [
                    "independent_inventory",
                    "independent_stream_readback",
                    "independent_member_manifest",
                ],
                "member_witnesses": None,
            }
        ],
    }


def write_observation(path: Path, obj: dict[str, Any], expected_sha256: str) -> str:
    obj["expected_csv_sha256"] = expected_sha256
    obj["scope"]["expected_csv_sha256"] = expected_sha256
    path.write_text(json.dumps(obj, sort_keys=True), encoding="utf-8")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def invoke(
    expected_path: Path,
    expected_sha256: str,
    output_path: Path,
    *,
    package_count: int = 1,
    member_count: int = 2,
    observation_path: Path | None = None,
    observation_sha256: str | None = None,
    expected_destination_sha256: str | None = EXPECTED_DESTINATION_SHA256,
    expected_batch_sha256: str | None = EXPECTED_BATCH_SHA256,
    expected_source_evidence_sha256: str | None = EXPECTED_SOURCE_EVIDENCE_SHA256,
) -> int:
    args = [
        "--expected",
        str(expected_path),
        "--expected-sha256",
        expected_sha256,
        "--expected-package-count",
        str(package_count),
        "--expected-member-count",
        str(member_count),
        "--output",
        str(output_path),
    ]
    if observation_path is not None:
        assert observation_sha256 is not None
        args.extend(["--observations", str(observation_path)])
        args.extend(["--observations-sha256", observation_sha256])
        if expected_destination_sha256 is not None:
            args.extend(["--expected-destination-sha256", expected_destination_sha256])
        if expected_batch_sha256 is not None:
            args.extend(["--expected-batch-sha256", expected_batch_sha256])
        if expected_source_evidence_sha256 is not None:
            args.extend(["--expected-source-evidence-sha256", expected_source_evidence_sha256])
    return evidence.main(args)


def observed_record(row: dict[str, str], physical_name: str) -> dict[str, Any]:
    record = observation(row)["objects"][0]
    record["physical_object_sha256"] = sha(physical_name)
    return record


def reconcile_synthetic(
    tmp_path: Path,
    expected_rows: list[dict[str, str]],
    observed_records: list[dict[str, Any]],
    *,
    stem: str,
    complete: bool = True,
) -> tuple[dict[str, Any], str]:
    expected_path = tmp_path / f"{stem}-expected.csv"
    expected_sha = write_expected(expected_path, expected_rows)
    obj = observation(expected_rows[0])
    obj["scope"]["complete"] = complete
    obj["objects"] = observed_records
    obs_path = tmp_path / f"{stem}-observation.json"
    obs_sha = write_observation(obs_path, obj, expected_sha)
    output = tmp_path / f"{stem}-report.json"
    assert (
        invoke(
            expected_path,
            expected_sha,
            output,
            package_count=len(expected_rows),
            member_count=sum(int(row["member_count"]) for row in expected_rows),
            observation_path=obs_path,
            observation_sha256=obs_sha,
        )
        == 0
    )
    output_text = output.read_text(encoding="utf-8")
    return json.loads(output_text), output_text


@pytest.fixture(autouse=True)
def forbid_network_and_external_processes(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> None:
        del args, kwargs
        raise AssertionError("network or external process call is forbidden")

    for name in ("Popen", "run", "call", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, forbidden)
    monkeypatch.setattr(os, "system", forbidden)
    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)


def test_independent_stream_and_member_match(tmp_path: Path) -> None:
    expected_path = tmp_path / "expected.csv"
    row = row_values()
    expected_sha = write_expected(expected_path, [row])
    obs_path = tmp_path / "observation.json"
    obs_sha = write_observation(obs_path, observation(row), expected_sha)
    output = tmp_path / "report.json"

    assert (
        invoke(
            expected_path,
            expected_sha,
            output,
            observation_path=obs_path,
            observation_sha256=obs_sha,
        )
        == 0
    )
    report = json.loads(output.read_text(encoding="utf-8"))
    item = report["packages"][0]
    assert item["classification"] == "CONTENT_MATCH_HISTORY"
    assert item["historical_size_comparison"] == "MATCH"
    assert item["historical_content_sha256_comparison"] == "MATCH"
    assert item["member_fingerprint_comparison"] == "MATCH"
    assert report["counts"]["state_partition_total"] == 1
    assert report["counts"]["remote_stream_readbacks"] == 1
    assert report["network"] == "NOT_RUN"
    assert report["remote_write"] == "NOT_RUN"
    assert report["observation"]["sha256"] == obs_sha
    assert report["observation"]["expected_destination_sha256"] == EXPECTED_DESTINATION_SHA256
    assert report["observation"]["destination_binding"] == "MATCHED_TO_EXPECTED"
    assert report["observation"]["expected_csv_binding"] == "MATCH"
    assert report["observation"]["batch_binding"] == "MATCHED_TO_EXPECTED"
    assert report["observation"]["batch_rows_internal_consistency"] == "MATCH"
    assert report["observation"]["source_evidence_binding"] == "MATCHED_TO_EXPECTED"
    assert report["observation"]["enumeration_integrity"]["trust"] == "TRUSTED"
    assert report["observation"]["enumeration_integrity"]["conflict_reasons"] == []
    assert "physical object" not in output.read_text(encoding="utf-8")
    report_text = output.read_text(encoding="utf-8")
    assert "package_number" not in report_text
    assert "archive_name_sha256" not in report_text
    assert str(expected_path) not in report_text
    assert EXPECTED_BATCH_SHA256 not in report_text
    assert EXPECTED_SOURCE_EVIDENCE_SHA256 not in report_text


@pytest.mark.parametrize(
    ("change_top_level", "change_scope"),
    [(True, True), (True, False), (False, True)],
)
def test_observation_destination_must_match_independent_pin(
    tmp_path: Path, change_top_level: bool, change_scope: bool
) -> None:
    expected_path = tmp_path / "expected.csv"
    row = row_values()
    expected_sha = write_expected(expected_path, [row])
    obj = observation(row)
    other_destination = sha("another destination")
    if change_top_level:
        obj["destination_sha256"] = other_destination
    if change_scope:
        obj["scope"]["destination_sha256"] = other_destination
    obs_path = tmp_path / "observation.json"
    obs_sha = write_observation(obs_path, obj, expected_sha)
    output = tmp_path / "report.json"

    assert (
        invoke(
            expected_path,
            expected_sha,
            output,
            observation_path=obs_path,
            observation_sha256=obs_sha,
            expected_destination_sha256=EXPECTED_DESTINATION_SHA256,
        )
        == 0
    )
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["observation"]["sha256"] == obs_sha
    assert report["observation"]["destination_binding"] == "MISMATCH"
    assert report["counts"]["historical_content_matches"] == 0
    assert report["counts"]["confirmed_absent"] == 0
    assert report["counts"]["remote_presence_unknown"] == 1
    assert report["packages"][0]["classification"] == "OBSERVATION_UNTRUSTED"


def test_observation_without_independent_destination_pin_fails_closed(
    tmp_path: Path,
) -> None:
    expected_path = tmp_path / "expected.csv"
    row = row_values()
    expected_sha = write_expected(expected_path, [row])
    obs_path = tmp_path / "observation.json"
    obs_sha = write_observation(obs_path, observation(row), expected_sha)
    output = tmp_path / "report.json"

    with pytest.raises(SystemExit) as exc_info:
        invoke(
            expected_path,
            expected_sha,
            output,
            observation_path=obs_path,
            observation_sha256=obs_sha,
            expected_destination_sha256=None,
        )
    assert exc_info.value.code == 2
    assert not output.exists()


def test_name_and_size_only_never_claim_content_match(tmp_path: Path) -> None:
    expected_path = tmp_path / "expected.csv"
    row = row_values()
    expected_sha = write_expected(expected_path, [row])
    obj = observation(row)
    item = obj["objects"][0]
    item["stream_sha256"] = None
    item["member_count"] = None
    item["member_set_sha256"] = None
    item["evidence_sources"] = ["independent_inventory"]
    obs_path = tmp_path / "observation.json"
    obs_sha = write_observation(obs_path, obj, expected_sha)
    output = tmp_path / "report.json"

    assert (
        invoke(
            expected_path,
            expected_sha,
            output,
            observation_path=obs_path,
            observation_sha256=obs_sha,
        )
        == 0
    )
    item_report = json.loads(output.read_text(encoding="utf-8"))["packages"][0]
    assert item_report["classification"] == "PRESENT_SIZE_ONLY"
    assert item_report["historical_size_comparison"] == "MATCH"
    assert item_report["historical_content_sha256_comparison"] == "NOT_TRUSTED_OR_NOT_OBSERVED"
    assert item_report["member_fingerprint_comparison"] == "NOT_TRUSTED_OR_NOT_OBSERVED"


def test_incomplete_enumeration_does_not_claim_absence(tmp_path: Path) -> None:
    expected_path = tmp_path / "expected.csv"
    row = row_values()
    expected_sha = write_expected(expected_path, [row])
    obj = observation(row)
    obj["scope"]["complete"] = False
    obj["objects"] = []
    obs_path = tmp_path / "observation.json"
    obs_sha = write_observation(obs_path, obj, expected_sha)
    output = tmp_path / "report.json"

    assert (
        invoke(
            expected_path,
            expected_sha,
            output,
            observation_path=obs_path,
            observation_sha256=obs_sha,
        )
        == 0
    )
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["packages"][0]["classification"] == "OBSERVATION_UNTRUSTED"
    assert report["counts"]["confirmed_absent"] == 0
    assert report["counts"]["remote_presence_unknown"] == 1
    integrity = report["observation"]["enumeration_integrity"]
    assert integrity["declared_scope"] == "INCOMPLETE"
    assert integrity["trust"] == "WITHHELD"
    assert integrity["conflict_reasons"] == []
    assert "SCOPE_DECLARED_INCOMPLETE" in integrity["trust_reasons"]
    assert integrity["inferred_absence_impact"]["decision"] == "WITHHELD"


def test_complete_same_scope_can_confirm_absence(tmp_path: Path) -> None:
    expected_path = tmp_path / "expected.csv"
    row = row_values()
    expected_sha = write_expected(expected_path, [row])
    obj = observation(row)
    obj["objects"] = []
    obs_path = tmp_path / "observation.json"
    obs_sha = write_observation(obs_path, obj, expected_sha)
    output = tmp_path / "report.json"

    assert (
        invoke(
            expected_path,
            expected_sha,
            output,
            observation_path=obs_path,
            observation_sha256=obs_sha,
        )
        == 0
    )
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["packages"][0]["classification"] == "ABSENT_CONFIRMED"
    assert report["counts"]["confirmed_absent"] == 1
    assert report["counts"]["state_partition_total"] == 1
    integrity = report["observation"]["enumeration_integrity"]
    assert integrity["declared_scope"] == "COMPLETE"
    assert integrity["trust"] == "TRUSTED"
    assert integrity["conflict_reasons"] == []
    assert integrity["inferred_absence_impact"]["decision"] == "ALLOWED"


def test_duplicate_objects_are_conflicts_not_last_write_wins(tmp_path: Path) -> None:
    expected_path = tmp_path / "expected.csv"
    row = row_values()
    expected_sha = write_expected(expected_path, [row])
    obj = observation(row)
    duplicate = dict(obj["objects"][0])
    duplicate["physical_object_sha256"] = sha("second physical object")
    obj["objects"].append(duplicate)
    obs_path = tmp_path / "observation.json"
    obs_sha = write_observation(obs_path, obj, expected_sha)
    output = tmp_path / "report.json"

    assert (
        invoke(
            expected_path,
            expected_sha,
            output,
            observation_path=obs_path,
            observation_sha256=obs_sha,
        )
        == 0
    )
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["packages"][0]["classification"] == "CONFLICT"
    assert report["counts"]["conflicting_packages"] == 1
    integrity = report["observation"]["enumeration_integrity"]
    assert integrity["trust"] == "WITHHELD"
    assert "DUPLICATE_PACKAGE_NUMBER" in integrity["conflict_reasons"]


@pytest.mark.parametrize(
    ("defect", "expected_reason"),
    [
        ("duplicate_package_number", "DUPLICATE_PACKAGE_NUMBER"),
        ("shared_physical_object", "SHARED_PHYSICAL_OBJECT"),
        ("archive_name_mismatch", "ARCHIVE_NAME_MISMATCH"),
        ("cross_batch_record", "CROSS_BATCH_RECORD"),
        ("unexpected_record", "UNRECOGNIZED_PACKAGE_RECORD"),
        ("contradictory_shape", "CONTRADICTORY_RECORD_SHAPE"),
        ("member_witness_conflict", "MEMBER_WITNESS_CONFLICT"),
    ],
)
def test_inventory_conflicts_withhold_inferred_absence(
    tmp_path: Path, defect: str, expected_reason: str
) -> None:
    rows = [row_values(package_number=n) for n in (1, 2, 3)]
    first = observed_record(rows[0], "WG6-SYNTHETIC-OBJECT-A")
    third = observed_record(rows[2], "WG6-SYNTHETIC-OBJECT-C")
    records = [first, third]
    if defect == "duplicate_package_number":
        duplicate = dict(first)
        duplicate["physical_object_sha256"] = sha("WG6-SYNTHETIC-OBJECT-A-SECOND")
        records.insert(1, duplicate)
    elif defect == "shared_physical_object":
        third["physical_object_sha256"] = first["physical_object_sha256"]
    elif defect == "archive_name_mismatch":
        first["archive_name_sha256"] = sha("WG6-SYNTHETIC-WRONG-NAME")
    elif defect == "cross_batch_record":
        first["batch_sha256"] = sha("WG6-SYNTHETIC-OTHER-BATCH")
    elif defect == "unexpected_record":
        extra = dict(first)
        extra["package_number"] = 99
        extra["archive_name_sha256"] = sha("WG6-SYNTHETIC-UNEXPECTED-NAME")
        extra["physical_object_sha256"] = sha("WG6-SYNTHETIC-UNEXPECTED-OBJECT")
        records.append(extra)
    elif defect == "contradictory_shape":
        first["presence"] = "ABSENT"
    elif defect == "member_witness_conflict":
        first["member_witnesses"] = [
            {
                "member_name_sha256": sha("WG6-SYNTHETIC-DUPLICATE-MEMBER"),
                "size_bytes": 1,
                "content_sha256": sha("WG6-SYNTHETIC-CONTENT-A"),
            },
            {
                "member_name_sha256": sha("WG6-SYNTHETIC-DUPLICATE-MEMBER"),
                "size_bytes": 1,
                "content_sha256": sha("WG6-SYNTHETIC-CONTENT-B"),
            },
        ]

    report, output_text = reconcile_synthetic(tmp_path, rows, records, stem=defect)
    integrity = report["observation"]["enumeration_integrity"]
    expected_first_classification = (
        "OBSERVATION_UNTRUSTED" if defect == "unexpected_record" else "CONFLICT"
    )
    assert report["packages"][0]["classification"] == expected_first_classification
    assert report["packages"][1]["classification"] == "OBSERVATION_UNTRUSTED"
    assert report["packages"][1]["object_presence"] == "UNKNOWN_INCOMPLETE_SCOPE"
    assert report["counts"]["confirmed_absent"] == 0
    assert report["counts"]["remote_presence_unknown"] == len(rows)
    assert report["counts"]["confirmed_absent"] + report["counts"][
        "remote_presence_unknown"
    ] == len(rows)
    assert report["counts"]["state_partition_total"] == len(rows)
    assert sum(report["counts"]["state_counts"].values()) == len(rows)
    assert integrity["trust"] == "WITHHELD"
    assert expected_reason in integrity["conflict_reasons"]
    assert integrity["inferred_absence_impact"] == {
        "decision": "WITHHELD",
        "unobserved_expected_package_count": 1,
        "scope": "ALL_UNOBSERVED_EXPECTED_PACKAGES",
    }
    assert "WG6-SYNTHETIC-" not in output_text
    assert str(tmp_path) not in output_text


def test_reordered_inventory_and_manifest_keep_same_classifications(tmp_path: Path) -> None:
    rows = [row_values(package_number=n) for n in (1, 2, 3)]
    first = observed_record(rows[0], "WG6-SYNTHETIC-SHARED-OBJECT")
    third = observed_record(rows[2], "WG6-SYNTHETIC-SHARED-OBJECT")
    forward, _ = reconcile_synthetic(tmp_path, rows, [first, third], stem="forward")
    reverse, _ = reconcile_synthetic(tmp_path, list(reversed(rows)), [third, first], stem="reverse")
    forward_projection = {
        "classifications": [item["classification"] for item in forward["packages"]],
        "counts": forward["counts"],
        "enumeration_integrity": forward["observation"]["enumeration_integrity"],
    }
    reverse_projection = {
        "classifications": [item["classification"] for item in reverse["packages"]],
        "counts": reverse["counts"],
        "enumeration_integrity": reverse["observation"]["enumeration_integrity"],
    }
    assert json.loads(json.dumps(forward_projection, sort_keys=True)) == json.loads(
        json.dumps(reverse_projection, sort_keys=True)
    )


def test_historical_content_mismatch_does_not_break_complete_enumeration(
    tmp_path: Path,
) -> None:
    rows = [row_values(package_number=n) for n in (1, 2)]
    first = observed_record(rows[0], "WG6-SYNTHETIC-HISTORY-MISMATCH")
    first["stream_sha256"] = sha("different historical content")
    report, _ = reconcile_synthetic(tmp_path, rows, [first], stem="history-mismatch")
    integrity = report["observation"]["enumeration_integrity"]
    assert report["packages"][0]["classification"] == "CONFLICT"
    assert report["packages"][0]["historical_content_sha256_comparison"] == "MISMATCH"
    assert report["packages"][1]["classification"] == "ABSENT_CONFIRMED"
    assert report["counts"]["confirmed_absent"] == 1
    assert integrity["trust"] == "TRUSTED"
    assert integrity["conflict_reasons"] == []
    assert integrity["inferred_absence_impact"] == {
        "decision": "ALLOWED",
        "unobserved_expected_package_count": 1,
        "scope": "ALL_UNOBSERVED_EXPECTED_PACKAGES",
    }


def test_same_member_name_with_different_content_is_conflict(tmp_path: Path) -> None:
    expected_path = tmp_path / "expected.csv"
    row = row_values()
    expected_sha = write_expected(expected_path, [row])
    obj = observation(row)
    obj["objects"][0]["member_witnesses"] = [
        {
            "member_name_sha256": sha("same member name"),
            "size_bytes": 4,
            "content_sha256": sha("first content"),
        },
        {
            "member_name_sha256": sha("same member name"),
            "size_bytes": 5,
            "content_sha256": sha("different content"),
        },
    ]
    obs_path = tmp_path / "observation.json"
    obs_sha = write_observation(obs_path, obj, expected_sha)
    output = tmp_path / "report.json"

    assert (
        invoke(
            expected_path,
            expected_sha,
            output,
            observation_path=obs_path,
            observation_sha256=obs_sha,
        )
        == 0
    )
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["packages"][0]["classification"] == "CONFLICT"


def test_cross_batch_record_is_conflict(tmp_path: Path) -> None:
    expected_path = tmp_path / "expected.csv"
    row = row_values()
    expected_sha = write_expected(expected_path, [row])
    obj = observation(row)
    obj["objects"][0]["batch_sha256"] = sha("different batch")
    obs_path = tmp_path / "observation.json"
    obs_sha = write_observation(obs_path, obj, expected_sha)
    output = tmp_path / "report.json"

    assert (
        invoke(
            expected_path,
            expected_sha,
            output,
            observation_path=obs_path,
            observation_sha256=obs_sha,
        )
        == 0
    )
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["packages"][0]["classification"] == "CONFLICT"


def test_truncated_or_size_mismatch_is_conflict(tmp_path: Path) -> None:
    expected_path = tmp_path / "expected.csv"
    row = row_values()
    expected_sha = write_expected(expected_path, [row])
    obj = observation(row)
    obj["objects"][0]["size_bytes"] = 5
    obj["objects"][0]["stream_sha256"] = sha("truncated")
    obs_path = tmp_path / "observation.json"
    obs_sha = write_observation(obs_path, obj, expected_sha)
    output = tmp_path / "report.json"

    assert (
        invoke(
            expected_path,
            expected_sha,
            output,
            observation_path=obs_path,
            observation_sha256=obs_sha,
        )
        == 0
    )
    report = json.loads(output.read_text(encoding="utf-8"))
    item = report["packages"][0]
    assert item["classification"] == "CONFLICT"
    assert item["historical_size_comparison"] == "MISMATCH"
    assert item["historical_content_sha256_comparison"] == "MISMATCH"


def test_missing_observations_keeps_presence_unknown_and_partitions(tmp_path: Path) -> None:
    expected_path = tmp_path / "expected.csv"
    rows = [row_values(), row_values(package_number=2, history_size=None, history_hash=None)]
    expected_sha = write_expected(expected_path, rows)
    output = tmp_path / "report.json"

    assert (
        invoke(
            expected_path,
            expected_sha,
            output,
            package_count=2,
            member_count=4,
        )
        == 0
    )
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["counts"]["historical_artifact_baseline_available"] == 1
    assert report["counts"]["pending_historical_lookup"] == 1
    assert report["counts"]["remote_stream_readbacks"] == 0
    assert report["counts"]["confirmed_absent"] == 0
    assert report["counts"]["remote_presence_unknown"] == 2
    assert report["counts"]["state_partition_total"] == 2
    assert report["observation"]["enumeration_integrity"] == {
        "declared_scope": "NOT_PROVIDED",
        "trust": "NOT_PROVIDED",
        "conflict_reasons": [],
        "trust_reasons": [],
        "inferred_absence_impact": {
            "decision": "NOT_APPLICABLE",
            "unobserved_expected_package_count": 2,
            "scope": "NONE",
        },
    }


def test_missing_history_hash_is_not_a_content_baseline(tmp_path: Path) -> None:
    expected_path = tmp_path / "expected.csv"
    row = row_values(history_size=10, no_history_hash=True)
    expected_sha = write_expected(expected_path, [row])
    obj = observation(row)
    obj["objects"][0]["stream_sha256"] = sha("new current content")
    obs_path = tmp_path / "observation.json"
    obs_sha = write_observation(obs_path, obj, expected_sha)
    output = tmp_path / "report.json"

    assert (
        invoke(
            expected_path,
            expected_sha,
            output,
            observation_path=obs_path,
            observation_sha256=obs_sha,
        )
        == 0
    )
    report = json.loads(output.read_text(encoding="utf-8"))
    item = report["packages"][0]
    assert item["classification"] == "OBSERVED_CONTENT_NO_HISTORICAL_BASELINE"
    assert item["historical_content_sha256_comparison"] == "NO_HISTORICAL_CONTENT_BASELINE"
    assert report["counts"]["historical_artifact_baseline_available"] == 0


def test_unknown_source_is_untrusted(tmp_path: Path) -> None:
    expected_path = tmp_path / "expected.csv"
    row = row_values()
    expected_sha = write_expected(expected_path, [row])
    obj = observation(row)
    obj["source"]["kind"] = "unknown_source"
    obs_path = tmp_path / "observation.json"
    obs_sha = write_observation(obs_path, obj, expected_sha)
    output = tmp_path / "report.json"

    assert (
        invoke(
            expected_path,
            expected_sha,
            output,
            observation_path=obs_path,
            observation_sha256=obs_sha,
        )
        == 0
    )
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["packages"][0]["classification"] == "OBSERVATION_UNTRUSTED"
    assert report["counts"]["historical_content_matches"] == 0


@pytest.mark.parametrize("bad_value", [True, -1])
def test_boolean_or_negative_observation_integer_fails_closed(
    tmp_path: Path, bad_value: Any
) -> None:
    expected_path = tmp_path / "expected.csv"
    row = row_values()
    expected_sha = write_expected(expected_path, [row])
    obj = observation(row)
    obj["objects"][0]["size_bytes"] = bad_value
    obs_path = tmp_path / "observation.json"
    obs_sha = write_observation(obs_path, obj, expected_sha)
    output = tmp_path / "report.json"

    assert (
        invoke(
            expected_path,
            expected_sha,
            output,
            observation_path=obs_path,
            observation_sha256=obs_sha,
        )
        == 2
    )
    assert not output.exists()


def test_duplicate_json_keys_rejected(tmp_path: Path) -> None:
    expected_path = tmp_path / "expected.csv"
    expected_sha = write_expected(expected_path, [row_values()])
    obs_path = tmp_path / "observation.json"
    obs_path.write_text('{"schema_version":1,"schema_version":1}', encoding="utf-8")
    obs_sha = hashlib.sha256(obs_path.read_bytes()).hexdigest()
    output = tmp_path / "report.json"

    assert (
        invoke(
            expected_path,
            expected_sha,
            output,
            observation_path=obs_path,
            observation_sha256=obs_sha,
        )
        == 2
    )
    assert not output.exists()


def test_duplicate_csv_header_rejected(tmp_path: Path) -> None:
    expected_path = tmp_path / "expected.csv"
    expected_path.write_text(
        "package_number,package_number,archive_name_sha256,member_set_sha256,"
        "member_count,historical_archive_bytes,historical_archive_content_sha256,"
        "historical_archive_name_sha256\n",
        encoding="utf-8",
    )
    expected_sha = hashlib.sha256(expected_path.read_bytes()).hexdigest()
    output = tmp_path / "report.json"

    assert invoke(expected_path, expected_sha, output) == 2
    assert not output.exists()


def test_changed_manifest_sha_rejected_without_output(tmp_path: Path) -> None:
    expected_path = tmp_path / "expected.csv"
    digest = write_expected(expected_path, [row_values()])
    expected_path.write_text(expected_path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    output = tmp_path / "report.json"

    assert invoke(expected_path, digest, output) == 2
    assert not output.exists()


def test_existing_output_is_never_overwritten(tmp_path: Path) -> None:
    expected_path = tmp_path / "expected.csv"
    expected_sha = write_expected(expected_path, [row_values()])
    output = tmp_path / "report.json"
    output.write_bytes(b"existing")

    assert invoke(expected_path, expected_sha, output) == 2
    assert output.read_bytes() == b"existing"


def test_symlink_input_is_rejected(tmp_path: Path) -> None:
    real_expected = tmp_path / "real.csv"
    digest = write_expected(real_expected, [row_values()])
    symlink = tmp_path / "linked.csv"
    symlink.symlink_to(real_expected)
    output = tmp_path / "report.json"

    assert invoke(symlink, digest, output) == 2
    assert not output.exists()


def test_self_consistent_replacement_batch_and_source_are_untrusted(tmp_path: Path) -> None:
    expected_path = tmp_path / "expected.csv"
    row = row_values()
    expected_sha = write_expected(expected_path, [row])
    obj = observation(row)
    replacement_batch = sha("replacement batch")
    obj["batch_sha256"] = replacement_batch
    obj["objects"][0]["batch_sha256"] = replacement_batch
    obj["source"]["evidence_sha256"] = sha("replacement source")
    obs_path = tmp_path / "observation.json"
    obs_sha = write_observation(obs_path, obj, expected_sha)
    output = tmp_path / "report.json"

    assert (
        invoke(
            expected_path,
            expected_sha,
            output,
            observation_path=obs_path,
            observation_sha256=obs_sha,
        )
        == 0
    )
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["observation"]["batch_binding"] == "MISMATCH"
    assert report["observation"]["batch_rows_internal_consistency"] == "MATCH"
    assert report["observation"]["source_evidence_binding"] == "MISMATCH"
    assert report["observation"]["status"] == "UNTRUSTED"
    assert report["packages"][0]["classification"] == "OBSERVATION_UNTRUSTED"
    assert report["counts"]["historical_content_matches"] == 0
    assert report["counts"]["confirmed_absent"] == 0


def test_one_record_from_another_batch_is_reported_as_conflict(tmp_path: Path) -> None:
    expected_path = tmp_path / "expected.csv"
    rows = [row_values(), row_values(package_number=2)]
    expected_sha = write_expected(expected_path, rows)
    obj = observation(rows[0])
    second = observation(rows[1])["objects"][0]
    second["batch_sha256"] = sha("different batch")
    obj["objects"].append(second)
    obs_path = tmp_path / "observation.json"
    obs_sha = write_observation(obs_path, obj, expected_sha)
    output = tmp_path / "report.json"

    assert (
        invoke(
            expected_path,
            expected_sha,
            output,
            package_count=2,
            member_count=4,
            observation_path=obs_path,
            observation_sha256=obs_sha,
        )
        == 0
    )
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["observation"]["batch_binding"] == "MISMATCH"
    assert report["observation"]["batch_rows_internal_consistency"] == "MISMATCH"
    assert report["packages"][1]["batch_comparison_to_expected"] == "MISMATCH"
    assert report["packages"][1]["classification"] == "CONFLICT"
    assert report["counts"]["historical_content_matches"] == 0


def test_wrong_source_pin_prevents_absence_claim_at_same_destination(tmp_path: Path) -> None:
    expected_path = tmp_path / "expected.csv"
    row = row_values()
    expected_sha = write_expected(expected_path, [row])
    obj = observation(row)
    obj["objects"] = []
    obj["source"]["evidence_sha256"] = sha("different source evidence")
    obs_path = tmp_path / "observation.json"
    obs_sha = write_observation(obs_path, obj, expected_sha)
    output = tmp_path / "report.json"

    assert (
        invoke(
            expected_path,
            expected_sha,
            output,
            observation_path=obs_path,
            observation_sha256=obs_sha,
        )
        == 0
    )
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["observation"]["destination_binding"] == "MATCHED_TO_EXPECTED"
    assert report["observation"]["source_evidence_binding"] == "MISMATCH"
    assert report["packages"][0]["classification"] == "OBSERVATION_UNTRUSTED"
    assert report["counts"]["confirmed_absent"] == 0


def test_missing_source_digest_fails_closed_even_with_valid_destination(tmp_path: Path) -> None:
    expected_path = tmp_path / "expected.csv"
    row = row_values()
    expected_sha = write_expected(expected_path, [row])
    obj = observation(row)
    obj["source"]["evidence_sha256"] = None
    obs_path = tmp_path / "observation.json"
    obs_sha = write_observation(obs_path, obj, expected_sha)
    output = tmp_path / "report.json"

    assert (
        invoke(
            expected_path,
            expected_sha,
            output,
            observation_path=obs_path,
            observation_sha256=obs_sha,
        )
        == 0
    )
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["observation"]["source_binding"] == "UNKNOWN_OR_UNBOUND"
    assert report["observation"]["source_evidence_binding"] == "MISMATCH"
    assert report["observation"]["status"] == "UNTRUSTED"
    assert report["counts"]["historical_content_matches"] == 0


def test_malformed_source_digest_is_rejected(tmp_path: Path) -> None:
    expected_path = tmp_path / "expected.csv"
    row = row_values()
    expected_sha = write_expected(expected_path, [row])
    obj = observation(row)
    obj["source"]["evidence_sha256"] = "not-a-sha256"
    obs_path = tmp_path / "observation.json"
    obs_sha = write_observation(obs_path, obj, expected_sha)
    output = tmp_path / "report.json"

    assert (
        invoke(
            expected_path,
            expected_sha,
            output,
            observation_path=obs_path,
            observation_sha256=obs_sha,
        )
        == 2
    )
    assert not output.exists()


def test_missing_new_independent_pins_is_accepted_as_untrusted(tmp_path: Path) -> None:
    expected_path = tmp_path / "expected.csv"
    row = row_values()
    expected_sha = write_expected(expected_path, [row])
    obs_path = tmp_path / "observation.json"
    obs_sha = write_observation(obs_path, observation(row), expected_sha)
    output = tmp_path / "report.json"

    assert (
        invoke(
            expected_path,
            expected_sha,
            output,
            observation_path=obs_path,
            observation_sha256=obs_sha,
            expected_batch_sha256=None,
            expected_source_evidence_sha256=None,
        )
        == 0
    )
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["observation"]["status"] == "UNTRUSTED"
    assert report["observation"]["batch_binding"] == "NOT_PROVIDED"
    assert report["observation"]["source_evidence_binding"] == "NOT_PROVIDED"
    assert report["packages"][0]["classification"] == "OBSERVATION_UNTRUSTED"
    assert report["counts"]["confirmed_absent"] == 0


def test_invalid_expected_source_pin_is_cli_error(tmp_path: Path) -> None:
    expected_path = tmp_path / "expected.csv"
    expected_sha = write_expected(expected_path, [row_values()])
    obs_path = tmp_path / "observation.json"
    obs_sha = write_observation(obs_path, observation(row_values()), expected_sha)
    output = tmp_path / "report.json"

    with pytest.raises(SystemExit) as exc_info:
        invoke(
            expected_path,
            expected_sha,
            output,
            observation_path=obs_path,
            observation_sha256=obs_sha,
            expected_source_evidence_sha256="not-a-sha256",
        )
    assert exc_info.value.code == 2
    assert not output.exists()


def test_changed_observation_after_digest_is_rejected(tmp_path: Path) -> None:
    expected_path = tmp_path / "expected.csv"
    row = row_values()
    expected_sha = write_expected(expected_path, [row])
    obs_path = tmp_path / "observation.json"
    obs_sha = write_observation(obs_path, observation(row), expected_sha)
    obj = json.loads(obs_path.read_text(encoding="utf-8"))
    obj["batch_sha256"] = sha("changed after digest")
    obs_path.write_text(json.dumps(obj, sort_keys=True), encoding="utf-8")
    output = tmp_path / "report.json"

    assert (
        invoke(
            expected_path,
            expected_sha,
            output,
            observation_path=obs_path,
            observation_sha256=obs_sha,
        )
        == 2
    )
    assert not output.exists()
