from __future__ import annotations

import re
from typing import List

from .calls import _matching_parenthesis
from .common import _extract_indent, _find_block_end, is_live_after, uses_identifier


def recover_nullish_assignments(lines: List[str]) -> List[str]:
    out: List[str] = []
    i = 0
    while i < len(lines):
        recovered = _try_recover_nullish_assignment(lines, i)
        if recovered is not None:
            replacement, next_i = recovered
            out.extend(replacement)
            i = next_i
            continue
        out.append(lines[i])
        i += 1
    return out


def _try_recover_nullish_assignment(
    lines: List[str], start: int
) -> tuple[List[str], int] | None:
    initial = re.match(r"^ACCU\s*=\s*(.+)$", lines[start].strip())
    if not initial:
        return None

    guard_idx = start + 1
    saved_bindings: List[str] = []
    while guard_idx < len(lines) and _is_pure_register_copy(lines[guard_idx]):
        if _extract_indent(lines[guard_idx]) != _extract_indent(lines[start]):
            return None
        saved_bindings.append(lines[guard_idx])
        guard_idx += 1

    if (
        guard_idx >= len(lines)
        or lines[guard_idx].strip() != "if (!(isNullish(ACCU))) {"
    ):
        return None
    then_end = _find_block_end(lines, guard_idx)
    if then_end is None:
        return None
    then_body = [line.strip() for line in lines[guard_idx + 1 : then_end] if line.strip()]
    if then_body or then_end + 1 >= len(lines) or lines[then_end + 1].strip() != "else {":
        return None

    else_end = _find_block_end(lines, then_end + 1)
    if else_end is None or else_end + 1 >= len(lines):
        return None
    else_body = [line.strip() for line in lines[then_end + 2 : else_end] if line.strip()]
    if len(else_body) != 1:
        return None
    fallback = re.match(r"^ACCU\s*=\s*(.+)$", else_body[0])
    store = re.match(r"^(r\d+)\s*=\s*ACCU$", lines[else_end + 1].strip())
    if not fallback or not store:
        return None

    lhs = initial.group(1).strip()
    rhs = fallback.group(1).strip()
    if "ACCU" in lhs or "ACCU" in rhs:
        return None

    destination = store.group(1)
    indent = _extract_indent(lines[else_end + 1])
    if saved_bindings:
        if _register_is_used(destination, rhs) or any(
            _register_is_used(destination, line) for line in saved_bindings
        ):
            return None
        replacement = [f"{_extract_indent(lines[start])}{destination} = {lhs}"]
        replacement.extend(saved_bindings)
        replacement.append(f"{indent}{destination} ??= {rhs}")
    else:
        replacement = [f"{indent}{destination} = ({lhs} ?? {rhs})"]
    if is_live_after(lines, else_end + 2, "ACCU"):
        replacement.append(f"{indent}ACCU = {destination}")
    return replacement, else_end + 2


def _is_pure_register_copy(line: str) -> bool:
    stripped = line.strip()
    match = re.match(
        r"^r\d+\s*=\s*([A-Za-z_$][A-Za-z0-9_$]*|r\d+|arg\d+)$",
        stripped,
    )
    return match is not None


def _register_is_used(register: str, text: str) -> bool:
    return re.search(rf"\b{re.escape(register)}\b", text) is not None


def inline_accu_condition_loads(lines: List[str]) -> List[str]:
    out: List[str] = []
    i = 0
    while i < len(lines):
        if i + 1 < len(lines):
            s0 = lines[i].strip()
            s1 = lines[i + 1].strip()
            m_value = re.match(r"^ACCU\s*=\s*(.+)$", s0)
            m_if = _match_accu_truthy_if(s1, allow_wrapped_negation=True)
            if m_value and m_if is not None:
                value = m_value.group(1).strip()
                if "ACCU" not in value and not _accu_live_through_if(lines, i + 1):
                    indent = _extract_indent(lines[i + 1])
                    out.append(_format_truthy_if(indent, m_if, value))
                    i += 2
                    continue
        out.append(lines[i])
        i += 1
    return out


def _accu_live_through_if(lines: List[str], start: int) -> bool:
    end = _find_block_end(lines, start)
    if end is None:
        return True
    branches = [lines[start + 1:end], []]
    join = end + 1
    if join < len(lines) and lines[join].strip() == "else {":
        else_end = _find_block_end(lines, join)
        if else_end is None:
            return True
        branches[1] = lines[join + 1:else_end]
        join = else_end + 1
    # A missing else is also a path through the merge.
    return any(is_live_after(branch + lines[join:], 0, "ACCU") for branch in branches)


def inline_accu_equality_condition_loads(lines: List[str]) -> List[str]:
    out: List[str] = []
    i = 0
    while i < len(lines):
        if i + 1 < len(lines):
            s0 = lines[i].strip()
            s1 = lines[i + 1].strip()
            m_value = re.match(r"^ACCU\s*=\s*(.+)$", s0)
            condition = _replace_accu_equality_condition(s1, m_value.group(1).strip() if m_value else "")
            if m_value and condition is not None:
                value = m_value.group(1).strip()
                if "ACCU" not in value and not _accu_live_through_if(lines, i + 1):
                    out.append(f"{_extract_indent(lines[i + 1])}{condition}")
                    i += 2
                    continue
        out.append(lines[i])
        i += 1
    return out


def _replace_accu_equality_condition(stripped: str, value: str) -> str | None:
    if not value:
        return None
    direct = re.match(r"^if \(ACCU\s*(===|!==|==|!=)\s*(.+)\) \{$", stripped)
    if direct:
        op, rhs = direct.groups()
        return f"if ({value} {op} {rhs.strip()}) {{"
    negated = re.match(r"^if \(!\(ACCU\s*(===|!==|==|!=)\s*(.+)\)\) \{$", stripped)
    if negated:
        op, rhs = negated.groups()
        return f"if (!({value} {op} {rhs.strip()})) {{"
    return None


def rewrite_accu_condition_after_reg_store(lines: List[str]) -> List[str]:
    out = lines[:]
    for idx in range(len(out) - 1):
        s0 = out[idx].strip()
        s1 = out[idx + 1].strip()
        m_store = re.fullmatch(r"(r\d+)\s*=\s*ACCU", s0)
        m_if = _match_accu_truthy_if(s1, allow_wrapped_negation=False)
        if not m_store or m_if is None:
            continue
        indent = _extract_indent(out[idx + 1])
        out[idx + 1] = _format_truthy_if(indent, m_if, m_store.group(1))
    return out


def _match_accu_truthy_if(stripped: str, allow_wrapped_negation: bool) -> str | None:
    if stripped == "if (truthy(ACCU)) {":
        return ""
    if stripped == "if (!truthy(ACCU)) {":
        return "!"
    if allow_wrapped_negation and stripped == "if (!(truthy(ACCU))) {":
        return "!"
    return None


def _format_truthy_if(indent: str, negation: str, expr: str) -> str:
    if expr.startswith("(") and _matching_parenthesis(expr, 0) == len(expr) - 1:
        return f"{indent}if (!{expr}) {{" if negation else f"{indent}if {expr} {{"
    return f"{indent}if ({negation}truthy({expr})) {{"


def recover_branch_values(lines: List[str]) -> List[str]:
    """Collapse only the value-producing branch. Stores still need the result in ACCU."""
    out: List[str] = []
    for index, line in enumerate(lines):
        out.append(line)
        if line.strip() != "}" or len(out) < 4:
            continue
        if index + 1 < len(lines) and lines[index + 1].strip() == "else {":
            continue
        if len(out) >= 6 and out[-3].strip() == "else {" and out[-4].strip() == "}":
            guard = re.fullmatch(r"(\s*)if \((.+)\) \{", out[-6])
            then = re.fullmatch(r"ACCU = (.+)", out[-5].strip())
            otherwise = re.fullmatch(r"ACCU = (.+)", out[-2].strip())
            if guard and then and otherwise:
                indent, condition = guard.groups()
                if condition.startswith("truthy(") and _matching_parenthesis(condition, 6) == len(condition) - 1:
                    condition = condition[7:-1]
                out[-6:] = [f"{indent}ACCU = ({condition} ? {then[1]} : {otherwise[1]})"]
                continue
            if out[-5].strip() != "if (!(isNullish(ACCU))) {":
                continue
            operator, size = "??", 6
        else:
            negation = _match_accu_truthy_if(out[-3].strip(), allow_wrapped_negation=True)
            if negation is None:
                continue
            operator, size = ("||" if negation else "&&"), 4
        left = re.fullmatch(r"(\s*)ACCU = (.+)", out[-size])
        right = re.fullmatch(r"ACCU = (.+)", out[-2].strip())
        if left and right and not uses_identifier(right[1], "ACCU"):
            out[-size:] = [f"{left[1]}ACCU = ({left[2]} {operator} {right[1]})"]
    return out


def combine_nested_truthy_ifs(lines: List[str]) -> List[str]:
    out: List[str] = []
    i = 0
    while i < len(lines):
        outer = lines[i].strip()
        m_outer = re.match(r"^if \(truthy\((.+)\)\) \{$", outer)
        if not m_outer:
            out.append(lines[i])
            i += 1
            continue

        outer_end = _find_block_end(lines, i)
        if (
            outer_end is None or i + 2 >= outer_end
            or (outer_end + 1 < len(lines) and lines[outer_end + 1].strip() == "else {")
        ):
            out.append(lines[i])
            i += 1
            continue

        inner = lines[i + 1].strip()
        m_inner = re.match(r"^if \(truthy\((.+)\)\) \{$", inner)
        inner_end = _find_block_end(lines, i + 1)
        if not m_inner or inner_end != outer_end - 1:
            out.append(lines[i])
            i += 1
            continue

        indent = _extract_indent(lines[i])
        body_indent = indent + "  "
        out.append(f"{indent}if (truthy({m_outer.group(1)}) && truthy({m_inner.group(1)})) {{")
        for body_line in lines[i + 2 : inner_end]:
            out.append(f"{body_indent}{body_line.strip()}")
        out.append(f"{indent}}}")
        i = outer_end + 1
    return out


def _condition(expr: str, *, invert: bool = False) -> str:
    if expr.startswith("!(") and _matching_parenthesis(expr, 1) == len(expr) - 1:
        expr, invert = expr[2:-1], not invert
    if expr.startswith("!truthy(") and _matching_parenthesis(expr, 7) == len(expr) - 1:
        expr, invert = expr[1:], not invert
    if expr.startswith("truthy(") and _matching_parenthesis(expr, 6) == len(expr) - 1:
        expr = expr[7:-1]
    if not invert:
        return expr
    # A relational comparison cannot be inverted by swapping < for >= (NaN).
    equality = re.fullmatch(r"([\w$]+(?:\.[\w$]+)*) ([!=]==?) (null|undefined|\d+)", expr)
    if equality:
        left, op, right = equality.groups()
        inverse = ("!" if op[0] == "=" else "=") + op[1:]
        return f"{left} {inverse} {right}"
    return f"!({expr})"


def simplify_control_flow(lines: List[str]) -> List[str]:
    """Run after destructuring has consumed its empty null guards."""
    out = lines[:]
    remove = set()
    for index, line in enumerate(lines):
        guard = re.fullmatch(r"(\s*)if \((.+)\) \{", line)
        if not guard:
            continue
        indent, condition = guard.groups()
        if index + 2 < len(lines) and lines[index + 1].strip() == "}":
            if lines[index + 2].strip() == "else {":
                out[index] = f"{indent}if ({_condition(condition, invert=True)}) {{"
                remove.update((index + 1, index + 2))
                continue
        out[index] = f"{indent}if ({_condition(condition)}) {{"

    for index, line in enumerate(lines):
        label = re.fullmatch(r"(\s*)(loop_\d+):", line)
        if not label or index + 1 >= len(lines) or lines[index + 1].strip() != "while (true) {":
            continue
        indent, name = label.groups()
        start = index + 2
        end = _find_block_end(lines, index + 1)
        if end is None or end - start < 3:
            continue
        for guard_index in (start, end - 3):
            guard = re.fullmatch(r"if \((.+)\) \{", lines[guard_index].strip())
            if (not guard or lines[guard_index + 1].strip() != f"break {name}"
                    or lines[guard_index + 2].strip() != "}"
                    or lines[guard_index + 3].strip() == "else {"):
                continue
            condition = _condition(guard[1], invert=True)
            jumps_to_header = any(item.strip() == f"continue {name}" for item in lines[start:end])
            if guard_index == start:
                out[index + 1] = f"{indent}while ({condition}) {{"
                # A while-continue skips the last statement; a for-continue
                # evaluates its update. Only lift it when those paths agree.
                update = re.fullmatch(r"(?:\+\+|--)(r\d+)", lines[end - 1].strip())
                if index and update and not jumps_to_header and uses_identifier(condition, update[1]):
                    initial = lines[index - 1].strip()
                    if re.fullmatch(rf"{update[1]} = [^;]+", initial):
                        out[index + 1] = f"{indent}for ({initial}; {condition}; {update[0]}) {{"
                        remove.update((index - 1, end - 1))
            else:
                if jumps_to_header:
                    continue
                out[index + 1] = f"{indent}do {{"
                out[end] = f"{indent}}} while ({condition});"
            remove.update(range(guard_index, guard_index + 3))
            break

    targets = {match[1] for i, line in enumerate(out) if i not in remove
               and (match := re.fullmatch(r"\s*(?:break|continue) (loop_\d+)", line))}
    return [line for i, line in enumerate(out) if i not in remove and (
        not (label := re.fullmatch(r"\s*(loop_\d+):", line)) or label[1] in targets
    )]
