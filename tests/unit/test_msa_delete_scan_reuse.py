from __future__ import annotations

import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from tools import msa_delete


class SyntheticRunner:
    def __init__(
        self,
        stdout_values: list[str],
        *,
        grep_returncodes: list[int] | None = None,
    ) -> None:
        self.stdout_values = stdout_values
        self.grep_returncodes = grep_returncodes or [0] * len(stdout_values)
        self.calls: list[list[str]] = []
        self.grep_index = 0

    def __call__(
        self, argv: list[str], *, cwd: Path | None = None, timeout: int = 30
    ) -> subprocess.CompletedProcess[str]:
        del cwd, timeout
        self.calls.append(argv)
        if "grep" in argv:
            index = min(self.grep_index, len(self.stdout_values) - 1)
            self.grep_index += 1
            return subprocess.CompletedProcess(
                argv,
                self.grep_returncodes[index],
                self.stdout_values[index],
                "synthetic grep failure" if self.grep_returncodes[index] not in (0, 1) else "",
            )
        if argv[:2] == ["crontab", "-l"]:
            return subprocess.CompletedProcess(argv, 1, "", "no crontab for synthetic user")
        return subprocess.CompletedProcess(argv, 0, "", "")


def _manager(
    tmp_path: Path,
    outputs: list[str],
    *,
    grep_returncodes: list[int] | None = None,
) -> tuple[msa_delete.DeleteManager, SyntheticRunner]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    repo = tmp_path / "repo"
    main_checkout = tmp_path / "main"
    home = tmp_path / "home"
    repo.mkdir()
    main_checkout.mkdir()
    home.mkdir()
    protected_file = repo / "protected_paths.txt"
    protected_file.write_text("# synthetic fixture\n", encoding="utf-8")
    runner = SyntheticRunner(outputs, grep_returncodes=grep_returncodes)
    runtime = msa_delete.Runtime(
        repo=repo,
        protected_file=protected_file,
        home=home,
        trash=tmp_path / "trash",
        log_root=tmp_path / "log",
        main_checkout=main_checkout,
        command_runner=runner,
    )
    return msa_delete.DeleteManager(runtime), runner


def test_same_grep_output_reuses_parse_but_runs_grep_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = 'tools/sample.py:1: CONFIG_PATH = "/tmp/synthetic-protected"\n'
    manager, runner = _manager(tmp_path, [output, output])
    parser = msa_delete._paths_in_text  # pyright: ignore[reportPrivateUsage]
    parsed: list[tuple[str, Path]] = []

    def count_parse(text: str, home: Path) -> list[Path]:
        parsed.append((text, home))
        return parser(text, home)

    monkeypatch.setattr(msa_delete, "_paths_in_text", count_parse)

    first = manager._product_references("origin/main")  # pyright: ignore[reportPrivateUsage]
    second = manager._product_references("origin/main")  # pyright: ignore[reportPrivateUsage]

    assert second == first
    assert len(parsed) == 1
    assert sum("grep" in call for call in runner.calls) == 2
    assert manager._product_reference_cache_hits == 1  # pyright: ignore[reportPrivateUsage]


def test_one_byte_output_change_reparses_and_returns_new_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first_output = 'tools/sample.py:1: "/tmp/protected-a"\n'
    second_output = 'tools/sample.py:1: "/tmp/protected-b"\n'
    assert (
        sum(a != b for a, b in zip(first_output.encode(), second_output.encode(), strict=True)) == 1
    )
    manager, runner = _manager(tmp_path, [first_output, second_output])
    parser = msa_delete._paths_in_text  # pyright: ignore[reportPrivateUsage]
    parsed: list[str] = []

    def count_parse(text: str, home: Path) -> list[Path]:
        parsed.append(text)
        return parser(text, home)

    monkeypatch.setattr(msa_delete, "_paths_in_text", count_parse)

    first = manager._product_references("origin/main")  # pyright: ignore[reportPrivateUsage]
    second = manager._product_references("origin/main")  # pyright: ignore[reportPrivateUsage]

    assert first[0].path == Path("/tmp/protected-a")
    assert second[0].path == Path("/tmp/protected-b")
    assert len(parsed) == 2
    assert sum("grep" in call for call in runner.calls) == 2


def test_home_and_main_checkout_alias_changes_force_reparse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = 'tools/sample.py:1: "~/synthetic-path"\n'
    manager, _ = _manager(tmp_path, [output] * 4)
    parser = msa_delete._paths_in_text  # pyright: ignore[reportPrivateUsage]
    parsed: list[tuple[str, Path]] = []

    def count_parse(text: str, home: Path) -> list[Path]:
        parsed.append((text, home))
        return parser(text, home)

    monkeypatch.setattr(msa_delete, "_paths_in_text", count_parse)
    original_home = manager.runtime.home
    first = manager._product_references("origin/main")  # pyright: ignore[reportPrivateUsage]

    alternate_home = tmp_path / "alternate-home"
    alternate_home.mkdir()
    manager.runtime = replace(manager.runtime, home=alternate_home)
    home_changed = manager._product_references("origin/main")  # pyright: ignore[reportPrivateUsage]

    main_checkout = tmp_path / "main"
    scratch_reference = main_checkout / ".task-data" / "_scratch"
    output_with_scratch_reference = f'tools/sample.py:1: "{scratch_reference}"\n'
    manager.runtime = replace(manager.runtime, main_checkout=tmp_path / "other-main")
    manager.command_runner = SyntheticRunner(
        [output_with_scratch_reference, output_with_scratch_reference]
    )
    manager._product_references("origin/main")  # pyright: ignore[reportPrivateUsage]
    manager.runtime = replace(manager.runtime, main_checkout=main_checkout)
    alias_changed = manager._product_references("origin/main")  # pyright: ignore[reportPrivateUsage]

    assert first[0].path == original_home / "synthetic-path"
    assert home_changed[0].path == alternate_home / "synthetic-path"
    assert alias_changed[0].container
    assert len(parsed) == 4


def test_grep_failure_is_never_cached(tmp_path: Path) -> None:
    manager, runner = _manager(
        tmp_path,
        ["", ""],
        grep_returncodes=[2, 2],
    )

    for _ in range(2):
        with pytest.raises(RuntimeError, match="synthetic grep failure"):
            manager._product_references("origin/main")  # pyright: ignore[reportPrivateUsage]

    assert sum("grep" in call for call in runner.calls) == 2
    assert not manager._product_reference_cache  # pyright: ignore[reportPrivateUsage]


def test_reuse_and_forced_parse_produce_equal_decisions(tmp_path: Path) -> None:
    target = tmp_path / "target.txt"
    protected = target
    output = f'tools/sample.py:1: "{protected}"\n'
    reuse_manager, _ = _manager(tmp_path / "reuse", [output] * 4)
    target.write_text("synthetic target\n", encoding="utf-8")

    reuse_manager.evaluate(str(target))
    reused_decision = reuse_manager.evaluate(str(target))

    forced_manager, _ = _manager(tmp_path / "forced", [output] * 4)
    forced_manager._product_reference_cache_enabled = False  # pyright: ignore[reportPrivateUsage]
    forced_manager.evaluate(str(target))
    forced_decision = forced_manager.evaluate(str(target))

    assert reused_decision == forced_decision
    assert not reused_decision.allowed
    assert "src/lottolab or tools" in reused_decision.reason


def test_cache_is_bounded_when_parsed_entry_exceeds_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = 'tools/sample.py:1: "/tmp/synthetic-protected"\n'
    manager, runner = _manager(tmp_path, [output, output])
    monkeypatch.setattr(msa_delete, "_PRODUCT_REFERENCE_CACHE_MAX_TOTAL_BYTES", 0)

    manager._product_references("origin/main")  # pyright: ignore[reportPrivateUsage]
    manager._product_references("origin/main")  # pyright: ignore[reportPrivateUsage]

    assert manager._product_reference_cache_bytes == 0  # pyright: ignore[reportPrivateUsage]
    assert not manager._product_reference_cache  # pyright: ignore[reportPrivateUsage]
    assert sum("grep" in call for call in runner.calls) == 2


def test_origin_and_worktree_sources_keep_separate_cache_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = 'tools/sample.py:1: "/tmp/synthetic-protected"\n'
    manager, _ = _manager(tmp_path, [output, output])
    parser = msa_delete._paths_in_text  # pyright: ignore[reportPrivateUsage]
    parsed: list[str] = []

    def count_parse(text: str, home: Path) -> list[Path]:
        parsed.append(text)
        return parser(text, home)

    monkeypatch.setattr(msa_delete, "_paths_in_text", count_parse)

    manager._product_references("origin/main")  # pyright: ignore[reportPrivateUsage]
    manager._product_references(None)  # pyright: ignore[reportPrivateUsage]

    assert len(parsed) == 2
    assert set(manager._product_reference_cache) == {"origin", "worktree"}  # pyright: ignore[reportPrivateUsage]
