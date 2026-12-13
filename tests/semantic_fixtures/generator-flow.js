function* delegate(input) { return yield* input; }

function delegatedResult() {
  let reads = 0;
  const step = { get done() { reads++; return false; }, value: 11 };
  const suffix = "ator";
  const source = {
    [Symbol["iter" + suffix]]() { return this; },
    next() { return step; },
  };
  const result = delegate(source).next();
  return [reads, result === step, result.value];
}

async function generatorFlow() {
  const events = [];
  function mark(event) { events[events.length] = event; }
  function* sequence() {
    try {
      const value = yield "ready";
      yield* [value, "last-value"];
      return "finished";
    } catch (reason) {
      mark(reason);
      yield "retry";
    } finally {
      mark("released");
    }
  }
  class Feed {
    constructor(seed) { this.seedValue = seed; }
    *series() {
      const next = yield this.seedValue;
      yield next + 1;
      return next + 2;
    }
    async increment(amount) { return this.seedValue + await amount; }
    static async nextValue(value) { return (await value) + 1; }
    async *stream() {
      try {
        yield await this.increment(14);
        yield 23;
      } finally {
        mark("stream-closed");
      }
    }
  }
  const feed = new Feed(3);
  const direct = feed.series();
  const first = sequence();
  const second = sequence();
  const third = sequence();
  const steps = [
    direct.next(), direct.next(9), direct.next(),
    first.next(), first.next(7), first.return("stop"), first.next(),
    second.next(), second.throw("failed"), second.next(),
    third.next(), third.next(4), third.next(), third.next(),
  ];
  const streamed = [];
  for await (const value of feed.stream()) {
    streamed[streamed.length] = value;
    break;
  }
  for await (const value of [29, 31]) streamed[streamed.length] = value;
  return [steps, streamed, events, delegatedResult(), await Feed.nextValue(5)];
}

globalThis.__semantic_result = generatorFlow();
