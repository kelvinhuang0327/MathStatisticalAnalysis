from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import cast

import pytest
from tools import msa_reclaim_result as report

START = "2026-12-14T00:00:00+00:00"
UNTIL = "2026-12-15T00:00:00+00:00"


def _record(
    target: str,
    timestamp: str,
    result: str,
    *,
    action: str = "trash_file",
    size: int | None = 100,
    private: int | None = 40,
) -> dict[str, object]:
    return {
        "timestamp": timestamp,
        "target": target,
        "result": result,
        "action": action,
        "size_bytes": size,
        "private_size_bytes": private,
        "reason": "synthetic reason must not appear in output",
    }


def _write_jsonl(path: Path, records: Sequence[dict[str, object] | str]) -> None:
    lines = [item if isinstance(item, str) else json.dumps(item) for item in records]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _run(
    targets: list[Path],
    log: Path,
    capsys: pytest.CaptureFixture[str],
    *,
    start: str = START,
    until: str = UNTIL,
    compression_log: Path | None = None,
) -> tuple[int, dict[str, object], str]:
    argv: list[str] = []
    for target_path in targets:
        argv.extend(["--targets", str(target_path)])
    argv.extend(["--log", str(log), "--from", start, "--until", until, "--json"])
    if compression_log is not None:
        argv.extend(["--compression-log", str(compression_log)])
    code = report.main(argv)
    captured = capsys.readouterr()
    return code, cast(dict[str, object], json.loads(captured.out)), captured.out


def _compression_record(
    target: str,
    status: str,
    *,
    timestamp: str = "2026-12-14T08:00:00+00:00",
    before_sha256: str | None = "a" * 64,
    after_sha256: str | None = "a" * 64,
    private: int | None = 40,
) -> dict[str, object]:
    return {
        "event": "execution_summary",
        "time_utc": timestamp,
        "results": [
            {
                "path": target,
                "status": status,
                "before_sha256": before_sha256,
                "after_sha256": after_sha256,
                "before_private_bytes": private,
                "reason": "synthetic reason must not appear in output",
            }
        ],
    }


def _write_compression_log(path: Path, records: Sequence[dict[str, object] | str]) -> None:
    path.write_text(
        "".join(
            f"{json.dumps(item)}\n" if not isinstance(item, str) else f"{item}\n"
            for item in records
        ),
        encoding="utf-8",
    )


def _target_row(payload: dict[str, object], index: int = 0) -> dict[str, object]:
    rows = payload["targets"]
    assert isinstance(rows, list)
    typed_rows = cast(list[object], rows)
    row = typed_rows[index]
    assert isinstance(row, dict)
    return cast(dict[str, object], row)


def _disposition_counts(payload: dict[str, object]) -> dict[str, int]:
    counts = payload["disposition_counts"]
    assert isinstance(counts, dict)
    typed_counts = cast(dict[str, object], counts)
    assert all(
        isinstance(value, int) and not isinstance(value, bool) for value in typed_counts.values()
    )
    return cast(dict[str, int], typed_counts)


def test_duplicate_targets_across_batches_count_once_and_keep_memberships(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first = tmp_path / "first-targets.txt"
    second = tmp_path / "second-targets.txt"
    log = tmp_path / "actions.jsonl"
    first.write_text("/synthetic/shared\n/synthetic/one\n", encoding="utf-8")
    second.write_text("/synthetic/shared\n/synthetic/two\n", encoding="utf-8")
    _write_jsonl(
        log,
        [_record("/synthetic/shared", "2026-12-14T08:00:00+00:00", "MOVED_TO_TRASH")],
    )

    code, payload, _ = _run([first, second], log, capsys)

    assert code == 1
    assert payload["batch_count"] == 2
    assert payload["input_target_rows"] == 4
    assert payload["unique_target_count"] == 3
    assert payload["duplicate_target_rows"] == 1
    assert payload["observed_action_count"] == 1
    assert payload["disposition_counts"] == {
        "NOT_OBSERVED": 2,
        "MOVED_TO_TRASH": 1,
    }
    assert _target_row(payload)["batch_memberships"] == [1, 2]


def test_success_then_later_preview_preserves_history_and_marks_recreation_ambiguous(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    targets = tmp_path / "targets.txt"
    log = tmp_path / "actions.jsonl"
    path = "/sensitive/path-do-not-print"
    targets.write_text(f"{path}\n{path}\n", encoding="utf-8")
    _write_jsonl(
        log,
        [
            _record(path, "2026-12-14T08:00:00+00:00", "PREVIEW_ONLY"),
            _record(path, "2026-12-14T09:00:00+00:00", "MOVED_TO_TRASH"),
            _record(path, "2026-12-14T10:00:00+00:00", "PREVIEW_ONLY"),
        ],
    )

    code, payload, output = _run([targets], log, capsys)

    assert code == 1
    assert payload["unique_target_count"] == 1
    assert payload["duplicate_target_rows"] == 1
    assert payload["observed_action_count"] == 3
    assert payload["disposition_counts"] == {"AMBIGUOUS_AFTER_OR_MULTIPLE_SUCCESS": 1}
    assert payload["physical_reclaimed_bytes"] is None
    assert payload["physical_reclaimed_status"] == "UNKNOWN"
    assert path not in output
    assert "synthetic reason" not in output
    row = _target_row(payload)
    assert row["historical_success_count"] == 1
    assert row["result_counts"] == {"MOVED_TO_TRASH": 1, "PREVIEW_ONLY": 2}
    assert row["last_preview_result"] == "PREVIEW_ONLY"


def test_failure_then_single_success_keeps_all_events_without_double_counting(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    targets = tmp_path / "targets.txt"
    log = tmp_path / "actions.jsonl"
    targets.write_text("/synthetic/item\n", encoding="utf-8")
    _write_jsonl(
        log,
        [
            _record("/synthetic/item", "2026-12-14T08:00:00+00:00", "EXECUTION_FAILED"),
            _record(
                "/synthetic/item",
                "2026-12-14T09:00:00+00:00",
                "WORKTREE_REMOVED",
                action="worktree_remove",
            ),
        ],
    )

    code, payload, _ = _run([targets], log, capsys)

    assert code == 0
    assert payload["observed_action_count"] == 2
    assert payload["disposition_counts"] == {"WORKTREE_REMOVED": 1}
    assert _target_row(payload)["result_counts"] == {
        "EXECUTION_FAILED": 1,
        "WORKTREE_REMOVED": 1,
    }


def test_multiple_successes_for_same_exact_target_are_ambiguous(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    targets = tmp_path / "targets.txt"
    log = tmp_path / "actions.jsonl"
    targets.write_text("/synthetic/rebuilt\n", encoding="utf-8")
    _write_jsonl(
        log,
        [
            _record("/synthetic/rebuilt", "2026-12-14T08:00:00+00:00", "MOVED_TO_TRASH"),
            _record("/synthetic/rebuilt", "2026-12-14T12:00:00+00:00", "MOVED_TO_TRASH"),
        ],
    )

    code, payload, _ = _run([targets], log, capsys)

    assert code == 1
    assert _target_row(payload)["historical_success_count"] == 2
    assert _target_row(payload)["ambiguous"] is True
    assert payload["disposition_counts"] == {"AMBIGUOUS_AFTER_OR_MULTIPLE_SUCCESS": 1}


def test_timezone_half_open_window_and_unsorted_log(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    targets = tmp_path / "targets.txt"
    log = tmp_path / "actions.jsonl"
    targets.write_text("/synthetic/boundary\n", encoding="utf-8")
    _write_jsonl(
        log,
        [
            _record("/synthetic/boundary", "2026-12-15T02:00:00+02:00", "EXECUTION_FAILED"),
            _record("/synthetic/boundary", "2026-12-14T10:00:00+02:00", "PREVIEW_ONLY"),
            _record("/synthetic/boundary", "2026-12-14T00:00:00+00:00", "BLOCKED"),
        ],
    )

    code, payload, _ = _run([targets], log, capsys)

    assert code == 0
    assert payload["observed_action_count"] == 2
    assert _target_row(payload)["result_counts"] == {"BLOCKED": 1, "PREVIEW_ONLY": 1}
    assert _target_row(payload)["last_event_result"] == "PREVIEW_ONLY"


def test_bad_rows_unknown_events_and_duplicate_log_rows_are_incomplete(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    targets = tmp_path / "targets.txt"
    log = tmp_path / "actions.jsonl"
    targets.write_text("/synthetic/a\n/synthetic/b\n", encoding="utf-8")
    valid = _record("/synthetic/a", "2026-12-14T08:00:00+00:00", "PREVIEW_ONLY", private=None)
    unknown = _record("/synthetic/b", "2026-12-14T08:00:00+00:00", "NEW_RESULT")
    _write_jsonl(log, [valid, valid, unknown, "{broken"])

    code, payload, _ = _run([targets], log, capsys)

    assert code == 2
    assert payload["status"] == "INCOMPLETE"
    assert payload["invalid_log_rows"] == 2
    assert payload["duplicate_log_rows"] == 1
    assert payload["observed_action_count"] == 1
    assert payload["logical_size_known_target_count"] == 1
    assert payload["logical_size_bytes_known_sum"] == 100
    assert payload["private_size_known_target_count"] == 0
    assert payload["physical_reclaimed_status"] == "UNKNOWN"


@pytest.mark.parametrize(
    ("count", "result", "preview", "blocked"),
    [
        (25, "MOVED_TO_TRASH", 0, 0),
        (9, "MOVED_TO_TRASH", 0, 0),
        (29, "PREVIEW_ONLY", 29, 0),
    ],
)
def test_four_canonical_batch_shapes_preserve_unique_denominators(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    count: int,
    result: str,
    preview: int,
    blocked: int,
) -> None:
    targets = tmp_path / f"targets-{count}-{result}.txt"
    log = tmp_path / f"log-{count}-{result}.jsonl"
    names = [f"/synthetic/{count}-{index}" for index in range(count + blocked)]
    targets.write_text("".join(f"{name}\n" for name in names), encoding="utf-8")
    rows: list[dict[str, object]] = []
    for index, name in enumerate(names):
        event_result = "BLOCKED" if index >= count else result
        rows.append(_record(name, "2026-12-14T08:00:00+00:00", event_result))
    if preview:
        rows = [_record(name, "2026-12-14T08:00:00+00:00", "PREVIEW_ONLY") for name in names]
    _write_jsonl(log, rows)

    code, payload, _ = _run([targets], log, capsys)

    assert code == 0
    assert payload["unique_target_count"] == count + blocked
    assert payload["observed_action_count"] == count + blocked
    assert sum(_disposition_counts(payload).values()) == count + blocked
    assert payload["physical_reclaimed_status"] == "UNKNOWN"


def test_preview_and_blocked_window_has_exact_10_plus_1_counts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    targets = tmp_path / "targets.txt"
    log = tmp_path / "actions.jsonl"
    names = [f"/synthetic/window/{index}" for index in range(11)]
    targets.write_text("".join(f"{name}\n" for name in names), encoding="utf-8")
    _write_jsonl(
        log,
        [
            _record(name, "2026-12-14T08:00:00+00:00", "PREVIEW_ONLY" if i < 10 else "BLOCKED")
            for i, name in enumerate(names)
        ],
    )

    code, payload, _ = _run([targets], log, capsys)

    assert code == 0
    assert payload["unique_target_count"] == 11
    assert payload["disposition_counts"] == {"BLOCKED": 1, "PREVIEW_ONLY": 10}
    assert payload["logical_size_known_target_count"] == 11
    assert payload["private_size_known_target_count"] == 11


def test_conflicting_measurements_at_same_timestamp_mark_incomplete(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    targets = tmp_path / "targets.txt"
    log = tmp_path / "actions.jsonl"
    targets.write_text("/synthetic/conflict\n", encoding="utf-8")
    _write_jsonl(
        log,
        [
            _record("/synthetic/conflict", "2026-12-14T08:00:00+00:00", "PREVIEW_ONLY", size=100),
            _record("/synthetic/conflict", "2026-12-14T08:00:00+00:00", "BLOCKED", size=200),
        ],
    )

    code, payload, _ = _run([targets], log, capsys)

    assert code == 1
    assert payload["status"] == "INCOMPLETE"
    assert _target_row(payload)["ambiguous"] is True


def test_empty_target_list_is_not_reported_complete(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    targets = tmp_path / "targets.txt"
    log = tmp_path / "actions.jsonl"
    targets.write_text("\n", encoding="utf-8")
    log.write_text("", encoding="utf-8")

    code, payload, _ = _run([targets], log, capsys)

    assert code == 1
    assert payload["status"] == "INCOMPLETE"
    assert payload["unique_target_count"] == 0


def test_compression_history_keeps_success_after_later_skips_and_deduplicates_paths(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    compressed_targets = [f"/synthetic/compressed/{index}" for index in range(491)]
    trash_targets = [compressed_targets[0], compressed_targets[1]] + [
        f"/synthetic/trash/{index}" for index in range(5)
    ]
    compressed_list = tmp_path / "compressed-targets.txt"
    trash_list = tmp_path / "trash-targets.txt"
    compression_log = tmp_path / "compression.jsonl"
    trash_log = tmp_path / "trash.jsonl"
    compressed_list.write_text("".join(f"{target}\n" for target in compressed_targets))
    trash_list.write_text("".join(f"{target}\n" for target in trash_targets))

    compression_rows: list[dict[str, object]] = []
    for index, target in enumerate(compressed_targets):
        compression_rows.append(
            _compression_record(target, "COMPRESSED" if index < 482 else "SKIP")
        )
    compression_rows.extend(
        _compression_record(
            target,
            "SKIP",
            timestamp="2026-12-14T09:00:00+00:00",
        )
        for target in compressed_targets[:87]
    )
    _write_compression_log(compression_log, compression_rows)
    _write_jsonl(
        trash_log,
        [
            _record(target, "2026-12-14T10:00:00+00:00", "MOVED_TO_TRASH")
            for target in trash_targets
        ],
    )

    code, payload, output = _run(
        [compressed_list, trash_list],
        trash_log,
        capsys,
        compression_log=compression_log,
    )

    assert code == 0
    assert payload["unique_target_count"] == 496
    assert payload["duplicate_target_rows"] == 2
    assert payload["compression_status_counts"] == {"COMPRESSED": 482, "SKIP": 96}
    assert payload["compression_verified_success_target_count"] == 482
    assert payload["compression_success_targets_with_later_skip_count"] == 87
    assert payload["compression_success_private_size_bytes_known_sum"] == 482 * 40
    assert payload["cross_phase_path_overlap_count"] == 2
    assert payload["cross_phase_immutable_identity_linked_count"] == 0
    assert payload["cross_phase_identity_unknown_count"] == 2
    assert payload["cross_phase_reconciliation_status"] == (
        "UNKNOWN_PATH_MATCH_WITHOUT_IMMUTABLE_IDENTITY"
    )
    assert payload["physical_reclaimed_bytes"] is None
    assert payload["estimated_compression_private_bytes_is_reclaimed"] is False
    assert "/synthetic/" not in output
    assert "synthetic reason" not in output


@pytest.mark.parametrize("compression_input", ["missing", "invalid", "duplicate"])
def test_cross_phase_reconciliation_is_incomplete_when_compression_input_is_not_clean(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    compression_input: str,
) -> None:
    targets = tmp_path / "targets.txt"
    trash_log = tmp_path / "trash.jsonl"
    compression_log = tmp_path / "compression.jsonl"
    target = "/synthetic/incomplete-compression"
    targets.write_text(f"{target}\n", encoding="utf-8")
    _write_jsonl(
        trash_log,
        [_record(target, "2026-12-14T10:00:00+00:00", "MOVED_TO_TRASH")],
    )

    if compression_input == "invalid":
        _write_compression_log(compression_log, ["not-json"])
    elif compression_input == "duplicate":
        record = _compression_record(target, "COMPRESSED")
        _write_compression_log(compression_log, [record, record])

    code, payload, _ = _run(
        [targets],
        trash_log,
        capsys,
        compression_log=compression_log,
    )

    assert code in {1, 2}
    assert payload["status"] == "INCOMPLETE"
    assert payload["cross_phase_reconciliation_status"] == "INCOMPLETE_INPUT"
    assert payload["physical_reclaimed_bytes"] is None
    if compression_input == "missing":
        assert payload["compression_input_errors"] == ["compression log: FileNotFoundError"]


def test_compression_duplicate_and_mismatched_hash_are_not_credited(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    targets = tmp_path / "targets.txt"
    compression_log = tmp_path / "compression.jsonl"
    trash_log = tmp_path / "trash.jsonl"
    target = "/synthetic/mismatched"
    targets.write_text(f"{target}\n")
    record = _compression_record(target, "COMPRESSED", after_sha256="b" * 64)
    _write_compression_log(compression_log, [record, record])
    trash_log.write_text("", encoding="utf-8")

    code, payload, _ = _run([targets], trash_log, capsys, compression_log=compression_log)

    assert code == 2
    assert payload["compression_duplicate_rows"] == 1
    assert payload["compression_status_counts"] == {"COMPRESSED": 1}
    assert payload["compression_verified_success_target_count"] == 0
    assert payload["compression_success_private_size_bytes_known_sum"] == 0
    assert payload["physical_reclaimed_status"] == "UNKNOWN"


def test_distinct_compression_hashes_for_same_path_are_not_linked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    targets = tmp_path / "targets.txt"
    compression_log = tmp_path / "compression.jsonl"
    trash_log = tmp_path / "trash.jsonl"
    target = "/synthetic/replaced"
    targets.write_text(f"{target}\n")
    _write_compression_log(
        compression_log,
        [
            _compression_record(
                target,
                "COMPRESSED",
                before_sha256="a" * 64,
                after_sha256="a" * 64,
            ),
            _compression_record(
                target,
                "COMPRESSED",
                timestamp="2026-12-14T09:00:00+00:00",
                before_sha256="b" * 64,
                after_sha256="b" * 64,
            ),
        ],
    )
    trash_log.write_text("", encoding="utf-8")

    code, payload, _ = _run([targets], trash_log, capsys, compression_log=compression_log)

    assert code == 1
    assert payload["compression_verified_success_target_count"] == 1
    assert payload["compression_immutable_identity_conflict_target_count"] == 1
    assert payload["compression_success_private_size_bytes_known_sum"] == 40
    assert payload["cross_phase_reconciliation_status"] == "UNKNOWN_MULTIPLE_COMPRESSION_IDENTITIES"
    assert payload["physical_reclaimed_status"] == "UNKNOWN"


@pytest.mark.parametrize(
    ("before_sha256", "after_sha256"),
    [
        ("a" * 64, "b" * 64),
        (None, "a" * 64),
        ("a" * 64, None),
        (None, None),
    ],
)
def test_compression_success_without_matching_digest_cannot_reconcile_complete(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    before_sha256: str | None,
    after_sha256: str | None,
) -> None:
    targets = tmp_path / "targets.txt"
    compression_log = tmp_path / "compression.jsonl"
    trash_log = tmp_path / "trash.jsonl"
    target = "/synthetic/hash-mismatch"
    targets.write_text(f"{target}\n")
    _write_compression_log(
        compression_log,
        [
            _compression_record(
                target,
                "COMPRESSED",
                before_sha256=before_sha256,
                after_sha256=after_sha256,
            )
        ],
    )
    _write_jsonl(
        trash_log,
        [_record(target, "2026-12-14T10:00:00+00:00", "MOVED_TO_TRASH")],
    )

    code, payload, _ = _run([targets], trash_log, capsys, compression_log=compression_log)

    assert code == 1
    assert payload["status"] == "INCOMPLETE"
    assert payload["unverified_compression_success_event_count"] == 1
    assert payload["compression_verified_success_target_count"] == 0
    assert payload["cross_phase_reconciliation_status"] == "UNKNOWN_UNVERIFIED_COMPRESSION_SUCCESS"
    assert payload["logical_size_bytes_known_sum"] == 100
    assert payload["physical_reclaimed_bytes"] is None
    assert payload["physical_reclaimed_status"] == "UNKNOWN"


def test_deletion_only_cli_keeps_legacy_summary_shape(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    targets = tmp_path / "targets.txt"
    log = tmp_path / "trash.jsonl"
    targets.write_text("/synthetic/legacy\n", encoding="utf-8")
    _write_jsonl(
        log,
        [_record("/synthetic/legacy", "2026-12-14T08:00:00+00:00", "MOVED_TO_TRASH")],
    )

    code, payload, _ = _run([targets], log, capsys)

    assert code == 0
    assert payload["disposition_counts"] == {"MOVED_TO_TRASH": 1}
    assert payload["cross_phase_reconciliation_status"] == "NOT_RUN"


def test_successes_followed_by_missing_target_events_keep_history_but_no_release_credit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    targets = tmp_path / "targets.txt"
    log = tmp_path / "actions.jsonl"
    names = [f"/synthetic/window/{index}" for index in range(10)]
    targets.write_text("".join(f"{name}\n" for name in names), encoding="utf-8")
    records: list[dict[str, object]] = []
    for index, name in enumerate(names):
        records.extend(
            [
                _record(name, "2026-12-14T08:00:00+00:00", "PREVIEW_ONLY"),
                _record(name, "2026-12-14T09:00:00+00:00", "PREVIEW_ONLY"),
                _record(name, "2026-12-14T10:00:00+00:00", "MOVED_TO_TRASH"),
            ]
        )
        for offset in range(1, 2 if index < 7 else 3):
            records.append(
                _record(
                    name,
                    f"2026-12-14T{10 + offset:02d}:00:00+00:00",
                    "BLOCKED",
                    action="none",
                    size=None,
                    private=None,
                )
            )
    _write_jsonl(log, records)

    code, payload, _ = _run([targets], log, capsys)

    assert len(records) == 43
    assert code == 1
    assert payload["status"] == "INCOMPLETE"
    assert payload["observed_action_count"] == 43
    assert payload["unique_target_count"] == 10
    assert payload["historical_success_event_count"] == 10
    assert payload["historical_success_target_count"] == 10
    assert payload["success_follow_up_event_count"] == 13
    assert payload["success_follow_up_target_count"] == 10
    assert payload["unambiguous_success_target_count"] == 0
    assert payload["unambiguous_success_disposition_counts"] == {}
    assert payload["successful_logical_size_bytes_known_sum"] == 0
    assert payload["successful_logical_size_unknown_target_count"] == 0
    assert payload["logical_size_known_target_count"] == 10
    assert payload["logical_size_unknown_target_count"] == 0
    assert payload["physical_reclaimed_bytes"] is None
    assert payload["physical_reclaimed_status"] == "UNKNOWN"
    assert _disposition_counts(payload) == {"AMBIGUOUS_AFTER_OR_MULTIPLE_SUCCESS": 10}

    # The same recorded targets in a success-only window are independently reportable.
    code, success_window, _ = _run([targets], log, capsys, until="2026-12-14T11:00:00+00:00")
    assert code == 0
    assert success_window["historical_success_event_count"] == 10
    assert success_window["success_follow_up_event_count"] == 0
    assert success_window["unambiguous_success_target_count"] == 10
    assert success_window["unambiguous_success_disposition_counts"] == {"MOVED_TO_TRASH": 10}
    assert success_window["successful_logical_size_bytes_known_sum"] == 1000
    assert success_window["successful_logical_size_known_target_count"] == 10
    assert success_window["successful_private_size_bytes_known_sum"] == 400
    assert success_window["successful_private_size_known_target_count"] == 10
    assert success_window["successful_logical_size_unknown_target_count"] == 0
    assert success_window["successful_private_size_unknown_target_count"] == 0


@pytest.mark.parametrize("field", ["size_bytes", "private_size_bytes"])
@pytest.mark.parametrize("value", [True, -1, 1.5, "100"])
def test_non_null_invalid_size_values_make_log_incomplete(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    field: str,
    value: object,
) -> None:
    targets = tmp_path / "targets.txt"
    log = tmp_path / "actions.jsonl"
    targets.write_text("/synthetic/invalid-size\n", encoding="utf-8")
    row = _record("/synthetic/invalid-size", "2026-12-14T08:00:00+00:00", "BLOCKED")
    row[field] = value
    _write_jsonl(log, [row])

    code, payload, _ = _run([targets], log, capsys)

    assert code == 2
    assert payload["invalid_log_rows"] == 1
    assert payload["status"] == "INCOMPLETE"
    assert payload["unambiguous_success_target_count"] == 0


@pytest.mark.parametrize("field", ["size_bytes", "private_size_bytes"])
def test_explicit_null_size_is_preserved_as_unknown(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    field: str,
) -> None:
    targets = tmp_path / "targets.txt"
    log = tmp_path / "actions.jsonl"
    targets.write_text("/synthetic/unknown-size\n", encoding="utf-8")
    row = _record("/synthetic/unknown-size", "2026-12-14T08:00:00+00:00", "BLOCKED")
    row[field] = None
    _write_jsonl(log, [row])

    code, payload, _ = _run([targets], log, capsys)

    assert code == 0
    expected_count_key = (
        "logical_size_unknown_target_count"
        if field == "size_bytes"
        else "private_size_unknown_target_count"
    )
    assert payload[expected_count_key] == 1


def test_duplicate_json_keys_are_rejected_instead_of_using_last_value(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    targets = tmp_path / "targets.txt"
    log = tmp_path / "actions.jsonl"
    targets.write_text("/synthetic/duplicate-key\n", encoding="utf-8")
    log.write_text(
        '{"timestamp":"2026-12-14T08:00:00+00:00",'
        '"target":"/synthetic/duplicate-key","action":"none",'
        '"result":"BLOCKED","size_bytes":null,"size_bytes":100}\n',
        encoding="utf-8",
    )

    code, payload, output = _run([targets], log, capsys)

    assert code == 2
    assert payload["invalid_log_rows"] == 1
    assert payload["observed_action_count"] == 0
    assert "/synthetic/duplicate-key" not in output


def test_success_result_with_incompatible_action_is_ambiguous_and_uncredited(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    targets = tmp_path / "targets.txt"
    log = tmp_path / "actions.jsonl"
    targets.write_text("/synthetic/action-mismatch\n", encoding="utf-8")
    _write_jsonl(
        log,
        [
            _record(
                "/synthetic/action-mismatch",
                "2026-12-14T08:00:00+00:00",
                "MOVED_TO_TRASH",
                action="worktree_remove",
            )
        ],
    )

    code, payload, _ = _run([targets], log, capsys)

    assert code == 1
    assert _target_row(payload)["ambiguous"] is True
    assert payload["unambiguous_success_target_count"] == 0
    assert payload["successful_logical_size_known_target_count"] == 0


def test_text_output_reports_the_same_known_and_unknown_size_counts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    targets = tmp_path / "targets.txt"
    log = tmp_path / "actions.jsonl"
    targets.write_text("/synthetic/unknown-success-size\n", encoding="utf-8")
    _write_jsonl(
        log,
        [
            _record(
                "/synthetic/unknown-success-size",
                "2026-12-14T08:00:00+00:00",
                "MOVED_TO_TRASH",
                size=None,
                private=None,
            )
        ],
    )
    argv = [
        "--targets",
        str(targets),
        "--log",
        str(log),
        "--from",
        START,
        "--until",
        UNTIL,
    ]

    code = report.main(argv)
    text = capsys.readouterr().out

    assert code == 0
    assert "邏輯量未知目標: 1" in text
    assert "APFS 私有量未知目標: 1" in text
    assert "成功動作邏輯量未知目標: 1" in text
    assert "成功動作 APFS 私有量未知目標: 1" in text
    assert "實際回收: UNKNOWN" in text
