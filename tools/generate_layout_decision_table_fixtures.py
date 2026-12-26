"""Generate shared, real API response fixtures for layout decision table tests."""

from __future__ import annotations

import json
from pathlib import Path

from lottolab.application.layout_decision_table import layout_decision_table
from lottolab.interfaces.api.layout_win_probability import (
    LayoutDecisionRowView,
    LayoutDecisionTableResponse,
)

OUTPUT = (
    Path(__file__).resolve().parents[1]
    / "frontend/src/api/__fixtures__/layout-decision-table-responses.json"
)


def response_payloads() -> dict[str, dict[str, object]]:
    payloads: dict[str, dict[str, object]] = {}
    for lottery in ("BIG_LOTTO", "DAILY_539", "POWER_LOTTO"):
        response = LayoutDecisionTableResponse(
            lottery=lottery,  # type: ignore[arg-type]
            win_definition="ANY_PRIZE",
            rows=[LayoutDecisionRowView.from_row(row) for row in layout_decision_table(lottery)],  # type: ignore[arg-type]
        )
        payloads[lottery] = response.model_dump(mode="json")
    return payloads


def fixture_text() -> str:
    round_tripped = json.loads(json.dumps(response_payloads(), ensure_ascii=False))
    return json.dumps(
        round_tripped, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ) + "\n"


def main() -> None:
    OUTPUT.write_text(fixture_text(), encoding="utf-8")
    print(OUTPUT)


if __name__ == "__main__":
    main()
