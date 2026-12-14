"""Read-only report of open PRs whose acceptance tag, Draft and auto-merge state break AGENTS.md.

AGENTS.md (#705, #725): only a PR that changes success rates or the ranking and has
not passed real-data acceptance stays Draft with 「[驗收未完成]」 at the start of its
title. Every other PR is Ready, has no tag, and the Owner turns on auto-merge.

This tool only issues GET requests through ``gh api`` and never changes a PR. PR state
belongs to the conversation that opened the PR and the Owner's manual changes must not be
undone, so the suggested state is advice for that conversation or the Owner only.

Usage::

    python tools/msa_pr_state_report.py [--repo OWNER/NAME] [--all] [--json]
"""

# ruff: noqa: RUF001  (Traditional Chinese output uses full-width punctuation)

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Final, Protocol, cast

DEFAULT_REPO: Final = "kelvinhuang0327/MathStatisticalAnalysis"
ACCEPTANCE_TAG: Final = "[驗收未完成]"
ACCEPTANCE_MARKER: Final = "驗收未完成"
PER_PAGE: Final = 100
# GitHub's pull request files endpoint stops listing after this many files.
FILES_LIST_LIMIT: Final = 3000

READ_ONLY_NOTICE: Final = (
    "唯讀報告：本工具只用 GET 讀取 GitHub，不修改任何 PR。依 AGENTS.md，PR 標題、說明及 "
    "Draft／Ready 狀態只能由開這個 PR 的對話修改，任何對話不得撤銷 Owner 的手動變更；"
    "下列「建議狀態」只供該 PR 的對話或 Owner 參考，本工具不會套用。"
)

# Labels an author can set to declare that a PR changes success rates or the ranking.
AFFECTING_LABELS: Final = frozenset(
    {"affects-ranking", "ranking-change", "success-rate", "改動成功率", "改動排行"}
)

# Words in a file's own name that mark the code computing success rates or the ranking.
_AFFECTING_NAME_WORDS: Final = frozenset(
    {"rank", "ranking", "rankings", "success", "replay", "backtest", "leaderboard"}
)
_AFFECTING_NAME_PARTS: Final = ("strategy_catalog", "layout_catalog", "exact_expectation")
_NON_PRODUCT_PREFIXES: Final = (
    "tests/",
    "docs/",
    ".github/",
    "tools/",
    "contracts/",
    "frontend/tests/",
    "frontend/src/api/generated/",
)
_PRODUCT_CODE_PREFIXES: Final = ("src/lottolab/", "frontend/src/")
_TITLE_HINT: Final = re.compile(r"排行|成功率|ranking|success", re.IGNORECASE)

_ACCEPTANCE_SUBJECT: Final = re.compile(r"真實資料驗收|real[- ]data acceptance", re.IGNORECASE)
_ACCEPTANCE_PASSED: Final = re.compile(r"通過|\bpass(?:ed)?\b", re.IGNORECASE)
_ACCEPTANCE_PENDING: Final = re.compile(
    r"未通過|未完成|未過|尚未|待|not run|\bfail|\bpending\b|\bnot\b", re.IGNORECASE
)

# Only these endpoints may be read; each is a GET-only listing.
_ALLOWED_PATH: Final = re.compile(
    r"^repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pulls(?:/[0-9]+/files)?"
    r"(?:\?[A-Za-z0-9_=&.-]*)?$"
)

CommandRunner = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]


class GitHubReader(Protocol):
    """The only GitHub access this tool has: a GET of one REST path."""

    def get(self, path: str) -> object: ...


def gh_get_argv(path: str) -> list[str]:
    """Build the ``gh api`` argv for a GET; refuse any path outside the allow-list."""
    if not _ALLOWED_PATH.fullmatch(path):
        raise ValueError(f"refusing to read a path outside the PR listing endpoints: {path!r}")
    # No -f/-F/--input: any of them would turn the request into a POST.
    return ["gh", "api", "--method", "GET", "-H", "Accept: application/vnd.github+json", path]


def _default_runner(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(argv), capture_output=True, text=True, check=False, timeout=120)


class GhApiReader:
    """GitHub reader backed by ``gh api --method GET``."""

    def __init__(self, runner: CommandRunner = _default_runner) -> None:
        self._runner = runner

    def get(self, path: str) -> object:
        result = self._runner(gh_get_argv(path))
        if result.returncode != 0:
            raise RuntimeError(f"gh api GET {path} failed: {result.stderr.strip()}")
        try:
            return cast(object, json.loads(result.stdout))
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"gh api GET {path} returned invalid JSON: {exc}") from exc


@dataclass(frozen=True)
class PullRequest:
    number: int
    title: str
    draft: bool
    auto_merge: bool
    labels: tuple[str, ...]
    body: str
    url: str


@dataclass(frozen=True)
class ChangedFile:
    path: str
    status: str


@dataclass(frozen=True)
class Impact:
    affects: bool
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class PrState:
    draft: bool
    tagged: bool
    auto_merge: bool

    def describe(self) -> str:
        return "／".join(
            (
                "Draft" if self.draft else "Ready",
                "有標記" if self.tagged else "無標記",
                "自動合併開" if self.auto_merge else "自動合併關",
            )
        )


class Verdict(StrEnum):
    MISMATCH = "不一致"
    NEEDS_CONFIRMATION = "需確認驗收"
    OWNER_AUTO_MERGE = "待 Owner 開自動合併"
    CONSISTENT = "一致"


@dataclass(frozen=True)
class Finding:
    number: int
    title: str
    url: str
    verdict: Verdict
    current: PrState
    suggested: PrState
    affects: bool
    reasons: tuple[str, ...]


def _name_words(name: str) -> set[str]:
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name)
    return {word.lower() for word in re.split(r"[^A-Za-z0-9]+", spaced) if word}


def _path_effect(changed: ChangedFile) -> str | None:
    """Return why one changed file changes success rates or the ranking, or None."""
    path = changed.path
    pure = PurePosixPath(path)
    if path.startswith(_NON_PRODUCT_PREFIXES) or pure.suffix == ".md" or "__tests__" in pure.parts:
        return None
    if path.startswith("data/"):
        return f"{path}：正式資料"
    if path.startswith("src/lottolab/strategies/"):
        return f"{path}：產品策略選票"
    if path.startswith("src/lottolab/research/"):
        # Product code imports existing research modules; a new file cannot be imported
        # unless product code also changes, which the other rules catch.
        if changed.status == "added":
            return None
        return f"{path}：修改產品可能引用的研究模組（{changed.status}）"
    if not path.startswith(_PRODUCT_CODE_PREFIXES):
        return None
    stem = pure.stem
    if _name_words(stem) & _AFFECTING_NAME_WORDS or any(
        part in stem.lower() for part in _AFFECTING_NAME_PARTS
    ):
        return f"{path}：成功率／排行計算或顯示"
    return None


def classify_impact(
    files: Sequence[ChangedFile],
    *,
    labels: Sequence[str],
    title: str,
    files_complete: bool = True,
) -> Impact:
    """Decide whether a PR changes success rates or the ranking.

    Signals, strongest first: an author label, changed product paths, and an
    incomplete file list (treated as affecting so nothing is wrongly moved to Ready).
    The title only adds a hint; a tool or test named after the ranking does not change it.
    """
    reasons: list[str] = []
    label_hits = sorted(label for label in labels if label.casefold() in AFFECTING_LABELS)
    if label_hits:
        reasons.append("標籤：" + "、".join(label_hits))
    path_hits = [effect for effect in map(_path_effect, files) if effect is not None]
    if path_hits:
        shown = path_hits[:3]
        if len(path_hits) > len(shown):
            shown.append(f"另有 {len(path_hits) - len(shown)} 個檔案")
        reasons.extend(shown)
    if not files_complete:
        reasons.append(f"變更檔案超過 {FILES_LIST_LIMIT} 個無法全部讀取，保守視為改動成功率或排行")
    if reasons:
        return Impact(True, tuple(reasons))
    if not files:
        return Impact(False, ("沒有檔案變更",))
    note = (
        f"{len(files)} 個變更檔案都不在成功率／排行路徑"
        "（測試、文件、tools、新增研究模組或其他產品程式）"
    )
    if _TITLE_HINT.search(title.replace(ACCEPTANCE_TAG, "")):
        note += "；標題提到排行或成功率，但依檔案判定"
    return Impact(False, (note,))


def claims_real_data_acceptance(body: str) -> bool:
    """True when a line of the PR body reports real-data acceptance as passed."""
    for line in body.splitlines():
        if (
            _ACCEPTANCE_SUBJECT.search(line)
            and _ACCEPTANCE_PASSED.search(line)
            and not _ACCEPTANCE_PENDING.search(line)
        ):
            return True
    return False


def _is_tagged(title: str) -> bool:
    return ACCEPTANCE_MARKER in title


def evaluate(pr: PullRequest, impact: Impact) -> Finding:
    """Compare one PR's state with the AGENTS.md rule."""
    tagged = _is_tagged(pr.title)
    current = PrState(draft=pr.draft, tagged=tagged, auto_merge=pr.auto_merge)
    ready = PrState(draft=False, tagged=False, auto_merge=True)
    pending = PrState(draft=True, tagged=True, auto_merge=False)
    reasons = list(impact.reasons)

    needs_confirmation = False
    if not impact.affects:
        suggested = ready
        reasons.insert(0, "不改動成功率或排行：應 Ready、無標記，由 Owner 開自動合併")
    elif pr.draft or tagged:
        suggested = pending
        reasons.insert(0, "改動成功率或排行，作者標示真實資料驗收未完成：應 Draft 並加標記")
    elif claims_real_data_acceptance(pr.body):
        suggested = ready
        reasons.insert(0, "改動成功率或排行，說明記載真實資料驗收已通過：應 Ready、無標記")
    else:
        suggested = pending
        needs_confirmation = True
        reasons.insert(
            0,
            "改動成功率或排行，但說明找不到真實資料驗收通過紀錄："
            "未通過應 Draft 並加標記；已通過則維持 Ready",
        )

    if tagged and not pr.title.startswith(ACCEPTANCE_TAG):
        reasons.append(f"標記應放在標題開頭「{ACCEPTANCE_TAG}」")
    if tagged and not pr.draft:
        reasons.append("Ready 的 PR 標題有標記，acceptance-title 檢查會失敗")

    if needs_confirmation:
        verdict = Verdict.NEEDS_CONFIRMATION
    elif (
        current.draft != suggested.draft
        or current.tagged != suggested.tagged
        or (current.auto_merge and not suggested.auto_merge)
        or (tagged and not pr.title.startswith(ACCEPTANCE_TAG))
    ):
        verdict = Verdict.MISMATCH
    elif current.auto_merge != suggested.auto_merge:
        verdict = Verdict.OWNER_AUTO_MERGE
    else:
        verdict = Verdict.CONSISTENT
    return Finding(
        number=pr.number,
        title=pr.title,
        url=pr.url,
        verdict=verdict,
        current=current,
        suggested=suggested,
        affects=impact.affects,
        reasons=tuple(reasons),
    )


def _as_dict(value: object, what: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise RuntimeError(f"GitHub returned a non-object {what}")
    return cast(dict[str, object], value)


def _as_list(value: object, what: str) -> list[object]:
    if not isinstance(value, list):
        raise RuntimeError(f"GitHub returned a non-list {what}")
    return cast(list[object], value)


def _parse_pull(value: object) -> PullRequest:
    row = _as_dict(value, "pull request")
    number = row.get("number")
    if not isinstance(number, int):
        raise RuntimeError("GitHub returned a pull request without a number")
    labels: list[str] = []
    for label in _as_list(row.get("labels") or [], "label list"):
        name = _as_dict(label, "label").get("name")
        if isinstance(name, str):
            labels.append(name)
    title = row.get("title")
    body = row.get("body")
    url = row.get("html_url")
    return PullRequest(
        number=number,
        title=title if isinstance(title, str) else "",
        draft=row.get("draft") is True,
        auto_merge=row.get("auto_merge") is not None,
        labels=tuple(labels),
        body=body if isinstance(body, str) else "",
        url=url if isinstance(url, str) else "",
    )


def _paged(reader: GitHubReader, base: str, what: str, *, limit: int | None = None) -> list[object]:
    rows: list[object] = []
    page = 1
    sep = "&" if "?" in base else "?"
    while True:
        batch = _as_list(reader.get(f"{base}{sep}per_page={PER_PAGE}&page={page}"), what)
        rows.extend(batch)
        if len(batch) < PER_PAGE or (limit is not None and len(rows) >= limit):
            return rows
        page += 1


def list_open_pulls(reader: GitHubReader, repo: str) -> list[PullRequest]:
    rows = _paged(reader, f"repos/{repo}/pulls?state=open", "pull request list")
    return sorted((_parse_pull(row) for row in rows), key=lambda pr: -pr.number)


def list_changed_files(
    reader: GitHubReader, repo: str, number: int
) -> tuple[list[ChangedFile], bool]:
    rows = _paged(
        reader, f"repos/{repo}/pulls/{number}/files", "changed file list", limit=FILES_LIST_LIMIT
    )
    files: list[ChangedFile] = []
    for value in rows:
        row = _as_dict(value, "changed file")
        path = row.get("filename")
        status = row.get("status")
        if isinstance(path, str):
            files.append(ChangedFile(path, status if isinstance(status, str) else "modified"))
    return files, len(rows) < FILES_LIST_LIMIT


def collect_findings(reader: GitHubReader, repo: str = DEFAULT_REPO) -> list[Finding]:
    findings: list[Finding] = []
    for pr in list_open_pulls(reader, repo):
        files, complete = list_changed_files(reader, repo, pr.number)
        impact = classify_impact(files, labels=pr.labels, title=pr.title, files_complete=complete)
        findings.append(evaluate(pr, impact))
    return findings


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def render_markdown(findings: Sequence[Finding], *, repo: str, show_all: bool = False) -> str:
    lines = [f"# {repo} 開啟中 PR 狀態一致性報告", "", READ_ONLY_NOTICE, ""]
    counts = {verdict: 0 for verdict in Verdict}
    for finding in findings:
        counts[finding.verdict] += 1
    lines.append(
        f"開啟中 PR：{len(findings)} 個；"
        + "；".join(f"{verdict.value} {counts[verdict]}" for verdict in Verdict)
    )
    lines.append("")
    order = (
        [Verdict.MISMATCH, Verdict.NEEDS_CONFIRMATION, Verdict.OWNER_AUTO_MERGE, Verdict.CONSISTENT]
        if show_all
        else [Verdict.MISMATCH, Verdict.NEEDS_CONFIRMATION, Verdict.OWNER_AUTO_MERGE]
    )
    for verdict in order:
        group = [finding for finding in findings if finding.verdict is verdict]
        if not group:
            continue
        lines += [f"## {verdict.value}（{len(group)}）", ""]
        lines += ["| PR | 標題 | 目前狀態 | 建議狀態 | 原因 |", "|---|---|---|---|---|"]
        for finding in group:
            lines.append(
                f"| #{finding.number} | {_cell(finding.title)} | {finding.current.describe()} | "
                f"{finding.suggested.describe()} | {_cell('；'.join(finding.reasons))} |"
            )
        lines.append("")
    if not show_all:
        consistent = [f"#{f.number}" for f in findings if f.verdict is Verdict.CONSISTENT]
        lines.append("一致：" + ("、".join(consistent) if consistent else "無"))
    return "\n".join(lines).rstrip() + "\n"


def _json_ready(findings: Sequence[Finding]) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for finding in findings:
        row = asdict(finding)
        row["verdict"] = finding.verdict.value
        rows.append(row)
    return rows


def main(argv: Sequence[str] | None = None, *, reader: GitHubReader | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--repo", default=DEFAULT_REPO, help="OWNER/NAME")
    parser.add_argument("--all", action="store_true", help="也列出一致的 PR 明細")
    parser.add_argument("--json", action="store_true", help="輸出 JSON")
    args = parser.parse_args(argv)
    repo = cast(str, args.repo)
    try:
        findings = collect_findings(reader or GhApiReader(), repo)
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f"錯誤：{exc}", file=sys.stderr)
        return 1
    if cast(bool, args.json):
        payload = {"notice": READ_ONLY_NOTICE, "repo": repo, "pulls": _json_ready(findings)}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(render_markdown(findings, repo=repo, show_all=cast(bool, args.all)), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
