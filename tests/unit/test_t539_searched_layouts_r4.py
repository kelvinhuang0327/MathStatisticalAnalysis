from __future__ import annotations

import json
from pathlib import Path

from lottolab.application.other_lottery_layout_search import best_known_t539
from lottolab.application.t539_best_layout import exact_t539_success_probability
from lottolab.application.t539_searched_layouts_r4 import (
    SEARCHED_T539_LAYOUTS_R4,
    current_best_t539,
)
from lottolab.application.t539_searched_layouts_r5 import SEARCHED_T539_LAYOUTS_R5


def test_r4_has_exact_539_layouts_for_11_through_20_tickets() -> None:
    assert set(SEARCHED_T539_LAYOUTS_R4) == set(range(11, 21))
    for ticket_count, (tickets, recorded_probability) in SEARCHED_T539_LAYOUTS_R4.items():
        assert len(tickets) == ticket_count
        assert all(len(ticket) == 5 and len(set(ticket)) == 5 for ticket in tickets)
        assert all(1 <= number <= 39 for ticket in tickets for number in ticket)
        assert exact_t539_success_probability(tickets) == recorded_probability


def test_r4_never_replaces_a_stronger_frozen_layout_with_a_weaker_one() -> None:
    for ticket_count, (_tickets, r4_probability) in SEARCHED_T539_LAYOUTS_R4.items():
        frozen = best_known_t539(ticket_count)
        current = current_best_t539(ticket_count)
        assert frozen is not None and current is not None
        assert r4_probability >= frozen.probability
        assert current.probability == max(frozen.probability, r4_probability)


def test_r4_report_matches_the_application_catalog() -> None:
    root = Path(__file__).resolve().parents[2]
    report_path = root / "docs/research/t539-k11-k20-layout-search-r4.json"
    raw = json.loads(report_path.read_text(encoding="utf-8"))
    report = json.loads(json.dumps(raw))
    rows = {row["K"]: row for row in report["results"]}
    for ticket_count, (tickets, probability) in SEARCHED_T539_LAYOUTS_R4.items():
        assert tuple(tuple(ticket) for ticket in rows[ticket_count]["tickets"]) == tickets
        assert rows[ticket_count]["p_layout"] == str(probability)
        assert rows[ticket_count]["search"]["draw_data_used_for_selection"] is False


def test_r5_has_exact_legal_layouts_for_21_through_24_tickets() -> None:
    assert set(SEARCHED_T539_LAYOUTS_R5) == set(range(21, 25))
    for ticket_count, (tickets, recorded_probability) in SEARCHED_T539_LAYOUTS_R5.items():
        assert len(tickets) == ticket_count
        assert len(set(tickets)) == ticket_count
        assert all(len(ticket) == 5 and len(set(ticket)) == 5 for ticket in tickets)
        assert all(1 <= number <= 39 for ticket in tickets for number in ticket)
        assert exact_t539_success_probability(tickets) == recorded_probability


def test_539_best_known_probability_does_not_drop_from_20_through_25() -> None:
    values = [current_best_t539(ticket_count) for ticket_count in range(20, 26)]
    assert all(value is not None for value in values)
    probabilities = [value.probability for value in values if value is not None]
    assert probabilities == sorted(probabilities)
