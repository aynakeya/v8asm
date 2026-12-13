"""Recognize Ignition's synchronous for-of protocol before removing handlers."""

from __future__ import annotations

from ..cfg import build_basic_blocks, is_loop_jump
from ..instruction import Instruction
from ..statements import LoopStatement
from ..structurer import Structurer, render_structured
from ..translator import InstructionTranslator
from ..try_catch import _load_source, _match_finally_handler, _smi_value, _star_target
from ..utils import parse_jump_target


def _jump(item: Instruction, kind: str, target: int) -> bool:
    return item.mnemonic.removesuffix("Constant") == kind and parse_jump_target(item) == target


def _iterator_close(translator, instructions, offsets, iterator, done) -> int | None:
    # Only normal completion and rethrow have this tail. Returns and labeled
    # exits use extra completion tokens and stay in the dispatch renderer.
    loop, close = translator.bytecode.handler_entries
    end, handler = offsets[loop.end], offsets[loop.handler]
    close_start, close_end, close_handler = offsets[close.start], offsets[close.end], offsets[close.handler]
    finalizer = _match_finally_handler(instructions, handler)
    if not finalizer or handler - end != 4:
        return None
    result, token, pending, start = finalizer
    normal, save_result, save_token, jump = instructions[end:handler]
    if (_smi_value(normal) != -1 or _star_target(save_result) != result
            or _star_target(save_token) != token or close_start != start + 3
            or close_end != close_start + 7 or close_handler != close_end + 1):
        return None
    # Older versions save the pending message on both paths.
    shared = _jump(jump, "Jump", instructions[handler + 3].offset)
    if not shared and not _jump(jump, "Jump", instructions[start].offset):
        return None
    resume = close_handler + 6
    suffix = resume + 7
    if suffix >= len(instructions):
        return None
    target = instructions[resume].offset
    flag, skip, save_context = instructions[start:close_start]
    method, missing, save_method, call, valid, save_bad, throw = instructions[close_start:close_end]
    if (_load_source(flag) != done or not _jump(skip, "JumpIfToBooleanTrue", target)
            or save_context.mnemonic != "Mov" or save_context.args != ["<context>", f"r{close.data}"]
            or translator.translate(method) != f"ACCU = {iterator}.return"
            or not _jump(missing, "JumpIfUndefinedOrNull", target)
            or call.mnemonic != "CallProperty0" or call.args[:2] != [_star_target(save_method), iterator]
            or not _jump(valid, "JumpIfJSReceiver", target)
            or translator.translate(throw) != f"ACCU = ThrowIteratorResultNotAnObject({_star_target(save_bad)})"
            or not _jump(instructions[close_end], "Jump", target)):
        return None

    # IteratorClose must preserve a pending body exception if return() throws.
    caught, zero, test, ignore, load_error, rethrow = instructions[close_handler:resume]
    if (not _star_target(caught) or _star_target(caught) != _load_source(load_error) or _smi_value(zero) != 0
            or test.mnemonic != "TestReferenceEqual" or test.args[0] != token
            or not _jump(ignore, "JumpIfTrue", target) or rethrow.mnemonic != "ReThrow"):
        return None
    tail = instructions[resume:suffix]
    if shared:
        restore, message, zero, test, normal_exit, load_result, rethrow = tail
    else:
        zero, test, normal_exit, restore, message, load_result, rethrow = tail
    if (_load_source(restore) != pending or message.mnemonic != "SetPendingMessage"
            or _smi_value(zero) != 0 or test.mnemonic != "TestReferenceEqual" or test.args[0] != token
            or not _jump(normal_exit, "JumpIfFalse", instructions[suffix].offset)
            or _load_source(load_result) != result or rethrow.mnemonic != "ReThrow"):
        return None
    return suffix


def render_for_of(translator: InstructionTranslator, instructions: list[Instruction]) -> list[str] | None:
    entries = translator.bytecode.handler_entries
    if len(entries) != 2 or any(item.mnemonic.startswith("SwitchOn") for item in instructions):
        return None
    loop, close = entries
    offsets = {item.offset: i for i, item in enumerate(instructions)}
    boundaries = (loop.start, loop.end, loop.handler, close.start, close.end, close.handler)
    if not all(offset in offsets for offset in boundaries):
        return None
    start, end = offsets[loop.start], offsets[loop.end]
    if end - start < 13 or not is_loop_jump(instructions[end - 1].mnemonic):
        return None
    backedge = instructions[end - 1]
    if parse_jump_target(backedge) != loop.start:
        return None
    begin = next((i for i in range(start - 1, -1, -1) if instructions[i].mnemonic == "GetIterator"), None)
    if begin is None:
        return None
    setup = instructions[begin + 1:start]
    if len(setup) >= 3 and _jump(setup[0], "JumpIfJSReceiver", setup[2].offset):
        if setup[1].mnemonic != "CallRuntime" or setup[1].args[:1] != ["[ThrowSymbolIteratorInvalid]"]:
            return None
        setup = setup[2:]
    if len(setup) not in (6, 8):
        return None
    iterator, method, done = (_star_target(setup[i]) for i in (0, 2, 4))
    if (not iterator or not method or not done or translator.translate(setup[1]) != f"ACCU = {iterator}.next"
            or setup[3].mnemonic != "LdaFalse" or setup[-1].mnemonic != "Mov"
            or setup[-1].args != ["<context>", f"r{loop.data}"]):
        return None
    if len(setup) == 8 and (setup[5].mnemonic != "LdaTheHole" or not _star_target(setup[6])):
        return None

    head = instructions[start:start + 12]
    value = _star_target(head[3])
    if (not value or head[0].mnemonic != "LdaTrue" or _star_target(head[1]) != done
            or head[2].mnemonic != "CallProperty0" or head[2].args[:2] != [method, iterator]
            or not _jump(head[4], "JumpIfJSReceiver", head[6].offset)
            or translator.translate(head[5]) != f"ACCU = ThrowIteratorResultNotAnObject({value})"
            or translator.translate(head[6]) != f"ACCU = {value}.done"
            or not _jump(head[7], "JumpIfToBooleanTrue", loop.end)
            or translator.translate(head[8]) != f"ACCU = {value}.value"
            or _star_target(head[9]) != value or head[10].mnemonic != "LdaFalse"
            or _star_target(head[11]) != done):
        return None

    suffix = _iterator_close(translator, instructions, offsets, iterator, done)
    if suffix is None:
        return None
    prefix, body, after = instructions[:begin], instructions[start + 12:end], instructions[suffix:]
    for region, exits in ((prefix, set()), (body, {loop.start, loop.end}), (after, set())):
        allowed = {item.offset for item in region} | exits
        if any((dest := parse_jump_target(item)) is not None and dest not in allowed for item in region):
            return None

    blocks = build_basic_blocks(body, {loop.end})
    statements = Structurer(translator, blocks).loop_body(loop.start, body[0].offset, loop.end, backedge.offset)
    source = translator._reg_name(instructions[begin].args[0])
    statement = LoopStatement(f"for ({value} of {source})", statements, f"loop_{loop.start}")
    return [*render_structured(translator, prefix), *statement.render(1), *render_structured(translator, after)]
