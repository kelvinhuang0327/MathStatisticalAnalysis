from __future__ import annotations

import json
from datetime import date, datetime, tzinfo
from pathlib import Path
from typing import Any

import pytest
from tools.msa_claim_status import status_for_code, status_for_codes


def _guard_root(root: Path, day: date, code: str) -> Path:
    return root / f"run-guard-{day:%Y%m%d}" / code


def _write_owner(root: Path, day: date, code: str, **extra: object) -> Path:
    directory = _guard_root(root, day, code)
    directory.mkdir(parents=True)
    owner = {
        "code": code,
        "branch": f"codex/{code}",
        "goal": "test-goal",
        "created_at": f"{day.isoformat()}T08:00:00+08:00",
        **extra,
    }
    path = directory / "owner.json"
    path.write_text(json.dumps(owner) + "\n", encoding="utf-8")
    return path


def _append_attempt(root: Path, day: date, **event: object) -> Path:
    path = root / "msa-guard-attempts" / f"{day:%Y%m%d}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(event) + "\n")
    return path


def test_claimed_without_done_is_not_reported_finished(tmp_path: Path) -> None:
    today = date(2026, 12, 25)
    owner = _write_owner(tmp_path, today, "l4ld1")
    _append_attempt(
        tmp_path,
        today,
        code="l4ld1",
        mode="claim",
        exit=0,
        reason="CLAIMED",
        matched_path=str(owner.parent),
        ts="2026-12-25T08:01:00+08:00",
    )

    result = status_for_code(tmp_path, "l4ld1", as_of=today)

    assert result["status"] == "CLAIMED_NO_DONE"
    assert result["matching_claim_attempts"] == 1
    assert result["done_markers"] == []


def test_done_marker_is_finished(tmp_path: Path) -> None:
    today = date(2026, 12, 25)
    owner = _write_owner(tmp_path, today, "l4ld1")
    (owner.parent / "DONE").write_text("{}\n", encoding="utf-8")

    result = status_for_code(tmp_path, "l4ld1", as_of=today)

    assert result["status"] == "FINISHED"
    assert result["done_markers"] == [str(owner.parent / "DONE")]


def test_already_done_attempt_without_marker_is_not_finished(tmp_path: Path) -> None:
    today = date(2026, 12, 25)
    _write_owner(tmp_path, date(2026, 12, 24), "l4ld1")
    _append_attempt(
        tmp_path,
        today,
        code="l4ld1",
        mode="finish",
        exit=0,
        reason="ALREADY_DONE",
        matched_path=str(_guard_root(tmp_path, date(2026, 12, 24), "l4ld1")),
        ts="2026-12-25T10:53:29+08:00",
    )

    result = status_for_code(tmp_path, "l4ld1", as_of=today)

    assert result["status"] == "FINISH_REPORTED_ALREADY_DONE_NO_MARKER"
    assert result["already_done_attempts"] == 1
    assert result["matching_already_done_attempts"] == 1
    assert result["unmatched_already_done_attempts"] == 0
    assert result["done_markers"] == []


def test_already_done_attempt_for_other_owner_does_not_attach(tmp_path: Path) -> None:
    today = date(2026, 12, 25)
    owner = _write_owner(tmp_path, today, "l4ld1")
    _append_attempt(
        tmp_path,
        today,
        code="l4ld1",
        mode="finish",
        exit=0,
        reason="ALREADY_DONE",
        matched_path=str(owner.parent.parent / "prior-l4ld1"),
        ts="2026-12-25T10:53:29+08:00",
    )

    result = status_for_code(tmp_path, "l4ld1", as_of=today)

    assert result["status"] == "CLAIMED_NO_DONE"
    assert result["already_done_attempts"] == 1
    assert result["matching_already_done_attempts"] == 0
    assert result["unmatched_already_done_attempts"] == 1


def test_released_marker_is_released_not_finished(tmp_path: Path) -> None:
    today = date(2026, 12, 25)
    owner = _write_owner(tmp_path, today, "l4ld1")
    (owner.parent / "RELEASED").write_text("{}\n", encoding="utf-8")

    result = status_for_code(tmp_path, "l4ld1", as_of=today)

    assert result["status"] == "RELEASED"


def test_preview_ok_is_distinct_from_blocked_claim(tmp_path: Path) -> None:
    today = date(2026, 12, 25)
    _append_attempt(
        tmp_path,
        today,
        code="l4gr1",
        mode="check",
        exit=0,
        reason="PREVIEW_OK",
        matched_path=str(tmp_path / f"run-guard-{today:%Y%m%d}"),
        ts="2026-12-25T08:00:00+08:00",
    )

    result = status_for_code(tmp_path, "l4gr1", as_of=today)

    assert result["status"] == "PREVIEW_OK_NO_CLAIM"
    assert result["preview_attempts"] == 1
    assert result["owner_records"] == []


def test_success_attempt_without_owner_is_unknown_claim_record_gap(tmp_path: Path) -> None:
    today = date(2026, 12, 25)
    _append_attempt(
        tmp_path,
        today,
        code="l4ld1",
        mode="claim",
        exit=0,
        reason="CLAIMED",
        matched_path=str(_guard_root(tmp_path, today, "l4ld1")),
        ts="2026-12-25T08:01:00+08:00",
    )

    result = status_for_code(tmp_path, "l4ld1", as_of=today)

    assert result["status"] == "CLAIM_OWNER_MISSING"
    assert result["claim_attempts"] == 1


def test_blocked_attempt_without_owner_is_not_a_claim(tmp_path: Path) -> None:
    today = date(2026, 12, 25)
    _append_attempt(
        tmp_path,
        today,
        code="l4ld1",
        mode="claim",
        exit=3,
        reason="IDENTIFIER_ACTIVE",
        matched_path="/scratch/run-guard-20261224/l4ld1",
        ts="2026-12-25T08:01:00+08:00",
    )

    result = status_for_code(tmp_path, "l4ld1", as_of=today)

    assert result["status"] == "BLOCKED_NO_CLAIM"
    assert result["claim_attempts"] == 0


def test_old_owner_outside_bounded_window_is_not_returned(tmp_path: Path) -> None:
    today = date(2026, 12, 25)
    _write_owner(tmp_path, date(2026, 12, 17), "l4ld1")

    result = status_for_code(tmp_path, "l4ld1", as_of=today)

    assert result["status"] == "NOT_FOUND_IN_LOOKBACK"
    assert result["owner_records"] == []


def test_duplicate_owner_records_are_conflicting(tmp_path: Path) -> None:
    today = date(2026, 12, 25)
    _write_owner(tmp_path, today, "l4ld1")
    _write_owner(tmp_path, date(2026, 12, 24), "l4ld1")

    result = status_for_code(tmp_path, "l4ld1", as_of=today)

    assert result["status"] == "CONFLICTING_OWNER_RECORDS"
    assert len(result["owner_records"]) == 2


def test_symlinked_claim_directory_is_unknown(tmp_path: Path) -> None:
    today = date(2026, 12, 25)
    actual = tmp_path / "actual"
    _write_owner(actual, today, "l4ld1")
    guard_root = tmp_path / f"run-guard-{today:%Y%m%d}"
    guard_root.mkdir(parents=True)
    (guard_root / "l4ld1").symlink_to(actual / f"run-guard-{today:%Y%m%d}" / "l4ld1")

    result = status_for_code(tmp_path, "l4ld1", as_of=today)

    assert result["status"] == "UNKNOWN"
    assert any("claim_directory_symlink" in str(issue) for issue in result["issues"])


@pytest.mark.parametrize("code", ["", ".", "..", "../x", "a/b", "a\\b", "\x00"])
def test_unsafe_code_is_rejected(tmp_path: Path, code: str) -> None:
    with pytest.raises(ValueError):
        status_for_code(tmp_path, code, as_of=date(2026, 12, 25))


def test_symlinked_attempt_root_is_unknown(tmp_path: Path) -> None:
    today = date(2026, 12, 25)
    actual = tmp_path / "actual-attempts"
    actual.mkdir()
    (tmp_path / "msa-guard-attempts").symlink_to(actual)

    result = status_for_code(tmp_path, "l4ld1", as_of=today)

    assert result["status"] == "UNKNOWN"
    assert any("attempt_root_symlink" in str(issue) for issue in result["issues"])


def test_malformed_attempt_log_is_unknown_when_owner_is_missing(tmp_path: Path) -> None:
    today = date(2026, 12, 25)
    path = tmp_path / "msa-guard-attempts" / f"{today:%Y%m%d}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("not-json\n", encoding="utf-8")

    result = status_for_code(tmp_path, "l4ld1", as_of=today)

    assert result["status"] == "UNKNOWN"
    assert result["malformed_attempt_lines"] == 1


def test_batch_status_reconciles_markers_and_progress_without_inference(tmp_path: Path) -> None:
    today = date(2026, 12, 25)
    progress_root = tmp_path / "outputs" / "active-task"
    progress_root.mkdir(parents=True)
    progress_path = progress_root / "progress.md"
    progress_path.write_text("still working\n", encoding="utf-8")
    _write_owner(
        tmp_path,
        today,
        "active",
        output_root_path=str(progress_root),
    )

    done_owner = _write_owner(tmp_path, today, "finished")
    (done_owner.parent / "DONE").write_text("{}\n", encoding="utf-8")

    _write_owner(tmp_path, today, "missing-marker")
    _write_owner(tmp_path, date(2026, 12, 24), "conflict")
    _write_owner(tmp_path, today, "conflict")

    actual = tmp_path / "actual"
    _write_owner(actual, today, "unknown")
    guard_root = tmp_path / f"run-guard-{today:%Y%m%d}"
    (guard_root / "unknown").symlink_to(actual / f"run-guard-{today:%Y%m%d}" / "unknown")

    batch = status_for_codes(
        tmp_path,
        ["active", "finished", "missing-marker", "conflict", "unknown"],
        as_of=today,
    )
    by_code = {item["code"]: item for item in batch["results"]}

    assert batch["requested_codes"] == [
        "active",
        "finished",
        "missing-marker",
        "conflict",
        "unknown",
    ]
    assert batch["status_counts"] == {
        "CLAIMED_NO_DONE": 2,
        "CONFLICTING_OWNER_RECORDS": 1,
        "FINISHED": 1,
        "UNKNOWN": 1,
    }
    assert by_code["active"]["status"] == "CLAIMED_NO_DONE"
    assert by_code["active"]["owner_records"][0]["progress_evidence"]["status"] == "PRESENT"
    assert by_code["finished"]["status"] == "FINISHED"
    assert by_code["missing-marker"]["status"] == "CLAIMED_NO_DONE"
    assert by_code["conflict"]["status"] == "CONFLICTING_OWNER_RECORDS"
    assert by_code["unknown"]["status"] == "UNKNOWN"


def test_batch_reads_each_daily_attempt_log_once_and_matches_single_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tools import msa_claim_status

    today = date(2026, 12, 25)
    active_owner = _write_owner(tmp_path, today, "active")
    done_owner = _write_owner(tmp_path, today, "finished")
    (done_owner.parent / "DONE").write_text("{}\n", encoding="utf-8")
    _write_owner(tmp_path, date(2026, 12, 24), "missing")

    today_log = _append_attempt(
        tmp_path,
        today,
        code="active",
        mode="claim",
        exit=0,
        reason="CLAIMED",
        matched_path=str(active_owner.parent),
        ts="2026-12-25T08:01:00+08:00",
    )
    yesterday_log = _append_attempt(
        tmp_path,
        date(2026, 12, 24),
        code="missing",
        mode="claim",
        exit=0,
        reason="CLAIMED",
        matched_path=str(_guard_root(tmp_path, date(2026, 12, 24), "missing")),
        ts="2026-12-24T08:01:00+08:00",
    )
    with yesterday_log.open("a", encoding="utf-8") as stream:
        stream.write("not-json\n")
    older_log = tmp_path / "msa-guard-attempts" / "20261223.jsonl"
    older_log.write_text("", encoding="utf-8")

    read_paths: list[Path] = []
    original_open = msa_claim_status.os.open

    def counting_open(path: Any, flags: Any, *args: Any, **kwargs: Any) -> int:
        candidate = Path(path)
        if candidate.parent.name == "msa-guard-attempts" and candidate.suffix == ".jsonl":
            read_paths.append(candidate)
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(msa_claim_status.os, "open", counting_open)
    codes = ["active", "finished", "missing", "unknown"]
    batch = status_for_codes(tmp_path, codes, as_of=today, days=3)

    assert read_paths == [today_log, yesterday_log, older_log]
    batch_by_code = {item["code"]: item for item in batch["results"]}
    assert batch_by_code["unknown"]["status"] == "UNKNOWN"
    for code in codes:
        assert batch_by_code[code] == status_for_code(tmp_path, code, as_of=today, days=3)


def test_batch_status_rejects_duplicate_and_oversized_code_lists(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unique"):
        status_for_codes(tmp_path, ["same", "same"], as_of=date(2026, 12, 25))
    with pytest.raises(ValueError, match="limited"):
        status_for_codes(
            tmp_path,
            [f"code-{index}" for index in range(101)],
            as_of=date(2026, 12, 25),
        )


def test_cli_repeated_codes_emits_bounded_batch_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from tools import msa_claim_status

    today = date(2026, 12, 25)
    _write_owner(tmp_path, today, "active")
    monkeypatch.setattr(msa_claim_status, "_default_scratch_root", lambda: tmp_path)

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> FixedDateTime:
            return cls(2026, 12, 25, 12, 0, tzinfo=tz)

    monkeypatch.setattr(msa_claim_status, "datetime", FixedDateTime)

    rc = msa_claim_status.main(["--code", "active", "--code", "unknown", "--days", "2"])

    assert rc == 0
    output = json.loads(capsys.readouterr().out)
    assert output["requested_codes"] == ["active", "unknown"]
    assert output["status_counts"] == {"CLAIMED_NO_DONE": 1, "NOT_FOUND_IN_LOOKBACK": 1}
