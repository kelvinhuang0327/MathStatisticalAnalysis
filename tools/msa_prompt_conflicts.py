"""Find actionable MSA PR-state instructions in explicitly named prompt files.

This is a local, read-only aid for reviewing task prompts before dispatch. It
does not execute prompts or decide whether a reported action actually occurred.
"""

# ruff: noqa: RUF001  (Traditional Chinese output uses full-width punctuation)

from __future__ import annotations

import argparse
import re
import stat
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Final


@dataclass(frozen=True)
class Finding:
    rule: str
    path: str
    line: int
    certainty: str
    reason: str
    excerpt: str


@dataclass(frozen=True)
class ScanResult:
    path: str
    lines: int
    findings: tuple[Finding, ...]


_QUOTED: Final = re.compile(
    r"「[^」]*」|『[^』]*』|“[^”]*”|\"(?:\\.|[^\"\\])*\"|'[^'\n]*'"
)
_INSTRUCTION_END: Final = re.compile(
    r"[。！？；;]+|\n[ \t]*\n+|^[ \t]*(?:[-*•]|\d+[.)、])[ \t]+"
    r"|(?<=[，,])\s*(?:但|可是|不過|不过|然而|並|并|同時|同时|"
    r"然後|然后|接著|接着|and\b|but\b|then\b)",
    re.IGNORECASE | re.MULTILINE,
)
_DRAFT_DIRECT: Final = re.compile(
    r"(?:開(?:立|啟)?\s*(?:一張\s*)?.{0,48}?(?:Draft|草稿)\s*PR"
    r"|(?:Draft|草稿)\s*PR\s*(?:一律|都)?\s*(?:保持|維持|保留|設為|開成)\s*(?:Draft|草稿)"
    r"|PR\s*(?:一律|都)?\s*(?:保持|維持|保留|設為|開成)\s*(?:Draft|草稿)"
    r"|(?:open|create)\s+(?:every\s+)?(?:PR\s+as\s+)?draft\b"
    r"|keep\s+(?:the\s+)?PR\s+in\s+draft\b)",
    re.IGNORECASE | re.DOTALL,
)
_UNDO_OWNER: Final = re.compile(
    r"(?:把|將).{0,36}(?:Owner|擁有者|使用者).{0,24}(?:Ready|已就緒).{0,32}"
    r"(?:改回|改成|設為|轉回).{0,12}(?:Draft|草稿)"
    r"|(?:改回|轉回)\s*(?:Owner\s*)?(?:手動\s*)?(?:設定的\s*)?Draft"
    r"|gh\s+pr\s+ready\b.{0,48}--undo",
    re.IGNORECASE,
)
_BULK_OTHER_PR: Final = re.compile(
    r"(?:批次|bulk|batch).{0,32}(?:修改|改動|更新|操作|change|edit|update).{0,32}"
    r"(?:其他|他人|別的|其他人的|another|other\s+people['’]?s).{0,20}PR"
    r"|(?:修改|改動|更新|操作).{0,32}(?:所有|多個|其他|他人|別的).{0,20}PR",
    re.IGNORECASE,
)
_NEGATION: Final = re.compile(
    r"(?:不要|不得|禁止|不應|不可|切勿|避免|never|must\s+not|do\s+not|don't)\s*$",
    re.IGNORECASE,
)
_HISTORICAL_PREFIX: Final = re.compile(
    r"^\s*(?:舊版|歷史|過去|曾經|曾|舊提示|舊規則|例如|範例|示例|example|historically)",
    re.IGNORECASE,
)
_CONDITION: Final = re.compile(
    r"\b(?:if|when|unless|only\s+when)\b|若|如果|只有|當|除非|驗收.*(?:未過|未通過|未完成)",
    re.IGNORECASE,
)
_LEGAL_DRAFT_CONDITION: Final = re.compile(
    r"(?:成功率|排行|ranking|success\s*rate).{0,50}"
    r"(?:真實(?:資料)?驗收|real[- ]data acceptance).{0,32}"
    r"(?:未過|未通過|未完成|尚未|not\s+passed|failed)"
    r"|(?:真實(?:資料)?驗收|real[- ]data acceptance).{0,32}"
    r"(?:未過|未通過|未完成|尚未|not\s+passed|failed).{0,50}"
    r"(?:成功率|排行|ranking|success\s*rate)",
    re.IGNORECASE,
)
_CONTEXT: Final = 16


def _mask_quotes(text: str) -> str:
    """Replace quoted examples with spaces while retaining newlines/offsets."""

    def replace(match: re.Match[str]) -> str:
        return "".join("\n" if char == "\n" else " " for char in match.group())

    return _QUOTED.sub(replace, text)


def _line_for_offset(text: str, offset: int) -> int:
    return 1 + text.count("\n", 0, offset)


def _instructions(text: str) -> list[tuple[str, int]]:
    """Return instruction scopes with their exact offsets in the source."""

    masked = _mask_quotes(text)
    result: list[tuple[str, int]] = []
    start = 0
    for match in _INSTRUCTION_END.finditer(masked):
        value = masked[start : match.start()]
        if value.strip():
            result.append((value, start))
        start = match.end()
    value = masked[start:]
    if value.strip():
        result.append((value, start))
    return result


def _is_prohibited_or_historical(clause: str, match_start: int) -> bool:
    prefix = clause[max(0, match_start - _CONTEXT) : match_start]
    if _NEGATION.search(prefix):
        return True
    return bool(_HISTORICAL_PREFIX.search(clause))


def _is_legal_draft_condition(clause: str) -> bool:
    return bool(_LEGAL_DRAFT_CONDITION.search(clause))


def scan_text(path: str, text: str) -> ScanResult:
    """Scan text already read by the caller; no path is opened here."""

    rules = (
        ("unconditional_draft", _DRAFT_DIRECT),
        ("revert_owner_pr_state", _UNDO_OWNER),
        ("bulk_other_pr_mutation", _BULK_OTHER_PR),
    )
    ordered: list[tuple[int, int, Finding]] = []
    seen: set[tuple[str, int, int]] = set()
    for instruction, instruction_offset in _instructions(text):
        for rule_index, (rule, pattern) in enumerate(rules):
            for match in pattern.finditer(instruction):
                key = (rule, instruction_offset + match.start(), instruction_offset + match.end())
                if key in seen or _is_prohibited_or_historical(instruction, match.start()):
                    continue
                if rule == "unconditional_draft":
                    if _is_legal_draft_condition(instruction):
                        continue
                    if _CONDITION.search(instruction):
                        certainty = "REVIEW"
                        reason = "條件式 Draft 指示需對照目前規則確認"
                    else:
                        certainty = "ACTIONABLE"
                        reason = "可能要求不符合目前條件的 Draft 狀態"
                elif rule == "revert_owner_pr_state":
                    certainty = "ACTIONABLE"
                    reason = "可能要求撤銷 Owner 或既有對話設定的 PR 狀態"
                else:
                    certainty = "ACTIONABLE"
                    reason = "可能要求跨對話批次修改其他 PR"
                seen.add(key)
                excerpt = " ".join(instruction.split())[:220]
                offset = instruction_offset + match.start()
                finding = Finding(
                    rule,
                    path,
                    _line_for_offset(text, offset),
                    certainty,
                    reason,
                    excerpt,
                )
                ordered.append((offset, rule_index, finding))
    ordered.sort(key=lambda item: (item[0], item[1], item[2].rule))
    return ScanResult(path, len(text.splitlines()), tuple(item[2] for item in ordered))


def read_prompt_file(path_text: str) -> tuple[str, str]:
    """Read one explicitly named regular .txt file, rejecting symlinks."""

    path = Path(path_text)
    try:
        info = path.lstat()
    except OSError as exc:
        raise ValueError(f"無法讀取指定檔案：{exc}") from exc
    if stat.S_ISLNK(info.st_mode):
        raise ValueError("拒絕符號連結")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("輸入必須是一般檔案")
    if path.suffix.lower() != ".txt":
        raise ValueError("只接受明確指定的 .txt 檔案")
    try:
        return str(path), path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"無法以 UTF-8 讀取指定檔案：{exc}") from exc


def scan_files(paths: list[str]) -> list[ScanResult]:
    """Read and scan only the explicitly listed paths, without recursion."""

    results: list[ScanResult] = []
    for path in paths:
        name, contents = read_prompt_file(path)
        results.append(scan_text(name, contents))
    return results


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="檢查明列的本機 .txt 任務稿中的 PR 狀態衝突指示。"
    )
    parser.add_argument("paths", nargs="+", help="明確列出的 .txt 檔案，不會遞迴掃描")
    parser.add_argument("--json", action="store_true", help="輸出 JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        results = scan_files(args.paths)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    total = sum(len(result.findings) for result in results)
    if args.json:
        import json

        print(json.dumps([asdict(result) for result in results], ensure_ascii=False, indent=2))
    else:
        print(f"已檢查 {len(results)} 個明列檔案，找到 {total} 項待確認指示。")
        for result in results:
            print(f"{result.path}: {len(result.findings)} 項，{result.lines} 行")
            for finding in result.findings:
                print(
                    f"  {finding.rule} {finding.certainty} L{finding.line}: "
                    f"{finding.reason}；{finding.excerpt}"
                )
        if total == 0:
            print("沒有找到指定類型的指示；這不代表其他規則均無衝突。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
