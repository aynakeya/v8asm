from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Callable, List, Optional, Sequence, TYPE_CHECKING

from .instruction import Instruction
from .objects import (
    V8Address,
    V8FixedArray,
    V8SharedFunctionInfo,
    V8Smi,
)
from .objects.bytecode import V8BytecodeArray
from .utils import parse_jump_target

if TYPE_CHECKING:
    from .context import DecompilerContext


INDEX_RE = re.compile(r"^\[(-?\d+)\]$")


@dataclass(frozen=True)
class DefaultParameterInitializer:
    parameter_index: int
    value: str
    target_register: str | None
    instruction_offsets: tuple[int, int, int, int, int, int]


@dataclass(frozen=True)
class LexicalDeclaration:
    name: str
    initializer: str | None = None


@dataclass(frozen=True)
class NormalizedInstructions:
    instructions: List[Instruction]
    lexical_declarations: tuple[LexicalDeclaration, ...] = ()


LiteralLoader = Callable[[Instruction], Optional[str]]


def _parameter_index(instruction: Instruction) -> Optional[int]:
    if instruction.mnemonic != "Ldar" or not instruction.args:
        return None
    parameter = instruction.args[0].strip()
    if not parameter.startswith("a") or not parameter[1:].isdigit():
        return None
    return int(parameter[1:])


def _star_register(instruction: Instruction) -> Optional[str]:
    suffix = instruction.mnemonic.removeprefix("Star")
    if suffix.isdigit():
        return f"r{int(suffix)}"
    if instruction.mnemonic == "Star" and instruction.args:
        register = instruction.args[0].strip()
        return register if register.startswith("r") else None
    return None


def _remove_unused_update_copies(instructions: List[Instruction]) -> List[Instruction]:
    # Ignition may save the previous value before replacing a register. Check
    # both successors and loop backedges, not just the next linear assignment.
    candidates = [
        i for i, (move, store) in enumerate(zip(instructions, instructions[1:]))
        if move.mnemonic == "Mov" and move.args[0] == _star_register(store)
        and re.fullmatch(r"r\d+", move.args[1])
    ]
    if not candidates or any(item.mnemonic.startswith("SwitchOn") for item in instructions):
        return instructions
    offsets = {item.offset: index for index, item in enumerate(instructions)}
    targets = {parse_jump_target(item) for item in instructions}

    def has_read(start: int, register: str) -> bool:
        pending = [start]
        seen = set()
        while pending:
            index = pending.pop()
            if index in seen or index == len(instructions):
                continue
            seen.add(index)
            item = instructions[index]
            if _star_register(item) == register:
                continue
            if item.mnemonic == "Mov" and item.args[1] == register and item.args[0] != register:
                continue
            if register in item.args or item.mnemonic == f"Ldar{register[1:]}":
                return True
            for arg in item.args:
                span = re.fullmatch(r"r(\d+)-r(\d+)", arg)
                if span and int(span[1]) <= int(register[1:]) <= int(span[2]):
                    return True
            if item.mnemonic.startswith("Jump"):
                target = parse_jump_target(item)
                if target not in offsets:
                    return True
                pending.append(offsets[target])
                if not item.mnemonic.startswith("JumpIf"):
                    continue
            if item.mnemonic not in {"Return", "Throw", "ReThrow", "Abort"}:
                pending.append(index + 1)
        return False

    unused = {i for i in candidates if instructions[i].offset not in targets
              and not has_read(i + 1, instructions[i].args[1])}
    return [item for i, item in enumerate(instructions) if i not in unused]


def find_default_parameter_initializers(
    instructions: Sequence[Instruction], literal_loader: LiteralLoader
) -> List[DefaultParameterInitializer]:
    conditional_jumps = {
        "JumpIfNotUndefined",
        "JumpIfNotUndefinedConstant",
    }
    unconditional_jumps = {"Jump", "JumpConstant"}
    initializers: List[DefaultParameterInitializer] = []
    for index in range(len(instructions) - 5):
        window = instructions[index : index + 6]
        load, branch, default_load, join, alternate, store = window
        parameter_index = _parameter_index(load)
        if parameter_index is None:
            continue
        if branch.mnemonic not in conditional_jumps:
            continue
        if join.mnemonic not in unconditional_jumps:
            continue
        if _parameter_index(alternate) != parameter_index:
            continue
        if not store.mnemonic.startswith("Star"):
            continue
        if parse_jump_target(branch) != alternate.offset:
            continue
        if parse_jump_target(join) != store.offset:
            continue
        value = literal_loader(default_load)
        if value is None:
            continue
        initializers.append(
            DefaultParameterInitializer(
                parameter_index,
                value,
                _star_register(store),
                tuple(instruction.offset for instruction in window),
            )
        )
    return initializers


def _rewrite_default_parameter_initializers(
    instructions: Sequence[Instruction],
    initializers: Sequence[DefaultParameterInitializer],
) -> List[Instruction]:
    by_start = {
        initializer.instruction_offsets[0]: initializer
        for initializer in initializers
    }
    output: List[Instruction] = []
    index = 0
    while index < len(instructions):
        initializer = by_start.get(instructions[index].offset)
        window = instructions[index : index + 6]
        if (
            initializer is not None
            and len(window) == 6
            and tuple(instruction.offset for instruction in window)
            == initializer.instruction_offsets
        ):
            output.extend((window[4], window[5]))
            index += 6
            continue
        output.append(instructions[index])
        index += 1
    return output


def _index(token: str) -> Optional[int]:
    match = INDEX_RE.match(token.strip())
    return int(match.group(1)) if match else None


def _context_load_name(
    context: DecompilerContext,
    bytecode: V8BytecodeArray,
    instruction: Instruction,
) -> Optional[str]:
    current_loads = {
        "LdaCurrentContextSlot",
        "LdaImmutableCurrentContextSlot",
        "LdaCurrentScriptContextSlot",
    }
    depth_loads = {"LdaContextSlot", "LdaImmutableContextSlot"}
    if instruction.mnemonic in current_loads and instruction.args:
        slot = _index(instruction.args[0])
        depth = 0
    elif instruction.mnemonic in depth_loads and len(instruction.args) >= 3:
        if instruction.args[0].strip() not in {"<context>", "context"}:
            return None
        slot = _index(instruction.args[1])
        depth = _index(instruction.args[2])
    else:
        return None
    if slot is None or depth is None:
        return None
    binding = context.context_slot_binding(bytecode, slot, depth, offset=instruction.offset)
    if binding is None or binding.name not in context.prologue_initialized_names(
        binding.defining_bytecode_address
    ):
        return None
    return binding.name


def _is_redundant_hole_check(
    context: DecompilerContext,
    bytecode: V8BytecodeArray,
    load: Instruction,
    check: Instruction,
) -> bool:
    if check.mnemonic != "ThrowReferenceErrorIfHole" or not check.args:
        return False
    name = _context_load_name(context, bytecode, load)
    constant_index = _index(check.args[0])
    if name is None or constant_index is None:
        return False
    constants = context.constant_pool_entries(bytecode)
    if not 0 <= constant_index < len(constants):
        return False
    return constants[constant_index].display == json.dumps(name)


def _remove_redundant_hole_checks(
    context: DecompilerContext,
    bytecode: V8BytecodeArray,
    instructions: Sequence[Instruction],
) -> List[Instruction]:
    output: List[Instruction] = []
    for instruction in instructions:
        if output and _is_redundant_hole_check(
            context, bytecode, output[-1], instruction
        ):
            continue
        output.append(instruction)
    return output


def _is_function_declaration_array(
    context: DecompilerContext,
    bytecode: V8BytecodeArray,
    declaration_array: object,
) -> bool:
    if not isinstance(declaration_array, V8FixedArray):
        return False
    if not declaration_array.elements or len(declaration_array.elements) % 2:
        return False
    for index in range(0, len(declaration_array.elements), 2):
        function_reference = declaration_array.elements[index]
        flags = declaration_array.elements[index + 1]
        if not isinstance(function_reference, V8Address) or not isinstance(
            flags, V8Smi
        ):
            return False
        function = context.get_object(function_reference.address)
        function_bytecode = (
            context.get_object(function.trusted_function_data.address)
            if isinstance(function, V8SharedFunctionInfo)
            and function.trusted_function_data is not None
            else None
        )
        if (
            not isinstance(function_bytecode, V8BytecodeArray)
            or function_bytecode is bytecode
            or context.is_nested_function(function_bytecode)
        ):
            return False
    return True


def _remove_redundant_function_declarations(
    context: DecompilerContext,
    bytecode: V8BytecodeArray,
    instructions: Sequence[Instruction],
) -> List[Instruction]:
    output: List[Instruction] = []
    index = 0
    while index < len(instructions):
        window = instructions[index : index + 4]
        if len(window) < 4:
            output.extend(window)
            break
        load, store, closure_move, call = window
        store_register = _star_register(store)
        closure_register = (
            closure_move.args[1].strip()
            if closure_move.mnemonic == "Mov"
            and len(closure_move.args) >= 2
            and closure_move.args[0].strip() == "<closure>"
            else None
        )
        runtime = call.args[0].strip() if call.args else ""
        register_range = call.args[1].strip() if len(call.args) >= 2 else ""
        declaration_array = context.constant_object_for_instruction(
            bytecode, load
        )
        if (
            load.mnemonic == "LdaConstant"
            and store_register is not None
            and closure_register is not None
            and call.mnemonic == "CallRuntime"
            and runtime == "[DeclareGlobals]"
            and register_range == f"{store_register}-{closure_register}"
            and _is_function_declaration_array(
                context, bytecode, declaration_array
            )
        ):
            index += 4
            continue
        output.append(instructions[index])
        index += 1
    return output


def _remove_parameter_body_context(
    context: DecompilerContext,
    bytecode: V8BytecodeArray,
    instructions: Sequence[Instruction],
    initializers: Sequence[DefaultParameterInitializer],
) -> tuple[List[Instruction], tuple[LexicalDeclaration, ...]]:
    if not initializers:
        return list(instructions), ()

    last_store_offset = max(
        initializer.instruction_offsets[-1] for initializer in initializers
    )
    try:
        store_index = next(
            index
            for index, instruction in enumerate(instructions)
            if instruction.offset == last_store_offset
        )
    except StopIteration:
        return list(instructions), ()

    context_index = store_index + 1
    if context_index + 3 >= len(instructions):
        return list(instructions), ()
    create = instructions[context_index]
    push = instructions[context_index + 1]
    if create.mnemonic != "CreateBlockContext" or push.mnemonic != "PushContext":
        return list(instructions), ()

    scope = context.scope_for_instruction(bytecode, create)
    if scope is None or scope.scope_type != "BLOCK_SCOPE":
        return list(instructions), ()
    expected_slots = set(scope.context_slot_names)
    if not expected_slots:
        return list(instructions), ()

    initialized_slots: set[int] = set()
    end_index = context_index + 2
    while end_index + 1 < len(instructions):
        hole = instructions[end_index]
        store = instructions[end_index + 1]
        if hole.mnemonic != "LdaTheHole":
            break
        if store.mnemonic != "StaCurrentContextSlot" or not store.args:
            break
        slot = _index(store.args[0])
        if slot is None or slot not in expected_slots:
            break
        initialized_slots.add(slot)
        end_index += 2
    if initialized_slots != expected_slots:
        return list(instructions), ()

    declaration_names = {
        slot: name
        for slot in sorted(expected_slots)
        if (name := context.scope_slot_name(scope, slot)) is not None
    }
    if len(declaration_names) != len(expected_slots):
        return list(instructions), ()

    parameter_by_register = {
        initializer.target_register: context.parameter_name(
            bytecode, initializer.parameter_index
        )
        for initializer in initializers
        if initializer.target_register is not None
    }
    declaration_initializers: dict[int, str] = {}
    body_start = end_index
    while body_start + 1 < len(instructions):
        load = instructions[body_start]
        store = instructions[body_start + 1]
        if load.mnemonic != "Ldar" or not load.args:
            break
        parameter = parameter_by_register.get(load.args[0].strip())
        if parameter is None:
            break
        if store.mnemonic != "StaCurrentContextSlot" or not store.args:
            break
        slot = _index(store.args[0])
        if slot is None or slot not in declaration_names:
            break
        declaration_initializers[slot] = parameter
        body_start += 2

    declarations = tuple(
        LexicalDeclaration(name, declaration_initializers.get(slot, "HOLE"))
        for slot, name in sorted(declaration_names.items())
    )
    return (
        list(instructions[:context_index]) + list(instructions[body_start:]),
        declarations,
    )


def _simple_context_initializer(
    context: DecompilerContext,
    bytecode: V8BytecodeArray,
    instruction: Instruction,
) -> Optional[str]:
    if instruction.mnemonic == "Ldar" and instruction.args:
        parameter = instruction.args[0].strip()
        if parameter == "<this>":
            owner = context.get_function_for_bytecode(bytecode)
            if owner and owner.func_kind in {"DerivedConstructor", "DefaultDerivedConstructor"}:
                return "HOLE"
            return "this"
        if parameter.startswith("a") and parameter[1:].isdigit():
            return context.parameter_name(bytecode, int(parameter[1:]))
        return None
    literals = {
        "CreateEmptyArrayLiteral": "[]",
        "CreateEmptyObjectLiteral": "{}",
        "CreateMappedArguments": "arguments",
        "CreateUnmappedArguments": "create_unmapped_arguments(...arguments)",
    }
    if instruction.mnemonic in literals:
        return literals[instruction.mnemonic]
    return context.literal_load(bytecode, instruction)


def _remove_function_context_prologue(
    context: DecompilerContext,
    bytecode: V8BytecodeArray,
    instructions: Sequence[Instruction],
) -> tuple[List[Instruction], tuple[LexicalDeclaration, ...]]:
    try:
        create_index = next(
            index
            for index, instruction in enumerate(instructions)
            if instruction.mnemonic == "CreateFunctionContext"
        )
    except StopIteration:
        return list(instructions), ()
    if create_index + 1 >= len(instructions):
        return list(instructions), ()
    create = instructions[create_index]
    push = instructions[create_index + 1]
    if push.mnemonic != "PushContext":
        return list(instructions), ()

    scope = context.scope_for_instruction(bytecode, create)
    if scope is None or scope.scope_type != "FUNCTION_SCOPE":
        return list(instructions), ()
    expected_slots = set(scope.context_slot_names)
    if not expected_slots:
        return list(instructions), ()

    removed = {create_index, create_index + 1}
    names = {slot: context.scope_slot_name(scope, slot) for slot in expected_slots}
    # Parameters, lexical holes and closure stores may be interleaved. Only
    # hoist consecutive initializers; later writes stay at their original offset.
    bound: set[int] = set()
    initializers: dict[int, str] = {}
    index = create_index + 2
    while index + 1 < len(instructions):
        load, store = instructions[index:index + 2]
        if load.mnemonic == "CreateClosure" and _star_register(store) is not None:
            index += 2
            continue
        if store.mnemonic != "StaCurrentContextSlot" or not store.args:
            break
        slot = _index(store.args[0])
        if slot not in names or slot in bound:
            break
        if slot in initializers and initializers[slot] != "HOLE":
            break

        if load.mnemonic == "LdaTheHole":
            initializers[slot] = "HOLE"
        elif load.mnemonic == "CreateClosure" and slot not in initializers:
            function = context.constant_object_for_instruction(bytecode, load)
            if not isinstance(function, V8SharedFunctionInfo) or context.get_function_name(function) != names[slot]:
                break
            bound.add(slot)
        else:
            value = _simple_context_initializer(context, bytecode, load)
            if value is None:
                break
            if _parameter_index(load) is not None and names[slot] == value and slot not in initializers:
                bound.add(slot)
            else:
                initializers[slot] = value
        removed.update((index, index + 1))
        index += 2

    # Captured vars can have their first write inside a closure. Parameters
    # and nested declarations already provide their own per-call bindings.
    declared = {context.parameter_name(bytecode, index)
                for index in range((bytecode.parameter_count or 0) - 1)}
    declared.update(context.get_function_name(function) for child in context.child_functions(bytecode)
                    if (function := context.get_function_for_bytecode(child)) is not None)
    declarations = tuple(
        LexicalDeclaration(names[slot], initializers.get(slot))
        for slot in sorted(expected_slots - bound) if names[slot] not in declared
    )
    return [item for i, item in enumerate(instructions) if i not in removed], declarations


def prologue_initialized_names(
    context: DecompilerContext, bytecode: V8BytecodeArray
) -> frozenset[str]:
    instructions = [Instruction.from_codeline(raw) for raw in bytecode.instructions]
    parameters = context.parameter_initializers(bytecode)
    rewritten = _rewrite_default_parameter_initializers(instructions, parameters)
    rewritten, function_declarations = _remove_function_context_prologue(
        context, bytecode, rewritten
    )
    _, body_declarations = _remove_parameter_body_context(
        context, bytecode, rewritten, parameters
    )
    return frozenset(
        declaration.name for declaration in (*function_declarations, *body_declarations)
        if declaration.initializer is not None and declaration.initializer != "HOLE"
    )


def lifted_body_scopes(context: DecompilerContext, bytecode: V8BytecodeArray) -> set[int]:
    parameters = context.parameter_initializers(bytecode)
    if not parameters:
        return set()
    original = [Instruction.from_codeline(raw) for raw in bytecode.instructions]
    rewritten = _rewrite_default_parameter_initializers(original, parameters)
    rewritten, _ = _remove_function_context_prologue(context, bytecode, rewritten)
    normalized, _ = _remove_parameter_body_context(context, bytecode, rewritten, parameters)
    retained = {item.offset for item in normalized}
    return {scope.address for item in rewritten
            if item.mnemonic == "CreateBlockContext" and item.offset not in retained
            and (scope := context.scope_for_instruction(bytecode, item)) is not None}


def normalize_source_instructions(
    context: DecompilerContext,
    bytecode: V8BytecodeArray,
    instructions: Sequence[Instruction],
) -> NormalizedInstructions:
    initializers = context.parameter_initializers(bytecode)
    without_declarations = _remove_redundant_function_declarations(
        context, bytecode, instructions
    )
    rewritten = _rewrite_default_parameter_initializers(
        without_declarations, initializers
    )
    without_function_context, function_declarations = (
        _remove_function_context_prologue(context, bytecode, rewritten)
    )
    without_context, declarations = _remove_parameter_body_context(
        context, bytecode, without_function_context, initializers
    )
    normalized = _remove_redundant_hole_checks(
        context, bytecode, without_context
    )
    if not bytecode.handler_entries:
        normalized = _remove_unused_update_copies(normalized)
    return NormalizedInstructions(
        _recover_global_typeof(context, bytecode, normalized),
        function_declarations + declarations,
    )


def _recover_global_typeof(
    context: DecompilerContext,
    bytecode: V8BytecodeArray,
    instructions: Sequence[Instruction],
) -> List[Instruction]:
    if not any(item.mnemonic == "LdaGlobalInsideTypeof" for item in instructions):
        return list(instructions)
    boundaries = {parse_jump_target(item) for item in instructions}
    for handler in bytecode.handler_entries:
        boundaries.update((handler.start, handler.end, handler.handler))
    for item in instructions:
        if item.mnemonic.startswith("SwitchOn"):
            operand = {"SwitchOnSmiNoFeedback": 0, "SwitchOnGeneratorState": 1}.get(item.mnemonic)
            if operand is None or len(item.args) <= operand + 1:
                raise ValueError("cannot prove global typeof entry boundaries")
            start, count = _index(item.args[operand]), _index(item.args[operand + 1])
            pool = context.constant_pool_entries(bytecode)
            if start is None or count is None or min(start, count) < 0 or start + count > len(pool):
                raise ValueError("global typeof has an unresolved switch predecessor")
            for entry in pool[start:start + count]:
                if not isinstance(entry.raw, V8Smi):
                    raise ValueError("global typeof has an unresolved switch target")
                boundaries.add(item.offset + item.prefix_size + entry.raw.value)
    output: List[Instruction] = []
    index = 0
    while index < len(instructions):
        load = instructions[index]
        if load.mnemonic != "LdaGlobalInsideTypeof":
            output.append(load)
            index += 1
            continue
        test = instructions[index + 1] if index + 1 < len(instructions) else None
        if (test is None or test.mnemonic not in {"TypeOf", "TestTypeOf"}
            or test.offset in boundaries):
            raise ValueError("global typeof is not a single-entry instruction pair")
        # Reading an unresolvable global is allowed only as an operand of typeof.
        # Preserve that Reference operation instead of first loading its value.
        output.append(Instruction(
            load.offset, "TypeOfGlobal" if test.mnemonic == "TypeOf" else "TestTypeOfGlobal",
            [load.args[0], *test.args], load.raw_line,
        ))
        index += 2
    return output
