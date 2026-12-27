from __future__ import annotations

import csv
import io
import json
import sqlite3
from pathlib import Path

import pytest
from tools.msa_bounded_read import Summary, inspect_file

END = 115000011


def _run(path: Path, *, draw_field: str | None = None) -> tuple[str, Summary]:
    output = io.StringIO()
    summary = inspect_file(
        path, lottery="BIG_LOTTO", end=END, draw_field=draw_field, grep="needle",
        limit=20, columns=None, table=None, output=output,
    )
    return output.getvalue(), summary


@pytest.mark.parametrize("suffix", ["jsonl", "json", "csv", "tsv"])
def test_supported_text_formats_filter_before_grep(tmp_path: Path, suffix: str) -> None:
    rows = [
        {"target_draw_id": "96000001", "text": "needle old"},
        {"target_draw_id": 115000012, "text": "needle secret 115000012"},
        {"target_draw_id": 115000010, "text": "other"},
    ]
    path = tmp_path / f"rows.{suffix}"
    if suffix == "jsonl":
        path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    elif suffix == "json":
        path.write_text(json.dumps(rows), encoding="utf-8")
    else:
        with path.open("w", encoding="utf-8", newline="") as stream:
            delimiter = "," if suffix == "csv" else "\t"
            writer = csv.DictWriter(stream, fieldnames=rows[0], delimiter=delimiter)
            writer.writeheader()
            writer.writerows(rows)
    rendered, summary = _run(path)
    assert "needle old" in rendered
    assert "115000012" not in rendered
    assert (summary.visible, summary.hidden, summary.unknown) == (2, 1, 0)


def test_nested_draw_and_unknown_or_mismatched_rows_are_suppressed(tmp_path: Path) -> None:
    path = tmp_path / "rows.jsonl"
    path.write_text("\n".join([
        json.dumps({"target_draw_id": "115000012", "note": "needle secret"}),
        json.dumps({"meta": {"target": 115000013}, "note": "needle nested secret"}),
        json.dumps({"note": "needle missing draw"}),
        "{malformed secret 115000099",
        json.dumps({"lottery_type": "DAILY_539", "target": 1, "note": "needle mismatch"}),
        json.dumps({"target": "96000001", "note": "needle ROC period"}),
    ]) + "\n", encoding="utf-8")
    rendered, summary = _run(path)
    assert "115000012" not in rendered
    assert "115000013" not in rendered
    assert "115000099" not in rendered
    assert "needle ROC period" in rendered
    assert "needle missing draw" not in rendered
    assert "needle mismatch" not in rendered
    assert (summary.visible, summary.hidden, summary.unknown) == (1, 2, 3)


def test_sqlite_is_read_only_and_does_not_create_sidecars(tmp_path: Path) -> None:
    path = tmp_path / "rows.sqlite"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE records (target_draw_id, text)")
        connection.executemany(
            "INSERT INTO records VALUES (?, ?)",
            [(115000012, "needle secret"), (7, "needle safe")],
        )
    before = path.stat()
    rendered, summary = _run(path)
    after = path.stat()
    assert "115000012" not in rendered
    assert "needle safe" in rendered
    assert (summary.visible, summary.hidden, summary.unknown) == (1, 1, 0)
    before_fingerprint = (before.st_size, before.st_mtime_ns, before.st_ino)
    after_fingerprint = (after.st_size, after.st_mtime_ns, after.st_ino)
    assert before_fingerprint == after_fingerprint
    assert not list(tmp_path.glob("rows.sqlite-*"))


def test_summary_redacts_future_draw_number_in_filename(tmp_path: Path) -> None:
    path = tmp_path / "history-115000012.jsonl"
    path.write_text(json.dumps({"target": 1, "text": "needle"}), encoding="utf-8")
    rendered, _ = _run(path)
    assert "115000012" not in rendered
    assert "[future-draw-hidden]" in rendered
