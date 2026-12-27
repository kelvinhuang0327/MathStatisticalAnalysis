from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from tools import msa_worktree_count


def _main_head() -> str:
    return "a" * 40


def _new_calls() -> list[tuple[list[str], Path, int]]:
    return []


def _attached(path: str, head: str, branch: str) -> list[bytes]:
    return [
        f"worktree {path}".encode(),
        f"HEAD {head}".encode(),
        f"branch refs/heads/{branch}".encode(),
    ]


def _fixture_porcelain() -> bytes:
    records = [
        _attached("/workspace/repo", _main_head(), "main"),
        _attached(
            "/workspace/repo/.task-data/task with spaces", "b" * 40, "feature/internal"
        ),
        [
            b"worktree /workspace/.task-worktrees/detached outside",
            f"HEAD {'c' * 40}".encode(),
            b"detached",
            b"locked held for review",
            b"prunable missing worktree directory",
        ],
        [b"worktree /opt/external-bare", b"bare"],
    ]
    return b"\0\0".join(b"\0".join(record) for record in records) + b"\0\0"


@dataclass
class FakeGit:
    porcelain: bytes = field(default_factory=_fixture_porcelain)
    repo: Path = Path("/workspace/repo")
    calls: list[tuple[list[str], Path, int]] = field(default_factory=_new_calls)
    worktree_returncode: int = 0
    worktree_stderr: bytes = b""

    def __call__(
        self, argv: list[str], *, cwd: Path, timeout: int
    ) -> subprocess.CompletedProcess[bytes]:
        self.calls.append((argv, cwd, timeout))
        if argv[-3:] == ["rev-parse", "--path-format=absolute", "--git-common-dir"]:
            return subprocess.CompletedProcess(argv, 0, os_bytes(self.repo / ".git"), b"")
        if argv[-4:] == ["worktree", "list", "--porcelain", "-z"]:
            return subprocess.CompletedProcess(
                argv, self.worktree_returncode, self.porcelain, self.worktree_stderr
            )
        raise AssertionError(f"unexpected command: {argv}")


def os_bytes(value: Path) -> bytes:
    return str(value).encode()


def _worktree_calls(fake: FakeGit) -> list[list[str]]:
    return [
        argv
        for argv, _, _ in fake.calls
        if argv[-4:] == ["worktree", "list", "--porcelain", "-z"]
    ]


def test_parse_porcelain_keeps_flags_and_paths_without_stat_calls() -> None:
    rows = msa_worktree_count.parse_porcelain(_fixture_porcelain())

    assert len(rows) == 4
    assert rows[1]["path"] == "/workspace/repo/.task-data/task with spaces"
    assert rows[1]["branch"] == "feature/internal"
    assert rows[2]["detached"] is True
    assert rows[2]["locked"] is True
    assert rows[2]["prunable"] is True
    assert rows[3]["bare"] is True
    assert rows[3]["head"] is None


def test_collect_report_uses_one_porcelain_capture_and_mutually_exclusive_locations() -> None:
    fake = FakeGit()

    report = msa_worktree_count.collect_report(Path("/workspace/repo"), command_runner=fake)

    assert len(_worktree_calls(fake)) == 1
    assert len(fake.calls) == 2
    assert report["total_worktrees"] == 4
    assert report["location_groups"] == {
        "main_checkout": 1,
        "inside_main_checkout": 1,
        "external": 2,
    }
    location_counts = cast(dict[str, int], report["location_counts"])
    assert sum(location_counts.values()) == report["total_worktrees"]
    assert report["flags"] == {"detached": 1, "locked": 1, "prunable": 1, "bare": 1}
    assert report["target"] == 102
    assert report["target_status"] == {
        "at_or_below_target": True,
        "over_target_by": 0,
        "remaining_to_target": 98,
    }


def test_json_previous_snapshot_reports_total_and_location_deltas(
    tmp_path: Path, capsys: Any
) -> None:
    previous = tmp_path / "previous.json"
    previous.write_text(
        json.dumps(
            {
                "schema": "msa-worktree-count/1",
                "observed_at_utc": "2026-12-26T10:00:00Z",
                    "repository_root": "/workspace/repo",
                "total_worktrees": 3,
                "location_counts": {
                    "main_checkout": 1,
                    "inside_main_checkout/.task-data": 1,
                    "external/old-worktrees": 1,
                },
            }
        ),
        encoding="utf-8",
    )
    fake = FakeGit()

    exit_code = msa_worktree_count.main(
        ["--json", "--target", "3", "--previous-snapshot", str(previous)],
        command_runner=fake,
        cwd=Path("/workspace/repo"),
    )

    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert exit_code == 0
    assert captured.err == ""
    assert report["total_worktrees"] == 4
    assert report["target_status"] == {
        "at_or_below_target": False,
        "over_target_by": 1,
        "remaining_to_target": 0,
    }
    assert report["delta"]["total_worktrees"] == 1
    assert report["delta"]["location_groups"] == {
        "main_checkout": 0,
        "inside_main_checkout": 0,
        "external": 1,
    }
    assert report["delta"]["location_counts"]["external/old-worktrees"] == -1
    assert report["delta"]["location_counts"]["external/.task-worktrees"] == 1
    assert len(_worktree_calls(fake)) == 1


def test_target_is_advisory_and_has_no_implicit_global_ceiling() -> None:
    report = msa_worktree_count.collect_report(
        Path("/workspace/repo"), target=10_000, command_runner=FakeGit()
    )

    assert report["target"] == 10_000
    target_status = cast(dict[str, object], report["target_status"])
    assert target_status["remaining_to_target"] == 9_996


def test_invalid_previous_snapshot_fails_with_no_partial_stdout(
    tmp_path: Path, capsys: Any
) -> None:
    previous = tmp_path / "invalid.json"
    previous.write_text("{broken", encoding="utf-8")
    fake = FakeGit()

    exit_code = msa_worktree_count.main(
        ["--json", "--previous", str(previous)],
        command_runner=fake,
        cwd=Path("/workspace/repo"),
    )

    captured = capsys.readouterr()
    assert exit_code == 2
    assert captured.out == ""
    assert "cannot read previous snapshot" in captured.err
    assert len(_worktree_calls(fake)) == 1


def test_command_failure_is_explicit_and_does_not_emit_a_partial_report(
    capsys: Any,
) -> None:
    fake = FakeGit(worktree_returncode=128, worktree_stderr=b"fatal: worktree list failed")

    exit_code = msa_worktree_count.main(
        ["--json"], command_runner=fake, cwd=Path("/workspace/repo")
    )

    captured = capsys.readouterr()
    assert exit_code == 2
    assert captured.out == ""
    assert "command failed (128)" in captured.err
    assert "fatal: worktree list failed" in captured.err
    assert len(_worktree_calls(fake)) == 1


def test_malformed_porcelain_fails_closed() -> None:
    for data in (
        b"worktree relative\0HEAD abc\0\0",
        b"worktree /repo\0HEAD abc\0HEAD def\0\0",
        b"worktree /repo\0HEAD abc\0future-field x\0\0",
        b"HEAD abc\0\0",
    ):
        try:
            msa_worktree_count.parse_porcelain(data)
        except ValueError:
            pass
        else:
            raise AssertionError(f"malformed porcelain was accepted: {data!r}")


def test_default_human_output_contains_target_locations_and_flags(capsys: Any) -> None:
    exit_code = msa_worktree_count.main(
        [], command_runner=FakeGit(), cwd=Path("/workspace/repo")
    )

    captured = capsys.readouterr()
    assert exit_code == 0
    assert "Worktrees: 4" in captured.out
    assert "Target: <= 102" in captured.out
    assert "external=2" in captured.out
    assert "prunable=1" in captured.out
    assert captured.err == ""


def test_negative_target_is_rejected_by_argparse(capsys: Any) -> None:
    try:
        msa_worktree_count.main(
            ["--target", "-1"], command_runner=FakeGit(), cwd=Path("/workspace/repo")
        )
    except SystemExit as exc:
        assert exc.code == 2
    else:
        raise AssertionError("negative target was accepted")
    assert "nonnegative integer" in capsys.readouterr().err
