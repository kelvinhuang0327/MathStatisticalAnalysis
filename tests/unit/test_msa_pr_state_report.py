# ruff: noqa: RUF001  (Traditional Chinese output uses full-width punctuation)
from __future__ import annotations

import ast
import json
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest
from tools import msa_pr_state_report as report
from tools.msa_pr_state_report import ChangedFile, PullRequest, Verdict

REPO = "owner/repo"
HEAD_A = "a" * 40
HEAD_B = "b" * 40
WRITE_FLAGS = frozenset(
    {"-f", "-F", "--field", "--raw-field", "--input", "-X", "PATCH", "POST", "PUT", "DELETE"}
)


def _files(*paths: str, status: str = "modified") -> list[ChangedFile]:
    return [ChangedFile(path, status) for path in paths]


def _affects(files: Sequence[ChangedFile], *, labels: Sequence[str] = (), title: str = "t") -> bool:
    return report.classify_impact(files, labels=labels, title=title).affects


def _pr(
    number: int = 1,
    *,
    title: str = "Change",
    draft: bool = False,
    auto_merge: bool = False,
    body: str = "",
    head_sha: str | None = HEAD_A,
) -> PullRequest:
    return PullRequest(
        number=number,
        title=title,
        draft=draft,
        auto_merge=auto_merge,
        labels=(),
        body=body,
        url=f"https://example.invalid/pull/{number}",
        head_sha=head_sha,
        listing_head_sha=head_sha,
        post_files_head_sha=head_sha,
    )


AFFECTING = report.Impact(True, ("x：成功率／排行計算或顯示",))
NOT_AFFECTING = report.Impact(False, ("1 個變更檔案都不在成功率／排行路徑",))


# --- rule: does this PR change success rates or the ranking -------------------------------


@pytest.mark.parametrize(
    ("paths", "status", "expected"),
    [
        (("tests/unit/test_x.py", "docs/research/r.json", "tools/msa_merge.py"), "modified", False),
        (("AGENTS.md", "src/lottolab/README.md", ".github/workflows/ci.yml"), "modified", False),
        (("src/lottolab/application/replay_official_ranking.py",), "modified", True),
        (("src/lottolab/domain/strategy_success_measurement.py",), "modified", True),
        (("src/lottolab/application/biglotto_layout_replay.py",), "modified", True),
        (("frontend/src/api/rankingMatrix.ts",), "modified", True),
        (("frontend/src/features/ranking-matrix/OfficialRankingPanel.vue",), "modified", True),
        (
            ("frontend/src/features/ranking-matrix/__tests__/OfficialRankingPanel.test.ts",),
            "modified",
            False,
        ),
        (
            ("frontend/src/features/ranking-matrix/components/LayoutWinProbabilityGap.vue",),
            "modified",
            False,
        ),
        (("src/lottolab/strategies/adapters/new_adapter.py",), "added", True),
        (("src/lottolab/domain/biglotto_full_strategy_catalog.py",), "modified", True),
        (("src/lottolab/infrastructure/task_catalog.py",), "modified", False),
        (("src/lottolab/research/p638_k9_tree_bound_r1.py",), "added", False),
        (("src/lottolab/research/b649_chained_upper_bounds_r1.py",), "modified", True),
        (("data/databases/lottolab.db",), "modified", True),
        (("contracts/openapi.json", "frontend/src/api/generated/openapi.d.ts"), "modified", False),
        (("src/lottolab/infrastructure/official_draw_sync.py",), "added", False),
    ],
)
def test_changed_paths_decide_impact(paths: tuple[str, ...], status: str, expected: bool) -> None:
    assert _affects(_files(*paths, status=status)) is expected


def test_author_label_marks_impact_even_for_docs_only_change() -> None:
    impact = report.classify_impact(_files("docs/x.md"), labels=("affects-ranking",), title="Docs")
    assert impact.affects
    assert impact.reasons == ("標籤：affects-ranking",)


def test_title_alone_does_not_mark_impact_but_is_noted() -> None:
    impact = report.classify_impact(
        _files("tools/msa_ranking_trust_audit.py", "tests/unit/test_msa_ranking_trust_audit.py"),
        labels=(),
        title="Fix structural ranking audit pair identity",
    )
    assert not impact.affects
    assert "標題提到排行或成功率" in impact.reasons[0]
    assert impact.reasons[0].startswith("2 個變更檔案")


def test_empty_pr_does_not_change_ranking() -> None:
    impact = report.classify_impact([], labels=(), title="[驗收未完成] 回放")
    assert impact.empty
    finding = report.evaluate(_pr(title="[驗收未完成] 回放", draft=True), impact)
    assert finding.verdict is Verdict.NEEDS_FILE_REVIEW
    assert finding.suggested == finding.current
    assert any("檔案為零" in reason or "檔案清單為空" in reason for reason in finding.reasons)
    assert not any("自動合併開" in reason for reason in finding.reasons)


def test_truncated_file_list_is_treated_as_affecting() -> None:
    impact = report.classify_impact(
        _files("docs/a.md"), labels=(), title="Big", files_complete=False
    )
    assert impact.affects
    assert "清單不完整" in impact.reasons[0]


def test_many_affecting_paths_are_summarised() -> None:
    files = _files(*(f"src/lottolab/strategies/s{i}.py" for i in range(5)))
    impact = report.classify_impact(files, labels=(), title="t")
    assert impact.reasons[-1] == "另有 2 個檔案"
    assert len(impact.reasons) == 4


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("真實資料驗收：PASS（APFS 複本，唯讀）", True),
        ("- 正式庫 APFS 複本真實資料驗收已通過", True),
        ("Real-data acceptance passed on the APFS clone.", True),
        ("真實資料驗收 PASS?", False),
        ("Real-data acceptance passed?", False),
        ("Real-data acceptance passed?!", False),
        ("真實資料驗收 PASS？", False),
        ("真實資料驗收 PASS！?", False),
        ("- **NOT RUN** 真實資料驗收由原線另行處理", False),
        ("真實資料驗收尚未通過", False),
        ("CI 通過；真實資料驗收失敗", False),
        ("CI 通過；真實資料驗收不完整", False),
        ("真實資料驗收：尚無結果；CI 通過", False),
        ("真實資料驗收：沒有通過", False),
        ("Real-data acceptance was unsuccessful; CI passed", False),
        ("CI 通過；真實資料驗收未知", False),
        ("CI PASS; real-data acceptance inconclusive", False),
        ("CI 通過 真實資料驗收", False),
        ("CI passed real-data acceptance", False),
        ("real-data acceptance (CI passed)", False),
        ("CI passed; real-data acceptance: no result", False),
        ("CI failed; 真實資料驗收 PASS", True),
        ("CI fail; real-data acceptance passed on the APFS clone", True),
        ("驗收狀態：A1、A2、A3 PASS。", False),
        ("真實資料驗收待 Owner 執行後通過", False),
        ("CI 通過，真實資料驗收未執行", False),
        ("真實資料驗收：PASS\n更正：真實資料驗收 FAIL", False),
        ("> 真實資料驗收：PASS", False),
        ("範例：真實資料驗收：PASS", False),
        ("```text\n真實資料驗收：PASS\n```", False),
        ("真實資料驗收：PASS\n一般 CI PASS", True),
        ("若真實資料驗收通過，才可合併", False),
        ("- [ ] 真實資料驗收通過", False),
        ("<!-- 真實資料驗收 PASS -->", False),
        ("""<!-- reviewer note
真實資料驗收 PASS
--> """, False),
        ("- [ ] Real-data acceptance passed", False),
        ("", False),
    ],
)
def test_real_data_acceptance_claim(body: str, expected: bool) -> None:
    assert report.claims_real_data_acceptance(body) is expected


# --- state comparison -----------------------------------------------------------------------


def test_non_affecting_draft_with_tag_should_be_ready() -> None:
    finding = report.evaluate(_pr(title="[驗收未完成] tool", draft=True), NOT_AFFECTING)
    assert finding.verdict is Verdict.MISMATCH
    assert finding.suggested == report.PrState(draft=False, tagged=False, auto_merge=True)
    assert finding.reasons[0].startswith("不改動成功率或排行")


def test_affecting_draft_with_tag_is_consistent() -> None:
    finding = report.evaluate(_pr(title="[驗收未完成] ranking", draft=True), AFFECTING)
    assert finding.verdict is Verdict.CONSISTENT
    assert finding.suggested == finding.current


def test_affecting_ready_without_acceptance_record_needs_confirmation() -> None:
    finding = report.evaluate(_pr(title="Replay fix"), AFFECTING)
    assert finding.verdict is Verdict.NEEDS_CONFIRMATION
    assert finding.suggested == report.PrState(draft=True, tagged=True, auto_merge=False)


def test_affecting_ready_with_acceptance_record_follows_ready_rule() -> None:
    body = f"真實資料驗收：PASS（head SHA: {HEAD_A}）"
    waiting = report.evaluate(_pr(title="Replay fix", body=body), AFFECTING)
    done = report.evaluate(_pr(title="Replay fix", body=body, auto_merge=True), AFFECTING)
    assert waiting.verdict is Verdict.OWNER_AUTO_MERGE
    assert done.verdict is Verdict.CONSISTENT


def test_affecting_text_claim_without_matching_head_sha_stays_unconfirmed() -> None:
    finding = report.evaluate(
        _pr(body="Real-data acceptance passed on the APFS clone.", auto_merge=True),
        AFFECTING,
    )
    assert finding.acceptance_claimed
    assert not finding.acceptance_matches_head
    assert finding.verdict is Verdict.NEEDS_CONFIRMATION
    assert finding.suggested == finding.current


@pytest.mark.parametrize(
    "body",
    [
        f"Real-data acceptance passed. Verified another PR head SHA: {HEAD_A}.",
        f"Real-data acceptance passed for another PR (head SHA: {HEAD_A}).",
        f"Real-data acceptance passed (head SHA: {HEAD_B}).",
        f"Real-data acceptance passed (head SHA: `{HEAD_A}`).",
        f"Real-data acceptance passed.\n```text\nhead SHA: {HEAD_A}\n```",
    ],
)
def test_other_or_code_sha_does_not_verify_acceptance(body: str) -> None:
    finding = report.evaluate(_pr(body=body, auto_merge=True), AFFECTING)
    assert finding.acceptance_claimed
    assert not finding.acceptance_matches_head
    assert finding.verdict is Verdict.NEEDS_CONFIRMATION


def test_same_head_sha_explicitly_bound_to_acceptance_is_verified() -> None:
    body = f"Real-data acceptance passed on the APFS clone (acceptance head SHA: {HEAD_A})."
    finding = report.evaluate(_pr(body=body, auto_merge=True), AFFECTING)
    assert finding.acceptance_claimed
    assert finding.acceptance_matches_head
    assert finding.acceptance_sha == HEAD_A
    assert finding.verdict is Verdict.CONSISTENT


def test_listing_and_detail_head_mismatch_blocks_stale_acceptance_claim() -> None:
    routes = {
        f"repos/{REPO}/pulls?state=open&per_page=100&page=1": [
            _pull_row(
                1,
                "List title",
                draft=False,
                auto_merge=True,
                body=f"Real-data acceptance passed (head SHA: {HEAD_A}).",
                head_sha=HEAD_A,
            )
        ],
        f"repos/{REPO}/pulls/1": {
            **_pull_row(
                1,
                "Detail title",
                draft=True,
                auto_merge=False,
                body="Real-data acceptance not run.",
                head_sha=HEAD_B,
            ),
            "changed_files": 1,
        },
        f"repos/{REPO}/pulls/1/files?per_page=100&page=1": [
            {"filename": "src/lottolab/strategies/sample.py", "status": "modified"}
        ],
    }
    finding = report.collect_findings(report.GhApiReader(RecordingGh(routes)), REPO)[0]
    assert finding.title == "Detail title"
    assert finding.current == report.PrState(draft=True, tagged=False, auto_merge=False)
    assert finding.listing_head_sha == HEAD_A
    assert finding.head_sha == HEAD_B
    assert not finding.acceptance_claimed
    assert not finding.acceptance_matches_head
    assert finding.verdict is Verdict.NEEDS_CONFIRMATION
    assert any("head" in reason for reason in finding.reasons)


def test_head_missing_or_detail_query_error_stays_uncertain() -> None:
    no_head_routes = {
        f"repos/{REPO}/pulls?state=open&per_page=100&page=1": [
            _pull_row(1, "Ranking", draft=False, auto_merge=True, head_sha=None)
        ],
        f"repos/{REPO}/pulls/1": {
            **_pull_row(
                1,
                "Ranking",
                draft=False,
                auto_merge=True,
                body=f"Real-data acceptance passed (head SHA: {HEAD_A}).",
                head_sha=None,
            ),
            "changed_files": 1,
        },
        f"repos/{REPO}/pulls/1/files?per_page=100&page=1": [
            {"filename": "src/lottolab/strategies/sample.py", "status": "modified"}
        ],
    }
    missing_head = report.collect_findings(
        report.GhApiReader(RecordingGh(no_head_routes)), REPO
    )[0]
    assert missing_head.verdict is Verdict.NEEDS_CONFIRMATION
    assert not missing_head.acceptance_matches_head
    assert missing_head.head_sha is None

    query_error = report.collect_findings(report.GhApiReader(RecordingGh({
        f"repos/{REPO}/pulls?state=open&per_page=100&page=1": [
            _pull_row(1, "Ranking", draft=False, auto_merge=True)
        ]
    })), REPO)[0]
    assert query_error.verdict in {Verdict.NEEDS_CONFIRMATION, Verdict.NEEDS_FILE_REVIEW}
    assert not query_error.acceptance_matches_head
    assert any("無法讀取 PR" in reason or "檔案" in reason for reason in query_error.reasons)


def test_file_api_error_remains_visible_with_declared_count_mismatch() -> None:
    routes = {
        f"repos/{REPO}/pulls?state=open&per_page=100&page=1": [
            _pull_row(1, "Ranking", draft=False, auto_merge=True)
        ],
        f"repos/{REPO}/pulls/1": {
            **_pull_row(1, "Ranking", draft=False, auto_merge=True),
            "changed_files": 1,
        },
    }
    finding = report.collect_findings(report.GhApiReader(RecordingGh(routes)), REPO)[0]
    assert finding.verdict is Verdict.NEEDS_FILE_REVIEW
    assert any("無法讀取變更檔案清單" in reason for reason in finding.reasons)
    assert any("宣告 1 個檔案" in reason for reason in finding.reasons)


def test_file_pagination_head_change_stays_uncertain() -> None:
    details = [
        {
            **_pull_row(
                1,
                "Ranking",
                draft=False,
                auto_merge=True,
                body=f"Real-data acceptance passed (head SHA: {HEAD_A}).",
                head_sha=HEAD_A,
            ),
            "changed_files": 101,
        },
        {
            **_pull_row(
                1,
                "Ranking",
                draft=False,
                auto_merge=True,
                body=f"Real-data acceptance passed (head SHA: {HEAD_A}).",
                head_sha=HEAD_B,
            ),
            "changed_files": 101,
        },
    ]
    gh = SequencedGh(
        {
            f"repos/{REPO}/pulls?state=open&per_page=100&page=1": [[
                _pull_row(1, "Ranking", draft=False, auto_merge=True, head_sha=HEAD_A)
            ]],
            f"repos/{REPO}/pulls/1": details,
            f"repos/{REPO}/pulls/1/files?per_page=100&page=1": [[
                {"filename": f"docs/{index}.md", "status": "modified"}
                for index in range(100)
            ]],
            f"repos/{REPO}/pulls/1/files?per_page=100&page=2": [[
                {"filename": "docs/last.md", "status": "modified"}
            ]],
        }
    )
    finding = report.collect_findings(report.GhApiReader(gh), REPO)[0]
    assert finding.listing_head_sha == HEAD_A
    assert finding.head_sha == HEAD_A
    assert finding.post_files_head_sha == HEAD_B
    assert finding.verdict is Verdict.NEEDS_CONFIRMATION
    assert not finding.acceptance_matches_head
    assert any("分頁" in reason or "head" in reason for reason in finding.reasons)


def test_detail_snapshot_fields_are_used_and_rechecked_after_pagination() -> None:
    detail = {
        **_pull_row(
            1,
            "Detail snapshot title",
            draft=False,
            auto_merge=False,
            body=f"Real-data acceptance passed (head SHA: {HEAD_A}).",
            head_sha=HEAD_A,
        ),
        "changed_files": 1,
    }
    listing = _pull_row(
        1,
        "Stale list title",
        draft=True,
        auto_merge=True,
        body="Real-data acceptance not run.",
        head_sha=HEAD_A,
    )
    routes = {
        f"repos/{REPO}/pulls?state=open&per_page=100&page=1": [listing],
        f"repos/{REPO}/pulls/1": detail,
        f"repos/{REPO}/pulls/1/files?per_page=100&page=1": [
            {"filename": "src/lottolab/strategies/sample.py", "status": "modified"}
        ],
    }
    finding = report.collect_findings(report.GhApiReader(RecordingGh(routes)), REPO)[0]
    assert finding.title == "Detail snapshot title"
    assert finding.current == report.PrState(draft=False, tagged=False, auto_merge=False)
    assert finding.acceptance_claimed
    assert finding.acceptance_matches_head
    assert finding.verdict is Verdict.OWNER_AUTO_MERGE


@pytest.mark.parametrize(
    ("field", "updated_value"),
    [
        ("title", "Changed title"),
        ("body", "Real-data acceptance not run."),
        ("draft", True),
        ("auto_merge", None),
        ("changed_files", 2),
    ],
)
def test_detail_snapshot_change_during_pagination_blocks_acceptance(
    field: str, updated_value: object
) -> None:
    before = {
        **_pull_row(
            1,
            "Ranking",
            draft=False,
            auto_merge=True,
            body=f"Real-data acceptance passed (head SHA: {HEAD_A}).",
            head_sha=HEAD_A,
        ),
        "changed_files": 1,
    }
    after = dict(before)
    after[field] = updated_value
    gh = SequencedGh(
        {
            f"repos/{REPO}/pulls?state=open&per_page=100&page=1": [[
                _pull_row(1, "Ranking", draft=False, auto_merge=True, head_sha=HEAD_A)
            ]],
            f"repos/{REPO}/pulls/1": [before, after],
            f"repos/{REPO}/pulls/1/files?per_page=100&page=1": [[
                {"filename": "src/lottolab/strategies/sample.py", "status": "modified"}
            ]],
        }
    )
    finding = report.collect_findings(report.GhApiReader(gh), REPO)[0]
    assert finding.acceptance_claimed
    assert not finding.acceptance_matches_head
    assert finding.verdict is Verdict.NEEDS_CONFIRMATION
    assert any("PR 詳細資料" in reason for reason in finding.reasons)


def test_markdown_and_json_keep_verifiable_head_provenance(
    capsys: pytest.CaptureFixture[str],
) -> None:
    body = f"Real-data acceptance passed on the APFS clone (acceptance head SHA: {HEAD_A})."
    routes = {
        f"repos/{REPO}/pulls?state=open&per_page=100&page=1": [
            _pull_row(1, "List title", draft=True, auto_merge=False, head_sha=HEAD_A)
        ],
        f"repos/{REPO}/pulls/1": {
            **_pull_row(
                1,
                "Detail title",
                draft=False,
                auto_merge=False,
                body=body,
                head_sha=HEAD_A,
            ),
            "changed_files": 1,
        },
        f"repos/{REPO}/pulls/1/files?per_page=100&page=1": [
            {"filename": "src/lottolab/strategies/sample.py", "status": "modified"}
        ],
    }
    finding = report.collect_findings(report.GhApiReader(RecordingGh(routes)), REPO)[0]
    assert report.main(
        ["--repo", REPO, "--json"], reader=report.GhApiReader(RecordingGh(routes))
    ) == 0
    payload = json.loads(capsys.readouterr().out)["pulls"][0]
    assert payload["listing_head_sha"] == HEAD_A
    assert payload["head_sha"] == HEAD_A
    assert payload["post_files_head_sha"] == HEAD_A
    assert payload["changed_files"] == 1
    assert payload["acceptance_claimed"] is True
    assert payload["acceptance_sha"] == HEAD_A
    assert payload["acceptance_matches_head"] is True
    markdown = report.render_markdown([finding], repo=REPO, show_all=True)
    assert HEAD_A in markdown
    assert "驗收 SHA" in markdown


def test_empty_pr_keeps_existing_state_without_recommending_auto_merge() -> None:
    impact = report.classify_impact([], labels=(), title="data delivery")
    pr = _pr(number=685, title="data delivery", draft=True, auto_merge=False)
    finding = report.evaluate(pr, impact)
    assert finding.verdict is Verdict.NEEDS_FILE_REVIEW
    assert finding.suggested == finding.current
    assert not finding.suggested.auto_merge


def test_needs_file_review_findings_appear_once_in_default_and_all_markdown(
    capsys: pytest.CaptureFixture[str],
) -> None:
    pulls = [
        _pull_row(number, "empty", draft=True, auto_merge=False)
        for number in (685, 694)
    ]
    routes: dict[str, object] = {
        f"repos/{REPO}/pulls?state=open&per_page=100&page=1": pulls,
    }
    for number in (685, 694):
        routes[f"repos/{REPO}/pulls/{number}"] = {
            **_pull_row(number, "empty", draft=True, auto_merge=False),
            "changed_files": 0,
        }
        routes[f"repos/{REPO}/pulls/{number}/files?per_page=100&page=1"] = []

    assert (
        report.main(["--repo", REPO, "--json"], reader=report.GhApiReader(RecordingGh(routes)))
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert len(payload["pulls"]) == 2
    assert [row["verdict"] for row in payload["pulls"]] == [
        Verdict.NEEDS_FILE_REVIEW.value,
        Verdict.NEEDS_FILE_REVIEW.value,
    ]

    findings = report.collect_findings(report.GhApiReader(RecordingGh(routes)), REPO)
    for markdown in (
        report.render_markdown(findings, repo=REPO),
        report.render_markdown(findings, repo=REPO, show_all=True),
    ):
        assert markdown.count("| #685 |") == 1
        assert markdown.count("| #694 |") == 1


def test_real_zero_file_prs_are_not_suggested_ready_or_auto_merge() -> None:
    pulls = [
        _pull_row(number, "empty", draft=True, auto_merge=False)
        for number in (685, 694)
    ]
    routes: dict[str, object] = {
        f"repos/{REPO}/pulls?state=open&per_page=100&page=1": pulls,
        f"repos/{REPO}/pulls/685": {
            **_pull_row(685, "empty", draft=True, auto_merge=False),
            "changed_files": 0,
        },
        f"repos/{REPO}/pulls/694": {
            **_pull_row(694, "empty", draft=True, auto_merge=False),
            "changed_files": 0,
        },
        f"repos/{REPO}/pulls/685/files?per_page=100&page=1": [],
        f"repos/{REPO}/pulls/694/files?per_page=100&page=1": [],
    }
    findings = report.collect_findings(report.GhApiReader(RecordingGh(routes)), REPO)
    assert [finding.number for finding in findings] == [694, 685]
    assert all(finding.verdict is Verdict.NEEDS_FILE_REVIEW for finding in findings)
    assert all(finding.suggested == finding.current for finding in findings)
    assert all(not finding.suggested.auto_merge for finding in findings)


def test_incomplete_or_mismatched_changed_file_list_needs_review() -> None:
    rows = [
        {"filename": "docs/a.md", "status": "added"},
        {"filename": "", "status": "modified"},
    ]
    routes: dict[str, object] = {
        f"repos/{REPO}/pulls?state=open&per_page=100&page=1": [
            _pull_row(5, "empty metadata", draft=False, auto_merge=False)
        ],
        f"repos/{REPO}/pulls/5": {
            **_pull_row(5, "empty metadata", draft=False, auto_merge=False),
            "changed_files": 2,
        },
        f"repos/{REPO}/pulls/5/files?per_page=100&page=1": rows,
    }
    finding = report.collect_findings(report.GhApiReader(RecordingGh(routes)), REPO)[0]
    assert finding.verdict is Verdict.NEEDS_FILE_REVIEW
    assert finding.suggested == finding.current
    assert any("宣告 2 個檔案" in reason for reason in finding.reasons)


def test_missing_detail_count_keeps_zero_file_result_unknown() -> None:
    routes: dict[str, object] = {
        f"repos/{REPO}/pulls?state=open&per_page=100&page=1": [
            _pull_row(685, "zero files but count unavailable", draft=True, auto_merge=False)
        ],
        # The list endpoint omits changed_files by design; a malformed detail response
        # must not turn an empty files response into a known zero-file PR.
        f"repos/{REPO}/pulls/685": _pull_row(
            685, "zero files but count unavailable", draft=True, auto_merge=False
        ),
        f"repos/{REPO}/pulls/685/files?per_page=100&page=1": [],
    }
    finding = report.collect_findings(report.GhApiReader(RecordingGh(routes)), REPO)[0]
    assert finding.verdict is Verdict.NEEDS_FILE_REVIEW
    assert finding.suggested == finding.current
    assert not finding.suggested.auto_merge
    assert any("缺少有效的 changed_files 數量" in reason for reason in finding.reasons)


def test_missing_or_blank_file_paths_make_the_file_list_incomplete() -> None:
    for rows in ([{"status": "added"}], [{"filename": "   ", "status": "added"}]):
        files, complete = report.list_changed_files(
            report.GhApiReader(
                RecordingGh(
                    {f"repos/{REPO}/pulls/1/files?per_page=100&page=1": rows}
                )
            ),
            REPO,
            1,
        )
        assert files == []
        assert not complete


def test_ready_pr_with_tag_is_mismatch_and_names_the_ci_gate() -> None:
    finding = report.evaluate(_pr(title="[驗收未完成] tool"), NOT_AFFECTING)
    assert finding.verdict is Verdict.MISMATCH
    assert any("acceptance-title" in reason for reason in finding.reasons)


def test_tag_not_at_title_start_is_mismatch() -> None:
    finding = report.evaluate(_pr(title="排行修正 [驗收未完成]", draft=True), AFFECTING)
    assert finding.verdict is Verdict.MISMATCH
    assert any("標題開頭" in reason for reason in finding.reasons)


def test_auto_merge_on_a_pending_pr_is_mismatch() -> None:
    finding = report.evaluate(
        _pr(title="[驗收未完成] ranking", draft=True, auto_merge=True), AFFECTING
    )
    assert finding.verdict is Verdict.MISMATCH


def test_non_affecting_ready_without_auto_merge_waits_for_owner() -> None:
    finding = report.evaluate(_pr(title="Add tool"), NOT_AFFECTING)
    assert finding.verdict is Verdict.OWNER_AUTO_MERGE


# --- read-only GitHub access ----------------------------------------------------------------


class RecordingGh:
    """Stands in for the ``gh`` binary; serves canned JSON and records every argv."""

    def __init__(self, routes: Mapping[str, object]) -> None:
        self.routes = dict(routes)
        self.calls: list[list[str]] = []

    def __call__(self, argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        args = list(argv)
        self.calls.append(args)
        path = args[-1]
        if path not in self.routes:
            return subprocess.CompletedProcess(args, 1, "", f"unexpected path {path}")
        return subprocess.CompletedProcess(args, 0, json.dumps(self.routes[path]), "")


class SequencedGh:
    """Serve a sequence of fake API responses for calls that observe changing state."""

    def __init__(self, responses: Mapping[str, Sequence[object]]) -> None:
        self.responses = {path: list(values) for path, values in responses.items()}
        self.calls: list[list[str]] = []

    def __call__(self, argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        args = list(argv)
        self.calls.append(args)
        path = args[-1]
        queued = self.responses.get(path)
        if not queued:
            return subprocess.CompletedProcess(args, 1, "", f"unexpected path {path}")
        payload = queued.pop(0) if len(queued) > 1 else queued[0]
        return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")


def _pull_row(
    number: int,
    title: str,
    *,
    draft: bool,
    auto_merge: bool,
    body: str | None = None,
    head_sha: str | None = HEAD_A,
) -> dict[str, object]:
    return {
        "number": number,
        "title": title,
        "draft": draft,
        "auto_merge": {"merge_method": "merge"} if auto_merge else None,
        "labels": [],
        "body": body,
        "html_url": f"https://example.invalid/pull/{number}",
        "head": {"sha": head_sha} if head_sha is not None else None,
    }


def _routes() -> dict[str, object]:
    return {
        f"repos/{REPO}/pulls?state=open&per_page=100&page=1": [
            _pull_row(3, "[驗收未完成] tool only", draft=True, auto_merge=False),
            _pull_row(2, "[驗收未完成] 排行", draft=True, auto_merge=False),
            _pull_row(1, "Docs", draft=False, auto_merge=True),
        ],
        f"repos/{REPO}/pulls/3": {
            **_pull_row(3, "[驗收未完成] tool only", draft=True, auto_merge=False),
            "changed_files": 1,
        },
        f"repos/{REPO}/pulls/2": {
            **_pull_row(2, "[驗收未完成] 排行", draft=True, auto_merge=False),
            "changed_files": 1,
        },
        f"repos/{REPO}/pulls/1": {
            **_pull_row(1, "Docs", draft=False, auto_merge=True),
            "changed_files": 1,
        },
        f"repos/{REPO}/pulls/3/files?per_page=100&page=1": [
            {"filename": "tools/msa_delete.py", "status": "modified"}
        ],
        f"repos/{REPO}/pulls/2/files?per_page=100&page=1": [
            {
                "filename": "src/lottolab/application/replay_official_ranking.py",
                "status": "modified",
            }
        ],
        f"repos/{REPO}/pulls/1/files?per_page=100&page=1": [
            {"filename": "docs/a.md", "status": "added"}
        ],
    }


def test_report_issues_only_get_requests_to_listing_endpoints(
    capsys: pytest.CaptureFixture[str],
) -> None:
    gh = RecordingGh(_routes())
    assert report.main(["--repo", REPO], reader=report.GhApiReader(gh)) == 0

    assert len(gh.calls) == 10
    for argv in gh.calls:
        assert argv[:2] == ["gh", "api"]
        assert argv[argv.index("--method") + 1] == "GET"
        assert argv.count("--method") == 1
        assert not WRITE_FLAGS.intersection(argv)
        assert not any(arg.startswith(("-f", "-F", "--field", "--raw-field")) for arg in argv)
    out = capsys.readouterr().out
    assert report.READ_ONLY_NOTICE in out
    assert "| #3 |" in out
    assert "一致：#2、#1" in out


def test_report_reads_through_an_injected_reader_only() -> None:
    gh = RecordingGh(_routes())

    class GetOnlyReader:
        def __init__(self) -> None:
            self.paths: list[str] = []

        def get(self, path: str) -> object:
            self.paths.append(path)
            return json.loads(gh([path]).stdout)

    reader = GetOnlyReader()
    findings = report.collect_findings(reader, REPO)
    assert [f.verdict for f in findings] == [
        Verdict.MISMATCH,
        Verdict.CONSISTENT,
        Verdict.CONSISTENT,
    ]
    assert all(report.gh_get_argv(path)[3] == "GET" for path in reader.paths)


@pytest.mark.parametrize(
    "path",
    [
        "repos/o/r/pulls/1/merge",
        "repos/o/r/issues/1/labels",
        "repos/o/r/pulls/1/requested_reviewers",
        "graphql",
        "repos/o/r/pulls?state=open -X PATCH",
        "repos/o/r/pulls/1/files?x=1 -f title=y",
    ],
)
def test_reader_refuses_paths_outside_the_listing_allow_list(path: str) -> None:
    gh = RecordingGh({})
    with pytest.raises(ValueError, match="refusing"):
        report.GhApiReader(gh).get(path)
    assert gh.calls == []


def test_tool_source_names_no_write_method() -> None:
    source = Path(report.__file__).read_text(encoding="utf-8")
    constants = {
        node.value
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }
    assert not {"POST", "PATCH", "PUT", "DELETE", "-f", "-F", "--field", "--input"} & constants
    assert "subprocess.run" in source
    assert source.count("subprocess.run(") == 1


def test_pull_list_is_paginated() -> None:
    first = [_pull_row(n, f"PR {n}", draft=False, auto_merge=True) for n in range(200, 100, -1)]
    routes: dict[str, object] = {
        f"repos/{REPO}/pulls?state=open&per_page=100&page=1": first,
        f"repos/{REPO}/pulls?state=open&per_page=100&page=2": [
            _pull_row(7, "PR 7", draft=False, auto_merge=True)
        ],
    }
    pulls = report.list_open_pulls(report.GhApiReader(RecordingGh(routes)), REPO)
    assert len(pulls) == 101
    assert pulls[-1].number == 7


def test_gh_failure_is_reported_without_traceback(capsys: pytest.CaptureFixture[str]) -> None:
    assert report.main(["--repo", REPO], reader=report.GhApiReader(RecordingGh({}))) == 1
    assert "錯誤" in capsys.readouterr().err


def test_json_output_carries_notice_and_verdicts(capsys: pytest.CaptureFixture[str]) -> None:
    assert (
        report.main(["--repo", REPO, "--json"], reader=report.GhApiReader(RecordingGh(_routes())))
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["notice"] == report.READ_ONLY_NOTICE
    assert [row["verdict"] for row in payload["pulls"]] == ["不一致", "一致", "一致"]
