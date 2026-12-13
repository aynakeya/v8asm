async function asyncFlow() {
  const events = [];
  let last;
  const record = value => { events[events.length] = value; last = value; };
  async function runOne(value) {
    record("before:" + value);
    try {
      const step = await value;
      record("after:" + step);
      if (step < 0) throw "negative";
      return step + 1;
    } finally {
      record("finally:" + value);
    }
  }
  async function catchFailure(value, increment = 0) {
    try {
      return await runOne(value + increment);
    } catch (reason) {
      record("caught:" + reason);
      return 7;
    }
  }
  const first = catchFailure(3);
  const second = catchFailure(-3, 1);
  record("started");
  const a = await first;
  const b = await second;
  const thenable = { then(resolve) { record("thenable"); resolve(a + b); } };
  const sum = await thenable;
  const triple = async value => (await value) * 3;
  let running = 1;
  for (let i = 0; i < 3; i++) running += await triple(i);
  return [await triple(sum), running, last, events];
}

globalThis.__semantic_result = asyncFlow();
