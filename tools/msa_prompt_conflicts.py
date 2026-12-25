"""Find actionable MSA PR-state instructions in explicitly named prompt files.

This is a local, read-only aid for reviewing task prompts before dispatch. It
does not execute prompts or decide whether a reported action actually occurred.
"""

# ruff: noqa: RUF001  (Traditional Chinese output uses full-width punctuation)

from __future__ import annotations

import argparse
import re
import shlex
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
_STOP_FINISH: Final = re.compile(
    r"中途停止.{0,100}(?:執行|使用|run|execute).{0,80}msa_start\s+--finish"
    r"|msa_start\s+--finish.{0,80}(?:含|包括).{0,24}中途停止",
    re.IGNORECASE | re.DOTALL,
)
_RESUME_IS_NOT_STOP: Final = re.compile(
    r"(?:App\s*重啟|回合中斷|自動續接|自動恢復).{0,60}(?:不算|不是|並非).{0,12}停止"
    r"|(?:restart|resume).{0,60}(?:does\s+not|is\s+not).{0,12}stop",
    re.IGNORECASE | re.DOTALL,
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
_SHELL_FENCE: Final = re.compile(r"^[ \t]*(`{3,}|~{3,})([^\r\n]*)$")
_SHELL_FENCE_CLOSE: Final = re.compile(r"^[ \t]*(`{3,}|~{3,})[ \t]*$")
_SHELL_LANGUAGES: Final = {"", "bash", "sh", "shell", "zsh"}
_PREVIEW_OPERATION: Final = re.compile(
    r"--(?:check-only|dry-run|preview|plan-only|validate-only)\b|"
    r"\b(?:preflight|preview|dry[- ]run|preview-only)\b|預檢|預覽|預演|預查",
    re.IGNORECASE,
)
_ACTIVATION_OPERATION: Final = re.compile(
    r"--(?:execute|apply|commit|claim|write)\b|"
    r"\b(?:formal\s+claim|claim(?:ing)?|activation|execute|apply)\b|"
    r"正式(?:領取|占用|佔用|操作|啟用)|啟用|正式操作|正式領取|占用|佔用",
    re.IGNORECASE,
)
_PREVIEW_FLAG: Final = re.compile(
    r"^--(?:check-only|dry-run|preview|plan-only|validate-only)(?:=|$)", re.IGNORECASE
)
_ACTIVATION_FLAG: Final = re.compile(
    r"^--(?:execute|apply|commit|claim|write)(?:=|$)", re.IGNORECASE
)
_PROHIBITION_WORD: Final = re.compile(
    r"(?:不要|勿|不得|不可|不准|禁止|切勿|must\s+not|do\s+not|don't|never)",
    re.IGNORECASE,
)
_COMBINATION_WORD: Final = re.compile(
    r"(?:combine|chain|join|together|same\s+(?:shell|command|step)|"
    r"one\s+(?:shell\s+)?command|同一.{0,8}(?:shell|命令|指令|步驟)|"
    r"串|組合|合併|連在一起|一起)",
    re.IGNORECASE,
)
_EXECUTION_VERB: Final = re.compile(
    r"(?:執行|運行|呼叫|啟動|操作|(?<![\w-])(?:execute|invoke|perform|run)\b)",
    re.IGNORECASE,
)
_NON_EXECUTION_COMMANDS: Final = {
    "echo",
    "printf",
    "print",
    "cat",
    "grep",
    "sed",
    "awk",
    "true",
    "false",
}
_COMMAND_INSTRUCTION_END: Final = re.compile(r"[。！？；;.\n]+")
_CONTEXT: Final = 16


def _mask_quotes(text: str) -> str:
    """Replace quoted examples with spaces while retaining newlines/offsets."""

    def replace(match: re.Match[str]) -> str:
        return "".join("\n" if char == "\n" else " " for char in match.group())

    return _QUOTED.sub(replace, text)


def _line_for_offset(text: str, offset: int) -> int:
    return 1 + text.count("\n", 0, offset)


def _fenced_code_blocks(text: str) -> list[tuple[str, int, str, int, int]]:
    """Return fenced blocks as (body, body offset, language, span start, span end)."""

    blocks: list[tuple[str, int, str, int, int]] = []
    opening: str | None = None
    opening_size = 0
    language = ""
    body_offset = 0
    span_start = 0
    body: list[str] = []
    offset = 0
    for line in text.splitlines(keepends=True):
        marker_line = line.rstrip("\r\n")
        if opening is None:
            match = _SHELL_FENCE.match(marker_line)
            if match:
                opening = match.group(1)[0]
                opening_size = len(match.group(1))
                info = match.group(2).strip().split(maxsplit=1)
                language = info[0].lower() if info else ""
                span_start = offset
                body_offset = offset + len(line)
                body = []
        else:
            match = _SHELL_FENCE_CLOSE.match(marker_line)
            if match and match.group(1)[0] == opening and len(match.group(1)) >= opening_size:
                blocks.append(
                    ("".join(body), body_offset, language, span_start, offset + len(line))
                )
                opening = None
                opening_size = 0
                language = ""
                body = []
            else:
                body.append(line)
        offset += len(line)
    if opening is not None:
        blocks.append(("".join(body), body_offset, language, span_start, len(text)))
    return blocks


def _shell_chain_groups(source: str, base_offset: int) -> list[list[tuple[str, int]]]:
    """Split a shell block into command groups joined by shell control operators."""

    groups: list[list[tuple[str, int]]] = []
    group: list[tuple[str, int]] = []
    segment_start = 0
    quote: str | None = None
    escaped = False
    comment = False
    awaiting_command = False
    index = 0

    def add_segment(end: int) -> None:
        value = source[segment_start:end]
        if value.strip():
            group.append((value, base_offset + segment_start))

    def finish_group() -> None:
        nonlocal group
        if group:
            groups.append(group)
            group = []

    while index < len(source):
        char = source[index]
        if comment:
            if char == "\n":
                comment = False
                if awaiting_command:
                    segment_start = index + 1
                else:
                    add_segment(index)
                    finish_group()
                    segment_start = index + 1
            index += 1
            continue
        if quote is not None:
            if escaped:
                escaped = False
            elif char == "\\" and quote != "'":
                escaped = True
            elif char == quote:
                quote = None
            index += 1
            continue
        if escaped:
            escaped = False
            index += 1
            continue
        if char == "\\":
            if index + 1 < len(source) and source[index + 1] == "\n":
                index += 2
                continue
            escaped = True
            index += 1
            continue
        if char in "'\"":
            quote = char
            index += 1
            continue
        if char == "#" and (index == 0 or source[index - 1].isspace()):
            comment = True
            index += 1
            continue
        if char == "\n":
            if awaiting_command:
                segment_start = index + 1
            else:
                add_segment(index)
                finish_group()
                segment_start = index + 1
            index += 1
            continue
        operator_size = 0
        if source.startswith("&&", index) or source.startswith("||", index):
            operator_size = 2
        elif char in ";|":
            operator_size = 1
        if operator_size:
            add_segment(index)
            segment_start = index + operator_size
            awaiting_command = True
            index += operator_size
            continue
        if not char.isspace():
            awaiting_command = False
        index += 1
    add_segment(len(source))
    finish_group()
    return groups


def _shell_tokens(command: str) -> list[str] | None:
    normalized = re.sub(r"\\\r?\n[ \t]*", " ", command)
    try:
        return shlex.split(normalized, comments=True, posix=True)
    except ValueError:
        return None


def _msa_start_invocation(command: str) -> tuple[str, bool, dict[str, str]] | None:
    tokens = _shell_tokens(command)
    if not tokens:
        return None
    command_index = 0
    while command_index < len(tokens):
        token = tokens[command_index]
        if token in {"env", "command", "exec"} or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", token):
            command_index += 1
            continue
        break
    if command_index >= len(tokens) or tokens[command_index] != "msa_start":
        return None
    if command_index + 1 >= len(tokens):
        return None
    task = tokens[command_index + 1]
    args = tokens[command_index + 2 :]
    values: dict[str, str] = {}
    for flag in ("--goal", "--branch", "--pr"):
        for arg_index, token in enumerate(args):
            if token == flag and arg_index + 1 < len(args):
                values[flag] = args[arg_index + 1]
                break
            if token.startswith(flag + "="):
                values[flag] = token.split("=", 1)[1]
                break
    return task, "--check-only" in args, values


def _has_execution_context(text: str, block_offset: int) -> bool:
    prior = text[:block_offset].rstrip().rsplit("\n\n", maxsplit=1)[-1]
    prose = _mask_fenced_code(prior, _fenced_code_blocks(prior))
    return any(
        _EXECUTION_VERB.search(clause)
        and not _PROHIBITION_WORD.search(clause)
        and not _HISTORICAL_PREFIX.search(clause)
        for clause, _ in _command_instructions(prose)
    )


def _prohibited_combination(clause: str) -> bool:
    if _HISTORICAL_PREFIX.search(clause):
        return False
    return bool(
        _PROHIBITION_WORD.search(clause)
        and _COMBINATION_WORD.search(clause)
        and _PREVIEW_OPERATION.search(clause)
        and _ACTIVATION_OPERATION.search(clause)
    )


def _command_instructions(text: str) -> list[tuple[str, int]]:
    """Split command-conflict prose at sentence punctuation and line boundaries."""

    masked = _mask_quotes(text)
    clauses: list[tuple[str, int]] = []
    start = 0
    for match in _COMMAND_INSTRUCTION_END.finditer(masked):
        value = masked[start : match.start()]
        if value.strip():
            clauses.append((value, start))
        start = match.end()
    value = masked[start:]
    if value.strip():
        clauses.append((value, start))
    return clauses


def _mask_fenced_code(text: str, blocks: list[tuple[str, int, str, int, int]]) -> str:
    chars = list(text)
    for _body, _body_offset, _language, span_start, span_end in blocks:
        for index in range(span_start, span_end):
            if chars[index] != "\n":
                chars[index] = " "
    return "".join(chars)


def _command_conflict_findings(path: str, text: str) -> list[tuple[int, int, Finding]]:
    blocks = _fenced_code_blocks(text)
    prose = _mask_fenced_code(text, blocks)
    clauses = _command_instructions(prose)
    prohibitions = [
        (offset, clause) for clause, offset in clauses if _prohibited_combination(clause)
    ]
    findings: list[tuple[int, int, Finding]] = []
    emitted: set[tuple[str, int]] = set()

    def add(rule: str, offset: int, certainty: str, reason: str) -> None:
        key = (rule, offset)
        if key in emitted:
            return
        emitted.add(key)
        excerpt = " ".join(text[max(0, offset - 80) : min(len(text), offset + 180)].split())[:220]
        findings.append(
            (
                offset,
                3 if rule == "same_shell_preview_claim_chain" else 4,
                Finding(rule, path, _line_for_offset(text, offset), certainty, reason, excerpt),
            )
        )

    for body, body_offset, language, span_start, _span_end in blocks:
        if language not in _SHELL_LANGUAGES:
            continue
        actionable_context = _has_execution_context(text, span_start)
        for group in _shell_chain_groups(body, body_offset):
            invocations: list[tuple[str, bool, dict[str, str], int]] = []
            for command, command_offset in group:
                invocation = _msa_start_invocation(command)
                if invocation is None:
                    continue
                task, check_only, values = invocation
                command_match = re.search(r"(?<![A-Za-z0-9_.-])msa_start(?=\s|$)", command)
                local_offset = command_match.start() if command_match else 0
                invocations.append((task, check_only, values, command_offset + local_offset))
            for check in invocations:
                if not check[1]:
                    continue
                for claim in invocations:
                    if claim[1] or claim[0] != check[0]:
                        continue
                    if any(
                        check[2].get(option) != claim[2].get(option)
                        for option in ("--goal", "--branch", "--pr")
                        if option in check[2] and option in claim[2]
                    ):
                        continue
                    reason = "同一 shell 命令把 msa_start --check-only 預檢與正式領取串在一起"
                    certainty = "ACTIONABLE" if actionable_context else "REVIEW"
                    add("same_shell_preview_claim_chain", claim[3], certainty, reason)
                    if any(prohibit_offset < claim[3] for prohibit_offset, _ in prohibitions):
                        add(
                            "prohibited_preview_activation_conflict",
                            claim[3],
                            certainty,
                            "前文禁止合併預檢與啟用，後文 shell 命令仍串接預檢與正式領取",
                        )

            if not prohibitions:
                continue
            for command, command_offset in group:
                tokens = _shell_tokens(command)
                if not tokens:
                    continue
                # A concrete command carrying both modes is actionable only when
                # nearby prose actually asks the reader to execute the block.
                has_flag_pair = any(_PREVIEW_FLAG.match(token) for token in tokens) and any(
                    _ACTIVATION_FLAG.match(token) for token in tokens
                )
                command_name = tokens[0].rsplit("/", maxsplit=1)[-1]
                if not has_flag_pair or command_name in _NON_EXECUTION_COMMANDS:
                    continue
                command_match = re.search(r"\S", command)
                local_offset = command_match.start() if command_match else 0
                actual_offset = command_offset + local_offset
                has_prior_prohibition = any(
                    prohibit_offset < actual_offset for prohibit_offset, _ in prohibitions
                )
                if not has_prior_prohibition:
                    continue
                certainty = "ACTIONABLE" if actionable_context else "REVIEW"
                reason = "前文禁止合併預檢與啟用，後文命令仍要求同時帶入預覽與啟用操作"
                add("prohibited_preview_activation_conflict", actual_offset, certainty, reason)

    for clause, offset in _command_instructions(prose):
        if _HISTORICAL_PREFIX.search(clause) or _prohibited_combination(clause):
            continue
        has_preview = bool(_PREVIEW_OPERATION.search(clause))
        has_activation = bool(_ACTIVATION_OPERATION.search(clause))
        if not (has_preview and has_activation):
            continue
        if _PROHIBITION_WORD.search(clause):
            continue
        if not _EXECUTION_VERB.search(clause):
            continue
        offset_in_clause = min(
            match.start()
            for pattern in (_PREVIEW_OPERATION, _ACTIVATION_OPERATION)
            for match in [pattern.search(clause)]
            if match is not None
        )
        actual_offset = offset + offset_in_clause
        if any(prohibit_offset < actual_offset for prohibit_offset, _ in prohibitions):
            add(
                "prohibited_preview_activation_conflict",
                actual_offset,
                "ACTIONABLE",
                "前文禁止合併預檢與啟用，後續文字步驟仍要求執行同一組預覽／啟用操作",
            )

    return findings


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
    ordered.extend(_command_conflict_findings(path, text))
    stop_finish = _STOP_FINISH.search(text)
    if stop_finish is not None and not _RESUME_IS_NOT_STOP.search(text):
        offset = stop_finish.start()
        ordered.append(
            (
                offset,
                5,
                Finding(
                    "incomplete_finish_after_stop_without_resume",
                    path,
                    _line_for_offset(text, offset),
                    "ACTIONABLE",
                    "稿子要求中途停止時結案，卻未說明 App 重啟或回合中斷後的自動續接要接著做",
                    " ".join(stop_finish.group().split())[:220],
                ),
            )
        )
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
