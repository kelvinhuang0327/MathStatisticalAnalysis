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


def _synthetic_store(tmp_path: Path) -> Path:
    from lottolab.infrastructure.persistence.replay_backfill_store import SQLiteBackfillStore

    database = tmp_path / "work" / "replay-backfill.sqlite3"
    database.parent.mkdir()
    store = SQLiteBackfillStore(database)
    store.prepare(
        {"run_id": "r", "lottery_type": "BIG_LOTTO", "expected_cells": 1, "dataset_identity": "s"}
    )
    store.install_cell_lineage_schema()
    store.install_execution_lineage_schema()
    return database


def _run_main(argv: list[str], monkeypatch: pytest.MonkeyPatch) -> int:
    import sys

    from tools import msa_parameter_source_audit as audit

    monkeypatch.setattr(sys, "argv", ["msa_parameter_source_audit.py", *argv])
    with pytest.raises(SystemExit) as stopped:
        audit.main()
    return cast(int, stopped.value.code)


def _same_revision(revision: str) -> str:
    return revision


def _current_registry(commit: str, path: str) -> str:
    from tools.msa_parameter_source_audit import REGISTRY

    del commit, path
    return REGISTRY.read_text(encoding="utf-8")


def _ranking_sha_offline(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Keep git out of the test; record the database ranking_sha receives."""
    from tools import msa_parameter_source_audit as audit

    opened: list[Path] = []
    real = audit.ranking_sha

    def ranking_sha(database: Path, base: str, window: str) -> JsonObject:
        opened.append(database)
        return real(database, base, window)

    monkeypatch.setattr(audit, "git_rev", _same_revision)
    monkeypatch.setattr(audit, "git_show", _current_registry)
    monkeypatch.setattr(audit, "ranking_sha", ranking_sha)
    return opened


def test_ranking_sha_accepts_a_relative_database_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    database = _synthetic_store(tmp_path)
    opened = _ranking_sha_offline(monkeypatch)
    monkeypatch.chdir(tmp_path)

    code = _run_main(["ranking-sha", "--database", "work/replay-backfill.sqlite3"], monkeypatch)
    relative = cast(JsonObject, json.loads(capsys.readouterr().out))

    assert code == 0
    assert opened == [Path.cwd() / "work" / "replay-backfill.sqlite3"]
    assert opened[0].is_absolute() and opened[0].samefile(database)
    assert sorted(relative) == ["BIG_LOTTO", "DAILY_539", "POWER_LOTTO"]
    big = cast(JsonObject, relative["BIG_LOTTO"])
    assert sorted(big) == [
        "identical_without_labels",
        "ranking_rows_sha256",
        "registries",
        "window",
    ]

    code = _run_main(["ranking-sha", "--database", str(database)], monkeypatch)
    assert code == 0
    assert opened[1] == database
    assert json.loads(capsys.readouterr().out) == relative


@pytest.mark.parametrize("given", ["work/missing.sqlite3", "ABSOLUTE"])
def test_ranking_sha_still_fails_for_a_missing_database(
    given: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "work").mkdir()
    opened = _ranking_sha_offline(monkeypatch)
    monkeypatch.chdir(tmp_path)
    value = str(tmp_path / "work" / "missing.sqlite3") if given == "ABSOLUTE" else given

    code = _run_main(["ranking-sha", "--database", value], monkeypatch)
    captured = capsys.readouterr()

    assert code == 2 and opened == [] and captured.out == ""
    assert "database file not found" in captured.err
    expected = value if given == "ABSOLUTE" else str(Path.cwd() / given)
    assert expected in captured.err


def test_ranking_sha_keeps_the_store_path_checks_for_relative_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    database = _synthetic_store(tmp_path)
    (tmp_path / "link").symlink_to(database.parent, target_is_directory=True)
    opened = _ranking_sha_offline(monkeypatch)
    monkeypatch.chdir(tmp_path)

    code = _run_main(["ranking-sha", "--database", "link/replay-backfill.sqlite3"], monkeypatch)
    captured = capsys.readouterr()

    assert code == 2 and opened == []
    assert "must not contain symlinks" in captured.err


def test_donor_lines_paths_are_anchored_at_the_current_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from tools import msa_parameter_source_audit as audit

    seen: list[Path] = []

    def donor_lines(
        document: JsonObject, commit: str, repository: Path, donor_commit: str
    ) -> list[object]:
        del document, commit, donor_commit
        seen.append(repository)
        return []

    monkeypatch.setattr(audit, "git_rev", _same_revision)
    monkeypatch.setattr(audit, "donor_lines", donor_lines)
    (tmp_path / "donor").mkdir()
    (tmp_path / "out").mkdir()
    monkeypatch.chdir(tmp_path)

    argv = ["donor-lines", "--donor-repo", "donor", "--out", "out/lines.json"]
    assert _run_main(argv, monkeypatch) == 0
    assert seen == [Path.cwd() / "donor"]
    assert (tmp_path / "out" / "lines.json").read_text(encoding="utf-8") == "[]\n"
    assert json.loads(capsys.readouterr().out)["out"] == str(Path.cwd() / "out" / "lines.json")

    assert (
        _run_main(["donor-lines", "--donor-repo", "nowhere", "--out", "x.json"], monkeypatch) == 2
    )
    assert "--donor-repo directory not found" in capsys.readouterr().err
    assert _run_main(["verify", "--donor-lines", "absent.json"], monkeypatch) == 2
    assert "--donor-lines file not found" in capsys.readouterr().err
