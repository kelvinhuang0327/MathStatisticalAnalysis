"""Synthetic coverage for the frozen-assertion review helper."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from tools import msa_frozen_assertion_diff as detector


def _git(root: Path, *args: str) -> str:
    environment = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    result = subprocess.run(
        ["git", *args], cwd=root, capture_output=True, check=True, text=True, env=environment
    )
    return result.stdout.strip()


def _history(tmp_path: Path, old: str, new: str) -> tuple[Path, str, str]:
    repo = tmp_path / "synthetic-repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "--quiet", "-b", "main")
    _git(repo, "config", "user.name", "Synthetic Test")
    _git(repo, "config", "user.email", "synthetic@example.invalid")
    _git(repo, "config", "commit.gpgsign", "false")
    test_file = repo / "tests" / "unit" / "test_policy.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text(old, encoding="utf-8")
    _git(repo, "add", "tests")
    _git(repo, "commit", "--quiet", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    test_file.write_text(new, encoding="utf-8")
    _git(repo, "add", "tests")
    _git(repo, "commit", "--quiet", "-m", "change")
    head = _git(repo, "rev-parse", "HEAD")
    return repo, base, head


def _finding(tmp_path: Path, old: str, new: str) -> tuple[detector.Finding, ...]:
    repo, base, head = _history(tmp_path, old, new)
    return detector.compare(str(repo), base, head).findings


@pytest.mark.parametrize(
    ("old_assert", "new_assert", "expected_category"),
    [
        (
            'assert digest == "' + "a" * 64 + '"',
            'assert digest == "' + "b" * 64 + '"',
            "pinned_value_changed",
        ),
        ("assert len(draw_ids) == 100", "assert len(draw_ids) == 99", "pinned_value_changed"),
        ("assert threshold == 0.005", "assert threshold == 0.01", "pinned_value_changed"),
        ('assert mode == "EXPERIMENT"', "assert mode is not None", "pinned_value_changed"),
        ("assert p_value < threshold", "assert p_value <= threshold", "comparison_changed"),
        ("assert verify_hash(row)", "", "assertion_removed"),
    ],
)
def test_synthetic_frozen_changes_are_candidates(
    tmp_path: Path, old_assert: str, new_assert: str, expected_category: str
) -> None:
    old = f"def test_frozen_rule():\n    {old_assert}\n"
    new = (
        f"def test_frozen_rule():\n    {new_assert}\n"
        if new_assert
        else "def test_frozen_rule():\n    pass\n"
    )
    findings = _finding(tmp_path, old, new)
    assert len(findings) == 1
    assert findings[0].category == expected_category
    assert findings[0].test == "test_frozen_rule"
    assert findings[0].old_line == 2


def test_synthetic_weaker_boundary_is_labelled(tmp_path: Path) -> None:
    findings = _finding(
        tmp_path,
        "def test_boundary():\n    assert observed > lower\n",
        "def test_boundary():\n    assert observed >= lower\n",
    )
    assert len(findings) == 1
    assert "may weaken" in findings[0].reason


def test_module_level_pinned_constant_change_has_line_locations(tmp_path: Path) -> None:
    findings = _finding(
        tmp_path,
        "SELECTION_END = '115000100'\ndef test_selection_end():\n    assert end == SELECTION_END\n",
        "SELECTION_END = '115000099'\ndef test_selection_end():\n    assert end == SELECTION_END\n",
    )
    assert len(findings) == 1
    assert findings[0].category == "pinned_value_changed"
    assert findings[0].test == "(module constant SELECTION_END)"
    assert findings[0].old_line == findings[0].new_line == 1


def test_deleted_test_and_added_skip_are_reported(tmp_path: Path) -> None:
    repo, base, head = _history(
        tmp_path,
        "def test_removed():\n    assert frozen_hash == 'abc'\n"
        "\ndef test_kept():\n    assert True\n",
        "import pytest\n\n@pytest.mark.skip(reason='temporary')\n"
        "def test_kept():\n    assert True\n\n"
        "@pytest.mark.skip(reason='new')\ndef test_new_skipped():\n    assert True\n",
    )
    findings = detector.compare(str(repo), base, head).findings
    assert {finding.category for finding in findings} == {
        "test_removed",
        "test_skip_added",
        "test_added_skipped",
    }


def test_class_level_skip_added_targets_matched_test(tmp_path: Path) -> None:
    repo, base, head = _history(
        tmp_path,
        "import pytest\n\n"
        "class TestPredict:\n"
        "    def test_score(self):\n"
        "        assert score < 0.005\n",
        "import pytest\n\n"
        "@pytest.mark.skip(reason='later')\n"
        "class TestPredict:\n"
        "    def test_score(self):\n"
        "        assert score < 0.005\n",
    )

    report = detector.compare(str(repo), base, head)

    assert [(finding.category, finding.test) for finding in report.findings] == [
        ("test_skip_added", "TestPredict.test_score")
    ]
    assert report.unknown == ()


def test_class_level_non_strict_xfail_added_is_review_candidate(tmp_path: Path) -> None:
    repo, base, head = _history(
        tmp_path,
        "import pytest\n\n"
        "class TestPredict:\n"
        "    def test_score(self):\n"
        "        assert score < 0.005\n",
        "import pytest\n\n"
        "@pytest.mark.xfail(strict=False)\n"
        "class TestPredict:\n"
        "    def test_score(self):\n"
        "        assert score < 0.005\n",
    )

    report = detector.compare(str(repo), base, head)

    assert [(finding.category, finding.test) for finding in report.findings] == [
        ("test_xfail_added", "TestPredict.test_score")
    ]
    assert report.unknown == ()


def test_class_level_skipif_condition_change_is_reported(tmp_path: Path) -> None:
    repo, base, head = _history(
        tmp_path,
        "import pytest\n\n"
        "@pytest.mark.skipif(False, reason='platform')\n"
        "class TestConditional:\n"
        "    def test_score(self):\n"
        "        assert score < 0.005\n",
        "import pytest\n\n"
        "@pytest.mark.skipif(True, reason='platform')\n"
        "class TestConditional:\n"
        "    def test_score(self):\n"
        "        assert score < 0.005\n",
    )

    report = detector.compare(str(repo), base, head)

    assert [(finding.category, finding.test) for finding in report.findings] == [
        ("test_skipif_changed", "TestConditional.test_score")
    ]
    assert report.findings[0].old_line == report.findings[0].new_line == 3
    assert report.unknown == ()


@pytest.mark.parametrize(
    ("old_mark", "new_mark", "expected_category"),
    [
        ("@pytest.mark.skip(reason='later')\n", "", "test_skip_removed"),
        (
            "@pytest.mark.skip(reason='later')\n",
            "@pytest.mark.skip(reason='fixed')\n",
            "test_skip_changed",
        ),
    ],
)
def test_class_level_skip_removal_and_modification_have_direction(
    tmp_path: Path, old_mark: str, new_mark: str, expected_category: str
) -> None:
    old = (
        "import pytest\n\n"
        f"{old_mark}"
        "class TestPredict:\n"
        "    def test_score(self):\n"
        "        assert score < 0.005\n"
    )
    new = (
        "import pytest\n\n"
        f"{new_mark}"
        "class TestPredict:\n"
        "    def test_score(self):\n"
        "        assert score < 0.005\n"
    )

    findings = _finding(tmp_path, old, new)

    assert [(finding.category, finding.test) for finding in findings] == [
        (expected_category, "TestPredict.test_score")
    ]


def test_unchanged_class_skip_does_not_repeat_when_only_comment_changes(tmp_path: Path) -> None:
    repo, base, head = _history(
        tmp_path,
        "import pytest\n\n"
        "@pytest.mark.skip(reason='later')\n"
        "class TestPredict:\n"
        "    def test_score(self):\n"
        "        assert score < 0.005\n",
        "import pytest\n\n"
        "# triage note\n"
        "@pytest.mark.skip(\n"
        "    reason='later'\n"
        ")\n"
        "class TestPredict:\n"
        "    def test_score(self):\n"
        "        assert score < 0.005\n",
    )

    report = detector.compare(str(repo), base, head)

    assert report.findings == ()
    assert report.unknown == ()


@pytest.mark.parametrize(
    ("decorator", "expected_category"),
    [
        ("@unittest.skip('later')", "test_skip_added"),
        ("@unittest.skipIf(True, 'later')", "test_skipif_added"),
        ("@unittest.skipUnless(False, 'later')", "test_skipif_added"),
    ],
)
def test_class_skip_supports_unittest_decorators(
    tmp_path: Path, decorator: str, expected_category: str
) -> None:
    repo, base, head = _history(
        tmp_path,
        "import unittest\n\n"
        "class TestPredict:\n"
        "    def test_score(self):\n"
        "        assert score < 0.005\n",
        "import unittest\n\n"
        f"{decorator}\n"
        "class TestPredict:\n"
        "    def test_score(self):\n"
        "        assert score < 0.005\n",
    )

    report = detector.compare(str(repo), base, head)

    assert [(finding.category, finding.test) for finding in report.findings] == [
        (expected_category, "TestPredict.test_score")
    ]
    assert report.unknown == ()


def test_method_level_non_strict_xfail_is_still_reported(tmp_path: Path) -> None:
    repo, base, head = _history(
        tmp_path,
        "import pytest\n\n"
        "class TestPredict:\n"
        "    def test_score(self):\n"
        "        assert score < 0.005\n",
        "import pytest\n\n"
        "class TestPredict:\n"
        "    @pytest.mark.xfail(strict=False)\n"
        "    def test_score(self):\n"
        "        assert score < 0.005\n",
    )

    report = detector.compare(str(repo), base, head)

    assert [(finding.category, finding.test) for finding in report.findings] == [
        ("test_xfail_added", "TestPredict.test_score")
    ]
    assert report.unknown == ()


def test_nested_classes_and_same_named_methods_keep_distinct_scopes(tmp_path: Path) -> None:
    old = (
        "import pytest\n\n"
        "class Alpha:\n"
        "    def test_score(self):\n"
        "        assert score < 0.005\n\n"
        "class Beta:\n"
        "    def test_score(self):\n"
        "        assert score < 0.005\n\n"
        "class Outer:\n"
        "    class Inner:\n"
        "        def test_score(self):\n"
        "            assert score < 0.005\n"
    )
    new = (
        "import pytest\n\n"
        "class Alpha:\n"
        "    def test_score(self):\n"
        "        assert score < 0.005\n\n"
        "@pytest.mark.skip(reason='beta')\n"
        "class Beta:\n"
        "    def test_score(self):\n"
        "        assert score < 0.005\n\n"
        "class Outer:\n"
        "    @pytest.mark.xfail(strict=False)\n"
        "    class Inner:\n"
        "        def test_score(self):\n"
        "            assert score < 0.005\n"
    )

    findings = _finding(tmp_path, old, new)

    assert {(finding.category, finding.test) for finding in findings} == {
        ("test_skip_added", "Beta.test_score"),
        ("test_xfail_added", "Outer.Inner.test_score"),
    }


def test_dynamic_class_skipif_is_a_located_unknown(tmp_path: Path) -> None:
    repo, base, head = _history(
        tmp_path,
        "import pytest\n"
        "import sys\n\n"
        "class TestPredict:\n"
        "    def test_score(self):\n"
        "        assert score < 0.005\n",
        "import pytest\n"
        "import sys\n\n"
        "@pytest.mark.skipif(sys.platform == 'win32', reason='platform')\n"
        "class TestPredict:\n"
        "    def test_score(self):\n"
        "        assert score < 0.005\n",
    )

    report = detector.compare(str(repo), base, head)

    assert report.findings == ()
    assert len(report.unknown) == 1
    assert report.unknown[0].path == "tests/unit/test_policy.py"
    assert report.unknown[0].test == "TestPredict.test_score"
    assert report.unknown[0].line == 4
    assert "dynamic or missing condition" in report.unknown[0].reason
    assert "not evaluated" in report.unknown[0].reason


def test_class_skip_change_finds_every_test_without_duplicate_counts(tmp_path: Path) -> None:
    repo, base, head = _history(
        tmp_path,
        "import pytest\n\n"
        "class TestPredict:\n"
        "    def test_score(self):\n"
        "        assert score < 0.005\n\n"
        "    def test_hash(self):\n"
        "        assert digest == 'frozen'\n",
        "import pytest\n\n"
        "@pytest.mark.skip(reason='later')\n"
        "class TestPredict:\n"
        "    def test_score(self):\n"
        "        assert score < 0.005\n\n"
        "    def test_hash(self):\n"
        "        assert digest == 'frozen'\n",
    )

    report = detector.compare(str(repo), base, head)

    assert [(finding.category, finding.test) for finding in report.findings] == [
        ("test_skip_added", "TestPredict.test_hash"),
        ("test_skip_added", "TestPredict.test_score"),
    ]
    assert report.unknown == ()


def test_format_only_change_has_no_candidate_or_unknown(tmp_path: Path) -> None:
    repo, base, head = _history(
        tmp_path,
        "def test_format():\n    assert value == (1, 2)\n",
        "def test_format( ) :\n\n    assert (value == (1, 2))\n",
    )
    report = detector.compare(str(repo), base, head)
    assert report.findings == ()
    assert report.unknown == ()


def test_syntax_error_is_unknown(tmp_path: Path) -> None:
    repo, base, head = _history(
        tmp_path,
        "def test_syntax():\n    assert value == 1\n",
        "def test_syntax(:\n    assert value == 1\n",
    )
    report = detector.compare(str(repo), base, head)
    assert report.findings == ()
    assert len(report.unknown) == 1
    assert "syntax error" in report.unknown[0].reason


def test_uncovered_logic_change_is_unknown(tmp_path: Path) -> None:
    repo, base, head = _history(
        tmp_path,
        "def test_uncovered():\n    if enabled:\n        assert ready\n",
        "def test_uncovered():\n    if configured:\n        assert ready\n",
    )
    report = detector.compare(str(repo), base, head)
    assert report.findings == ()
    assert len(report.unknown) == 1
    assert "outside" in report.unknown[0].reason


def test_synthetic_denominators_are_explicit(tmp_path: Path) -> None:
    positives = [
        ('assert digest == "' + "a" * 64 + '"', 'assert digest == "' + "b" * 64 + '"'),
        ("assert len(draw_ids) == 100", "assert len(draw_ids) == 99"),
        ("assert threshold == 0.005", "assert threshold == 0.01"),
        ("assert verify_hash(row)", "pass"),
        ("assert score > limit", "assert score >= limit"),
        ("assert result == 'pinned'", "pass"),
    ]
    hits = 0
    for index, (old_assert, new_assert) in enumerate(positives):
        findings = _finding(
            tmp_path / str(index),
            f"def test_case():\n    {old_assert}\n",
            f"def test_case():\n    {new_assert}\n",
        )
        hits += int(bool(findings))
    # Ground truth is six intentional frozen-assertion regressions.
    assert (hits, len(positives)) == (6, 6)

    controls = _finding(
        tmp_path / "format-control",
        "def test_format():\n    assert value == 1\n",
        "def test_format( ) :\n    assert (value == 1)\n",
    )
    # Ground truth is no regression in this formatting-only control.
    false_positives = int(bool(controls))
    assert (false_positives, 1) == (0, 1)


def test_cli_prints_review_candidates(tmp_path: Path) -> None:
    repo, base, head = _history(
        tmp_path,
        "def test_hash():\n    assert digest == 'frozen'\n",
        "def test_hash():\n    assert digest == 'changed'\n",
    )
    environment = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            str(Path(detector.__file__)),
            "--base",
            base,
            "--head",
            head,
        ],
        cwd=repo,
        capture_output=True,
        check=False,
        text=True,
        env=environment,
    )
    assert result.returncode == 0, result.stderr
    assert "CANDIDATE pinned_value_changed" in result.stdout
    assert "test_policy.py:2 [test_hash]" in result.stdout


def test_renamed_test_file_does_not_look_deleted(tmp_path: Path) -> None:
    repo, base, _head = _history(
        tmp_path,
        "def test_existing():\n"
        "    assert value == 1\n"
        "    assert other == 2\n"
        "    assert third == 3\n"
        "    assert fourth == 4\n"
        "    assert fifth == 5\n"
        "    assert sixth == 6\n"
        "    assert seventh == 7\n"
        "    assert eighth == 8\n",
        "def test_existing():\n"
        "    assert (value == 1)\n"
        "    assert other == 2\n"
        "    assert third == 3\n"
        "    assert fourth == 4\n"
        "    assert fifth == 5\n"
        "    assert sixth == 6\n"
        "    assert seventh == 7\n"
        "    assert eighth == 8\n",
    )
    old_path = repo / "tests" / "unit" / "test_policy.py"
    new_path = repo / "tests" / "unit" / "test_renamed.py"
    _git(repo, "mv", str(old_path.relative_to(repo)), str(new_path.relative_to(repo)))
    _git(repo, "commit", "--quiet", "-m", "rename test file")
    report = detector.compare(str(repo), base, _git(repo, "rev-parse", "HEAD"))
    assert report.changed_python_tests == 1
    assert report.findings == ()
    assert report.unknown == ()


def test_deleted_module_constant_still_used_by_assertion_is_reported(tmp_path: Path) -> None:
    repo, base, head = _history(
        tmp_path,
        "from defaults import LIMIT\n"
        "LIMIT = 0.005\n"
        "def test_limit():\n"
        "    assert p < LIMIT\n",
        "from defaults import LIMIT\n"
        "def test_limit():\n"
        "    assert p < LIMIT\n",
    )
    report = detector.compare(str(repo), base, head)
    assert len(report.findings) == 1
    finding = report.findings[0]
    assert finding.category == "pinned_value_changed"
    assert finding.path == "tests/unit/test_policy.py"
    assert finding.test == "test_limit"
    assert finding.old_line == 2
    assert finding.new_line == 3
    assert "LIMIT" in finding.reason
    assert "unknown" in finding.reason.lower()
    assert len(report.unknown) == 1
    assert "LIMIT" in report.unknown[0].reason


def test_duplicate_test_definition_change_is_reported_as_unknown(tmp_path: Path) -> None:
    repo, base, head = _history(
        tmp_path,
        "def test_shadowed():\n"
        "    assert digest == 'frozen'\n"
        "def test_shadowed():\n"
        "    assert True\n",
        "def test_shadowed():\n"
        "    assert True\n",
    )
    report = detector.compare(str(repo), base, head)
    assert report.findings == ()
    assert len(report.unknown) == 1
    assert report.unknown[0].path == "tests/unit/test_policy.py"
    assert "duplicate" in report.unknown[0].reason.lower()
    assert "test_shadowed" in report.unknown[0].reason


def test_deleted_module_constant_in_duplicate_test_is_unknown(tmp_path: Path) -> None:
    repo, base, head = _history(
        tmp_path,
        "from defaults import LIMIT\n"
        "LIMIT = 0.005\n"
        "def test_shadowed():\n"
        "    assert p < LIMIT\n"
        "def test_shadowed():\n"
        "    assert True\n",
        "from defaults import LIMIT\n"
        "def test_shadowed():\n"
        "    assert p < LIMIT\n"
        "def test_shadowed():\n"
        "    assert True\n",
    )
    report = detector.compare(str(repo), base, head)
    assert report.findings == ()
    assert len(report.unknown) == 1
    assert "LIMIT" in report.unknown[0].reason
    assert "duplicate" in report.unknown[0].reason.lower()
