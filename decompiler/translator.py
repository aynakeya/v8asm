from __future__ import annotations

import json
import re
from typing import Dict, List, Optional, Tuple

from .objects import (
    V8Address, V8BigInt, V8HeapNumber, V8ObjectBoilerplateDescription,
    V8SharedFunctionInfo, V8TemplateObjectDescription,
)
from .objects.bytecode import V8BytecodeArray

from .context import ConstantPoolEntry, DecompilerContext
from .instruction import Instruction
from .utils import parse_jump_target

CONST_INDEX_RE = re.compile(r"^\[(\-?\d+)\]$")
RANGE_RE = re.compile(r"^([ra])(\d+)-([ra])(-?\d+)$")
IDENT_RE = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*$")
TYPEOF_LITERAL_FLAGS = {
    0: "number",
    1: "string",
    2: "symbol",
    3: "boolean",
    4: "bigint",
    5: "undefined",
    6: "function",
    7: "object",
    8: "other",
}

CONDITION_MAP: Dict[str, Tuple[str, bool]] = {
    "JumpIfTrue": ("truthy(ACCU)", True),
    "JumpIfFalse": ("truthy(ACCU)", False),
    "JumpIfTrueConstant": ("truthy(ACCU)", True),
    "JumpIfFalseConstant": ("truthy(ACCU)", False),
    "JumpIfToBooleanTrue": ("truthy(ACCU)", True),
    "JumpIfToBooleanFalse": ("truthy(ACCU)", False),
    "JumpIfToBooleanTrueConstant": ("truthy(ACCU)", True),
    "JumpIfToBooleanFalseConstant": ("truthy(ACCU)", False),
    "JumpIfUndefinedOrNull": ("isNullish(ACCU)", True),
    "JumpIfUndefinedOrNullConstant": ("isNullish(ACCU)", True),
    "JumpIfUndefined": ("ACCU === undefined", True),
    "JumpIfUndefinedConstant": ("ACCU === undefined", True),
    "JumpIfNotUndefined": ("ACCU !== undefined", True),
    "JumpIfNotUndefinedConstant": ("ACCU !== undefined", True),
    "JumpIfNull": ("ACCU === null", True),
    "JumpIfNotNull": ("ACCU !== null", True),
    "JumpIfNullConstant": ("ACCU === null", True),
    "JumpIfNotNullConstant": ("ACCU !== null", True),
    "JumpIfJSReceiver": ("isJSReceiver(ACCU)", True),
    "JumpIfJSReceiverConstant": ("isJSReceiver(ACCU)", True),
}


def _parse_bracket_number(token: str) -> Optional[int]:
    m = CONST_INDEX_RE.match(token.strip())
    if not m:
        return None
    return int(m.group(1))


def _parse_number_token(token: str) -> Optional[int]:
    token = token.strip()
    bracket = _parse_bracket_number(token)
    if bracket is not None:
        return bracket
    if token.startswith("#") and token[1:].isdigit():
        return int(token[1:])
    if token.isdigit():
        return int(token)
    return None


class InstructionTranslator:
    def __init__(self, context: DecompilerContext, bytecode: V8BytecodeArray):
        self.context = context
        self.bytecode = bytecode
        self.overrides: Dict[int, str] = {}
        owner = context.get_function_for_bytecode(bytecode)
        self.derived = owner is not None and owner.func_kind in {"DerivedConstructor", "DefaultDerivedConstructor"}
        constructor = self.derived or (owner and owner.func_kind in {"BaseConstructor", "DefaultBaseConstructor"})
        self.closure = context.get_function_name(owner) if constructor else "closure"
        self.constants: Dict[int, ConstantPoolEntry] = {
            entry.index: entry for entry in context.constant_pool_entries(bytecode)
        }

    def translate(self, instr: Instruction) -> str:
        self.instruction_offset = instr.offset
        if instr.offset in self.overrides:
            return self.overrides[instr.offset]
        handler = getattr(self, f"_op_{instr.mnemonic}", None)
        if handler:
            return handler(instr)

        if instr.mnemonic.startswith("Star") and instr.mnemonic[4:].isdigit():
            reg_id = int(instr.mnemonic[4:])
            return f"{self._reg_name(f'r{reg_id}')} = ACCU"

        if instr.mnemonic == "Star" and instr.args:
            return f"{self._reg_name(instr.args[0])} = ACCU"

        if instr.mnemonic.startswith("Ldar") and instr.mnemonic[4:].isdigit():
            reg_id = int(instr.mnemonic[4:])
            return f"ACCU = {self._reg_name(f'r{reg_id}')}"

        operands = ", ".join(instr.args)
        return f"// WARNING: unsupported bytecode {instr.mnemonic} {operands} @{instr.offset}"

    def branch_condition(self, instr: Instruction) -> Optional[Tuple[str, bool]]:
        if instr.mnemonic in {"JumpIfForInDone", "JumpIfForInDoneConstant"}:
            index, iterator = instr.args[1:3]
            return (f"({index} = {iterator}.next()).done", True)
        return CONDITION_MAP.get(instr.mnemonic)

    def branch_expression(self, instr: Instruction, *, taken: bool) -> Optional[str]:
        info = self.branch_condition(instr)
        if info is None:
            return None
        expr, branch_on_true = info
        return expr if taken == branch_on_true else f"!({expr})"

    def _const(self, idx: int) -> str:
        entry = self.constants.get(idx)
        if entry:
            target = self.context.get_object(entry.raw.address) if isinstance(entry.raw, V8Address) else None
            if isinstance(entry.raw, float) or (isinstance(target, (V8HeapNumber, V8BigInt)) and target.value is not None):
                return entry.display
            return self._display_to_expr(entry.display)
        return f"Const[{idx}]"

    def _const_token(self, token: str) -> str:
        idx = _parse_bracket_number(token)
        if idx is None:
            return token
        return self._const(idx)

    def _reg_name(self, token: str) -> str:
        token = token.strip()
        if self.derived and token == "<this>":
            return "__v8_receiver"
        if token == "<closure>":
            return self.closure
        if token.startswith("<") and token.endswith(">"):
            inner = token.strip("<>")
            if not inner:
                return token
            return inner.replace(" ", "_")
        if token.startswith("a") and token[1:].isdigit():
            return self.context.parameter_name(self.bytecode, int(token[1:]))
        if token.startswith("r") and token[1:].isdigit():
            return token
        if token.startswith("CASE_"):
            return token
        return token

    def _identifier_from_literal(self, token: str) -> Optional[str]:
        token = token.strip()
        if len(token) < 2 or token[0] != '"' or token[-1] != '"':
            return None
        try:
            value = json.loads(token)
        except json.JSONDecodeError:
            return None
        if IDENT_RE.match(value):
            return value
        return None

    def _sanitize_identifier(self, token: str) -> Optional[str]:
        cleaned = re.sub(r"[^A-Za-z0-9_$]", "_", token.strip())
        cleaned = re.sub(r"_+", "_", cleaned).strip("_")
        if not cleaned:
            return None
        if cleaned[0].isdigit():
            cleaned = f"fn_{cleaned}"
        if IDENT_RE.match(cleaned):
            return cleaned
        return None

    def _display_to_expr(self, display: str) -> str:
        token = display.strip()
        if not token:
            return "undefined"
        if token[0] in ('"', "'"):
            return token
        if token[0] in "[{":
            return token
        if token in {"true", "false", "null", "undefined", "HOLE", "Symbol.iterator", "Symbol.asyncIterator"}:
            return token
        if re.fullmatch(r"[-+]?\d+", token):
            return token
        if IDENT_RE.match(token):
            return token
        sanitized = self._sanitize_identifier(token)
        if sanitized:
            return sanitized
        return json.dumps(token)

    def _format_property_access(self, obj_token: str, prop_token: str) -> str:
        obj = self._reg_name(obj_token)
        prop = self._const_token(prop_token)
        ident = self._identifier_from_literal(prop)
        if ident:
            return f"{obj}.{ident}"
        return f"{obj}[{prop}]"

    def _format_global_access(self, token: str) -> str:
        name = self._const_token(token)
        ident = self._identifier_from_literal(name)
        if ident:
            return ident
        return f"globalThis[{name}]"

    def _scope_expr(self, instr: Instruction) -> str:
        scope = self.context.scope_for_instruction(self.bytecode, instr)
        if scope is not None and scope.scope_type:
            return json.dumps(scope.scope_type)
        return json.dumps("UNKNOWN_SCOPE")

    def _format_context_slot(self, context: str, slot: str, depth: str) -> str:
        context_expr = self._reg_name(context)
        slot_expr = self._imm(slot, slot)
        depth_expr = self._imm(depth, depth)
        slot_index = _parse_number_token(slot)
        depth_index = _parse_number_token(depth)
        if slot_index is not None:
            name = self.context.context_slot_name(
                self.bytecode,
                slot_index,
                depth_index or 0,
                offset=self.instruction_offset,
                context_register=context,
            )
            if name:
                return name
        return f"context_slot({context_expr}, {slot_expr}, {depth_expr})"

    def _expand_range(self, token: str) -> List[str]:
        token = token.strip()
        if token == "<this>-<this>":
            return [self._reg_name("<this>")]
        match = RANGE_RE.match(token)
        if not match:
            return [self._reg_name(token)]
        prefix, start, prefix2, end = match.groups()
        if prefix != prefix2:
            return [self._reg_name(token)]
        start_idx, end_idx = int(start), int(end)
        if end_idx == start_idx - 1:
            return []
        step = 1 if end_idx >= start_idx else -1
        result = []
        for i in range(start_idx, end_idx + step, step):
            result.append(self._reg_name(f"{prefix}{i}"))
        return result

    def _drop_feedback(self, args: List[str], expected: int) -> List[str]:
        if len(args) >= expected and _parse_bracket_number(args[-1]) is not None:
            return args[:-1]
        return args

    def _format_call(self, callee: str, args: List[str]) -> str:
        arg_text = ", ".join(self._reg_name(arg) for arg in args)
        return f"ACCU = {self._reg_name(callee)}({arg_text})"

    def _format_spread_args(self, args: List[str]) -> List[str]:
        if not args:
            return []
        fixed = [self._reg_name(arg) for arg in args[:-1]]
        return fixed + [f"...{self._reg_name(args[-1])}"]

    def _imm(self, token: str, fallback: str = "?") -> str:
        value = _parse_bracket_number(token)
        if value is None:
            return fallback if token is None else token
        return str(value)

    def _op_LdaConstant(self, instr: Instruction) -> str:
        if not instr.args:
            return "ACCU = Const[?]"
        idx = _parse_bracket_number(instr.args[0])
        if idx is None:
            return f"ACCU = {instr.args[0]}"
        return f"ACCU = {self._const(idx)}"

    def _op_GetTemplateObject(self, instr: Instruction) -> str:
        entry = self.constants.get(_parse_bracket_number(instr.args[0]))
        if entry and isinstance(entry.raw, V8Address):
            obj = self.context.get_object(entry.raw.address)
            if isinstance(obj, V8TemplateObjectDescription) and obj.raw_strings and obj.cooked_strings:
                raw = self.context.format_value(obj.raw_strings)
                cooked = self.context.format_value(obj.cooked_strings)
                site = f"{self.bytecode.address:x}:{instr.offset}"
                return f'ACCU = get_template_object("{site}", {raw}, {cooked})'
        return f"// WARNING: unresolved template object @{instr.offset}"

    def _op_CreateArrayLiteral(self, instr: Instruction) -> str:
        if len(instr.args) < 1:
            return "ACCU = create_array_literal(?)"
        const_repr = self._const_token(instr.args[0])
        depth = instr.args[1] if len(instr.args) > 1 else "[0]"
        flags = instr.args[2] if len(instr.args) > 2 else "#0"
        if const_repr.startswith("["):
            return f"ACCU = {const_repr}"
        return f"ACCU = create_array_literal({const_repr}) /* depth={depth}, flags={flags} */"

    def _op_CreateEmptyArrayLiteral(self, instr: Instruction) -> str:
        return "ACCU = []"

    def _op_CreateArrayFromIterable(self, instr: Instruction) -> str:
        return "ACCU = [...ACCU]"

    def _op_CreateObjectLiteral(self, instr: Instruction) -> str:
        if len(instr.args) < 1:
            return "ACCU = create_object_literal({})"
        const_repr = self._const_token(instr.args[0])
        slot = instr.args[1] if len(instr.args) > 1 else "[0]"
        flags = _parse_number_token(instr.args[2]) if len(instr.args) > 2 else 0
        if const_repr.startswith("{"):
            layout = self.bytecode.literal_flags
            if layout and flags & layout["object_literal_null_prototype"]:
                boilerplate = self.context.constant_object_for_instruction(self.bytecode, instr)
                if not (
                    isinstance(boilerplate, V8ObjectBoilerplateDescription)
                    and boilerplate.flags
                    and boilerplate.flags & layout["object_literal_null_prototype"]
                ):
                    # The canonical empty boilerplate has no prototype flags.
                    contents = const_repr[1:-1].strip()
                    const_repr = "{ __proto__: null" + (f", {contents}" if contents else "") + " }"
            return f"ACCU = {const_repr}"
        return f"ACCU = create_object_literal({const_repr}) /* flags={flags}, slot={slot} */"

    def _op_CreateEmptyObjectLiteral(self, instr: Instruction) -> str:
        return "ACCU = {}"

    def _op_CreateRegExpLiteral(self, instr: Instruction) -> str:
        if len(instr.args) < 1:
            return "ACCU = new RegExp(\"\")"
        pattern = self._const_token(instr.args[0])
        flags_value = _parse_number_token(instr.args[2]) if len(instr.args) > 2 else None
        flags = self._regexp_flags(flags_value)
        return f"ACCU = new RegExp({pattern}, {json.dumps(flags)})"

    def _op_CreateRestParameter(self, instr: Instruction) -> str:
        user_param_count = max(0, (self.bytecode.parameter_count or 1) - 1)
        return f"ACCU = Array.prototype.slice.call(arguments, {user_param_count})"

    def _op_CreateMappedArguments(self, instr: Instruction) -> str:
        return "ACCU = arguments"

    def _op_CreateUnmappedArguments(self, instr: Instruction) -> str:
        return "ACCU = create_unmapped_arguments(...arguments)"

    def _op_CreateBlockContext(self, instr: Instruction) -> str:
        scope = self.context.scope_for_instruction(self.bytecode, instr)
        if scope is None or not self.context.uses_scope_cell(scope.address):
            return f"ACCU = create_block_context({self._scope_expr(instr)})"
        fields = [f"[{json.dumps(self.context.scope_slot_name(scope, slot))}]: " +
                  ("HOLE" if scope.context_slot_initialization.get(slot) else "undefined")
                  for slot in scope.context_slot_names]
        return f"ACCU = ({self.context.scope_variable(scope.address)} = {{ {', '.join(fields)} }})"

    def _op_LdaGlobal(self, instr: Instruction) -> str:
        if not instr.args:
            return "ACCU = globalThis[undefined]"
        return f"ACCU = {self._format_global_access(instr.args[0])}"

    def _op_LdaGlobalInsideTypeof(self, instr: Instruction) -> str:
        return self._op_LdaGlobal(instr)

    def _op_LdaGlobalNoFeedback(self, instr: Instruction) -> str:
        return self._op_LdaGlobal(instr)

    def _op_LdaImmutableCurrentContextSlot(self, instr: Instruction) -> str:
        if not instr.args:
            return "ACCU = context_slot[?]"
        idx = _parse_bracket_number(instr.args[0])
        if idx is None:
            return "ACCU = context_slot[?]"
        name = self.context.context_slot_name(self.bytecode, idx, offset=instr.offset)
        return f"ACCU = {name or f'context_slot[{idx}]'}"

    def _op_LdaCurrentContextSlot(self, instr: Instruction) -> str:
        return self._op_LdaImmutableCurrentContextSlot(instr)

    def _op_LdaImmutableContextSlot(self, instr: Instruction) -> str:
        if len(instr.args) >= 3:
            return f"ACCU = {self._format_context_slot(*instr.args[:3])}"
        return self._op_LdaImmutableCurrentContextSlot(instr)

    def _op_LdaContextSlot(self, instr: Instruction) -> str:
        return self._op_LdaImmutableContextSlot(instr)

    def _op_LdaCurrentScriptContextSlot(self, instr: Instruction) -> str:
        if not instr.args:
            return "ACCU = script_context[?]"
        idx = _parse_bracket_number(instr.args[0])
        if idx is None:
            return "ACCU = script_context[?]"
        name = self.context.context_slot_name(self.bytecode, idx, offset=instr.offset)
        return f"ACCU = {name or f'script_context[{idx}]'}"

    def _op_LdaZero(self, instr: Instruction) -> str:
        return "ACCU = 0"

    def _op_LdaUndefined(self, instr: Instruction) -> str:
        return "ACCU = undefined"

    def _op_LdaTrue(self, instr: Instruction) -> str:
        return "ACCU = true"

    def _op_LdaFalse(self, instr: Instruction) -> str:
        return "ACCU = false"

    def _op_LdaNull(self, instr: Instruction) -> str:
        return "ACCU = null"

    def _op_LdaTheHole(self, instr: Instruction) -> str:
        return "ACCU = HOLE"

    def _op_LdaSmi(self, instr: Instruction) -> str:
        if not instr.args:
            return "ACCU = 0"
        val = _parse_bracket_number(instr.args[0])
        return f"ACCU = {val if val is not None else instr.args[0]}"

    def _op_Ldar(self, instr: Instruction) -> str:
        if not instr.args:
            return "ACCU = ACCU"
        return f"ACCU = {self._reg_name(instr.args[0])}"

    def _op_StaCurrentScriptContextSlot(self, instr: Instruction) -> str:
        if not instr.args:
            return "script_context[?] = ACCU"
        idx = _parse_bracket_number(instr.args[0])
        if idx is None:
            return "script_context[?] = ACCU"
        name = self.context.context_slot_name(self.bytecode, idx, offset=instr.offset)
        return f"{name or f'script_context[{idx}]'} = ACCU"

    def _op_StaCurrentContextSlot(self, instr: Instruction) -> str:
        if not instr.args:
            return "context_slot[?] = ACCU"
        idx = _parse_bracket_number(instr.args[0])
        if idx is None:
            return "context_slot[?] = ACCU"
        name = self.context.context_slot_name(self.bytecode, idx, offset=instr.offset)
        return f"{name or f'context_slot[{idx}]'} = ACCU"

    def _op_StaContextSlot(self, instr: Instruction) -> str:
        if len(instr.args) >= 3:
            slot = self._format_context_slot(*instr.args[:3])
            return f"{slot} = ACCU"
        return self._op_StaCurrentScriptContextSlot(instr)

    def _op_StaGlobal(self, instr: Instruction) -> str:
        if not instr.args:
            return "globalThis[?] = ACCU"
        target = self._format_global_access(instr.args[0])
        return f"{target} = ACCU"

    def _class_fields_symbol(self, token: str) -> bool:
        entry = self.constants.get(_parse_bracket_number(token))
        return bool(entry and isinstance(entry.raw, V8Address) and entry.raw.desc == "<class_fields_symbol>")

    def _op_GetNamedProperty(self, instr: Instruction) -> str:
        args = self._drop_feedback(instr.args, 2)
        if len(args) < 2:
            return "ACCU = <named-property>"
        if self._class_fields_symbol(args[1]):
            return f"ACCU = __v8_initializers.get({self._reg_name(args[0])})"
        return f"ACCU = {self._format_property_access(args[0], args[1])}"

    def _op_GetNamedPropertyFromSuper(self, instr: Instruction) -> str:
        receiver = self._reg_name(instr.args[0])
        key = self._const_token(instr.args[1])
        return f"ACCU = Reflect.get(Object.getPrototypeOf(ACCU), {key}, {receiver})"

    def _op_GetKeyedProperty(self, instr: Instruction) -> str:
        args = self._drop_feedback(instr.args, 2)
        if not args:
            return "ACCU = <keyed-property>"
        receiver = self._reg_name(args[0])
        if self.context.context_flow.private_key(self.bytecode, instr.offset, "ACCU"):
            return f"ACCU = ACCU.get({receiver})"
        return f"ACCU = {receiver}[ACCU]"

    def _op_SetNamedProperty(self, instr: Instruction) -> str:
        args = self._drop_feedback(instr.args, 3)
        if len(args) < 2:
            return "<named-property> = ACCU"
        if self._class_fields_symbol(args[1]):
            return f"__v8_initializers.set({self._reg_name(args[0])}, ACCU)"
        return f"{self._format_property_access(args[0], args[1])} = ACCU"

    def _op_SetKeyedProperty(self, instr: Instruction) -> str:
        args = self._drop_feedback(instr.args, 3)
        if len(args) < 2:
            return "<keyed-property> = ACCU"
        receiver = self._reg_name(args[0])
        key = self._reg_name(args[1])
        if self.context.context_flow.private_key(self.bytecode, instr.offset, args[1]):
            return f"{key}.set({receiver}, ACCU)"
        return f"{receiver}[{key}] = ACCU"

    def _op_DefineNamedOwnProperty(self, instr: Instruction) -> str:
        args = self._drop_feedback(instr.args, 3)
        if len(args) < 2:
            return "<own-property> = ACCU"
        receiver = self._reg_name(args[0])
        key = self._const_token(args[1])
        return f"define_literal_property({receiver}, {key}, ACCU, false, true)"

    def _op_DefineKeyedOwnProperty(self, instr: Instruction) -> str:
        args = self._drop_feedback(instr.args, 4)
        if len(args) < 2:
            return "<own-keyed-property> = ACCU"
        receiver = self._reg_name(args[0])
        key = self._reg_name(args[1])
        if self.context.context_flow.private_key(self.bytecode, instr.offset, args[1]):
            return f"{key}.initialize({receiver}, ACCU)"
        return f"define_literal_property({receiver}, {key}, ACCU, false, true)"

    def _op_DefineKeyedOwnPropertyInLiteral(self, instr: Instruction) -> str:
        receiver = self._reg_name(instr.args[0])
        key = self._reg_name(instr.args[1])
        flags = _parse_number_token(instr.args[2])
        layout = self.bytecode.literal_flags
        if flags and not layout:
            return f"DefineKeyedOwnPropertyInLiteral({receiver}, {key}, ACCU, {flags}) /* unresolved flag layout */"
        set_name = bool(flags & layout["define_keyed_set_function_name"]) if flags else False
        enumerable = not (flags & layout["define_keyed_dont_enum"]) if flags else True
        return (
            f"define_literal_property({receiver}, {key}, ACCU, "
            f"{json.dumps(set_name)}, {json.dumps(enumerable)})"
        )

    def _op_StaInArrayLiteral(self, instr: Instruction) -> str:
        args = self._drop_feedback(instr.args, 3)
        if len(args) < 2:
            return "<array-literal>[?] = ACCU"
        receiver = self._reg_name(args[0])
        index = self._reg_name(args[1])
        return f"{receiver}[{index}] = ACCU"

    def _op_GetIterator(self, instr: Instruction) -> str:
        if not instr.args:
            return "ACCU = GetIterator(?)"
        source = self._reg_name(instr.args[0])
        return f"ACCU = GetIterator({source})"

    def _op_CallRuntime(self, instr: Instruction) -> str:
        if not instr.args:
            return "ACCU = CallRuntime(?)"
        runtime_name = instr.args[0].strip("[]")
        if runtime_name in {
            "_CopyDataProperties", "_CopyDataPropertiesWithExcludedPropertiesOnStack"
        }:
            runtime_name = runtime_name[1:]
        arg_regs: List[str] = []
        if len(instr.args) > 1:
            arg_regs = self._expand_range(instr.args[1])
        arg_text = ", ".join(arg_regs)
        return f"ACCU = {runtime_name}({arg_text})"

    def _op_InvokeIntrinsic(self, instr: Instruction) -> str:
        return self._op_CallRuntime(instr)

    def _op_CallJSRuntime(self, instr: Instruction) -> str:
        target = instr.args[0].strip("[]")
        if target not in {"Reflect.apply", "Reflect.construct"}:
            return f"// WARNING: unrecognized native context call {target} @{instr.offset}"
        arguments = self._expand_range(instr.args[1])
        return f"ACCU = {target}({', '.join(arguments)})"

    def _op_CallUndefinedReceiver0(self, instr: Instruction) -> str:
        args = self._drop_feedback(instr.args, 2)
        callee = self._reg_name(args[0]) if args else "func"
        return f"ACCU = {callee}()"

    def _op_CallUndefinedReceiver1(self, instr: Instruction) -> str:
        args = self._drop_feedback(instr.args, 3)
        if len(args) < 2:
            return "ACCU = call(undefined, ?)"
        callee = self._reg_name(args[0])
        arg = self._reg_name(args[1])
        return f"ACCU = {callee}({arg})"

    def _op_CallUndefinedReceiver2(self, instr: Instruction) -> str:
        args = self._drop_feedback(instr.args, 4)
        if len(args) < 3:
            return "ACCU = call(undefined, ?, ?)"
        callee = self._reg_name(args[0])
        arg1 = self._reg_name(args[1])
        arg2 = self._reg_name(args[2])
        return f"ACCU = {callee}({arg1}, {arg2})"

    def _op_CallUndefinedReceiver(self, instr: Instruction) -> str:
        args = self._drop_feedback(instr.args, 3)
        if not args:
            return "ACCU = call(undefined)"
        callee = self._reg_name(args[0])
        call_args = self._expand_range(args[1]) if len(args) > 1 else []
        return self._format_call(callee, call_args)

    def _op_CallWithSpread(self, instr: Instruction) -> str:
        args = self._drop_feedback(instr.args, 3)
        if not args:
            return "ACCU = callWithSpread(?)"
        callee = self._reg_name(args[0])
        call_args = self._expand_range(args[1]) if len(args) > 1 else []
        receiver = call_args[0] if call_args else "undefined"
        spread_args = self._format_spread_args(call_args[1:])
        arg_text = ", ".join(spread_args)
        if receiver == "undefined":
            return f"ACCU = {callee}({arg_text})"
        method_args = ", ".join([receiver] + spread_args)
        return f"ACCU = __v8_call({callee}, {method_args})"

    def _op_CallProperty0(self, instr: Instruction) -> str:
        args = self._drop_feedback(instr.args, 3)
        if len(args) < 2:
            return "ACCU = callProperty(?, receiver=?)"
        callee = self._reg_name(args[0])
        receiver = self._reg_name(args[1])
        return f"ACCU = __v8_call({callee}, {receiver})"

    def _op_CallProperty2(self, instr: Instruction) -> str:
        args = self._drop_feedback(instr.args, 5)
        if len(args) < 4:
            return "ACCU = callProperty(?, receiver=?, ...)"
        callee = self._reg_name(args[0])
        receiver = self._reg_name(args[1])
        arg1 = self._reg_name(args[2])
        arg2 = self._reg_name(args[3])
        return f"ACCU = __v8_call({callee}, {receiver}, {arg1}, {arg2})"

    def _op_CallProperty1(self, instr: Instruction) -> str:
        args = self._drop_feedback(instr.args, 4)
        if len(args) < 3:
            return "ACCU = callProperty(?, receiver=?, ?)"
        callee = self._reg_name(args[0])
        receiver = self._reg_name(args[1])
        arg1 = self._reg_name(args[2])
        return f"ACCU = __v8_call({callee}, {receiver}, {arg1})"

    def _op_CallProperty(self, instr: Instruction) -> str:
        args = self._drop_feedback(instr.args, 3)
        if len(args) < 2:
            return "ACCU = callProperty(?, receiver=?)"
        callee = self._reg_name(args[0])
        call_args = self._expand_range(args[1])
        receiver = call_args[0] if call_args else "undefined"
        arg_text = ", ".join([receiver] + call_args[1:])
        return f"ACCU = __v8_call({callee}, {arg_text})"

    _op_CallAnyReceiver = _op_CallProperty

    def _op_GetSuperConstructor(self, instr: Instruction) -> str:
        constructor = self._reg_name(instr.args[0])
        source = self._reg_name(instr.args[1]) if len(instr.args) > 1 else "ACCU"
        return f"{constructor} = Object.getPrototypeOf({source})"

    def _op_SuperConstruct(self, instr: Instruction) -> str:
        constructor, kind, *operands = instr.args
        if kind == "ConstructForwardAllArgs":
            args = "arguments"
        elif kind == "CallJSRuntime":
            args = operands[0]
        else:
            values = self._expand_range(operands[0])
            if kind == "ConstructWithSpread":
                values = self._format_spread_args(values)
            args = f"[{', '.join(values)}]"
        return f"ACCU = Reflect.construct({constructor}, {args}, new.target)"

    def _op_ThrowSuperAlreadyCalledIfNotHole(self, instr: Instruction) -> str:
        return 'if (ACCU !== HOLE) throw new ReferenceError("Super constructor may only be called once")'

    def _op_ThrowSuperNotCalledIfHole(self, instr: Instruction) -> str:
        return 'if (ACCU === HOLE) throw new ReferenceError("Must call super constructor before accessing this")'

    def _op_CloneObject(self, instr: Instruction) -> str:
        source = self._reg_name(instr.args[0])
        flags = _parse_number_token(instr.args[1])
        if not self.bytecode.literal_flags:
            return f"ACCU = clone_object({source}, {flags}) /* unresolved flag layout */"
        null_prototype = self.bytecode.literal_flags["object_literal_null_prototype"]
        prototype = "__proto__: null, " if flags & null_prototype else ""
        return f"ACCU = {{ {prototype}...{source} }}"

    def _op_Construct(self, instr: Instruction) -> str:
        args = self._drop_feedback(instr.args, 3)
        if not args:
            return "ACCU = new <constructor>()"
        callee = self._reg_name(args[0])
        call_args = self._expand_range(args[1]) if len(args) > 1 else []
        arg_text = ", ".join(call_args)
        return f"ACCU = new {callee}({arg_text})"

    def _op_ConstructWithSpread(self, instr: Instruction) -> str:
        args = self._drop_feedback(instr.args, 3)
        if not args:
            return "ACCU = new <constructor>(...?)"
        callee = self._reg_name(args[0])
        call_args = self._expand_range(args[1]) if len(args) > 1 else []
        arg_text = ", ".join(self._format_spread_args(call_args))
        return f"ACCU = new {callee}({arg_text})"

    def _op_Add(self, instr: Instruction) -> str:
        args = self._drop_feedback(instr.args, 1)
        if not args:
            return "ACCU = ACCU + ?"
        left = self._reg_name(args[0])
        return f"ACCU = ({left} + ACCU)"

    def _op_AddSmi(self, instr: Instruction) -> str:
        value = _parse_bracket_number(instr.args[0]) if instr.args else None
        return f"ACCU = (ACCU + {value})"

    def _op_Inc(self, instr: Instruction) -> str:
        return "ACCU = ++ACCU"

    def _op_Dec(self, instr: Instruction) -> str:
        return "ACCU = --ACCU"

    def _op_Sub(self, instr: Instruction) -> str:
        args = self._drop_feedback(instr.args, 1)
        if not args:
            return "ACCU = (? - ACCU)"
        left = self._reg_name(args[0])
        return f"ACCU = ({left} - ACCU)"

    def _op_SubSmi(self, instr: Instruction) -> str:
        value = _parse_bracket_number(instr.args[0]) if instr.args else None
        return f"ACCU = (ACCU - {value})"

    def _op_Mul(self, instr: Instruction) -> str:
        args = self._drop_feedback(instr.args, 1)
        if not args:
            return "ACCU = (? * ACCU)"
        left = self._reg_name(args[0])
        return f"ACCU = ({left} * ACCU)"

    def _op_MulSmi(self, instr: Instruction) -> str:
        value = _parse_bracket_number(instr.args[0]) if instr.args else None
        return f"ACCU = (ACCU * {value})"

    def _op_BitwiseOr(self, instr: Instruction) -> str:
        args = self._drop_feedback(instr.args, 1)
        if not args:
            return "ACCU = (? | ACCU)"
        left = self._reg_name(args[0])
        return f"ACCU = ({left} | ACCU)"

    def _op_BitwiseOrSmi(self, instr: Instruction) -> str:
        value = _parse_number_token(instr.args[0]) if instr.args else None
        return f"ACCU = (ACCU | {value})"

    def _op_BitwiseAnd(self, instr: Instruction) -> str:
        args = self._drop_feedback(instr.args, 1)
        if not args:
            return "ACCU = (? & ACCU)"
        left = self._reg_name(args[0])
        return f"ACCU = ({left} & ACCU)"

    def _op_BitwiseAndSmi(self, instr: Instruction) -> str:
        value = _parse_number_token(instr.args[0]) if instr.args else None
        return f"ACCU = (ACCU & {value})"

    def _op_BitwiseNot(self, instr: Instruction) -> str:
        return "ACCU = ~ACCU"

    def _op_Negate(self, instr: Instruction) -> str:
        return "ACCU = -ACCU"

    def _op_ShiftLeft(self, instr: Instruction) -> str:
        args = self._drop_feedback(instr.args, 1)
        if not args:
            return "ACCU = (? << ACCU)"
        left = self._reg_name(args[0])
        return f"ACCU = ({left} << ACCU)"

    def _op_ShiftLeftSmi(self, instr: Instruction) -> str:
        value = _parse_number_token(instr.args[0]) if instr.args else None
        return f"ACCU = (ACCU << {value})"

    def _op_ShiftRight(self, instr: Instruction) -> str:
        args = self._drop_feedback(instr.args, 1)
        if not args:
            return "ACCU = (? >> ACCU)"
        left = self._reg_name(args[0])
        return f"ACCU = ({left} >> ACCU)"

    def _op_Div(self, instr: Instruction) -> str:
        args = self._drop_feedback(instr.args, 1)
        if not args:
            return "ACCU = (? / ACCU)"
        left = self._reg_name(args[0])
        return f"ACCU = ({left} / ACCU)"

    def _op_DivSmi(self, instr: Instruction) -> str:
        value = _parse_number_token(instr.args[0]) if instr.args else None
        return f"ACCU = (ACCU / {value})"

    def _op_Mod(self, instr: Instruction) -> str:
        args = self._drop_feedback(instr.args, 1)
        if not args:
            return "ACCU = (? % ACCU)"
        left = self._reg_name(args[0])
        return f"ACCU = ({left} % ACCU)"

    def _op_ModSmi(self, instr: Instruction) -> str:
        value = _parse_number_token(instr.args[0]) if instr.args else None
        return f"ACCU = (ACCU % {value})"

    def _op_Mov(self, instr: Instruction) -> str:
        if len(instr.args) < 2:
            return "ACCU = ACCU"
        src = self._reg_name(instr.args[0])
        dest = self._reg_name(instr.args[1])
        return f"{dest} = {src}"

    def _op_Return(self, instr: Instruction) -> str:
        return "return ACCU"

    def _op_Nop(self, instr: Instruction) -> str:
        return ""

    def _op_Await(self, instr: Instruction) -> str:
        return f"ACCU = await {self._reg_name(instr.args[0])}"

    def _op_Yield(self, instr: Instruction) -> str:
        return f"ACCU = (yield {self._reg_name(instr.args[0])})"

    def _op_YieldStar(self, instr: Instruction) -> str:
        return f"ACCU = (yield* {self._reg_name(instr.args[0])})"

    def _op_Jump(self, instr: Instruction) -> str:
        target = self._find_target(instr)
        if target is None:
            return "// jump ?"
        return f"goto offset_{target}"

    def _op_JumpLoop(self, instr: Instruction) -> str:
        target = self._find_target(instr)
        if target is None:
            return "// jump_loop ?"
        return f"loop goto offset_{target}"

    def _op_JumpIfToBooleanTrue(self, instr: Instruction) -> str:
        target = self._find_target(instr)
        if target is None:
            return "if (ACCU) goto ?"
        return f"if (truthy(ACCU)) goto offset_{target}"

    def _op_JumpIfToBooleanFalse(self, instr: Instruction) -> str:
        target = self._find_target(instr)
        if target is None:
            return "if (!ACCU) goto ?"
        return f"if (!truthy(ACCU)) goto offset_{target}"

    def _op_JumpIfTrue(self, instr: Instruction) -> str:
        target = self._find_target(instr)
        if target is None:
            return "if (ACCU) goto ?"
        return f"if (ACCU) goto offset_{target}"

    def _op_JumpIfFalse(self, instr: Instruction) -> str:
        target = self._find_target(instr)
        if target is None:
            return "if (!ACCU) goto ?"
        return f"if (!ACCU) goto offset_{target}"

    def _op_JumpIfUndefinedOrNull(self, instr: Instruction) -> str:
        target = self._find_target(instr)
        if target is None:
            return "if (ACCU == nullish) goto ?"
        return f"if (ACCU == null || ACCU == undefined) goto offset_{target}"

    def _op_JumpIfUndefined(self, instr: Instruction) -> str:
        target = self._find_target(instr)
        if target is None:
            return "if (ACCU === undefined) goto ?"
        return f"if (ACCU === undefined) goto offset_{target}"

    def _op_JumpIfNotUndefined(self, instr: Instruction) -> str:
        target = self._find_target(instr)
        if target is None:
            return "if (ACCU !== undefined) goto ?"
        return f"if (ACCU !== undefined) goto offset_{target}"

    def _op_JumpIfJSReceiver(self, instr: Instruction) -> str:
        target = self._find_target(instr)
        if target is None:
            return "if (isJSReceiver(ACCU)) goto ?"
        return f"if (isJSReceiver(ACCU)) goto offset_{target}"

    def _op_JumpIfToBooleanTrueConstant(self, instr: Instruction) -> str:
        return self._op_JumpIfToBooleanTrue(instr)

    def _op_JumpIfToBooleanFalseConstant(self, instr: Instruction) -> str:
        return self._op_JumpIfToBooleanFalse(instr)

    def _op_JumpIfJSReceiverConstant(self, instr: Instruction) -> str:
        return self._op_JumpIfJSReceiver(instr)

    def _op_JumpIfUndefinedOrNullConstant(self, instr: Instruction) -> str:
        return self._op_JumpIfUndefinedOrNull(instr)

    def _op_JumpIfUndefinedConstant(self, instr: Instruction) -> str:
        return self._op_JumpIfUndefined(instr)

    def _op_JumpIfNotUndefinedConstant(self, instr: Instruction) -> str:
        return self._op_JumpIfNotUndefined(instr)

    def _op_JumpIfTrueConstant(self, instr: Instruction) -> str:
        return self._op_JumpIfTrue(instr)

    def _op_JumpIfFalseConstant(self, instr: Instruction) -> str:
        return self._op_JumpIfFalse(instr)

    def _op_JumpIfNull(self, instr: Instruction) -> str:
        target = self._find_target(instr)
        if target is None:
            return "if (ACCU === null) goto ?"
        return f"if (ACCU === null) goto offset_{target}"

    def _op_JumpIfNotNull(self, instr: Instruction) -> str:
        target = self._find_target(instr)
        if target is None:
            return "if (ACCU !== null) goto ?"
        return f"if (ACCU !== null) goto offset_{target}"

    def _op_JumpIfNullConstant(self, instr: Instruction) -> str:
        return self._op_JumpIfNull(instr)

    def _op_JumpIfNotNullConstant(self, instr: Instruction) -> str:
        return self._op_JumpIfNotNull(instr)

    def _op_SwitchOnGeneratorState(self, instr: Instruction) -> str:
        generator = self._reg_name(instr.args[0]) if instr.args else "generator"
        return f"// SwitchOnGeneratorState {generator}"

    def _op_SuspendGenerator(self, instr: Instruction) -> str:
        generator = self._reg_name(instr.args[0]) if instr.args else "generator"
        state = self._imm(instr.args[-1], "?") if instr.args else "?"
        return f"// SuspendGenerator {generator}, state={state}"

    def _op_ResumeGenerator(self, instr: Instruction) -> str:
        generator = self._reg_name(instr.args[0]) if instr.args else "generator"
        return f"ACCU = ResumeGenerator({generator})"

    def _op_SwitchOnSmiNoFeedback(self, instr: Instruction) -> str:
        args = ", ".join(instr.args)
        suffix = f" {args}" if args else ""
        return f"// SwitchOnSmiNoFeedback ACCU{suffix}"

    def _op_LdaGlobalInsideTypeofIC(self, instr: Instruction) -> str:
        return self._op_LdaGlobal(instr)

    def _find_target(self, instr: Instruction) -> Optional[int]:
        return parse_jump_target(instr)

    def _op_CreateClosure(self, instr: Instruction) -> str:
        if not instr.args:
            return "ACCU = create_closure(<anonymous>)"
        index = _parse_bracket_number(instr.args[0])
        entry = self.constants.get(index) if index is not None else None
        if entry and isinstance(entry.raw, V8Address):
            target = self.context.get_object(entry.raw.address)
            if isinstance(target, V8SharedFunctionInfo):
                child = self.context.get_object(target.trusted_function_data.address) if target.trusted_function_data else None
                scopes = self.context.closure_scope_variables(child) if child else []
                if scopes:
                    return f"ACCU = make_{self.context.get_function_name(target)}({', '.join(scopes)})"
                return f"ACCU = {self.context.get_function_name(target)}"
        callee = self._const_token(instr.args[0])
        return f"ACCU = create_closure({callee})"

    def _op_PushContext(self, instr: Instruction) -> str:
        dest = self._reg_name(instr.args[0]) if instr.args else "context"
        return f"{dest} = pushContext(ACCU)"

    def _op_PopContext(self, instr: Instruction) -> str:
        source = self._reg_name(instr.args[0]) if instr.args else "context"
        return f"context = {source}"

    def _op_CreateFunctionContext(self, instr: Instruction) -> str:
        slots = self._imm(instr.args[1], "?") if len(instr.args) > 1 else "?"
        return f"ACCU = create_function_context({self._scope_expr(instr)}, {slots})"

    def _op_CreateCatchContext(self, instr: Instruction) -> str:
        if not instr.args:
            return 'ACCU = create_catch_context(ACCU, "UNKNOWN_SCOPE")'
        exc = self._reg_name(instr.args[0])
        scope = self.context.scope_for_instruction(self.bytecode, instr)
        if scope is not None and self.context.uses_scope_cell(scope.address):
            fields = [f"[{json.dumps(self.context.scope_slot_name(scope, slot))}]: {exc}"
                      for slot in scope.context_slot_names]
            return f"ACCU = ({self.context.scope_variable(scope.address)} = {{ {', '.join(fields)} }})"
        return f"ACCU = create_catch_context({exc}, {self._scope_expr(instr)})"

    def _op_TestReferenceEqual(self, instr: Instruction) -> str:
        if not instr.args:
            return "ACCU = (ACCU === ?)"
        ref = self._reg_name(instr.args[0])
        return f"ACCU = ({ref} === ACCU)"

    def _op_TestEqualStrict(self, instr: Instruction) -> str:
        if not instr.args:
            return "ACCU = (ACCU === ?)"
        ref = self._reg_name(instr.args[0])
        return f"ACCU = ({ref} === ACCU)"

    def _op_TestEqual(self, instr: Instruction) -> str:
        if not instr.args:
            return "ACCU = (ACCU == ?)"
        ref = self._reg_name(instr.args[0])
        return f"ACCU = ({ref} == ACCU)"

    def _op_TestGreaterThan(self, instr: Instruction) -> str:
        if not instr.args:
            return "ACCU = (ACCU > ?)"
        ref = self._reg_name(instr.args[0])
        return f"ACCU = ({ref} > ACCU)"

    def _op_TestGreaterThanOrEqual(self, instr: Instruction) -> str:
        if not instr.args:
            return "ACCU = (ACCU >= ?)"
        ref = self._reg_name(instr.args[0])
        return f"ACCU = ({ref} >= ACCU)"

    def _op_TestLessThan(self, instr: Instruction) -> str:
        if not instr.args:
            return "ACCU = (ACCU < ?)"
        ref = self._reg_name(instr.args[0])
        return f"ACCU = ({ref} < ACCU)"

    def _op_TestLessThanOrEqual(self, instr: Instruction) -> str:
        if not instr.args:
            return "ACCU = (ACCU <= ?)"
        ref = self._reg_name(instr.args[0])
        return f"ACCU = ({ref} <= ACCU)"

    def _op_TestUndetectable(self, instr: Instruction) -> str:
        # V8 emits this for loose comparisons with either null or undefined.
        return "ACCU = (ACCU == null)"

    def _op_TestNull(self, instr: Instruction) -> str:
        return "ACCU = (ACCU === null)"

    def _op_TestTypeOf(self, instr: Instruction) -> str:
        literal_id = _parse_number_token(instr.args[0]) if instr.args else None
        literal = TYPEOF_LITERAL_FLAGS.get(literal_id, f"type_{literal_id}")
        return f"ACCU = (typeof ACCU === {json.dumps(literal)})"

    def _op_TestUndefined(self, instr: Instruction) -> str:
        return "ACCU = (ACCU === undefined)"

    def _op_TestInstanceOf(self, instr: Instruction) -> str:
        if not instr.args:
            return "ACCU = (? instanceof ACCU)"
        value = self._reg_name(instr.args[0])
        return f"ACCU = ({value} instanceof ACCU)"

    def _op_TestIn(self, instr: Instruction) -> str:
        key = self._reg_name(instr.args[0])
        if self.context.context_flow.private_key(self.bytecode, instr.offset, instr.args[0]):
            return f"ACCU = {key}.has(ACCU)"
        return f"ACCU = ({key} in ACCU)"

    def _op_ToName(self, instr: Instruction) -> str:
        target = self._reg_name(instr.args[0]) if instr.args else "ACCU"
        return f"{target} = ToName(ACCU)"

    def _op_SetPendingMessage(self, instr: Instruction) -> str:
        return "// SetPendingMessage"

    def _op_ReThrow(self, instr: Instruction) -> str:
        return "throw ACCU"

    def _op_Throw(self, instr: Instruction) -> str:
        return "throw ACCU"

    def _op_ThrowReferenceErrorIfHole(self, instr: Instruction) -> str:
        if not instr.args:
            return "// ThrowReferenceErrorIfHole"
        idx = _parse_bracket_number(instr.args[0])
        target = self._const(idx) if idx is not None else instr.args[0]
        return f"ACCU = checked_lexical(ACCU, {target})"

    def _op_TypeOf(self, instr: Instruction) -> str:
        return "ACCU = typeof ACCU"

    def _op_TypeOfGlobal(self, instr: Instruction) -> str:
        return f"ACCU = typeof {self._format_global_access(instr.args[0])}"

    def _op_TestTypeOfGlobal(self, instr: Instruction) -> str:
        literal_id = _parse_number_token(instr.args[1])
        literal = TYPEOF_LITERAL_FLAGS.get(literal_id, f"type_{literal_id}")
        reference = self._format_global_access(instr.args[0])
        return f"ACCU = (typeof {reference} === {json.dumps(literal)})"

    def _op_ToBoolean(self, instr: Instruction) -> str:
        return "ACCU = truthy(ACCU)"

    def _op_ToBooleanLogicalNot(self, instr: Instruction) -> str:
        return "ACCU = !truthy(ACCU)"

    def _op_LogicalNot(self, instr: Instruction) -> str:
        return "ACCU = !truthy(ACCU)"

    def _op_ToNumeric(self, instr: Instruction) -> str:
        return "ACCU = to_numeric(ACCU)"

    def _op_ToNumber(self, instr: Instruction) -> str:
        return "ACCU = +ACCU"

    def _op_ToObject(self, instr: Instruction) -> str:
        target = self._reg_name(instr.args[0])
        return f"{target} = to_object(ACCU)"

    def _op_ToString(self, instr: Instruction) -> str:
        return "ACCU = to_string(ACCU)"

    def _op_DeletePropertySloppy(self, instr: Instruction) -> str:
        receiver = self._reg_name(instr.args[0])
        return f"ACCU = delete {receiver}[ACCU]"

    def _op_DeletePropertyStrict(self, instr: Instruction) -> str:
        receiver = self._reg_name(instr.args[0])
        return f"ACCU = delete_property_strict({receiver}, ACCU)"

    def _op_ForInEnumerate(self, instr: Instruction) -> str:
        source = self._reg_name(instr.args[0]) if instr.args else "ACCU"
        return f"ACCU = ForInEnumerate({source})"

    def _op_ForInPrepare(self, instr: Instruction) -> str:
        # In dispatch output the cache-length and index registers hold the
        # native iterator and its current result, respectively.
        _, _, iterator = self._expand_range(instr.args[0])
        return f"{iterator} = ACCU"

    def _op_ForInContinue(self, instr: Instruction) -> str:
        index, iterator = instr.args
        return f"ACCU = !({index} = {iterator}.next()).done"

    def _op_ForInNext(self, instr: Instruction) -> str:
        return f"ACCU = {instr.args[1]}.value"

    def _op_GetEnumeratedKeyedProperty(self, instr: Instruction) -> str:
        return self._op_GetKeyedProperty(instr)

    def _op_ForInStep(self, instr: Instruction) -> str:
        return f"// ForInStep {instr.args[0]} advances at the loop test"

    def _op_JumpIfForInDone(self, instr: Instruction) -> str:
        condition = self.branch_expression(instr, taken=True)
        target = self._find_target(instr)
        if target is None:
            return f"if ({condition}) goto ?"
        return f"if ({condition}) goto offset_{target}"

    def _op_JumpIfForInDoneConstant(self, instr: Instruction) -> str:
        return self._op_JumpIfForInDone(instr)

    def _regexp_flags(self, value: Optional[int]) -> str:
        if value is None:
            return ""
        flags = []
        for bit, flag in (
            (1, "g"),
            (2, "i"),
            (4, "m"),
            (8, "s"),
            (16, "u"),
            (32, "y"),
            (64, "d"),
            (128, "v"),
        ):
            if value & bit:
                flags.append(flag)
        return "".join(flags)
