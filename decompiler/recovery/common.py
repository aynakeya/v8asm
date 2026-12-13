from __future__ import annotations

import re
from typing import Dict, List, Optional

FUNCTION_HEADER = re.compile(r"(?:async )?function\*? ([\w$]+)\((.*)\) \{")
METHOD_PREFIX = {
    "ConciseMethod": "",
    "AsyncConciseMethod": "async ",
    "ConciseGeneratorMethod": "*",
    "AsyncConciseGeneratorMethod": "async *",
}
MEMBER_KINDS = METHOD_PREFIX.keys() | {"GetterFunction", "SetterFunction"}

_QUOTED = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|//[^\n]*|/\*.*?\*/', re.DOTALL)


def code_tokens(text: str) -> str:
    return _QUOTED.sub(lambda match: " " * len(match.group()), text)


def uses_identifier(text: str, name: str) -> bool:
    # Templates are not emitted by the translator; leave hand-authored ones alone.
    if "`" in text:
        return True
    tokens = code_tokens(text)
    for match in re.finditer(rf"(?<![\w$]){re.escape(name)}(?![\w$])", tokens):
        prefix = tokens[:match.start()].rstrip()
        if not prefix.endswith(".") or prefix.endswith("..."):
            return True
    return False


def replace_identifier_reads(text: str, replacements: Dict[str, str]) -> str:
    tokens = code_tokens(text)
    # Templates need their own structural recovery.
    if "`" in text:
        return text
    matches = list(re.finditer(r"[A-Za-z_$][\w$]*", tokens))
    for match in reversed(matches):
        value = replacements.get(match.group())
        if value is None:
            continue
        prefix = tokens[:match.start()].rstrip()
        suffix = tokens[match.end():].lstrip()
        # Leave object keys, shorthand and function bodies to structural recovery.
        if prefix.count("{") != prefix.count("}"):
            continue
        if prefix.endswith(".") and not prefix.endswith("..."):
            continue
        if prefix.endswith(("++", "--")) or re.match(r"(?:[+\-*/%&|^]?=(?!=)|\+\+|--)", suffix):
            continue
        # Inlining a member as the callee binds its receiver; eval can become direct.
        if suffix.startswith("(") and (
            value == "eval" or not re.fullmatch(r"[A-Za-z_$][\w$]*", value)
        ):
            continue
        text = text[:match.start()] + value + text[match.end():]
    return text


def expression_statement(value: str) -> str:
    if value.startswith("{"):
        value = f"({value})"
    # These tokens can continue the preceding expression across a newline.
    return f";{value};" if value.startswith(("(", "[", "/", "+", "-", "`")) else value


def is_stable_assignment_target(target: str) -> bool:
    # Nested receivers and dynamic keys can run code while evaluating the reference.
    return re.fullmatch(
        r"[A-Za-z_$][\w$]*|(?:context_slot|script_context)\[\d+\]|(?:this|(?:r|arg)\d+)"
        r"(?:\.[A-Za-z_$][\w$]*|\[(?:-?\d+|\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*')\])",
        target,
    ) is not None


_CALL_PREFIX = re.compile(
    r"(?:r\d+|arg\d+|__v8_call|define_literal_property|DefineAccessorPropertyUnchecked)\(\s*"
    r'(?:(?:r\d+|arg\d+|\d+|null|true|false|"(?:\\.|[^"\\])*"),\s*)*'
)


def is_first_evaluated_expression(prefix: str) -> bool:
    remaining = re.sub(r"^(?:return\b|throw\b|(?:if|while)\s*\()\s*", "", prefix.strip())
    assignment = re.match(r"^(.+?)\s*=(?!=)\s*", remaining)
    if assignment:
        target = assignment[1].strip()
        if not (is_stable_assignment_target(target) or re.fullmatch(r"r\d+\s*[+\-*/%]", target)):
            return False
        remaining = remaining[assignment.end():]

    # Walk into eager operands. Earlier calls, property loads and short circuits
    # must keep their order relative to the expression being moved.
    while remaining:
        operand = re.match(r"^(?:r\d+|arg\d+)\s+[+\-*/%](?:\s+|$)", remaining)
        if operand:
            remaining = remaining[operand.end():]
            if not remaining:
                return True
        group = re.match(r"^(?:[(!~]|(?:truthy|isNullish|String|Boolean)\s*\()\s*", remaining)
        if group:
            remaining = remaining[group.end():]
            continue
        call = _CALL_PREFIX.match(remaining)
        if not call:
            return False
        remaining = remaining[call.end():]
    return True


def is_live_after(lines: list[str], start: int, name: str) -> bool:
    for line in lines[start:]:
        stripped = line.strip()
        if stripped.startswith(("// goto ", "// loop goto ", "// SwitchOn")):
            return True
        assignment = re.match(rf"^{re.escape(name)}\s*=(?!=)\s*(.*)$", stripped)
        if assignment:
            return uses_identifier(assignment.group(1), name)
        if uses_identifier(stripped, name):
            return True
        if stripped.startswith(("return ", "throw ")):
            return False
        if stripped.endswith("{") or stripped.startswith("}"):
            return True
    return False


def _find_block_end(lines: List[str], start: int) -> Optional[int]:
    depth = 0
    for idx in range(start, len(lines)):
        stripped = lines[idx].strip()
        if stripped.endswith("{"):
            depth += 1
        if stripped == "}":
            depth -= 1
            if depth == 0:
                return idx
    return None

def _extract_indent(line: str) -> str:
    stripped = line.lstrip()
    return line[: len(line) - len(stripped)]

def _count_reg_uses(lines: List[str]) -> Dict[str, int]:
    usage: Dict[str, int] = {}
    for line in lines:
        stripped = line.strip()
        assign = re.match(r"^(r\d+)\s*=", stripped)
        lhs = assign.group(1) if assign else None
        for reg in re.findall(r"\br\d+\b", stripped):
            if reg == lhs and stripped.startswith(f"{reg} ="):
                continue
            usage[reg] = usage.get(reg, 0) + 1
    return usage
