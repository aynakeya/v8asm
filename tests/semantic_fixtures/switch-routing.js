function route(kind, items = []) {
  switch (kind) {
    case "new-item":
    case "add": return items.length + 1;
    case "done": return 2;
    case "list": return 3;
    default: return 4;
  }
}
function fallthrough(kind) {
  let result = "";
  switch (kind) {
    case "add": result += "entered-add;";
    case "done": result += "entered-done;"; break;
    default: result += "entered-default;";
    case "list": result += "entered-list;";
  }
  return result;
}
function assignRoute(input, events) {
  function take(label, result) {
    events[events.length] = label;
    return result;
  }
  let result;
  switch (input) {
    case 1: result = take("number", null); break;
    case "1":
    case "alias": result = take("string", undefined); break;
    default: result = take("fallback", false);
  }
  return [typeof result, result];
}
function run() {
  const results = [];
  const inputs = ["add", "new-item", "done", "list", "other", 1, null];
  for (let index = 0; index < inputs.length; index++) {
    results[index] = [route(inputs[index]), fallthrough(inputs[index])];
  }
  const events = [];
  const selected = [assignRoute(1, events), assignRoute("1", events),
    assignRoute("alias", events), assignRoute({}, events)];
  return [results, selected, events, route("new-item", [1, 2])];
}
globalThis.__semantic_result = run();
