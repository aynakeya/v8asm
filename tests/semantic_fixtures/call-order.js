function detachedCall(receiver, value) {
  const method = receiver.inspect;
  return method(value);
}

function detachedSpread(receiver, values) {
  const { inspect } = receiver;
  return inspect(...values);
}

function savedArgument(source, pair) {
  const saved = source.beta;
  return pair(source.alpha, saved);
}

function savedOperand(source) {
  const saved = source.beta;
  return source.alpha + saved;
}

function runCallOrder() {
  const semanticEvents = [];
  let traceIndex = 0;

  function mark(label, value) {
    semanticEvents[traceIndex] = label;
    traceIndex += 1;
    return value;
  }

  const receiver = {
    base: 10,
    inspect(value) { return [this === receiver, value]; },
    add(value) {
      semanticEvents[traceIndex] = "method";
      traceIndex += 1;
      return this.base + value;
    },
  };

  const key = mark("key", "add");
  const value = receiver[key](mark("argument", 5));
  const source = {
    get alpha() { return mark("read-alpha", 3); },
    get beta() { return mark("read-beta", 4); },
  };
  function pair(left, right) { return [left, right]; }
  const suffix = "ll";
  const callKey = "ca" + suffix;
  receiver.inspect[callKey] = function customCall(arg) { return arg === receiver; };
  return { value, semanticEvents, direct: receiver.inspect(6),
    detached: detachedCall(receiver, 7), spread: detachedSpread(receiver, [8]),
    explicitCall: receiver.inspect[callKey](receiver),
    savedArgument: savedArgument(source, pair), savedOperand: savedOperand(source) };
}

globalThis.__semantic_result = runCallOrder();
