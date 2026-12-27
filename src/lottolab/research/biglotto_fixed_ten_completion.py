"""Independent deterministic completion experiment for fixed ten-ticket portfolios.

The original tickets are retained byte-for-byte in their supplied order, including
repeated paid tickets.  Added tickets use only the original ticket group, the
target identity, and a fixed seed; this module has no draw-result input.
"""

from __future__ import annotations

import hashlib
import json
import random
from collections.abc import Iterable, Mapping, Sequence
from fractions import Fraction
from typing import Final, cast

from lottolab.domain.era_scorer import BOUNDARY as BIG_LOTTO_RULE_BOUNDARY

EXPERIMENT_ID: Final[str] = "F4K10-evolution-fixed-ten-completion-v1"
LEGACY_STRATEGY_ID: Final[str] = "legacy_biglotto__evolution_engine__3df019c31ce4"
LEGACY_STRATEGY_VERSION: Final[str] = "v0.5"
FIXED_TICKET_COUNT: Final[int] = 10
MAIN_NUMBER_COUNT: Final[int] = 6
MAX_MAIN_NUMBER: Final[int] = 49
DEFAULT_SEED: Final[str] = "F4K10-evolution-fixed-ten-completion-seed-v1"
CANDIDATE_COUNT: Final[int] = 2048

Ticket = tuple[int, ...]
JsonObject = dict[str, object]


class FixedTenCompletionError(ValueError):
    """The source ticket group or bounded replay record violates the experiment contract."""


def _stable_seed(seed: str, target_draw_id: str, purpose: str) -> int:
    material = f"{EXPERIMENT_ID}|{seed}|{target_draw_id}|{purpose}".encode()
    return int.from_bytes(hashlib.sha256(material).digest()[:16], "big")


def _validated_tickets(raw_tickets: object) -> tuple[Ticket, ...]:
    if not isinstance(raw_tickets, Sequence) or isinstance(raw_tickets, (str, bytes)):
        raise FixedTenCompletionError("tickets must be a sequence")
    ticket_values = cast(Sequence[object], raw_tickets)
    if not 1 <= len(ticket_values) <= FIXED_TICKET_COUNT:
        raise FixedTenCompletionError("ticket count must be between one and ten")
    tickets: list[Ticket] = []
    for raw_ticket in ticket_values:
        if not isinstance(raw_ticket, Sequence) or isinstance(raw_ticket, (str, bytes)):
            raise FixedTenCompletionError("each ticket must be a six-number sequence")
        number_values = cast(Sequence[object], raw_ticket)
        if len(number_values) != MAIN_NUMBER_COUNT:
            raise FixedTenCompletionError("each ticket must contain six main numbers")
        raw_numbers = tuple(number_values)
        if any(
            type(number) is not int or not 1 <= number <= MAX_MAIN_NUMBER
            for number in raw_numbers
        ):
            raise FixedTenCompletionError("main numbers must be integers from one to forty-nine")
        numbers = tuple(cast(int, number) for number in raw_numbers)
        if len(set(numbers)) != MAIN_NUMBER_COUNT:
            raise FixedTenCompletionError("a ticket cannot repeat a main number")
        tickets.append(numbers)
    return tuple(tickets)


def _ticket_mask(ticket: Ticket) -> int:
    mask = 0
    for number in ticket:
        mask |= 1 << (number - 1)
    return mask


def _candidate_tickets(
    existing: tuple[Ticket, ...], rng: random.Random
) -> tuple[Ticket, ...]:
    counts = [0] * (MAX_MAIN_NUMBER + 1)
    existing_masks = {_ticket_mask(ticket) for ticket in existing}
    for ticket in existing:
        for number in ticket:
            counts[number] += 1

    candidates: list[Ticket] = []
    candidate_masks: set[int] = set()
    tie_breaks = {number: rng.random() for number in range(1, MAX_MAIN_NUMBER + 1)}
    low_coverage = tuple(
        sorted(
            sorted(
                range(1, MAX_MAIN_NUMBER + 1),
                key=lambda number: (counts[number], tie_breaks[number], number),
            )[:MAIN_NUMBER_COUNT]
        )
    )

    def add_candidate(candidate: Ticket) -> None:
        mask = _ticket_mask(candidate)
        if mask not in existing_masks and mask not in candidate_masks:
            candidate_masks.add(mask)
            candidates.append(candidate)

    add_candidate(low_coverage)
    for _ in range(CANDIDATE_COUNT):
        add_candidate(tuple(sorted(rng.sample(range(1, MAX_MAIN_NUMBER + 1), MAIN_NUMBER_COUNT))))

    if not candidates:
        raise FixedTenCompletionError("no distinct completion ticket could be generated")

    scored: list[tuple[int, int, int, int, Ticket]] = []
    for rank, candidate in enumerate(candidates):
        candidate_mask = _ticket_mask(candidate)
        overlaps = tuple((candidate_mask & _ticket_mask(ticket)).bit_count() for ticket in existing)
        max_overlap = max(overlaps, default=0)
        total_overlap = sum(overlaps)
        coverage_cost = sum(counts[number] for number in candidate)
        scored.append((max_overlap, coverage_cost, total_overlap, rank, candidate))

    # First keep the largest possible separation band; within it, minimize the
    # number frequency sum, then aggregate overlap, then the seeded candidate order.
    max_overlap_limit = next(
        limit for limit in range(3, MAIN_NUMBER_COUNT + 1)
        if any(score[0] <= limit for score in scored)
    )
    eligible = [score for score in scored if score[0] <= max_overlap_limit]
    _, _, _, _, selected = min(
        eligible,
        key=lambda score: (score[1], score[2], score[0], score[3]),
    )
    return (selected,)


def complete_fixed_ten(
    original_tickets: Sequence[Sequence[int]],
    *,
    target_draw_id: str,
    seed: str = DEFAULT_SEED,
) -> tuple[Ticket, ...]:
    """Fill a one-to-nine-ticket group to ten with low-coverage, low-overlap tickets."""
    originals = _validated_tickets(original_tickets)
    if type(target_draw_id) is not str or not target_draw_id:
        raise FixedTenCompletionError("target draw id must be a non-empty string")
    if type(seed) is not str or not seed:
        raise FixedTenCompletionError("seed must be a non-empty string")
    if len(originals) == FIXED_TICKET_COUNT:
        return originals

    rng = random.Random(_stable_seed(seed, target_draw_id, "deterministic-fill"))
    completed = list(originals)
    while len(completed) < FIXED_TICKET_COUNT:
        candidate = _candidate_tickets(tuple(completed), rng)[0]
        completed.append(candidate)
    return tuple(completed)


def random_fixed_ten_control(
    original_tickets: Sequence[Sequence[int]],
    *,
    target_draw_id: str,
    seed: str = DEFAULT_SEED,
) -> tuple[Ticket, ...]:
    """Complete the same original ticket group with a reproducible uniform control."""
    originals = _validated_tickets(original_tickets)
    if type(target_draw_id) is not str or not target_draw_id:
        raise FixedTenCompletionError("target draw id must be a non-empty string")
    if type(seed) is not str or not seed:
        raise FixedTenCompletionError("seed must be a non-empty string")
    rng = random.Random(_stable_seed(seed, target_draw_id, "random-control"))
    completed = list(originals)
    while len(completed) < FIXED_TICKET_COUNT:
        completed.append(
            tuple(sorted(rng.sample(range(1, MAX_MAIN_NUMBER + 1), MAIN_NUMBER_COUNT)))
        )
    return tuple(completed)


def _json_object(value: object, name: str) -> JsonObject:
    if not isinstance(value, Mapping):
        raise FixedTenCompletionError(f"{name} must be an object with string keys")
    object_mapping = cast(Mapping[object, object], value)
    result: JsonObject = {}
    for key, item in object_mapping.items():
        if not isinstance(key, str):
            raise FixedTenCompletionError(f"{name} must be an object with string keys")
        result[key] = item
    return result


def _payload_for_record(record: Mapping[str, object]) -> JsonObject:
    raw_payload = record.get("payload_json")
    if not isinstance(raw_payload, str):
        raise FixedTenCompletionError("bounded source record is missing payload_json")
    try:
        parsed: object = json.loads(raw_payload)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise FixedTenCompletionError("bounded source payload is invalid JSON") from exc
    return _json_object(parsed, "payload")


def _draw_id(value: object, field: str) -> tuple[str, int]:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise FixedTenCompletionError(f"{field} must be a numeric draw id")
    text = str(value)
    if not text.isascii() or not text.isdigit():
        raise FixedTenCompletionError(f"{field} must be a numeric draw id")
    return text, int(text)


def uses_pre_rule_o(target_draw_id: str) -> bool:
    """Whether a target draw uses the historical pre-103000081 prize event."""
    _, value = _draw_id(target_draw_id, "target draw id")
    return value < BIG_LOTTO_RULE_BOUNDARY


def historical_probability_for_target(
    target_draw_id: str, *, rule_o: Fraction, current: Fraction
) -> Fraction:
    """Select the exact event probability that applied on this target draw."""
    return rule_o if uses_pre_rule_o(target_draw_id) else current


def _source_tickets(payload: Mapping[str, object]) -> tuple[Ticket, ...]:
    raw = payload.get("predicted_tickets")
    if not isinstance(raw, list):
        raise FixedTenCompletionError("source cell is missing predicted tickets")
    raw_rows = cast(list[object], raw)
    expected = payload.get("expected_native_ticket_count")
    if isinstance(expected, bool) or not isinstance(expected, int) or expected != len(raw_rows):
        raise FixedTenCompletionError("source ticket count does not match payload evidence")
    if not 1 <= expected <= FIXED_TICKET_COUNT:
        raise FixedTenCompletionError("source ticket count is outside one through ten")
    ticket_rows: list[tuple[int, Sequence[int]]] = []
    for raw_ticket in raw_rows:
        ticket = _json_object(raw_ticket, "predicted ticket")
        position = ticket.get("ticket_position")
        numbers = ticket.get("main_numbers")
        if isinstance(position, bool) or not isinstance(position, int):
            raise FixedTenCompletionError("ticket position is invalid")
        if not isinstance(numbers, Sequence) or isinstance(numbers, (str, bytes)):
            raise FixedTenCompletionError("ticket main numbers are invalid")
        raw_numbers = cast(Sequence[object], numbers)
        if any(type(number) is not int for number in raw_numbers):
            raise FixedTenCompletionError("ticket main numbers are invalid")
        ticket_rows.append((position, tuple(cast(int, number) for number in raw_numbers)))
    if tuple(position for position, _ in ticket_rows) != tuple(range(1, expected + 1)):
        raise FixedTenCompletionError("ticket positions are not contiguous")
    return _validated_tickets(tuple(numbers for _, numbers in ticket_rows))


def _canonical_digest(value: object) -> str:
    try:
        round_tripped: object = json.loads(json.dumps(value, ensure_ascii=False, sort_keys=True))
        encoded = json.dumps(
            round_tripped,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise FixedTenCompletionError("experiment evidence is not JSON serializable") from exc
    return hashlib.sha256(encoded).hexdigest()


def freeze_prefix_portfolios(
    records: Iterable[Mapping[str, object]],
    *,
    sample_upper_bound: str,
    source_stage_visible_rows: int,
    source_stage_warmup_rows: int,
    excluded_target_ids: Sequence[str] = (),
    seed: str = DEFAULT_SEED,
) -> JsonObject:
    """Freeze ticket-only portfolios without reading winner or prize fields."""
    _, cap = _draw_id(sample_upper_bound, "sample upper bound")
    if source_stage_visible_rows < 0 or source_stage_warmup_rows < 0:
        raise FixedTenCompletionError("stage counts cannot be negative")
    excluded = frozenset(excluded_target_ids)
    frozen_periods: list[JsonObject] = []
    seen_targets: set[str] = set()
    seen_cells: set[str] = set()
    for record in records:
        payload = _payload_for_record(record)
        target_text, target_value = _draw_id(record.get("target_draw_id"), "target draw id")
        if target_value > cap:
            raise FixedTenCompletionError("bounded source record is beyond the frozen sample cap")
        if target_text in excluded:
            continue
        if target_text in seen_targets:
            raise FixedTenCompletionError("bounded source contains a duplicate target draw")
        cell_identity = record.get("cell_identity")
        if not isinstance(cell_identity, str) or not cell_identity:
            raise FixedTenCompletionError("bounded source record has no cell identity")
        if cell_identity in seen_cells:
            raise FixedTenCompletionError("bounded source contains a duplicate cell identity")
        seen_targets.add(target_text)
        seen_cells.add(cell_identity)
        if (
            record.get("lottery_type") != "BIG_LOTTO"
            or record.get("strategy_id") != LEGACY_STRATEGY_ID
            or record.get("strategy_version") != LEGACY_STRATEGY_VERSION
            or record.get("execution_status") != "COMPLETE"
            or payload.get("lottery_type") != "BIG_LOTTO"
            or payload.get("strategy_id") != LEGACY_STRATEGY_ID
            or payload.get("strategy_version") != LEGACY_STRATEGY_VERSION
            or payload.get("execution_status") != "COMPLETE"
            or payload.get("target_draw_id") != target_text
        ):
            raise FixedTenCompletionError(
                "source cell identity or status does not match the experiment"
            )
        if payload.get("source_history_provenance_status") != "VERIFIED":
            raise FixedTenCompletionError("source history is not marked VERIFIED")
        source_metadata = _json_object(payload.get("strategy_source"), "strategy source")
        provenance = _json_object(
            source_metadata.get("source_history_provenance"), "source history provenance"
        )
        if (
            provenance.get("status") != "VERIFIED"
            or provenance.get("hash_mismatch_count") != 0
            or provenance.get("unreadable_record_count") != 0
            or provenance.get("missing_columns") != []
        ):
            raise FixedTenCompletionError("source history verification evidence is incomplete")
        cutoff_text, cutoff_value = _draw_id(payload.get("cutoff_draw_id"), "history cutoff")
        if cutoff_value >= target_value:
            raise FixedTenCompletionError("history cutoff is not before the target draw")
        history_count = payload.get("history_count")
        if (
            isinstance(history_count, bool)
            or not isinstance(history_count, int)
            or history_count <= 0
        ):
            raise FixedTenCompletionError("source history count is invalid")
        original = _source_tickets(payload)
        deterministic = complete_fixed_ten(original, target_draw_id=target_text, seed=seed)
        random_control = random_fixed_ten_control(original, target_draw_id=target_text, seed=seed)
        frozen_periods.append(
            {
                "cell_identity": cell_identity,
                "target_draw_id": target_text,
                "target_draw_date": record.get("target_draw_date"),
                "history_cutoff_draw_id": cutoff_text,
                "history_count": history_count,
                "original_ticket_count": len(original),
                "original_tickets": [list(ticket) for ticket in original],
                "deterministic_tickets": [list(ticket) for ticket in deterministic],
                "random_control_tickets": [list(ticket) for ticket in random_control],
            }
        )
    if not frozen_periods:
        raise FixedTenCompletionError("no safe completed source periods remain after exclusions")
    frozen_periods.sort(key=lambda period: int(cast(str, period["target_draw_id"])))
    ticket_material = [
        {
            "cell_identity": period["cell_identity"],
            "target_draw_id": period["target_draw_id"],
            "original_tickets": period["original_tickets"],
            "deterministic_tickets": period["deterministic_tickets"],
            "random_control_tickets": period["random_control_tickets"],
        }
        for period in frozen_periods
    ]
    return {
        "experiment_id": EXPERIMENT_ID,
        "source_strategy_id": LEGACY_STRATEGY_ID,
        "source_strategy_version": LEGACY_STRATEGY_VERSION,
        "sample_upper_bound": sample_upper_bound,
        "sample_start_draw_id": frozen_periods[0]["target_draw_id"],
        "sample_end_draw_id": frozen_periods[-1]["target_draw_id"],
        "source_stage_visible_rows": source_stage_visible_rows,
        "source_stage_warmup_rows": source_stage_warmup_rows,
        "pre_freeze_excluded_target_ids": sorted(excluded),
        "seed": seed,
        "ticket_count": FIXED_TICKET_COUNT,
        "periods": frozen_periods,
        "source_ticket_digest": _canonical_digest(
            [
                {
                    "cell_identity": period["cell_identity"],
                    "target_draw_id": period["target_draw_id"],
                    "original_tickets": period["original_tickets"],
                    "history_cutoff_draw_id": period["history_cutoff_draw_id"],
                }
                for period in frozen_periods
            ]
        ),
        "frozen_ticket_digest": _canonical_digest(ticket_material),
    }


__all__ = [
    "CANDIDATE_COUNT",
    "DEFAULT_SEED",
    "EXPERIMENT_ID",
    "FixedTenCompletionError",
    "complete_fixed_ten",
    "freeze_prefix_portfolios",
    "random_fixed_ten_control",
]
