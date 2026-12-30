from __future__ import annotations

import json

import pytest
from tools.msa_ticket_reference_check import (
    Projection,
    Provenance,
    TicketReferenceError,
    TicketRow,
    compare_projections,
    normalise_rows,
    parse_bounded_output,
)


def _row(draw_id: str, start: int = 1) -> dict[str, object]:
    return {
        "target": draw_id,
        "tickets": [[start, start + 1, start + 2, start + 3, start + 4, start + 5]],
    }


def _output(rows: list[dict[str, object]], *, hidden: int = 0, unknown: int = 0) -> str:
    rendered = "\n".join(json.dumps(row) for row in rows)
    return f"{rendered}\nfixture: 可見 {len(rows)} 列 | 隱藏 {hidden} 列 | 判斷不出 {unknown} 列\n"


def test_equal_candidates_do_not_prove_frozen_original_source() -> None:
    rows = normalise_rows([_row("114000065")], cutoff=114000065)
    projection = Projection(rows, "digest", "synthetic")
    result = compare_projections(
        projection, projection, left_role="source_candidate", right_role="product_output"
    )
    assert result["candidate_projection"] == "EXACT_MATCH"
    assert result["original_frozen_source"] == "UNRESOLVED"
    assert result["missing_provenance"] == [
        "donor_commit",
        "donor_source_sha256",
        "invocation_sha256",
        "parameters_sha256",
        "seed",
        "output_sha256",
    ]


def test_complete_explicit_provenance_is_reported_separately() -> None:
    rows = normalise_rows([_row("114000065")], cutoff=114000065)
    projection = Projection(rows, "digest", "synthetic")
    proof = Provenance("a" * 40, "b" * 64, "c" * 64, "d" * 64, "seed-1", "e" * 64)
    result = compare_projections(
        projection,
        projection,
        left_role="source_candidate",
        right_role="source_candidate",
        provenance=proof,
    )
    assert result["candidate_projection"] == "EXACT_MATCH"
    assert result["missing_provenance"] == []
    assert result["original_frozen_source"] == "UNRESOLVED"


def test_different_or_missing_periods_are_not_exact_match() -> None:
    left = Projection(normalise_rows([_row("114000064")], cutoff=114000065), "a", "left")
    right = Projection(
        normalise_rows([_row("114000064", 2)], cutoff=114000065), "b", "right"
    )
    result = compare_projections(
        left, right, left_role="source_candidate", right_role="stage_candidate"
    )
    assert result["candidate_projection"] == "DIFFERENT_OR_INCOMPLETE"
    assert result["different_period_ids"] == ["114000064"]


@pytest.mark.parametrize("hidden,unknown", [(1, 0), (0, 1), (1, 1)])
def test_bounded_reader_hidden_or_unknown_rows_fail_closed(hidden: int, unknown: int) -> None:
    with pytest.raises(TicketReferenceError):
        parse_bounded_output(
            _output([_row("114000065")], hidden=hidden, unknown=unknown),
            cutoff=114000065,
            locator="fixture",
        )


def test_missing_bounded_reader_summary_fails_closed() -> None:
    with pytest.raises(TicketReferenceError, match="summary is missing"):
        parse_bounded_output(json.dumps(_row("114000065")), cutoff=114000065, locator="fixture")


@pytest.mark.parametrize(
    "raw",
    [
        [_row("114000066")],
        [_row("114000065"), _row("114000065")],
        [{"target": "unknown", "tickets": [[1, 2, 3, 4, 5, 6]]}],
        [{"target": "114000065", "tickets": "not-json"}],
        [{"target": "114000065", "tickets": [[1, 2, 3, 4, 5]]}],
        [{"target": "114000065", "tickets": [[1, 2, 3, 4, 5, 39]]}],
        [{"target": "114000065", "tickets": [[1, 2, 3, 4, 5, 5]]}],
        [{"target": "114000065", "tickets": [[True, 2, 3, 4, 5, 6]]}],
    ],
)
def test_invalid_period_or_first_area_ticket_fails_closed(raw: list[object]) -> None:
    with pytest.raises(TicketReferenceError):
        normalise_rows(raw, cutoff=114000065)


def test_empty_projection_fails_closed() -> None:
    with pytest.raises(TicketReferenceError, match="no period rows"):
        normalise_rows([], cutoff=114000065)


def test_summary_visible_count_must_match_parsed_rows() -> None:
    with pytest.raises(TicketReferenceError, match="cutoff check failed"):
        parse_bounded_output(
            "fixture: 可見 2 列 | 隱藏 0 列 | 判斷不出 0 列",
            cutoff=114000065,
            locator="fixture",
        )


def test_product_column_match_never_implies_original_parity() -> None:
    row = TicketRow("114000065", ((1, 2, 3, 4, 5, 6),))
    left = Projection((row,), "a", "product-column")
    right = Projection((row,), "b", "source-column")
    result = compare_projections(
        left, right, left_role="product_output", right_role="source_candidate"
    )
    assert result["same_first_area_ordered_tickets"] == 1
    assert result["original_frozen_source"] == "UNRESOLVED"
