from __future__ import annotations

import json
from collections.abc import Generator, Iterable
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import cast

import pytest
from tools.msa_parameter_source_audit import JsonObject, ranking_digests

from lottolab.application import replay_official_ranking
from lottolab.application.strategy_parameter_sources import load_strategy_parameter_sources


class _Store:
    def official_ranking_snapshot(
        self, lottery_type: str, window: str = "FULL"
    ) -> AbstractContextManager[tuple[list[JsonObject], Iterable[JsonObject], Iterable[object]]]:
        @contextmanager
        def snapshot() -> Generator[
            tuple[list[JsonObject], Iterable[JsonObject], Iterable[object]]
        ]:
            yield [], [], ()

        return snapshot()


def _registry(path: Path, category: str, lookahead: str) -> object:
    entry = {
        "lottery_type": "BIG_LOTTO",
        "strategy_id": "s",
        "strategy_version": "v",
        "category": category,
        "lookahead_status": lookahead,
        "display_text": category,
    }
    path.write_text(json.dumps({"schema_version": 1, "entries": [entry]}), encoding="utf-8")
    return load_strategy_parameter_sources(path)


def test_ranking_digest_ignores_only_parameter_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows: list[JsonObject] = [
        {"strategy_id": "s", "strategy_version": "v", "rank": 1, "successes": 3},
        {"strategy_id": "t", "strategy_version": "v", "rank": None, "successes": 1},
    ]

    def aggregate(*args: object, **kwargs: object) -> list[JsonObject]:
        del args, kwargs
        return rows

    monkeypatch.setattr(replay_official_ranking, "aggregate_ranking", aggregate)
    result = ranking_digests(
        _Store(),
        {
            "base": _registry(tmp_path / "a.json", "PENDING_AUDIT", "NOT_AUDITED"),
            "current": _registry(tmp_path / "b.json", "RULES_OR_MATH", "CONFIRMED_NO_FUTURE"),
        },
    )

    big = cast(JsonObject, result["BIG_LOTTO"])
    registries = cast(dict[str, JsonObject], big["registries"])
    assert big["identical_without_labels"] is True
    assert registries["base"]["ranked_by_lookahead"] == {"NOT_AUDITED": 1}
    assert registries["current"]["ranked_by_lookahead"] == {"CONFIRMED_NO_FUTURE": 1}

    rows[0]["successes"] = 4
    changed = ranking_digests(_Store(), {"only": _registry(tmp_path / "c.json", "X", "Y")})
    changed_big = cast(JsonObject, changed["BIG_LOTTO"])
    assert changed_big["ranking_rows_sha256"] != big["ranking_rows_sha256"]
