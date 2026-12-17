#!/usr/bin/env python3
"""Show open PR file overlaps, merge conflicts, and a deterministic merge order.

The comparison baseline is the local `origin/main` ref. This command never
fetches or updates refs. `git merge-tree` may create tree and blob objects, so
those writes are redirected to a temporary object directory that is removed
when the command exits.

Usage::

    python tools/msa_pr_merge_plan.py
    python tools/msa_pr_merge_plan.py --json
    python tools/msa_pr_merge_plan.py --paths tools/foo.py docs/guide

For a conflicting pair, recommend the Ready PR first; if both have the same
Draft state, recommend the lower PR number first. The other PR must be rebased
after the first is merged. Non-conflicting Ready PRs are listed before pairs,
and Draft PRs are listed last.
"""
# ruff: noqa: RUF001  (Traditional Chinese report text uses full-width punctuation)

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Final, cast

DEFAULT_BASE: Final = "origin/main"
_HASH: Final = re.compile(r"^[0-9a-fA-F]{40,64}$")
_PR_FIELDS: Final = "number,title,isDraft,headRefName,headRefOid,baseRefName"

CommandRunner = Callable[..., subprocess.CompletedProcess[str]]


@dataclass(frozen=True, slots=True)
class PullRequest:
    number: int
    title: str
    draft: bool
    head_ref_name: str
    head_ref_oid: str
    base_ref_name: str


@dataclass(frozen=True, slots=True)
class PrAnalysis:
    pr: PullRequest
    changed_files: tuple[str, ...]
    stale_ref: bool = False
    needs_rebase: bool = False
    rebase_conflicts: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PairAnalysis:
    pr_a: int
    pr_b: int
    status: str
    shared_files: tuple[str, ...] = ()
    conflicts: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class MergePlan:
    pull_requests: tuple[PrAnalysis, ...]
    pairs: tuple[PairAnalysis, ...]
    warnings: tuple[str, ...] = ()


class PlanError(RuntimeError):
    """An input, Git, or GitHub query error that prevents a complete report."""


def _default_runner(
    argv: Sequence[str], *, cwd: Path | None = None, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(argv),
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


def _run_gh(runner: CommandRunner = _default_runner) -> list[PullRequest]:
    argv = ["gh", "pr", "list", "--state", "open", "--limit", "1000", "--json", _PR_FIELDS]
    result = runner(argv)
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or f"exit code {result.returncode}"
        raise PlanError(f"gh pr list failed: {detail}")
    try:
        raw: object = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise PlanError(f"gh pr list returned invalid JSON: {exc}") from exc
    if not isinstance(raw, list):
        raise PlanError("gh pr list returned a JSON value that is not a list")

    prs: list[PullRequest] = []
    for index, raw_item in enumerate(cast(list[object], raw)):
        if not isinstance(raw_item, dict):
            raise PlanError(f"gh pr list item {index} is not an object")
        item = cast(dict[str, object], raw_item)
        number = item.get("number")
        title = item.get("title")
        draft = item.get("isDraft")
        head_name = item.get("headRefName")
        head_oid = item.get("headRefOid")
        base_name = item.get("baseRefName")
        if (
            not isinstance(number, int)
            or isinstance(number, bool)
            or not isinstance(title, str)
            or not isinstance(draft, bool)
            or not isinstance(head_name, str)
            or not isinstance(head_oid, str)
            or not isinstance(base_name, str)
        ):
            raise PlanError(f"gh pr list item {index} is missing a required field")
        prs.append(PullRequest(number, title, draft, head_name, head_oid, base_name))
    return sorted(prs, key=lambda pr: pr.number)


def _base_git_env() -> dict[str, str]:
    env = os.environ.copy()
    for name in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_INDEX_FILE",
    ):
        env.pop(name, None)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


class GitRepository:
    """Read refs and diffs from the current repo, isolating merge-tree writes."""

    def __init__(self, cwd: Path, runner: CommandRunner = _default_runner) -> None:
        self.cwd = cwd
        self.runner = runner
        self.env = _base_git_env()
        common = self.run(["rev-parse", "--path-format=absolute", "--git-common-dir"])
        self.objects_dir = Path(common.stdout.strip()) / "objects"
        if not self.objects_dir.is_dir():
            raise PlanError(f"Git object directory is unavailable: {self.objects_dir}")
        base = self.run(
            ["rev-parse", "--verify", "--quiet", f"{DEFAULT_BASE}^{{commit}}"],
            allow=(0, 1, 128),
        )
        if base.returncode != 0:
            raise PlanError(f"{DEFAULT_BASE} is unavailable; run git fetch origin first")

    def run(
        self,
        arguments: Sequence[str],
        *,
        env: dict[str, str] | None = None,
        allow: tuple[int, ...] = (0,),
    ) -> subprocess.CompletedProcess[str]:
        result = self.runner(["git", *arguments], cwd=self.cwd, env=env or self.env)
        if result.returncode not in allow:
            detail = (
                result.stderr.strip()
                or result.stdout.strip()
                or f"exit code {result.returncode}"
            )
            command = " ".join(["git", *arguments])
            raise PlanError(f"{command} failed: {detail}")
        return result

    def merge_tree(
        self, left: str, right: str, object_env: dict[str, str]
    ) -> tuple[bool, tuple[str, ...]]:
        result = self.run(
            ["merge-tree", "--write-tree", "--name-only", left, right],
            env=object_env,
            allow=(0, 1),
        )
        if result.returncode == 0:
            return False, ()
        # --name-only puts conflicted paths after the tree OID, before a blank
        # separator and the human-readable conflict messages.
        path_block = result.stdout.split("\n\n", maxsplit=1)[0].splitlines()
        conflicts = tuple(path for path in path_block[1:] if path)
        return True, conflicts


def _remote_tracking_ref(head_ref_name: str, git: GitRepository) -> str | None:
    candidate = f"refs/remotes/origin/{head_ref_name}"
    check = git.run(["check-ref-format", candidate], allow=(0, 1))
    return candidate if check.returncode == 0 else None


def _changed_files(git: GitRepository, ref: str) -> tuple[str, ...]:
    result = git.run(["diff", "--name-only", f"{DEFAULT_BASE}...{ref}"])
    return tuple(sorted({line for line in result.stdout.splitlines() if line}))


def _path_matches(changed: str, requested: str) -> bool:
    return (
        changed == requested
        or changed.startswith(f"{requested}/")
        or requested.startswith(f"{changed}/")
    )


def _normalize_requested_paths(paths: Sequence[str] | None) -> tuple[str, ...]:
    if not paths:
        return ()
    normalized: list[str] = []
    for raw in paths:
        path = PurePosixPath(raw)
        if path.is_absolute() or not raw or ".." in path.parts or "\\" in raw:
            raise PlanError(f"--paths must contain safe repository-relative paths: {raw!r}")
        canonical = path.as_posix().rstrip("/")
        if canonical in ("", "."):
            raise PlanError(f"--paths must not name the repository root: {raw!r}")
        normalized.append(canonical)
    return tuple(dict.fromkeys(normalized))


def _analyze_prs(
    prs: Sequence[PullRequest],
    *,
    cwd: Path | None = None,
    git_runner: CommandRunner = _default_runner,
    paths: Sequence[str] | None = None,
) -> MergePlan:
    requested = _normalize_requested_paths(paths)
    git = GitRepository(cwd or Path.cwd(), git_runner)
    object_writes = Path(tempfile.mkdtemp(prefix="msa-pr-merge-plan-"))
    object_dir = object_writes / "objects"
    object_dir.mkdir()
    object_env = git.env.copy()
    object_env["GIT_OBJECT_DIRECTORY"] = str(object_dir)
    object_env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = str(git.objects_dir)

    try:
        analyses: list[PrAnalysis] = []
        stale_numbers: list[int] = []
        for pr in prs:
            ref = _remote_tracking_ref(pr.head_ref_name, git)
            if ref is None or not _HASH.fullmatch(pr.head_ref_oid):
                analyses.append(PrAnalysis(pr=pr, changed_files=(), stale_ref=True))
                stale_numbers.append(pr.number)
                continue
            resolved = git.run(
                ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
                allow=(0, 1, 128),
            )
            actual_oid = resolved.stdout.strip()
            if resolved.returncode != 0 or actual_oid.lower() != pr.head_ref_oid.lower():
                analyses.append(PrAnalysis(pr=pr, changed_files=(), stale_ref=True))
                stale_numbers.append(pr.number)
                continue
            changed = _changed_files(git, ref)
            analyses.append(PrAnalysis(pr=pr, changed_files=changed))

        if requested:
            selected = [
                row
                for row in analyses
                if not row.stale_ref
                and any(
                    _path_matches(changed, path)
                    for changed in row.changed_files
                    for path in requested
                )
            ]
            warnings = (
                (
                    "未能套用 --paths 篩選：PR "
                    + ", ".join(f"#{number}" for number in stale_numbers)
                    + " 的 ref 過期，請先 git fetch origin。",
                )
                if stale_numbers
                else ()
            )
        else:
            selected = analyses
            warnings = tuple(
                f"PR #{number} 的 remote-tracking ref 不存在或 SHA 不符；請先 git fetch origin。"
                for number in stale_numbers
            )

        with_rebase: list[PrAnalysis] = []
        for row in selected:
            if row.stale_ref:
                with_rebase.append(row)
                continue
            ref = f"refs/remotes/origin/{row.pr.head_ref_name}"
            conflict, conflict_files = git.merge_tree(DEFAULT_BASE, ref, object_env)
            with_rebase.append(
                PrAnalysis(
                    pr=row.pr,
                    changed_files=row.changed_files,
                    needs_rebase=conflict,
                    rebase_conflicts=conflict_files,
                )
            )

        pairs: list[PairAnalysis] = []
        ordered = sorted(with_rebase, key=lambda row: row.pr.number)
        for index, row_a in enumerate(ordered):
            if row_a.stale_ref:
                continue
            for row_b in ordered[index + 1 :]:
                if row_b.stale_ref:
                    continue
                shared = tuple(sorted(set(row_a.changed_files) & set(row_b.changed_files)))
                if not shared:
                    pairs.append(PairAnalysis(row_a.pr.number, row_b.pr.number, "DISJOINT"))
                    continue
                ref_a = f"refs/remotes/origin/{row_a.pr.head_ref_name}"
                ref_b = f"refs/remotes/origin/{row_b.pr.head_ref_name}"
                conflict, conflict_files = git.merge_tree(ref_a, ref_b, object_env)
                pairs.append(
                    PairAnalysis(
                        row_a.pr.number,
                        row_b.pr.number,
                        "CONFLICT" if conflict else "OVERLAP_CLEAN",
                        shared,
                        conflict_files,
                    )
                )
        return MergePlan(tuple(ordered), tuple(pairs), warnings)
    finally:
        shutil.rmtree(object_writes, ignore_errors=True)


def _preferred_first(left: PrAnalysis, right: PrAnalysis) -> tuple[PrAnalysis, PrAnalysis]:
    """Pick Ready before Draft, then the lower PR number for a conflict pair."""
    def key(row: PrAnalysis) -> tuple[bool, int]:
        return row.pr.draft, row.pr.number

    return (left, right) if key(left) <= key(right) else (right, left)


def _suggested_order(plan: MergePlan) -> list[dict[str, object]]:
    by_number = {row.pr.number: row for row in plan.pull_requests}
    conflicted = {
        number
        for pair in plan.pairs
        if pair.status == "CONFLICT"
        for number in (pair.pr_a, pair.pr_b)
    }
    ready_batch = [
        row.pr.number
        for row in plan.pull_requests
        if not row.pr.draft
        and not row.stale_ref
        and not row.needs_rebase
        and row.pr.number not in conflicted
    ]
    output: list[dict[str, object]] = []
    if ready_batch:
        output.append({"kind": "ready_without_conflict", "prs": ready_batch})
    for pair in plan.pairs:
        if pair.status != "CONFLICT":
            continue
        first, rebase = _preferred_first(by_number[pair.pr_a], by_number[pair.pr_b])
        output.append(
            {
                "kind": "conflict_pair",
                "merge_first": first.pr.number,
                "rebase_then_merge": rebase.pr.number,
                "conflicts": list(pair.conflicts),
            }
        )
    rebase_first = [
        row.pr.number
        for row in plan.pull_requests
        if row.needs_rebase and not row.stale_ref
    ]
    if rebase_first:
        output.append({"kind": "needs_rebase", "prs": rebase_first})
    drafts = [row.pr.number for row in plan.pull_requests if row.pr.draft]
    if drafts:
        output.append({"kind": "draft_last", "prs": drafts})
    stale = [row.pr.number for row in plan.pull_requests if row.stale_ref]
    if stale:
        output.append({"kind": "stale_ref", "prs": stale, "action": "git fetch origin"})
    return output


def _json_report(plan: MergePlan) -> dict[str, object]:
    pull_requests: list[dict[str, object]] = []
    for row in plan.pull_requests:
        pull_requests.append(
            {
                "number": row.pr.number,
                "title": row.pr.title,
                "draft": row.pr.draft,
                "head_ref_name": row.pr.head_ref_name,
                "head_ref_oid": row.pr.head_ref_oid,
                "base_ref_name": row.pr.base_ref_name,
                "changed_files": list(row.changed_files),
                "changed_file_count": len(row.changed_files) if not row.stale_ref else None,
                "stale_ref": row.stale_ref,
                "needs_rebase": row.needs_rebase,
                "rebase_conflicts": list(row.rebase_conflicts),
            }
        )
    return {
        "base_ref": DEFAULT_BASE,
        "pull_requests": pull_requests,
        "pairs": [asdict(pair) for pair in plan.pairs],
        "suggested_order": _suggested_order(plan),
        "warnings": list(plan.warnings),
    }


def _markdown_report(plan: MergePlan, paths: Sequence[str] | None) -> str:
    lines = ["# Open PR merge plan", "", f"比較基準：`{DEFAULT_BASE}`。工具不會 fetch 或更新 ref。"]
    if paths:
        lines.append(f"路徑篩選：{', '.join(f'`{path}`' for path in paths)}")
    lines.extend(
        [
            "",
            "## PR 清單",
            "",
            "| PR | 標題 | Draft | 改動檔數 | 狀態 |",
            "|---:|---|---|---:|---|",
        ]
    )
    for row in plan.pull_requests:
        flags: list[str] = []
        if row.stale_ref:
            flags.append("STALE_REF（先 `git fetch origin`）")
        if row.needs_rebase:
            conflicts = ", ".join(f"`{path}`" for path in row.rebase_conflicts)
            flags.append("NEEDS_REBASE" + (f"（衝突：{conflicts}）" if conflicts else ""))
        title = row.pr.title.replace("|", "\\|").replace("\n", " ")
        lines.append(
            f"| #{row.pr.number} | {title} | {'Draft' if row.pr.draft else 'Ready'} | "
            f"{len(row.changed_files) if not row.stale_ref else '—'} | "
            f"{'；'.join(flags) if flags else '—'} |"
        )
    if not plan.pull_requests:
        lines.append("| — | 沒有符合條件的 PR | — | — | — |")

    lines.extend(
        [
            "",
            "## 配對比較",
            "",
            "| PR 配對 | 共同檔案 | 結果 | 衝突檔案 |",
            "|---|---|---|---|",
        ]
    )
    for pair in plan.pairs:
        shared = ", ".join(f"`{path}`" for path in pair.shared_files) or "—"
        conflicts = ", ".join(f"`{path}`" for path in pair.conflicts) or "—"
        lines.append(f"| #{pair.pr_a} × #{pair.pr_b} | {shared} | {pair.status} | {conflicts} |")
    if not plan.pairs:
        lines.append("| — | — | 沒有可比較配對 | — |")

    lines.extend(["", "## 建議順序", ""])
    order = _suggested_order(plan)
    if not order:
        lines.append("沒有 open PR。")
    for item in order:
        kind = item["kind"]
        if kind == "ready_without_conflict":
            numbers = ", ".join(f"#{number}" for number in cast(list[int], item["prs"]))
            lines.append(f"- Ready 且沒有 CONFLICT 關係，可先合：{numbers}。")
        elif kind == "conflict_pair":
            conflicts = (
                ", ".join(f"`{path}`" for path in cast(list[str], item["conflicts"]))
                or "共同檔案"
            )
            lines.append(
                f"- 先合 #{item['merge_first']}，再讓 #{item['rebase_then_merge']} rebase 後合併"
                f"（衝突：{conflicts}）。"
            )
        elif kind == "needs_rebase":
            numbers = ", ".join(f"#{number}" for number in cast(list[int], item["prs"]))
            lines.append(f"- 與 `{DEFAULT_BASE}` 有衝突，先 rebase 再合：{numbers}。")
        elif kind == "draft_last":
            numbers = ", ".join(f"#{number}" for number in cast(list[int], item["prs"]))
            lines.append(f"- Draft 放最後，待轉 Ready 後再合：{numbers}。")
        elif kind == "stale_ref":
            numbers = ", ".join(f"#{number}" for number in cast(list[int], item["prs"]))
            lines.append(f"- refs 過期，先執行 `git fetch origin` 後重跑：{numbers}。")
    for warning in plan.warnings:
        lines.extend(["", f"> 注意：{warning}"])
    return "\n".join(lines) + "\n"


def main(
    argv: Sequence[str] | None = None,
    *,
    gh_runner: CommandRunner = _default_runner,
    git_runner: CommandRunner = _default_runner,
    cwd: Path | None = None,
) -> int:
    parser = argparse.ArgumentParser(description="Read-only open PR merge plan")
    parser.add_argument("--json", action="store_true", help="輸出 JSON")
    parser.add_argument("--paths", nargs="+", metavar="PATH", help="只列觸及這些相對路徑的 PR")
    args = parser.parse_args(argv)
    try:
        requested_paths = _normalize_requested_paths(args.paths)
        prs = _run_gh(gh_runner)
        plan = _analyze_prs(prs, cwd=cwd, git_runner=git_runner, paths=requested_paths)
    except (PlanError, OSError, subprocess.TimeoutExpired) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(_json_report(plan), ensure_ascii=False, indent=2))
    else:
        print(_markdown_report(plan, requested_paths))
    return (
        1
        if any(pair.status == "CONFLICT" for pair in plan.pairs)
        or any(row.needs_rebase for row in plan.pull_requests)
        else 0
    )


if __name__ == "__main__":
    raise SystemExit(main())
