from __future__ import annotations

from collections import Counter
import re
from typing import Dict, List, Optional, Set, Tuple

from .cfg import (
    BasicBlock,
    build_basic_blocks,
    find_loop_regions,
    is_conditional,
    is_loop_jump,
    is_unconditional_jump,
)
from .instruction import Instruction
from .statements import IfStatement, LoopStatement, SimpleStatement, Statement, SwitchStatement
from .translator import InstructionTranslator
from .utils import parse_jump_target, strip_trailing_goto


class UnstructuredLoopExit(Exception):
    """The jump leaves a loop at a target that needs basic-block dispatch."""


class Structurer:
    def __init__(self, translator: InstructionTranslator, blocks: List[BasicBlock]):
        self.translator = translator
        self.blocks = blocks
        self.offset_to_index: Dict[int, int] = {
            block.start: idx for idx, block in enumerate(blocks)
        }
        self.loop_regions = find_loop_regions(blocks)
        # Loop header -> continue target. For-in advances at ForInStep.
        self.active_loops: Dict[int, int] = {}
        self.active_if_builds: Set[int] = set()
        self.pending_raw_branch_targets: Set[int] = set()
        self.short_circuits = self._short_circuit_groups()

    def _short_circuit_groups(self) -> dict[int, tuple[int, list[Statement]]]:
        """Keep the right side conditional, then branch once on the resulting ACCU."""
        incoming = Counter(parse_jump_target(block.terminator) for block in self.blocks)
        starts = []
        groups = {}
        for index, right in enumerate(self.blocks):
            start = index
            test = self.translator.branch_condition(right.terminator)
            while test and test[0] == "truthy(ACCU)" and start and not incoming[self.blocks[start].start]:
                left = self.blocks[start - 1]
                guard = self.translator.branch_condition(left.terminator)
                if not guard or guard[0] != test[0]:
                    break
                # The skipped operand must lead to the same true/false exit.
                # Once consumed, its jump no longer enters a later group.
                target = parse_jump_target(left.terminator)
                exit_offset = parse_jump_target(right.terminator) if guard[1] == test[1] else right.end
                if target is None or target != exit_offset:
                    break
                incoming[target] -= 1
                body = groups.pop(start)[1] if start in groups else self._translate(right.instructions[:-1])
                start = starts[start - 1]
                prefix = groups[start][1] if start in groups else self._translate(left.instructions[:-1])
                condition = self.translator.branch_expression(left.terminator, taken=False)
                prefix.append(IfStatement(condition, body))
                groups[start] = (index, prefix)
            starts.append(start)
        return groups

    def build(self) -> List[Statement]:
        if not self.blocks:
            return []
        start = self.blocks[0].start
        statements, _ = self._emit_region(start, None)
        return statements

    def _terminal_decisions(self, start: int) -> Optional[List[Statement]]:
        """Render a chain of tests whose taken edges each return or throw."""
        decisions = []
        for index in range(start, len(self.blocks)):
            block = self.blocks[index]
            term = block.terminator
            if not term or not is_conditional(term.mnemonic):
                break
            decisions.append((block, parse_jump_target(term)))
        count = start + len(decisions)
        if len(decisions) < 2 or count >= len(self.blocks):
            return None
        default_jump = self.blocks[count]
        if not is_unconditional_jump(default_jump.terminator.mnemonic):
            return None
        default = parse_jump_target(default_jump.terminator)
        arms = {block.start: block for block in self.blocks[count + 1:]}
        targets = {target for _, target in decisions}
        if set(arms) != targets | {default}:
            return None
        if any(block.terminator.mnemonic not in {"Return", "Throw", "ReThrow"}
               for block in arms.values()):
            return None

        if len(default_jump.instructions) == 1:
            switch = self._literal_switch(decisions, arms, default)
            if switch is not None:
                return switch

        result = []
        for block, target in decisions:
            condition = self.translator.branch_expression(block.terminator, taken=True)
            if condition is None:
                return None
            result.extend(self._translate(block.instructions[:-1]))
            result.append(IfStatement(condition, self._translate(arms[target].instructions)))
        result.extend(self._translate(default_jump.instructions[:-1]))
        result.extend(self._translate(arms[default].instructions))
        return result

    def _literal_switch(self, decisions, arms, default):
        # Each taken edge in the original chain carries the comparison result
        # in ACCU. It is safe to omit that value only when every arm replaces it.
        for block in arms.values():
            first = self.translator.translate(block.instructions[0])
            if not first.startswith("ACCU = ") or "ACCU" in first[7:]:
                return None
        subject = None
        cases = []
        for index, (block, target) in enumerate(decisions):
            instructions = block.instructions
            if block.terminator.mnemonic.removesuffix("Constant") != "JumpIfTrue":
                return None
            end = len(instructions) - 1
            alias = None
            if index == 0 and end and instructions[end - 1].mnemonic == "Mov":
                end -= 1
                alias = instructions[end]
            if end < 2 or (index and end != 2):
                return None
            load, test = instructions[end - 2:end]
            if test.mnemonic != "TestEqualStrict" or load.mnemonic not in {
                "LdaConstant", "LdaSmi", "LdaZero", "LdaTrue", "LdaFalse", "LdaNull", "LdaUndefined",
            }:
                return None
            if not index:
                subject = test.args[0]
                prefix = self._translate(instructions[:end - 2])
                if alias:
                    if alias.args[0] != subject:
                        return None
                    prefix.extend(self._translate([alias]))
                    subject = alias.args[1]
            elif test.args[0] != subject:
                return None
            value = self.translator.translate(load).removeprefix("ACCU = ")
            following = decisions[index + 1][1] if index + 1 < len(decisions) else default
            cases.append((value, [] if following == target else self._translate(arms[target].instructions)))
        cases.append((None, self._translate(arms[default].instructions)))
        return [*prefix, SwitchStatement(self.translator._reg_name(subject), cases)]

    def _translate(self, instructions: List[Instruction]) -> List[Statement]:
        return [SimpleStatement(text) for item in instructions
                if (text := self.translator.translate(item))]

    def loop_body(self, header: int, first: int, stop: int, advance: int) -> List[Statement]:
        self.active_loops[header] = advance
        body, _ = self._emit_region(first, stop)
        del self.active_loops[header]
        if body and isinstance(body[-1], SimpleStatement) and body[-1].text == f"continue loop_{header}":
            body.pop()
        return body

    def _emit_region(
        self, start_offset: int, stop_offset: Optional[int]
    ) -> Tuple[List[Statement], int]:
        idx = self.offset_to_index.get(start_offset, 0)
        statements: List[Statement] = []
        seen_indices: Set[int] = set()
        while idx < len(self.blocks):
            if idx in seen_indices:
                break
            seen_indices.add(idx)
            block = self.blocks[idx]
            if stop_offset is not None and block.start >= stop_offset:
                break
            if stop_offset is None and is_conditional(block.terminator.mnemonic):
                decisions = self._terminal_decisions(idx)
                if decisions is not None:
                    return [*statements, *decisions], len(self.blocks)
            produced, idx = self._emit_block(idx)
            if idx in seen_indices:
                idx += 1
            statements.extend(produced)
        return statements, idx

    def _emit_block(self, block_idx: int) -> Tuple[List[Statement], int]:
        block = self.blocks[block_idx]
        statements: List[Statement] = []
        self.pending_raw_branch_targets.discard(block.start)

        loop_region = self.loop_regions.get(block.start)
        if loop_region and block.start not in self.active_loops:
            body = self.loop_body(block.start, block.start, loop_region.end, block.start)
            loop_stmt = LoopStatement(header="while (true)", body=body, label=f"loop_{block.start}")
            next_idx = self.offset_to_index.get(loop_region.end, len(self.blocks))
            return [loop_stmt], next_idx

        if block_idx in self.short_circuits:
            block_idx, prefix = self.short_circuits[block_idx]
            statements.extend(prefix)
            block = self.blocks[block_idx]
        else:
            statements.extend(self._translate(block.instructions[:-1]))
        term = block.terminator

        if is_conditional(term.mnemonic):
            target = parse_jump_target(term)
            if term.mnemonic in {"JumpIfUndefinedOrNull", "JumpIfUndefinedOrNullConstant"}:
                loop = self._build_for_in(block_idx, target, statements)
                if loop:
                    return loop
            loop_jump = self._loop_transfer(target)
            if loop_jump:
                condition = self.translator.branch_expression(term, taken=True)
                if condition is None:
                    raise ValueError(f"unsupported branch condition {term.mnemonic}")
                statements.append(IfStatement(condition, loop_jump))
                return statements, block_idx + 1
            if not self._is_pending_raw_dispatch_target(block.start, target):
                built = self._build_if(block_idx)
                if built:
                    stmt, next_idx = built
                    statements.append(stmt)
                    return statements, next_idx

        if term.mnemonic == "Return":
            statements.append(SimpleStatement(self.translator.translate(term)))
            return statements, block_idx + 1

        if is_loop_jump(term.mnemonic):
            transfer = self._loop_transfer(parse_jump_target(term))
            if transfer:
                statements.extend(transfer)
            return statements, block_idx + 1

        if is_unconditional_jump(term.mnemonic):
            target = parse_jump_target(term)
            if target is not None:
                transfer = self._loop_transfer(target)
                if transfer:
                    statements.extend(transfer)
                    return statements, block_idx + 1
                statements.append(SimpleStatement(f"goto offset_{target}"))
                if self._has_pending_raw_target_between(block.start, target):
                    self.pending_raw_branch_targets.add(target)
                    return statements, block_idx + 1
                next_idx = self.offset_to_index.get(target, block_idx + 1)
                return statements, next_idx

        if term.mnemonic.startswith("JumpIf"):
            # Fallback when structure reconstruction failed.
            statements.append(SimpleStatement(self.translator.translate(term)))
            target = parse_jump_target(term)
            if target is not None and target > block.start:
                self.pending_raw_branch_targets.add(target)
            return statements, block_idx + 1

        text = self.translator.translate(term)
        if text:
            statements.append(SimpleStatement(text))
        return statements, block_idx + 1

    def _build_for_in(
        self, index: int, exit_offset: Optional[int], prefix: List[Statement]
    ) -> Optional[Tuple[List[Statement], int]]:
        if index + 4 >= len(self.blocks):
            return None
        setup, test, advance, first = self.blocks[index + 1:index + 5]
        region = self.loop_regions.get(test.start)
        if not region or region.end != exit_offset:
            return None
        if [item.mnemonic for item in setup.instructions[:-1]] != [
            "ToObject", "ForInEnumerate", "ForInPrepare", "LdaZero"
        ]:
            return None
        if len(advance.instructions) != 2:
            return None
        next_key, skip = advance.instructions
        if next_key.mnemonic != "ForInNext" or skip.mnemonic not in {"JumpIfUndefined", "JumpIfUndefinedConstant"}:
            return None
        step_index = self.offset_to_index.get(parse_jump_target(skip))
        if step_index is None:
            return None
        step = self.blocks[step_index]
        if step.end != region.end or step.instructions[0].mnemonic != "ForInStep":
            return None

        receiver, counter = next_key.args[:2]
        to_object, enumerate_keys, prepare, _, zero_store = setup.instructions
        cache_type, cache_keys, length = self.translator._expand_range(prepare.args[0])
        if (to_object.args != [receiver] or enumerate_keys.args != [receiver]
                or self.translator._expand_range(next_key.args[2]) != [cache_type, cache_keys]
                or self.translator.translate(zero_store) != f"{counter} = ACCU"
                or step.instructions[0].args != [counter]
                or parse_jump_target(test.terminator) != region.end):
            return None
        # Older Ignition uses ForInContinue + JumpIfFalse and stores the
        # incremented counter from ACCU. Newer versions update it in place.
        if test.terminator.mnemonic in {"JumpIfForInDone", "JumpIfForInDoneConstant"}:
            if len(test.instructions) != 1 or len(step.instructions) != 2:
                return None
            operands = test.terminator.args[1:]
        elif test.terminator.mnemonic in {"JumpIfFalse", "JumpIfFalseConstant"}:
            if (len(test.instructions) != 2 or test.instructions[0].mnemonic != "ForInContinue"
                    or len(step.instructions) != 3 or self.translator.translate(step.instructions[1]) != f"{counter} = ACCU"):
                return None
            operands = test.instructions[0].args
        else:
            return None
        if operands != [counter, length]:
            return None

        body = self.loop_body(test.start, first.start, step.start, step.start)
        key = "ACCU"
        if body and isinstance(body[0], SimpleStatement):
            store = re.fullmatch(r"(r\d+) = ACCU", body[0].text)
            if store:
                key = store[1]
                body[0] = SimpleStatement(f"ACCU = {key}")
        source = "ACCU"
        if prefix and isinstance(prefix[-1], SimpleStatement) and prefix[-1].text.startswith("ACCU = "):
            source = prefix.pop().text.removeprefix("ACCU = ")
        prefix.append(LoopStatement(f"for ({key} in {source})", body, f"loop_{test.start}"))
        return prefix, step_index + 1

    def _loop_transfer(self, target: Optional[int]) -> Optional[List[Statement]]:
        if target is None or not self.active_loops:
            return None
        for start in sorted(self.active_loops, reverse=True):
            region = self.loop_regions[start]
            if target == region.end:
                return [SimpleStatement(f"break loop_{start}")]
            if target == region.start or target == self.active_loops[start]:
                return [SimpleStatement(f"continue loop_{start}")]

        inner = self.loop_regions[max(self.active_loops)]
        if target > inner.end:
            # A labeled for-continue lands on the outer update, before its backedge.
            index = self.offset_to_index.get(target)
            if index is not None:
                block = self.blocks[index]
                term = block.terminator
                if term and is_loop_jump(term.mnemonic):
                    header = parse_jump_target(term)
                    if header in self.active_loops and header < inner.start:
                        update = self._translate(block.instructions[:-1])
                        return [*update, SimpleStatement(f"continue loop_{header}")]
            raise UnstructuredLoopExit(target)
        return None

    def _build_if(self, block_idx: int) -> Optional[Tuple[Statement, int]]:
        if block_idx in self.active_if_builds:
            return None
        self.active_if_builds.add(block_idx)
        try:
            return self._build_if_inner(block_idx)
        finally:
            self.active_if_builds.remove(block_idx)

    def _build_if_inner(self, block_idx: int) -> Optional[Tuple[Statement, int]]:
        block = self.blocks[block_idx]
        term = block.terminator
        if term is None:
            return None
        target = parse_jump_target(term)
        if target is None or target <= block.start:
            return None

        condition = self.translator.branch_expression(term, taken=False)
        if not condition:
            return None

        fallthrough_idx = block_idx + 1
        if fallthrough_idx >= len(self.blocks):
            return None
        fallthrough_start = self.blocks[fallthrough_idx].start

        then_statements, then_end_idx = self._emit_region(fallthrough_start, target)
        else_statements: Optional[List[Statement]] = None
        join_offset = target

        # A nested branch may already cover the original target and its merge.
        # Resume after that whole region, not inside its shared branch body.
        if then_end_idx < len(self.blocks):
            join_offset = max(join_offset, self.blocks[then_end_idx].start)

        last_idx = self._block_index_before(target)
        if last_idx is not None:
            last_block = self.blocks[last_idx]
            last_term = last_block.terminator
            if last_term and is_unconditional_jump(last_term.mnemonic):
                join_candidate = parse_jump_target(last_term)
                if (
                    join_candidate and join_candidate > target
                    and join_candidate not in self.active_loops.values()
                    and (not self.active_loops
                         or join_candidate < self.loop_regions[max(self.active_loops)].end)
                ):
                    join_offset = max(join_offset, join_candidate)

        if join_offset > target:
            else_statements, _ = self._emit_region(target, join_offset)
        strip_trailing_goto(then_statements, join_offset)
        if else_statements:
            strip_trailing_goto(else_statements, join_offset)

        next_idx = self.offset_to_index.get(join_offset, len(self.blocks))
        stmt = IfStatement(
            condition=condition,
            then_branch=then_statements,
            else_branch=else_statements,
        )
        return stmt, next_idx

    def _block_index_before(self, offset: int) -> Optional[int]:
        result = None
        for idx, block in enumerate(self.blocks):
            if block.start < offset:
                result = idx
            else:
                break
        return result

    def _has_pending_raw_target_between(self, start: int, end: int) -> bool:
        if end <= start:
            return False
        return any(start < target < end for target in self.pending_raw_branch_targets)

    def _is_pending_raw_dispatch_target(
        self, start: int, target: Optional[int]
    ) -> bool:
        if target is None or target <= start or not self.pending_raw_branch_targets:
            return False
        first_pending = min(self.pending_raw_branch_targets)
        return target >= first_pending


def decompile_to_statements(
    translator: InstructionTranslator, instructions: List[Instruction]
) -> List[Statement]:
    blocks = build_basic_blocks(instructions)
    structurer = Structurer(translator, blocks)
    return structurer.build()


def render_structured(
    translator: InstructionTranslator, instructions: List[Instruction]
) -> List[str]:
    statements = decompile_to_statements(translator, instructions)
    return [line for statement in statements for line in statement.render(1)]
