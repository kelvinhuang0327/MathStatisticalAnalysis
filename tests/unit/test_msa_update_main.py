from __future__ import annotations

import io
import shutil
import subprocess
from pathlib import Path

import pytest
from tools import msa_update_main

ROOT = Path(__file__).resolve().parents[2]
UPDATE_MAIN_SOURCE = ROOT / "tools" / "msa_update_main.py"
PROCESS_LINE = "pid=123 type=python cwd=/synthetic/main command=python worker.py"
SOURCE_UNCHANGED = "src/ 未改動：列出的程序不會載入新的 lottolab 程式碼"  # noqa: RUF001
SOURCE_CHANGED = "src/ 有 1 個檔案改動：背景程序之後若載入新模組，可能混用新舊程式碼"  # noqa: RUF001


class InteractiveStringIO(io.StringIO):
    def isatty(self) -> bool:
        return True


@pytest.fixture(autouse=True)
def isolate_git_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("GIT_CONFIG_COUNT", raising=False)
    monkeypatch.delenv("GIT_CONFIG_PARAMETERS", raising=False)


def git(*args: str, cwd: Path) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


def init_repo(tmp_path: Path) -> tuple[Path, Path]:
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    primary = tmp_path / "primary"
    git("init", "--bare", "-b", "main", str(origin), cwd=tmp_path)
    git("init", "-b", "main", str(seed), cwd=tmp_path)
    (seed / "tools").mkdir()
    shutil.copyfile(UPDATE_MAIN_SOURCE, seed / "tools" / "msa_update_main.py")
    (seed / "tracked.txt").write_text("base\n", encoding="utf-8")
    git("config", "user.name", "synthetic", cwd=seed)
    git("config", "user.email", "synthetic@example.invalid", cwd=seed)
    git("add", ".", cwd=seed)
    git("commit", "-m", "base", cwd=seed)
    git("remote", "add", "origin", str(origin), cwd=seed)
    git("push", "-u", "origin", "HEAD:refs/heads/main", cwd=seed)
    git("clone", str(origin), str(primary), cwd=tmp_path)
    return primary, seed


def advance_origin(seed: Path, files: dict[str, str], *, message: str) -> None:
    for filename, contents in files.items():
        target = seed / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(contents, encoding="utf-8")
    git("add", ".", cwd=seed)
    git("commit", "-m", message, cwd=seed)
    git("push", "origin", "HEAD:refs/heads/main", cwd=seed)


def install_process_detector(monkeypatch: pytest.MonkeyPatch) -> None:
    def processes(_main_checkout: Path) -> list[str]:
        return [PROCESS_LINE]

    monkeypatch.setattr(msa_update_main, "list_relevant_processes", processes)


def run_update(
    primary: Path, stdin: io.StringIO, stdout: io.StringIO
) -> int:
    return msa_update_main.main(
        script_path=primary / "tools" / "msa_update_main.py",
        stdin=stdin,
        stdout=stdout,
    )


def test_tools_only_update_prints_no_source_risk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary, seed = init_repo(tmp_path)
    advance_origin(seed, {"tools/new_helper.py": "helper\n"}, message="tools update")
    git("fetch", "origin", cwd=primary)
    install_process_detector(monkeypatch)
    output = InteractiveStringIO()

    result = run_update(primary, InteractiveStringIO("y\n"), output)

    assert result == 0
    assert "commits=1 changed_files=1" in output.getvalue()
    assert "  src/: 0" in output.getvalue()
    assert "  tools/: 1" in output.getvalue()
    assert SOURCE_UNCHANGED in output.getvalue()


def test_src_update_lists_files_and_warns_about_mixed_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary, seed = init_repo(tmp_path)
    advance_origin(
        seed,
        {"src/lottolab/new_module.py": "value = 1\n", "README.md": "updated\n"},
        message="source and root update",
    )
    git("fetch", "origin", cwd=primary)
    install_process_detector(monkeypatch)
    output = InteractiveStringIO()

    result = run_update(primary, InteractiveStringIO("y\n"), output)

    assert result == 0
    assert "commits=1 changed_files=2" in output.getvalue()
    assert "  src/: 1" in output.getvalue()
    assert "  其他: 1" in output.getvalue()
    assert "    src/lottolab/new_module.py" in output.getvalue()
    assert "    README.md" in output.getvalue()
    assert SOURCE_CHANGED in output.getvalue()


def test_zero_behind_commits_keeps_confirmation_without_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary, _seed = init_repo(tmp_path)
    install_process_detector(monkeypatch)
    output = InteractiveStringIO()

    result = run_update(primary, InteractiveStringIO("y\n"), output)

    assert result == 0
    assert "Processes using the main checkout:" in output.getvalue()
    assert "Continue with fast-forward? [y/N]" in output.getvalue()
    assert "Pending origin/main updates:" not in output.getvalue()
    assert "src/ 未改動" not in output.getvalue()


def test_process_with_non_tty_still_refuses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    primary, seed = init_repo(tmp_path)
    advance_origin(seed, {"tools/change.py": "change\n"}, message="tools update")
    git("fetch", "origin", cwd=primary)
    install_process_detector(monkeypatch)
    output = io.StringIO()

    result = run_update(primary, io.StringIO("y\n"), output)

    captured = capsys.readouterr()
    assert result == 1
    assert PROCESS_LINE in output.getvalue()
    assert SOURCE_UNCHANGED in output.getvalue()
    assert "interactive terminal is required" in captured.err


def test_fetch_advance_reprints_summary_and_asks_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary, seed = init_repo(tmp_path)
    advance_origin(seed, {"tools/known.py": "known\n"}, message="known update")
    git("fetch", "origin", cwd=primary)
    advance_origin(
        seed,
        {"src/lottolab/fetched.py": "fetched = True\n"},
        message="fetched source update",
    )
    install_process_detector(monkeypatch)
    output = InteractiveStringIO()

    result = run_update(primary, InteractiveStringIO("y\ny\n"), output)

    rendered = output.getvalue()
    assert result == 0
    assert rendered.count("Continue with fast-forward? [y/N]") == 2
    assert rendered.count("Pending origin/main updates:") == 2
    assert "commits=1 changed_files=1" in rendered
    assert "commits=2 changed_files=2" in rendered
    assert SOURCE_UNCHANGED in rendered
    assert SOURCE_CHANGED in rendered
    assert "    src/lottolab/fetched.py" in rendered
