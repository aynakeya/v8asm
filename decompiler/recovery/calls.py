from __future__ import annotations

import re
from typing import List, Optional

from .common import _extract_indent, code_tokens, is_first_evaluated_expression


SIMPLE_BOUND_RECEIVER = (
    r"(?:[A-Za-z_$][A-Za-z0-9_$]*|"
    r"(?:context_slot|script_context)\[\d+\])"
)
SIMPLE_BOUND_RECEIVER_RE = re.compile(rf"^{SIMPLE_BOUND_RECEIVER}$")
BOUND_CALL_RE = re.compile(r"(?<![\w$.])__v8_call\(")


def _member_receiver(member: str) -> Optional[str]:
    dot = re.fullmatch(r"(.+)\.[A-Za-z_$][A-Za-z0-9_$]*", member)
    if dot:
        return dot.group(1)
    keyed = re.fullmatch(r"(.+)\[[^\]]+\]", member)
    if keyed:
        return keyed.group(1)
    return None


def _is_member_expr(expr: str) -> bool:
    return bool(
        re.fullmatch(
            r"[A-Za-z_$][A-Za-z0-9_$]*"
            r"(?:\.[A-Za-z_$][A-Za-z0-9_$]*|\[[^\]]+\])+",
            expr,
        )
    )


def _split_call_args(arg_text: str) -> Optional[List[str]]:
    args: List[str] = []
    start = 0
    depth = 0
    quote: Optional[str] = None
    escaped = False

    for idx, char in enumerate(arg_text):
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            continue

        if char in {"'", '"'}:
            quote = char
            continue
        if char in "([{":
            depth += 1
            continue
        if char in ")]}":
            depth -= 1
            if depth < 0:
                return None
            continue
        if char == "," and depth == 0:
            args.append(arg_text[start:idx].strip())
            start = idx + 1

    if quote or depth != 0:
        return None
    tail = arg_text[start:].strip()
    if tail:
        args.append(tail)
    return args


def _matching_parenthesis(text: str, open_index: int) -> Optional[int]:
    depth = 0
    quote: Optional[str] = None
    escaped = False
    for index in range(open_index, len(text)):
        char = text[index]
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            continue
        if char in {"'", '"'}:
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return index
            if depth < 0:
                return None
    return None


def _rewrite_adjacent_bound_call(
    line: str,
    callee: str,
    member: str,
    receiver: str,
) -> Optional[str]:
    stripped = line.strip()
    tokens = code_tokens(stripped)
    call_uses = [match for match in BOUND_CALL_RE.finditer(tokens)
                 if tokens.startswith(f"{callee},", match.end())]
    if len(call_uses) != 1:
        return None
    call_start = call_uses[0].start()
    usage_text = stripped
    self_assignment = re.match(
        rf"^{re.escape(callee)}\s*=(?!=)", usage_text
    )
    if self_assignment:
        usage_text = usage_text[self_assignment.end() :]
    if len(re.findall(rf"\b{re.escape(callee)}\b", usage_text)) != 1:
        return None
    if not is_first_evaluated_expression(stripped[:call_start]):
        return None

    open_index = call_uses[0].end() - 1
    close_index = _matching_parenthesis(stripped, open_index)
    if close_index is None:
        return None
    args = _split_call_args(stripped[open_index + 1 : close_index])
    if not args or args[:2] != [callee, receiver]:
        return None

    direct_args = ", ".join(args[2:])
    direct_call = f"{member}({direct_args})" if direct_args else f"{member}()"
    rewritten = stripped[:call_start] + direct_call + stripped[close_index + 1 :]
    return f"{_extract_indent(line)}{rewritten}"


def _temporary_has_later_use(
    lines: List[str], start: int, temporary: str, base_indent: str
) -> bool:
    for line in lines[start:]:
        stripped = line.strip()
        indent = _extract_indent(line)
        if stripped == "}" and len(indent) < len(base_indent):
            return False
        if stripped.startswith("function ") and len(indent) <= len(base_indent):
            return False
        if not re.search(rf"\b{re.escape(temporary)}\b", stripped):
            continue
        assignment = re.match(
            rf"^{re.escape(temporary)}\s*=(?!=)\s*(.*)$", stripped
        )
        if assignment and indent == base_indent:
            return bool(
                re.search(
                    rf"\b{re.escape(temporary)}\b", assignment.group(1)
                )
            )
        return True
    return False


def _fold_adjacent_bound_method_calls(lines: List[str]) -> List[str]:
    out: List[str] = []
    index = 0
    while index < len(lines):
        if index + 1 < len(lines):
            definition = re.match(r"^(r\d+)\s*=\s*(.+)$", lines[index].strip())
            if definition:
                callee, member = definition.groups()
                receiver = _member_receiver(member)
                if (
                    receiver is not None
                    and SIMPLE_BOUND_RECEIVER_RE.fullmatch(receiver)
                    and _is_member_expr(member)
                    and not re.search(rf"\b{re.escape(callee)}\b", receiver)
                    and _extract_indent(lines[index])
                    == _extract_indent(lines[index + 1])
                ):
                    next_line_assigns_temporary = re.match(
                        rf"^{re.escape(callee)}\s*=(?!=)",
                        lines[index + 1].strip(),
                    )
                    rewritten = _rewrite_adjacent_bound_call(
                        lines[index + 1], callee, member, receiver
                    )
                    if rewritten is not None and (
                        next_line_assigns_temporary
                        or not _temporary_has_later_use(
                            lines,
                            index + 2,
                            callee,
                            _extract_indent(lines[index]),
                        )
                    ):
                        out.append(rewritten)
                        index += 2
                        continue
        out.append(lines[index])
        index += 1
    return out


def _rewrite_call_expr(line: str) -> str:
    if "__v8_call(" not in line:
        return line
    start = 0
    while match := BOUND_CALL_RE.search(code_tokens(line), start):
        start = match.end()
        end = _matching_parenthesis(line, start - 1)
        if end is None:
            break
        args = _split_call_args(line[start:end])
        if args is None or len(args) < 2:
            continue
        callee, receiver, *arguments = args
        if receiver == "undefined":
            if callee == "eval" or not re.fullmatch(r"[A-Za-z_$][\w$]*", callee):
                continue
        elif (_member_receiver(callee) != receiver
              or not SIMPLE_BOUND_RECEIVER_RE.fullmatch(receiver)):
            continue
        direct = f"{callee}({', '.join(arguments)})"
        line = line[:match.start()] + direct + line[end + 1:]
        start = match.start() + len(callee) + 1
    return line


def _rewrite_bound_method_calls(lines: List[str]) -> List[str]:
    return [_rewrite_call_expr(line) for line in lines]
