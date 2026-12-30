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
from typing import Any, cast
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
from lottolab.infrastructure.persistence import database_registry as registry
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


def _owner_sync_project(tmp_path: Path) -> tuple[Path, Path]:
    project = tmp_path / "project"
    database_directory = project / "data" / "databases"
    database_directory.mkdir(parents=True, mode=0o700)
    database_directory.chmod(0o700)
    target = database_directory / "lottolab.db"
    with sqlite3.connect(target) as connection:
        connection.execute(
            "CREATE TABLE draws (lottery_type TEXT, draw_number TEXT, draw_date TEXT)"
        )
    (database_directory / "database-locations.json").write_text(
        '{"writable_databases": []}\n', encoding="utf-8"
    )
    return project, target


def _owner_sync_mocks(
    monkeypatch: pytest.MonkeyPatch,
    *,
    write_result: int = 0,
    add_result: int = 0,
    remove_result: int = 0,
    interrupt_sync: bool = False,
) -> list[str]:
    events: list[str] = []

    def snapshot(_root: Path) -> dict[str, Any]:
        return {"active_runs": [], "uncertain_runs": [], "batch_recovery": None}

    def plan(*_args: object, **_kwargs: object) -> tuple[dict[tuple[str, str], Draw], str]:
        return {("BIG_LOTTO", "115000118"): Draw("2026-12-29", (1, 2, 3, 4, 5, 6), (7,))}, "a" * 64

    def latest(*_args: object) -> dict[str, tuple[str, str]]:
        return {
            "BIG_LOTTO": ("115000117", "2026-12-26"),
            "DAILY_539": ("115000313", "2026-12-29"),
            "POWER_LOTTO": ("115000104", "2026-12-26"),
        }

    def report(*_args: object) -> None:
        return None

    monkeypatch.setattr(sync, "import_queue_status", snapshot)
    monkeypatch.setattr(sync, "_official_sync_plan", plan)
    monkeypatch.setattr(sync, "_report_official_sync", report)
    monkeypatch.setattr(sync, "database_latest_by_game", latest)

    def run(command: list[str], *, cwd: Path, check: bool) -> subprocess.CompletedProcess[str]:
        assert cwd.is_dir()
        assert check is False
        if "add-writable" in command:
            events.append("open")
            if add_result == 0:
                document = json.loads((cwd / "data/databases/database-locations.json").read_text())
                document["writable_databases"] = ["lottolab.db"]
                (cwd / "data/databases/database-locations.json").write_text(json.dumps(document))
            return subprocess.CompletedProcess(command, add_result)
        if "remove-writable" in command:
            events.append("close")
            if remove_result == 0:
                document = json.loads((cwd / "data/databases/database-locations.json").read_text())
                document["writable_databases"] = []
                (cwd / "data/databases/database-locations.json").write_text(json.dumps(document))
            return subprocess.CompletedProcess(command, remove_result)
        raise AssertionError(f"unexpected subprocess command: {command}")

    def execute(*_args: object, **_kwargs: object) -> tuple[int, Path | None]:
        events.append("sync")
        if interrupt_sync:
            raise KeyboardInterrupt
        if write_result > 0:
            raise RuntimeError("simulated sync failure")
        if write_result < 0:
            return 0, None
        return 1, Path("backup.sqlite3")

    monkeypatch.setattr(sync.subprocess, "run", run)
    monkeypatch.setattr(sync, "execute_sync", execute)
    return events


@pytest.mark.parametrize(
    (
        "add_result",
        "write_result",
        "interrupt_sync",
        "remove_result",
        "expected_events",
        "expected_exit",
        "writable",
    ),
    [
        (0, 0, False, 0, ["open", "sync", "close"], 0, False),
        (1, 0, False, 0, ["open"], 1, False),
        (0, 7, False, 0, ["open", "sync", "close"], 1, False),
        (0, 0, True, 0, ["open", "sync", "close"], 130, False),
        (0, 0, False, 1, ["open", "sync", "close"], 1, True),
        (0, -1, False, 0, ["open", "sync", "close"], 1, False),
    ],
)
def test_owner_sync_always_attempts_close_after_permission_opens(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    add_result: int,
    write_result: int,
    interrupt_sync: bool,
    remove_result: int,
    expected_events: list[str],
    expected_exit: int,
    writable: bool,
) -> None:
    project, target = _owner_sync_project(tmp_path)
    events = _owner_sync_mocks(
        monkeypatch,
        add_result=add_result,
        write_result=write_result,
        interrupt_sync=interrupt_sync,
        remove_result=remove_result,
    )

    result = sync.owner_sync(project, target)

    registry = json.loads((target.parent / "database-locations.json").read_text())
    assert events == expected_events
    assert ("lottolab.db" in registry["writable_databases"]) is writable
    assert result == expected_exit
    if remove_result:
        assert "db-registry remove-writable lottolab.db" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("queue", "writable", "message"),
    [
        (
            {"active_runs": [{"pid": 8}], "uncertain_runs": [], "batch_recovery": None},
            False,
            "匯入正在執行",
        ),
        (
            {
                "active_runs": [],
                "uncertain_runs": [],
                "batch_recovery": {"blocks_import": True, "marker": "MERGE_PENDING.json"},
            },
            False,
            "待整批檢查",
        ),
        ({"active_runs": [], "uncertain_runs": [], "batch_recovery": None}, True, "原本已開啟"),
    ],
)
def testowner_sync_precheck_rejects_before_preview_or_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    queue: dict[str, object],
    writable: bool,
    message: str,
) -> None:
    project, target = _owner_sync_project(tmp_path)
    if writable:
        (target.parent / "database-locations.json").write_text(
            '{"writable_databases": ["lottolab.db"]}\n', encoding="utf-8"
        )
    def snapshot(_root: Path) -> dict[str, Any]:
        return cast(dict[str, Any], queue)

    def fail_plan(*_args: object, **_kwargs: object) -> object:
        pytest.fail("preview started")

    monkeypatch.setattr(sync, "import_queue_status", snapshot)
    monkeypatch.setattr(
        sync,
        "_official_sync_plan",
        fail_plan,
    )

    reason = sync.owner_sync_precheck(project, target)

    assert reason is not None and message in reason


def test_database_latest_period_uses_integer_order_without_experiment_cap(tmp_path: Path) -> None:
    target = tmp_path / "lottolab.db"
    with sqlite3.connect(target) as connection:
        connection.execute(
            "CREATE TABLE draws (lottery_type TEXT, draw_number TEXT, draw_date TEXT)"
        )
        connection.executemany(
            "INSERT INTO draws VALUES (?, ?, ?)",
            [("DAILY_539", "99000261", "2010-01-01"),
             ("DAILY_539", "115000310", "2026-12-20")],
        )

    selection_end = int(load_boundaries()["DAILY_539"]["selection_end"])
    assert int("115000310") > selection_end
    assert sync.database_latest_by_game(target)["DAILY_539"] == ("115000310", "2026-12-20")


def test_owner_sync_with_no_new_draws_does_not_change_registry_or_changelog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project, target = _owner_sync_project(tmp_path)
    registry = target.parent / "database-locations.json"
    changelog = target.parent / "REGISTRY_CHANGELOG.jsonl"
    before_registry = registry.read_bytes()
    before_changelog = changelog.read_bytes() if changelog.exists() else None
    def snapshot(_root: Path) -> dict[str, Any]:
        return {"active_runs": [], "uncertain_runs": [], "batch_recovery": None}

    def latest(*_args: object) -> dict[str, tuple[str, str]]:
        return {}

    def plan(*_args: object, **_kwargs: object) -> tuple[dict[tuple[str, str], Draw], str]:
        return {}, "b" * 64

    def report(*_args: object) -> None:
        return None

    def fail_run(*_args: object, **_kwargs: object) -> object:
        pytest.fail("permission command ran")

    monkeypatch.setattr(sync, "import_queue_status", snapshot)
    monkeypatch.setattr(sync, "database_latest_by_game", latest)
    monkeypatch.setattr(
        sync,
        "_official_sync_plan",
        plan,
    )
    monkeypatch.setattr(sync, "_report_official_sync", report)
    monkeypatch.setattr(
        sync.subprocess,
        "run",
        fail_run,
    )

    result = sync.owner_sync(project, target)

    assert result == 0
    assert registry.read_bytes() == before_registry
    assert (changelog.read_bytes() if changelog.exists() else None) == before_changelog
    assert "沒有新開獎" in capsys.readouterr().out


def test_owner_sync_records_open_and_close_and_appends_only_preview_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    database_directory = project / "data" / "databases"
    database_directory.mkdir(parents=True, mode=0o700)
    database_directory.chmod(0o700)
    target = _target(database_directory)
    registry_path = database_directory / "database-locations.json"
    registry_path.write_text(
        json.dumps(
            {
                "version": 1,
                "read_databases": {"LOTTOLAB_TEST_DB": "lottolab.db"},
                "writable_databases": [],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    registry_hash = hashlib.sha256(registry_path.read_bytes()).hexdigest()
    changelog = database_directory / "REGISTRY_CHANGELOG.jsonl"
    changelog.write_text(
        json.dumps(
            {
                "time_utc": "2026-12-29T00:00:00Z",
                "task_id": "initial",
                "file": "database-locations.json",
                "operation": "backfill",
                "before_sha256": "0" * 64,
                "after_sha256": registry_hash,
                "authorization_path": "/tmp/initial",
                "tool": None,
                "status": "RECORDED",
                "evidence": [],
                "note": "initial test registry",
            },
            separators=(",", ":"),
        )
        + "\n",
        encoding="utf-8",
    )
    source = {("DAILY_539", "115000301"): Draw("2026-12-09", (1, 2, 3, 4, 5), ())}
    def snapshot(_root: Path) -> dict[str, Any]:
        return {"active_runs": [], "uncertain_runs": [], "batch_recovery": None}

    def plan(*_args: object, **_kwargs: object) -> tuple[dict[tuple[str, str], Draw], str]:
        return source, "c" * 64

    def report(*_args: object) -> None:
        return None

    monkeypatch.setattr(sync, "import_queue_status", snapshot)
    monkeypatch.setattr(sync, "_official_sync_plan", plan)
    monkeypatch.setattr(sync, "_report_official_sync", report)
    def approve_prompt(_prompt: str) -> str:
        return "y"

    def no_tool_info(_root: Path) -> None:
        return None

    monkeypatch.setattr(registry, "_stdin_is_interactive", cast(Any, lambda: True))
    monkeypatch.setattr(registry, "_read_terminal_confirmation", approve_prompt)
    monkeypatch.setattr(registry, "_tool_info", no_tool_info)
    monkeypatch.setattr(sync, "confirm_interactively", approve_prompt)
    with sqlite3.connect(f"file:{target}?mode=ro", uri=True) as connection:
        raw_before = connection.execute(
            "SELECT lottery_type,draw_number,draw_date,main_numbers_json,special_numbers_json "
            "FROM draws"
        ).fetchall()
    before_rows = {
        (str(row[0]), str(row[1])): tuple(str(value) for value in row[2:])
        for row in raw_before
    }
    calls: list[str] = []
    real_subprocess_run = subprocess.run
    real_execute_sync = sync.execute_sync

    def execute_sync(*args: object, **kwargs: object) -> tuple[int, Path | None]:
        calls.append("sync")
        return cast(Any, real_execute_sync)(*args, **kwargs)

    def run(
        command: list[str], *, cwd: Path, check: bool, **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        if kwargs:
            return cast(Any, real_subprocess_run)(
                command, cwd=cwd, check=check, **kwargs
            )
        assert check is False
        if "add-writable" in command:
            calls.append("open")
            registry.add_writable(cwd, "lottolab.db", task_id="draw-sync-test", repository_root=cwd)
            return subprocess.CompletedProcess(command, 0)
        if "remove-writable" in command:
            calls.append("close")
            registry.remove_writable(
                cwd, "lottolab.db", task_id="draw-sync-test", repository_root=cwd
            )
            return subprocess.CompletedProcess(command, 0)
        raise AssertionError(f"unexpected subprocess command: {command}")

    monkeypatch.setattr(sync.subprocess, "run", run)
    monkeypatch.setattr(sync, "execute_sync", execute_sync)

    assert sync.owner_sync(project, target) == 0
    assert calls == ["open", "sync", "close"]
    assert registry.verify_registry(project).status == "OK"
    log_rows = [json.loads(line) for line in changelog.read_text(encoding="utf-8").splitlines()]
    assert [row["operation"] for row in log_rows[-2:]] == ["add", "remove"]
    after_document = json.loads(registry_path.read_text(encoding="utf-8"))
    assert after_document["writable_databases"] == []
    with sqlite3.connect(f"file:{target}?mode=ro", uri=True) as connection:
        raw_after = connection.execute(
            "SELECT lottery_type,draw_number,draw_date,main_numbers_json,special_numbers_json "
            "FROM draws"
        ).fetchall()
    rows_after = {
        (str(row[0]), str(row[1])): tuple(str(value) for value in row[2:])
        for row in raw_after
    }
    assert len(rows_after) - len(before_rows) == len(source)
    assert all(rows_after[key] == value for key, value in before_rows.items())
    assert ("DAILY_539", "115000301") in rows_after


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
