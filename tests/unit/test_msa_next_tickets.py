"""The next-tickets tool keeps the best-known exact win probability."""

from __future__ import annotations

import json
import random

import pytest
from tools import msa_next_tickets as tool
from tools import msa_next_tickets_verify as verify

from lottolab.application.biglotto_layout_catalog import OFFICIAL_ANY_PRIZE, best_known_layout
from lottolab.application.other_lottery_layout_search import best_known_power
from lottolab.application.t539_searched_layouts_r4 import current_best_t539


@pytest.mark.parametrize("ticket_count", [1, 2, 3, 5])
@pytest.mark.parametrize("lottery", tool.LOTTERIES)
def test_relabeled_tickets_keep_the_best_known_probability(lottery: str, ticket_count: int) -> None:
    result = tool.next_tickets(lottery, ticket_count, random.Random(7))
    assert len(result.tickets) == ticket_count
    assert tool.exact_probability(lottery, result.tickets) == result.probability
    if lottery == "BIG_LOTTO":
        choice = best_known_layout(ticket_count, OFFICIAL_ANY_PRIZE)
    elif lottery == "DAILY_539":
        choice = current_best_t539(ticket_count)
    else:
        choice = best_known_power(ticket_count)
    assert choice is not None
    assert result.probability == choice.probability
    assert result.probability >= result.random_probability
    size = {"BIG_LOTTO": 6, "DAILY_539": 5, "POWER_LOTTO": 6}[lottery]
    for main, zone in result.tickets:
        assert len(set(main)) == len(main) == size
        assert all(1 <= number <= tool.MAIN_NUMBERS[lottery] for number in main)
        assert (zone is None) is (lottery != "POWER_LOTTO")
        if zone is not None:
            assert 1 <= zone <= 8


@pytest.mark.parametrize("ticket_count", [11, 16, 17, 19, 20])
def test_539_next_tickets_use_the_current_best_layout(ticket_count: int) -> None:
    result = tool.next_tickets("DAILY_539", ticket_count, random.Random(ticket_count))
    layout = current_best_t539(ticket_count)
    assert layout is not None
    assert len(result.tickets) == ticket_count
    assert result.probability == layout.probability
    assert tool.exact_probability("DAILY_539", result.tickets) == layout.probability


def test_the_seed_repeats_and_different_seeds_change_the_numbers() -> None:
    first = tool.next_tickets("DAILY_539", 4, random.Random(1))
    again = tool.next_tickets("DAILY_539", 4, random.Random(1))
    other = tool.next_tickets("DAILY_539", 4, random.Random(2))
    assert first.tickets == again.tickets
    assert first.tickets != other.tickets
    assert first.probability == other.probability


def test_relabeling_preserves_the_layout_shape() -> None:
    choice = best_known_power(5)
    assert choice is not None
    tickets = tuple((main, zone) for main, zone in choice.tickets)
    relabeled = tool.relabel("POWER_LOTTO", tickets, random.Random(3))

    def overlaps(rows: tuple[tool.Ticket, ...]) -> list[int]:
        return sorted(
            len(set(a[0]) & set(b[0])) for i, a in enumerate(rows) for b in rows[i + 1 :]
        )

    assert overlaps(relabeled) == overlaps(tickets)
    assert len({zone for _, zone in relabeled}) == len({zone for _, zone in tickets})


def test_rejects_unknown_counts_and_lotteries() -> None:
    with pytest.raises(ValueError, match="at least 1"):
        tool.next_tickets("BIG_LOTTO", 0, random.Random(0))
    with pytest.raises(ValueError, match="unknown lottery"):
        tool.next_tickets("LOTTO_X", 2, random.Random(0))
    with pytest.raises(ValueError, match="no known layout"):
        tool.next_tickets("POWER_LOTTO", 26, random.Random(0))


@pytest.mark.parametrize("lottery", ["DAILY_539", "POWER_LOTTO"])
@pytest.mark.parametrize("ticket_count", range(21, 25))
def test_new_layout_counts_can_be_generated_and_verified(lottery: str, ticket_count: int) -> None:
    result = tool.next_tickets(lottery, ticket_count, random.Random(ticket_count))
    assert len(result.tickets) == ticket_count
    assert len(set(result.tickets)) == ticket_count
    assert tool.exact_probability(lottery, result.tickets) == result.probability
    assert verify.catalog_probability(lottery, ticket_count) == result.probability
    assert verify.independent_win_probability(lottery, result.tickets) == result.probability


def test_cli_json_and_list(capsys: pytest.CaptureFixture[str]) -> None:
    assert tool.main(["--lottery", "POWER_LOTTO", "--k", "2", "--seed", "5", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ticket_count"] == 2
    assert len(payload["tickets"]) == 2
    assert payload["win_percent"] > payload["random_percent"]

    assert tool.main(["--lottery", "DAILY_539", "--list"]) == 0
    counts = json.loads(capsys.readouterr().out)["ticket_counts"]
    assert counts[:3] == [1, 2, 3]

    assert tool.main(["--lottery", "POWER_LOTTO", "--k", "21", "--seed", "2", "--json"]) == 0
    k21 = json.loads(capsys.readouterr().out)
    assert k21["ticket_count"] == 21
    assert len(k21["tickets"]) == 21


def test_cli_text_names_the_win_chance(capsys: pytest.CaptureFixture[str]) -> None:
    assert tool.main(["--lottery", "BIG_LOTTO", "--k", "2", "--seed", "9"]) == 0
    text = capsys.readouterr().out
    assert "大樂透 2 注" in text
    assert "一期至少中一個獎的機率" in text
    assert len([line for line in text.splitlines() if line.strip()[:2].rstrip(".").isdigit()]) == 2
