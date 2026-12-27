"""Tamper checks for the K21-K24 layout certificate checker."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

from tools import msa_check_k21_k24_layout_certificate as checker

from lottolab.application.t539_searched_layouts_r5 import SEARCHED_T539_LAYOUTS_R5


def _certificate_with_fast_rejections() -> dict[str, Any]:
    tickets = [
        {"main": list(ticket)}
        for ticket in SEARCHED_T539_LAYOUTS_R5[21][0]
    ]
    digest = checker.ticket_sha256(tickets)
    entries = [
        {
            "lottery": "DAILY_539",
            "ticket_count": 21,
            "tickets": tickets,
            "losing_outcomes": 3024,
            "probability": "9091/9139",
            "ticket_sha256": digest,
            "search": {
                "status": "completed",
                "seeds": [1101, 1102, 1103],
                "cpu_seconds_by_seed": {"1101": 600, "1102": 600, "1103": 600},
            },
        }
        for _ in range(8)
    ]
    for entry in entries[1:]:
        entry["ticket_sha256"] = "intentionally-invalid"
    return {"layouts": entries}


def _write_payload(path: Path, payload: dict[str, Any]) -> None:
    normalized = json.loads(json.dumps(payload))
    path.write_text(json.dumps(normalized), encoding="utf-8")


def test_checker_rejects_a_changed_ticket_number(tmp_path: Path) -> None:
    payload = _certificate_with_fast_rejections()
    entries = cast(list[dict[str, Any]], payload["layouts"])
    tickets = cast(list[dict[str, Any]], entries[0]["tickets"])
    main = cast(list[int], tickets[0]["main"])
    main[0] = 39
    path = tmp_path / "changed-ticket.json"
    _write_payload(path, payload)

    errors = checker.check_certificate(path)

    assert any("ticket SHA-256 mismatch" in error for error in errors)


def test_checker_rejects_a_changed_losing_outcome_count(tmp_path: Path) -> None:
    payload = _certificate_with_fast_rejections()
    entries = cast(list[dict[str, Any]], payload["layouts"])
    entries[0]["losing_outcomes"] = 3025
    path = tmp_path / "changed-loss.json"
    _write_payload(path, payload)

    errors = checker.check_certificate(path)

    assert any("repo loss 3024 != recorded 3025" in error for error in errors)
