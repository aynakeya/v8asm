function completion(mode, events) {
  try {
    if (mode === 0) return 7;
    if (mode === 1) throw 8;
    events[events.length] = "body";
  } finally {
    events[events.length] = "cleanup-event";
    if (mode === 1) return 9;
    if (mode === 3) throw 10;
  }
  return 11;
}
function directReturn(events) {
  try { return events.length + 30; }
  finally { events[events.length] = "direct-return"; }
}
function normalCompletion(events) {
  try { events[events.length] = "normal-body"; }
  finally { events[events.length] = "normal-cleanup"; }
}
function loopCompletion() {
  const events = [];
  for (let index = 0; index < 4; index++) {
    try {
      if (index === 1) continue;
      if (index === 2) break;
      events[events.length] = index;
    } finally { events[events.length] = "cleanup-event"; }
  }
  return events;
}
function nestedCompletion() {
  const events = [];
  try {
    try { throw 12; }
    finally { events[events.length] = "inner"; }
  } catch (error) { events[events.length] = error; }
  finally { events[events.length] = "outer"; }
  try { throw 13; } catch (error) { events[events.length] = error; }
  return events;
}
function iteratorCompletion(mode) {
  const events = [];
  const iteratorSuffix = "ator";
  let index = 0;
  const iterable = {
    [Symbol["iter" + iteratorSuffix]]() { return this; },
    next() { return { value: 21 + index, done: index++ >= (mode === 3 ? 0 : 2) }; },
    return() { events[events.length] = this === iterable ? "iterator-closed" : "wrong-receiver"; return {}; },
  };
  const suffix = "ll";
  function shadow() { throw "shadow-called"; }
  iterable.next["ca" + suffix] = shadow;
  iterable.return["ca" + suffix] = shadow;
  let last = -1;
  try {
    for (last of iterable) {
      events[events.length] = last;
      if (mode === 1) throw 22;
      if (mode === 2) continue;
      break;
    }
  } catch (error) { events[events.length] = error; }
  return [last, events];
}
function destructuredCatch() {
  const e = "outer";
  let result;
  function fail() { throw { code: 7, message: "failed" }; }
  try { fail(); }
  catch ({ code, message }) { result = [code, message, e]; }
  return result;
}
function recoverRead(fail, inspect, events) {
  function read() {
    if (fail) throw 21;
    return 17;
  }
  try { return read(); }
  catch (error) {
    if (inspect) {
      let captured = error;
      const callback = () => captured;
      events[events.length] = callback();
    }
    events[events.length] = "read-failed";
  }
  return "use-fallback";
}
function separateHandlers(events) {
  let saved;
  try { throw 23; } catch (r0) { saved = () => r0; }
  try { throw 25; } catch { events[events.length] = saved(); }
  return saved();
}
function run() {
  const events = [];
  const results = [completion(0, events), completion(1, events), completion(2, events)];
  try { completion(3, events); } catch (error) { results[3] = error; }
  results[4] = directReturn(events);
  results[5] = recoverRead(false, true, events);
  results[6] = recoverRead(true, true, events);
  results[7] = recoverRead(true, false, events);
  results[8] = separateHandlers(events);
  normalCompletion(events);
  return [results, events, loopCompletion(), nestedCompletion(), iteratorCompletion(0),
    iteratorCompletion(1), iteratorCompletion(2), iteratorCompletion(3), destructuredCatch()];
}
globalThis.__semantic_result = run();
