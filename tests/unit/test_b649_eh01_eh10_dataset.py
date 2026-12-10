from __future__ import annotations

from pathlib import Path

import pytest

from lottolab.application.holdout.promotion import DrawReadMode
from lottolab.research.b649_eh01_eh10_dataset import (
    DEFAULT_SQLITE_PATH,
    DatasetAuthorityError,
    load_clean_b649_history,
)

pytestmark = pytest.mark.skipif(
    not DEFAULT_SQLITE_PATH.is_file(),
    reason=(
        "sealed BIGLOTTO_CANONICAL_FULL_HISTORY_BASELINE_R4 authority is not present "
        "on this machine"
    ),
)


def test_clean_history_matches_the_independently_audited_and_precedent_counts() -> None:
    # Standard history intentionally omits configured holdout IDs. The hash
    # pins the resulting readable series while retaining the independent
    # contamination exclusion checks from the canonical dataset audit.
    history = load_clean_b649_history(mode=DrawReadMode.STANDARD)
    assert history.row_count == 2074
    assert history.excluded_date_like_contaminants == 150
    assert history.draw_dates[0] == "2007-03-09"
    assert history.draw_dates[-1] == "2026-02-06"
    assert history.logical_sha256 == (
        "da7047a77195f5849e7c3f1e9d4fd38a0cfba32061bba7d077d82fb7956cbfe2"
    )


def test_clean_history_is_strictly_ascending_by_date_with_no_duplicates() -> None:
    history = load_clean_b649_history(mode=DrawReadMode.STANDARD)
    assert list(history.draw_dates) == sorted(history.draw_dates)
    assert len(set(history.draw_dates)) == len(history.draw_dates)
    assert len(set(history.draw_ids)) == len(history.draw_ids)


def test_every_main_number_sum_is_in_the_valid_big_lotto_range() -> None:
    # 6 distinct numbers from 1..49: minimum possible sum is 1+2+..+6=21,
    # maximum is 44+45+..+49=279.
    history = load_clean_b649_history(mode=DrawReadMode.STANDARD)
    assert min(history.main_number_sums) >= 21
    assert max(history.main_number_sums) <= 279
    assert len(history.main_number_sums) == history.row_count


def test_logical_sha256_is_deterministic_across_repeated_loads() -> None:
    first = load_clean_b649_history(mode=DrawReadMode.STANDARD)
    second = load_clean_b649_history(mode=DrawReadMode.STANDARD)
    assert first.logical_sha256 == second.logical_sha256
    assert len(first.logical_sha256) == 64


def test_missing_file_raises_dataset_authority_error(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist.sqlite"
    with pytest.raises(DatasetAuthorityError, match="STOP_DATASET_AUTHORITY_UNPINNED"):
        load_clean_b649_history(missing)
