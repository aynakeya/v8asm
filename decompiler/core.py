from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Iterable, List, Optional

from .context import DecompilerContext
from .control_flow import render_dispatch
from .instruction import Instruction
from .normalization import normalize_source_instructions
from .objects import V8HeapObject
from .objects.bytecode import V8BytecodeArray
from .parser import parse_objects
from .recovery.propagation import simplify_lines
from .recovery.file import postprocess_source_file
from .recovery.destructuring import recover_object_rest
from .recovery.forof import render_for_of
from .recovery.generators import recover_async_function, recover_generator
from .recovery.literals import recover_object_literals
from .recovery.logical import simplify_control_flow
from .recovery.classes import recover_classes, recover_super_calls
from .recovery.common import FUNCTION_HEADER, MEMBER_KINDS, METHOD_PREFIX, code_tokens
from .runtime import runtime_prelude
from .structured import load_structured_objects
from .statements import INDENT, indent_lines
from .structurer import UnstructuredLoopExit, render_structured
from .translator import InstructionTranslator
from .try_catch import render_simple_try_catch


IDENT_RE = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*$")


def _format_params(context: DecompilerContext, bytecode: V8BytecodeArray) -> str:
    count = bytecode.parameter_count or 0
    user_params = max(0, count - 1)
    return ", ".join(
        context.parameter_declaration(bytecode, index)
        for index in range(user_params)
    )


def _format_constant_pool(
    context: DecompilerContext, bytecode: V8BytecodeArray
) -> List[str]:
    entries = context.constant_pool_entries(bytecode)
    if not entries:
        return []
    lines = ["  // Constant pool:"]
    for entry in entries:
        lines.append(f"  //   [{entry.index}] = {entry.display}")
    return lines


def _sanitize_identifier(name: str, fallback: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_$]", "_", name.strip())
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    if not cleaned:
        return fallback
    if not IDENT_RE.match(cleaned):
        if cleaned[0].isdigit():
            cleaned = f"fn_{cleaned}"
        if not IDENT_RE.match(cleaned):
            return fallback
    return cleaned


def _format_register_locals(
    bytecode: V8BytecodeArray, body: List[str], *, new_target: int | None
) -> List[str]:
    used = set(re.findall(r"\b(?:ACCU|r\d+)\b", code_tokens("\n".join(body))))
    lines = ["  let ACCU;"] if "ACCU" in used else []
    registers = ", ".join(
        f"r{index} = new.target" if index == new_target else f"r{index}"
        for index in range(bytecode.register_count or 0)
        if f"r{index}" in used
    )
    if registers:
        lines.append(f"  let {registers};")
    return lines


def _format_captures(
    context: DecompilerContext, bytecode: V8BytecodeArray
) -> List[str]:
    captures = []
    for binding in context.captured_context_bindings(bytecode):
        owner = context.get_object(binding.defining_bytecode_address)
        owner_function = (
            context.get_function_for_bytecode(owner)
            if isinstance(owner, V8BytecodeArray)
            else None
        )
        owner_name = (
            context.get_function_name(owner_function)
            if owner_function is not None
            else f"bytecode_{binding.defining_bytecode_address:012x}"
        )
        location = (
            f" defined@{binding.definition_offset}"
            if binding.definition_offset is not None
            else ""
        )
        captures.append(
            f"{binding.name} <- {owner_name} slot={binding.slot}{location}"
        )
    return [f"  // Captures: {', '.join(captures)}"] if captures else []


def _render_linear(
    translator: InstructionTranslator, instructions: List[Instruction]
) -> List[str]:
    lines: List[str] = []
    for instruction in instructions:
        translated = translator.translate(instruction)
        offset = instruction.offset if instruction.offset >= 0 else -1
        lines.append(f"  [{offset:4d}] {translated}")
    return lines


def _render_source(
    context: DecompilerContext,
    bytecode: V8BytecodeArray,
    translator: InstructionTranslator,
    instructions: List[Instruction],
) -> List[str]:
    try:
        recovered = render_for_of(translator, instructions)
        if recovered is None:
            recovered = render_simple_try_catch(context, bytecode, translator, instructions)
        if recovered is None:
            if bytecode.handler_entries or any(item.mnemonic == "SwitchOnSmiNoFeedback" for item in instructions):
                return render_dispatch(translator, instructions)
            recovered = render_structured(translator, instructions)
    except UnstructuredLoopExit:
        return render_dispatch(translator, instructions)
    lines = simplify_lines(recovered, recover_structures=True)
    # A remaining jump is executable control flow, not a removable comment.
    if any(re.match(r"^\s*(?://\s*)?(?:(?:if \(.+\)|loop) )?goto (?:offset_|\?)", line)
           for line in lines):
        return render_dispatch(translator, instructions)
    return lines


def decompile_bytecode(
    context: DecompilerContext,
    bytecode: V8BytecodeArray,
    *,
    nested_functions: Optional[List[str]] = None,
    linear: bool = False,
    as_script: bool = False,
) -> str:
    owner = context.get_function_for_bytecode(bytecode)
    if owner:
        raw_name = context.get_function_name(owner)
        fallback = f"fn_{bytecode.address:012x}"
        function_name = _sanitize_identifier(raw_name, fallback)
    else:
        function_name = f"bytecode_{bytecode.address:012x}"

    signature = f"{function_name}({_format_params(context, bytecode)}) {{"
    header = "function " + signature
    metadata = (
        f"  // Bytecode 0x{bytecode.address:012x} "
        f"params={bytecode.parameter_count} "
        f"regs={bytecode.register_count} frame={bytecode.frame_size}"
    )

    translator = InstructionTranslator(context, bytecode)
    original_instructions = [
        Instruction.from_codeline(raw) for raw in bytecode.instructions
    ]
    instructions = original_instructions

    notes: List[str] = []
    lexical_declarations = []
    class_expansions = {}
    nested_functions = list(nested_functions or ())
    original_nested_functions = nested_functions
    try:
        if linear:
            body_lines = _render_linear(translator, instructions)
        else:
            if owner and owner.func_kind in {"AsyncFunction", "AsyncArrowFunction", "AsyncConciseMethod", "StaticAsyncConciseMethod"}:
                recovered = recover_async_function(translator, instructions)
                if recovered is not None:
                    bytecode, instructions = recovered
                    translator.bytecode = bytecode
                    header = "async " + header
                else:
                    notes.append("  // WARNING: unrecognized async function protocol; retaining bytecode operations")
            normalization = normalize_source_instructions(
                context, bytecode, instructions
            )
            instructions = normalization.instructions
            if translator.derived:
                instructions = recover_super_calls(translator, instructions)
            lexical_declarations = list(
                normalization.lexical_declarations
            )
            nested_functions, class_expansions = recover_classes(
                context, bytecode, translator, instructions, nested_functions
            )
            dispatch = None
            if owner and owner.func_kind in {
                "GeneratorFunction", "ConciseGeneratorMethod", "StaticConciseGeneratorMethod",
                "AsyncGeneratorFunction", "AsyncConciseGeneratorMethod", "StaticAsyncConciseGeneratorMethod",
            }:
                asynchronous = "Async" in owner.func_kind
                generator = recover_generator(translator, instructions, asynchronous)
                if generator is not None:
                    instructions, dispatch = generator
                    header = ("async function* " if asynchronous else "function* ") + signature
                else:
                    notes.append("  // WARNING: unrecognized generator protocol; retaining bytecode operations")
            if dispatch:
                body_lines = render_dispatch(translator, instructions, generator=dispatch)
            else:
                body_lines = _render_source(context, bytecode, translator, instructions)
    except RecursionError:
        notes.append(
            "  // WARNING: structurer recursion overflow, "
            "fallback to linear output"
        )
        translator.overrides.clear()
        class_expansions = {}
        nested_functions = original_nested_functions
        body_lines = _render_linear(translator, original_instructions)
    except Exception as exc:
        notes.append(
            f"  // WARNING: decompile error ({type(exc).__name__}), "
            "fallback to linear output"
        )
        translator.overrides.clear()
        class_expansions = {}
        nested_functions = original_nested_functions
        body_lines = _render_linear(translator, original_instructions)

    nested_owners = {
        context.get_function_name(function): function
        for child in context.child_functions(bytecode)
        if (function := context.get_function_for_bytecode(child)) is not None
    }
    if not linear and not notes:
        kinds = {name: function.func_kind for name, function in nested_owners.items()}
        body_lines = recover_object_rest(body_lines)
        body_lines = simplify_control_flow(body_lines)
        body_lines, nested_functions = recover_object_literals(body_lines, nested_functions, kinds)

    body: List[str] = [metadata]
    body.extend(_format_captures(context, bytecode))
    if as_script:
        lexical_declarations = context.script_context_declarations(bytecode) + lexical_declarations
    # Generators use the same incoming register for their resume state.
    new_target = None
    if not linear and not as_script and owner and owner.func_kind in {
        "NormalFunction", "BaseConstructor", "DefaultBaseConstructor",
        "DerivedConstructor", "DefaultDerivedConstructor",
    }:
        new_target = bytecode.incoming_register
    body.extend(_format_register_locals(bytecode, body_lines, new_target=new_target))
    if not linear and translator.derived and any("__v8_receiver" in line for line in body_lines):
        body.append("  let __v8_receiver = HOLE;")
    block_variables = [context.scope_variable(scope.address)
                       for scope in context.bytecode_scopes.get(bytecode.address, ())
                       if context.uses_scope_cell(scope.address)]
    if block_variables:
        body.append(f"  let {', '.join(block_variables)};")
    if lexical_declarations:
        declarations = ", ".join(
            (
                f"{declaration.name} = {declaration.initializer}"
                if declaration.initializer is not None
                else declaration.name
            )
            for declaration in lexical_declarations
        )
        body.append(f"  let {declarations};")
    body.extend(notes)
    if linear or notes:
        body.extend(_format_constant_pool(context, bytecode))
    for nested in nested_functions or ():
        declaration = FUNCTION_HEADER.match(nested)
        function = nested_owners.get(declaration[1]) if declaration else None
        child = context.get_object(function.trusted_function_data.address) if function and function.trusted_function_data else None
        scopes = context.closure_scope_variables(child) if child and not linear else []
        if scopes:
            nested = _closure_factory(context, function, nested, scopes)
        elif not linear and function and function.func_kind in MEMBER_KINDS:
            # An unmerged method is still not a constructor. Keep its callable
            # identity and original name instead of emitting a normal function.
            name = function.name_value
            if name is None:
                name = "" if function.name is None else declaration[1]
            key = json.dumps(name)
            nested = "\n".join([
                f"const {declaration[1]} = {{",
                f"  {METHOD_PREFIX.get(function.func_kind, '')}[{key}]({declaration[2]}) {{",
                *indent_lines(nested.splitlines()[1:-1]),
                "  }",
                f"}}[{key}];",
            ])
        body.append("")
        body.extend(indent_lines(nested.splitlines()))
    body.extend(body_lines)
    if class_expansions:
        expanded = []
        for line in body:
            for marker, expression in class_expansions.items():
                if marker in line:
                    indent = line[:len(line) - len(line.lstrip())]
                    line = line.replace(marker, expression.replace("\n", "\n" + indent))
            expanded.extend(line.splitlines())
        body = expanded
    if as_script:
        while body and not body[-1]:
            body.pop()
        if body and body[-1].lstrip().startswith("return "):
            body.pop()
        return "\n".join(
            line[len(INDENT) :] if line.startswith(INDENT) else line
            for line in body
        )

    lines: List[str] = [header, *body]
    lines.append("}")
    return "\n".join(lines)


def _decompile_function_tree(
    context: DecompilerContext,
    bytecode: V8BytecodeArray,
    linear: bool,
    ancestors: frozenset[int] = frozenset(),
) -> str:
    if bytecode.address in ancestors:
        return decompile_bytecode(context, bytecode, linear=linear)
    next_ancestors = ancestors | {bytecode.address}
    nested = [
        _decompile_function_tree(context, child, linear, next_ancestors)
        for child in context.child_functions(bytecode)
    ]
    rendered = decompile_bytecode(
        context,
        bytecode,
        nested_functions=nested,
        linear=linear,
        as_script=not linear and context.is_script(bytecode),
    )
    return rendered


def _closure_factory(context, owner, rendered, scopes):
    name = context.get_function_name(owner)
    parts = rendered.splitlines()
    declaration = FUNCTION_HEADER.match(parts[0])
    if owner.func_kind in MEMBER_KINDS:
        key = json.dumps(owner.name_value or "")
        parts = ["return {", f"  {METHOD_PREFIX.get(owner.func_kind, '')}[{key}]({declaration[2]}) {{",
                 *indent_lines(parts[1:-1]), "  }", f"}}[{key}];"]
    elif owner.func_kind in {"ArrowFunction", "AsyncArrowFunction"}:
        key = json.dumps(owner.name_value or "")
        prefix = "async " if owner.func_kind == "AsyncArrowFunction" else ""
        parts = [f"return {{ [{key}]: {prefix}({declaration[2]}) => {{",
                 *indent_lines(parts[1:-1]), f"}} }}[{key}];"]
    else:
        parts[0] = "return " + parts[0]
        parts[-1] += ";"
    return "\n".join([f"function make_{name}({', '.join(scopes)}) {{",
                      *indent_lines(parts), "}"])


def _read_disassembly_objects(path: Path):
    data = path.read_bytes()
    if data.lstrip().startswith(b"{"):
        document = json.loads(data.decode("utf-8"))
        return load_structured_objects(document)
    return parse_objects(data.decode("utf-8", errors="replace").splitlines())


def decompile_objects(
    objects: Iterable[V8HeapObject], *, linear: bool = False, runtime: bool = False
) -> str:
    object_list = list(objects)
    context = DecompilerContext(object_list)

    outputs: List[str] = []
    for obj in object_list:
        if isinstance(obj, V8BytecodeArray) and not context.is_nested_function(obj):
            outputs.append(_decompile_function_tree(context, obj, linear))
    output = "\n\n".join(outputs)
    if not linear:
        output = postprocess_source_file(output)
    if runtime:
        output = runtime_prelude().rstrip() + "\n\n" + output
    return output


def decompile_file(
    path: Path, *, linear: bool = False, runtime: bool = False
) -> str:
    return decompile_objects(
        _read_disassembly_objects(path), linear=linear, runtime=runtime
    )
