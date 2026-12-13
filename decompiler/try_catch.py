from __future__ import annotations

from copy import copy
import json
import re
from typing import List, Optional

from .context import DecompilerContext
from .instruction import Instruction
from .objects.bytecode import V8BytecodeArray
from .statements import INDENT, indent_lines
from .structurer import render_structured
from .translator import InstructionTranslator
from .utils import parse_jump_target


def _catch_cell(context, translator, instruction, name):
    scope = context.scope_for_instruction(translator.bytecode, instruction)
    if scope is None or not context.uses_scope_cell(scope.address):
        return []
    fields = ", ".join(f"[{json.dumps(context.scope_slot_name(scope, slot))}]: {name}"
                       for slot in scope.context_slot_names)
    return [f"{INDENT * 2}{context.scope_variable(scope.address)} = {{ {fields} }}"]


def _instruction_index_at_or_after(
    instructions: List[Instruction], offset: int
) -> Optional[int]:
    for index, instruction in enumerate(instructions):
        if instruction.offset >= offset:
            return index
    return None


def _catch_binding_name(
    context: DecompilerContext,
    translator: InstructionTranslator,
    instruction: Instruction,
) -> str:
    scope = context.scope_for_instruction(translator.bytecode, instruction)
    if scope is None:
        return "e"
    if scope.context_slot_names:
        # Use the same disambiguated binding as captured reads and writes.
        return context.scope_slot_name(scope, min(scope.context_slot_names))
    # Text disassembly has names but no numbered bindings.
    name = context.scope_local_name(scope, scope.context_slots[0]) if scope.context_slots else None
    return name or f"{context.scope_variable(scope.address)}_exception"


def _star_target(instruction: Instruction) -> Optional[str]:
    if instruction.mnemonic == "Star" and instruction.args:
        return instruction.args[0].strip()
    match = re.fullmatch(r"Star(\d+)", instruction.mnemonic)
    return f"r{match.group(1)}" if match else None


def _load_source(instruction: Instruction) -> Optional[str]:
    if instruction.mnemonic == "Ldar" and instruction.args:
        return instruction.args[0].strip()
    match = re.fullmatch(r"Ldar(\d+)", instruction.mnemonic)
    return f"r{match.group(1)}" if match else None


def _smi_value(instruction: Instruction) -> Optional[int]:
    if instruction.mnemonic == "LdaZero":
        return 0
    if instruction.mnemonic != "LdaSmi" or not instruction.args:
        return None
    token = instruction.args[0].strip()
    if token.startswith("[") and token.endswith("]"):
        token = token[1:-1]
    try:
        return int(token)
    except ValueError:
        return None


def _match_finally_handler(
    instructions: List[Instruction], handler_index: int
) -> Optional[tuple[str, str, str, int]]:
    if handler_index + 6 > len(instructions):
        return None
    result_register = _star_target(instructions[handler_index])
    if result_register is None or _smi_value(instructions[handler_index + 1]) != 0:
        return None
    completion_register = _star_target(instructions[handler_index + 2])
    if completion_register is None:
        return None
    if (
        instructions[handler_index + 3].mnemonic != "LdaTheHole"
        or instructions[handler_index + 4].mnemonic != "SetPendingMessage"
    ):
        return None
    pending_register = _star_target(instructions[handler_index + 5])
    if pending_register is None:
        return None
    return (
        result_register,
        completion_register,
        pending_register,
        handler_index + 6,
    )


def _match_finally_dispatch(
    instructions: List[Instruction],
    start_index: int,
    result_register: str,
    completion_register: str,
    pending_register: str,
    *, require_return: bool = True,
) -> Optional[tuple[int, int]]:
    for index in range(start_index, len(instructions) - 6):
        branch = instructions[index + 2]
        if (
            _smi_value(instructions[index]) != 0
            or instructions[index + 1].mnemonic != "TestReferenceEqual"
            or not instructions[index + 1].args
            or instructions[index + 1].args[0].strip() != completion_register
            or branch.mnemonic not in {"JumpIfFalse", "JumpIfFalseConstant"}
            or _load_source(instructions[index + 3]) != pending_register
            or instructions[index + 4].mnemonic != "SetPendingMessage"
            or _load_source(instructions[index + 5]) != result_register
            or instructions[index + 6].mnemonic != "ReThrow"
        ):
            continue
        return_offset = parse_jump_target(branch)
        return_index = (
            _instruction_index_at_or_after(instructions, return_offset)
            if return_offset is not None
            else None
        )
        if not require_return and return_index == index + 7:
            return index, return_index
        if (
            return_index is None
            or return_index != index + 7
            or return_index + 1 >= len(instructions)
            or _load_source(instructions[return_index]) != result_register
            or instructions[return_index + 1].mnemonic != "Return"
        ):
            continue
        return index, return_index + 2
    return None


def _match_return_completion(
    translator: InstructionTranslator,
    instructions: List[Instruction],
    completion_register: str,
    result_register: str,
    finalizer_offset: int,
) -> Optional[tuple[List[Instruction], str]]:
    if len(instructions) >= 3:
        token, store, jump = instructions[-3:]
        if ((_smi_value(token) or 0) > 0
            and _star_target(store) == completion_register
            and jump.mnemonic in {"Jump", "JumpConstant"}
            and parse_jump_target(jump) == finalizer_offset):
            return instructions[:-3], result_register
    if len(instructions) < 4:
        return None
    token, save_token, save_result, jump = instructions[-4:]
    if (
        _smi_value(token) in {None, 0}
        or _star_target(save_token) != completion_register
        or save_result.mnemonic != "Mov"
        or len(save_result.args) < 2
        or save_result.args[1].strip() != result_register
        or jump.mnemonic not in {"Jump", "JumpConstant"}
        or parse_jump_target(jump) != finalizer_offset
    ):
        return None
    translated = translator.translate(save_result).strip()
    assignment = re.match(
        rf"^{re.escape(result_register)}\s*=\s*(.+)$", translated
    )
    if assignment is None:
        return None
    return instructions[:-4], assignment.group(1).strip()


def _render_try_finally(context, bytecode, translator, instructions):
    if len(bytecode.handler_entries) != 1:
        return None
    entry = bytecode.handler_entries[0]
    start = _instruction_index_at_or_after(instructions, entry.start)
    handler_index = _instruction_index_at_or_after(instructions, entry.handler)
    if start is None or handler_index is None:
        return None
    handler = _match_finally_handler(instructions, handler_index)
    if handler is None:
        return None
    result, completion, pending, finalizer = handler
    dispatch = _match_finally_dispatch(instructions, finalizer, result, completion, pending, require_return=False)
    if dispatch is None:
        return None
    dispatch_start, suffix = dispatch
    body = instructions[start:handler_index]
    finalizer_offset = instructions[finalizer].offset
    returned = _match_return_completion(translator, body, completion, result, finalizer_offset)
    if returned is not None:
        body, expression = returned
        if (suffix + 1 >= len(instructions) or _load_source(instructions[suffix]) != result
            or instructions[suffix + 1].mnemonic != "Return"):
            return None
        suffix += 2
    elif (len(body) >= 4 and _smi_value(body[-4]) == -1
          and _star_target(body[-3]) == result and _star_target(body[-2]) == completion
          and parse_jump_target(body[-1]) == finalizer_offset):
        body = body[:-4]
    else:
        return None
    # Only combine closed regions; cross-region branches need the CFG fallback.
    regions = (instructions[:start], body, instructions[finalizer:dispatch_start])
    for region in regions:
        offsets = {item.offset for item in region}
        if any((target := parse_jump_target(item)) is not None and target not in offsets for item in region):
            return None
    prefix = _strip_exception_scaffolding(instructions[:start], {f"r{entry.data}"}, pending)
    output = render_structured(translator, prefix)
    output.append(f"{INDENT}try {{")
    output.extend(indent_lines(render_structured(translator, body)))
    if returned is not None:
        output.append(f"{INDENT * 2}return {expression}")
    output.append(f"{INDENT}}} finally {{")
    output.extend(indent_lines(render_structured(translator, instructions[finalizer:dispatch_start])))
    output.append(f"{INDENT}}}")
    output.extend(render_structured(translator, instructions[suffix:]))
    return output


def _strip_exception_scaffolding(
    instructions: List[Instruction],
    context_registers: set[str],
    pending_register: str,
) -> List[Instruction]:
    result: List[Instruction] = []
    index = 0
    while index < len(instructions):
        instruction = instructions[index]
        if (
            instruction.mnemonic == "LdaTheHole"
            and index + 1 < len(instructions)
            and _star_target(instructions[index + 1]) == pending_register
        ):
            index += 2
            continue
        if (
            instruction.mnemonic == "Mov"
            and len(instruction.args) >= 2
            and instruction.args[0].strip() == "<context>"
            and instruction.args[1].strip() in context_registers
        ):
            index += 1
            continue
        result.append(instruction)
        index += 1
    return result


def _render_try_catch_finally(
    context: DecompilerContext,
    bytecode: V8BytecodeArray,
    translator: InstructionTranslator,
    instructions: List[Instruction],
) -> Optional[List[str]]:
    entries = bytecode.handler_entries
    for outer in entries:
        if outer.handler != outer.end:
            continue
        outer_start = _instruction_index_at_or_after(instructions, outer.start)
        outer_end = _instruction_index_at_or_after(instructions, outer.end)
        outer_handler = _instruction_index_at_or_after(instructions, outer.handler)
        if outer_start is None or outer_end is None or outer_handler is None:
            continue
        handler = _match_finally_handler(instructions, outer_handler)
        if handler is None:
            continue
        result_register, completion_register, pending_register, finalizer_start = (
            handler
        )
        dispatch = _match_finally_dispatch(
            instructions,
            finalizer_start,
            result_register,
            completion_register,
            pending_register,
        )
        if dispatch is None:
            continue
        dispatch_start, suffix_start = dispatch
        finalizer_offset = instructions[finalizer_start].offset

        inner = next(
            (
                entry
                for entry in entries
                if entry is not outer
                and outer.start <= entry.start
                and entry.end <= outer.end
                and entry.handler < outer.end
            ),
            None,
        )
        if inner is None:
            continue
        try_start = _instruction_index_at_or_after(instructions, inner.start)
        catch_start = _instruction_index_at_or_after(instructions, inner.handler)
        if try_start is None or catch_start is None:
            continue

        try_completion = _match_return_completion(
            translator,
            instructions[try_start:catch_start],
            completion_register,
            result_register,
            finalizer_offset,
        )
        catch_instructions = instructions[catch_start:outer_end]
        push_index = next(
            (
                index
                for index, instruction in enumerate(catch_instructions)
                if instruction.mnemonic == "PushContext"
            ),
            None,
        )
        pop_index = (
            next(
                (
                    index
                    for index, instruction in enumerate(
                        catch_instructions[push_index + 1 :],
                        start=push_index + 1,
                    )
                    if instruction.mnemonic == "PopContext"
                ),
                None,
            )
            if push_index is not None
            else None
        )
        if try_completion is None or push_index is None or pop_index is None:
            continue
        catch_completion = _match_return_completion(
            translator,
            catch_instructions[pop_index + 1 :],
            completion_register,
            result_register,
            finalizer_offset,
        )
        catch_context = next(
            (
                instruction
                for instruction in catch_instructions[:push_index]
                if instruction.mnemonic == "CreateCatchContext"
            ),
            None,
        )
        if catch_completion is None or catch_context is None:
            continue

        context_registers = {
            f"r{entry.data}" for entry in entries if entry.data >= 0
        }
        prefix = _strip_exception_scaffolding(
            instructions[:outer_start],
            context_registers,
            pending_register,
        )
        outer_prefix = _strip_exception_scaffolding(
            instructions[outer_start:try_start],
            context_registers,
            pending_register,
        )
        try_body, try_result = try_completion
        catch_body = catch_instructions[push_index + 1 : pop_index]
        _, catch_result = catch_completion
        finalizer_body = instructions[finalizer_start:dispatch_start]
        catch_name = _catch_binding_name(context, translator, catch_context)

        output = render_structured(translator, prefix)
        if not outer_prefix:
            output.append(f"{INDENT}try {{")
            output.extend(indent_lines(render_structured(translator, try_body)))
            output.append(f"{INDENT * 2}return {try_result}")
            output.append(f"{INDENT}}} catch ({catch_name}) {{")
            output.extend(_catch_cell(context, translator, catch_context, catch_name))
            output.extend(
                indent_lines(render_structured(translator, catch_body))
            )
            output.append(f"{INDENT * 2}return {catch_result}")
        else:
            inner_lines = [f"{INDENT}try {{"]
            inner_lines.extend(
                indent_lines(render_structured(translator, try_body))
            )
            inner_lines.append(f"{INDENT * 2}return {try_result}")
            inner_lines.append(f"{INDENT}}} catch ({catch_name}) {{")
            inner_lines.extend(_catch_cell(context, translator, catch_context, catch_name))
            inner_lines.extend(
                indent_lines(render_structured(translator, catch_body))
            )
            inner_lines.append(f"{INDENT * 2}return {catch_result}")
            inner_lines.append(f"{INDENT}}}")

            output.append(f"{INDENT}try {{")
            output.extend(
                indent_lines(render_structured(translator, outer_prefix))
            )
            output.extend(indent_lines(inner_lines))
        output.append(f"{INDENT}}} finally {{")
        output.extend(
            indent_lines(render_structured(translator, finalizer_body))
        )
        output.append(f"{INDENT}}}")
        if suffix_start < len(instructions):
            output.extend(
                render_structured(translator, instructions[suffix_start:])
            )
        return output
    return None


def _catch_prologue(handler: List[Instruction]) -> Optional[tuple[int, Optional[Instruction]]]:
    if [item.mnemonic for item in handler[:2]] == ["LdaTheHole", "SetPendingMessage"]:
        return 2, None
    if len(handler) < 4:
        return None
    save, create, context = handler[:3]
    if (not _star_target(save) or create.mnemonic != "CreateCatchContext"
            or create.args[0] != _star_target(save) or not _star_target(context)):
        return None
    push = 3
    if (len(handler) >= 7 and handler[3].mnemonic == "LdaTheHole"
            and handler[4].mnemonic == "SetPendingMessage"
            and _load_source(handler[5]) == _star_target(context)):
        push = 6
    if handler[push].mnemonic != "PushContext":
        return None
    return push + 1, create


def _closed_region(items: List[Instruction], exit_offset: int | None = None) -> bool:
    offsets = {item.offset for item in items}
    return all((target := parse_jump_target(item)) is None or target in offsets
               or target == exit_offset for item in items)


def _render_catch_regions(context, translator, instructions, entries) -> Optional[List[str]]:
    # Collapse disjoint, single-entry regions into statements. The ordinary
    # structurer still handles guards, loops and joins around those statements.
    if not entries or any(item.mnemonic.startswith("SwitchOn") for item in instructions):
        return None
    offsets = {item.offset: index for index, item in enumerate(instructions)}
    outer = copy(translator)
    outer.overrides = translator.overrides.copy()
    combined = []
    cursor = 0
    for entry in entries:
        if not all(offset in offsets for offset in (entry.start, entry.end, entry.handler)):
            return None
        start, end, handler = offsets[entry.start], offsets[entry.end], offsets[entry.handler]
        if start < cursor or not start < end <= handler:
            return None
        prefix = start
        if start > cursor:
            save = instructions[start - 1]
            if save.mnemonic == "Mov" and save.args == ["<context>", f"r{entry.data}"]:
                prefix -= 1

        if end == handler:
            if instructions[end - 1].mnemonic not in {"Return", "Throw", "ReThrow"}:
                return None
            resume = len(instructions)
        elif end + 1 == handler and instructions[end].mnemonic in {"Jump", "JumpConstant"}:
            resume = offsets.get(parse_jump_target(instructions[end]))
            if resume is None or resume <= handler:
                return None
        else:
            return None

        prologue = _catch_prologue(instructions[handler:resume])
        if prologue is None:
            return None
        length, create = prologue
        begin = handler + length
        stop = resume
        binding = ""
        cells = []
        if create is not None:
            name = _catch_binding_name(context, translator, create)
            binding = f" ({name})"
            cells = _catch_cell(context, translator, create, name)
            # A nested block can pop a different context. If the protected
            # body returned, this pop (not a skip jump) delimits the suffix.
            saved = instructions[begin - 1].args
            pop = next((i for i in range(begin, resume)
                        if instructions[i].mnemonic == "PopContext" and instructions[i].args == saved), None)
            if pop is not None:
                if end != handler and pop + 1 != resume:
                    return None
                stop, resume = pop, pop + 1
            elif instructions[resume - 1].mnemonic not in {"Return", "Throw", "ReThrow"}:
                return None

        protected = instructions[start:end]
        caught = instructions[begin:stop]
        exit_offset = instructions[stop].offset if stop < len(instructions) else None
        if not _closed_region(protected, entry.end) or not _closed_region(caught, exit_offset):
            return None
        lines = ["try {", *render_structured(translator, protected), f"}} catch{binding} {{"]
        lines.extend(line.removeprefix(INDENT) for line in cells)
        lines.extend(render_structured(translator, caught))
        lines.append("}")
        offset = instructions[prefix].offset
        outer.overrides[offset] = "\n".join(lines)
        combined.extend(instructions[cursor:prefix])
        combined.append(Instruction(offset, "TryCatch", [], instructions[prefix].raw_line))
        cursor = resume

    combined.extend(instructions[cursor:])
    if not _closed_region(combined):
        return None
    return render_structured(outer, combined)


def render_simple_try_catch(
    context: DecompilerContext,
    bytecode: V8BytecodeArray,
    translator: InstructionTranslator,
    instructions: List[Instruction],
) -> Optional[List[str]]:
    entries = bytecode.handler_entries
    if not entries:
        return None
    if len(entries) == 1:
        rendered = _render_try_finally(context, bytecode, translator, instructions)
        if rendered is not None:
            return rendered
    if len(entries) == 2:
        rendered = _render_try_catch_finally(context, bytecode, translator, instructions)
        if rendered is not None:
            return rendered
    return _render_catch_regions(context, translator, instructions, entries)
