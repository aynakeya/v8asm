function gather(iterable, events, fail) {
  let last = "empty";
  let accepted = false;
  for (last of iterable) {
    events[events.length] = last;
    if (last < 0) continue;
    accepted = true;
    if (fail) throw "body-failed";
    if (last === 2) break;
  }
  return [accepted, last];
}

function nestedFirst(outer, inner) {
  for (const left of outer) {
    for (const right of inner) return [left, right];
  }
  return [];
}

function traced(values, events, name, mode) {
  const suffix = "ator";
  let index = 0;
  return {
    get [Symbol["iter" + suffix]]() {
      events[events.length] = name + "-open";
      if (mode === "open-failure") throw "open-failed";
      return function () { return mode === "invalid" ? 1 : this; };
    },
    next() {
      events[events.length] = name + "-next";
      if (mode === "next-failure") throw "next-failed";
      return { done: index === values.length, value: values[index++] };
    },
    get return() {
      events[events.length] = name + "-close";
      if (mode === "close-getter") throw "getter-failed";
      return function () {
        events[events.length] = name + "-return";
        if (mode === "close-failure") throw "return-failed";
        return mode === "bad-close" ? 1 : {};
      };
    },
  };
}

function observeIteration(values, mode, fail) {
  const events = [];
  const source = traced(values, events, "outer", mode);
  try {
    const result = mode === "nested"
      ? nestedFirst(source, traced([7], events, "inner", mode))
      : gather(source, events, fail);
    return [result, events];
  } catch (error) {
    return [typeof error === "string" ? error : error.name, events];
  }
}

globalThis.__semantic_result = [
  observeIteration([]), observeIteration([-1]), observeIteration([-1, 1, 2, 3]),
  observeIteration([1], "open-failure"), observeIteration([1], "invalid"),
  observeIteration([1], "next-failure"), observeIteration([2], "close-getter"),
  observeIteration([2], "close-failure"), observeIteration([2], "close-failure", true),
  observeIteration([2], "bad-close"), observeIteration([1], "nested"),
];
