function classMembers(seed) {
  class Counter {
    constructor(value) { this.value = value + seed; }
    add(amount) { this.value += amount; return this.value; }
    get current() { return this.value; }
    set current(value) { this.value = value; }
    identity() { return Counter; }
    receiver() { return this; }
    static category() { return "counter-kind"; }
  }
  const counter = new Counter(2);
  const first = counter.add(3);
  counter.current = 17;
  const detached = counter.receiver;
  const descriptor = Object.getOwnPropertyDescriptor(Counter.prototype, "current");
  const namesSuffix = "Names";
  let callError;
  let constructError;
  try { Counter(1); } catch (error) { callError = error.name; }
  try { new counter.add(1); } catch (error) { constructError = error.name; }
  return [first, counter.current, counter.identity() === Counter,
          counter instanceof Counter, detached() === undefined,
          Counter.name, Counter.length, counter.add.name, counter.add.length,
          descriptor.enumerable, descriptor.configurable,
          descriptor.get.name, descriptor.set.name,
          Object.keys(Counter.prototype), Object["getOwnProperty" + namesSuffix](Counter.prototype),
          Counter.category(), callError, constructError];
}
function defaultConstructor() {
  class Empty { answer() { return 42; } }
  class WithFields extends Empty {
    amount = this.answer() + 1;
    7() { return this.amount; }
  }
  return [new Empty().answer(), new WithFields()[7]()];
}

function derivedMembers(seed) {
  class Parent {
    constructor(value) { this.baseValue = value; }
    renderValue(amount) { return this.baseValue + amount; }
    get currentValue() { return this.baseValue; }
    static tagValue() { return this.name; }
  }
  class Child extends Parent {
    constructor(value) { super(value + 1); this.extraValue = 2; }
    renderValue(amount) { return super.renderValue(amount) + this.extraValue; }
    get currentValue() { return super.currentValue + 1; }
    static tagValue() { return super.tagValue(); }
  }
  class Leaf extends Child {}
  const child = new Child(seed);
  const leaf = new Leaf(seed + 10);
  return [child.currentValue, child.renderValue(3), leaf.currentValue, leaf.renderValue(4),
    leaf instanceof Leaf, leaf instanceof Child, leaf instanceof Parent, Leaf.tagValue()];
}

function computedMembers() {
  const key = Symbol("increment-key");
  const events = [];
  class Root {
    constructor(value) { this.inputValue = value; }
    multiplier(value) { return this.inputValue * value; }
    static get label() { return "root-label"; }
  }
  class Meter extends Root {
    #hits = 3;
    publicTag = "public-tag";
    static totalCount = 0;
    static { events[0] = super.label; }
    constructor(seed) { super(seed); Meter.totalCount++; }
    [key](n) { this.#hits += n; return super.multiplier(this.#hits); }
    static [key]() { return this.totalCount; }
    get hitCount() { return this.#hits; }
    checkBrand(value) { return #hits in value; }
    callback() { return n => this[key](n); }
  }
  const first = new Meter(3);
  const second = new Meter(2);
  const invoke = first.callback();
  const detached = first[key];
  let failure;
  try { detached(1); } catch (error) { failure = error.name; }
  return [invoke(1), first.hitCount, second.hitCount, first.publicTag, Meter[key](),
          first.checkBrand(first), second.checkBrand({}), first[key].name,
          Object.keys(first), events, failure];
}

function spreadReferences() {
  class Pair {
    constructor(x, y) { this.sum = x + y; this.createdBy = new.target; }
    plus(x, y) { return this.sum + x + y; }
  }
  class DerivedPair extends Pair {
    constructor(values) {
      const capture = () => this;
      super(...values, 5);
      this.matched = capture() === this;
    }
  }
  const values = [2];
  const child = new DerivedPair(values);
  const parent = new Pair(...values, 7);
  return [child.plus(...values, 11), child.matched, child.createdBy === DerivedPair,
          parent.sum, parent.createdBy === Pair];
}

globalThis.__semantic_result = [
  classMembers(5), classMembers(10), defaultConstructor(), derivedMembers(5), computedMembers(),
  spreadReferences(),
];
