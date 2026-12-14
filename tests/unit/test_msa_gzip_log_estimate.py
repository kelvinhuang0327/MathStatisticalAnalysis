"""Synthetic-only tests for the historical gzip estimate CLI."""

from __future__ import annotations

import csv
import json
import subprocess
import sys
from pathlib import Path
from typing import Literal, cast

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "tools" / "msa_gzip_log_estimate.py"
CSV_FIELDS = (
    "ordinal",
    "path",
    "status",
    "exclusion_reasons",
    "logical_bytes",
    "private_bytes",
)
SOURCE_SHA = "a" * 64
GZIP_SHA = "b" * 64


type SummaryField = Literal[
    "ordinal",
    "path",
    "status",
    "exclusion_reasons",
    "logical_bytes",
    "private_bytes",
]
type SummaryRow = dict[SummaryField, str]


def _summary_row(
    ordinal: int,
    path: str,
    *,
    status: str = "READY",
    exclusion_reasons: str = "",
    logical_bytes: str = "512",
    private_bytes: str = "1000",
) -> SummaryRow:
    return cast(
        SummaryRow,
        {
            "ordinal": str(ordinal),
            "path": path,
            "status": status,
            "exclusion_reasons": exclusion_reasons,
            "logical_bytes": logical_bytes,
            "private_bytes": private_bytes,
        },
    )


def _log_row(
    path: str,
    *,
    result: str = "SUCCESS",
    original_size_bytes: int = 512,
    original_sha256: str = SOURCE_SHA,
    gz_size_bytes: int | None = 162,
    gz_sha256: str | None = GZIP_SHA,
) -> dict[str, object]:
    return {
        "path": path,
        "original_size_bytes": original_size_bytes,
        "original_sha256": original_sha256,
        "gz_size_bytes": gz_size_bytes,
        "gz_sha256": gz_sha256,
        "result": result,
        "timestamp": "2026-12-14T00:00:00Z",
    }


def _write_case(
    tmp_path: Path,
    rows: list[SummaryRow],
    log_lines: list[str],
) -> tuple[Path, Path]:
    summary_path = tmp_path / "summary.csv"
    log_path = tmp_path / "history.jsonl"
    with summary_path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    log_path.write_text("\n".join(log_lines) + "\n", encoding="utf-8")
    return summary_path, log_path


def _run_cli(summary_path: Path, log_path: Path, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-B",
            str(CLI),
            "--summary",
            str(summary_path),
            "--log",
            str(log_path),
        ],
        cwd=cwd,
        text=True,
        capture_output=True,
        check=False,
    )


def _decode_stdout(completed: subprocess.CompletedProcess[str]) -> dict[str, object]:
    assert completed.returncode == 0, completed.stderr
    decoded: object = json.loads(completed.stdout)
    assert isinstance(decoded, dict)
    return cast(dict[str, object], decoded)


def _section(document: dict[str, object], name: str) -> dict[str, object]:
    value = document[name]
    assert isinstance(value, dict)
    return cast(dict[str, object], value)


def test_repeated_failed_attempts_count_once_and_never_as_success(tmp_path: Path) -> None:
    fake_path = str(tmp_path / "not-created" / "private-archive.gz")
    assert not Path(fake_path).exists()
    failed_rows = [
        json.dumps(_log_row(fake_path, result="FAILED", gz_size_bytes=None, gz_sha256=None))
        for _ in range(3)
    ]
    summary_path, log_path = _write_case(
        tmp_path,
        [
            _summary_row(
                1,
                fake_path,
                status="HOLDOUT",
                exclusion_reasons='["retention_hold"]',
            )
        ],
        failed_rows,
    )

    completed = _run_cli(summary_path, log_path, tmp_path)
    document = _decode_stdout(completed)
    history = _section(document, "history")
    estimate = _section(document, "estimate")
    assert history["failed_rows"] == 3
    assert history["successful_rows"] == 0
    assert estimate["historical_measurement_paths"] == 1
    assert estimate["failed_only_history_paths"] == 1
    assert estimate["successful_history_paths"] == 0
    assert estimate["estimated_paths"] == 0
    assert _section(document, "exclusion_reason_counts") == {"retention_hold": 1}
    assert fake_path not in completed.stdout
    assert SOURCE_SHA not in completed.stdout


def test_success_reports_private_minus_historical_gzip_size(tmp_path: Path) -> None:
    fake_path = str(tmp_path / "source-never-opened.bin")
    summary_path, log_path = _write_case(
        tmp_path,
        [_summary_row(1, fake_path, logical_bytes="512", private_bytes="1000")],
        [json.dumps(_log_row(fake_path))],
    )

    document = _decode_stdout(_run_cli(summary_path, log_path, tmp_path))
    estimate = _section(document, "estimate")
    limits = _section(document, "limits")
    assert estimate["estimated_paths"] == 1
    assert estimate["private_bytes_for_estimated_paths"] == 1000
    assert estimate["historical_gzip_bytes_for_estimated_paths"] == 162
    assert estimate["estimated_net_bytes"] == 838
    assert limits["current_contents_verified"] is False
    assert limits["disk_space_reclaimed_verified"] is False
    assert fake_path not in json.dumps(document)


def test_conflicting_success_records_make_path_unknown(tmp_path: Path) -> None:
    fake_path = str(tmp_path / "conflicting-source.bin")
    summary_path, log_path = _write_case(
        tmp_path,
        [_summary_row(1, fake_path)],
        [
            json.dumps(_log_row(fake_path)),
            json.dumps(_log_row(fake_path, gz_size_bytes=163, gz_sha256="c" * 64)),
        ],
    )

    document = _decode_stdout(_run_cli(summary_path, log_path, tmp_path))
    estimate = _section(document, "estimate")
    assert estimate["estimated_paths"] == 0
    assert estimate["unknown_paths"] == 1
    assert _section(estimate, "unknown_reason_counts")["conflicting_history_records"] == 1


def test_zero_private_bytes_keeps_negative_delta_and_unknown_is_separate(
    tmp_path: Path,
) -> None:
    zero_path = str(tmp_path / "zero-private.bin")
    unknown_path = str(tmp_path / "unknown-private.bin")
    summary_path, log_path = _write_case(
        tmp_path,
        [
            _summary_row(1, zero_path, private_bytes="0"),
            _summary_row(2, unknown_path, private_bytes="UNKNOWN"),
        ],
        [json.dumps(_log_row(zero_path)), json.dumps(_log_row(unknown_path))],
    )

    document = _decode_stdout(_run_cli(summary_path, log_path, tmp_path))
    estimate = _section(document, "estimate")
    assert estimate["estimated_paths"] == 1
    assert estimate["unknown_paths"] == 1
    assert estimate["private_bytes_for_estimated_paths"] == 0
    assert estimate["historical_gzip_bytes_for_estimated_paths"] == 162
    assert estimate["estimated_net_bytes"] == -162
    assert _section(estimate, "unknown_reason_counts")["unknown_private_bytes"] == 1


def test_truncated_jsonl_invalidates_estimates_without_emitting_paths(tmp_path: Path) -> None:
    fake_path = str(tmp_path / "source.bin")
    summary_path, log_path = _write_case(
        tmp_path,
        [_summary_row(1, fake_path)],
        [json.dumps(_log_row(fake_path)), '{"path":"/truncated'],
    )

    completed = _run_cli(summary_path, log_path, tmp_path)
    document = _decode_stdout(completed)
    history = _section(document, "history")
    estimate = _section(document, "estimate")
    assert history["malformed_rows"] == 1
    assert estimate["estimated_paths"] == 0
    assert _section(estimate, "unknown_reason_counts")["incomplete_jsonl_log"] == 1
    assert fake_path not in completed.stdout


def test_duplicate_csv_path_is_not_double_counted(tmp_path: Path) -> None:
    fake_path = str(tmp_path / "duplicate-source.bin")
    summary_path, log_path = _write_case(
        tmp_path,
        [_summary_row(1, fake_path), _summary_row(2, fake_path)],
        [json.dumps(_log_row(fake_path))],
    )

    document = _decode_stdout(_run_cli(summary_path, log_path, tmp_path))
    csv_summary = _section(document, "csv")
    estimate = _section(document, "estimate")
    assert csv_summary["rows"] == 2
    assert csv_summary["unique_paths"] == 1
    assert csv_summary["duplicate_rows_not_double_counted"] == 1
    assert estimate["estimated_paths"] == 1
    assert estimate["estimated_net_bytes"] == 838


def test_missing_history_invalid_hash_and_size_mismatch_are_unknown(
    tmp_path: Path,
) -> None:
    missing_path = str(tmp_path / "missing-history.bin")
    invalid_hash_path = str(tmp_path / "invalid-hash.bin")
    mismatch_path = str(tmp_path / "size-mismatch.bin")
    summary_path, log_path = _write_case(
        tmp_path,
        [
            _summary_row(1, missing_path),
            _summary_row(2, invalid_hash_path),
            _summary_row(3, mismatch_path, logical_bytes="513"),
        ],
        [
            json.dumps(_log_row(invalid_hash_path, original_sha256="bad")),
            json.dumps(_log_row(mismatch_path, original_size_bytes=512)),
        ],
    )

    document = _decode_stdout(_run_cli(summary_path, log_path, tmp_path))
    estimate = _section(document, "estimate")
    reasons = _section(estimate, "unknown_reason_counts")
    assert estimate["estimated_paths"] == 0
    assert estimate["unknown_paths"] == 3
    assert reasons["missing_history_record"] == 1
    assert reasons["invalid_history_record"] == 1
    assert reasons["original_size_mismatch"] == 1


def test_conflicting_duplicate_csv_metadata_is_unknown(tmp_path: Path) -> None:
    fake_path = str(tmp_path / "summary-conflict.bin")
    summary_path, log_path = _write_case(
        tmp_path,
        [
            _summary_row(1, fake_path, private_bytes="1000"),
            _summary_row(2, fake_path, private_bytes="900"),
        ],
        [json.dumps(_log_row(fake_path))],
    )

    document = _decode_stdout(_run_cli(summary_path, log_path, tmp_path))
    estimate = _section(document, "estimate")
    assert estimate["estimated_paths"] == 0
    assert _section(estimate, "unknown_reason_counts")["conflicting_summary_rows"] == 1
