"""Parse and validate official Taiwan Lottery result pages for incremental sync."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from html.parser import HTMLParser

from lottolab.application.draw_automation import ProviderDrawRecord
from lottolab.domain.draws import LotteryType

OFFICIAL_RESULTS_URL = "https://lotto.ctbcbank.com/result_all.htm"


@dataclass(frozen=True, slots=True)
class DrawRules:
    main_limit: int
    main_count: int
    special_limit: int
    special_count: int


RULES: dict[LotteryType, DrawRules] = {
    LotteryType.BIG_LOTTO: DrawRules(49, 6, 49, 1),
    LotteryType.DAILY_539: DrawRules(39, 5, 0, 0),
    LotteryType.POWER_LOTTO: DrawRules(38, 6, 8, 1),
}

PAGE_FIELDS: dict[LotteryType, tuple[str, str, str]] = {
    LotteryType.BIG_LOTTO: ("Panel649", "L649DrawTerm", "L649DDate"),
    LotteryType.DAILY_539: ("PanelM539", "D539DrawTerm", "D539DDate"),
    LotteryType.POWER_LOTTO: (
        "PanelSL638_new",
        "SL638DrawTerm_new",
        "SL638DDate_new",
    ),
}


@dataclass(frozen=True, slots=True)
class OfficialDraw:
    lottery_type: LotteryType
    draw_number: str
    draw_date: date
    main_numbers: tuple[int, ...]
    special_numbers: tuple[int, ...]

    def identity(self) -> tuple[str, date, tuple[int, ...], tuple[int, ...]]:
        return (
            self.draw_number,
            self.draw_date,
            self.main_numbers,
            self.special_numbers,
        )


class OfficialDrawPageError(ValueError):
    """The official result page is malformed or fails a draw-data invariant."""


class _PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.elements: list[tuple[str, dict[str, str]]] = []
        self.id_parts: dict[str, list[str]] = defaultdict(list)
        self.main_cells: dict[str, list[str]] = defaultdict(list)
        self.special_cells: dict[str, list[str]] = defaultdict(list)
        self.number_cell: tuple[str, str, list[str]] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {key: value or "" for key, value in attrs}
        self.elements.append((tag, attributes))
        classes = set(attributes.get("class", "").split())
        if tag.casefold() != "td" or not classes.intersection(
            {"number", "number_special"}
        ):
            return
        panel = next(
            (
                element_attrs.get("id", "")
                for _element_tag, element_attrs in reversed(self.elements)
                if element_attrs.get("id") in {fields[0] for fields in PAGE_FIELDS.values()}
            ),
            "",
        )
        kind = "special" if "number_special" in classes else "main"
        self.number_cell = (panel, kind, [])

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_data(self, data: str) -> None:
        for _tag, attributes in self.elements:
            element_id = attributes.get("id")
            if element_id:
                self.id_parts[element_id].append(data)
        if self.number_cell is not None:
            self.number_cell[2].append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.casefold() == "td" and self.number_cell is not None:
            panel, kind, parts = self.number_cell
            value = "".join(parts).strip()
            if panel and value:
                cells = self.special_cells if kind == "special" else self.main_cells
                cells[panel].append(value)
            self.number_cell = None
        matching_index = next(
            (
                index
                for index in range(len(self.elements) - 1, -1, -1)
                if self.elements[index][0].casefold() == tag.casefold()
            ),
            None,
        )
        if matching_index is not None:
            del self.elements[matching_index:]


def _page_text(parser: _PageParser, element_id: str) -> str:
    pieces = parser.id_parts.get(element_id)
    if not pieces:
        raise OfficialDrawPageError(f"official page is missing {element_id}")
    return "".join(pieces).strip()


def _period(value: str) -> str:
    match = re.fullmatch(r"\d{8,9}", value)
    if match is None:
        raise OfficialDrawPageError("official page period must contain eight or nine digits")
    return value


def _date(value: str) -> date:
    match = re.search(r"(\d{2,3})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", value)
    if match is None:
        raise OfficialDrawPageError("official page draw date is malformed")
    roc_year, month, day = (int(part) for part in match.groups())
    try:
        return date(roc_year + 1911, month, day)
    except ValueError as exc:
        raise OfficialDrawPageError("official page draw date is invalid") from exc


def _number_cells(values: list[str], expected_count: int, label: str) -> tuple[int, ...]:
    if len(values) < expected_count:
        raise OfficialDrawPageError(f"official page has too few {label} numbers")
    selected = values[:expected_count]
    if any(re.fullmatch(r"\d{1,2}", value) is None for value in selected):
        raise OfficialDrawPageError(f"official page has malformed {label} numbers")
    return tuple(int(value) for value in selected)


def validate_draw(draw: OfficialDraw) -> None:
    rules = RULES[draw.lottery_type]
    if len(draw.main_numbers) != rules.main_count:
        raise OfficialDrawPageError(
            f"{draw.lottery_type.value} {draw.draw_number} has an invalid main-number count"
        )
    if len(set(draw.main_numbers)) != len(draw.main_numbers):
        raise OfficialDrawPageError(
            f"{draw.lottery_type.value} {draw.draw_number} repeats a main number"
        )
    if any(
        type(number) is not int or not 1 <= number <= rules.main_limit
        for number in draw.main_numbers
    ):
        raise OfficialDrawPageError(
            f"{draw.lottery_type.value} {draw.draw_number} has a main number out of range"
        )
    if len(draw.special_numbers) != rules.special_count:
        raise OfficialDrawPageError(
            f"{draw.lottery_type.value} {draw.draw_number} has an invalid special-number count"
        )
    if len(set(draw.special_numbers)) != len(draw.special_numbers):
        raise OfficialDrawPageError(
            f"{draw.lottery_type.value} {draw.draw_number} repeats a special number"
        )
    if any(
        type(number) is not int or not 1 <= number <= rules.special_limit
        for number in draw.special_numbers
    ):
        raise OfficialDrawPageError(
            f"{draw.lottery_type.value} {draw.draw_number} has a special number out of range"
        )
    if (
        draw.lottery_type is LotteryType.BIG_LOTTO
        and set(draw.main_numbers).intersection(draw.special_numbers)
    ):
        raise OfficialDrawPageError("BIG_LOTTO special number overlaps a main number")


def parse_official_result_page(source: str) -> dict[LotteryType, OfficialDraw]:
    """Parse the three current result panels from Taiwan Lottery's official HTML page."""

    parser = _PageParser()
    parser.feed(source)
    parser.close()
    records: dict[LotteryType, OfficialDraw] = {}
    for lottery_type, (panel_id, period_id, date_id) in PAGE_FIELDS.items():
        rules = RULES[lottery_type]
        main = _number_cells(
            parser.main_cells.get(panel_id, []), rules.main_count, "main"
        )
        special_values = parser.special_cells.get(panel_id, [])
        special = _number_cells(
            special_values, rules.special_count, "special"
        ) if rules.special_count else ()
        draw = OfficialDraw(
            lottery_type=lottery_type,
            draw_number=_period(_page_text(parser, period_id)),
            draw_date=_date(_page_text(parser, date_id)),
            main_numbers=tuple(sorted(main)),
            special_numbers=special,
        )
        validate_draw(draw)
        records[lottery_type] = draw
    if set(records) != set(RULES):
        raise OfficialDrawPageError("official page did not contain all three lottery results")
    return records


def expected_next_period(previous: str, next_date: date) -> str:
    """Return the period immediately after ``previous`` without assuming draw weekdays."""

    match = re.fullmatch(r"(?P<year>\d{2,3})(?P<sequence>\d{6})", previous)
    if match is None:
        raise OfficialDrawPageError(f"invalid existing draw period: {previous!r}")
    year_text = match.group("year")
    year = int(year_text)
    sequence = int(match.group("sequence"))
    next_roc_year = next_date.year - 1911
    if next_roc_year != year:
        if next_roc_year <= year:
            raise OfficialDrawPageError("draw date moves backwards across a period year")
        width = max(len(year_text), len(str(next_roc_year)))
        return f"{next_roc_year:0{width}d}000001"
    if sequence >= 999_999:
        return f"{year + 1:0{max(len(year_text), len(str(year + 1)))}d}000001"
    return f"{year_text}{sequence + 1:06d}"


def validate_increment(
    existing: dict[LotteryType, tuple[OfficialDraw, ...]],
    candidates: dict[LotteryType, tuple[OfficialDraw, ...]],
    page_latest: dict[LotteryType, OfficialDraw],
    *,
    as_of: date,
) -> dict[LotteryType, tuple[OfficialDraw, ...]]:
    """Validate all three additions before returning any rows for insertion."""

    if (
        set(existing) != set(RULES)
        or set(candidates) != set(RULES)
        or set(page_latest) != set(RULES)
    ):
        raise OfficialDrawPageError("a complete three-lottery snapshot is required")

    validated: dict[LotteryType, tuple[OfficialDraw, ...]] = {}
    for lottery_type in RULES:
        prior = existing[lottery_type]
        if not prior:
            raise OfficialDrawPageError(f"{lottery_type.value} has no existing anchor draw")
        known_numbers = [draw.draw_number for draw in prior]
        if len(set(known_numbers)) != len(known_numbers):
            raise OfficialDrawPageError(f"{lottery_type.value} database repeats a draw period")
        ordered_prior = tuple(sorted(prior, key=lambda draw: (draw.draw_date, draw.draw_number)))
        anchor = ordered_prior[-1]
        page_draw = page_latest[lottery_type]
        validate_draw(page_draw)
        if page_draw.lottery_type is not lottery_type or page_draw.draw_date > as_of:
            raise OfficialDrawPageError(f"{lottery_type.value} official page result is not current")

        rows = candidates[lottery_type]
        if any(draw.lottery_type is not lottery_type for draw in rows):
            raise OfficialDrawPageError(f"{lottery_type.value} API returned another lottery")
        ordered_rows = tuple(sorted(rows, key=lambda draw: (draw.draw_date, draw.draw_number)))
        candidate_numbers = [draw.draw_number for draw in ordered_rows]
        candidate_dates = [draw.draw_date for draw in ordered_rows]
        if len(set(candidate_numbers)) != len(candidate_numbers):
            raise OfficialDrawPageError(f"{lottery_type.value} API repeats a draw period")
        if len(set(candidate_dates)) != len(candidate_dates):
            raise OfficialDrawPageError(f"{lottery_type.value} API repeats a draw date")
        overlap = set(candidate_numbers).intersection(known_numbers)
        if overlap:
            raise OfficialDrawPageError(
                f"{lottery_type.value} API returned existing periods: {sorted(overlap)}"
            )

        previous = anchor
        for draw in ordered_rows:
            validate_draw(draw)
            if draw.draw_date <= previous.draw_date or draw.draw_date > as_of:
                raise OfficialDrawPageError(
                    f"{lottery_type.value} {draw.draw_number} has an invalid draw date"
                )
            expected = expected_next_period(previous.draw_number, draw.draw_date)
            if draw.draw_number != expected:
                raise OfficialDrawPageError(
                    f"{lottery_type.value} periods are not continuous: expected {expected}, "
                    f"received {draw.draw_number}"
                )
            previous = draw

        if page_draw.identity() != previous.identity():
            raise OfficialDrawPageError(
                f"{lottery_type.value} API latest result does not match the official page"
            )
        validated[lottery_type] = ordered_rows
    return validated


def provider_draw_to_official(draw: ProviderDrawRecord) -> OfficialDraw:
    """Adapt a provider record while keeping strict runtime checks at the boundary."""

    record = OfficialDraw(
        lottery_type=draw.lottery_type,
        draw_number=draw.draw_number,
        draw_date=draw.draw_date,
        main_numbers=draw.main_numbers,
        special_numbers=draw.special_numbers,
    )
    validate_draw(record)
    return record
