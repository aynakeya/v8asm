"""Decode the single-page, non-static read-only heaps used by Node 18/20."""

from __future__ import annotations

from .serializer import ObjectStreamParser, ParseError, Reference, SerializedObject


class LegacyReadOnlyParser(ObjectStreamParser):
    def _read_body(self, obj: SerializedObject, slots: int) -> None:
        # Old read-only Code objects contain a raw body followed by the
        # serialized header and an empty relocation reference list.
        if self.reader.data[self.reader.position:self.reader.position + 1] == bytes([self.tags["CodeBody"]]):
            self.reader.byte()
            count = self.reader.uint30()
            self.reader.raw(count * self.tagged_size)
            super()._read_body(obj, slots - count)
            if self.reader.byte() != self.tags["Synchronize"]:
                raise ParseError("unsupported relocation in read-only snapshot")
        else:
            super()._read_body(obj, slots)

    def _read_roots(self) -> dict[int, int]:
        # The first root is FreeSpaceMap. Its map is the self-referencing
        # meta-map, which has no size operand and the same Map layout.
        space = self.reader.byte()
        slots = self.reader.uint30()
        if space >= self.profile.snapshot_spaces or self.reader.byte() != self.tags["NewMetaMap"]:
            raise ParseError("expected the legacy read-only meta-map")
        for index in (0, 1):
            obj = SerializedObject(index, space, slots * self.tagged_size, 0,
                                   Reference("object", object_index=0))
            self.objects.append(obj)
            self._read_body(obj, slots)
        roots = {1: 0}
        position = 1
        while (tag := self.reader.byte()) != self.tags["Synchronize"]:
            consumed, ref = self._reference(tag, None, 0)
            if ref is not None and ref.object_index is not None:
                roots[ref.object_index] = position
            position += consumed
        return roots

    def strings(self) -> dict[int, str]:
        roots = self._read_roots()
        # Object cache entries and deferred objects share the same backref
        # table. The final synchronize byte terminates both sections.
        while (tag := self.reader.byte()) != self.tags["Synchronize"]:
            self._reference(tag, None, 0)
        self._check_end()

        result = {}
        offset = 0
        for obj in self.objects:
            start = offset
            offset += obj.size
            ref = obj.map_reference
            if ref is None:
                continue
            index = ref.values[0] if ref.kind == "root" else roots.get(ref.object_index)
            if index is None or index >= len(self.profile.root_names):
                continue
            value = obj.string_value(self.profile.root_names[index], self.tagged_size)
            if value is not None:
                result[start] = value
        return result
