"""Integration tests: fixed-fixture parity for exact-native BIG_LOTTO replay
through the configured experiment selection boundary.

The full-selection parity test exercises the complete
:func:`replay_exact_native_target_range` orchestration -- including
``source_freeze``'s clean-git-tree guard -- so it requires a clean working
tree and replays all 2093 fixture draws x 7 bindings. It writes only to a
pytest ``tmp_path``, never to ``.task-data`` or a formal draw database.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import cast

from lottolab.application.holdout.promotion import draw_upper_bound
from lottolab.application.use_cases.replay_exact_native_targets import (
    ReplayTargetRangeRequest,
    ReplayTargetRangeResult,
    catalog_freeze,
    causal_row,
    replay_cell,
    replay_exact_native_target_range,
    runtime_bindings,
)
from lottolab.domain.exact_native_replay import Draw, freeze_visible_draws
from lottolab.domain.exact_native_replay import target_windows as compute_target_windows
from lottolab.evidence.exact_native_replay_manifest import (
    canonical_json_bytes,
    history_fingerprint,
    sha256_file,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE_PATH = (
    REPO_ROOT
    / "tests"
    / "fixtures"
    / "replay"
    / "biglotto_exact_native_115000011_parity_slice.jsonl"
)
DRAW_HISTORY_FIXTURE_PATH = (
    REPO_ROOT / "tests" / "fixtures" / "replay" / "biglotto_selection_draws_115000011.jsonl"
)
RUN_ID = "B649_K5_K10_K20_EXACT_NATIVE_REFRESH_115000011_R1"
MAX_VISIBLE_DRAW = "115000011"
EXPECTED_MAIN_NUMBERS = (4, 12, 24, 25, 39, 48)
EXPECTED_SPECIAL_NUMBER = 9
EXPECTED_FULL_SELECTION_SHA256 = "ba47e0f0cbf5c5aadd8f2243aa53e9c054b8a5adf0df03a4cc197c61a3544553"
EXPECTED_FULL_SELECTION_ROWS = 14651
FULL_SELECTION_WORKERS = 4


def _replay_range(request: ReplayTargetRangeRequest) -> ReplayTargetRangeResult:
    return replay_exact_native_target_range(request)


def _fixture_rows() -> list[dict[str, object]]:
    with FIXTURE_PATH.open("r", encoding="utf-8") as handle:
        return [cast(dict[str, object], json.loads(line)) for line in handle if line.strip()]


def _selection_draw_rows() -> list[dict[str, object]]:
    with DRAW_HISTORY_FIXTURE_PATH.open("r", encoding="utf-8") as handle:
        return [cast(dict[str, object], json.loads(line)) for line in handle if line.strip()]


def _selection_draws() -> tuple[Draw, ...]:
    return tuple(
        Draw(
            draw_number=cast(str, row["draw_number"]),
            draw_date=date.fromisoformat(cast(str, row["draw_date"])),
            main_numbers=tuple(cast(list[int], row["main_numbers"])),
            special_number=cast(int, row["special_number"]),
        )
        for row in _selection_draw_rows()
    )


def _write_draw_authority_fixture_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "draw_authority_fixture.db"
    rows = _selection_draw_rows()
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            "CREATE TABLE draws ("
            "lottery_type TEXT NOT NULL, draw_number TEXT NOT NULL, draw_date TEXT NOT NULL, "
            "main_numbers_json TEXT NOT NULL, special_numbers_json TEXT NOT NULL)"
        )
        connection.executemany(
            "INSERT INTO draws VALUES (?, ?, ?, ?, ?)",
            [
                (
                    "BIG_LOTTO",
                    cast(str, row["draw_number"]),
                    cast(str, row["draw_date"]),
                    json.dumps(json.loads(json.dumps(row["main_numbers"]))),
                    json.dumps(json.loads(json.dumps([row["special_number"]]))),
                )
                for row in rows
            ],
        )
    return db_path


def _current_universe() -> tuple[Draw, ...]:
    selection_end = draw_upper_bound("BIG_LOTTO")
    assert selection_end is not None and int(MAX_VISIBLE_DRAW) <= selection_end, (
        f"parity fixture requires draw {MAX_VISIBLE_DRAW}, outside the experiment "
        f"selection end {selection_end}; the reserved holdout cannot be read for this test"
    )
    return freeze_visible_draws(
        _selection_draws(),
        max_visible_draw=MAX_VISIBLE_DRAW,
        expected_main_numbers=EXPECTED_MAIN_NUMBERS,
        expected_special_number=EXPECTED_SPECIAL_NUMBER,
    )


def test_committed_fixture_is_140_rows_of_20_targets_by_7_bindings() -> None:
    rows = _fixture_rows()
    assert len(rows) == 140
    targets = {row["target_draw_number"] for row in rows}
    assert len(targets) == 20
    assert max(int(cast(str, target)) for target in targets) == int(MAX_VISIBLE_DRAW)
    assert all(int(cast(str, target)) <= int(MAX_VISIBLE_DRAW) for target in targets)
    assert all(row["schema_version"] == "B649_EXACT_NATIVE_TARGET_EVIDENCE_V1" for row in rows)


def test_canonical_engine_reproduces_committed_fixture_rows_byte_identically() -> None:
    """Replays the fixture's own 20 targets (10 earliest + 10 latest of the
    full visible history) and checks every produced row against the
    committed fixture, in order."""

    descriptors, _universe = catalog_freeze()
    bindings = runtime_bindings(descriptors)
    all_draws = _current_universe()
    windows = compute_target_windows(all_draws)

    fixture_rows = _fixture_rows()
    target_indices = list(range(10)) + list(range(len(all_draws) - 10, len(all_draws)))
    produced_rows: list[dict[str, object]] = []
    for target_index in target_indices:
        target = all_draws[target_index]
        history = all_draws[:target_index]
        causal_rows = tuple(causal_row(d) for d in history)
        fingerprint = history_fingerprint(history)
        for binding in bindings:
            row = replay_cell(
                binding,
                target,
                history,
                windows,
                RUN_ID,
                causal_rows=causal_rows,
                history_fingerprint=fingerprint,
            )
            produced_rows.append(row)

    assert len(produced_rows) == len(fixture_rows) == 140
    for index, (produced, expected) in enumerate(zip(produced_rows, fixture_rows, strict=True)):
        assert canonical_json_bytes(produced) == canonical_json_bytes(expected), (
            f"row {index} mismatch"
        )


def test_db_before_and_after_sha256_invariant_across_a_range_call(tmp_path: Path) -> None:
    db_path = _write_draw_authority_fixture_db(tmp_path)
    sha_before_fixture = sha256_file(db_path)

    request = ReplayTargetRangeRequest(
        run_id=RUN_ID,
        draw_authority_db=db_path,
        repository_root=REPO_ROOT,
        output_path=tmp_path / "target_evidence.jsonl",
        start_index=0,
        end_index=10,
        max_visible_draw=MAX_VISIBLE_DRAW,
        expected_main_numbers=EXPECTED_MAIN_NUMBERS,
        expected_special_number=EXPECTED_SPECIAL_NUMBER,
    )
    result = replay_exact_native_target_range(request)

    assert result.draw_authority["sha256_before"] == result.draw_authority["sha256_after"]
    sha_after_fixture = sha256_file(db_path)
    assert sha_after_fixture == sha_before_fixture


def test_canonical_engine_reproduces_full_selection_evidence_byte_identically(
    tmp_path: Path,
) -> None:
    """Replays the complete experiment-visible history: 2093 targets x 7
    bindings = 14651 cells. Four contiguous ranges run in separate processes;
    their evidence is concatenated in target order and checked against the
    same full-selection digest. Writes only under ``tmp_path``."""

    all_draws = _current_universe()
    db_path = _write_draw_authority_fixture_db(tmp_path)
    request = ReplayTargetRangeRequest(
        run_id=RUN_ID,
        draw_authority_db=db_path,
        repository_root=REPO_ROOT,
        output_path=tmp_path / "target_evidence.jsonl",
        start_index=0,
        end_index=len(all_draws),
        max_visible_draw=MAX_VISIBLE_DRAW,
        expected_main_numbers=EXPECTED_MAIN_NUMBERS,
        expected_special_number=EXPECTED_SPECIAL_NUMBER,
    )
    boundaries = [
        (
            len(all_draws) * index // FULL_SELECTION_WORKERS,
            len(all_draws) * (index + 1) // FULL_SELECTION_WORKERS,
        )
        for index in range(FULL_SELECTION_WORKERS)
    ]
    partial_paths = [
        tmp_path / f"target_evidence_{index}.jsonl" for index in range(FULL_SELECTION_WORKERS)
    ]
    requests = [
        replace(request, output_path=output_path, start_index=start, end_index=end)
        for (start, end), output_path in zip(boundaries, partial_paths, strict=True)
    ]

    with ProcessPoolExecutor(max_workers=FULL_SELECTION_WORKERS) as executor:
        results = tuple(executor.map(_replay_range, requests))

    assert all(result.binding_count == 7 for result in results)
    assert all(
        result.actual_rows == (end - start) * result.binding_count
        for result, (start, end) in zip(results, boundaries, strict=True)
    )
    assert sum(result.actual_rows for result in results) == EXPECTED_FULL_SELECTION_ROWS

    with request.output_path.open("wb") as combined:
        for partial_path in partial_paths:
            with partial_path.open("rb") as partial:
                shutil.copyfileobj(partial, combined)

    assert sha256_file(request.output_path) == EXPECTED_FULL_SELECTION_SHA256
