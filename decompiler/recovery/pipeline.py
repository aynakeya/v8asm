from __future__ import annotations

from typing import List

from .binary import (
    _compact_adjacent_binary_temp_registers,
    _compact_accu_binary_exprs,
    compact_accu_comparisons,
    _compact_self_binary_assignments,
)
from .arrays import _compact_fixed_array_builders, _compact_spread_array_builders
from .calls import (
    _fold_adjacent_bound_method_calls,
    _rewrite_bound_method_calls,
)
from .cleanup import (
    _coalesce_accu_store_aliases,
    _collapse_accu_store_return,
    _collapse_accu_store,
    _collapse_accu_push_context,
    _convert_unused_accu_assign_to_expr,
    _drop_unused_accu_stores,
    _drop_unused_pure_reg_assignments,
    _drop_unused_pure_accu_loads,
    _flatten_else_after_early_exit,
    _inline_simple_accu_loads_into_next_line,
    _simplify_accu_throw,
    _simplify_accu_return,
)
from .common import _extract_indent
from .defaults import recover_undefined_default_assignments
from .expressions import compact_accumulator_expressions, compact_register_updates
from .inline import _inline_single_use_registers
from .logical import (
    combine_nested_truthy_ifs,
    inline_accu_equality_condition_loads,
    inline_accu_condition_loads,
    recover_nullish_assignments,
    recover_branch_values,
    rewrite_accu_condition_after_reg_store,
)
from .optional import recover_optional_chains
from .objects import _compact_object_literal_initializers
from .properties import (
    _compact_accu_property_stores,
    _compact_keyed_property_reads,
)
from .strings import _compact_string_concat_chains


def recover_js_structures(lines: List[str]) -> List[str]:
    # Recover control flow before folding expressions across its boundaries.
    current = _coalesce_accu_store_aliases(lines)
    current = _compact_spread_array_builders(current)
    current = _compact_keyed_property_reads(current)
    current = _coalesce_accu_store_aliases(current)
    current = _compact_accu_property_stores(current)
    current = recover_optional_chains(current)
    current = recover_nullish_assignments(current)
    current = recover_undefined_default_assignments(current)
    current = compact_accu_comparisons(current)
    current = rewrite_accu_condition_after_reg_store(current)
    current = inline_accu_equality_condition_loads(current)
    current = inline_accu_condition_loads(current)
    current = combine_nested_truthy_ifs(current)
    current = _compact_object_literal_initializers(current)
    current = _inline_single_use_registers(current)
    current = recover_branch_values(current)
    current = _coalesce_accu_store_aliases(current)
    current = _compact_string_concat_chains(current)
    current = _simplify_accu_return(current)
    current = _simplify_accu_throw(current)
    current = _flatten_else_after_early_exit(current)
    # Normalize register traffic, then recover calls and literal builders.
    current = _collapse_accu_store(current)
    current = _convert_unused_accu_assign_to_expr(current)
    current = inline_accu_equality_condition_loads(current)
    current = _fold_adjacent_bound_method_calls(current)
    current = _rewrite_bound_method_calls(current)
    current = compact_register_updates(current)
    current = _drop_unused_accu_stores(current)
    current = _collapse_accu_store(current)
    current = _collapse_accu_push_context(current)
    current = _collapse_accu_store_return(current)
    current = _compact_accu_binary_exprs(current)
    current = _compact_fixed_array_builders(current)
    current = _compact_adjacent_binary_temp_registers(current)
    current = _compact_self_binary_assignments(current)
    current = _rewrite_bound_method_calls(current)
    # Cleanup can expose another object field; only these local rules iterate.
    current = _drop_unused_pure_accu_loads(current)
    current = _inline_simple_accu_loads_into_next_line(current)
    current = _drop_unused_pure_accu_loads(current)
    current = _compact_adjacent_binary_temp_registers(current)
    current = _compact_self_binary_assignments(current)
    current = _compact_object_literal_initializers(current)
    current = _drop_unused_pure_reg_assignments(current)
    current = _compact_string_concat_chains(current)
    current = _compact_accu_binary_exprs(current)
    current = _compact_self_binary_assignments(current)
    current = combine_nested_truthy_ifs(current)
    current = _compact_object_literal_initializers(current)
    current = _fold_adjacent_bound_method_calls(current)
    current = _rewrite_bound_method_calls(current)
    current = recover_branch_values(current)
    current = inline_accu_condition_loads(current)
    current = compact_accumulator_expressions(current)
    current = _inline_object_values_until_stable(current)
    current = _normalize_block_indentation(current)
    return current


def _inline_object_values_until_stable(lines: List[str]) -> List[str]:
    current = lines
    while True:
        nxt = _compact_object_literal_initializers(
            _inline_single_use_registers(current)
        )
        if nxt == current:
            return current
        current = nxt


def _normalize_block_indentation(lines: List[str]) -> List[str]:
    nonempty = [line for line in lines if line.strip()]
    if not nonempty:
        return lines
    base = min(len(_extract_indent(line)) for line in nonempty)
    base_indent = " " * base
    depth = 0
    out: List[str] = []

    for line in lines:
        stripped = line.strip()
        if not stripped:
            out.append(line)
            continue

        if stripped.startswith("}"):
            depth = max(0, depth - 1)

        out.append(f"{base_indent}{'  ' * depth}{stripped}")

        if stripped.endswith("{"):
            depth += 1

    return out
