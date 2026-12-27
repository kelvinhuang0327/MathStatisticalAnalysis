"""msa_sync_draws --official: preview default, confirmed append, holdout unchanged."""

from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import ssl
import subprocess
import sys
from datetime import date
from pathlib import Path
from urllib.error import URLError

import pytest
import tools.msa_sync_draws as sync
from tests.msa_tool_version_support import stub_official_tool_version
from tools.msa_sync_draws import Draw, build_import_result, fixture_transport

import lottolab.infrastructure.taiwan_lottery_draw_provider as provider_module
from lottolab.application.holdout.promotion import (
    BOUNDARIES,
    DrawReadMode,
    draw_upper_bound,
    load_boundaries,
    visible_history,
)
from lottolab.domain.draws import LotteryType
from lottolab.infrastructure.official_draw_sync import OfficialDraw
from lottolab.infrastructure.persistence.draw_schema import LocalDataPaths, initialize_schema
from lottolab.infrastructure.persistence.repositories import (
    SQLiteDrawDataRepository,
    SQLiteDrawRepository,
)
from lottolab.infrastructure.taiwan_lottery_draw_provider import TaiwanLotteryDrawProvider

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures/official_draws/tlcapiweb_2026-12-14"
ROOT = Path(__file__).resolve().parents[2]
AS_OF = date(2026, 12, 14)
NEW_DRAWS = {
    ("BIG_LOTTO", "115000113"),
    ("BIG_LOTTO", "115000114"),
    ("DAILY_539", "115000297"),
    ("DAILY_539", "115000298"),
    ("DAILY_539", "115000299"),
    ("DAILY_539", "115000300"),
    ("POWER_LOTTO", "115000099"),
}


@pytest.fixture(autouse=True)
def block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("tests must not use the network")

    monkeypatch.setattr(provider_module, "urlopen", refuse)


@pytest.fixture(autouse=True)
def stub_local_tool_version_check(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_official_tool_version(monkeypatch, sync)


def _run_cli_without_live_version_check(*arguments: str) -> subprocess.CompletedProcess[str]:
    command = (
        "from tools import msa_sync_draws; "
        "msa_sync_draws.check_official_tool_version = lambda *_args, **_kwargs: 0; "
        "raise SystemExit(msa_sync_draws.main())"
    )
    return subprocess.run(
        [sys.executable, "-B", "-c", command, *arguments],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def _stored_rows() -> dict[tuple[str, str], Draw]:
    provider = TaiwanLotteryDrawProvider(transport=fixture_transport(FIXTURES))
    rows: dict[tuple[str, str], Draw] = {}
    for game in LotteryType:
        result = provider.fetch_draws(
            lottery_type=game, date_from=date(2026, 12, 1), date_to=date(2026, 12, 8)
        )
        for record in result.records:
            rows[(game.value, record.draw_number)] = Draw(
                record.draw_date.isoformat(), record.main_numbers, record.special_numbers
            )
    return rows


def _target(directory: Path) -> Path:
    target = directory / "lottolab.db"
    initialize_schema(LocalDataPaths(directory, target))
    rows = _stored_rows()
    repository = SQLiteDrawDataRepository(LocalDataPaths(directory, target))
    for game in sync.GAMES:
        selected = [(key, draw) for key, draw in rows.items() if key[0] == game]
        repository.apply_valid_import(build_import_result(rows, game, selected))
    return target


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _ssl_verification_error(verify_message: str) -> ssl.SSLCertVerificationError:
    error = ssl.SSLCertVerificationError(1, "CERTIFICATE_VERIFY_FAILED")
    error.verify_message = verify_message
    return error


def _fake_page_urlopen(*_args: object, **_kwargs: object) -> io.BytesIO:
    return io.BytesIO(b"page")


def _empty_official_page(_source: str) -> dict[LotteryType, OfficialDraw]:
    return {}


def _keys(path: Path) -> set[tuple[str, str]]:
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as connection:
        return {
            (str(game), str(number))
            for game, number in connection.execute("SELECT lottery_type, draw_number FROM draws")
        }


def _live_provider_from_fixtures(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stand in for the live API so the write path runs without the network."""

    def provider(*, transport: object = None) -> TaiwanLotteryDrawProvider:
        assert transport is None
        return TaiwanLotteryDrawProvider(transport=fixture_transport(FIXTURES))

    monkeypatch.setattr(sync, "TaiwanLotteryDrawProvider", provider)


def test_official_preview_lists_new_draws_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = _target(tmp_path / "copy")
    before = _digest(target)
    count = sync.run_official_sync(
        target,
        tmp_path / "scratch",
        as_of=AS_OF,
        transport=fixture_transport(FIXTURES),
        confirm=None,
    )
    output = capsys.readouterr().out
    assert count == len(NEW_DRAWS)
    assert _digest(target) == before
    assert not (tmp_path / "scratch").exists()
    assert "OFFLINE FIXTURE" in output
    assert "PREVIEW only; no database was written" in output
    for _game, number in NEW_DRAWS:
        assert number in output
    assert "BIG_LOTTO: 2 new draws" in output
    assert "POWER_LOTTO: 1 new draws" in output


def test_official_preview_cli_on_database_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = _target(tmp_path / "copy")
    before = _digest(target)
    monkeypatch.setattr(sync, "_project_root", lambda: tmp_path / "project")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "msa_sync_draws.py",
            "--official",
            "--database",
            str(target),
            "--fixture-dir",
            str(FIXTURES),
            "--as-of",
            AS_OF.isoformat(),
        ],
    )
    assert sync.main() == 0
    assert _digest(target) == before
    assert "DAILY_539: 4 new draws" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("transport_error", "expected_message"),
    [
        pytest.param(
            URLError(
                _ssl_verification_error(
                    "CERTIFICATE_VERIFY_FAILED: unable to get local issuer certificate"
                )
            ),
            "TLS 憑證驗證失敗",
            id="tls-certificate-verification",
        ),
        pytest.param(
            OSError("network down"),
            "official Taiwan Lottery API is unavailable",
            id="generic-connection-failure",
        ),
    ],
)
def test_official_cli_reports_provider_failures_and_returns_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    transport_error: Exception,
    expected_message: str,
) -> None:
    target = _target(tmp_path / "copy")
    monkeypatch.setattr(sync, "_project_root", lambda: tmp_path / "project")
    monkeypatch.setattr(sync, "urlopen", _fake_page_urlopen)
    monkeypatch.setattr(sync, "parse_official_result_page", _empty_official_page)

    def fail_transport(_url: str) -> bytes:
        raise transport_error

    monkeypatch.setattr(
        sync,
        "TaiwanLotteryDrawProvider",
        lambda: TaiwanLotteryDrawProvider(transport=fail_transport),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "msa_sync_draws.py",
            "--official",
            "--database",
            str(target),
            "--as-of",
            AS_OF.isoformat(),
        ],
    )

    assert sync.main() == 1
    assert expected_message in capsys.readouterr().err


def test_offline_fixture_can_never_write(tmp_path: Path) -> None:
    target = _target(tmp_path / "copy")
    before = _digest(target)
    with pytest.raises(ValueError, match="preview-only"):
        sync.run_official_sync(
            target,
            tmp_path / "scratch",
            as_of=AS_OF,
            transport=fixture_transport(FIXTURES),
            confirm=lambda _prompt: True,
        )
    assert _digest(target) == before


def test_execute_cli_rejects_copies_and_fixtures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = _target(tmp_path / "copy")
    before = _digest(target)
    monkeypatch.setattr(sync, "_project_root", lambda: tmp_path / "project")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    for extra in (["--database", str(target)], ["--fixture-dir", str(FIXTURES)]):
        monkeypatch.setattr(
            sys, "argv", ["msa_sync_draws.py", "--official", "--execute", *extra]
        )
        assert sync.main() == 1
        assert "preview-only" in capsys.readouterr().err
    assert _digest(target) == before


def test_official_options_require_official_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["msa_sync_draws.py", "--as-of", "2026-12-14"])
    with pytest.raises(SystemExit) as exited:
        sync.main()
    assert exited.value.code == 2


def test_official_execute_refuses_noninteractive_terminal() -> None:
    result = _run_cli_without_live_version_check("--official", "--execute")
    assert result.returncode != 0
    assert "requires an interactive terminal" in result.stderr


def test_declined_confirmation_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _live_provider_from_fixtures(monkeypatch)
    target = _target(tmp_path / "db")
    before = _digest(target)
    count = sync.run_official_sync(
        target, tmp_path / "scratch", as_of=AS_OF, transport=None, confirm=lambda _: False
    )
    assert count == 0
    assert _digest(target) == before
    assert not (tmp_path / "scratch").exists()


def test_confirmed_sync_backs_up_then_appends_only_missing_draws(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _live_provider_from_fixtures(monkeypatch)
    target = _target(tmp_path / "db")
    before_keys = _keys(target)
    with sqlite3.connect(target) as connection:
        before_rows = connection.execute("SELECT * FROM draws ORDER BY id").fetchall()
    prompts: list[str] = []

    def confirm(prompt: str) -> bool:
        prompts.append(prompt)
        return True

    count = sync.run_official_sync(
        target, tmp_path / "scratch", as_of=AS_OF, transport=None, confirm=confirm
    )
    assert count == len(NEW_DRAWS)
    assert len(prompts) == 1 and "Type y to continue" in prompts[0]
    assert _keys(target) == before_keys | NEW_DRAWS
    with sqlite3.connect(target) as connection:
        after_rows = connection.execute("SELECT * FROM draws ORDER BY id").fetchall()
        sources = {
            str(row[0])
            for row in connection.execute(
                "SELECT DISTINCT source_name FROM draws WHERE draw_date > '2026-12-08'"
            )
        }
    assert after_rows[: len(before_rows)] == before_rows
    assert sources == {sync.OFFICIAL_API_SOURCE_NAME}
    backups = list((tmp_path / "scratch" / "draw-sync-backups").iterdir())
    assert len(backups) == 1
    assert _keys(backups[0]) == before_keys

    again = sync.run_official_sync(
        target,
        tmp_path / "scratch",
        as_of=AS_OF,
        transport=None,
        confirm=lambda _: pytest.fail("prompted with nothing to add"),
    )
    assert again == 0


def test_new_draws_stay_invisible_to_experiment_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    boundary_file_before = _digest(BOUNDARIES)
    upper_before = {game: draw_upper_bound(game.value) for game in LotteryType}
    _live_provider_from_fixtures(monkeypatch)
    target = _target(tmp_path / "db")
    sync.run_official_sync(
        target, tmp_path / "scratch", as_of=AS_OF, transport=None, confirm=lambda _: True
    )

    load_boundaries.cache_clear()
    assert _digest(BOUNDARIES) == boundary_file_before
    boundaries = json.loads(BOUNDARIES.read_text(encoding="utf-8"))
    for game in LotteryType:
        upper = draw_upper_bound(game.value)
        assert upper == upper_before[game] == int(boundaries[game.value]["selection_end"])

    connection = sqlite3.connect(target)
    connection.row_factory = sqlite3.Row
    experiment = SQLiteDrawRepository(connection)
    standard = SQLiteDrawRepository(connection, mode=DrawReadMode.STANDARD)
    for game_value, number in sorted(NEW_DRAWS):
        game = LotteryType(game_value)
        upper = draw_upper_bound(game_value)
        assert upper is not None and int(number) > upper
        assert experiment.find(game, number) is None
        assert standard.find(game, number) is not None
        with pytest.raises(ValueError, match="exceeds selection end"):
            visible_history(game_value, [number], DrawReadMode.EXPERIMENT)
    connection.close()
