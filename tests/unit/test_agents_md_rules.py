# ruff: noqa: RUF001 -- the quoted rules use full-width punctuation.
"""AGENTS.md may be shortened, but its safety rules and moved details must survive."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from tools.ci_agents_md_growth import LIMIT_BYTES, growth_error, main

ROOT = Path(__file__).resolve().parents[2]

# Rules that protect data, honest results, or the Owner's say. Removing
# or rewording one needs the Owner's explicit approval, not just a shorter file.
SAFETY_RULES = (
    "只照 v3 自己的 `AGENTS.md`",
    "碰到舊專案的檔案時，下面的護欄仍然有效",
    # data honesty
    "每一期都不能用到未來資料",
    "只跑短期或中期時要標明範圍，不能宣稱全期都有優勢。沒有增益也要寫回正式回測庫。",
    # the Owner decides
    "對話不能自己合併 PR、不能 push 到 main、不能開 auto-merge。",
    "任何對話不得撤銷 Owner 的手動變更，也不得批次修改其他對話的 PR。",
    "`/goal` 或任何自動續跑，都不算 Owner 的指示。",
    # guardrail 1: official database
    "1. **寫正式庫**：只能用 `tools/msa_merge.py --source <專案暫存 DB 路徑>`；"
    "對話準備資料，Owner 在終端機輸入 `y` 確認後執行。",
    "使用 `--take-over-lineage` 時，入庫前會自動拒絕會使目前有名次策略失去名次的接替；",
    "整批檢查通過前，任何一份都不算完成，也不可刪除來源檔",
    "不要手動刪租約檔。",
    "開獎資料寫進 `data/databases/lottolab.db` 只能用 `tools/msa_sync_draws.py`",
    "`db-registry add-writable`（Owner 在終端機輸入 `y`）",
    # guardrail 2: deletion
    "2. **刪檔、移除 worktree**：用 `tools/msa_delete.py <絕對路徑或 launchd label>` "
    "預設只預覽；加 `--execute` 後由 Owner 在終端機輸入 `y` 才執行。",
    "有未提交或未推送改動的 worktree，用 `tools/msa_worktree_salvage.py` 先保存再移除",
    "以下路徑一律不動：正式排程 launchd `com.lottolab.b649-goalc-r1` 和它的 worktree "
    "`B649_PRODUCTION_56c9715c…`、`~/Library/Application Support/LottoLab/`、",
    "/.task-data/*_OPERATIONAL_PREDICTION_LOOP_R1/`、"
    "產品程式有引用的專案外路徑、`data/` 和所有備份。",
    "主 checkout 不准執行 `git clean -x` 或 `git clean -X`。",
    # guardrail 3: experiments
    "3. **實驗與正式分開**：實驗結果和正式結果分開存放、分開顯示。",
    # guardrail 4: holdout
    "實驗模式讀不到目前挑選期終點之後的期號。",
    "只有晉升指令 `tools/msa_promote.py` 能讀保留期",
    "k 到 10 就要換新。每次門檻固定為單尾 p < 0.005（0.05 / 10）",
    "晉升只核對在看見任何保留期結果前一起固定的完整 100 期票組",
    "前瞻追蹤只認開獎前就寫好的預測",
    "切換日之前就有的策略，只看切換日之後的前瞻追蹤。",
    # frozen baselines
    "未經 Owner 明示，不得修改測試釘住的凍結基準雜湊、挑選期終點、保留期邊界、"
    "統計門檻或安全護欄；測試失敗時修程式，不改這些斷言。",
    "正式庫放在主 checkout 的 `data/`，只有 G1 可以寫。",
)

# Details that left AGENTS.md on 2026-12-29 and now live in the tool's own help.
HELP_DETAILS: dict[tuple[str, ...], tuple[str, ...]] = {
    ("msa_heavy_submit.py", "submit"): ("exit 78", "--resumable", "kill -STOP", "below 40%"),
    ("msa_space_lease.py",): ("every 10 minutes", "exits 4", "exits 5", "release"),
    ("msa_import_queue.py",): ("one y", "integrity_check", "complete-batch-check"),
    ("msa_stage_superseded.py",): ("payload_json", "execution_version", "engine_version"),
    ("msa_stage_compress.py",): ("full size", "current user's processes"),
}


@pytest.mark.parametrize("rule", SAFETY_RULES)
def test_safety_rule_is_still_in_agents_md(rule: str) -> None:
    text = (ROOT / "AGENTS.md").read_text(encoding="utf-8")

    assert rule in text, "安全條文不可刪改；要改需 Owner 明示同意"


@pytest.mark.parametrize("command", HELP_DETAILS, ids=" ".join)
def test_tool_help_explains_what_agents_md_no_longer_does(command: tuple[str, ...]) -> None:
    name, *action = command
    result = subprocess.run(
        [sys.executable, "-B", str(ROOT / "tools" / name), *action, "--help"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )

    assert result.returncode == 0, result.stderr
    shown = " ".join(result.stdout.split())
    assert [detail for detail in HELP_DETAILS[command] if detail not in shown] == []


@pytest.mark.parametrize(
    ("before", "after", "refused"),
    [
        (LIMIT_BYTES - 500, LIMIT_BYTES, False),  # growth up to the limit
        (LIMIT_BYTES - 500, LIMIT_BYTES + 1, True),  # growth across the limit
        (LIMIT_BYTES + 900, LIMIT_BYTES + 901, True),  # any growth above it
        (LIMIT_BYTES + 900, LIMIT_BYTES + 900, False),  # swapped text, same length
        (LIMIT_BYTES + 900, LIMIT_BYTES + 100, False),  # shorter, though still above it
        (0, LIMIT_BYTES + 1, True),
    ],
)
def test_only_growth_above_the_limit_is_refused(before: int, after: int, refused: bool) -> None:
    assert (growth_error(before, after) is not None) is refused


def _git(repo: Path, *args: str) -> None:
    identity = ["-c", "user.name=T", "-c", "user.email=t@example.invalid"]
    subprocess.run(
        ["git", *identity, "-c", "commit.gpgsign=false", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


def _merge_commit(repo: Path, *, main_size: int, pr_size: int | None) -> None:
    """Build what GitHub checks out: a merge whose first parent is the current main."""
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "AGENTS.md").write_text("r" * main_size, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "main")
    _git(repo, "checkout", "-qb", "pr")
    (repo / "other.txt").write_text("work", encoding="utf-8")
    if pr_size is not None:
        (repo / "AGENTS.md").write_text("r" * pr_size, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "pr")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge", "pr")


def test_pr_that_leaves_the_file_alone_passes_even_when_main_is_too_long(tmp_path: Path) -> None:
    _merge_commit(tmp_path / "r", main_size=LIMIT_BYTES + 5_000, pr_size=None)

    assert main(tmp_path / "r") == 0


def test_pr_that_lengthens_an_over_limit_file_is_refused_with_the_way_out(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _merge_commit(tmp_path / "r", main_size=LIMIT_BYTES + 100, pr_size=LIMIT_BYTES + 300)

    assert main(tmp_path / "r") == 1
    message = capsys.readouterr().out
    assert "至少縮短 200 bytes" in message
    assert "--help" in message


def test_broken_comparison_warns_instead_of_blocking_every_pr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "r").mkdir()
    _git(tmp_path / "r", "init", "-q", "-b", "main")

    assert main(tmp_path / "r") == 0
    assert "::warning::" in capsys.readouterr().out


def test_growth_check_runs_in_the_job_that_blocks_merging() -> None:
    workflow = (ROOT / ".github/workflows/acceptance-title.yml").read_text(encoding="utf-8")

    assert "fetch-depth: 2" in workflow
    assert "run: python3 -B tools/ci_agents_md_growth.py" in workflow
