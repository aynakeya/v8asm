function literalArrayContent() {
  const first = 7;
  const second = 8;
  return [first, second, "r0", "r1", "r2", "ACCU", "r0.r1", "\"r0\"", "$r0", "r0Tail"];
}

function literalPropertyContent() {
  const holder = { r0: 7, r1: 8 };
  const key = "r1";
  return [holder[key], holder.r0, { r0: key }];
}

function literalArgumentContent() {
  const first = "prefix";
  function combine(left, right) { return left + right; }
  return combine(first, "r0 r1 r2");
}

function literalLookupContent() {
  const holder = { r0: 7, r1: 8 };
  const key = "r1";
  return holder[key];
}

function literalReturnContent() {
  let value = 7;
  return "r0";
}

function templateContent() {
  function tag(parts, value) { return { parts, value }; }
  function repeat(value) { return tag`r0\n${value}ACCU`; }
  const first = repeat(11);
  const next = repeat(22);
  const other = tag`r0\n${11}ACCU`;
  const invalid = tag`\xZ`.parts;
  const plain = tag`literal`.parts;
  const descriptor = Object.getOwnPropertyDescriptor(first.parts, "raw");
  // Keep this fixture independent of the runtime's read-only heap.
  const suffix = "zen";
  const frozen = Object["isFro" + suffix];
  return [
    first.parts, first.parts.raw, first.value, next.value,
    first.parts === next.parts, first.parts === other.parts,
    frozen(first.parts), frozen(first.parts.raw),
    descriptor.writable, descriptor.enumerable, descriptor.configurable,
    invalid[0] === undefined, invalid.raw[0], plain === plain.raw,
  ];
}

globalThis.__semantic_result = [
  literalArrayContent(), literalPropertyContent(), literalArgumentContent(), literalReturnContent(),
  literalLookupContent(), templateContent(),
  ["\u4e2d\0", "\u96ea\0", "\ud800", "\udc00", "\ud83d\ude01", "XY\0\0"],
];
