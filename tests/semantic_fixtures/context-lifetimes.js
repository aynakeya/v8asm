function blockCaptures(seed) {
  const callbacks = [];
  { let value = seed; callbacks[0] = () => ++value; callbacks[1] = () => value; }
  { let value = seed + 10; callbacks[2] = () => value; }
  for (let index = 0; index < 3; index++) {
    callbacks[index + 3] = () => index;
  }
  return [callbacks[0](), callbacks[1](), callbacks[2](),
          callbacks[3](), callbacks[4](), callbacks[5]()];
}
function catchCaptures() {
  const callbacks = [];
  for (let index = 0; index < 2; index++) {
    try { throw index + 20; }
    catch (error) { callbacks[index] = () => error; }
  }
  return [callbacks[0](), callbacks[1]()];
}
function branchCaptures(flag) {
  let callback;
  if (flag) { let __proto__ = 3; callback = () => __proto__; }
  else { let value = 4; callback = () => value; }
  const callbacks = [];
  for (let index = 0; index < 5; index++) {
    if (index === 1) continue;
    if (index === 3) break;
    callbacks[callbacks.length] = () => index;
  }
  return [callback(), callback.name, callbacks[0](), callbacks[1]()];
}
function defaultCapture(seed = 3) {
  let value = seed;
  return { increment(amount = 1) { value += amount; return value; }, read: () => value };
}
function makeCounter(seed) {
  let count = 0;
  var previous;
  return function advance() {
    const before = previous;
    previous = seed + ++count;
    return [before, previous];
  };
}
function snapshotParameter(seed) {
  var saved = seed;
  seed = 99;
  return () => saved;
}
function captureReceiver(value) {
  return () => [this.marker, arguments[0], value];
}
function independentCalls() {
  const left = makeCounter(1);
  const right = makeCounter(10);
  const receiver = { marker: 17, captureReceiver };
  const read = receiver.captureReceiver(23);
  return [left(), right(), left(), right(), snapshotParameter(5)(), read()];
}
// The captured grid exceeds V8's inline local-name limit.
function captureGrid(revision,
  a0, a1, a2, a3, a4, a5, a6, a7, a8, a9,
  b0, b1, b2, b3, b4, b5, b6, b7, b8, b9,
  c0, c1, c2, c3, c4, c5, c6, c7, c8, c9,
  d0, d1, d2, d3, d4, d5, d6, d7, d8, d9,
  e0, e1, e2, e3, e4, e5, e6, e7, e8, e9,
  f0, f1, f2, f3, f4, f5, f6, f7, f8, f9,
  g0, g1, g2, g3, g4, g5, g6, g7, g8, g9,
  h0, h1, h2, h3, h4, h5, h6, h7, h8, h9,
) {
  return function readGrid() {
    return [++revision,
      a0, a1, a2, a3, a4, a5, a6, a7, a8, a9,
      b0, b1, b2, b3, b4, b5, b6, b7, b8, b9,
      c0, c1, c2, c3, c4, c5, c6, c7, c8, c9,
      d0, d1, d2, d3, d4, d5, d6, d7, d8, d9,
      e0, e1, e2, e3, e4, e5, e6, e7, e8, e9,
      f0, f1, f2, f3, f4, f5, f6, f7, f8, f9,
      g0, g1, g2, g3, g4, g5, g6, g7, g8, g9,
      h0, h1, h2, h3, h4, h5, h6, h7, h8, h9,
    ];
  };
}
function independentGrids() {
  const cells = [];
  for (let i = 0; i < 80; i++) cells[i] = i;
  const first = captureGrid(4, ...cells);
  cells[40] = 99;
  const second = captureGrid(7, ...cells);
  return [first(), second(), first()];
}
const first = defaultCapture();
const second = defaultCapture(10);
globalThis.__semantic_result = [blockCaptures(2), blockCaptures(7), catchCaptures(),
  first.increment(), first.read(), second.increment(2), second.read(), first.read(),
  branchCaptures(true), branchCaptures(false), independentCalls(), independentGrids()];
