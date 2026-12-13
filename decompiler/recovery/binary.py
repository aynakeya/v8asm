from __future__ import annotations

import re
from typing import List, Optional, Tuple

from .cleanup import _is_property_read_expr, _is_pure_expression
from .common import _extract_indent, is_live_after, is_stable_assignment_target


def _format_accu_binary(left: str, op: str, right: str) -> str:
    return f"({left.strip()} {op} {right.strip()})"


def _match_accu_binary(line: str) -> Optional[Tuple[str, str, str, str]]:
    return_match = re.match(
        r"^return\s+\((.+?)\s*([+\-*/%])\s*(.+)\)$", line.strip()
    )
    if return_match and "ACCU" in {return_match.group(1).strip(), return_match.group(3).strip()}:
        return (
            return_match.group(1).strip(),
            return_match.group(2),
            return_match.group(3).strip(),
            "return",
        )
    assign_match = re.match(
        r"^ACCU\s*=\s*\((.+?)\s*([+\-*/%])\s*(.+)\)$", line.strip()
    )
    if assign_match and "ACCU" in {assign_match.group(1).strip(), assign_match.group(3).strip()}:
        return (
            assign_match.group(1).strip(),
            assign_match.group(2),
            assign_match.group(3).strip(),
            "assign",
        )
    return None


def _compact_accu_binary_exprs(lines: List[str]) -> List[str]:
    out: List[str] = []
    i = 0
    while i < len(lines):
        if i + 1 < len(lines):
            s0 = lines[i].strip()
            s1 = lines[i + 1].strip()
            m_temp = re.match(r"^(r\d+)\s*=\s*(.+)$", s0)
            m_binary_store = re.match(r"^(r\d+)\s*=\s*\((r\d+)\s*([+*])\s*(.+)\)$", s1)
            if m_temp and m_binary_store:
                temp_reg, expr = m_temp.groups()
                dest, left_reg, op, rhs = m_binary_store.groups()
                expr = expr.strip()
                rhs = rhs.strip()
                if (
                    temp_reg == left_reg
                    and dest != temp_reg
                    and "ACCU" not in expr
                    and temp_reg not in rhs
                    and not is_live_after(lines, i + 2, temp_reg)
                ):
                    indent = _extract_indent(lines[i + 1])
                    out.append(f"{indent}{dest} = {_format_accu_binary(expr, op, rhs)}")
                    i += 2
                    continue

        if i + 4 < len(lines):
            s0 = lines[i].strip()
            s1 = lines[i + 1].strip()
            s2 = lines[i + 2].strip()
            s3 = lines[i + 3].strip()
            s4 = lines[i + 4].strip()
            m_left = re.match(r"^ACCU\s*=\s*(.+)$", s0)
            m_left_reg = re.match(r"^(r\d+)\s*=\s*(.+)$", s1)
            m_right = re.match(r"^ACCU\s*=\s*(.+)$", s2)
            m_binary = re.match(r"^ACCU\s*=\s*\((r\d+)\s*([+*])\s*ACCU\)$", s3)
            m_target = re.match(r"^(.+?)\s*=\s*ACCU$", s4)
            if m_left and m_left_reg and m_right and m_binary and m_target:
                left = m_left.group(1).strip()
                saved_reg, saved_value = m_left_reg.groups()
                right = m_right.group(1).strip()
                binary_reg, op = m_binary.groups()
                target = m_target.group(1).strip()
                if (
                    saved_reg == binary_reg
                    and saved_value.strip() == left
                    and "ACCU" not in left
                    and "ACCU" not in right
                    and not re.fullmatch(r"r\d+", target)
                    and is_stable_assignment_target(target)
                    and not is_live_after(lines, i + 5, "ACCU")
                    and not is_live_after(lines, i + 5, saved_reg)
                ):
                    indent = _extract_indent(lines[i + 4])
                    out.append(f"{indent}{target} = {_format_accu_binary(left, op, right)}")
                    i += 5
                    continue

        if i + 1 < len(lines):
            s0 = lines[i].strip()
            s1 = lines[i + 1].strip()
            m_value = re.match(r"^ACCU\s*=\s*(.+)$", s0)
            binary = _match_accu_binary(s1)
            if m_value and binary and "ACCU" not in m_value.group(1):
                value = m_value.group(1).strip()
                left, op, right, kind = binary
                expr = _format_accu_binary(
                    value if left == "ACCU" else left,
                    op,
                    value if right == "ACCU" else right,
                )
                indent = _extract_indent(lines[i + 1])

                if kind == "return":
                    out.append(f"{indent}return {expr}")
                    i += 2
                    continue

                if i + 2 < len(lines):
                    s2 = lines[i + 2].strip()
                    m_store = re.match(r"^(r\d+)\s*=\s*ACCU$", s2)
                    if m_store and not is_live_after(lines, i + 3, "ACCU"):
                        reg = m_store.group(1)
                        store_indent = _extract_indent(lines[i + 2])
                        out.append(f"{store_indent}{reg} = {expr}")
                        i += 3
                        continue
                    m_target_store = re.match(r"^(.+?)\s*=\s*ACCU$", s2)
                    if m_target_store:
                        target = m_target_store.group(1).strip()
                        if (
                            not re.fullmatch(r"r\d+", target)
                            and is_stable_assignment_target(target)
                            and not is_live_after(lines, i + 3, "ACCU")
                        ):
                            store_indent = _extract_indent(lines[i + 2])
                            out.append(f"{store_indent}{target} = {expr}")
                            i += 3
                            continue

        out.append(lines[i])
        i += 1
    return out


def _compact_self_binary_assignments(lines: List[str]) -> List[str]:
    out: List[str] = []
    for line in lines:
        stripped = line.strip()
        match = re.match(
            r"^([A-Za-z_$][A-Za-z0-9_$]*"
            r"(?:\.[A-Za-z_$][A-Za-z0-9_$]*|\[[^\]]+\])*)"
            r"\s*=\s*\(\1\s*([+*\-/%])\s*(.+)\)$",
            stripped,
        )
        if match and is_stable_assignment_target(match.group(1)):
            target, op, expr = match.groups()
            indent = _extract_indent(line)
            out.append(f"{indent}{target} {op}= {expr.strip()}")
            continue
        out.append(line)
    return out


def _compact_adjacent_binary_temp_registers(lines: List[str]) -> List[str]:
    out: List[str] = []
    i = 0
    while i < len(lines):
        if i + 2 < len(lines):
            s0 = lines[i].strip()
            s1 = lines[i + 1].strip()
            s2 = lines[i + 2].strip()
            m_temp = re.match(
                r"^(r\d+)\s*=\s*\(([A-Za-z_$][A-Za-z0-9_$]*)"
                r"\s+([+*\-/%])\s+(.+)\)$",
                s0,
            )
            if m_temp:
                temp, target, operator, right = m_temp.groups()
                if (
                    s1 == f"ACCU = {target}"
                    and s2 == f"{target} = {temp}"
                    and not is_live_after(lines, i + 3, temp)
                    and not is_live_after(lines, i + 3, "ACCU")
                ):
                    indent = _extract_indent(lines[i + 2])
                    out.append(f"{indent}{target} {operator}= {right.strip()}")
                    i += 3
                    continue

        if i + 1 < len(lines):
            s0 = lines[i].strip()
            s1 = lines[i + 1].strip()
            m_compound_temp = re.match(
                r"^(r\d+)\s*=\s*\((.+)\s+([+*\-/%])\s+(.+)\)$",
                s0,
            )
            m_compound_store = re.match(r"^(.+?)\s*=\s*(r\d+)$", s1)
            if m_compound_temp and m_compound_store:
                temp, left, operator, right = m_compound_temp.groups()
                target, stored_temp = m_compound_store.groups()
                left = left.strip()
                target = target.strip()
                right = right.strip()
                if (
                    stored_temp == temp
                    and target == left
                    and is_stable_assignment_target(target)
                    and temp not in right
                    and not is_live_after(lines, i + 2, temp)
                ):
                    indent = _extract_indent(lines[i + 1])
                    out.append(f"{indent}{target} {operator}= {right}")
                    i += 2
                    continue
            m_temp = re.match(r"^(r\d+)\s*=\s*(.+)$", s0)
            m_binary_store = re.match(r"^(r\d+)\s*=\s*\((r\d+)\s*([+*])\s*(.+)\)$", s1)
            if m_temp and m_binary_store:
                temp_reg, expr = m_temp.groups()
                dest, left_reg, op, rhs = m_binary_store.groups()
                expr = expr.strip()
                rhs = rhs.strip()
                if (
                    temp_reg == left_reg
                    and dest != temp_reg
                    and "ACCU" not in expr
                    and temp_reg not in rhs
                    and not is_live_after(lines, i + 2, temp_reg)
                ):
                    indent = _extract_indent(lines[i + 1])
                    out.append(f"{indent}{dest} = {_format_accu_binary(expr, op, rhs)}")
                    i += 2
                    continue
            m_property_store = re.match(r"^(.+?)\s*=\s*\((r\d+)\s*([+*])\s*(.+)\)$", s1)
            if m_temp and m_property_store:
                temp_reg, expr = m_temp.groups()
                target, left_reg, op, rhs = m_property_store.groups()
                expr = expr.strip()
                target = target.strip()
                rhs = rhs.strip()
                if (
                    temp_reg == left_reg
                    and target == expr
                    and is_stable_assignment_target(target)
                    and "ACCU" not in expr
                    and temp_reg not in rhs
                    and not is_live_after(lines, i + 2, temp_reg)
                ):
                    indent = _extract_indent(lines[i + 1])
                    out.append(f"{indent}{target} = {_format_accu_binary(target, op, rhs)}")
                    i += 2
                    continue
        out.append(lines[i])
        i += 1
    return out


def compact_accu_comparisons(lines: List[str]) -> List[str]:
    out = []
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        test = line.strip()
        if not out or not test.startswith("ACCU = ("):
            out.append(line)
            continue
        load = re.fullmatch(r"(\s*)ACCU = (.+)", out[-1])
        if not load:
            out.append(line)
            continue
        indent, value = load.groups()
        comparison = re.fullmatch(r"ACCU = \(((?:r|arg)\d+(?:\.[\w$]+)?) (===|==|[<>]=?) ACCU\)", test)
        nil = re.fullmatch(r"ACCU = \(ACCU (==|===) (null|undefined)\)", test)
        if nil:
            left, op, right = value, nil[1], nil[2]
        elif comparison and (_is_pure_expression(value)
                             or re.fullmatch(r"r\d+", comparison[1]) and _is_property_read_expr(value)):
            # A getter can change a captured parameter before V8 loads the left operand.
            left, op, right = comparison[1], comparison[2], value
        else:
            out.append(line)
            continue
        if op in {"==", "==="} and index < len(lines) and lines[index].strip() == "ACCU = !truthy(ACCU)":
            op = "!" + op[1:]
            index += 1
        out[-1] = f"{indent}ACCU = ({left} {op} {right})"
    return out
