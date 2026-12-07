#!/usr/bin/env python3
"""Check local Markdown targets in this repository's canonical docs README.

This checker verifies local target existence only. It does not validate link
meaning, headings, external URLs, or the truth of document status labels.
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

_FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_BLOCKQUOTE_PREFIX = re.compile(r"^ {0,3}>[ \t]?")
_LIST_PREFIX = re.compile(r"^ {0,3}(?:[-+*]|[0-9]{1,9}[.)]) +")
_LIST_REFERENCE_PREFIX = re.compile(r"^ {0,3}(?:[-+*]|[0-9]{1,9}[.)])[ \t]+")
_HTML_LOCAL_LINK = re.compile(r"<\s*(?:a|img)\b[^>]*\b(?:href|src)\s*=", re.IGNORECASE)
_REFERENCE_DEFINITION = re.compile(r"^[ \t]*\[[^\]]+\]:")
_BAD_PERCENT_ESCAPE = re.compile(r"%(?![0-9A-Fa-f]{2})")
_MARKDOWN_ESCAPABLE = set("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")


@dataclass(frozen=True)
class Link:
    destination: str
    line: int


@dataclass(frozen=True)
class Issue:
    code: str
    line: int
    target: str


def _blank_non_newlines(value: str) -> str:
    return "".join("\n" if char == "\n" else "\r" if char == "\r" else " " for char in value)


def _mask_fenced_code(markdown: str) -> str:
    output: list[str] = []
    fence_char: str | None = None
    fence_size = 0
    container_prefixes: tuple[tuple[str, int], ...] = ()

    for line in markdown.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        if fence_char is None:
            content = body
            prefixes: list[tuple[str, int]] = []
            while True:
                quote = _BLOCKQUOTE_PREFIX.match(content)
                if quote is not None:
                    prefixes.append(("blockquote", 0))
                    content = content[quote.end() :]
                    continue
                item = _LIST_PREFIX.match(content)
                if item is not None:
                    prefixes.append(("list_indent", item.end()))
                    content = content[item.end() :]
                    continue
                break

            match = _FENCE_OPEN.match(content)
            if match is not None:
                marker, info = match.groups()
                if marker[0] != "`" or "`" not in info:
                    fence_char = marker[0]
                    fence_size = len(marker)
                    container_prefixes = tuple(prefixes)
                    output.append(_blank_non_newlines(line))
                    continue
            output.append(line)
            continue

        content = body
        prefix_matches = True
        for kind, width in container_prefixes:
            if kind == "blockquote":
                quote = _BLOCKQUOTE_PREFIX.match(content)
                if quote is None:
                    prefix_matches = False
                    break
                content = content[quote.end() :]
            else:
                indentation = re.match(r"^ *", content)
                assert indentation is not None
                if len(indentation.group()) < width:
                    prefix_matches = False
                    break
                content = content[width:]

        if not prefix_matches:
            fence_char = None
            fence_size = 0
            container_prefixes = ()
            # The container ended; this line belongs to the outer document.
            match = _FENCE_OPEN.match(body)
            if match is not None:
                marker, info = match.groups()
                if marker[0] != "`" or "`" not in info:
                    fence_char = marker[0]
                    fence_size = len(marker)
                    output.append(_blank_non_newlines(line))
                    continue
            output.append(line)
            continue

        close = re.match(r"^ {0,3}([`~]+)\s*$", content)
        if close is not None:
            marker = close.group(1)
            if marker[0] == fence_char and len(marker) >= fence_size:
                fence_char = None
                fence_size = 0
                container_prefixes = ()
        output.append(_blank_non_newlines(line))

    return "".join(output)


def _mask_inline_code(markdown: str) -> str:
    chars = list(markdown)
    index = 0
    while index < len(markdown):
        if markdown[index] != "`" or _escaped(markdown, index):
            index += 1
            continue
        run_end = index + 1
        while run_end < len(markdown) and markdown[run_end] == "`":
            run_end += 1
        marker_length = run_end - index

        close_start: int | None = None
        close_end: int | None = None
        search = run_end
        while search < len(markdown):
            next_tick = markdown.find("`", search)
            if next_tick < 0:
                break
            if _escaped(markdown, next_tick):
                search = next_tick + 1
                continue
            next_run_end = next_tick + 1
            while next_run_end < len(markdown) and markdown[next_run_end] == "`":
                next_run_end += 1
            if next_run_end - next_tick == marker_length:
                close_start = next_tick
                close_end = next_run_end
                break
            search = next_run_end

        if close_start is None or close_end is None:
            index = run_end
            continue
        for position in range(index, close_end):
            if chars[position] not in "\r\n":
                chars[position] = " "
        index = close_end
    return "".join(chars)


def _escaped(markdown: str, index: int) -> bool:
    backslashes = 0
    index -= 1
    while index >= 0 and markdown[index] == "\\":
        backslashes += 1
        index -= 1
    return backslashes % 2 == 1


def _find_label_end(markdown: str, start: int) -> int | None:
    depth = 1
    index = start + 1
    while index < len(markdown):
        char = markdown[index]
        if char == "\\" and index + 1 < len(markdown):
            index += 2
            continue
        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return None


def _parse_link_destination(markdown: str, open_paren: int) -> tuple[str, int] | str:
    index = open_paren + 1
    while index < len(markdown) and markdown[index] in " \t\r\n":
        index += 1
    if index >= len(markdown):
        return "link destination is not closed"
    if markdown[index] == ")":
        return "empty link destinations are unsupported"

    if markdown[index] == "<":
        index += 1
        value: list[str] = []
        while index < len(markdown):
            char = markdown[index]
            if char == "\\" and index + 1 < len(markdown):
                following = markdown[index + 1]
                if following in _MARKDOWN_ESCAPABLE:
                    value.append(following)
                    index += 2
                    continue
            if char == "\n" or char == "\r":
                return "newline inside angle-bracket destination is unsupported"
            if char == "<":
                return "nested '<' in angle-bracket destination is unsupported"
            if char == ">":
                index += 1
                break
            value.append(char)
            index += 1
        else:
            return "unterminated angle-bracket destination"
        destination = "".join(value)
    else:
        value = []
        paren_depth = 0
        while index < len(markdown):
            char = markdown[index]
            if char == "\\" and index + 1 < len(markdown):
                following = markdown[index + 1]
                if following in _MARKDOWN_ESCAPABLE or following.isspace():
                    value.append(following)
                    index += 2
                    continue
            if char in " \t\r\n" and paren_depth == 0:
                break
            if char == "(":
                paren_depth += 1
            elif char == ")":
                if paren_depth == 0:
                    break
                paren_depth -= 1
            value.append(char)
            index += 1
        if paren_depth:
            return "unbalanced parentheses in bare destination"
        destination = "".join(value)

    if not destination:
        return "empty link destinations are unsupported"

    while index < len(markdown) and markdown[index] in " \t\r\n":
        index += 1
    if index < len(markdown) and markdown[index] != ")":
        if markdown[index] in "\"'":
            quote = markdown[index]
            index += 1
            while index < len(markdown):
                if markdown[index] == "\\" and index + 1 < len(markdown):
                    index += 2
                elif markdown[index] == quote:
                    index += 1
                    break
                else:
                    index += 1
            else:
                return "unterminated link title"
            while index < len(markdown) and markdown[index] in " \t\r\n":
                index += 1
            if index >= len(markdown) or markdown[index] != ")":
                return "unsupported text after quoted link title"
        elif markdown[index] == "(":
            index += 1
            depth = 1
            while index < len(markdown) and depth:
                if markdown[index] == "\\" and index + 1 < len(markdown):
                    index += 2
                elif markdown[index] == "(":
                    depth += 1
                    index += 1
                elif markdown[index] == ")":
                    depth -= 1
                    index += 1
                else:
                    index += 1
            if depth:
                return "unterminated parenthesized link title"
            while index < len(markdown) and markdown[index] in " \t\r\n":
                index += 1
            if index >= len(markdown) or markdown[index] != ")":
                return "unsupported text after parenthesized link title"
        else:
            return "unsupported link title syntax"

    if index >= len(markdown) or markdown[index] != ")":
        return "link destination is not closed"
    return destination, index + 1


def extract_links(markdown: str) -> tuple[list[Link], list[Issue]]:
    masked = _mask_inline_code(_mask_fenced_code(markdown))
    links: list[Link] = []
    issues: list[Issue] = []

    for match in _HTML_LOCAL_LINK.finditer(masked):
        issues.append(
            Issue(
                "UNSUPPORTED_HTML_LINK",
                masked.count("\n", 0, match.start()) + 1,
                "HTML href/src",
            )
        )
    for line_number, line in enumerate(masked.splitlines(), start=1):
        definition_line = line
        while True:
            quote = _BLOCKQUOTE_PREFIX.match(definition_line)
            if quote is not None:
                definition_line = definition_line[quote.end() :]
                continue
            item = _LIST_REFERENCE_PREFIX.match(definition_line)
            if item is not None:
                definition_line = definition_line[item.end() :]
                continue
            break
        if _REFERENCE_DEFINITION.match(definition_line) is not None:
            issues.append(
                Issue(
                    "UNSUPPORTED_REFERENCE_LINK",
                    line_number,
                    "reference-style link",
                )
            )

    index = 0
    while index < len(masked):
        image = masked[index] == "!" and index + 1 < len(masked) and masked[index + 1] == "["
        bracket = index + 1 if image else index
        if masked[bracket] != "[" or _escaped(masked, bracket):
            index += 1
            continue
        label_end = _find_label_end(masked, bracket)
        if label_end is None:
            index += 1
            continue
        after = label_end + 1
        if after < len(masked) and masked[after] == "[":
            issues.append(
                Issue(
                    "UNSUPPORTED_REFERENCE_LINK",
                    masked.count("\n", 0, index) + 1,
                    "reference-style link",
                )
            )
            index = after + 1
            continue
        if after >= len(masked) or masked[after] != "(":
            index = after
            continue
        parsed = _parse_link_destination(masked, after)
        line = masked.count("\n", 0, index) + 1
        if isinstance(parsed, str):
            issues.append(Issue("UNSUPPORTED_MARKDOWN_LINK", line, parsed))
            index = after + 1
            continue
        destination, end = parsed
        links.append(Link(destination, line))
        index = end

    return links, issues


def _local_target(
    destination: str, source_file: Path, repo_root: Path
) -> tuple[Path | None, str | None]:
    try:
        parsed = urlsplit(destination)
    except ValueError:
        return None, "invalid URL destination"

    if parsed.scheme.lower() in {"http", "https", "mailto"} or parsed.netloc:
        return None, None
    if parsed.scheme:
        return None, "unsupported URL scheme"
    if not parsed.path:
        return None, None
    if _BAD_PERCENT_ESCAPE.search(destination):
        return None, "malformed percent escape"

    try:
        decoded_path = unquote(parsed.path, errors="strict")
    except UnicodeDecodeError:
        return None, "invalid UTF-8 percent escape"
    if "\x00" in decoded_path:
        return None, "NUL byte in local path"
    candidate = Path(decoded_path)
    if not candidate.is_absolute():
        candidate = source_file.parent / candidate
    try:
        resolved = candidate.resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return None, "cannot resolve local target"
    if not resolved.is_relative_to(repo_root):
        return None, "local target escapes repository root"
    return resolved, None


def _failure(code: str, target: str = "") -> dict[str, object]:
    return {
        "status": "FAIL",
        "source": "docs/README.md",
        "checked_links": 0,
        "external_or_anchor_links": 0,
        "issues": [{"code": code, "line": 0, "target": target}],
    }


def _display_target(destination: str) -> str:
    return destination.split("?", 1)[0].split("#", 1)[0]


def check_readme(repo_root: Path) -> dict[str, object]:
    try:
        root = repo_root.resolve(strict=True)
    except (OSError, RuntimeError):
        return _failure("INVALID_REPOSITORY_ROOT")
    if not root.is_dir():
        return _failure("INVALID_REPOSITORY_ROOT")

    source = root / "docs" / "README.md"
    try:
        resolved_source = source.resolve(strict=True)
    except (OSError, RuntimeError):
        return _failure("SOURCE_MISSING", "docs/README.md")
    if not resolved_source.is_relative_to(root) or not resolved_source.is_file():
        return _failure("SOURCE_OUTSIDE_REPOSITORY", "docs/README.md")
    try:
        markdown = resolved_source.read_text(encoding="utf-8", errors="strict")
    except (OSError, UnicodeError):
        return _failure("SOURCE_UNREADABLE", "docs/README.md")

    links, issues = extract_links(markdown)
    checked = 0
    skipped = 0
    for link in links:
        target, error = _local_target(link.destination, resolved_source, root)
        if error is not None:
            issues.append(Issue("INVALID_LOCAL_LINK", link.line, error))
            continue
        if target is None:
            skipped += 1
            continue
        checked += 1
        try:
            exists = target.exists()
            regular = target.is_file() or target.is_dir()
        except OSError:
            exists = False
            regular = False
        if not exists:
            issues.append(
                Issue("MISSING_LOCAL_TARGET", link.line, _display_target(link.destination))
            )
        elif not regular:
            issues.append(
                Issue("NON_DOCUMENT_TARGET", link.line, _display_target(link.destination))
            )

    return {
        "status": "PASS" if not issues else "FAIL",
        "source": "docs/README.md",
        "checked_links": checked,
        "external_or_anchor_links": skipped,
        "issues": [issue.__dict__ for issue in issues],
    }


def main() -> int:
    repo_root = Path(__file__).resolve().parents[1]
    report = check_readme(repo_root)
    sys.stdout.write(json.dumps(report, ensure_ascii=True, sort_keys=True) + "\n")
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
