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


def test_src2_selection_end_dates_follow_the_holdout_config() -> None:
    from tools.msa_parameter_source_audit import ROOT, SELECTION_END

    config = json.loads((ROOT / "config" / "holdout_boundaries.json").read_text(encoding="utf-8"))
    for lottery, (draw, date) in SELECTION_END.items():
        assert config[lottery]["selection_end"] == draw
        assert len(date) == 10


@pytest.mark.parametrize(
    ("quote", "expected"),
    [
        ("def fourier_rhythm_predict(history, n_bets=2, window=500):", True),
        ("'gap': 0.10,", True),
        ("print('=' * 500)", False),
        ("# window 500 works best", False),
        ("threshold = 500", False),
        ("weights = (500, 30)", True),
    ],
)
def test_src2_donor_line_needs_the_number_and_a_shared_name(quote: str, expected: bool) -> None:
    from tools.msa_parameter_source_audit import donor_matches

    names = {"window", "gap", "fourier"}
    assert (
        donor_matches(quote, "500" if "500" in quote else "0.10", names, {"500", "30"}) is expected
    )


def test_src2_blame_dates_the_current_text_of_a_donor_line(tmp_path: Path) -> None:
    import os
    import subprocess

    from tools.msa_parameter_source_audit import blame_line

    repo = tmp_path / "donor"
    repo.mkdir()
    env = {
        "PATH": os.environ.get("PATH", ""),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }

    def git(*args: str, date: str | None = None) -> str:
        extra = {"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date} if date else {}
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            check=True,
            capture_output=True,
            text=True,
            env={**env, **extra},
        ).stdout.strip()

    git("init", "-q")
    (repo / "a.py").write_text("window = 500\nlimit = 3\n", encoding="utf-8")
    git("add", "a.py")
    git("commit", "-q", "-m", "first", date="2026-01-05T23:30:00+0800")
    first = git("rev-parse", "HEAD")
    (repo / "a.py").write_text("window = 500\nlimit = 4\n", encoding="utf-8")
    git("commit", "-q", "-am", "second", date="2026-03-01T09:00:00+0800")

    assert blame_line(repo, "HEAD", "a.py", 1) == (first, "2026-01-05")
    assert blame_line(repo, "HEAD", "a.py", 2)[1] == "2026-03-01"
