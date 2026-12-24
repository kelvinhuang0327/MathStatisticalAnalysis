# pyright: reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false

from __future__ import annotations

import json
from fractions import Fraction
from math import comb
from pathlib import Path
from typing import Any, cast

from fastapi.testclient import TestClient
from tools import msa_verify_biglotto_overlap_bounds as verifier

from lottolab.application.biglotto_layout_catalog import OFFICIAL_ANY_PRIZE, best_known_layout
from lottolab.application.layout_win_probability import big_lotto_proven_optimum, layout_ceiling
from lottolab.interfaces.api.app import create_app
from lottolab.research import biglotto_overlap_lp_upper_bounds_r1 as r1
from lottolab.research import biglotto_overlap_lp_upper_bounds_r2 as r2
from lottolab.research.b649_k11_upper_bound_r1 import BIG_LOTTO_ANY_PRIZE

TOTAL = comb(49, 7) * 7


def payload() -> dict[str, Any]:
    return json.loads(r2.CERTIFICATE_PATH.read_text(encoding="utf-8"))["payload"]


def test_r2_certificate_and_independent_recheck() -> None:
    assert r2.check_certificate() == []
    bounds, problems = verifier.recheck(payload())
    assert problems == []
    assert dict(bounds) == r2.CERTIFIED_BOUND_OUTCOMES
    assert len(bounds) == 18


def test_r2_bounds_are_monotone_and_cover_best_known_layouts() -> None:
    previous = r1.CERTIFIED_BOUND_OUTCOMES[20]
    for ticket_count in range(21, 39):
        bound = r2.CERTIFIED_BOUND_OUTCOMES[ticket_count]
        choice = best_known_layout(ticket_count, OFFICIAL_ANY_PRIZE)
        assert choice is not None
        assert bound >= int(choice.probability * TOTAL)
        assert bound >= previous
        ceiling, kind = layout_ceiling("BIG_LOTTO", ticket_count)
        assert ceiling == Fraction(bound, TOTAL)
        assert kind == "UPPER_BOUND"
        previous = bound


def test_big_lotto_table_exposes_new_bounds_and_keeps_other_tables_at_twenty_rows() -> None:
    api = TestClient(create_app())
    body = cast(
        dict[str, Any],
        api.get("/api/v1/layout-win-probability/table", params={"lottery": "BIG_LOTTO"}).json(),
    )
    assert [row["ticket_count"] for row in body["rows"]] == list(range(1, 39))
    for row in body["rows"][20:]:
        bound = r2.CERTIFIED_BOUND_OUTCOMES[row["ticket_count"]]
        assert row["ceiling_probability"] == f"{bound}/{TOTAL}"
    for lottery in ("DAILY_539", "POWER_LOTTO"):
        other = cast(
            dict[str, Any],
            api.get("/api/v1/layout-win-probability/table", params={"lottery": lottery}).json(),
        )
        assert [row["ticket_count"] for row in other["rows"]] == list(range(1, 21))


def test_tampering_multiplier_box_and_bound_is_rejected(tmp_path: Path) -> None:
    source = json.loads(r2.CERTIFICATE_PATH.read_text(encoding="utf-8"))
    changes = ("multiplier", "box", "bound")
    for mutate in changes:
        broken = json.loads(json.dumps(source))
        first = broken["payload"]["rows"][0]
        if mutate == "multiplier":
            duals = first["leaves"][0]["duals"]
            duals["moment1"] = duals.get("moment1", 0) + r2.DUAL_SCALE
        elif mutate == "box":
            first["leaves"][0]["box"][0][1] -= 1
        else:
            first["upper_bound_outcomes"] += 1
        path = tmp_path / "broken.json"
        path.write_text(json.dumps(broken), encoding="utf-8")
        assert r2.check_certificate(path)
        assert verifier.recheck(broken["payload"])[1]


def test_small_ticket_bounds_do_not_fall_below_proven_optima() -> None:
    for ticket_count in (8, 9, 10):
        previous = int(big_lotto_proven_optimum(ticket_count - 1) * TOTAL)
        previous //= BIG_LOTTO_ANY_PRIZE.outcome_size
        leaves = r2.search_leaves(BIG_LOTTO_ANY_PRIZE, ticket_count, previous, max_nodes=90)
        proved = int(big_lotto_proven_optimum(ticket_count) * TOTAL)
        assert r2.bound_sets(leaves) * BIG_LOTTO_ANY_PRIZE.outcome_size >= proved
