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
from dataclasses import asdict, dataclass, replace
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
    "PR 說明中的文字聲稱只有在完整驗收 SHA 對應同一份目前 head 快照時才列為可追溯證據。"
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
_ACCEPTANCE_PASSED: Final = re.compile(
    r"^\s*(?:[:：]\s*)?(?:(?:is|was|has been)\s+)?(?:已?通過|\bpass(?:ed)?\b)",
    re.IGNORECASE,
)
_ACCEPTANCE_PENDING: Final = re.compile(
    r"沒有通過|未能通過|不通過|未通過|未完成|不完整|未過|未執行|失敗|尚無結果|尚無|未知|未確認|"
    r"未核實|未證實|未驗證|不確定|尚不明|尚未|待|可能|也許|或許|"
    r"not run|not performed|did not pass|didn't pass|not established|not verified|not confirmed|"
    r"no result|unsuccessful|inconclusive|unverified|unknown|unclear|incomplete|"
    r"\bfail|\bpending\b|\bnot\b|\bmaybe\b|\bperhaps\b|\bpossibly\b|"
    r"\bmight\b|\bcould\b|\bwould\b|\bprobably\b|\bplanned\b|\bwill\b|\blater\b",
    re.IGNORECASE,
)
_ACCEPTANCE_EXAMPLE_PREFIX: Final = re.compile(
    r"^\s*(?:(?:範例|模板|example|template)\b\s*[:：]|(?:範例|模板|example|template)\s*$)",
    re.IGNORECASE,
)
_UNCHECKED_TASK_ITEM: Final = re.compile(r"^\s*(?:[-*+]\s+|\d+[.)]\s+)\[\s\]\s+")
_FENCE: Final = re.compile(r"^\s*(`{3,}|~{3,})")
_INLINE_CODE: Final = re.compile(r"(`+)(.*?)\1")
_CONDITIONAL: Final = re.compile(
    r"\b(?:if|only\s+if|assuming|provided\s+that|unless|in\s+case)\b|"
    r"如果|若|假如|假設|倘若|只要|除非|以……為前提",
    re.IGNORECASE,
)
_ACCEPTANCE_OUTCOME: Final = re.compile(
    r"通過|pass(?:ed)?|fail(?:ed|ure)?|失敗|未執行|未完成|未確認|未知|"
    r"inconclusive|unsuccessful|pending|unknown|unclear|incomplete|not run|not verified",
    re.IGNORECASE,
)
_ACCEPTANCE_VERSION_SHA: Final = re.compile(
    r"(?:驗收(?:\s*(?:head|commit|sha|hash|版本|提交))?|"
    r"acceptance(?:\s+(?:head|commit|sha|hash))?|"
    r"head(?:\s+sha)?|commit(?:\s+sha)?|revision|sha|hash)"
    r"\s*(?::|=|#)?\s*([0-9a-f]{40})(?![0-9a-f])",
    re.IGNORECASE,
)
_OTHER_PR_SHA_CONTEXT: Final = re.compile(
    r"\b(?:another|other|different|previous|prior|older)\s+(?:open\s+)?(?:pr|pull request)\b|"
    r"\b(?:pr|pull request)\s*#\s*[0-9]+\b|"
    r"其他\s*PR|另一(?:個)?\s*PR|不同\s*PR|前一(?:個)?\s*PR|舊\s*PR",
    re.IGNORECASE,
)
_FULL_SHA: Final = re.compile(r"^[0-9a-f]{40}$", re.IGNORECASE)

# Only PR listings, individual PR details and their changed-file listings may be read.
_ALLOWED_PATH: Final = re.compile(
    r"^repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pulls(?:/[0-9]+(?:/files)?)?"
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
    head_sha: str | None = None
    listing_head_sha: str | None = None
    post_files_head_sha: str | None = None
    changed_files: int | None = None
    snapshot_consistent: bool = True
    snapshot_reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class ChangedFile:
    path: str
    status: str


@dataclass(frozen=True)
class Impact:
    affects: bool
    reasons: tuple[str, ...]
    files_complete: bool = True
    empty: bool = False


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
    NEEDS_FILE_REVIEW = "需確認檔案清單"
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
    listing_head_sha: str | None = None
    head_sha: str | None = None
    post_files_head_sha: str | None = None
    changed_files: int | None = None
    acceptance_claimed: bool = False
    acceptance_sha: str | None = None
    acceptance_shas: tuple[str, ...] = ()
    acceptance_matches_head: bool = False


@dataclass(frozen=True)
class AcceptanceEvidence:
    claimed: bool
    shas: tuple[str, ...]
    statements: int
    reason: str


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
    empty = not files and files_complete
    if not files_complete:
        reasons.append("變更檔案清單不完整或與 PR 宣告數不符；無法判斷改動範圍")
    if reasons:
        return Impact(True, tuple(reasons), files_complete=files_complete, empty=empty)
    if empty:
        return Impact(
            False,
            ("變更檔案為零；請確認資料交付及是否為空 PR，不建議變更狀態或自動合併",),
            empty=True,
        )
    note = (
        f"{len(files)} 個變更檔案都不在成功率／排行路徑"
        "（測試、文件、tools、新增研究模組或其他產品程式）"
    )
    if _TITLE_HINT.search(title.replace(ACCEPTANCE_TAG, "")):
        note += "；標題提到排行或成功率，但依檔案判定"
    return Impact(False, (note,))


def _analyze_acceptance_claim(body: str) -> AcceptanceEvidence:
    """Parse visible acceptance claims and any SHA tied to those exact statements."""
    positive_count = 0
    shas: list[str] = []
    uncertainty_reason = ""
    fence_char: str | None = None
    fence_length = 0
    in_html_comment = False
    for line in body.splitlines():
        if fence_char is not None:
            fence_match = _FENCE.match(line)
            if (
                fence_match is not None
                and fence_match.group(1)[0] == fence_char
                and len(fence_match.group(1)) >= fence_length
                and not line[fence_match.end() :].strip()
            ):
                fence_char = None
                fence_length = 0
            continue

        visible, in_html_comment = _remove_html_comments(line, in_html_comment)
        fence_match = _FENCE.match(visible)
        if fence_match is not None:
            fence_char = fence_match.group(1)[0]
            fence_length = len(fence_match.group(1))
            continue

        stripped = visible.lstrip()
        if (
            not stripped
            or stripped.startswith(">")
            or _UNCHECKED_TASK_ITEM.match(visible)
            or _ACCEPTANCE_EXAMPLE_PREFIX.match(visible)
            or (visible.startswith(("    ", "\t")) and not stripped.startswith(("- ", "* ", "+ ")))
        ):
            continue

        visible = _INLINE_CODE.sub("", visible)
        pieces = re.split(r"([;；。.!?,，?？]+)", visible)
        clauses = [
            (pieces[index], pieces[index + 1] if index + 1 < len(pieces) else "")
            for index in range(0, len(pieces), 2)
        ]
        for clause, delimiter in clauses:
            if not clause.strip():
                continue
            subjects = list(_ACCEPTANCE_SUBJECT.finditer(clause))
            for index, subject in enumerate(subjects):
                next_start = (
                    subjects[index + 1].start()
                    if index + 1 < len(subjects)
                    else len(clause)
                )
                statement = clause[subject.start() : next_start]
                result = clause[subject.end() : next_start]
                prefix = clause[: subject.start()]
                has_question = any(mark in delimiter for mark in ("?", "？")) or any(
                    mark in clause for mark in ("?", "？")
                )
                if has_question:
                    uncertainty_reason = "驗收聲明是問句，不能視為通過"
                    return AcceptanceEvidence(
                        False, tuple(shas), positive_count, uncertainty_reason
                    )
                if _CONDITIONAL.search(clause):
                    uncertainty_reason = "驗收聲明附有條件，不能視為已通過"
                    return AcceptanceEvidence(
                        False, tuple(shas), positive_count, uncertainty_reason
                    )
                if _ACCEPTANCE_PENDING.search(result) or _ACCEPTANCE_PENDING.search(prefix):
                    uncertainty_reason = "驗收聲明包含否定或未確認內容"
                    return AcceptanceEvidence(
                        False, tuple(shas), positive_count, uncertainty_reason
                    )
                if _ACCEPTANCE_PASSED.search(result):
                    positive_count += 1
                    if not _OTHER_PR_SHA_CONTEXT.search(statement):
                        shas.extend(
                            match.group(1).lower()
                            for match in _ACCEPTANCE_VERSION_SHA.finditer(statement)
                        )
                elif _ACCEPTANCE_OUTCOME.search(result):
                    uncertainty_reason = "驗收聲明的結果不是明確通過"
                    return AcceptanceEvidence(
                        False, tuple(shas), positive_count, uncertainty_reason
                    )
    if positive_count:
        return AcceptanceEvidence(True, tuple(shas), positive_count, "找到明確的文字通過聲明")
    return AcceptanceEvidence(False, (), 0, "找不到明確的真實資料驗收通過聲明")


def claims_real_data_acceptance(body: str) -> bool:
    """Recognize a clear PR-body text claim; this alone does not verify its head."""
    return _analyze_acceptance_claim(body).claimed


def _remove_html_comments(line: str, in_comment: bool) -> tuple[str, bool]:
    """Remove inline and multiline HTML comments, returning the open-comment state."""
    visible: list[str] = []
    cursor = 0
    while cursor < len(line):
        if in_comment:
            end = line.find("-->", cursor)
            if end < 0:
                return "".join(visible), True
            in_comment = False
            cursor = end + 3
            continue
        start = line.find("<!--", cursor)
        if start < 0:
            visible.append(line[cursor:])
            break
        visible.append(line[cursor:start])
        in_comment = True
        cursor = start + 4
    return "".join(visible), in_comment


def _is_tagged(title: str) -> bool:
    return ACCEPTANCE_MARKER in title


def evaluate(pr: PullRequest, impact: Impact) -> Finding:
    """Compare one PR's state with the AGENTS.md rule."""
    tagged = _is_tagged(pr.title)
    current = PrState(draft=pr.draft, tagged=tagged, auto_merge=pr.auto_merge)
    ready = PrState(draft=False, tagged=False, auto_merge=True)
    pending = PrState(draft=True, tagged=True, auto_merge=False)
    reasons = list(impact.reasons)
    claim = _analyze_acceptance_claim(pr.body)
    acceptance_shas = tuple(dict.fromkeys(claim.shas))
    acceptance_sha = acceptance_shas[0] if len(acceptance_shas) == 1 else None
    heads = (pr.listing_head_sha, pr.head_sha, pr.post_files_head_sha)
    heads_match = (
        all(isinstance(sha, str) and _FULL_SHA.fullmatch(sha) for sha in heads)
        and len({cast(str, sha).lower() for sha in heads}) == 1
    )
    acceptance_matches_head = bool(
        claim.claimed
        and claim.statements == 1
        and acceptance_sha is not None
        and _FULL_SHA.fullmatch(acceptance_sha)
        and heads_match
        and pr.snapshot_consistent
        and pr.head_sha is not None
        and acceptance_sha.lower() == pr.head_sha.lower()
    )

    if pr.snapshot_reasons:
        reasons.extend(pr.snapshot_reasons)
    reasons.append(
        "head SHA 對照："
        f"清單={pr.listing_head_sha or '缺漏'}；"
        f"詳細={pr.head_sha or '缺漏'}；"
        f"檔案分頁後={pr.post_files_head_sha or '缺漏'}"
    )
    if claim.claimed:
        if acceptance_matches_head:
            reasons.append(
                f"文字聲稱真實資料驗收通過；完整驗收 SHA {acceptance_sha} 對應同一份目前 head"
            )
        else:
            if not acceptance_shas:
                version_note = "缺少綁定驗收聲明的完整 SHA"
            elif acceptance_sha is None:
                version_note = "驗收聲明含多個不同 SHA，無法確認版本"
            elif not heads_match or not pr.snapshot_consistent:
                version_note = "清單、詳細資料或檔案分頁的 head 不完整／不一致"
            elif pr.head_sha is not None and acceptance_sha.lower() != pr.head_sha.lower():
                version_note = f"驗收 SHA {acceptance_sha} 與目前 head {pr.head_sha} 不符"
            else:
                version_note = "驗收 SHA 無法證明對應目前 head"
            reasons.append(f"文字聲稱真實資料驗收通過；版本證據待確認：{version_note}")
    else:
        reasons.append(f"文字聲稱：未確認通過（{claim.reason}）")
    if pr.changed_files is not None:
        reasons.append(f"詳細快照宣告檔案數：{pr.changed_files}")

    if not impact.files_complete or impact.empty:
        reasons.insert(
            0,
            "檔案清單為空或不完整，先人工確認實際變更；不建議工具修改 PR 狀態或自動合併",
        )
        return Finding(
            number=pr.number,
            title=pr.title,
            url=pr.url,
            verdict=Verdict.NEEDS_FILE_REVIEW,
            current=current,
            suggested=current,
            affects=impact.affects,
            reasons=tuple(reasons),
            listing_head_sha=pr.listing_head_sha,
            head_sha=pr.head_sha,
            post_files_head_sha=pr.post_files_head_sha,
            changed_files=pr.changed_files,
            acceptance_claimed=claim.claimed,
            acceptance_sha=acceptance_sha,
            acceptance_shas=acceptance_shas,
            acceptance_matches_head=acceptance_matches_head,
        )

    needs_confirmation = False
    if not pr.snapshot_consistent or not heads_match:
        suggested = current
        needs_confirmation = True
        reasons.insert(0, "PR 快照 head 缺漏或查詢期間資料改變；保留目前狀態並待確認")
    elif not impact.affects:
        suggested = ready
        reasons.insert(0, "不改動成功率或排行：應 Ready、無標記，由 Owner 開自動合併")
    elif claim.claimed and not acceptance_matches_head:
        suggested = current
        needs_confirmation = True
        reasons.insert(0, "有文字通過聲稱，但無法證明對應目前 head；保留目前狀態並待確認")
    elif acceptance_matches_head:
        suggested = ready
        reasons.insert(0, "改動成功率或排行，完整驗收 SHA 已對應目前 head：應 Ready、無標記")
    elif pr.draft or tagged:
        suggested = pending
        reasons.insert(0, "改動成功率或排行，作者標示真實資料驗收未完成：應 Draft 並加標記")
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
        listing_head_sha=pr.listing_head_sha,
        head_sha=pr.head_sha,
        post_files_head_sha=pr.post_files_head_sha,
        changed_files=pr.changed_files,
        acceptance_claimed=claim.claimed,
        acceptance_sha=acceptance_sha,
        acceptance_shas=acceptance_shas,
        acceptance_matches_head=acceptance_matches_head,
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
    if type(number) is not int:
        raise RuntimeError("GitHub returned a pull request without a number")
    labels: list[str] = []
    for label in _as_list(row.get("labels") or [], "label list"):
        name = _as_dict(label, "label").get("name")
        if isinstance(name, str):
            labels.append(name)
    title = row.get("title")
    body = row.get("body")
    url = row.get("html_url")
    head_value = row.get("head")
    head = cast(dict[str, object], head_value) if isinstance(head_value, dict) else None
    head_sha_value = head.get("sha") if head is not None else None
    head_sha = head_sha_value if isinstance(head_sha_value, str) else None
    return PullRequest(
        number=number,
        title=title if isinstance(title, str) else "",
        draft=row.get("draft") is True,
        auto_merge=row.get("auto_merge") is not None,
        labels=tuple(labels),
        body=body if isinstance(body, str) else "",
        url=url if isinstance(url, str) else "",
        head_sha=head_sha,
        listing_head_sha=head_sha,
    )


def _read_detail_snapshot(
    reader: GitHubReader, repo: str, number: int
) -> tuple[PullRequest | None, str | None]:
    """Read one complete PR detail snapshot, including its full head SHA and file count."""
    try:
        value = reader.get(f"repos/{repo}/pulls/{number}")
        row = _as_dict(value, "pull request detail")
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        return None, f"無法讀取 PR 詳細資料：{exc}"

    errors: list[str] = []
    if type(row.get("number")) is not int or row.get("number") != number:
        errors.append("PR 詳細回應編號缺漏或不符")
    if not isinstance(row.get("title"), str):
        errors.append("PR 詳細回應缺少有效標題")
    body = row.get("body")
    if "body" not in row or (body is not None and not isinstance(body, str)):
        errors.append("PR 詳細回應缺少有效說明")
    if type(row.get("draft")) is not bool:
        errors.append("PR 詳細回應缺少有效 Draft 狀態")
    if "auto_merge" not in row or (
        row.get("auto_merge") is not None and not isinstance(row.get("auto_merge"), dict)
    ):
        errors.append("PR 詳細回應缺少有效 auto_merge 狀態")
    labels_value = row.get("labels")
    labels_invalid = not isinstance(labels_value, list)
    if isinstance(labels_value, list):
        for label_value in cast(list[object], labels_value):
            if not isinstance(label_value, dict):
                labels_invalid = True
                break
            label_row = cast(dict[str, object], label_value)
            if not isinstance(label_row.get("name"), str):
                labels_invalid = True
                break
    if labels_invalid:
        errors.append("PR 詳細回應缺少有效標籤清單")
    changed_files = row.get("changed_files")
    if type(changed_files) is not int or changed_files < 0:
        errors.append("PR 詳細回應缺少有效的 changed_files 數量")
    if errors:
        return None, "PR 詳細資料不完整：" + "；".join(errors)
    return replace(_parse_pull(value), changed_files=changed_files), None


def _detail_snapshot_key(pr: PullRequest) -> tuple[object, ...]:
    """Fields that must remain from one detail snapshot while the files are paged."""
    return (
        pr.title,
        pr.body,
        pr.draft,
        pr.auto_merge,
        pr.labels,
        pr.changed_files,
    )


def _head_snapshot_reasons(
    listed: PullRequest, detail: PullRequest, after_files: PullRequest | None
) -> list[str]:
    shas = (listed.head_sha, detail.head_sha, after_files.head_sha if after_files else None)
    labels = ("清單", "詳細資料", "檔案分頁後")
    missing = [
        label
        for label, sha in zip(labels, shas, strict=True)
        if not isinstance(sha, str) or _FULL_SHA.fullmatch(sha) is None
    ]
    if missing:
        return ["缺少完整 40 位 head SHA：" + "、".join(missing)]
    if len({cast(str, sha).lower() for sha in shas}) != 1:
        return [
            "清單、詳細資料與檔案分頁完成後的 head SHA 不一致："
            + "；".join(f"{label}={sha}" for label, sha in zip(labels, shas, strict=True))
        ]
    return []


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
    valid = True
    for value in rows:
        if not isinstance(value, dict):
            valid = False
            continue
        row = cast(dict[str, object], value)
        path = row.get("filename")
        status = row.get("status")
        if not isinstance(path, str) or not path.strip() or not isinstance(status, str):
            valid = False
            continue
        files.append(ChangedFile(path, status))
    return files, len(rows) < FILES_LIST_LIMIT and valid


def collect_findings(reader: GitHubReader, repo: str = DEFAULT_REPO) -> list[Finding]:
    findings: list[Finding] = []
    for listed in list_open_pulls(reader, repo):
        detail, detail_error = _read_detail_snapshot(reader, repo, listed.number)
        if detail is None:
            uncertain = replace(
                listed,
                head_sha=None,
                listing_head_sha=listed.head_sha,
                post_files_head_sha=None,
                changed_files=None,
                snapshot_consistent=False,
                snapshot_reasons=(detail_error or "無法取得 PR 詳細資料",),
            )
            impact = classify_impact(
                [], labels=listed.labels, title=listed.title, files_complete=False
            )
            findings.append(evaluate(uncertain, impact))
            continue

        file_error: str | None = None
        files: list[ChangedFile]
        complete: bool
        try:
            files, complete = list_changed_files(reader, repo, listed.number)
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
            files, complete = [], False
            file_error = f"無法讀取變更檔案清單：{exc}"

        after_files, after_error = _read_detail_snapshot(reader, repo, listed.number)
        snapshot_reasons = _head_snapshot_reasons(listed, detail, after_files)
        if after_files is None:
            snapshot_reasons.append(after_error or "無法讀取檔案分頁後 PR 詳細資料")
        elif _detail_snapshot_key(detail) != _detail_snapshot_key(after_files):
            snapshot_reasons.append(
                "PR 詳細資料的 title、body、draft、auto_merge、labels 或檔案數在檔案分頁期間改變"
            )

        if detail.changed_files != len(files):
            complete = False
            count_error = (
                f"PR 宣告 {detail.changed_files} 個檔案，檔案 API 回傳 {len(files)} 個"
            )
            file_error = f"{file_error}；{count_error}" if file_error else count_error
        impact = classify_impact(
            files, labels=detail.labels, title=detail.title, files_complete=complete
        )
        if file_error is not None:
            impact = Impact(
                impact.affects,
                (*impact.reasons, file_error),
                files_complete=False,
            )
        snapshot = replace(
            detail,
            listing_head_sha=listed.head_sha,
            post_files_head_sha=after_files.head_sha if after_files else None,
            snapshot_consistent=not snapshot_reasons,
            snapshot_reasons=tuple(snapshot_reasons),
        )
        findings.append(evaluate(snapshot, impact))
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
        [
            Verdict.MISMATCH,
            Verdict.NEEDS_CONFIRMATION,
            Verdict.NEEDS_FILE_REVIEW,
            Verdict.OWNER_AUTO_MERGE,
            Verdict.CONSISTENT,
        ]
        if show_all
        else [
            Verdict.MISMATCH,
            Verdict.NEEDS_CONFIRMATION,
            Verdict.NEEDS_FILE_REVIEW,
            Verdict.OWNER_AUTO_MERGE,
        ]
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
