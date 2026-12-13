"""Recover class definitions and derived constructor calls."""

import json
import re

from ..objects import V8Address, V8ClassBoilerplate, V8SharedFunctionInfo, V8Smi, V8String
from ..instruction import Instruction
from ..try_catch import _star_target
from ..utils import parse_jump_target
from .common import FUNCTION_HEADER, METHOD_PREFIX


def _checked_construct(translator, instructions, guard):
    checked = instructions[guard].args[0]
    aliases = {checked}
    index = guard + 1
    while index < len(instructions):
        item = instructions[index]
        if item.mnemonic == "Mov":
            source, dest = item.args
            aliases.discard(dest)
            if source in aliases:
                aliases.add(dest)
        elif _star_target(item):
            aliases.discard(_star_target(item))
        else:
            break
        index += 1
    if index >= len(instructions):
        return None
    item = instructions[index]
    if item.mnemonic == "CallJSRuntime" and item.args[0] == "[Reflect.construct]":
        # Non-final spreads are materialized in an array before the call.
        args = translator._expand_range(item.args[1])
        if len(args) == 3 and args[0] in aliases:
            return index, [args[0], item.mnemonic, args[1]], args[2]
    elif item.mnemonic == "Ldar" and index + 1 < len(instructions):
        call = instructions[index + 1]
        if (call.mnemonic in {"Construct", "ConstructWithSpread", "ConstructForwardAllArgs"}
                and call.args[0] in aliases):
            return index + 1, [call.args[0], call.mnemonic, *call.args[1:]], item.args[0]
    return None


def recover_super_calls(translator, instructions: list[Instruction]) -> list[Instruction]:
    skip = set()
    replacements = {}
    for guard, check in enumerate(instructions):
        if check.mnemonic != "ThrowIfNotSuperConstructor":
            continue
        matched = _checked_construct(translator, instructions, guard)
        if matched is None:
            continue
        index, args, new_target = matched
        call = instructions[index]
        if guard and instructions[guard - 1].mnemonic.removesuffix("Constant") == "JumpIfTrue":
            # V8 can skip default constructors. Only collapse the fast path if
            # both paths produce the same register and rejoin after the store.
            branch = guard - 1
            start = branch - 1
            while start >= 0 and instructions[start].mnemonic in {"Mov", "Ldar"}:
                start -= 1
            if (start < 0 or instructions[start].mnemonic != "FindNonDefaultConstructorOrConstruct"
                    or index + 2 >= len(instructions) or _star_target(instructions[index + 1]) != check.args[0]
                    or parse_jump_target(instructions[branch]) != instructions[index + 2].offset):
                continue
            find = instructions[start]
            flag, constructor = translator._expand_range(find.args[2])
            sources = {}
            load = None
            for pos in range(start + 1, branch):
                item = instructions[pos]
                if item.mnemonic == "Mov":
                    src, dest = item.args
                    sources[dest] = sources.get(src, src)
                else:
                    load = pos if sources.get(item.args[0], item.args[0]) == flag else None
            if (load is None or sources.get(check.args[0], check.args[0]) != constructor
                    or sources.get(new_target, new_target) != find.args[1]):
                continue
            replacements[start] = Instruction(find.offset, "GetSuperConstructor",
                                              [constructor, find.args[0]], find.raw_line)
            skip.update((load, branch))
        replacements[index] = Instruction(call.offset, "SuperConstruct", args, call.raw_line)
        skip.add(guard)
        if call.mnemonic != "CallJSRuntime":
            skip.add(index - 1)
    return [replacements.get(i, item) for i, item in enumerate(instructions) if i not in skip]


def recover_classes(context, bytecode, translator, instructions, nested_functions):
    if not any(item.mnemonic == "CallRuntime" and item.args[0] == "[DefineClass]" for item in instructions):
        return nested_functions, {}
    definitions = {}
    for source in nested_functions:
        match = FUNCTION_HEADER.match(source)
        if match:
            definitions[match[1]] = (match[2], source.splitlines()[1:-1])
    registers = {}
    origins = {}
    accumulator = None
    accumulator_origin = set()
    consumed = set()
    expansions = {}
    strings = [obj.value for obj in context.objects if isinstance(obj, V8String)]
    guards = {
        jump.offset for jump, throw, after in zip(instructions, instructions[1:], instructions[2:])
        if jump.mnemonic.removesuffix("Constant") == "JumpIfFalse" and throw.mnemonic == "CallRuntime"
        and throw.args[0] == "[ThrowStaticPrototypeError]" and parse_jump_target(jump) == after.offset
    }
    boundaries = {parse_jump_target(item) for item in instructions if item.offset not in guards}
    for item in instructions:
        if item.offset in boundaries:
            registers.clear()
            origins.clear()
            accumulator = None
        op, args = item.mnemonic, item.args
        if op in {"LdaConstant", "CreateClosure"}:
            accumulator = context.constant_object_for_instruction(bytecode, item)
            accumulator_origin = {item.offset}
        elif op == "LdaTheHole":
            accumulator = "HOLE"
            accumulator_origin = {item.offset}
        elif op == "Ldar":
            accumulator = registers.get(args[0])
            accumulator_origin = origins.get(args[0], set()) | {item.offset}
        elif op == "Star" or (op.startswith("Star") and op[4:].isdigit()):
            register = args[0] if op == "Star" else f"r{op[4:]}"
            registers[register] = accumulator
            origins[register] = accumulator_origin | {item.offset}
        elif op == "Mov":
            registers[args[1]] = registers.get(args[0])
            origins[args[1]] = origins.get(args[0], set()) | {item.offset}
        elif (op in {"LdaImmutableContextSlot", "LdaImmutableCurrentContextSlot", "LdaContextSlot",
                     "LdaCurrentContextSlot", "LdaGlobal", "ThrowReferenceErrorIfHole", "TestEqualStrict",
                     "GetNamedProperty", "GetKeyedProperty", "ToName"}
              or op.startswith(("CallUndefinedReceiver", "CallProperty")) or item.offset in guards
              or op == "CallRuntime" and args[0] == "[ThrowStaticPrototypeError]"):
            # Computing a member key can have effects. Keep those instructions
            # in place; only the resulting key register enters the class.
            accumulator = None
            accumulator_origin = set()
        elif op == "CallRuntime" and args[0] == "[DefineClass]":
            arguments = translator._expand_range(args[1])
            boilerplate = registers.get(arguments[0])
            rendered = _render_class(context, boilerplate, arguments, registers, definitions)
            if rendered is not None:
                text, functions, aliases = rendered
                marker_name = f"__v8_class_{bytecode.address:x}_{item.offset}"
                while any(marker_name in value for value in strings):
                    marker_name += "_"
                parent = arguments[boilerplate.argument_indices["prototype"]]
                inputs = [] if registers.get(parent) == "HOLE" else [parent]
                inputs.extend(arguments[m["key_index"]] for m in boilerplate.members if "key_index" in m)
                params = ", ".join(inputs)
                marker = f"{marker_name}({params})"
                if inputs:
                    expansions[marker_name] = f"(({params}) => {text})"
                else:
                    expansions[marker] = "(" + text + ")"
                for argument in arguments:
                    if argument in inputs:
                        continue
                    for offset in origins.get(argument, ()):
                        translator.overrides[offset] = ""
                constructor_register = arguments[boilerplate.argument_indices["constructor"]]
                translator.overrides[item.offset] = "\n".join([
                    f"{constructor_register} = {marker}",
                    *(f"{alias} = {constructor_register}" for alias in aliases if alias != constructor_register),
                    f"ACCU = {constructor_register}.prototype",
                ])
                consumed.update(functions)
            accumulator = None
        else:
            # Class arguments are produced in one straight-line initialization.
            registers.clear()
            origins.clear()
            accumulator = None
    if not consumed:
        return nested_functions, expansions
    for item in instructions:
        if item.mnemonic == "CreateClosure" and item.offset not in translator.overrides:
            function = context.constant_object_for_instruction(bytecode, item)
            if isinstance(function, V8SharedFunctionInfo):
                consumed.discard(context.get_function_name(function))
    remaining = [source for source in nested_functions
                 if not ((header := FUNCTION_HEADER.match(source)) and header[1] in consumed)]
    return remaining, expansions


def _render_class(context, boilerplate, arguments, registers, definitions):
    if not isinstance(boilerplate, V8ClassBoilerplate) or not boilerplate.supported:
        return None
    if len(arguments) != boilerplate.arguments_count:
        return None
    indices = boilerplate.argument_indices
    constructor = registers.get(arguments[indices["constructor"]])
    if not isinstance(constructor, V8SharedFunctionInfo):
        return None
    parent = arguments[indices["prototype"]]
    if constructor.func_kind in {"DerivedConstructor", "DefaultDerivedConstructor"}:
        heritage = f" extends {parent}"
    elif constructor.func_kind in {"BaseConstructor", "DefaultBaseConstructor"} and registers.get(parent) == "HOLE":
        heritage = ""
    else:
        return None
    name = context.get_function_name(constructor)
    if name not in definitions:
        return None
    params, body = definitions[name]
    # A class expression supplies strict-mode and non-callable constructor semantics.
    class_name = constructor.name_value
    if not class_name or not re.fullmatch(r"[A-Za-z_$][\w$]*", class_name):
        return None
    lines = [f"class {class_name}{heritage} {{"]
    if constructor.func_kind != "DefaultDerivedConstructor" or any("__v8_initializers" in line for line in body):
        lines.append(f"  constructor({params}) {{")
        if name != class_name:
            lines.append(f"    const {name} = {class_name};")
        lines.extend("  " + line for line in body)
        lines.append("  }")
    functions = {name}
    scopes = context.closure_scope_variables(context.get_object(constructor.trusted_function_data.address))
    for member in boilerplate.members:
        if "key_index" in member:
            key = arguments[member["key_index"]]
        else:
            raw = member["key"]
            value = context.get_object(raw.address) if isinstance(raw, V8Address) else raw
            if not isinstance(value, (V8String, V8Smi)):
                return None
            key = json.dumps(value.value)
        function = registers.get(arguments[member["argument_index"]])
        if not isinstance(function, V8SharedFunctionInfo):
            return None
        function_name = context.get_function_name(function)
        if function_name not in definitions:
            return None
        params, body = definitions[function_name]
        kind = member["kind"]
        if not function.func_kind or function.func_kind.startswith("Static") != member["static"]:
            return None
        function_kind = function.func_kind.removeprefix("Static")
        prefix = "static " if member["static"] else ""
        if kind == "method" and function_kind in METHOD_PREFIX:
            prefix += METHOD_PREFIX[function_kind]
        elif kind == "getter" and function_kind == "GetterFunction":
            prefix += "get "
        elif kind == "setter" and function_kind == "SetterFunction":
            prefix += "set "
        else:
            return None
        # Quoted keys also preserve names such as __proto__ and reserved words.
        lines.extend([f"  {prefix}[{key}]({params}) {{",
                      *("  " + line for line in body), "  }"])
        functions.add(function_name)
        for scope in context.closure_scope_variables(context.get_object(function.trusted_function_data.address)):
            if scope not in scopes:
                scopes.append(scope)
    lines.append("}")
    aliases = [register for register, value in registers.items() if value is constructor]
    expression = "\n".join(lines)
    if scopes:
        expression = f"(({', '.join(scopes)}) => {expression})({', '.join(scopes)})"
    return expression, functions, aliases
