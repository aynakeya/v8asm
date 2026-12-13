"""Recover native suspension points and preserve complex completion paths."""

from __future__ import annotations

from copy import copy

from ..control_flow import switch_targets
from ..instruction import Instruction
from ..objects import V8Smi
from ..try_catch import _load_source, _star_target
from ..utils import parse_jump_target


def _intrinsic(item: Instruction) -> str:
    if item.mnemonic not in {"InvokeIntrinsic", "CallRuntime"}:
        return ""
    return item.args[0].strip("[]").removeprefix("_")


def _valid_resumes(translator, instructions, generator):
    # BuildSuspendPoint saves the register list and binds the next instruction
    # as the resume target. Check this once, before rewriting any state.
    switch = instructions[0]
    if switch.mnemonic != "SwitchOnGeneratorState":
        return not any(item.mnemonic in {"SuspendGenerator", "ResumeGenerator"} for item in instructions)
    if switch.args[0] != generator:
        return False
    start, count = (int(arg.strip("[]")) for arg in switch.args[1:])
    state = 0
    for suspend, resume in zip(instructions, instructions[1:]):
        if (suspend.mnemonic == "SuspendGenerator") != (resume.mnemonic == "ResumeGenerator"):
            return False
        if suspend.mnemonic != "SuspendGenerator":
            continue
        entry = translator.constants.get(start + state)
        if (entry is None or not isinstance(entry.raw, V8Smi)
                or switch.offset + switch.prefix_size + entry.raw.value != resume.offset
                or suspend.args[0] != generator or suspend.args[2] != f"[{state}]"
                or resume.args != suspend.args[:2]):
            return False
        state += 1
    return state == count and instructions[-1].mnemonic != "SuspendGenerator"


def _await_result(items, generator):
    # BuildAwait resumes with the value or rethrows it in the enclosing
    # handler. Native await performs both transitions at the same site.
    if len(items) < 11:
        return None
    suspend, _, result, mode, saved, zero, test, jump, load, throw, join = items
    if (suspend.mnemonic != "SuspendGenerator" or not _star_target(result)
            or _intrinsic(mode) != "GeneratorGetResumeMode" or mode.args[1] != f"{generator}-{generator}"
            or zero.mnemonic != "LdaZero" or test.mnemonic != "TestReferenceEqual"
            or test.args != [_star_target(saved)] or jump.mnemonic.removesuffix("Constant") != "JumpIfTrue"
            or parse_jump_target(jump) != join.offset or _load_source(load) != _star_target(result)
            or throw.mnemonic != "ReThrow"):
        return None
    return result


def _lower_awaits(translator, instructions, generator):
    output = []
    index = 0
    while index < len(instructions):
        item = instructions[index]
        index += 1
        name = _intrinsic(item).removesuffix("Uncaught").removesuffix("Caught")
        if name not in {"AsyncFunctionAwait", "AsyncGeneratorAwait"}:
            output.append(item)
            continue
        value = translator._expand_range(item.args[1])[1]
        # Register allocation may spill live operands just before suspension.
        while index < len(instructions) and instructions[index].mnemonic == "Mov":
            if instructions[index].args[1] == value:
                return None
            output.append(instructions[index])
            index += 1
        result = _await_result(instructions[index:index + 11], generator)
        if not result:
            return None
        output.extend((Instruction(instructions[index].offset, "Await", [value], item.raw_line), result))
        index += 10
    return output


def _rejection_handlers(instructions, entries):
    # Older V8 versions wrap parameter initialization separately. Only the
    # compiler-generated handlers end in AsyncFunctionReject and Return.
    offsets = {item.offset: i for i, item in enumerate(instructions)}
    skip = set()
    for index, entry in enumerate(entries):
        start = offsets[entry.handler]
        stop = len(instructions)
        if entry.end != entry.handler:
            jump = instructions[offsets[entry.end]]
            if jump.mnemonic not in {"Jump", "JumpConstant"} or offsets[entry.end] + 1 != start:
                return None
            stop = offsets[parse_jump_target(jump)]
        if (stop - start not in {6, 12} or not _star_target(instructions[start])
                or _intrinsic(instructions[stop - 2]) != "AsyncFunctionReject"
                or instructions[stop - 1].mnemonic != "Return"):
            return None
        skip.update(range(offsets[entry.end], stop))
        save = offsets[entry.start] - 1
        if save >= 0 and instructions[save].mnemonic == "Mov" and instructions[save].args == ["<context>", f"r{entry.data}"]:
            skip.add(save)
        if stop == len(instructions):
            return entries[index + 1:], skip
    return None


def recover_async_function(translator, instructions):
    bytecode = translator.bytecode
    if not bytecode.handler_entries or len(instructions) < 6:
        return None
    handlers = _rejection_handlers(instructions, bytecode.handler_entries)
    if handlers is None:
        return None
    retained, skip = handlers
    enter = next((i for i, item in enumerate(instructions) if _intrinsic(item) == "AsyncFunctionEnter"), None)
    if enter is None or enter < 2:
        return None
    closure, receiver, call, store = instructions[enter - 2:enter + 2]
    generator = _star_target(store)
    if (not generator or closure.mnemonic != "Mov" or closure.args[0] != "<closure>"
            or receiver.mnemonic != "Mov" or receiver.args[0] != "<this>"
            or call.args[1] != f"{closure.args[1]}-{receiver.args[1]}"):
        return None
    if not _valid_resumes(translator, instructions, generator):
        return None
    start = 1 if instructions[0].mnemonic == "SwitchOnGeneratorState" else 0
    output = instructions[start:enter - 2]
    for index in range(enter + 2, len(instructions)):
        if index in skip:
            continue
        item = instructions[index]
        name = _intrinsic(item)
        if name == "AsyncFunctionResolve":
            value = translator._expand_range(item.args[1])[1]
            output.append(Instruction(item.offset, "Ldar", [value], item.raw_line))
        elif item.mnemonic == "Mov" and item.args[0] == generator:
            # Retain jump/handler targets without emitting the hidden promise.
            output.append(Instruction(item.offset, "Nop", [], item.raw_line))
        else:
            output.append(item)
    output = _lower_awaits(translator, output, generator)
    if output is None or any(item.mnemonic in {"SuspendGenerator", "ResumeGenerator"} for item in output):
        return None
    lowered = copy(bytecode)
    lowered.handler_entries = retained
    return lowered, output


def _delegate(translator, setup, tail):
    # The throw-method-missing runtime is part of the compiler's yield*
    # protocol. Do not absorb a user loop or register spills into the delegate.
    if len(tail) < 13 or tail[4].mnemonic != "JumpLoop":
        return None
    begin = next((i for i in range(len(setup) - 1, -1, -1)
                  if setup[i].mnemonic == "GetIterator"), None)
    if begin is None or begin + 2 >= len(setup):
        return None
    acquire = setup[begin]
    protocol = setup[begin + 1:]
    if protocol[0].mnemonic.startswith("JumpIfJSReceiver"):
        if _intrinsic(protocol[1]) != "ThrowSymbolIteratorInvalid":
            return None
        protocol = protocol[2:]
    if len(protocol) != 38 or any(item.mnemonic == "Mov" for item in protocol):
        return None
    iterator = _star_target(protocol[0])
    result = _load_source(protocol[-1])
    load, save, one, test, skip, final, ret, join = tail[5:13]
    fields = [translator.translate(item) for item in protocol if item.mnemonic == "GetNamedProperty"]
    if (not iterator or not result or _intrinsic(protocol[-7]) != "ThrowThrowMethodMissing"
            or fields != [f"ACCU = {iterator}.{prop}" for prop in ("next", "return", "throw", "return")]
            + [f"ACCU = {result}.done"]
            or parse_jump_target(protocol[-2]) != load.offset
            or parse_jump_target(tail[4]) != protocol[7].offset
            or _intrinsic(tail[2]) != "GeneratorGetResumeMode"
            or translator.translate(load) != f"ACCU = {result}.value"
            or one.mnemonic != "LdaSmi" or one.args != ["[1]"]
            or test.mnemonic != "TestReferenceEqual" or test.args != [_star_target(tail[3])]
            or skip.mnemonic.removesuffix("Constant") != "JumpIfFalse" or parse_jump_target(skip) != join.offset
            or _load_source(final) != _star_target(save) or ret.mnemonic != "Return"):
        return None
    return [*setup[:begin], Instruction(acquire.offset, "YieldStar", acquire.args[:1], acquire.raw_line), save]


def _plain_yields(translator, body, generator):
    # Without handlers each resume has just three exits: next, return, throw.
    # Native yield handles those exits, including a return before the first next.
    output = []
    start = 0
    for index, suspend in enumerate(body):
        if suspend.mnemonic != "SuspendGenerator":
            continue
        if index + 9 >= len(body):
            return None
        _, save, mode, switch, error, throw, result, ret, join = body[index + 1:index + 10]
        value = _star_target(save)
        if not value or _intrinsic(mode) != "GeneratorGetResumeMode":
            return None
        if start and _star_target(switch):
            delegate = _delegate(translator, body[start:index], body[index + 1:index + 14])
            if delegate is None:
                return None
            output.extend(delegate)
            start = index + 13
            continue
        if (switch.mnemonic != "SwitchOnSmiNoFeedback"
                or switch_targets(translator, switch) != {0: join.offset, 1: result.offset}
                or _load_source(error) != value or throw.mnemonic != "Throw"
                or _load_source(result) != value or ret.mnemonic != "Return"):
            return None
        if not start:
            if (index < 4 or _intrinsic(body[index - 2]) != "CreateJSGeneratorObject"
                    or _star_target(body[index - 1]) != generator
                    or body[index - 4].args[:1] != ["<closure>"] or body[index - 3].args[:1] != ["<this>"]):
                return None
            output.extend(body[:index - 4])
        else:
            create = body[index - 1]
            if _intrinsic(create) != "CreateIterResultObject":
                return None
            argument, done = translator._expand_range(create.args[1])
            setup = body[start:index - 1]
            flag = len(setup) - 1
            while flag >= 0 and setup[flag].mnemonic == "Mov":
                flag -= 1
            if flag < 1 or _star_target(setup[flag]) != done or setup[flag - 1].mnemonic != "LdaFalse":
                return None
            output.extend(setup[:flag - 1])
            output.extend(setup[flag + 1:])
            output.extend((Instruction(create.offset, "Yield", [argument], create.raw_line), save))
        start = index + 9
    output.extend(body[start:])
    retained = {item.offset for item in output}
    if all((target := parse_jump_target(item)) is None or target in retained for item in output):
        return output
    return None


def recover_generator(translator, instructions, asynchronous):
    switch = instructions[0]
    if switch.mnemonic != "SwitchOnGeneratorState":
        return None
    generator = switch.args[0]
    if not _valid_resumes(translator, instructions, generator):
        return None
    body = _lower_awaits(translator, instructions[1:], generator)
    if body is None:
        return None
    if not asynchronous and not translator.bytecode.handler_entries:
        direct = _plain_yields(translator, body, generator)
        if direct is not None:
            return direct, None
    overrides = {}
    for index, item in enumerate(body):
        op = item.mnemonic
        name = _intrinsic(item)
        if op == "SuspendGenerator":
            # State zero is the implicit suspension at generator creation.
            kind = "Nop" if item.args[2] == "[0]" else "YieldResult"
            body[index] = Instruction(item.offset, kind, [], item.raw_line)
        elif op == "ResumeGenerator":
            overrides[item.offset] = "ACCU = __v8_input"
        elif name == "GeneratorGetResumeMode":
            overrides[item.offset] = "ACCU = __v8_mode"
        elif name in {"CreateJSGeneratorObject", "GeneratorClose"}:
            overrides[item.offset] = "ACCU = undefined"
        elif name == "CreateIterResultObject":
            value, done = translator._expand_range(item.args[1])
            overrides[item.offset] = f"ACCU = {{ value: {value}, done: {done} }}"
        elif name in {"AsyncGeneratorYield", "AsyncGeneratorYieldWithAwait", "AsyncGeneratorResolve"}:
            args = translator._expand_range(item.args[1])
            value = f"await {args[1]}" if name == "AsyncGeneratorYieldWithAwait" else args[1]
            done = args[2] if name == "AsyncGeneratorResolve" else "false"
            overrides[item.offset] = f"ACCU = {{ value: {value}, done: {done} }}"
        elif name == "AsyncGeneratorReject":
            overrides[item.offset] = f"throw {translator._expand_range(item.args[1])[1]}"
        elif op == "Return" and not asynchronous:
            overrides[item.offset] = "return { value: ACCU, done: true };"
    translator.overrides.update(overrides)
    return body, "async" if asynchronous else "sync"
