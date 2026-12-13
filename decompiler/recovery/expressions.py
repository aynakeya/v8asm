"""Local expression recovery; never move an effect across a statement or branch."""

from __future__ import annotations

import re

from .common import _extract_indent, expression_statement, is_live_after
from .cleanup import _is_pure_expression


def compact_register_updates(lines: list[str]) -> list[str]:
    """Keep the converted old value of a postfix update and the new ACCU value."""
    out = []
    for line in lines:
        out.append(line)
        if len(out) < 2:
            continue
        end = len(out) - 1
        store = re.fullmatch(r"(r\d+) = ACCU", line.strip())
        if store:
            end -= 1
        update = re.fullmatch(r"(\s*)(ACCU|r\d+) = (\+\+|--)ACCU", out[end])
        if not update or (update[2] == "ACCU") != bool(store):
            continue
        indent, target, operator = update.groups()
        if store:
            target = store[1]
        load = f"{indent}ACCU = {target}"
        if end >= 1 and out[end - 1] == load:
            out[end - 1:] = [f"{indent}ACCU = {operator}{target}"]
        elif (end >= 3 and out[end - 3] == load
              and out[end - 2] == f"{indent}ACCU = to_numeric(ACCU)"):
            saved = re.fullmatch(r"(r\d+) = ACCU", out[end - 1].strip())
            if saved and saved[1] != target:
                out[end - 3:] = [f"{indent}{saved[1]} = {target}{operator}", load]
    return out


def compact_accumulator_expressions(lines: list[str]) -> list[str]:
    output: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        match = re.fullmatch(r"(\s*)ACCU = (.+)", line)
        if not match:
            output.append(line)
            index += 1
            continue
        indent, value = match.groups()
        cursor = index + 1
        if cursor < len(lines) and _extract_indent(lines[cursor]) == indent:
            following = lines[cursor].strip()
            if following == "ACCU = ToName(ACCU)":
                value = f"ToName({value})"
                cursor += 1
            else:
                comparison = re.fullmatch(r"ACCU = \((r\d+|arg\d+) (in|instanceof) ACCU\)", following)
                if comparison and re.fullmatch(r"[A-Za-z_$][\w$]*", value):
                    left, operator = comparison.groups()
                    value = f"({left} {operator} {value})"
                    cursor += 1
        if cursor < len(lines) and _extract_indent(lines[cursor]) == indent:
            store = re.fullmatch(r"(r\d+(?:\.[A-Za-z_$][\w$]*)?) = ACCU", lines[cursor].strip())
            if store and not is_live_after(lines, cursor + 1, "ACCU"):
                output.append(f"{indent}{store.group(1)} = {value}")
                index = cursor + 1
                continue
            literal_store = re.fullmatch(
                r'(define_literal_property\(r\d+, (?:r\d+|\d+|"(?:\\.|[^"\\])*"), )ACCU(, (?:true|false), true\))',
                lines[cursor].strip(),
            )
            if literal_store and not is_live_after(lines, cursor + 1, "ACCU"):
                output.append(f"{indent}{literal_store[1]}{value}{literal_store[2]}")
                index = cursor + 1
                continue
        if not is_live_after(lines, cursor, "ACCU"):
            # A dead result is not a dead evaluation (getters and calls can throw).
            if not _is_pure_expression(value):
                output.append(f"{indent}{expression_statement(value)}")
        else:
            output.append(f"{indent}ACCU = {value}")
        index = cursor
    return output
