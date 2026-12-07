from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Protocol, cast


class _ModuleLoader(Protocol):
    def exec_module(self, module: ModuleType) -> None: ...


MODULE_PATH = Path(__file__).resolve().parents[2] / "tools" / "check_docs_readme_links.py"
SPEC = importlib.util.spec_from_file_location("check_docs_readme_links", MODULE_PATH)
assert SPEC is not None
CHECKER_LOADER = cast(_ModuleLoader | None, getattr(SPEC, "loader", None))
assert CHECKER_LOADER is not None
CHECKER = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = CHECKER
CHECKER_LOADER.exec_module(CHECKER)


def make_repo(tmp_path: Path, markdown: str, targets: tuple[str, ...] = ()) -> Path:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "README.md").write_text(markdown, encoding="utf-8")
    for target in targets:
        path = tmp_path / "docs" / target
        if target.endswith("/"):
            path.mkdir(parents=True, exist_ok=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("fixture\n", encoding="utf-8")
    return tmp_path


def test_checks_relative_encoded_and_angle_space_paths_with_query_and_fragment(
    tmp_path: Path,
) -> None:
    root = make_repo(
        tmp_path,
        "[plain](guide.md) [encoded](space%20name.md?mode=1#part) "
        "[angle](<folder with space/index.md>) [dir](decisions/)\n",
        ("guide.md", "space name.md", "folder with space/index.md", "decisions/"),
    )

    report = CHECKER.check_readme(root)

    assert report["status"] == "PASS"
    assert report["checked_links"] == 4
    assert report["issues"] == []


def test_skips_external_anchor_inline_code_and_fenced_code(tmp_path: Path) -> None:
    root = make_repo(
        tmp_path,
        "[web](https://example.invalid/missing) [mail](mailto:a@example.invalid) "
        "[anchor](#section) [same](?view=1) ` [inline](missing.md) `\n"
        "```md\n[example](also-missing.md)\n```\n",
    )

    report = CHECKER.check_readme(root)

    assert report["status"] == "PASS"
    assert report["checked_links"] == 0
    assert report["external_or_anchor_links"] == 4


def test_escaped_backticks_do_not_mask_a_local_link(tmp_path: Path) -> None:
    tick = "`"
    markdown = f"\\{tick} [missing](absent.md) {tick}\n"
    root = make_repo(tmp_path, markdown)

    report = CHECKER.check_readme(root)

    assert report["status"] == "FAIL"
    assert report["issues"][0]["code"] == "MISSING_LOCAL_TARGET"


def test_inline_code_delimiters_must_have_equal_backtick_run_lengths(
    tmp_path: Path,
) -> None:
    tick = "`"
    markdown = f"{tick} [missing](absent.md) {tick}{tick}\n"
    root = make_repo(tmp_path, markdown)

    report = CHECKER.check_readme(root)

    assert report["status"] == "FAIL"
    assert report["issues"][0]["code"] == "MISSING_LOCAL_TARGET"


def test_matching_double_backtick_runs_still_mask_inline_code(tmp_path: Path) -> None:
    tick = "`"
    markdown = f"{tick}{tick}[hidden](absent.md){tick}{tick}\n"
    root = make_repo(tmp_path, markdown)

    report = CHECKER.check_readme(root)

    assert report["status"] == "PASS"
    assert report["checked_links"] == 0


def test_reports_missing_local_target_and_line_number(tmp_path: Path) -> None:
    root = make_repo(tmp_path, "# Heading\n\n[missing](absent.md)\n")

    report = CHECKER.check_readme(root)

    assert report["status"] == "FAIL"
    assert report["issues"] == [{"code": "MISSING_LOCAL_TARGET", "line": 3, "target": "absent.md"}]


def test_rejects_repository_escape(tmp_path: Path) -> None:
    root = make_repo(tmp_path, "[escape](../../outside.md)\n")

    report = CHECKER.check_readme(root)

    assert report["status"] == "FAIL"
    assert report["issues"][0]["code"] == "INVALID_LOCAL_LINK"
    assert report["issues"][0]["target"] == "local target escapes repository root"


def test_rejects_malformed_percent_escape_and_unknown_scheme(tmp_path: Path) -> None:
    root = make_repo(tmp_path, "[bad](bad%2.md) [scheme](file:secret.txt)\n")

    report = CHECKER.check_readme(root)

    assert report["status"] == "FAIL"
    assert [issue["target"] for issue in report["issues"]] == [
        "malformed percent escape",
        "unsupported URL scheme",
    ]


def test_does_not_validate_external_or_fragment_percent_escapes(tmp_path: Path) -> None:
    root = make_repo(
        tmp_path,
        "[external](https://example.invalid/%bad) [anchor](#part%bad)\n",
    )

    report = CHECKER.check_readme(root)

    assert report["status"] == "PASS"
    assert report["checked_links"] == 0
    assert report["external_or_anchor_links"] == 2


def test_fails_closed_on_reference_and_html_link_forms(tmp_path: Path) -> None:
    root = make_repo(
        tmp_path,
        '[label][target]\n\n[target]: ./target.md\n\n<a href="target.md">html</a>\n',
        ("target.md",),
    )

    report = CHECKER.check_readme(root)

    assert report["status"] == "FAIL"
    assert {issue["code"] for issue in report["issues"]} == {
        "UNSUPPORTED_REFERENCE_LINK",
        "UNSUPPORTED_HTML_LINK",
    }


def test_fails_closed_on_shortcut_reference_definition_after_prose(tmp_path: Path) -> None:
    root = make_repo(
        tmp_path,
        "# Notes\n\n[shortcut]\n\n[shortcut]: missing.md\n",
    )

    report = CHECKER.check_readme(root)

    assert report["status"] == "FAIL"
    assert any(issue["code"] == "UNSUPPORTED_REFERENCE_LINK" for issue in report["issues"])


def test_fails_closed_on_reference_definitions_inside_block_containers(
    tmp_path: Path,
) -> None:
    cases = (
        "- outer\n  - inner\n    [ref]: missing.md\n\n[ref]\n",
        "# Notes\n\n> [ref]: missing.md\n\n[ref]\n",
        "- [ref]: ../../outside.md\n\n[ref]\n",
        "-\t[ref]: ../../outside.md\n\n[ref]\n",
        "> - [ref]: missing.md\n\n> [ref]\n",
        "- > [ref]: ../../outside.md\n\n  [ref]\n",
    )

    for index, markdown in enumerate(cases):
        case_root = tmp_path / str(index)
        case_root.mkdir()
        root = make_repo(case_root, markdown)

        report = CHECKER.check_readme(root)

        assert report["status"] == "FAIL", markdown
        assert any(issue["code"] == "UNSUPPORTED_REFERENCE_LINK" for issue in report["issues"]), (
            markdown
        )


def test_reference_like_text_inside_container_fenced_code_is_ignored(
    tmp_path: Path,
) -> None:
    cases = (
        "> ```md\n> [ref]: missing.md\n> [missing](absent.md)\n> ```\n",
        "- ```md\n  [ref]: missing.md\n  [missing](absent.md)\n  ```\n",
        "> - ```md\n>   [ref]: missing.md\n>   [missing](absent.md)\n>   ```\n",
    )

    for index, markdown in enumerate(cases):
        case_root = tmp_path / str(index)
        case_root.mkdir()
        root = make_repo(case_root, markdown)

        report = CHECKER.check_readme(root)

        assert report["status"] == "PASS", markdown
        assert report["checked_links"] == 0, markdown
        assert report["issues"] == [], markdown


def test_fails_closed_on_collapsed_reference_link(tmp_path: Path) -> None:
    root = make_repo(tmp_path, "[label][]\n")

    report = CHECKER.check_readme(root)

    assert report["status"] == "FAIL"
    assert report["issues"][0]["code"] == "UNSUPPORTED_REFERENCE_LINK"


def test_reports_nul_from_percent_escape_without_raising(tmp_path: Path) -> None:
    root = make_repo(tmp_path, "[nul](invalid%00path.md)\n")

    report = CHECKER.check_readme(root)

    assert report["status"] == "FAIL"
    assert report["issues"][0]["code"] == "INVALID_LOCAL_LINK"


def test_checks_image_targets_and_unescapes_markdown_punctuation(tmp_path: Path) -> None:
    root = make_repo(
        tmp_path,
        "![image](assets/logo\\(v1\\).svg)\n",
        ("assets/logo(v1).svg",),
    )

    report = CHECKER.check_readme(root)

    assert report["status"] == "PASS"
    assert report["checked_links"] == 1
