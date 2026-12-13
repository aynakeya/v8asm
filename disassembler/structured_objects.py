from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .disassembler import (
    _decode_string,
    _fixed_array_object_values,
    _map_name,
    _map_type,
    _read_smi,
    _read_u32,
    _target_object,
)
from .model import BytecodeArray, ParsedDisassembly
from .serializer import Reference, SerializedObject, js_string_length, string_encoding


ReferenceEncoder = Callable[[Reference | None], dict[str, Any] | None]


class StructuredObjectEncoder:
    def __init__(
        self,
        parsed: ParsedDisassembly,
        arrays: dict[int, BytecodeArray],
        semantic_types: dict[int, str],
        encode_reference: ReferenceEncoder,
    ) -> None:
        self.parsed = parsed
        self.arrays = arrays
        self.semantic_types = semantic_types
        self.encode_reference = encode_reference
        self.literal_maps = {
            parsed.objects[index].map_reference: (object_type, index)
            for index, object_type in semantic_types.items()
            if object_type in {"ArrayBoilerplateDescription", "ObjectBoilerplateDescription"}
            and parsed.objects[index].map_reference is not None
        }

    def serializer_metadata(self, obj: SerializedObject) -> dict[str, Any]:
        return {
            "object_index": obj.index,
            "space": obj.space,
            "size": obj.size,
            "payload_offset": obj.payload_offset,
            "map": self.encode_reference(obj.map_reference),
            "references": {
                f"0x{offset:08x}": self.encode_reference(reference)
                for offset, reference in sorted(obj.references.items())
            },
            "raw_chunks": [
                {
                    "object_offset": chunk.object_offset,
                    "payload_offset": chunk.payload_offset,
                    "size": len(chunk.data),
                }
                for chunk in obj.raw_chunks
            ],
        }

    def object_type_info(
        self, obj: SerializedObject
    ) -> tuple[str, dict[str, Any]]:
        map_name = _map_name(obj, self.parsed.profile)
        map_evidence = {"kind": "root_map", "map_name": map_name}
        if obj.index in self.arrays:
            return "BytecodeArray", {"kind": "bytecode_array_layout"}
        if obj.index in self.parsed.functions:
            return "SharedFunctionInfo", {
                "kind": "shared_function_info_layout",
                **({"map_name": map_name} if map_name else {}),
            }
        if obj.index in self.semantic_types:
            return self.semantic_types[obj.index], {
                "kind": "bytecode_literal_operand",
                **({"map_name": map_name} if map_name else {}),
            }
        if obj.map_reference in self.literal_maps:
            object_type, witness = self.literal_maps[obj.map_reference]
            return object_type, {"kind": "bytecode_literal_map", "witness_object_index": witness}
        if string_encoding(map_name) is not None:
            if obj.string_value(map_name, self.parsed.tagged_size) is None:
                return "SerializedObject", {"kind": "unresolved", "map_name": map_name}
            return "String", {"kind": "serialized_string_layout", "map_name": map_name}
        map_type = _map_type(obj, self.parsed.profile)
        special = {
            "arrayboilerplatedescriptionmap": "ArrayBoilerplateDescription",
            "bigintmap": "BigInt",
            "fixedarraymap": "FixedArray",
            "fixedcowarraymap": "FixedArray",
            "fixeddoublearraymap": "FixedDoubleArray",
            "heapnumbermap": "HeapNumber",
            "objectboilerplatedescriptionmap": "ObjectBoilerplateDescription",
            "scopeinfomap": "ScopeInfo",
            "sharedfunctioninfomap": "SharedFunctionInfo",
        }
        if map_type in special:
            return special[map_type], map_evidence
        if map_name:
            return map_name.removesuffix("Map"), map_evidence
        return "SerializedObject", {"kind": "unresolved"}

    def object_type(self, obj: SerializedObject) -> str:
        return self.object_type_info(obj)[0]

    def encode(self, obj: SerializedObject) -> dict[str, Any]:
        object_type, type_evidence = self.object_type_info(obj)
        record: dict[str, Any] = {
            "type": object_type,
            "type_evidence": type_evidence,
            "provenance": {
                "kind": "serialized_object",
                "id": f"serialized_object:{obj.index}",
                "object_index": obj.index,
                "space": obj.space,
                "payload_offset": obj.payload_offset,
            },
            "serializer": self.serializer_metadata(obj),
        }
        object_type = record["type"]
        if object_type == "String":
            value = _decode_string(obj, self.parsed.profile, self.parsed.tagged_size)
            record.update(value=value, length=js_string_length(value))
        elif object_type == "FixedArray":
            values = _fixed_array_object_values(obj, self.parsed.tagged_size)
            record.update(
                length=len(values),
                elements=[self._value(value) for value in values],
                copy_on_write=_map_type(obj, self.parsed.profile)
                == "fixedcowarraymap",
            )
        elif object_type in {"FixedDoubleArray", "HeapNumber"}:
            self._populate_numbers(record, obj)
        elif object_type == "BigInt":
            record["value"] = self._bigint_value(obj)
        elif object_type == "TemplateObjectDescription":
            for name, slot in self.parsed.profile.template_object_layout.items():
                record[name] = self.encode_reference(obj.references.get(slot * self.parsed.tagged_size))
        elif object_type == "ArrayBoilerplateDescription":
            image, present = obj.image()
            elements_kind = _read_smi(
                image, present, self.parsed.tagged_size, self.parsed.tagged_size
            )
            constant_elements = obj.references.get(2 * self.parsed.tagged_size)
            record.update(
                elements_kind=elements_kind,
                constant_elements=self.encode_reference(constant_elements),
            )
        elif object_type == "ObjectBoilerplateDescription":
            self._populate_object_boilerplate(record, obj)
        elif object_type == "ClassBoilerplate":
            self._populate_class_boilerplate(record, obj)
        elif object_type == "ScopeInfo":
            self._populate_scope_info(record, obj)
        return record

    def _bigint_value(self, obj: SerializedObject) -> str:
        layout = self.parsed.profile.number_layout
        size = self.parsed.tagged_size
        image, present = obj.image()
        bits = _read_u32(image, present, layout["bigint_bitfield_slot"] * size)
        if bits is None:
            raise ValueError(f"missing BigInt bitfield in object {obj.index}")
        length = (bits >> layout["bigint_length_shift"]) & layout["bigint_length_mask"]
        start = layout["bigint_digits_slot"] * size
        # x64 digits are uintptr_t even when tagged pointers are compressed.
        if start + length * 8 != obj.size or not all(present[start:]):
            raise ValueError(f"invalid BigInt digits in object {obj.index}")
        magnitude = int.from_bytes(image[start:], "little")
        return hex(-magnitude if bits & layout["bigint_sign_mask"] else magnitude)

    def _populate_numbers(self, record: dict[str, Any], obj: SerializedObject) -> None:
        layout = self.parsed.profile.number_layout
        size = self.parsed.tagged_size
        image, present = obj.image()
        if record["type"] == "HeapNumber":
            start = layout["heap_number_value_slot"] * size
            length = 1
        else:
            length = _read_smi(image, present, layout["fixed_double_length_slot"] * size, size)
            start = layout["fixed_double_data_slot"] * size
        if length is None or length < 0 or start + length * 8 > obj.size:
            raise ValueError(f"invalid {record['type']} length in object {obj.index}")
        if not all(present[start:start + length * 8]):
            raise ValueError(f"missing numeric data in object {obj.index}")
        values = []
        for offset in range(start, start + length * 8, 8):
            bits = f"0x{int.from_bytes(image[offset:offset + 8], 'little'):016x}"
            value = {"kind": "float64", "bits": bits}
            if record["type"] == "FixedDoubleArray":
                if bits == layout["hole_nan_bits"]:
                    value = {"kind": "hole"}
                elif bits == layout["undefined_nan_bits"]:
                    raise ValueError("FixedDoubleArray undefined-NaN encoding requires confirmed build flags")
            values.append(value)
        if record["type"] == "HeapNumber":
            record["value"] = values[0]
        else:
            record.update(length=length, elements=values)

    def _populate_class_boilerplate(self, record, obj):
        profile = self.parsed.profile
        layout = profile.class_boilerplate_layout
        size = self.parsed.tagged_size
        slots = layout["slots"]
        count = _read_smi(*obj.image(), slots["arguments_count"] * size, size)
        first = layout["arguments"]["first_dynamic"]
        members = []
        supported = count is not None and count >= first
        for side in ("static", "instance"):
            for field in ("properties_template", "elements_template", "computed_properties"):
                ref = obj.references.get(slots[f"{side}_{field}"] * size)
                target = _target_object(ref, self.parsed.objects)
                if target is None:
                    root = ""
                    if ref and ref.kind == "root" and ref.values[0] < len(profile.root_names):
                        root = profile.root_names[ref.values[0]].replace("_", "").lower()
                    supported &= (field, root) in {
                        ("elements_template", "emptyslowelementdictionary"),
                        ("computed_properties", "emptyfixedarray"),
                    }
                    continue
                if field == "computed_properties":
                    entries = self._computed_members(target, layout)
                else:
                    entries = self._template_members(target, layout, field == "elements_template")
                if entries is None:
                    supported = False
                    continue
                for member in entries:
                    if first <= member["argument_index"] < (count or 0):
                        members.append({**member, "static": side == "static"})

        # Dictionary iteration order is unrelated to the DefineClass argument order.
        members.sort(key=lambda member: member["argument_index"])
        used = [member[key] for member in members for key in ("key_index", "argument_index") if key in member]
        supported &= len(used) == (count or 0) - first and all(i == arg for i, arg in enumerate(used, first))
        record.update(arguments_count=count, argument_indices=layout["arguments"],
                      members=members, supported=supported)

    def _computed_members(self, obj, layout):
        entries = []
        shift = layout["computed_key_shift"]
        for flags in _fixed_array_object_values(obj, self.parsed.tagged_size):
            if not isinstance(flags, int):
                return None
            kind = flags & ((1 << shift) - 1)
            if kind >= len(layout["computed_kinds"]):
                return None
            name = layout["computed_kinds"][kind]
            if name not in {"Data", "Getter", "Setter"}:
                return None
            key = (flags >> shift) & layout["computed_key_mask"]
            entries.append({"key_index": key, "kind": "method" if name == "Data" else name.lower(),
                            "argument_index": key + 1})
        return entries

    def _template_members(self, obj, layout, numeric):
        size = self.parsed.tagged_size
        raw, available = obj.image()
        shape = "number" if numeric else "name"
        if _map_type(obj, self.parsed.profile) == shape + "dictionarymap":
            dictionary = self.parsed.profile.dictionary_layout
            fields = dictionary[shape]["fields"]
            # HashTable indices are relative to the FixedArray data.
            start = 2 + dictionary["prefix_start"] + dictionary[shape]["prefix_size"]
            capacity = _read_smi(raw, available, (2 + dictionary["capacity_index"]) * size, size)
            if capacity is None or capacity < 0:
                return None
            length = capacity
        elif numeric:
            return None
        else:
            count_offset = size + layout["descriptor_count_offset"]
            capacity_offset = size + layout["descriptor_capacity_offset"]
            if not all(available[count_offset:count_offset + 2]):
                return None
            length = int.from_bytes(raw[count_offset:count_offset + 2], "little")
            capacity = int.from_bytes(raw[capacity_offset:capacity_offset + 2], "little")
            start = layout["descriptor_header_slots"] + layout["descriptor_header_bytes"] // size
            fields = layout["descriptor_fields"]
            if not 0 < length <= capacity:
                return None
        if (start + capacity * len(fields)) * size != obj.size:
            return None

        members = []
        for index in range(length):
            slot = start + index * len(fields)
            details = _read_smi(raw, available, (slot + fields.index("details")) * size, size)
            if details is None:
                continue
            value_offset = (slot + fields.index("value")) * size
            kind = (details >> layout["property_kind_shift"]) & layout["property_kind_mask"]
            if kind == layout["property_accessor_kind"]:
                pair = _target_object(obj.references.get(value_offset), self.parsed.objects)
                if pair is None or pair.size != (1 + len(layout["accessor_slots"])) * size:
                    continue
                values = {name: _read_smi(*pair.image(), pair_slot * size, size)
                          for name, pair_slot in layout["accessor_slots"].items()}
            else:
                values = {"method": _read_smi(raw, available, value_offset, size)}
            for name, argument in values.items():
                if argument is not None:
                    members.append({"key": self._tagged_value(obj, slot + fields.index("key")),
                                    "kind": name, "argument_index": argument})
        return members

    def _value(self, value: int | Reference) -> dict[str, Any]:
        if isinstance(value, int):
            return {"kind": "smi", "value": value}
        reference = self.encode_reference(value)
        if reference is None:
            return {"kind": "unresolved"}
        return reference

    def _tagged_value(
        self, obj: SerializedObject, slot: int
    ) -> dict[str, Any] | None:
        tagged_size = self.parsed.tagged_size
        offset = slot * tagged_size
        reference = obj.references.get(offset)
        if reference is not None:
            return self._value(reference)
        image, present = obj.image()
        value = _read_smi(image, present, offset, tagged_size)
        if value is not None:
            return self._value(value)
        end = offset + tagged_size
        if end <= len(image) and all(present[offset:end]):
            raw = int.from_bytes(image[offset:end], "little")
            return self._value(Reference("raw", (raw,)))
        return None

    def _populate_object_boilerplate(
        self, record: dict[str, Any], obj: SerializedObject
    ) -> None:
        layout = self.parsed.profile.object_boilerplate_layout
        tagged_size = self.parsed.tagged_size
        image, present = obj.image()
        capacity = _read_smi(
            image, present, layout.capacity_slot * tagged_size, tagged_size
        )
        flags = _read_smi(
            image, present, layout.flags_slot * tagged_size, tagged_size
        )
        if capacity is None or capacity < 0 or flags is None:
            return

        if layout.backing_store_size_in_tail:
            value_count = max(0, capacity - 1)
            has_backing_store_size = bool(value_count % 2)
            entry_value_count = value_count - int(has_backing_store_size)
            backing_store_size = entry_value_count // 2
            if has_backing_store_size:
                tail = self._tagged_value(
                    obj, layout.elements_slot + entry_value_count
                )
                if tail and tail.get("kind") == "smi":
                    backing_store_size = tail["value"]
        else:
            entry_value_count = capacity
            backing_store_size = _read_smi(
                image,
                present,
                (layout.backing_store_size_slot or 0) * tagged_size,
                tagged_size,
            )

        entries = [
            value
            for index in range(entry_value_count)
            if (value := self._tagged_value(obj, layout.elements_slot + index))
            is not None
        ]
        if len(entries) != entry_value_count:
            return
        record.update(
            capacity=capacity,
            backing_store_size=backing_store_size,
            flags=flags,
            entries=entries,
        )

    def _scope_names_from_table(self, reference: Reference | None, count: int) -> list[Reference]:
        table = _target_object(reference, self.parsed.objects)
        if table is None or _map_type(table, self.parsed.profile) != "nametoindexhashtablemap":
            return []
        layout = self.parsed.profile.dictionary_layout
        shape = layout["name_to_index"]
        values = _fixed_array_object_values(table, self.parsed.tagged_size)
        start = layout["prefix_start"] + shape["prefix_size"]
        stride = shape["entry_size"]
        if len(values) < start:
            return []
        capacity = values[layout["capacity_index"]]
        if not isinstance(capacity, int) or start + capacity * stride != len(values):
            return []

        # Hash order is unrelated to the local index stored by ScopeInfo::Create.
        names = {}
        for slot in range(start, len(values), stride):
            index = values[slot + shape["value_index"]]
            if not isinstance(index, int):
                continue
            name = values[slot + shape["key_index"]]
            if not isinstance(name, Reference) or not 0 <= index < count or index in names:
                return []
            names[index] = name
        return [names[i] for i in range(count)] if len(names) == count else []

    def _populate_scope_info(
        self, record: dict[str, Any], obj: SerializedObject
    ) -> None:
        tagged_size = self.parsed.tagged_size
        layout = self.parsed.profile.scope_info_layout
        image, present = obj.image()
        if layout.flags_encoding == "smi":
            flags = _read_smi(image, present, tagged_size, tagged_size)
        else:
            flags = _read_u32(image, present, tagged_size)
        parameter_count = _read_smi(image, present, 2 * tagged_size, tagged_size)
        context_count = _read_smi(image, present, 3 * tagged_size, tagged_size)
        if (
            flags is None
            or context_count is None
            or context_count < 0
            or context_count > obj.size // tagged_size
        ):
            return

        scope_type_value = (
            flags >> layout.scope_type_shift
        ) & layout.scope_type_mask
        scope_type = (
            layout.scope_type_names[scope_type_value]
            if scope_type_value < len(layout.scope_type_names)
            else f"SCOPE_TYPE_{scope_type_value}"
        )
        extended = bool(flags & (1 << layout.context_extension_slot_bit))
        context_header_length = (
            layout.min_context_extended_slots
            if extended
            else layout.min_context_slots
        )

        slot = layout.variable_part_slot
        if (
            layout.module_count_before_locals
            and scope_type_value == layout.module_scope_value
        ):
            slot += 1
        inlined = context_count < layout.max_inlined_local_names
        names_container = None
        if inlined:
            references = [obj.references.get((slot + i) * tagged_size) for i in range(context_count)]
            info_slot = slot + context_count
        else:
            table = obj.references.get(slot * tagged_size)
            names_container = self.encode_reference(table)
            references = self._scope_names_from_table(table, context_count)
            info_slot = slot + 1

        names = []
        for local_index, reference in enumerate(references):
            local = {
                "local_index": local_index,
                "context_slot": context_header_length + local_index,
                "name": self.encode_reference(reference),
            }
            names.append(local)
            local["info"] = _read_smi(
                image,
                present,
                (info_slot + local_index) * tagged_size,
                tagged_size,
            )
            if local["info"] is not None:
                init_flag = (local["info"] >> layout.local_initialization_shift) & layout.local_initialization_mask
                local["needs_initialization"] = init_flag == layout.needs_initialization_value
                # ScopeInfo::ContextLocalIsParameter uses ParameterNumberBits::kMax for locals.
                number = (local["info"] >> layout.local_parameter_shift) & layout.local_parameter_mask
                local["parameter_index"] = None if number == layout.local_parameter_mask else number
        record.update(
            flags=flags,
            scope_type=scope_type,
            scope_type_value=scope_type_value,
            parameter_count=parameter_count,
            context_local_count=context_count,
            context_header_length=context_header_length,
            context_locals=names,
            context_local_names_inlined=inlined,
            context_local_names_container=names_container,
        )
        kind = (flags >> layout.function_kind_shift) & layout.function_kind_mask
        if kind < len(layout.function_kind_names):
            record["function_kind"] = layout.function_kind_names[kind]
        if flags & (1 << layout.outer_scope_info_bit):
            outer_slot = info_slot + context_count
            if flags & (1 << layout.saved_class_variable_bit):
                outer_slot += 1
            if (flags >> layout.function_variable_shift) & layout.function_variable_mask:
                outer_slot += 2
            if flags & (1 << layout.inferred_function_name_bit):
                outer_slot += 1
            if scope_type_value in layout.position_info_tail_scopes or (
                scope_type_value in layout.position_info_tail_nonempty_scopes
                and not flags & (1 << layout.empty_scope_bit)
            ):
                outer_slot += 2
            record["outer_scope_info"] = self.encode_reference(obj.references.get(outer_slot * tagged_size))
