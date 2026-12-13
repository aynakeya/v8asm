function collectKeys(source) {
  const entries = [];
  let last = "empty";
  for (last in source) {
    if (last === "skipEntry") continue;
    if (last === "stopHere") break;
    entries[entries.length] = [last, source[last]];
  }
  return [last, entries];
}

function nestedKeys(source) {
  const keys = [];
  for (const group in source) {
    for (const key in source[group]) {
      keys[keys.length] = group + "." + key;
    }
  }
  return keys;
}

function readValues(source) {
  const values = [];
  for (const key in source) {
    try {
      values[values.length] = source[key];
    } catch (error) {
      values[values.length] = error;
    }
  }
  return values;
}

function runEnumeration() {
  const events = [];
  const source = {
    __proto__: { inheritedEntry: 9 },
    get firstEntry() {
      events[events.length] = "first-read";
      delete this.deletedEntry;
      return 1;
    },
    deletedEntry: 2,
    skipEntry: 3,
    lastEntry: 4,
  };
  const holder = {
    get currentSource() {
      events[events.length] = "source-read";
      return source;
    },
  };
  return [
    collectKeys(holder.currentSource), events,
    collectKeys({ earlyEntry: 1, stopHere: 2, lateEntry: 3 }),
    collectKeys(null), collectKeys(undefined), collectKeys("abc"),
    nestedKeys({ sectionA: { innerA: 1, innerB: 2 }, sectionB: { innerC: 3 } }),
    readValues({ beforeFailure: 1, get failsHere() { throw "read-error"; }, afterFailure: 3 }),
  ];
}

globalThis.__semantic_result = runEnumeration();
